# LakeScope

See what happened to a Delta Lake table: commit history, schema, file sizes and table health, read directly from its transaction log. No Spark needed.

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed:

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

Each command starts LakeScope on your computer and opens the table in your browser.

[Documentation and source](https://github.com/lakescope/lakescope)
