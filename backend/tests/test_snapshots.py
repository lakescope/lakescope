"""Sharing a loaded table between requests: one load per page view, and never outdated or mixed data."""
import json
import shutil
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ReadTimeoutError
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE, TABLE_ENDPOINTS, get_json, write_commits
from deltalake import DeltaTable, write_deltalake
from fastapi.testclient import TestClient
from werkzeug.serving import WSGIRequestHandler

from lakescope import delta_reader, main, snapshots
from lakescope.delta_reader import DeltaReader
from lakescope.sample_data.tables import (
    _append_orders,
    _table,
    break_checkpoint,
    remove_commit_info,
    upload,
)
from lakescope.snapshots import Once, SharedList, SnapshotStore, parse_max_tables


@pytest.fixture
def requests(monkeypatch):
    """The requests that reach the S3 emulator."""
    monkeypatch.setattr(main, "AWS_REGION", "us-east-1")  # finding the region would take requests too
    seen = []
    monkeypatch.setattr(WSGIRequestHandler, "log_request", lambda self, *args: seen.append(self.requestline))
    return seen


@pytest.fixture
def expired(monkeypatch):
    """Call it to end the time during which a snapshot is served without looking for new commits."""
    return lambda: monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)


@pytest.fixture(params=["s3", "local"])
def table(request, s3, tmp_path, monkeypatch):
    """A growing table on S3 or on disk: its path for the API, its folder, and how to publish changes to it."""
    folder = tmp_path.resolve() / "grow.delta"
    for i in range(3):
        _append_orders(folder, i)
    if request.param == "local":
        monkeypatch.setattr(main, "LOCAL_ROOT", folder)
        return folder.as_posix(), folder, lambda: None
    key = f"snapshots/{tmp_path.name}"
    upload(s3, folder, BUCKET, key)
    return f"s3://{BUCKET}/{key}", folder, lambda: upload(s3, folder, BUCKET, key)


def _view(client, *paths) -> list[dict]:
    """Open pages the way the UI does, with all requests at once. Returns the results of each page."""
    calls = [(endpoint, {"path": path, **({"limit": 200} if endpoint == "history" else {})})
             for path in paths for endpoint in TABLE_ENDPOINTS]
    with ThreadPoolExecutor(len(calls)) as pool:
        responses = list(pool.map(
            lambda call: TestClient(client.app, base_url="http://localhost").get(f"/api/{call[0]}", params=call[1]),
            calls,
        ))
    assert [r.status_code for r in responses] == [200] * len(calls)
    results = [r.json() for r in responses]
    return [dict(zip(TABLE_ENDPOINTS, results[i:i + 5])) for i in range(0, len(results), 5)]


def _versions(page: dict) -> tuple:
    return page["info"]["version"], page["history"][0]["version"], page["health"]["current_version"]


def _paths(page: dict) -> set[str]:
    return {f["path"] for f in page["files"]["files"]}


def _live_paths(folder) -> set[str]:
    return set(DeltaTable(str(folder)).get_add_actions().column("path").to_pylist())


def test_a_page_view_reads_a_long_log_once(s3, client, tmp_path, requests, loads):
    write_commits(tmp_path, 0, 259)
    upload(s3, tmp_path, BUCKET, "snapshots/long")
    path = f"s3://{BUCKET}/snapshots/long"
    requests.clear()
    # Three pages at once cost about as much as one
    for page in _view(client, path, path, path):
        assert _versions(page) == (259, 259, 259)
        assert len(page["history"]) == 200
    assert loads == [path]
    # delta-rs reads every commit twice to load the table, and LakeScope once more for the history
    assert 3 * 260 <= len(requests) < 3.2 * 260

    requests.clear()
    _view(client, path)
    assert len(requests) == 2  # health looks for the last checkpoint


@pytest.mark.parametrize("path", [TABLE, BROKEN_CHECKPOINT_TABLE])
def test_simultaneous_requests_cause_one_load(client, loads, path):
    [page] = _view(client, path)
    assert loads == [path]
    assert _versions(page) == (13, 13, 13)


def test_the_fallback_reads_each_commit_once(client, requests):
    _view(client, BROKEN_CHECKPOINT_TABLE)
    commits = Counter(r for r in requests if r.split()[1].endswith(".json"))
    commits.pop(f"GET /{BROKEN_CHECKPOINT_TABLE[5:]}/_delta_log/{13:020d}.json HTTP/1.1")  # delta-rs tries it too
    assert list(commits.values()) == [1] * 13


def test_sharing_does_not_change_the_responses(client, monkeypatch):
    for path in (TABLE, BROKEN_CHECKPOINT_TABLE):
        shared = _view(client, path)
        monkeypatch.setattr(main.SNAPSHOTS, "max_tables", 0)
        assert _view(client, path) == shared
        monkeypatch.undo()


def test_spellings_of_a_path_share_one_load(client, loads):
    for path in (TABLE, f"{TABLE}/"):
        assert client.get("/api/info", params={"path": path}).json()["path"] == TABLE
    assert loads == [TABLE]


def test_the_allowlist_applies_to_loaded_tables(client, monkeypatch):
    assert client.get("/api/info", params={"path": TABLE}).status_code == 200
    monkeypatch.setattr(main, "ALLOWED_BUCKETS", frozenset({"another-bucket"}))
    assert client.get("/api/info", params={"path": TABLE}).status_code == 403


def test_new_commits_are_added_without_loading_again(client, table, loads, expired):
    path, folder, publish = table
    [before] = _view(client, path)
    assert _versions(before) == (2, 2, 2)
    for i in (3, 4):
        _append_orders(folder, i)
    publish()
    assert _view(client, path) == [before]  # within the reuse period
    expired()
    [after] = _view(client, path)
    assert _versions(after) == (4, 4, 4)
    assert [c["version"] for c in after["history"]] == [4, 3, 2, 1, 0]
    assert after["history"][2:] == before["history"]
    assert _paths(after) == _live_paths(folder)
    assert loads == [path]


def test_a_new_commit_without_info_keeps_the_versions(client, table, loads, expired):
    path, folder, publish = table
    [before] = _view(client, path)
    for i in (3, 4):
        _append_orders(folder, i)
    remove_commit_info(folder, 3)
    publish()
    expired()
    [after] = _view(client, path)
    assert [(c["version"], c["operation"]) for c in after["history"][:2]] == [(4, "WRITE"), (3, "UNKNOWN")]
    assert after["history"][2:] == before["history"]
    assert loads == [path]


def test_a_commit_without_info_costs_no_more_requests(s3, client, tmp_path, requests):
    counts = []
    for name in ("all-info", "one-without"):
        folder = tmp_path / name
        write_commits(folder, 0, 59)
        DeltaTable(str(folder)).create_checkpoint()
        if name == "one-without":
            (folder / "_delta_log" / f"{30:020d}.json").write_text('{"txn": {"appId": "a", "version": 1}}')
        upload(s3, folder, BUCKET, f"snapshots/{name}")
        requests.clear()
        [page] = _view(client, f"s3://{BUCKET}/snapshots/{name}")
        assert [c["version"] for c in page["history"]] == list(range(59, -1, -1))
        commits = Counter(r.split()[1] for r in requests if r.startswith("GET") and ".json" in r)
        counts.append(sum(commits.values()))
    assert counts == [60, 60]


def test_an_unchanged_table_is_only_checked(client, requests, loads, expired):
    first = _view(client, TABLE)
    expired()
    requests.clear()
    assert client.get("/api/info", params={"path": TABLE}).json() == first[0]["info"]
    assert len(requests) == 1
    assert loads == [TABLE]


@pytest.mark.parametrize("commits", [2, 3, 6])
def test_a_recreated_table_shows_only_its_new_data(client, table, loads, expired, commits):
    """With fewer, as many and more commits than before. delta-rs itself would mix the two in the last case."""
    path, folder, publish = table
    _view(client, path)
    shutil.rmtree(folder)
    for i in range(commits):
        write_deltalake(str(folder), _table(other=[i]), mode="append")
    publish()
    expired()
    [page] = _view(client, path)
    assert _versions(page) == (commits - 1,) * 3
    assert _paths(page) == _live_paths(folder)
    assert len(page["history"]) == commits
    assert [f["name"] for f in page["schema"]] == ["other"]
    assert loads == [path, path]


def test_a_failed_update_loads_the_table_again(client, table, loads, expired, monkeypatch):
    path, folder, publish = table
    _view(client, path)
    _append_orders(folder, 3)
    publish()
    expired()

    def fail(self):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(DeltaTable, "update_incremental", fail)
    assert client.get("/api/info", params={"path": path}).json()["version"] == 3
    assert loads == [path, path]


def test_an_update_that_finds_nothing_loads_the_table_again(client, table, loads, expired, monkeypatch):
    path, folder, publish = table
    _view(client, path)
    _append_orders(folder, 3)
    publish()
    expired()
    monkeypatch.setattr(DeltaTable, "update_incremental", lambda self: None)
    assert client.get("/api/info", params={"path": path}).json()["version"] == 3
    assert loads == [path, path]


def test_new_credentials_load_the_table_again(client, loads, expired, monkeypatch):
    client.get("/api/info", params={"path": TABLE})
    monkeypatch.setenv("AWS_SESSION_TOKEN", "renewed")
    expired()
    assert client.get("/api/info", params={"path": TABLE}).status_code == 200
    assert loads == [TABLE, TABLE]


@pytest.fixture
def aws_files(monkeypatch, tmp_path):
    """Credentials from a profile instead of the environment. Returns the credentials file."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)
    credentials, config = tmp_path / "credentials", tmp_path / "config"
    credentials.write_text("[base]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
    config.write_text("[profile reader]\nrole_arn = arn:aws:iam::123456789012:role/reader\nsource_profile = base\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    return credentials


@pytest.mark.parametrize("profile", ["base", "reader"])
def test_a_profile_does_not_load_an_unchanged_table_again(client, aws_files, loads, expired, monkeypatch, profile):
    """Including a role, for which every new session would get other temporary credentials."""
    monkeypatch.setattr(main, "AWS_PROFILE", profile)
    expired()
    for _ in range(3):
        assert client.get("/api/info", params={"path": TABLE}).status_code == 200
    assert loads == [TABLE]


def test_edited_aws_files_are_noticed(aws_files):
    def key():
        return delta_reader._resolve_storage_options("base", "us-east-1")["AWS_ACCESS_KEY_ID"]

    assert key() == "testing"
    aws_files.write_text("[base]\naws_access_key_id = renewed\naws_secret_access_key = testing\n")
    assert key() == "renewed"


@pytest.mark.parametrize("endpoint, method", [("info", "_list_commits"), ("health", "_list_checkpoints")])
def test_a_timeout_does_not_drop_the_loaded_table(client, loads, expired, monkeypatch, endpoint, method):
    def time_out(*args):
        raise ReadTimeoutError(endpoint_url="http://s3")

    _view(client, TABLE)
    expired()
    with monkeypatch.context() as m:
        m.setattr(DeltaReader, method, time_out)
        assert client.get(f"/api/{endpoint}", params={"path": TABLE}).status_code == 504
    _view(client, TABLE)
    assert loads == [TABLE]


def test_a_timeout_while_reading_the_history_is_not_kept(client, loads, monkeypatch):
    def time_out(*args):
        raise ReadTimeoutError(endpoint_url="http://s3")

    with monkeypatch.context() as m:
        m.setattr(DeltaReader, "_read_commit_info", time_out)
        assert client.get("/api/history", params={"path": TABLE}).status_code == 504
    assert client.get("/api/history", params={"path": TABLE}).status_code == 200
    assert loads == [TABLE, TABLE]


def test_a_failed_load_is_shared_but_not_kept(client, monkeypatch):
    calls = []
    original = DeltaReader._load

    def fail(self):
        calls.append(self.path)
        time.sleep(0.5)  # until the other requests wait for it
        raise RuntimeError("secret detail")

    monkeypatch.setattr(DeltaReader, "_load", fail)
    with ThreadPoolExecutor(5) as pool:
        statuses = list(pool.map(
            lambda e: TestClient(client.app, base_url="http://localhost").get(f"/api/{e}", params={"path": TABLE}),
            TABLE_ENDPOINTS,
        ))
    assert [r.status_code for r in statuses] == [500] * 5
    assert calls == [TABLE]
    monkeypatch.setattr(DeltaReader, "_load", original)
    _view(client, TABLE)


def test_a_failed_history_does_not_affect_other_panels_and_is_retried(client, monkeypatch, loads):
    def fail(*args):
        raise RuntimeError("secret detail")

    with monkeypatch.context() as m:
        m.setattr(DeltaReader, "_read_commit_info", fail)
        assert client.get("/api/info", params={"path": TABLE}).status_code == 200
        assert client.get("/api/history", params={"path": TABLE}).status_code == 500
    assert client.get("/api/history", params={"path": TABLE}).status_code == 200
    assert loads == [TABLE, TABLE]


def test_a_repaired_checkpoint_is_noticed(s3, client, tmp_path, expired):
    folder = tmp_path / "repaired.delta"
    _append_orders(folder, 0)
    DeltaTable(str(folder)).create_checkpoint()
    good = tmp_path / "good.delta"
    shutil.copytree(folder, good)
    break_checkpoint(folder)
    upload(s3, folder, BUCKET, "snapshots/repaired")
    path = f"s3://{BUCKET}/snapshots/repaired"
    assert client.get("/api/info", params={"path": path}).json()["num_files"] is None
    upload(s3, good, BUCKET, "snapshots/repaired")
    expired()
    assert client.get("/api/info", params={"path": path}).json()["num_files"] == 2


def test_fallback_panels_ignore_commits_that_land_meanwhile(s3, client, tmp_path):
    folder = tmp_path / "busy.delta"
    _append_orders(folder, 0)
    DeltaTable(str(folder)).create_checkpoint()
    break_checkpoint(folder)
    upload(s3, folder, BUCKET, "snapshots/busy")
    path = f"s3://{BUCKET}/snapshots/busy"
    assert client.get("/api/info", params={"path": path}).json()["version"] == 0
    s3.put_object(Bucket=BUCKET, Key=f"snapshots/busy/_delta_log/{1:020d}.json",
                  Body=json.dumps({"commitInfo": {"operation": "WRITE"}}).encode())
    assert [c["version"] for c in client.get("/api/history", params={"path": path}).json()] == [0]
    assert client.get("/api/health", params={"path": path}).json()["current_version"] == 0


@pytest.mark.parametrize("order", [("info", "schema"), ("schema", "info")])
def test_fallback_panels_ignore_a_schema_change_that_lands_during_the_load(client, table, monkeypatch, expired, order):
    """The version and the metadata belong together, whichever of them is asked for first."""
    path, folder, publish = table
    DeltaTable(str(folder)).create_checkpoint()
    break_checkpoint(folder)
    publish()
    original = DeltaReader._list_log
    landed = []

    def list_log(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if not landed:  # right after the first listing
            landed.append(3)
            schema = {"type": "struct", "fields": [{"name": "new", "type": "long", "nullable": True, "metadata": {}}]}
            (folder / "_delta_log" / f"{3:020d}.json").write_text("\n".join(json.dumps(action) for action in [
                {"commitInfo": {"timestamp": 3, "operation": "REPLACE COLUMNS"}},
                {"metaData": {"id": "t", "format": {"provider": "parquet", "options": {}}, "createdTime": 0,
                              "schemaString": json.dumps(schema), "partitionColumns": [], "configuration": {}}},
            ]))
            publish()
        return result

    def view() -> tuple:
        answers = {endpoint: get_json(client, endpoint, path) for endpoint in order}
        info = answers["info"]
        return info["version"], info["partition_columns"], [field["name"] for field in answers["schema"]]

    # The load itself lists commits too, before the snapshot is made
    monkeypatch.setattr(DeltaReader, "_commit_tags", lambda self: {})
    monkeypatch.setattr(DeltaReader, "_list_log", list_log)
    assert view() == (2, ["day"], ["id", "day"])
    assert landed
    expired()
    assert view() == (3, [], ["new"])


def test_a_disabled_store_loads_every_time(client, loads, monkeypatch):
    monkeypatch.setattr(main.SNAPSHOTS, "max_tables", 0)
    _view(client, TABLE)
    assert loads == [TABLE] * 5
    assert len(main.SNAPSHOTS) == 0


def test_only_columns_in_use_are_kept(client):
    client.get("/api/info", params={"path": TABLE})
    snapshot = main.SNAPSHOTS.get(TABLE, lambda previous: previous)
    assert set(snapshot.files.column_names) <= delta_reader.FILE_COLUMNS | {"partition.day"}


def test_a_snapshot_does_not_show_its_credentials(client, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-log")
    client.get("/api/info", params={"path": TABLE})
    snapshot = main.SNAPSHOTS.get(TABLE, lambda previous: previous)
    assert snapshot.credentials["AWS_SECRET_ACCESS_KEY"] == "do-not-log"
    assert "do-not-log" not in repr(snapshot)


# The store on its own


def test_the_store_keeps_the_most_recently_used_tables():
    store = SnapshotStore(2)
    for key in ("a", "b", "a", "c"):
        store.get(key, lambda previous: key)
        assert len(store) <= 2
    loaded = []
    for key in ("a", "c", "b"):
        store.get(key, lambda previous: loaded.append(key))
    assert loaded == ["b"]


def test_different_tables_load_at_the_same_time():
    store = SnapshotStore(1)
    both = threading.Barrier(2, timeout=5)  # passed only if neither load waits for the other
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda key: store.get(key, lambda previous: both.wait()), "ab"))
    assert len(store) == 1


def test_unused_tables_are_dropped_without_another_request(monkeypatch):
    monkeypatch.setattr(snapshots, "IDLE_SECONDS", 0.1)
    store = SnapshotStore(2)
    store.get("a", lambda previous: "snapshot")
    assert len(store) == 1
    deadline = time.monotonic() + 5
    while len(store) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(store) == 0


def test_discarding_an_old_snapshot_keeps_its_replacement(expired):
    store = SnapshotStore(1)
    old, new = object(), object()
    store.get("a", lambda previous: old)
    expired()
    assert store.get("a", lambda previous: new) is new
    store.discard("a", old)
    assert len(store) == 1
    store.discard("a", new)
    assert len(store) == 0


def test_a_shared_list_reads_no_further_than_needed():
    read = []
    items = SharedList((read.append(i) or i for i in range(10)), limit=5)
    assert items.first(2) == [0, 1]
    assert (read, items.all_if_read()) == ([0, 1], None)
    assert items.first(100) == [0, 1, 2, 3, 4]
    assert items.first(1) == [0]
    assert (len(read), items.all_if_read()) == (5, [0, 1, 2, 3, 4])


def test_a_value_is_worked_out_once_even_if_it_fails():
    calls = []

    def fail():
        calls.append(1)
        raise ValueError

    once = Once(fail)
    for _ in range(2):
        with pytest.raises(ValueError):
            once.get()
    assert calls == [1]


@pytest.mark.parametrize("value, expected", [(None, 4), ("", 4), (" 2 ", 2), ("0", 0)])
def test_the_setting(value, expected):
    assert parse_max_tables(value) == expected


@pytest.mark.parametrize("value", ["-1", "four", "1.5"])
def test_a_wrong_setting_is_refused(value):
    with pytest.raises(ValueError, match="MAX_CACHED_TABLES"):
        parse_max_tables(value)
