"""Request validation, error responses and work limits."""
import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, BUCKET, TABLE, TABLE_ENDPOINTS

from lakescope import delta_reader, main
from lakescope.delta_reader import CommitTooLarge, DeltaReader, LogSnapshot


@pytest.mark.parametrize("host, status", [
    ("localhost", 200), ("localhost:3000", 200), ("127.0.0.1:8000", 200),
    ("example.test", 400), ("localhost.example.test", 400), ("backend", 400),
])
def test_host_header_is_validated(client, host, status):
    assert client.get("/health", headers={"Host": host}).status_code == status


def test_no_cors_headers(client):
    res = client.get("/health", headers={"Origin": "http://example.test"})
    assert not [h for h in res.headers if h.startswith("access-control-")]


@pytest.mark.parametrize("endpoint", TABLE_ENDPOINTS)
@pytest.mark.parametrize("scheme", ["", "file://", "http://"])
def test_only_s3_tables_are_read(client, tmp_path, endpoint, scheme):
    missing = tmp_path / "missing"
    res = client.get(f"/api/{endpoint}", params={"path": f"{scheme}{missing}"})
    assert res.status_code == 400
    assert not missing.exists()


@pytest.mark.parametrize("endpoint", TABLE_ENDPOINTS)
def test_path_is_required(client, endpoint):
    assert client.get(f"/api/{endpoint}").status_code == 400


def test_default_table_is_validated_too(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "DEFAULT_TABLE_PATH", str(tmp_path))
    assert client.get("/api/info").status_code == 400


@pytest.mark.parametrize("prefix", ["", "lake/", "/data", "file:///data", "s3://"])
def test_browse_requires_s3(client, prefix):
    assert client.get("/api/browse", params={"prefix": prefix}).status_code == 400


def test_bucket_allowlist(client, monkeypatch):
    monkeypatch.setattr(main, "ALLOWED_BUCKETS", frozenset({"another-bucket"}))
    for endpoint in TABLE_ENDPOINTS:
        assert client.get(f"/api/{endpoint}", params={"path": TABLE}).status_code == 403
    assert client.get("/api/browse", params={"prefix": f"s3://{BUCKET}/"}).status_code == 403

    monkeypatch.setattr(main, "ALLOWED_BUCKETS", frozenset({BUCKET}))
    assert client.get("/api/info", params={"path": TABLE}).status_code == 200
    assert client.get("/api/browse", params={"prefix": f"s3://{BUCKET}/"}).status_code == 200


@pytest.mark.parametrize("limit, status", [(-1, 422), (0, 422), (1, 200), (1000, 200), (1001, 422)])
def test_history_limit_is_bounded(client, limit, status):
    assert client.get("/api/history", params={"path": TABLE, "limit": limit}).status_code == status


def test_overlong_path_is_rejected(client):
    assert client.get("/api/info", params={"path": "s3://lake/" + "a" * 2048}).status_code == 422


class PanicException(BaseException):
    """Stands in for the pyo3 class of the same name."""


@pytest.mark.parametrize("error", [RuntimeError, PanicException])
def test_errors_are_generic_and_logged(client, monkeypatch, caplog, error):
    def fail(*args):
        raise error("secret detail")

    monkeypatch.setattr(DeltaReader, "get_info", fail)
    res = client.get("/api/info", params={"path": TABLE})
    assert res.status_code == 500
    assert "secret detail" not in res.text
    assert "secret detail" in caplog.text


def test_file_stats_error_is_generic(client, monkeypatch):
    def fail(*args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(DeltaReader, "_add_actions", fail)
    res = client.get("/api/files", params={"path": TABLE})
    assert res.json()["error"]
    assert "secret detail" not in res.text


def test_other_base_exceptions_are_not_swallowed():
    def interrupt():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        main._respond("Test", interrupt)


def test_health_fallback_searches_only_the_newest_commits(client, monkeypatch):
    read = []
    original = DeltaReader._read_log_json

    def spy(self, s3, version):
        read.append(version)
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", spy)
    monkeypatch.setattr(delta_reader, "MAX_HEALTH_COMMITS", 2)
    res = client.get("/api/health", params={"path": BROKEN_CHECKPOINT_TABLE})
    assert res.status_code == 200
    # The older ones only for the table's checkpoint interval, which is in commit 0
    assert sorted(read) == list(range(14))
    assert res.json()["commits_searched"] == 2
    assert res.json()["last_optimize"] is None  # it is in commit 10


def test_log_listing_is_capped(s3, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 2)
    reader = DeltaReader(TABLE, None, "us-east-1")
    assert len(reader._list_log_versions(s3, from_version=0)) == 2


def _mark_too_large(monkeypatch, *too_large):
    original = DeltaReader._read_log_json

    def read(self, s3, version):
        if version in too_large:
            raise CommitTooLarge(version)  # not a lower limit, as other commits are read at the same time
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", read)


def test_oversized_log_file_is_not_treated_as_empty(s3, monkeypatch):
    reader = DeltaReader(TABLE, None, "us-east-1")
    assert reader._read_log_json(s3, 0)
    monkeypatch.setattr(delta_reader, "MAX_LOG_FILE_BYTES", 10)
    with pytest.raises(CommitTooLarge):
        reader._read_log_json(s3, 0)


def test_metadata_is_not_read_past_an_oversized_commit(client, monkeypatch):
    _mark_too_large(monkeypatch, 13)
    res = client.get("/api/schema", params={"path": BROKEN_CHECKPOINT_TABLE})
    assert res.status_code == 500
    assert "Commit 13 is too large to read" in res.json()["detail"]
    res = client.get("/api/info", params={"path": BROKEN_CHECKPOINT_TABLE})
    assert res.status_code == 200
    assert "Commit 13 is too large to read" in res.json()["metadata_error"]


def test_oversized_commit_older_than_the_metadata_is_harmless(monkeypatch):
    reader = DeltaReader(TABLE, None, "us-east-1")

    def read(s3, version):
        if version == 1:
            raise CommitTooLarge(version)
        return [{"metaData": {"id": version}}], None

    monkeypatch.setattr(reader, "_get_checkpoint_version", lambda s3: None)
    monkeypatch.setattr(reader, "_list_log", lambda *a, **k: ({0: None, 1: None, 2: None}, True))
    monkeypatch.setattr(reader, "_read_log_json", read)
    assert LogSnapshot(reader, RuntimeError()).metadata == {"id": 2}


def test_history_lists_oversized_commits(client, monkeypatch):
    _mark_too_large(monkeypatch, 12)
    res = client.get("/api/history", params={"path": BROKEN_CHECKPOINT_TABLE})
    assert res.status_code == 200
    commits = {c["version"]: c for c in res.json()}
    assert list(commits)[:3] == [13, 12, 11]
    assert commits[12]["operation"] == "NOT READ"
    assert commits[12].keys() == commits[13].keys()
    assert commits[13]["operation"] != "NOT READ"


def test_health_reports_oversized_commits(client, monkeypatch):
    params = {"path": BROKEN_CHECKPOINT_TABLE}
    assert client.get("/api/health", params=params).json()["commits_skipped"] == 0
    _mark_too_large(monkeypatch, 10)  # the OPTIMIZE commit
    main.SNAPSHOTS.clear()
    health = client.get("/api/health", params=params).json()
    assert health["commits_skipped"] == 1
    assert health["last_optimize"] is None
