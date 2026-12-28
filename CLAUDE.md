# LakeScope

Shows what happened to a Delta Lake table, read from its transaction log. The backend is FastAPI with delta-rs and boto3 (`backend/lakescope/`), the UI is React (`frontend/src/`). It runs as the `lakescope` command or with Docker Compose.

## Commands

```bash
cd backend && uv run pytest                                                            # backend tests
docker compose -f docker-compose.yml -f docker-compose.local.yml run --rm e2e          # end-to-end tests
scripts/build-package.sh                                                               # the lakescope package, UI included
```

## Rules

Code reviews check pull requests against these rules. The maintainers start them; none runs automatically.

### Reading tables

- **LakeScope is read-only.** Never write to, change or delete anything in a user's table or bucket. OPTIMIZE and VACUUM are only suggested as text to copy. The one exception is `sample_data/`, which writes to temporary folders and the local S3 emulator.
- **There are two ways to read a table.** When delta-rs cannot read a checkpoint, `DeltaReader` falls back to the JSON log. A change to what one path returns must also be made in the other, and tested with the `broken.delta` sample table.
- **Unknown is not zero.** If a value cannot be determined, return `null` and let the UI say so. Never show a guess, a `0` or "never" instead.
- **Spark and delta-rs name commit metrics differently.** Read them through `_commit_metrics`, and handle both.
- **Limit work that grows with the table or bucket**, such as listing files or reading commits. When a limit cuts a result short, the response must say so.

### Security

- Every path from a request must be validated first: S3 paths with `s3_paths.py`, local paths with `local_paths.py`.
- Only the command line may give access to a local folder. Do not add an environment variable or API parameter for it.
- Unexpected errors return a generic message; details go to the backend log. Run endpoint code through `_respond`.
- Never log or return credentials.
- LakeScope has no login. Do not add CORS headers, weaken the `Host` check or listen beyond `127.0.0.1` by default.

### Tests and documentation

- A bug fix needs a test that fails without the fix. Changed UI behavior needs an end-to-end test.
- Tests must not need AWS or the internet.
- Document new or changed environment variables, endpoints, response fields and command-line options in the README or the page in `docs/` that covers them.

### Dependencies

- Change `pyproject.toml` together with `uv.lock`, and `package.json` together with `package-lock.json`.
- Pin GitHub Actions to a version tag, not a commit hash.
