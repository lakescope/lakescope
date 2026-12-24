"""Column types in the schema API, for the normal read and the JSON-log fallback."""
import json

import pytest
from conftest import BUCKET
from deltalake import DeltaTable

from lakescope.sample_data.tables import TYPES_KEY, break_checkpoint, build_types, upload
from lakescope.delta_reader import _format_type


def _field(name, type_, nullable=True):
    return {"name": name, "type": type_, "nullable": nullable, "metadata": {}}


def _struct(*fields):
    return {"type": "struct", "fields": list(fields)}


def _array(element):
    return {"type": "array", "elementType": element, "containsNull": True}


def _map(key, value):
    return {"type": "map", "keyType": key, "valueType": value, "valueContainsNull": True}


def _get(client, endpoint, path):
    res = client.get(f"/api/{endpoint}", params={"path": path})
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.parametrize("type_, text", [
    ("long", "long"),
    ("decimal(18,2)", "decimal(18,2)"),
    ("decimal(10, 2)", "decimal(10,2)"),
    (_struct(_field("city", "string"), _field("zip", "string")), "struct<city:string,zip:string>"),
    (_struct(_field("zip", "string", nullable=False)), "struct<zip:string not null>"),
    (_struct(_field("a:b, c", "long"), _field("tick`s", "long")), "struct<`a:b, c`:long,`tick``s`:long>"),
    (_struct(_field("größe", "long")), "struct<größe:long>"),
    (_struct(), "struct<>"),
    (_array("string"), "array<string>"),
    (_map("string", "long"), "map<string,long>"),
    (_map("string", _array(_struct(_field("id", "decimal(5, 0)")))), "map<string,array<struct<id:decimal(5,0)>>>"),
    # Not known to this version, or not valid
    ("geometry(OGC:CRS84, x)", "geometry(OGC:CRS84, x)"),
    (_array("hologram"), "array<hologram>"),
    ({"type": "union", "of": ["long", "größe"]}, '{"type": "union", "of": ["long", "größe"]}'),
    ({"type": "struct"}, '{"type": "struct"}'),
    (_array(None), "array<null>"),
])
def test_format_type(type_, text):
    assert _format_type(type_) == text


def test_format_deeply_nested_type():
    type_ = "long"
    for _ in range(100):
        type_ = _array(type_)
    assert _format_type(type_) == "array<" * 100 + "long" + ">" * 100


def test_schema_of_real_types(client):
    fields = _get(client, "schema", f"s3://{BUCKET}/{TYPES_KEY}")
    assert [(f["name"], f["type"], f["nullable"]) for f in fields] == [
        ("id", "long", False),
        ("amount", "decimal(18,2)", True),
        ("tags", "array<string>", True),
        ("counters", "map<string,long>", True),
        ("shipping_address",
         "struct<city:string,zip:string not null,`geo point`:struct<latitude:double,longitude:double>>", False),
        ("a_column_name_that_is_much_longer_than_the_panel_is_wide", "string", False),
        ("day", "date", False),
    ]
    assert fields[0]["metadata"]["comment"] == "Order number, unique per shop"
    assert fields[4]["generated_expression"].startswith("named_struct(")


def test_normal_and_fallback_schemas_are_identical(s3, client, tmp_path):
    table = tmp_path / "types"
    build_types(table)
    DeltaTable(str(table)).create_checkpoint()
    break_checkpoint(table)
    upload(s3, table, BUCKET, "schema/types-broken")
    path = f"s3://{BUCKET}/schema/types-broken"

    assert _get(client, "info", path)["num_files"] is None  # the fallback was used
    assert _get(client, "schema", path) == _get(client, "schema", f"s3://{BUCKET}/{TYPES_KEY}")


def test_a_table_with_an_unknown_type_loads(s3, client):
    """delta-rs refuses to open such a table, so the JSON log is read."""
    actions = [
        {"protocol": {"minReaderVersion": 1, "minWriterVersion": 2}},
        {"metaData": {
            "id": "unknown-type", "format": {"provider": "parquet", "options": {}},
            "schemaString": json.dumps(_struct(_field("id", "long"), _field("shape", "hologram(3)"))),
            "partitionColumns": [], "configuration": {}, "createdTime": 0,
        }},
        {"commitInfo": {"timestamp": 0, "operation": "CREATE TABLE", "operationParameters": {}}},
    ]
    s3.put_object(Bucket=BUCKET, Key=f"schema/unknown/_delta_log/{0:020d}.json",
                  Body="\n".join(json.dumps(a) for a in actions).encode())
    path = f"s3://{BUCKET}/schema/unknown"

    assert [f["type"] for f in _get(client, "schema", path)] == ["long", "hologram(3)"]
    assert _get(client, "info", path)["version"] == 0
    assert _get(client, "history", path)[0]["operation"] == "CREATE TABLE"
    assert _get(client, "health", path)["current_version"] == 0
    assert "type LakeScope does not know" in _get(client, "files", path)["error"]
