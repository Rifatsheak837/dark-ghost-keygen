# DARK GHOST — Access Key Generator

A small Flask web service that issues short access keys behind a ShrtFly ad
step. It is designed to run free on [Render](https://render.com).

## How it works

1. A visitor opens `/`. The server sets a hidden device cookie and shows the
   start screen.
2. **Continue** calls `POST /api/start`. The server records the time and asks
   ShrtFly to wrap `/claim?t=<challenge>` in a unique ad shortlink.
3. The visitor completes the ShrtFly step and lands back on `/claim`.
4. `/claim` confirms the return was not too fast (a click through in seconds
   means the ads were skipped), then issues a key and stores it against the
   device. It redirects to `/` so the address bar stays normal.
5. `/` keeps showing the key for the reveal window (5 minutes), then returns to
   the start.

Keys look like `DARK-G5N6GSBJCTHGQ`: `DARK-` plus 13 characters from a 32
symbol alphabet (~65 bits of entropy, drawn from the OS CSPRNG). They stay
valid for 24 hours and are purged from the store once expired.

## Rules enforced on the server

- Up to **3 keys per day** per public IP.
- Exceeding the limit **locks that IP for 1 hour**.
- A return in **under 30 seconds** is treated as an ad-skip: no key, and the
  challenge is burned so reloading the link cannot pass it.
- The key is displayed for **5 minutes**, then the site returns to the start.
- **No bypass.** There is no test, owner or admin path that issues a key. Every
  key needs a fresh, single-use challenge. `/stats` is read-only (counts), it
  cannot mint keys.
- Responses are sent with `Cache-Control: no-store`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff`.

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
| `POST /api/start` | begin the ad step, returns the shortlink |
| `GET /claim?t=…` | the ShrtFly destination; issues a key |
| `GET /api/verify?key=…` | check whether a key is still valid |
| `GET /stats?token=…` | admin counters (needs `ADMIN_TOKEN`) |

## Environment variables

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | session + cookie signing key (set a long random value) |
| `SHRTFLY_API_KEY` | ShrtFly API token; enables unique per-visitor links |
| `SHRTFLY_STATIC_URL` | optional single ShrtFly link if no API key is used |
| `DATABASE_URL` | optional PostgreSQL; without it an in-memory store is used |
| `PUBLIC_BASE_URL` | public origin, e.g. `https://your-service.onrender.com` |
| `ADMIN_TOKEN` | token for `/stats` |
| `BRAND_TELEGRAM` | footer link (default `https://t.me/darkff62`) |
| `MIN_CONFIRM_SECONDS` | minimum flow time (default `30`) |
| `REVEAL_SECONDS` | how long the key stays on screen (default `300`) |
| `DAILY_LIMIT` / `BLOCK_SECONDS` / `KEY_TTL_SECONDS` | rate + key rules |

## Deploy on Render

1. Create a **Web Service** from this repo.
2. Build command `pip install -r requirements.txt`,
   start command `gunicorn app:app --workers 1 --threads 8 --timeout 60`.
3. Add the environment variables above.
4. Optionally attach a PostgreSQL database and copy its **internal** connection
   string into `DATABASE_URL` so keys survive restarts.

> The free Render web instance sleeps after ~15 minutes idle and its disk is
> ephemeral; without `DATABASE_URL` keys and rate limits reset on restart.

## What inspecting the page can and cannot reveal

HTML, CSS and JavaScript are always readable by a visitor. This project keeps
every secret and every rule on the server, so a visitor can read the interface
but cannot obtain the key algorithm, mint a key, forge a challenge, or bypass
the IP limit from the client. A hard limit remains: an IP identifies a
connection, not a person, so VPNs and shared networks still exist.
