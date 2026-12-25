"""Checks "lakescope mcp" of an installed lakescope command with a real MCP client. Needs the mcp package:

    uv run --no-project --with "mcp>=2.4,<3" scripts/mcp_smoke_test.py lakescope

Every argument is part of the command, so "uvx --from <wheel> lakescope" works as well.
"""
import json
import subprocess
import sys
import threading

import anyio
from mcp import Client, StdioServerParameters

TOOLS = ["table_info", "table_history", "table_schema", "table_file_sizes", "table_health"]


async def check_tools(command: list[str]) -> None:
    # The client passes on only a few variables, and none for AWS
    server = StdioServerParameters(command=command[0], args=[*command[1:], "mcp", "demo"])
    with anyio.fail_after(120):
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            assert [tool.name for tool in tools] == TOOLS, tools
            answers = {}
            for name in TOOLS:
                result = await client.call_tool(name, {})
                assert not result.is_error, f"{name}: {result.content}"
                answers[name] = result.structured_content
                assert json.loads(result.content[0].text) == answers[name]
            assert answers["table_info"]["num_files"] == 4, answers
            assert len(answers["table_history"]["commits"]) == 14, answers
            assert [c["name"] for c in answers["table_schema"]["columns"]] == ["id", "day"], answers
            assert sum(answers["table_file_sizes"]["files_by_size"].values()) == 4, answers
            assert answers["table_health"]["last_vacuum"]["version"] == 12, answers
            refused = await client.call_tool("table_info", {"path": "s3://another/table"})
            assert refused.is_error, refused


def check_standard_output(command: list[str]) -> None:
    """Everything the server writes must be a protocol message, which a client may not check."""
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke-test", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        *({"id": i, "method": "tools/call", "params": {"name": name, "arguments": {}}}
          for i, name in enumerate(TOOLS, start=3)),
    ]
    ids = [m["id"] for m in messages if "id" in m]
    process = subprocess.Popen([*command, "mcp", "demo"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    timer = threading.Timer(120, process.kill)
    timer.start()
    try:
        process.stdin.write("".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages).encode())
        process.stdin.flush()
        # Standard input stays open until every answer is there: closing it stops the server
        lines = [process.stdout.readline() for _ in ids]
        process.stdin.close()
        lines += process.stdout.readlines()
        assert process.wait() == 0, process.returncode
    finally:
        timer.cancel()
        process.kill()
    replies = [json.loads(line) for line in lines]
    # The tools run at the same time, so their answers come in any order
    assert sorted((reply["jsonrpc"], reply["id"]) for reply in replies) == [("2.0", i) for i in ids], lines


command = sys.argv[1:] or ["lakescope"]
anyio.run(check_tools, command)
check_standard_output(command)
print("OK")
