"""Create or restore a verified SQLite workflow database backup."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database_ops import backup_database, restore_database, rotate_backups


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    backup = actions.add_parser("backup", help="write a verified database backup")
    backup.add_argument("destination", type=Path)
    rotate = actions.add_parser("rotate", help="create a verified timestamped backup and prune older rotated backups")
    rotate.add_argument("--directory", type=Path, required=True)
    rotate.add_argument("--keep-last", type=int, required=True)
    rotate.add_argument("--database", type=Path, default=Path(os.getenv("WORKFLOW_DB", "workflow.db")))
    restore = actions.add_parser("restore", help="restore a verified backup, preserving a safety copy")
    restore.add_argument("source", type=Path)
    restore.add_argument("--database", type=Path, default=Path(os.getenv("WORKFLOW_DB", "workflow.db")))
    args = parser.parse_args()
    if args.action == "backup":
        output = backup_database(Path(os.getenv("WORKFLOW_DB", "workflow.db")), args.destination)
        print(f"Verified backup written to {output}")
    elif args.action == "rotate":
        created, pruned = rotate_backups(args.database, args.directory, args.keep_last)
        print(f"Verified backup written to {created}")
        for old_backup in pruned:
            print(f"Pruned expired rotated backup {old_backup}")
    else:
        safety = restore_database(args.source, args.database)
        print(f"Database restored to {args.database}")
        if safety:
            print(f"Previous database preserved at {safety}")


if __name__ == "__main__":
    main()
