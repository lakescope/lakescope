"""Endpoint results for a normal table and for the JSON-log fallback."""
from datetime import datetime

from conftest import BROKEN_CHECKPOINT_TABLE, TABLE


def _get(client, endpoint, **params):
    res = client.get(f"/api/{endpoint}", params=params)
    assert res.status_code == 200, res.text
    return res.json()


def test_info(client):
    info = _get(client, "info", path=TABLE)
    assert info["name"] == "orders"
    assert info["version"] == 4
    assert info["partition_columns"] == ["day"]
    assert info["num_files"] == 2
    assert info["total_rows"] == 8
    assert info["total_size_bytes"] > 0


def test_history(client):
    commits = _get(client, "history", path=TABLE, limit=2)
    assert [c["version"] for c in commits] == [4, 3]
    assert [c["operation"] for c in commits] == ["OPTIMIZE", "WRITE"]


def test_schema(client):
    fields = _get(client, "schema", path=TABLE)
    assert [f["name"] for f in fields] == ["id", "day"]
    assert "long" in fields[0]["type"]


def test_files(client):
    files = _get(client, "files", path=TABLE)
    assert files["total"] == 2
    assert files["size_buckets"]["<1MB"] == 2
    entry = files["files"][0]
    assert entry["num_records"] == 4
    datetime.fromisoformat(entry["modification_time"])


def test_health(client):
    health = _get(client, "health", path=TABLE)
    assert health["current_version"] == 4
    assert health["last_optimize"]["version"] == 4
    assert health["last_vacuum"] is None


def test_browse(client):
    listing = _get(client, "browse", prefix="s3://lake/team")
    assert listing["tables"] == ["s3://lake/team/broken.delta/", "s3://lake/team/orders.delta/"]


def test_fallback_when_checkpoint_is_unreadable(client):
    info = _get(client, "info", path=BROKEN_CHECKPOINT_TABLE)
    assert info["version"] == 4
    assert info["num_files"] is None
    assert [f["name"] for f in _get(client, "schema", path=BROKEN_CHECKPOINT_TABLE)] == ["id", "day"]
    assert _get(client, "history", path=BROKEN_CHECKPOINT_TABLE, limit=2)[0]["operation"] == "OPTIMIZE"
    assert _get(client, "health", path=BROKEN_CHECKPOINT_TABLE)["last_optimize"]["version"] == 4
    assert "error" in _get(client, "files", path=BROKEN_CHECKPOINT_TABLE)
