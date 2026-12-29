import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional
from weakref import WeakValueDictionary

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, ConnectTimeoutError, HTTPClientError, ReadTimeoutError
from botocore.exceptions import ConnectionError as BotoConnectionError
from deltalake import DeltaTable

from lakescope import findings, logs
from lakescope.findings import MB
from lakescope.local_paths import LocalLogClient, NotADeltaTable, file_tag, is_local
from lakescope.searches import RequestGone, SharedSearch, check_wanted, free_slot
from lakescope.snapshots import Once, SharedList, SnapshotStore

log = logging.getLogger("delta_reader")

# Limits on the work a single request can cause
MAX_HISTORY_COMMITS = 1000              # newest commits kept with a loaded table
MAX_HEALTH_COMMITS = 1000               # newest commits searched for vacuum/optimize/schema changes
MAX_METADATA_COMMITS = 10_000           # newest commits searched for the metadata if only the JSON log can be read
MAX_METADATA_SECONDS = 60               # the same as a time. The UI gives up after 120 seconds
MAX_LOG_OBJECTS = 20_000                # objects listed under _delta_log/
MAX_COMPARED_OBJECTS = 100_000          # the same, to see if commits that were read have changed. One request lists
                                        # 1,000 objects, which costs less than to read their commits again
MAX_COMPARED_SECONDS = 30               # the same as a time. Leaves enough for a new search before the UI gives up
MAX_LOG_FILE_BYTES = 64 * 1024 * 1024   # how much of one JSON commit file is read
MAX_POINTER_BYTES = 1024 * 1024         # size of _last_checkpoint, normally well under 1 KB

HISTORY_READS = 32                      # commits read at the same time for one table
MAX_LOG_READS = 384                     # the same for all tables together, which take turns beyond it
LOG_CHUNK_BYTES = 1024 * 1024           # how much of a commit file to read at once when looking for commitInfo
MAX_LISTED_FILES = 500                  # data files that the files API describes one by one

# Commits between checkpoints when a table does not set delta.checkpointInterval. Writers differ:
# delta-rs uses 100 and Spark 10, so the higher value avoids false warnings.
DEFAULT_CHECKPOINT_INTERVAL = 100

# The columns of the live files that the endpoints use, next to the partition values. The others, such as the
# smallest and largest value of every column, would take most of the memory.
FILE_COLUMNS = {"path", "size_bytes", "modification_time", "num_records", "deletion_vector.cardinality"}

# The size ranges of the files API: each name, and the size in bytes that its files stay below
SIZE_BUCKETS = [
    ("<1MB", 1 * MB), ("1-10MB", 10 * MB), ("10-64MB", 64 * MB), ("64-128MB", 128 * MB), (">128MB", float("inf")),
]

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


_logs_lock = threading.Lock()  # for replacing one SharedLog by another

# Reads the commits of all tables, in order, so that no table waits for all commits of another one. What runs in it
# must not wait for something else that runs in it
_log_reads = ThreadPoolExecutor(MAX_LOG_READS, thread_name_prefix="log-reads")


def is_s3_unreachable(e: BaseException) -> bool:
    """Whether e means that S3 could not be reached or did not answer in time."""
    if isinstance(e, (BotoConnectionError, HTTPClientError)):
        return True
    # delta-rs has no error class for this, only the text
    msg = str(e)
    return "operation timed out" in msg or "error sending request" in msg


class CommitUnreadable(Exception):
    """What a commit holds is unknown. The message is safe to return to clients."""


class LiteralPathLimit(Exception):
    """A percent-encoded S3 key needs the JSON-only reader. Safe to show to callers."""


class CommitTooLarge(CommitUnreadable):
    """A commit file is over MAX_LOG_FILE_BYTES."""

    def __init__(self, version: int):
        super().__init__(f"Commit {version} is too large to read")


class MetadataUnknown(Exception):
    """The newest metadata of the table was not found. The message is safe to return to clients."""

    def __init__(self, cause: Any):
        super().__init__(f"{cause}, so the current table metadata cannot be determined")
        self.cause = str(cause)


class NoCredentials(Exception):
    """The AWS credential chain found nothing. The message is safe to return to clients."""


_sessions: dict[Optional[str], tuple[tuple, boto3.Session]] = {}
_sessions_lock = threading.Lock()


def hidden_credentials(session: boto3.Session):
    """The credentials that a session and its clients use, or None. The log leaves them out from now on.

    Call it before the first request of a client, but after making it: boto3 may need its region to get a role.
    """
    creds = session.get_credentials()
    if creds is None:
        return None
    frozen = creds.get_frozen_credentials()
    logs.hide(frozen.access_key, frozen.secret_key, frozen.token)
    return frozen


@contextmanager
def _profile_session(profile: Optional[str]) -> Iterator[boto3.Session]:
    """The session of a profile, for one thread at a time.

    It is kept, because a new one gets new temporary credentials for a role every time. It renews them itself when
    they expire. It does not notice edits to the AWS files, so those lead to a new session.
    """
    files = [os.path.expanduser(os.getenv(name) or default) for name, default in (
        ("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials"), ("AWS_CONFIG_FILE", "~/.aws/config"),
    )]
    state = tuple((path, file_tag(path)) for path in files)
    with _sessions_lock:
        kept_state, session = _sessions.get(profile, (None, None))
        if session is None or kept_state != state:
            session = boto3.Session(profile_name=profile)
        yield session
        _sessions[profile] = (state, session)  # not after an error


def _profile_credentials(profile: Optional[str]):
    """The credentials of a profile, or None if there are none. The session looks again next time then."""
    with _profile_session(profile) as session:
        return hidden_credentials(session)


def _storage_options(access_key: str, secret_key: str, token: Optional[str], region: str) -> dict:
    options = {
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": secret_key,
        "AWS_REGION": region,
    }
    if token:
        options["AWS_SESSION_TOKEN"] = token
    return options


def _resolve_storage_options(profile: Optional[str], region: str) -> dict:
    """The credentials and region under the names that delta-rs expects. Raises NoCredentials if there are none."""
    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        log.info("Using credentials from environment variables")
        return _storage_options(access_key, secret_key, os.getenv("AWS_SESSION_TOKEN"), region)

    log.info("Resolving credentials via boto3 profile: %s", profile)
    frozen = _profile_credentials(profile)
    if frozen is None:
        raise NoCredentials(
            "No AWS credentials found. Set AWS_PROFILE, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, "
            "and start LakeScope again"
        )
    return _storage_options(frozen.access_key, frozen.secret_key, frozen.token, region)


def _auto_region(bucket: str, profile: Optional[str]) -> str:
    """The region of the bucket, or us-east-1 if S3 does not tell."""
    try:
        with _profile_session(profile) as session:
            s3 = session.client("s3", region_name="us-east-1", config=S3_CLIENT_CONFIG)
            hidden_credentials(session)
        # S3 names no location for buckets in us-east-1
        return s3.get_bucket_location(Bucket=bucket)["LocationConstraint"] or "us-east-1"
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


def _batches(versions: range) -> Iterator[range]:
    """The versions in groups that are read at the same time."""
    return (versions[i:i + HISTORY_READS] for i in range(0, len(versions), HISTORY_READS))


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


def _size_bucket(size_bytes: int) -> str:
    return next(name for name, limit in SIZE_BUCKETS if size_bytes < limit)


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


def is_failure(e: BaseException) -> bool:
    """Whether e is an error to handle, unlike a request to stop, such as KeyboardInterrupt.

    Panics in delta-rs are failures too, but they derive from BaseException and have no importable class.
    """
    return isinstance(e, Exception) or type(e).__name__ == "PanicException"


def _read_files(table: DeltaTable) -> Any:
    """The live files as an Arrow table, or the error. Makes no S3 requests."""
    try:
        files = table.get_add_actions(flatten=True)
        return files.select([c for c in files.column_names if c in FILE_COLUMNS or c.startswith("partition.")])
    except BaseException as e:
        if not is_failure(e):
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

    def live_files(self) -> Any:
        """The Arrow table in files. Raises the error if the files could not be read."""
        if isinstance(self.files, BaseException):
            raise self.files
        return self.files


@dataclass(frozen=True)
class LogCommit:
    """What LakeScope uses of one commit in the JSON log. Without commitInfo or metaData, those are None."""

    info: Optional[dict] = None
    metadata: Optional[dict] = None
    error: Optional[CommitUnreadable] = None    # if set, the commit may hold either of them


class SharedLog:
    """What is known of the JSON log of one table. The snapshots of the table share it while any of them is used.

    A newer snapshot may only use it if none of the commits that were read has changed. The tag of each one is
    therefore kept as it was when the commit was read; see DeltaReader._is_unchanged.
    """

    def __init__(self, version: int, credentials: Optional[dict]):
        self.version = version          # the newest one seen
        self.credentials = credentials  # never in a log message
        self.lock = threading.Condition()  # notified when a commit has been read
        self.commits: dict[int, Once[LogCommit]] = {}
        self.reading: set[int] = set()
        self.tags: dict[int, Optional[str]] = {}    # of the commits that could be read
        self.is_mixed = False           # a commit changed between two reads, so both states may be in use
        # (a, b): no commit after a, up to b, holds metadata. A search that was given up goes on from there
        self.without_metadata = (version, version)
        # The last search for the metadata, and the version it began at
        self.search: Optional[SharedSearch[dict]] = None
        self.search_version = version

    def begin_read(self, version: int) -> None:
        with self.lock:
            self.reading.add(version)

    def end_read(self, version: int, is_read: bool, tag: Optional[str]) -> None:
        with self.lock:
            self.reading.discard(version)
            if is_read:
                self.is_mixed |= self.tags.setdefault(version, tag) != tag
            self.lock.notify_all()

    def advance(self, version: int) -> None:
        """Go on with a newer snapshot. Commits that could not be read are forgotten, so that it tries again."""
        with self.lock:
            self.version = max(version, self.version)
            self.commits = {v: commit for v, commit in self.commits.items()
                            if _is_kept(v, self.version) and not commit.failed(lambda c: c.error is not None)}


def _is_kept(version: int, newest: int) -> bool:
    """Whether a commit is kept after it was read.

    Requests need mostly the same commits, so waiting for each other costs less than reading them twice. Older ones
    are only needed once, for the metadata, and there can be many.
    """
    return version > newest - max(MAX_HISTORY_COMMITS, MAX_HEALTH_COMMITS)


class LogSnapshot:
    """One version of a table, read from its JSON log because delta-rs cannot load it."""

    def __init__(self, reader: "DeltaReader", reason: Exception):
        self.reason = reason
        self.s3 = reader._s3(connections=HISTORY_READS)
        self._reader = reader
        # Taken now, because it is only kept as long as a snapshot uses it, and this one may replace the last of them
        known = reader._logs.get(reader.path)
        s3 = self.s3
        # Must not refer to this snapshot, which may be dropped before anyone asks for the version
        self._newest = Once(lambda: reader._find_newest(s3, known))
        self._metadata: Optional[dict] = None
        self._unknown: Optional[str] = None  # why there is no metadata. Not as an error, which would refer to this

    @property
    def version(self) -> int:
        return self._newest.get()[0]

    @property
    def is_newest(self) -> bool:
        """Whether the version is certain to be the newest one when the log was listed."""
        return self._newest.get()[1]

    @property
    def log(self) -> SharedLog:
        return self._newest.get()[2]

    @property
    def log_if_used(self) -> Optional[SharedLog]:
        newest = self._newest.value()
        return newest[2] if newest is not None else None

    @property
    def metadata(self) -> dict:
        """The table's metadata at this version. Raises MetadataUnknown if it cannot be determined."""
        if self._unknown is not None:
            raise MetadataUnknown(self._unknown)
        if self._metadata is None:
            try:
                self._metadata = self._reader._get_metadata(self)
            except MetadataUnknown as e:
                self._unknown = e.cause
                raise
        return self._metadata

    def metadata_or_error(self) -> tuple[Optional[dict], Optional[str]]:
        """The metadata, or None and why it is unknown."""
        try:
            return self.metadata, None
        except MetadataUnknown as e:
            return None, str(e)

    def versions(self, from_version: int, max_results: int) -> list[int]:
        """The commits in the log from from_version up to this snapshot's version."""
        version = self.version  # before the listing, which can hold commits that landed since
        found = self._reader._list_log_versions(self.s3, from_version=from_version, max_results=max_results)
        return [v for v in found if v <= version]

    def commit(self, version: int) -> LogCommit:
        """What a commit says about itself and the table. Raises CommitTooLarge if it is too large to read."""
        check_wanted()  # history and health read many commits, one after the other
        commit = self.read(version)
        if isinstance(commit.error, CommitTooLarge):
            raise CommitTooLarge(version)  # not the kept error, which would then refer to this snapshot
        return commit

    def read(self, version: int) -> LogCommit:
        """Like commit, but a commit that cannot be read is returned with the error."""
        if not _is_kept(version, self.version):
            return self._read(version)
        log = self.log
        with log.lock:
            if version not in log.commits:
                log.commits[version] = Once(lambda: self._read(version))
            commit = log.commits[version]
        try:
            return commit.get()  # without the lock, so that several commits can be read at the same time
        except BaseException:
            with log.lock:
                if log.commits.get(version) is commit:
                    del log.commits[version]  # such as when S3 does not answer. The next request tries again
            raise
        finally:
            del commit  # see SharedSearch.result

    def _read(self, version: int) -> LogCommit:
        log = self.log
        log.begin_read(version)
        is_read, tag = False, None
        try:
            actions, tag = self._reader._read_log_json(self.s3, version)
            is_read = True
        except CommitUnreadable as e:
            e.__traceback__ = e.__context__ = None  # it is kept, and would refer to this snapshot
            return LogCommit(error=e)
        finally:
            log.end_read(version, is_read, tag)
        return LogCommit(
            info=next((a["commitInfo"] for a in actions if a.get("commitInfo") is not None), None),
            metadata=next((a["metaData"] for a in actions if a.get("metaData") is not None), None),
        )


@dataclass
class HealthSearch:
    """What the health check finds in the commits, which are added newest first."""

    last_vacuum: Optional[dict] = None
    last_optimize: Optional[dict] = None
    last_schema_change: Optional[dict] = None
    commits_skipped: int = 0        # too large to read
    commits_without_info: int = 0   # do not say what they did

    def add(self, commit: dict) -> None:
        """Look at a commit, given as its commitInfo and version."""
        operation = commit.get("operation") or ""
        if not operation:
            self.commits_without_info += 1
        if self.last_vacuum is None and "VACUUM" in operation:
            self.last_vacuum = commit
        if self.last_optimize is None and operation in ("OPTIMIZE", "REORG"):
            self.last_optimize = commit
        if self.last_schema_change is None and operation in ("ADD COLUMNS", "REPLACE COLUMNS", "CHANGE COLUMN"):
            self.last_schema_change = commit

    @property
    def is_complete(self) -> bool:
        """Whether older commits cannot add anything."""
        return None not in (self.last_vacuum, self.last_optimize, self.last_schema_change)

    def fields(self) -> dict:
        """The fields of the health API about the commits."""
        return {
            "commits_searched": MAX_HEALTH_COMMITS,
            "commits_skipped": self.commits_skipped,
            "commits_without_info": self.commits_without_info,
            "last_vacuum": _health_commit(self.last_vacuum),
            "last_optimize": _health_commit(self.last_optimize),
            "last_schema_change": _health_commit(self.last_schema_change),
        }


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
        self._literal_s3_key = not self.is_local and re.search(r"%[0-9A-Fa-f]{2}", self.path) is not None
        self._region = region
        self._store = store if store is not None and store.max_tables > 0 else None
        # Also shared if the store is turned off, so that the requests of a page view do not search the log each
        self._logs = WeakValueDictionary() if store is None else store.logs
        # What the last read has used, for a caller who wants to keep it for other readers
        self.used_log: Optional[SharedLog] = None
        self._pinned: Optional[TableSnapshot | LogSnapshot] = None
        if self.is_local:
            self.bucket = ""
            self._log_prefix = f"{self.path}/_delta_log/"
            return
        self.bucket, _, key = self.path.removeprefix("s3://").partition("/")
        self._log_prefix = f"{key}/_delta_log/".lstrip("/")  # a table can be at the bucket root

    @property
    def _folder_name(self) -> str:
        """The name to show for a table that has none in its metadata."""
        return self.path.split("/")[-1]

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
            snapshot = self._load_snapshot() if self._store is None else self._store.get(self.path, self._refresh)
        if isinstance(snapshot, LogSnapshot):
            free_slot()  # reading the log can take long, but needs little memory and no threads of its own
        try:
            yield snapshot
        except (MetadataUnknown, RequestGone):
            raise  # loading again would not help, or nothing is wrong
        except BaseException as e:
            # A timeout says nothing about the loaded table, unless its history is now incomplete
            intact = isinstance(snapshot, TableSnapshot) and not snapshot.commits.failed
            if not (intact and is_s3_unreachable(e)):
                self._discard(snapshot)
            raise
        finally:
            if isinstance(snapshot, LogSnapshot):
                self.used_log = snapshot.log_if_used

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
        """A snapshot of the table as it is now, made from the previous one if possible."""
        if isinstance(previous, TableSnapshot):
            updated = self._update(previous)
            if updated is not None:
                return updated
        return self._load_snapshot()

    def _load_snapshot(self) -> TableSnapshot | LogSnapshot:
        """Load the whole table, from its JSON log if delta-rs cannot read it."""
        log.info("Loading table")
        try:
            if self._literal_s3_key:
                return self._literal_s3_snapshot()
            tags, table = self._load()
            return self._snapshot(table, tags.get(table.version()))
        except LiteralPathLimit as e:
            return LogSnapshot(self, e.with_traceback(None))
        except Exception as e:
            if not _is_checkpoint_error(e):
                raise
            log.warning("Large table — checkpoint unreadable, falling back to JSON log: %s", e)
            e.__traceback__ = e.__context__ = None  # the snapshot keeps the error, which would refer to it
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
        if self._literal_s3_key:
            return None  # the temporary log no longer exists
        table = previous.table
        try:
            table.update_incremental()
            if table.version() < latest:
                return None
            return self._snapshot(table, tags.get(table.version()), previous)
        except BaseException as e:
            if not is_failure(e):
                raise
            log.warning("Could not read the new commits, loading the table again: %s", e)
            return None

    def _snapshot(
        self, table: DeltaTable, commit_tag: Optional[str], previous: Optional[TableSnapshot] = None,
    ) -> TableSnapshot:
        """Take what the endpoints need out of a table. The history that previous has read is used again."""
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
        with _TOO_LARGE. DeltaTable.history() is not used, because it leaves out a commit without commitInfo and
        then gives every older commit a wrong version.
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
            reads = [_log_reads.submit(self._read_commit_info, s3, v) for v in batch]
            wait(reads)  # all of them, so that none goes on after an error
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
        obj = self._open_commit(s3, version)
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

    def _literal_s3_snapshot(self) -> TableSnapshot:
        """Read a literal percent code without letting delta-rs open a different table.

        Escaping '%' in the URI only fixes the listing. delta-rs decodes the listed keys again
        when opening them. Give it a private, bounded copy of just the log, read by exact S3 key.
        """
        s3 = self._s3()
        deadline = time.monotonic() + MAX_METADATA_SECONDS
        first = self._get_checkpoint_version(s3) or 0
        # A stale pointer must not hide the commits needed to rebuild the table.
        if first and not self._list_checkpoints(s3, first, first, MAX_LOG_OBJECTS)[0]:
            first = 0
        pages = s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self._log_prefix, StartAfter=f"{self._log_prefix}{first:020d}",
        )
        tags = {}
        remaining = MAX_LOG_FILE_BYTES
        with TemporaryDirectory() as folder:
            log_dir = Path(folder) / "_delta_log"
            log_dir.mkdir()
            objects = (obj for page in pages for obj in page.get("Contents", []))
            for count, obj in enumerate(objects, 1):
                check_wanted()
                if count > MAX_LOG_OBJECTS or time.monotonic() >= deadline:
                    raise LiteralPathLimit("The transaction log exceeded the listing or time limit")
                name = obj["Key"].removeprefix(self._log_prefix)
                # Only flat, fixed-format log filenames may become local paths. Never copy data files.
                if re.fullmatch(r"[0-9]{20}\.json", name):
                    tags[int(name[:20])] = obj.get("ETag")
                elif not re.fullmatch(r"[0-9]{20}\.checkpoint(?:\.[0-9]{10}\.[0-9]{10})?\.parquet", name):
                    if CHECKPOINT_FILE.fullmatch(name):
                        raise LiteralPathLimit("V2 checkpoints are unavailable for S3 paths containing percent codes")
                    continue
                remaining -= obj["Size"]
                if remaining < 0:
                    raise LiteralPathLimit("The transaction log exceeded the temporary copy size limit")
                condition = {"IfMatch": obj["ETag"]} if obj.get("ETag") else {}
                response = s3.get_object(Bucket=self.bucket, Key=obj["Key"], **condition)
                with closing(response["Body"]) as body:
                    data = body.read(obj["Size"] + 1)
                    if len(data) != obj["Size"]:
                        raise RuntimeError("Log file size changed while reading the table")
                    (log_dir / name).write_bytes(data)
            if not first and not any(log_dir.iterdir()):
                raise NotADeltaTable("There is no Delta table at this S3 path")
            table = DeltaTable(folder)
            return self._snapshot(table, tags.get(table.version()))

    def _load(self) -> tuple[dict[int, Optional[str]], DeltaTable]:
        """The tags of the newest commits, if they will be needed, and the table."""
        if self.is_local:
            return self._commit_tags(), DeltaTable(self.path)
        try:
            DeltaTable.is_deltatable(self.path, storage_options=self._credentials | DELTA_PROBE_OPTIONS)
        except Exception as e:
            if is_s3_unreachable(e):
                raise
            # Anything else is reported by the actual read below
        return self._commit_tags(), DeltaTable(self.path, storage_options=self._credentials | DELTA_READ_OPTIONS)

    def _commit_tags(self) -> dict[int, Optional[str]]:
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

    def _add_actions(self, snapshot: TableSnapshot) -> dict[str, list]:
        """The live files as one list per column. Raises an error if they could not be read."""
        files = snapshot.live_files()
        return {name: files.column(name).to_pylist() for name in files.column_names}

    def _partitions(self, snapshot: TableSnapshot) -> Optional[list[findings.Partition]]:
        """The live files per partition, or None if they cannot be read. Makes no S3 requests."""
        try:
            files = snapshot.live_files()
            columns = [files.column(f"partition.{name}").to_pylist() for name in snapshot.metadata.partition_columns]
            sizes = files.column("size_bytes").to_pylist()
            return findings.group_partitions(sizes, zip(*columns, strict=True) if columns else None)
        except BaseException as e:
            if not is_failure(e):
                raise
            log.warning("Could not read the files for the health rules: %s", e)
            return None

    # -------------------------------------------------------------------------
    # The _delta_log/ folder, read with boto3, or from disk for a local table
    # -------------------------------------------------------------------------

    def _s3(self, connections: int = 10):
        """An S3 client, or for a local table an object that answers the same calls from disk."""
        if self.is_local:
            return LocalLogClient()
        credentials = self._credentials
        return boto3.client(
            "s3",
            region_name=self.region,
            config=S3_CLIENT_CONFIG.merge(BotoConfig(max_pool_connections=connections)),
            aws_access_key_id=credentials.get("AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=credentials.get("AWS_SECRET_ACCESS_KEY"),
            aws_session_token=credentials.get("AWS_SESSION_TOKEN"),
        )

    def _commit_key(self, version: int) -> str:
        return f"{self._log_prefix}{version:020d}.json"

    def _open_commit(self, s3, version: int) -> dict:
        """The answer of S3 with a commit file. Raises FileNotFoundError if there is no such commit."""
        key = self._commit_key(version)
        try:
            return s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise FileNotFoundError(key) from e
            raise

    def _read_log_json(self, s3, version: int) -> tuple[list[dict], Optional[str]]:
        """The commitInfo and metaData actions of a commit, and the tag of the file they were read from.

        Raises CommitUnreadable so callers never mistake a commit they know nothing about for one without them.
        """
        found = []
        is_empty = True
        try:
            obj = self._open_commit(s3, version)
            with closing(obj["Body"]) as body:
                if obj["ContentLength"] > MAX_LOG_FILE_BYTES:
                    log.warning("Not reading commit %d: log file is %d bytes", version, obj["ContentLength"])
                    raise CommitTooLarge(version)
                # Every line is parsed, to notice a damaged file. The other actions, such as the list of files,
                # can be large, so they are not kept
                for line in _lines(body, MAX_LOG_FILE_BYTES + 1):
                    if not line.strip():
                        continue
                    is_empty = False
                    action = json.loads(line)
                    if any(action.get(name) is not None for name in ("commitInfo", "metaData")):
                        found.append(action)
            if is_empty:
                raise ValueError("the file is empty")  # such as after a crash of the writer
            return found, obj.get("ETag")
        except CommitUnreadable:
            raise
        except FileNotFoundError:
            raise CommitUnreadable(f"Commit {version} is not in the log") from None
        except Exception as e:
            if is_s3_unreachable(e):
                raise  # the next commit would wait just as long
            log.warning("Could not read commit %d: %s", version, e)
            raise CommitUnreadable(f"Commit {version} could not be read") from None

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
        """The checkpoint fields of the health API. Without a configuration, the interval is unknown."""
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
            "checkpoint_interval": None if configuration is None else _checkpoint_interval(configuration),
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
            commits=[_finding_commit(commit) for commit in history],
            versions_since_checkpoint=checkpoint["versions_since_checkpoint"],
            checkpoint_interval=checkpoint["checkpoint_interval"],
            has_checkpoint=checkpoint["last_checkpoint_version"] is not None,
            quote_table=quote_table,
        ))

    def _list_log_versions(self, s3, from_version: int, max_results: int = 500) -> list[int]:
        """List _delta_log/*.json version numbers at or after from_version."""
        return sorted(self._list_commits(s3, from_version, max_results))

    def _list_commits(self, s3, from_version: int, max_results: int,
                      max_objects: Optional[int] = None, max_seconds: float = math.inf) -> dict[int, Optional[str]]:
        """The versions in the log at or after from_version, each with a tag that changes if its file is replaced."""
        return self._list_log(s3, from_version, max_results, max_objects, max_seconds)[0]

    def _list_log(self, s3, from_version: int, max_results: int,
                  max_objects: Optional[int] = None, max_seconds: float = math.inf,
                  ) -> tuple[dict[int, Optional[str]], bool]:
        """Like _list_commits, and whether the listing reached the end of the log."""
        max_objects = max_objects or MAX_LOG_OBJECTS
        deadline = time.monotonic() + max_seconds
        # StartAfter is exclusive. Without the .json suffix this sorts before from_version's own file
        start_after = f"{self._log_prefix}{from_version:020d}"
        commits: dict[int, Optional[str]] = {}
        listed = 0
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket,
            Prefix=self._log_prefix,
            StartAfter=start_after,
            PaginationConfig={"MaxItems": max_objects},
        ):
            for obj in page.get("Contents", []):
                listed += 1
                name, _, extension = obj["Key"].split("/")[-1].partition(".")
                if extension != "json" or len(name) != 20 or not name.isdigit():
                    continue  # not a commit
                version = int(name)
                if version >= from_version:
                    commits[version] = obj.get("ETag")
                    if len(commits) >= max_results:
                        return commits, False
            if time.monotonic() >= deadline:
                return commits, False
        return commits, listed < max_objects

    def _current_version_from_s3(self, s3) -> tuple[int, bool]:
        """The newest version in the log, and whether that is certain. Starts at the last checkpoint, to list fewer files."""
        checkpoint = self._get_checkpoint_version(s3)
        versions, complete = self._list_log(s3, from_version=checkpoint or 0, max_results=MAX_LOG_OBJECTS)
        if versions:
            return max(versions), complete
        if checkpoint is not None:
            return checkpoint, complete
        raise RuntimeError("Cannot determine table version: no .json files in _delta_log/")

    def _find_newest(self, s3, known: Optional[SharedLog]) -> tuple[int, bool, SharedLog]:
        """For a LogSnapshot: its version, whether that is certain to be the newest one, and what is known of the log."""
        version, is_newest = self._current_version_from_s3(s3)
        return version, is_newest, self._shared_log(s3, version, known)

    def _shared_log(self, s3, version: int, known: Optional[SharedLog]) -> SharedLog:
        """What is known of the log from other snapshots of the same table, or a new one if that does not fit."""
        if known is not None and self._is_unchanged(s3, known, version):
            known.advance(version)
            return known
        with _logs_lock:
            current = self._logs.get(self.path)
            if current is not None and current is not known and (
                    (version, self._credentials) == (current.version, current.credentials)):
                return current  # another request at the same time was faster. It has read nothing before this one began
            log_state = self._logs[self.path] = SharedLog(version, self._credentials)
        return log_state

    def _is_unchanged(self, s3, known: SharedLog, version: int) -> bool:
        """Whether every commit that was read before now is still the same in the log, so that the results are right.

        Commits read later need no check: they are as new as if this snapshot had read them itself.
        """
        if known.version > version or known.credentials != self._credentials:
            return False
        with known.lock:
            before = known.reading | known.tags.keys()
        if not before:
            return True
        first, last = min(before), max(before)
        # If the listing reaches one of its limits, tags are missing, and the search starts again
        current = self._list_commits(s3, first, last - first + 1, MAX_COMPARED_OBJECTS, MAX_COMPARED_SECONDS)

        def is_same(version: int) -> bool:
            return known.tags[version] is not None and known.tags[version] == current.get(version)

        with known.lock:
            if known.is_mixed or not all(is_same(v) for v in before & known.tags.keys()):
                return False
            known.lock.wait_for(lambda: not before & known.reading)  # at most one group of commits per search
            # Without a tag, a commit could not be read
            return not known.is_mixed and before <= known.tags.keys() and all(map(is_same, before))

    def _get_metadata(self, snapshot: LogSnapshot) -> dict:
        """The newest metaData action up to the version of the snapshot, from a search that requests share.

        Raises MetadataUnknown if it cannot be determined, and RequestGone if the current request ends before that.
        """
        if not snapshot.is_newest:
            raise MetadataUnknown(f"The log has too many files to list, and version {snapshot.version} may not be the "
                                  "newest")
        log_state, version = snapshot.log, snapshot.version
        with log_state.lock:
            search, start = log_state.search, log_state.search_version
            # A search that began at a newer version may find metadata that is too new. After a much older one, there
            # would be many commits to read here
            if search is None or not start <= version <= start + MAX_HEALTH_COMMITS or not search.join():
                search = SharedSearch(lambda is_wanted: self._search_metadata(snapshot, is_wanted))
                search.start()
                if version >= start:
                    log_state.search, log_state.search_version = search, version
                start = version
        try:
            for batch in _batches(range(version, start, -1)):  # what was committed since the search began
                check_wanted()
                newer = self._newest_metadata_in(snapshot, batch)
                if newer is not None:
                    return newer[1]
            return search.result()
        finally:
            search.leave()
            del search  # see SharedSearch.result

    def _search_metadata(self, snapshot: LogSnapshot, is_wanted: Callable[[], bool]) -> Optional[dict]:
        """Like _find_metadata, for the thread of a search."""
        try:
            return self._find_metadata(snapshot, is_wanted)
        except BaseException as e:
            if not isinstance(e, MetadataUnknown):
                log.exception("The search for the metadata failed")  # the requests get the error without its traceback
            log_state = snapshot.log
            with log_state.lock:
                if log_state.search_version == snapshot.version:
                    log_state.search = None  # the next view tries again, and nothing holds on to the error
            raise

    def _find_metadata(self, snapshot: LogSnapshot, is_wanted: Callable[[], bool]) -> Optional[dict]:
        """The newest metaData action in the JSON log, up to the version of the snapshot.

        Reads back from that version, one version after the other. A checkpoint does not end the search: the
        metadata can be older, and the checkpoint cannot be read. Raises MetadataUnknown rather than go past a
        commit that may hold newer metadata, or stop at a limit without saying so. Returns None only if it is no
        longer wanted.
        """
        log_state, version = snapshot.log, snapshot.version
        deadline = time.monotonic() + MAX_METADATA_SECONDS
        oldest = max(0, version - MAX_METADATA_COMMITS + 1)
        after, up_to = log_state.without_metadata
        # What an earlier search has read is left out: first the commits after it, then those before it
        for versions in (range(version, up_to, -1), range(min(version, after), oldest - 1, -1)):
            for batch in _batches(versions):
                if not is_wanted():
                    return None
                if time.monotonic() >= deadline:
                    raise MetadataUnknown(f"The search in the log was stopped after {MAX_METADATA_SECONDS} seconds, at "
                                          f"version {batch[0]}")
                try:
                    found = self._newest_metadata_in(snapshot, batch, is_wanted)
                except RequestGone:
                    return None
                if found is not None:
                    return found[1]
                if version >= up_to and batch[-1] <= after:
                    log_state.without_metadata = (batch[-1] - 1, version)
        if oldest > 0:
            raise MetadataUnknown(f"The newest {MAX_METADATA_COMMITS:,} commits do not hold the table metadata and older "
                                  "ones were not searched")
        raise MetadataUnknown("No commit in the log holds the table metadata")

    def _newest_metadata_in(self, snapshot: LogSnapshot, versions: range,
                            is_wanted: Callable[[], bool] = lambda: True) -> Optional[tuple[int, dict]]:
        """The first metaData action in a few commits, newest first, and its version.

        Raises MetadataUnknown at a commit that cannot be read before that, and RequestGone at one that was no longer
        wanted when it was its turn.
        """
        def read_if_wanted(version: int) -> LogCommit:
            if not is_wanted():
                raise RequestGone
            return snapshot.read(version)

        reads = [_log_reads.submit(read_if_wanted, v) for v in versions]
        try:
            for version, read in zip(versions, reads):
                commit = read.result()
                if commit.metadata is not None:
                    return version, commit.metadata
                if commit.error is not None:
                    raise MetadataUnknown(commit.error)
        finally:
            for read in reads:
                read.cancel()  # those that have not started
            del read, reads  # see SharedSearch.result
        return None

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
            "name": meta.name or self._folder_name,
            "description": meta.description,
            "partition_columns": meta.partition_columns,
            "num_files": snapshot.num_files,
            "total_size_bytes": total_bytes,
            "avg_file_size_bytes": avg_bytes,
            "total_rows": total_rows,
            "created_time": meta.created_time,
            "configuration": meta.configuration or {},
            "metadata_error": None,
        }

    def _info_from_log(self, snapshot: LogSnapshot) -> dict:
        """The fields that the metadata in the JSON log gives (no parquet involved). None if they are unknown."""
        metadata, error = snapshot.metadata_or_error()
        known = metadata is not None
        return {
            "path": self.path,
            "version": snapshot.version,
            "name": metadata.get("name") or self._folder_name if known else None,
            "description": metadata.get("description") if known else None,
            "partition_columns": metadata.get("partitionColumns", []) if known else None,
            "num_files": None,       # not derivable without checkpoint parquet
            "total_size_bytes": None,
            "avg_file_size_bytes": None,
            "total_rows": None,
            "created_time": metadata.get("createdTime") if known else None,
            "configuration": metadata.get("configuration") or {} if known else None,
            "metadata_error": error,
        }

    def get_history(self, limit: int = 100) -> list[dict]:
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._history_from_log(snapshot, limit)
            return [
                _unread_commit(entry["version"]) if _TOO_LARGE in entry else _history_entry(entry)
                for entry in snapshot.commits.first(limit, check_wanted)
            ]

    def _history_from_log(self, snapshot: LogSnapshot, limit: int) -> list[dict]:
        """Read commit history from individual .json log files."""
        versions = snapshot.versions(from_version=max(0, snapshot.version - limit), max_results=limit + 50)
        result = []
        for version in reversed(versions[-limit:]):
            try:
                info = snapshot.commit(version).info or {}
            except CommitTooLarge:
                result.append(_unread_commit(version))
            else:
                result.append(_history_entry({**info, "version": version}))
        log.info("get_history: S3 fallback returned %d commits", len(result))
        return result

    def get_schema(self) -> list[dict]:
        """The columns. Raises MetadataUnknown if they cannot be determined, because a list cannot say so."""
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
        if isinstance(reason, LiteralPathLimit):
            error = f"{reason} — file stats unavailable for this table"
        elif _is_unknown_type_error(reason):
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
        except Exception:
            log.exception("get_files: add actions failed")
            return {"files": [], "total": 0, "size_buckets": {},
                    "error": "Could not read file stats. See the backend log for details."}

        paths = actions.get("path", [])
        sizes = actions.get("size_bytes") or [0] * len(paths)
        modification_times = actions.get("modification_time") or [None] * len(paths)
        num_records = actions.get("num_records") or [None] * len(paths)

        buckets = {name: 0 for name, _ in SIZE_BUCKETS}
        for size in sizes:
            buckets[_size_bucket(size or 0)] += 1
        listed = [
            {"path": path, "size_bytes": size, "modification_time": _iso_utc(modified), "num_records": records}
            for path, size, modified, records in islice(
                zip(paths, sizes, modification_times, num_records, strict=True), MAX_LISTED_FILES)
        ]
        log.info("get_files: %d total files, returning %d sample", len(paths), len(listed))
        return {"files": listed, "total": len(paths), "size_buckets": buckets}

    def get_health(self, quote_table: bool = True) -> dict:
        """With quote_table=False, explanations leave out column names and partition values."""
        with self._open() as snapshot:
            if isinstance(snapshot, LogSnapshot):
                return self._health_from_log(snapshot, quote_table)
            return self._health(snapshot, snapshot.commits.first(MAX_HEALTH_COMMITS, check_wanted), quote_table)

    def _health(self, snapshot: TableSnapshot, history: list[dict], quote_table: bool) -> dict:
        version = snapshot.version
        metadata = snapshot.metadata
        search = HealthSearch()
        for entry in history:
            if _TOO_LARGE in entry:
                search.commits_skipped += 1
                continue
            search.add(entry)
            if search.is_complete:
                break

        configuration = metadata.configuration or {}
        checkpoint = self._checkpoint_health(self._s3(), version, configuration)
        return {
            "current_version": version,
            **checkpoint,
            **self._findings(version, checkpoint, configuration, metadata.partition_columns,
                             self._partitions(snapshot), [e for e in history if _TOO_LARGE not in e], quote_table),
            **search.fields(),
            "metadata_error": None,
        }

    def _health_from_log(self, snapshot: LogSnapshot, quote_table: bool) -> dict:
        version = snapshot.version
        # First, because it reads several commits at the same time, and most of them are needed below
        metadata, metadata_error = snapshot.metadata_or_error()
        # Search only the newest commits; each one costs an S3 request
        versions = snapshot.versions(
            from_version=max(0, version - MAX_HEALTH_COMMITS + 1), max_results=MAX_HEALTH_COMMITS,
        )
        search = HealthSearch()
        history = []
        for v in reversed(versions):
            try:
                commit = snapshot.commit(v)
            except CommitTooLarge:
                search.commits_skipped += 1
                continue
            entry = {**(commit.info or {}), "version": v}
            history.append(entry)
            search.add(entry)
            if search.is_complete:
                break

        configuration = None if metadata is None else metadata.get("configuration") or {}
        checkpoint = self._checkpoint_health(snapshot.s3, version, configuration)
        return {
            "current_version": version,
            **checkpoint,
            **self._findings(version, checkpoint, configuration,
                             (metadata or {}).get("partitionColumns") or [], None, history, quote_table),
            **search.fields(),
            "metadata_error": metadata_error,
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
        **_commit_metrics({}),
        "parameters": {"note": "Commit file is too large to read"},
    }


def _finding_commit(commit: dict) -> findings.Commit:
    """A commit for the health rules, from its commitInfo and version."""
    operation = commit.get("operation") or ""
    return findings.Commit(
        version=commit.get("version"),
        timestamp=commit.get("timestamp"),
        operation=operation,
        removed_files=findings.removed_files(
            operation, commit.get("operationParameters") or {}, _commit_metrics(commit)["num_removed_files"],
        ),
    )


def _health_commit(commit: Optional[dict]) -> Optional[dict]:
    """A commit for the health API, from its commitInfo and version."""
    if commit is None:
        return None
    return {
        "version": commit.get("version"),
        "timestamp": commit.get("timestamp"),
        "operation": commit.get("operation"),
        "metrics": commit.get("operationMetrics") or {},
    }
