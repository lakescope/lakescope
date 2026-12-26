"""Finding Delta tables in the S3 browser."""
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from conftest import BUCKET

from lakescope import main
from lakescope.sample_data.tables import CUSTOMERS_KEY

LOG_FILE = f"_delta_log/{0:020d}.json"


def _put(s3, bucket: str, *keys: str) -> None:
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda key: s3.put_object(Bucket=bucket, Key=key, Body=b""), keys))


def _browse(client, prefix: str) -> dict:
    res = client.get("/api/browse", params={"prefix": prefix})
    assert res.status_code == 200, res.text
    return res.json()


@pytest.fixture
def bucket(s3, request):
    """An empty bucket for this test only."""
    name = "browse-" + request.node.name.split("[")[0].removeprefix("test_").replace("_", "-")[:50].strip("-")
    s3.create_bucket(Bucket=name)
    return name


def test_table_without_the_suffix_is_found_and_loads(client):
    path = f"s3://{BUCKET}/{CUSTOMERS_KEY}/"
    listing = _browse(client, f"s3://{BUCKET}/raw")
    assert listing == {
        "prefix": f"s3://{BUCKET}/raw/", "is_table": False, "dirs": [], "tables": [path], "truncated": False,
    }
    assert client.get("/api/info", params={"path": path}).json()["total_rows"] == 3


def test_the_log_decides_not_the_name(s3, client, bucket):
    _put(s3, bucket, "no-log.delta/part.parquet", f"orders/{LOG_FILE}", "logs/_delta_log.txt",
         "empty/_delta_log/", f"nested/deep/{LOG_FILE}", f"day=1/{LOG_FILE}")
    listing = _browse(client, f"s3://{bucket}")
    assert listing["tables"] == [f"s3://{bucket}/{name}/" for name in ("day=1", "orders")]
    assert listing["dirs"] == [f"s3://{bucket}/{name}/" for name in ("empty", "logs", "nested", "no-log.delta")]


@pytest.mark.parametrize("folder", ["", "sales/"])  # a table can also be at the bucket root
def test_browsing_into_a_table(s3, client, bucket, folder):
    _put(s3, bucket, f"{folder}{LOG_FILE}", f"{folder}day=mon/part.parquet", f"{folder}inner/{LOG_FILE}")
    listing = _browse(client, f"s3://{bucket}/{folder}")
    assert listing["is_table"]
    assert listing["dirs"] == [f"s3://{bucket}/{folder}day=mon/"]
    assert listing["tables"] == [f"s3://{bucket}/{folder}inner/"]


def test_empty_prefix(client):
    listing = _browse(client, f"s3://{BUCKET}/nothing/here/")
    assert (listing["is_table"], listing["dirs"], listing["tables"], listing["truncated"]) == (False, [], [], False)


def test_loose_files_do_not_hide_tables(s3, client, bucket):
    _put(s3, bucket, *(f"a-{i:04d}.csv" for i in range(1100)), f"table/{LOG_FILE}")
    listing = _browse(client, f"s3://{bucket}/")
    assert listing["tables"] == [f"s3://{bucket}/table/"]
    assert not listing["truncated"]


@pytest.mark.parametrize("limit, truncated", [(2, True), (3, False)])
def test_folder_limit(s3, client, bucket, monkeypatch, limit, truncated):
    monkeypatch.setattr(main, "MAX_BROWSE_FOLDERS", limit)
    _put(s3, bucket, "a/x", f"b/{LOG_FILE}", "c/x")
    listing = _browse(client, f"s3://{bucket}/")
    assert len(listing["dirs"] + listing["tables"]) == limit
    assert listing["truncated"] is truncated


@pytest.mark.parametrize("limit, truncated", [(1, True), (2, False)])
def test_page_limit(s3, client, bucket, monkeypatch, limit, truncated):
    monkeypatch.setattr(main, "MAX_BROWSE_PAGES", limit)
    _put(s3, bucket, *(f"a-{i:04d}.csv" for i in range(1001)), f"table/{LOG_FILE}")
    listing = _browse(client, f"s3://{bucket}/")
    assert listing["truncated"] is truncated
    assert len(listing["tables"]) == (0 if truncated else 1)


def _fail_check(monkeypatch, folder: str, error: Exception) -> None:
    original = main._is_table

    def check(s3, bucket, checked):
        if checked == folder:
            raise error
        return original(s3, bucket, checked)

    monkeypatch.setattr(main, "_is_table", check)


def test_a_refused_check_does_not_fail_the_listing(s3, client, bucket, monkeypatch, caplog):
    _put(s3, bucket, f"open/{LOG_FILE}", f"private/{LOG_FILE}")
    error = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "ListObjectsV2")
    _fail_check(monkeypatch, "private/", error)
    listing = _browse(client, f"s3://{bucket}/")
    assert listing["tables"] == [f"s3://{bucket}/open/"]
    assert listing["dirs"] == [f"s3://{bucket}/private/"]
    assert "private/" in caplog.text


def test_checks_stop_when_s3_does_not_answer(monkeypatch):
    """The other checks must not each wait for their own timeout."""
    calls = []

    def hang(s3, bucket, folder):
        calls.append(folder)
        time.sleep(0.2)
        raise ReadTimeoutError(endpoint_url="http://s3")

    monkeypatch.setattr(main, "_is_table", hang)
    started = time.monotonic()
    with pytest.raises(ReadTimeoutError):
        main._find_tables(None, "lake", [f"{i}/" for i in range(1000)])
    assert time.monotonic() - started < 2
    assert len(calls) <= 3 * main.BROWSE_CHECKS


def test_an_unanswered_check_is_reported(s3, client, bucket, monkeypatch):
    _put(s3, bucket, f"table/{LOG_FILE}")
    _fail_check(monkeypatch, "table/", ReadTimeoutError(endpoint_url="http://s3"))
    assert client.get("/api/browse", params={"prefix": f"s3://{bucket}/"}).status_code == 504
