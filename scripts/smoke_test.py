"""Checks an installed lakescope command from the outside: python scripts/smoke_test.py lakescope

Every argument is part of the command, so "uvx --from <wheel> lakescope" works as well.
"""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit


def get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=30) as res:
            return res.status, res.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def other_address() -> str | None:
    """This computer's address on its network, if it has one. Connecting a UDP socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
        except OSError:
            return None


def check_demo(command: list[str], env: dict[str, str]) -> None:
    process = subprocess.Popen([*command, "demo", "--no-browser"], stdout=subprocess.PIPE, text=True, env=env)
    timer = threading.Timer(120, process.kill)  # ends the wait for output if nothing comes
    timer.start()
    try:
        line = next((line for line in process.stdout if "http://" in line), None)
        assert line, "the command ended without printing an address"
        url = urlsplit(re.search(r"http://\S+", line)[0])
        origin = f"{url.scheme}://{url.netloc}"
        table = parse_qs(url.query)["path"][0]

        status, page = get(url.geturl())
        assert status == 200 and '<div id="root">' in page, page
        script = re.search(r'src="(/assets/[^"]+\.js)"', page)[1]
        assert get(origin + script)[0] == 200

        def api(endpoint: str, path: str) -> tuple[int, str]:
            return get(f"{origin}/api/{endpoint}?{urlencode({'path': path})}")

        for endpoint in ("info", "history", "schema", "files", "health"):
            status, body = api(endpoint, table)
            assert status == 200, f"{endpoint}: {status} {body}"
        assert json.loads(api("info", table)[1])["num_files"] == 4
        assert api("info", str(Path.home()))[0] == 403

        address = other_address()
        if address and not address.startswith("127."):
            with socket.socket() as sock:
                sock.settimeout(3)
                assert sock.connect_ex((address, url.port)) != 0, f"reachable on {address}"
    finally:
        timer.cancel()
        process.terminate()
        process.wait(timeout=30)


def check_not_a_table(command: list[str], env: dict[str, str]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        result = subprocess.run([*command, folder], capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode != 0
    assert "is not a Delta table" in result.stderr and "Traceback" not in result.stderr, result.stderr


command = sys.argv[1:] or ["lakescope"]
# As on a computer without AWS settings
env = {name: value for name, value in os.environ.items() if not name.startswith("AWS_")}
check_demo(command, env)
check_not_a_table(command, env)
print("OK")
