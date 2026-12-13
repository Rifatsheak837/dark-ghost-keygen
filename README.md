# DARK GHOST — Access Key Generator

A small Flask web service that issues short access keys behind a ShrtFly ad
step and registers each key in the app's Firebase database. It is designed to
run free on [Render](https://render.com).

## How it works

1. A visitor opens `/`. The server sets a hidden device cookie and shows the
   start screen.
2. **Continue** starts a Cloudflare Turnstile check, then `POST /api/start`
   records the time and returns the ad shortlink.
3. The visitor completes the ShrtFly step and lands on an unlisted gateway path
   (`/g/<slug>`, never shown in the UI).
4. The gateway rejects typed-in navigation, checks the return was not too fast
   (under 30 seconds means the ads were skipped), then creates the key, writes
   it to Firebase and verifies the write. Only then is the visitor redirected to
   `/` and shown the key.
5. `/` shows the key for 5 minutes. The site's own store drops the key at that
   point; the record then lives in Firebase alone for its full 12 hours.

Keys look like `DARK-G5N6GSBJCTHGQ`: `DARK-` plus 13 characters from a 32
symbol alphabet (~65 bits of entropy, drawn from the OS CSPRNG). A key is valid
for **12 hours**. At the end of that time the server retires it in Firebase
(deleted, or set to `inactive` with `FIREBASE_EXPIRE_MODE=inactive`).

## Firebase

The key list lives in the app database under `userinfo/<KEY>`:

```json
{ "resellerName": "DARKGHOST GETKEY", "status": "active", "access": "1", "validity": "10-12-2026 20:19" }
```

`validity` is the expiry in UTC as `DD-MM-YYYY HH:MM`, the format the game client
and WebUI already parse.

A private sibling node, `darkghost/issued/<KEY>`, stores `createdAt` and
`expiresAt` so keys still expire after a restart even if the local store was
emptied. The app never sees these paths in the browser; only this server writes
them.

The server authenticates with a Firebase **service account** (pure Python
RS256, no extra packages). The JSON is loaded from the environment as
`FIREBASE_SERVICE_ACCOUNT_B64` (base64, preferred) or
`FIREBASE_SERVICE_ACCOUNT` (raw JSON). If Firebase is configured but cannot be
used, the site refuses to issue keys instead of handing out keys that would not
work.

## Rules enforced on the server

- Up to **3 keys per day** per public IP.
- Exceeding the limit **locks that IP for 1 hour**.
- At most **5 Continue clicks per 60 seconds** per IP, then a 5 minute wait.
- A return in **under 30 seconds** is treated as an ad-skip: no key, and the
  challenge is burned so reloading the link cannot pass it.
- A gateway return is accepted when its **Referer is a known ad/shortener host**
  (`napmap.net`, `shrinkme.io`, `shrinki.cc`, … or `GATE_REFERER_HOSTS`), or when
  the browser reports a **cross-site navigation** without a Referer (some in-app
  browsers strip it). Typed URLs, app-opened links, headerless opens, unknown
  referers and same-site navigation are rejected — those are what link-resolver
  and bypass bots produce. `GATE_RETURN_STRICT=1` forces the Referer-only rule.
- **Turnstile is mandatory and server-checked.** The token is verified with
  Cloudflare before `/api/start` will release the ad link, together with the
  `action` (`dg-verify`) and `hostname`. Tokens are single-use.
- The solved state is tied to the **client IP**. Copying the session cookie to
  another connection does not skip the check; that IP must solve again.
- If `CF_TURNSTILE_SECRET` is missing the site **refuses to start** instead of
  silently skipping the check.
- The key is displayed for **5 minutes**, then the site returns to the start.
- **No bypass.** There is no test, owner or admin path that issues a key. Every
  key needs a fresh, single-use challenge. `/stats` is read-only (counts), it
  cannot mint keys.
- Requests are capped at **600 per IP per minute** (`REQ_LIMIT_PER_MIN`) and
  bodies at 32 KB, so one connection cannot flood the worker threads.
- Responses carry `Content-Security-Policy`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`,
  `Permissions-Policy` and HSTS; pages are `no-store` while versioned static
  assets are cached for a year.

## Capacity

The service is I/O bound (one Firebase write and one Turnstile check per key),
so the web server runs one process with **32 threads**:

```
gunicorn app:app --worker-class gthread --workers 1 --threads 32
```

One process is intentional: the rate limits and challenges live in memory, so
multiple workers would not share them. With a local mock of the database, a
load test of **200 simultaneous users** (human check + start + gateway) finished
all 200 keys with zero errors; p95 was under 7 seconds on the test device. Key
expiry is removed in **batched multi-path updates** (200 keys in ~0.4s), not one
request per key.

## Client IP

Rate limiting keys on `CF-Connecting-IP`. On Render the edge is Cloudflare,
which writes that header and rejects a client supplied value, so it cannot be
spoofed. `X-Forwarded-For` is client forgeable and is only a local-run fallback.

## Endpoints

| Path | Purpose |
| --- | --- |
| `GET /` | landing page, result page, or start screen |
| `GET /health` | health check JSON |
| `GET /api/state` | this visitor's real session state |
| `POST /api/human` | verify a Turnstile token once |
| `POST /api/start` | begin the ad step, returns the shortlink |
| `GET /g/<slug>` | the ad return gateway; issues a key |
| `GET /buy` | plans page; the CTA opens Telegram |
| `GET /reset` | reset a key's device binding |
| `POST /api/reset` | clears the device fields for a key |
| `GET /api/verify?key=…` | check whether a key is still valid |
| `GET /stats?token=…` | admin counters (needs `ADMIN_TOKEN`) |

## Environment variables

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | session + cookie signing key (set a long random value) |
| `GATE_SLUG` | fixed, unlisted gateway path |
| `CF_TURNSTILE_SECRET` | Cloudflare Turnstile secret key (**required**) |
| `CF_TURNSTILE_SITE_KEY` | overrides the public site key (test only) |
| `CF_TURNSTILE_VERIFY_URL` | overrides siteverify URL (local tests only) |
| `REQ_LIMIT_PER_MIN` | requests per IP per minute (default `600`) |
| `SHRTFLY_API_KEY` | ShrtFly API token; enables unique per-visitor links |
| `SHRTFLY_LINK` | optional single ShrtFly link if no API key is used |
| `SHRINKME_LINK` | second shared ad link, offered alternately |
| `BUY_TELEGRAM` | Buy-key contact (default `https://t.me/dark_leader65`) |
| `RESET_DEVICE_FIELDS` | fields cleared on reset (default `devices,device`) |
| `RESET_LIMIT_PER_HOUR` | device resets allowed per IP per hour (default `10`) |
| `FIREBASE_SERVICE_ACCOUNT_B64` | base64 service account JSON (preferred) |
| `FIREBASE_SERVICE_ACCOUNT` | raw service account JSON (fallback) |
| `FIREBASE_DB_URL` | Realtime Database URL (has a safe default) |
| `FIREBASE_KEY_PATH` | app key node (default `userinfo`) |
| `FIREBASE_ISSUED_PATH` | private expiry node (default `darkghost/issued`) |
| `FIREBASE_RESELLER_NAME` | `resellerName` written with each key |
| `FIREBASE_ACCESS` | `access` written with each key (default `1`) |
| `FIREBASE_EXPIRE_MODE` | `delete` (default) or `inactive` after 12 hours |
| `DATABASE_URL` | optional PostgreSQL for rate limits and the 5 minute key cache |
| `PUBLIC_BASE_URL` | public origin, e.g. `https://your-service.onrender.com` |
| `ADMIN_TOKEN` | token for `/stats` |
| `BRAND_TELEGRAM` | footer link (default `https://t.me/darkff62`) |
| `GATE_MIN_SECONDS` | minimum flow time (default `30`) |
| `GATE_REFERER_HOSTS` | extra allowed return hosts, comma separated |
| `GATE_RETURN_STRICT` | `1` = require the referer (no cross-site fallback) |
| `REVEAL_SECONDS` | how long the key stays on screen (default `300`) |
| `DAILY_LIMIT` / `BLOCK_SECONDS` / `KEY_TTL_SECONDS` | rate + key rules |

## Deploy on Render

1. Create a **Web Service** from this repo.
2. Build command `pip install -r requirements.txt`, start command
   `gunicorn app:app --worker-class gthread --workers 1 --threads 32 --timeout 60`
   (the included `Procfile` already uses this).
3. Add the environment variables above.
4. Optionally attach a PostgreSQL database and copy its **internal** connection
   string into `DATABASE_URL`. Keys and limits then survive restarts; without it
   the local cache resets, but keys still live in Firebase.

> The free Render web instance sleeps after ~15 minutes idle. Firebase is the
> durable record; the in-memory store only covers rate limits and the 5 minute
> display window.

## What inspecting the page can and cannot reveal

HTML, CSS and JavaScript are always readable by a visitor. This project keeps
every secret and every rule on the server, so a visitor can read the interface
but cannot obtain the key algorithm, mint a key, forge a challenge, or bypass
the IP limit from the client. No Firebase credential is ever sent to the
browser. A hard limit remains: an IP identifies a connection, not a person, so
VPNs and shared networks still exist.