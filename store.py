"""Storage for DARK GHOST.

Two interchangeable backends behind one small interface:

* ``PgStore``     - PostgreSQL, used when ``DATABASE_URL`` is set. Durable, so
                    keys survive restarts for their full 24h life.
* ``MemoryStore`` - process memory, used for local runs and as a safe fallback
                    if the database is unavailable. Data resets on restart.

Only a handful of small things are stored: the per-IP rate window, the
Continue-click limiter, short lived ad challenges, issued keys with their
expiry, coin seasons (the per-device balance and the sponsors already paid),
and the "Your keys" display records for purchased keys.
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
        self._seasons = {}
        self._managed = {}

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
    def challenge_add(self, cid, ip, device, provider, created_at, expires_at):
        with self._lock:
            self._challenges[cid] = [ip, device, provider, int(created_at), int(expires_at), None]

    def challenge_get(self, cid):
        with self._lock:
            row = self._challenges.get(cid)
            return tuple(row) if row else None

    def challenge_use(self, cid, used_at):
        with self._lock:
            row = self._challenges.get(cid)
            if row:
                row[5] = int(used_at)

    def challenge_delete(self, cid):
        with self._lock:
            self._challenges.pop(cid, None)

    def challenges_expired_delete(self, now):
        with self._lock:
            dead = [c for c, r in self._challenges.items() if r[4] < now]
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

    # seasons --------------------------------------------------------------- #
    def season_get(self, device, now):
        with self._lock:
            row = self._seasons.get(device)
            if not row or row[2] <= now:
                return None
            return (row[0], tuple(row[1]), row[2])

    def season_credit(self, device, provider, now, ttl):
        with self._lock:
            row = self._seasons.get(device)
            if not row or row[2] <= now:
                row = [0, [], int(now) + int(ttl)]
                self._seasons[device] = row
            credited = provider not in row[1]
            if credited:
                row[1].append(provider)
                row[0] += 1
            row[2] = int(now) + int(ttl)
            return (row[0], tuple(row[1]), row[2], credited)

    def season_spend(self, device, cost, now):
        with self._lock:
            row = self._seasons.get(device)
            if not row or row[2] <= now or row[0] < cost:
                return False
            row[0] -= cost
            return True

    def season_refund(self, device, amount, now):
        with self._lock:
            row = self._seasons.get(device)
            if row and row[2] > now:
                row[0] += amount

    def season_prune(self, now):
        with self._lock:
            dead = [d for d, r in self._seasons.items() if r[2] <= now]
            for d in dead:
                self._seasons.pop(d, None)
        return len(dead)

    # managed keys ---------------------------------------------------------- #
    def managed_add(self, device, key, expires_at, display_until):
        with self._lock:
            self._managed[(device, key)] = [int(expires_at), int(display_until)]

    def managed_list(self, device, now):
        with self._lock:
            return [
                (k, r[0], r[1])
                for (d, k), r in self._managed.items()
                if d == device and r[1] > now
            ]

    def managed_prune(self, now):
        with self._lock:
            dead = [mk for mk, r in self._managed.items() if r[1] <= now]
            for mk in dead:
                self._managed.pop(mk, None)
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
                    ip TEXT, device TEXT, provider TEXT,
                    created_at BIGINT NOT NULL,
                    expires_at BIGINT NOT NULL,
                    used_at BIGINT)""")
                cur.execute("ALTER TABLE dg_challenges ADD COLUMN IF NOT EXISTS provider TEXT")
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
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_seasons (
                    id TEXT PRIMARY KEY, balance INT NOT NULL, providers TEXT NOT NULL,
                    started_at BIGINT NOT NULL, expires_at BIGINT NOT NULL,
                    updated_at BIGINT NOT NULL)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS dg_managed_keys (
                    device TEXT, key TEXT, expires_at BIGINT, display_until BIGINT,
                    PRIMARY KEY (device, key))""")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_keys_exp ON dg_keys(expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_ch_exp ON dg_challenges(expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_rate_win ON dg_rate(window_start)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_clicks_win ON dg_clicks(window_start)")
                cur.execute("CREATE INDEX IF NOT EXISTS dg_managed_disp ON dg_managed_keys(display_until)")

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
    def challenge_add(self, cid, ip, device, provider, created_at, expires_at):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dg_challenges (id, ip, device, provider, created_at, expires_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (cid, ip, device, provider, int(created_at), int(expires_at)),
            )
            conn.commit()

    def challenge_get(self, cid):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT ip, device, provider, created_at, expires_at, used_at "
                "FROM dg_challenges WHERE id=%s",
                (cid,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return (row[0], row[1], row[2], int(row[3]), int(row[4]), int(row[5]) if row[5] else None)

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

    # seasons --------------------------------------------------------------- #
    def season_get(self, device, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT balance, providers, expires_at FROM dg_seasons WHERE id=%s AND expires_at>%s",
                (device, int(now)),
            )
            row = cur.fetchone()
            if not row:
                return None
            providers = tuple(p for p in (row[1] or "").split(",") if p)
            return (int(row[0]), providers, int(row[2]))

    def season_credit(self, device, provider, now, ttl):
        now = int(now)
        expires_at = now + int(ttl)
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT balance, providers, expires_at, started_at FROM dg_seasons WHERE id=%s FOR UPDATE",
                (device,),
            )
            row = cur.fetchone()
            if row and int(row[2]) > now:
                balance = int(row[0])
                providers = [p for p in (row[1] or "").split(",") if p]
                started_at = int(row[3])
            else:
                balance = 0
                providers = []
                started_at = now
            credited = provider not in providers
            if credited:
                providers.append(provider)
                balance += 1
            cur.execute(
                """INSERT INTO dg_seasons (id, balance, providers, started_at, expires_at, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET
                     balance=EXCLUDED.balance,
                     providers=EXCLUDED.providers,
                     started_at=EXCLUDED.started_at,
                     expires_at=EXCLUDED.expires_at,
                     updated_at=EXCLUDED.updated_at""",
                (device, balance, ",".join(providers), started_at, expires_at, now),
            )
            conn.commit()
            return (balance, tuple(providers), expires_at, credited)

    def season_spend(self, device, cost, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dg_seasons SET balance=balance-%s, updated_at=%s "
                "WHERE id=%s AND expires_at>%s AND balance>=%s",
                (int(cost), int(now), device, int(now), int(cost)),
            )
            ok = cur.rowcount == 1
            conn.commit()
            return ok

    def season_refund(self, device, amount, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE dg_seasons SET balance=balance+%s, updated_at=%s WHERE id=%s AND expires_at>%s",
                (int(amount), int(now), device, int(now)),
            )
            conn.commit()

    def season_prune(self, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_seasons WHERE expires_at <= %s", (int(now),))
            n = cur.rowcount
            conn.commit()
            return n

    # managed keys ---------------------------------------------------------- #
    def managed_add(self, device, key, expires_at, display_until):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO dg_managed_keys (device, key, expires_at, display_until)
                   VALUES (%s,%s,%s,%s)
                   ON CONFLICT (device, key) DO UPDATE SET
                     expires_at=EXCLUDED.expires_at,
                     display_until=EXCLUDED.display_until""",
                (device, key, int(expires_at), int(display_until)),
            )
            conn.commit()

    def managed_list(self, device, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT key, expires_at, display_until FROM dg_managed_keys "
                "WHERE device=%s AND display_until>%s",
                (device, int(now)),
            )
            return [(row[0], int(row[1]), int(row[2])) for row in cur.fetchall()]

    def managed_prune(self, now):
        with closing(self._conn()) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM dg_managed_keys WHERE display_until <= %s", (int(now),))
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
