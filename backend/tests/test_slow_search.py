"""Searches of a long log for the metadata: shared by requests, stopped with the last one, not in the way of others."""
import asyncio
import gc
import http.client
import json
import logging
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import pytest
import uvicorn
from botocore.exceptions import EndpointConnectionError
from conftest import BUCKET, write_commits
from werkzeug.serving import WSGIRequestHandler

from lakescope import delta_reader, local_paths, main, searches, snapshots
from lakescope.delta_reader import HISTORY_READS, CommitTooLarge, DeltaReader
from lakescope.sample_data.tables import upload
from lakescope.snapshots import SnapshotStore

LAST = 199          # the newest version of the slow tables. Their metadata is in commit 0
HELD_BELOW = 150    # commits before this one are only read when the test says so
FIRST_HELD = HELD_BELOW - (LAST + 1 - 2 * HISTORY_READS)  # commits held back in the second group of a search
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


def add_checksums(folder) -> int:
    """Add a .crc file to each commit, as Spark does. Returns how many files the log has then."""
    log = folder / "_delta_log"
    for commit in list(log.glob("*.json")):
        commit.with_suffix(".crc").write_text("{}")
    return len(list(log.iterdir()))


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

    def finish_group(self, held: int) -> None:
        """Let a search read the commits it has begun, of which so many are held back, and hold back the next ones."""
        until(lambda: self.held == held, "the commits are being read")
        self.release(held)
        until(lambda: self.held == HISTORY_READS, "the search has gone on")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.release()  # also if the test has failed

    def has_begun(self, table: str, groups: int) -> bool:
        """Whether a search has begun to read all commits of its first groups. Those that wait can still be dropped."""
        return len(self.versions(table)) == groups * HISTORY_READS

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
        path = {} if table is None else {"path": table if isinstance(table, str) else table.resolve().as_posix()}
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


def busy_threads() -> int:
    """How many threads work for requests, without those that wait for new work."""
    return sum(any(frame.f_code.co_name == "run" and frame.f_code.co_filename == searches.__file__
                   for frame, _ in traceback.walk_stack(top)) for top in sys._current_frames().values())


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


@pytest.mark.parametrize("kept_tables", [0, 1])
def test_views_that_wait_for_their_turn_do_not_search_again(
        server, storage, tmp_path, monkeypatch, no_collector, kept_tables):
    """Even if the store does not keep the table, because it keeps none or others were used since."""
    monkeypatch.setattr(main, "SNAPSHOTS", SnapshotStore(kept_tables))
    monkeypatch.setattr(main, "MAX_SAME_REQUESTS", 1)
    table = make_table(tmp_path / "slow")
    views = [server.ask("/api/schema", table) for _ in range(3)]
    until(lambda: server.open == len(views) and storage.held, "all views wait")
    write_commits(tmp_path / "healthy", 0, 3)
    server.get("/api/info", tmp_path / "healthy")  # takes the place of the slow table in the store

    storage.release()
    assert [columns(view) for view in views] == [["id"]] * 3
    versions = storage.versions("slow")
    assert [v for v in versions if v < HELD_BELOW] == list(range(HELD_BELOW))
    if kept_tables == 0:
        until(lambda: not main.SNAPSHOTS.logs, "nothing is kept")


@pytest.mark.parametrize("kept_tables", [0, 4])
def test_views_share_the_search_of_a_log_with_very_many_files(server, storage, tmp_path, monkeypatch, kept_tables):
    """The log holds more files than are listed to find the newest version, which begins at the last checkpoint."""
    monkeypatch.setattr(main, "SNAPSHOTS", SnapshotStore(kept_tables))
    monkeypatch.setattr(main, "MAX_SAME_REQUESTS", 1)
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    monkeypatch.setattr(delta_reader, "MAX_LOG_OBJECTS", 300)
    table = make_table(tmp_path / "slow")
    assert add_checksums(table) > 300
    views = [server.ask("/api/schema", table) for _ in range(3)]
    until(lambda: server.open == len(views) and storage.held, "all views wait")

    storage.release()
    assert [columns(view) for view in views] == [["id"]] * 3
    if kept_tables:
        assert columns(server.ask("/api/schema", table)) == ["id"]  # a later view
    assert [v for v in storage.versions("slow") if v < HELD_BELOW] == list(range(HELD_BELOW))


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
        monkeypatch.setattr(delta_reader, "_log_reads", pool)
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
def compared(monkeypatch):
    """Set when a view has listed older commits, to see if any has changed since the search read it."""
    event = threading.Event()
    original = DeltaReader._list_commits

    def list_commits(self, s3, from_version, *args):
        commits = original(self, s3, from_version, *args)
        if from_version < LAST:
            event.set()
        return commits

    monkeypatch.setattr(DeltaReader, "_list_commits", list_commits)
    return event


@pytest.fixture
def reload(server, storage, monkeypatch):
    """Views the table a first time, and again while the first search runs and the loaded table is out of date."""
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)

    def view(table, change=lambda: None):
        first = [server.ask("/api/info", table), server.ask("/api/schema", table)]
        until(lambda: storage.has_begun("slow", 2), "the search has begun")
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


def test_a_reload_reads_only_what_was_committed_since(server, storage, tmp_path, reload, compared):
    table = make_table(tmp_path / "slow")
    first, second = reload(table, lambda: write_commits(table, LAST + 1, LAST + 3))
    until(compared.is_set, "the second view has looked at the log")
    storage.finish_group(FIRST_HELD)
    until(lambda: (str(table.resolve()), LAST + 3) in storage.reads and server.open == 4, "the new commits are read")
    storage.release()
    assert [answer(view[0])["version"] for view in (first, second)] == [LAST, LAST + 3]
    assert columns(first[1]) == columns(second[1]) == ["id"]
    assert storage.versions("slow") == list(range(LAST + 4))


def test_a_reload_shows_newer_metadata_than_the_running_search(storage, tmp_path, reload, compared):
    table = make_table(tmp_path / "slow")
    first, second = reload(table, lambda: add_commit(table, LAST + 1, metadata_action("id", "new")))
    until(compared.is_set, "the second view has looked at the log")
    storage.finish_group(FIRST_HELD)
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


# --- Commits that change ----------------------------------------------------------------------------


@pytest.fixture(params=["s3", "local"])
def rewritten(request, s3, storage, tmp_path, monkeypatch):
    """A slow table, and a way to replace one of its commits by one with new metadata. The newest file stays."""
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    folder = make_table(tmp_path / "slow")
    key = f"{tmp_path.name}/slow"
    if request.param == "s3":
        upload(s3, folder, BUCKET, key)

    def rewrite(version: int) -> None:
        body = "\n".join(json.dumps(a) for a in (
            {"commitInfo": {"timestamp": version, "operation": "REWRITTEN"}}, metadata_action("id", "new")))
        name = f"_delta_log/{version:020d}.json"
        if request.param == "s3":
            s3.put_object(Bucket=BUCKET, Key=f"{key}/{name}", Body=body)
        else:
            (folder / name).write_text(body)

    return f"s3://{BUCKET}/{key}" if request.param == "s3" else folder.resolve().as_posix(), rewrite


def check_new_metadata(server, table, version: int) -> None:
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id", "new"]
    assert server.get("/api/info", table)["metadata_error"] is None
    assert server.get("/api/health", table)["metadata_error"] is None
    if version > LAST - 20:
        assert server.get("/api/history", table, limit=20)[LAST - version]["operation"] == "REWRITTEN"


@pytest.mark.parametrize("version", [LAST - 9, 100])
def test_a_commit_rewritten_after_a_finished_search(server, storage, rewritten, version):
    table, rewrite = rewritten
    storage.release()
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
    assert server.get("/api/history", table, limit=20)[LAST - version if version > 180 else 0]["operation"] == "WRITE"
    rewrite(version)
    check_new_metadata(server, table, version)


def test_a_listing_that_is_cut_short_does_not_show_that_nothing_changed(server, storage, rewritten, monkeypatch):
    monkeypatch.setattr(delta_reader, "MAX_COMPARED_OBJECTS", 50, raising=False)  # up to commit 49
    table, rewrite = rewritten
    storage.release()
    assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
    rewrite(100)
    check_new_metadata(server, table, 100)


def test_a_comparison_that_takes_too_long_counts_as_changed(server, storage, tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    table = make_table(tmp_path / "slow")
    for i in range(1000):  # the first page of a listing holds nothing else
        (table / "_delta_log" / f"{0:020d}.{i}.crc").touch()
    storage.release()
    for limit, reads in ((60, 1), (0, 2)):  # in seconds, and how often each old commit was read in the end
        monkeypatch.setattr(delta_reader, "MAX_COMPARED_SECONDS", limit, raising=False)
        for _ in range(2 if limit else 1):
            assert [field["name"] for field in server.get("/api/schema", table)] == ["id"]
        assert {storage.reads[str(table.resolve()), version] for version in range(HELD_BELOW)} == {reads}


def test_a_client_that_leaves_during_a_comparison_does_not_disturb_others(server, storage, tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "REUSE_SECONDS", 0)
    table = make_table(tmp_path / "slow")
    storage.release()
    assert columns(server.ask("/api/schema", table)) == ["id"]
    gate = Gate(monkeypatch, "_is_unchanged")
    views = [server.ask(f"/api/{endpoint}", table) for endpoint in ("schema", "info")]
    until(lambda: server.open == 2 and gate.running, "the log is compared")
    views[0].close()
    until(lambda: server.left == 1, "the server has noticed")
    gate.open.set()
    assert answer(views[1])["metadata_error"] is None
    assert max(storage.reads.values()) == 1


def test_a_commit_rewritten_after_a_stopped_search(server, storage, rewritten):
    table, rewrite = rewritten
    view = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    view.close()
    until(lambda: server.open == 0, "the view is gone")
    storage.release()
    until(no_search_runs, "the search has ended")
    rewrite(LAST - 9)
    check_new_metadata(server, table, LAST - 9)


def test_a_commit_rewritten_after_a_running_search_has_read_it(server, storage, rewritten):
    table, rewrite = rewritten
    first = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    rewrite(LAST - 9)
    check_new_metadata(server, table, LAST - 9)  # without waiting for the first search
    storage.release()
    assert columns(first) == ["id"]  # as the table was when it was opened


def test_a_commit_rewritten_before_a_running_search_reads_it(server, storage, rewritten):
    """The search is still right then, so it goes on for both views."""
    table, rewrite = rewritten
    first = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    rewrite(100)
    second = server.ask("/api/schema", table)
    until(lambda: server.open == 2, "both views wait")
    storage.release()
    assert columns(first) == columns(second) == ["id", "new"]
    assert max(storage.reads.values()) == 1


def test_a_commit_rewritten_while_it_is_read(server, storage, rewritten, monkeypatch, compared):
    """The old one has arrived, but the search does not know it yet when the second view looks at the log."""
    table, rewrite = rewritten
    storage.release()
    arrived, go_on = threading.Event(), threading.Event()
    read = DeltaReader._read_log_json

    def slow_read(self, s3, version):
        commit = read(self, s3, version)
        if version == 100 and not arrived.is_set():
            arrived.set()
            assert go_on.wait(30)
        return commit

    monkeypatch.setattr(DeltaReader, "_read_log_json", slow_read)
    first = server.ask("/api/schema", table)
    until(arrived.is_set, "the commit is being read")
    rewrite(100)
    second = server.ask("/api/schema", table)
    until(compared.is_set, "the second view has looked at the log")
    go_on.set()
    assert columns(first) == ["id"]
    assert columns(second) == ["id", "new"]


# --- Limits ---------------------------------------------------------------------------------------


class Gate:
    """Counts the calls of a method that run at the same time, and holds them back until it is opened."""

    def __init__(self, monkeypatch, name: str):
        self.running = self.most = 0
        self.open = threading.Event()
        self._lock = threading.Lock()
        original = getattr(DeltaReader, name)

        def held(reader, *args):
            with self._lock:
                self.running += 1
                self.most = max(self.most, self.running)
            try:
                assert self.open.wait(60)
                return original(reader, *args)
            finally:
                with self._lock:
                    self.running -= 1

        monkeypatch.setattr(DeltaReader, name, held)


def healthy_tables(tmp_path, count: int, commits: int) -> list:
    tables = [tmp_path / f"healthy{i}" for i in range(count)]
    for table in tables:
        write_commits(table, 0, commits - 1)
    return tables


def test_histories_share_a_bounded_number_of_reads(server, tmp_path, monkeypatch):
    with ThreadPoolExecutor(8) as pool:
        monkeypatch.setattr(delta_reader, "_log_reads", pool, raising=False)
        gate = Gate(monkeypatch, "_read_commit_info")
        views = [server.ask(endpoint, table) for table in healthy_tables(tmp_path, 3, 40)
                 for endpoint in ("/api/history", "/api/health")]
        until(lambda: server.open == len(views) and gate.running >= 8, "the histories are read")
        time.sleep(0.3)  # more would begin now
        gate.open.set()
        assert all(answer(view) for view in views)
        assert gate.most == 8


@pytest.mark.parametrize("place", ["s3", "local"])
def test_other_spellings_of_a_path_share_one_limit(server, s3, tmp_path, monkeypatch, place):
    [table] = healthy_tables(tmp_path, 1, 3)
    if place == "s3":
        upload(s3, table, BUCKET, f"{tmp_path.name}/table")
        path = f"s3://{BUCKET}/{tmp_path.name}/table"
        spellings = [path, f"{path}/", f" {path}", f"{path[:-5]}t%61ble", f"{path[:-5]}%2Ftable"]
    else:
        path = table.resolve().as_posix()
        (tmp_path / "link").symlink_to(table)
        spellings = [path, f"{path}/", f"{path}/../{table.name}", path.replace("/healthy", "//healthy"),
                     (tmp_path / "link").as_posix()]
        if table.with_name("HEALTHY0").exists():  # such as on macOS
            spellings.append(table.with_name("HEALTHY0").as_posix())
    gate = Gate(monkeypatch, "get_files")
    views = [server.ask("/api/files", spelling) for spelling in spellings for _ in range(2)]
    until(lambda: server.open == len(views) and gate.running >= main.MAX_SAME_REQUESTS, "requests run")
    time.sleep(0.3)  # more would begin now
    gate.open.set()
    for view in views:
        view.getresponse().read()
    assert gate.most == main.MAX_SAME_REQUESTS


def test_the_path_is_not_looked_up_in_the_event_loop(server, tmp_path, monkeypatch):
    """A disk that does not answer does not keep others waiting."""
    [table] = healthy_tables(tmp_path, 1, 3)
    arrived, go_on = threading.Event(), threading.Event()
    original = local_paths.resolve_inside

    def resolve(*args):
        arrived.set()
        assert go_on.wait(30)
        return original(*args)

    monkeypatch.setattr(local_paths, "resolve_inside", resolve)
    view = server.ask("/api/info", table)
    until(arrived.is_set, "the path is looked up")
    try:
        assert server.get("/health") == {"status": "ok"}
    finally:
        go_on.set()
    assert answer(view)["version"] == 2


def test_the_lookup_of_a_path_has_the_same_limit(server, tmp_path, monkeypatch):
    """And its turn is free again when a client has left or the path is refused."""
    monkeypatch.setattr(main, "MAX_SAME_REQUESTS", 1)
    [table] = healthy_tables(tmp_path, 1, 3)
    lock, go_on, running, most = threading.Lock(), threading.Event(), [], []
    original = local_paths.folder_id

    def folder_id(*args):
        with lock:
            running.append(1)
            most.append(len(running))
        try:
            assert go_on.wait(30)
            return original(*args)
        finally:
            with lock:
                running.pop()

    monkeypatch.setattr(local_paths, "folder_id", folder_id)
    views = [server.ask("/api/info", table) for _ in range(4)]
    until(lambda: server.open == 4 and running, "a path is looked up")
    time.sleep(0.3)  # more would begin now
    for view in views[:2]:
        view.close()
    until(lambda: server.left == 2, "the server has noticed")
    go_on.set()
    assert [answer(view)["version"] for view in views[2:]] == [2, 2]
    assert max(most) == 1
    for _ in range(2):
        refused = server.ask("/api/info", str(tmp_path.resolve().parent), timeout=15)
        assert refused.getresponse().status == 403
        refused.close()
    assert server.get("/api/info", table)["version"] == 2


def test_a_bounded_number_of_tables_is_loaded_at_the_same_time(server, tmp_path, monkeypatch):
    """More requests wait without a thread."""
    monkeypatch.setattr(main, "MAX_WHOLE_TABLES", 2, raising=False)
    gate = Gate(monkeypatch, "_load")
    views = [server.ask("/api/info", table) for table in healthy_tables(tmp_path, 5, 3)]
    until(lambda: server.open == len(views) and gate.running >= 2, "tables are loaded")
    time.sleep(0.3)  # more would begin now
    assert busy_threads() == 2
    assert server.get("/health") == {"status": "ok"}
    gate.open.set()
    assert [answer(view)["version"] for view in views] == [2] * 5
    assert gate.most == 2


def test_a_search_does_not_count_as_a_whole_table(server, storage, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "MAX_WHOLE_TABLES", 1, raising=False)
    slow = [server.ask("/api/info", make_table(tmp_path / f"slow{i}")) for i in range(2)]
    until(lambda: len({table for table, version in storage.reads if version < HELD_BELOW}) == 2, "both are searched")
    [healthy] = healthy_tables(tmp_path, 1, 3)
    assert server.get("/api/info", healthy)["version"] == 2
    storage.release()
    assert all(answer(view) for view in slow)


# --- Nothing is kept too long ----------------------------------------------------------------------


@pytest.fixture
def no_collector():
    """Python frees only what nothing refers to. Log records are left out, as they refer to errors."""
    gc.collect()
    gc.disable()
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)
    gc.enable()


@pytest.mark.parametrize("kept_tables", [0, 4])
@pytest.mark.parametrize("end", ["found", "damaged", "too large", "unreachable", "unreachable at once", "limit", "left"])
def test_what_is_known_of_a_log_is_freed(server, storage, tmp_path, monkeypatch, no_collector, kept_tables, end):
    """At once if no tables are kept, and otherwise when the table was not used for a while."""
    monkeypatch.setattr(snapshots, "IDLE_SECONDS", 1)
    store = SnapshotStore(kept_tables, is_temporary=delta_reader.is_s3_unreachable)
    monkeypatch.setattr(main, "SNAPSHOTS", store)
    if end == "limit":
        monkeypatch.setattr(delta_reader, "MAX_METADATA_COMMITS", 100)
    table = make_table(tmp_path / "slow")
    original = DeltaReader._read_log_json
    seen = []

    def read(self, s3, version):
        seen.append(len(store.logs))
        if version == LAST - 5 and end == "too large" or version == 100 and end == "damaged":
            raise CommitTooLarge(version)
        if version == 100 and end == "unreachable" or version > LAST - 5 and end == "unreachable at once":
            raise EndpointConnectionError(endpoint_url="http://127.0.0.1")
        return original(self, s3, version)

    monkeypatch.setattr(DeltaReader, "_read_log_json", read)
    if end != "left":
        storage.release()
    views = [server.ask(f"/api/{endpoint}", table) for endpoint in (*WAITING, "history")]
    if end == "left":
        until(lambda: storage.held, "the search has begun")
        for view in views:
            view.close()
        until(lambda: server.left == len(views), "the server has noticed")
        storage.release()
    else:
        statuses = [view.getresponse().status for view in views]
        assert statuses[0] == (504 if end.startswith("unreachable") else 200)
        assert statuses[1] == {"found": 200, "unreachable": 504, "unreachable at once": 504}.get(end, 500)
    assert max(seen) == 1
    until(lambda: server.open == 0 and len(store.logs) == 0, "nothing is kept")


def test_a_request_that_does_not_need_the_log_keeps_nothing(server, storage, tmp_path, monkeypatch, no_collector):
    monkeypatch.setattr(main, "SNAPSHOTS", SnapshotStore(0))
    table = make_table(tmp_path / "slow")
    view = server.ask("/api/schema", table)
    until(lambda: storage.held, "the search has begun")
    assert server.get("/api/files", table)["error"]
    storage.release()
    assert columns(view) == ["id"]
    until(lambda: server.open == 0 and not main.SNAPSHOTS.logs, "nothing is kept")


# --- Stopping a search ---------------------------------------------------------------------------


def test_a_search_stops_when_the_last_client_has_disconnected(server, storage, tmp_path, monkeypatch):
    """And a later view gets the right answer, without reading again what was read before."""
    table = make_table(tmp_path / "slow")
    # More than may run at the same time, so that some have not started when they are closed
    views = [server.ask(f"/api/{endpoint}", table) for endpoint in WAITING for _ in range(main.MAX_SAME_REQUESTS + 2)]
    until(lambda: server.open == len(views) and storage.has_begun("slow", 2), "the search has begun")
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


def test_reads_that_wait_for_their_turn_are_dropped_with_the_last_client(server, storage, tmp_path, monkeypatch):
    """Those that have begun go on, but the history of another table does not wait for the others."""
    with ThreadPoolExecutor(8) as pool, storage:
        monkeypatch.setattr(delta_reader, "_log_reads", pool)
        tables = [make_table(tmp_path / f"slow{i}", 31) for i in range(3)]  # all of their commits are held back
        views = [server.ask("/api/info", table) for table in tables]
        until(lambda: storage.held == 8 and pool._work_queue.qsize() == 3 * HISTORY_READS - 8, "reads are waiting")
        for view in views:
            view.close()
        until(lambda: server.open == 0, "all clients are gone")
        [healthy] = healthy_tables(tmp_path, 1, 4)
        history = server.ask("/api/history", healthy, timeout=15)
        until(lambda: pool._work_queue.qsize() == 3 * HISTORY_READS - 8 + 4, "the history waits")
        storage.release(8)
        assert len(answer(history)) == 4
        until(no_search_runs, "the searches have ended")
        assert sum(n for (table, _), n in storage.reads.items() if "slow" in table) == 8

        storage.release()
        assert server.get("/api/info", tables[0])["metadata_error"] is None  # as if nothing had been stopped


def test_a_search_counts_until_its_thread_has_ended(server, storage, tmp_path, monkeypatch):
    monkeypatch.setattr(searches, "MAX_SEARCHES", 2, raising=False)

    def running() -> int:
        return sum(thread.name == "search" for thread in threading.enumerate())

    for i in range(6):
        view = server.ask("/api/info", make_table(tmp_path / f"slow{i}", 31))
        until(lambda: len(main.SNAPSHOTS.logs) and storage.held >= min(i + 1, 2) * HISTORY_READS, "it is searched")
        time.sleep(0.2)  # another search would begin now
        view.close()
        until(lambda: server.open == 0, "the client is gone")
    assert running() == 2
    last = server.ask("/api/info", make_table(tmp_path / "small", 7))
    until(lambda: server.open == 1, "it waits for a thread")
    assert server.get("/health") == {"status": "ok"}
    storage.release()
    assert answer(last)["metadata_error"] is None
    until(no_search_runs, "the searches have ended")
    assert {table.rpartition("/")[2] for table, _ in storage.reads} == {"slow0", "slow1", "small"}


def test_a_view_during_the_last_reads_of_a_stopping_search(server, storage, tmp_path):
    table = make_table(tmp_path / "slow")
    first = server.ask("/api/schema", table)
    until(lambda: storage.has_begun("slow", 2), "the search has begun")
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
    until(lambda: storage.has_begun("slow", 2), "the search has begun")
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


def test_the_history_of_a_healthy_table_stops_too(server, tmp_path, monkeypatch):
    """Another view still gets all of it, without reading twice."""
    monkeypatch.setattr(delta_reader, "MAX_HISTORY_COMMITS", 1000)
    monkeypatch.setattr(delta_reader, "MAX_HEALTH_COMMITS", 1000)
    [table] = healthy_tables(tmp_path, 1, 200)
    reads = []
    original = DeltaReader._read_commit_info
    monkeypatch.setattr(DeltaReader, "_read_commit_info",
                        lambda self, s3, version: reads.append(version) or original(self, s3, version))
    gate = Gate(monkeypatch, "_read_commit_info")
    views = [server.ask("/api/history", table), server.ask("/api/health", table)]
    until(lambda: gate.running == HISTORY_READS and server.open == 2, "the first commits are being read")
    for view in views:
        view.close()
    until(lambda: server.left == 2, "the server has noticed")
    gate.open.set()
    until(lambda: server.open == 0, "the requests have ended")
    assert len(reads) == HISTORY_READS
    assert [c["version"] for c in server.get("/api/history", table, limit=200)] == list(range(199, -1, -1))
    assert sorted(reads) == list(range(200))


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
