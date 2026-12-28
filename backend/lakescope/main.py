import logging
import mimetypes
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Annotated, Any, Callable, Optional, TypeVar
from urllib.parse import unquote
from weakref import WeakValueDictionary

import anyio
import anyio.lowlevel
import boto3
from botocore.config import Config as BotoConfig
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

from lakescope import __version__, local_paths, logs
from lakescope.delta_reader import (
    S3_CLIENT_CONFIG,
    DeltaReader,
    MetadataUnknown,
    NoCredentials,
    hidden_credentials,
    is_failure,
    is_s3_unreachable,
)
from lakescope.local_paths import NotADeltaTable, PathNotAllowed
from lakescope.s3_paths import (
    BucketNotAllowed,
    InvalidPath,
    parse_allowed_buckets,
    split_s3_uri,
    validate_table_uri,
)
from lakescope.searches import RequestGone, run_while_wanted
from lakescope.snapshots import SnapshotStore, parse_max_tables

logs.configure(logging.INFO)
log = logging.getLogger("main")

DEFAULT_TABLE_PATH = os.getenv("DELTA_TABLE_PATH", "")
AWS_PROFILE = os.getenv("AWS_PROFILE")
AWS_REGION = os.getenv("AWS_REGION")
ALLOWED_BUCKETS = parse_allowed_buckets(os.getenv("ALLOWED_BUCKETS"))
# Host names the API answers to, without ports. Loopback names always work (healthcheck, local proxy).
ALLOWED_HOSTS = ["localhost", "127.0.0.1"] + [
    host.strip() for host in os.getenv("ALLOWED_HOSTS", "").split(",") if host.strip()
]

# Loaded tables, shared by the requests of a page view
SNAPSHOTS = SnapshotStore(parse_max_tables(os.getenv("MAX_CACHED_TABLES")), is_temporary=is_s3_unreachable)

# The only local folder that requests may read, with symlinks resolved. None means S3 only.
# There is no environment variable for it on purpose: only the command line (cli.py) sets it.
LOCAL_ROOT: Optional[Path] = None

# The built UI. Part of the published package; in Docker, nginx serves the UI instead.
UI_DIR = Path(__file__).parent / "static"

# Limits on the work one browse request can cause
MAX_BROWSE_FOLDERS = 1000   # folders returned; each one costs an S3 request to see if it is a table
MAX_BROWSE_PAGES = 10       # listing pages read, of up to 1000 files and folders each
BROWSE_CHECKS = 16          # folders checked at the same time

# Limits on the threads that requests about tables hold, as some of them wait long for a slow table. Browsing and
# the files of the UI use other threads, and /health none
MAX_SAME_REQUESTS = 4       # for one endpoint and table. More wait for their turn, without a thread
MAX_WHOLE_TABLES = 40       # for tables that delta-rs loads, which takes memory and more threads. Each request has
                            # one of these slots at first, and gives it up if the table is read from its JSON log
MAX_TABLE_THREADS = 400     # for all tables together

T = TypeVar("T")

log.info("LakeScope backend starting")
log.info("Default table: %s | Profile: %s | Region: %s", DEFAULT_TABLE_PATH, AWS_PROFILE, AWS_REGION)
log.info(
    "Allowed hosts: %s | Allowed buckets: %s",
    ", ".join(ALLOWED_HOSTS),
    "any" if ALLOWED_BUCKETS is None else ", ".join(sorted(ALLOWED_BUCKETS)),
)


def make_reader(path: str) -> DeltaReader:
    """A reader for the table at path, or for the default table if path is empty. Raises if path is not allowed."""
    # Validated on every request, before anything is taken from SNAPSHOTS
    resolved = path or DEFAULT_TABLE_PATH
    if not resolved:
        raise InvalidPath("No table path provided — pass ?path=s3://... or set DELTA_TABLE_PATH")
    if LOCAL_ROOT is not None and local_paths.is_local(resolved):
        return DeltaReader(local_paths.validate_local_table(resolved, LOCAL_ROOT), None, None, SNAPSHOTS)
    return DeltaReader(validate_table_uri(resolved, ALLOWED_BUCKETS), AWS_PROFILE, AWS_REGION, SNAPSHOTS)


def _respond(action: str, fn: Callable[[], T]) -> T:
    """Run fn, turning failures into responses that carry no internal details."""
    try:
        return fn()
    except (InvalidPath, NotADeltaTable) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (BucketNotAllowed, PathNotAllowed) as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (MetadataUnknown, NoCredentials) as e:
        raise HTTPException(status_code=500, detail=str(e))
    except RequestGone:
        raise HTTPException(status_code=499)  # for the log only, as nobody gets this answer
    except BaseException as e:
        if not is_failure(e):
            raise
        log.exception("%s failed", action)
        if is_s3_unreachable(e):
            raise HTTPException(status_code=504, detail=f"{action} failed: S3 did not respond. Try again later.")
    raise HTTPException(status_code=500, detail=f"{action} failed. See the backend log for details.")


app = FastAPI(title="LakeScope API", version=__version__)

# No CORS middleware: the UI reaches the API through a same-origin proxy
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS, www_redirect=False)

TablePath = Annotated[str, Query(max_length=2048)]


class TableRequests:
    """What the requests for one table share, from the first one that arrives until the last one is done."""

    def __init__(self) -> None:
        self.turns: dict[str, anyio.CapacityLimiter] = {}  # by endpoint
        # What is known of the log of a slow table, so that requests that wait for their turn need not search again.
        # The store does not keep it if other tables were used since
        self.log: Any = None

    def read(self, path: str, read: Callable[[DeltaReader], T]) -> T:
        reader = make_reader(path)
        try:
            return read(reader)
        finally:
            self.log = reader.used_log or self.log


# Limiters belong to one event loop
_table_requests: anyio.lowlevel.RunVar[WeakValueDictionary[str, TableRequests]] = (
    anyio.lowlevel.RunVar("table_requests"))
_all_requests: anyio.lowlevel.RunVar[tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]] = (
    anyio.lowlevel.RunVar("all_requests"))


def _request_limits() -> tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]:
    """The limiters for whole tables, and for all requests about tables."""
    try:
        return _all_requests.get()
    except LookupError:
        all_requests = anyio.CapacityLimiter(MAX_WHOLE_TABLES), anyio.CapacityLimiter(MAX_TABLE_THREADS)
        _all_requests.set(all_requests)
        _table_requests.set(WeakValueDictionary())
        return all_requests


def _s3_table_key(path: str) -> str:
    """The same for every way to write the path of a table on S3. Raises if path is not allowed."""
    # delta-rs decodes %61 and leaves out empty parts
    return "/".join(filter(None, unquote(make_reader(path).path).split("/")))


def _requests_for(endpoint: str, key: str) -> tuple[TableRequests, anyio.CapacityLimiter]:
    """What requests for the table share, and the limiter for this endpoint and table."""
    tables = _table_requests.get()
    table = tables.get(key)
    if table is None:
        table = tables[key] = TableRequests()
    if endpoint not in table.turns:
        table.turns[endpoint] = anyio.CapacityLimiter(MAX_SAME_REQUESTS)
    return table, table.turns[endpoint]


async def _respond_about_table(request: Request, action: str, path: str, read: Callable[[DeltaReader], Any]) -> Any:
    """Answer with what read returns for the table. A slow table does not keep requests for others waiting, and the
    work stops soon after the client has closed the connection."""
    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    whole_tables, threads = _request_limits()
    root, resolved = LOCAL_ROOT, path or DEFAULT_TABLE_PATH
    try:
        if root is not None and local_paths.is_local(resolved):
            # In a thread, because it reads from the disk. It has a turn for the path as it is written, and gives it up
            # before it waits for the one of the table. as_written keeps the turns for others meanwhile
            as_written, turn = _requests_for(request.url.path, resolved)
            key = await run_while_wanted(
                lambda: _respond(action, lambda: local_paths.folder_id(resolved, root)), disconnected, turn,
                limiter=threads)
        else:
            key = _respond(action, lambda: _s3_table_key(path))
        table, turn = _requests_for(request.url.path, key)
        return await run_while_wanted(
            lambda: _respond(action, lambda: table.read(path, read)), disconnected, turn, whole_tables, threads)
    except RequestGone:  # before it was its turn
        raise HTTPException(status_code=499)


@app.get("/health")
async def health():
    """Uses no thread, so it answers however busy the others are."""
    return {"status": "ok"}


@app.get("/api/info")
async def info(request: Request, path: TablePath = ""):
    return await _respond_about_table(request, "Reading table info", path, DeltaReader.get_info)


@app.get("/api/history")
async def history(request: Request, limit: Annotated[int, Query(ge=1, le=1000)] = 100, path: TablePath = ""):
    return await _respond_about_table(request, "Reading history", path, lambda reader: reader.get_history(limit=limit))


@app.get("/api/schema")
async def schema(request: Request, path: TablePath = ""):
    return await _respond_about_table(request, "Reading schema", path, DeltaReader.get_schema)


@app.get("/api/files")
async def files(request: Request, path: TablePath = ""):
    return await _respond_about_table(request, "Reading files", path, DeltaReader.get_files)


@app.get("/api/health")
async def table_health(request: Request, path: TablePath = ""):
    return await _respond_about_table(request, "Reading table health", path, DeltaReader.get_health)


@app.get("/api/browse")
def browse(prefix: TablePath = ""):
    if LOCAL_ROOT is not None and (not prefix or local_paths.is_local(prefix)):
        root = LOCAL_ROOT
        return _respond("Browsing", lambda: local_paths.browse(prefix, root, MAX_BROWSE_FOLDERS))
    return _respond("Browsing", lambda: _browse(prefix))


# Last, so that it only gets the requests no route above handles
if (UI_DIR / "index.html").is_file():
    mimetypes.add_type("text/javascript", ".js")  # the Windows registry can say text/plain
    app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")


def _is_table(s3, bucket: str, folder: str) -> bool:
    """Whether a folder (a key prefix ending in "/", or "" for the bucket root) holds a Delta log."""
    log_prefix = f"{folder}_delta_log/"
    # Two keys, because the first can be the empty object that some tools create for a folder
    page = s3.list_objects_v2(Bucket=bucket, Prefix=log_prefix, MaxKeys=2)
    return any(obj["Key"] != log_prefix for obj in page.get("Contents", []))


def _find_tables(s3, bucket: str, folders: list[str]) -> set[str]:
    """Return those folders that are Delta tables. A folder that cannot be checked counts as a plain one."""
    tables: set[str] = set()
    failed: list[tuple[str, Exception]] = []
    pool = ThreadPoolExecutor(max_workers=BROWSE_CHECKS)
    try:
        checks = {pool.submit(_is_table, s3, bucket, folder): folder for folder in folders}
        for check in as_completed(checks):
            try:
                if check.result():
                    tables.add(checks[check])
            except Exception as e:
                if is_s3_unreachable(e):
                    raise  # the remaining checks would only wait again
                failed.append((checks[check], e))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if failed:
        log.warning("Could not check %d of %d folders for a Delta log, such as %r: %s",
                    len(failed), len(folders), *failed[0])
    return tables


def _list_folders(s3, bucket: str, key_prefix: str) -> tuple[list[str], bool]:
    """Return the folders directly under a prefix, and whether a limit cut the list short."""
    folders: list[str] = []
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key_prefix, Delimiter="/")
    for number, page in enumerate(pages, start=1):
        folders += [common["Prefix"] for common in page.get("CommonPrefixes", [])]
        if len(folders) > MAX_BROWSE_FOLDERS:
            return folders[:MAX_BROWSE_FOLDERS], True
        if number == MAX_BROWSE_PAGES:
            return folders, page.get("IsTruncated", False)
    return folders, False


def _browse_client():
    """An S3 client for browsing. Without keys in the environment, boto3 looks for credentials itself."""
    config = S3_CLIENT_CONFIG.merge(BotoConfig(max_pool_connections=BROWSE_CHECKS))
    credentials = {}
    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        credentials = {
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
            "aws_session_token": os.getenv("AWS_SESSION_TOKEN") or None,
        }
    s3 = boto3.client("s3", region_name=AWS_REGION or "us-east-1", config=config, **credentials)
    if not credentials:
        hidden_credentials(boto3.DEFAULT_SESSION)  # the session that boto3.client uses
    return s3


def _browse(prefix: str) -> dict:
    """List the folders and tables directly under an S3 prefix. local_paths.browse does the same on disk."""
    bucket, key_prefix = split_s3_uri(prefix.strip(), ALLOWED_BUCKETS)
    if key_prefix and not key_prefix.endswith("/"):
        key_prefix += "/"

    s3 = _browse_client()
    folders, truncated = _list_folders(s3, bucket, key_prefix)
    tables = _find_tables(s3, bucket, [key_prefix, *folders])
    is_table = key_prefix in tables
    if is_table:
        folders = [f for f in folders if f != f"{key_prefix}_delta_log/"]

    return {
        "prefix": f"s3://{bucket}/{key_prefix}",
        "is_table": is_table,
        "dirs": sorted(f"s3://{bucket}/{f}" for f in folders if f not in tables),
        "tables": sorted(f"s3://{bucket}/{f}" for f in folders if f in tables),
        "truncated": truncated,
    }
