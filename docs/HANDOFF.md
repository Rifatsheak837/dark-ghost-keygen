# DARK GHOST Getkey — Handoff

This project is **finished and live**. This file is the memory for continuing or
operating it later. It contains **no secret values** — only names, paths and how
things fit together. All secrets live in the Render environment variables.

## Links

- Live site: https://dark-ghost-keygen.onrender.com
- Repo: https://github.com/Rifatsheak837/dark-ghost-keygen
- Render service id: `srv-dcbqf88m7kps73d4e4og`
- Ad link (ShrtFly, one shared link for all visitors): https://shrtslug.biz/9bddm
  - It points at the hidden gateway path. The path itself is `GATE_SLUG` in the
    Render env, never rendered in the UI.

## What it does

1. Visitor opens `/` → sees the start screen.
2. **Continue** shows a Cloudflare Turnstile check. The token is verified by the
   server before anything else happens.
3. `POST /api/start` returns the ShrtFly ad link and creates a hidden,
   single-use challenge in the session.
4. The visitor completes the ad, which returns to the unlisted gateway
   `/g/<GATE_SLUG>`. The gateway rejects typed-in navigation, checks the return
   took at least 60 s, then creates the key.
5. The key is written to Firebase and verified, then shown for 5 minutes.

## Key rules

- Key format `DARK-` + 13 chars from a 32-symbol alphabet (65 bits).
- **Valid 12 hours** (`KEY_TTL_SECONDS`, default 43200). At the end the server
  retires it in Firebase (`delete`, or `inactive` if
  `FIREBASE_EXPIRE_MODE=inactive`).
- 3 keys per day per public IP; exceeding it locks the IP for 1 hour.
- Max 5 Continue clicks per 60 s per IP, then a 5-minute wait.
- Return under 60 s = ad skip: no key, challenge burned.
- No bypass for anyone, including the owner.

## Firebase

Realtime Database `dark-95878`.

| Path | Purpose |
| --- | --- |
| `userinfo/<KEY>` | the key the app reads: `{resellerName, status, access}` |
| `darkghost/issued/<KEY>` | private expiry index: `{createdAt, expiresAt}` |

The server authenticates with a Firebase **service account** (pure-Python RS256,
no extra packages). Only this server writes these paths; `darkghost/issued` is
private to it. Expiry is removed in batched multi-path updates.

## Two stores

- In-memory by default: rate windows, challenges, click limits, the 5-minute
  key cache. **Resets on restart/sleep.**
- PostgreSQL if `DATABASE_URL` is set: same data, durable. Optional.

## Environment variables (names only)

`SECRET_KEY`, `GATE_SLUG`, `CF_TURNSTILE_SECRET`, `CF_TURNSTILE_SITE_KEY`
(optional override), `CF_TURNSTILE_VERIFY_URL` (tests only), `SHRTFLY_LINK`,
`FIREBASE_SERVICE_ACCOUNT_B64`, `FIREBASE_DB_URL`, `FIREBASE_KEY_PATH`,
`FIREBASE_ISSUED_PATH`, `FIREBASE_RESELLER_NAME`, `FIREBASE_ACCESS`,
`FIREBASE_EXPIRE_MODE`, `ADMIN_TOKEN`, `REQ_LIMIT_PER_MIN`, `BRAND_TELEGRAM`,
`GATE_MIN_SECONDS`, `REVEAL_SECONDS`, `KEY_TTL_SECONDS`, `DAILY_LIMIT`,
`BLOCK_SECONDS`, `WINDOW_SECONDS`, `SESSION_DAYS`, `PUBLIC_BASE_URL`,
`DATABASE_URL`.

## Security model

- Turnstile is mandatory: `success`, `action == "dg-verify"`, `hostname` match,
  single use. No secret → the site refuses to start (fail closed).
- The solved state is bound to the client IP; a copied cookie from another IP
  gets 403.
- Client IP from `CF-Connecting-IP` (Cloudflare writes it; Render is behind the
  Cloudflare edge). `X-Forwarded-For` is never trusted.
- CSP / HSTS / `X-Frame-Options: DENY` / nosniff / Permissions-Policy headers.
- 600 requests per IP per minute, 32 KB body cap.

## Running and testing

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
SECRET_KEY=dev COOKIE_SECURE=0 GATE_SLUG=devgate \
  CF_TURNSTILE_SITE_KEY=1x00000000000000000000AA \
  CF_TURNSTILE_SECRET=1x0000000000000000000000000000000AA \
  SHRTFLY_LINK=https://example.com GATE_MIN_SECONDS=0 \
  .venv/bin/python app.py
```

Test keys: `1x…AA` always passes, `2x…AA` always fails, `3x…AA` already spent.

## Known limits / next steps

- Free Render instance: sleeps after ~15 min idle, ~0.1 CPU, ephemeral disk. The
  memory store resets; Firebase remains the durable record.
- Attach a PostgreSQL database for durable rate limits and the key cache.
- A scripted caller can still do the Turnstile + 60 s + gateway sequence; the
  real limits are the single-use challenge, timing and the IP policy.
- Capacity: 32 gthread threads; a local 200-concurrent run finished all 200 keys
  with zero errors and cleanup of 200 keys in ~0.4 s.
