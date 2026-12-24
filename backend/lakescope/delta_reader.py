import json
import boto3
import os
import re
from botocore.config import Config as BotoConfig
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import ConnectTimeoutError, HTTPClientError, ReadTimeoutError
from datetime import datetime, timezone
from deltalake import DeltaTable
from typing import Optional
import logging

from lakescope import findings
from lakescope.local_paths import LocalLogClient, is_local

log = logging.getLogger("delta_reader")

# Limits on the work a single request can cause
MAX_HEALTH_COMMITS = 1000               # newest commits searched for vacuum/optimize/schema changes
MAX_LOG_OBJECTS = 20_000                # objects listed under _delta_log/
MAX_LOG_FILE_BYTES = 64 * 1024 * 1024   # size of one JSON commit file read by the fallback
MAX_POINTER_BYTES = 1024 * 1024         # size of _last_checkpoint, normally well under 1 KB

# Commits between checkpoints when a table does not set delta.checkpointInterval. Writers differ:
# delta-rs uses 100 and Spark 10, so the higher value avoids false warnings.
DEFAULT_CHECKPOINT_INTERVAL = 100

DECIMAL_TYPE = re.compile(r"decimal\(\s*\d+\s*,\s*-?\d+\s*\)")

# Checkpoint files in _delta_log/: <version>.checkpoint.parquet, one part of a multi-part
# checkpoint (<version>.checkpoint.<part>.<parts>.parquet), or V2 (<version>.checkpoint.<uuid>.json|parquet)
CHECKPOINT_FILE = re.compile(
    r"(?P<version>[0-9]{20})\.checkpoint\."
    r"(?:parquet"
    r"|(?P<part>[0-9]{10})\.(?P<parts>[0-9]{10})\.parquet"
    r"|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\.(?:json|parquet))"
)

# Limits on waiting for S3, so an endpoint that accepts connections but never answers fails quickly.
# botocore's defaults add up to about 5 minutes, delta-rs's to about 3.
S3_CLIENT_CONFIG = BotoConfig(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 2})
# First delta-rs request, which only checks that S3 answers
DELTA_PROBE_OPTIONS = {"timeout": "10s", "retry_timeout": "5s"}
# Reading the table. One request may take 30 s (the delta-rs default), as checkpoints can be large
DELTA_READ_OPTIONS = {"timeout": "30s", "retry_timeout": "30s"}


def is_s3_unreachable(e: BaseException) -> bool:
    """Whether e means that S3 could not be reached or did not answer in time."""
    if isinstance(e, (BotoConnectionError, HTTPClientError)):
        return True
    # delta-rs has no error class for this, only the text
    msg = str(e)
    return "operation timed out" in msg or "error sending request" in msg


class CommitTooLarge(Exception):
    """A commit file is over MAX_LOG_FILE_BYTES. The message is safe to return to clients."""

    def __init__(self, version: int):
        super().__init__(
            f"Commit {version} is too large to read, so the current table metadata cannot be determined"
        )


class NoCredentials(Exception):
    """The AWS credential chain found nothing. The message is safe to return to clients."""


def _resolve_storage_options(profile: Optional[str], region: str) -> dict:
    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")

    if access_key and secret_key:
        log.info("Using credentials from environment variables")
        opts = {
            "AWS_ACCESS_KEY_ID": access_key,
            "AWS_SECRET_ACCESS_KEY": secret_key,
            "AWS_REGION": region,
        }
        token = os.getenv("AWS_SESSION_TOKEN")
        if token:
            opts["AWS_SESSION_TOKEN"] = token
        return opts

    log.info("Resolving credentials via boto3 profile: %s", profile)
    kwargs = {}
    if profile:
        kwargs["profile_name"] = profile
    session = boto3.Session(**kwargs)
    creds = session.get_credentials()
    if creds is None:
        raise NoCredentials(
            "No AWS credentials found. Set AWS_PROFILE, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, "
            "and start LakeScope again"
        )
    frozen = creds.get_frozen_credentials()
    opts = {
        "AWS_ACCESS_KEY_ID": frozen.access_key,
        "AWS_SECRET_ACCESS_KEY": frozen.secret_key,
        "AWS_REGION": region,
    }
    if frozen.token:
        opts["AWS_SESSION_TOKEN"] = frozen.token
    return opts


def _auto_region(bucket: str, profile: Optional[str]) -> str:
    try:
        kwargs = {}
        if profile:
            kwargs["profile_name"] = profile
        s3 = boto3.Session(**kwargs).client("s3", region_name="us-east-1", config=S3_CLIENT_CONFIG)
        loc = s3.get_bucket_location(Bucket=bucket)["LocationConstraint"]
        return loc or "us-east-1"
    except (ConnectTimeoutError, ReadTimeoutError):
        raise  # the requests that follow would only wait again
    except Exception as e:
        log.warning("Could not auto-detect region: %s — defaulting to us-east-1", e)
        return "us-east-1"


def _is_checkpoint_error(e: Exception) -> bool:
    """Whether delta-rs could not load the table, but its JSON log may still be readable."""
    msg = str(e).lower()
    return (
        "parquet" in msg or "get_byte_ranges" in msg or "decoding response body" in msg
        # delta-rs refuses the whole table if one column has a type it does not know
        or _is_unknown_type_error(e)
    )


def _is_unknown_type_error(e: Exception) -> bool:
    return "unsupported delta table type" in str(e).lower()


def _format_type(t) -> str:
    """Format a type from the Delta schema JSON as compact text, such as array<struct<id:long>>.

    A type this version does not know is returned as it is in the schema.
    """
    if isinstance(t, str):
        # delta-rs drops the optional spaces in decimal(10, 2), but the log keeps them
        return "".join(t.split()) if DECIMAL_TYPE.fullmatch(t) else t
    match t:
        case {"type": "struct", "fields": [*fields]} if all(isinstance(f, dict) for f in fields):
            return f"struct<{','.join(_format_nested_field(f) for f in fields)}>"
        case {"type": "array", "elementType": element}:
            return f"array<{_format_type(element)}>"
        case {"type": "map", "keyType": key, "valueType": value}:
            return f"map<{_format_type(key)},{_format_type(value)}>"
    return json.dumps(t, ensure_ascii=False)


def _format_nested_field(field: dict) -> str:
    name = str(field.get("name", ""))
    if not re.fullmatch(r"\w+", name):
        # Otherwise a name such as "a:b,c" would look like several fields
        name = "`" + name.replace("`", "``") + "`"
    not_null = "" if field.get("nullable", True) else " not null"
    return f"{name}:{_format_type(field.get('type', ''))}{not_null}"


def _schema_fields(schema: dict) -> list[dict]:
    """The columns for the schema API, from the schema JSON that delta-rs and the log share."""
    result = []
    for f in schema.get("fields", []):
        metadata = f.get("metadata") or {}
        result.append({
            "name": f.get("name", ""),
            "type": _format_type(f.get("type", "")),
            "nullable": f.get("nullable", True),
            "metadata": metadata,
            "generated_expression": metadata.get("delta.generationExpression"),
        })
    return result


def _safe_int(d: dict, key: str) -> Optional[int]:
    try:
        return int(d[key])
    except Exception:
        return None


def _metric(metrics: dict, *names: str) -> Optional[int]:
    """Return the first of the named metrics that is present; 0 counts as present."""
    return next((v for v in (_safe_int(metrics, n) for n in names) if v is not None), None)


def _commit_metrics(commit: dict) -> dict:
    """A commit's metrics for the history API. Names differ between Spark, delta-rs and operations.

    A metric the commit does not report is None, which is not the same as 0.
    """
    metrics = commit.get("operationMetrics") or {}
    return {
        "num_added_files": _metric(
            metrics,
            "numFiles", "numAddedFiles", "numTargetFilesAdded", "numRestoredFiles",  # Spark
            "num_added_files", "numFilesAdded", "num_target_files_added", "numRestoredFile",  # delta-rs
        ),
        "num_removed_files": _metric(
            metrics,
            "numRemovedFiles", "numTargetFilesRemoved",  # Spark
            "num_removed_files", "numFilesRemoved", "num_target_files_removed", "numRemovedFile",  # delta-rs
        ),
        "num_output_rows": _metric(metrics, "numOutputRows", "num_output_rows", "num_added_rows"),
        "num_deleted_rows": _metric(
            metrics, "numDeletedRows", "numTargetRowsDeleted", "num_deleted_rows", "num_target_rows_deleted",
        ),
        "execution_time_ms": _metric(metrics, "executionTimeMs", "execution_time_ms"),
        "size_bytes": _metric(metrics, "numOutputBytes"),
    }


def _checkpoint_interval(configuration: Optional[dict]) -> int:
    """The table's own checkpoint interval, or the default if it is not set or not valid."""
    interval = _safe_int(configuration or {}, "delta.checkpointInterval")
    return interval if interval is not None and interval > 0 else DEFAULT_CHECKPOINT_INTERVAL


def _iso_utc(epoch_ms: Optional[int]) -> Optional[str]:
    """delta-rs reports modification times as epoch milliseconds; the API returns ISO 8601 (UTC)."""
    if epoch_ms is None:
        return None
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).replace(tzinfo=None).isoformat()


def _total_rows(actions: dict) -> Optional[int]:
    """Rows in the live files, or None if that cannot be determined.

    numRecords counts every row in a data file, including those a deletion vector marks as deleted.
    """
    num_files = len(actions.get("path", []))
    records = actions.get("num_records") or [None] * num_files
    # The column is absent when the table does not use deletion vectors, and null for files without one
    deleted = actions.get("deletion_vector.cardinality") or [None] * num_files
    if any(r is None for r in records):
        return None
    live = [r - (d or 0) for r, d in zip(records, deleted, strict=True)]
    if any(n < 0 for n in live):
        log.warning("Total rows unknown: a deletion vector covers more rows than its file has")
        return None
    return sum(live)


class DeltaReader:
    """Reads one table: an s3:// URI, or an absolute local path that the caller has checked."""

    def __init__(self, path: str, profile: Optional[str], region: Optional[str]):
        self.path = path.rstrip("/")
        self.profile = profile or None
        self.is_local = is_local(path)
        if self.is_local:
            self.bucket = ""
            self._log_prefix = f"{self.path}/_delta_log/"
            return
        self.bucket = path.replace("s3://", "").split("/")[0]
        self.region = region or _auto_region(self.bucket, self.profile)
        log.info("Using region: %s", self.region)

        # Derive S3 prefixes
        without_scheme = self.path.replace("s3://", "")
        key_part = without_scheme.split("/", 1)[1] if "/" in without_scheme else ""
        self._log_prefix = f"{key_part}/_delta_log/".lstrip("/")  # a table can be at the bucket root

    # -------------------------------------------------------------------------
    # delta-rs helpers (fast path for small/medium tables)
    # -------------------------------------------------------------------------

    def _load(self) -> DeltaTable:
        if self.is_local:
            return DeltaTable(self.path)
        opts = _resolve_storage_options(self.profile, self.region)
        try:
            DeltaTable.is_deltatable(self.path, storage_options=opts | DELTA_PROBE_OPTIONS)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            # Anything else is reported by the actual read below
        return DeltaTable(self.path, storage_options=opts | DELTA_READ_OPTIONS)

    def _add_actions(self, dt: DeltaTable) -> dict:
        log.info("Reading add actions from checkpoint...")
        table = dt.get_add_actions(flatten=True)
        result = {name: table.column(name).to_pylist() for name in table.column_names}
        log.info("Add actions loaded: %d files", len(result.get("path", [])))
        return result

    def _partitions(self, dt: DeltaTable) -> Optional[list[findings.Partition]]:
        """The live files per partition, or None if they cannot be read. Makes no S3 requests."""
        try:
            table = dt.get_add_actions(flatten=True)
            columns = [table.column(f"partition.{name}").to_pylist() for name in dt.metadata().partition_columns]
            sizes = table.column("size_bytes").to_pylist()
            return findings.group_partitions(sizes, zip(*columns, strict=True) if columns else None)
        except BaseException as e:
            # Panics in delta-rs derive from BaseException and have no importable class
            if not isinstance(e, Exception) and type(e).__name__ != "PanicException":
                raise
            log.warning("Could not read the files for the health rules: %s", e)
            return None

    # -------------------------------------------------------------------------
    # S3/boto3 fallback helpers (used when checkpoint parquet is unreadable)
    # -------------------------------------------------------------------------

    def _s3(self):
        if self.is_local:
            return LocalLogClient()
        opts = _resolve_storage_options(self.profile, self.region)
        return boto3.client(
            "s3",
            region_name=self.region,
            config=S3_CLIENT_CONFIG,
            aws_access_key_id=opts.get("AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=opts.get("AWS_SECRET_ACCESS_KEY"),
            aws_session_token=opts.get("AWS_SESSION_TOKEN"),
        )

    def _read_log_json(self, s3, version: int) -> list[dict]:
        """Return a commit's actions. Raises CommitTooLarge so callers never mistake it for an empty commit."""
        key = f"{self._log_prefix}{version:020d}.json"
        try:
            obj = s3.get_object(Bucket=self.bucket, Key=key)
            if obj["ContentLength"] > MAX_LOG_FILE_BYTES:
                obj["Body"].close()
                log.warning("Not reading commit %d: log file is %d bytes", version, obj["ContentLength"])
                raise CommitTooLarge(version)
            body = obj["Body"].read().decode("utf-8")
            return [json.loads(line) for line in body.splitlines() if line.strip()]
        except CommitTooLarge:
            raise
        except Exception as e:
            if is_s3_unreachable(e):
                raise  # not an empty commit, and the next one would wait just as long
            return []

    def _get_checkpoint_version(self, s3) -> Optional[int]:
        """The version in _last_checkpoint, or None if it is missing or not valid.

        This is only a hint: the file can be out of date.
        """
        try:
            body = s3.get_object(
                Bucket=self.bucket,
                Key=f"{self._log_prefix}_last_checkpoint",
            )["Body"].read(MAX_POINTER_BYTES)
            version = json.loads(body).get("version")
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            return None
        # type() rather than isinstance(), because True is an int. Longer numbers do not fit a file name
        return version if type(version) is int and 0 <= version < 10**20 else None

    def _list_checkpoints(self, s3, first: int, last: int, max_objects: int) -> tuple[list[int], int, bool]:
        """Find complete checkpoints from version first to last.

        Returns their versions, the number of objects listed, and whether max_objects cut the listing short.
        """
        complete: set[int] = set()
        parts_found: dict[tuple[int, int], set[int]] = {}
        listed = 0
        # StartAfter is exclusive; the bare version sorts before all files of that version
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self._log_prefix, StartAfter=f"{self._log_prefix}{first:020d}",
        ):
            for obj in page.get("Contents", []):
                fname = obj["Key"][len(self._log_prefix):]
                # Keys are sorted: next come later versions, then _last_checkpoint and _sidecars/
                if fname[:20] > f"{last:020d}":
                    return sorted(complete), listed, False
                if listed >= max_objects:
                    return sorted(complete), listed, True
                listed += 1
                match = CHECKPOINT_FILE.fullmatch(fname)
                if not match:
                    continue
                version = int(match["version"])
                if match["parts"] is None:
                    complete.add(version)
                    continue
                part, parts = int(match["part"]), int(match["parts"])
                if 1 <= part <= parts:
                    found = parts_found.setdefault((version, parts), set())
                    found.add(part)
                    if len(found) == parts:
                        complete.add(version)
        return sorted(complete), listed, False

    def _find_last_checkpoint(self, s3, current_version: int) -> tuple[Optional[int], bool]:
        """Return the last checkpoint's version (None if there is none) and whether that is certain."""
        pointer = self._get_checkpoint_version(s3)
        first = pointer if pointer is not None and pointer <= current_version else 0
        found, listed, truncated = self._list_checkpoints(s3, first, current_version, MAX_LOG_OBJECTS)
        if not found and not truncated and first > 0:
            # The checkpoint that _last_checkpoint names is gone, so look for an older one
            found, _, truncated = self._list_checkpoints(s3, 0, first - 1, MAX_LOG_OBJECTS - listed)
        if truncated:
            return None, False  # there may be a newer checkpoint than those found
        return (found[-1] if found else None), True

    def _checkpoint_health(self, s3, current_version: int, configuration: Optional[dict]) -> dict:
        """The checkpoint fields of the health API."""
        try:
            last, known = self._find_last_checkpoint(s3, current_version)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            # Such as a refused listing, which does not mean that there is no checkpoint
            log.warning("Could not look for checkpoints: %s", e)
            last, known = None, False
        if not known:
            since = None
        elif last is None:
            since = current_version + 1  # every commit, as versions start at 0
        else:
            since = current_version - last
        return {
            "last_checkpoint_version": last,
            "versions_since_checkpoint": since,
            "checkpoint_interval": _checkpoint_interval(configuration),
            "checkpoint_known": known,
        }

    def _findings(
        self, version: int, checkpoint: dict, configuration: Optional[dict], partition_columns: list[str],
        partitions: Optional[list[findings.Partition]], history: list[dict],
    ) -> dict:
        """The findings fields of the health API, from data that is already loaded."""
        return findings.evaluate(findings.TableState(
            path=self.path,
            current_version=version,
            now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
            configuration=configuration,
            partition_columns=partition_columns,
            partitions=partitions,
            commits=[_finding_commit(entry) for entry in history],
            versions_since_checkpoint=checkpoint["versions_since_checkpoint"],
            checkpoint_interval=checkpoint["checkpoint_interval"],
            has_checkpoint=checkpoint["last_checkpoint_version"] is not None,
        ))

    def _list_log_versions(self, s3, from_version: int, max_results: int = 500) -> list[int]:
        """List _delta_log/*.json version numbers at or after from_version."""
        # StartAfter is exclusive. Without the .json suffix this sorts before from_version's own file
        start_after = f"{self._log_prefix}{from_version:020d}"
        versions: list[int] = []
        pag = s3.get_paginator("list_objects_v2")
        for page in pag.paginate(
            Bucket=self.bucket,
            Prefix=self._log_prefix,
            StartAfter=start_after,
            PaginationConfig={"MaxItems": MAX_LOG_OBJECTS},
        ):
            for obj in page.get("Contents", []):
                fname = obj["Key"].split("/")[-1]
                # Only match exactly 20-digit version .json files
                if len(fname) == 25 and fname.endswith(".json") and fname[:20].isdigit():
                    v = int(fname[:20])
                    if v >= from_version:
                        versions.append(v)
                        if len(versions) >= max_results:
                            return sorted(versions)
        return sorted(versions)

    def _current_version_from_s3(self, s3) -> int:
        cp = self._get_checkpoint_version(s3)
        # List log files from near the checkpoint to find the latest commit
        start = max(0, (cp or 0))
        versions = self._list_log_versions(s3, from_version=start, max_results=MAX_LOG_OBJECTS)
        if versions:
            return versions[-1]
        if cp is not None:
            return cp
        raise RuntimeError("Cannot determine table version: no .json files in _delta_log/")

    def _find_metadata_from_s3(self, s3) -> dict:
        """Scan JSON log files to find the most recent metaData action.

        Raises CommitTooLarge rather than skip a commit that may hold newer metadata.
        """
        cp = self._get_checkpoint_version(s3)
        # Check recent files first (may contain schema change), then version 0 as fallback
        recent = self._list_log_versions(s3, from_version=max(0, (cp or 0)), max_results=100)
        check_versions = list(reversed(recent))
        if 0 not in recent:
            check_versions.append(0)

        for v in check_versions:
            for action in self._read_log_json(s3, v):
                if "metaData" in action:
                    return action["metaData"]
        return {}

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------

    def get_info(self) -> dict:
        log.info("get_info: loading table")
        try:
            dt = self._load()
            meta = dt.metadata()
            num_files = len(dt.file_uris())
            total_bytes = None
            avg_bytes = None
            total_rows = None
            try:
                actions = self._add_actions(dt)
                sizes = [s for s in actions.get("size_bytes", []) if s]
                total_bytes = sum(sizes) or None
                avg_bytes = round(total_bytes / len(sizes)) if sizes and total_bytes else None
                total_rows = _total_rows(actions)
            except Exception as e:
                log.warning("Could not read add actions: %s", e)
            return {
                "path": self.path,
                "version": dt.version(),
                "name": meta.name or self.path.rstrip("/").split("/")[-1],
                "description": meta.description,
                "partition_columns": meta.partition_columns,
                "num_files": num_files,
                "total_size_bytes": total_bytes,
                "avg_file_size_bytes": avg_bytes,
                "total_rows": total_rows,
                "created_time": meta.created_time,
                "configuration": meta.configuration or {},
            }
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)

        # S3 fallback: read metadata from JSON log files (no parquet involved)
        s3 = self._s3()
        current_version = self._current_version_from_s3(s3)
        meta = self._find_metadata_from_s3(s3)

        partition_columns = meta.get("partitionColumns", [])
        table_name = meta.get("name") or self.path.rstrip("/").split("/")[-1]
        configuration = meta.get("configuration") or {}
        created_time = meta.get("createdTime")

        return {
            "path": self.path,
            "version": current_version,
            "name": table_name,
            "description": None,
            "partition_columns": partition_columns,
            "num_files": None,       # not derivable without checkpoint parquet
            "total_size_bytes": None,
            "avg_file_size_bytes": None,
            "total_rows": None,
            "created_time": created_time,
            "configuration": configuration,
        }

    def get_history(self, limit: int = 100) -> list[dict]:
        log.info("get_history: limit=%d", limit)
        try:
            dt = self._load()
            raw = dt.history(limit=limit)
            result = []
            for entry in raw:
                params = entry.get("operationParameters", {}) or {}
                result.append({
                    "version": entry.get("version"),
                    "timestamp": entry.get("timestamp"),
                    "operation": entry.get("operation", "UNKNOWN"),
                    "user": (
                        entry.get("userName")
                        or entry.get("userMetadata")
                        or entry.get("engineInfo")
                        or "unknown"
                    ),
                    **_commit_metrics(entry),
                    "parameters": {k: str(v) for k, v in params.items()},
                })
            log.info("get_history: returned %d commits", len(result))
            return result
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)

        # S3 fallback: read commit history from individual .json log files
        s3 = self._s3()
        current_version = self._current_version_from_s3(s3)
        start_from = max(0, current_version - limit)
        versions = self._list_log_versions(s3, from_version=start_from, max_results=limit + 50)
        recent_versions = sorted(versions)[-limit:]

        result = []
        for v in reversed(recent_versions):
            try:
                actions = self._read_log_json(s3, v)
            except CommitTooLarge:
                result.append(_unread_commit(v))
                continue
            ci = next((a.get("commitInfo") for a in actions if "commitInfo" in a), None)
            if not ci:
                continue
            params = ci.get("operationParameters", {}) or {}
            result.append({
                "version": v,
                "timestamp": ci.get("timestamp"),
                "operation": ci.get("operation", "UNKNOWN"),
                "user": (
                    ci.get("userName")
                    or ci.get("userMetadata")
                    or ci.get("engineInfo")
                    or "unknown"
                ),
                **_commit_metrics(ci),
                "parameters": {k: str(v) for k, v in params.items()},
            })
        log.info("get_history: S3 fallback returned %d commits", len(result))
        return result

    def get_schema(self) -> list[dict]:
        log.info("get_schema: loading")
        try:
            dt = self._load()
            return _schema_fields(json.loads(dt.schema().to_json()))
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)

        # S3 fallback: extract schemaString from metaData action
        s3 = self._s3()
        meta = self._find_metadata_from_s3(s3)
        schema_str = meta.get("schemaString", "{}")
        try:
            schema_json = json.loads(schema_str)
        except Exception:
            return []
        return _schema_fields(schema_json)

    def get_files(self) -> dict:
        log.info("get_files: reading add actions")
        try:
            dt = self._load()
        except Exception as e:
            if _is_unknown_type_error(e):
                log.warning("get_files: file stats unavailable: %s", e)
                return {
                    "files": [], "total": None, "size_buckets": {},
                    "error": "A column has a type LakeScope does not know — file stats unavailable for this table",
                }
            if _is_checkpoint_error(e):
                log.warning("get_files: checkpoint too large to read — file stats unavailable: %s", e)
                return {
                    "files": [], "total": None, "size_buckets": {},
                    "error": "Checkpoint parquet too large — file stats unavailable for this table",
                }
            raise

        try:
            actions = self._add_actions(dt)
        except Exception as e:
            log.exception("get_files: add actions failed")
            return {"files": [], "total": 0, "size_buckets": {},
                    "error": "Could not read file stats. See the backend log for details."}

        paths = actions.get("path", [])
        sizes = actions.get("size_bytes", [])
        mod_times = actions.get("modification_time", [])
        num_records = actions.get("num_records", [None] * len(paths))

        buckets = {"<1MB": 0, "1-10MB": 0, "10-64MB": 0, "64-128MB": 0, ">128MB": 0}
        files_sample = []
        for i, path in enumerate(paths):
            sz = sizes[i] if i < len(sizes) else 0
            mb = (sz or 0) / 1_048_576
            if mb < 1:
                buckets["<1MB"] += 1
            elif mb < 10:
                buckets["1-10MB"] += 1
            elif mb < 64:
                buckets["10-64MB"] += 1
            elif mb < 128:
                buckets["64-128MB"] += 1
            else:
                buckets[">128MB"] += 1
            if i < 500:
                files_sample.append({
                    "path": path,
                    "size_bytes": sz,
                    "modification_time": _iso_utc(mod_times[i]) if i < len(mod_times) else None,
                    "num_records": num_records[i] if num_records and i < len(num_records) else None,
                })

        log.info("get_files: %d total files, returning %d sample", len(paths), len(files_sample))
        return {"files": files_sample, "total": len(paths), "size_buckets": buckets}

    def get_health(self) -> dict:
        log.info("get_health: loading")
        try:
            dt = self._load()
            version = dt.version()
            history = list(dt.history(limit=MAX_HEALTH_COMMITS))  # read twice below
            metadata = dt.metadata()
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)
            return self._get_health_from_s3()

        last_vacuum = None
        last_optimize = None
        last_schema_change = None
        for entry in history:
            op = entry.get("operation", "")
            if last_vacuum is None and "VACUUM" in op:
                last_vacuum = entry
            if last_optimize is None and op in ("OPTIMIZE", "REORG"):
                last_optimize = entry
            if last_schema_change is None and op in ("ADD COLUMNS", "REPLACE COLUMNS", "CHANGE COLUMN"):
                last_schema_change = entry
            if last_vacuum and last_optimize and last_schema_change:
                break

        configuration = metadata.configuration or {}
        checkpoint = self._checkpoint_health(self._s3(), version, configuration)
        return {
            "current_version": version,
            **checkpoint,
            **self._findings(version, checkpoint, configuration, metadata.partition_columns,
                             self._partitions(dt), history),
            "commits_searched": MAX_HEALTH_COMMITS,
            "commits_skipped": 0,
            "last_vacuum": _fmt_health_entry(last_vacuum),
            "last_optimize": _fmt_health_entry(last_optimize),
            "last_schema_change": _fmt_health_entry(last_schema_change),
        }

    def _get_health_from_s3(self) -> dict:
        s3 = self._s3()
        current_version = self._current_version_from_s3(s3)

        # Search only the newest commits; each one costs an S3 request
        versions = self._list_log_versions(
            s3,
            from_version=max(0, current_version - MAX_HEALTH_COMMITS + 1),
            max_results=MAX_HEALTH_COMMITS,
        )
        last_vacuum = None
        last_optimize = None
        last_schema_change = None
        metadata = None
        commits_skipped = 0
        history = []

        for v in reversed(versions):
            try:
                actions = self._read_log_json(s3, v)
            except CommitTooLarge:
                commits_skipped += 1
                continue
            if metadata is None:
                metadata = next((a["metaData"] for a in actions if "metaData" in a), None)
            ci = next((a.get("commitInfo") for a in actions if "commitInfo" in a), None)
            if not ci:
                continue
            op = ci.get("operation", "")
            entry = {
                "version": v,
                "timestamp": ci.get("timestamp"),
                "operation": op,
                "operationMetrics": ci.get("operationMetrics") or {},
                "operationParameters": ci.get("operationParameters") or {},
            }
            history.append(entry)
            if last_vacuum is None and "VACUUM" in op:
                last_vacuum = entry
            if last_optimize is None and op in ("OPTIMIZE", "REORG"):
                last_optimize = entry
            if last_schema_change is None and op in ("ADD COLUMNS", "REPLACE COLUMNS", "CHANGE COLUMN"):
                last_schema_change = entry
            if last_vacuum and last_optimize and last_schema_change:
                break

        if metadata is None and 0 not in versions:
            # Not changed by the commits searched, so use the metadata the table was created with
            try:
                metadata = next((a["metaData"] for a in self._read_log_json(s3, 0) if "metaData" in a), None)
            except CommitTooLarge:
                pass  # the checkpoint interval has a default, and the vacuum rule is not evaluated

        configuration = None if metadata is None else metadata.get("configuration") or {}
        checkpoint = self._checkpoint_health(s3, current_version, configuration)
        return {
            "current_version": current_version,
            **checkpoint,
            **self._findings(current_version, checkpoint, configuration,
                             (metadata or {}).get("partitionColumns") or [], None, history),
            "commits_searched": MAX_HEALTH_COMMITS,
            "commits_skipped": commits_skipped,
            "last_vacuum": _fmt_health_entry(last_vacuum),
            "last_optimize": _fmt_health_entry(last_optimize),
            "last_schema_change": _fmt_health_entry(last_schema_change),
        }


def _unread_commit(version: int) -> dict:
    """History entry for a commit whose log file is too large to read."""
    return {
        "version": version,
        "timestamp": None,
        "operation": "NOT READ",
        "user": "unknown",
        "num_added_files": None,
        "num_removed_files": None,
        "num_output_rows": None,
        "num_deleted_rows": None,
        "execution_time_ms": None,
        "size_bytes": None,
        "parameters": {"note": "Commit file is too large to read"},
    }


def _finding_commit(entry: dict) -> findings.Commit:
    operation = entry.get("operation") or ""
    return findings.Commit(
        version=entry.get("version"),
        timestamp=entry.get("timestamp"),
        operation=operation,
        removed_files=findings.removed_files(
            operation, entry.get("operationParameters") or {}, _commit_metrics(entry)["num_removed_files"],
        ),
    )


def _fmt_health_entry(h: Optional[dict]) -> Optional[dict]:
    if not h:
        return None
    return {
        "version": h.get("version"),
        "timestamp": h.get("timestamp"),
        "operation": h.get("operation"),
        "metrics": h.get("operationMetrics") or {},
    }
