# LakeScope

[![Tests](https://github.com/lakescope/lakescope/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/lakescope/lakescope/actions/workflows/tests.yml?query=branch%3Amain)

Delta Lake transaction log visualizer — reads directly from `_delta_log/` via **delta-rs** + **boto3**. No Spark required.

[![LakeScope demo: browsing S3, checking file sizes and table health, and finding a delete in the commit history](docs/demo.gif)](docs/demo.mp4)

*40-second tour with fictional sample data. Click it for the [full-quality video](docs/demo.mp4).*

## Quick start

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, one command starts LakeScope on your computer and opens the table in your browser. You do not need Docker, Node.js or a clone of this repository.

```bash
uvx lakescope demo                    # sample tables, no AWS account
uvx lakescope ./my_table              # a table on disk
uvx lakescope s3://bucket/my_table    # a table on S3
```

With Python 3.12 or newer, you can also install it with pip and leave out `uvx`:

```bash
pip install lakescope
lakescope demo
```

- **Local tables**: give the folder that contains `_delta_log`. LakeScope reads only inside that folder; paths and symlinks that lead out of it are refused.
- **S3 tables**: credentials come from the usual places, such as environment variables, `AWS_PROFILE` or `~/.aws`. They need **s3:GetObject** and **s3:ListBucket** on the bucket.
- **Network**: LakeScope listens on `127.0.0.1` only, so other computers cannot reach it.
- **Port**: 8400, or a free one if that is taken. Choose one with `--port`. Use `--no-browser` to only print the address.

To run it as a container instead, see [Docker](#docker).

## Why LakeScope

A Delta table's transaction log records everything that happened to it, but as raw JSON and Parquet files. LakeScope turns it into one page that answers questions such as:

| Question | Where to look |
|---|---|
| Why are queries on this table getting slower? | The health panel [explains problems](#health-findings) such as small files, and suggests a fix |
| Is maintenance actually running? | The health panel shows the last OPTIMIZE and checkpoint, and the last VACUUM [if the writer logged it](#vacuum-in-the-health-panel) |
| Rows are missing. What happened? | Filter the timeline to deletes to see when it ran, which job or user ran it, and its predicate |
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

## Stack

| Layer | Tech |
|---|---|
| Backend | Python 3.12+ · FastAPI · deltalake (delta-rs) · boto3 |
| Frontend | React 18 · Vite · Chart.js |
| Serving | One uvicorn process (`uvx lakescope`), or nginx + uvicorn (Docker Compose) |

## Docker

You need:

- Docker + Docker Compose v2
- AWS credentials with **s3:GetObject** and **s3:ListBucket** on the target bucket

The Docker setup reads S3 only, not local tables. To try it without an AWS account, see [Run Docker without AWS](#run-docker-without-aws).

```bash
# Using env-var credentials
AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... docker compose up --build

# Using a named AWS profile (AWS CLI v2): passes only that profile's credentials
eval "$(aws configure export-credentials --profile my-profile --format env)"
docker compose up --build

# Override region
AWS_REGION=eu-west-1 docker compose up --build
```

Open **http://localhost:3000**, paste an `s3://` path in the search bar, and press Enter.

Temporary credentials expire; export them again and re-run `docker compose up` when they do. Do not mount `~/.aws` into the container: it would expose every profile you have, not just the one LakeScope needs.

### Network access

LakeScope has **no authentication**: anyone who can reach it can read whatever its AWS credentials can read. Docker Compose therefore publishes only the UI, on `127.0.0.1:3000`. The backend is not published; use `http://localhost:3000/api/…` to call the API. Before changing the port binding to make LakeScope reachable from other machines, put it behind a reverse proxy that authenticates users.

Use AWS credentials limited to read access on the buckets you want to inspect.

## Run Docker without AWS

Starts LakeScope with a local S3 emulator ([moto](https://docs.getmoto.org/)) and six sample tables.

You need Docker with Compose v2 **and a running Docker daemon** (for example Docker Desktop or Colima); the command-line client alone is not enough. You do not need an AWS account, Node.js or uv.

**Start**

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build
```

Open **http://localhost:3000** and paste one of the sample paths:

| Path | What it shows |
|---|---|
| `s3://lake/team/orders.delta` | A partitioned table with 14 commits, including WRITE, OPTIMIZE and VACUUM |
| `s3://lake/team/broken.delta` | The same table with an unreadable checkpoint, so LakeScope reads the JSON log and has no file statistics |
| `s3://lake/raw/customers` | A small table whose folder name does not end in `.delta`. It has no VACUUM in its log |
| `s3://lake/test/no-vacuum-broken.delta` | The customers table with an unreadable checkpoint |
| `s3://lake/test/types.delta` | An empty table with nested, decimal, generated and commented columns, for the schema panel |
| `s3://lake/test/small-files.delta` | 12 small files, so the health panel suggests OPTIMIZE |

This setup always uses fixed dummy credentials, never the AWS settings in your shell. Compose may warn that `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` are not set; you can ignore that here.

**Test** (in a second terminal, or on its own: it starts whatever is not running)

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml run --rm e2e
```

This runs every end-to-end check of the API and the UI in a browser, and exits non-zero if any fails. The first run downloads a large browser image (about 3.6 GB on disk). A failed UI test leaves a screenshot and a trace in `e2e/artifacts/test-results/`; open the trace at [trace.playwright.dev](https://trace.playwright.dev), which reads the file in your browser. After changing the backend or frontend, run the start command again before testing; changes to the tests themselves are picked up automatically.

Each run first runs the `seed` job again, which replaces the sample tables with fresh copies. Tests therefore also work right after restarting `s3`, but any change you made to the sample tables is lost.

**View logs, reset the data, stop**

```bash
# Logs of one service: s3, seed, backend or frontend
docker compose -f docker-compose.yml -f docker-compose.local.yml logs backend

# Recreate the sample tables. Needed after restarting s3, which keeps its data in memory
docker compose -f docker-compose.yml -f docker-compose.local.yml run --rm seed

docker compose -f docker-compose.yml -f docker-compose.local.yml down
```

**Troubleshooting**

- `Cannot connect to the Docker daemon` or `failed to connect to the docker API`: Docker is installed but not running. Start Docker Desktop, or run `colima start`, and try again.
- `port is already allocated` or `address already in use`: something else uses port 3000, perhaps a LakeScope started without the local file. Stop it (`docker ps` lists containers, `lsof -i :3000` other programs) and start again. Colima may report no error; the browser then shows the other program instead of LakeScope.
- No screenshots or traces after a failed test: Docker runs in a virtual machine that cannot see your clone. Colima shares only your home folder by default, so keep the clone there.
- `service "seed" didn't complete successfully`: the sample tables could not be created, so the app does not start. See `logs seed`.

The emulator accepts any credentials and region, so it cannot show whether yours would work on real S3.

## Local development (no Docker)

You need [uv](https://docs.astral.sh/uv/), which can install Python for you, and Node.js 20 with npm.

**Backend** (versions come from `backend/uv.lock`)

```bash
cd backend
uv sync
uv run uvicorn lakescope.main:app --reload --port 8000
```

Run the backend tests with `uv run pytest` (they use a local S3 emulator, no AWS account needed). After changing dependencies in `pyproject.toml`, run `uv lock` and commit the updated `uv.lock`; the Docker build fails if the two disagree.

**Frontend** (separate terminal)

```bash
cd frontend
npm install
# VITE_API_TARGET points the dev-server proxy at your local backend
VITE_API_TARGET=http://localhost:8000 npm run dev
```

Open **http://localhost:5173**

**The `lakescope` command**, with the UI inside:

```bash
scripts/build-package.sh    # builds the UI and backend/dist/lakescope-<version>-py3-none-any.whl
uvx --from backend/dist/lakescope-*.whl lakescope demo
```

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `DELTA_TABLE_PATH` | _(empty)_ | Default S3 URI loaded on startup — leave blank to enter via UI |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | — | Static credentials (takes priority over profile) |
| `AWS_SESSION_TOKEN` | — | STS session token when using temporary credentials |
| `AWS_PROFILE` | `default` | Named profile from `~/.aws/credentials` (used when key/secret are absent) |
| `ALLOWED_BUCKETS` | _(empty: any bucket)_ | Comma-separated bucket names that may be read or browsed |
| `ALLOWED_HOSTS` | _(empty)_ | Comma-separated extra host names the API answers to, without ports |
| `AWS_REGION` | `us-east-1` | Region (auto-detected from bucket location if omitted) |
| `AWS_ENDPOINT_URL` | _(empty: AWS)_ | S3 endpoint to use instead of AWS, such as a local emulator. Set by `docker-compose.local.yml`; `docker-compose.yml` does not pass it on |
| `AWS_ALLOW_HTTP` | _(empty)_ | `true` allows an `http://` endpoint. Local use only. Without it, browsing works but every table request returns 500, because delta-rs refuses plain HTTP |

### Access limits

- **Paths**: only `s3://` paths are accepted, including for `DELTA_TABLE_PATH`. Local paths and other schemes return 400. The one exception is a local folder named on the [command line](#quick-start): absolute paths inside it are accepted, and other local paths return 403. No environment variable turns this on. Set `ALLOWED_BUCKETS` to limit LakeScope to the buckets you name; other buckets return 403.
- **Hosts**: the API answers only to the host names `localhost` and `127.0.0.1`, plus any in `ALLOWED_HOSTS`. If you serve LakeScope under another name, add it there.
- **Cross-origin requests**: the API sends no CORS headers, so web pages on other origins cannot read it. Use the UI's own proxy.
- **Errors**: unexpected failures return a generic message; details are in the backend log.
- **Timeouts**: if S3 cannot be reached or does not answer, requests normally return 504 within about 20 seconds.

## API

The examples use S3. If LakeScope was started on a local folder, `path` and `prefix` can also be an absolute path inside it, and an empty `prefix` stands for the folder itself.

| Endpoint | Description |
|---|---|
| `GET /api/info?path=s3://…` | Table metadata, version, file count, size. `total_rows` excludes rows deleted through deletion vectors, and is `null` if any live file has no row count in its statistics |
| `GET /api/history?path=s3://…&limit=N` | Commit history (newest first); `N` is 1–1000, default 100 |
| `GET /api/schema?path=s3://…` | Current schema fields; see [Column types](#column-types) |
| `GET /api/files?path=s3://…` | Active files + size-bucket distribution; `num_records` counts every row stored in the file, including those a deletion vector marks as deleted |
| `GET /api/health?path=s3://…` | Vacuum, optimize, checkpoint status (searches the newest 1000 commits). `last_vacuum` is `null` if [no VACUUM is in the log](#vacuum-in-the-health-panel). `findings` and `not_evaluated` are described under [Health findings](#health-findings) |
| `GET /api/browse?prefix=s3://…` | List folders (`dirs`) and Delta tables (`tables`) under a prefix; see [Browsing](#browsing) |

### Column types

`/api/schema` returns each column's `type` as compact text, using Delta's own type names (`long`, not Spark SQL's `bigint`):

```json
{
  "name": "address",
  "type": "struct<city:string,zip:string not null>",
  "nullable": true,
  "metadata": {"comment": "Where the order goes"},
  "generated_expression": null
}
```

Other examples are `decimal(18,2)`, `array<string>` and `map<string,long>`. Nested field names with special characters are quoted with backticks. A type LakeScope does not know is returned as it is in the table's schema.

### Browsing

A folder is a Delta table if it contains files under `_delta_log/`; its name does not matter. A folder that LakeScope is not allowed to check is listed as a plain folder, and the backend log says so.

- `is_table` is `true` if the prefix itself is a table. The browser then offers to load it.
- `truncated` is `true` if the list is incomplete. One request returns at most 1,000 folders and reads at most 10 listing pages (10,000 files and folders). Use a more specific prefix to see the rest.

## Large tables

For tables with very large checkpoint parquet files (tens of millions of active files), `deltalake` may fail to load the table due to an S3 byte-range response decoding issue. LakeScope automatically falls back to reading `_delta_log/*.json` files directly via boto3 — history, schema, and health keep working. File-count and size statistics are unavailable in fallback mode, and so are the [health rules](#health-findings) that need them, and commit files larger than 64 MiB are not read: history lists them as `NOT READ`, health reports how many it skipped (`commits_skipped`), and info and schema return an error if such a commit might hold newer metadata.

## Health findings

The health panel and `/api/health` check each table against five rules. They use only the log data that is already loaded, so they need no additional S3 requests.

| Rule (`id`) | Reported when | Suggestion |
|---|---|---|
| Small files (`small_files`) | Compaction would remove at least half of the files, and at least 10. The estimate for each partition is its total size divided by the target size, rounded up | `OPTIMIZE` |
| Too many small partitions (`small_partitions`) | There are at least 100 partitions, and the median one is smaller than the target size. `OPTIMIZE` cannot merge files across partitions | Review the partitioning |
| Uneven partitions (`uneven_partitions`) | There are at least 10 partitions, and the largest is more than 10 times the size of the median one | None, for information |
| Checkpoint lag (`checkpoint_lag`) | More commits than the [checkpoint interval](#checkpoint-health) have passed | Check the writer's checkpoint settings |
| No recent VACUUM (`no_recent_vacuum`) | A commit removed files longer ago than the retention period, and no later VACUUM is in the log. It [may have run without being logged](#vacuum-in-the-health-panel), so this is for information | `VACUUM` with the table's own retention |

The target size is the table's `delta.targetFileSize`, or 128 MB. The retention period is its `delta.deletedFileRetentionDuration`, or 7 days. The limits are starting values based on judgement, not measurements; they are constants at the top of `backend/lakescope/findings.py`. The partition rules do not apply to unpartitioned tables, which includes tables with liquid clustering.

- `findings` lists the problems. Each has an `id`, a `severity` (`warning` or `info`), a `title`, an `explanation` with the numbers, and a `command`, which is `null` if there is none.
- `not_evaluated` lists the rules that lacked data, each with an `id`, a `title` and a `reason`. The first three rules need file sizes, which are missing in [fallback mode](#large-tables). The VACUUM rule needs the history since the last VACUUM, or since version 0 if there is none; older log files may have been cleaned up.

The panel says "No problems found" only if every rule was evaluated.

Commands are Spark SQL for you to copy; LakeScope is read-only and never runs them. Outside Databricks, your Spark setup may need `s3a://` instead of `s3://` in the path. For a local table, the command holds its full path, so run it in a Spark that can access that disk. **VACUUM permanently deletes files**: versions that need them can no longer be read with time travel.

## Checkpoint health

The health panel and `/api/health` report the newest complete checkpoint found in `_delta_log/`, whichever kind it is (single-file, multi-part or V2).

| Field | Meaning |
|---|---|
| `last_checkpoint_version` | Version of the last checkpoint, or `null` if there is none or it is unknown |
| `versions_since_checkpoint` | Commits since that checkpoint, or all commits if there is none. `null` if unknown |
| `checkpoint_interval` | The table's `delta.checkpointInterval`, or 100 if it is not set |
| `checkpoint_known` | `false` if the checkpoint could not be determined: the log listing was refused, or stopped at its limit of 20,000 files |

The panel warns about checkpoint lag when more commits than `checkpoint_interval` have passed. The default of 100 is the one delta-rs uses. Spark normally writes a checkpoint every 10 commits, so for Spark tables that do not set the property the warning comes late; the panel always shows the actual number.

## VACUUM in the health panel

The health panel and `/api/health` can show a VACUUM only if the writer logged it, and Spark on S3 usually does not. If the panel says "not in log" (`last_vacuum` is `null`), VACUUM may still have run.

- **Open-source Delta Lake on Spark** does not log VACUUM on S3 unless `spark.databricks.delta.vacuum.logging.enabled` is `true`. Versions before 2.3 never log it.
- **Databricks** [logs it by default](https://docs.databricks.com/aws/en/delta/vacuum#audit-information) for Unity Catalog managed tables, but not for external tables on S3.
- **delta-rs** logs it.

Before turning the setting on, make sure that all writers to the table can safely write at the same time: logging adds commits, and S3 needs [extra setup](https://docs.delta.io/delta-storage/) for writes from more than one Spark cluster.

## Extending

The reader lives in `backend/lakescope/delta_reader.py`. Swap `DeltaTable` for a different table format (e.g. `pyiceberg.table.Table`) and expose the same API surface to add Iceberg support.

## Contributing

1. Fork and create a feature branch
2. Run backend + frontend locally (see above), and the backend and end-to-end tests
3. Open a pull request — describe what and why

GitHub runs the backend and end-to-end tests on every pull request. It also builds the package, installs it on Linux, macOS and Windows, and checks that the UI and API respond. If an end-to-end test fails, download its screenshots and traces from the `e2e-artifacts` artifact on the run's summary page.

Claude also reviews every push to a pull request that is not a draft, using the rules in [CLAUDE.md](CLAUDE.md), and comments on the result. A green `review` check means that the review was posted, not that it found nothing. To change what it checks, edit `CLAUDE.md`; to change how it works, edit the [Code Review workflow](.github/workflows/code-review.yml). Both changes take effect once they are on `main`.

## Releasing

1. Set the new version in `backend/pyproject.toml`, `backend/lakescope/__init__.py` and `frontend/package.json`, run `uv lock` in `backend/`, and merge that.
2. Check that the macOS jobs of the latest [Tests run on `main`](https://github.com/lakescope/lakescope/actions/workflows/tests.yml?query=branch%3Amain) passed. The release does not repeat them, because GitHub is often short of macOS machines.
3. Publish a GitHub release whose tag is exactly that version, such as `0.2.0`.

The [Release workflow](.github/workflows/release.yml) then builds the package, tests it on Linux and Windows, and publishes it to PyPI. PyPI trusts that workflow directly, so no token is stored. This needs a one-time setup by an owner:

1. On [PyPI](https://pypi.org/manage/account/publishing/), add a pending publisher for GitHub: project `lakescope`, owner `lakescope`, repository `lakescope`, workflow `release.yml`, environment `pypi`.
2. In the repository settings on GitHub, create the environment `pypi` and add yourself as a required reviewer, so that every upload waits for approval.

## License

[Apache 2.0](LICENSE)
