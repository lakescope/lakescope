"""The metadata from the JSON log: always the newest one, or said to be unknown."""
import json
import shutil

import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE_ENDPOINTS, get_json, write_commits
from deltalake import DeltaTable

from lakescope import delta_reader, main, mcp_server
from lakescope.delta_reader import CommitTooLarge, DeltaReader
from lakescope.sample_data.tables import NO_METADATA_BROKEN_KEY, break_checkpoint, clean_up_log, upload


@pytest.fixture(params=["s3", "local"])
def publish(request, s3, tmp_path, monkeypatch):
    """Makes a folder available on S3 or as a local table, and returns its path for the API."""
    def on_s3(folder):
        key = f"metadata/{tmp_path.name}/{folder.name}"
        upload(s3, folder, BUCKET, key)
        return f"s3://{BUCKET}/{key}"

    def on_disk(folder):
        monkeypatch.setattr(main, "LOCAL_ROOT", tmp_path.resolve())
        return folder.resolve().as_posix()

    return on_s3 if request.param == "s3" else on_disk


def _commit(folder, version: int) -> object:
    return folder / "_delta_log" / f"{version:020d}.json"


def _change_metadata(folder, version: int, names: list[str], partition_columns=(), **configuration) -> None:
    """Replace a commit by one that changes the comment, the columns, the partitioning and the properties."""
    fields = [{"name": name, "type": "long", "nullable": True, "metadata": {}} for name in names]
    _commit(folder, version).write_text("\n".join(json.dumps(action) for action in [
        {"commitInfo": {"timestamp": version, "operation": "CREATE OR REPLACE TABLE"}},
        {"metaData": {
            "id": "t", "name": f"since-{version}", "description": f"comment-{version}",
            "format": {"provider": "parquet", "options": {}},
            "schemaString": json.dumps({"type": "struct", "fields": fields}),
            "partitionColumns": list(partition_columns), "createdTime": version,
            "configuration": {"delta.checkpointInterval": "7", **configuration},
        }},
    ]))


def _checkpoint(folder, *, broken=True) -> None:
    DeltaTable(str(folder)).create_checkpoint()
    if broken:
        break_checkpoint(folder)


def _shown(client, path) -> tuple:
    """What every endpoint says about the metadata."""
    info, health = get_json(client, "info", path), get_json(client, "health", path)
    assert info["metadata_error"] is None and health["metadata_error"] is None
    return (info["version"], info["name"], info["description"], info["created_time"], info["configuration"],
            info["partition_columns"], [f["name"] for f in get_json(client, "schema", path)], health["checkpoint_interval"])


def test_a_change_before_the_checkpoint(client, publish, tmp_path):
    """Both ways of reading a table find it."""
    good, broken = tmp_path / "good", tmp_path / "broken"
    write_commits(good, 0, 5)
    _change_metadata(good, 3, ["id", "new"], ["new"])
    _checkpoint(good, broken=False)
    shutil.copytree(good, broken)
    break_checkpoint(broken)

    path = publish(broken)
    assert get_json(client, "info", path)["num_files"] is None  # the JSON log was read
    assert _shown(client, path) == (
        5, "since-3", "comment-3", 3, {"delta.checkpointInterval": "7"}, ["new"], ["id", "new"], 7)
    assert _shown(client, path) == _shown(client, publish(good))
    assert mcp_server._schema(main.make_reader(path), mcp_server._SchemaArguments())["partition_columns"] == ["new"]


@pytest.mark.parametrize("checkpoint, change, last", [
    (10, 150, 299),     # more than 100 commits after the checkpoint, and more than 100 before the newest one
    (10, 299, 299),
    (299, 1, 299),
])
def test_a_change_far_from_the_checkpoint(client, publish, tmp_path, checkpoint, change, last):
    folder = tmp_path / "t"
    write_commits(folder, 0, checkpoint)
    if change < checkpoint:
        _change_metadata(folder, change, ["id", "new"])
    _checkpoint(folder)
    write_commits(folder, checkpoint + 1, last)
    if change > checkpoint:
        _change_metadata(folder, change, ["id", "new"])
    version, name, *_, columns, _ = _shown(client, publish(folder))
    assert (version, name, columns) == (last, f"since-{change}", ["id", "new"])


def test_a_change_in_a_long_log_without_a_checkpoint_pointer(client, publish, tmp_path):
    folder = tmp_path / "t"
    columns = [f"c{i}" for i in range(251)]
    write_commits(folder, 0, 299)
    _change_metadata(folder, 250, columns)
    _checkpoint(folder)
    (folder / "_delta_log" / "_last_checkpoint").unlink()
    version, *_, shown, _ = _shown(client, publish(folder))
    assert (version, shown) == (299, columns)


def test_the_newest_of_several_changes(client, publish, tmp_path):
    folder = tmp_path / "t"
    write_commits(folder, 0, 60)
    for version in (2, 30, 45):
        _change_metadata(folder, version, [f"v{version}"])
    _checkpoint(folder)
    _, name, comment, *_, columns, _ = _shown(client, publish(folder))
    assert (name, comment, columns) == ("since-45", "comment-45", ["v45"])


@pytest.mark.parametrize("first", ["info", "history", "schema", "health"])
def test_a_checkpoint_that_lands_after_the_version_is_fixed(client, publish, tmp_path, monkeypatch, first):
    folder = tmp_path / "t"
    write_commits(folder, 0, 4)
    _change_metadata(folder, 2, ["id", "new"], ["new"])
    _checkpoint(folder)
    path = publish(folder)
    original = DeltaReader._list_log
    landed = []

    def list_log(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if not landed:  # right after the listing that gives the version
            landed.append(6)
            write_commits(folder, 5, 6)
            (folder / "_delta_log" / f"{6:020d}.checkpoint.parquet").write_bytes(b"not a parquet file")
            (folder / "_delta_log" / "_last_checkpoint").write_text('{"version": 6, "size": 1}')
            publish(folder)
        return result

    # The load itself lists commits too, before the snapshot is made
    monkeypatch.setattr(DeltaReader, "_commit_tags", lambda self: {})
    monkeypatch.setattr(DeltaReader, "_list_log", list_log)
    get_json(client, first, path)
    assert landed
    version, name, *_, partitions, columns, _ = _shown(client, path)
    assert (version, name, partitions, columns) == (4, "since-2", ["new"], ["id", "new"])


# --- Unknown metadata ----------------------------------------------------------------------------


def _remove(folder, monkeypatch):
    clean_up_log(folder, 6)


def _remove_one(folder, monkeypatch):
    _commit(folder, 5).unlink()


def _damage(folder, monkeypatch):
    _commit(folder, 5).write_text('{"commitInfo": {"operation": "WRITE"}}\n{"metaData": {"id"')


def _empty(folder, monkeypatch):
    _commit(folder, 5).write_text("")


def _too_large(folder, monkeypatch):
    original = DeltaReader._read_log_json

    def read(self, s3, version):
        if version == 5:
            raise CommitTooLarge(version)
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", read)


def _commit_limit(folder, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_METADATA_COMMITS", 6)  # versions 9 to 4


def _time_limit(folder, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_METADATA_SECONDS", 0)


def _listing_limit(folder, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 3)


def _no_metadata(folder, monkeypatch):
    for version in (0, 3):
        _commit(folder, version).write_text('{"commitInfo": {"operation": "WRITE"}}')


@pytest.mark.parametrize("break_log, cause", [
    (_remove, "Commit 5 is not in the log"),
    (_remove_one, "Commit 5 is not in the log"),
    (_damage, "Commit 5 could not be read"),
    (_empty, "Commit 5 could not be read"),
    (_too_large, "Commit 5 is too large to read"),
    (_commit_limit, "The newest 6 commits do not hold the table metadata and older ones were not searched"),
    (_time_limit, "The search in the log was stopped after 0 seconds, at version 9"),
    (_listing_limit, "The log has too many files to list, and version 8 may not be the newest"),
    (_no_metadata, "No commit in the log holds the table metadata"),
])
def test_unknown_metadata_is_said_to_be_unknown(client, publish, tmp_path, monkeypatch, break_log, cause):
    """The older metadata of commits 0 and 3 is never shown as the current one."""
    folder = tmp_path / "t"
    write_commits(folder, 0, 7)
    _change_metadata(folder, 3, ["old"], ["old"], **{"delta.deletedFileRetentionDuration": "interval 1 day"})
    _checkpoint(folder)
    write_commits(folder, 8, 9)
    break_log(folder, monkeypatch)
    path = publish(folder)
    newest = 8 if break_log is _listing_limit else 9
    error = f"{cause}, so the current table metadata cannot be determined"

    info = get_json(client, "info", path)
    assert info["metadata_error"] == error
    assert info["version"] == newest
    for name in ("name", "description", "partition_columns", "created_time", "configuration"):
        assert info[name] is None

    schema = client.get("/api/schema", params={"path": path})
    assert (schema.status_code, schema.json()) == (500, {"detail": error})

    health = get_json(client, "health", path)
    assert (health["metadata_error"], health["checkpoint_interval"]) == (error, None)
    reasons = {rule["id"]: rule["reason"] for rule in health["not_evaluated"]}
    assert reasons["no_recent_vacuum"] == "The table's retention period is unknown."
    if health["checkpoint_known"]:
        assert reasons["checkpoint_lag"] == "The table's checkpoint interval is unknown."

    # What does not need the metadata still works
    if break_log is not _listing_limit:
        assert get_json(client, "history", path)[0]["version"] == newest
    assert "error" in get_json(client, "files", path)

    reader = main.make_reader(path)
    answer = mcp_server._table_info(reader, mcp_server._NoArguments())
    for name in ("table_name", "table_comment", "partition_columns", "table_properties", "created_time"):
        assert answer[name] is None
    assert answer["notes"][0] == (f"{error}. The table's name, comment, creation time, partition columns and properties "
                                  "are therefore unknown.")
    answer = mcp_server._schema(reader, mcp_server._SchemaArguments())
    assert (answer["columns"], answer["partition_columns"], answer["complete"]) == (None, None, False)
    assert answer["notes"] == [f"{error}."]
    answer = mcp_server._health(reader, mcp_server._NoArguments())
    assert answer["checkpoint_interval"] is None and answer["notes"][0].startswith(error)


def test_a_damaged_commit_before_the_newest_metadata_does_not_matter(client, publish, tmp_path):
    folder = tmp_path / "t"
    write_commits(folder, 0, 7)
    _change_metadata(folder, 3, ["id", "new"])
    _checkpoint(folder)
    clean_up_log(folder, 2)
    _commit(folder, 2).write_text("{")
    assert _shown(client, publish(folder))[-2] == ["id", "new"]


def test_the_sample_table_without_metadata(client):
    path = f"s3://{BUCKET}/{NO_METADATA_BROKEN_KEY}"
    assert get_json(client, "info", path)["metadata_error"].startswith("Commit 11 is not in the log")
    assert [c["version"] for c in get_json(client, "history", path)] == [13, 12]


def test_both_ways_of_reading_return_the_same_fields(client):
    for endpoint in ("info", "health"):
        fields = [get_json(client, endpoint, path).keys() for path in (
            BROKEN_CHECKPOINT_TABLE, BROKEN_CHECKPOINT_TABLE.replace("broken", "orders"))]
        assert fields[0] == fields[1]


# --- Work ----------------------------------------------------------------------------------------


@pytest.fixture
def reads(monkeypatch):
    """The versions of the commits that are read from the JSON log."""
    seen = []
    original = DeltaReader._read_log_json

    def read(self, s3, version):
        seen.append(version)
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", read)
    return seen


def test_a_page_reads_each_commit_once(client, publish, tmp_path, reads):
    """Although the metadata is in commit 0, it costs nothing extra: the health check reads the commits as well."""
    folder = tmp_path / "t"
    write_commits(folder, 0, 199)
    _checkpoint(folder)
    path = publish(folder)
    for endpoint in TABLE_ENDPOINTS:
        get_json(client, endpoint, path)
    assert sorted(reads) == list(range(200))


def test_the_search_ends_at_the_newest_metadata(client, publish, tmp_path, reads):
    folder = tmp_path / "t"
    write_commits(folder, 0, 199)
    _change_metadata(folder, 190, ["id"])
    _checkpoint(folder)
    get_json(client, "info", publish(folder))
    # Up to 32 are read at the same time. Those that have not started when it is found are left out
    assert len(set(reads)) == len(reads)
    assert set(range(190, 200)) <= set(reads) <= set(range(200 - delta_reader.HISTORY_READS, 200))


def test_only_commits_that_other_panels_need_are_kept(client, publish, tmp_path, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_HISTORY_COMMITS", 20)
    monkeypatch.setattr(delta_reader, "MAX_HEALTH_COMMITS", 20)
    folder = tmp_path / "t"
    write_commits(folder, 0, 99)
    _checkpoint(folder)
    path = publish(folder)
    assert _shown(client, path)[-2] == ["id"]
    snapshot = main.SNAPSHOTS.get(path, lambda previous: previous)
    assert sorted(snapshot.log.commits) == list(range(80, 100))
