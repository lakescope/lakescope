"""Validation of the S3 locations a request may name."""
import re
from typing import Optional

_SCHEME = "s3://"
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
# Characters that URL parsers treat specially, plus control characters
_UNSAFE_IN_TABLE_KEY = re.compile(r"[\x00-\x1f\x7f?#\\]")
_DOT_SEGMENTS = {".", ".."}


class InvalidPath(ValueError):
    """The path is malformed. The message is safe to return to clients."""


class BucketNotAllowed(ValueError):
    """The bucket is not on the allowlist. The message is safe to return to clients."""


def parse_allowed_buckets(value: Optional[str]) -> Optional[frozenset[str]]:
    """Parse a comma-separated allowlist. None means every bucket is allowed."""
    if not value or not value.strip():
        return None
    names = [name.strip() for name in value.split(",") if name.strip()]
    bad = [name for name in names if not _BUCKET.fullmatch(name)]
    if bad or not names:
        # Refuse to start rather than run with a different allowlist than intended
        raise ValueError(f"ALLOWED_BUCKETS must be comma-separated bucket names, got {value!r}")
    return frozenset(names)


def split_s3_uri(uri: str, allowed_buckets: Optional[frozenset[str]]) -> tuple[str, str]:
    """Return (bucket, key) for an s3:// URI whose bucket is allowed."""
    if not uri.startswith(_SCHEME):
        raise InvalidPath("Path must start with s3://")
    bucket, _, key = uri[len(_SCHEME):].partition("/")
    if not _BUCKET.fullmatch(bucket):
        raise InvalidPath("Path does not contain a valid S3 bucket name")
    if allowed_buckets is not None and bucket not in allowed_buckets:
        raise BucketNotAllowed("This bucket is not in ALLOWED_BUCKETS")
    return bucket, key


def validate_table_uri(uri: str, allowed_buckets: Optional[frozenset[str]]) -> str:
    """Return the normalized s3:// URI of a table, or raise."""
    bucket, key = split_s3_uri(uri.strip(), allowed_buckets)
    key = key.rstrip("/")
    if _UNSAFE_IN_TABLE_KEY.search(key):
        raise InvalidPath("Path contains unsupported characters")
    segments = key.lower().replace("%2e", ".").split("/")
    if key and ("" in segments or _DOT_SEGMENTS.intersection(segments)):
        raise InvalidPath("Path contains empty or relative segments")
    return f"{_SCHEME}{bucket}/{key}" if key else f"{_SCHEME}{bucket}"
