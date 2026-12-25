# LakeScope

See what happened to a Delta Lake table: commit history, schema, file sizes and table health, read directly from its transaction log. No Spark needed.

Install it with [uv](https://docs.astral.sh/uv/getting-started/installation/), which also gets a suitable Python for it:

```bash
uv tool install lakescope

lakescope demo                    # sample tables, no AWS account
lakescope ./my_table              # a table on disk
lakescope s3://bucket/my_table    # a table on S3
```

Each command starts LakeScope on your computer and opens the table in your browser.

To let an AI assistant such as Claude or Cursor read a table's metadata, see [Use LakeScope from an AI assistant](https://github.com/lakescope/lakescope/blob/main/docs/mcp.md).

With pip, you need Python 3.12 or newer and a virtual environment:

```bash
python3 -m venv lakescope-env
source lakescope-env/bin/activate    # on Windows: lakescope-env\Scripts\activate
pip install lakescope
lakescope demo
```

If pip says `No matching distribution found for lakescope`, your Python is too old; check it with `python3 --version`.

[Documentation and source](https://github.com/lakescope/lakescope)
