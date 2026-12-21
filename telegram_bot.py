"""
telegram_bot.py — Conversational + engagement layer for the Telegram bot.

Runs alongside your existing Flask app and content-posting scheduler.
Handles:
  - Conversation: FAQ keyword match first (cheap, instant), AI fallback
    (Gemini) for anything else, with short per-user history for context.
  - Auto-welcome: greets new members when they join a group.
  - A simple start/stop lifecycle mirroring scheduler.py, so it can be
    controlled from the same dashboard.

Requires: pip install python-telegram-bot==21.* google-genai
"""

import os
import re
import time
import logging
import threading
import asyncio
import requests

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from config import (
    BOT_TOKEN,
    GEMINI_API_KEY,
    CHANNEL_USERNAMES,
    BACKEND_API_URL,
    INTERNAL_API_KEY,
)
import database as db
from content_fetcher import fetch_posts, fetch_random

logger = logging.getLogger(__name__)

# ─── Simple FAQ table — checked before falling back to AI ────────────────────
# Keep this short and specific; a keyword match on a long FAQ will
# misfire on ordinary conversation. Move anything ambiguous to the AI path.
FAQ = {
    "rules": "Here are the group rules: be respectful, no spam, stay on topic.",
    "schedule": "New posts go out daily — check /api/stats for the latest run.",
}

WELCOME_TEMPLATE = (
    "👋 Welcome, {name}! Glad to have you here.\n"
    "Check the pinned message for group rules, and feel free to jump into the conversation."
)

SYSTEM_PROMPT = (
    "You are a friendly, concise assistant for a Telegram group. "
    "Keep replies short (2-3 sentences max) and natural, like a helpful group member — "
    "not a customer support bot. The group belongs to 9janetmovies (Nigerian "
    "movies, Nollywood and series). If someone asks for a specific movie or "
    "series, tell them to use /search <title>."
)


_gemini_client = None


def _get_gemini_client(genai, types):
    """Build the Gemini client once and reuse it (was rebuilt per message)."""
    global _gemini_client
    if _gemini_client is None:
        _gemini_client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
    return _gemini_client


# Per-user cooldown so one person can't burn the free AI quota.
AI_COOLDOWN_SECONDS = float(os.environ.get("AI_COOLDOWN_SECONDS", 4))
_last_ai_call: dict = {}


# ─── Conversation handling ────────────────────────────────────────────────────

async def get_ai_reply(user_message: str, history: list[dict]) -> str:
    """Call Gemini (free tier) for a conversational reply, using recent history for context."""
    import time
    from google import genai
    from google.genai import types
    from google.genai import errors

    # "-latest" model aliases only exist on the v1beta endpoint; newer SDK
    # versions default to v1, which returns 404 for them.
    client = _get_gemini_client(genai, types)

    # Gemini's chat format uses role "model" instead of "assistant".
    gemini_history = [
        types.Content(
            role="model" if h["role"] == "assistant" else "user",
            parts=[types.Part.from_text(text=h["content"])],
        )
        for h in history
    ]

    def _call():
        chat = client.chats.create(
            # "-latest" tracks Google's current free-tier Flash model, so this
            # doesn't hard-break every time they retire a dated model name
            # (which is what happened with gemini-2.0-flash).
            model=os.environ.get("GEMINI_MODEL", "gemini-flash-latest"),
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
            history=gemini_history,
        )
        last_exc = None
        for attempt in range(3):
            try:
                response = chat.send_message(user_message)
                return response.text
            except errors.ServerError as e:
                # 503 "high demand" on the free tier is usually transient —
                # worth a couple of short retries before giving up.
                last_exc = e
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
        raise last_exc

    # The SDK call is blocking (sync HTTP under the hood) — run it off the
    # event loop thread so it doesn't stall other bot updates while waiting.
    return await asyncio.to_thread(_call)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    chat_id = update.effective_chat.id
    user = update.effective_user

    # 1. FAQ first — no API call, instant
    lowered = text.lower()
    for keyword, answer in FAQ.items():
        if re.search(rf"\b{re.escape(keyword)}\b", lowered):
            await update.message.reply_text(answer)
            await asyncio.to_thread(db.log_conversation, chat_id, user.id, text, answer, "faq")
            return

    # 2. Fall back to AI, with recent history for context
    now = time.time()
    if now - _last_ai_call.get(user.id, 0) < AI_COOLDOWN_SECONDS:
        return  # ignore rapid-fire messages instead of burning AI quota
    _last_ai_call[user.id] = now
    if len(_last_ai_call) > 5000:
        _last_ai_call.clear()

    await update.effective_chat.send_action("typing")
    history = await asyncio.to_thread(db.get_conversation_history, chat_id, user.id, 6)
    try:
        reply = await get_ai_reply(text, history)
    except Exception:
        logger.exception("AI reply failed")
        reply = "Sorry, I'm having trouble responding right now — try again in a bit."
    await update.message.reply_text(reply)
    await asyncio.to_thread(db.log_conversation, chat_id, user.id, text, reply, "ai")


# NOTE: previously pointed at the public site domain
# (https://9janetmovies.com.ng/api/search), which 404s — that domain serves
# the Next.js frontend, not the Flask backend. The frontend itself calls the
# backend via NEXT_PUBLIC_API_URL and sends an X-Internal-Key header; the bot
# needs to do the same. Set BACKEND_API_URL / INTERNAL_API_KEY in config.py
# (or the environment) to the same values used by the Next.js deployment.
SEARCH_API_URL = f"{BACKEND_API_URL}/search"


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip() if context.args else ""
    if not query:
        await update.message.reply_text(
            "Usage: /search <movie or series name>\nExample: /search toy story"
        )
        return

    def _call():
        resp = requests.get(
            SEARCH_API_URL,
            params={"q": query},
            headers={"X-Internal-Key": INTERNAL_API_KEY} if INTERNAL_API_KEY else {},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    try:
        results = await asyncio.to_thread(_call)
    except requests.RequestException:
        logger.exception("Search API request failed")
        await update.message.reply_text("Couldn't reach the search right now — try again in a bit.")
        return

    if not results:
        await update.message.reply_text(f'No results found for "{query}".')
        return

    top = results[:5]
    lines = [f'🔍 Results for "{query}":']
    buttons = []
    for r in top:
        title = r.get("title", "Untitled")
        year = r.get("year")
        kind = r.get("type", "movie")
        icon = "🎬" if kind == "movie" else "📺"
        slug = r.get("slug", "")
        year_str = f" ({year})" if year else ""
        lines.append(f"{icon} {title}{year_str}")

        if slug:
            link = f"https://9janetmovies.com.ng/{kind}/{slug}"
            buttons.append([InlineKeyboardButton(f"▶️ {title[:30]}", url=link)])

    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None
    text = "\n".join(lines)
    poster = top[0].get("poster_url")

    if poster:
        await update.message.reply_photo(photo=poster, caption=text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)


def _post_buttons(posts):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"▶️ {p['title'][:30]}", url=p["link"])] for p in posts
    ])


async def cmd_latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        posts = await asyncio.to_thread(fetch_posts, 5)
    except Exception:
        logger.exception("latest failed")
        posts = []
    if not posts:
        await update.message.reply_text("Couldn't load the latest uploads right now — try again soon.")
        return
    lines = ["🆕 Latest uploads:"] + [
        f"{'📺' if '/series/' in p['link'] else '🎬'} {p['title']}" for p in posts
    ]
    await update.message.reply_text("\n".join(lines), reply_markup=_post_buttons(posts))


async def cmd_random(update: Update, context: ContextTypes.DEFAULT_TYPE):
    post = await asyncio.to_thread(fetch_random)
    if not post:
        await update.message.reply_text("Couldn't pick one right now — try again soon.")
        return
    text = f"🎲 {post['title']}"
    markup = _post_buttons([post])
    if post.get("image"):
        try:
            await update.message.reply_photo(photo=post["image"], caption=text, reply_markup=markup)
            return
        except Exception:
            pass
    await update.message.reply_text(text, reply_markup=markup)


async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(f"➕ Join {ch}", url=f"https://t.me/{ch.lstrip('@')}")]
        for ch in CHANNEL_USERNAMES
    ]
    await update.message.reply_text(
        "📢 Never miss a new movie or series — join our channel:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(f"➕ Join {ch}", url=f"https://t.me/{ch.lstrip('@')}")]
        for ch in CHANNEL_USERNAMES
    ]
    await update.message.reply_text(
        "👋 <b>Welcome!</b> Here's what I can do:\n\n"
        "🔍 <code>/search &lt;title&gt;</code> — find a movie or series\n"
        "🆕 <code>/latest</code> — newest uploads\n"
        "🎲 <code>/random</code> — surprise me\n"
        "📢 <code>/invite</code> — grab our channel link\n"
        "💬 Or just send a message — I'll chat!",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# ─── Auto-welcome ──────────────────────────────────────────────────────────────

async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(f"➕ Join {ch}", url=f"https://t.me/{ch.lstrip('@')}")]
        for ch in CHANNEL_USERNAMES
    ]
    for member in update.message.new_chat_members:
        if member.is_bot:
            continue
        name = member.first_name or member.username or "there"
        await update.message.reply_text(
            WELCOME_TEMPLATE.format(name=name),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        await asyncio.to_thread(db.log_member_join, update.effective_chat.id, member.id, name)


# ─── Bot lifecycle (background thread, same pattern as scheduler.py) ─────────

_app: Application | None = None
_thread: threading.Thread | None = None
_lifecycle_lock = threading.Lock()


async def _register_commands(app: Application):
    """Sets the clickable command menu shown when a user taps the menu icon
    in Telegram, and shown as suggestions while typing '/'."""
    await app.bot.set_my_commands([
        BotCommand("start", "Show the welcome menu"),
        BotCommand("search", "Search for a movie or series"),
        BotCommand("latest", "See the newest uploads"),
        BotCommand("random", "Get a random pick"),
        BotCommand("invite", "Get the channel link"),
    ])


def _run():
    global _app
    _app = ApplicationBuilder().token(BOT_TOKEN).post_init(_register_commands).build()
    _app.add_handler(CommandHandler("start", cmd_start))
    _app.add_handler(CommandHandler("search", cmd_search))
    _app.add_handler(CommandHandler("invite", cmd_invite))
    _app.add_handler(CommandHandler("latest", cmd_latest))
    _app.add_handler(CommandHandler("random", cmd_random))
    _app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        # stop_signals=None: signal handlers only work on the main thread,
        # and this runs on a background thread.
        _app.run_polling(stop_signals=None, close_loop=False)
    except Exception:
        logger.exception("Telegram bot polling loop crashed")
    finally:
        # Make sure a crash or stop_running() always leaves _app cleared,
        # so is_running()/start() see an accurate state afterward instead
        # of a stale Application pointing at a dead loop.
        _app = None


def start() -> bool:
    global _thread
    with _lifecycle_lock:
        if _thread and _thread.is_alive():
            return False
        _thread = threading.Thread(target=_run, daemon=True, name="telegram-bot")
        _thread.start()
    logger.info("Telegram bot thread started")
    return True


def is_running() -> bool:
    return _thread is not None and _thread.is_alive()


def stop():
    with _lifecycle_lock:
        if _app is not None:
            _app.stop_running()
        if _thread:
            _thread.join(timeout=10)
    logger.info("Telegram bot stopped")