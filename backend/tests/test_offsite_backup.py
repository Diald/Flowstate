from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "offsite_backup.py"


def _fake_tools(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "if os.environ.get('FAIL_DOCKER'):\n"
        " print('provider credential sentinel')\n"
        " raise SystemExit(4)\n"
        "path = pathlib.Path(os.environ['WORKFLOW_BACKUP_DIR']) / 'visual-workflow-20261128T021500123456Z-1234abcd.sqlite'\n"
        "path.write_bytes(b'verified sqlite fixture')\n"
        "path.chmod(0o600)\n"
        "pathlib.Path(os.environ['DOCKER_MARKER']).write_text(' '.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    rclone = bin_dir / "rclone"
    rclone.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['config', 'redacted']:\n"
        " configs = {'encrypted': ('crypt', 'cloud:visual-workflow'), 'cloud': ('s3', ''), 'plain': ('s3', ''), 'localcrypt': ('crypt', 'filesystem:/backups'), 'filesystem': ('local', '')}\n"
        " kind, target = configs[args[2]]\n"
        " print(f'[{args[2]}]\\ntype = {kind}\\nremote = {target}\\npassword = obscured\\n')\n"
        "elif args and args[0] == 'sync':\n"
        " if os.environ.get('FAIL_RCLONE'):\n"
        "  print('provider credential sentinel')\n"
        "  raise SystemExit(4)\n"
        " pathlib.Path(os.environ['RCLONE_MARKER']).write_text('\\n'.join(args))\n"
        "else:\n"
        " raise SystemExit(2)\n",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    rclone.chmod(0o700)


def _run(tmp_path: Path, backup_dir: Path, remote: str = "encrypted:visual-workflow") -> subprocess.CompletedProcess[str]:
    _fake_tools(tmp_path)
    env = os.environ.copy()
    env.update({
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{env.get('PATH', '')}",
        "WORKFLOW_BACKUP_DIR": str(backup_dir),
        "RCLONE_BACKUP_REMOTE": remote,
        "DOCKER_MARKER": str(tmp_path / "docker-called"),
        "RCLONE_MARKER": str(tmp_path / "rclone-called"),
    })
    return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)


def test_offsite_backup_requires_crypt_remote_before_running_backup(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    result = _run(tmp_path, backup_dir, "plain:visual-workflow")
    assert result.returncode == 1
    assert "must use an rclone crypt remote" in result.stderr
    assert not (tmp_path / "docker-called").exists()
    assert not (tmp_path / "rclone-called").exists()


def test_offsite_backup_rotates_fourteen_then_syncs_only_private_named_backups(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    result = _run(tmp_path, backup_dir)
    assert result.returncode == 0, result.stderr
    docker_args = (tmp_path / "docker-called").read_text(encoding="utf-8")
    assert "--keep-last 14" in docker_args
    assert "--directory /backups" in docker_args
    synced_args = (tmp_path / "rclone-called").read_text(encoding="utf-8").splitlines()
    assert synced_args == ["sync", str(backup_dir), "encrypted:visual-workflow"]
    created = next(backup_dir.iterdir())
    assert created.name.endswith("1234abcd.sqlite")
    assert stat.S_IMODE(created.stat().st_mode) == 0o600


def test_offsite_backup_rejects_unrelated_staging_entries_before_rotation(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    (backup_dir / "keep-me.txt").write_text("not part of this backup set", encoding="utf-8")
    result = _run(tmp_path, backup_dir)
    assert result.returncode == 1
    assert "only rotated Visual Workflow SQLite backups" in result.stderr
    assert not (tmp_path / "docker-called").exists()
    assert not (tmp_path / "rclone-called").exists()


def test_offsite_backup_rejects_root_remote_destination(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    result = _run(tmp_path, backup_dir, "encrypted:")
    assert result.returncode == 1
    assert "non-root relative destination path" in result.stderr
    assert not (tmp_path / "docker-called").exists()


def test_offsite_backup_rejects_encrypted_local_filesystem_remote(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    result = _run(tmp_path, backup_dir, "localcrypt:visual-workflow")
    assert result.returncode == 1
    assert "directly wrap a non-local storage provider" in result.stderr
    assert not (tmp_path / "docker-called").exists()
    assert not (tmp_path / "rclone-called").exists()


def test_offsite_backup_sync_failure_is_reported_without_echoing_remote_output(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    _fake_tools(tmp_path)
    env = os.environ.copy()
    env.update({
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{env.get('PATH', '')}",
        "WORKFLOW_BACKUP_DIR": str(backup_dir),
        "RCLONE_BACKUP_REMOTE": "encrypted:visual-workflow",
        "DOCKER_MARKER": str(tmp_path / "docker-called"),
        "RCLONE_MARKER": str(tmp_path / "rclone-called"),
        "FAIL_RCLONE": "1",
    })
    result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "Encrypted off-site backup sync failed" in result.stderr
    assert "provider credential sentinel" not in result.stderr
    assert (tmp_path / "docker-called").exists()
    assert not (tmp_path / "rclone-called").exists()


def test_offsite_backup_rotation_failure_does_not_start_sync_or_echo_output(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    backup_dir.chmod(0o700)
    _fake_tools(tmp_path)
    env = os.environ.copy()
    env.update({
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{env.get('PATH', '')}",
        "WORKFLOW_BACKUP_DIR": str(backup_dir),
        "RCLONE_BACKUP_REMOTE": "encrypted:visual-workflow",
        "DOCKER_MARKER": str(tmp_path / "docker-called"),
        "RCLONE_MARKER": str(tmp_path / "rclone-called"),
        "FAIL_DOCKER": "1",
    })
    result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "Verified SQLite rotation failed" in result.stderr
    assert "provider credential sentinel" not in result.stderr
    assert not (tmp_path / "rclone-called").exists()
