# SP-Bot (M4A Remux + SQLite + MMT User Management)

A Spotify → YouTube → **M4A (native AAC remux)** Telegram Bot optimized for Vultr Free Tier (`512MB RAM`, `1 CPU`, low SSD storage).

## Key Features
- **Private Chat (DM) Only:** Disabled in group chats and works strictly via Private Chat.
- **Native M4A Remux:** Copies/remuxes without re-encoding and embeds `mutagen` metadata and cover art for fast processing and low CPU/RAM usage.
- **SSD Auto-Cleanup:** Avoids `/tmp` (RAM/tmpfs) entirely; downloads into `/opt/spbot/downloads` and deletes files immediately after uploading to Telegram.
- **Telegram `DB_CHANNEL_ID` Cache:** Stores each downloaded track's `file_id` in SQLite so future requests are served directly from cache without re-downloading on the VPS.
- **Exact-Second Expiry (`UTC+6:30 MMT`):** Access is revoked the exact second a user's subscription reaches its expiration day, hour, minute, and second.
- **Payment Slip Approval:** When a user sends a payment slip image, Admins receive it with `Approve 7d / 30d / 90d` and `Reject` buttons.
- **Kick / Ban / Unban:**
  - `/kick <user_id>` (or `/revoke`): Immediately ends access (the user can still send a new slip to rejoin later).
  - `/ban <user_id> [reason]`: Permanently blocks the user (including submitting payment slips).
  - `/unban <user_id>`: Removes a ban.

## Deploying on a Vultr VPS (`/opt/spbot`)

```bash
sudo apt update && sudo apt install -y python3 python3-venv ffmpeg unzip
sudo mkdir -p /opt/spbot/data /opt/spbot/downloads
# After extracting the zip file into /opt/spbot:
cd /opt/spbot
python3 -m venv venv
/opt/spbot/venv/bin/pip install --upgrade pip
/opt/spbot/venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env   # Add your BOT_TOKEN, DB_CHANNEL_ID, ADMIN_IDS, and SPOTIPY_* values

# Test run
/opt/spbot/venv/bin/python main.py
```

### Run as a Systemd Service
```bash
sudo cp /opt/spbot/spbot.service /etc/systemd/system/spbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now spbot
sudo systemctl status spbot
```

## Admin Commands
- `/adduser <user_id> <duration>` (e.g., `30d`, `7d`, `24h`, `12h`, `30m`)
- `/kick <user_id>` / `/revoke <user_id>`
- `/ban <user_id> [reason]`
- `/unban <user_id>`
- `/userinfo <user_id>`
- `/users`
- `/pending`
- `/stats`

## User Commands
- `/start` — Check status and view instructions
- `/status` — View expiry time (MMT) and download count
- `/pay` — View payment slip submission instructions
