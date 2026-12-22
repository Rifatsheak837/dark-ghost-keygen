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

TASK_LIMIT = 3                 # max completions per 12-hour round
TASK_WINDOW_SECONDS = 12 * 3600
BLOCK_SECONDS = 12 * 3600      # kept for callers; rest ends with the round
REFERRAL_REWARD = 0.5          # DGC for each side of a successful referral
REFERRAL_PENDING_TTL = 3 * 3600  # pending referrals expire after 3 hours
REF_WORDS = ("ghost", "dark", "key", "dgc", "shadow", "spirit", "phantom", "specter")


def _amount(value):
    """Balances are stored with up to 2 decimals (0.5 DGC referral rewards)."""
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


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
        return _amount(account.get("balance"))

    def account(self, tg_id):
        if not self.enabled:
            return {}
        data = self._get("accounts/%s" % tg_id)
        return data if isinstance(data, dict) else {}

    def credit(self, tg_id, provider, now, amount=1, limit=TASK_LIMIT,
               window_seconds=TASK_WINDOW_SECONDS, block_seconds=BLOCK_SECONDS):
        """Add a coin once per sponsor in the current 12-hour round.

        Each round starts with the first task and resets exactly 12 hours later,
        even if fewer than three tasks were completed. Completing the third task
        blocks further tasks until the round ends (max 3 per 12 hours). Returns
        ``(balance, credited, status)`` where status is ``ok``, ``repeat`` or
        ``blocked``.
        """
        if not self.enabled:
            raise RuntimeError("wallet is not configured")
        now = int(now)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = _amount(account.get("balance"))
            window_start = int(account.get("window_start") or 0)
            providers = account.get("window_providers") or {}
            if not isinstance(providers, dict):
                providers = {}
            if not window_start or now - window_start >= window_seconds:
                # New 12-hour round: reset task count and any old rest.
                window_start = now
                providers = {}
                blocked_until = 0
            else:
                blocked_until = int(account.get("blocked_until") or 0)
                round_end = window_start + int(window_seconds)
                if blocked_until > round_end:
                    blocked_until = round_end
                if blocked_until > now:
                    return balance, False, "blocked"
            if provider in providers:
                return balance, False, "repeat"
            if len(providers) >= limit:
                self._patch({"accounts/%s/blocked_until" % tg_id:
                             window_start + int(window_seconds)})
                return balance, False, "blocked"
            amount = _amount(amount)
            new_balance = round(balance + amount, 2)
            providers = dict(providers)
            providers[provider] = now
            tasks_total = int(account.get("tasks_total") or 0) + 1
            next_block = (window_start + int(window_seconds)
                          if len(providers) >= limit else 0)
            entry = "%d-%s" % (int(now * 1000), secrets.token_hex(3))
            self._patch({
                "accounts/%s/balance" % tg_id: new_balance,
                "accounts/%s/updated_at" % tg_id: now,
                "accounts/%s/window_start" % tg_id: window_start,
                "accounts/%s/window_providers" % tg_id: providers,
                "accounts/%s/tasks_total" % tg_id: tasks_total,
                "accounts/%s/blocked_until" % tg_id: next_block,
                "ledger/%s/%s" % (tg_id, entry): {
                    "delta": amount,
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
        balance = _amount(account.get("balance"))
        window_start = int(account.get("window_start") or 0)
        providers = account.get("window_providers") or {}
        if not isinstance(providers, dict):
            providers = {}
        if not window_start or now - window_start >= window_seconds:
            window_start = 0
            providers = {}
            blocked_until = 0
        else:
            used = len(providers)
            round_end = window_start + int(window_seconds)
            blocked_until = int(account.get("blocked_until") or 0)
            if blocked_until <= now:
                blocked_until = 0
            if blocked_until > round_end:
                blocked_until = round_end
            if not blocked_until and used >= limit:
                blocked_until = round_end
        used = len(providers)
        return {
            "balance": balance,
            "tasks_total": int(account.get("tasks_total") or 0),
            "tasks_window": used,
            "task_limit": limit,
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
        """Store the Telegram profile fields; stamp created_at on first contact."""
        if not self.enabled:
            return
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            updates = {
                "accounts/%s/first_name" % tg_id: first_name or "",
                "accounts/%s/username" % tg_id: username or "",
                "accounts/%s/updated_at" % tg_id: int(now),
            }
            if not isinstance(account, dict) or not account.get("created_at"):
                updates["accounts/%s/created_at" % tg_id] = int(now)
            self._patch(updates)

    # referrals ------------------------------------------------------------- #
    def is_new_user(self, tg_id):
        """True only before the first bot contact (no account node yet)."""
        if not self.enabled:
            return False
        account = self.account(tg_id)
        return not account

    def ensure_ref_code(self, tg_id):
        """Return this user's unique referral code (12 digits + a word)."""
        if not self.enabled:
            return ""
        tg_id = str(tg_id)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            code = account.get("ref_code") if isinstance(account, dict) else None
            if code:
                if str(self._get("refcodes/%s" % code) or "") != tg_id:
                    self._patch({"refcodes/%s" % code: tg_id})
                return code
            for _ in range(20):
                code = "%012d%s" % (secrets.randbelow(10 ** 12), secrets.choice(REF_WORDS))
                if not self._get("refcodes/%s" % code):
                    break
            else:
                raise RuntimeError("could not allocate a referral code")
            self._patch({
                "accounts/%s/ref_code" % tg_id: code,
                "refcodes/%s" % code: tg_id,
            })
            return code

    def attach_referral(self, tg_id, code, now):
        """Remember the referrer for a new user. First link wins; never overwrite."""
        if not self.enabled or not code:
            return False
        tg_id = str(tg_id)
        code = str(code).strip()
        if not code or len(code) > 40 or not code.isalnum():
            return False
        with self._lock:
            account = self._get("accounts/%s" % tg_id)
            # Only a brand-new user (no account node yet) can be referred.
            if isinstance(account, dict) and account:
                return False
            if self._get("pending/%s" % tg_id):
                return False
            referrer = self._get("refcodes/%s" % code)
            if not referrer:
                return False
            referrer = str(referrer)
            if not referrer.isdigit() or referrer == tg_id:
                return False
            referrer_account = self._get("accounts/%s" % referrer) or {}
            if not isinstance(referrer_account, dict) or not referrer_account:
                return False
            self._patch({
                "pending/%s" % tg_id: {
                    "referrer": referrer,
                    "code": code,
                    "at": int(now),
                },
            })
            return True

    def complete_referral(self, tg_id, now):
        """Credit both sides once after the new user joins all channels.

        Returns ``{referrer, reward, new_balance, referrer_balance}`` or None.
        Idempotent: pending is cleared and ``referred_by`` is written atomically.
        Direct referrals only: the referrer's own referrer is never credited.
        """
        if not self.enabled:
            return None
        tg_id = str(tg_id)
        now = int(now)
        with self._lock:
            pending = self._get("pending/%s" % tg_id)
            if not isinstance(pending, dict) or not pending.get("referrer"):
                return None
            try:
                attached_at = int(pending.get("at") or 0)
            except (TypeError, ValueError):
                attached_at = 0
            if not attached_at or now - attached_at >= REFERRAL_PENDING_TTL:
                # The new user did not finish the join gate within 3 hours.
                self._patch({"pending/%s" % tg_id: None})
                return None
            referrer = str(pending.get("referrer"))
            account = self._get("accounts/%s" % tg_id) or {}
            if (not isinstance(account, dict) or account.get("referred_by")
                    or not referrer.isdigit() or referrer == tg_id):
                self._patch({"pending/%s" % tg_id: None})
                return None
            referrer_account = self._get("accounts/%s" % referrer) or {}
            if not isinstance(referrer_account, dict) or not referrer_account:
                self._patch({"pending/%s" % tg_id: None})
                return None
            reward = REFERRAL_REWARD
            new_balance = round(_amount(account.get("balance")) + reward, 2)
            referrer_balance = round(_amount(referrer_account.get("balance")) + reward, 2)
            referrer_count = int(referrer_account.get("referrals") or 0) + 1
            entry_new = "%d-%s" % (int(now * 1000), secrets.token_hex(3))
            entry_ref = "%d-%s" % (int(now * 1000) + 1, secrets.token_hex(3))
            self._patch({
                "accounts/%s/balance" % tg_id: new_balance,
                "accounts/%s/referred_by" % tg_id: referrer,
                "accounts/%s/referred_at" % tg_id: now,
                "accounts/%s/updated_at" % tg_id: now,
                "accounts/%s/balance" % referrer: referrer_balance,
                "accounts/%s/referrals" % referrer: referrer_count,
                "accounts/%s/updated_at" % referrer: now,
                "referrals/%s" % tg_id: {"referrer": referrer, "at": now, "reward": reward},
                "ledger/%s/%s" % (tg_id, entry_new): {
                    "delta": reward,
                    "reason": "referral",
                    "ref": referrer,
                    "at": now,
                    "balance": new_balance,
                },
                "ledger/%s/%s" % (referrer, entry_ref): {
                    "delta": reward,
                    "reason": "referral",
                    "ref": tg_id,
                    "at": now,
                    "balance": referrer_balance,
                },
                "pending/%s" % tg_id: None,
            })
            return {
                "referrer": referrer,
                "reward": reward,
                "new_balance": new_balance,
                "referrer_balance": referrer_balance,
            }

    def prune_pending(self, now, max_age=REFERRAL_PENDING_TTL):
        """Delete pending referrals that are older than ``max_age`` seconds."""
        if not self.enabled:
            return 0
        now = int(now)
        max_age = int(max_age)
        with self._lock:
            pending = self._get("pending") or {}
            if not isinstance(pending, dict):
                return 0
            stale = []
            for uid, record in pending.items():
                if not isinstance(record, dict):
                    stale.append(uid)
                    continue
                try:
                    attached_at = int(record.get("at") or 0)
                except (TypeError, ValueError):
                    attached_at = 0
                if not attached_at or now - attached_at >= max_age:
                    stale.append(uid)
            if not stale:
                return 0
            self._patch({"pending/%s" % uid: None for uid in stale})
            return len(stale)

    def referral_info(self, tg_id):
        if not self.enabled:
            return {"code": "", "referred_by": "", "referred_by_username": "",
                    "referred_by_name": "", "referrals": 0}
        tg_id = str(tg_id)
        account = self.account(tg_id)
        referrer = str(account.get("referred_by") or "")
        referrer_username = ""
        referrer_name = ""
        if referrer:
            ref_account = self.account(referrer)
            referrer_username = ref_account.get("username") or ""
            referrer_name = ref_account.get("first_name") or ""
        return {
            "code": self.ensure_ref_code(tg_id),
            "referred_by": referrer,
            "referred_by_username": referrer_username,
            "referred_by_name": referrer_name,
            "referrals": int(account.get("referrals") or 0),
        }

    def rotate_ref_code(self, tg_id, now):
        """Replace the user's referral link: the old code stops working and its
        pending (not yet completed) referrals are dropped."""
        if not self.enabled:
            return ""
        tg_id = str(tg_id)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            old = account.get("ref_code") if isinstance(account, dict) else None
            code = None
            for _ in range(20):
                candidate = "%012d%s" % (secrets.randbelow(10 ** 12), secrets.choice(REF_WORDS))
                if not self._get("refcodes/%s" % candidate):
                    code = candidate
                    break
            if not code:
                raise RuntimeError("could not allocate a referral code")
            updates = {
                "accounts/%s/ref_code" % tg_id: code,
                "refcodes/%s" % code: tg_id,
            }
            if old:
                updates["refcodes/%s" % old] = None
                pending = self._get("pending") or {}
                if isinstance(pending, dict):
                    for uid, rec in pending.items():
                        if (isinstance(rec, dict) and str(rec.get("referrer")) == tg_id
                                and rec.get("code") == old):
                            updates["pending/%s" % uid] = None
            self._patch(updates)
            return code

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
        cost = _amount(cost)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = _amount(account.get("balance"))
            if balance < cost:
                return False
            new_balance = round(balance - cost, 2)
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
        amount = _amount(amount)
        with self._lock:
            account = self._get("accounts/%s" % tg_id) or {}
            balance = _amount(account.get("balance"))
            new_balance = round(balance + amount, 2)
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

    def open_task_link(self, token, now, secret):
        """Return the tg_id for a valid task link still inside its TTL.

        Unlike ``consume_link``, reopening the same task link is allowed
        (double tap, browser back/refresh, link prefetch). Each open creates a
        fresh gateway challenge, so a task still has to be completed normally.
        """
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
            if str(record.get("tg_id") or "") != tg_id:
                return None
            if int(record.get("exp") or 0) < int(now):
                return None
            if not record.get("used_at"):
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
