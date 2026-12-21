import logging
import random
import threading
from datetime import date

from config import DAILY_POST_CAP, REPOST_COOLDOWN_DAYS
from content_fetcher import iter_category, CATEGORY_ORDER
from content_processor import format_post
from poster import post_to_channel
from database import (
    get_posted_links,
    mark_posted,
    log_post,
    set_setting,
    get_setting,
    get_daily_post_count,
    increment_daily_post_count,
    get_repost_candidate,
    mark_reposted,
    prune_old_data,
)

log = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop_event = threading.Event()

# Spread the daily cap evenly across 24h instead of bursting.
POST_SPACING_SECONDS = 86400 / DAILY_POST_CAP
CHUNK = 20  # items checked against the DB per query


def _handle_results(post: dict, results: list[dict], is_repost: bool = False):
    """Process per-channel results, mark posted if any succeeded, log each."""
    any_success = False
    errors = []

    for r in results:
        res = r["result"]
        if res.get("ok"):
            any_success = True
        else:
            errors.append(f"{r['channel']}: {res.get('description', 'Unknown error')}")

    if any_success:
        if is_repost:
            mark_reposted(post["link"])
            log_post(post["title"], post["link"], "success", "repost")
        else:
            mark_posted(post["link"], post["title"], post)
            log_post(post["title"], post["link"], "success")
        increment_daily_post_count()
        for err in errors:
            log_post(post["title"], post["link"], "error", err)
    else:
        log_post(post["title"], post["link"], "error", "; ".join(errors) or "Unknown error")

    return any_success


def _pick_unposted(chunk):
    seen = get_posted_links([p["link"] for p in chunk])
    for p in chunk:
        if p["link"] not in seen:
            return p
    return None


def _first_unposted(category: str):
    """Walk a category newest-first; one DB query per CHUNK items."""
    chunk = []
    for post in iter_category(category):
        chunk.append(post)
        if len(chunk) >= CHUNK:
            hit = _pick_unposted(chunk)
            if hit:
                return hit
            chunk = []
    return _pick_unposted(chunk) if chunk else None


def _category_rotation():
    """Categories ordered so the one AFTER the last-posted comes first."""
    last = get_setting("last_category")
    if last in CATEGORY_ORDER:
        i = CATEGORY_ORDER.index(last) + 1
        return CATEGORY_ORDER[i:] + CATEGORY_ORDER[:i]
    return list(CATEGORY_ORDER)


def _next_item():
    """Fresh content first, rotating movies -> Nollywood -> series so every
    category gets airtime; fall back to a repost so the channel stays active."""
    for cat in _category_rotation():
        post = _first_unposted(cat)
        if post:
            set_setting("last_category", cat)
            return post, False

    candidate = get_repost_candidate(REPOST_COOLDOWN_DAYS)
    if candidate:
        return candidate, True
    return None, False


def _run_loop():
    set_setting("running", "1")
    failures = 0
    last_prune = None
    while not _stop_event.is_set():
        wait = POST_SPACING_SECONDS * random.uniform(0.9, 1.1)  # natural jitter
        try:
            if date.today() != last_prune:
                prune_old_data()
                last_prune = date.today()

            if get_daily_post_count() >= DAILY_POST_CAP:
                _stop_event.wait(3600)
                continue

            post, is_repost = _next_item()
            if post:
                ok = _handle_results(post, post_to_channel(format_post(post), post), is_repost=is_repost)
                failures = 0 if ok else failures + 1
            else:
                log_post("SCHEDULER", "", "error",
                         "Nothing to post: no new content and no repost candidates available")

        except Exception as exc:
            failures += 1
            log.exception("scheduler loop error")
            try:
                log_post("SCHEDULER ERROR", "", "error", str(exc))
            except Exception:
                pass

        if failures:  # back off after failures instead of waiting a full slot
            wait = min(wait, 300 * 2 ** min(failures - 1, 4))
        _stop_event.wait(wait)

    set_setting("running", "0")


def start():
    global _thread, _stop_event
    if _thread and _thread.is_alive():
        return False
    _stop_event = threading.Event()
    _thread = threading.Thread(target=_run_loop, daemon=True, name="bot-scheduler")
    _thread.start()
    return True


def stop():
    global _thread
    _stop_event.set()
    if _thread:
        _thread.join(timeout=5)
    set_setting("running", "0")
    return True


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()


def post_now() -> dict:
    """Manually trigger one post right now (bypasses cap and spacing)."""
    def _once():
        try:
            post, is_repost = _next_item()
            if not post:
                log_post("MANUAL POST", "", "error", "Nothing available to post")
                return
            _handle_results(post, post_to_channel(format_post(post), post), is_repost=is_repost)
        except Exception as e:
            log_post("MANUAL POST ERROR", "", "error", str(e))

    threading.Thread(target=_once, daemon=True).start()
    return {"started": True}
