"""Endpoint results for a normal table and for the JSON-log fallback."""
from datetime import datetime

import boto3
from conftest import BROKEN_CHECKPOINT_TABLE, TABLE
from lakescope.sample_data.tables import ORDERS_KEY, build_orders, upload
from lakescope import main


def _get(client, endpoint, **params):
    res = client.get(f"/api/{endpoint}", params=params)
    assert res.status_code == 200, res.text
    return res.json()


def test_info(client):
    info = _get(client, "info", path=TABLE)
    assert info["name"] == "orders"
    assert info["version"] == 13
    assert info["partition_columns"] == ["day"]
    assert info["num_files"] == 4
    assert info["total_rows"] == 22
    assert info["total_size_bytes"] > 0


def test_history(client):
    commits = _get(client, "history", path=TABLE, limit=2)
    assert [c["version"] for c in commits] == [13, 12]
    assert [c["operation"] for c in commits] == ["WRITE", "VACUUM END"]


def test_schema(client):
    fields = _get(client, "schema", path=TABLE)
    assert [f["name"] for f in fields] == ["id", "day"]
    assert "long" in fields[0]["type"]


def test_files(client):
    files = _get(client, "files", path=TABLE)
    assert files["total"] == 4
    assert files["size_buckets"]["<1MB"] == 4
    assert sorted(f["num_records"] for f in files["files"]) == [1, 1, 10, 10]
    datetime.fromisoformat(files["files"][0]["modification_time"])


def test_health(client):
    health = _get(client, "health", path=TABLE)
    assert health["current_version"] == 13
    assert health["last_optimize"]["version"] == 10
    assert health["last_vacuum"]["version"] == 12


def test_browse(client):
    listing = _get(client, "browse", prefix="s3://lake/team")
    assert listing["tables"] == ["s3://lake/team/broken.delta/", "s3://lake/team/orders.delta/"]


def test_fallback_when_checkpoint_is_unreadable(client):
    info = _get(client, "info", path=BROKEN_CHECKPOINT_TABLE)
    assert info["version"] == 13
    assert info["num_files"] is None
    assert [f["name"] for f in _get(client, "schema", path=BROKEN_CHECKPOINT_TABLE)] == ["id", "day"]
    assert _get(client, "history", path=BROKEN_CHECKPOINT_TABLE, limit=2)[0]["operation"] == "WRITE"
    assert _get(client, "health", path=BROKEN_CHECKPOINT_TABLE)["last_optimize"]["version"] == 10
    assert "error" in _get(client, "files", path=BROKEN_CHECKPOINT_TABLE)


def test_region_is_detected_when_not_configured(s3, client, monkeypatch, tmp_path):
    bucket = "lake-eu"
    boto3.client("s3", region_name="eu-west-1").create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-1"}
    )
    build_orders(tmp_path / "orders.delta")
    upload(s3, tmp_path / "orders.delta", bucket, ORDERS_KEY)

    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setattr(main, "AWS_REGION", None)
    path = f"s3://{bucket}/{ORDERS_KEY}"
    assert main.make_reader(path).region == "eu-west-1"
    assert _get(client, "info", path=path)["version"] == 13
