# Development

How to run LakeScope from source, extend it and release it.

[Back to the README](../README.md)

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

The end-to-end tests run in Docker; see [Run Docker without AWS](docker.md#run-docker-without-aws).

## Extending

The reader lives in `backend/lakescope/delta_reader.py`. Swap `DeltaTable` for a different table format (e.g. `pyiceberg.table.Table`) and expose the same API surface to add Iceberg support.

Endpoints read from a snapshot: one version of a table that several requests share (`TableSnapshot`, or `LogSnapshot` when only the JSON log can be read). `backend/lakescope/snapshots.py` keeps them. Never change a snapshot after it is made; a `DeltaTable` changes when it is updated, so copy what an endpoint needs into the snapshot instead.

A request about a table runs in a thread, through `_respond_about_table` in `main.py`. When its client is gone, the thread has to stop by itself: call `check_wanted()` from `backend/lakescope/searches.py` between the steps of long work. Work that several requests wait for, such as the search for the metadata, belongs in a `SharedSearch`, which ends with the last of them.

The tools of the [MCP server](mcp.md) are in `backend/lakescope/mcp_server.py`. They call the same reader through the same checks as the endpoints. A new tool must not accept a path, must say in `notes` what is unknown or left out, and may return text that others wrote to the table only in a field named after it. To test the command with a real client:

```bash
uv run --no-project --with "mcp>=2.4,<3" scripts/mcp_smoke_test.py uvx --from backend/dist/lakescope-*.whl lakescope
```

## Pull request checks

GitHub runs the backend and end-to-end tests on every pull request. It also builds the package, installs it on Linux, macOS and Windows, and checks that the UI and API respond and that an MCP client gets an answer from every tool. If an end-to-end test fails, download its screenshots and traces from the `e2e-artifacts` artifact on the run's summary page.

Claude also reviews every push to a pull request that is not a draft, using the rules in [CLAUDE.md](../CLAUDE.md), and comments on the result. A green `review` check means that the review was posted, not that it found nothing. To change what it checks, edit `CLAUDE.md`; to change how it works, edit the [Code Review workflow](../.github/workflows/code-review.yml). Both changes take effect once they are on `main`.

## Releasing

1. Set the new version in `backend/pyproject.toml`, `backend/lakescope/__init__.py` and `frontend/package.json`, run `uv lock` in `backend/`, and merge that.
2. Check that the macOS jobs of the latest [Tests run on `main`](https://github.com/lakescope/lakescope/actions/workflows/tests.yml?query=branch%3Amain) passed. The release does not repeat them, because GitHub is often short of macOS machines.
3. Publish a GitHub release whose tag is exactly that version, such as `0.2.0`.

The [Release workflow](../.github/workflows/release.yml) then builds the package, tests it on Linux and Windows, and publishes it to PyPI. PyPI trusts that workflow directly, so no token is stored. This needs a one-time setup by an owner:

1. On [PyPI](https://pypi.org/manage/account/publishing/), add a pending publisher for GitHub: project `lakescope`, owner `lakescope`, repository `lakescope`, workflow `release.yml`, environment `pypi`.
2. In the repository settings on GitHub, create the environment `pypi` and add yourself as a required reviewer, so that every upload waits for approval.
