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
| `MAX_CACHED_TABLES` | `4` | Loaded tables to keep in memory, so that one page view loads a table once; `0` turns this off. See [Loaded tables](#loaded-tables) |
| `AWS_REGION` | `us-east-1` | Region (auto-detected from bucket location if omitted) |
| `AWS_ENDPOINT_URL` | _(empty: AWS)_ | S3 endpoint to use instead of AWS, such as a local emulator. Set by `docker-compose.local.yml`; `docker-compose.yml` does not pass it on |
| `AWS_ALLOW_HTTP` | _(empty)_ | `true` allows an `http://` endpoint. Local use only. Without it, browsing works but every table request returns 500, because delta-rs refuses plain HTTP |

### Loaded tables

The panels of a page share one loaded copy of the table, so they show the same version and S3 is read once. LakeScope keeps the most recently used tables in memory:

- **For 5 seconds**, requests get the loaded copy as it is. Pressing refresh within that time can show the same data again, without a commit that was just added.
- **After that**, the next request looks for new commits and reads only those. The whole table is loaded again if it was replaced, if the AWS credentials changed, or if the new commits cannot be added. A table whose checkpoint cannot be read is always loaded again, but commits that were already read from its log are only compared with a new listing of it. If one has changed, the log is read again. The same happens if the listing reaches its limit of 100,000 files or 30 seconds before it has found them all, because nothing else would show that they are unchanged.
- **After 5 minutes** without use, the copy is removed from memory.
- **Errors** are not kept: the next page view tries again. If S3 does not answer, the loaded copy stays in memory but is not shown until LakeScope could check for new commits.

A loaded table takes memory for each of its data files: about 150 MB for 100,000 files in one measurement, with statistics for 10 columns. For very large tables, lower `MAX_CACHED_TABLES`. With `0`, every panel loads the table for itself, which needs more requests, and more memory while a page loads. The [search for the metadata](health.md#large-tables) of a table whose checkpoint cannot be read is shared even then, but nothing is kept after it, so one that was stopped begins again.

### S3 keys with percent codes

Use the name as listed in S3. For example, `a%62` and `ab` are different tables.
For keys containing a percent code, LakeScope reads the transaction log by exact
key into a private temporary directory. This avoids a second decoding step in
delta-rs. Only JSON commits and classic checkpoints are copied. The directory is
removed after loading the snapshot. New commits trigger a new copy.

The copy is limited to 64 MiB and 20,000 listed objects. LakeScope checks a
60-second time limit between objects. If it hits a limit or needs a V2
checkpoint, it uses the JSON log and explains why file statistics are unavailable.

### Slow tables

A table that takes long to read does not keep others waiting:

- **`/health`** always answers, and browsing does not depend on tables.
- **For one table**, up to 4 requests to the same endpoint run at a time, however its path is written. More wait for their turn.
- **For all tables whose checkpoint can be read**, up to 40 requests run at a time, because loading a table takes memory. More wait until one is done.
- **For tables read from the JSON log**, that limit applies only until it is known that the checkpoint cannot be read. After that, up to 400 requests for all tables together run at a time, so at least 20 such tables with any number of page views do not keep others waiting for long.
- **Commits** are read up to 384 at a time for all tables together, 32 per table. This includes the searches for metadata, and the history and health check of tables whose checkpoint can be read. For other tables, these two read one commit at a time and do not count.
- **Searches for metadata** take turns if there are more than 12. Many searches at once also slow each other down, so that a long one can reach its [limit of 60 seconds](health.md#large-tables): in one measurement with 10,000 commits per table, 8 searches were finished in time and 16 were not. Up to 400 run at a time, including those that are being stopped.
- **With more than 100,000 files in the log**, many views at once can take longer than the page waits, which is 120 seconds.

When a page is closed, its requests end, also those that wait for a search or read the history. A search that nobody waits for any more finishes the reads it has begun, and drops the others. A table that is being loaded is still loaded to the end.

### Access limits

- **Paths**: only `s3://` paths are accepted, including for `DELTA_TABLE_PATH`. Local paths and other schemes return 400. The one exception is a local folder named on the [command line](../README.md#quick-start): absolute paths inside it are accepted, and other local paths return 403. No environment variable turns this on. Set `ALLOWED_BUCKETS` to limit LakeScope to the buckets you name; other buckets return 403.
- **Hosts**: the API answers only to the host names `localhost` and `127.0.0.1`, plus any in `ALLOWED_HOSTS`. If you serve LakeScope under another name, add it there.
- **Cross-origin requests**: the API sends no CORS headers, so web pages on other origins cannot read it. Use the UI's own proxy.
- **Errors**: unexpected failures return a generic message; details are in the backend log. When S3 refuses a request, the log has the status or error code of S3 but not the rest of its answer, which can contain the session token. AWS credentials that LakeScope uses, and what a failing `credential_process` prints, are left out as well.
- **Timeouts**: if S3 cannot be reached or does not answer, requests normally return 504 within about 20 seconds.
