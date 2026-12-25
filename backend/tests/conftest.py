import os

import boto3
import pytest
from moto.server import ThreadedMotoServer

from lakescope.sample_data.tables import BROKEN_KEY, BUCKET, ORDERS_KEY, seed

TABLE = f"s3://{BUCKET}/{ORDERS_KEY}"
BROKEN_CHECKPOINT_TABLE = f"s3://{BUCKET}/{BROKEN_KEY}"


@pytest.fixture(scope="session", autouse=True)
def s3(tmp_path_factory):
    """Local S3 emulator holding the sample Delta tables; tests never reach AWS."""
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
    seed(client, tmp_path_factory.mktemp("tables"))

    yield client
    server.stop()


@pytest.fixture
def client(s3):
    from fastapi.testclient import TestClient

    from lakescope.main import app

    return TestClient(app, base_url="http://localhost")


@pytest.fixture(autouse=True)
def no_kept_tables(s3):
    """Tests do not see tables that an earlier test loaded."""
    from lakescope.main import SNAPSHOTS

    SNAPSHOTS.clear()
