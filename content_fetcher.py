import itertools
import requests
from config import BACKEND_API_URL, INTERNAL_API_KEY, POSTS_PER_CYCLE

SITE_URL = "https://www.9janetmovies.com.ng"
MAX_PAGES_PER_SOURCE = 30  # safety cap when scanning deep for unposted items

# (name, api path, JSON key holding the list, url kind on site, extra params)
# If your series endpoint differs, change "series" path / key here.
SOURCES = [
    ("movies",    "movies", "movies", "movie",  {}),
    ("nollywood", "movies", "movies", "movie",  {"genre": "Nollywood"}),
    ("series",    "series", "series", "series", {}),
]


def _headers():
    return {"X-Internal-Key": INTERNAL_API_KEY} if INTERNAL_API_KEY else {}


def _to_post(item: dict, kind: str):
    slug = item.get("slug")
    if not slug:
        return None
    genre = item.get("genre")
    return {
        "title": item.get("title") or "Untitled",
        "content": (item.get("description") or "Now on 9janetmovies.")[:300],
        "link": f"{SITE_URL}/{kind}/{slug}",
        "image": item.get("poster_url"),
        "tags": [genre] if genre else [],
    }


def _iter_source(path, key, kind, params):
    """Lazily walk every page of one source. A failing source just ends
    (so one broken endpoint doesn't kill the others)."""
    url = f"{BACKEND_API_URL.rstrip('/')}/{path}"
    page = 1
    while page <= MAX_PAGES_PER_SOURCE:
        try:
            resp = requests.get(url, params={**params, "page": page},
                                headers=_headers(), timeout=20)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[fetcher] {path} {params} page {page} failed: {e}")
            return
        items = data.get(key) or []
        if not items:
            return
        for item in items:
            p = _to_post(item, kind)
            if p:
                yield p
        if page >= data.get("pages", 1):
            return
        page += 1


def iter_posts():
    """Round-robin across movies / Nollywood / series, de-duplicated by link,
    so every category gets a turn instead of only the newest movies."""
    gens = [_iter_source(p, k, kd, pr) for _, p, k, kd, pr in SOURCES]
    seen = set()
    for batch in itertools.zip_longest(*gens):
        for post in batch:
            if post and post["link"] not in seen:
                seen.add(post["link"])
                yield post


def fetch_posts(limit: int = None) -> list[dict]:
    count = limit or POSTS_PER_CYCLE
    return list(itertools.islice(iter_posts(), count))
