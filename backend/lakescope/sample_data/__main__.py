"""Seed the local S3 emulator: python -m lakescope.sample_data"""
import os
import sys
import tempfile
from pathlib import Path

import boto3

from lakescope.sample_data.tables import BUCKET, KEYS, seed

# Seeding replaces objects, so never fall through to real AWS
if not os.getenv("AWS_ENDPOINT_URL"):
    sys.exit("AWS_ENDPOINT_URL is not set: refusing to seed anything but a local S3 emulator")

with tempfile.TemporaryDirectory() as workdir:
    seed(boto3.client("s3"), Path(workdir))

for key in KEYS:
    print(f"Seeded s3://{BUCKET}/{key}")
