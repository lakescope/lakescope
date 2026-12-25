# Configuration

Environment variables and the limits on what LakeScope reads and answers.

[Back to the README](../README.md)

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

- **Paths**: only `s3://` paths are accepted, including for `DELTA_TABLE_PATH`. Local paths and other schemes return 400. The one exception is a local folder named on the [command line](../README.md#quick-start): absolute paths inside it are accepted, and other local paths return 403. No environment variable turns this on. Set `ALLOWED_BUCKETS` to limit LakeScope to the buckets you name; other buckets return 403.
- **Hosts**: the API answers only to the host names `localhost` and `127.0.0.1`, plus any in `ALLOWED_HOSTS`. If you serve LakeScope under another name, add it there.
- **Cross-origin requests**: the API sends no CORS headers, so web pages on other origins cannot read it. Use the UI's own proxy.
- **Errors**: unexpected failures return a generic message; details are in the backend log.
- **Timeouts**: if S3 cannot be reached or does not answer, requests normally return 504 within about 20 seconds.
