import requests
from config import BACKEND_API_URL, INTERNAL_API_KEY, POSTS_PER_CYCLE

SITE_URL = "https://www.9janetmovies.com.ng"


def fetch_posts(limit: int = None) -> list[dict]:
    count = limit or POSTS_PER_CYCLE
    url = f"{BACKEND_API_URL.rstrip('/')}/movies"
    headers = {"X-Internal-Key": INTERNAL_API_KEY} if INTERNAL_API_KEY else {}

    posts = []
    page = 1

    while len(posts) < count:
        resp = requests.get(url, params={"page": page}, headers=headers, timeout=20)
        resp.raise_for_status()
        data = resp.json()

        for movie in data.get("movies", []):
            slug = movie.get("slug")
            if not slug:
                continue

            genre = movie.get("genre")
            posts.append({
                "title": movie.get("title") or "Untitled",
                "content": (movie.get("description") or "Now on 9janetmovies.")[:300],
                "link": f"{SITE_URL}/movie/{slug}",
                "image": movie.get("poster_url"),
                "tags": [genre] if genre else [],
            })

        if page >= data.get("pages", 1):
            break
        page += 1

    return posts[:count]