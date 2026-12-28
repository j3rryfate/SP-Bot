"""Entry point for SP-Bot (M4A remux, SQLite, Private-chat-only, MMT expiry & payment slips)."""
from __future__ import annotations

import asyncio
import logging

from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import format_mmt, load_config
from db import Database
from downloader import SpotifyMusicService, sweep_download_root
from handlers import (
    cmd_adduser,
    cmd_ban,
    cmd_kick,
    cmd_pay,
    cmd_pending,
    cmd_start,
    cmd_stats,
    cmd_status,
    cmd_unban,
    cmd_userinfo,
    cmd_users,
    handle_download_callback,
    handle_payment_callback,
    handle_payment_slip,
    handle_text_request,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("spbot")
# Prevent httpx from logging full Telegram Bot API URLs (which contain BOT_TOKEN)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


async def expiry_notifier_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Lightweight periodic notifier for users whose membership just expired."""
    cfg = context.bot_data["config"]
    db: Database = context.bot_data["db"]
    expired_users = db.get_newly_expired_users()
    for user in expired_users:
        uid = int(user["user_id"])
        db.mark_expired_notified(uid)
        if uid in cfg.admin_ids:
            continue
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=(
                    f"သင့် Member သက်တမ်း ကုန်ဆုံးသွားပါပြီ။\n"
                    f"ကုန်ဆုံးချိန်: {format_mmt(user.get('expires_at'))}\n\n"
                    f"ဆက်လက်အသုံးပြုလိုပါက {cfg.payment_info_text}"
                ),
            )
        except TelegramError as exc:
            logger.debug("Could not send expiry notice to %s: %s", uid, exc)


def main() -> None:
    cfg = load_config()

    removed = sweep_download_root(cfg.download_dir)
    if removed:
        logger.info("Startup sweep removed %d leftover item(s) from %s", removed, cfg.download_dir)

    db = Database(cfg.db_path)
    music = SpotifyMusicService(
        client_id=cfg.spotify_client_id,
        client_secret=cfg.spotify_client_secret,
        download_root=cfg.download_dir,
        cookies_file=cfg.cookies_file,
        max_file_mb=cfg.max_file_mb,
        max_playlist_tracks=cfg.max_playlist_tracks,
    )

    app = ApplicationBuilder().token(cfg.bot_token).build()
    app.bot_data["config"] = cfg
    app.bot_data["db"] = db
    app.bot_data["music"] = music
    # Limit to 1 concurrent download/remux to stay safe on 512MB RAM / 1 CPU VPS
    app.bot_data["dl_semaphore"] = asyncio.Semaphore(1)

    private_only = filters.ChatType.PRIVATE

    # User commands
    app.add_handler(CommandHandler("start", cmd_start, filters=private_only))
    app.add_handler(CommandHandler("status", cmd_status, filters=private_only))
    app.add_handler(CommandHandler("pay", cmd_pay, filters=private_only))

    # Admin commands
    app.add_handler(CommandHandler("adduser", cmd_adduser, filters=private_only))
    app.add_handler(CommandHandler("kick", cmd_kick, filters=private_only))
    app.add_handler(CommandHandler("revoke", cmd_kick, filters=private_only))
    app.add_handler(CommandHandler("ban", cmd_ban, filters=private_only))
    app.add_handler(CommandHandler("unban", cmd_unban, filters=private_only))
    app.add_handler(CommandHandler("userinfo", cmd_userinfo, filters=private_only))
    app.add_handler(CommandHandler("users", cmd_users, filters=private_only))
    app.add_handler(CommandHandler("pending", cmd_pending, filters=private_only))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=private_only))

    # Callbacks
    app.add_handler(CallbackQueryHandler(handle_payment_callback, pattern=r"^pay:"))
    app.add_handler(CallbackQueryHandler(handle_download_callback, pattern=r"^dl:"))

    # Payment slip photos & image documents
    app.add_handler(
        MessageHandler(
            private_only & (filters.PHOTO | filters.Document.IMAGE),
            handle_payment_slip,
        )
    )

    # Spotify links & search queries
    app.add_handler(
        MessageHandler(
            private_only & filters.TEXT & ~filters.COMMAND,
            handle_text_request,
        )
    )

    if app.job_queue:
        app.job_queue.run_repeating(
            expiry_notifier_job,
            interval=cfg.expiry_check_interval_sec,
            first=60,
        )

    logger.info("SP-Bot starting (download_dir=%s, db_path=%s)", cfg.download_dir, cfg.db_path)
    try:
        app.run_polling(drop_pending_updates=True)
    finally:
        db.close()


if __name__ == "__main__":
    main()