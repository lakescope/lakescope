# LakeScope

**Find out why your Delta table is slow, or where its rows went. No Spark needed.**

[![Tests](https://github.com/lakescope/lakescope/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/lakescope/lakescope/actions/workflows/tests.yml?query=branch%3Amain)

LakeScope reads a Delta Lake table's transaction log, on S3 or on your own disk, and shows its history, file sizes, schema and health on one page in your browser.

[![LakeScope demo: browsing S3, checking file sizes and table health, and finding a delete in the commit history](docs/demo.gif)](docs/demo.mp4)

*40-second tour with fictional sample data. Click it for the [full-quality video](docs/demo.mp4).*

## Quick start

You need Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Node.js 20 or newer. Build LakeScope once:

```bash
git clone https://github.com/lakescope/lakescope
cd lakescope
scripts/build-package.sh
```

Then start it from the same folder. It opens the table in your browser:

```bash
uvx --from backend/dist/lakescope-*.whl lakescope demo                    # sample tables, no AWS account
uvx --from backend/dist/lakescope-*.whl lakescope ./my_table              # a table on disk
uvx --from backend/dist/lakescope-*.whl lakescope s3://bucket/my_table    # a table on S3
```

- **Local tables**: give the folder that contains `_delta_log`. LakeScope reads only inside that folder; paths and symlinks that lead out of it are refused.
- **S3 tables**: credentials come from the usual places, such as environment variables, `AWS_PROFILE` or `~/.aws`. They need **s3:GetObject** and **s3:ListBucket** on the bucket.
- **Network**: LakeScope listens on `127.0.0.1` only, so other computers cannot reach it. It has no authentication: read [Network access](docs/docker.md#network-access) before exposing it.
- **Read-only**: LakeScope never writes to your tables. It suggests commands, and you run them.
- **Port**: 8400, or a free one if that is taken. Choose one with `--port`. Use `--no-browser` to only print the address.

To run it in containers instead, with only Docker installed, see [Docker](docs/docker.md).

## Why LakeScope

A Delta table's transaction log records everything that happened to it, but as raw JSON and Parquet files. LakeScope turns it into one page that answers questions such as:

| Question | Where to look |
|---|---|
| Why are queries on this table getting slower? | The health panel [explains problems](docs/health.md#health-findings) such as small files, and suggests a fix |
| Rows are missing. What happened? | Filter the timeline to deletes to see when it ran, which job or user ran it, and its predicate |
| Is maintenance actually running? | The health panel shows the last OPTIMIZE and checkpoint, and the last VACUUM [if the writer logged it](docs/health.md#vacuum-in-the-health-panel) |
| Is the data fresh? | The freshness card shows the time since the last data change |
| What does the table look like now? | The schema panel lists columns with their types, comments and generated-column expressions, and marks partition and NOT NULL columns |

To show a colleague what you found, send them the URL: it opens the same table and commit.

## Features

- Commit history timeline with operation filtering
- Schema viewer, file-size distribution, and commit frequency heatmap
- Tables on S3 or on your own disk
- Table health panel: explains problems and suggests the fix, and shows the last optimize, checkpoint and logged vacuum
- S3 bucket browser that finds Delta tables, whatever their folder is called
- URL-as-state — share a link to a specific table + commit
- Keyboard shortcuts (`j/k` to scrub commits, `⌘K` to focus path, `?` for cheatsheet)
- Graceful degradation for very large tables whose checkpoint parquet exceeds S3 read limits

## Other tools

LakeScope is for investigating one Delta table at a time in a browser. These open source tools may suit you better:

- [TableSleuth](https://github.com/jamesbconner/TableSleuth) if you prefer a terminal UI, or also use Apache Iceberg or want to inspect Parquet files.
- [lakechk](https://github.com/techsql-labs/lakechk) if you want health checks from the command line or Python, or also use Apache Iceberg or DuckLake.

## Documentation

| Page | What it covers |
|---|---|
| [Table health](docs/health.md) | The rules behind each finding, checkpoints, why a VACUUM may not show, and [very large tables](docs/health.md#large-tables) |
| [Docker](docs/docker.md) | Docker Compose, network access, [Run Docker without AWS](docs/docker.md#run-docker-without-aws), end-to-end tests and Troubleshooting |
| [Configuration](docs/configuration.md) | Environment variables and access limits |
| [HTTP API](docs/api.md) | Endpoints and response fields |
| [Development](docs/development.md) | Running from source, extending, and [Releasing](docs/development.md#releasing) |

Built with Python, FastAPI, [delta-rs](https://github.com/delta-io/delta-rs), boto3, React and Chart.js.

## Contributing

1. Fork and create a feature branch
2. Run backend + frontend locally (see [Development](docs/development.md)), and the backend and end-to-end tests
3. Open a pull request — describe what and why

GitHub runs the backend and end-to-end tests on every pull request. It also builds the package, installs it on Linux, macOS and Windows, and checks that the UI and API respond. If an end-to-end test fails, download its screenshots and traces from the `e2e-artifacts` artifact on the run's summary page.

## License

[Apache 2.0](LICENSE)
