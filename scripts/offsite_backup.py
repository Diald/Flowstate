#!/usr/bin/env python3
"""Create a verified 14-copy SQLite rotation and sync it to an rclone crypt remote."""
from __future__ import annotations

import configparser
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKUP_NAME = re.compile(r"visual-workflow-\d{8}T\d{12}Z-[0-9a-f]{8}\.sqlite\Z")


class BackupError(RuntimeError):
    pass


def _read_remote_config(name: str) -> configparser.ConfigParser:
    try:
        config = subprocess.run(
            ["rclone", "config", "redacted", name], check=False, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("Could not inspect the configured rclone remote.") from exc
    if config.returncode != 0:
        raise BackupError("Could not inspect the configured rclone remote.")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(config.stdout)
    except configparser.Error as exc:
        raise BackupError("The configured rclone remote is not valid.") from exc
    if not parser.has_section(name):
        raise BackupError("Could not inspect the configured rclone remote.")
    return parser


def _required_remote() -> tuple[str, str]:
    remote = os.environ.get("RCLONE_BACKUP_REMOTE", "")
    if ":" not in remote:
        raise BackupError("RCLONE_BACKUP_REMOTE must name a configured crypt remote and dedicated destination path.")
    name, path = remote.split(":", 1)
    if not name or not path or path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/")):
        raise BackupError("RCLONE_BACKUP_REMOTE must include a non-root relative destination path without dot segments.")
    parser = _read_remote_config(name)
    if parser.get(name, "type", fallback="").strip().lower() != "crypt":
        raise BackupError("RCLONE_BACKUP_REMOTE must use an rclone crypt remote for client-side encryption.")
    underlying = parser.get(name, "remote", fallback="")
    if ":" not in underlying:
        raise BackupError("The crypt remote must wrap a configured non-local storage remote.")
    underlying_name = underlying.split(":", 1)[0]
    underlying_config = _read_remote_config(underlying_name)
    underlying_type = underlying_config.get(underlying_name, "type", fallback="").strip().lower()
    if underlying_type in {"local", "crypt", "alias", "union"}:
        raise BackupError("The crypt remote must directly wrap a non-local storage provider, not a local filesystem or indirect remote.")
    return name, path


def _backup_directory() -> Path:
    raw = os.environ.get("WORKFLOW_BACKUP_DIR", "")
    directory = Path(raw).expanduser() if raw else Path()
    if not raw or not directory.is_absolute() or not directory.is_dir():
        raise BackupError("WORKFLOW_BACKUP_DIR must be an existing absolute host directory mounted at /backups in Compose.")
    if os.name == "posix":
        mode = stat.S_IMODE(directory.stat().st_mode)
        if mode & 0o077 or mode & 0o700 != 0o700:
            raise BackupError("WORKFLOW_BACKUP_DIR must be owner-only and writable (mode 0700) on POSIX.")
    entries = list(directory.iterdir())
    if any(not entry.is_file() or entry.is_symlink() or not BACKUP_NAME.fullmatch(entry.name) for entry in entries):
        raise BackupError("WORKFLOW_BACKUP_DIR must contain only rotated Visual Workflow SQLite backups.")
    return directory


def run() -> None:
    remote_name, remote_path = _required_remote()
    directory = _backup_directory()
    previous = {entry.name for entry in directory.iterdir()}
    backup_command = [
        "docker", "compose", "exec", "-T", "api", "python", "/app/scripts/db_backup.py",
        "rotate", "--directory", "/backups", "--keep-last", "14",
    ]
    try:
        backup = subprocess.run(backup_command, cwd=PROJECT_ROOT, check=False, capture_output=True, text=True, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("Verified SQLite rotation failed; the encrypted remote sync was not started.") from exc
    if backup.returncode != 0:
        raise BackupError("Verified SQLite rotation failed; the encrypted remote sync was not started.")

    entries = list(directory.iterdir())
    if any(not entry.is_file() or entry.is_symlink() or not BACKUP_NAME.fullmatch(entry.name) for entry in entries):
        raise BackupError("Backup rotation left an unexpected entry; the remote sync was not started.")
    new_backups = [entry for entry in entries if entry.name not in previous]
    if not new_backups or len(entries) > 14:
        raise BackupError("A fresh 14-copy rotated backup set was not verified; the remote sync was not started.")
    if os.name == "posix" and any(stat.S_IMODE(entry.stat().st_mode) != 0o600 for entry in entries):
        raise BackupError("Rotated backups must have owner-only mode 0600; the remote sync was not started.")

    destination = f"{remote_name}:{remote_path}"
    try:
        synced = subprocess.run(
            ["rclone", "sync", str(directory), destination],
            cwd=PROJECT_ROOT, check=False, capture_output=True, text=True, timeout=3600,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("Encrypted off-site backup sync failed; inspect the service journal.") from exc
    if synced.returncode != 0:
        raise BackupError("Encrypted off-site backup sync failed; inspect the service journal.")
    print("Verified SQLite backup set synced to the configured encrypted remote.")


def main() -> int:
    try:
        run()
    except BackupError as exc:
        print(f"Off-site backup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
