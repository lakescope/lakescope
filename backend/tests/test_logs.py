"""What S3 answers to a refused request can hold the session token, which must not get out."""
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from lakescope.logs import LogFormatter

TOKEN, KEY_ID, SECRET = "FAKESESSIONTOKEN", "FAKEKEYID", "FAKESECRETKEY"
ENDPOINTS = ["info", "history", "schema", "files", "health", "browse"]

SERVER = ["-m", "uvicorn", "lakescope.main:app"]  # as in the Dockerfile
# The command sets up the log before it imports the server. It does not start without a built UI
COMMAND = ["-c", """
import logging, pathlib, sys
from lakescope import cli, main
main.UI_DIR = pathlib.Path(sys.argv.pop(1))
logging.getLogger().handlers.clear()
cli.main()
"""]


@pytest.fixture
def refusing_s3():
    """An S3 endpoint that answers like AWS, which repeats the session token and the key ID."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, status = self.server.refusal
            # The key makes the reader take a refusal for an unreadable checkpoint if it ends in .parquet
            body = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>{code}</Code><Message>No</Message>'
                    f"<Key>{self.server.key}</Key><Token-0>{TOKEN}</Token-0>"
                    f"<AWSAccessKeyId>{KEY_ID}</AWSAccessKeyId></Error>").encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.key = "0.json"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _requests(start, s3, tmp_path):
    """Start LakeScope in its own process, call every endpoint, and return the answers and all output."""
    env = {**os.environ, "AWS_ENDPOINT_URL": f"http://127.0.0.1:{s3.server_port}", "AWS_ACCESS_KEY_ID": KEY_ID,
           "AWS_SECRET_ACCESS_KEY": SECRET, "AWS_SESSION_TOKEN": TOKEN, "PYTHONUNBUFFERED": "1"}
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = str(free.getsockname()[1])
    if start is COMMAND:
        (tmp_path / "index.html").touch()
        arguments = [*COMMAND, str(tmp_path), "s3://bucket/table", "--no-browser", "--port", port]
    else:
        arguments = [*start, "--port", port]
    output = tmp_path / "output.txt"
    with output.open("wb") as file:
        process = subprocess.Popen([sys.executable, *arguments], env=env, stdout=file, stderr=subprocess.STDOUT)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            deadline = time.monotonic() + 30
            while True:
                try:
                    client.get("/health")
                    break
                except httpx.TransportError:
                    assert process.poll() is None and time.monotonic() < deadline, output.read_text()
                    time.sleep(0.1)
            answers = [client.get(f"/api/{name}", params={"path": "s3://bucket/table", "prefix": "s3://bucket/table"})
                       for name in ENDPOINTS]
    finally:
        process.terminate()
        process.wait(10)
    return answers, output.read_text()


@pytest.mark.parametrize("start", [SERVER, COMMAND], ids=["server", "command"])
@pytest.mark.parametrize("code, status, key, advice", [
    ("ExpiredToken", 400, "0.json", "The AWS credentials have expired. Get new ones"),
    ("InvalidAccessKeyId", 403, "0.json", "AWS did not accept the credentials. Get new ones"),
    ("AccessDenied", 403, "0.json", "The AWS credentials need s3:GetObject"),
    ("SomethingElse", 400, "0.json", "its error code is SomethingElse.]"),
    # Taken for an unreadable checkpoint, which is logged as a warning before the JSON log is tried
    ("ExpiredToken", 400, "0.checkpoint.parquet", "falling back to JSON log"),
])
def test_a_refusal_of_s3_is_explained_without_secrets(refusing_s3, tmp_path, start, code, status, key, advice):
    refusing_s3.refusal, refusing_s3.key = (code, status), key
    answers, output = _requests(start, refusing_s3, tmp_path)
    everything = output + "".join(answer.text + str(answer.headers) for answer in answers)
    assert not [secret for secret in (TOKEN, KEY_ID, SECRET) if secret in everything]
    for name, answer in zip(ENDPOINTS, answers, strict=True):
        if name == "files" and key.endswith(".parquet"):
            assert answer.json()["error"].startswith("Checkpoint parquet too large")
        else:
            assert answer.status_code == 500
            assert "See the backend log" in answer.json()["detail"]
    assert advice in output
    assert f"[answer of S3 left out, its error code is {code}." in output


@pytest.mark.parametrize("message, logged", [
    (f"failed: <Error><Token-0>{TOKEN}", "failed: [answer of S3 left out]"),  # cut off
    (f'a <Error xmlns="x"><Token-0>{TOKEN}</Token-0></Error> b <Error>{TOKEN}</Error> c',
     "a [answer of S3 left out] b [answer of S3 left out] c"),
    ("Loading table", "Loading table"),
])
def test_log_formatter(message, logged):
    record = logging.LogRecord("x", logging.ERROR, "", 0, message, (), None)
    assert LogFormatter("%(message)s").format(record) == logged
