"""Storage for DARK GHOST.

Two interchangeable backends behind one small interface:

* ``PgStore``     - PostgreSQL, used when ``DATABASE_URL`` is set. Durable, so
                    keys survive restarts for their full 24h life.
* ``MemoryStore`` - process memory, used for local runs and as a safe fallback
                    if the database is unavailable. Data resets on restart.

Only three small things are stored: the per-IP rate window, short lived ad
challenges, and issued keys with their expiry.
"""

import logging
import os
import threading
import time
from contextlib import closing

log = logging.getLogger("darkghost.store")


class MemoryStore:
    name = "memory"

    def __init__(self):
        self._lock = threading.Lock()
        self._rate = {}
        self._challenges = {}
        self._keys = {}
        self._clicks = {}

    # rate ------------------------------------------------------------------ #
    def rate_get(self, ip):
        with self._lock:
            return self._rate.get(ip)

    def rate_set(self, ip, window_start, count, blocked_until):
        with self._lock:
            self._rate[ip] = (int(window_start), int(count), int(blocked_until))

    def rate_prune(self, now):
        cutoff = int(now) - 2 * 86400
        with self._lock:
            dead = [k for k, v in self._rate.items() if v[0] < cutoff and v[2] < now]
            for k in dead:
                self._rate.pop(k, None)
        return len(dead)

    # continue-click limiter ------------------------------------------------ #
    def click_get(self, ip):
        with self._lock:
            return self._clicks.get(ip)

    def click_set(self, ip, window_start, count, cooldown_until):
        with self._lock:
            self._clicks[ip] = (int(window_start), int(count), int(cooldown_until))

    def click_prune(self, now):
        cutoff = int(now) - 2 * 86400
        with self._lock:
            dead = [k for k, v in self._clicks.items() if v[0] < cutoff and v[2] < now]
            for k in dead:
                self._clicks.pop(k, None)
        return len(dead)

    # challenges ------------------------------------------------------------ #
    def challenge_add(self, cid, ip, device, created_at, expires_at):
        with self._lock:
            self._challenges[cid] = [ip, device, int(created_at), int(expires_at), None]

    def challenge_get(self, cid):
        with self._lock:
            row = self._challenges.get(cid)
            return tuple(row) if row else None

    def challenge_use(self, cid, used_at):
        with self._lock:
            row = self._challenges.get(cid)
            if row:
                row[4] = int(used_at)

    def challenge_delete(self, cid):
        with self._lock:
            self._challenges.pop(cid, None)

    def challenges_expired_delete(self, now):
        with self._lock:
            dead = [c for c, r in self._challenges.items() if r[3] < now]
            for c in dead:
                self._challenges.pop(c, None)
        return len(dead)

    # keys ------------------------------------------------------------------ #
    def key_add(self, key, ip, device, issued_at, expires_at):
        with self._lock:
            self._keys[key] = (int(issued_at), int(expires_at))

    def key_get(self, key):
        with self._lock:
            return self._keys.get(key)

    def key_delete(self, key):
        with self._lock:
            self._keys.pop(key, None)

    def keys_expired_delete(self, now):
        with self._lock:
            dead = [k for k, v in self._keys.items() if v[1] < now]
            for k in dead:
                self._keys.pop(k, None)
        return len(dead)

    def stats(self, now):
        with self._lock:
            active = sum(1 for v in self._keys.values() if v[1] >= now)
            blocked = sum(1 for v in self._rate.values() if v[2] > now)
            return {
                "store": self.name,
                "keys_active": active,
                "keys_total": len(self._keys),
                "challenges": len(self._challenges),
                "ips_blocked": blocked,
                "ips_tracked": len(self._rate),
            }


class PgStore:
    name = "postgres"

    def __init__(self, dsn):
        import psycopg2  # imported lazily so local runs need no driver

        self._psycopg2 = psycopg2
        self._dsn = dsn
        self._init_schema()

    def _conn(self):
        return self._psycopg2.connect(self._dsn)

    def _init_schema(self):
        with closing(self._conn()) as conn:
            with conn, conn.cursor() as cur:
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_rate (
                    ip TEXT PRIMARY KEY,
                    window_start BIGINT NOT NULL,
                    count INT NOT NULL,
                    blocked_until BIGINT NOT NULL)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_challenges (
                    id TEXT PRIMARY KEY,
                    ip TEXT, device TEXT,
                    created_at BIGINT NOT NULL,
                    expires_at BIGINT NOT NULL,
                    used_at BIGINT)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_keys (
                    key TEXT PRIMARY KEY,
                    ip TEXT, device TEXT,
                    issued_at BIGINT NOT NULL,
                    expires_at BIGINT NOT NULL)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_clicks (
                    ip TEXT PRIMARY KEY,
                    window_start BIGINT NOT NULL,
                    count INT NOT NULL,
                    cooldown_until BIGINT NOT NULL)""")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_keys_exp ON dg_keys(expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_ch_exp ON dg_challenges(expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_rate_win ON dg_rate(window_start)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_clicks_win ON dg_clicks(window_start)")

    # rate ------------------------------------------------------------------ #
    def rate_get(self, ip):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("SELECT window_start, count, blocked_until FROM dg_rate WHERE ip=%s", (ip,))
            row = cur.fetchone()
            return (int(row[0]), int(row[1]), int(row[2])) if row else None

    def rate_set(self, ip, window_start, count, blocked_until):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO dg_rate (ip, window_start, count, blocked_until)
                   VALUES (%s,%s,%s,%s)
                   ON CONFLICT (ip) DO UPDATE SET
                     window_start=EXCLUDED.window_start,
                     count=EXCLUDED.count,
                     blocked_until=EXCLUDED.blocked_until""",
                (ip, int(window_start), int(count), int(blocked_until)),
            )
            conn.commit()

    def rate_prune(self, now):
        cutoff = int(now) - 2 * 86400
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_rate WHERE window_start < %s AND blocked_until < %s", (cutoff, int(now)))
            n = cur.rowcount
            conn.commit()
            return n

    # continue-click limiter ------------------------------------------------ #
    def click_get(self, ip):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("SELECT window_start, count, cooldown_until FROM dg_clicks WHERE ip=%s", (ip,))
            row = cur.fetchone()
            return (int(row[0]), int(row[1]), int(row[2])) if row else None

    def click_set(self, ip, window_start, count, cooldown_until):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO dg_clicks (ip, window_start, count, cooldown_until)
                   VALUES (%s,%s,%s,%s)
                   ON CONFLICT (ip) DO UPDATE SET
                     window_start=EXCLUDED.window_start,
                     count=EXCLUDED.count,
                     cooldown_until=EXCLUDED.cooldown_until""",
                (ip, int(window_start), int(count), int(cooldown_until)),
            )
            conn.commit()

    def click_prune(self, now):
        cutoff = int(now) - 2 * 86400
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_clicks WHERE window_start < %s AND cooldown_until < %s", (cutoff, int(now)))
            n = cur.rowcount
            conn.commit()
            return n

    # challenges ------------------------------------------------------------ #
    def challenge_add(self, cid, ip, device, created_at, expires_at):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dg_challenges (id, ip, device, created_at, expires_at) VALUES (%s,%s,%s,%s,%s)",
                (cid, ip, device, int(created_at), int(expires_at)),
            )
            conn.commit()

    def challenge_get(self, cid):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT ip, device, created_at, expires_at, used_at FROM dg_challenges WHERE id=%s", (cid,)
            )
            row = cur.fetchone()
            if not row:
                return None
            return (row[0], row[1], int(row[2]), int(row[3]), int(row[4]) if row[4] else None)

    def challenge_use(self, cid, used_at):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("UPDATE dg_challenges SET used_at=%s WHERE id=%s", (int(used_at), cid))
            conn.commit()

    def challenge_delete(self, cid):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_challenges WHERE id=%s", (cid,))
            conn.commit()

    def challenges_expired_delete(self, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_challenges WHERE expires_at < %s", (int(now),))
            n = cur.rowcount
            conn.commit()
            return n

    # keys ------------------------------------------------------------------ #
    def key_add(self, key, ip, device, issued_at, expires_at):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dg_keys (key, ip, device, issued_at, expires_at) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT (key) DO NOTHING",
                (key, ip, device, int(issued_at), int(expires_at)),
            )
            conn.commit()

    def key_get(self, key):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("SELECT issued_at, expires_at FROM dg_keys WHERE key=%s", (key,))
            row = cur.fetchone()
            return (int(row[0]), int(row[1])) if row else None

    def key_delete(self, key):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_keys WHERE key=%s", (key,))
            conn.commit()

    def keys_expired_delete(self, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_keys WHERE expires_at < %s", (int(now),))
            n = cur.rowcount
            conn.commit()
            return n

    def stats(self, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM dg_keys WHERE expires_at >= %s", (int(now),))
            active = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM dg_keys")
            total = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM dg_challenges")
            challenges = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM dg_rate WHERE blocked_until > %s", (int(now),))
            blocked = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM dg_rate")
            tracked = cur.fetchone()[0]
            return {
                "store": self.name,
                "keys_active": active,
                "keys_total": total,
                "challenges": challenges,
                "ips_blocked": blocked,
                "ips_tracked": tracked,
            }


def get_store():
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if dsn:
        if dsn.startswith("postgres://"):
            dsn = "postgresql://" + dsn[len("postgres://"):]
        try:
            store = PgStore(dsn)
            log.info("using PostgreSQL store")
            return store
        except Exception:  # noqa: BLE001 - fall back rather than fail to boot
            log.exception("PostgreSQL unavailable; using in-memory store")
    log.warning("using in-memory store (data resets when the process restarts)")
    return MemoryStore()
