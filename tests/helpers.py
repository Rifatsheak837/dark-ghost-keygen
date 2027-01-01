# tests/helpers.py
import os, time
for k, v in {
    "SECRET_KEY": "test-secret", "GATE_SLUG": "testgate", "COOKIE_SECURE": "0",
    "CF_TURNSTILE_SITE_KEY": "1x00000000000000000000AA",
    "CF_TURNSTILE_SECRET": "1x0000000000000000000000000000000AA",
    "GATE_MIN_SECONDS": "0", "TG_MIN_CONFIRM_SECONDS": "0",
    "SHRTFLY_LINK": "https://shrtslug.biz/9bddm",
    "SHRINKME_LINK": "https://shrinki.cc/darkghost",
    "VPLINK_LINK": "https://vplink.in/oQAVic",
    "AROLINKS_LINK": "https://arolinks.com/b6DM",
    "SWAP_SHRINKME_VPLINK": "0",
    "SITE_MAINTENANCE": "0",
}.items():
    os.environ.setdefault(k, v)
import app as dg  # noqa: E402
from store import MemoryStore  # noqa: E402,F401


def make_human(client, ip="127.0.0.1"):
    """Mark a test client's session as Turnstile-verified (as /api/human does)."""
    with client.session_transaction() as s:
        s["human_until"] = int(time.time()) + 3600
        s["human_ip"] = ip
