# LakeScope

**Find out why your Delta table is slow, or where its rows went. No Spark needed.**

[![Tests](https://github.com/lakescope/lakescope/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/lakescope/lakescope/actions/workflows/tests.yml?query=branch%3Amain)

LakeScope reads a Delta Lake table's transaction log, on S3 or on your own disk, and shows its history, file sizes, schema and health on one page in your browser.

[![LakeScope demo: browsing S3, finding small files with a suggested fix, and tracing missing rows to a delete in the commit history](docs/demo.gif)](docs/demo.mp4)

*45-second tour with fictional sample data. Click it for the [full-quality video](docs/demo.mp4).*

## Quick start

Install LakeScope with [uv](https://docs.astral.sh/uv/getting-started/installation/), which also gets a suitable Python for it:

```bash
uv tool install lakescope

lakescope demo                    # sample tables, no AWS account
lakescope ./my_table              # a table on disk
lakescope s3://bucket/my_table    # a table on S3
```

Each command starts LakeScope on your computer and opens the table in your browser. You do not need Docker, Node.js or a clone of this repository. To try it without installing anything, run `uvx lakescope demo`.

- **Local tables**: give the folder that contains `_delta_log`. LakeScope reads only inside that folder; paths and symlinks that lead out of it are refused.
- **S3 tables**: credentials come from the usual places, such as environment variables, `AWS_PROFILE` or `~/.aws`. They need **s3:GetObject** and **s3:ListBucket** on the bucket.
- **Network**: LakeScope listens on `127.0.0.1` only, so other computers cannot reach it. It has no authentication: read [Network access](docs/docker.md#network-access) before exposing it.
- **Read-only**: LakeScope never writes to your tables. It suggests commands, and you run them.
- **AI assistants**: `lakescope mcp ./my_table` lets an assistant such as Claude or Cursor read the table's metadata. Read [what leaves your computer](docs/mcp.md#what-leaves-your-computer) first.
- **Folders called `demo` or `mcp`**: open them with `./demo` and `./mcp`.
- **Port**: 8400, or a free one if that is taken. Choose one with `--port`. Use `--no-browser` to only print the address.

### Install with pip

You need Python 3.12 or newer. Use a virtual environment, because many systems do not let pip install packages outside one:

```bash
python3 -m venv lakescope-env
source lakescope-env/bin/activate    # on Windows: lakescope-env\Scripts\activate
pip install lakescope
lakescope demo
```

If pip says `No matching distribution found for lakescope`, your Python is too old; check it with `python3 --version`. On a Mac, `python3` can be Apple's 3.9 even if you have installed a newer one. Then name the newer one in the first command, for example `python3.14 -m venv lakescope-env`, or use uv.

### Run with Docker

To run LakeScope in containers, or on a server that several people use, see [Docker](docs/docker.md).

## Why LakeScope

A Delta table's transaction log records everything that happened to it, but as raw JSON and Parquet files. LakeScope turns it into one page that answers questions such as:

| Question | Where to look |
|---|---|
| Why are queries on this table getting slower? | The health panel [explains problems](docs/health.md#health-findings) such as small files, and suggests a fix |
| Rows are missing. What happened? | Filter the timeline to deletes to see when each ran and the user, note or engine recorded in the log. Select one to see its predicate |
| Is maintenance actually running? | The health panel shows the last OPTIMIZE and checkpoint, and the last VACUUM [if the writer logged it](docs/health.md#vacuum-in-the-health-panel) |
| Is the data fresh? | The freshness card shows the time since the last data change |
| What does the table look like now? | The schema panel lists columns with their types, comments and generated-column expressions, and marks partition and NOT NULL columns |

The URL keeps the table and commit you are looking at, so you can bookmark what you found. If LakeScope runs on a [shared server](docs/docker.md#network-access), send the URL to a colleague to show them the same thing.

## Features

- Commit history timeline with operation filtering
- Schema viewer, file-size distribution, and commit frequency heatmap
- Tables on S3 or on your own disk
- Table health panel: explains problems and suggests the fix, and shows the last optimize, checkpoint and logged vacuum
- S3 bucket browser that finds Delta tables, whatever their folder is called
- Links to a specific table and commit
- [MCP server](docs/mcp.md) that lets an AI assistant answer questions about a table
- Keyboard shortcuts (`j/k` to scrub commits, `⌘K` to focus path, `?` for cheatsheet)
- Graceful degradation for very large tables whose checkpoint parquet exceeds S3 read limits

## Documentation

| Page | What it covers |
|---|---|
| [Table health](docs/health.md) | The rules behind each finding, checkpoints, why a VACUUM may not show, and [very large tables](docs/health.md#large-tables) |
| [AI assistants](docs/mcp.md) | Setting up `lakescope mcp` in Claude and Cursor, its tools, and what data leaves your computer |
| [Docker](docs/docker.md) | Docker Compose, network access, [Run Docker without AWS](docs/docker.md#run-docker-without-aws), end-to-end tests and Troubleshooting |
| [Configuration](docs/configuration.md) | Environment variables and access limits |
| [HTTP API](docs/api.md) | Endpoints and response fields |
| [Development](docs/development.md) | Running from source, extending, pull request checks and [releasing](docs/development.md#releasing) |

Built with Python, FastAPI, [delta-rs](https://github.com/delta-io/delta-rs), boto3, React and Chart.js.

## Contributing

1. Fork and create a feature branch
2. Run backend + frontend locally (see [Development](docs/development.md)), and the backend and end-to-end tests
3. Open a pull request — describe what and why

GitHub tests every pull request, and Claude reviews it. See [Pull request checks](docs/development.md#pull-request-checks).

## License

[Apache 2.0](LICENSE)
