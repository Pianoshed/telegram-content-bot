"""One-time copy of the old SQLite bot.db into Supabase Postgres.

Usage (run it where the old bot.db lives, e.g. Render Shell on the existing service):
    DATABASE_URL=postgresql://... python migrate_sqlite_to_supabase.py [path/to/bot.db]

Safe to re-run: rows are matched on primary key and skipped if already there.
"""
import os
import sqlite3
import sys
from datetime import datetime, timezone

import psycopg2
from psycopg2.extras import execute_values

import database  # creates the schema via init_db()

SQLITE_PATH = (
    sys.argv[1] if len(sys.argv) > 1
    else os.environ.get("DATABASE_PATH", os.path.join(os.path.dirname(__file__), "bot.db"))
)

TS_COLS = {"posted_at", "last_reposted_at", "created_at", "joined_at"}

TABLES = {
    "posted_items": ["id", "link", "title", "posted_at", "content_json", "last_reposted_at"],
    "post_log": ["id", "title", "link", "status", "message", "created_at"],
    "conversations": ["id", "chat_id", "user_id", "message", "reply", "source", "created_at"],
    "member_joins": ["id", "chat_id", "user_id", "name", "joined_at"],
}


def to_ts(v):
    """SQLite CURRENT_TIMESTAMP is naive UTC text -> aware datetime."""
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def main():
    if not os.path.exists(SQLITE_PATH):
        sys.exit(f"SQLite file not found: {SQLITE_PATH}")

    database.init_db()
    src = sqlite3.connect(SQLITE_PATH)
    src.row_factory = sqlite3.Row
    dst = psycopg2.connect(os.environ["DATABASE_URL"])
    cur = dst.cursor()

    for table, cols in TABLES.items():
        have = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
        use = [c for c in cols if c in have]
        rows = []
        for r in src.execute(f"SELECT {', '.join(use)} FROM {table} ORDER BY id"):
            rows.append(tuple(to_ts(r[c]) if c in TS_COLS else r[c] for c in use))
        if rows:
            execute_values(
                cur,
                f"INSERT INTO {table} ({', '.join(use)}) VALUES %s ON CONFLICT (id) DO NOTHING",
                rows,
                page_size=500,
            )
        # keep BIGSERIAL ahead of the copied ids
        cur.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"GREATEST((SELECT COALESCE(MAX(id), 0) FROM {table}), 1))"
        )
        print(f"{table}: {len(rows)} rows read from SQLite")

    settings = [tuple(r) for r in src.execute("SELECT key, value FROM bot_settings")]
    if settings:
        execute_values(
            cur,
            "INSERT INTO bot_settings (key, value) VALUES %s "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            settings,
        )
    print(f"bot_settings: {len(settings)} rows")

    dst.commit()
    print("Done.")


if __name__ == "__main__":
    main()
