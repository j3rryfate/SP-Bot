# SP-Bot (M4A Remux + SQLite + MMT User Management)

Vultr Free Tier (`512MB RAM`, `1 CPU`, low SSD storage) အတွက် ပြန်လည်ပြင်ဆင်ထားသော Spotify → YouTube → **M4A (native AAC remux)** Telegram Bot ဖြစ်ပါတယ်။

## အဓိကပါဝင်ချက်များ
- **Private Chat (DM) Only:** Group ထဲမှာ မအလုပ်လုပ်ဘဲ Private Chat တစ်ခုတည်းကနေပဲ သုံးလို့ရပါတယ်။
- **Native M4A Remux:** Re-encode မလုပ်ဘဲ copy/remux + `mutagen` metadata/cover art ထည့်ပေးတာကြောင့် CPU/RAM သက်သာပြီး မြန်ပါတယ်။
- **SSD Auto-Cleanup:** `/tmp` (RAM/tmpfs) ကို လုံးဝမသုံးဘဲ `/opt/spbot/downloads` မှာ ဒေါင်းပြီး Telegram တင်ပြီးတာနဲ့ ချက်ချင်းဖျက်ပါတယ်။
- **Telegram `DB_CHANNEL_ID` Cache:** တစ်ခါဒေါင်းပြီးသားသီချင်းကို `file_id` နဲ့ SQLite ထဲသိမ်းပြီး နောက်လူထပ်တောင်းရင် VPS ကနေ ပြန်မဒေါင်းဘဲ တိုက်ရိုက်ပြန်ပို့ပါတယ်။
- **Exact-Second Expiry (`UTC+6:30 MMT`):** ရက်/နာရီ/မိနစ်/စက္ကန့် အတိအကျ ပြည့်တာနဲ့ ချက်ချင်း သုံးစွဲခွင့်ရပ်ပါတယ်။
- **Payment Slip Approval:** User က ပုံပို့ရင် Admin ဆီ `Approve 7d / 30d / 90d` နဲ့ `Reject` ခလုတ်တွေနဲ့ ရောက်သွားပါမယ်။
- **Kick / Ban / Unban:**
  - `/kick <user_id>` (သို့ `/revoke`): သက်တမ်းချက်ချင်းရပ် (နောက်မှ slip အသစ်ပို့ပြီး ပြန်ဝင်နိုင်)
  - `/ban <user_id> [reason]`: အပြီးပိုင်ပိတ် (slip ပို့ခွင့်ပါ ပိတ်)
  - `/unban <user_id>`: ban ပြန်ဖွင့်

## Vultr VPS ပေါ် တင်နည်း (`/opt/spbot`)

```bash
sudo apt update && sudo apt install -y python3 python3-venv ffmpeg unzip
sudo mkdir -p /opt/spbot/data /opt/spbot/downloads
# zip ဖိုင်ကို /opt/spbot ထဲ ဖြည်ပြီးနောက်:
cd /opt/spbot
python3 -m venv venv
/opt/spbot/venv/bin/pip install --upgrade pip
/opt/spbot/venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env   # BOT_TOKEN, DB_CHANNEL_ID, ADMIN_IDS, SPOTIPY_* အသစ်တွေ ထည့်ပါ

# Test run
/opt/spbot/venv/bin/python main.py
```

### Systemd Service အဖြစ် Run ရန်
```bash
sudo cp /opt/spbot/spbot.service /etc/systemd/system/spbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now spbot
sudo systemctl status spbot
```

## Admin Commands
- `/adduser <user_id> <duration>` (ဥပမာ: `30d`, `7d`, `24h`, `12h`, `30m`)
- `/kick <user_id>` / `/revoke <user_id>`
- `/ban <user_id> [reason]`
- `/unban <user_id>`
- `/userinfo <user_id>`
- `/users`
- `/pending`
- `/stats`

## User Commands
- `/start` — status & instruction ကြည့်ရန်
- `/status` — သက်တမ်းကုန်ချိန် (MMT) နဲ့ download အရေအတွက် ကြည့်ရန်
- `/pay` — payment slip ပို့နည်း ကြည့်ရန်
