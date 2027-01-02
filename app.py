"""DARK GHOST - access key generator (server).

Flow
----
1. A visitor lands on ``/``. The server sets a hidden device cookie and shows
   the start screen.
2. "Continue" calls ``POST /api/start``. The server creates a hidden per-user
   token and releases the ShrtFly ad link.
3. The visitor watches the ad step and lands on an unlisted gateway path that is
   never shown in the UI.
4. The gateway rejects direct navigation (``Sec-Fetch-Site: none``), requires the
   hidden token, checks the return was not suspiciously fast, and credits one
   DG Coin to the visitor's season (once per sponsor). It redirects to ``/`` so
   the address bar stays normal.
5. ``/`` shows the coin success view. The visitor spends coins on ``/buy`` (the
   coin shop; ``/manage`` redirects there) with ``POST /api/buy``, the only place
   a key is minted.

All key material, signing, rate limiting and expiry live here on the server.
The browser never receives a secret and can never mint a key locally.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request

from flask import Flask, abort, jsonify, redirect, render_template, request, session

from firebase_db import Firebase, FirebaseError
from reaction import reaction_bp
from security import client_ip, new_key
from store import get_store
import telegram_bot
from wallet import Wallet

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("darkghost")

app = Flask(__name__)
app.register_blueprint(reaction_bp)


def _int_env(name, default):
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
SECRET_KEY = (os.environ.get("SECRET_KEY") or "").strip() or secrets.token_hex(32)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(os.environ.get("COOKIE_SECURE", "1") != "0"),
    PERMANENT_SESSION_LIFETIME=_int_env("SESSION_DAYS", 30) * 86400,
    MAX_CONTENT_LENGTH=32 * 1024,
)

BRAND_NAME = os.environ.get("BRAND_NAME", "DARK GHOST")
BRAND_TELEGRAM = os.environ.get("BRAND_TELEGRAM", "https://t.me/darkff62")
# Website switch: normal mode by default. Set SITE_MAINTENANCE=1 to show the
# maintenance page that points users to the Telegram bot.
SITE_MAINTENANCE = (os.environ.get("SITE_MAINTENANCE") or "0").strip().lower() in ("1", "true", "yes")

CHALLENGE_TTL_SECONDS = _int_env("CHALLENGE_TTL_SECONDS", 1800)
MIN_CONFIRM_SECONDS = _int_env("GATE_MIN_SECONDS", 30)  # return must take >= 30s
# Secret /skip links (used when a provider is down). Set SKIP_ENABLED=0 to
# reject them and ignore any stored skip.
SKIP_ENABLED = (os.environ.get("SKIP_ENABLED") or "1").strip().lower() not in ("0", "false", "no")
# A skip request is valid for this many seconds, then the visitor falls back to
# the normal first provider (ShrinkMe).
SKIP_TTL_SECONDS = _int_env("SKIP_TTL_SECONDS", 60)
# Hourly swap of ShrinkMe and VPLink: the first sponsor slot alternates every
# hour on server time. Set SWAP_SHRINKME_VPLINK=0 to turn it off.
SWAP_SHRINKME_VPLINK = (os.environ.get("SWAP_SHRINKME_VPLINK") or "1").strip().lower() not in ("0", "false", "no")
# A season (the coin balance) and a purchased key's "Your keys" display window.
SEASON_TTL_SECONDS = _int_env("SEASON_TTL_SECONDS", 900)
MANAGED_KEY_TTL_SECONDS = _int_env("MANAGED_KEY_TTL_SECONDS", 900)
# Purchasable key durations: plan -> (hours, coin cost). Fixed in code, so the
# server always derives the cost itself and never trusts the client.
KEY_TIERS = {"2h": (2, 1), "12h": (12, 2), "24h": (24, 3)}

ADMIN_TOKEN = (os.environ.get("ADMIN_TOKEN") or "").strip()
SHRTFLY_API_KEY = (os.environ.get("SHRTFLY_API_KEY") or "").strip()
SHRTFLY_STATIC_URL = (os.environ.get("SHRTFLY_LINK") or "https://shrtslug.biz/9bddm").strip()
# Shared ad links. They are offered in rotation, so each "Continue" sends the
# visitor to the next platform and traffic is split across all of them.
SHRINKME_LINK = (os.environ.get("SHRINKME_LINK") or "https://shrinki.cc/darkghost").strip()
VPLINK_LINK = (os.environ.get("VPLINK_LINK") or "https://vplink.in/oQAVic").strip()
AROLINKS_LINK = (os.environ.get("AROLINKS_LINK") or "https://arolinks.com/b6DM").strip()
BUY_TELEGRAM = (os.environ.get("BUY_TELEGRAM") or "https://t.me/dark_leader65").strip()
TELEGRAM_BOT_URL = (os.environ.get("TELEGRAM_BOT_URL") or "https://t.me/Dark_Ghost_Key_bot").strip()
TURNSTILE_SITE_KEY = (os.environ.get("CF_TURNSTILE_SITE_KEY") or "0x4AAAAAAGlvVkLmB0Z22O16").strip()
TURNSTILE_SECRET_KEY = (os.environ.get("CF_TURNSTILE_SECRET") or "").strip()
# Tokens are bound to this action, so a token minted for anything else is
# rejected even if it was solved on our site key.
TURNSTILE_ACTION = "dg-verify"
TURNSTILE_VERIFY_URL = (
    os.environ.get("CF_TURNSTILE_VERIFY_URL") or "https://challenges.cloudflare.com/turnstile/v0/siteverify"
).strip()
TURNSTILE_REQUIRED = bool(TURNSTILE_SITE_KEY)
# Public Cloudflare test secrets never reach production; they return dummy
# tokens, so the action/hostname fields are not present for them.
TURNSTILE_TEST_SECRETS = {
    "1x0000000000000000000000000000000AA",
    "2x0000000000000000000000000000000AA",
    "3x0000000000000000000000000000000AA",
}
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or "").strip()

# Random, unlisted path the ad link returns to. It is never rendered in the UI.
# Set GATE_SLUG in the environment so it is stable across restarts.
GATE_SLUG = (os.environ.get("GATE_SLUG") or "").strip()
if not GATE_SLUG:
    GATE_SLUG = secrets.token_hex(12)
    log.warning("GATE_SLUG not set; using a per-process value")

store = get_store()
firebase = Firebase()
wallet = Wallet(firebase)

# A Telegram task link and challenge live for 15 minutes (not 30).
TG_TASK_TTL_SECONDS = _int_env("TG_TASK_TTL_SECONDS", 900)
# Telegram task returns can be fast (short ad timers); keep a short anti-skip
# minimum separate from the stricter website minimum.
TG_MIN_CONFIRM_SECONDS = _int_env("TG_MIN_CONFIRM_SECONDS", 8)


def is_tg_device(device):
    return isinstance(device, str) and device.startswith("tg:")


def tg_id_of(device):
    return device[3:] if is_tg_device(device) else None


@app.after_request
def harden(resp):
    """No caching of keys/pages, long cache for versioned assets, and browser
    protections that do not depend on the UI."""
    if request.path.startswith("/static/"):
        # Every asset URL carries ?v=, so a year of caching is safe and keeps
        # repeat visits from touching the server.
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://challenges.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self' https://challenges.cloudflare.com; "
        "frame-src https://challenges.cloudflare.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    if request.is_secure or (request.headers.get("X-Forwarded-Proto") or "").lower() == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


# A cheap first line of defence: cap requests per IP per minute so a flood from
# one connection cannot occupy the worker threads needed by everyone else.
REQ_LIMIT = _int_env("REQ_LIMIT_PER_MIN", 600)
_req_lock = threading.Lock()
_req_hits = {}
_last_req_prune = 0.0


def request_allowed(ip, now):
    global _last_req_prune
    with _req_lock:
        if now - _last_req_prune > 300:
            cutoff = now - 120
            for key in [k for k, v in _req_hits.items() if v[0] < cutoff]:
                _req_hits.pop(key, None)
            _last_req_prune = now
        start, count = _req_hits.get(ip, (now, 0))
        if now - start >= 60:
            start, count = now, 0
        count += 1
        _req_hits[ip] = (start, count)
        return count <= REQ_LIMIT


@app.before_request
def throttle():
    path = request.path
    if path.startswith("/static/") or path.startswith("/react/") or path in ("/health", "/robots.txt"):
        return None
    if request_allowed(client_ip(request), now_ts()):
        return None
    if path.startswith("/api/"):
        return jsonify({"ok": False, "error": "rate", "retry_after": 30}), 429
    return app.response_class(
        "Too many requests\n",
        status=429,
        mimetype="text/plain",
        headers={"Retry-After": "30"},
    )


# Device resets are more sensitive, so they get their own hourly cap per IP.
RESET_LIMIT_PER_HOUR = _int_env("RESET_LIMIT_PER_HOUR", 10)
# A single key may only be moved to a new device a few times in its life.
KEY_RESET_LIMIT = _int_env("KEY_RESET_LIMIT", 3)
# Background upkeep cadence: sweep in-memory stores and retire expired keys
# even when the site is idle, so nothing piles up and the worker stays light.
MAINTENANCE_SECONDS = _int_env("MAINTENANCE_INTERVAL_SECONDS", 3 * 3600)
MAINTENANCE_ENABLED = (os.environ.get("MAINTENANCE_ENABLED") or "1").strip().lower() not in ("0", "false", "no")
_reset_lock = threading.Lock()
_reset_hits = {}


def reset_allowed(ip, now):
    with _reset_lock:
        start, count = _reset_hits.get(ip, (now, 0))
        if now - start >= 3600:
            start, count = now, 0
        count += 1
        _reset_hits[ip] = (start, count)
        return count <= RESET_LIMIT_PER_HOUR


_cleanup_lock = threading.Lock()
_last_cleanup = 0.0
_fb_cleanup_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def now_ts():
    return int(time.time())


def firebase_cleanup(now):
    """Expire Firebase keys in the background so requests stay fast."""
    if not firebase.enabled or not _fb_cleanup_lock.acquire(blocking=False):
        return

    def run():
        try:
            removed = firebase.cleanup(now)
            if removed:
                log.info("expired %s firebase key(s)", removed)
        except FirebaseError:
            log.warning("firebase cleanup failed")
        finally:
            _fb_cleanup_lock.release()

    threading.Thread(target=run, daemon=True).start()


def maybe_cleanup(now=None):
    """Delete expired keys/challenges at most once a minute."""
    global _last_cleanup
    now = now or now_ts()
    with _cleanup_lock:
        if now - _last_cleanup < 60:
            return
        _last_cleanup = now
    try:
        store.keys_expired_delete(now)
        store.challenges_expired_delete(now)
        store.rate_prune(now)
        store.click_prune(now)
        store.season_prune(now)
        store.managed_prune(now)
        wallet.prune_links(now)
        wallet.prune_pending(now)
    except Exception:  # noqa: BLE001 - cleanup must never break a request
        log.exception("cleanup failed")
    with _reset_lock:
        cutoff = now - 7200
        for ip_key in [k for k, v in _reset_hits.items() if v[0] < cutoff]:
            _reset_hits.pop(ip_key, None)
    firebase_cleanup(now)


# --------------------------------------------------------------------------- #
# periodic upkeep — runs on a fixed schedule even when the site is idle
# --------------------------------------------------------------------------- #
_maintenance_lock = threading.Lock()
_maintenance_started = False


def run_maintenance(now=None):
    """Sweep the in-memory stores and retire expired Firebase keys once.

    Everything here is bounded work: delete expired rows/maps, drop stale
    per-IP counters, then let Firebase retire expired keys and reset counters
    in batched writes. Keeps memory and the database from creeping up.
    """
    now = now or now_ts()
    try:
        store.keys_expired_delete(now)
        store.challenges_expired_delete(now)
        store.rate_prune(now)
        store.click_prune(now)
        store.season_prune(now)
        store.managed_prune(now)
    except Exception:  # noqa: BLE001 - upkeep must never break the process
        log.exception("store maintenance failed")
    try:
        removed_pending = wallet.prune_pending(now)
        if removed_pending:
            log.info("maintenance: cleared %s stale pending referral(s)", removed_pending)
    except Exception:  # noqa: BLE001 - upkeep must never break the process
        log.exception("wallet maintenance failed")
    with _reset_lock:
        cutoff = now - 7200
        for ip_key in [k for k, v in _reset_hits.items() if v[0] < cutoff]:
            _reset_hits.pop(ip_key, None)
    with _req_lock:
        cutoff = now - 120
        for ip_key in [k for k, v in _req_hits.items() if v[0] < cutoff]:
            _req_hits.pop(ip_key, None)
    if firebase.enabled:
        try:
            removed = firebase.cleanup(now)
            log.info("maintenance: retired %s expired key(s)", removed)
        except FirebaseError:
            log.warning("maintenance: firebase cleanup failed")


def _maintenance_loop():
    while True:
        time.sleep(max(60, MAINTENANCE_SECONDS))
        try:
            run_maintenance()
        except Exception:  # noqa: BLE001 - the loop must never die
            log.exception("maintenance run failed")


def ensure_maintenance_started():
    """Start the upkeep thread once, on the first request after fork."""
    global _maintenance_started
    if _maintenance_started or not MAINTENANCE_ENABLED:
        return
    with _maintenance_lock:
        if _maintenance_started:
            return
        _maintenance_started = True
        threading.Thread(target=_maintenance_loop, name="dg-maintenance", daemon=True).start()
        log.info("maintenance thread started (every %ss)", MAINTENANCE_SECONDS)


@app.before_request
def site_maintenance():
    if not SITE_MAINTENANCE:
        return None
    path = request.path
    allowed = (
        path in ("/health", "/robots.txt", "/favicon.ico", "/api/verify", "/stats")
        or path.startswith("/static/")
        or path.startswith("/tg/")      # bot webhook, task links and legacy links
        or path.startswith("/g/")       # sponsor return gateway
        or path.startswith("/react/")   # channel reactions
    )
    if allowed:
        return None
    if path.startswith("/api/") or request.method != "GET":
        return jsonify({"ok": False, "error": "maintenance"}), 503
    return render_template(
        "maintenance.html",
        bot_url=TELEGRAM_BOT_URL,
        brand_telegram=BRAND_TELEGRAM,
    ), 503


@app.before_request
def _kick_maintenance():
    ensure_maintenance_started()


# Every page is served behind the Cloudflare Turnstile check until the visitor
# is verified for this IP. The ad gateway, the JSON API and static files are the
# only exceptions, so a deep link like /reset or /manage cannot be opened without
# first clearing the check.
GATE_EXEMPT = ("/health", "/robots.txt", "/favicon.ico")


@app.before_request
def turnstile_gate():
    if request.method != "GET":
        return None
    path = request.path
    if (path in GATE_EXEMPT or path.startswith("/static/")
            or path.startswith("/g/") or path.startswith("/api/")
            or path.startswith("/skip") or path.startswith("/tg/")
            or path.startswith("/react/")):
        return None
    if not TURNSTILE_SITE_KEY:
        return None
    now = now_ts()
    if client_human(client_ip(request), now):
        return None
    return render_template("check.html", boot=build_boot("check", now)), 200


def get_device():
    """Return this browser's hidden website device id, creating it if needed.

    Bot task challenges carry their own ``tg:<id>`` device inside the challenge
    record, so an old Telegram session cookie can never turn a website visit
    into a bot return.
    """
    device = session.get("d")
    if not device:
        device = secrets.token_hex(16)
        session["d"] = device
        session.permanent = True
    return device


def external_base():
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip("/")
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host") or request.host
    return "%s://%s" % (proto, host)


_ad_link_lock = threading.Lock()
_ad_link_turn = 0


def ad_links(now=None):
    """Every configured shared ad link in rotation order.

    ShrinkMe is always first. Vplink and Arolinks swap the second/third slots
    every hour on server time.
    """
    if now is None:
        now = int(time.time())
    second = (VPLINK_LINK, "vplink")
    third = (AROLINKS_LINK, "arolinks")
    if (int(now) // 3600) % 2 == 1:
        second, third = third, second
    order = [
        (SHRINKME_LINK, "shrinkme"),
        second,
        third,
    ]
    return [(url, name) for url, name in order if url]


def ads_ready():
    """True when at least one ad step is available."""
    return bool(ad_links() or SHRTFLY_API_KEY)


def next_ad_link(providers_done, skip=0, now=None):
    """Return the next shared ad link the season has not earned yet.

    Per-season selection: offer the first configured link whose provider is not
    in ``providers_done``, so one visitor completes all three sponsors one by one
    instead of landing on a repeat. ``skip`` drops the first N providers for this
    session (the secret /skip links used when a provider is down). When all are
    done (or there is no season yet) fall back to the old global-counter
    rotation, so every "Continue" still moves.
    """
    global _ad_link_turn
    links = ad_links(now)
    if not links:
        return None, None
    try:
        skip = int(skip or 0)
    except (TypeError, ValueError):
        skip = 0
    # Never skip past the last provider.
    skip = max(0, min(skip, len(links) - 1))
    links = links[skip:]
    done = providers_done or ()
    for url, name in links:
        if name not in done:
            return url, name
    with _ad_link_lock:
        url, name = links[_ad_link_turn % len(links)]
        _ad_link_turn += 1
    return url, name


def shrtfly_shorten(destination):
    """Ask ShrtFly for a unique ad shortlink to ``destination``.

    Returns (url, None) on success or (None, reason) on failure.
    """
    if not SHRTFLY_API_KEY:
        return None, "no api key"

    def call(alias):
        params = {"api": SHRTFLY_API_KEY, "url": destination, "type": "1", "format": "json"}
        if alias:
            params["alias"] = alias
        url = "https://shrtfly.com/api?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "DarkGhost/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read().decode("utf-8", "replace")

    raw = None
    last = "request failed"
    for alias in ("dg" + secrets.token_hex(5), None):  # retry without alias if taken
        try:
            raw = call(alias)
        except Exception as exc:  # noqa: BLE001 - network problem
            last = "request failed: %s" % exc
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            last = "bad response: %s" % raw[:140]
            continue
        if str(data.get("status", "")).lower() == "error":
            last = str(data.get("result", "shortener error"))
            continue
        result = data.get("result") or {}
        short = result.get("shorten_url") if isinstance(result, dict) else result
        if short:
            return short, None
        last = "no url: %s" % raw[:140]
    return None, last


# Host -> provider name. This is both the allowlist and the attribution map: a
# return is accepted only from a host listed here, and the mapped name is the
# sponsor the completion is credited to (so the same season is paid once per
# provider). This is the single source of truth for host -> provider.
PROVIDER_HOSTS = {
    "shrtfly.com": "shrtfly", "shrtslug.biz": "shrtfly", "stfly.me": "shrtfly",
    "shrtfly.net": "shrtfly", "napmap.net": "shrtfly",
    "shrinkme.io": "shrinkme", "shrinki.cc": "shrinkme", "shrinke.me": "shrinkme",
    "shrinkme.click": "shrinkme", "themezon.net": "shrinkme",
    "vplink.in": "vplink", "vplink.co": "vplink",
}


def provider_for_host(host):
    """Map a return referer host to its provider (exact or subdomain match)."""
    host = (host or "").strip().lower()
    if not host:
        return None
    for known, provider in PROVIDER_HOSTS.items():
        if host == known or host.endswith("." + known):
            return provider
    return None


def browser_navigation():
    """True for a top-level browser navigation (not a bot/tool fetch).

    Browsers send ``Sec-Fetch-Mode: navigate``, ``Sec-Fetch-Dest: document`` and
    an ``Accept`` that includes ``text/html``. Link resolvers, scrapers and
    headless HTTP clients usually omit these. This is a heuristic, not an
    identity check: a real browser always passes, a bare HTTP client does not.
    """
    mode = (request.headers.get("Sec-Fetch-Mode") or "").strip().lower()
    dest = (request.headers.get("Sec-Fetch-Dest") or "").strip().lower()
    accept = (request.headers.get("Accept") or "").lower()
    ua = request.headers.get("User-Agent") or ""
    return mode == "navigate" and dest == "document" and "text/html" in accept and len(ua) >= 16


def return_is_legit():
    """Check that the gateway was reached by returning from the ad step.

    A return is trusted when it carries a Referer from a mapped provider, or
    when it is a real top-level browser navigation arriving cross-site with no
    Referer (some shorteners such as ShrtFly strip it). A bare HTTP client
    (link-resolver, scraper, bypass bot) does not look like a browser
    navigation and is rejected.
    """
    site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    ref = (request.headers.get("Referer") or "").strip()
    host = (urllib.parse.urlparse(ref).hostname or "").lower() if ref else ""
    mine = (request.host or "").lower().split(":")[0]

    if site == "none":
        return False, "direct"
    if host:
        if host == mine:
            return False, "self"
        if provider_for_host(host) is not None:
            return True, "referer"
        # A real browser/app referer that is not one of our providers (e.g. the
        # Android Google app that opened the shortener). The challenge already
        # binds the sponsor; accept the return so legit users are not blocked.
        if browser_navigation():
            return True, "referer-other"
        return False, "referer"
    if site in ("cross-site", "same-site") and browser_navigation():
        return True, "cross-site"
    return False, "no-referer"


def client_human(ip, now):
    """True only for the same IP that solved Turnstile.

    The session cookie is signed but can still be copied. Tying the solved
    state to the client IP means a shared cookie cannot be replayed from other
    connections to skip the check.
    """
    return (
        bool(TURNSTILE_SECRET_KEY)
        and session.get("human_until", 0) > now
        and session.get("human_ip") == ip
    )


def turnstile_verify(token, ip):
    if not TURNSTILE_SECRET_KEY:
        return False
    if not token:
        return False
    payload = urllib.parse.urlencode({
        "secret": TURNSTILE_SECRET_KEY,
        "response": token,
        "remoteip": ip,
    }).encode("utf-8")
    req = urllib.request.Request(
        TURNSTILE_VERIFY_URL,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            out = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        log.exception("turnstile verify failed")
        return False
    if not out.get("success"):
        return False
    if TURNSTILE_SECRET_KEY in TURNSTILE_TEST_SECRETS:
        return True
    if out.get("action") != TURNSTILE_ACTION:
        return False
    host = (out.get("hostname") or "").lower()
    mine = (request.host or "").lower().split(":")[0]
    return host == mine


def state_payload(now):
    return {
        "limit": None,
        "used": 0,
        "remaining": None,
        "reset_in": 0,
        "blocked": False,
        "retry_after": 0,
        "ready": ads_ready()
        and not (firebase.configured and not firebase.enabled)
        and (bool(TURNSTILE_SECRET_KEY) or not TURNSTILE_REQUIRED),
    }


def season_tag(device):
    """A short, masked season label — never the raw device id, never reversible.

    The dashboard popover shows a stable per-device label without ever exposing
    the hidden device id (the value is a truncated one-way hash).
    """
    return hashlib.sha256(device.encode("utf-8")).hexdigest()[:4].upper()


def season_payload(device, now):
    """The live coin balance for this device, or zeros when no season is live.

    ``left`` is the seconds until the season (and its balance) expires, so the
    balance chip on every page can count down without another round trip.
    ``tag`` is a short masked label for the dashboard popover. A Telegram
    session has a persistent wallet instead: the balance never expires and the
    chip shows it as saved.
    """
    tag = season_tag(device)
    season = store.season_get(device, now)
    if not season:
        return {"balance": 0, "left": 0, "tag": tag}
    balance, _providers, expires_at = season
    return {"balance": balance, "left": max(0, expires_at - now), "tag": tag}


def build_boot(mode, now, **extra):
    boot = {
        "mode": mode,
        "brand": {"name": BRAND_NAME, "telegram": BRAND_TELEGRAM},
        "state": state_payload(now),
        "turnstile_site_key": TURNSTILE_SITE_KEY,
        "human": client_human(client_ip(request), now),
        "season": season_payload(get_device(), now),
    }
    boot.update(extra)
    return boot


def issue_key(ip, device, now, ttl_seconds):
    """Create a key in the app backend, then keep a local copy for fast checks.

    The key lives for ``ttl_seconds`` (the plan's duration). When Firebase is
    configured the write must succeed and verify before the key is ever shown,
    so a visitor never receives a key that does not work. Our own store then
    only keeps the key while it is being shown (``MANAGED_KEY_TTL_SECONDS``);
    without Firebase the local record is the source of truth and is kept for the
    full plan duration so the key verifies as long as the UI claims.
    """
    key = new_key()
    expires_at = now + ttl_seconds
    local_until = (now + MANAGED_KEY_TTL_SECONDS) if firebase.configured else expires_at
    if firebase.configured:
        if not firebase.enabled:
            log.error("firebase configured but unusable; refusing to issue")
            return None, None
        try:
            firebase.issue(key, now, expires_at)
        except FirebaseError:
            log.exception("firebase could not store the key")
            return None, None
    try:
        store.key_add(key, ip, device, now, local_until)
    except Exception:  # noqa: BLE001 - firebase already has the key
        log.exception("could not persist key locally")
    return key, expires_at


def tg_buy_key(tg_id, plan, now):
    """Buy a key from the Telegram bot: spend DGC, issue the key, refund on failure."""
    tier = KEY_TIERS.get(plan)
    if not tier:
        return {"ok": False, "error": "plan"}
    if not wallet.enabled:
        return {"ok": False, "error": "backend"}
    hours, cost = tier
    tg_id = str(tg_id)
    if not wallet.spend(tg_id, cost, now, reason="buy", ref=plan):
        return {"ok": False, "error": "balance", "balance": wallet.balance(tg_id)}
    key, expires_at = issue_key("telegram", "tg:%s" % tg_id, now, hours * 3600)
    if key is None:
        wallet.refund(tg_id, cost, now, reason="refund", ref=plan)
        return {"ok": False, "error": "backend"}
    try:
        store.managed_add("tg:%s" % tg_id, key, expires_at, now + MANAGED_KEY_TTL_SECONDS)
        wallet.add_key(tg_id, key, plan, hours, now, expires_at)
    except Exception:  # noqa: BLE001 - the key exists; still hand it over
        log.exception("could not record managed key")
    return {
        "ok": True,
        "key": key,
        "expires_at": expires_at,
        "hours": hours,
        "cost": cost,
        "balance": wallet.balance(tg_id),
    }


TASK_NOTICE_TEXT = {
    "return": "We couldn't verify your return from the sponsor.",
    "expired": "This task link expired before it finished.",
    "used": "This task was already completed.",
    "unconfirmed": "The task finished too quickly to verify.",
    "invalid": "We couldn't verify that sponsor return.",
    "limit": "Daily task limit reached.",
    "backend": "The service is temporarily unavailable. Your DGC was not changed.",
}


def tg_reset_key(tg_id, raw_key, now):
    """Reset a key's device binding from the Telegram bot."""
    if not reset_allowed("tg:%s" % tg_id, now):
        return {"ok": False, "error": "rate"}
    key = (raw_key or "").strip().upper().replace(" ", "")
    if not key or len(key) > 64 or not all(c.isalnum() or c in "-_" for c in key):
        return {"ok": False, "error": "format"}
    if not firebase.enabled:
        log.error("bot reset refused: firebase is not usable")
        return {"ok": False, "error": "not_configured"}
    try:
        status, remaining, cleared = firebase.reset_device(key, KEY_RESET_LIMIT, now)
    except FirebaseError:
        log.warning("bot reset failed")
        return {"ok": False, "error": "backend"}
    if status == "missing":
        return {"ok": False, "error": "unknown"}
    if status == "capped":
        return {"ok": False, "error": "capped", "limit": KEY_RESET_LIMIT}
    log.info("bot device reset tg=%s key=%s fields=%s left=%s", tg_id, key[:6], ",".join(cleared) or "-", remaining)
    return {"ok": True, "key": key, "fields": cleared, "remaining": remaining, "limit": KEY_RESET_LIMIT}


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    now = now_ts()
    maybe_cleanup(now)

    error = session.pop("error", None)
    # The gateway credits a coin and lands here. Show the success view once:
    # ``credited`` tells the card whether this sponsor paid a new coin (a
    # repeat of the same sponsor pays nothing).
    credit = session.pop("last_credit", None)
    if credit is not None:
        boot = build_boot("success", now, credited=bool(credit.get("coin")))
    elif error:
        boot = build_boot("error", now, reason=error)
    else:
        boot = build_boot("idle", now)

    return render_template("index.html", boot=boot)


@app.route("/health")
def health():
    maybe_cleanup()
    return jsonify({"status": "ok"})


@app.route("/robots.txt")
def robots():
    return app.response_class("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.route("/policy")
def policy():
    return render_template("policy.html", boot=build_boot("policy", now_ts()))


@app.route("/buy")
def buy():
    """The coin shop: spend this device's balance on a key.

    The packages come from ``KEY_TIERS`` so the page can never show a
    price the server would not honour. ``managed`` is the device's "Your keys"
    list (only the ones still in their display window). ``now`` lets the
    template render each key's countdown without a second round trip.
    """
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    return render_template(
        "manage.html",
        boot=build_boot("manage", now),
        tiers=KEY_TIERS,
        managed=store.managed_list(device, now),
        now=now,
    )


@app.route("/manage")
def manage():
    """Old shop URL. Redirects to the coin shop at ``/buy`` so old links work."""
    return redirect("/buy", code=302)


@app.route("/contact")
def contact():
    """A minimal contact page: message us to buy a key or for anything else."""
    return render_template("buy.html", boot=build_boot("contact", now_ts()), buy_telegram=BUY_TELEGRAM)


@app.route("/skip<int:n>/")
def skip(n):
    """Secret maintenance link: skip the first N providers for this session.

    Not linked anywhere. The server decides: the request is accepted only while
    SKIP_ENABLED is on and N is in range; otherwise it is rejected.
    """
    if not SKIP_ENABLED:
        return render_template("skip.html", ok=False, n=n), 403
    links = ad_links()
    max_skip = max(0, len(links) - 1)
    if n < 0 or n > max_skip:
        return render_template("skip.html", ok=False, n=n), 400
    if n == 0:
        session.pop("skip", None)
        session.pop("skip_until", None)
    else:
        session["skip"] = n
        session["skip_until"] = now_ts() + SKIP_TTL_SECONDS
    session.permanent = True
    return render_template("skip.html", ok=True, n=n)


@app.route("/reset")
def reset_page():
    return render_template("reset.html", boot=build_boot("reset", now_ts()))


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """Clear the device binding on a key so it can be used on another device."""
    now = now_ts()
    ip = client_ip(request)
    if not reset_allowed(ip, now):
        return jsonify({"ok": False, "error": "rate", "retry_after": 3600}), 429
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip().upper().replace(" ", "")
    if not key or len(key) > 64 or not all(c.isalnum() or c in "-_" for c in key):
        return jsonify({"ok": False, "error": "format"}), 400
    if not firebase.enabled:
        log.error("reset refused: firebase is not usable")
        return jsonify({"ok": False, "error": "not_configured"}), 503
    try:
        status, remaining, cleared = firebase.reset_device(key, KEY_RESET_LIMIT, now)
    except FirebaseError:
        log.warning("reset failed")
        return jsonify({"ok": False, "error": "backend"}), 503
    if status == "missing":
        return jsonify({"ok": False, "error": "unknown"}), 404
    if status == "capped":
        return jsonify({"ok": False, "error": "capped", "limit": KEY_RESET_LIMIT}), 409
    log.info("device reset ip=%s fields=%s left=%s", ip, ",".join(cleared) or "-", remaining)
    return jsonify({"ok": True, "fields": cleared, "remaining": remaining, "limit": KEY_RESET_LIMIT})


@app.route("/api/state")
def api_state():
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    payload = {
        "ok": True,
        "state": state_payload(now),
        "season": season_payload(device, now),
    }
    return jsonify(payload)


@app.route("/api/buy", methods=["POST"])
def api_buy():
    """Spend this device's coins on a key of the chosen plan.

    The server derives the cost from ``KEY_TIERS`` and never trusts an amount
    from the browser. The spend is atomic, so two concurrent buys can never
    mint two keys from one balance; if issuance fails the coins are refunded.
    """
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    ip = client_ip(request)

    data = request.get_json(silent=True) or {}
    plan = (data.get("plan") or "").strip()
    tier = KEY_TIERS.get(plan)
    if not tier:
        return jsonify({"ok": False, "error": "plan"}), 400
    if not client_human(ip, now):
        return jsonify({"ok": False, "error": "season"}), 403

    hours, cost = tier
    if not store.season_spend(device, cost, now):
        return jsonify({"ok": False, "error": "balance"}), 409

    key, expires_at = issue_key(ip, device, now, hours * 3600)
    if key is None:
        # The spend already happened; give the coins back and report failure.
        store.season_refund(device, cost, now)
        return jsonify({"ok": False, "error": "backend"}), 503

    display_until = now + MANAGED_KEY_TTL_SECONDS
    try:
        # Key by device so the "Your keys" display window is independent of the
        # season's own expiry.
        store.managed_add(device, key, expires_at, display_until)
    except Exception:  # noqa: BLE001 - the key exists; still hand it over
        log.exception("could not record managed key")
    return jsonify({
        "ok": True,
        "key": key,
        "expires_at": expires_at,
        "display_left": max(0, display_until - now),
        "balance": season_payload(device, now)["balance"],
    })


@app.route("/api/human", methods=["POST"])
def api_human():
    """Check a Cloudflare Turnstile token once, then mark this session human."""
    now = now_ts()
    ip = client_ip(request)
    if not TURNSTILE_SECRET_KEY:
        # The site key is always configured, so a missing secret is a broken
        # deployment. Never report success without a real check.
        log.error("human check refused: CF_TURNSTILE_SECRET is not set")
        return jsonify({"ok": False, "error": "not_configured"}), 503
    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not turnstile_verify(token, ip):
        return jsonify({"ok": False, "error": "turnstile"}), 403
    session["human_until"] = now + 1800
    session["human_ip"] = ip
    session.permanent = True
    return jsonify({"ok": True, "until": now + 1800})


@app.route("/api/start", methods=["POST"])
def api_start():
    now = now_ts()
    maybe_cleanup(now)
    session.pop("tg_id", None)
    device = get_device()
    ip = client_ip(request)

    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not TURNSTILE_SECRET_KEY:
        log.error("start refused: CF_TURNSTILE_SECRET is not set")
        return jsonify({"ok": False, "error": "not_configured"}), 503
    if not client_human(ip, now):
        # One token is checked when the visitor first needs the ad link, then
        # the session is marked human (for the same IP) so later clicks do not
        # need a new one. A copied cookie from another IP is rejected here.
        if not turnstile_verify(token, ip):
            return jsonify({"ok": False, "error": "turnstile"}), 403
        session["human_until"] = now + 1800
        session["human_ip"] = ip
        session.permanent = True

    # Anti-spam on the button itself: at most 5 clicks in 60s, then a 5 min wait.
    c_start, c_count, c_cool = store.click_get(ip) or (now, 0, 0)
    if c_cool > now:
        return jsonify({"ok": False, "error": "cooldown", "retry_after": c_cool - now}), 429
    if now - c_start >= 60:
        c_start, c_count = now, 0
    c_count += 1
    if c_count > 5:
        c_cool = now + 300
        store.click_set(ip, c_start, c_count, c_cool)
        log.info("click cooldown ip=%s", ip)
        return jsonify({"ok": False, "error": "cooldown", "retry_after": 300}), 429
    store.click_set(ip, c_start, c_count, 0)

    season = store.season_get(device, now)
    providers_done = set(season[1]) if season else set()
    challenge_ttl = CHALLENGE_TTL_SECONDS

    if not ads_ready() or not GATE_SLUG:
        return jsonify({"ok": False, "error": "not_configured"}), 503
    if firebase.configured and not firebase.enabled:
        log.error("start refused: firebase is configured but not usable")
        return jsonify({"ok": False, "error": "not_configured"}), 503

    # Offer a sponsor this season has not earned yet, so one visitor completes
    # all three links one by one instead of landing on a repeat.
    skip = 0
    if SKIP_ENABLED:
        until = session.get("skip_until", 0) or 0
        if until > now:
            try:
                skip = int(session.get("skip", 0) or 0)
            except (TypeError, ValueError):
                skip = 0
        elif until:
            # The skip window has passed: fall back to the normal order.
            session.pop("skip", None)
            session.pop("skip_until", None)
    short_url, provider = next_ad_link(providers_done, skip, now)
    if not short_url:
        # Only an API key is configured: create a fresh per-visitor link.
        dest = external_base() + "/g/" + GATE_SLUG
        short_url, err = shrtfly_shorten(dest)
        if not short_url:
            return jsonify({"ok": False, "error": "shortener"}), 502
        provider = "shrtfly"

    cid = secrets.token_urlsafe(32)
    store.challenge_add(cid, ip, device, provider, now, now + challenge_ttl)
    session["pending"] = cid
    session.permanent = True

    log.info("start ip=%s mode=%s", ip, provider)
    # The client only needs the link. Nothing about the hidden challenge or the
    # timing is sent to the browser.
    return jsonify({"ok": True, "url": short_url})


@app.route("/g/<slug>")
def gateway(slug):
    if not GATE_SLUG or slug != GATE_SLUG:
        abort(404)

    now = now_ts()
    maybe_cleanup(now)
    ip = client_ip(request)

    # The challenge record owns the identity: website challenges use the
    # hidden browser device, bot task links use tg:<id>. Never infer the
    # identity from a stale session cookie, or a website visitor who once used
    # the bot would be bounced into Telegram instead of back to the site.
    cid = session.get("pending")
    row = store.challenge_get(cid) if cid else None
    if row:
        c_ip, c_device, c_provider, created_at, expires_at, used_at = row
        tg_session = is_tg_device(c_device)
        tg_id = tg_id_of(c_device) if tg_session else None
        device = None if tg_session else c_device
    else:
        session_tg = session.get("tg_id")
        tg_session = bool(session_tg)
        tg_id = str(session_tg) if tg_session else None
        device = None
        c_ip = c_device = c_provider = None
        created_at = expires_at = used_at = None

    def end(reason=None):
        # Never auto-open Telegram on an error: the user keeps the browser page
        # and can choose to return to the bot manually. Only a successful task
        # redirects to the bot.
        if tg_session:
            message = TASK_NOTICE_TEXT.get(reason or "invalid", TASK_NOTICE_TEXT["invalid"])
            return render_template(
                "task_notice.html",
                title="Task not completed",
                message=message,
                detail="Open the bot to start a fresh task.",
                bot_url=TELEGRAM_BOT_URL,
            )
        return redirect("/")

    is_shrtfly = bool(row and c_provider == "shrtfly")
    legit, why = return_is_legit()
    ref_host = (urllib.parse.urlparse(request.headers.get("Referer") or "").hostname or "-").lower()
    mine = (request.host or "").lower().split(":")[0]
    # ShrtFly strips the Referer (meta no-referrer) and some browsers omit
    # Sec-Fetch headers after its in-page redirect, so skip referer/header
    # verification for ShrtFly challenges. The session challenge, TTL and the
    # 30-second website minimum time still protect the flow.
    if is_shrtfly:
        legit, why = True, "shrtfly"
    elif tg_session and not legit and browser_navigation() and ref_host != mine:
        # Telegram in-app browsers vary in Referer/Sec-Fetch headers (especially
        # on Android and iOS WebViews). For a bot task link we already have a
        # signed challenge, so a browser-like return is enough.
        legit, why = True, "tg-browser"
    site = (request.headers.get("Sec-Fetch-Site") or "-").lower()
    mode = (request.headers.get("Sec-Fetch-Mode") or "-").lower()
    dest = (request.headers.get("Sec-Fetch-Dest") or "-").lower()
    sfc = (request.headers.get("Sec-Fetch-User") or "-").strip()
    accept = (request.headers.get("Accept") or "-")[:20]
    ch_ua = (request.headers.get("Sec-Ch-Ua") or "-")[:24]
    ua = (request.headers.get("User-Agent") or "-")[:60]
    if not legit:
        log.info("gateway blocked (%s) ip=%s site=%s mode=%s dest=%s sfc=%s ref=%s accept=%s ch=%s ua=%s", why, ip, site, mode, dest, sfc, ref_host, accept, ch_ua, ua)
        session["error"] = "return"
        return end("return")
    log.info("gateway ok (%s) ip=%s site=%s mode=%s dest=%s sfc=%s ref=%s accept=%s ch=%s ua=%s", why, ip, site, mode, dest, sfc, ref_host, accept, ch_ua, ua)

    if not row:
        session["error"] = "expired"
        return end("expired")

    if used_at:
        store.challenge_delete(cid)
        session.pop("pending", None)
        session["error"] = "used"
        return end("used")
    if now > expires_at:
        store.challenge_delete(cid)
        session.pop("pending", None)
        session["error"] = "expired"
        return end("expired")
    min_confirm = TG_MIN_CONFIRM_SECONDS if tg_session else MIN_CONFIRM_SECONDS
    if now - created_at < min_confirm:
        # Back too fast: the ad step was skipped. Burn the token so waiting and
        # reloading cannot pass it later.
        store.challenge_delete(cid)
        session.pop("pending", None)
        log.info("unconfirmed ip=%s after %ss", ip, now - created_at)
        session["error"] = "unconfirmed"
        return end("unconfirmed")

    # A real return must map to a known provider and match the sponsor this
    # challenge was started for. A headerless return is only trusted when it
    # is a real browser navigation (browser_navigation in return_is_legit) and
    # arrives inside a short window — a link-resolver bot that hands the link
    # back takes far longer.
    if is_shrtfly:
        # ShrtFly return headers are unreliable; the challenge already records
        # the provider that was offered.
        provider = c_provider
    elif tg_session:
        # The sponsor was chosen when the signed task link created this
        # challenge. Telegram WebViews often strip/alter headers, so don't
        # reject the legitimate return for that.
        provider = c_provider
    elif why == "cross-site":
        # ShrtFly and VPLink genuinely return headerless for some browsers.
        # ShrinkMe always sends a mapped Referer, so a headerless hit for it
        # is a bypass (the link-resolver bot).
        if c_provider not in ("shrtfly", "vplink", "arolinks"):
            store.challenge_delete(cid)
            session.pop("pending", None)
            log.info("gateway blocked (headerless-provider) ip=%s provider=%s age=%ss", ip, c_provider, now - created_at)
            session["error"] = "invalid"
            return end("invalid")
        provider = c_provider
    elif why == "referer-other":
        # Real browser/app referer that is not one of our four providers (for
        # example the Android Google app). Accept it for the offered sponsor.
        provider = c_provider
    else:
        provider = provider_for_host(ref_host)
        if provider is None or provider != c_provider:
            log.info("gateway blocked (provider-mismatch) ip=%s ref=%s offered=%s", ip, ref_host, c_provider)
            session["error"] = "invalid"
            return end("invalid")

    credit_status = "ok"
    try:
        if tg_session:
            if not wallet.enabled:
                raise RuntimeError("wallet is not configured")
            balance, credited, credit_status = wallet.credit(tg_id, provider, now)
        else:
            balance, providers, expires_at, credited = store.season_credit(
                device, provider, now, SEASON_TTL_SECONDS
            )
        store.challenge_delete(cid)
        session.pop("pending", None)
    except Exception:  # noqa: BLE001 - never 500 on the money path
        log.exception("gateway credit failed ip=%s provider=%s", ip, provider)
        session["error"] = "backend"
        return end("backend")
    session["last_credit"] = {
        "coin": 1 if credited else 0,
        "blocked": credit_status == "blocked",
    }
    log.info("credit ip=%s provider=%s credited=%s balance=%s tg=%s", ip, provider, credited, balance, tg_session)
    if tg_session:
        try:
            block_left = wallet.status(tg_id, now)["block_seconds_left"]
            notice = telegram_bot.notify_result(tg_id, credited, balance, block_left)
            if not isinstance(notice, dict) or not notice.get("ok"):
                desc = (notice or {}).get("description") if isinstance(notice, dict) else "send failed"
                log.warning("telegram result notice failed tg=%s: %s", tg_id, desc)
                if desc == "request failed":
                    # One retry for a transient Telegram/network failure.
                    telegram_bot.notify_result(tg_id, credited, balance, block_left)
        except Exception:  # noqa: BLE001 - never fail the redirect
            log.warning("telegram result notice failed")
        return redirect(TELEGRAM_BOT_URL)
    return redirect("/")


@app.route("/api/verify")
def api_verify():
    key = (request.args.get("key") or "").strip().upper()
    if (not key or len(key) > 64
            or not all(c.isalnum() or c in "-_" for c in key)):
        return jsonify({"ok": True, "valid": False, "reason": "unknown"})
    now = now_ts()

    if firebase.enabled:
        # Firebase is the source of truth; our store only keeps the key while
        # it is on screen for the first five minutes.
        try:
            record, expires_at = firebase.lookup(key)
        except FirebaseError:
            log.warning("verify could not reach firebase")
            return jsonify({"ok": False, "error": "backend"}), 503
        if record and record.get("status") == "active" and expires_at > now:
            return jsonify({
                "ok": True,
                "valid": True,
                "expires_at": expires_at,
                "expires_in": expires_at - now,
            })
        if record and expires_at and expires_at <= now:
            # Only keys we created and track may be retired here.
            try:
                firebase.expire(key)
            except FirebaseError:
                log.warning("could not expire a key")
            try:
                store.key_delete(key)
            except Exception:  # noqa: BLE001
                pass
            return jsonify({"ok": True, "valid": False, "reason": "expired"})
        if record:
            # A key that exists but is not tracked by this site (or is already
            # inactive) is left untouched.
            reason = "revoked" if record.get("status") != "active" else "unknown"
            return jsonify({"ok": True, "valid": False, "reason": reason})
        return jsonify({"ok": True, "valid": False, "reason": "unknown"})

    row = store.key_get(key)
    if row and row[1] > now:
        return jsonify({
            "ok": True,
            "valid": True,
            "expires_at": row[1],
            "expires_in": row[1] - now,
        })
    if row:
        try:
            store.key_delete(key)
        except Exception:  # noqa: BLE001
            pass
        return jsonify({"ok": True, "valid": False, "reason": "expired"})
    return jsonify({"ok": True, "valid": False, "reason": "unknown"})


# --------------------------------------------------------------------------- #
# Telegram bot
# --------------------------------------------------------------------------- #
@app.route("/tg/webhook", methods=["POST"])
def tg_webhook():
    secret = telegram_bot.webhook_secret()
    if not secret:
        log.error("telegram webhook called without TELEGRAM_WEBHOOK_SECRET")
        abort(403)
    sent_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
    if not hmac.compare_digest(sent_secret, secret):
        abort(403)
    update = request.get_json(silent=True) or {}
    try:
        telegram_bot.handle_update(
            update, wallet, external_base(), buy_func=tg_buy_key, reset_func=tg_reset_key
        )
    except Exception:  # noqa: BLE001 - never fail the webhook
        log.exception("telegram update failed")
        try:
            chat = ((update.get("callback_query") or {}).get("message") or {}).get("chat") or {}
            if not chat:
                msg = update.get("message") or update.get("edited_message") or {}
                chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id and (chat.get("type") in (None, "private")):
                telegram_bot.send_message(chat_id, "Something went wrong. Please try again.", telegram_bot.menu_keyboard())
        except Exception:  # noqa: BLE001
            pass
    return "ok", 200


@app.route("/tg/task/<token>")
def tg_task(token):
    """Bot task entry: bind the session, create the challenge and jump straight
    to the sponsor link. The sponsor then returns to the gateway, which credits
    the wallet and sends the user back to the bot."""
    now = now_ts()
    if not wallet.enabled:
        return render_template(
            "task_notice.html", title="Task unavailable",
            message="The wallet is temporarily unavailable.",
            detail="Open the bot and try again shortly.",
            bot_url=TELEGRAM_BOT_URL,
        )
    tg_id = wallet.open_task_link(token, now, telegram_bot.link_secret())
    if not tg_id:
        return render_template(
            "task_notice.html", title="Task link expired",
            message="This task link is expired or invalid.",
            detail="Open the bot and tap Get Key for a fresh task link.",
            bot_url=TELEGRAM_BOT_URL,
        )
    session["tg_id"] = str(tg_id)
    session.pop("d", None)
    session.pop("pending", None)
    session.permanent = True
    status = wallet.status(tg_id, now)
    if status["block_seconds_left"] > 0:
        wait = telegram_bot._fmt_left(status["block_seconds_left"])
        return render_template(
            "task_notice.html", title="Task limit reached",
            message="You have reached the task limit.",
            detail="Try again in %s, or open the bot to check your profile." % wait,
            bot_url=TELEGRAM_BOT_URL,
        )
    providers_done = set(status.get("providers") or [])
    short_url, provider = next_ad_link(providers_done, 0, now)
    if not short_url:
        return render_template(
            "task_notice.html", title="Task unavailable",
            message="No sponsor task is available right now.",
            detail="Open the bot and try again shortly.",
            bot_url=TELEGRAM_BOT_URL,
        )
    cid = secrets.token_urlsafe(32)
    store.challenge_add(
        cid, client_ip(request), "tg:%s" % tg_id, provider, now, now + TG_TASK_TTL_SECONDS
    )
    session["pending"] = cid
    log.info("tg task start tg=%s provider=%s", tg_id, provider)
    return redirect(short_url)


@app.route("/tg/<token>")
def tg_entry(token):
    """Legacy bot link entry."""
    if not wallet.enabled:
        session["error"] = "expired"
        return redirect("/")
    tg_id = wallet.consume_link(token, now_ts(), telegram_bot.link_secret())
    if not tg_id:
        session["error"] = "expired"
        return redirect("/")
    session["tg_id"] = str(tg_id)
    session.pop("d", None)
    session.pop("pending", None)
    session.permanent = True
    log.info("telegram entry tg=%s", tg_id)
    return redirect("/buy" if request.args.get("to") == "buy" else "/")


@app.route("/stats")
def stats():
    token = request.args.get("token", "")
    if not ADMIN_TOKEN or not hmac.compare_digest(token, ADMIN_TOKEN):
        abort(403)
    now = now_ts()
    out = store.stats(now)
    out["key_tiers"] = {plan: hours for plan, (hours, _cost) in KEY_TIERS.items()}
    return jsonify(out)


# --------------------------------------------------------------------------- #
# Admin panel mounted under the unlisted prefix
#   https://<host>/Dark/Ghost/Admin/Panel/
# Same service, same Firebase, same deploy: one server for the site, the bot,
# the channel reactions and the reseller console.
# --------------------------------------------------------------------------- #
try:
    from werkzeug.middleware.dispatcher import DispatcherMiddleware

    from admin_panel.app import app as admin_app

    app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {
        "/Dark/Ghost/Admin/Panel": admin_app,
    })
except Exception:  # noqa: BLE001 - never stop the main site if admin fails
    log.exception("could not mount the admin panel")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
