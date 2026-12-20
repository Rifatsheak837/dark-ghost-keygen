"""Darkghost Admin — reseller console for the Darkghost key service.

A small, private site where resellers sign in, see every key in Firebase, and
create new keys that are charged against their own balance. Nothing secret is
ever rendered: the service account lives only in the environment.
"""

import functools
import hashlib
import hmac
import ipaddress
import logging
import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .firebase import Firebase, FirebaseError
from .store import AdminStore, check_password, hash_password, load_resellers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("darkghost.admin")

app = Flask(__name__)


def _num_env(name, default):
    try:
        return float((os.environ.get(name) or "").strip() or default)
    except (TypeError, ValueError):
        return float(default)


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
app.secret_key = (
    (os.environ.get("ADMIN_SECRET_KEY") or os.environ.get("SECRET_KEY") or "").strip()
    or secrets.token_hex(32)
)
app.config.update(
    SESSION_COOKIE_NAME="dg_admin_session",
    SESSION_COOKIE_PATH="/Dark/Ghost/Admin/Panel",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(os.environ.get("COOKIE_SECURE", "1") != "0"),
    PERMANENT_SESSION_LIFETIME=int(_num_env("SESSION_DAYS", 7)) * 86400,
    MAX_CONTENT_LENGTH=32 * 1024,
)

BRAND = os.environ.get("BRAND_NAME", "Darkghost Admin")
PRICE_PER_DAY = _num_env("PRICE_PER_DAY", 10)
MIN_PRICE = _num_env("MIN_PRICE", 10)
DAY_STEP_HOURS = _num_env("DAY_STEP_HOURS", 12)   # half-day pricing steps
REWARD_AMOUNT = _num_env("REWARD_AMOUNT", 5)
REWARD_HOURS = _num_env("REWARD_HOURS", 24)
DEFAULT_BALANCE = _num_env("DEFAULT_BALANCE", 150)
KEY_PREFIX = os.environ.get("KEY_PREFIX", "DARK-")
KEY_ALPHABET = os.environ.get("KEY_ALPHABET", "23456789ABCDEFGHJKLMNPQRSTUVWXYZ")
KEY_BODY_LEN = int(_num_env("KEY_BODY_LEN", 13))
KEY_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,63}$")
# What the app's database already uses for an unlimited-device key.
UNLIMITED_ACCESS = (os.environ.get("UNLIMITED_ACCESS") or "∞").strip()
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,23}$")

# The accounts defined in RESELLERS_JSON are the owners (role admin). They are
# never charged and can manage everyone. Resellers live in Firebase and are
# created from the owner's Resellers tab.
OWNERS = {k: v for k, v in load_resellers().items() if v.get("role") == "admin"}
firebase = Firebase()
store = AdminStore(firebase, records_file="data/records.jsonl", fallback_file="data/state.json")

ACCESS_MAX_FIXED = -1
if firebase.enabled:
    try:
        ACCESS_MAX_FIXED = int(firebase.backfill_access_max())
        if ACCESS_MAX_FIXED:
            log.info("backfilled accessMax for %d key(s)", ACCESS_MAX_FIXED)
    except Exception:
        log.exception("accessMax backfill failed")

_login_lock = threading.Lock()
_login_hits = {}
LOGIN_MAX = int(_num_env("LOGIN_MAX", 10))
LOGIN_WINDOW = int(_num_env("LOGIN_WINDOW_SECONDS", 600))

_sweep_lock = threading.Lock()
_last_sweep = 0.0
_write_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def now_ts():
    return int(time.time())


def _finite_float(raw, default=0.0):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) else float(default)


def _pw_fingerprint(stored):
    return hashlib.sha256((stored or "").encode("utf-8")).hexdigest()[:16]


def new_key_value():
    body = "".join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_BODY_LEN))
    return KEY_PREFIX + body


def price_for_days(days):
    """₹10 for up to one day, then ₹10 per half day started (1.5 → ₹15)."""
    try:
        days = float(days)
    except (TypeError, ValueError, OverflowError):
        return MIN_PRICE
    if not math.isfinite(days):
        return float("inf")
    hours = max(0.0, days) * 24
    steps = max(2.0, float(int(hours / DAY_STEP_HOURS + 0.999999)))
    return max(MIN_PRICE, steps * (PRICE_PER_DAY / 2.0))


def csrf_token():
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        session["csrf"] = token
    return token


def check_csrf():
    sent = (request.form.get("csrf") or "").strip()
    good = session.get("csrf") or ""
    if not good or not hmac.compare_digest(sent, good):
        abort(400)


def current_user():
    if "user_obj" in g:
        return g.user_obj
    user = None
    name = session.get("user")
    if name:
        owner = OWNERS.get(name.lower())
        if owner:
            if session.get("pw_fp") == _pw_fingerprint(owner.get("password")):
                user = {
                    "name": owner["name"],
                    "username": name.lower(),
                    "role": "admin",
                    "unlimited": True,
                    "balance": None,
                }
        else:
            record = store.get_account(name)
            expires_at = int((record or {}).get("expires_at") or 0)
            if record and expires_at and expires_at <= now_ts():
                # Enforce account expiry on every request, not just on sweeps.
                store.delete_account(name)
                record = None
            if (record and not record.get("banned")
                    and session.get("pw_fp") == _pw_fingerprint(record.get("password_hash"))):
                user = {
                    "name": record.get("name") or name,
                    "username": name,
                    "role": "reseller",
                    "unlimited": False,
                    "balance": float(record.get("balance", DEFAULT_BALANCE)),
                }
    g.user_obj = user
    return user


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def owner_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            return redirect(url_for("login", next=request.path))
        if not user.get("unlimited"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def client_ip():
    def clean(value):
        value = (value or "").strip()
        if not value:
            return ""
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return ""
    for header in ("CF-Connecting-IP", "True-Client-IP"):
        value = clean((request.headers.get(header) or "").split(",")[0])
        if value:
            return value
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        value = clean(forwarded.split(",")[0])
        if value:
            return value
    return clean(request.remote_addr) or "0.0.0.0"


def login_allowed(ip, username):
    key = "%s|%s" % (ip, username.lower())
    now = now_ts()
    with _login_lock:
        start, count = _login_hits.get(key, (now, 0))
        if now - start >= LOGIN_WINDOW:
            start, count = now, 0
        count += 1
        _login_hits[key] = (start, count)
        if len(_login_hits) > 5000:
            for stale in [k for k, v in _login_hits.items() if now - v[0] > LOGIN_WINDOW * 2]:
                _login_hits.pop(stale, None)
        return count <= LOGIN_MAX


def run_sweep():
    """Retire expired keys and stamp their records, at most once a minute."""
    global _last_sweep
    now = now_ts()
    with _sweep_lock:
        if now - _last_sweep < 60:
            return
        _last_sweep = now
    if not firebase.enabled:
        return
    try:
        retired = firebase.cleanup_expired(now)
        if retired:
            store.mark_expired(retired, now)
            log.info("retired %s expired key(s)", len(retired))
    except FirebaseError:
        log.warning("expiry sweep failed")
    # Reseller accounts with an end date are removed once they run out.
    try:
        for username, account in store.list_accounts().items():
            expires_at = int(account.get("expires_at") or 0)
            if expires_at and expires_at <= now:
                store.delete_account(username)
                log.info("reseller account expired and removed: %s", username)
    except Exception:  # noqa: BLE001
        log.warning("account expiry sweep failed")


def key_rows():
    keys = firebase.list_keys() if firebase.enabled else {}
    issued = firebase.list_issued() if firebase.enabled else {}
    now = now_ts()
    rows = []
    for key, info in keys.items():
        info = info if isinstance(info, dict) else {}
        meta = issued.get(key) if isinstance(issued.get(key), dict) else {}
        expires_at = int((meta or {}).get("expiresAt") or 0)
        created_at = int((meta or {}).get("createdAt") or 0)
        rows.append({
            "key": key,
            "reseller": info.get("resellerName") or "",
            "reseller_id": info.get("resellerId") or "",
            "status": info.get("status") or "",
            "access": info.get("access") or "",
            "created_at": created_at,
            "expires_at": expires_at,
            "expired": bool(expires_at and expires_at <= now),
        })
    rows.sort(key=lambda r: (r["created_at"] or 0, r["key"]), reverse=True)
    return rows


def owned_by(user, row):
    if user and user.get("unlimited"):
        return True
    if not user:
        return False
    rid = (row.get("reseller_id") or "").strip().lower()
    if rid:
        return rid == user["username"].lower()
    return (row.get("reseller") or "").lower() == user["name"].lower()


# --------------------------------------------------------------------------- #
# filters
# --------------------------------------------------------------------------- #
@app.template_filter("money")
def money(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "₹0"
    text = ("%.2f" % value).rstrip("0").rstrip(".")
    return "₹" + (text or "0")


@app.template_filter("dt")
def dt(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return "—"
    if not value:
        return "—"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M")


@app.template_filter("ago")
def ago(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return "—"
    if not value:
        return "—"
    seconds = value - now_ts()
    future = seconds > 0
    seconds = abs(seconds)
    if seconds < 60:
        text = "%ds" % seconds
    elif seconds < 3600:
        text = "%dm" % (seconds // 60)
    elif seconds < 86400:
        text = "%dh %dm" % (seconds // 3600, (seconds % 3600) // 60)
    else:
        text = "%dd %dh" % (seconds // 86400, (seconds % 86400) // 3600)
    return ("in " + text) if future else (text + " ago")


@app.template_filter("access")
def access_label(value):
    text = str(value if value is not None else "").strip()
    if not text:
        return "—"
    if text in ("∞", "unlimited", "Unlimited"):
        return "Unlimited"
    try:
        count = int(float(text))
    except (TypeError, ValueError):
        return text
    if count <= 1:
        return "1 device"
    return "%d devices" % count


@app.context_processor
def inject_globals():
    return {"brand": BRAND, "user": current_user(), "csrf_token": csrf_token}


# --------------------------------------------------------------------------- #
# headers
# --------------------------------------------------------------------------- #
@app.after_request
def harden(resp):
    if request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=86400"
    else:
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' "
        "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    if request.is_secure or (request.headers.get("X-Forwarded-Proto") or "").lower() == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


# --------------------------------------------------------------------------- #
# auth routes
# --------------------------------------------------------------------------- #
@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("dashboard"))
    error = None
    username = ""
    if request.method == "POST":
        check_csrf()
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        ip = client_ip()
        if not login_allowed(ip, username):
            error = "Too many attempts. Please wait a few minutes."
        else:
            owner = OWNERS.get(username.lower())
            if owner and check_password(owner["password"], password):
                session.clear()
                session["user"] = username.lower()
                session["csrf"] = secrets.token_urlsafe(24)
                session["pw_fp"] = _pw_fingerprint(owner["password"])
                session.permanent = True
                log.info("owner login user=%s ip=%s", username, ip)
                return redirect(url_for("dashboard"))

            record = store.get_account(username)
            expires_at = int((record or {}).get("expires_at") or 0)
            if record and expires_at and expires_at <= now_ts():
                store.delete_account(username)
                error = "This account has expired."
                log.info("expired login attempt user=%s ip=%s", username, ip)
            elif record and record.get("banned"):
                error = "This account has been banned."
                log.info("banned login attempt user=%s ip=%s", username, ip)
            elif record and check_password(record.get("password_hash", ""), password):
                session.clear()
                session["user"] = username.strip().lower()
                session["csrf"] = secrets.token_urlsafe(24)
                session["pw_fp"] = _pw_fingerprint(record.get("password_hash"))
                session.permanent = True
                claimed, _balance, _ = store.claim_reward(
                    username, REWARD_AMOUNT, REWARD_HOURS, now_ts(),
                    default=record.get("balance", DEFAULT_BALANCE),
                )
                if claimed:
                    flash("Daily login reward: +%s" % money(REWARD_AMOUNT), "reward")
                log.info("reseller login user=%s ip=%s reward=%s", username, ip, claimed)
                return redirect(url_for("dashboard"))
            else:
                error = "Wrong username or password."
                log.info("login failed user=%s ip=%s", username, ip)
    return render_template("login.html", brand=BRAND, error=error, username=username)


@app.route("/logout", methods=["POST"])
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------- #
# app routes
# --------------------------------------------------------------------------- #
@app.route("/")
@login_required
def dashboard():
    user = current_user()
    run_sweep()
    rows = key_rows()
    unlimited = bool(user.get("unlimited"))
    if unlimited:
        balance = None
        next_reward = None
    else:
        balance = store.get_balance(user["username"], default=user["balance"])["balance"]
        next_reward = max(
            store.get_balance(user["username"], default=user["balance"])["last_reward_at"] + REWARD_HOURS * 3600,
            now_ts(),
        )
    mine = [r for r in rows if (r["reseller"] or "").lower() == user["name"].lower()]
    active = [r for r in mine if not r["expired"] and r["status"] == "active"]
    records = store.list_records()[:5]
    reseller_count = len(store.list_accounts()) if unlimited else 0
    return render_template(
        "dashboard.html",
        brand=BRAND,
        user=user,
        balance=balance,
        unlimited=unlimited,
        rows=rows,
        mine=mine,
        active_count=len(active),
        next_reward=next_reward,
        reward_amount=REWARD_AMOUNT,
        records=records,
        reseller_count=reseller_count,
        store_name=store.name,
        firebase_ok=firebase.enabled,
    )


@app.route("/keys")
@login_required
def keys():
    user = current_user()
    run_sweep()
    rows = key_rows()
    names = sorted({(r["reseller"] or "") for r in rows if r["reseller"]}, key=str.lower)
    selected = (request.args.get("reseller") or "").strip()
    if selected:
        rows = [r for r in rows if (r["reseller"] or "").lower() == selected.lower()]
    return render_template(
        "keys.html",
        brand=BRAND,
        user=user,
        rows=rows,
        names=names,
        selected_reseller=selected,
        store_name=store.name,
        firebase_ok=firebase.enabled,
    )


@app.route("/keys/new", methods=["GET", "POST"])
@login_required
def new_key():
    user = current_user()
    unlimited = bool(user.get("unlimited"))
    balance = None if unlimited else store.get_balance(user["username"], default=user["balance"])["balance"]
    error = None
    form = {"key": "", "status": "active", "unit": "days", "value": "1", "access": "1"}
    if request.method == "POST":
        check_csrf()
        form["key"] = (request.form.get("key") or "").strip().upper()
        form["status"] = (request.form.get("status") or "active").strip().lower()
        form["unit"] = (request.form.get("unit") or "days").strip().lower()
        if form["unit"] not in ("hours", "days"):
            form["unit"] = "days"
        form["value"] = (request.form.get("value") or "1").strip()
        # Owners pick a device count (a high number behaves like unlimited).
        if unlimited:
            raw_devices = (request.form.get("devices") or "1").strip()
            try:
                devices = int(float(raw_devices))
            except (ValueError, OverflowError):
                devices = 0
            form["access"] = str(max(1, min(devices, 9999)))
        access = form["access"]
        amount = _finite_float(form["value"], 0.0)
        hours = amount if form["unit"] == "hours" else amount * 24
        days = hours / 24.0
        cost = (price_for_days(days)
                if math.isfinite(amount) and days <= 3650 else float("inf"))

        if not firebase.enabled:
            error = "The Firebase backend is not available right now."
        elif not KEY_RE.match(form["key"]):
            error = "Use 3–64 letters, numbers, dashes or underscores."
        elif form["status"] not in ("active", "inactive"):
            error = "Choose active or inactive."
        elif not math.isfinite(cost):
            error = "Enter a valid validity period."
        elif form["unit"] == "hours" and not (1 <= hours <= 8760):
            error = "Hour validity must be between 1 and 8760 hours."
        elif form["unit"] == "days" and not (0.5 <= amount <= 365):
            error = "Day validity must be between 0.5 and 365 days."
        else:
            # Serialize creation and the balance charge so two concurrent
            # requests from one reseller cannot both spend the same credit.
            with _write_lock:
                if not unlimited:
                    balance = store.get_balance(
                        user["username"], default=user["balance"]
                    )["balance"]
                if not unlimited and cost > balance:
                    error = "Not enough balance: this key costs %s, you have %s." % (
                        money(cost), money(balance),
                    )
                else:
                    existing = firebase.list_keys()
                    if form["key"] in existing:
                        error = "That key already exists."
                    else:
                        created = now_ts()
                        expires_at = created + int(round(hours * 3600))
                        try:
                            firebase.create_key(
                                form["key"], user["name"], form["status"], access,
                                created, expires_at, reseller_id=user["username"],
                            )
                        except FirebaseError:
                            log.exception("could not create key")
                            error = "Could not save the key. Please try again."
                        else:
                            if not unlimited:
                                store.set_balance(user["username"], balance - cost,
                                                  default=user["balance"])
                            store.add_record({
                                "key": form["key"],
                                "reseller": user["name"],
                                "reseller_username": user["username"],
                                "status": form["status"],
                                "access": access,
                                "cost": cost,
                                "days": round(days, 6),
                                "hours": round(hours, 3),
                                "unit": form["unit"],
                                "amount": amount,
                                "created_at": created,
                                "expires_at": expires_at,
                                "deleted_at": None,
                                "deleted_by": None,
                                "owner_key": unlimited,
                            })
                            log.info("key created user=%s key=%s... cost=%s hours=%s",
                                     user["name"], form["key"][:6], cost, hours)
                            flash("Key %s created for %s." % (form["key"], money(cost)), "ok")
                            return redirect(url_for("keys"))
    return render_template(
        "new_key.html",
        brand=BRAND,
        user=user,
        balance=balance,
        unlimited=unlimited,
        error=error,
        form=form,
        price_per_day=PRICE_PER_DAY,
        min_price=MIN_PRICE,
        generated=new_key_value() if request.method == "GET" else "",
    )


@app.route("/keys/<key>/status", methods=["POST"])
@login_required
def key_status(key):
    check_csrf()
    user = current_user()
    rows = {r["key"]: r for r in key_rows()}
    row = rows.get(key)
    if not row:
        abort(404)
    if not owned_by(user, row):
        abort(403)
    new_status = "inactive" if row["status"] == "active" else "active"
    try:
        firebase.set_key_status(key, new_status)
    except FirebaseError:
        flash("Could not change the status.", "error")
    else:
        flash("Key %s is now %s." % (key, new_status), "ok")
    return redirect(url_for("keys"))


@app.route("/keys/<key>/delete", methods=["POST"])
@login_required
def key_delete(key):
    check_csrf()
    user = current_user()
    rows = {r["key"]: r for r in key_rows()}
    row = rows.get(key)
    if not row:
        abort(404)
    if not owned_by(user, row):
        abort(403)
    try:
        firebase.delete_key(key)
    except FirebaseError:
        flash("Could not delete the key.", "error")
    else:
        record = store.find_record_for_key(key)
        if record:
            store.update_record(record["id"], {"deleted_at": now_ts(), "deleted_by": user["name"]})
        flash("Key %s deleted." % key, "ok")
        log.info("key deleted user=%s key=%s...", user["name"], key[:6])
    return redirect(url_for("keys"))


@app.route("/records")
@login_required
def records():
    user = current_user()
    run_sweep()
    rows = store.list_records()
    if not user.get("unlimited"):
        me = user["username"].lower()
        display = user["name"].lower()
        rows = [
            r for r in rows
            if ((r.get("reseller_username") or "").lower() == me
                or (not r.get("reseller_username") and (r.get("reseller") or "").lower() == display))
        ]
    return render_template(
        "records.html", brand=BRAND, user=user, rows=rows, store_name=store.name,
    )


# --------------------------------------------------------------------------- #
# owner-only: reseller management
# --------------------------------------------------------------------------- #
@app.route("/resellers")
@owner_required
def resellers():
    user = current_user()
    accounts = {
        key: acc for key, acc in store.list_accounts().items()
        if key not in OWNERS and acc.get("role") != "admin"
    }
    # How many keys each reseller made, and how much they spent. Records carry
    # the stable username, so display-name collisions cannot merge two people.
    stats_by_reseller = {}
    for record in store.list_records():
        owner = (record.get("reseller_username") or record.get("reseller") or "").lower()
        stats = stats_by_reseller.setdefault(owner, {"total": 0, "active": 0, "spent": 0.0})
        stats["total"] += 1
        stats["spent"] += float(record.get("cost") or 0)
    for row in key_rows():
        owner = (row.get("reseller_id") or row.get("reseller") or "").lower()
        stats = stats_by_reseller.setdefault(owner, {"total": 0, "active": 0, "spent": 0.0})
        if not row["expired"] and row["status"] == "active":
            stats["active"] += 1
    rows = []
    for key, acc in accounts.items():
        display = acc.get("name") or key
        stats = stats_by_reseller.get(key, {"total": 0, "active": 0, "spent": 0.0})
        expires_at = int(acc.get("expires_at") or 0)
        rows.append({
            "username": key,
            "name": display,
            "balance": float(acc.get("balance", 0)),
            "banned": bool(acc.get("banned")),
            "created_at": int(acc.get("created_at") or 0),
            "created_by": acc.get("created_by") or "",
            "role": acc.get("role") or "reseller",
            "legacy": not bool(acc.get("password_hash")),
            "expires_at": expires_at,
            "expired": bool(expires_at and expires_at <= now_ts()),
            "keys_total": stats["total"],
            "keys_active": stats["active"],
            "spent": stats["spent"],
        })
    rows.sort(key=lambda r: r["name"].lower())
    return render_template(
        "resellers.html", brand=BRAND, user=user, rows=rows, default_balance=DEFAULT_BALANCE,
    )


@app.route("/resellers/add", methods=["POST"])
@owner_required
def reseller_add():
    check_csrf()
    user = current_user()
    username = (request.form.get("username") or "").strip().lower()
    name = (request.form.get("name") or username).strip()
    password = request.form.get("password") or ""
    balance = _finite_float(request.form.get("balance") or DEFAULT_BALANCE,
                            DEFAULT_BALANCE)
    duration = (request.form.get("duration") or "7").strip()
    if duration == "never":
        account_days = 0.0
    elif duration == "custom":
        account_days = _finite_float(request.form.get("custom_days") or 0, 0.0)
    else:
        account_days = _finite_float(duration, 0.0)
    existing = store.get_account(username)
    legacy = bool(existing) and not existing.get("password_hash")
    taken_name = False
    wanted = name.strip().lower()
    for owner_key, owner_acc in OWNERS.items():
        if (owner_acc.get("name") or owner_key).strip().lower() == wanted:
            taken_name = True
    for other_key, other in store.list_accounts().items():
        if other_key == username:
            continue
        if ((other.get("name") or other_key).strip().lower()) == wanted:
            taken_name = True
    if not USERNAME_RE.match(username):
        flash("Username: 3–24 characters, letters, numbers, dashes or underscores.", "error")
    elif len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
    elif username in OWNERS or (existing and not legacy):
        flash("That username already exists.", "error")
    elif taken_name:
        flash("That display name is already used by another reseller.", "error")
    elif balance < 0:
        flash("Starting balance cannot be negative.", "error")
    elif duration != "never" and (account_days <= 0 or account_days > 3650):
        flash("Account duration must be between 1 and 3650 days, or Never.", "error")
    else:
        now = now_ts()
        expires_at = now + int(account_days * 86400) if account_days > 0 else 0
        keep_balance = float(existing.get("balance", 0)) if legacy and existing.get("balance") else balance
        store.save_account(username, {
            "name": name,
            "username": username,
            "role": "reseller",
            "password_hash": hash_password(password),
            "balance": round(keep_balance, 2),
            "last_reward_at": int(existing.get("last_reward_at") or 0) if legacy else 0,
            "banned": False,
            "created_at": now,
            "created_by": user["name"],
            "expires_at": expires_at,
        })
        flash("Reseller %s added%s." % (
            name,
            " for %s day(s)" % int(account_days) if expires_at else " (no expiry)",
        ), "ok")
        log.info("reseller added %s by %s days=%s legacy=%s", username, user["name"], account_days, legacy)
    return redirect(url_for("resellers"))


@app.route("/resellers/<username>/credit", methods=["POST"])
@owner_required
def reseller_credit(username):
    check_csrf()
    user = current_user()
    account = store.get_account(username)
    if not account:
        abort(404)
    amount = abs(_finite_float(request.form.get("amount") or 0, 0.0))
    direction = (request.form.get("direction") or "add").strip()
    if amount <= 0:
        flash("Enter an amount greater than zero.", "error")
    elif amount > 1000000:
        flash("Amount is too large.", "error")
    else:
        balance = float(account.get("balance", 0))
        if direction == "remove":
            balance = max(0.0, balance - amount)
            verb = "Removed"
        else:
            balance += amount
            verb = "Added"
        store.set_balance(username, balance, default=balance)
        flash("%s %s for %s. New balance %s." % (
            verb, money(amount), account.get("name") or username, money(balance),
        ), "ok")
        log.info("credit %s %s %s by %s", direction, amount, username, user["name"])
    return redirect(url_for("resellers"))


@app.route("/resellers/<username>/ban", methods=["POST"])
@owner_required
def reseller_ban(username):
    check_csrf()
    account = store.get_account(username)
    if not account:
        abort(404)
    account["banned"] = not bool(account.get("banned"))
    store.save_account(username, account)
    flash("%s is now %s." % (
        account.get("name") or username, "banned" if account["banned"] else "active",
    ), "ok")
    log.info("reseller ban toggle %s -> %s", username, account["banned"])
    return redirect(url_for("resellers"))


@app.route("/resellers/<username>/password", methods=["POST"])
@owner_required
def reseller_password(username):
    check_csrf()
    account = store.get_account(username)
    if not account:
        abort(404)
    password = request.form.get("password") or ""
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
    else:
        account["password_hash"] = hash_password(password)
        store.save_account(username, account)
        flash("Password updated for %s." % (account.get("name") or username), "ok")
    return redirect(url_for("resellers"))


@app.route("/resellers/<username>/delete", methods=["POST"])
@owner_required
def reseller_delete(username):
    check_csrf()
    user = current_user()
    account = store.get_account(username)
    if not account:
        abort(404)
    display = account.get("name") or username
    purge = request.form.get("purge") == "on"
    store.delete_account(username)
    keys_removed = 0
    records_removed = 0
    if purge and firebase.enabled:
        try:
            for key, info in firebase.list_keys().items():
                info = info or {}
                rid = (info.get("resellerId") or "").lower()
                name = (info.get("resellerName") or "").lower()
                matches = (rid == username.lower()) if rid else (name == display.lower())
                if matches:
                    firebase.delete_key(key)
                    keys_removed += 1
        except FirebaseError:
            log.warning("could not purge keys for %s", username)
        for record in list(store.list_records()):
            rec_id = (record.get("reseller_username") or "").lower()
            rec_name = (record.get("reseller") or "").lower()
            matches = (rec_id == username.lower()) if rec_id else (rec_name == display.lower())
            if matches:
                store.delete_record(record["id"])
                records_removed += 1
    flash("Deleted %s%s." % (
        display,
        " and %s key(s)/%s record(s)" % (keys_removed, records_removed) if purge else " (keys kept)",
    ), "ok")
    log.info("reseller deleted %s by %s purge=%s", username, user["name"], purge)
    return redirect(url_for("resellers"))


# --------------------------------------------------------------------------- #
# owner-only: activity
# --------------------------------------------------------------------------- #
@app.route("/activity")
@owner_required
def activity():
    user = current_user()
    run_sweep()
    accounts = {
        key: acc for key, acc in store.list_accounts().items()
        if key not in OWNERS and acc.get("role") != "admin"
    }
    rows = key_rows()
    records = store.list_records()

    team = {}
    for key, acc in accounts.items():
        team[key] = {
            "username": key,
            "name": acc.get("name") or key,
            "balance": float(acc.get("balance", 0)),
            "banned": bool(acc.get("banned")),
            "current": True,
            "keys": 0,
            "active_keys": 0,
            "last_key_at": 0,
            "spent": 0.0,
        }
    # A record carries the stable username; old records only have the display
    # name, so fall back to it. Anything without a live account is a former
    # reseller and is labelled as such instead of looking like a duplicate.
    by_display = {(acc.get("name") or key).lower(): key for key, acc in accounts.items()}
    for record in records:
        rid = (record.get("reseller_username") or "").lower()
        if not rid:
            rid = by_display.get((record.get("reseller") or "").lower(), (record.get("reseller") or "").lower())
        if not rid:
            continue
        entry = team.get(rid)
        if entry is None:
            entry = team[rid] = {
                "username": rid,
                "name": record.get("reseller") or rid,
                "balance": None,
                "banned": False,
                "current": False,
                "keys": 0,
                "active_keys": 0,
                "last_key_at": 0,
                "spent": 0.0,
            }
        entry["keys"] += 1
        entry["spent"] += float(record.get("cost") or 0)
        entry["last_key_at"] = max(entry["last_key_at"], int(record.get("created_at") or 0))
    for row in rows:
        rid = (row.get("reseller_id") or "").lower()
        if not rid:
            rid = by_display.get((row.get("reseller") or "").lower(), (row.get("reseller") or "").lower())
        entry = team.get(rid)
        if entry and not row["expired"] and row["status"] == "active":
            entry["active_keys"] += 1

    team_rows = sorted(
        team.values(),
        key=lambda e: (not e["current"], -e["keys"], e["name"].lower()),
    )
    return render_template(
        "activity.html",
        brand=BRAND,
        user=user,
        team=team_rows,
        records=records,
        total_keys=len(rows),
        reseller_count=len(accounts),
        banned_count=sum(1 for a in accounts.values() if a.get("banned")),
        active_keys=sum(1 for r in rows if not r["expired"] and r["status"] == "active"),
    )


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "store": store.name,
        "firebase": firebase.enabled,
        "owners": len(OWNERS),
        "resellers": len(store.list_accounts()) if firebase.enabled else 0,
        "access_max_fixed": ACCESS_MAX_FIXED,
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
