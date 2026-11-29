"""Verified SQLite backup and restore operations for the local beta."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

REQUIRED_TABLES = {"workflows", "runs", "node_executions"}
ROTATED_BACKUP_PATTERN = re.compile(r"visual-workflow-\d{8}T\d{12}Z-[0-9a-f]{8}\.sqlite\Z")


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path.resolve()))}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def _require_private_backup_directory(directory: Path) -> None:
    """Refuse backup locations that expose sensitive database copies to other users."""
    if os.name != "posix":
        return
    permissions = stat.S_IMODE(directory.stat().st_mode)
    if permissions & 0o077 or permissions & 0o700 != 0o700:
        raise PermissionError("Backup directory must be accessible only to its owner (mode 0700).")


def _require_private_backup_file(backup: Path) -> None:
    """Refuse to restore from a backup that other local users can read."""
    if os.name != "posix":
        return
    permissions = stat.S_IMODE(backup.stat().st_mode)
    if permissions & 0o077 or not permissions & 0o400:
        raise PermissionError("Backup file must be readable only by its owner (mode 0600).")


def _verify(conn: sqlite3.Connection, *, require_app_schema: bool = True) -> None:
    result = conn.execute("PRAGMA integrity_check").fetchone()
    if not result or result[0] != "ok":
        raise ValueError("SQLite integrity check failed.")
    if require_app_schema:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = REQUIRED_TABLES - tables
        if missing:
            raise ValueError("SQLite file does not contain the required workflow tables.")


def _copy_database(source: Path, target: Path) -> None:
    with _connect_readonly(source) as source_conn, sqlite3.connect(target) as target_conn:
        source_conn.backup(target_conn)
        _verify(target_conn)
    os.chmod(target, 0o600)


def backup_database(database_path: str | Path, backup_path: str | Path) -> Path:
    source, destination = Path(database_path), Path(backup_path)
    if not source.is_file():
        raise FileNotFoundError("Workflow database does not exist.")
    if source.resolve() == destination.resolve():
        raise ValueError("Backup destination must differ from the workflow database.")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Backup destination directory does not exist.")
    _require_private_backup_directory(destination.parent)
    if destination.exists():
        raise FileExistsError("Backup destination already exists; choose a new backup filename.")
    fd, staging_name = tempfile.mkstemp(prefix=f".{destination.name}.backup-", suffix=".sqlite", dir=destination.parent)
    os.close(fd)
    staging = Path(staging_name)
    try:
        _copy_database(source, staging)
        os.link(staging, destination)
        return destination
    finally:
        staging.unlink(missing_ok=True)


def rotate_backups(
    database_path: str | Path,
    backup_directory: str | Path,
    keep_last: int,
) -> tuple[Path, list[Path]]:
    """Create a verified timestamped backup, then prune only our older rotated files."""
    if isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 1:
        raise ValueError("At least one rotated backup must be retained.")
    directory = Path(backup_directory)
    if not directory.is_dir():
        raise FileNotFoundError("Rotated backup directory does not exist.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    filename = f"visual-workflow-{stamp}-{uuid.uuid4().hex[:8]}.sqlite"
    created = backup_database(database_path, directory / filename)

    backups = sorted(
        (path for path in directory.iterdir() if not path.is_symlink() and path.is_file() and ROTATED_BACKUP_PATTERN.fullmatch(path.name)),
        key=lambda path: path.name,
    )
    pruned: list[Path] = []
    for old_backup in backups[:-keep_last]:
        try:
            old_backup.unlink()
            pruned.append(old_backup)
        except FileNotFoundError:
            # Another scheduled rotation may already have removed this expired file.
            continue
    return created, pruned


def restore_database(backup_path: str | Path, database_path: str | Path) -> Path | None:
    source, target = Path(backup_path), Path(database_path)
    if not source.is_file():
        raise FileNotFoundError("Backup file does not exist.")
    if source.resolve() == target.resolve():
        raise ValueError("Restore source must differ from the workflow database.")
    _require_private_backup_file(source)
    with _connect_readonly(source) as conn:
        _verify(conn)

    if not target.parent.is_dir():
        raise FileNotFoundError("Workflow database directory does not exist.")
    fd, staging_name = tempfile.mkstemp(prefix=f".{target.name}.restore-", suffix=".sqlite", dir=target.parent)
    os.close(fd)
    staging = Path(staging_name)
    safety_copy: Path | None = None
    try:
        _copy_database(source, staging)
        if target.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safety_copy = target.with_name(f"{target.name}.pre-restore-{stamp}.sqlite")
            suffix = 1
            while safety_copy.exists():
                safety_copy = target.with_name(f"{target.name}.pre-restore-{stamp}-{suffix}.sqlite")
                suffix += 1
            _copy_database(target, safety_copy)
        os.replace(staging, target)
        return safety_copy
    finally:
        staging.unlink(missing_ok=True)
