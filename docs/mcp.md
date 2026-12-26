# Use LakeScope from an AI assistant

`lakescope mcp` lets an assistant such as Claude or Cursor read a Delta table's metadata, so that it can answer questions about the table. It uses the [Model Context Protocol](https://modelcontextprotocol.io) (MCP).

[Back to the README](../README.md)

## What leaves your computer

LakeScope itself sends nothing to an AI provider. The assistant does: **everything a tool returns goes to the provider of the assistant you use.** Check that this is allowed for your table before you connect it.

| Sent when the assistant asks for it | Never returned |
|---|---|
| Table path, name, comment and properties, such as **the condition of a CHECK constraint, which can contain real values** (`id > 1000`) | Rows |
| Column names, types, comments and generated-column expressions | Smallest and largest values of columns, and other file statistics |
| Commits: time, operation, numbers of files and rows, and the user name, commit note or engine | Names of data files |
| Parameters of commits, such as **the condition of a delete or merge, which can contain real values** (`customer_id = 42`) | Partition values, other than those in texts such as commit parameters |
| Number, size and size ranges of files; health findings and suggested commands | AWS credentials |

The path of a local table can contain your user name.

## Set up

Install LakeScope as described in the [quick start](../README.md#quick-start). The MCP server is part of it. Then tell your assistant which command to start. You do not start it yourself.

One server reads one table, which is part of the command. Add one server per table, each with its own name. Use full paths for local tables, because the assistant may start the command in another folder. To try it without a table, use `demo` instead of a path.

### Claude Code

```bash
claude mcp add orders -- lakescope mcp s3://bucket/orders
claude mcp add orders -e AWS_PROFILE=my-profile -- lakescope mcp s3://bucket/orders    # with an AWS profile
```

`/mcp` in Claude Code shows whether it is connected.

### Claude Desktop

[![Setting up LakeScope in Claude Desktop: finding the path of the command, adding the server to the config file, seeing it run, and asking when a table was last compacted](mcp-claude-desktop.gif)](mcp-claude-desktop.mp4)

*45-second setup with the sample table. Click it for the [full-quality video](mcp-claude-desktop.mp4).*

1. Find the full path of the command with `which lakescope` (on Windows, `where lakescope`). Apps that are not started from a terminal often do not find it without.
2. Open **Settings → Desktop app**, click **Manage** next to **Extensions**, and then **Edit config** under **Local MCP servers**. In older versions, **Edit Config** is under **Settings → Developer**.
3. Add the server to `claude_desktop_config.json`. The file can also hold settings of the app and other servers. Keep them, and add only `orders` if there already is an `mcpServers`:

   ```json
   {
     "mcpServers": {
       "orders": {
         "command": "/full/path/to/lakescope",
         "args": ["mcp", "s3://bucket/orders"],
         "env": { "AWS_PROFILE": "my-profile" }
       }
     }
   }
   ```

   Leave out `env` for a local table and for `demo`.
4. Quit Claude Desktop, not only its window, and open it again. **Local MCP servers** now shows the server as **Running**.
5. Ask a question in a new chat. Claude asks before it uses a tool, unless you have chosen to always allow it.

### Cursor

Put the same JSON in `~/.cursor/mcp.json`, or in `.cursor/mcp.json` inside a project.

### Example questions

- Why did this table get slow, and what would you do about it?
- What deleted rows last week, and with which condition?
- When was the table last compacted, and has it grown since?

## Tools

All tools only read. None accepts a path: the only table they can read is the one in the command.

| Tool | Returns | Arguments |
|---|---|---|
| `table_info` | Version, number of files, size, rows, partition columns, properties and the newest commit | |
| `table_history` | Commits, newest first | `operation`, such as `DELETE`; `since` and `until`, ISO 8601 dates or times, UTC unless they say otherwise; `limit`, 1–100, default 25 |
| `table_schema` | Columns with types and comments, and the partition columns | `offset`, to read on after 200 columns |
| `table_file_sizes` | Number of files, total and average size, and files per size range | |
| `table_health` | [Findings](health.md#health-findings) with an explanation and suggested command, the checks that could not be done, and the last checkpoint, VACUUM and OPTIMIZE | |

The answers come from the same code as the [HTTP API](api.md), with these differences:

- **Unknown values** are `null`, and `notes` say what is missing and why. `null` never means 0.
- **Unknown metadata**: if the checkpoint cannot be read and the log does not hold the table's [current metadata](api.md#unknown-metadata), `table_info`, `table_schema` and `table_health` return `null` for what depends on it, and the reason in `notes`.
- **Limits**: an answer has at most 100 commits or 200 columns, and fewer if they are very long. Only the newest 1,000 commits can be searched. Long texts are cut after 1,000 characters, and no tool returns the rest. When something was left out, the answer says so.
- **`complete`**: `table_history` returns `false` if commits that may match were left out or not searched. A cut commit parameter does not change it. For a table with more than 1,000 commits, or whose old commits were cleaned up, it is always `false`, even if the period is recent, because the times of commits come from the clocks of their writers and need not be in order. `table_schema` returns `false` if columns or parts of long texts were left out.
- **Findings** do not name columns or partitions in their explanation. The UI does.
- `user_note_or_engine` is the `user` of the HTTP API: the log's user name or, if there is none, the commit note or the engine.

## Suggested commands

LakeScope never runs a command. Suggested commands are text for you to review, and each says so. **VACUUM permanently deletes files**: versions that need them can no longer be read with time travel. If your assistant can also run SQL, for example through another MCP server, let it ask you before it runs anything.

## Text written by others

Comments, commit notes, table properties and similar text come from whoever writes to the table, and could contain instructions meant for your assistant. LakeScope returns such text only as the value of a field named after it, and tells the assistant to treat it as data. This lowers the risk but cannot rule out that an assistant follows it. Be careful with tables that people you do not trust can write to.

## Troubleshooting

- **The assistant cannot start the server**: run the same command in a terminal. If it prints an error, fix that first. If it prints nothing and waits, it has started; stop it with Ctrl+C. This does not check a path on S3 or the AWS credentials. They are first used when the assistant calls a tool, and its answer says what is wrong.
- **No AWS credentials found**: assistants pass on only some environment variables. Set `AWS_PROFILE` in the assistant's settings, as above.
- **Expired credentials**: sign in again, for example with `aws sso login`. If you set credentials as environment variables, change them there and restart the server.
- **Details of an error** are in the assistant's log of the server, because LakeScope writes its log to standard error. Answers of S3 and AWS credentials are left out of it.

The [environment variables](configuration.md#environment-variables) `ALLOWED_BUCKETS`, `MAX_CACHED_TABLES` and those for AWS work here too. Calls that follow each other [share one loaded copy](configuration.md#loaded-tables) of the table.
