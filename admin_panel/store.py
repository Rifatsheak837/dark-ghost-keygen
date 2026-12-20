"""Reseller accounts, balances and the key record log for Darkghost Admin.

Accounts are defined by the owner on the server (environment or a JSON file).
Balances and records are persisted in Firebase so they survive restarts; if
Firebase is not configured a local JSON file is used so development works.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time

log = logging.getLogger("darkghost.admin.store")

DEFAULT_BALANCE = 150.0
DEFAULT_REWARD = 5.0
REWARD_HOURS = 24


# --------------------------------------------------------------------------- #
# passwords
# --------------------------------------------------------------------------- #
def hash_password(password, iterations=120000):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return "pbkdf2$%d$%s$%s" % (iterations, salt, digest.hex())


def check_password(stored, given):
    """Compare a password with either a pbkdf2 hash or a plain value."""
    stored = stored or ""
    given = given or ""
    if stored.startswith("pbkdf2$"):
        try:
            _, iterations, salt, digest = stored.split("$", 3)
            calc = hashlib.pbkdf2_hmac(
                "sha256", given.encode("utf-8"), salt.encode("ascii"), int(iterations)
            ).hex()
            return hmac.compare_digest(calc, digest)
        except Exception:  # noqa: BLE001
            return False
    return hmac.compare_digest(stored, given)


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #
def _parse_accounts(text):
    """Parse an accounts object, or several objects pasted one after another.

    This makes a common manual mistake harmless: pasting
    ``{"owner":{...}}`` and ``{"admin":{...}}`` next to each other (instead of
    one object with commas) still yields both accounts.
    """
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    merged = {}
    found = False
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text):
            break
        try:
            obj, index = decoder.raw_decode(text, index)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        merged.update(obj)
        found = True
    return merged if found else None


def load_resellers():
    """Return {username_lower: {name, password, balance, role}}.

    Source order: RESELLERS_JSON env, then RESELLERS_FILE (default
    resellers.json). The file is gitignored and holds the real passwords.
    """
    raw = (os.environ.get("RESELLERS_JSON") or "").strip()
    data = _parse_accounts(raw)
    if data is None:
        if raw:
            log.error("RESELLERS_JSON could not be parsed")
        path = (os.environ.get("RESELLERS_FILE") or "resellers.json").strip()
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = _parse_accounts(handle.read())
            except Exception:  # noqa: BLE001
                log.exception("could not read %s", path)
    if not isinstance(data, dict):
        data = {}

    default_balance = float(os.environ.get("DEFAULT_BALANCE") or DEFAULT_BALANCE)
    users = {}
    for name, value in data.items():
        if isinstance(value, str):
            value = {"password": value}
        if not isinstance(value, dict):
            continue
        username = str(name).strip()
        password = value.get("password") or ""
        if not username or not password:
            continue
        users[username.lower()] = {
            "name": username,
            "password": password,
            "balance": float(value.get("balance", default_balance)),
            "role": "admin" if value.get("role") == "admin" else "reseller",
        }
    return users


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
class AdminStore:
    def __init__(self, firebase=None, records_file="data/records.jsonl", fallback_file="data/state.json"):
        self.firebase = firebase
        self.records_file = records_file
        self.fallback_file = fallback_file
        self._lock = threading.Lock()
        self._file = {}
        self._load_file()

    @property
    def name(self):
        if self.firebase is not None and self.firebase.enabled:
            return "firebase"
        return "file"

    # file fallback --------------------------------------------------------- #
    def _load_file(self):
        try:
            with open(self.fallback_file, "r", encoding="utf-8") as handle:
                self._file = json.load(handle) or {}
        except Exception:  # noqa: BLE001
            self._file = {}
        self._file.setdefault("resellers", {})
        self._file.setdefault("records", {})

    def _save_file(self):
        try:
            os.makedirs(os.path.dirname(self.fallback_file) or ".", exist_ok=True)
            with open(self.fallback_file, "w", encoding="utf-8") as handle:
                json.dump(self._file, handle)
        except Exception:  # noqa: BLE001
            log.exception("could not save the local state file")

    # accounts -------------------------------------------------------------- #
    def get_account(self, username):
        username = (username or "").strip().lower()
        if not username:
            return None
        if self.name == "firebase":
            data = self.firebase.admin_get("resellers/%s" % username)
        else:
            with self._lock:
                data = self._file["resellers"].get(username)
        return data if isinstance(data, dict) and data else None

    def list_accounts(self):
        if self.name == "firebase":
            data = self.firebase.admin_get("resellers") or {}
        else:
            with self._lock:
                data = dict(self._file["resellers"])
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict)}

    def save_account(self, username, data):
        username = (username or "").strip().lower()
        if self.name == "firebase":
            self.firebase.admin_set("resellers/%s" % username, data)
        else:
            with self._lock:
                self._file["resellers"][username] = data
                self._save_file()
        return data

    def delete_account(self, username):
        username = (username or "").strip().lower()
        if self.name == "firebase":
            self.firebase.admin_set("resellers/%s" % username, None)
        else:
            with self._lock:
                self._file["resellers"].pop(username, None)
                self._save_file()

    def delete_record(self, rid):
        if self.name == "firebase":
            self.firebase.admin_set("records/%s" % rid, None)
        else:
            with self._lock:
                self._file["records"].pop(rid, None)
                self._save_file()

    # balances -------------------------------------------------------------- #
    def get_balance(self, username, default=None):
        key = "resellers/%s" % username
        if self.name == "firebase":
            data = self.firebase.admin_get("resellers/%s" % username) or {}
        else:
            with self._lock:
                data = self._file["resellers"].get(username) or {}
        start = DEFAULT_BALANCE if default is None else float(default)
        return {
            "balance": float(data.get("balance", start)),
            "last_reward_at": int(data.get("last_reward_at") or 0),
        }

    def set_balance(self, username, balance, last_reward_at=None, default=None):
        current = self.get_balance(username, default=default)
        payload = {"balance": round(float(balance), 2)}
        payload["last_reward_at"] = int(
            current["last_reward_at"] if last_reward_at is None else last_reward_at
        )
        if self.name == "firebase":
            self.firebase.admin_update("resellers/%s" % username, payload)
        else:
            with self._lock:
                record = self._file["resellers"].get(username) or {}
                record.update(payload)
                self._file["resellers"][username] = record
                self._save_file()
        return payload

    def claim_reward(self, username, amount, hours, now, default=None):
        """Give the daily reward if at least ``hours`` have passed."""
        state = self.get_balance(username, default=default)
        if now - state["last_reward_at"] < hours * 3600:
            return False, state["balance"], state["last_reward_at"]
        balance = state["balance"] + amount
        self.set_balance(username, balance, now, default=default)
        return True, balance, now

    # records --------------------------------------------------------------- #
    def add_record(self, record):
        record = dict(record)
        rid = record.get("id") or "%d-%s" % (int(time.time() * 1000), secrets.token_hex(4))
        record["id"] = rid
        if self.name == "firebase":
            self.firebase.admin_set("records/%s" % rid, record)
        else:
            with self._lock:
                self._file["records"][rid] = record
                self._save_file()
        self._append_file(record)
        return record

    def _append_file(self, record):
        """Append the record to the JSONL file the owner asked for."""
        try:
            os.makedirs(os.path.dirname(self.records_file) or ".", exist_ok=True)
            with open(self.records_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            log.warning("could not append to %s", self.records_file)

    def list_records(self):
        if self.name == "firebase":
            data = self.firebase.admin_get("records") or {}
            if not isinstance(data, dict):
                data = {}
        else:
            with self._lock:
                data = dict(self._file["records"])
        records = [r for r in data.values() if isinstance(r, dict)]
        records.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
        return records

    def update_record(self, rid, values):
        if self.name == "firebase":
            self.firebase.admin_update("records/%s" % rid, values)
        else:
            with self._lock:
                rec = self._file["records"].get(rid)
                if rec:
                    rec.update(values)
                    self._save_file()

    def find_record_for_key(self, key):
        for record in self.list_records():
            if record.get("key") == key and not record.get("deleted_at"):
                return record
        return None

    def mark_expired(self, keys, when):
        """Mark the records of expired keys as deleted at their expiry."""
        keys = set(keys)
        for record in self.list_records():
            if record.get("key") in keys and not record.get("deleted_at"):
                self.update_record(record["id"], {"deleted_at": int(when), "deleted_by": "expiry"})
