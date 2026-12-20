"""Persistent DGC wallet for Telegram users.

Stored in Firebase Realtime Database under ``darkghostTg`` with an append-only
ledger. Every balance change runs under a process lock and is written in one
multi-path update (atomic). The service runs a single gunicorn worker, so this
is safe; if it is ever scaled to multiple workers, move this store to Postgres.

Paths
-----
accounts/<tg_id>                  {balance, created_at, updated_at}
earnings/<tg_id>/<YYYY-MM-DD>/<provider>   one entry per sponsor per UTC day
ledger/<tg_id>/<entry_id>         {delta, reason, ref, at, balance}
links/<nonce>                     {tg_id, exp, used_at}   single-use login links
"""

import hashlib
import hmac
import logging
import secrets
import threading
import time

log = logging.getLogger("darkghost.wallet")

TASK_LIMIT = 4                 # completions before the rest block
TASK_WINDOW_SECONDS = 12 * 3600
BLOCK_SECONDS = 12 * 3600      # rest after the 4th completion


class Wallet:
    def __init__(self, firebase, node="darkghostTg"):
        self.firebase = firebase
        self.node = node.strip("/")
        self._lock = threading.RLock()

    @property
    def enabled(self):
        return bool(self.firebase is not None and self.firebase.enabled)

    # low level ------------------------------------------------------------- #
    def _get(self, path):
        return self.firebase._call("GET", "%s/%s" % (self.node, path.strip("/")))

    def _patch(self, updates):
        payload = {"%s/%s" % (self.node, key.strip("/")): value for key, value in updates.items()}
        self.firebase._call("PATCH", "", payload)

    # balance --------------------------------------------------------------- #
    def balance(self, tg_id):
        if not self.enabled:
            return 0
        account = self._get("accounts/%s" % tg_id) or {}
        try:
            return int(account.get("balance") or 0)
        except (TypeError, ValueError):
            return 0

    def account(self, tg_id):
        if not self.enabled:
            return {}
        data = self._get("accounts/%s" % tg_id)
        return data if isinstance(data, dict) else {}

    def credit(self, tg_id, provider, now, amount=1, limit=TASK_LIMIT,
               window_seconds=TASK_WINDOW_SECONDS, block_seconds=BLOCK_SECONDS):
        """Add a coin once per sponsor in the current 12-hour window.

        Four completions trigger a 12-hour rest (``blocked_until``). Returns
        ``(balance, credited, status)`` where status is ``ok``, ``repeat`` or
        ``blocked``.
        """
        if not self.enabled:
            raise RuntimeError("wallet is not configured")
        now = int(now)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = int(account.get("balance") or 0)
            blocked_until = int(account.get("blocked_until") or 0)
            if blocked_until > now:
                return balance, False, "blocked"
            window_start = int(account.get("window_start") or 0)
            providers = account.get("window_providers") or {}
            if not isinstance(providers, dict):
                providers = {}
            if not window_start or now - window_start >= window_seconds:
                window_start = now
                providers = {}
            if provider in providers:
                return balance, False, "repeat"
            if len(providers) >= limit:
                return balance, False, "blocked"
            new_balance = balance + int(amount)
            providers = dict(providers)
            providers[provider] = now
            tasks_total = int(account.get("tasks_total") or 0) + 1
            next_block = now + int(block_seconds) if len(providers) >= limit else 0
            entry = "%d-%s" % (int(now * 1000), secrets.token_hex(3))
            self._patch({
                "accounts/%s/balance" % tg_id: new_balance,
                "accounts/%s/updated_at" % tg_id: now,
                "accounts/%s/window_start" % tg_id: window_start,
                "accounts/%s/window_providers" % tg_id: providers,
                "accounts/%s/tasks_total" % tg_id: tasks_total,
                "accounts/%s/blocked_until" % tg_id: next_block,
                "ledger/%s/%s" % (tg_id, entry): {
                    "delta": int(amount),
                    "reason": "sponsor",
                    "ref": provider,
                    "at": now,
                    "balance": new_balance,
                },
            })
            return new_balance, True, "ok"

    def status(self, tg_id, now, limit=TASK_LIMIT, window_seconds=TASK_WINDOW_SECONDS):
        """Return the wallet summary the bot needs for /profile and blocking."""
        now = int(now)
        account = self.account(tg_id) if self.enabled else {}
        balance = int(account.get("balance") or 0)
        blocked_until = int(account.get("blocked_until") or 0)
        if blocked_until <= now:
            blocked_until = 0
        window_start = int(account.get("window_start") or 0)
        providers = account.get("window_providers") or {}
        if not isinstance(providers, dict):
            providers = {}
        if not window_start or now - window_start >= window_seconds:
            window_start = 0
            providers = {}
        used = len(providers)
        return {
            "balance": balance,
            "tasks_total": int(account.get("tasks_total") or 0),
            "tasks_window": used,
            "providers": sorted(providers.keys()),
            "tasks_left": 0 if blocked_until else max(0, limit - used),
            "blocked_until": blocked_until,
            "block_seconds_left": max(0, blocked_until - now) if blocked_until else 0,
            "first_name": account.get("first_name") or "",
            "username": account.get("username") or "",
        }

    def is_blocked(self, tg_id, now):
        return self.status(tg_id, now)["block_seconds_left"] > 0

    def touch(self, tg_id, first_name, username, now):
        """Store the Telegram profile fields for /profile (best effort)."""
        if not self.enabled:
            return
        with self._lock:
            self._patch({
                "accounts/%s/first_name" % tg_id: first_name or "",
                "accounts/%s/username" % tg_id: username or "",
                "accounts/%s/updated_at" % tg_id: int(now),
            })

    # anti-harassment: random non-command messages are ignored and blocked
    def bump_abuse(self, tg_id, now, limit=5, window_seconds=600, block_seconds=1800):
        """Count one random message. Returns True when the user becomes blocked."""
        if not self.enabled:
            return False
        now = int(now)
        with self._lock:
            record = self._get("abuse/%s" % tg_id) or {}
            if not isinstance(record, dict):
                record = {}
            if int(record.get("blocked_until") or 0) > now:
                return True
            start = int(record.get("window_start") or 0)
            count = int(record.get("count") or 0)
            if not start or now - start >= window_seconds:
                start, count = now, 0
            count += 1
            blocked_until = now + int(block_seconds) if count >= limit else 0
            self._patch({
                "abuse/%s" % tg_id: {
                    "window_start": start,
                    "count": 0 if blocked_until else count,
                    "blocked_until": blocked_until,
                    "updated_at": now,
                },
            })
            return bool(blocked_until)

    def abuse_blocked(self, tg_id, now):
        if not self.enabled:
            return False
        record = self._get("abuse/%s" % tg_id) or {}
        if not isinstance(record, dict):
            return False
        return int(record.get("blocked_until") or 0) > int(now)

    # purchased keys (for /mykeys) ----------------------------------------- #
    def add_key(self, tg_id, key, plan, hours, created_at, expires_at):
        if not self.enabled:
            return
        with self._lock:
            self._patch({
                "keys/%s/%s" % (tg_id, key): {
                    "plan": plan,
                    "hours": int(hours),
                    "created_at": int(created_at),
                    "expires_at": int(expires_at),
                },
            })

    def list_keys(self, tg_id, now):
        """Active keys for this user, newest expiry first; expired ones are deleted."""
        if not self.enabled:
            return []
        now = int(now)
        data = self._get("keys/%s" % tg_id) or {}
        if not isinstance(data, dict):
            return []
        active = []
        stale = []
        for key, meta in data.items():
            meta = meta if isinstance(meta, dict) else {}
            expires_at = int(meta.get("expires_at") or 0)
            if expires_at > now:
                active.append({
                    "key": key,
                    "plan": meta.get("plan") or "",
                    "hours": int(meta.get("hours") or 0),
                    "created_at": int(meta.get("created_at") or 0),
                    "expires_at": expires_at,
                })
            else:
                stale.append(key)
        if stale:
            with self._lock:
                self._patch({"keys/%s/%s" % (tg_id, key): None for key in stale})
        active.sort(key=lambda row: row["expires_at"])
        return active

    def spend(self, tg_id, cost, now, reason="buy", ref=""):
        if not self.enabled:
            raise RuntimeError("wallet is not configured")
        cost = int(cost)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = int(account.get("balance") or 0)
            if balance < cost:
                return False
            new_balance = balance - cost
            entry = "%d-%s" % (int(now * 1000), secrets.token_hex(3))
            self._patch({
                "accounts/%s/balance" % tg_id: new_balance,
                "accounts/%s/updated_at" % tg_id: int(now),
                "ledger/%s/%s" % (tg_id, entry): {
                    "delta": -cost,
                    "reason": reason,
                    "ref": ref,
                    "at": int(now),
                    "balance": new_balance,
                },
            })
            return True

    def refund(self, tg_id, amount, now, reason="refund", ref=""):
        if not self.enabled:
            raise RuntimeError("wallet is not configured")
        amount = int(amount)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = int(account.get("balance") or 0)
            new_balance = balance + amount
            entry = "%d-%s" % (int(now * 1000), secrets.token_hex(3))
            self._patch({
                "accounts/%s/balance" % tg_id: new_balance,
                "accounts/%s/updated_at" % tg_id: int(now),
                "ledger/%s/%s" % (tg_id, entry): {
                    "delta": amount,
                    "reason": reason,
                    "ref": ref,
                    "at": int(now),
                    "balance": new_balance,
                },
            })
            return new_balance

    def history(self, tg_id, limit=10):
        if not self.enabled:
            return []
        data = self._get("ledger/%s" % tg_id) or {}
        if not isinstance(data, dict):
            return []
        rows = [row for row in data.values() if isinstance(row, dict)]
        rows.sort(key=lambda row: int(row.get("at") or 0), reverse=True)
        return rows[:limit]

    # single-use login links ------------------------------------------------ #
    def _sign(self, secret, payload):
        return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:40]

    def make_link(self, tg_id, now, secret, ttl=600):
        """Create a signed, single-use link token for one Telegram user."""
        if not self.enabled:
            raise RuntimeError("wallet is not configured")
        tg_id = str(int(tg_id))
        nonce = secrets.token_hex(12)
        expires_at = int(now) + int(ttl)
        payload = "%s.%s.%s" % (tg_id, nonce, expires_at)
        token = "%s.%s" % (payload, self._sign(secret, payload))
        with self._lock:
            self._patch({
                "links/%s" % nonce: {"tg_id": tg_id, "exp": expires_at, "used_at": 0},
            })
        return token

    def consume_link(self, token, now, secret):
        """Return the tg_id for a valid unused token, else None."""
        if not self.enabled or not token:
            return None
        parts = token.split(".")
        if len(parts) != 4:
            return None
        tg_id, nonce, expires_text, signature = parts
        if not tg_id.isdigit():
            return None
        payload = ".".join(parts[:3])
        if not hmac.compare_digest(signature, self._sign(secret, payload)):
            return None
        try:
            expires_at = int(expires_text)
        except ValueError:
            return None
        if expires_at < int(now):
            return None
        with self._lock:
            record = self._get("links/%s" % nonce) or {}
            if not isinstance(record, dict):
                return None
            if record.get("used_at"):
                return None
            if str(record.get("tg_id") or "") != tg_id:
                return None
            if int(record.get("exp") or 0) < int(now):
                return None
            self._patch({"links/%s/used_at" % nonce: int(now)})
            return tg_id

    def prune_links(self, now):
        """Drop used or expired link records older than an hour."""
        if not self.enabled:
            return 0
        links = self._get("links") or {}
        if not isinstance(links, dict):
            return 0
        stale = []
        for nonce, record in links.items():
            if not isinstance(record, dict):
                continue
            if int(record.get("exp") or 0) + 3600 < int(now):
                stale.append(nonce)
        if not stale:
            return 0
        with self._lock:
            self._patch({"links/%s" % nonce: None for nonce in stale})
        return len(stale)
