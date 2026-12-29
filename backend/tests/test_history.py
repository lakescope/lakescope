"""Commit history: metrics by writer, and completeness of the JSON-log fallback."""
import io
import json

import pyarrow as pa
import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE, get_json, write_commits
from deltalake import DeltaTable, write_deltalake

from lakescope import delta_reader, main
from lakescope.delta_reader import DeltaReader, _commit_metrics
from lakescope.sample_data.tables import break_checkpoint, build_no_commit_info, upload

OPERATIONS_KEY = "history/operations.delta"


def _build_operations(path: str) -> None:
    """A table with one commit for each delta-rs operation that adds or removes files."""
    write_deltalake(path, pa.table({"id": list(range(10))}))
    write_deltalake(path, pa.table({"id": [20, 21]}), mode="append")
    DeltaTable(path).delete("id < 3")
    DeltaTable(path).delete("id = 20 or id = 21")
    DeltaTable(path).update(updates={"id": "100"}, predicate="id = 5")
    (
        DeltaTable(path)
        .merge(pa.table({"id": [6, 55]}), "t.id = s.id", source_alias="s", target_alias="t")
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute()
    )
    write_deltalake(path, pa.table({"id": [7]}), mode="append")
    DeltaTable(path).optimize.compact()
    write_deltalake(path, pa.table({"id": [8]}), mode="overwrite")
    DeltaTable(path).restore(6)


def test_file_metrics_match_the_log(s3, client, tmp_path):
    table = tmp_path / "operations.delta"
    _build_operations(str(table))
    expected = {}
    for f in table.rglob("*"):
        if f.is_file():
            s3.upload_file(str(f), BUCKET, f"{OPERATIONS_KEY}/{f.relative_to(table).as_posix()}")
    for f in (table / "_delta_log").glob("*.json"):
        actions = [json.loads(line) for line in f.read_text().splitlines()]
        expected[int(f.stem)] = (sum("add" in a for a in actions), sum("remove" in a for a in actions))

    commits = client.get("/api/history", params={"path": f"s3://{BUCKET}/{OPERATIONS_KEY}"}).json()
    assert {c["operation"] for c in commits} == {
        "WRITE", "DELETE", "UPDATE", "MERGE", "OPTIMIZE", "RESTORE",
    }
    assert {c["version"]: (c["num_added_files"], c["num_removed_files"]) for c in commits} == expected


@pytest.mark.parametrize("path", [TABLE, BROKEN_CHECKPOINT_TABLE])
def test_file_metrics_add_up_to_the_live_files(client, path):
    commits = client.get("/api/history", params={"path": path}).json()
    live = client.get("/api/info", params={"path": TABLE}).json()["num_files"]
    assert sum((c["num_added_files"] or 0) - (c["num_removed_files"] or 0) for c in commits) == live


@pytest.mark.parametrize("metrics, added, removed", [
    ({"numFiles": "3", "numOutputRows": "9"}, 3, None),
    ({"numAddedFiles": "0", "numRemovedFiles": "2"}, 0, 2),
    ({"numTargetFilesAdded": "1", "numTargetFilesRemoved": "4"}, 1, 4),
    ({"numFilesToDelete": 20}, None, None),  # VACUUM deletes files that are no longer live
    ({"numDeletedFiles": 20}, None, None),
    (None, None, None),
])
def test_file_metrics_by_name(metrics, added, removed):
    result = _commit_metrics({"operationMetrics": metrics})
    assert (result["num_added_files"], result["num_removed_files"]) == (added, removed)


def test_fallback_history_goes_back_to_commit_0(client):
    versions = [
        [c["version"] for c in client.get("/api/history", params={"path": path}).json()]
        for path in (TABLE, BROKEN_CHECKPOINT_TABLE)
    ]
    assert versions[1] == versions[0]
    assert versions[1][-1] == 0


@pytest.mark.parametrize("start", [0, 1, 3])
def test_log_listing_includes_the_first_version(s3, start):
    reader = DeltaReader(TABLE, None, "us-east-1")
    assert reader._list_log_versions(s3, from_version=start)[0] == start


# Commits without commitInfo, which the Delta protocol allows. delta-rs leaves them out of its history

@pytest.fixture(params=["s3", "local"])
def publish(request, s3, tmp_path, monkeypatch):
    """Makes a folder readable through the API, on S3 or on disk, and returns the path to ask for."""
    def to_s3(folder):
        upload(s3, folder, BUCKET, f"history/{tmp_path.name}")
        return f"s3://{BUCKET}/history/{tmp_path.name}"

    def to_disk(folder):
        monkeypatch.setattr(main, "LOCAL_ROOT", folder.resolve())
        return folder.resolve().as_posix()

    return to_s3 if request.param == "s3" else to_disk


def _replace(folder, version: int, *actions: dict) -> None:
    (folder / "_delta_log" / f"{version:020d}.json").write_text("\n".join(json.dumps(a) for a in actions))


TXN = {"txn": {"appId": "a", "version": 1}}


@pytest.mark.parametrize("broken", [False, True])
def test_a_commit_without_info_is_unknown_and_moves_no_versions(client, publish, tmp_path, broken):
    build_no_commit_info(tmp_path)
    if broken:
        DeltaTable(str(tmp_path)).create_checkpoint()
        break_checkpoint(tmp_path)
    path = publish(tmp_path)

    commits = get_json(client, "history", path)
    assert [(c["version"], c["operation"]) for c in commits] == [
        (5, "WRITE"), (4, "UNKNOWN"), (3, "OPTIMIZE"), (2, "WRITE"), (1, "WRITE"), (0, "WRITE"),
    ]
    assert commits[1] == {
        "version": 4, "timestamp": None, "operation": "UNKNOWN", "user": "unknown",
        "num_added_files": None, "num_removed_files": None, "num_output_rows": None, "num_deleted_rows": None,
        "execution_time_ms": None, "size_bytes": None,
        "parameters": {"note": "The log has no information about this commit"},
    }
    assert [c["version"] for c in get_json(client, "history", path, limit=3)] == [5, 4, 3]

    health = get_json(client, "health", path)
    assert health["last_optimize"]["version"] == 3
    assert (health["commits_without_info"], health["commits_skipped"]) == (1, 0)


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("missing", [[0], [5], [2, 3], [0, 1, 2, 3, 4, 5]])
def test_versions_wherever_the_info_is_missing(client, publish, tmp_path, missing, broken):
    write_commits(tmp_path, 0, 5)
    DeltaTable(str(tmp_path)).create_checkpoint()
    for v in missing:
        actions = [json.loads(line) for line in (tmp_path / "_delta_log" / f"{v:020d}.json").read_text().splitlines()]
        _replace(tmp_path, v, *([a for a in actions if "commitInfo" not in a] or [TXN]))
    if broken:
        break_checkpoint(tmp_path)
    commits = get_json(client, "history", publish(tmp_path))
    # write_commits uses the version as the timestamp
    assert [(c["version"], c["timestamp"]) for c in commits] == [
        (v, None if v in missing else v) for v in range(5, -1, -1)
    ]


@pytest.mark.parametrize("broken", [False, True])
def test_versions_of_a_log_that_was_cleaned_up(client, publish, tmp_path, broken):
    write_commits(tmp_path, 0, 5)
    DeltaTable(str(tmp_path)).create_checkpoint()
    _replace(tmp_path, 4, TXN)
    for v in range(3):
        (tmp_path / "_delta_log" / f"{v:020d}.json").unlink()
    if broken:
        break_checkpoint(tmp_path)
    commits = get_json(client, "history", publish(tmp_path))
    assert [(c["version"], c["timestamp"]) for c in commits] == [(5, 5), (4, None), (3, 3)]


@pytest.mark.parametrize("broken", [False, True])
def test_the_vacuum_rule_names_the_right_commit(client, publish, tmp_path, broken):
    """Timestamps are in 1970, so the removal is older than any retention period."""
    write_commits(tmp_path, 0, 5)
    DeltaTable(str(tmp_path)).create_checkpoint()
    _replace(tmp_path, 2, {"commitInfo": {
        "timestamp": 2, "operation": "DELETE", "operationParameters": {}, "operationMetrics": {"numRemovedFiles": "3"},
    }})
    for v in (3, 5):
        _replace(tmp_path, v, {"commitInfo": {
            "timestamp": v, "operation": "WRITE", "operationParameters": {"mode": "Append"},
        }})
    _replace(tmp_path, 4, TXN)
    if broken:
        break_checkpoint(tmp_path)
    health = get_json(client, "health", publish(tmp_path))
    [finding] = [f for f in health["findings"] if f["id"] == "no_recent_vacuum"]
    assert finding["explanation"].startswith("Version 2 removed 3 files")


@pytest.mark.parametrize("broken", [False, True])
def test_a_commit_without_info_makes_the_vacuum_rule_unsure(client, publish, tmp_path, broken):
    build_no_commit_info(tmp_path)
    if broken:
        DeltaTable(str(tmp_path)).create_checkpoint()
        break_checkpoint(tmp_path)
    reasons = {n["id"]: n["reason"] for n in get_json(client, "health", publish(tmp_path))["not_evaluated"]}
    assert reasons["no_recent_vacuum"] == "The time of commit 4 is unknown."


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("info", [
    {}, {"timestamp": 3}, {"timestamp": 3, "operation": None},
    {"timestamp": 3, "operation": 17}, {"timestamp": 3, "operation": ["VACUUM"]},
])
def test_incomplete_info(client, publish, tmp_path, info, broken):
    write_commits(tmp_path, 0, 5)
    DeltaTable(str(tmp_path)).create_checkpoint()
    _replace(tmp_path, 3, TXN, {"commitInfo": info})
    if broken:
        break_checkpoint(tmp_path)
    path = publish(tmp_path)
    commits = get_json(client, "history", path)
    assert [c["version"] for c in commits] == [5, 4, 3, 2, 1, 0]
    assert (commits[2]["operation"], commits[2]["timestamp"]) == ("UNKNOWN", info.get("timestamp"))
    health = get_json(client, "health", path)
    assert health["commits_without_info"] == 1
    assert health["last_vacuum"] is None


@pytest.mark.parametrize("broken", [False, True])
def test_a_line_separator_inside_a_value_does_not_end_the_line(client, publish, tmp_path, broken):
    write_commits(tmp_path, 0, 2)
    DeltaTable(str(tmp_path)).create_checkpoint()
    line = json.dumps({"commitInfo": {"timestamp": 1, "operation": "WRITE", "userName": "a\u2028b"}}, ensure_ascii=False)
    (tmp_path / "_delta_log" / f"{1:020d}.json").write_text(line, encoding="utf-8")
    if broken:
        break_checkpoint(tmp_path)
    assert get_json(client, "history", publish(tmp_path))[1]["user"] == "a\u2028b"


def test_commit_info_is_found_after_other_actions(client, tmp_path, monkeypatch):
    """Also across the parts in which a file is read."""
    monkeypatch.setattr(delta_reader, "LOG_CHUNK_BYTES", 7)
    monkeypatch.setattr(main, "LOCAL_ROOT", tmp_path.resolve())
    write_commits(tmp_path, 0, 2)
    _replace(tmp_path, 1, TXN, TXN, {"commitInfo": {"timestamp": 1, "operation": "MERGE"}}, TXN)
    commits = get_json(client, "history", tmp_path.resolve().as_posix())
    assert [(c["version"], c["operation"]) for c in commits] == [(2, "WRITE"), (1, "MERGE"), (0, "WRITE")]


def test_a_listing_that_stops_early_does_not_hide_the_newest_commits(s3, monkeypatch):
    reader = DeltaReader(TABLE, None, "us-east-1")
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 2)
    assert [c["version"] for c in reader._read_history(13, 1000)] == list(range(13, -1, -1))
    assert [c["version"] for c in reader._read_history(13, 3)] == [13, 12, 11]


def test_only_the_start_of_a_large_commit_is_read(client, publish, tmp_path, monkeypatch):
    """commitInfo is used if it is there. Otherwise the commit is NOT READ, not UNKNOWN."""
    monkeypatch.setattr(delta_reader, "MAX_LOG_FILE_BYTES", 1000)
    monkeypatch.setattr(delta_reader, "LOG_CHUNK_BYTES", 300)
    write_commits(tmp_path, 0, 5)
    DeltaTable(str(tmp_path)).create_checkpoint()
    append = {"timestamp": 1, "operation": "MERGE", "operationParameters": {"mode": "Append"}}  # removes nothing
    info = {"commitInfo": append}
    _replace(tmp_path, 5, {"commitInfo": {**append, "operation": "WRITE"}})
    big = {"txn": {"appId": "x" * 2000, "version": 1}}
    _replace(tmp_path, 4, info, big)
    _replace(tmp_path, 3, big, info)
    _replace(tmp_path, 2, TXN, big)
    path = publish(tmp_path)

    commits = get_json(client, "history", path)
    assert [(c["version"], c["operation"]) for c in commits] == [
        (5, "WRITE"), (4, "MERGE"), (3, "NOT READ"), (2, "NOT READ"), (1, "WRITE"), (0, "WRITE"),
    ]
    assert commits[2]["parameters"] == {"note": "Commit file is too large to read"}
    health = get_json(client, "health", path)
    assert (health["commits_skipped"], health["commits_without_info"]) == (2, 0)
    reasons = {n["id"]: n["reason"] for n in health["not_evaluated"]}
    assert reasons["no_recent_vacuum"] == "The details of commit 3 could not be read."


@pytest.mark.parametrize("extra, operation", [(0, "UNKNOWN"), (1, "NOT READ")])
def test_the_size_limit_of_a_commit(client, tmp_path, monkeypatch, extra, operation):
    write_commits(tmp_path, 0, 1)
    _replace(tmp_path, 1, TXN)
    size = (tmp_path / "_delta_log" / f"{1:020d}.json").stat().st_size
    monkeypatch.setattr(delta_reader, "MAX_LOG_FILE_BYTES", size - extra)
    monkeypatch.setattr(main, "LOCAL_ROOT", tmp_path.resolve())
    assert get_json(client, "history", tmp_path.resolve().as_posix())[0]["operation"] == operation


@pytest.mark.parametrize("limit, lines", [(4, [b"ab"]), (6, [b"ab", b"cd"]), (7, [b"ab", b"cd", b"e"])])
def test_a_line_cut_by_the_limit_is_left_out(limit, lines):
    assert list(delta_reader._lines(io.BytesIO(b"ab\ncd\ne"), limit + 1 if limit == 7 else limit)) == lines
