# Run LakeScope with Docker

Docker Compose runs the UI and the backend as two containers. To run LakeScope without Docker, or to open local tables, see the [quick start](../README.md#quick-start).

[Back to the README](../README.md)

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

Starts LakeScope with a local S3 emulator ([moto](https://docs.getmoto.org/)) and eight sample tables.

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
| `s3://lake/test/no-commit-info.delta` | A table where commit 4 has no `commitInfo`, so it is shown as `UNKNOWN` |
| `s3://lake/test/no-metadata-broken.delta` | The orders table with an unreadable checkpoint and without its old commits, so its schema and partition columns are unknown |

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
