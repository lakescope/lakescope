"""Commit history: metrics by writer, and completeness of the JSON-log fallback."""
import json

import pyarrow as pa
import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE
from deltalake import DeltaTable, write_deltalake

from lakescope.delta_reader import DeltaReader, _commit_metrics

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
