"""Configuration, timezone (UTC+6:30 Myanmar), and duration helpers for SP-Bot."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import FrozenSet, Optional

from dotenv import load_dotenv

load_dotenv()

# Myanmar Standard Time (UTC+6:30)
MMT = timezone(timedelta(hours=6, minutes=30), name="MMT")

DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdwSMHDW])\s*$")
UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 7 * 86400,
}


def parse_duration(raw: str) -> Optional[int]:
    """Parse duration strings like '30d', '7d', '24h', '12h', '30m' into seconds."""
    m = DURATION_RE.match(raw or "")
    if not m:
        return None
    amount = int(m.group(1))
    unit = m.group(2).lower()
    if amount <= 0:
        return None
    return amount * UNIT_SECONDS[unit]


def format_mmt(ts: Optional[int]) -> str:
    """Format a UTC Unix timestamp into Myanmar Time (UTC+6:30)."""
    if not ts:
        return "-"
    dt = datetime.fromtimestamp(int(ts), tz=MMT)
    return dt.strftime("%Y-%m-%d %H:%M:%S MMT")


def format_remaining(seconds: int) -> str:
    """Format remaining seconds into a compact human-readable string."""
    if seconds <= 0:
        return "0m"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _parse_admin_ids(raw: str) -> FrozenSet[int]:
    ids = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    bot_token: str
    db_channel_id: int
    admin_ids: FrozenSet[int]
    spotify_client_id: str
    spotify_client_secret: str
    download_dir: Path
    db_path: Path
    cookies_file: Optional[Path]
    max_file_mb: int
    max_playlist_tracks: int
    expiry_check_interval_sec: int
    payment_info_text: str


def load_config() -> Config:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("Missing BOT_TOKEN in .env")

    raw_channel = os.getenv("DB_CHANNEL_ID", "").strip()
    if not raw_channel or not raw_channel.lstrip("-").isdigit():
        raise RuntimeError("Missing or invalid DB_CHANNEL_ID in .env (e.g. -1001234567890)")

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    if not admin_ids:
        raise RuntimeError("Missing ADMIN_IDS in .env (comma-separated Telegram user IDs)")

    spotify_id = os.getenv("SPOTIPY_CLIENT_ID", "").strip()
    spotify_secret = os.getenv("SPOTIPY_CLIENT_SECRET", "").strip()
    if not spotify_id or not spotify_secret:
        raise RuntimeError("Missing SPOTIPY_CLIENT_ID or SPOTIPY_CLIENT_SECRET in .env")

    # IMPORTANT: Default to SSD-backed path, NOT /tmp (which is often RAM/tmpfs on Vultr)
    download_dir = Path(os.getenv("DOWNLOAD_DIR", "/opt/spbot/downloads")).resolve()
    db_path = Path(os.getenv("DB_PATH", "/opt/spbot/data/spbot.db")).resolve()

    cookies_raw = os.getenv("COOKIES_FILE", "").strip()
    cookies_file = Path(cookies_raw).resolve() if cookies_raw else None

    max_file_mb = max(5, min(50, int(os.getenv("MAX_FILE_MB", "48"))))
    max_playlist_tracks = max(0, int(os.getenv("MAX_PLAYLIST_TRACKS", "0")))  # 0 = all returned tracks
    expiry_check_interval_sec = max(60, int(os.getenv("EXPIRY_CHECK_INTERVAL_SEC", "600")))

    payment_info_text = os.getenv(
        "PAYMENT_INFO_TEXT",
        "Member သက်တမ်းတိုးရန် / ဝယ်ယူရန် ငွေလွှဲပြီး screenshot (payment slip) ကို ဒီ chat ထဲ ပုံအဖြစ် ပို့ပေးပါ။\n"
        "Admin စစ်ဆေးလက်ခံပြီးတာနဲ့ ချက်ချင်း စသုံးလို့ရပါမယ်။",
    )

    download_dir.mkdir(parents=True, exist_ok=True)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    return Config(
        bot_token=bot_token,
        db_channel_id=int(raw_channel),
        admin_ids=admin_ids,
        spotify_client_id=spotify_id,
        spotify_client_secret=spotify_secret,
        download_dir=download_dir,
        db_path=db_path,
        cookies_file=cookies_file,
        max_file_mb=max_file_mb,
        max_playlist_tracks=max_playlist_tracks,
        expiry_check_interval_sec=expiry_check_interval_sec,
        payment_info_text=payment_info_text,
    )
