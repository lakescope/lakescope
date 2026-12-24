"""The sample Delta tables, shared by the backend tests and the local Compose setup.

Development only: this package needs the dev dependencies and is not part of the production image.
"""
from pathlib import Path

import pyarrow as pa
from deltalake import DeltaTable, Field, Schema, write_deltalake
from deltalake.schema import ArrayType, MapType, PrimitiveType, StructType

BUCKET = "lake"
ORDERS_KEY = "team/orders.delta"
BROKEN_KEY = "team/broken.delta"
CUSTOMERS_KEY = "raw/customers"  # no .delta suffix, which is only a convention
NO_VACUUM_BROKEN_KEY = "test/no-vacuum-broken.delta"
TYPES_KEY = "test/types.delta"


def _append_orders(table: Path, i: int) -> None:
    write_deltalake(
        str(table),
        pa.table({"id": [i, i + 100], "day": ["mon", "tue"]}),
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
    write_deltalake(str(table), pa.table({"id": [1, 2, 3], "name": ["Ada", "Grace", "Edsger"]}), name="customers")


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


def seed(s3, workdir: Path) -> None:
    """Create the bucket and the tables. Safe to repeat: existing sample tables are replaced."""
    s3.create_bucket(Bucket=BUCKET)
    table = workdir / "orders.delta"
    build_orders(table)
    upload(s3, table, BUCKET, ORDERS_KEY)
    break_checkpoint(table)
    upload(s3, table, BUCKET, BROKEN_KEY)
    build_customers(workdir / "customers")
    upload(s3, workdir / "customers", BUCKET, CUSTOMERS_KEY)
    # The same table with an unreadable checkpoint: the JSON log is read, and it has no VACUUM
    DeltaTable(str(workdir / "customers")).create_checkpoint()
    break_checkpoint(workdir / "customers")
    upload(s3, workdir / "customers", BUCKET, NO_VACUUM_BROKEN_KEY)
    build_types(workdir / "types.delta")
    upload(s3, workdir / "types.delta", BUCKET, TYPES_KEY)
