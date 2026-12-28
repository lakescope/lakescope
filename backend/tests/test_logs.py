"""What S3 answers to a refused request can hold the session token, which must not get out."""
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import httpx
import pytest
from botocore.exceptions import ClientError, CredentialRetrievalError
from botocore.parsers import ResponseParserError

from lakescope import logs
from lakescope.delta_reader import _resolve_storage_options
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
            body = self.server.body or body
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.key, server.body = "0.json", None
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


@pytest.mark.parametrize("status", [200, 403])  # not 500, which delta-rs tries again for 30 s
@pytest.mark.parametrize("body", [
    f"<Error><Code>AccessDenied</Code><Message>No {TOKEN}</Message></Error>",  # boto3 quotes the message
    f'{{"message": "No", "token": "{TOKEN}", "key": "{KEY_ID}"}}',
    f"<html><body>{TOKEN} {KEY_ID}</body></html>",
    f"No: {TOKEN}: {KEY_ID}",
], ids=["message", "json", "html", "text"])
def test_an_answer_in_any_format_stays_out_of_the_log(refusing_s3, tmp_path, status, body):
    refusing_s3.refusal, refusing_s3.body = ("", status), body.encode()
    answers, output = _requests(SERVER, refusing_s3, tmp_path)
    everything = output + "".join(answer.text + str(answer.headers) for answer in answers)
    assert not [secret for secret in (TOKEN, KEY_ID, SECRET) if secret in everything]
    assert "failed" in output


def _logged(e: Exception) -> str:
    """The log of an error that is quoted in a warning and is the cause of another one in a traceback."""
    try:
        try:
            raise e
        except Exception as cause:
            raise RuntimeError(f"Could not load: {cause}") from cause
    except RuntimeError as outer:
        info = (RuntimeError, outer, outer.__traceback__)
        record = logging.LogRecord("x", logging.ERROR, "", 0, "Warning: %s", (e,), info)
    return LogFormatter("%(message)s").format(record)


@pytest.mark.parametrize("error, kept", [
    (ClientError({"Error": {"Code": "ExpiredToken", "Message": f"No\n{TOKEN}"}}, "ListObjectsV2"),
     "AWS answered ListObjectsV2 with the error code ExpiredToken. The AWS credentials have expired"),
    (ResponseParserError(f"Unable to parse response, invalid XML received:\nb'{TOKEN}'"), "is not valid"),
    (CredentialRetrievalError(provider="custom-process", error_msg=f"No\n{TOKEN}"), "could not be retrieved"),
    (OSError(f"Error performing GET http://s3/b/t - Server returned non-2xx status code: 403 Forbidden: {TOKEN}"),
     "http://s3/b/t - Server returned non-2xx status code: 403 Forbidden [answer of S3 left out]"),
    (OSError("Server returned non-2xx status code\n \x1b[31m↳\x1b[0m 500 Internal Server Error\n"
             f" \x1b[31m↳\x1b[0m {TOKEN}\n"),
     "500 Internal Server Error [answer of S3 left out]"),
    (OSError(f"Got invalid list response\n string \"{TOKEN}\""), "Got invalid list response [answer of S3 left out]"),
])
def test_errors_keep_only_what_is_safe(error, kept):
    # These tokens are not among the credentials that LakeScope knows, such as those of a renewed session
    text = _logged(error)
    assert TOKEN not in text
    assert text.count(kept) == 3  # the warning, the cause and the error that quotes it
    assert "Traceback" in text


def test_known_credentials_are_hidden(monkeypatch):
    monkeypatch.setattr(logs, "_secrets", set())
    monkeypatch.setenv("AWS_SESSION_TOKEN", "from+the/environment==")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    logs.hide("from a profile", None)
    message = "from+the/environment== from%2Bthe%2Fenvironment%3D%3D from+the\\/environment== from a profile s3://test"
    record = logging.LogRecord("x", logging.ERROR, "", 0, message, (), None)
    assert LogFormatter("%(message)s").format(record) == "[hidden] [hidden] [hidden] [hidden] s3://test"


@pytest.mark.parametrize("source", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "a profile"])
@pytest.mark.parametrize("secret", [
    "FAKE+SECRET/VALUE\n", "FAKE+SECRET/VALUE\r\n", "\t FAKE+SECRET/VALUE ", "FAKE+SECRET\n/VALUE",
    "FAKE\"SECRET\\/VALUE\n",
], ids=["line break", "windows line break", "spaces", "line break inside", "quotes"])
def test_a_malformed_credential_is_hidden_however_it_is_written(monkeypatch, source, secret):
    monkeypatch.setattr(logs, "_secrets", set())
    if source == "a profile":
        logs.hide(secret)
    else:
        monkeypatch.setenv(source, secret)
    trimmed = secret.strip()
    for value in (secret, trimmed):
        for written in (value, repr(value), repr(value.encode()), json.dumps(value),
                        json.dumps(value).replace("/", "\\/"), quote(value, safe="")):
            record = logging.LogRecord("x", logging.ERROR, "", 0, f"before {written} after", (), None)
            text = LogFormatter("%(message)s").format(record)
            assert "[hidden]" in text
            assert "FAKE" not in text and "SECRET" not in text and "VALUE" not in text


def test_a_short_value_with_spaces_around_it_is_not_taken_for_a_secret(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test\n\n\n\n\n")
    record = logging.LogRecord("x", logging.ERROR, "", 0, "s3://test", (), None)
    assert LogFormatter("%(message)s").format(record) == "s3://test"


@pytest.mark.parametrize("name", ["AWS_ACCESS_KEY_ID", "AWS_SESSION_TOKEN"])  # those that are sent to S3
def test_a_credential_that_ends_in_a_line_break_stays_out_of_the_log(client, monkeypatch, caplog, name):
    monkeypatch.setenv(name, "FAKECREDENTIAL\n")
    caplog.handler.setFormatter(LogFormatter("%(message)s"))
    answers = [client.get(f"/api/{endpoint}", params={"path": "s3://bucket/table", "prefix": "s3://bucket/"})
               for endpoint in ENDPOINTS]
    assert all(answer.status_code >= 500 for answer in answers)
    assert "Browsing failed" in caplog.text and "[hidden]" in caplog.text
    assert "FAKECREDENTIAL" not in caplog.text + "".join(answer.text for answer in answers)


def test_credentials_of_a_profile_are_hidden(monkeypatch, tmp_path):
    monkeypatch.setattr(logs, "_secrets", set())
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name)
    (tmp_path / "credentials").write_text(
        f"[hidden]\naws_access_key_id={KEY_ID}\naws_secret_access_key={SECRET}\naws_session_token={TOKEN}\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    _resolve_storage_options("hidden", "us-east-1")
    record = logging.LogRecord("x", logging.ERROR, "", 0, f"{KEY_ID} {SECRET} {TOKEN}", (), None)
    assert LogFormatter("%(message)s").format(record) == "[hidden] [hidden] [hidden]"


@pytest.mark.parametrize("message, logged", [
    (f"failed: <Error><Token-0>{TOKEN}", "failed: [answer of S3 left out]"),  # cut off
    (f'a <Error xmlns="x"><Token-0>{TOKEN}</Token-0></Error> b <Error>{TOKEN}</Error> c',
     "a [answer of S3 left out] b [answer of S3 left out] c"),
    ("Loading table", "Loading table"),
])
def test_log_formatter(message, logged):
    record = logging.LogRecord("x", logging.ERROR, "", 0, message, (), None)
    assert LogFormatter("%(message)s").format(record) == logged
