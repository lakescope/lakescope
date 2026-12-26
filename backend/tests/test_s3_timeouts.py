"""Requests fail within a bounded time, and say why, when S3 does not answer."""
import socket
import time

import pytest
from botocore.config import Config
from conftest import BROKEN_CHECKPOINT_TABLE, TABLE

from lakescope import delta_reader, main
from lakescope.delta_reader import DeltaReader

ENDPOINTS = ["info", "history", "schema", "files", "health", "browse"]


@pytest.fixture
def hung_s3(s3, monkeypatch):
    """An endpoint that accepts connections but never answers, like a paused container."""
    with socket.create_server(("127.0.0.1", 0), backlog=128) as server:
        monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://127.0.0.1:{server.getsockname()[1]}")
        yield


def _shorten(monkeypatch):
    """The same limits, but shorter, to keep the tests fast."""
    config = delta_reader.S3_CLIENT_CONFIG
    short = config.merge(Config(connect_timeout=0.3, read_timeout=0.3))
    monkeypatch.setattr(delta_reader, "S3_CLIENT_CONFIG", short)
    monkeypatch.setattr(main, "S3_CLIENT_CONFIG", short)
    monkeypatch.setattr(delta_reader, "DELTA_PROBE_OPTIONS", {"timeout": "300ms", "retry_timeout": "100ms"})
    monkeypatch.setattr(delta_reader, "DELTA_READ_OPTIONS", {"timeout": "1s", "retry_timeout": "1s"})


def _get(client, endpoint, path=TABLE):
    name = "prefix" if endpoint == "browse" else "path"
    return client.get(f"/api/{endpoint}", params={name: path})


@pytest.mark.parametrize("region", ["us-east-1", None])
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_hung_s3_is_reported_quickly(client, hung_s3, monkeypatch, endpoint, region):
    _shorten(monkeypatch)
    monkeypatch.setattr(main, "AWS_REGION", region)
    started = time.monotonic()
    res = _get(client, endpoint)
    assert time.monotonic() - started < 5
    assert res.status_code == 504
    assert "S3 did not respond" in res.json()["detail"]
    assert "127.0.0.1" not in res.text


def test_limits_stay_well_below_the_proxy_timeout():
    config = delta_reader.S3_CLIENT_CONFIG
    attempts = config.retries["total_max_attempts"]
    assert max(config.connect_timeout, config.read_timeout) * attempts <= 20
    assert delta_reader.DELTA_PROBE_OPTIONS["timeout"] == "10s"


def test_unreachable_s3_is_reported(client, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(delta_reader, "DELTA_PROBE_OPTIONS", {"timeout": "300ms", "retry_timeout": "100ms"})
    assert _get(client, "info").status_code == 504


def test_fallback_stops_when_s3_hangs_midway(client, hung_s3, monkeypatch):
    """A commit that cannot be read is an error, not an empty commit missing from the history."""
    _shorten(monkeypatch)
    monkeypatch.setattr(main, "AWS_REGION", "us-east-1")  # no region detection, which would fail first

    def unreadable(self):
        raise RuntimeError("parquet")

    monkeypatch.setattr(DeltaReader, "_load", unreadable)
    monkeypatch.setattr(DeltaReader, "_current_version_from_s3", lambda self, s3: (4, True, None))
    monkeypatch.setattr(DeltaReader, "_list_log_versions", lambda self, s3, **kwargs: [0, 1, 2, 3, 4])
    started = time.monotonic()
    assert _get(client, "history", BROKEN_CHECKPOINT_TABLE).status_code == 504
    assert time.monotonic() - started < 5


def test_other_errors_stay_generic(client):
    res = _get(client, "info", "s3://lake/team/missing.delta")
    assert res.status_code == 500
    assert "S3 did not respond" not in res.text
