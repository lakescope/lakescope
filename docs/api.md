# HTTP API

The endpoints that the LakeScope UI uses.

[Back to the README](../README.md)

## API

The examples use S3. If LakeScope was started on a local folder, `path` and `prefix` can also be an absolute path inside it, and an empty `prefix` stands for the folder itself.

| Endpoint | Description |
|---|---|
| `GET /api/info?path=s3://…` | Table metadata, version, file count, size. `metadata_error` says if the metadata is unknown; see [Unknown metadata](#unknown-metadata). `total_rows` excludes rows deleted through deletion vectors, and is `null` if any live file has no row count in its statistics |
| `GET /api/history?path=s3://…&limit=N` | Commit history (newest first); `N` is 1–1000, default 100. A commit that does not say what it did is listed too; see [Commits without information](#commits-without-information) |
| `GET /api/schema?path=s3://…` | Current schema fields; see [Column types](#column-types). An error if they [cannot be determined](#unknown-metadata) |
| `GET /api/files?path=s3://…` | Active files + size-bucket distribution; `num_records` counts every row stored in the file, including those a deletion vector marks as deleted |
| `GET /api/health?path=s3://…` | Vacuum, optimize, checkpoint status (searches the newest 1000 commits). `last_vacuum` is `null` if [no VACUUM is in the log](health.md#vacuum-in-the-health-panel). `findings` and `not_evaluated` are described under [Health findings](health.md#health-findings) |
| `GET /api/browse?prefix=s3://…` | List folders (`dirs`) and Delta tables (`tables`) under a prefix; see [Browsing](#browsing) |

For up to 5 seconds, requests for the same table are answered from one loaded copy, so a commit can take that long to appear. See [Loaded tables](configuration.md#loaded-tables).

### Unknown metadata

If a table's checkpoint cannot be read, its schema, partition columns and properties come from the JSON log. [Large tables](health.md#large-tables) explains how they are found and when they cannot be. LakeScope then says so and never shows older ones as current:

- `/api/info` returns the reason as text in `metadata_error`, and `null` for `name`, `description`, `partition_columns`, `created_time` and `configuration`. The version is still returned.
- `/api/schema` returns status 500 with the same text in `detail`.
- `/api/health` returns the same `metadata_error`, and `null` for `checkpoint_interval`. The rules that need the interval or the retention period are in `not_evaluated`.
- `/api/history` and `/api/files` do not depend on it.

`metadata_error` is `null` if the metadata is known.

### Commits without information

The `commitInfo` record in a Delta commit is optional, and some writers leave it out. `/api/history` still lists such a commit under its own version, with the `operation` `UNKNOWN`, the `user` `unknown`, and `null` for the time and all metrics. If the operation is missing or is not a string, LakeScope reports `UNKNOWN` and keeps the other fields.

`commits_without_info` in `/api/health` counts the commits without an operation that were found before the search ended. The search ends when the last VACUUM, OPTIMIZE and schema change are all found, or after 1,000 commits. If it is not 0, one of these commits may be a later VACUUM, OPTIMIZE or schema change than the one reported.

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
