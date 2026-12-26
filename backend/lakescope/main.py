import logging
import mimetypes
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Annotated, Callable, Optional, TypeVar

import boto3
from botocore.config import Config as BotoConfig
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles

from lakescope import __version__, local_paths, logs
from lakescope.delta_reader import (
    S3_CLIENT_CONFIG,
    DeltaReader,
    MetadataUnknown,
    NoCredentials,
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


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/info")
def info(path: TablePath = ""):
    return _respond("Reading table info", lambda: make_reader(path).get_info())


@app.get("/api/history")
def history(limit: Annotated[int, Query(ge=1, le=1000)] = 100, path: TablePath = ""):
    return _respond("Reading history", lambda: make_reader(path).get_history(limit=limit))


@app.get("/api/schema")
def schema(path: TablePath = ""):
    return _respond("Reading schema", lambda: make_reader(path).get_schema())


@app.get("/api/files")
def files(path: TablePath = ""):
    return _respond("Reading files", lambda: make_reader(path).get_files())


@app.get("/api/health")
def table_health(path: TablePath = ""):
    return _respond("Reading table health", lambda: make_reader(path).get_health())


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
    return boto3.client("s3", region_name=AWS_REGION or "us-east-1", config=config, **credentials)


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
