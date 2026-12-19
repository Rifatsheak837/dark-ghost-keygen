"""Server-side Firebase Realtime Database bridge for DARK GHOST.

Only this process talks to Firebase. The service account, tokens and database
URLs never reach the browser, the templates, the static files or the logs.

What it does
------------
* ``issue``  - writes the new key into the app's key list and verifies it.
* ``revoke`` - removes a key (used when it expires, and by cleanup).
* ``lookup`` - reads one key record for the verify endpoint.
* ``cleanup``- deletes keys whose 1 hour life has ended.

The public key list is ``userinfo``. A private sibling node
``darkghost/issued`` keeps the expiry of the keys this site created, so keys
still expire even if the process restarts with an empty memory store.

Configuration (environment only)
--------------------------------
FIREBASE_SERVICE_ACCOUNT_B64  base64 of the service account JSON (preferred)
FIREBASE_SERVICE_ACCOUNT      raw service account JSON (fallback)
FIREBASE_DB_URL               defaults to the project's Realtime Database
FIREBASE_KEY_PATH             default "userinfo"
FIREBASE_ISSUED_PATH          default "darkghost/issued"
FIREBASE_RESELLER_NAME        default "DARKGHOST GETKEY"
FIREBASE_ACCESS               default "1"

No third party package is required: the service account JWT is signed with a
small pure Python RS256 implementation so the server has nothing to build.
"""

import base64
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("darkghost.firebase")

DEFAULT_DB_URL = "https://dark-95878-default-rtdb.firebaseio.com"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/firebase.database",
    "https://www.googleapis.com/auth/userinfo.email",
)

# Fields the game backend writes when a key is first used on a device. Reset
# clears these so the key can be used on another device. Overridable with
# RESET_DEVICE_FIELDS (comma separated).
DEVICE_FIELDS = tuple(
    f.strip()
    for f in (os.environ.get("RESET_DEVICE_FIELDS") or "devices,device").split(",")
    if f.strip()
)

# How long a key's reset counter is kept after it was last touched, so counters
# for keys the game issued (with no expiry we know about) are eventually swept.
RESET_COUNTER_TTL = int(os.environ.get("RESET_COUNTER_TTL") or 7 * 86400)


class FirebaseError(RuntimeError):
    """Any failure talking to Firebase. Never contains secret material."""


# --------------------------------------------------------------------------- #
# tiny DER / RS256 helpers (no native dependencies)
# --------------------------------------------------------------------------- #
def _der_next(buf, pos):
    tag = buf[pos]
    pos += 1
    length = buf[pos]
    pos += 1
    if length & 0x80:
        size = length & 0x7F
        length = int.from_bytes(buf[pos:pos + size], "big")
        pos += size
    return tag, buf[pos:pos + length], pos + length


def _rsa_numbers(pem):
    """Return (n, d) from a PKCS#8 or PKCS#1 PEM private key."""
    body = "".join(line for line in (pem or "").splitlines() if line and not line.startswith("-----"))
    if not body:
        raise FirebaseError("missing private key")
    try:
        der = base64.b64decode(body)
        tag, seq, _ = _der_next(der, 0)
        if tag != 0x30:
            raise ValueError("not a sequence")
        tag, _version, pos = _der_next(seq, 0)
        if tag != 0x02:
            raise ValueError("not a private key")
        tag, _second, after = _der_next(seq, pos)
        if tag == 0x30:  # PKCS#8: version, algorithm, OCTET STRING
            tag, octet, _ = _der_next(seq, after)
            if tag != 0x04:
                raise ValueError("missing key octet string")
            tag, seq, _ = _der_next(octet, 0)
            if tag != 0x30:
                raise ValueError("bad inner sequence")
            pos = 0
        parts = []
        while pos < len(seq):
            tag, value, pos = _der_next(seq, pos)
            if tag != 0x02:
                break
            parts.append(int.from_bytes(value, "big"))
    except Exception as exc:  # noqa: BLE001 - never echo key material
        raise FirebaseError("could not read the service account key") from exc
    if len(parts) < 4:
        raise FirebaseError("incomplete service account key")
    return parts[1], parts[3]


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rs256(message, n, d):
    digest = hashlib.sha256(message).digest()
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    size = (n.bit_length() + 7) // 8
    padding = b"\xff" * (size - len(digest_info) - 3)
    block = b"\x00\x01" + padding + b"\x00" + digest_info
    return pow(int.from_bytes(block, "big"), d, n).to_bytes(size, "big")


def _read_json_env(name):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    if name.endswith("_B64"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise FirebaseError("%s is not valid base64" % name) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise FirebaseError("%s is not valid JSON" % name) from exc
    if not isinstance(data, dict) or not data.get("client_email") or not data.get("private_key"):
        raise FirebaseError("%s is not a service account" % name)
    return data


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
class Firebase:
    def __init__(self):
        self.db_url = (os.environ.get("FIREBASE_DB_URL") or DEFAULT_DB_URL).rstrip("/")
        self.key_path = (os.environ.get("FIREBASE_KEY_PATH") or "userinfo").strip("/")
        self.issued_path = (os.environ.get("FIREBASE_ISSUED_PATH") or "darkghost/issued").strip("/")
        self.reset_path = (os.environ.get("FIREBASE_RESET_PATH") or "darkghost/resets").strip("/")
        self.reseller = (os.environ.get("FIREBASE_RESELLER_NAME") or "DARKGHOST GETKEY").strip()
        self.access = (os.environ.get("FIREBASE_ACCESS") or "1").strip()
        self.expire_mode = (os.environ.get("FIREBASE_EXPIRE_MODE") or "delete").strip().lower()
        self._lock = threading.Lock()
        self._token = None
        self._token_exp = 0
        self._numbers = None
        self.error = None
        # configured=True means the operator asked for Firebase; if setup broke
        # the site must fail closed instead of handing out keys nobody can use.
        self.configured = bool(
            (os.environ.get("FIREBASE_SERVICE_ACCOUNT_B64") or "").strip()
            or (os.environ.get("FIREBASE_SERVICE_ACCOUNT") or "").strip()
        )

        self.service_account = None
        try:
            self.service_account = _read_json_env("FIREBASE_SERVICE_ACCOUNT_B64") or _read_json_env(
                "FIREBASE_SERVICE_ACCOUNT"
            )
            if self.service_account:
                self._numbers = _rsa_numbers(self.service_account.get("private_key"))
        except FirebaseError as exc:
            self.error = str(exc)

        self.enabled = bool(self.service_account and self._numbers and not self.error)
        if self.enabled:
            log.info("firebase enabled for %s (keys -> %s)", self.db_url.split("//")[-1], self.key_path)
        elif self.configured:
            log.error("firebase configured but not usable: %s", self.error)

    # auth ------------------------------------------------------------------ #
    def _auth_token(self, force=False):
        with self._lock:
            if not force and self._token and time.time() < self._token_exp - 120:
                return self._token
            sa = self.service_account
            if not sa or not self._numbers:
                raise FirebaseError("firebase is not configured")
            now = int(time.time())
            header = {"alg": "RS256", "typ": "JWT", "kid": sa.get("private_key_id", "")}
            claims = {
                "iss": sa["client_email"],
                "scope": " ".join(SCOPES),
                "aud": sa.get("token_uri") or DEFAULT_TOKEN_URI,
                "iat": now,
                "exp": now + 3600,
            }
            signing_input = ".".join([
                _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")),
                _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8")),
            ])
            signature = _rs256(signing_input.encode("ascii"), self._numbers[0], self._numbers[1])
            assertion = signing_input + "." + _b64url(signature)
            body = urllib.parse.urlencode({
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            }).encode("ascii")
            req = urllib.request.Request(
                sa.get("token_uri") or DEFAULT_TOKEN_URI,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    out = json.loads(resp.read().decode("utf-8", "replace"))
            except Exception as exc:  # noqa: BLE001
                raise FirebaseError("could not get access token") from exc
            token = out.get("access_token")
            if not token:
                raise FirebaseError("access token missing")
            self._token = token
            self._token_exp = now + int(out.get("expires_in") or 3600)
            return token

    # requests -------------------------------------------------------------- #
    def _call(self, method, path, payload=None, timeout=8):
        if not self.enabled:
            raise FirebaseError("firebase is not enabled")
        url = "%s/%s.json" % (self.db_url, path.strip("/"))
        data = None
        if method in ("PUT", "PATCH", "POST"):
            data = json.dumps(payload if payload is not None else {}).encode("utf-8")
        for attempt in (0, 1):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", "Bearer " + self._auth_token(force=attempt == 1))
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and attempt == 0:
                    continue  # token expired mid-flight: refresh once
                raise FirebaseError("firebase http %s on %s" % (exc.code, path)) from exc
            except Exception as exc:  # noqa: BLE001
                raise FirebaseError("firebase request failed on %s" % path) from exc

    # public API ------------------------------------------------------------ #
    def issue(self, key, now, expires_at):
        """Create the key for the app and verify it landed.

        The app record and our expiry record are written in one atomic
        multi-path update, so a key can never exist without an expiry. One
        read then verifies what the database actually stored.
        """
        record = {
            "resellerName": self.reseller,
            "status": "active",
            "access": self.access,
            # The game client and WebUI parse this exact format and expect UTC.
            "validity": time.strftime("%d-%m-%Y %H:%M", time.gmtime(int(expires_at))),
        }
        try:
            _device_count = int(float(str(self.access if self.access is not None else "").strip()))
        except (TypeError, ValueError):
            _device_count = 0
        if _device_count >= 1:
            # RTDB rules only parse 1-5/∞ from `access`; numeric counts such as
            # 99 need the admin-only accessMax field (1..999) to take effect.
            record["accessMax"] = max(1, min(_device_count, 999))
        self._call("PATCH", "", {
            "%s/%s" % (self.key_path, key): record,
            "%s/%s" % (self.issued_path, key): {
                "createdAt": int(now),
                "expiresAt": int(expires_at),
            },
        })
        back = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(back, dict) or back.get("status") != "active":
            try:
                self.revoke(key)
            except FirebaseError:
                log.error("could not roll back an unverified key")
            raise FirebaseError("key write did not verify")
        return True

    def revoke(self, key):
        """Remove a key from the app and from our expiry index."""
        first_error = None
        for path in (self.key_path, self.issued_path):
            try:
                self._call("DELETE", "%s/%s" % (path, key))
            except FirebaseError as exc:
                first_error = first_error or exc
        if first_error:
            raise first_error

    def lookup(self, key):
        """Return (record, expiry) for a key, or (None, 0)."""
        record = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(record, dict):
            return None, 0
        track = self._call("GET", "%s/%s" % (self.issued_path, key))
        try:
            expires_at = int((track or {}).get("expiresAt") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        return record, expires_at

    def expire(self, key):
        """Retire one key: delete it, or mark it inactive when configured."""
        if self.expire_mode == "inactive":
            self._call("PATCH", "%s/%s" % (self.key_path, key), {"status": "inactive"})
            self._call("DELETE", "%s/%s" % (self.issued_path, key))
        else:
            self.revoke(key)

    def clear_device(self, key):
        """Remove the device binding(s) from a key so another device can use it."""
        record = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(record, dict):
            return []
        present = [field for field in DEVICE_FIELDS if field in record]
        if not present:
            return []
        updates = {"%s/%s/%s" % (self.key_path, key, field): None for field in present}
        self._call("PATCH", "", updates)
        return present

    def reset_device(self, key, max_resets, now):
        """Clear a key's device binding(s) up to ``max_resets`` times.

        The running count lives in ``reset_path`` so it never touches the app's
        own record. Returns ``(status, remaining, cleared)`` where status is
        ``"ok"``, ``"capped"`` (all resets used) or ``"missing"`` (no such key).
        """
        max_resets = int(max_resets or 0)
        counter = self._call("GET", "%s/%s" % (self.reset_path, key))
        try:
            used = int((counter or {}).get("count") or 0)
        except (TypeError, ValueError):
            used = 0
        if max_resets > 0 and used >= max_resets:
            return "capped", 0, []

        record = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(record, dict):
            return "missing", max(0, max_resets - used) if max_resets else 0, []

        present = [field for field in DEVICE_FIELDS if field in record]
        if not present:
            # Nothing was bound, so this does not spend one of the resets.
            return "ok", max(0, max_resets - used) if max_resets else 0, []

        updates = {"%s/%s/%s" % (self.key_path, key, field): None for field in present}
        updates["%s/%s" % (self.reset_path, key)] = {"count": used + 1, "updatedAt": int(now)}
        self._call("PATCH", "", updates)
        remaining = max(0, max_resets - (used + 1)) if max_resets else 0
        return "ok", remaining, present

    def cleanup(self, now):
        """Retire expired keys and sweep stale reset counters, batched.

        Every expired key goes into one multi-path update (chunks of 200) along
        with its reset counter, so a busy hour is a handful of HTTP calls, not
        two per key. Reset counters for keys we have no expiry for (issued by
        the game) are swept once they are older than RESET_COUNTER_TTL.
        """
        updates = {}
        removed = 0

        tracked = self._call("GET", self.issued_path)
        if isinstance(tracked, dict):
            for key, meta in list(tracked.items()):
                try:
                    expires_at = int((meta or {}).get("expiresAt") or 0)
                except (TypeError, ValueError):
                    expires_at = 0
                if expires_at > now:
                    continue
                if self.expire_mode == "inactive":
                    updates["%s/%s/status" % (self.key_path, key)] = "inactive"
                else:
                    updates["%s/%s" % (self.key_path, key)] = None
                updates["%s/%s" % (self.issued_path, key)] = None
                # The key is retired, so its reset counter goes with it.
                updates["%s/%s" % (self.reset_path, key)] = None
                removed += 1

        counters = self._call("GET", self.reset_path)
        swept = 0
        if isinstance(counters, dict):
            for key, meta in list(counters.items()):
                try:
                    updated = int((meta or {}).get("updatedAt") or 0)
                except (TypeError, ValueError):
                    updated = 0
                if updated and now - updated > RESET_COUNTER_TTL:
                    updates["%s/%s" % (self.reset_path, key)] = None
                    swept += 1

        items = list(updates.items())
        for start in range(0, len(items), 200):
            chunk = dict(items[start:start + 200])
            try:
                # Relative multi-path update at the database root.
                self._call("PATCH", "", chunk)
            except FirebaseError:
                log.warning("could not retire a batch of expired keys")
        if swept:
            log.info("swept %s stale reset counter(s)", swept)
        return removed