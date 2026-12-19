"""Telegram bot for Dark Ghost GetKey.

Button-driven: after /start the bot shows inline buttons (Get Key, Buy, Profile,
Help) whose presses arrive as ``callback_query`` updates. The bot checks channel
membership, hands the user a signed single-use 15-minute link to the keygen site
and shows the permanent DGC wallet. Coins are credited only by the site after a
verified sponsor completion; four completions trigger a 12-hour rest.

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
    {"chat": "@darkff62", "label": "Main Channel", "url": "https://t.me/darkff62"},
    {"chat": "@ffbdhacker_11", "label": "Official Group", "url": "https://t.me/ffbdhacker_11"},
    {"chat": "@darkff2and", "label": "2nd Channel (Files)", "url": "https://t.me/darkff2and"},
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


# --------------------------------------------------------------------------- #
# inline keyboards
# --------------------------------------------------------------------------- #
def btn_cb(label, data):
    return {"text": label, "callback_data": data}


def btn_url(label, url):
    return {"text": label, "url": url}


def keyboard(rows):
    return {"inline_keyboard": rows}


def menu_keyboard():
    return keyboard([
        [btn_cb("Get Key", "key"), btn_cb("Buy", "buy")],
        [btn_cb("Profile", "profile"), btn_cb("Help", "help")],
    ])


def join_keyboard():
    rows = []
    for channel in channels():
        url = channel.get("url") or ("https://t.me/" + channel["chat"].lstrip("@"))
        rows.append([btn_url(channel.get("label") or channel["chat"], url)])
    rows.append([btn_cb("I've joined — Continue", "check")])
    return keyboard(rows)


def back_keyboard():
    return keyboard([[btn_cb("Back", "menu")]])


def task_keyboard(url):
    return keyboard([[btn_url("Open GetKey", url)], [btn_cb("Back", "menu")]])


def shop_keyboard(url):
    rows = [[btn_url("Open shop", url)]] if url else []
    rows.append([btn_cb("Back", "menu")])
    return keyboard(rows)


# --------------------------------------------------------------------------- #
# Telegram API helpers
# --------------------------------------------------------------------------- #
def send_message(chat_id, text, keyboard_markup=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if keyboard_markup:
        payload["reply_markup"] = keyboard_markup
    return tg_api("sendMessage", payload)


def edit_message(chat_id, message_id, text, keyboard_markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if keyboard_markup:
        payload["reply_markup"] = keyboard_markup
    return tg_api("editMessageText", payload)


def answer_callback(callback_id, text=None, show_alert=False):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
        payload["show_alert"] = bool(show_alert)
    return tg_api("answerCallbackQuery", payload)


def _show(chat_id, message_id, text, keyboard_markup=None):
    """Edit the message in place; fall back to a new message if needed."""
    if message_id:
        result = edit_message(chat_id, message_id, text, keyboard_markup)
        description = (result.get("description") or "").lower()
        if result.get("ok") or "not modified" in description:
            return result
    return send_message(chat_id, text, keyboard_markup)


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
    log.warning("membership check unavailable for %s: %s", chat, description)
    return False


def missing_channels(tg_id):
    return [channel for channel in channels() if not is_member(tg_id, channel["chat"])]


# --------------------------------------------------------------------------- #
# text
# --------------------------------------------------------------------------- #
def join_text():
    return (
        "Dark Ghost GetKey\n\n"
        "Join all three official channels to continue:\n"
        "• Main Channel\n"
        "• Official Group\n"
        "• 2nd Channel (Files)\n\n"
        "After joining, tap “I've joined — Continue”."
    )


def welcome_text():
    return (
        "Dark Ghost GetKey\n\n"
        "Earn DG Coins by completing sponsor tasks and spend them on keys.\n"
        "Your coins are saved to your account."
    )


def help_text():
    return (
        "Help\n\n"
        "Get Key — personal 15-minute task link\n"
        "Buy — key prices\n"
        "Profile — balance and tasks\n\n"
        "Rules: each verified task earns 1 DGC. Up to 4 tasks, then a 12-hour rest."
    )


def task_text():
    return (
        "Task link ready.\n"
        "Valid for %d minutes, single use.\n"
        "Each verified task earns 1 DGC. Up to 4 tasks, then a 12-hour rest."
    ) % (link_ttl() // 60)


def _fmt_left(seconds):
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if seconds % 60 and minutes == 0:
        minutes = 1
    if hours and minutes:
        return "%dh %dm" % (hours, minutes)
    if hours:
        return "%dh" % hours
    return "%dm" % minutes


def _block_text(seconds):
    return "Task limit reached.\nTry again in %s." % _fmt_left(seconds)


def _profile_text(status, sender):
    first = (sender.get("first_name") or status.get("first_name") or "").strip()
    last = (sender.get("last_name") or "").strip()
    name = (first + " " + last).strip() or "—"
    username = sender.get("username") or status.get("username")
    lines = [
        "Profile",
        "",
        "Name: %s" % name,
        "Username: %s" % (("@" + username) if username else "—"),
        "DGC: %d" % status["balance"],
        "Tasks this round: %d/4" % status["tasks_window"],
        "Tasks total: %d" % status["tasks_total"],
    ]
    if status["block_seconds_left"]:
        lines.append("Rest: %s" % _fmt_left(status["block_seconds_left"]))
    else:
        lines.append("Tasks left: %d" % status["tasks_left"])
    return "\n".join(lines)


def _buy_text(status):
    lines = ["Key prices", ""]
    for label, cost in KEY_PRICES:
        lines.append("%s — %d DGC" % (label, cost))
    if status is not None:
        lines.append("")
        lines.append("Wallet: %d DGC" % status["balance"])
    return "\n".join(lines)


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


# --------------------------------------------------------------------------- #
# updates
# --------------------------------------------------------------------------- #
def _sender_fields(sender):
    first_name = (sender.get("first_name") or "").strip()
    username = sender.get("username") or ""
    return first_name, username


def _blocked_reply(wallet, chat_id, tg_id, now, callback_id=None):
    status = wallet.status(tg_id, now)
    if status["block_seconds_left"] <= 0:
        return False
    text = _block_text(status["block_seconds_left"])
    if callback_id:
        answer_callback(callback_id, text, True)
        return True
    send_message(chat_id, text)
    return True


def handle_update(update, wallet, base_url, now=None):
    """Handle one Telegram update. Never raises into the webhook."""
    now = int(now if now is not None else time.time())
    if update.get("callback_query"):
        handle_callback(update, wallet, base_url, now)
        return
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
    first_name, username = _sender_fields(sender)

    if wallet.enabled:
        wallet.touch(tg_id, first_name, username, now)
        if _blocked_reply(wallet, chat_id, tg_id, now):
            return
        status = wallet.status(tg_id, now)
    else:
        status = None

    if command == "/start":
        if wallet.enabled and missing_channels(tg_id):
            send_message(chat_id, join_text(), join_keyboard())
            return
        send_message(chat_id, welcome_text(), menu_keyboard() if wallet.enabled else None)
    elif command == "/getkey":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        if missing_channels(tg_id):
            send_message(chat_id, join_text(), join_keyboard())
            return
        if not _can_make_link(tg_id, now):
            send_message(chat_id, "Too many link requests. Try again in a minute.")
            return
        url = make_link_url(wallet, tg_id, base_url, now)
        send_message(chat_id, task_text(), task_keyboard(url))
    elif command == "/buy":
        url = make_link_url(wallet, tg_id, base_url, now, to="buy") if wallet.enabled else None
        send_message(chat_id, _buy_text(status), shop_keyboard(url))
    elif command == "/profile":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        send_message(chat_id, _profile_text(status, sender), back_keyboard())
    elif command == "/help":
        send_message(chat_id, help_text(), back_keyboard() if wallet.enabled else None)
    else:
        send_message(chat_id, "Unknown command. Use the buttons or /help.",
                     menu_keyboard() if wallet.enabled else None)


def handle_callback(update, wallet, base_url, now=None):
    """Handle an inline-button press (callback_query)."""
    now = int(now if now is not None else time.time())
    callback = update.get("callback_query") or {}
    callback_id = callback.get("id")
    if not callback_id:
        return
    sender = callback.get("from") or {}
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id") or sender.get("id")
    message_id = message.get("message_id")
    tg_id = sender.get("id")
    data = (callback.get("data") or "").strip()
    if not tg_id or not chat_id:
        answer_callback(callback_id)
        return
    tg_id = str(int(tg_id))
    first_name, username = _sender_fields(sender)

    if not wallet.enabled:
        answer_callback(callback_id, "Wallet is unavailable. Try again later.", True)
        return
    wallet.touch(tg_id, first_name, username, now)
    status = wallet.status(tg_id, now)
    if status["block_seconds_left"] > 0:
        answer_callback(callback_id, _block_text(status["block_seconds_left"]), True)
        _show(chat_id, message_id, _block_text(status["block_seconds_left"]), back_keyboard())
        return

    if data == "menu":
        answer_callback(callback_id)
        _show(chat_id, message_id, welcome_text(), menu_keyboard())
    elif data == "key":
        if missing_channels(tg_id):
            answer_callback(callback_id, "Join all three channels first.", True)
            _show(chat_id, message_id, join_text(), join_keyboard())
            return
        if not _can_make_link(tg_id, now):
            answer_callback(callback_id, "Too many link requests. Try again in a minute.", True)
            return
        answer_callback(callback_id)
        url = make_link_url(wallet, tg_id, base_url, now)
        _show(chat_id, message_id, task_text(), task_keyboard(url))
    elif data == "buy":
        answer_callback(callback_id)
        url = make_link_url(wallet, tg_id, base_url, now, to="buy")
        _show(chat_id, message_id, _buy_text(status), shop_keyboard(url))
    elif data == "profile":
        answer_callback(callback_id)
        _show(chat_id, message_id, _profile_text(status, sender), back_keyboard())
    elif data == "help":
        answer_callback(callback_id)
        _show(chat_id, message_id, help_text(), back_keyboard())
    elif data == "check":
        missing = missing_channels(tg_id)
        if missing:
            names = ", ".join((channel.get("label") or channel["chat"]) for channel in missing)
            answer_callback(callback_id, "Not joined yet: " + names, True)
            _show(chat_id, message_id, join_text(), join_keyboard())
        else:
            answer_callback(callback_id, "Channels verified.")
            _show(chat_id, message_id, welcome_text(), menu_keyboard())
    else:
        answer_callback(callback_id, "Unknown action.", True)
