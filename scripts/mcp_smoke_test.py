"""Checks "lakescope mcp" of an installed lakescope command with a real MCP client. Needs the mcp package:

    uv run --no-project --with "mcp>=2.4,<3" scripts/mcp_smoke_test.py lakescope

Every argument is part of the command, so "uvx --from <wheel> lakescope" works as well.
"""
import json
import subprocess
import sys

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
    ]
    result = subprocess.run([*command, "mcp", "demo"], capture_output=True, timeout=120,
                            input="".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages).encode())
    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert replies and all(reply["jsonrpc"] == "2.0" for reply in replies), result.stdout


command = sys.argv[1:] or ["lakescope"]
anyio.run(check_tools, command)
check_standard_output(command)
print("OK")
