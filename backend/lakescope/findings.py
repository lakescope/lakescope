"""Rules that explain a table's health problems and suggest a fix.

The rules only read data that the health check has already loaded; none of them talks to S3.
Suggested commands are text for the user to copy. LakeScope never runs them.
"""
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from math import ceil
from statistics import median
from typing import Optional

log = logging.getLogger("findings")

MB = 1024 * 1024
DAY_MS = 24 * 60 * 60 * 1000

# The limits of the rules. They are starting values based on judgement, not measurements.
DEFAULT_TARGET_FILE_BYTES = 128 * MB      # used when the table does not set delta.targetFileSize
SMALL_FILES_MIN_REMOVED = 10              # files that compaction would remove
SMALL_FILES_MIN_REMOVED_SHARE = 0.5       # the same, as a share of all files
SMALL_PARTITIONS_MIN_COUNT = 100          # partitions before their size matters
UNEVEN_PARTITIONS_MIN_COUNT = 10          # partitions before their differences matter
UNEVEN_PARTITIONS_RATIO = 10              # largest partition compared with the median one
DEFAULT_RETENTION_MS = 7 * DAY_MS         # used when the table does not set delta.deletedFileRetentionDuration

# Operations that never remove data files from the table. Others count as unknown if they do not say.
_REMOVES_NOTHING = {
    "CREATE TABLE", "CREATE TABLE AS SELECT", "UPGRADE PROTOCOL", "ADD FEATURE",
    "SET TBLPROPERTIES", "UNSET TBLPROPERTIES", "UPDATE TABLE METADATA", "UPDATE FIELD METADATA",
    "ADD COLUMN", "ADD COLUMNS", "CHANGE COLUMN", "RENAME COLUMN", "REPLACE COLUMNS", "DROP COLUMNS",
    "ADD CONSTRAINT", "DROP CONSTRAINT",
}

_SIZE = re.compile(r"(\d+)\s*(b|[kmgt]b?)?", re.IGNORECASE)
_SIZE_UNITS = {"b": 1, "k": 1024, "m": MB, "g": 1024 * MB, "t": 1024 * 1024 * MB}
_DURATION = re.compile(r"(?:interval\s+)?((?:\d+\s+[a-z]+\s*)+)", re.IGNORECASE)
_DURATION_UNITS_MS = {
    "week": 7 * DAY_MS, "day": DAY_MS, "hour": 3_600_000, "minute": 60_000, "second": 1000, "millisecond": 1,
}


class NotEvaluated(Exception):
    """A rule lacks the data it needs. The message is shown to users."""


@dataclass
class Partition:
    values: tuple
    files: int = 0
    size_bytes: int = 0


@dataclass(frozen=True)
class Commit:
    version: int
    timestamp: Optional[int]        # epoch milliseconds
    operation: str
    removed_files: Optional[int]    # None if the commit does not say


@dataclass(frozen=True)
class TableState:
    path: str
    current_version: int
    now_ms: int
    configuration: Optional[dict]               # None if unknown
    partition_columns: list[str]
    partitions: Optional[list[Partition]]       # None if the file list could not be read
    commits: list[Commit]                       # newest first
    versions_since_checkpoint: Optional[int]    # None if unknown
    checkpoint_interval: Optional[int]          # None if unknown
    has_checkpoint: bool
    # Whether explanations may quote column names and partition values, which whoever writes the table chooses
    quote_table: bool = True


def group_partitions(sizes: Iterable[Optional[int]], values: Optional[Iterable[tuple]]) -> list[Partition]:
    """Add up the live files of each partition, in one pass. Without values, all files are in one partition.

    Raises ValueError if a size is unknown, as the totals would be wrong.
    """
    partitions: dict[tuple, Partition] = {}
    rows = ((size, ()) for size in sizes) if values is None else zip(sizes, values, strict=True)
    for size, key in rows:
        if size is None:
            raise ValueError("the size of some files is unknown")
        partition = partitions.get(key)
        if partition is None:
            partition = partitions[key] = Partition(key)
        partition.files += 1
        partition.size_bytes += size
    return list(partitions.values())


def removed_files(operation: str, parameters: dict, reported: Optional[int]) -> Optional[int]:
    """Data files a commit removed from the table, or None if it does not say."""
    if reported is not None:
        return reported
    # Spark leaves the number out for appends
    mode = (parameters.get("mode") or parameters.get("outputMode")) if isinstance(parameters, dict) else None
    return 0 if operation in _REMOVES_NOTHING or mode == "Append" else None


def evaluate(state: TableState) -> dict:
    """The findings fields of the health API. A rule that fails is reported as not evaluated."""
    findings, not_evaluated = [], []
    for rule_id, name, rule in RULES:
        try:
            finding = rule(state)
        except NotEvaluated as e:
            not_evaluated.append({"id": rule_id, "title": name, "reason": str(e)})
        except Exception:
            log.exception("Health rule %s failed", rule_id)
            not_evaluated.append({"id": rule_id, "title": name,
                                  "reason": "The check failed. See the backend log for details."})
        else:
            if finding is not None:
                findings.append({"id": rule_id, **finding})
    findings.sort(key=lambda f: f["severity"] != "warning")  # warnings first, otherwise in rule order
    return {"findings": findings, "not_evaluated": not_evaluated}


def _finding(severity: str, title: str, explanation: str, command: Optional[str] = None) -> dict:
    return {"severity": severity, "title": title, "explanation": explanation, "command": command}


def _small_files(state: TableState) -> Optional[dict]:
    partitions = _known_partitions(state)
    target = _target_file_bytes(state.configuration)
    before = sum(p.files for p in partitions)
    # OPTIMIZE merges files only within a partition, so every partition keeps at least one
    after = sum(min(p.files, max(1, ceil(p.size_bytes / target))) for p in partitions)
    removed = before - after
    if removed < SMALL_FILES_MIN_REMOVED or removed < before * SMALL_FILES_MIN_REMOVED_SHARE:
        return None
    average = sum(p.size_bytes for p in partitions) / before
    return _finding(
        "warning", "Many small files",
        f"OPTIMIZE could merge {before:,} files into about {after:,}. The average file is {_size(average)}, "
        f"and the target is {_size(target)}. Reading many small files makes queries slower.",
        f"OPTIMIZE {_sql_table(state.path)}",
    )


def _small_partitions(state: TableState) -> Optional[dict]:
    partitions = _known_partitions(state)
    if not state.partition_columns or len(partitions) < SMALL_PARTITIONS_MIN_COUNT:
        return None
    target = _target_file_bytes(state.configuration)
    typical = median(p.size_bytes for p in partitions)
    if typical >= target:
        return None
    columns = f" by {', '.join(state.partition_columns)}" if state.quote_table else ""
    return _finding(
        "warning", "Too many small partitions",
        f"The table has {len(partitions):,} partitions{columns}. The median one "
        f"holds {_size(typical)}, less than one file of the target size ({_size(target)}). OPTIMIZE cannot merge "
        "files across partitions, so review the partitioning: use fewer or coarser partition columns, or none.",
    )


def _uneven_partitions(state: TableState) -> Optional[dict]:
    partitions = _known_partitions(state)
    if not state.partition_columns or len(partitions) < UNEVEN_PARTITIONS_MIN_COUNT:
        return None
    typical = median(p.size_bytes for p in partitions)
    largest = max(partitions, key=lambda p: p.size_bytes)
    if largest.size_bytes <= typical * UNEVEN_PARTITIONS_RATIO:
        return None
    name = "/".join(f"{column}={'null' if value is None else value}"
                    for column, value in zip(state.partition_columns, largest.values))
    quoted = f", {name}," if state.quote_table else ""
    return _finding(
        "info", "Uneven partitions",
        f"The largest of {len(partitions):,} partitions{quoted} holds {_size(largest.size_bytes)}. "
        f"The median one holds {_size(typical)}. Work on the largest partition can take much longer than on the others.",
    )


def _checkpoint_lag(state: TableState) -> Optional[dict]:
    since, interval = state.versions_since_checkpoint, state.checkpoint_interval
    if since is None:
        raise NotEvaluated("The last checkpoint could not be determined.")
    if interval is None:
        raise NotEvaluated("The table's checkpoint interval is unknown.")
    if since <= interval:
        return None
    done = (f"{since:,} commits have been made since the last checkpoint" if state.has_checkpoint
            else f"The table has {since:,} commits and no checkpoint")
    return _finding(
        "warning", "Checkpoint is overdue",
        f"{done}; one is expected every {interval:,}. Readers must read each newer commit separately, which makes "
        "opening the table slower. Check the checkpoint settings of the job that writes to this table.",
    )


def _no_recent_vacuum(state: TableState) -> Optional[dict]:
    if state.configuration is None:
        raise NotEvaluated("The table's retention period is unknown.")
    retention = _retention_ms(state.configuration)
    unknown = None
    expected = state.current_version
    for commit in state.commits:
        if commit.version != expected and unknown is None:
            unknown = f"The details of commit {expected} could not be read."
        expected = commit.version - 1
        if "VACUUM" in commit.operation:
            break  # it came after every remaining commit
        if commit.timestamp is None:
            unknown = unknown or f"The time of commit {commit.version} is unknown."
        elif state.now_ms - commit.timestamp > retention:
            if commit.removed_files:
                return _vacuum_finding(state, commit, retention)
            if commit.removed_files is None:
                unknown = unknown or f"Commit {commit.version} does not say whether it removed files."
    else:
        if expected >= 0 and unknown is None:
            unknown = f"The history that could be searched starts at version {expected + 1}."
    if unknown:
        raise NotEvaluated(unknown)
    return None


def _vacuum_finding(state: TableState, commit: Commit, retention: int) -> dict:
    age = (state.now_ms - commit.timestamp) // DAY_MS
    files = f"{commit.removed_files:,} file{'' if commit.removed_files == 1 else 's'}"
    # Information only: Spark usually does not log VACUUM on S3, so it may have run
    return _finding(
        "info", "No recent VACUUM in the log",
        f"Version {commit.version} removed {files} from the table {age:,} day{'' if age == 1 else 's'} ago, and no later "
        f"VACUUM is in the log. Unless one ran without being logged, files removed longer ago than the "
        f"retention period ({_duration(retention)}) still use storage. VACUUM deletes them permanently, which limits time travel: "
        "versions that need the deleted files can no longer be read.",
        f"VACUUM {_sql_table(state.path)}",
    )


# id, name shown when the rule could not be evaluated, and the rule
RULES = [
    ("small_files", "Small files", _small_files),
    ("small_partitions", "Too many small partitions", _small_partitions),
    ("uneven_partitions", "Uneven partitions", _uneven_partitions),
    ("checkpoint_lag", "Checkpoint lag", _checkpoint_lag),
    ("no_recent_vacuum", "Recent VACUUM", _no_recent_vacuum),
]


def _known_partitions(state: TableState) -> list[Partition]:
    if state.partitions is None:
        raise NotEvaluated("The file sizes could not be read.")
    return state.partitions


def _target_file_bytes(configuration: Optional[dict]) -> int:
    """The table's target file size, such as 104857600 or 100mb. Values that are not valid are ignored."""
    match = _SIZE.fullmatch(str((configuration or {}).get("delta.targetFileSize") or "").strip())
    size = int(match[1]) * _SIZE_UNITS[(match[2] or "b")[0].lower()] if match else 0
    return size or DEFAULT_TARGET_FILE_BYTES


def _retention_ms(configuration: dict) -> int:
    """How long removed files are kept, such as "interval 1 week". Values that are not valid are ignored."""
    value = str(configuration.get("delta.deletedFileRetentionDuration") or "").strip()
    match = _DURATION.fullmatch(value)
    if not match:
        return DEFAULT_RETENTION_MS
    words = match[1].lower().split()
    units = [_DURATION_UNITS_MS.get(unit.removesuffix("s")) for unit in words[1::2]]
    if None in units:
        return DEFAULT_RETENTION_MS
    return sum(int(number) * unit for number, unit in zip(words[::2], units))


def _sql_table(path: str) -> str:
    """The table as Spark SQL. Doubling the backticks keeps the path from ending its own quotes."""
    return "delta.`" + path.replace("`", "``") + "`"


def _size(size: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024:
            break
        size /= 1024
    else:
        unit = "TB"
    return f"{size:,.1f}".removesuffix(".0") + f" {unit}"


def _duration(ms: int) -> str:
    for name in ("day", "hour", "minute"):
        number, rest = divmod(ms, _DURATION_UNITS_MS[name])
        if number and not rest:
            return f"{number:,} {name}{'' if number == 1 else 's'}"
    return f"{ms / 1000:,g} seconds"
