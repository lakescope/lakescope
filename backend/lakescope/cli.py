"""The lakescope command: serves the UI and the API, or an MCP server, for one table from a single local process."""
import argparse
import logging
import os
import signal
import socket
import sys
import tempfile
import threading
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

from lakescope import __version__, logs
from lakescope.local_paths import is_table
from lakescope.s3_paths import InvalidPath, validate_table_uri

# LakeScope has no authentication, so it never listens on another address
HOST = "127.0.0.1"
# A fixed port keeps links and the list of recent tables working between runs
DEFAULT_PORT = 8400


class UsageError(Exception):
    """The command cannot run as given. The message is shown without a traceback."""


_TABLE_HELP = ('a folder on this computer, an s3:// path, or "demo" for sample tables '
               "(use ./demo or ./mcp for a folder with that name)")
_CREDENTIALS_HELP = ("AWS credentials for s3:// paths come from the usual places: "
                     "environment variables, AWS_PROFILE, ~/.aws or SSO.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lakescope",
        description="Open a Delta table in the browser.",
        epilog=f"To let an AI assistant read a table's metadata: lakescope mcp TABLE. {_CREDENTIALS_HELP}",
    )
    parser.add_argument("table", help=_TABLE_HELP)
    parser.add_argument("--port", type=int, help=f"port to use (default: {DEFAULT_PORT}, or a free one if it is taken)")
    parser.add_argument("--no-browser", action="store_true", help="only print the address")
    parser.add_argument("--version", action="version", version=f"lakescope {__version__}")
    return parser


def _mcp_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lakescope mcp",
        description="Let an AI assistant read the metadata of one Delta table. The assistant starts this command "
                    "itself and talks to it over standard input and output (Model Context Protocol). Table names, "
                    "columns, user names and delete conditions go to the assistant's AI provider.",
        epilog=_CREDENTIALS_HELP,
    )
    parser.add_argument("table", help=_TABLE_HELP)
    return parser


def _local_table(path: str) -> Path:
    """Return the real path of the table, or raise UsageError."""
    folder = Path(path).resolve()
    if not folder.exists():
        raise UsageError(f"{folder} does not exist")
    if not folder.is_dir():
        raise UsageError(f"{folder} is a file. Give the folder of a Delta table, which contains _delta_log")
    try:
        found = is_table(folder)
    except PermissionError:
        raise UsageError(f"{folder / '_delta_log'} cannot be read: permission denied") from None
    if not found:
        raise UsageError(f"{folder} is not a Delta table: it has no _delta_log folder with commits")
    return folder


def _listen(port: Optional[int]) -> socket.socket:
    """Return a listening socket on the given port, or without one on the default or any free port."""
    for candidate in (DEFAULT_PORT, 0) if port is None else (port,):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "posix":
            # Allows an immediate restart. On Windows it would allow sharing a port that is in use
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((HOST, candidate))
            sock.listen()
            return sock
        except (OSError, OverflowError) as e:
            sock.close()
            error = e
    raise UsageError(
        f"Cannot use port {port}: {getattr(error, 'strerror', None) or error}. "
        "Choose another with --port, or leave --port out to use a free one"
    )


def _serve(table: str, local_root: Optional[Path], port: Optional[int], open_browser: bool) -> None:
    """Serve the UI and the API until the process is stopped."""
    # Imported here, because it is slow and not needed for --help or a wrong path
    import uvicorn

    from lakescope import main as server

    if not (server.UI_DIR / "index.html").is_file():
        raise UsageError("This copy of LakeScope was built without its UI. Run scripts/build-package.sh first")
    server.LOCAL_ROOT = local_root

    sock = _listen(port)
    url = f"http://{HOST}:{sock.getsockname()[1]}/?{urlencode({'path': table})}"
    # The socket already accepts connections, so a browser that is faster than the server just waits
    print(f"LakeScope is running at {url}\nPress Ctrl+C to stop.", flush=True)
    if open_browser:
        # In a thread, because a text-mode browser would block
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    uvicorn.Server(uvicorn.Config(server.app, log_config=None)).run(sockets=[sock])


@contextmanager
def _find_table(name: str) -> Iterator[tuple[str, Optional[Path]]]:
    """The path of the table to open, and the local folder that may be read, or None for S3."""
    if name == "demo":
        from lakescope.sample_data.tables import ORDERS_KEY, build_all

        with tempfile.TemporaryDirectory(prefix="lakescope-demo-", ignore_cleanup_errors=True) as folder:
            root = Path(folder).resolve()
            build_all(root)
            yield (root / ORDERS_KEY).as_posix(), root
    elif name.startswith("s3://"):
        yield validate_table_uri(name, None), None
    elif "://" in name:
        raise UsageError("Only local folders and s3:// paths are supported")
    else:
        table = _local_table(name)
        yield table.as_posix(), table


def _run(args: argparse.Namespace) -> None:
    if args.table == "mcp":  # after an option, such as "lakescope --no-browser mcp"
        raise UsageError('To start the MCP server, use "lakescope mcp TABLE". For a folder called mcp, use ./mcp')
    with _find_table(args.table) as (table, local_root):
        _serve(table, local_root, port=args.port, open_browser=not args.no_browser)


def _run_mcp(args: argparse.Namespace) -> None:
    found = _find_table(args.table)
    with found as (table, local_root):
        # Imported here for the same reason as in _serve
        from lakescope import mcp_server

        def stop(number: int, _: object) -> None:
            """Remove the demo tables and end the process at once.

            An exception would be raised inside whichever task is running, which the event loop can take for a
            failure of that task. A normal exit would wait for the thread that reads standard input, which only
            ends when the assistant closes it.
            """
            for stop_signal in _stop_signals(is_mcp=True):
                signal.signal(stop_signal, signal.SIG_IGN)  # a second signal must not interrupt this
            try:
                found.__exit__(None, None, None)
            finally:
                os._exit(128 + number)

        for stop_signal in _stop_signals(is_mcp=True):
            signal.signal(stop_signal, stop)
        mcp_server.serve(table, is_local=local_root is not None)


def _stop_signals(is_mcp: bool) -> list[signal.Signals]:
    """The signals to exit on, where the system has them. uvicorn handles SIGINT itself."""
    names = ("SIGTERM", "SIGHUP", *(["SIGINT"] if is_mcp else []))
    return [getattr(signal, name) for name in names if hasattr(signal, name)]


def main() -> None:
    is_mcp = sys.argv[1:2] == ["mcp"]
    args = _mcp_parser().parse_args(sys.argv[2:]) if is_mcp else _parser().parse_args()
    # Before the server module sets its own, more detailed level. Logs go to standard error: with mcp,
    # standard output carries the protocol
    logs.configure(logging.WARNING)
    # Exit normally when stopped or when the terminal closes, so that the demo tables are removed
    for stop_signal in _stop_signals(is_mcp):
        signal.signal(stop_signal, lambda number, _: sys.exit(128 + number))
    try:
        (_run_mcp if is_mcp else _run)(args)
    except (UsageError, InvalidPath) as e:
        sys.exit(f"lakescope: {e}")
    except KeyboardInterrupt:
        pass  # uvicorn has already shut down cleanly
