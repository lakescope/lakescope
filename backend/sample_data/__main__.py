"""Seed the local S3 emulator: python -m sample_data"""
import os
import sys
import tempfile
from pathlib import Path

import boto3

from sample_data.tables import BROKEN_KEY, BUCKET, CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY, ORDERS_KEY, TYPES_KEY, seed

# Seeding replaces objects, so never fall through to real AWS
if not os.getenv("AWS_ENDPOINT_URL"):
    sys.exit("AWS_ENDPOINT_URL is not set: refusing to seed anything but a local S3 emulator")

with tempfile.TemporaryDirectory() as workdir:
    seed(boto3.client("s3"), Path(workdir))

for key in (ORDERS_KEY, BROKEN_KEY, CUSTOMERS_KEY, NO_VACUUM_BROKEN_KEY, TYPES_KEY):
    print(f"Seeded s3://{BUCKET}/{key}")
