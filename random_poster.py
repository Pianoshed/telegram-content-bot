"""random_poster.py - posts a random "spotlight" (movie or series) at
unpredictable intervals, independent of scheduler.py. Own start/stop."""

import threading
import random

from config import RANDOM_POST_MIN_HOURS, RANDOM_POST_MAX_HOURS
from poster import post_to_channel
from content_processor import format_post
from content_fetcher import fetch_random
from database import log_post

_thread: threading.Thread | None = None
_stop_event = threading.Event()


def _post_once():
    post = fetch_random()
    if not post:
        log_post("RANDOM POST", "", "error", "No random item available from backend")
        return
    message = "🎲 <b>Random Pick!</b>\n\n" + format_post(post)
    results = post_to_channel(message, post)

    if any(r["result"].get("ok") for r in results):
        log_post(post["title"], post["link"], "success", "random spotlight")
    else:
        errors = "; ".join(
            f'{r["channel"]}: {r["result"].get("description", "Unknown error")}' for r in results
        )
        log_post(post["title"], post["link"], "error", errors or "random spotlight failed on all channels")


def _run_loop():
    while not _stop_event.is_set():
        wait_seconds = random.uniform(RANDOM_POST_MIN_HOURS, RANDOM_POST_MAX_HOURS) * 3600
        if _stop_event.wait(wait_seconds):
            break
        try:
            _post_once()
        except Exception as exc:
            log_post("RANDOM POST ERROR", "", "error", str(exc))


def start() -> bool:
    global _thread, _stop_event
    if _thread and _thread.is_alive():
        return False
    _stop_event = threading.Event()
    _thread = threading.Thread(target=_run_loop, daemon=True, name="random-poster")
    _thread.start()
    return True


def stop() -> bool:
    global _thread
    _stop_event.set()
    if _thread:
        _thread.join(timeout=5)
    return True


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()
