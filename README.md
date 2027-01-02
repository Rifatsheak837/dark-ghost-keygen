# DARK GHOST — Access Key Generator

A small Flask web service that issues short access keys behind a sponsored ad
step and registers each key in the app's Firebase database. It is designed to
run free on [Render](https://render.com).

## How it works

1. A visitor opens `/`. The server sets a hidden device cookie and shows the
   start screen.
2. **Continue** starts a Cloudflare Turnstile check, then `POST /api/start`
   hands out the next sponsored ad link this season has not earned yet.
3. The visitor completes the sponsored step and lands on an unlisted gateway
   path (`/g/<slug>`, never shown in the UI).
4. The gateway rejects typed-in navigation, checks the return was not too fast
   (under 30 seconds means the ads were skipped) and that the return came from
   the sponsor that was offered. A verified return credits **1 DG Coin** to the
   visitor's season (once per sponsor) and redirects to `/`.
5. `/` shows the coin success view. The coin balance is a **15 minute season**
   (refreshed on every credit), and the visitor spends coins on `/manage`
   (`POST /api/buy`) — the only place a key is minted. The key is issued for the
   chosen plan and immediately lives in Firebase for its full duration; the
   site keeps only a short local copy while the key is shown.

Keys look like `DARK-G5N6GSBJCTHGQ`: `DARK-` plus 13 characters from a 32
symbol alphabet (~65 bits of entropy, drawn from the OS CSPRNG). A key is valid
for the duration of the plan it was bought on (6, 12 or 24 hours). At the
end of that time the server retires it in Firebase (deleted, or set to
`inactive` with `FIREBASE_EXPIRE_MODE=inactive`).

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

- **No daily key cap** — one coin per sponsor per 15-minute season (ShrinkMe first; Vplink/Arolinks swap hourly); anti-spam limits below still apply.
  per public IP. Repeating the same sponsor pays nothing and does not use a
  slot. The 24h key costs all 3 coins; it needs all three sponsors completed.
- Exceeding the limit **locks that IP for 1 hour**.
- At most **5 Continue clicks per 60 seconds** per IP, then a 5 minute wait.
- A return in **under 30 seconds** is treated as an ad-skip: no coin, and the
  challenge is burned so reloading the link cannot pass it.
- A gateway return is accepted as a real browser navigation when it carries a
  known provider Referer, or another browser/app Referer (e.g. the Android
  Google app), or is headerless for **ShrtFly / VPLink**. Headerless returns on
  ShrinkMe are rejected (that is the bypass-bot signature). Typed URLs
  (`Sec-Fetch-Site: none`), non-browser HTTP clients and stale/used challenges
  are rejected.
- **Turnstile is mandatory and server-checked.** The token is verified with
  Cloudflare before `/api/start` will release the ad link, together with the
  `action` (`dg-verify`) and `hostname`. Tokens are single-use.
- The solved state is tied to the **client IP**. Copying the session cookie to
  another connection does not skip the check; that IP must solve again.
- If `CF_TURNSTILE_SECRET` is missing the site **refuses to start** instead of
  silently skipping the check.
- Finishing a sponsored step earns **1 DG Coin**; coins are spent in **Manage**
  to mint a key, which shows in Manage for `MANAGED_KEY_TTL_SECONDS` (default
  15 minutes).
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
| `DATABASE_URL` | optional PostgreSQL for rate limits and the short key display cache |
| `PUBLIC_BASE_URL` | public origin, e.g. `https://your-service.onrender.com` |
| `ADMIN_TOKEN` | token for `/stats` |
| `BRAND_TELEGRAM` | footer link (default `https://t.me/darkff62`) |
| `GATE_MIN_SECONDS` | minimum flow time (default `30`) |
| `SEASON_TTL_SECONDS` | coin-balance (season) lifetime, refreshed on every credit (default `900`) |
| `MANAGED_KEY_TTL_SECONDS` | how long a purchased key stays in "Your keys" (default `900`) |
| `SWAP_SHRINKME_VPLINK` | swap the ShrinkMe/VPLink first slot every hour on server time (default `1`; set `0` to stop) |
| `SKIP_ENABLED` | accept the unlisted `/skipN/` links (default `1`; set `0` to reject) |
| `SKIP_TTL_SECONDS` | how long a skip link stays valid (default `60`) |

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
> durable record; the in-memory store only covers rate limits and the short key
> display window.

## What inspecting the page can and cannot reveal

HTML, CSS and JavaScript are always readable by a visitor. This project keeps
every secret and every rule on the server, so a visitor can read the interface
but cannot obtain the key algorithm, mint a key, forge a challenge, or bypass
the IP limit from the client. No Firebase credential is ever sent to the
browser. A hard limit remains: an IP identifies a connection, not a person, so
VPNs and shared networks still exist.
## Telegram bot (@Dark_Ghost_Key_bot)

A private bot sits in front of the same site. It never issues coins or keys
itself: it checks channel membership, hands the user a **single-use 15-minute
link** to `/tg/<token>`, and the existing Turnstile + sponsor + gateway flow
credits the Telegram wallet. Max 3 tasks per 12-hour round; the round resets 12 hours after the first task.

The bot is button-driven: after `/start` it shows an inline keyboard
(**Get Key**, **Buy**, **My Keys**, **Profile**, **Refer**, **Reset Key**, **Help**)
whose presses arrive as
`callback_query` updates and edit the same message in place.

- `Get Key` / `/getkey` — re-checks membership, then shows
  “Complete the task below within 15 minutes” with an **Open link** button
  (`/tg/task/<token>`). That link binds the browser session, creates the
  challenge and jumps straight to the sponsor. After the sponsor, the gateway
  credits the wallet, messages the user in Telegram and redirects the browser
  back to the bot — the website UI is not shown.
- `Buy` / `/buy` — three callback buttons (2 Hours - 1 DGC, 12 Hours - 2 DGC, 24 Hours - 3 DGC). Tapping one spends DGC and issues the key directly in the
  chat (code block + expiry + balance); no website visit.
- `Profile` / `/profile` — name, @username, DGC balance, tasks this round/total.
- `Reset Key` / `/reset` — prompts for a key and clears its device binding via
  Firebase (same reset cap as the website).
- `Refer` / `/refer` — main menu button showing who referred you (their @username), how many users
  you have referred, and your unique link `https://t.me/Dark_Ghost_Key_bot?start=<12digits+word>`
  with a Share button. When a **new** user opens the link and passes the
  three-channel check, both get **+0.5 DGC** (two referrals = 1 DGC). A user can
  be referred only once; existing accounts and self-referrals are rejected.
- `Help` / `/help` — compact command list.
- Start text is the friendly emoji welcome; all other messages stay concise.
- Not joined: the join message has inline **URL buttons** for each channel
  (one tap opens/joins the channel — Telegram rejects channel links in
  `answerCallbackQuery`) plus an **I've joined — Continue** callback button
  (`check`), which re-checks membership and opens the menu.
- `My Keys` / `/mykeys` — lists the user's active keys with expiry and time
  left; expired keys are removed from the list automatically.
- During the rest, only Get Key (button or `/getkey`) returns the remaining time; Buy, My Keys, Profile and Help stay usable.
- Unknown text messages are ignored completely (no reply, no API call). Five
  random non-command messages within 10 minutes put the user in a 30-minute
  silent rest (`wallet.py` `bump_abuse`); commands and buttons are ignored until
  it ends.

### Telegram env vars

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | bot token from @BotFather (secret) |
| `TELEGRAM_WEBHOOK_SECRET` | `secret_token` Telegram echoes on every update |
| `TELEGRAM_LINK_SECRET` | HMAC key for links (falls back to `SECRET_KEY`) |
| `TELEGRAM_LINK_TTL` | link lifetime seconds (default `900`) |
| `TG_TASK_TTL_SECONDS` | Telegram challenge lifetime (default `900`) |
| `TELEGRAM_CHANNELS` | optional JSON list of required chats |

The bot must be an **administrator** in all three chats, otherwise Telegram
refuses `getChatMember` and the join gate stays closed:
`@darkff62`, `@ffbdhacker_11`, `@darkff2and`.

### Wallet

`darkghostTg/` in Firebase: `accounts/<id>` (balance, tasks, window, block,
profile, `ref_code`, `referred_by`, `referrals`), `ledger/<id>/<entry>`
(append-only), `links/<nonce>` (single-use), `keys/<id>/<key>` (purchased keys),
`refcodes/<code>` (code → referrer), `pending/<id>` (unverified referral),
`referrals/<new_id>` (completed referral log), `abuse/<id>` (spam rest). All balance
changes run under one process lock and are written in one multi-path update.
The service runs a single worker; move this to Postgres before scaling out.
R2 is not used for the live balance — it is a good place for nightly ledger
exports.

### Sponsor links

The three sponsor short links (`SHRINKME_LINK`, `VPLINK_LINK`, `AROLINKS_LINK`)
must point to the gateway long URL
`https://dark-ghost-keygen.onrender.com/g/<GATE_SLUG>`. The gateway verifies the
challenge in the user's session, credits DGC and redirects to
`https://t.me/Dark_Ghost_Key_bot`. Pointing a short link straight at the bot
would skip verification and let anyone claim coins.

### Register the webhook

```
https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://dark-ghost-keygen.onrender.com/tg/webhook&secret_token=<TELEGRAM_WEBHOOK_SECRET>&allowed_updates=["message","edited_message","callback_query"]
```


## Channel reactions (merged from the old reaction-bot service)

The keygen service now also reacts to new posts in the main official channel
(`@darkff62`, id `-1002959602099`) with a random emoji per bot, using the same
`BOTS_JSON` bots. Only `channel_post` updates from that channel are handled;
everything else is ignored. Telegram gets `200` immediately and the reaction
runs on three background worker threads.

- Webhook: `POST /react/webhook/<slug>` with header
  `X-Telegram-Bot-Api-Secret-Token: <secret>`.
- Health: `GET /react/health`.
- `BOTS_JSON` is the same list format the old service used.
- The separate `telegram-reaction-bot` Render service is no longer needed once
  the bots' webhooks point here.

## Combined service: website + bot + reactions + admin panel

One Render service (this repo) now hosts everything:

- `/` — the public key website (still active, normal 15-minute season coins).
- `/tg/...` — the Telegram bot webhook, task links and the sponsor gateway.
- `/react/...` — the five channel-reaction bots (`BOTS_JSON`).
- `/Dark/Ghost/Admin/Panel/` — the reseller console (former darkghost-admin):
  login, dashboard, all keys, new key, records, resellers, activity.

The admin panel is mounted with `DispatcherMiddleware` in `app.py`; its code
lives in `admin_panel/` and it keeps its own session cookie
(`dg_admin_session`, path `/Dark/Ghost/Admin/Panel`). It needs two extra env
vars on this service:

| Variable | Purpose |
| --- | --- |
| `ADMIN_SECRET_KEY` | admin session signing key (falls back to `SECRET_KEY`) |
| `RESELLERS_JSON` | owner/reseller accounts for the admin panel |

The bot wallet and the website coins are separate: the website always uses the
15-minute device season (`season_payload` never reads the bot wallet), and
`/api/buy` only spends season coins. Only the sponsor return `/g/<slug>` reads
the Telegram identity (to credit the bot wallet after a `/tg/task` link).

## Website maintenance switch

The normal website is active. Set `SITE_MAINTENANCE=1` on Render (or in the env)
to show a maintenance page directing users to the Telegram bot
(`https://t.me/Dark_Ghost_Key_bot`); set `0` (or remove it) to restore the website
immediately. Bot task links (`/tg/`), sponsor gateway (`/g/`), key verification
(`/api/verify`), reactions (`/react/`) and admin panel always stay active.
