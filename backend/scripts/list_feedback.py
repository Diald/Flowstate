"""Read-only local operator view of tester feedback stored in SQLite."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import quote


def read_feedback(database: Path, *, limit: int = 50, owner: str | None = None) -> list[dict[str, str]]:
    if not 1 <= limit <= 500:
        raise ValueError("Feedback limit must be between 1 and 500.")
    if not database.is_file():
        raise FileNotFoundError("Workflow database does not exist.")
    uri = f"file:{quote(str(database.resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=10) as db:
        db.row_factory = sqlite3.Row
        if owner:
            rows = db.execute(
                "SELECT id, owner_id, category, message, created_at FROM feedback "
                "WHERE owner_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (owner, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id, owner_id, category, message, created_at FROM feedback "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=Path(os.getenv("WORKFLOW_DB", "workflow.db")),
        help="SQLite workflow database (defaults to WORKFLOW_DB or ./workflow.db).",
    )
    parser.add_argument("--owner", help="show only one invite user ID")
    parser.add_argument("--limit", type=int, default=50, help="maximum rows, from 1 to 500")
    args = parser.parse_args()
    try:
        rows = read_feedback(args.database, limit=args.limit, owner=args.owner)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    # ensure_ascii escapes terminal control characters and bidi controls so a
    # submitted message cannot inject terminal escapes into operator output.
    print(json.dumps(rows, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
