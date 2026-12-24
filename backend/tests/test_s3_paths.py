import pytest

from lakescope.s3_paths import (
    BucketNotAllowed,
    InvalidPath,
    parse_allowed_buckets,
    split_s3_uri,
    validate_table_uri,
)


@pytest.mark.parametrize("uri, expected", [
    ("s3://lake/team/orders.delta", "s3://lake/team/orders.delta"),
    ("  s3://lake/team/orders.delta/ ", "s3://lake/team/orders.delta"),
    ("s3://my.bucket-1/a b/day=1/t", "s3://my.bucket-1/a b/day=1/t"),
    ("s3://lake", "s3://lake"),
])
def test_accepts_s3_tables(uri, expected):
    assert validate_table_uri(uri, None) == expected


@pytest.mark.parametrize("uri", [
    "", "orders.delta", "/data/orders.delta", "./orders.delta",
    "file:///data/orders.delta", "http://localhost/t", "https://localhost/t",
    "gs://lake/t", "s3a://lake/t", "S3://lake/t",
    "s3://", "s3:///t", "s3://a/t", "s3://Lake/t", "s3://user@lake/t", "s3://lake:80/t",
    "s3://lake/a/../b", "s3://lake/./b", "s3://lake/%2E%2e/b", "s3://lake/a//b",
    "s3://lake/t?x=1", "s3://lake/t#x", "s3://lake/a\\b", "s3://lake/a\nb",
])
def test_rejects_other_paths(uri):
    with pytest.raises(InvalidPath):
        validate_table_uri(uri, None)


def test_allowlist_is_an_exact_match():
    allowed = parse_allowed_buckets(" lake , other ")
    assert split_s3_uri("s3://lake/t", allowed) == ("lake", "t")
    for bucket in ("lake2", "my-lake", "lake.other"):
        with pytest.raises(BucketNotAllowed):
            split_s3_uri(f"s3://{bucket}/t", allowed)


def test_blank_allowlist_allows_every_bucket():
    assert parse_allowed_buckets(None) is None
    assert parse_allowed_buckets("  ") is None


@pytest.mark.parametrize("value", [",", "s3://lake", "lake;other", "lake,Bad_Name"])
def test_malformed_allowlist_is_an_error(value):
    with pytest.raises(ValueError):
        parse_allowed_buckets(value)
