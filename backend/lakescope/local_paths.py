"""Access to Delta tables on the local disk, limited to one folder.

Only the command line turns this on, by naming a folder. The server setup reads S3 only.
"""
import os
import re
from pathlib import Path

from lakescope.s3_paths import InvalidPath

_COMMIT_OR_CHECKPOINT = re.compile(r"[0-9]{20}\.(?:json|checkpoint\..+)")


class PathNotAllowed(ValueError):
    """The path is outside the opened folder. The message is safe to return to clients."""


class NotADeltaTable(ValueError):
    """There is no Delta table at the path. The message is safe to return to clients."""


def is_local(path: str) -> bool:
    """Whether a path from a request is an absolute local path, rather than a URI or a relative path."""
    return "://" not in path and Path(path).is_absolute()


def is_table(folder: Path) -> bool:
    """Whether a folder holds a Delta log."""
    try:
        with os.scandir(folder / "_delta_log") as entries:
            return any(_COMMIT_OR_CHECKPOINT.fullmatch(e.name) for e in entries)
    except (FileNotFoundError, NotADirectoryError):
        return False


def resolve_inside(path: str, root: Path) -> Path:
    """Return the real path, following symlinks and "..", or raise if it is outside root.

    root must be resolved already. A path outside it gets the same answer whether or not it exists.
    """
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):  # such as a symlink loop or a null character
        raise InvalidPath("Path is not valid") from None
    if not resolved.is_relative_to(root):
        raise PathNotAllowed("This path is outside the folder that LakeScope was started with")
    return resolved


def folder_id(path: str, root: Path) -> str:
    """The same for every way to write the path of a folder inside root, also if the disk ignores upper and lower case.

    Raises like resolve_inside.
    """
    folder = resolve_inside(path, root)
    try:
        stat = folder.stat()
    except OSError:
        return folder.as_posix()  # there is no such folder, which validate_local_table reports
    return f"{stat.st_dev}-{stat.st_ino}"


def _is_table_inside(folder: Path, root: Path) -> bool:
    """Like is_table, but raises instead of looking into a log that is linked from outside root."""
    resolve_inside(str(folder / "_delta_log"), root)
    return is_table(folder)


def _check_links(folder: Path, root: Path) -> None:
    """Raise if a symlink anywhere in the folder leads outside root, as delta-rs would follow it."""
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_symlink() or entry.is_junction():
                target = resolve_inside(entry.path, root)
                # A linked folder is not searched any further, so allow links to files only
                if target.is_dir():
                    raise PathNotAllowed("The Delta log contains a link to another folder")
            elif entry.is_dir():
                _check_links(Path(entry.path), root)


def validate_local_table(path: str, root: Path) -> str:
    """Return the real path of a table inside root, with forward slashes, or raise."""
    table = resolve_inside(path, root)
    if not _is_table_inside(table, root):
        raise NotADeltaTable("There is no Delta table at this path: it has no _delta_log folder with commits")
    _check_links((table / "_delta_log").resolve(), root)
    return table.as_posix()


def browse(prefix: str, root: Path, max_folders: int) -> dict:
    """List the folders and tables directly under a folder, like the S3 browser. "" means root."""
    folder = resolve_inside(prefix, root) if prefix else root
    if not folder.is_dir():
        raise InvalidPath("There is no folder at this path")
    here_is_table = _is_table_inside(folder, root)
    dirs: list[str] = []
    tables: list[str] = []
    truncated = False
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                if not entry.is_dir() or (here_is_table and entry.name == "_delta_log"):
                    continue
                child = resolve_inside(entry.path, root)
                found = tables if _is_table_inside(child, root) else dirs
            except PathNotAllowed:
                continue  # a link out of the opened folder
            except OSError:
                found = dirs  # not readable, so list it as a plain folder
            if len(dirs) + len(tables) == max_folders:
                truncated = True
                break
            found.append(f"{Path(entry.path).as_posix()}/")
    return {
        "prefix": f"{folder.as_posix().rstrip('/')}/",
        "is_table": here_is_table,
        "dirs": sorted(dirs),
        "tables": sorted(tables),
        "truncated": truncated,
    }


class LocalLogClient:
    """The few S3 client calls DeltaReader makes, answered from the local disk.

    Keys are absolute paths with forward slashes, and the bucket is ignored. This way everything
    that reads the log, such as checkpoint health, works the same for local tables.
    """

    def get_object(self, Bucket: str, Key: str) -> dict:
        body = open(Key, "rb")
        stat = os.fstat(body.fileno())
        return {"Body": body, "ContentLength": stat.st_size, "ETag": _tag(stat)}

    def get_paginator(self, operation: str) -> "LocalLogClient":
        if operation != "list_objects_v2":
            raise NotImplementedError(operation)
        return self

    def paginate(self, Bucket: str, Prefix: str, StartAfter: str = "", PaginationConfig: dict | None = None):
        """Yield pages with the files directly in the folder Prefix, sorted as S3 sorts them."""
        with os.scandir(Prefix) as entries:
            keys = sorted(f"{Prefix}{e.name}" for e in entries if e.is_file())
        keys = [key for key in keys if key > StartAfter][:(PaginationConfig or {}).get("MaxItems")]
        for start in range(0, len(keys), 1000):  # as S3 does, so that a caller can stop in between
            yield {"Contents": [{"Key": key, "ETag": file_tag(key)} for key in keys[start:start + 1000]]}


def _tag(stat: os.stat_result) -> str:
    return f"{stat.st_ino}-{stat.st_mtime_ns}-{stat.st_size}"


def file_tag(path: str) -> str | None:
    """A value that changes when the file is replaced, like the ETag of an S3 object."""
    try:
        return _tag(os.stat(path))
    except OSError:
        return None  # deleted since the folder was listed
