"""DARK GHOST - access key generator (server).

Flow
----
1. A visitor lands on ``/``. The server sets a hidden device cookie and shows
   the start screen.
2. "Continue" calls ``POST /api/start``. The server records the time, then asks
   ShrtFly to wrap ``/claim?t=<challenge>`` in a unique ad shortlink.
3. The visitor watches the ShrtFly ad step and lands back on ``/claim``.
4. ``/claim`` confirms the return was not suspiciously fast (a click through in
   seconds means the ads were skipped), then issues a server side key and stores
   it against the device for a short reveal window. It redirects to ``/`` so the
   address bar stays normal.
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
)

BRAND_NAME = os.environ.get("BRAND_NAME", "DARK GHOST")
BRAND_TELEGRAM = os.environ.get("BRAND_TELEGRAM", "https://t.me/darkff62")

DAILY_LIMIT = _int_env("DAILY_LIMIT", 3)              # keys allowed per window
WINDOW_SECONDS = _int_env("WINDOW_SECONDS", 86400)     # the "single day" window
BLOCK_SECONDS = _int_env("BLOCK_SECONDS", 3600)        # lockout after exceeding
KEY_TTL_SECONDS = _int_env("KEY_TTL_SECONDS", 86400)   # a key lives 24h
CHALLENGE_TTL_SECONDS = _int_env("CHALLENGE_TTL_SECONDS", 1800)
MIN_CONFIRM_SECONDS = _int_env("MIN_CONFIRM_SECONDS", 30)  # return must take >= 30s
REVEAL_SECONDS = _int_env("REVEAL_SECONDS", 300)       # show key for 5 minutes

ADMIN_TOKEN = (os.environ.get("ADMIN_TOKEN") or "").strip()
SHRTFLY_API_KEY = (os.environ.get("SHRTFLY_API_KEY") or "").strip()
SHRTFLY_STATIC_URL = (os.environ.get("SHRTFLY_STATIC_URL") or "").strip()
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL") or "").strip()

store = get_store()


@app.after_request
def harden(resp):
    """No caching of keys/pages, and a few baseline browser protections."""
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp

_cleanup_lock = threading.Lock()
_last_cleanup = 0.0


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def now_ts():
    return int(time.time())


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
    except Exception:  # noqa: BLE001 - cleanup must never break a request
        log.exception("cleanup failed")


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


def rate_snapshot(ip, now):
    window_start, count, blocked_until = store.rate_get(ip) or (now, 0, 0)
    if now - window_start >= WINDOW_SECONDS:
        window_start, count, blocked_until = now, 0, 0
    return window_start, count, blocked_until


def state_payload(now):
    ip = client_ip(request)
    window_start, count, blocked_until = rate_snapshot(ip, now)
    return {
        "ip": ip,
        "limit": DAILY_LIMIT,
        "used": min(count, DAILY_LIMIT),
        "remaining": max(0, DAILY_LIMIT - count),
        "reset_in": max(0, WINDOW_SECONDS - (now - window_start)),
        "blocked": blocked_until > now,
        "retry_after": max(0, blocked_until - now),
        "min_confirm": MIN_CONFIRM_SECONDS,
        "reveal": REVEAL_SECONDS,
        "key_ttl": KEY_TTL_SECONDS,
        "ready": bool(SHRTFLY_API_KEY or SHRTFLY_STATIC_URL),
    }


def build_boot(mode, now, **extra):
    boot = {
        "mode": mode,
        "brand": {"name": BRAND_NAME, "telegram": BRAND_TELEGRAM},
        "state": state_payload(now),
    }
    boot.update(extra)
    return boot


def issue_key(ip, device, now):
    key = new_key()
    expires_at = now + KEY_TTL_SECONDS
    try:
        store.key_add(key, ip, device, now, expires_at)
    except Exception:  # noqa: BLE001 - still hand the key to the user
        log.exception("could not persist key")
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
    return jsonify({"status": "ok", "store": store.name})


@app.route("/robots.txt")
def robots():
    return app.response_class("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.route("/policy")
def policy():
    return render_template("policy.html", boot=build_boot("policy", now_ts()))


@app.route("/api/state")
def api_state():
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    reveal = session.get("reveal")
    payload = {"ok": True, "state": state_payload(now), "device": device[:8]}
    if reveal and now < reveal.get("reveal_until", 0):
        payload["key"] = reveal["key"]
        payload["key_left"] = max(0, reveal["expires_at"] - now)
        payload["reveal_left"] = max(0, reveal["reveal_until"] - now)
    return jsonify(payload)


@app.route("/api/start", methods=["POST"])
def api_start():
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    ip = client_ip(request)

    window_start, count, blocked_until = rate_snapshot(ip, now)

    if blocked_until > now:
        return jsonify({"ok": False, "error": "blocked", "retry_after": blocked_until - now}), 429
    if count >= DAILY_LIMIT:
        blocked_until = now + BLOCK_SECONDS
        store.rate_set(ip, window_start, count, blocked_until)
        log.info("blocked ip=%s after %s keys", ip, count)
        return jsonify({"ok": False, "error": "blocked", "retry_after": BLOCK_SECONDS}), 429

    if not (SHRTFLY_API_KEY or SHRTFLY_STATIC_URL):
        return jsonify({"ok": False, "error": "not_configured"}), 503

    cid = secrets.token_urlsafe(18)
    store.challenge_add(cid, ip, device, now, now + CHALLENGE_TTL_SECONDS)
    session["pending"] = cid

    claim_url = external_base() + "/claim?t=" + urllib.parse.quote(cid)

    if SHRTFLY_STATIC_URL:
        # One shared link for everyone (the visitor is matched by their cookie).
        short_url, mode = SHRTFLY_STATIC_URL, "static"
    elif SHRTFLY_API_KEY:
        short_url, err = shrtfly_shorten(claim_url)
        if not short_url:
            return jsonify({"ok": False, "error": "shortener", "detail": err}), 502
        mode = "shrtfly"
    else:
        return jsonify({"ok": False, "error": "not_configured"}), 503

    log.info("start ip=%s mode=%s", ip, mode)
    return jsonify({
        "ok": True,
        "url": short_url,
        "mode": mode,
        "min_confirm": MIN_CONFIRM_SECONDS,
        "challenge_ttl": CHALLENGE_TTL_SECONDS,
    })


@app.route("/claim")
def claim():
    now = now_ts()
    maybe_cleanup(now)
    device = get_device()
    ip = client_ip(request)

    cid = request.args.get("t") or session.get("pending")
    row = store.challenge_get(cid) if cid else None

    if not row:
        session["error"] = "expired"
        return redirect("/")

    c_ip, c_device, created_at, expires_at, used_at = row

    if used_at:
        session["error"] = "used"
        return redirect("/")
    if now > expires_at:
        session["error"] = "expired"
        return redirect("/")
    if c_device and device and c_device != device:
        # Opened on a different browser than the one that started the flow.
        session["error"] = "invalid"
        return redirect("/")
    if now - created_at < MIN_CONFIRM_SECONDS:
        # Back too fast: the ad step was skipped. Burn the challenge so waiting
        # and reloading the same link cannot pass it later.
        store.challenge_use(cid, now)
        log.info("unconfirmed ip=%s after %ss", ip, now - created_at)
        session["error"] = "unconfirmed"
        return redirect("/")

    window_start, count, blocked_until = rate_snapshot(ip, now)
    if count >= DAILY_LIMIT:
        blocked_until = now + BLOCK_SECONDS
        store.rate_set(ip, window_start, count, blocked_until)
        session["error"] = "limit"
        return redirect("/")

    store.challenge_use(cid, now)
    key, expires_at = issue_key(ip, device, now)
    store.rate_set(ip, window_start, count + 1, 0)

    session.pop("pending", None)
    session["reveal"] = {
        "key": key,
        "expires_at": expires_at,
        "reveal_until": now + REVEAL_SECONDS,
    }
    log.info("issued key ip=%s", ip)
    return redirect("/")


@app.route("/api/verify")
def api_verify():
    key = (request.args.get("key") or "").strip().upper()
    now = now_ts()
    row = store.key_get(key)
    if not row:
        return jsonify({"ok": True, "valid": False, "reason": "unknown"})
    issued_at, expires_at = row
    if now >= expires_at:
        try:
            store.key_delete(key)
        except Exception:  # noqa: BLE001
            pass
        return jsonify({"ok": True, "valid": False, "reason": "expired"})
    return jsonify({"ok": True, "valid": True, "expires_at": expires_at, "expires_in": expires_at - now})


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
