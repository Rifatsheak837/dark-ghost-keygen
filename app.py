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
   hidden token, and checks the return was not suspiciously fast. It then issues
   a server side key and redirects to ``/`` so the address bar stays normal.
5. ``/`` keeps showing the key for the reveal window, then returns to the start.

All key material, signing, rate limiting and expiry live here on the server.
The browser never receives a secret and can never mint a key locally.
"""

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
from security import client_ip, new_key
from store import get_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("darkghost")

app = Flask(__name__)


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

DAILY_LIMIT = _int_env("DAILY_LIMIT", 3)              # keys allowed per window
WINDOW_SECONDS = _int_env("WINDOW_SECONDS", 86400)     # the "single day" window
BLOCK_SECONDS = _int_env("BLOCK_SECONDS", 3600)        # lockout after exceeding
KEY_TTL_SECONDS = _int_env("KEY_TTL_SECONDS", 43200)   # a key lives 12h
CHALLENGE_TTL_SECONDS = _int_env("CHALLENGE_TTL_SECONDS", 1800)
MIN_CONFIRM_SECONDS = _int_env("GATE_MIN_SECONDS", 30)  # return must take >= 30s
REVEAL_SECONDS = _int_env("REVEAL_SECONDS", 300)       # show key for 5 minutes

ADMIN_TOKEN = (os.environ.get("ADMIN_TOKEN") or "").strip()
SHRTFLY_API_KEY = (os.environ.get("SHRTFLY_API_KEY") or "").strip()
SHRTFLY_STATIC_URL = (os.environ.get("SHRTFLY_LINK") or "https://shrtslug.biz/9bddm").strip()
# Shared ad links. They are offered in rotation, so each "Continue" sends the
# visitor to the next platform and traffic is split across all of them.
SHRINKME_LINK = (os.environ.get("SHRINKME_LINK") or "https://shrinki.cc/darkghost").strip()
GPLINKS_LINK = (os.environ.get("GPLINKS_LINK") or "https://gplinks.co/Darkghost").strip()
VPLINK_LINK = (os.environ.get("VPLINK_LINK") or "https://vplink.in/oQAVic").strip()
BUY_TELEGRAM = (os.environ.get("BUY_TELEGRAM") or "https://t.me/dark_leader65").strip()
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
    if path.startswith("/static/") or path in ("/health", "/robots.txt"):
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
    except Exception:  # noqa: BLE001 - upkeep must never break the process
        log.exception("store maintenance failed")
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
def _kick_maintenance():
    ensure_maintenance_started()


def get_device():
    """Return this browser's hidden device id, creating it if needed."""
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


def ad_links():
    """Every configured shared ad link, in rotation order."""
    return [
        (url, name)
        for url, name in (
            (SHRTFLY_STATIC_URL, "shrtfly"),
            (SHRINKME_LINK, "shrinkme"),
            (GPLINKS_LINK, "gplinks"),
            (VPLINK_LINK, "vplink"),
        )
        if url
    ]


def ads_ready():
    """True when at least one ad step is available."""
    return bool(ad_links() or SHRTFLY_API_KEY)


def next_ad_link():
    """Return the next shared ad link, rotating through every configured one.

    All links lead to the same hidden gateway, so each "Continue" sends the
    visitor to the next platform and traffic is split across all of them.
    """
    global _ad_link_turn
    links = ad_links()
    if not links:
        return None, None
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


# Hosts a real ad return is allowed to come from. This is the verification:
# without one of these referers the gateway refuses to issue a key.
DEFAULT_REFERER_HOSTS = (
    "shrtfly.com", "shrtslug.biz", "stfly.me", "shrtfly.net", "napmap.net",
    "shrinkme.io", "shrinki.cc", "shrinke.me", "shrinkme.click", "themezon.net",
    "gplinks.co", "gplinks.in", "gplink.in", "gplinks.com",
    "vplink.in", "vplink.co",
)
# Extra hosts can be added without a deploy: GATE_REFERER_HOSTS="a.com,b.com"
GATE_REFERER_HOSTS = tuple(dict.fromkeys(
    DEFAULT_REFERER_HOSTS
    + tuple(
        h.strip().lower()
        for h in (os.environ.get("GATE_REFERER_HOSTS") or "").split(",")
        if h.strip()
    )
))
# Strict: require the known Referer and ignore the cross-site fallback.
GATE_RETURN_STRICT = (os.environ.get("GATE_RETURN_STRICT") or "").strip() == "1"


def return_is_legit():
    """Check that the gateway was reached by returning from the ad step.

    A return is trusted when:
      * it carries a Referer from a known ad/shortener host, or
      * the browser reports a cross-site navigation (``Sec-Fetch-Site:
        cross-site``/``same-site``) even without a Referer, which is what some
        in-app browsers send.
    Typed URLs, link-resolver opens and app-opened links report
    ``Sec-Fetch-Site: none`` (or send no metadata at all) and are rejected.

    ``GATE_RETURN_STRICT=1`` requires the known Referer and ignores the
    cross-site fallback.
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
        if any(host == h or host.endswith("." + h) for h in GATE_REFERER_HOSTS):
            return True, "referer"
        return False, "referer"
    if not GATE_RETURN_STRICT and site in ("cross-site", "same-site"):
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


def rate_snapshot(ip, now):
    window_start, count, blocked_until = store.rate_get(ip) or (now, 0, 0)
    if now - window_start >= WINDOW_SECONDS:
        window_start, count, blocked_until = now, 0, 0
    return window_start, count, blocked_until


def state_payload(now):
    ip = client_ip(request)
    window_start, count, blocked_until = rate_snapshot(ip, now)
    return {
        "limit": DAILY_LIMIT,
        "used": min(count, DAILY_LIMIT),
        "remaining": max(0, DAILY_LIMIT - count),
        "reset_in": max(0, WINDOW_SECONDS - (now - window_start)),
        "blocked": blocked_until > now,
        "retry_after": max(0, blocked_until - now),
        "ready": ads_ready()
        and not (firebase.configured and not firebase.enabled)
        and (bool(TURNSTILE_SECRET_KEY) or not TURNSTILE_REQUIRED),
    }


def build_boot(mode, now, **extra):
    boot = {
        "mode": mode,
        "brand": {"name": BRAND_NAME, "telegram": BRAND_TELEGRAM},
        "state": state_payload(now),
        "turnstile_site_key": TURNSTILE_SITE_KEY,
        "human": client_human(client_ip(request), now),
    }
    boot.update(extra)
    return boot


def issue_key(ip, device, now):
    """Create a key in the app backend, then keep a local copy for fast checks.

    When Firebase is configured the write must succeed and verify before the
    key is ever shown, so a visitor never receives a key that does not work.
    """
    key = new_key()
    expires_at = now + KEY_TTL_SECONDS
    # Our own store only keeps the key while it is being shown (5 minutes).
    # After that the record lives in Firebase alone for its full life (12 hours).
    local_until = now + REVEAL_SECONDS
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


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    now = now_ts()
    maybe_cleanup(now)

    error = session.pop("error", None)
    reveal = session.get("reveal")

    if reveal and now < reveal.get("reveal_until", 0):
        boot = build_boot(
            "result",
            now,
            key=reveal["key"],
            key_left=max(0, reveal["expires_at"] - now),
            reveal_left=max(0, reveal["reveal_until"] - now),
        )
    elif error:
        boot = build_boot("error", now, reason=error)
    else:
        if reveal:
            session.pop("reveal", None)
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
    return render_template("buy.html", boot=build_boot("buy", now_ts()), buy_telegram=BUY_TELEGRAM)


@app.route("/reset")
def reset_page():
    return render_template("reset.html", boot=build_boot("reset", now_ts()), buy_telegram=BUY_TELEGRAM)


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """Clear the device binding on a key so it can be used on another device."""
    now = now_ts()
    ip = client_ip(request)
    if not reset_allowed(ip, now):
        return jsonify({"ok": False, "error": "rate", "retry_after": 3600}), 429
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip().upper().replace(" ", "")
    if not key or len(key) > 64 or not all(c.isalnum() or c == "-" for c in key):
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
    reveal = session.get("reveal")
    payload = {"ok": True, "state": state_payload(now)}
    if reveal and now < reveal.get("reveal_until", 0):
        payload["key"] = reveal["key"]
        payload["key_left"] = max(0, reveal["expires_at"] - now)
        payload["reveal_left"] = max(0, reveal["reveal_until"] - now)
    return jsonify(payload)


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

    window_start, count, blocked_until = rate_snapshot(ip, now)

    if blocked_until > now:
        return jsonify({"ok": False, "error": "blocked", "retry_after": blocked_until - now}), 429
    if count >= DAILY_LIMIT:
        blocked_until = now + BLOCK_SECONDS
        store.rate_set(ip, window_start, count, blocked_until)
        log.info("blocked ip=%s after %s keys", ip, count)
        return jsonify({"ok": False, "error": "blocked", "retry_after": BLOCK_SECONDS}), 429

    if not ads_ready() or not GATE_SLUG:
        return jsonify({"ok": False, "error": "not_configured"}), 503
    if firebase.configured and not firebase.enabled:
        log.error("start refused: firebase is configured but not usable")
        return jsonify({"ok": False, "error": "not_configured"}), 503

    cid = secrets.token_urlsafe(32)
    store.challenge_add(cid, ip, device, now, now + CHALLENGE_TTL_SECONDS)
    session["pending"] = cid
    session.permanent = True

    short_url, mode = next_ad_link()
    if not short_url:
        # Only an API key is configured: create a fresh per-visitor link.
        dest = external_base() + "/g/" + GATE_SLUG
        short_url, err = shrtfly_shorten(dest)
        if not short_url:
            return jsonify({"ok": False, "error": "shortener"}), 502
        mode = "shrtfly"

    log.info("start ip=%s mode=%s", ip, mode)
    # The client only needs the link. Nothing about the hidden challenge or the
    # timing is sent to the browser.
    return jsonify({"ok": True, "url": short_url})


@app.route("/g/<slug>")
def gateway(slug):
    if not GATE_SLUG or slug != GATE_SLUG:
        abort(404)

    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    ip = client_ip(request)

    legit, why = return_is_legit()
    ref_host = (urllib.parse.urlparse(request.headers.get("Referer") or "").hostname or "-").lower()
    site = (request.headers.get("Sec-Fetch-Site") or "-").lower()
    mode = (request.headers.get("Sec-Fetch-Mode") or "-").lower()
    dest = (request.headers.get("Sec-Fetch-Dest") or "-").lower()
    if not legit:
        log.info("gateway blocked (%s) ip=%s site=%s mode=%s dest=%s ref=%s", why, ip, site, mode, dest, ref_host)
        session["error"] = "return"
        return redirect("/")
    log.info("gateway ok (%s) ip=%s site=%s mode=%s dest=%s ref=%s", why, ip, site, mode, dest, ref_host)

    cid = session.get("pending")
    row = store.challenge_get(cid) if cid else None
    if not row:
        session["error"] = "expired"
        return redirect("/")

    c_ip, c_device, created_at, expires_at, used_at = row

    if used_at:
        store.challenge_delete(cid)
        session.pop("pending", None)
        session["error"] = "used"
        return redirect("/")
    if now > expires_at:
        store.challenge_delete(cid)
        session.pop("pending", None)
        session["error"] = "expired"
        return redirect("/")
    if c_device and device and c_device != device:
        # Opened on a different browser than the one that started the flow.
        session["error"] = "invalid"
        return redirect("/")
    if now - created_at < MIN_CONFIRM_SECONDS:
        # Back too fast: the ad step was skipped. Burn the token so waiting and
        # reloading cannot pass it later.
        store.challenge_delete(cid)
        session.pop("pending", None)
        log.info("unconfirmed ip=%s after %ss", ip, now - created_at)
        session["error"] = "unconfirmed"
        return redirect("/")

    window_start, count, blocked_until = rate_snapshot(ip, now)
    if count >= DAILY_LIMIT:
        blocked_until = now + BLOCK_SECONDS
        store.rate_set(ip, window_start, count, blocked_until)
        store.challenge_delete(cid)
        session.pop("pending", None)
        session["error"] = "limit"
        return redirect("/")

    store.challenge_delete(cid)
    session.pop("pending", None)
    key, expires_at = issue_key(ip, device, now)
    if not key:
        # No key was stored anywhere, so the visitor is not charged a key.
        session["error"] = "backend"
        log.warning("key not issued (backend unavailable) ip=%s", ip)
        return redirect("/")
    store.rate_set(ip, window_start, count + 1, 0)
    session["reveal"] = {
        "key": key,
        "expires_at": expires_at,
        # Start the 5 minute window after the backend write, so a slow write
        # never eats into the time the key is on screen.
        "reveal_until": now_ts() + REVEAL_SECONDS,
    }
    log.info("issued key ip=%s", ip)
    return redirect("/")


@app.route("/api/verify")
def api_verify():
    key = (request.args.get("key") or "").strip().upper()
    if not key or len(key) > 64:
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


@app.route("/stats")
def stats():
    token = request.args.get("token", "")
    if not ADMIN_TOKEN or not hmac.compare_digest(token, ADMIN_TOKEN):
        abort(403)
    now = now_ts()
    out = store.stats(now)
    out["daily_limit"] = DAILY_LIMIT
    out["key_ttl"] = KEY_TTL_SECONDS
    return jsonify(out)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
