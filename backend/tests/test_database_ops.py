import os
import sqlite3
from pathlib import Path

import pytest

from app.database_ops import backup_database, restore_database, rotate_backups


@pytest.mark.parametrize("preexisting", [False, True])
def test_application_database_uses_owner_only_permissions(monkeypatch, tmp_path, preexisting):
    from app.main import init_db
    database = tmp_path / "private" / "workflow.db"
    monkeypatch.setattr("app.main.DB_PATH", database)
    if preexisting:
        database.parent.mkdir()
        database.write_bytes(b"")
        database.chmod(0o644)
    init_db()
    assert database.exists()
    assert database.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission semantics")
def test_sqlite_rollback_journal_is_owner_only(monkeypatch, tmp_path):
    from app import main

    database = tmp_path / "sqlite-journal-permissions" / "workflow.db"
    database.parent.mkdir(mode=0o755)
    database.parent.chmod(0o755)
    monkeypatch.setattr(main, "DB_PATH", database)
    main.init_db()

    connection = main.connect()
    try:
        connection.execute("CREATE TABLE journal_permissions_probe (value TEXT NOT NULL)")
        connection.commit()
        connection.execute("INSERT INTO journal_permissions_probe VALUES ('sensitive')")
        journal = Path(f"{database}-journal")
        assert journal.exists()
        assert journal.stat().st_mode & 0o077 == 0
    finally:
        connection.rollback()
        connection.close()


def test_deleting_database_row_overwrites_content_in_active_sqlite_file(monkeypatch, tmp_path):
    from app import main

    database = tmp_path / "secure-delete.sqlite"
    monkeypatch.setattr(main, "DB_PATH", database)
    main.init_db()
    sentinel = "deleted-workflow-content-" + "sensitive-value-" * 20
    with main.connect() as db:
        db.execute("CREATE TABLE secure_delete_probe (value TEXT NOT NULL)")
        db.execute("INSERT INTO secure_delete_probe VALUES (?)", (sentinel,))
    assert sentinel.encode() in database.read_bytes()
    with main.connect() as db:
        db.execute("DELETE FROM secure_delete_probe")
    assert sentinel.encode() not in database.read_bytes()


def _database(path: Path, workflow_name: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE workflows (id TEXT, name TEXT); CREATE TABLE runs (id TEXT); CREATE TABLE node_executions (id TEXT);")
        conn.execute("INSERT INTO workflows VALUES ('one', ?)", (workflow_name,))


def _workflow_name(path: Path) -> str:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT name FROM workflows").fetchone()[0]


def test_backup_and_restore_keep_verified_safety_copy(tmp_path):
    database, archive, target = tmp_path / "workflow.db", tmp_path / "archive.sqlite", tmp_path / "restored.db"
    _database(database, "source")
    backup_database(database, archive)
    _database(target, "old target")
    safety_copy = restore_database(archive, target)
    assert safety_copy is not None and safety_copy.exists()
    assert _workflow_name(target) == "source"
    assert _workflow_name(safety_copy) == "old target"
    assert archive.stat().st_mode & 0o777 == 0o600


def test_restore_rejects_invalid_database_without_mutating_target(tmp_path):
    target, invalid = tmp_path / "workflow.db", tmp_path / "bad.sqlite"
    _database(target, "keep me")
    invalid.write_text("not a sqlite database")
    invalid.chmod(0o600)
    with pytest.raises((sqlite3.DatabaseError, ValueError)):
        restore_database(invalid, target)
    assert _workflow_name(target) == "keep me"


def test_backup_rejects_same_source_and_destination(tmp_path):
    database = tmp_path / "workflow.db"
    _database(database, "preserve")
    with pytest.raises(ValueError):
        backup_database(database, database)


def test_backup_does_not_overwrite_existing_destination(tmp_path):
    database, archive = tmp_path / "workflow.db", tmp_path / "archive.sqlite"
    _database(database, "current")
    archive.write_text("keep existing file")
    with pytest.raises(FileExistsError):
        backup_database(database, archive)
    assert archive.read_text() == "keep existing file"


def test_backup_refuses_a_group_or_world_accessible_directory(tmp_path):
    database = tmp_path / "workflow.db"
    backup_dir = tmp_path / "backups"
    _database(database, "current")
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o750)

    with pytest.raises(PermissionError, match="accessible only to its owner"):
        backup_database(database, backup_dir / "backup.sqlite")
    assert list(backup_dir.iterdir()) == []


def test_restore_refuses_a_group_or_world_readable_backup(tmp_path):
    database, archive, target = tmp_path / "workflow.db", tmp_path / "archive.sqlite", tmp_path / "restored.db"
    _database(database, "source")
    backup_database(database, archive)
    _database(target, "keep target")
    archive.chmod(0o640)

    with pytest.raises(PermissionError, match="readable only by its owner"):
        restore_database(archive, target)
    assert _workflow_name(target) == "keep target"


def test_rotate_backups_creates_verified_file_and_prunes_only_expired_rotations(tmp_path):
    database = tmp_path / "workflow.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    _database(database, "current")
    unrelated = backup_dir / "operator-notes.txt"
    unrelated.write_text("preserve")

    created = []
    for _ in range(3):
        latest, pruned = rotate_backups(database, backup_dir, keep_last=2)
        created.append(latest)

    remaining = sorted(backup_dir.glob("visual-workflow-*.sqlite"))
    assert len(remaining) == 2
    assert remaining == sorted(created[-2:])
    assert len(pruned) == 1
    assert not pruned[0].exists()
    assert unrelated.read_text() == "preserve"
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in remaining)
    for path in remaining:
        with sqlite3.connect(path) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert _workflow_name(path) == "current"


def test_failed_rotation_does_not_prune_existing_backups(tmp_path):
    database = tmp_path / "workflow.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    _database(database, "current")
    first, _ = rotate_backups(database, backup_dir, keep_last=2)
    second, _ = rotate_backups(database, backup_dir, keep_last=2)

    with pytest.raises(FileNotFoundError):
        rotate_backups(tmp_path / "missing.db", backup_dir, keep_last=1)

    assert first.exists()
    assert second.exists()
    assert len(list(backup_dir.glob("visual-workflow-*.sqlite"))) == 2


@pytest.mark.parametrize("keep_last", [0, -1, True, 1.5])
def test_rotation_requires_a_positive_integer_retention_count(tmp_path, keep_last):
    database = tmp_path / "workflow.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    _database(database, "current")
    with pytest.raises(ValueError, match="At least one"):
        rotate_backups(database, backup_dir, keep_last=keep_last)
