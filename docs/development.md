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

## Releasing

1. Set the new version in `backend/pyproject.toml`, `backend/lakescope/__init__.py` and `frontend/package.json`, run `uv lock` in `backend/`, and merge that.
2. Publish a GitHub release whose tag is exactly that version, such as `0.2.0`.

The [Release workflow](../.github/workflows/release.yml) then builds and tests the package and publishes it to PyPI. PyPI trusts that workflow directly, so no token is stored. This needs a one-time setup by an owner:

1. On [PyPI](https://pypi.org/manage/account/publishing/), add a pending publisher for GitHub: project `lakescope`, owner `lakescope`, repository `lakescope`, workflow `release.yml`, environment `pypi`.
2. In the repository settings on GitHub, create the environment `pypi` and add yourself as a required reviewer, so that every upload waits for approval.
