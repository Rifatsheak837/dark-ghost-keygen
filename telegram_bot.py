"""Telegram bot for Dark Ghost GetKey.

Button-driven: after /start the bot shows inline buttons (Get Key, Buy, My Keys,
Profile, Refer, Reset Key, Help) whose presses arrive as ``callback_query`` updates. The bot checks channel
membership, hands the user a signed single-use 15-minute task link that opens
the sponsor directly, and lets the user buy keys with DGC without visiting the
site. Coins are credited only by the site gateway after a verified sponsor
completion; max 3 per 12-hour round, which resets every 12 hours.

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
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("darkghost.telegram")

API_BASE = "https://api.telegram.org"
_link_lock = threading.Lock()
_link_hits = {}
LINK_MAX = 5          # links per user per minute
LINK_WINDOW = 60
_reset_wait_lock = threading.Lock()
_reset_waiting = {}
RESET_WAIT_SECONDS = 300

DEFAULT_CHANNELS = [
    {"chat": "@darkff62", "label": "Main Channel", "url": "https://t.me/darkff62"},
    {"chat": "@ffbdhacker_11", "label": "Official Group", "url": "https://t.me/ffbdhacker_11"},
    {"chat": "@darkff2and", "label": "2nd Channel (Files)", "url": "https://t.me/darkff2and"},
]

KEY_PRICES = [
    ("2 Hours", "2h", 1),
    ("12 Hours", "12h", 2),
    ("24 Hours", "24h", 3),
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
    except urllib.error.HTTPError as exc:
        description = "http %s" % exc.code
        try:
            parsed = json.loads(exc.read().decode("utf-8", "replace"))
            description = parsed.get("description") or description
        except Exception:  # noqa: BLE001
            pass
        log.warning("telegram api call failed: %s (%s)", method, description)
        return {"ok": False, "description": description}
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
        [btn_cb("My Keys", "mykeys"), btn_cb("Profile", "profile")],
        [btn_cb("Refer", "refer"), btn_cb("Reset Key", "reset")],
        [btn_cb("Help", "help")],
    ])


def join_keyboard():
    # Telegram rejects channel links in answerCallbackQuery (URL_INVALID), so
    # channel buttons must be URL buttons to open/join in one tap. The
    # "I've joined" button stays a callback so the bot can verify membership.
    rows = []
    for channel in channels():
        url = channel.get("url") or ("https://t.me/" + channel["chat"].lstrip("@"))
        rows.append([btn_url(channel.get("label") or channel["chat"], url)])
    rows.append([btn_cb("I've joined — Continue", "check")])
    return keyboard(rows)


def back_keyboard():
    return keyboard([[btn_cb("Back", "menu")]])


def reset_keyboard():
    return keyboard([[btn_cb("Cancel", "reset_cancel")]])


def task_keyboard(url):
    return keyboard([[btn_url("Open link", url)], [btn_cb("Back", "menu")]])


def buy_keyboard():
    rows = [[btn_cb("%s - %d DGC" % (label, cost), "buy:%s" % plan)]
            for label, plan, cost in KEY_PRICES]
    rows.append([btn_cb("Back", "menu")])
    return keyboard(rows)


# --------------------------------------------------------------------------- #
# Telegram API helpers
# --------------------------------------------------------------------------- #
def send_message(chat_id, text, keyboard_markup=None, parse_mode=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if keyboard_markup:
        payload["reply_markup"] = keyboard_markup
    return tg_api("sendMessage", payload)


def edit_message(chat_id, message_id, text, keyboard_markup=None, parse_mode=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if keyboard_markup:
        payload["reply_markup"] = keyboard_markup
    return tg_api("editMessageText", payload)


def answer_callback(callback_id, text=None, show_alert=False, url=None):
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
        payload["show_alert"] = bool(show_alert)
    if url:
        payload["url"] = url
    return tg_api("answerCallbackQuery", payload)


def _show(chat_id, message_id, text, keyboard_markup=None, parse_mode=None):
    """Edit the message in place; fall back to a new message if needed."""
    if message_id:
        result = edit_message(chat_id, message_id, text, keyboard_markup, parse_mode)
        description = (result.get("description") or "").lower()
        if result.get("ok") or "not modified" in description:
            return result
    return send_message(chat_id, text, keyboard_markup, parse_mode)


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
        "👻 DARK GHOST GETKEY 🔑\n\n"
        "🪙 Earn DG Coins by completing sponsor tasks and use them to get keys!\n\n"
        "💾 Your coins are automatically saved to your account.\n\n"
        "🔥 Earn, save & redeem! 😋👍🏻"
    )


def help_text():
    return (
        "Help\n\n"
        "Get Key — 15-minute task link\n"
        "Buy — buy a key with DGC\n"
        "My Keys — your active keys and expiry\n"
        "Profile — balance and task progress\n"
        "Refer — invite friends and earn DGC\n"
        "Reset Key — clear a key's device binding\n\n"
        "Rules: each verified task earns 1 DGC. Max 3 tasks per 12 hours; tasks reset every 12 hours."
    )


def task_text():
    return (
        "Complete the task below within %d minutes.\n\n"
        "Each verified task earns 1 DGC. Max 3 tasks per 12 hours; tasks reset every 12 hours."
    ) % (link_ttl() // 60)


def buy_text(status):
    lines = ["Choose a key to buy:"]
    if status is not None:
        lines += ["", "Wallet: %d DGC" % status["balance"]]
    return "\n".join(lines)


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
        "DGC: %s" % fmt_dgc(status["balance"]),
        "Tasks this round: %d/%d" % (status["tasks_window"], status.get("task_limit", 3)),
        "Tasks total: %d" % status["tasks_total"],
    ]
    if status["block_seconds_left"]:
        lines.append("Rest: %s" % _fmt_left(status["block_seconds_left"]))
    else:
        lines.append("Tasks left: %d" % status["tasks_left"])
    return "\n".join(lines)


def fmt_dgc(value):
    try:
        number = round(float(value or 0), 2)
    except (TypeError, ValueError):
        number = 0.0
    text = ("%.2f" % number).rstrip("0").rstrip(".")
    return text + " DGC"


def bot_link():
    return _env("TELEGRAM_BOT_URL", "https://t.me/Dark_Ghost_Key_bot").rstrip("/")


def profile_keyboard():
    return keyboard([
        [btn_cb("Back", "menu")],
    ])


def _refer_text(info, username=""):
    lines = ["Refer", ""]
    if info.get("referred_by"):
        who = info.get("referred_by_username")
        who = ("@" + who) if who else (info.get("referred_by_name") or "a user")
        lines.append("Referred by: %s" % who)
    else:
        lines.append("Referred by: not referred")
    lines.append("Referred users: %d" % int(info.get("referrals") or 0))
    lines.append("")
    lines.append("Your referral link:")
    lines.append("%s?start=%s" % (bot_link(), info.get("code") or ""))
    lines.append("")
    lines.append("When a new user joins all three channels with your link, you both get 0.5 DGC.")
    return "\n".join(lines)


def _refer_keyboard(code):
    link = "%s?start=%s" % (bot_link(), code or "")
    share = "https://t.me/share/url?url=%s&text=%s" % (
        urllib.parse.quote(link, safe=""),
        urllib.parse.quote("Join Dark Ghost GetKey and earn DG Coins with me!", safe=""),
    )
    return keyboard([
        [btn_url("Share link", share)],
        [btn_cb("Reset link", "refer_reset")],
        [btn_cb("Back", "menu")],
    ])


def _finish_referral(wallet, tg_id, now):
    """Credit a verified referral once and notify the referrer."""
    result = wallet.complete_referral(tg_id, now)
    if not result:
        return None
    try:
        send_message(
            result["referrer"],
            "New referral.\n+%s\nBalance: %s" % (
                fmt_dgc(result["reward"]), fmt_dgc(result["referrer_balance"]),
            ),
            menu_keyboard(),
        )
    except Exception:  # noqa: BLE001 - the credit already landed
        log.warning("could not notify referrer")
    return result


def _mykeys_text(keys, now):
    if not keys:
        return "My Keys\n\nNo active keys."
    lines = ["My Keys (%d)" % len(keys), ""]
    for index, row in enumerate(keys[:10], 1):
        expires_at = int(row.get("expires_at") or 0)
        expires = time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(expires_at))
        left = _fmt_left(expires_at - int(now))
        lines.append("%d. %s" % (index, row.get("key")))
        lines.append("   Expires: %s (%s left)" % (expires, left))
    if len(keys) > 10:
        lines.append("")
        lines.append("+ %d more" % (len(keys) - 10))
    return "\n".join(lines)


def _reset_wait_start(tg_id, now):
    with _reset_wait_lock:
        _reset_waiting[str(tg_id)] = int(now) + RESET_WAIT_SECONDS
        if len(_reset_waiting) > 2000:
            cutoff = int(now)
            for key in [k for k, exp in _reset_waiting.items() if exp <= cutoff]:
                _reset_waiting.pop(key, None)


def _reset_wait_active(tg_id, now):
    with _reset_wait_lock:
        exp = _reset_waiting.get(str(tg_id), 0)
        if exp and exp > int(now):
            return True
        if exp:
            _reset_waiting.pop(str(tg_id), None)
        return False


def _reset_wait_clear(tg_id):
    with _reset_wait_lock:
        _reset_waiting.pop(str(tg_id), None)


def reset_prompt_text():
    return (
        "Reset Key\n\n"
        "Send the key you want to reset (for example DARK-XXXXXXXXXXXXX).\n\n"
        "This clears the device binding so the key can be used on another device. "
        "The key's validity time is not changed."
    )


def _reset_result_text(result):
    if not isinstance(result, dict):
        return "Reset is temporarily unavailable. Please try again later."
    if result.get("ok"):
        key = result.get("key") or ""
        fields = result.get("fields") or []
        remaining = int(result.get("remaining") or 0)
        if not fields:
            return ("Key %s is not bound to a device. No reset was needed.\n"
                    "Resets left for this key: %d" % (key, remaining))
        return (
            "Key reset successfully.\n\n%s\n\n"
            "Device binding cleared. You can now use this key on another device.\n"
            "Resets left for this key: %d" % (key, remaining)
        )
    error = result.get("error")
    if error == "format":
        return "That doesn't look like a valid key. Send a key starting with DARK-."
    if error == "unknown":
        return "Key not found. Check the key and try again."
    if error == "capped":
        return "This key has reached the reset limit (%d)." % int(result.get("limit") or 3)
    if error == "rate":
        return "Too many reset attempts. Please try again later."
    if error == "backend" or error == "not_configured":
        return "Reset is temporarily unavailable. Please try again later."
    return "Could not reset that key. Please try again."


def _key_bought_text(result):
    hours = int(result.get("hours") or 0)
    expires = time.strftime("%d %b %Y, %H:%M UTC", time.gmtime(int(result.get("expires_at") or 0)))
    return (
        "Key purchased\n\n"
        "<code>%s</code>\n"
        "Valid for %d hours\n"
        "Expires: %s\n"
        "Balance: %s"
    ) % (result.get("key"), hours, expires, fmt_dgc(result.get("balance")))


def _bought_keyboard():
    return keyboard([
        [btn_cb("Buy another", "buy")],
        [btn_cb("Back", "menu")],
    ])


_ERROR_TEXT = {
    "return": "Task could not be verified. Start again from the bot.",
    "expired": "This task link has expired. Tap Get Key for a new one.",
    "used": "This task link was already used. Tap Get Key for a new one.",
    "unconfirmed": "The task was completed too quickly. Please try again.",
    "invalid": "Task could not be verified. Start again from the bot.",
    "limit": "Task limit reached. Try again later.",
    "backend": "Service is temporarily unavailable. Coins were not changed.",
}


def notify_result(chat_id, credited, balance, blocked_seconds=0):
    """Sent by the gateway when a Telegram user returns from a sponsor."""
    if blocked_seconds > 0 and credited:
        text = "Task complete.\n+1 DGC\nBalance: %s\n\n%s" % (
            fmt_dgc(balance), _block_text(blocked_seconds),
        )
    elif blocked_seconds > 0:
        text = "%s\nBalance: %s" % (_block_text(blocked_seconds), fmt_dgc(balance))
    elif credited:
        text = "Task complete.\n+1 DGC\nBalance: %s" % fmt_dgc(balance)
    else:
        text = "This sponsor was already credited.\nBalance: %s" % fmt_dgc(balance)
    result = send_message(chat_id, text, menu_keyboard())
    if not result.get("ok") and result.get("description") == "request failed":
        result = send_message(chat_id, text, menu_keyboard())
    return result


def send_error(chat_id, reason):
    text = _ERROR_TEXT.get(reason, _ERROR_TEXT["invalid"])
    return send_message(chat_id, text, menu_keyboard())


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


def make_task_url(wallet, tg_id, base_url, now):
    """Single-use task link that jumps straight to the sponsor."""
    token = wallet.make_link(tg_id, now, link_secret(), ttl=link_ttl())
    return "%s/tg/task/%s" % (base_url.rstrip("/"), token)


# --------------------------------------------------------------------------- #
# updates
# --------------------------------------------------------------------------- #
def _sender_fields(sender):
    first_name = (sender.get("first_name") or "").strip()
    username = sender.get("username") or ""
    return first_name, username


def handle_update(update, wallet, base_url, now=None, buy_func=None, reset_func=None):
    """Handle one Telegram update. Never raises into the webhook."""
    now = int(now if now is not None else time.time())
    if update.get("callback_query"):
        handle_callback(update, wallet, base_url, now, buy_func=buy_func)
        return
    message = update.get("message") or update.get("edited_message") or {}
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    # The bot only talks in private chats. Group/channel messages are ignored
    # so it never replies to people chatting in the channels it guards.
    chat_type = (chat.get("type") or "").lower()
    if chat_type and chat_type != "private":
        return
    if sender.get("is_bot"):
        return
    chat_id = chat.get("id")
    tg_id = sender.get("id")
    text = (message.get("text") or "").strip()
    if not chat_id or not tg_id or not text:
        return
    tg_id = str(int(tg_id))
    parts = text.split(None, 1)
    command = parts[0].split("@")[0].lower()
    payload = parts[1].strip() if len(parts) > 1 else ""
    # A pending Reset Key prompt consumes the next plain text message as the key.
    if (_reset_wait_active(tg_id, now)
            and not text.startswith("/")):
        _reset_wait_clear(tg_id)
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        wallet.touch(tg_id, *(_sender_fields(sender)), now)
        if not reset_func:
            send_message(chat_id, "Reset is temporarily unavailable. Please try again later.", menu_keyboard())
            return
        try:
            result = reset_func(tg_id, text, now)
        except Exception:  # noqa: BLE001 - always reply instead of silence
            log.exception("reset failed tg=%s", tg_id)
            result = {"ok": False, "error": "backend"}
        if isinstance(result, dict) and result.get("ok"):
            result = dict(result, key=(text.strip().upper().replace(" ", "")))
        send_message(chat_id, _reset_result_text(result), menu_keyboard())
        return
    known_commands = ("/start", "/getkey", "/buy", "/mykeys", "/profile", "/refer", "/reset", "/cancel", "/help")
    if command not in known_commands:
        # Anything that is not a known command is ignored (no reply, no API
        # call). A burst of random messages puts the user in a 30-minute rest.
        if wallet.enabled:
            wallet.bump_abuse(tg_id, now)
        return
    if wallet.enabled and wallet.abuse_blocked(tg_id, now):
        return
    first_name, username = _sender_fields(sender)

    # A referral link is a /start deep-link payload. Only a brand-new Telegram
    # user (no account yet) can be attached, and only once.
    new_user = False
    if command == "/start" and payload and wallet.enabled:
        new_user = wallet.is_new_user(tg_id)

    if wallet.enabled:
        if new_user:
            # Attach before touching so the attach sees the user as brand new.
            wallet.attach_referral(tg_id, payload, now)
        wallet.touch(tg_id, first_name, username, now)
        status = wallet.status(tg_id, now)
    else:
        status = None

    if command == "/start":
        if wallet.enabled and missing_channels(tg_id):
            send_message(chat_id, join_text(), join_keyboard())
            return
        reward = _finish_referral(wallet, tg_id, now) if wallet.enabled else None
        text_out = welcome_text()
        if reward:
            text_out += "\n\nReferral reward: +%s\nBalance: %s" % (
                fmt_dgc(reward["reward"]), fmt_dgc(reward["new_balance"]),
            )
        send_message(chat_id, text_out, menu_keyboard() if wallet.enabled else None)
    elif command == "/getkey":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        if status["block_seconds_left"] > 0:
            send_message(chat_id, _block_text(status["block_seconds_left"]))
            return
        if missing_channels(tg_id):
            send_message(chat_id, join_text(), join_keyboard())
            return
        reward = _finish_referral(wallet, tg_id, now)
        if reward:
            send_message(chat_id, "Referral reward: +%s\nBalance: %s" % (
                fmt_dgc(reward["reward"]), fmt_dgc(reward["new_balance"]),
            ), menu_keyboard())
        if not _can_make_link(tg_id, now):
            send_message(chat_id, "Too many link requests. Try again in a minute.")
            return
        url = make_task_url(wallet, tg_id, base_url, now)
        send_message(chat_id, task_text(), task_keyboard(url))
    elif command == "/buy":
        send_message(chat_id, buy_text(status), buy_keyboard())
    elif command == "/mykeys":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        keys = wallet.list_keys(tg_id, now)
        send_message(chat_id, _mykeys_text(keys, now), back_keyboard())
    elif command == "/profile":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        send_message(chat_id, _profile_text(status, sender), profile_keyboard())
    elif command == "/refer":
        if not wallet.enabled:
            send_message(chat_id, "Wallet is unavailable. Try again later.")
            return
        info = wallet.referral_info(tg_id)
        send_message(chat_id, _refer_text(info), _refer_keyboard(info["code"]))
    elif command == "/reset":
        _reset_wait_start(tg_id, now)
        send_message(chat_id, reset_prompt_text(), reset_keyboard())
    elif command == "/cancel":
        _reset_wait_clear(tg_id)
        send_message(chat_id, "Cancelled.", menu_keyboard() if wallet.enabled else None)
    elif command == "/help":
        send_message(chat_id, help_text(), back_keyboard() if wallet.enabled else None)


def handle_callback(update, wallet, base_url, now=None, buy_func=None):
    """Handle an inline-button press (callback_query)."""
    now = int(now if now is not None else time.time())
    callback = update.get("callback_query") or {}
    callback_id = callback.get("id")
    if not callback_id:
        return
    sender = callback.get("from") or {}
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_type = (chat.get("type") or "").lower()
    if chat_type and chat_type != "private":
        answer_callback(callback_id)
        return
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
    if wallet.abuse_blocked(tg_id, now):
        answer_callback(callback_id)
        return
    wallet.touch(tg_id, first_name, username, now)
    status = wallet.status(tg_id, now)

    if data == "menu":
        _reset_wait_clear(tg_id)
        answer_callback(callback_id)
        _show(chat_id, message_id, welcome_text(), menu_keyboard())
    elif data == "key":
        if status["block_seconds_left"] > 0:
            text = _block_text(status["block_seconds_left"])
            answer_callback(callback_id, text, True)
            _show(chat_id, message_id, text, back_keyboard())
            return
        if missing_channels(tg_id):
            answer_callback(callback_id, "Join all three channels first.", True)
            _show(chat_id, message_id, join_text(), join_keyboard())
            return
        if not _can_make_link(tg_id, now):
            answer_callback(callback_id, "Too many link requests. Try again in a minute.", True)
            return
        answer_callback(callback_id)
        url = make_task_url(wallet, tg_id, base_url, now)
        _show(chat_id, message_id, task_text(), task_keyboard(url))
    elif data == "buy":
        answer_callback(callback_id)
        _show(chat_id, message_id, buy_text(status), buy_keyboard())
    elif data.startswith("buy:"):
        plan = data.split(":", 1)[1]
        if not buy_func:
            answer_callback(callback_id, "Purchase is unavailable right now.", True)
            return
        try:
            result = buy_func(tg_id, plan, now)
        except Exception:  # noqa: BLE001 - always reply instead of silence
            log.exception("buy callback failed tg=%s plan=%s", tg_id, plan)
            answer_callback(callback_id, "Could not create the key. Please try again.", True)
            return
        if result.get("ok"):
            answer_callback(callback_id, "Key purchased.")
            _show(chat_id, message_id, _key_bought_text(result), _bought_keyboard(), parse_mode="HTML")
        elif result.get("error") == "balance":
            answer_callback(
                callback_id,
                "Not enough DGC. You have %d." % int(result.get("balance") or 0),
                True,
            )
        elif result.get("error") == "backend":
            answer_callback(callback_id, "Could not create the key. Coins refunded.", True)
        else:
            answer_callback(callback_id, "That plan is unavailable.", True)
    elif data == "mykeys":
        answer_callback(callback_id)
        keys = wallet.list_keys(tg_id, now)
        _show(chat_id, message_id, _mykeys_text(keys, now), back_keyboard())
    elif data == "reset":
        answer_callback(callback_id)
        _reset_wait_start(tg_id, now)
        _show(chat_id, message_id, reset_prompt_text(), reset_keyboard())
    elif data == "reset_cancel":
        _reset_wait_clear(tg_id)
        answer_callback(callback_id, "Cancelled.")
        _show(chat_id, message_id, welcome_text(), menu_keyboard())
    elif data == "refer":
        answer_callback(callback_id)
        info = wallet.referral_info(tg_id)
        _show(chat_id, message_id, _refer_text(info), _refer_keyboard(info["code"]))
    elif data == "refer_reset":
        try:
            wallet.rotate_ref_code(tg_id, now)
        except Exception:  # noqa: BLE001
            answer_callback(callback_id, "Could not reset the link. Try again later.", True)
            return
        answer_callback(callback_id, "New link created. The old link no longer works.")
        info = wallet.referral_info(tg_id)
        _show(chat_id, message_id, _refer_text(info), _refer_keyboard(info["code"]))
    elif data == "profile":
        answer_callback(callback_id)
        _show(chat_id, message_id, _profile_text(status, sender), profile_keyboard())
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
            reward = _finish_referral(wallet, tg_id, now)
            if reward:
                answer_callback(callback_id, "Channels verified. +%s" % fmt_dgc(reward["reward"]))
                text_out = welcome_text() + "\n\nReferral reward: +%s\nBalance: %s" % (
                    fmt_dgc(reward["reward"]), fmt_dgc(reward["new_balance"]),
                )
            else:
                answer_callback(callback_id, "Channels verified.")
                text_out = welcome_text()
            _show(chat_id, message_id, text_out, menu_keyboard())
    else:
        answer_callback(callback_id, "Unknown action.", True)
