import os
from pathlib import Path

import boto3
import pyarrow as pa
import pytest
from deltalake import DeltaTable, write_deltalake
from moto.server import ThreadedMotoServer

BUCKET = "lake"
TABLE = f"s3://{BUCKET}/team/orders.delta"
BROKEN_CHECKPOINT_TABLE = f"s3://{BUCKET}/team/broken.delta"


def _upload(s3, local: Path, prefix: str) -> None:
    for f in local.rglob("*"):
        if f.is_file():
            s3.upload_file(str(f), BUCKET, f"{prefix}/{f.relative_to(local)}")


@pytest.fixture(scope="session", autouse=True)
def s3(tmp_path_factory):
    """Local S3 emulator holding two Delta tables; tests never reach AWS."""
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        os.environ.pop(name, None)
    os.environ.update(
        AWS_ENDPOINT_URL=f"http://{host}:{port}",
        AWS_ALLOW_HTTP="true",
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_REGION="us-east-1",
        AWS_EC2_METADATA_DISABLED="true",
    )
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket=BUCKET)

    table = tmp_path_factory.mktemp("tables") / "orders.delta"
    for i in range(4):
        write_deltalake(
            str(table),
            pa.table({"id": [i, i + 100], "day": ["mon", "tue"]}),
            mode="append",
            partition_by=["day"],
            name="orders",
        )
    DeltaTable(str(table)).optimize.compact()
    _upload(client, table, "team/orders.delta")

    # Same table, but with a checkpoint delta-rs cannot read
    DeltaTable(str(table)).create_checkpoint()
    checkpoint = next((table / "_delta_log").glob("*.checkpoint.parquet"))
    checkpoint.write_bytes(b"not a parquet file")
    _upload(client, table, "team/broken.delta")

    yield client
    server.stop()


@pytest.fixture
def client(s3):
    from fastapi.testclient import TestClient

    from src.main import app

    return TestClient(app, base_url="http://localhost")
