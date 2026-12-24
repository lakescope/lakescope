import pytest

from lakescope.sample_data.tables import BUCKET, CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY


@pytest.mark.parametrize("key", [CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY])
def test_a_vacuum_that_is_not_in_the_log_is_null(client, key):
    health = client.get("/api/health", params={"path": f"s3://{BUCKET}/{key}"}).json()
    assert health["current_version"] == 0
    assert health["last_vacuum"] is None
    assert health["commits_skipped"] == 0
