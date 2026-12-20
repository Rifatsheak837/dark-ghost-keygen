"""Server-side Firebase Realtime Database client for Darkghost Admin.

The service account, tokens and database URLs never reach the browser, the
templates or the logs. No third party package is required: the service account
JWT is signed with a small pure Python RS256 implementation.

Environment
-----------
FIREBASE_SERVICE_ACCOUNT_B64  base64 of the service account JSON (preferred)
FIREBASE_SERVICE_ACCOUNT      raw service account JSON (fallback)
FIREBASE_DB_URL               defaults to the project's Realtime Database
FIREBASE_KEY_PATH             the app's key list (default "userinfo")
FIREBASE_ISSUED_PATH          private expiry index (default "darkghost/issued")
FIREBASE_ADMIN_PATH           this site's own data (default "darkghostAdmin")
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

log = logging.getLogger("darkghost.admin.firebase")

DEFAULT_DB_URL = "https://dark-95878-default-rtdb.firebaseio.com"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/firebase.database",
    "https://www.googleapis.com/auth/userinfo.email",
)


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
        self.admin_path = (os.environ.get("FIREBASE_ADMIN_PATH") or "darkghostAdmin").strip("/")
        self._lock = threading.Lock()
        self._token = None
        self._token_exp = 0
        self._numbers = None
        self.error = None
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
            log.info("firebase enabled for %s", self.db_url.split("//")[-1])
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
                    continue
                raise FirebaseError("firebase http %s on %s" % (exc.code, path)) from exc
            except Exception as exc:  # noqa: BLE001
                raise FirebaseError("firebase request failed on %s" % path) from exc

    # generic --------------------------------------------------------------- #
    def get(self, path):
        return self._call("GET", path)

    def set(self, path, value):
        return self._call("PUT", path, value)

    def update(self, path, values):
        return self._call("PATCH", path, values)

    def delete(self, path):
        return self._call("DELETE", path)

    # keys ------------------------------------------------------------------ #
    def list_keys(self):
        """Every key the app reads, as {KEY: {resellerName, status, access}}."""
        data = self._call("GET", self.key_path)
        return data if isinstance(data, dict) else {}

    def list_issued(self):
        """The expiry index this site maintains, as {KEY: {createdAt, expiresAt}}."""
        data = self._call("GET", self.issued_path)
        return data if isinstance(data, dict) else {}

    def create_key(self, key, reseller, status, access, created_at, expires_at, reseller_id=None):
        """Write the app record and the expiry entry in one atomic update."""
        record = {"resellerName": reseller, "status": status, "access": access}
        # Firebase rules only understand 1/2/3/4/5/∞ from `access`; numeric
        # counts like 99 need the admin-only `accessMax` field or the rules
        # fall back to a 1-device limit. Clamp to the rules' 1..999 range.
        try:
            count = int(float(str(access if access is not None else "").strip()))
        except (TypeError, ValueError):
            count = 0
        if count >= 1:
            record["accessMax"] = max(1, min(count, 999))
        if reseller_id:
            # Our own stable id so two resellers with similar display names can
            # never manage each other's keys.
            record["resellerId"] = reseller_id
        self._call("PATCH", "", {
            "%s/%s" % (self.key_path, key): record,
            "%s/%s" % (self.issued_path, key): {
                "createdAt": int(created_at),
                "expiresAt": int(expires_at),
            },
        })
        back = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(back, dict) or back.get("status") != status:
            raise FirebaseError("key write did not verify")
        return record

    def backfill_access_max(self):
        """Add admin-only accessMax for existing numeric >5 device keys.

        Older admin builds stored only access="99" (etc). The RTDB rules only
        recognise 1-5/∞ in `access`, so those keys were stuck at one device.
        This is idempotent and only fills keys whose accessMax is missing.
        """
        if not self.enabled:
            return 0
        keys = self.list_keys()
        updates = {}
        for key, info in keys.items():
            if not isinstance(info, dict) or "accessMax" in info:
                continue
            try:
                count = int(float(str(info.get("access", "")).strip()))
            except (TypeError, ValueError):
                continue
            if count <= 5:
                continue
            updates["%s/%s/accessMax" % (self.key_path, key)] = max(1, min(count, 999))
        if not updates:
            return 0
        items = list(updates.items())
        for i in range(0, len(items), 200):
            self._call("PATCH", "", dict(items[i:i + 200]))
        return len(updates)

    def delete_key(self, key):
        self._call("PATCH", "", {
            "%s/%s" % (self.key_path, key): None,
            "%s/%s" % (self.issued_path, key): None,
        })

    def set_key_status(self, key, status):
        self._call("PATCH", "%s/%s" % (self.key_path, key), {"status": status})
        back = self._call("GET", "%s/%s" % (self.key_path, key))
        if not isinstance(back, dict) or back.get("status") != status:
            raise FirebaseError("status change did not verify")

    # admin data ------------------------------------------------------------ #
    def admin_get(self, path):
        return self._call("GET", "%s/%s" % (self.admin_path, path.strip("/")))

    def admin_set(self, path, value):
        return self._call("PUT", "%s/%s" % (self.admin_path, path.strip("/")), value)

    def admin_update(self, path, values):
        return self._call("PATCH", "%s/%s" % (self.admin_path, path.strip("/")), values)

    def admin_root_update(self, values):
        """Multi-path update with keys relative to the admin node."""
        payload = {}
        for name, value in values.items():
            payload["%s/%s" % (self.admin_path, name.strip("/"))] = value
        return self._call("PATCH", "", payload)

    def cleanup_expired(self, now, limit=300):
        """Retire keys whose time is up. Returns the keys that were retired."""
        issued = self.list_issued()
        expired = []
        for key, meta in issued.items():
            try:
                expires_at = int((meta or {}).get("expiresAt") or 0)
            except (TypeError, ValueError):
                expires_at = 0
            if expires_at and expires_at <= now:
                expired.append(key)
            if len(expired) >= limit:
                break
        if not expired:
            return []
        updates = {}
        for key in expired:
            updates["%s/%s" % (self.key_path, key)] = None
            updates["%s/%s" % (self.issued_path, key)] = None
        items = list(updates.items())
        for start in range(0, len(items), 200):
            self._call("PATCH", "", dict(items[start:start + 200]))
        return expired
