# Table health

What the health panel checks, how it reads checkpoints and VACUUM, and what is missing for very large tables.

[Back to the README](../README.md)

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
- `not_evaluated` lists the rules that lacked data, each with an `id`, a `title` and a `reason`. The first three rules need file sizes, which are missing in [fallback mode](#large-tables). The VACUUM rule needs the history since the last VACUUM, or since version 0 if there is none, and [commits without information](api.md#commits-without-information) can leave it undecided; older log files may have been cleaned up.

The panel says "No problems found" only if every rule was evaluated.

Commands are Spark SQL for you to copy; LakeScope is read-only and never runs them. Outside Databricks, your Spark setup may need `s3a://` instead of `s3://` in the path. For a local table, the command holds its full path, so run it in a Spark that can access that disk. **VACUUM permanently deletes files**: versions that need them can no longer be read with time travel.

## Checkpoint health

The health panel and `/api/health` report the newest complete checkpoint found in `_delta_log/`, whichever kind it is (single-file, multi-part or V2).

| Field | Meaning |
|---|---|
| `last_checkpoint_version` | Version of the last checkpoint, or `null` if there is none or it is unknown |
| `versions_since_checkpoint` | Commits since that checkpoint, or all commits if there is none. `null` if unknown |
| `checkpoint_interval` | The table's `delta.checkpointInterval`, or 100 if it is not set. `null` if the table's [metadata is unknown](api.md#unknown-metadata) |
| `checkpoint_known` | `false` if the checkpoint could not be determined: the log listing was refused, or stopped at its limit of 20,000 files |

The panel warns about checkpoint lag when more commits than `checkpoint_interval` have passed. The default of 100 is the one delta-rs uses. Spark normally writes a checkpoint every 10 commits, so for Spark tables that do not set the property the warning comes late; the panel always shows the actual number.

## VACUUM in the health panel

The health panel and `/api/health` can show a VACUUM only if the writer logged it, and Spark on S3 usually does not. If the panel says "not in log" (`last_vacuum` is `null`), VACUUM may still have run.

- **Open-source Delta Lake on Spark** does not log VACUUM on S3 unless `spark.databricks.delta.vacuum.logging.enabled` is `true`. Versions before 2.3 never log it.
- **Databricks** [logs it by default](https://docs.databricks.com/aws/en/delta/vacuum#audit-information) for Unity Catalog managed tables, but not for external tables on S3.
- **delta-rs** logs it.

Before turning the setting on, make sure that all writers to the table can safely write at the same time: logging adds commits, and S3 needs [extra setup](https://docs.delta.io/delta-storage/) for writes from more than one Spark cluster.

## Large tables

For tables with very large checkpoint parquet files (tens of millions of active files), `deltalake` may fail to load the table due to an S3 byte-range response decoding issue. LakeScope automatically falls back to reading `_delta_log/*.json` files directly via boto3 — history, schema, and health keep working. The same happens if the checkpoint is empty or damaged, or if the table's path has a character that `deltalake` does not accept, such as a line break. File-count and size statistics are unavailable in fallback mode, and so are the [health rules](#health-findings) that need them.

At most 64 MiB of a commit file is read. If that is not enough to find out what the commit did, history lists it as `NOT READ` and health counts it in `commits_skipped`. In fallback mode, larger files are not read at all.

In fallback mode, the schema, partition columns and table properties are those of the newest commit that sets them. LakeScope reads the log back from the current version, 32 commits at a time, until it finds that commit, whether it is before or after the last checkpoint. For a table that never changed them, that is commit 0. Each commit is one S3 request; the newest 1,000 are shared with the health check and the history, which need them as well.

A search of a long log can take most of a minute. Page views of the same table share it, also after a reload: a later view only reads the commits that were added since. Before that, it lists the part of the log that was read, with one request per 1,000 files, to see if a commit has been replaced; then the search starts again. This listing stops at 100,000 files, which is 10 per commit for 10,000 commits, or after 30 seconds. If it has not found all of these commits by then, a later view begins a new search. The search stops when the last of these pages is closed or the last assistant's call is cancelled. If the table is opened again while it is still [in memory](configuration.md#loaded-tables), the search goes on where it stopped.

The metadata is [reported as unknown](api.md#unknown-metadata), with the reason, if the search does not get that far:

- a commit on the way is not in the log, such as after old log files were cleaned up, or is damaged or larger than 64 MiB
- the newest 10,000 commits do not set it, or 60 seconds have passed
- the log has more than 20,000 files after the version in `_last_checkpoint`, or in total without that file, so the newest version is not certain
