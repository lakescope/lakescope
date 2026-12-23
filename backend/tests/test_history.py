"""Commit history: metrics by writer, and completeness of the JSON-log fallback."""
import pytest
from conftest import BROKEN_CHECKPOINT_TABLE, TABLE

from src.delta_reader import DeltaReader


def test_fallback_history_goes_back_to_commit_0(client):
    versions = [
        [c["version"] for c in client.get("/api/history", params={"path": path}).json()]
        for path in (TABLE, BROKEN_CHECKPOINT_TABLE)
    ]
    assert versions[1] == versions[0]
    assert versions[1][-1] == 0


@pytest.mark.parametrize("start", [0, 1, 3])
def test_log_listing_includes_the_first_version(s3, start):
    reader = DeltaReader(TABLE, None, "us-east-1")
    assert reader._list_log_versions(s3, from_version=start)[0] == start
