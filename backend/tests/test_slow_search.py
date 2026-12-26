"""Searches of a long log for the metadata: shared by requests, stopped with the last one, not in the way of others."""
import asyncio
import http.client
import json
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import pytest
import uvicorn
from conftest import BUCKET, write_commits
from werkzeug.serving import WSGIRequestHandler

from lakescope import delta_reader, main, snapshots
from lakescope.delta_reader import HISTORY_READS, DeltaReader
from lakescope.sample_data.tables import upload

LAST = 199          # the newest version of the slow tables. Their metadata is in commit 0
HELD_BELOW = 150    # commits before this one are only read when the test says so
WAITING = ("info", "schema", "health")  # the endpoints that need the metadata


def until(condition, what: str) -> None:
    """Wait for something that happens in another thread. The time only limits how long a failure takes."""
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline, f"waited in vain until {what}"
        time.sleep(0.005)


def metadata_action(*columns: str) -> dict:
    fields = [{"name": name, "type": "long", "nullable": True, "metadata": {}} for name in columns]
    return {"metaData": {
        "id": "t", "format": {"provider": "parquet", "options": {}}, "partitionColumns": [], "configuration": {},
        "schemaString": json.dumps({"type": "struct", "fields": fields}), "createdTime": 0,
    }}


def make_table(folder, last: int = LAST):
    """A table whose checkpoint cannot be read. Its metadata is searched for from the last commit to the first."""
    write_commits(folder, 0, last)
    (folder / "_delta_log" / f"{last:020d}.checkpoint.parquet").write_bytes(b"not a parquet file")
    (folder / "_delta_log" / "_last_checkpoint").write_text(json.dumps({"version": last, "size": 1}))
    return folder


def add_commit(folder, version: int, *actions: dict) -> None:
    write_commits(folder, version, version)
    with open(folder / "_delta_log" / f"{version:020d}.json", "a") as f:
        f.writelines(f"\n{json.dumps(action)}" for action in actions)


class Storage:
    """Holds back the reads of old commits of the slow tables, and counts all reads."""

    def __init__(self, held_below: int = HELD_BELOW):
        self.held_below = held_below
        self.reads: Counter = Counter()     # by table and version
        self.held = 0
        self._changed = threading.Condition()
        self._allowed = 0

    def read(self, table: str, version: int) -> None:
        with self._changed:
            self.reads[table, version] += 1
            if table.rpartition("/")[2].startswith("slow") and version < self.held_below:
                self.held += 1
                assert self._changed.wait_for(lambda: self._allowed > 0, timeout=60)
                self._allowed -= 1
                self.held -= 1

    def release(self, reads: int = 1_000_000) -> None:
        with self._changed:
            self._allowed += reads
            self._changed.notify_all()

    def versions(self, table: str) -> list[int]:
        return sorted(version for (path, version), n in self.reads.items() for _ in range(n) if path.endswith(table))


@pytest.fixture
def storage(monkeypatch, tmp_path):
    """Local tables in tmp_path on slow storage. Only a few commits are kept, so most can only be shared by a search."""
    storage = Storage()
    original = DeltaReader._read_log_json

    def read(self, s3, version):
        storage.read(self.path, version)
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", read)
    monkeypatch.setattr(delta_reader, "MAX_HISTORY_COMMITS", 20)
    monkeypatch.setattr(delta_reader, "MAX_HEALTH_COMMITS", 20)
    monkeypatch.setattr(main, "LOCAL_ROOT", tmp_path.resolve())
    yield storage
    storage.release()


class Server:
    """The real server on a real port, so that clients can close their connection."""

    def __init__(self):
        self.open = 0  # requests that have arrived and are not done, including their thread
        self.left = 0  # clients that have disconnected, once the request knows it
        config = uvicorn.Config(self._app, host="127.0.0.1", port=0, log_config=None, lifespan="off", interface="asgi3")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run)

    async def _app(self, scope, receive, send):
        def count() -> None:
            self.left += 1

        async def watched_receive():
            message = await receive()
            if message["type"] == "http.disconnect":
                asyncio.get_running_loop().call_soon(count)  # after the request has handled the message
            return message

        self.open += 1
        try:
            await main.app(scope, watched_receive, send)
        finally:
            self.open -= 1

    def __enter__(self):
        self._thread.start()
        until(lambda: self._server.started, "the server runs")
        return self

    def __exit__(self, *args):
        self._server.should_exit = True
        self._thread.join()

    def ask(self, endpoint: str, table=None, timeout: float = 60, **params) -> http.client.HTTPConnection:
        """Send a request, without waiting for the answer. Closing the connection is what a closed page does."""
        port = self._server.servers[0].sockets[0].getsockname()[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        path = {} if table is None else {"path": table.resolve().as_posix()}
        connection.request("GET", f"{endpoint}?{urlencode(path | params)}")
        return connection

    def get(self, endpoint: str, table=None, **params):
        """The answer to a request that must not wait for a slow table."""
        return answer(self.ask(endpoint, table, timeout=15, **params))


@pytest.fixture
def server(storage):
    with Server() as server:
        yield server
        storage.release()


def answer(connection: http.client.HTTPConnection):
    response = connection.getresponse()
    body = json.loads(response.read())
    connection.close()
    assert response.status == 200, body
    return body


def columns(connection: http.client.HTTPConnection) -> list[str]:
    return [field["name"] for field in answer(connection)]


def no_search_runs() -> bool:
    return not any(thread.name == "search" for thread in threading.enumerate())


def check_that_others_answer(server, tmp_path) -> None:
    assert server.get("/health") == {"status": "ok"}
    write_commits(tmp_path / "healthy", 0, 3)
    make_table(tmp_path / "small", 7)  # needs a search too, but a short one
    for name, version in (("healthy", 3), ("small", 7)):
        for endpoint in WAITING:
            server.get(f"/api/{endpoint}", tmp_path / name)
        assert server.get("/api/info", tmp_path / name)["version"] == version
    assert server.get("/api/browse")["tables"]


# --- Other requests ------------------------------------------------------------------------------


def test_many_views_of_one_slow_table_do_not_block_others(server, storage, tmp_path):
    table = make_table(tmp_path / "slow")
    views = [server.ask(f"/api/{endpoint}", table) for _ in range(15) for endpoint in WAITING]
    until(lambda: server.open == len(views) and storage.held, "all views wait for the search")

    check_that_others_answer(server, tmp_path)
    # Nor what does not need the metadata of the slow table itself
    assert server.get("/api/history", table, limit=20)[0]["version"] == LAST
    assert server.open == len(views)

    storage.release()
    answers = [answer(view) for view in views]
    assert {a["version"] for a in answers[0::3]} == {LAST}
    assert {field["name"] for a in answers[1::3] for field in a} == {"id"}
    assert {a["metadata_error"] for a in answers[0::3] + answers[2::3]} == {None}
    versions = storage.versions("slow")
    assert [v for v in versions if v < HELD_BELOW] == list(range(HELD_BELOW))  # each was read once


def test_several_slow_tables_do_not_block_others(server, storage, tmp_path):
    tables = [make_table(tmp_path / f"slow{i}") for i in range(5)]
    views = [server.ask(f"/api/{endpoint}", table) for table in tables for _ in range(3) for endpoint in WAITING]
    until(lambda: server.open == len(views) and len({t for t, v in storage.reads if v < HELD_BELOW}) == len(tables),
          "all tables are searched")
    check_that_others_answer(server, tmp_path)
    storage.release()
    assert all(answer(view) for view in views)


def test_beyond_the_limit_of_threads_health_still_answers(server, storage, tmp_path, monkeypatch):
    """Other tables wait for their turn then, and get it when a slow request is done."""
    monkeypatch.setattr(main, "MAX_TABLE_THREADS", 2)
    slow = [server.ask("/api/info", make_table(tmp_path / f"slow{i}")) for i in range(2)]
    until(lambda: storage.held, "both threads are used")
    write_commits(tmp_path / "healthy", 0, 3)
    other = server.ask("/api/info", tmp_path / "healthy")
    until(lambda: server.open == 3, "the third request has arrived")
    assert server.get("/health") == {"status": "ok"}
    assert server.get("/api/browse")["tables"]
    slow[0].close()
    assert answer(other)["version"] == 3


def test_searches_take_turns_when_there_are_too_many_reads(server, storage, tmp_path, monkeypatch):
    with ThreadPoolExecutor(HISTORY_READS) as pool:
        monkeypatch.setattr(delta_reader, "_search_reads", pool)
        slow = server.ask("/api/schema", make_table(tmp_path / "slow", 131))  # all of its commits are held back
        until(lambda: storage.held == HISTORY_READS, "the slow table uses all reads")
        small = server.ask("/api/schema", make_table(tmp_path / "small", 7))
        until(lambda: pool._work_queue.qsize() == 8, "the reads of the small table are waiting")
        storage.release(HISTORY_READS)  # one step of the slow search, which has more of them
        assert columns(small) == ["id"]
        storage.release()
        assert columns(slow) == ["id"]


# --- Sharing a search ----------------------------------------------------------------------------


@pytest.fixture
def reload(server, storage, monkeypatch):
    """Views the table a first time, and again while the first search runs and the loaded table is out of date."""
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)

    def view(table, change=lambda: None):
        first = [server.ask("/api/info", table), server.ask("/api/schema", table)]
        until(lambda: storage.held, "the search has begun")
        change()
        return first, [server.ask("/api/info", table), server.ask("/api/schema", table)]

    return view


@pytest.mark.parametrize("kept_tables", [4, 0])
def test_reloads_share_one_search(server, storage, tmp_path, reload, monkeypatch, kept_tables):
    monkeypatch.setattr(main.SNAPSHOTS, "max_tables", kept_tables)
    table = make_table(tmp_path / "slow")
    first, second = reload(table)
    third = [server.ask(f"/api/{endpoint}", table) for endpoint in WAITING]
    until(lambda: server.open == 7, "all views wait")
    for view in first:
        view.close()  # the others still wait for the search
    until(lambda: server.open == 5, "the first view is gone")
    storage.release()
    assert answer(second[0])["version"] == answer(third[0])["version"] == LAST
    assert columns(second[1]) == columns(third[1]) == ["id"]
    assert answer(third[2])["metadata_error"] is None
    assert storage.versions("slow") == list(range(LAST + 1))


def test_a_reload_reads_only_what_was_committed_since(server, storage, tmp_path, reload):
    table = make_table(tmp_path / "slow")
    first, second = reload(table, lambda: write_commits(table, LAST + 1, LAST + 3))
    until(lambda: (str(table.resolve()), LAST + 3) in storage.reads and server.open == 4, "the new commits are read")
    storage.release()
    assert [answer(view[0])["version"] for view in (first, second)] == [LAST, LAST + 3]
    assert columns(first[1]) == columns(second[1]) == ["id"]
    assert storage.versions("slow") == list(range(LAST + 4))


def test_a_reload_shows_newer_metadata_than_the_running_search(storage, tmp_path, reload):
    table = make_table(tmp_path / "slow")
    first, second = reload(table, lambda: add_commit(table, LAST + 1, metadata_action("id", "new")))
    # Without waiting for the search, which is still held back
    assert answer(second[0])["version"] == LAST + 1
    assert columns(second[1]) == ["id", "new"]
    storage.release()
    assert answer(first[0])["version"] == LAST
    assert columns(first[1]) == ["id"]


@pytest.mark.parametrize("last", [LAST, LAST + 1, LAST - 1])
def test_a_replaced_table_does_not_share_the_search(storage, tmp_path, reload, last):
    table = make_table(tmp_path / "slow")

    def replace():
        shutil.rmtree(table)
        make_table(table, last)
        (table / "_delta_log" / f"{0:020d}.json").write_text(json.dumps(metadata_action("other")))

    first, second = reload(table, replace)
    until(lambda: storage.reads[str(table.resolve()), HELD_BELOW - 1] == 2, "the new table is searched too")
    storage.release()
    assert answer(second[0])["version"] == last
    assert columns(second[1]) == ["other"]


def test_other_credentials_do_not_share_the_log(s3, tmp_path, monkeypatch):
    upload(s3, make_table(tmp_path / "t", 5), BUCKET, "slow-search/credentials")

    def snapshot():
        reader = DeltaReader(f"s3://{BUCKET}/slow-search/credentials", None, "us-east-1", main.SNAPSHOTS)
        return reader._load_snapshot()

    first, same = snapshot(), snapshot()
    assert first.log is same.log
    monkeypatch.setenv("AWS_SESSION_TOKEN", "of someone else")
    assert snapshot().log is not first.log


# --- Stopping a search ---------------------------------------------------------------------------


def test_a_search_stops_when_the_last_client_has_disconnected(server, storage, tmp_path, monkeypatch):
    """And a later view gets the right answer, without reading again what was read before."""
    table = make_table(tmp_path / "slow")
    # More than may run at the same time, so that some have not started when they are closed
    views = [server.ask(f"/api/{endpoint}", table) for endpoint in WAITING for _ in range(main.MAX_SAME_REQUESTS + 2)]
    until(lambda: server.open == len(views) and storage.held, "the search has begun")
    for view in views[1:]:
        view.close()
    until(lambda: server.open == 1, "all but one are gone")
    storage.release(1)
    assert not no_search_runs()  # one client still waits
    views[0].close()
    until(lambda: server.open == 0, "nothing is left of the requests")

    storage.release()
    until(no_search_runs, "the search has ended")
    # Only the two groups of commits that were being read
    assert storage.versions("slow") == list(range(LAST + 1 - 2 * HISTORY_READS, LAST + 1))

    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    info = server.get("/api/info", table)
    assert (info["version"], info["metadata_error"]) == (LAST, None)
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
    assert storage.versions("slow") == list(range(LAST + 1))


def test_a_view_during_the_last_reads_of_a_stopping_search(server, storage, tmp_path):
    table = make_table(tmp_path / "slow")
    first = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    first.close()
    until(lambda: server.open == 0, "the first view is gone")
    second = server.ask("/api/schema", table)
    until(lambda: server.open == 1, "the second view has arrived")
    storage.release()
    assert columns(second) == ["id"]
    assert storage.versions("slow") == list(range(LAST + 1))


def test_new_commits_after_a_stopped_search(server, storage, tmp_path, monkeypatch):
    """What the stopped search did not find is not taken for the answer about a newer version."""
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    table = make_table(tmp_path / "slow")
    first = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    first.close()
    until(lambda: server.open == 0, "the first view is gone")
    storage.release()
    until(no_search_runs, "the search has ended")
    write_commits(table, LAST + 1, LAST + 40)
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
    add_commit(table, LAST + 41, metadata_action("id", "new"))
    write_commits(table, LAST + 42, LAST + 90)
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id", "new"]
    assert max(storage.reads.values()) == 1


def test_a_later_view_goes_on_after_the_time_limit(server, storage, tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    monkeypatch.setattr(delta_reader, "MAX_METADATA_SECONDS", 1)
    storage.held_below = LAST + 1
    table = make_table(tmp_path / "slow")
    view = server.ask("/api/info", table)
    until(lambda: storage.held == HISTORY_READS, "the first commits are being read")
    time.sleep(1.1)
    storage.release()
    assert f"stopped after 1 seconds, at version {LAST - HISTORY_READS}," in answer(view)["metadata_error"]

    monkeypatch.setattr(delta_reader, "MAX_METADATA_SECONDS", 60)
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
    assert storage.versions("slow") == list(range(LAST + 1))


def test_history_stops_when_the_client_has_disconnected(server, storage, tmp_path):
    table = make_table(tmp_path / "slow", HELD_BELOW - 1)
    view = server.ask("/api/history", table)
    until(lambda: storage.held, "a commit is being read")
    view.close()
    until(lambda: server.left == 1, "the server has noticed")
    storage.release()
    until(lambda: server.open == 0, "the request has ended")
    assert storage.versions("slow") == [HELD_BELOW - 1]


# --- MCP -----------------------------------------------------------------------------------------


class Assistant:
    """An MCP client of the real command, whose reads of a table on S3 the test holds back."""

    def __init__(self, table: str):
        self.process = subprocess.Popen([sys.executable, "-m", "lakescope", "mcp", table], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._timer = threading.Timer(60, self.process.kill)
        self._timer.start()
        self.send("initialize", 0, protocolVersion="2025-06-18", capabilities={},
                  clientInfo={"name": "test", "version": "1"})
        self.reply(0)
        self.send("notifications/initialized")

    def send(self, method: str, number: int | None = None, **params) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        self.process.stdin.write(json.dumps(message | ({} if number is None else {"id": number})).encode() + b"\n")
        self.process.stdin.flush()

    def reply(self, number: int) -> dict:
        while line := self.process.stdout.readline():
            message = json.loads(line)
            if message.get("id") == number:
                return message["result"]
        raise AssertionError("the server has ended")

    def end(self) -> None:
        self._timer.cancel()
        self.process.kill()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout):
            try:
                pipe.close()
            except BrokenPipeError:
                pass  # what was not sent yet does not matter any more


@pytest.fixture
def assistant(s3, tmp_path, monkeypatch):
    """The storage, and an assistant that waits for a search in a log of 600 commits."""
    storage = Storage(held_below=560)
    original = WSGIRequestHandler.run_wsgi

    def run_wsgi(self):
        folder, _, name = self.path.partition("/_delta_log/")
        if self.command == "GET" and name.partition("?")[0].endswith(".json") and folder.endswith("slow-mcp"):
            storage.read(folder, int(name[:20]))
        original(self)

    key = f"{tmp_path.name}/slow-mcp"
    upload(s3, make_table(tmp_path / "slow", 599), BUCKET, key)
    monkeypatch.setattr(WSGIRequestHandler, "run_wsgi", run_wsgi)
    assistant = Assistant(f"s3://{BUCKET}/{key}")
    assistant.send("tools/call", 1, name="table_schema", arguments={})
    until(lambda: storage.held, "the search has begun")
    yield storage, assistant
    assistant.end()
    storage.release()


def test_the_mcp_server_stops_a_search_when_the_call_is_cancelled(assistant):
    storage, assistant = assistant
    assistant.send("notifications/cancelled", requestId=1)
    assistant.send("ping", 2)
    assistant.reply(2)
    for _ in range(20):  # the storage goes on answering, but slowly
        storage.release(storage.held)
        time.sleep(0.1)
    assert len(storage.versions("slow-mcp")) < 300
    storage.release()
    assistant.send("tools/call", 3, name="table_schema", arguments={})
    assert [c["name"] for c in assistant.reply(3)["structuredContent"]["columns"]] == ["id"]
    assert sorted(set(storage.versions("slow-mcp"))) == list(range(600))


def test_the_mcp_server_ends_during_a_search(assistant):
    storage, assistant = assistant
    assistant.process.stdin.close()
    while assistant.process.poll() is None:  # the storage goes on answering, but slowly
        storage.release(storage.held)
        time.sleep(0.1)
    assert assistant.process.returncode == 0
    assert len(storage.versions("slow-mcp")) < 300
