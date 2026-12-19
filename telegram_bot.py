"""Telegram bot for Dark Ghost GetKey.

The bot is a front door: it checks channel membership, hands the user a signed
single-use link to the keygen site (15-minute lifetime), shows the wallet
balance and the key prices. Coins are credited only by the keygen server after
a verified sponsor completion, and four completions trigger a 12-hour rest.

Environment (all server-side, never logged):
  TELEGRAM_BOT_TOKEN        bot token from @BotFather
  TELEGRAM_WEBHOOK_SECRET   secret_token Telegram sends back on every update
  TELEGRAM_LINK_SECRET      HMAC key for login links (falls back to SECRET_KEY)
  TELEGRAM_LINK_TTL         link lifetime in seconds (default 900 = 15 min)
  TELEGRAM_CHANNELS         optional JSON list of required channels
"""

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request

log = logging.getLogger("darkghost.telegram")

API_BASE = "https://api.telegram.org"
_link_lock = threading.Lock()
_link_hits = {}
LINK_MAX = 5          # links per user per minute
LINK_WINDOW = 60

DEFAULT_CHANNELS = [
    {"chat": "@darkff62", "label": "📢 Main Channel", "url": "https://t.me/darkff62"},
    {"chat": "@ffbdhacker_11", "label": "👥 Official Group", "url": "https://t.me/ffbdhacker_11"},
    {"chat": "@darkff2and", "label": "📂 2nd Channel (Files)", "url": "https://t.me/darkff2and"},
]

KEY_PRICES = [
    ("6 hours", 1),
    ("12 hours", 2),
    ("24 hours", 3),
]


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def bot_token():
    return _env("TELEGRAM_BOT_TOKEN")


def webhook_secret():
    return _env("TELEGRAM_WEBHOOK_SECRET")


def link_secret():
    explicit = _env("TELEGRAM_LINK_SECRET")
    if explicit:
        return explicit
    base = _env("SECRET_KEY") or "darkghost-dev"
    return hmac.new(base.encode("utf-8"), b"tg-link-v1", hashlib.sha256).hexdigest()


def link_ttl():
    try:
        return max(60, int(_env("TELEGRAM_LINK_TTL", "900") or 900))
    except ValueError:
        return 900


def channels():
    raw = _env("TELEGRAM_CHANNELS")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return [c for c in data if isinstance(c, dict) and c.get("chat")]
        except ValueError:
            log.warning("TELEGRAM_CHANNELS is not valid JSON; using defaults")
    return DEFAULT_CHANNELS


def tg_api(method, payload=None, timeout=15):
    """Call the Telegram Bot API. Never includes the token in logs/errors."""
    token = bot_token()
    if not token:
        return {"ok": False, "description": "bot token is not configured"}
    url = "%s/bot%s/%s" % (API_BASE, token, method)
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - never leak the token
        log.warning("telegram api call failed: %s", method)
        return {"ok": False, "description": "request failed"}


def send_message(chat_id, text, buttons=None):
    """Send text with optional inline URL buttons [(label, url), ...]."""
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": label, "url": url}] for label, url in buttons]
        }
    return tg_api("sendMessage", payload)


# --------------------------------------------------------------------------- #
# membership
# --------------------------------------------------------------------------- #
def is_member(tg_id, chat):
    result = tg_api("getChatMember", {"chat_id": chat, "user_id": int(tg_id)})
    if result.get("ok"):
        member = result.get("result") or {}
        status = member.get("status")
        if status in ("creator", "administrator", "member"):
            return True
        if status == "restricted" and member.get("is_member"):
            return True
        return False
    description = (result.get("description") or "").lower()
    if "user not found" in description or "member not found" in description or "participant" in description:
        return False
    # The bot must be an administrator in all three chats to read membership.
    # Until then the gate stays closed and the log says why.
    log.warning("membership check unavailable for %s: %s", chat, description)
    return False


def missing_channels(tg_id):
    return [channel for channel in channels() if not is_member(tg_id, channel["chat"])]


def join_text():
    return (
        "👻🔑 DARK GHOST GETKEY BOT\n\n"
        "⚠️ Please join all our official channels before generating your key!\n\n"
        "📢 Official Channels & Group:\n\n"
        "👉 Main Channel: https://t.me/darkff62\n"
        "👉 Official Group: https://t.me/ffbdhacker_11\n"
        "👉 2nd Channel (Files): https://t.me/darkff2and\n\n"
        "✅ Once joined, you're ready to get your key! 😋👍🏻\n\n"
        "Then send /getkey to start."
    )


def join_buttons():
    return [(channel.get("label") or channel["chat"], channel.get("url") or ("https://t.me/" + channel["chat"].lstrip("@")))
            for channel in channels()]


def welcome_text():
    return (
        "👻🔑 DARK GHOST GETKEY\n\n"
        "Earn DG Coins by completing a sponsor step, then spend them on keys.\n"
        "Your coins stay in your wallet.\n\n"
        "/getkey — get your personal task link (4 tasks, then a 12h rest)\n"
        "/buy — key prices\n"
        "/profile — your coins and completed tasks\n"
        "/help — all commands"
    )


def help_text():
    return (
        "Commands:\n"
        "/getkey — open the site and earn coins / get a key\n"
        "/buy — key prices\n"
        "/profile — your name, username, coins and tasks\n"
        "/start — welcome\n"
        "/help — this message\n\n"
        "Rules: 4 tasks max, then 12 hours rest. Each task gives 1 DGC.\n"
        "Coins are earned only after a verified sponsor step on the site."
    )


# --------------------------------------------------------------------------- #
# links
# --------------------------------------------------------------------------- #
def _can_make_link(tg_id, now):
    with _link_lock:
        start, count = _link_hits.get(tg_id, (now, 0))
        if now - start >= LINK_WINDOW:
            start, count = now, 0
        count += 1
        _link_hits[tg_id] = (start, count)
        if len(_link_hits) > 5000:
            for key in [k for k, v in _link_hits.items() if now - v[0] > LINK_WINDOW * 2]:
                _link_hits.pop(key, None)
        return count <= LINK_MAX


def make_link_url(wallet, tg_id, base_url, now, to=None):
    token = wallet.make_link(tg_id, now, link_secret(), ttl=link_ttl())
    url = "%s/tg/%s" % (base_url.rstrip("/"), token)
    if to:
        url += "?to=" + to
    return url


def _block_text(seconds):
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if seconds % 60 and minutes == 0:
        minutes = 1
    return (
        "⛔ You finished all challenges.\n"
        "Come back in %d hour %d minute." % (hours, minutes)
    )


def _profile_text(status, sender):
    first = (sender.get("first_name") or "").strip()
    last = (sender.get("last_name") or "").strip()
    name = (first + " " + last).strip() or "—"
    username = sender.get("username")
    lines = [
        "👤 Profile",
        "",
        "Name: %s" % name,
        "Username: %s" % (("@" + username) if username else "—"),
        "DGC: %d" % status["balance"],
        "Tasks completed: %d" % status["tasks_total"],
        "Tasks this round: %d / 4" % status["tasks_window"],
    ]
    if status["block_seconds_left"]:
        lines.append("Rest: %s" % _block_text(status["block_seconds_left"]).split("\n")[1])
    else:
        lines.append("Tasks left: %d" % status["tasks_left"])
    return "\n".join(lines)


def _buy_text(status):
    lines = ["🛒 Key prices", ""]
    for label, cost in KEY_PRICES:
        lines.append("• %s — %d DGC" % (label, cost))
    lines.append("")
    if status is not None:
        lines.append("Your wallet: %d DGC" % status["balance"])
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# updates
# --------------------------------------------------------------------------- #
def handle_update(update, wallet, base_url, now=None):
    """Handle one Telegram update. Never raises into the webhook."""
    now = int(now if now is not None else time.time())
    message = update.get("message") or update.get("edited_message") or {}
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    tg_id = sender.get("id")
    text = (message.get("text") or "").strip()
    if not chat_id or not tg_id or not text:
        return
    tg_id = str(int(tg_id))
    command = text.split()[0].split("@")[0].lower()
    first_name = (sender.get("first_name") or "").strip()
    username = sender.get("username") or ""

    if wallet.enabled:
        wallet.touch(tg_id, first_name, username, now)
        status = wallet.status(tg_id, now)
        # Resting users get the countdown on any message, as requested.
        if status["block_seconds_left"] > 0:
            send_message(chat_id, _block_text(status["block_seconds_left"]))
            return
    else:
        status = None

    if command == "/start":
        if wallet.enabled and missing_channels(tg_id):
            send_message(chat_id, join_text(), join_buttons())
            return
        send_message(chat_id, welcome_text())
    elif command == "/getkey":
        if not wallet.enabled:
            send_message(chat_id, "The wallet is not configured yet. Please try again later.")
            return
        if missing_channels(tg_id):
            send_message(chat_id, join_text(), join_buttons())
            return
        if not _can_make_link(tg_id, now):
            send_message(chat_id, "Too many link requests. Please wait a minute and try again.")
            return
        url = make_link_url(wallet, tg_id, base_url, now)
        send_message(
            chat_id,
            "🎯 Your task link is ready.\n"
            "Complete a sponsor step to earn 1 DGC. You can do up to 4 tasks.\n"
            "This link works once and expires in %d minutes." % (link_ttl() // 60),
            [("Open GETKEY", url)],
        )
    elif command == "/buy":
        buttons = []
        if wallet.enabled:
            url = make_link_url(wallet, tg_id, base_url, now, to="buy")
            buttons.append(("Open shop", url))
        send_message(chat_id, _buy_text(status), buttons)
    elif command == "/profile":
        if not wallet.enabled:
            send_message(chat_id, "The wallet is not configured yet. Please try again later.")
            return
        send_message(chat_id, _profile_text(status, sender))
    elif command == "/help":
        send_message(chat_id, help_text())
    else:
        send_message(chat_id, "Send /getkey to get your task link, /buy for prices, or /help for all commands.")
