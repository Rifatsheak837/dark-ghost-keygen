# tests/helpers.py
import os
for k, v in {
    "SECRET_KEY": "test-secret", "GATE_SLUG": "testgate", "COOKIE_SECURE": "0",
    "CF_TURNSTILE_SITE_KEY": "1x00000000000000000000AA",
    "CF_TURNSTILE_SECRET": "1x0000000000000000000000000000000AA",
    "GATE_MIN_SECONDS": "0", "SHRTFLY_LINK": "https://shrtslug.biz/9bddm",
    "SHRINKME_LINK": "https://shrinki.cc/darkghost",
    "GPLINKS_LINK": "https://gplinks.co/Darkghost",
    "VPLINK_LINK": "https://vplink.in/oQAVic",
}.items():
    os.environ.setdefault(k, v)
import app as dg  # noqa: E402
from store import MemoryStore  # noqa: E402,F401
