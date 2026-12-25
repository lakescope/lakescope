"""Total row count with deletion vectors and missing statistics.

The commit files are written by hand, because delta-rs cannot create deletion vectors.
"""
import json

import pytest
from conftest import BUCKET

NO_STATS = None


def _add(i: int, num_records, deleted, size=1000) -> dict:
    add = {
        "path": f"part-{i}.parquet", "partitionValues": {}, "size": size,
        "modificationTime": 0, "dataChange": True,
    }
    if num_records is not NO_STATS:
        add["stats"] = json.dumps({"numRecords": num_records})
    if deleted is not None:
        add["deletionVector"] = {
            "storageType": "u", "pathOrInlineDv": "ab^-aqEH.-t@S}K{vb[*k^",
            "offset": 1, "sizeInBytes": 36, "cardinality": deleted,
        }
    return {"add": add}


def _put_table(s3, key: str, files: list, deletion_vectors: bool = True) -> str:
    """Write commit 0 of a table with one (row count, deleted rows[, size]) entry per file."""
    features = ["deletionVectors"] if deletion_vectors else []
    schema = {"type": "struct", "fields": [{"name": "id", "type": "long", "nullable": True, "metadata": {}}]}
    actions = [
        {"protocol": {"minReaderVersion": 3, "minWriterVersion": 7,
                      "readerFeatures": features, "writerFeatures": features}},
        {"metaData": {"id": key, "format": {"provider": "parquet", "options": {}},
                      "schemaString": json.dumps(schema), "partitionColumns": [],
                      "configuration": {}, "createdTime": 0}},
        *(_add(i, *file) for i, file in enumerate(files)),
    ]
    body = "\n".join(json.dumps(a) for a in actions)
    s3.put_object(Bucket=BUCKET, Key=f"{key}/_delta_log/{0:020d}.json", Body=body.encode())
    return f"s3://{BUCKET}/{key}"


@pytest.mark.parametrize("name, files, deletion_vectors, expected", [
    ("deleted", [(100, 40)], True, 60),
    ("mixed", [(100, 40), (10, None), (5, 5)], True, 70),
    ("no-vectors", [(100, None), (10, None)], False, 110),
    ("missing-stats", [(100, 40), (NO_STATS, None)], True, None),
    ("missing-stats-no-vectors", [(100, None), (NO_STATS, None)], False, None),
    ("no-stats", [(NO_STATS, None)], False, None),
    ("empty-file", [(0, None)], False, 0),
    ("all-deleted", [(100, 100)], True, 0),
    ("no-files", [], False, 0),
    ("impossible", [(10, 11), (100, None)], True, None),
])
def test_total_rows(s3, client, name, files, deletion_vectors, expected):
    path = _put_table(s3, f"rows/{name}", files, deletion_vectors)
    info = client.get("/api/info", params={"path": path})
    assert info.status_code == 200, info.text
    assert info.json()["num_files"] == len(files)
    assert info.json()["total_rows"] == expected


def test_num_records_stays_the_count_in_the_file(s3, client):
    path = _put_table(s3, "rows/files", [(100, 40)])
    assert client.get("/api/files", params={"path": path}).json()["files"][0]["num_records"] == 100


@pytest.mark.parametrize("name, sizes, total, average", [
    ("only-empty", [0], 0, 0),  # known, so not null
    ("some-empty", [0, 1000], 1000, 500),
    ("none", [], None, None),
])
def test_files_without_bytes_have_a_size(s3, client, name, sizes, total, average):
    path = _put_table(s3, f"sizes/{name}", [(0, None, size) for size in sizes], False)
    info = client.get("/api/info", params={"path": path}).json()
    assert (info["num_files"], info["total_size_bytes"], info["avg_file_size_bytes"]) == (len(sizes), total, average)
