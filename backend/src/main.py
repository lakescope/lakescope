import os
import logging
from typing import Annotated, Callable, TypeVar
import boto3
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from src.delta_reader import S3_CLIENT_CONFIG, CommitTooLarge, DeltaReader, is_s3_unreachable
from src.s3_paths import (
    BucketNotAllowed,
    InvalidPath,
    parse_allowed_buckets,
    split_s3_uri,
    validate_table_uri,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
log = logging.getLogger("main")

DEFAULT_TABLE_PATH = os.getenv("DELTA_TABLE_PATH", "")
AWS_PROFILE = os.getenv("AWS_PROFILE")
AWS_REGION = os.getenv("AWS_REGION")
ALLOWED_BUCKETS = parse_allowed_buckets(os.getenv("ALLOWED_BUCKETS"))
# Host names the API answers to, without ports. Loopback names always work (healthcheck, local proxy).
ALLOWED_HOSTS = ["localhost", "127.0.0.1"] + [
    h.strip() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()
]

T = TypeVar("T")

log.info("LakeScope backend starting")
log.info("Default table: %s | Profile: %s | Region: %s", DEFAULT_TABLE_PATH, AWS_PROFILE, AWS_REGION)
log.info(
    "Allowed hosts: %s | Allowed buckets: %s",
    ", ".join(ALLOWED_HOSTS),
    "any" if ALLOWED_BUCKETS is None else ", ".join(sorted(ALLOWED_BUCKETS)),
)


def make_reader(path: str) -> DeltaReader:
    resolved = path or DEFAULT_TABLE_PATH
    if not resolved:
        raise InvalidPath("No table path provided — pass ?path=s3://... or set DELTA_TABLE_PATH")
    return DeltaReader(validate_table_uri(resolved, ALLOWED_BUCKETS), AWS_PROFILE, AWS_REGION)


def _respond(action: str, fn: Callable[[], T]) -> T:
    """Run fn, turning failures into responses that carry no internal details."""
    try:
        return fn()
    except InvalidPath as e:
        raise HTTPException(status_code=400, detail=str(e))
    except BucketNotAllowed as e:
        raise HTTPException(status_code=403, detail=str(e))
    except CommitTooLarge as e:
        raise HTTPException(status_code=500, detail=str(e))
    except BaseException as e:
        # Panics in delta-rs derive from BaseException and have no importable class
        if not isinstance(e, Exception) and type(e).__name__ != "PanicException":
            raise
        log.exception("%s failed", action)
        if is_s3_unreachable(e):
            raise HTTPException(status_code=504, detail=f"{action} failed: S3 did not respond. Try again later.")
    raise HTTPException(status_code=500, detail=f"{action} failed. See the backend log for details.")


app = FastAPI(title="LakeScope API", version="0.1.1")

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
    return _respond("Browsing", lambda: _browse(prefix))


def _browse(prefix: str) -> dict:
    bucket, key_prefix = split_s3_uri(prefix.strip(), ALLOWED_BUCKETS)
    if key_prefix and not key_prefix.endswith("/"):
        key_prefix += "/"

    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
    token = os.getenv("AWS_SESSION_TOKEN")
    region = AWS_REGION or "us-east-1"

    s3_kwargs: dict = {"region_name": region, "config": S3_CLIENT_CONFIG}
    if access_key and secret_key:
        s3_kwargs["aws_access_key_id"] = access_key
        s3_kwargs["aws_secret_access_key"] = secret_key
        if token:
            s3_kwargs["aws_session_token"] = token

    s3 = boto3.client("s3", **s3_kwargs)
    paginator = s3.get_paginator("list_objects_v2")

    dirs, tables = [], []
    for page in paginator.paginate(
        Bucket=bucket, Prefix=key_prefix, Delimiter="/",
        PaginationConfig={"MaxItems": 500},
    ):
        for cp in page.get("CommonPrefixes", []):
            key = cp["Prefix"]
            full = f"s3://{bucket}/{key}"
            if key.rstrip("/").endswith(".delta"):
                tables.append(full)
            else:
                dirs.append(full)

    return {
        "prefix": f"s3://{bucket}/{key_prefix}",
        "dirs": sorted(dirs),
        "tables": sorted(tables),
    }
