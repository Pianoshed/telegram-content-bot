"""Postgres (Supabase) data layer.

Drop-in replacement for the old SQLite database.py: every public function
keeps the same name and signature, so scheduler.py, telegram_bot.py,
random_poster.py and app.py need no changes.

Connection string comes from DATABASE_URL (see config.py). On Render use the
Supabase *Session pooler* string (IPv4 compatible), not the direct db.* host.
"""
import json
import logging
import threading
from contextlib import contextmanager
from datetime import date, timezone

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

from config import DATABASE_URL, DB_POOL_MAX

log = logging.getLogger(__name__)

_pool = None
_pool_lock = threading.Lock()

_INIT_LOCK_KEY = 727001  # arbitrary advisory-lock id for init_db()


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                if not DATABASE_URL:
                    raise RuntimeError("DATABASE_URL is not set")
                _pool = ThreadedConnectionPool(
                    1,
                    DB_POOL_MAX,
                    dsn=DATABASE_URL,
                    cursor_factory=RealDictCursor,
                    connect_timeout=15,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=5,
                )
    return _pool


@contextmanager
def _cursor():
    """Yield a cursor inside a transaction; commit on success, rollback on error.

    Retries once on a dead pooled connection (Supabase poolers drop idle ones).
    """
    pool = _get_pool()
    conn = pool.getconn()
    try:
        if conn.closed:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            if not conn.closed:
                conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
    finally:
        pool.putconn(conn, close=bool(conn.closed))


# ---------------------------------------------------------------------------
# Initialization / migrations
# ---------------------------------------------------------------------------

def init_db():
    """Create the schema (idempotent). Safe to call from several processes."""
    with _cursor() as cur:
        # Serialise concurrent init across gunicorn workers / web + worker.
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_INIT_LOCK_KEY,))

        cur.execute("""
            CREATE TABLE IF NOT EXISTS posted_items (
                id BIGSERIAL PRIMARY KEY,
                link TEXT UNIQUE NOT NULL,
                title TEXT,
                posted_at TIMESTAMPTZ DEFAULT now(),
                content_json TEXT,
                last_reposted_at TIMESTAMPTZ
            );

            CREATE TABLE IF NOT EXISTS post_log (
                id BIGSERIAL PRIMARY KEY,
                title TEXT,
                link TEXT,
                status TEXT,
                message TEXT,
                created_at TIMESTAMPTZ DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS conversations (
                id BIGSERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                message TEXT,
                reply TEXT,
                source TEXT,
                created_at TIMESTAMPTZ DEFAULT now()
            );

            CREATE TABLE IF NOT EXISTS member_joins (
                id BIGSERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                name TEXT,
                joined_at TIMESTAMPTZ DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_conversations_chat_user
                ON conversations (chat_id, user_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_post_log_created
                ON post_log (created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_member_joins_joined
                ON member_joins (joined_at);
        """)

        cur.execute("""
            INSERT INTO bot_settings (key, value) VALUES
                ('running', '0'), ('total_posted', '0')
            ON CONFLICT (key) DO NOTHING
        """)


def _fmt_ts(value):
    """Match the old SQLite 'YYYY-MM-DD HH:MM:SS' strings (UTC) for JSON/UI."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _row_to_plain(row: dict) -> dict:
    return {k: (_fmt_ts(v) if hasattr(v, "strftime") else v) for k, v in row.items()}


# ---------------------------------------------------------------------------
# Posted items
# ---------------------------------------------------------------------------

def is_already_posted(link: str) -> bool:
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM posted_items WHERE link = %s LIMIT 1", (link,))
        return cur.fetchone() is not None


def mark_posted(link: str, title: str, content: dict | None = None):
    """Store a posted item and increment the total-posted counter."""
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO posted_items (link, title, content_json)
            VALUES (%s, %s, %s)
            ON CONFLICT (link) DO NOTHING
            """,
            (
                link,
                title,
                json.dumps(content, ensure_ascii=False) if content is not None else None,
            ),
        )
        # Only increment when a new row was actually inserted.
        if cur.rowcount > 0:
            cur.execute(
                """
                UPDATE bot_settings
                SET value = ((CASE WHEN value ~ '^[0-9]+$' THEN value::bigint ELSE 0 END) + 1)::text
                WHERE key = 'total_posted'
                """
            )


# ---------------------------------------------------------------------------
# Post logs
# ---------------------------------------------------------------------------

def log_post(title: str, link: str, status: str, message: str = ""):
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO post_log (title, link, status, message) VALUES (%s, %s, %s, %s)",
            (title, link, status, message),
        )


def get_recent_logs(limit: int = 20):
    limit = max(1, min(int(limit), 500))
    with _cursor() as cur:
        cur.execute(
            "SELECT * FROM post_log ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        return [_row_to_plain(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Dashboard statistics
# ---------------------------------------------------------------------------

def _get_daily_post_count(cur) -> int:
    today = date.today().isoformat()
    cur.execute("SELECT value FROM bot_settings WHERE key = 'posts_today_date'")
    stored = cur.fetchone()
    if not stored or stored["value"] != today:
        return 0
    cur.execute("SELECT value FROM bot_settings WHERE key = 'posts_today_count'")
    row = cur.fetchone()
    try:
        return int(row["value"]) if row else 0
    except (TypeError, ValueError):
        return 0


def get_daily_post_count():
    with _cursor() as cur:
        return _get_daily_post_count(cur)


def get_stats():
    """Return all dashboard statistics in one transaction."""
    with _cursor() as cur:
        cur.execute("SELECT value FROM bot_settings WHERE key = 'total_posted'")
        total_row = cur.fetchone()

        cur.execute("""
            SELECT
                COUNT(*) FILTER (WHERE status = 'success') AS success,
                COUNT(*) FILTER (WHERE status = 'error')   AS errors
            FROM post_log
        """)
        counts = cur.fetchone()

        cur.execute("SELECT value FROM bot_settings WHERE key = 'running'")
        running_row = cur.fetchone()

        cur.execute("SELECT COUNT(*) AS c FROM member_joins")
        members_joined = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM conversations")
        conversations = cur.fetchone()["c"]

        try:
            total_posted = int(total_row["value"]) if total_row else 0
        except (TypeError, ValueError):
            total_posted = 0

        return {
            "total_posted": total_posted,
            "success": counts["success"],
            "errors": counts["errors"],
            "running": bool(running_row and running_row["value"] == "1"),
            "members_joined": members_joined,
            "conversations": conversations,
            "posts_today": _get_daily_post_count(cur),
        }


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def set_setting(key: str, value: str):
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (key, value),
        )


# ---------------------------------------------------------------------------
# Conversation / engagement tracking
# ---------------------------------------------------------------------------

def log_conversation(chat_id: int, user_id: int, message: str, reply: str, source: str):
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO conversations (chat_id, user_id, message, reply, source)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (chat_id, user_id, message, reply, source),
        )


def get_conversation_history(chat_id: int, user_id: int, limit: int = 6):
    """Return the last exchanges in oldest-first Anthropic-style format."""
    limit = max(1, min(int(limit), 100))
    with _cursor() as cur:
        cur.execute(
            """
            SELECT message, reply FROM conversations
            WHERE chat_id = %s AND user_id = %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (chat_id, user_id, limit),
        )
        rows = cur.fetchall()

    history = []
    for row in reversed(rows):
        history.append({"role": "user", "content": row["message"]})
        history.append({"role": "assistant", "content": row["reply"]})
    return history


def log_member_join(chat_id: int, user_id: int, name: str):
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO member_joins (chat_id, user_id, name) VALUES (%s, %s, %s)",
            (chat_id, user_id, name),
        )


def get_members_joined_count(since_days: int = 7) -> int:
    since_days = max(0, int(since_days))
    with _cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS c FROM member_joins WHERE joined_at >= now() - make_interval(days => %s)",
            (since_days,),
        )
        return cur.fetchone()["c"]


# ---------------------------------------------------------------------------
# Daily post cap / repost queue
# ---------------------------------------------------------------------------

def increment_daily_post_count():
    today = date.today().isoformat()
    with _cursor() as cur:
        # Row-lock the date key so concurrent increments don't race.
        cur.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES ('posts_today_date', %s)
            ON CONFLICT (key) DO NOTHING
            """,
            (today,),
        )
        cur.execute("SELECT value FROM bot_settings WHERE key = 'posts_today_date' FOR UPDATE")
        stored = cur.fetchone()

        if stored["value"] != today:
            cur.execute("UPDATE bot_settings SET value = %s WHERE key = 'posts_today_date'", (today,))
            cur.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES ('posts_today_count', '1')
                ON CONFLICT (key) DO UPDATE SET value = '1'
                """
            )
        else:
            cur.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES ('posts_today_count', '1')
                ON CONFLICT (key) DO UPDATE
                SET value = ((CASE WHEN bot_settings.value ~ '^[0-9]+$'
                                   THEN bot_settings.value::bigint ELSE 0 END) + 1)::text
                """
            )


def get_repost_candidate(cooldown_days: int = 14):
    """Return the oldest post eligible for reposting."""
    cooldown_days = max(0, int(cooldown_days))
    with _cursor() as cur:
        cur.execute(
            """
            SELECT * FROM posted_items
            WHERE last_reposted_at IS NULL
               OR last_reposted_at <= now() - make_interval(days => %s)
            ORDER BY COALESCE(last_reposted_at, posted_at) ASC, id ASC
            LIMIT 1
            """,
            (cooldown_days,),
        )
        row = cur.fetchone()

    if not row:
        return None

    data = dict(row)
    if data.get("content_json"):
        try:
            post = json.loads(data["content_json"])
            if isinstance(post, dict):
                post.setdefault("link", data["link"])
                post.setdefault("title", data["title"])
                return post
        except (TypeError, ValueError):
            pass

    # Older records may not have content_json.
    return {"link": data["link"], "title": data["title"]}


def mark_reposted(link: str):
    with _cursor() as cur:
        cur.execute(
            "UPDATE posted_items SET last_reposted_at = now() WHERE link = %s",
            (link,),
        )


# ---------------------------------------------------------------------------
# Efficiency / smarter helpers (additive - existing functions unchanged)
# ---------------------------------------------------------------------------

def get_setting(key: str, default=None):
    with _cursor() as cur:
        cur.execute("SELECT value FROM bot_settings WHERE key = %s", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def get_posted_links(links) -> set:
    """Batch version of is_already_posted(): one query for many links."""
    links = list(links)
    if not links:
        return set()
    with _cursor() as cur:
        cur.execute("SELECT link FROM posted_items WHERE link = ANY(%s)", (links,))
        return {r["link"] for r in cur.fetchall()}


def prune_old_data(log_days: int = 30, convo_days: int = 90):
    """Keep the free-tier DB small: drop old logs / chat history."""
    with _cursor() as cur:
        cur.execute(
            "DELETE FROM post_log WHERE created_at < now() - make_interval(days => %s)",
            (max(1, int(log_days)),),
        )
        cur.execute(
            "DELETE FROM conversations WHERE created_at < now() - make_interval(days => %s)",
            (max(1, int(convo_days)),),
        )
