"""Endpoint results for a normal table and for the JSON-log fallback."""
from datetime import datetime

import boto3
from conftest import BROKEN_CHECKPOINT_TABLE, TABLE, get_json

from lakescope import main
from lakescope.sample_data.tables import ORDERS_KEY, build_orders, upload


def test_info(client):
    info = get_json(client, "info", TABLE)
    assert info["name"] == "orders"
    assert info["version"] == 13
    assert info["partition_columns"] == ["day"]
    assert info["num_files"] == 4
    assert info["total_rows"] == 22
    assert info["total_size_bytes"] > 0


def test_history(client):
    commits = get_json(client, "history", TABLE, limit=2)
    assert [c["version"] for c in commits] == [13, 12]
    assert [c["operation"] for c in commits] == ["WRITE", "VACUUM END"]


def test_schema(client):
    fields = get_json(client, "schema", TABLE)
    assert [f["name"] for f in fields] == ["id", "day"]
    assert "long" in fields[0]["type"]


def test_files(client):
    files = get_json(client, "files", TABLE)
    assert files["total"] == 4
    assert files["size_buckets"]["<1MB"] == 4
    assert sorted(f["num_records"] for f in files["files"]) == [1, 1, 10, 10]
    datetime.fromisoformat(files["files"][0]["modification_time"])


def test_health(client):
    health = get_json(client, "health", TABLE)
    assert health["current_version"] == 13
    assert health["last_optimize"]["version"] == 10
    assert health["last_vacuum"]["version"] == 12


def test_browse(client):
    res = client.get("/api/browse", params={"prefix": "s3://lake/team"})
    assert res.status_code == 200, res.text
    assert res.json()["tables"] == ["s3://lake/team/broken.delta/", "s3://lake/team/orders.delta/"]


def test_fallback_when_checkpoint_is_unreadable(client):
    info = get_json(client, "info", BROKEN_CHECKPOINT_TABLE)
    assert info["version"] == 13
    assert info["num_files"] is None
    assert [f["name"] for f in get_json(client, "schema", BROKEN_CHECKPOINT_TABLE)] == ["id", "day"]
    assert get_json(client, "history", BROKEN_CHECKPOINT_TABLE, limit=2)[0]["operation"] == "WRITE"
    assert get_json(client, "health", BROKEN_CHECKPOINT_TABLE)["last_optimize"]["version"] == 10
    assert "error" in get_json(client, "files", BROKEN_CHECKPOINT_TABLE)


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
    assert get_json(client, "info", path)["version"] == 13
