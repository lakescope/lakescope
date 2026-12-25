"""The last checkpoint reported by the health API."""
import json

import pytest
from botocore.exceptions import ClientError
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE
from deltalake import DeltaTable
from lakescope.sample_data.tables import break_checkpoint, build_orders, upload

from lakescope import delta_reader
from lakescope.delta_reader import DeltaReader

UUID = "3a0d65cd-4056-49b8-937b-95f9e3ee90e5"


def _write_commits(table, first: int, last: int, configuration: dict | None = None) -> None:
    """Write commits by hand: much faster than real writes, and no writer adds its own checkpoints."""
    log = table / "_delta_log"
    log.mkdir(parents=True, exist_ok=True)
    for v in range(first, last + 1):
        actions = [{"commitInfo": {"timestamp": v, "operation": "WRITE", "operationParameters": {}}}]
        if v == 0:
            actions += [
                {"protocol": {"minReaderVersion": 1, "minWriterVersion": 2}},
                {"metaData": {
                    "id": "t", "format": {"provider": "parquet", "options": {}},
                    "schemaString": json.dumps({"type": "struct", "fields": [
                        {"name": "id", "type": "long", "nullable": True, "metadata": {}},
                    ]}),
                    "partitionColumns": [], "configuration": configuration or {}, "createdTime": 0,
                }},
            ]
        (log / f"{v:020d}.json").write_text("\n".join(json.dumps(a) for a in actions))


def _health(client, path: str) -> dict:
    res = client.get("/api/health", params={"path": path})
    assert res.status_code == 200, res.text
    return res.json()


def _checkpoint(health: dict) -> tuple:
    return (health["last_checkpoint_version"], health["versions_since_checkpoint"],
            health["checkpoint_interval"], health["checkpoint_known"])


@pytest.mark.parametrize("path", [TABLE, BROKEN_CHECKPOINT_TABLE])
def test_sample_tables(client, path):
    assert _checkpoint(_health(client, path)) == (12, 1, 100, True)


@pytest.mark.parametrize("commits", [57, 100, 101])
def test_table_without_a_checkpoint(s3, client, tmp_path, commits):
    _write_commits(tmp_path, 0, commits - 1)
    upload(s3, tmp_path, BUCKET, f"checkpoints/none-{commits}")
    health = _health(client, f"s3://{BUCKET}/checkpoints/none-{commits}")
    assert _checkpoint(health) == (None, commits, 100, True)


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("since", [5, 6])
def test_interval_of_the_table(s3, client, tmp_path, since, broken):
    _write_commits(tmp_path, 0, 3, {"delta.checkpointInterval": "5"})
    DeltaTable(str(tmp_path)).create_checkpoint()
    _write_commits(tmp_path, 4, 3 + since)
    if broken:
        break_checkpoint(tmp_path)
    key = f"checkpoints/interval-{since}-{broken}"
    upload(s3, tmp_path, BUCKET, key)
    assert _checkpoint(_health(client, f"s3://{BUCKET}/{key}")) == (3, since, 5, True)


@pytest.mark.parametrize("value, interval", [
    ("10", 10), (None, 100), ("", 100), ("abc", 100), ("0", 100), ("-5", 100), ("1.5", 100),
])
def test_invalid_intervals_are_ignored(value, interval):
    assert delta_reader._checkpoint_interval({"delta.checkpointInterval": value}) == interval
    assert delta_reader._checkpoint_interval(None) == 100


def test_table_at_the_bucket_root(s3, client, tmp_path):
    s3.create_bucket(Bucket="root-table")
    _write_commits(tmp_path, 0, 2)
    DeltaTable(str(tmp_path)).create_checkpoint()
    for f in (tmp_path / "_delta_log").iterdir():
        s3.upload_file(str(f), "root-table", f"_delta_log/{f.name}")
    assert _checkpoint(_health(client, "s3://root-table")) == (2, 0, 100, True)


def _part(version: int, part: int, parts: int) -> str:
    return f"{version:020d}.checkpoint.{part:010d}.{parts:010d}.parquet"


def _single(version: int) -> str:
    return f"{version:020d}.checkpoint.parquet"


def _put_log(s3, key: str, checkpoint_files: list[str], pointer: str | None, commits: int = 21) -> DeltaReader:
    names = [f"{v:020d}.json" for v in range(commits)] + checkpoint_files
    for name in [*names, "_sidecars/part.parquet"]:
        s3.put_object(Bucket=BUCKET, Key=f"{key}/_delta_log/{name}", Body=b"")
    if pointer is not None:
        s3.put_object(Bucket=BUCKET, Key=f"{key}/_delta_log/_last_checkpoint", Body=pointer.encode())
    return DeltaReader(f"s3://{BUCKET}/{key}", None, "us-east-1")


@pytest.mark.parametrize("name, files, pointer, expected", [
    ("single", [_single(10)], '{"version": 10}', 10),
    ("version-0", [_single(0)], '{"version": 0}', 0),
    ("current", [_single(20)], '{"version": 20}', 20),
    ("newer-than-current", [_single(10), _single(21)], '{"version": 21}', 10),
    ("no-pointer", [_single(5), _single(10)], None, 10),
    ("outdated-pointer", [_single(5), _single(10)], '{"version": 5}', 10),
    ("pointer-to-deleted", [_single(5)], '{"version": 10}', 5),
    ("pointer-to-nothing", [], '{"version": 10}', None),
    ("not-json", [_single(10)], "{", 10),
    ("not-an-object", [_single(10)], "[]", 10),
    ("text-version", [_single(10)], '{"version": "12"}', 10),
    ("boolean-version", [_single(0), _single(10)], '{"version": true}', 10),
    ("negative-version", [_single(10)], '{"version": -1}', 10),
    ("huge-version", [_single(10)], '{"version": 1' + "0" * 30 + "}", 10),
    ("multi-part", [_part(10, i, 3) for i in (1, 2, 3)], '{"version": 10, "parts": 3}', 10),
    ("incomplete", [_single(5), _part(10, 1, 3), _part(10, 3, 3)], '{"version": 10, "parts": 3}', 5),
    ("mixed-parts", [_part(10, 1, 2), _part(10, 2, 3)], None, None),
    ("part-out-of-range", [_part(10, 1, 2), _part(10, 3, 2)], None, None),
    ("v2-parquet", [f"{10:020d}.checkpoint.{UUID}.parquet"], None, 10),
    ("v2-json", [f"{10:020d}.checkpoint.{UUID}.json"], None, 10),
    ("other-files", [f"{10:020d}.crc", f"{10:020d}.checkpoint.parquet.tmp", f"{10:020d}.checkpoint.x.json"], None, None),
])
def test_checkpoint_files(s3, name, files, pointer, expected):
    reader = _put_log(s3, f"checkpoints/{name}", files, pointer)
    health = reader._checkpoint_health(s3, 20, None)
    since = 21 if expected is None else 20 - expected
    assert _checkpoint(health) == (expected, since, 100, True)


def test_unknown_when_the_listing_limit_is_reached(s3, monkeypatch):
    reader = _put_log(s3, "checkpoints/limit", [_single(5), _single(10)], None)
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 23)  # all commits and checkpoints
    assert reader._find_last_checkpoint(s3, 20) == (10, True)
    # The checkpoint at version 5 is found, but there may be newer ones
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 8)
    assert _checkpoint(reader._checkpoint_health(s3, 20, None)) == (None, None, 100, False)


def test_the_limit_covers_both_listings(s3, monkeypatch):
    reader = _put_log(s3, "checkpoints/both", [_single(5)], '{"version": 10}')
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 22)
    assert reader._find_last_checkpoint(s3, 20) == (5, True)
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 21)
    assert reader._find_last_checkpoint(s3, 20) == (None, False)


def test_refused_listing_is_not_reported_as_no_checkpoint(client, monkeypatch):
    def refuse(*args):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "ListObjectsV2")

    monkeypatch.setattr(DeltaReader, "_list_checkpoints", refuse)
    health = _health(client, TABLE)
    assert _checkpoint(health) == (None, None, 100, False)
    assert health["last_optimize"]["version"] == 10


def test_fallback_finds_the_current_version_of_a_long_log(s3, monkeypatch):
    """Without _last_checkpoint, the log is listed from the start and can hold many commits."""
    reader = DeltaReader(TABLE, None, "us-east-1")
    monkeypatch.setattr(reader, "_get_checkpoint_version", lambda s3: None)
    asked = []
    monkeypatch.setattr(reader, "_list_log_versions",
                        lambda s3, from_version, max_results: asked.append(max_results) or [0])
    reader._current_version_from_s3(s3)
    assert asked == [delta_reader.MAX_LOG_OBJECTS]


@pytest.mark.parametrize("size", [0, 3])
def test_an_empty_or_cut_off_checkpoint_falls_back_to_the_log(s3, client, tmp_path, size):
    build_orders(tmp_path)
    [checkpoint] = (tmp_path / "_delta_log").glob("*.checkpoint.parquet")
    checkpoint.write_bytes(checkpoint.read_bytes()[:size])
    upload(s3, tmp_path, BUCKET, f"checkpoints/cut-{size}")
    path = f"s3://{BUCKET}/checkpoints/cut-{size}"
    answers = {}
    for endpoint in ("info", "history", "schema", "files", "health"):
        res = client.get(f"/api/{endpoint}", params={"path": path})
        assert res.status_code == 200, res.text
        answers[endpoint] = res.json()
    assert answers["schema"] == client.get("/api/schema", params={"path": BROKEN_CHECKPOINT_TABLE}).json()
    assert len(answers["history"]) == 14
    assert answers["files"]["error"].startswith("The checkpoint is empty or damaged")
    info = answers["info"]
    assert (info["version"], info["num_files"], info["total_size_bytes"]) == (13, None, None)
