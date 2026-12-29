"""Endpoint results for a normal table and for the JSON-log fallback."""
from datetime import datetime

import boto3
import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE, get_json

from lakescope import delta_reader, main, snapshots
from lakescope.sample_data.tables import (
    ORDERS_KEY, _append_orders, break_checkpoint, build_customers, build_orders, upload,
)


def test_info(client):
    info = get_json(client, "info", TABLE)
    assert info["name"] == "orders"
    assert info["description"] == "Orders by day of the week"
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


def test_percent_code_and_decoded_name_are_different_tables(s3, client, tmp_path):
    prefix = tmp_path.name
    build_orders(tmp_path / "orders")
    build_customers(tmp_path / "customers")
    upload(s3, tmp_path / "orders", BUCKET, f"{prefix}/ab")
    upload(s3, tmp_path / "customers", BUCKET, f"{prefix}/a%62")

    root = f"s3://{BUCKET}/{prefix}"
    tables = client.get("/api/browse", params={"prefix": root}).json()["tables"]
    assert sorted(tables) == [f"{root}/a%62/", f"{root}/ab/"]
    literal, decoded = sorted(tables)
    assert get_json(client, "info", decoded)["version"] == 13
    assert get_json(client, "info", literal)["version"] == 0
    assert [f["name"] for f in get_json(client, "schema", literal)] == ["id", "name"]
    assert get_json(client, "files", literal)["total"] == 1
    assert [c["version"] for c in get_json(client, "history", literal)] == [0]
    assert get_json(client, "health", literal)["current_version"] == 0
    assert main._s3_table_key(literal) != main._s3_table_key(decoded)


def test_percent_name_with_unreadable_checkpoint(s3, client, tmp_path):
    build_orders(tmp_path / "orders")
    break_checkpoint(tmp_path / "orders")
    upload(s3, tmp_path / "orders", BUCKET, f"{tmp_path.name}/broken%20table")
    path = f"s3://{BUCKET}/{tmp_path.name}/broken%20table"
    info = get_json(client, "info", path)
    assert info["version"] == 13
    assert info["num_files"] is None
    assert get_json(client, "health", path)["last_vacuum"]["version"] == 12


def test_percent_name_refreshes_from_the_literal_log(s3, client, tmp_path, monkeypatch):
    table = tmp_path / "orders"
    key = f"{tmp_path.name}/a%62"
    path = f"s3://{BUCKET}/{key}"
    build_orders(table)
    upload(s3, table, BUCKET, key)
    assert get_json(client, "info", path)["total_rows"] == 22
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    _append_orders(table, 11)
    upload(s3, table, BUCKET, key)
    assert get_json(client, "info", path)["total_rows"] == 24
    assert get_json(client, "history", path)[0]["version"] == 14


def test_percent_name_respects_copy_limit(s3, client, tmp_path, monkeypatch):
    key = f"{tmp_path.name}/a%62"
    path = f"s3://{BUCKET}/{key}"
    build_customers(tmp_path / "customers")
    upload(s3, tmp_path / "customers", BUCKET, key)
    monkeypatch.setattr(delta_reader, "MAX_LOG_FILE_BYTES", 1)
    files = get_json(client, "files", path)
    assert files["total"] is None
    assert "size limit" in files["error"]


def test_stale_checkpoint_pointer_does_not_hide_earlier_commits(s3, client, tmp_path):
    key = f"{tmp_path.name}/old%20pointer"
    table = tmp_path / "orders"
    _append_orders(table, 0)
    _append_orders(table, 1)
    upload(s3, table, BUCKET, key)
    s3.put_object(Bucket=BUCKET, Key=f"{key}/_delta_log/_last_checkpoint", Body=b'{"version":1}')
    info = get_json(client, "info", f"s3://{BUCKET}/{key}")
    assert info["total_rows"] == 4


def test_missing_percent_name_does_not_open_another_table(s3, client, tmp_path):
    build_customers(tmp_path / "customers")
    upload(s3, tmp_path / "customers", BUCKET, f"{tmp_path.name}/ab")
    path = f"s3://{BUCKET}/{tmp_path.name}/a%62"
    response = client.get("/api/info", params={"path": path})
    assert response.status_code == 400
    assert "no Delta table" in response.json()["detail"]


@pytest.mark.parametrize("name", ["my%20table", "my table", "100% + café", "a%2Fb"])
def test_table_names_are_read_as_listed(s3, client, tmp_path, name):
    build_customers(tmp_path / "customers")
    upload(s3, tmp_path / "customers", BUCKET, f"{tmp_path.name}/{name}")
    prefix = f"s3://{BUCKET}/{tmp_path.name}"
    [path] = client.get("/api/browse", params={"prefix": prefix}).json()["tables"]
    assert path == f"{prefix}/{name}/"
    assert get_json(client, "info", path)["name"] == "customers"


def test_fallback_when_checkpoint_is_unreadable(client):
    info = get_json(client, "info", BROKEN_CHECKPOINT_TABLE)
    assert info["version"] == 13
    assert info["num_files"] is None
    assert info["description"] == "Orders by day of the week"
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
