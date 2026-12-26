"""The sample Delta tables, shared by `lakescope demo`, the backend tests and the local Compose setup."""
import json
import shutil
from pathlib import Path

from arro3.core import Array, DataType, Table
from deltalake import DeltaTable, Field, Schema, write_deltalake
from deltalake.schema import ArrayType, MapType, PrimitiveType, StructType

BUCKET = "lake"
ORDERS_KEY = "team/orders.delta"
BROKEN_KEY = "team/broken.delta"
CUSTOMERS_KEY = "raw/customers"  # no .delta suffix, which is only a convention
NO_VACUUM_BROKEN_KEY = "test/no-vacuum-broken.delta"
TYPES_KEY = "test/types.delta"
SMALL_FILES_KEY = "test/small-files.delta"
NO_COMMIT_INFO_KEY = "test/no-commit-info.delta"
NO_METADATA_BROKEN_KEY = "test/no-metadata-broken.delta"
KEYS = (ORDERS_KEY, BROKEN_KEY, CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY, TYPES_KEY, SMALL_FILES_KEY,
        NO_COMMIT_INFO_KEY, NO_METADATA_BROKEN_KEY)


def _table(**columns: list) -> Table:
    # arro3 rather than pyarrow, because it is already a dependency of deltalake and much smaller
    return Table.from_pydict({
        name: Array(values, DataType.int64() if isinstance(values[0], int) else DataType.string())
        for name, values in columns.items()
    })


def _append_orders(table: Path, i: int) -> None:
    write_deltalake(
        str(table),
        _table(id=[i, i + 100], day=["mon", "tue"]),
        mode="append",
        partition_by=["day"],
        name="orders",
    )


def build_orders(table: Path) -> None:
    """Write the orders table to a local folder.

    Versions 0-9 are WRITE, 10 OPTIMIZE, 11 VACUUM START, 12 VACUUM END (with a checkpoint), 13 WRITE.
    That leaves 4 live files (2 per partition) holding 22 rows.
    """
    for i in range(10):
        _append_orders(table, i)
    DeltaTable(str(table)).optimize.compact()
    DeltaTable(str(table)).vacuum(retention_hours=0, dry_run=False, enforce_retention_duration=False)
    DeltaTable(str(table)).create_checkpoint()
    _append_orders(table, 10)


def build_customers(table: Path) -> None:
    """Write the customers table to a local folder: one commit with 3 rows."""
    write_deltalake(str(table), _table(id=[1, 2, 3], name=["Ada", "Grace", "Edsger"]), name="customers")


def build_types(table: Path) -> None:
    """Write an empty table to a local folder, with nested, decimal, required, generated and commented columns."""
    string, long = PrimitiveType("string"), PrimitiveType("long")
    address = StructType([
        Field("city", string),
        Field("zip", string, nullable=False),
        Field("geo point", StructType([Field("latitude", PrimitiveType("double")),
                                       Field("longitude", PrimitiveType("double"))])),
    ])
    DeltaTable.create(
        str(table),
        Schema([
            Field("id", long, nullable=False, metadata={"comment": "Order number, unique per shop"}),
            Field("amount", PrimitiveType("decimal(18,2)")),
            Field("tags", ArrayType(string)),
            Field("counters", MapType(string, long)),
            Field("shipping_address", address, nullable=False, metadata={
                "comment": "Where the order goes. <b>Not</b> the billing address",
                "delta.generationExpression": "named_struct('city', city, 'zip', zip, 'geo point', location)",
            }),
            Field("a_column_name_that_is_much_longer_than_the_panel_is_wide", string, nullable=False),
            Field("day", PrimitiveType("date"), nullable=False),
        ]),
        partition_by=["day"],
        name="types",
    )


def build_small_files(table: Path) -> None:
    """Write a table to a local folder: 12 commits of one row, so 12 small files that OPTIMIZE could merge."""
    for i in range(12):
        write_deltalake(str(table), _table(id=[i]), mode="append", name="small-files")


def build_no_commit_info(table: Path) -> None:
    """Write a table to a local folder where version 4 has no commitInfo, which the Delta protocol allows.

    Versions 0-2 are WRITE, 3 OPTIMIZE, 4 and 5 WRITE.
    """
    for i in range(6):
        if i == 3:
            DeltaTable(str(table)).optimize.compact()
        else:
            write_deltalake(str(table), _table(id=[i]), mode="append", name="no-commit-info")
    remove_commit_info(table, 4)


def remove_commit_info(table: Path, version: int) -> None:
    """Take the commitInfo out of a commit."""
    commit = table / "_delta_log" / f"{version:020d}.json"
    lines = commit.read_text(encoding="utf-8").splitlines()
    commit.write_text("\n".join(line for line in lines if "commitInfo" not in json.loads(line)), encoding="utf-8")


def clean_up_log(table: Path, first: int) -> None:
    """Delete the commits before version first, as writers do with old ones that a checkpoint covers."""
    for version in range(first):
        (table / "_delta_log" / f"{version:020d}.json").unlink()


def break_checkpoint(table: Path) -> None:
    """Make the table's checkpoint unreadable, so LakeScope falls back to the JSON log."""
    checkpoints = list((table / "_delta_log").glob("*.checkpoint.parquet"))
    if not checkpoints:
        raise RuntimeError(f"No checkpoint to break in {table}")
    for checkpoint in checkpoints:
        checkpoint.write_bytes(b"not a parquet file")


def upload(s3, table: Path, bucket: str, key: str) -> None:
    """Upload a local table, replacing whatever is already stored under the key."""
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{key}/"):
        for obj in page.get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
    for f in sorted(table.rglob("*")):
        if f.is_file():
            s3.upload_file(str(f), bucket, f"{key}/{f.relative_to(table).as_posix()}")


def build_all(root: Path) -> None:
    """Write every sample table to its key under a local folder."""
    build_orders(root / ORDERS_KEY)
    shutil.copytree(root / ORDERS_KEY, root / BROKEN_KEY)
    break_checkpoint(root / BROKEN_KEY)
    build_customers(root / CUSTOMERS_KEY)
    # The same table with an unreadable checkpoint: the JSON log is read, and it has no VACUUM
    shutil.copytree(root / CUSTOMERS_KEY, root / NO_VACUUM_BROKEN_KEY)
    DeltaTable(str(root / NO_VACUUM_BROKEN_KEY)).create_checkpoint()
    break_checkpoint(root / NO_VACUUM_BROKEN_KEY)
    build_types(root / TYPES_KEY)
    build_small_files(root / SMALL_FILES_KEY)
    build_no_commit_info(root / NO_COMMIT_INFO_KEY)
    # The orders table without the commits before its unreadable checkpoint, so its metadata is unknown
    shutil.copytree(root / BROKEN_KEY, root / NO_METADATA_BROKEN_KEY)
    clean_up_log(root / NO_METADATA_BROKEN_KEY, 12)


def seed(s3, workdir: Path) -> None:
    """Create the bucket and the tables. Safe to repeat: existing sample tables are replaced."""
    s3.create_bucket(Bucket=BUCKET)
    build_all(workdir)
    for key in KEYS:
        upload(s3, workdir / key, BUCKET, key)
