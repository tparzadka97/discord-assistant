"""One-time YouTube sign-in. Opens your browser; saves a read-only token to data/youtube_token.json.

Usage: .venv/bin/python scripts/youtube_auth.py
Requires client_secret.json (OAuth "Desktop app" client) in the project root.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import youtube  # noqa: E402

if not youtube.CLIENT_SECRET_PATH.exists():
    sys.exit(f"Put your OAuth client file at {youtube.CLIENT_SECRET_PATH} first (see README, step 3).")
youtube.run_oauth_flow()
subs = youtube.fetch_subscriptions()
print(f"Authorized. Found {len(subs)} subscriptions, e.g.: {', '.join(s['title'] for s in subs[:5])}")
