import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")

_default_channels = "@naijanetmovies,@naijanetmovies1,@naijanetmovies2"
CHANNEL_USERNAMES = [
    c.strip() for c in os.environ.get("CHANNEL_USERNAMES", _default_channels).split(",") if c.strip()
]

RSS_URL = os.environ.get("RSS_URL", "https://9janetmovies.com.ng/rss")
POST_INTERVAL = 3600
POSTS_PER_CYCLE = 50
# Supabase Postgres connection string (use the Session pooler URI on Render).
DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", 5))
SECRET_KEY = os.environ.get("SECRET_KEY", "change-this-secret")
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "my-key")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
DAILY_POST_CAP = int(os.environ.get("DAILY_POST_CAP", 50))
REPOST_COOLDOWN_DAYS = int(os.environ.get("REPOST_COOLDOWN_DAYS", 14))
RANDOM_POST_MIN_HOURS = float(os.environ.get("RANDOM_POST_MIN_HOURS", 2))
RANDOM_POST_MAX_HOURS = float(os.environ.get("RANDOM_POST_MAX_HOURS", 6))


BACKEND_API_URL = os.environ.get("BACKEND_API_URL", "http://127.0.0.1:5000/api")
INTERNAL_API_KEY = os.environ.get("INTERNAL_API_KEY", "")