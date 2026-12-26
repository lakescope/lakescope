import json
import boto3
import os
import re
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from itertools import chain, islice
from botocore.config import Config as BotoConfig
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import ClientError, ConnectTimeoutError, HTTPClientError, ReadTimeoutError
from datetime import datetime, timezone
from deltalake import DeltaTable
from typing import Any, Optional
import logging

from lakescope import findings, logs
from lakescope.local_paths import LocalLogClient, file_tag, is_local
from lakescope.snapshots import Once, SharedList, SnapshotStore

log = logging.getLogger("delta_reader")

# Limits on the work a single request can cause
MAX_HISTORY_COMMITS = 1000              # newest commits kept with a loaded table
MAX_HEALTH_COMMITS = 1000               # newest commits searched for vacuum/optimize/schema changes
MAX_LOG_OBJECTS = 20_000                # objects listed under _delta_log/
MAX_LOG_FILE_BYTES = 64 * 1024 * 1024   # how much of one JSON commit file is read
MAX_POINTER_BYTES = 1024 * 1024         # size of _last_checkpoint, normally well under 1 KB

HISTORY_READS = 32                      # commits read at the same time
LOG_CHUNK_BYTES = 1024 * 1024           # how much of a commit file to read at once when looking for commitInfo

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


_sessions: dict[Optional[str], tuple[tuple, boto3.Session]] = {}
_sessions_lock = threading.Lock()


def _profile_credentials(profile: Optional[str]):
    """The credentials of a profile, or None if there are none.

    The session is kept, because a new one gets new temporary credentials for a role every time. It renews
    them itself when they expire. It does not notice edits to the AWS files, so those lead to a new session.
    """
    files = [os.path.expanduser(os.getenv(name) or default) for name, default in (
        ("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials"), ("AWS_CONFIG_FILE", "~/.aws/config"),
    )]
    state = tuple((path, file_tag(path)) for path in files)
    with _sessions_lock:
        kept_state, session = _sessions.get(profile, (None, None))
        if session is None or kept_state != state:
            session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        creds = session.get_credentials()
        if creds is None:
            _sessions.pop(profile, None)  # look again next time
            return None
        _sessions[profile] = (state, session)
        return creds.get_frozen_credentials()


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
    frozen = _profile_credentials(profile)
    if frozen is None:
        raise NoCredentials(
            "No AWS credentials found. Set AWS_PROFILE, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, "
            "and start LakeScope again"
        )
    logs.hide(frozen.access_key, frozen.secret_key, frozen.token)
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
        or _is_empty_checkpoint_error(e)
        or _is_path_error(e)
        # delta-rs refuses the whole table if one column has a type it does not know
        or _is_unknown_type_error(e)
    )


def _is_empty_checkpoint_error(e: Exception) -> bool:
    """Whether a checkpoint is empty, missing or shorter than 8 bytes. These errors do not name Parquet."""
    msg = str(e).lower()
    return "invalid checkpoint" in msg or "less than footer" in msg


def _is_path_error(e: Exception) -> bool:
    """Whether delta-rs does not accept the table's path, such as one with a line break."""
    return "error parsing path" in str(e).lower()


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


# The columns of the live files that the endpoints use, next to the partition values. The others, such as the
# smallest and largest value of every column, would take most of the memory.
FILE_COLUMNS = {"path", "size_bytes", "modification_time", "num_records", "deletion_vector.cardinality"}


# Marks a history entry of a commit that is too large to read. Not text, so no commitInfo can contain it
_TOO_LARGE = object()


def _lines(body: Any, limit: int) -> Iterator[bytes]:
    """The complete lines in the first limit bytes of a commit file, read only as far as needed."""
    line: list[bytes] = []  # the parts of the current line, joined once, as it can be long
    left = limit
    while left > 0 and (chunk := body.read(min(LOG_CHUNK_BYTES, left))):
        left -= len(chunk)
        first, *others = chunk.split(b"\n")
        line.append(first)
        for start in others:
            yield b"".join(line)
            line = [start]
    if left > 0:  # otherwise the line may go on
        yield b"".join(line)


def _is_panic(e: BaseException) -> bool:
    """Whether e is a panic in delta-rs. Those derive from BaseException and have no importable class."""
    return type(e).__name__ == "PanicException"


def _read_files(table: DeltaTable) -> Any:
    """The live files as an Arrow table, or the error. Makes no S3 requests."""
    try:
        files = table.get_add_actions(flatten=True)
        return files.select([c for c in files.column_names if c in FILE_COLUMNS or c.startswith("partition.")])
    except BaseException as e:
        if not isinstance(e, Exception) and not _is_panic(e):
            raise
        return e  # the version, schema and history can still be shown


@dataclass(frozen=True)
class TableSnapshot:
    """One version of a table, read through delta-rs. Requests share it, so nothing in it changes.

    delta-rs updates a DeltaTable in place. Everything the endpoints need is therefore taken out of it when
    the snapshot is made, and only DeltaReader._update uses the DeltaTable itself.
    """

    version: int
    metadata: Any
    schema_json: str
    num_files: int
    files: Any                  # Arrow table with FILE_COLUMNS and the partition values, or the error
    commits: SharedList[dict]   # newest first, see DeltaReader._read_history
    # For looking for new commits later
    table: DeltaTable
    commit_tag: Optional[str]   # identifies the commit file of this version, None if unknown
    credentials: Optional[dict] = field(repr=False)  # never in a log message


class LogSnapshot:
    """One version of a table, read from its JSON log because delta-rs cannot load it."""

    def __init__(self, reader: "DeltaReader", reason: Exception):
        self.reason = reason
        self.s3 = reader._s3()
        self._reader = reader
        self._version = Once(lambda: reader._current_version_from_s3(self.s3))
        self._metadata = Once(lambda: reader._find_metadata(self))
        self._commits: dict[int, LogCommit] = {}
        self._lock = threading.Lock()

    @property
    def version(self) -> int:
        return self._version.get()

    @property
    def metadata(self) -> dict:
        return self._metadata.get()

    def versions(self, from_version: int, max_results: int) -> list[int]:
        """The commits in the log from from_version up to this snapshot's version."""
        found = self._reader._list_log_versions(self.s3, from_version=from_version, max_results=max_results)
        return [v for v in found if v <= self.version]

    def commit(self, version: int) -> "LogCommit":
        """What a commit says about itself and the table. Raises CommitTooLarge if it cannot be read."""
        # Requests need mostly the same commits, so waiting for each other costs less than reading them twice
        with self._lock:
            if version not in self._commits:
                self._commits[version] = self._read(version)
            commit = self._commits[version]
        if commit.too_large:
            raise CommitTooLarge(version)
        return commit

    def _read(self, version: int) -> "LogCommit":
        try:
            actions = self._reader._read_log_json(self.s3, version)
        except CommitTooLarge:
            return LogCommit(too_large=True)
        # The rest, such as the list of files, can be large and is not needed
        return LogCommit(
            info=next((a["commitInfo"] for a in actions if "commitInfo" in a), None),
            metadata=next((a["metaData"] for a in actions if "metaData" in a), None),
        )


@dataclass(frozen=True)
class LogCommit:
    info: Optional[dict] = None
    metadata: Optional[dict] = None
    too_large: bool = False


class DeltaReader:
    """Reads one table: an s3:// URI, or an absolute local path that the caller has checked.

    With a store, readers of the same table share what they load. Without one, every call loads the table.
    """

    def __init__(
        self, path: str, profile: Optional[str], region: Optional[str], store: Optional[SnapshotStore] = None,
    ):
        self.path = path.rstrip("/")
        self.profile = profile or None
        self.is_local = is_local(path)
        self._region = region
        self._store = store if store is not None and store.max_tables > 0 else None
        self._pinned: Optional[TableSnapshot | LogSnapshot] = None
        if self.is_local:
            self.bucket = ""
            self._log_prefix = f"{self.path}/_delta_log/"
            return
        self.bucket = path.replace("s3://", "").split("/")[0]

        # Derive S3 prefixes
        without_scheme = self.path.replace("s3://", "")
        key_part = without_scheme.split("/", 1)[1] if "/" in without_scheme else ""
        self._log_prefix = f"{key_part}/_delta_log/".lstrip("/")  # a table can be at the bucket root

    @cached_property
    def region(self) -> str:
        """Looked up only when S3 is read, because finding it can take a request."""
        region = self._region or _auto_region(self.bucket, self.profile)
        log.info("Using region: %s", region)
        return region

    @cached_property
    def _credentials(self) -> Optional[dict]:
        return None if self.is_local else _resolve_storage_options(self.profile, self.region)

    # -------------------------------------------------------------------------
    # Snapshots: what the endpoints read, shared between requests
    # -------------------------------------------------------------------------

    @contextmanager
    def _open(self) -> Iterator[TableSnapshot | LogSnapshot]:
        """The table's snapshot. If using it fails, the next request loads the table again."""
        if self._pinned is not None:
            snapshot = self._pinned
        else:
            snapshot = self._take() if self._store is None else self._store.get(self.path, self._refresh)
        try:
            yield snapshot
        except CommitTooLarge:
            raise  # loading again would not help
        except BaseException as e:
            # A timeout says nothing about the loaded table, unless its history is now incomplete
            intact = isinstance(snapshot, TableSnapshot) and not snapshot.commits.failed
            if not (intact and is_s3_unreachable(e)):
                self._discard(snapshot)
            raise

    @contextmanager
    def one_version(self) -> Iterator[int]:
        """Within this block, everything this reader returns is about the same version of the table.

        Only for a reader that a single thread uses.
        """
        with self._open() as snapshot:
            self._pinned = snapshot
            try:
                yield snapshot.version
            finally:
                self._pinned = None

    def _discard(self, snapshot: TableSnapshot | LogSnapshot) -> None:
        if self._store is not None:
            self._store.discard(self.path, snapshot)

    def _refresh(self, previous: TableSnapshot | LogSnapshot | None) -> TableSnapshot | LogSnapshot:
        if isinstance(previous, TableSnapshot):
            updated = self._update(previous)
            if updated is not None:
                return updated
        return self._take()

    def _take(self) -> TableSnapshot | LogSnapshot:
        """Load the whole table."""
        log.info("Loading table")
        try:
            tags, table = self._load()
            return self._snapshot(table, tags.get(table.version()))
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)
            return LogSnapshot(self, e)

    def _update(self, previous: TableSnapshot) -> Optional[TableSnapshot]:
        """Bring a snapshot up to date by reading only the new commits, or return None if that is not possible."""
        if previous.commit_tag is None or previous.credentials != self._credentials:
            return None
        try:
            tags = self._list_commits(self._s3(), previous.version, MAX_LOG_OBJECTS)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            log.warning("Could not look for new commits, loading the table again: %s", e)
            return None
        if tags.get(previous.version) != previous.commit_tag:
            # delta-rs would not notice, and would add the commits of the new table to the files of the old one
            log.info("The table was replaced, loading it again")
            return None
        latest = max(tags)
        if latest == previous.version:
            return previous
        table = previous.table
        try:
            table.update_incremental()
            if table.version() < latest:
                return None
            return self._snapshot(table, tags.get(table.version()), previous)
        except BaseException as e:
            if not isinstance(e, Exception) and not _is_panic(e):
                raise
            log.warning("Could not read the new commits, loading the table again: %s", e)
            return None

    def _snapshot(
        self, table: DeltaTable, commit_tag: Optional[str], previous: Optional[TableSnapshot] = None,
    ) -> TableSnapshot:
        version = table.version()
        files = _read_files(table)
        known = previous.commits.all_if_read() if previous is not None else None
        limit = MAX_HISTORY_COMMITS if known is None else min(version - previous.version, MAX_HISTORY_COMMITS)
        return TableSnapshot(
            version=version,
            metadata=table.metadata(),
            schema_json=table.schema().to_json(),
            num_files=len(table.file_uris()) if isinstance(files, BaseException) else files.num_rows,
            files=files,
            commits=SharedList(chain(self._read_history(version, limit), known or []), MAX_HISTORY_COMMITS),
            table=table,
            commit_tag=commit_tag,
            credentials=self._credentials,
        )

    def _read_history(self, version: int, limit: int) -> Iterator[dict]:
        """The commitInfo and version of the newest commits up to version, newest first.

        A commit that has no commitInfo is returned with only its version, and one that is too large to read
        with _TOO_LARGE. DeltaTable.history() is not used,
        because it leaves such a commit out and then gives every older commit a wrong version.
        """
        s3 = self._s3(connections=HISTORY_READS)
        first = max(0, version - limit + 1)
        found = [v for v in self._list_commits(s3, first, limit) if v <= version]
        if not found:
            return
        # If the listing stopped at its limit, the commits after it are there too: only old ones are cleaned up
        versions = sorted({*found, *range(max(found) + 1, version + 1)}, reverse=True)
        for start in range(0, len(versions), HISTORY_READS):
            batch = versions[start:start + HISTORY_READS]
            with ThreadPoolExecutor(len(batch)) as pool:
                reads = [pool.submit(self._read_commit_info, s3, v) for v in batch]
            for v, read in zip(batch, reads):
                try:
                    info = read.result()
                except FileNotFoundError:
                    continue  # cleaned up, so no longer part of the history
                except CommitTooLarge:
                    info = {_TOO_LARGE: True}
                yield {**info, "version": v}

    def _read_commit_info(self, s3, version: int) -> dict:
        """The commitInfo of a commit, or {} if it has none. Raises FileNotFoundError if there is no such commit.

        Reads only as far as needed. Raises CommitTooLarge if commitInfo is not in the first MAX_LOG_FILE_BYTES.
        """
        key = f"{self._log_prefix}{version:020d}.json"
        try:
            obj = s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise FileNotFoundError(key) from e
            raise
        with closing(obj["Body"]) as body:
            for line in _lines(body, MAX_LOG_FILE_BYTES + 1):  # one more, to tell a file of exactly this size
                if b'"commitInfo"' in line:
                    info = json.loads(line).get("commitInfo")
                    if isinstance(info, dict):
                        return info
        if obj["ContentLength"] > MAX_LOG_FILE_BYTES:
            log.warning("Commit %d has no commitInfo in its first %d bytes", version, MAX_LOG_FILE_BYTES)
            raise CommitTooLarge(version)
        return {}

    def _load(self) -> tuple[dict[int, Optional[str]], DeltaTable]:
        """The tags of the newest commits, if they will be needed, and the table."""
        if self.is_local:
            return self._tags(), DeltaTable(self.path)
        try:
            DeltaTable.is_deltatable(self.path, storage_options=self._credentials | DELTA_PROBE_OPTIONS)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            # Anything else is reported by the actual read below
        return self._tags(), DeltaTable(self.path, storage_options=self._credentials | DELTA_READ_OPTIONS)

    def _tags(self) -> dict[int, Optional[str]]:
        """The tags of the commits since the last checkpoint.

        Read before the table, so that a table replaced while it loads is noticed the next time.
        """
        if self._store is None:
            return {}
        try:
            s3 = self._s3()
            return self._list_commits(s3, self._get_checkpoint_version(s3) or 0, MAX_LOG_OBJECTS)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            log.warning("Could not list the commits: %s", e)
            return {}

    def _add_actions(self, snapshot: TableSnapshot) -> dict:
        if isinstance(snapshot.files, BaseException):
            raise snapshot.files
        return {name: snapshot.files.column(name).to_pylist() for name in snapshot.files.column_names}

    def _partitions(self, snapshot: TableSnapshot) -> Optional[list[findings.Partition]]:
        """The live files per partition, or None if they cannot be read. Makes no S3 requests."""
        try:
            files = snapshot.files
            if isinstance(files, BaseException):
                raise files
            columns = [files.column(f"partition.{name}").to_pylist() for name in snapshot.metadata.partition_columns]
            sizes = files.column("size_bytes").to_pylist()
            return findings.group_partitions(sizes, zip(*columns, strict=True) if columns else None)
        except BaseException as e:
            if not isinstance(e, Exception) and not _is_panic(e):
                raise
            log.warning("Could not read the files for the health rules: %s", e)
            return None

    # -------------------------------------------------------------------------
    # S3/boto3 fallback helpers (used when checkpoint parquet is unreadable)
    # -------------------------------------------------------------------------

    def _s3(self, connections: int = 10):
        if self.is_local:
            return LocalLogClient()
        opts = self._credentials
        return boto3.client(
            "s3",
            region_name=self.region,
            config=S3_CLIENT_CONFIG.merge(BotoConfig(max_pool_connections=connections)),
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
            body = obj["Body"].read()  # bytes, because splitting text would also split at U+2028 inside a value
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
        partitions: Optional[list[findings.Partition]], history: list[dict], quote_table: bool,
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
            quote_table=quote_table,
        ))

    def _list_log_versions(self, s3, from_version: int, max_results: int = 500) -> list[int]:
        """List _delta_log/*.json version numbers at or after from_version."""
        return sorted(self._list_commits(s3, from_version, max_results))

    def _list_commits(self, s3, from_version: int, max_results: int) -> dict[int, Optional[str]]:
        """The versions in the log at or after from_version, each with a tag that changes if its file is replaced."""
        # StartAfter is exclusive. Without the .json suffix this sorts before from_version's own file
        start_after = f"{self._log_prefix}{from_version:020d}"
        commits: dict[int, Optional[str]] = {}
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
                        commits[v] = obj.get("ETag")
                        if len(commits) >= max_results:
                            return commits
        return commits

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

    def _find_metadata(self, snapshot: LogSnapshot) -> dict:
        """Scan JSON log files to find the most recent metaData action.

        Raises CommitTooLarge rather than skip a commit that may hold newer metadata.
        """
        cp = self._get_checkpoint_version(snapshot.s3)
        # Check recent files first (may contain schema change), then version 0 as fallback
        recent = snapshot.versions(from_version=max(0, (cp or 0)), max_results=100)
        check_versions = list(reversed(recent))
        if 0 not in recent:
            check_versions.append(0)

        for v in check_versions:
            metadata = snapshot.commit(v).metadata
            if metadata is not None:
                return metadata
        return {}

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------

    def get_info(self) -> dict:
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._info_from_log(snapshot)
            return self._info(snapshot)

    def _info(self, snapshot: TableSnapshot) -> dict:
        meta = snapshot.metadata
        total_bytes = None
        avg_bytes = None
        total_rows = None
        try:
            actions = self._add_actions(snapshot)
            sizes = actions.get("size_bytes", [])
            if sizes and None not in sizes:  # 0 bytes is a known size
                total_bytes = sum(sizes)
                avg_bytes = round(total_bytes / len(sizes))
            total_rows = _total_rows(actions)
        except Exception as e:
            log.warning("Could not read add actions: %s", e)
        return {
            "path": self.path,
            "version": snapshot.version,
            "name": meta.name or self.path.rstrip("/").split("/")[-1],
            "description": meta.description,
            "partition_columns": meta.partition_columns,
            "num_files": snapshot.num_files,
            "total_size_bytes": total_bytes,
            "avg_file_size_bytes": avg_bytes,
            "total_rows": total_rows,
            "created_time": meta.created_time,
            "configuration": meta.configuration or {},
        }

    def _info_from_log(self, snapshot: LogSnapshot) -> dict:
        """The fields that the metadata in the JSON log gives (no parquet involved)."""
        current_version = snapshot.version
        meta = snapshot.metadata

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
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._history_from_log(snapshot, limit)
            return [
                _unread_commit(entry["version"]) if _TOO_LARGE in entry else _history_entry(entry)
                for entry in snapshot.commits.first(limit)
            ]

    def _history_from_log(self, snapshot: LogSnapshot, limit: int) -> list[dict]:
        """Read commit history from individual .json log files."""
        current_version = snapshot.version
        start_from = max(0, current_version - limit)
        versions = snapshot.versions(from_version=start_from, max_results=limit + 50)
        recent_versions = sorted(versions)[-limit:]

        result = []
        for v in reversed(recent_versions):
            try:
                ci = snapshot.commit(v).info
            except CommitTooLarge:
                result.append(_unread_commit(v))
                continue
            result.append(_history_entry({**(ci or {}), "version": v}))
        log.info("get_history: S3 fallback returned %d commits", len(result))
        return result

    def get_schema(self) -> list[dict]:
        with self._open() as snapshot:
            if isinstance(snapshot, TableSnapshot):
                return _schema_fields(json.loads(snapshot.schema_json))
            schema_str = snapshot.metadata.get("schemaString", "{}")
        try:
            schema_json = json.loads(schema_str)
        except Exception:
            return []
        return _schema_fields(schema_json)

    def get_files(self) -> dict:
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._no_files(snapshot.reason)
            return self._files(snapshot)

    def _no_files(self, reason: Exception) -> dict:
        if _is_unknown_type_error(reason):
            error = "A column has a type LakeScope does not know — file stats unavailable for this table"
        elif _is_path_error(reason):
            error = "The table's path has an unusual character — file stats unavailable for this table"
        elif _is_empty_checkpoint_error(reason):
            error = "The checkpoint is empty or damaged — file stats unavailable for this table"
        else:
            error = "Checkpoint parquet too large — file stats unavailable for this table"
        log.warning("get_files: file stats unavailable: %s", reason)
        return {"files": [], "total": None, "size_buckets": {}, "error": error}

    def _files(self, snapshot: TableSnapshot) -> dict:
        try:
            actions = self._add_actions(snapshot)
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

    def get_health(self, quote_table: bool = True) -> dict:
        """With quote_table=False, explanations leave out column names and partition values."""
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._health_from_log(snapshot, quote_table)
            return self._health(snapshot, snapshot.commits.first(MAX_HEALTH_COMMITS), quote_table)

    def _health(self, snapshot: TableSnapshot, history: list[dict], quote_table: bool) -> dict:
        version = snapshot.version
        metadata = snapshot.metadata
        last_vacuum = None
        last_optimize = None
        last_schema_change = None
        commits_without_info = 0
        commits_skipped = 0
        for entry in history:
            if _TOO_LARGE in entry:
                commits_skipped += 1
                continue
            op = entry.get("operation") or ""
            if not op:
                commits_without_info += 1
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
                             self._partitions(snapshot), [e for e in history if _TOO_LARGE not in e], quote_table),
            "commits_searched": MAX_HEALTH_COMMITS,
            "commits_skipped": commits_skipped,
            "commits_without_info": commits_without_info,
            "last_vacuum": _fmt_health_entry(last_vacuum),
            "last_optimize": _fmt_health_entry(last_optimize),
            "last_schema_change": _fmt_health_entry(last_schema_change),
        }

    def _health_from_log(self, snapshot: LogSnapshot, quote_table: bool) -> dict:
        s3 = snapshot.s3
        current_version = snapshot.version

        # Search only the newest commits; each one costs an S3 request
        versions = snapshot.versions(
            from_version=max(0, current_version - MAX_HEALTH_COMMITS + 1),
            max_results=MAX_HEALTH_COMMITS,
        )
        last_vacuum = None
        last_optimize = None
        last_schema_change = None
        metadata = None
        commits_skipped = 0
        commits_without_info = 0
        history = []

        for v in reversed(versions):
            try:
                commit = snapshot.commit(v)
            except CommitTooLarge:
                commits_skipped += 1
                continue
            if metadata is None:
                metadata = commit.metadata
            ci = commit.info or {}
            op = ci.get("operation") or ""
            if not op:
                commits_without_info += 1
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
                metadata = snapshot.commit(0).metadata
            except CommitTooLarge:
                pass  # the checkpoint interval has a default, and the vacuum rule is not evaluated

        configuration = None if metadata is None else metadata.get("configuration") or {}
        checkpoint = self._checkpoint_health(s3, current_version, configuration)
        return {
            "current_version": current_version,
            **checkpoint,
            **self._findings(current_version, checkpoint, configuration,
                             (metadata or {}).get("partitionColumns") or [], None, history, quote_table),
            "commits_searched": MAX_HEALTH_COMMITS,
            "commits_skipped": commits_skipped,
            "commits_without_info": commits_without_info,
            "last_vacuum": _fmt_health_entry(last_vacuum),
            "last_optimize": _fmt_health_entry(last_optimize),
            "last_schema_change": _fmt_health_entry(last_schema_change),
        }


def _history_entry(commit: dict) -> dict:
    """A commit for the history API, from its commitInfo and version."""
    if commit.keys() == {"version"}:
        params = {"note": "The log has no information about this commit"}
    else:
        params = commit.get("operationParameters") or {}
    return {
        "version": commit.get("version"),
        "timestamp": commit.get("timestamp"),
        "operation": commit.get("operation") or "UNKNOWN",
        "user": (
            commit.get("userName")
            or commit.get("userMetadata")
            or commit.get("engineInfo")
            or "unknown"
        ),
        **_commit_metrics(commit),
        "parameters": {k: str(v) for k, v in params.items()},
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
