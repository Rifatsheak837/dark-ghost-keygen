"""Telegram channel reactions, merged into the keygen service.

Ported from the separate telegram-reaction-bot service so one Render instance
handles the bot and the channel reactions. Only new posts in the main official
channel are reacted to (random emoji, one per bot). Everything else is ignored.

Bots come from the BOTS_JSON environment variable (same format as the old
service). Telegram gets 200 immediately; the reaction runs on a small daemon
worker pool so a slow Bot API call can never time out the webhook.
"""

import hmac
import json
import logging
import os
import queue
import random
import threading
import urllib.error
import urllib.request

from flask import Blueprint, abort, request

log = logging.getLogger("darkghost.reaction")

reaction_bp = Blueprint("reaction", __name__)

API_BASE = "https://api.telegram.org"
TIMEOUT = 10
EMOJI_LIST = [
    "👍", "🔥", "🥰", "👏", "😁",
    "🤔", "🎉", "🤩", "🙏", "👌",
    "💯", "⚡", "🏆", "😍", "🤗",
    "😎", "💋", "🎅", "🆒", "👀",
]

# Main official channel: DARK FF GHOST OFC (@darkff62)
DEFAULT_CHANNEL_ID = "-1002959602099"
DEFAULT_CHANNEL_USERNAME = "darkff62"

_used_lock = threading.Lock()
_used_emojis = {}
_workers_started = False
_work = queue.Queue(maxsize=500)


def _bots():
    raw = (os.environ.get("BOTS_JSON") or "").strip()
    if not raw:
        return {}
    try:
        items = json.loads(raw)
    except ValueError:
        log.error("BOTS_JSON is not valid JSON")
        return {}
    bots = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("slug") or not item.get("token"):
            continue
        bots[str(item["slug"])] = {
            "token": item["token"],
            "secret": item.get("secret", ""),
            "label": item.get("label", str(item["slug"]).upper()),
        }
    return bots


def _target_channel():
    channel_id = (os.environ.get("REACT_CHANNEL_ID") or DEFAULT_CHANNEL_ID).strip()
    username = (os.environ.get("REACT_CHANNEL_USERNAME") or DEFAULT_CHANNEL_USERNAME).strip().lower()
    return channel_id, username


def _is_main_channel(chat):
    if not isinstance(chat, dict):
        return False
    channel_id, username = _target_channel()
    if str(chat.get("id") or "") == str(channel_id):
        return True
    return bool(username) and (chat.get("username") or "").lower() == username


def _pick_unique_emoji(key):
    with _used_lock:
        used = _used_emojis.setdefault(key, set())
        pool = [emoji for emoji in EMOJI_LIST if emoji not in used]
        if not pool:
            pool = list(EMOJI_LIST)
            used.clear()
        emoji = random.choice(pool)
        used.add(emoji)
        if len(_used_emojis) > 2000:
            for old_key in list(_used_emojis)[:1000]:
                _used_emojis.pop(old_key, None)
        return emoji


def bot_api(token, method, payload=None, retries=2):
    """Call the Bot API for one of the reaction bots. Never logs the token."""
    url = "%s/bot%s/%s" % (API_BASE, token, method)
    data = json.dumps(payload or {}).encode("utf-8")
    last = "request failed"
    for _attempt in range(max(1, retries)):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = {"ok": False, "description": "HTTP %s" % exc.code}
            if exc.code < 500:
                return parsed
            last = parsed.get("description", "HTTP %s" % exc.code)
        except Exception:  # noqa: BLE001
            last = "network error"
    return {"ok": False, "description": last}


def _react(bot, chat_id, message_id):
    emoji = _pick_unique_emoji("%s:%s" % (chat_id, message_id))
    result = bot_api(bot["token"], "setMessageReaction", {
        "chat_id": chat_id,
        "message_id": message_id,
        "reaction": [{"type": "emoji", "emoji": emoji}],
    })
    if result.get("ok"):
        log.info("[%s] reacted %s on #%s", bot["label"], emoji, message_id)
    else:
        description = result.get("description", "unknown error")
        log.warning("[%s] reaction failed on #%s: %s", bot["label"], message_id, description)


def handle_update(bot, update):
    """React to a new post in the main channel; ignore everything else."""
    post = update.get("channel_post")
    if not isinstance(post, dict):
        return
    chat = post.get("chat") or {}
    if not _is_main_channel(chat):
        return
    _react(bot, chat.get("id"), post.get("message_id"))


def _worker():
    while True:
        bot, update = _work.get()
        try:
            handle_update(bot, update)
        except Exception:  # noqa: BLE001 - never kill the worker
            log.exception("reaction update failed")
        finally:
            _work.task_done()


def _ensure_workers():
    global _workers_started
    with _used_lock:
        if _workers_started:
            return
        _workers_started = True
    for index in range(3):
        threading.Thread(target=_worker, name="dg-react-%s" % index, daemon=True).start()


@reaction_bp.route("/react/health")
def react_health():
    return {"ok": True, "bots": sorted(_bots().keys())}


@reaction_bp.route("/react/webhook/<slug>", methods=["POST"])
def react_webhook(slug):
    bot = _bots().get(slug)
    if not bot:
        abort(404)
    secret = (bot.get("secret") or "").strip()
    sent = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
    if not secret or not hmac.compare_digest(sent, secret):
        abort(403)
    update = request.get_json(silent=True) or {}
    _ensure_workers()
    try:
        _work.put_nowait((bot, update))
    except queue.Full:
        log.warning("reaction queue full; dropping update for %s", slug)
    return "ok", 200
