"""The lakescope command, up to the point where it starts the server."""
import socket
import sys
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn

from lakescope import __version__, cli, main, mcp_server
from lakescope.sample_data.tables import build_customers


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """Run the command without serving, and return the served address, table and socket address."""
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").touch()
    monkeypatch.setattr(main, "UI_DIR", ui)
    monkeypatch.setattr(main, "LOCAL_ROOT", None)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)

    def run(*args):
        served = {}

        def serve(self, sockets):
            [sock] = sockets
            served["address"] = sock.getsockname()
            served["root"] = main.LOCAL_ROOT
            sock.close()

        monkeypatch.setattr(uvicorn.Server, "run", serve)
        monkeypatch.setattr(sys, "argv", ["lakescope", *args])
        cli.main()
        url = next(word for word in capsys.readouterr().out.split() if word.startswith("http://"))
        served["table"] = parse_qs(urlsplit(url).query)["path"][0]
        served["port"] = urlsplit(url).port
        return served

    run.opened = opened
    return run


@pytest.fixture
def table(tmp_path):
    folder = tmp_path / "my data" / "my table"
    build_customers(folder)
    return folder.resolve()


def test_opens_a_local_table(run, table, monkeypatch):
    monkeypatch.chdir(table.parent)
    for path in (str(table), "my table", "./my table", "../my data/my table/"):
        served = run(path, "--no-browser")
        assert served["table"] == table.as_posix()
        assert served["root"] == table
    assert run.opened == []


def test_listens_on_loopback_only(run, table):
    assert run(str(table), "--no-browser")["address"][0] == "127.0.0.1"


def test_an_s3_table_does_not_open_local_files(run):
    served = run("s3://bucket/my_table/", "--no-browser")
    assert served["table"] == "s3://bucket/my_table"
    assert served["root"] is None


def test_demo_opens_a_sample_table_and_cleans_up(run):
    served = run("demo", "--no-browser")
    assert served["table"] == (served["root"] / "team/orders.delta").as_posix()
    assert not served["root"].exists()


def test_a_folder_called_demo_can_be_opened(run, tmp_path, monkeypatch):
    build_customers(tmp_path / "demo")
    monkeypatch.chdir(tmp_path)
    assert run("./demo", "--no-browser")["root"] == (tmp_path / "demo").resolve()


def test_mcp_is_a_reserved_word(run, tmp_path, monkeypatch):
    build_customers(tmp_path / "mcp")
    monkeypatch.chdir(tmp_path)
    assert run("./mcp", "--no-browser")["root"] == (tmp_path / "mcp").resolve()
    with pytest.raises(SystemExit, match="lakescope mcp TABLE"):
        run("--no-browser", "mcp")
    served = []
    monkeypatch.setattr(mcp_server, "serve", lambda table, is_local: served.append((table, is_local)))
    for args in (["./mcp"], ["mcp"], ["s3://bucket/my_table/"]):
        monkeypatch.setattr(sys, "argv", ["lakescope", "mcp", *args])
        cli.main()
    folder = (tmp_path / "mcp").resolve().as_posix()
    assert served == [(folder, True), (folder, True), ("s3://bucket/my_table", False)]


def test_mcp_needs_a_table(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["lakescope", "mcp"])
    with pytest.raises(SystemExit):
        cli.main()
    output = capsys.readouterr()
    assert output.out == "" and "required: table" in output.err


@pytest.mark.parametrize("path, message", [
    ("missing", "does not exist"),
    ("my data", "is not a Delta table"),
    ("file.txt", "is a file"),
    ("gs://bucket/table", "Only local folders and s3:// paths"),
    ("s3://", "valid S3 bucket name"),
])
def test_wrong_paths_get_a_clear_message(run, table, tmp_path, monkeypatch, path, message):
    (tmp_path / "file.txt").touch()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match=message):
        run(path)


def test_a_port_in_use(run, table, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        port = busy.getsockname()[1]
        with pytest.raises(SystemExit, match="Choose another with --port"):
            run(str(table), "--port", str(port))
        monkeypatch.setattr(cli, "DEFAULT_PORT", port)
        assert run(str(table), "--no-browser")["port"] != port


def test_a_port_out_of_range(run, table):
    with pytest.raises(SystemExit, match="Cannot use port 99999"):
        run(str(table), "--port", "99999")


def test_a_build_without_the_ui_says_so(run, table, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "UI_DIR", tmp_path)
    with pytest.raises(SystemExit, match="built without its UI"):
        run(str(table))


def test_versions_match():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__
