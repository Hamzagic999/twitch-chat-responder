# Twitch Live-Aware Multi-Channel Chat Responder

An always-on, Docker-ready Twitch chat responder with a **built-in lightweight Web UI**, powered by Twitch's modern **EventSub WebSockets** (`channel.chat.message`) and **Helix API** (`GET /helix/streams` + `POST /helix/chat/messages`).

## Features

- **Built-in Web UI (manage from laptop, PC, or phone)**:
  - Add, toggle, and remove multiple Twitch channels from your browser.
  - Configure rules per channel (plus Global Rules) with dropdowns & forms — no manual YAML editing needed.
  - **Save & Apply** persists your config and hot-reloads the running bot immediately with zero restart.
  - Built-in **Message Simulator** to test rules before saving, plus a live **Recent Activity** feed.
  - Password-protected via `UI_PASSWORD` (signed `HttpOnly` cookie session) while keeping `/health` open for cloud healthchecks.
- **Live-only activation & overlapping streams in unison**:
  - Polls Twitch for which watched channels are live and only joins/replies while they are live.
  - Overlapping live streams run concurrently on one EventSub WebSocket with global rate-limit spacing.
  - Automatically pauses the WebSocket when all watched channels go offline.
- **Flexible trigger & reply engine**:
  - Trigger on **mentions** (`@your_username`), **trigger words/phrases** (`contains`, `word`, `exact`, `regex`), **mention OR phrase**, or **mention AND phrase**.
  - Filter by **specific account(s)** or **anyone (`*`)**.
  - Randomized non-repeating reply variations with `{chatter}`, `{chatter_login}`, `{channel}`, `{bot}` placeholders, optional Twitch threaded replies, per-rule & per-user cooldowns, human-like random delay, self-message guard, and `dry_run` mode.

---

## 1. Create a Twitch Developer Application (One-Time Setup)

1. Open the [Twitch Developer Console](https://dev.twitch.tv/console/apps/create).
2. Enter:
   - **Name**: Any unique name (e.g. `MyChatResponder`)
   - **OAuth Redirect URLs**: `http://localhost:3000/callback`
   - **Category**: `Chat Bot`
   - **Client Type**: `Confidential`
3. Click **Create**, then **Manage** to copy your **Client ID** and generate a **Client Secret**.

---

## 2. Generate Your Twitch Refresh Token (One-Time Setup)

Run the zero-dependency helper script once on any computer with a browser:

```bash
python3 scripts/get_token.py
```

Sign in as the Twitch account you want to reply from and authorize `user:read:chat` and `user:write:chat`. Copy the printed `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, and `TWITCH_REFRESH_TOKEN`.

---

## 3. Deploy Always-On in the Cloud / Docker

You do **not** need to hand-write a `config.yaml` before deploying — on first boot, the bot starts straight into the Web UI so you can add your channels and rules in your browser.

### Option A: Fly.io (Recommended — ~$2–$5/mo or free allowance, persistent disk)

```bash
fly launch --no-deploy
fly volumes create bot_data --size 1
fly secrets set \
  TWITCH_CLIENT_ID="..." \
  TWITCH_CLIENT_SECRET="..." \
  TWITCH_REFRESH_TOKEN="..." \
  UI_PASSWORD="choose-a-strong-password"
fly deploy
```

Then open `https://<your-app>.fly.dev/` from your laptop or PC!

### Option B: Railway or Render

1. Push this directory to a private GitHub repository.
2. Create a new **Docker** service pointing to the repo.
3. Attach a persistent volume mounted at `/data` (so your Web UI settings and rotated tokens survive redeploys).
4. Set environment variables:
   - `TWITCH_CLIENT_ID`
   - `TWITCH_CLIENT_SECRET`
   - `TWITCH_REFRESH_TOKEN`
   - `UI_PASSWORD`
5. Open the public HTTPS URL Railway/Render gives you and sign in with `UI_PASSWORD`.

### Option C: Docker Compose (VPS / Home Server)

```bash
cp .env.example .env
# Fill in TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET, TWITCH_REFRESH_TOKEN, and UI_PASSWORD
docker compose up -d --build
```

Open `http://<your-server>:8080/` (put behind Caddy/Nginx/Cloudflare Tunnel for HTTPS if exposing over the public internet).

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
