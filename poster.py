import re
import time
import requests
from requests.adapters import HTTPAdapter
from config import BOT_TOKEN, CHANNEL_USERNAMES
from content_processor import build_inline_keyboard

BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

_session = requests.Session()
_session.mount("https://", HTTPAdapter(pool_maxsize=10))


def _keyboard_payload(post: dict) -> dict:
    return {"inline_keyboard": build_inline_keyboard(post)}


def _safe_truncate_html(text: str, limit: int = 1024) -> str:
    """Truncate without cutting mid-tag, and close any tags left dangling."""
    if len(text) <= limit:
        return text
    truncated = text[:limit]
    last_lt, last_gt = truncated.rfind("<"), truncated.rfind(">")
    if last_lt > last_gt:
        truncated = truncated[:last_lt]
    for tag in ("a", "b"):
        opens = len(re.findall(f"<{tag}[ >]", truncated))
        closes = truncated.count(f"</{tag}>")
        if opens > closes:
            truncated += f"</{tag}>"
    return truncated


def _call(method: str, payload: dict) -> dict:
    """POST to Telegram; honours 429 retry_after once. Always returns a dict
    shaped like Telegram's ({"ok": bool, "description": ...})."""
    for attempt in range(2):
        try:
            data = _session.post(f"{BASE}/{method}", json=payload, timeout=15).json()
        except (requests.RequestException, ValueError) as e:
            return {"ok": False, "description": f"Network error: {e}"}
        if data.get("ok"):
            return data
        wait = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and wait and wait <= 30 and attempt == 0:
            time.sleep(wait + 1)
            continue
        return data
    return data


def post_to_channel(text: str, post: dict) -> list[dict]:
    """Send to every configured channel (photo if available, else text)."""
    image_url = post.get("image")
    reply_markup = _keyboard_payload(post)
    results = []
    for i, chat_id in enumerate(CHANNEL_USERNAMES):
        if i:
            time.sleep(1)  # gentle spacing between channels
        if image_url:
            result = _send_photo(chat_id, image_url, text, reply_markup)
            # Bad/unreachable poster URL? Don't lose the post - send as text.
            if not result.get("ok") and result.get("error_code") == 400:
                result = _send_message(chat_id, text, reply_markup)
        else:
            result = _send_message(chat_id, text, reply_markup)
        results.append({"channel": chat_id, "result": result})
    return results


def _send_message(chat_id: str, text: str, reply_markup: dict) -> dict:
    return _call("sendMessage", {
        "chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML",
        "disable_web_page_preview": False, "reply_markup": reply_markup,
    })


def _send_photo(chat_id: str, photo_url: str, caption: str, reply_markup: dict) -> dict:
    return _call("sendPhoto", {
        "chat_id": chat_id, "photo": photo_url,
        "caption": _safe_truncate_html(caption, 1024),
        "parse_mode": "HTML", "reply_markup": reply_markup,
    })


def test_connection() -> dict:
    """Verify bot token is valid."""
    return _session.get(f"{BASE}/getMe", timeout=10).json()
