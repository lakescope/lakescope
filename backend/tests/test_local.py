"""Local tables: every endpoint works on them, and nothing outside the opened folder is read."""
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lakescope import delta_reader, main
from lakescope.sample_data.tables import (
    BROKEN_KEY,
    CUSTOMERS_KEY,
    NO_VACUUM_BROKEN_KEY,
    ORDERS_KEY,
    SMALL_FILES_KEY,
    TYPES_KEY,
    build_all,
    build_customers,
    build_small_files,
)

TABLE_ENDPOINTS = ["info", "history", "schema", "files", "health"]


@pytest.fixture(scope="module")
def disk(tmp_path_factory):
    """A folder with the sample tables under "open me", and one more table next to it."""
    base = tmp_path_factory.mktemp("disk").resolve()
    build_all(base / "open me")
    build_customers(base / "secret")
    return base


@pytest.fixture
def root(disk):
    return disk / "open me"


@pytest.fixture
def local(root, monkeypatch):
    """A client of a server started on "open me", without AWS settings."""
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(main, "LOCAL_ROOT", root)
    return TestClient(main.app, base_url="http://localhost")


def get(client, endpoint, path):
    return client.get(f"/api/{endpoint}", params={"path": str(path)})


def test_every_endpoint_reads_a_local_table(local, root):
    table = root / ORDERS_KEY
    info = get(local, "info", table).json()
    assert (info["version"], info["num_files"], info["total_rows"]) == (13, 4, 22)
    assert info["path"] == table.as_posix()
    assert len(get(local, "history", table).json()) == 14
    assert [f["name"] for f in get(local, "schema", table).json()] == ["id", "day"]
    assert get(local, "files", table).json()["total"] == 4
    health = get(local, "health", table).json()
    assert health["last_checkpoint_version"] == 12
    assert health["versions_since_checkpoint"] == 1
    assert health["checkpoint_known"] is True
    assert health["last_vacuum"]["version"] == 12


@pytest.mark.parametrize("key", [BROKEN_KEY, CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY, TYPES_KEY])
def test_every_endpoint_reads_the_other_sample_tables(local, root, key):
    """Including those with an unreadable checkpoint, for which the JSON log is read."""
    latest = 13 if key == BROKEN_KEY else 0
    for endpoint in TABLE_ENDPOINTS:
        assert get(local, endpoint, root / key).status_code == 200, endpoint
    assert get(local, "info", root / key).json()["version"] == latest
    assert [c["version"] for c in get(local, "history", root / key).json()] == list(range(latest, -1, -1))
    assert get(local, "schema", root / key).json()[0]["name"] == "id"
    assert get(local, "health", root / key).json()["checkpoint_known"] is True


@pytest.mark.parametrize("key, problems, not_evaluated", [
    (ORDERS_KEY, [], []),
    (CUSTOMERS_KEY, [], []),
    (TYPES_KEY, [], []),  # partitioned, but without files
    (SMALL_FILES_KEY, ["small_files"], []),
    (BROKEN_KEY, [], ["small_files", "small_partitions", "uneven_partitions"]),
])
def test_health_findings_of_local_tables(local, root, key, problems, not_evaluated):
    health = get(local, "health", root / key).json()
    assert [f["id"] for f in health["findings"]] == problems
    assert [n["id"] for n in health["not_evaluated"]] == not_evaluated


def test_the_suggested_command_names_the_local_table(local, root):
    table = root / "it`s mine"  # the folder above it has a space in its name
    build_small_files(table)
    [finding] = get(local, "health", table).json()["findings"]
    assert finding["command"] == f"OPTIMIZE delta.`{root.as_posix()}/it``s mine`"


def test_oversized_local_commit_is_not_read(local, root, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_LOG_FILE_BYTES", 10)
    assert {c["operation"] for c in get(local, "history", root / BROKEN_KEY).json()} == {"NOT READ"}


@pytest.mark.parametrize("endpoint", TABLE_ENDPOINTS)
def test_paths_outside_the_opened_folder_are_refused(local, disk, root, endpoint):
    for path in (disk / "secret", f"{root}/../secret", f"{root}/{ORDERS_KEY}/../../../secret",
                 disk, "/", disk / "missing", f"{root}-other"):
        assert get(local, endpoint, path).status_code == 403, path


@pytest.mark.parametrize("prefix", ["file://", "FILE://", "http://localhost"])
def test_local_uris_are_refused(local, root, prefix):
    assert get(local, "info", f"{prefix}{root / ORDERS_KEY}").status_code == 400


def test_relative_paths_are_refused(local, root, monkeypatch):
    monkeypatch.chdir(root)
    assert get(local, "info", ORDERS_KEY).status_code == 400


def test_opening_a_table_does_not_open_its_neighbours(local, root, monkeypatch):
    monkeypatch.setattr(main, "LOCAL_ROOT", root / ORDERS_KEY)
    assert get(local, "info", root / ORDERS_KEY).status_code == 200
    assert get(local, "info", root / CUSTOMERS_KEY).status_code == 403


def test_a_folder_that_is_not_a_table_gets_a_clear_message(local, root):
    (root / "empty" / "_delta_log").mkdir(parents=True, exist_ok=True)
    for path in (root / "raw", root / "missing", root / "empty"):
        res = get(local, "info", path)
        assert res.status_code == 400
        assert "no Delta table" in res.json()["detail"]
    assert not (root / "missing").exists()


@pytest.fixture
def links(disk, monkeypatch):
    """An opened folder whose symlinks lead to the table "secret" outside it, and one that stays inside."""
    opened = disk / "links"
    if not opened.exists():
        secret_log = disk / "secret" / "_delta_log"
        commit = f"{0:020d}.json"
        opened.mkdir()
        build_customers(opened / "good")
        (opened / "inside").symlink_to(opened / "good")
        (opened / "table").symlink_to(disk / "secret")
        (opened / "log").mkdir()
        (opened / "log" / "_delta_log").symlink_to(secret_log)
        (opened / "commit" / "_delta_log").mkdir(parents=True)
        (opened / "commit" / "_delta_log" / commit).symlink_to(secret_log / commit)
        build_customers(opened / "pointer")
        (opened / "pointer" / "_delta_log" / "_last_checkpoint").symlink_to(secret_log / commit)
        build_customers(opened / "sidecar")
        (opened / "sidecar" / "_delta_log" / "_sidecars").symlink_to(secret_log)
    monkeypatch.setattr(main, "LOCAL_ROOT", opened)
    return opened


@pytest.mark.parametrize("endpoint", TABLE_ENDPOINTS)
def test_symlinks_out_of_the_opened_folder_are_refused(local, links, endpoint):
    for name in ("table", "log", "commit", "pointer", "sidecar"):
        assert get(local, endpoint, links / name).status_code == 403, name
    assert get(local, endpoint, links / "inside").status_code == 200


def test_browsing_stays_inside_the_opened_folder(local, disk, links):
    def names(res):
        return [Path(p).name for p in res["tables"]], [Path(p).name for p in res["dirs"]]

    top = local.get("/api/browse").json()
    assert top["prefix"] == f"{links.as_posix()}/"
    assert names(top) == (["commit", "good", "inside", "pointer", "sidecar"], [])  # not "log" or "table"
    for prefix in (disk, f"{links}/..", links / "table"):
        assert local.get("/api/browse", params={"prefix": str(prefix)}).status_code == 403
    assert local.get("/api/browse", params={"prefix": str(links / "missing")}).status_code == 400


def test_browsing_a_table(local, root):
    res = local.get("/api/browse", params={"prefix": str(root / ORDERS_KEY)}).json()
    assert res["is_table"] is True
    assert [Path(d).name for d in res["dirs"]] == ["day=mon", "day=tue"]


def test_browsing_says_when_the_list_is_cut_short(local, monkeypatch):
    monkeypatch.setattr(main, "MAX_BROWSE_FOLDERS", 1)
    res = local.get("/api/browse").json()
    assert res["truncated"] is True
    assert len(res["dirs"] + res["tables"]) == 1


def test_the_server_setup_refuses_local_paths(client, root):
    """No setting other than the command line can turn local paths on."""
    assert main.LOCAL_ROOT is None
    for endpoint in TABLE_ENDPOINTS:
        assert get(client, endpoint, root / ORDERS_KEY).status_code == 400
    assert client.get("/api/browse", params={"prefix": str(root)}).status_code == 400


def test_missing_aws_credentials_are_explained(local, monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(main, "AWS_REGION", "us-east-1")
    res = get(local, "info", "s3://lake/team/orders.delta")
    assert res.status_code == 500
    assert "No AWS credentials found" in res.json()["detail"]


@pytest.mark.skipif(os.name != "posix", reason="Windows does not allow such names")
def test_a_line_break_in_the_folder_name(tmp_path, local, monkeypatch):
    folder = tmp_path.resolve() / "line\nbreak"
    build_customers(tmp_path / "table")
    (tmp_path / "table").rename(folder)  # delta-rs cannot write there either
    monkeypatch.setattr(main, "LOCAL_ROOT", folder)
    answers = {endpoint: get(local, endpoint, folder) for endpoint in TABLE_ENDPOINTS}
    assert {name: answer.status_code for name, answer in answers.items()} == dict.fromkeys(TABLE_ENDPOINTS, 200)
    assert (answers["info"].json()["version"], answers["info"].json()["num_files"]) == (0, None)
    assert [c["name"] for c in answers["schema"].json()] == ["id", "name"]
    assert [c["operation"] for c in answers["history"].json()] == ["WRITE"]
    assert "path has an unusual character" in answers["files"].json()["error"]
