"""The health rules: each limit from both sides, and the findings of the health API."""
import json
import time
from dataclasses import replace

import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE
from deltalake import DeltaTable
from werkzeug.serving import WSGIRequestHandler

from lakescope import findings, main
from lakescope.delta_reader import DeltaReader
from lakescope.findings import DAY_MS, MB, Commit, Partition, TableState, evaluate
from lakescope.sample_data.tables import CUSTOMERS_KEY, SMALL_FILES_KEY, build_customers, build_small_files, upload

NOW = 1_800_000_000_000
FILE_RULES = ["small_files", "small_partitions", "uneven_partitions"]
HEALTHY = TableState(
    path="s3://lake/t", current_version=0, now_ms=NOW, configuration={}, partition_columns=[],
    partitions=[Partition((), 1, MB)], commits=[Commit(0, NOW, "WRITE", 0)],
    versions_since_checkpoint=1, checkpoint_interval=100, has_checkpoint=False,
)


def _ids(result: dict) -> tuple[list[str], list[str]]:
    return [f["id"] for f in result["findings"]], [n["id"] for n in result["not_evaluated"]]


def _files(sizes: list[int], **changes) -> TableState:
    """An unpartitioned table with these files."""
    return replace(HEALTHY, partitions=findings.group_partitions(sizes, None), **changes)


def _partitioned(sizes: list[int], **changes) -> TableState:
    """A table with one file in each partition."""
    values = [(i,) for i in range(len(sizes))]
    return replace(HEALTHY, partitions=findings.group_partitions(sizes, values), partition_columns=["day"], **changes)


def _history(*commits: tuple, **changes) -> TableState:
    """A table with these commits, oldest first: age in days, operation, removed files."""
    newest_first = [Commit(v, None if age is None else NOW - int(age * DAY_MS), op, removed)
                    for v, (age, op, removed) in enumerate(commits)][::-1]
    return replace(HEALTHY, current_version=len(commits) - 1, commits=newest_first, **changes)


# ---- Small files ----

@pytest.mark.parametrize("sizes, found", [
    ([], False),
    ([MB], False),
    ([MB] * 10, False),                       # 10 -> 1 removes 9
    ([MB] * 11, True),                        # 11 -> 1 removes 10
    ([0] * 11, True),
    ([64 * MB] * 100, True),                  # 100 -> 50 removes exactly half
    ([64 * MB] * 99 + [65 * MB], False),      # 100 -> 51
    ([128 * MB] * 100, False),
    ([1024 * MB] * 100, False),               # larger than the target
])
def test_small_files_limits(sizes, found):
    assert _ids(evaluate(_files(sizes))) == (["small_files"] if found else [], [])


def test_small_files_explains_the_numbers():
    [finding] = evaluate(_files([MB] * 100))["findings"]
    assert finding["severity"] == "warning"
    assert "merge 100 files into about 1." in finding["explanation"]
    assert "average file is 1 MB, and the target is 128 MB" in finding["explanation"]
    assert finding["command"] == "OPTIMIZE delta.`s3://lake/t`"


@pytest.mark.parametrize("value, target", [
    (None, 128 * MB), ("", 128 * MB), ("abc", 128 * MB), ("0", 128 * MB), ("-5", 128 * MB),
    ("104857600", 100 * MB), ("100mb", 100 * MB), ("100 MB", 100 * MB), ("1g", 1024 * MB), ("512b", 512),
])
def test_target_file_size(value, target):
    assert findings._target_file_bytes({"delta.targetFileSize": value}) == target
    assert findings._target_file_bytes(None) == 128 * MB


def test_the_tables_own_target_size_is_used():
    assert _ids(evaluate(_files([MB] * 100, configuration={"delta.targetFileSize": "1mb"}))) == ([], [])


def test_backticks_in_the_path_are_escaped():
    [finding] = evaluate(_files([MB] * 100, path="s3://lake/a`b``c"))["findings"]
    assert finding["command"] == "OPTIMIZE delta.`s3://lake/a``b````c`"


# ---- Partitions ----

@pytest.mark.parametrize("count, size, found", [
    (99, MB, False), (100, MB, True), (100, 128 * MB - 1, True), (100, 128 * MB, False),
])
def test_small_partitions_limits(count, size, found):
    result = evaluate(_partitioned([size] * count))
    assert _ids(result) == (["small_partitions"] if found else [], [])  # and never OPTIMIZE
    assert all(f["command"] is None for f in result["findings"])


@pytest.mark.parametrize("sizes, found", [
    ([MB] * 8 + [11 * MB], False),        # 9 partitions
    ([MB] * 9 + [10 * MB], False),
    ([MB] * 9 + [10 * MB + 1], True),
])
def test_uneven_partitions_limits(sizes, found):
    result = evaluate(_partitioned(sizes))
    assert _ids(result) == (["uneven_partitions"] if found else [], [])
    assert all(f["severity"] == "info" for f in result["findings"])


def test_a_null_partition_value_is_a_partition_of_its_own():
    partitions = findings.group_partitions([1, 2, 3], [(None,), ("a",), (None,)])
    assert partitions == [Partition((None,), 2, 4), Partition(("a",), 1, 2)]
    state = replace(HEALTHY, partition_columns=["day"],
                    partitions=[Partition((i,), 1, MB) for i in range(9)] + [Partition((None,), 1, 99 * MB)])
    [finding] = evaluate(state)["findings"]
    assert "day=null, holds 99 MB" in finding["explanation"]


# ---- Checkpoints ----

@pytest.mark.parametrize("since, interval, expected", [
    (100, 100, ([], [])), (101, 100, (["checkpoint_lag"], [])),
    (5, 5, ([], [])), (6, 5, (["checkpoint_lag"], [])),
    (None, 100, ([], ["checkpoint_lag"])),
])
def test_checkpoint_lag_limits(since, interval, expected):
    assert _ids(evaluate(replace(HEALTHY, versions_since_checkpoint=since, checkpoint_interval=interval))) == expected


# ---- VACUUM ----

FOUND, NOT_FOUND, UNKNOWN = (["no_recent_vacuum"], []), ([], []), ([], ["no_recent_vacuum"])


@pytest.mark.parametrize("commits, expected", [
    ([(400, "WRITE", 0), (300, "WRITE", 0)], NOT_FOUND),                            # append-only
    ([(9, "WRITE", 0), (7, "DELETE", 1)], NOT_FOUND),                               # exactly the retention period
    ([(9, "WRITE", 0), (7.001, "DELETE", 1)], FOUND),
    ([(9, "DELETE", 1), (8, "VACUUM END", None)], NOT_FOUND),
    ([(10, "VACUUM END", None), (9, "DELETE", 1), (1, "WRITE", 0)], FOUND),
    ([(None, "DELETE", None), (8, "VACUUM END", None), (1, "DELETE", 5)], NOT_FOUND),
    ([(9, "WRITE", None)], UNKNOWN),                                                # may have removed files
    ([(1, "WRITE", None)], NOT_FOUND),                                              # too recent to matter
    ([(None, "WRITE", 0)], UNKNOWN),
])
def test_vacuum_limits(commits, expected):
    assert _ids(evaluate(_history(*commits))) == expected


def test_vacuum_with_incomplete_history():
    state = _history((30, "WRITE", 0), (20, "WRITE", 0), (10, "WRITE", 0))
    assert _ids(evaluate(state)) == NOT_FOUND
    cleaned_up = evaluate(replace(state, commits=state.commits[:2]))
    assert _ids(cleaned_up) == UNKNOWN
    assert "starts at version 1" in cleaned_up["not_evaluated"][0]["reason"]
    for commits in ([state.commits[0], state.commits[2]], state.commits[1:], []):
        assert _ids(evaluate(replace(state, commits=commits))) == UNKNOWN
    assert _ids(evaluate(replace(state, configuration=None))) == UNKNOWN


def test_vacuum_finding_warns_and_keeps_the_retention():
    [finding] = evaluate(_history((9, "DELETE", 3)))["findings"]
    assert finding["severity"] == "info"
    assert "removed 3 files from the table 9 days ago" in finding["explanation"]
    assert "limits time travel" in finding["explanation"]
    assert finding["command"] == "VACUUM delta.`s3://lake/t`"  # no RETAIN, so the table's own retention applies


@pytest.mark.parametrize("value, days", [
    (None, 7), ("", 7), ("abc", 7), ("interval 2 months", 7), ("7", 7),
    ("interval 1 week", 7), ("interval 30 days", 30), ("30 days", 30), ("INTERVAL 1 DAY 12 HOURS", 1.5),
])
def test_retention(value, days):
    assert findings._retention_ms({"delta.deletedFileRetentionDuration": value}) == days * DAY_MS


@pytest.mark.parametrize("operation, parameters, reported, expected", [
    ("DELETE", {}, 3, 3), ("DELETE", {}, None, None),
    ("WRITE", {"mode": "Append"}, None, 0), ("WRITE", {"mode": "Overwrite"}, None, None),
    ("STREAMING UPDATE", {"outputMode": "Append"}, None, 0), ("ADD COLUMNS", {}, None, 0),
    ("WRITE", "not an object", None, None),
])
def test_removed_files(operation, parameters, reported, expected):
    assert findings.removed_files(operation, parameters, reported) == expected


# ---- All rules ----

def test_a_failing_rule_does_not_stop_the_others(monkeypatch):
    def fail(state):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(findings, "RULES", [("broken", "Broken", fail), *findings.RULES])
    result = evaluate(_files([MB] * 100))
    assert _ids(result) == (["small_files"], ["broken"])
    assert "secret detail" not in json.dumps(result)


def test_warnings_come_first():
    state = _partitioned([MB] * 99 + [20 * MB], versions_since_checkpoint=101)
    assert _ids(evaluate(state))[0] == ["small_partitions", "checkpoint_lag", "uneven_partitions"]


# ---- API ----

def _health(client, path: str) -> dict:
    res = client.get("/api/health", params={"path": path})
    assert res.status_code == 200, res.text
    return res.json()


def test_healthy_tables(client):
    assert _ids(_health(client, TABLE)) == ([], [])
    assert _ids(_health(client, f"s3://{BUCKET}/{CUSTOMERS_KEY}")) == ([], [])  # one small file


def test_small_files_table(client):
    path = f"s3://{BUCKET}/{SMALL_FILES_KEY}"
    health = _health(client, path)
    assert _ids(health) == (["small_files"], [])
    assert "12 files into about 1." in health["findings"][0]["explanation"]
    assert health["findings"][0]["command"] == f"OPTIMIZE delta.`{path}`"


def test_fallback_lists_the_file_rules_as_not_evaluated(client):
    assert _ids(_health(client, BROKEN_CHECKPOINT_TABLE)) == ([], FILE_RULES)


def test_unknown_file_sizes(client, monkeypatch):
    def fail(*args):
        raise ValueError("secret detail")

    monkeypatch.setattr(findings, "group_partitions", fail)
    assert _ids(_health(client, TABLE)) == ([], FILE_RULES)
    monkeypatch.undo()
    with pytest.raises(ValueError):
        findings.group_partitions([1, None], None)


def _old_delete(table) -> None:
    """Add a commit from 1970 that removed a file."""
    log = table / "_delta_log"
    version = len(list(log.glob("*.json")))
    (log / f"{version:020d}.json").write_text(json.dumps({"commitInfo": {
        "timestamp": 0, "operation": "DELETE", "operationParameters": {}, "operationMetrics": {"numRemovedFiles": 1},
    }}))


def test_vacuum_finding_with_a_backtick_in_the_path(s3, client, tmp_path):
    build_customers(tmp_path)
    _old_delete(tmp_path)
    upload(s3, tmp_path, BUCKET, "findings/a`b")
    health = _health(client, f"s3://{BUCKET}/findings/a`b")
    assert _ids(health) == FOUND
    assert health["findings"][0]["command"] == f"VACUUM delta.`s3://{BUCKET}/findings/a``b`"


def test_history_already_cleaned_up(s3, client, tmp_path):
    build_small_files(tmp_path)
    DeltaTable(str(tmp_path)).create_checkpoint()
    for v in range(5):
        (tmp_path / "_delta_log" / f"{v:020d}.json").unlink()
    upload(s3, tmp_path, BUCKET, "findings/cleaned-up")
    health = _health(client, f"s3://{BUCKET}/findings/cleaned-up")
    assert _ids(health) == (["small_files"], ["no_recent_vacuum"])


@pytest.mark.parametrize("path", [TABLE, BROKEN_CHECKPOINT_TABLE])
def test_the_rules_make_no_s3_requests(client, monkeypatch, path):
    requests = []
    monkeypatch.setattr(WSGIRequestHandler, "log_request", lambda self, *args: requests.append(self.requestline))
    _health(client, path)
    with_rules = sorted(requests)
    requests.clear()
    main.SNAPSHOTS.clear()
    monkeypatch.setattr(DeltaReader, "_partitions", lambda *args: None)
    monkeypatch.setattr(DeltaReader, "_findings", lambda *args: {})
    _health(client, path)
    assert with_rules == sorted(requests) != []


def test_one_million_files_are_grouped_quickly():
    count = 1_000_000
    started = time.perf_counter()
    partitions = findings.group_partitions([MB] * count, ((i % 1000,) for i in range(count)))
    result = evaluate(replace(HEALTHY, partitions=partitions, partition_columns=["day"]))
    assert _ids(result)[0] == ["small_files"]
    assert time.perf_counter() - started < 10  # about 0.3 s on a laptop; generous for slow CI machines
