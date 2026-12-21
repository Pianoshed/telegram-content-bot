"""Fetches postable content (movies, Nollywood, series) from the backend API.

Efficiency: one pooled HTTP session with retries, short in-memory page cache,
lazy page walking (stops as soon as the caller has what it needs), and a
circuit-breaker so a missing endpoint isn't hammered every cycle.
"""
import itertools
import logging
import os
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import BACKEND_API_URL, INTERNAL_API_KEY, POSTS_PER_CYCLE

log = logging.getLogger(__name__)

SITE_URL = "https://www.9janetmovies.com.ng"
MAX_PAGES_PER_SOURCE = int(os.environ.get("MAX_PAGES_PER_SOURCE", 30))
CACHE_TTL = int(os.environ.get("FETCH_CACHE_TTL", 900))      # deeper pages
FRESH_TTL = int(os.environ.get("FETCH_FRESH_TTL", 300))      # page 1 (new uploads)

# name -> (api path, list key, url kind on site, extra params)
# If your series endpoint differs, change the "series" entry.
CATEGORIES = {
    "movies":    ("movies", "movies", "movie",  {}),
    "nollywood": ("movies", "movies", "movie",  {"genre": "Nollywood"}),
    "series":    ("series", "series", "series", {}),
}
CATEGORY_ORDER = list(CATEGORIES)

_session = requests.Session()
_session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=2, backoff_factor=0.6, status_forcelist=(502, 503, 504),
    allowed_methods=("GET",)), pool_maxsize=10))
_session.mount("http://", _session.get_adapter("https://"))

_cache: dict = {}
_disabled_until: dict = {}


def _headers():
    return {"X-Internal-Key": INTERNAL_API_KEY} if INTERNAL_API_KEY else {}


def _url(path):
    return f"{BACKEND_API_URL.rstrip('/')}/{path}"


def _extract_items(data, key):
    if isinstance(data, list):
        return data
    for k in (key, "results", "items", "data"):
        v = data.get(k)
        if isinstance(v, list):
            return v
    return []


def _get_json(path, params, page):
    ck = (path, tuple(sorted(params.items())), page)
    now = time.time()
    hit = _cache.get(ck)
    if hit and now - hit[0] < (FRESH_TTL if page == 1 else CACHE_TTL):
        return hit[1]
    resp = _session.get(_url(path), params={**params, "page": page},
                        headers=_headers(), timeout=20)
    if resp.status_code == 404:
        _disabled_until[path] = now + 3600
        log.warning("[fetcher] /%s returned 404 - skipping it for 1h", path)
        return None
    resp.raise_for_status()
    data = resp.json()
    if len(_cache) > 300:
        _cache.clear()
    _cache[ck] = (now, data)
    return data


def to_post(item: dict, kind: str, category: str = ""):
    slug = item.get("slug")
    if not slug:
        return None
    genre = item.get("genre")
    tags = [genre] if genre else []
    if kind == "series" and "Series" not in tags:
        tags.append("Series")
    if category == "nollywood" and not any("nollywood" in t.lower() for t in tags):
        tags.append("Nollywood")
    return {
        "title": item.get("title") or "Untitled",
        "content": (item.get("description") or "Now on 9janetmovies.")[:300],
        "link": f"{SITE_URL}/{kind}/{slug}",
        "image": item.get("poster_url"),
        "tags": tags,
        "category": category,
    }


def iter_category(name: str):
    """Lazily yield posts of one category, newest first, page by page."""
    path, key, kind, params = CATEGORIES[name]
    if _disabled_until.get(path, 0) > time.time():
        return
    page = 1
    while page <= MAX_PAGES_PER_SOURCE:
        try:
            data = _get_json(path, params, page)
        except Exception as e:
            log.warning("[fetcher] %s page %s failed: %s", name, page, e)
            return
        if data is None:
            return
        items = _extract_items(data, key)
        if not items:
            return
        for item in items:
            p = to_post(item, kind, name)
            if p:
                yield p
        pages = data.get("pages", 1) if isinstance(data, dict) else 1
        if page >= pages:
            return
        page += 1


def iter_posts():
    """Round-robin across categories, de-duplicated by link."""
    gens = [iter_category(n) for n in CATEGORY_ORDER]
    seen = set()
    for batch in itertools.zip_longest(*gens):
        for post in batch:
            if post and post["link"] not in seen:
                seen.add(post["link"])
                yield post


def fetch_posts(limit: int = None) -> list[dict]:
    return list(itertools.islice(iter_posts(), limit or POSTS_PER_CYCLE))


def fetch_random(series_chance: float = 0.3):
    """One random post (series with some probability, else movie)."""
    import random
    order = ["series", "movies"] if random.random() < series_chance else ["movies"]
    for name in order:
        path, key, kind, _ = CATEGORIES[name]
        if _disabled_until.get(path, 0) > time.time():
            continue
        try:
            resp = _session.get(_url(f"{path}/random"), headers=_headers(), timeout=12)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get(key), dict):
                data = data[key]
            p = to_post(data, kind, name)
            if p:
                return p
        except Exception as e:
            log.warning("[fetcher] random %s failed: %s", name, e)
    return None
