"""Telegram handlers: Private-chat-only access control, payment slips, admin panel, and M4A downloader."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import Config, format_mmt, format_remaining, parse_duration
from db import Database
from downloader import SpotifyMusicService, TrackInfo, cleanup_directory, parse_spotify_url

logger = logging.getLogger(__name__)


def _is_private(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == ChatType.PRIVATE)


def _is_admin(update: Update, cfg: Config) -> bool:
    user = update.effective_user
    return bool(user and user.id in cfg.admin_ids)


def _user_label(user_id: int, username: Optional[str], first_name: Optional[str]) -> str:
    uname = f"@{username}" if username else "-"
    fname = first_name or "User"
    return f"{fname} ({uname}) [ID: {user_id}]"


def _payment_buttons(payment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Approve 7d", callback_data=f"pay:approve:{payment_id}:7d"),
                InlineKeyboardButton("Approve 30d", callback_data=f"pay:approve:{payment_id}:30d"),
            ],
            [
                InlineKeyboardButton("Approve 90d", callback_data=f"pay:approve:{payment_id}:90d"),
                InlineKeyboardButton("Reject", callback_data=f"pay:reject:{payment_id}"),
            ],
        ]
    )


def _get_services(context: ContextTypes.DEFAULT_TYPE):
    cfg: Config = context.bot_data["config"]
    db: Database = context.bot_data["db"]
    music: SpotifyMusicService = context.bot_data["music"]
    sem: asyncio.Semaphore = context.bot_data["dl_semaphore"]
    return cfg, db, music, sem


async def _deny_message(update: Update, status: str, user_row: Optional[dict], cfg: Config) -> None:
    msg = update.effective_message
    if not msg:
        return
    if status == "banned":
        reason = (user_row or {}).get("ban_reason")
        extra = f"\nအကြောင်းပြချက်: {reason}" if reason else ""
        await msg.reply_text(f"သင့်အကောင့်ကို Bot အသုံးပြုခွင့် ပိတ်ထားပါတယ်။{extra}")
    elif status == "expired":
        exp_str = format_mmt((user_row or {}).get("expires_at"))
        await msg.reply_text(
            f"သင့် Member သက်တမ်း ကုန်ဆုံးသွားပါပြီ။\n"
            f"ကုန်ဆုံးချိန်: {exp_str}\n\n"
            f"{cfg.payment_info_text}"
        )
    else:
        await msg.reply_text(
            f"Bot ကို အသုံးပြုရန် Member ဝယ်ယူ/သက်တမ်းတိုးရန် လိုအပ်ပါတယ်။\n\n"
            f"{cfg.payment_info_text}"
        )


# ---------- Core User Commands ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    user = update.effective_user
    if not user:
        return
    db.upsert_user_profile(user.id, user.username, user.first_name)

    status, row = db.get_access_status(user.id, cfg.admin_ids)
    if status == "admin":
        await update.effective_message.reply_text(
            "Admin အဖြစ် ဝင်ရောက်ထားပါတယ်။\n"
            "Spotify track/album/playlist link သို့မဟုတ် သီချင်းနာမည် ပို့ပြီး M4A ဒေါင်းလို့ရပါတယ်။\n\n"
            "Admin commands: /users, /pending, /stats, /adduser, /kick, /ban, /unban, /userinfo"
        )
        return
    if status == "active":
        exp = int(row["expires_at"])
        rem = format_remaining(exp - int(time.time()))
        await update.effective_message.reply_text(
            f"မင်္ဂလာပါ {user.first_name or ''}!\n"
            f"Status: Active\n"
            f"ကုန်ဆုံးချိန်: {format_mmt(exp)} (ကျန်ရှိချိန်: {rem})\n\n"
            f"Spotify link သို့မဟုတ် သီချင်းနာမည် ပို့ပြီး M4A ဒေါင်းလို့ရပါပြီ။"
        )
        return
    await _deny_message(update, status, row, cfg)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    user = update.effective_user
    if not user:
        return
    db.upsert_user_profile(user.id, user.username, user.first_name)
    status, row = db.get_access_status(user.id, cfg.admin_ids)
    if status == "admin":
        await update.effective_message.reply_text("Status: Admin (အမြဲတမ်း အသုံးပြုနိုင်ပါတယ်)")
    elif status == "active":
        exp = int(row["expires_at"])
        joined = row.get("joined_at")
        rem = format_remaining(exp - int(time.time()))
        dl_count = db.count_user_downloads(user.id)
        await update.effective_message.reply_text(
            f"Status: Active\n"
            f"စဝင်ချိန်: {format_mmt(joined)}\n"
            f"ကုန်ဆုံးချိန်: {format_mmt(exp)}\n"
            f"ကျန်ရှိချိန်: {rem}\n"
            f"ဒေါင်းပြီးသမျှ: {dl_count} ပုဒ်"
        )
    else:
        await _deny_message(update, status, row, cfg)


async def cmd_pay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    user = update.effective_user
    if not user:
        return
    banned, reason = db.is_user_banned(user.id)
    if banned:
        extra = f"\nအကြောင်းပြချက်: {reason}" if reason else ""
        await update.effective_message.reply_text(
            f"သင့်အကောင့်ကို ပိတ်ထားသဖြင့် payment slip ပို့လို့မရပါ။{extra}"
        )
        return
    await update.effective_message.reply_text(cfg.payment_info_text)


# ---------- Payment Slip Handler ----------

async def handle_payment_slip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    db.upsert_user_profile(user.id, user.username, user.first_name)

    if user.id in cfg.admin_ids:
        await msg.reply_text("Admin အကောင့်ဖြစ်၍ payment slip ပို့ရန် မလိုပါ။")
        return

    banned, reason = db.is_user_banned(user.id)
    if banned:
        extra = f"\nအကြောင်းပြချက်: {reason}" if reason else ""
        await msg.reply_text(f"သင့်အကောင့်ကို ပိတ်ထားသဖြင့် payment slip လက်မခံပါ။{extra}")
        return

    if db.has_recent_pending_payment(user.id, window_sec=180):
        await msg.reply_text("သင့် payment slip ကို Admin ဆီ ပို့ထားပြီးသားပါ။ ခဏစောင့်ပေးပါခင်ဗျ။")
        return

    file_id = None
    file_type = "photo"
    if msg.photo:
        file_id = msg.photo[-1].file_id
        file_type = "photo"
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        file_id = msg.document.file_id
        file_type = "document"
    else:
        return

    caption = (msg.caption or "").strip()[:500]
    payment_id = db.create_payment(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        file_id=file_id,
        file_type=file_type,
        caption=caption,
    )

    label = _user_label(user.id, user.username, user.first_name)
    now_str = format_mmt(int(time.time()))
    admin_caption = (
        f"Payment Slip #{payment_id}\n"
        f"User: {label}\n"
        f"ပို့ချိန်: {now_str}"
    )
    if caption:
        admin_caption += f"\nမှတ်ချက်: {caption}"

    sent_count = 0
    markup = _payment_buttons(payment_id)
    for admin_id in cfg.admin_ids:
        try:
            if file_type == "photo":
                await context.bot.send_photo(
                    chat_id=admin_id,
                    photo=file_id,
                    caption=admin_caption,
                    reply_markup=markup,
                )
            else:
                await context.bot.send_document(
                    chat_id=admin_id,
                    document=file_id,
                    caption=admin_caption,
                    reply_markup=markup,
                )
            sent_count += 1
        except TelegramError as exc:
            logger.warning("Failed to forward payment slip #%s to admin %s: %s", payment_id, admin_id, exc)

    if sent_count > 0:
        await msg.reply_text(
            f"Payment slip (#{payment_id}) ကို Admin ဆီ ပို့ပြီးပါပြီ။\n"
            f"Admin လက်ခံအတည်ပြုပြီးတာနဲ့ အကြောင်းကြားပေးပါမယ်ခင်ဗျ။"
        )
    else:
        await msg.reply_text("Admin ဆီ ပို့ရာတွင် error တက်သွားပါတယ်။ ခဏနေမှ ထပ်ပို့ကြည့်ပေးပါ။")


async def handle_payment_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        await query.answer("Admin only.", show_alert=True)
        return

    parts = query.data.split(":")
    if len(parts) < 3 or parts[0] != "pay":
        await query.answer()
        return

    action = parts[1]
    if not parts[2].isdigit():
        await query.answer("Invalid payment ID.", show_alert=True)
        return
    payment_id = int(parts[2])

    payment = db.get_payment(payment_id)
    if not payment:
        await query.answer("Payment record မတွေ့ပါ။", show_alert=True)
        return
    if payment["status"] != "pending":
        await query.answer(f"ပြီးပြီးသားပါ ({payment['status']})။", show_alert=True)
        return

    reviewer_id = update.effective_user.id
    target_user_id = int(payment["user_id"])

    if action == "approve":
        duration_str = parts[3] if len(parts) >= 4 else "30d"
        duration_sec = parse_duration(duration_str)
        if not duration_sec:
            await query.answer("Invalid duration.", show_alert=True)
            return

        if not db.review_payment(payment_id, "approved", reviewer_id, duration_str):
            await query.answer("အခြား Admin စစ်ဆေးပြီးသားပါ။", show_alert=True)
            return

        joined_at, expires_at = db.grant_membership(target_user_id, duration_sec)
        await query.answer(f"Approved ({duration_str})")

        new_caption = (
            f"{query.message.caption or f'Payment Slip #{payment_id}'}\n\n"
            f"Status: APPROVED ({duration_str})\n"
            f"By Admin: {reviewer_id}\n"
            f"Expires: {format_mmt(expires_at)}"
        )
        try:
            await query.edit_message_caption(caption=new_caption, reply_markup=None)
        except TelegramError:
            pass

        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"သင့် Payment Slip (#{payment_id}) ကို Admin လက်ခံအတည်ပြုလိုက်ပါပြီ!\n"
                    f"သက်တမ်း: {duration_str}\n"
                    f"စဝင်ချိန်: {format_mmt(joined_at)}\n"
                    f"ကုန်ဆုံးချိန်: {format_mmt(expires_at)}\n\n"
                    f"Spotify link သို့မဟုတ် သီချင်းနာမည် ပို့ပြီး အခုပဲ စသုံးလို့ရပါပြီ။"
                ),
            )
        except TelegramError as exc:
            logger.warning("Could not notify approved user %s: %s", target_user_id, exc)

    elif action == "reject":
        if not db.review_payment(payment_id, "rejected", reviewer_id):
            await query.answer("အခြား Admin စစ်ဆေးပြီးသားပါ။", show_alert=True)
            return

        await query.answer("Rejected")
        new_caption = (
            f"{query.message.caption or f'Payment Slip #{payment_id}'}\n\n"
            f"Status: REJECTED\n"
            f"By Admin: {reviewer_id}"
        )
        try:
            await query.edit_message_caption(caption=new_caption, reply_markup=None)
        except TelegramError:
            pass

        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"သင့် Payment Slip (#{payment_id}) ကို Admin မှ လက်မခံ (Reject) လိုက်ပါတယ်။\n"
                    f"ပြန်လည်စစ်ဆေးပြီး အမှန်အတိုင်း ထပ်မံပို့ပေးနိုင်ပါတယ်။"
                ),
            )
        except TelegramError as exc:
            logger.warning("Could not notify rejected user %s: %s", target_user_id, exc)


# ---------- Admin Commands ----------

async def cmd_adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    args = context.args or []
    if len(args) < 2 or not args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /adduser <user_id> <duration>\nဥပမာ: /adduser 123456789 30d  (သို့ 7d, 24h, 12h)")
        return
    user_id = int(args[0])
    duration_str = args[1]
    duration_sec = parse_duration(duration_str)
    if not duration_sec:
        await update.effective_message.reply_text("Duration ပုံစံမှားနေပါတယ်။ ဥပမာ: 30d, 7d, 24h, 6h, 30m")
        return

    joined_at, expires_at = db.grant_membership(user_id, duration_sec)
    await update.effective_message.reply_text(
        f"User {user_id} ကို သက်တမ်း {duration_str} ပေးပြီးပါပြီ။\n"
        f"စဝင်ချိန်: {format_mmt(joined_at)}\n"
        f"ကုန်ဆုံးချိန်: {format_mmt(expires_at)}"
    )
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=(
                f"Bot အသုံးပြုခွင့် ({duration_str}) ရရှိပါပြီ။\n"
                f"စဝင်ချိန်: {format_mmt(joined_at)}\n"
                f"ကုန်ဆုံးချိန်: {format_mmt(expires_at)}"
            ),
        )
    except TelegramError:
        pass


async def cmd_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    args = context.args or []
    if len(args) < 1 or not args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /kick <user_id>")
        return
    user_id = int(args[0])
    if user_id in cfg.admin_ids:
        await update.effective_message.reply_text("Admin ကို kick လုပ်လို့မရပါ။")
        return
    ok = db.kick_user(user_id)
    if not ok:
        await update.effective_message.reply_text("အဲ့ဒီ user_id ကို database ထဲ မတွေ့ပါ။")
        return
    await update.effective_message.reply_text(
        f"User {user_id} ရဲ့ သက်တမ်းကို ချက်ချင်း ရပ်လိုက်ပါပြီ (Kick)။\n"
        f"နောက်မှ payment slip အသစ်ပို့ပြီး ပြန်ဝင်လို့ရပါတယ်။"
    )
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text="သင့် Bot အသုံးပြုခွင့်ကို Admin မှ ရပ်ဆိုင်းလိုက်ပါပြီ။ ပြန်လည်သုံးလိုပါက payment slip ပို့ပေးနိုင်ပါတယ်။",
        )
    except TelegramError:
        pass


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    args = context.args or []
    if len(args) < 1 or not args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /ban <user_id> [reason]")
        return
    user_id = int(args[0])
    if user_id in cfg.admin_ids:
        await update.effective_message.reply_text("Admin ကို ban လုပ်လို့မရပါ။")
        return
    reason = " ".join(args[1:]).strip() if len(args) > 1 else None
    db.ban_user(user_id, reason)
    msg = f"User {user_id} ကို အပြီးပိုင် Ban လိုက်ပါပြီ။"
    if reason:
        msg += f"\nအကြောင်းပြချက်: {reason}"
    await update.effective_message.reply_text(msg)
    try:
        extra = f"\nအကြောင်းပြချက်: {reason}" if reason else ""
        await context.bot.send_message(
            chat_id=user_id,
            text=f"သင့်အကောင့်ကို Admin မှ အပြီးပိုင် ပိတ်ပင် (Ban) လိုက်ပါပြီ။{extra}",
        )
    except TelegramError:
        pass


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    args = context.args or []
    if len(args) < 1 or not args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /unban <user_id>")
        return
    user_id = int(args[0])
    ok = db.unban_user(user_id)
    if not ok:
        await update.effective_message.reply_text("အဲ့ဒီ user_id ကို database ထဲ မတွေ့ပါ။")
        return
    await update.effective_message.reply_text(f"User {user_id} ကို Unban လုပ်ပြီးပါပြီ။ (အသုံးပြုရန် /adduser သို့ slip approve လုပ်ပေးရပါမယ်)")


async def cmd_userinfo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    args = context.args or []
    if len(args) < 1 or not args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /userinfo <user_id>")
        return
    user_id = int(args[0])
    user = db.get_user(user_id)
    if not user:
        await update.effective_message.reply_text("အဲ့ဒီ user_id ကို database ထဲ မတွေ့ပါ။")
        return

    status, _ = db.get_access_status(user_id, cfg.admin_ids)
    exp = user.get("expires_at")
    rem = format_remaining(int(exp) - int(time.time())) if (exp and status == "active") else "-"
    dl_count = db.count_user_downloads(user_id)
    pay_count = db.count_user_payments(user_id)

    lines = [
        f"User: {_user_label(user_id, user.get('username'), user.get('first_name'))}",
        f"Status: {status.upper()}",
        f"စဝင်ချိန်: {format_mmt(user.get('joined_at'))}",
        f"ကုန်ဆုံးချိန်: {format_mmt(exp)}",
        f"ကျန်ရှိချိန်: {rem}",
        f"Downloads: {dl_count} | Payments: {pay_count}",
    ]
    if user.get("is_banned") and user.get("ban_reason"):
        lines.append(f"Ban reason: {user['ban_reason']}")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    summary, rows = db.list_users_summary(limit=25)
    now = int(time.time())
    lines = [
        f"Users Summary — Total: {summary['total']} | Active: {summary['active']} | Expired: {summary['expired']} | Banned: {summary['banned']}",
        "",
    ]
    for r in rows:
        uid = r["user_id"]
        uname = f"@{r['username']}" if r.get("username") else r.get("first_name") or "-"
        if r["is_banned"]:
            st = "BANNED"
        elif r.get("expires_at") and int(r["expires_at"]) > now:
            st = f"ACTIVE ({format_remaining(int(r['expires_at']) - now)} left)"
        elif r.get("expires_at"):
            st = "EXPIRED"
        else:
            st = "NONE"
        lines.append(f"- {uid} ({uname}): {st}")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    pending = db.get_pending_payments(limit=15)
    if not pending:
        await update.effective_message.reply_text("စစ်ဆေးရန် ကျန်နေသော payment slip မရှိပါ။")
        return
    for p in pending:
        label = _user_label(p["user_id"], p.get("username"), p.get("first_name"))
        cap = f"Payment Slip #{p['id']}\nUser: {label}\nပို့ချိန်: {format_mmt(p['created_at'])}"
        if p.get("caption"):
            cap += f"\nမှတ်ချက်: {p['caption']}"
        markup = _payment_buttons(p["id"])
        try:
            if p["file_type"] == "photo":
                await update.effective_message.reply_photo(photo=p["file_id"], caption=cap, reply_markup=markup)
            else:
                await update.effective_message.reply_document(document=p["file_id"], caption=cap, reply_markup=markup)
        except TelegramError as exc:
            await update.effective_message.reply_text(f"#{p['id']} ပြသရာတွင် error: {exc}")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, _, _ = _get_services(context)
    if not _is_admin(update, cfg):
        return
    stats = db.get_stats()
    usage = shutil.disk_usage(str(cfg.download_dir))
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    await update.effective_message.reply_text(
        f"Bot Stats\n"
        f"Users: {stats['users_total']} (Active: {stats['users_active']}, Expired: {stats['users_expired']}, Banned: {stats['users_banned']})\n"
        f"Pending slips: {stats['payments_pending']}\n"
        f"Cached tracks (DB Channel): {stats['tracks_cached']}\n"
        f"Total downloads served: {stats['downloads_total']}\n"
        f"Disk ({cfg.download_dir}): {free_gb:.2f} GB free / {total_gb:.2f} GB total"
    )


# ---------- Song Delivery (Cache-First + Auto-Delete M4A) ----------

async def _send_or_download_track(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    track: TrackInfo,
    cfg: Config,
    db: Database,
    music: SpotifyMusicService,
    sem: asyncio.Semaphore,
) -> bool:
    cached = db.get_cached_track(track.spotify_id)
    if cached and cached.get("file_id"):
        try:
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=cached["file_id"],
                title=track.title,
                performer=track.artist,
                duration=track.duration_sec or None,
            )
            db.log_download(user_id, track.spotify_id, from_cache=True)
            return True
        except TelegramError as exc:
            logger.warning("Cached file_id failed for %s (%s); re-downloading.", track.spotify_id, exc)
            db.delete_cached_track(track.spotify_id)

    async with sem:
        work_dir = None
        try:
            m4a_path, cover_path, work_dir = await asyncio.to_thread(music.download_m4a, track)
            with m4a_path.open("rb") as audio_fh:
                thumb_fh = cover_path.open("rb") if (cover_path and cover_path.exists()) else None
                try:
                    sent_db = await context.bot.send_audio(
                        chat_id=cfg.db_channel_id,
                        audio=audio_fh,
                        title=track.title,
                        performer=track.artist,
                        duration=track.duration_sec or None,
                        thumbnail=thumb_fh,
                        filename=m4a_path.name,
                    )
                finally:
                    if thumb_fh:
                        thumb_fh.close()

            if not sent_db.audio or not sent_db.audio.file_id:
                raise RuntimeError("Telegram did not return an audio file_id.")

            db.save_cached_track(
                spotify_id=track.spotify_id,
                title=track.title,
                artist=track.artist,
                album=track.album,
                duration_sec=track.duration_sec,
                file_id=sent_db.audio.file_id,
                db_msg_id=sent_db.message_id,
            )

            await context.bot.send_audio(
                chat_id=chat_id,
                audio=sent_db.audio.file_id,
                title=track.title,
                performer=track.artist,
                duration=track.duration_sec or None,
            )
            db.log_download(user_id, track.spotify_id, from_cache=False)
            return True
        finally:
            # Always delete downloaded files immediately to protect Vultr SSD
            if work_dir is not None:
                cleanup_directory(work_dir)


async def _send_cover_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    title: str,
    artist: str,
    release_date: str,
    total_tracks: int,
    cover_url: Optional[str],
    audio_format: str = "M4A (AAC)",
) -> None:
    rel = (release_date or "").split("T", 1)[0].strip() or "-"
    caption = (
        f"🎵 Title : {title}\n"
        f"👤 Artist : {artist}\n"
        f"📅 Release Date : {rel}\n"
        f"🔢 Total Tracks : {total_tracks}\n"
        f"💿 Format : {audio_format}"
    )
    if cover_url:
        try:
            await context.bot.send_photo(chat_id=chat_id, photo=cover_url, caption=caption)
            return
        except TelegramError as exc:
            logger.debug("Could not send cover photo (%s); sending text card.", exc)
    try:
        await context.bot.send_message(chat_id=chat_id, text=caption)
    except TelegramError:
        pass


async def handle_text_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_private(update):
        return
    cfg, db, music, sem = _get_services(context)
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return

    db.upsert_user_profile(user.id, user.username, user.first_name)

    # Real-time exact-second access check
    status, row = db.get_access_status(user.id, cfg.admin_ids)
    if status not in ("admin", "active"):
        await _deny_message(update, status, row, cfg)
        return

    text = msg.text.strip()
    parsed = parse_spotify_url(text)

    if parsed:
        kind, item_id = parsed
        status_msg = await msg.reply_text("ရှာနေပါတယ်...")
        try:
            if kind == "track":
                track = await asyncio.to_thread(music.fetch_track, item_id)
                await _send_cover_card(
                    context=context,
                    chat_id=msg.chat_id,
                    title=track.title,
                    artist=track.artist,
                    release_date=track.release_date,
                    total_tracks=1,
                    cover_url=track.cover_url,
                )
                await status_msg.edit_text(f"Downloading M4A: {track.artist} - {track.title}")
                await _send_or_download_track(context, msg.chat_id, user.id, track, cfg, db, music, sem)
                try:
                    await status_msg.delete()
                except TelegramError:
                    pass
                await context.bot.send_message(
                    chat_id=msg.chat_id,
                    text=f"✅ Track Download Finished!\n{track.artist} - {track.title}",
                )
            elif kind in ("album", "playlist"):
                if kind == "album":
                    info = await asyncio.to_thread(music.fetch_album, item_id)
                else:
                    info = await asyncio.to_thread(music.fetch_playlist, item_id)

                tracks = info.tracks
                if not tracks:
                    await status_msg.edit_text("သီချင်းမတွေ့ပါ။")
                    return

                await _send_cover_card(
                    context=context,
                    chat_id=msg.chat_id,
                    title=info.title,
                    artist=info.artist,
                    release_date=info.release_date,
                    total_tracks=info.total_tracks or len(tracks),
                    cover_url=info.cover_url,
                )
                await status_msg.edit_text(f"{kind.title()}: {info.title} ({len(tracks)} ပုဒ်) စတင်ဒေါင်းနေပါတယ်...")
                ok_count = 0
                aborted_reason = None
                for idx, t in enumerate(tracks, start=1):
                    # Re-check access between tracks so expiry stops immediately
                    cur_status, cur_row = db.get_access_status(user.id, cfg.admin_ids)
                    if cur_status not in ("admin", "active"):
                        await _deny_message(update, cur_status, cur_row, cfg)
                        break
                    was_cached = bool(db.get_cached_track(t.spotify_id))
                    try:
                        await status_msg.edit_text(f"[{idx}/{len(tracks)}] {t.artist} - {t.title}")
                        await _send_or_download_track(context, msg.chat_id, user.id, t, cfg, db, music, sem)
                        ok_count += 1
                    except Exception as exc:
                        err_text = str(exc)
                        logger.warning("Failed track %s: %s", t.spotify_id, err_text)
                        if "Sign in to confirm" in err_text or "not a bot" in err_text:
                            aborted_reason = "YouTube cookies သက်တမ်းကုန်နေပါတယ် (သို့) ယာယီ ကန့်သတ်ခံထားရပါတယ်။"
                            break
                    # Fixed delay between non-cached tracks to avoid bursting upstream requests
                    if not was_cached and idx < len(tracks):
                        await asyncio.sleep(3)
                try:
                    await status_msg.delete()
                except TelegramError:
                    pass
                label_type = "Album" if kind == "album" else "Playlist"
                icon = "💿" if kind == "album" else "📋"
                if aborted_reason:
                    await context.bot.send_message(
                        chat_id=msg.chat_id,
                        text=(
                            f"⚠️ {label_type} Download ရပ်တန့်လိုက်ပါတယ် ({ok_count}/{len(tracks)} ပုဒ် ပို့ပြီးပါပြီ)\n"
                            f"{icon} {info.title}\n{aborted_reason}"
                        ),
                    )
                else:
                    await context.bot.send_message(
                        chat_id=msg.chat_id,
                        text=(
                            f"✅ {label_type} Download Finished! ({ok_count}/{len(tracks)} ပုဒ် ပို့ပြီးပါပြီ)\n"
                            f"{icon} {info.title}"
                        ),
                    )
        except Exception as exc:
            logger.exception("Error processing Spotify link %s", text)
            await status_msg.edit_text(f"Download မအောင်မြင်ပါ: {exc}")
        return

    # Plain text search on Spotify
    status_msg = await msg.reply_text("Spotify မှာ ရှာနေပါတယ်...")
    try:
        tracks = await asyncio.to_thread(music.search_tracks, text, 5)
        if not tracks:
            await status_msg.edit_text("သီချင်းမတွေ့ပါ။")
            return
        buttons = [
            [
                InlineKeyboardButton(
                    f"{t.artist} - {t.title}"[:60],
                    callback_data=f"dl:{t.spotify_id}",
                )
            ]
            for t in tracks
        ]
        await status_msg.edit_text(
            "ဒေါင်းလိုတဲ့ သီချင်းကို ရွေးပါ:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except Exception as exc:
        logger.exception("Spotify search failed for %s", text)
        await status_msg.edit_text(f"ရှာဖွေရာတွင် error တက်ပါတယ်: {exc}")


async def handle_download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("dl:"):
        return
    if not _is_private(update):
        await query.answer()
        return
    cfg, db, music, sem = _get_services(context)
    user = update.effective_user
    if not user:
        await query.answer()
        return

    # Real-time exact-second access check
    status, row = db.get_access_status(user.id, cfg.admin_ids)
    if status not in ("admin", "active"):
        await query.answer("သက်တမ်းကုန်ဆုံးနေပါပြီ (သို့) ခွင့်မပြုထားပါ။", show_alert=True)
        await _deny_message(update, status, row, cfg)
        return

    track_id = query.data.split(":", 1)[1].strip()
    await query.answer("Downloading M4A...")
    try:
        track = await asyncio.to_thread(music.fetch_track, track_id)
        await _send_cover_card(
            context=context,
            chat_id=query.message.chat_id,
            title=track.title,
            artist=track.artist,
            release_date=track.release_date,
            total_tracks=1,
            cover_url=track.cover_url,
        )
        await query.edit_message_text(f"Downloading M4A: {track.artist} - {track.title}")
        await _send_or_download_track(context, query.message.chat_id, user.id, track, cfg, db, music, sem)
        try:
            await query.delete_message()
        except TelegramError:
            pass
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=f"✅ Track Download Finished!\n{track.artist} - {track.title}",
        )
    except Exception as exc:
        logger.exception("Download callback failed for %s", track_id)
        try:
            await query.edit_message_text(f"Download မအောင်မြင်ပါ: {exc}")
        except TelegramError:
            pass