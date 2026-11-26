from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass

from ..config import Settings
from ..core import clients as clients_svc
from ..core import items as items_svc
from ..core import submissions as subs_svc
from ..core.library import ingest_file, is_nsfw_text
from ..core.queue import DownloadQueue
from ..db.models import Item, Job
from ..search.base import SearchBackend
from .telegram import (
    CallbackQuery,
    InlineKeyboard,
    Message,
    TelegramAPI,
    inline_keyboard,
)

log = logging.getLogger(__name__)

# Long-polling wait per getUpdates request (seconds).
POLL_TIMEOUT = 30
ALLOWED_UPDATES = ["message", "callback_query"]
# Retry delays after a failed getUpdates: 1 s, growing ×1.3 up to 5 s.
BACKOFF_MIN, BACKOFF_MAX, BACKOFF_FACTOR = 1.0, 5.0, 1.3


@dataclass
class BotContext:
    bot: TelegramAPI
    settings: Settings
    session_factory: object
    search: SearchBackend
    queue: DownloadQueue
    username: str = ""

HELP_TEXT = (
    "Send me:\n"
    "• an Instagram / TikTok link\n"
    "• a direct link to an image or video\n"
    "• a photo, video or GIF straight from your gallery\n\n"
    "…and I'll save it to your meme library.\n\n"
    "Write \"nsfw\" anywhere in the caption and the meme goes straight "
    "into the 🔥 spicy stash.\n\n"
    "Commands:\n"
    "/stats — library size\n"
    "/help — this message"
)

GUEST_HINT = (
    "👋 You're not on the guest list, but you can still contribute!\n"
    "Send me a meme (photo, video or GIF — as a file, links don't work "
    "for guests) and the owner will vote on it. If it gets in, you'll "
    "receive a random meme from the library as a thank-you 🐗\n\n"
    "Want full access? Send /register."
)

GUEST_REPLIES = {
    "too_many_pending": (
        "⏳ You already have a few memes waiting for a vote. "
        "Let the owner catch up first!"
    ),
    "daily_limit": "🛑 Daily submission limit reached — try again tomorrow.",
    "duplicate": "♻️ We already have that one (or it's already in the queue). Try another!",
}


def _vote_keyboard(submission_id: int) -> InlineKeyboard:
    return inline_keyboard(
        [("👍", f"sub:ok:{submission_id}"), ("👎", f"sub:no:{submission_id}")]
    )


async def send_submission_votes(
    bot: TelegramAPI, settings: Settings, session, submission, header: str
) -> None:
    """Send a quarantined submission FILE with 👍/👎 buttons to every owner.

    Used by the public "Feed the hog!" upload; the Telegram guest flow keeps
    its copy_message variant (better fidelity). Vote messages are recorded so
    the existing sub: callback can edit them after the decision."""
    from ..core import submissions as subs_svc
    from ..core.media import classify_extension

    path = settings.pending_dir / submission.filename
    keyboard = _vote_keyboard(submission.id)
    kind = classify_extension(path) or "image"
    refs: list[tuple[int, int]] = []
    for admin_id in settings.allowed_ids:
        try:
            if kind == "video":
                msg = await bot.send_video(
                    admin_id, path, caption=header, reply_markup=keyboard
                )
            elif kind == "animation":
                msg = await bot.send_animation(
                    admin_id, path, caption=header, reply_markup=keyboard
                )
            else:
                msg = await bot.send_photo(
                    admin_id, path, caption=header, reply_markup=keyboard
                )
            refs.append((admin_id, msg["message_id"]))
        except Exception as exc:  # noqa: BLE001 - admin may not have started the bot
            log.warning("Couldn't send submission %s to admin %s: %s",
                        submission.id, admin_id, exc)
    if refs:
        subs_svc.set_vote_msgs(submission, refs)
        await session.commit()


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Entity offsets/lengths count UTF-16 code units (emoji = 2)."""
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="replace")


def extract_urls(message: Message) -> list[str]:
    text = message.text or message.caption or ""
    urls: list[str] = []
    for entity in message.entities + message.caption_entities:
        if entity.get("type") == "url":
            urls.append(_utf16_slice(text, entity["offset"], entity["length"]))
        elif entity.get("type") == "text_link" and entity.get("url"):
            urls.append(entity["url"])
    return urls


def _sender(message: Message) -> str:
    user = message.from_user
    if user is None:
        return "unknown"
    return user.username or user.full_name or str(user.id)


def _media_file(message: Message) -> tuple[str, str] | None:
    """(file_id, filename) of the message's media, or None if unsupported."""
    if message.photo:
        return message.photo[-1]["file_id"], "photo.jpg"
    if message.video:
        return message.video["file_id"], message.video.get("file_name") or "video.mp4"
    if message.animation:
        return (message.animation["file_id"],
                message.animation.get("file_name") or "animation.mp4")
    doc = message.document
    if doc is not None and (doc.get("mime_type") or "").startswith(("image/", "video/")):
        return doc["file_id"], doc.get("file_name") or "file.bin"
    return None


def _has_media(message: Message) -> bool:
    return bool(message.photo or message.video or message.animation or message.document)


def _command(message: Message, bot_username: str) -> str | None:
    """"/stats@memehog_bot args" → "stats"; None when not a command for us.
    Like aiogram's Command filter: text or caption, case-sensitive, and a
    command addressed to another bot doesn't count."""
    text = message.text or message.caption
    if not text or not text.startswith("/"):
        return None
    name, _, mention = text.split(maxsplit=1)[0][1:].partition("@")
    if mention and mention.lower() != bot_username.lower():
        return None
    return name


async def handle_message(message: Message, ctx: BotContext) -> None:
    """Whitelist first (guests get the moderated path), then route."""
    user = message.from_user
    if user is None:
        return
    async with ctx.session_factory() as session:
        allowed = await clients_svc.is_allowed(session, ctx.settings, user.id)
    if not allowed:
        await _handle_guest(message, ctx)
        return

    command = _command(message, ctx.username)
    if command in ("start", "help"):
        await cmd_start(message)
    elif command == "stats":
        await cmd_stats(message, ctx)
    elif _has_media(message):
        await handle_media(message, ctx)
    elif message.text or message.caption:
        await handle_links(message, ctx)
    # anything else (stickers, locations…) from allowed users: ignored


async def handle_callback(callback: CallbackQuery, ctx: BotContext) -> None:
    data = callback.data or ""
    if data.startswith("reg:"):
        await on_register_decision(callback, ctx)
    elif data.startswith("sub:"):
        await on_submission_vote(callback, ctx)


async def _handle_guest(message: Message, ctx: BotContext) -> None:
    user = message.from_user
    assert user is not None
    text = (message.text or "").strip().lower()
    if text.startswith("/register"):
        await _handle_register(message, ctx)
        return
    # Guests can submit media files for moderation — but never links
    # (a stranger must not be able to make this box download things).
    if _has_media(message):
        await _handle_guest_media(message, ctx)
        return
    log.info("Guest message from user %s — sent the hint", user.id)
    await message.answer(GUEST_HINT)


async def _handle_register(message: Message, ctx: BotContext) -> None:
    settings = ctx.settings
    session_factory = ctx.session_factory
    bot = ctx.bot
    user = message.from_user
    assert user is not None

    async with session_factory() as session:
        client, created = await clients_svc.request_access(
            session, user.id, user.username or user.full_name
        )
    if not created:
        await message.answer("⏳ Your request is already waiting for the owner's decision.")
        return

    if not settings.allowed_ids:
        await message.answer(
            "🤷 There is no owner configured (ALLOWED_TELEGRAM_IDS is empty), "
            "so nobody can approve you."
        )
        return

    keyboard = inline_keyboard(
        [("✅ Approve", f"reg:ok:{user.id}"), ("❌ Reject", f"reg:no:{user.id}")]
    )
    who = f"@{user.username}" if user.username else user.full_name
    for admin_id in settings.allowed_ids:
        try:
            await bot.send_message(
                admin_id,
                f"🔑 Access request: {who} (id {user.id}) wants to use Memehog.",
                reply_markup=keyboard,
            )
        except Exception as exc:  # noqa: BLE001 - admin may not have started the bot
            log.warning("Couldn't notify admin %s: %s", admin_id, exc)
    await message.answer("📨 Request sent! You'll get a message when the owner decides.")


async def on_register_decision(callback: CallbackQuery, ctx: BotContext) -> None:
    settings, session_factory, bot = ctx.settings, ctx.session_factory, ctx.bot
    if callback.from_user.id not in settings.allowed_ids:
        await callback.answer("Only the owner can decide.", show_alert=True)
        return
    _, action, raw_id = (callback.data or "").split(":")
    telegram_id = int(raw_id)

    async with session_factory() as session:
        client = await clients_svc.get_client(session, telegram_id)
        who = (client.username if client else None) or str(telegram_id)
        if action == "ok":
            await clients_svc.approve_client(session, telegram_id)
            verdict = f"✅ Approved {who}."
            user_note = "🎉 You're in! Send me a meme link to get started. /help"
        else:
            await clients_svc.remove_client(session, telegram_id)
            verdict = f"❌ Rejected {who}."
            user_note = "🚫 The owner rejected your access request."

    if callback.message is not None:
        try:
            await callback.message.edit_text(f"{callback.message.text}\n\n{verdict}")
        except Exception:  # noqa: BLE001
            pass
    try:
        await bot.send_message(telegram_id, user_note)
    except Exception as exc:  # noqa: BLE001
        log.warning("Couldn't notify user %s: %s", telegram_id, exc)
    await callback.answer(verdict)


# --- guest submissions (moderated by owner votes) ----------------------------


async def _handle_guest_media(message: Message, ctx: BotContext) -> None:
    settings, session_factory, bot = ctx.settings, ctx.session_factory, ctx.bot
    user = message.from_user
    assert user is not None

    media = _media_file(message)
    if media is None:
        await message.reply("🤷 I only accept images and videos.")
        return
    file_id, name = media

    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = settings.tmp_dir / f"sub-{uuid.uuid4().hex[:8]}-{name}"
    try:
        await bot.download(file_id, destination=tmp_path)
    except Exception as exc:  # noqa: BLE001 - e.g. >20 MB bot API limit
        log.warning("Guest submission download failed: %s", exc)
        await message.reply("❌ Couldn't download the file from Telegram (20 MB max).")
        return

    async with session_factory() as session:
        submission, reason = await subs_svc.create_submission(
            session, settings, tmp_path,
            submitter_id=user.id,
            submitter_name=user.username or user.full_name,
            caption=message.caption,
        )
    if submission is None:
        await message.reply(GUEST_REPLIES[reason])
        return

    if not settings.allowed_ids:
        await message.reply(
            "🤷 There is no owner configured (ALLOWED_TELEGRAM_IDS is empty), "
            "so nobody can vote on your meme."
        )
        return

    keyboard = _vote_keyboard(submission.id)
    who = f"@{user.username}" if user.username else user.full_name
    header = f"🗳 Meme submission #{submission.id} from {who}"
    if message.caption:
        header += f":\n{message.caption}"
    refs: list[tuple[int, int]] = []
    for admin_id in settings.allowed_ids:
        try:
            copied = await bot.copy_message(
                chat_id=admin_id,
                from_chat_id=message.chat_id,
                message_id=message.message_id,
                caption=header,
                reply_markup=keyboard,
            )
            refs.append((admin_id, copied["message_id"]))
        except Exception as exc:  # noqa: BLE001 - admin may not have started the bot
            log.warning("Couldn't send submission %s to admin %s: %s",
                        submission.id, admin_id, exc)
    if refs:
        async with session_factory() as session:
            sub = await subs_svc.get_submission(session, submission.id)
            if sub is not None:
                subs_svc.set_vote_msgs(sub, refs)
                await session.commit()
    await message.reply(
        "📨 Thanks! Your meme is waiting for the owner's vote — "
        "if it gets in, you'll receive a random meme back 🐗"
    )


async def _send_item(
    bot: TelegramAPI, chat_id: int, settings: Settings, item: Item, caption: str
) -> None:
    file = settings.library_dir / item.filename
    if item.media_type == "video":
        await bot.send_video(chat_id, file, caption=caption)
    elif item.media_type == "animation":
        await bot.send_animation(chat_id, file, caption=caption)
    else:
        await bot.send_photo(chat_id, file, caption=caption)


async def on_submission_vote(callback: CallbackQuery, ctx: BotContext) -> None:
    settings, session_factory, bot = ctx.settings, ctx.session_factory, ctx.bot
    search = ctx.search
    if callback.from_user.id not in settings.allowed_ids:
        await callback.answer("Only the owner can vote.", show_alert=True)
        return
    _, action, raw_id = (callback.data or "").split(":")

    async with session_factory() as session:
        submission = await subs_svc.get_submission(session, int(raw_id))
        if submission is None or submission.status != "pending":
            await callback.answer("Already decided.")
            return
        who = submission.submitter_name or str(submission.submitter_id)
        reward = None
        if action == "ok":
            item = await subs_svc.approve_submission(session, settings, search, submission)
            verdict = f"👍 Accepted submission #{submission.id} from {who}."
            # Random thank-you meme — never spicy, never the one they just sent.
            reward = await items_svc.random_item(
                session, spicy=False, exclude_id=item.id if item else None
            )
        else:
            await subs_svc.reject_submission(session, settings, submission)
            verdict = f"👎 Rejected submission #{submission.id} from {who}."
        refs = subs_svc.get_vote_msgs(submission)
        submitter_id = submission.submitter_id

    for chat_id, msg_id in refs:
        try:
            await bot.edit_message_caption(chat_id, msg_id, verdict)
        except Exception:  # noqa: BLE001 - message may have been deleted
            try:
                await bot.edit_message_reply_markup(chat_id, msg_id)
            except Exception:  # noqa: BLE001
                pass

    try:
        if action == "ok":
            await bot.send_message(
                submitter_id, "🎉 Your meme made it into the library! Here's one for you:"
            )
            if reward is not None:
                await _send_item(
                    bot, submitter_id, settings, reward, "Random pick from the stash 🐗"
                )
        else:
            await bot.send_message(
                submitter_id,
                "🚫 The owner passed on your meme this time. Feel free to try another!",
            )
    except Exception as exc:  # noqa: BLE001 - user may have blocked the bot
        log.warning("Couldn't notify submitter %s: %s", submitter_id, exc)
    await callback.answer(verdict)


async def cmd_start(message: Message) -> None:
    await message.answer("🐗 *Memehog* at your service!\n\n" + HELP_TEXT, parse_mode="Markdown")


async def cmd_stats(message: Message, ctx: BotContext) -> None:
    async with ctx.session_factory() as session:
        count = await items_svc.count_items(session)
    await message.answer(f"📚 Library contains {count} item(s).")


async def handle_media(message: Message, ctx: BotContext) -> None:
    settings, session_factory, bot = ctx.settings, ctx.session_factory, ctx.bot
    search = ctx.search
    media = _media_file(message)
    if media is None:
        await message.reply("🤷 I only accept images and videos.")
        return
    file_id, name = media

    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = settings.tmp_dir / f"tg-{uuid.uuid4().hex[:8]}-{name}"
    try:
        await bot.download(file_id, destination=tmp_path)
    except Exception as exc:  # noqa: BLE001 - e.g. >20 MB bot API limit
        log.warning("Telegram download failed: %s", exc)
        await message.reply(f"❌ Couldn't download the file from Telegram: {exc}")
        return

    spicy = is_nsfw_text(message.caption)
    async with session_factory() as session:
        item, created = await ingest_file(
            session,
            settings,
            search,
            tmp_path,
            origin="telegram",
            caption=message.caption,
            uploader=_sender(message),
            spicy=spicy,
        )
    fire = " 🔥" if spicy else ""
    if created:
        await message.reply(f"✅ Saved to the library (#{item.id}).{fire}")
    else:
        await message.reply(f"♻️ Already in the library (#{item.id}).{fire}")


async def handle_links(message: Message, ctx: BotContext) -> None:
    queue = ctx.queue
    urls = extract_urls(message)
    if not urls:
        await message.reply("🤔 Send me a link or a media file. /help for details.")
        return

    spicy = is_nsfw_text(message.text or message.caption)
    for url in urls:
        status = await message.reply(
            f"⏳ Downloading{' into 🔥' if spicy else ''}…\n{url}"
        )

        async def on_done(job: Job, saved: list[Item], _status: Message = status) -> None:
            if job.status == "done":
                text = f"✅ Saved {len(saved)} file(s) to the library."
            elif job.status == "duplicate":
                text = "♻️ Already in the library."
            else:
                text = f"❌ Download failed:\n{(job.error or 'unknown error')[:300]}"
            try:
                await _status.edit_text(text)
            except Exception:  # noqa: BLE001 - message may have been deleted
                log.debug("Could not edit status message for job %s", job.id)

        await queue.submit(
            url, origin="telegram", requested_by=_sender(message),
            spicy=spicy, callback=on_done,
        )


async def _process_update(update: dict, ctx: BotContext) -> None:
    try:
        if "message" in update:
            await handle_message(Message(ctx.bot, update["message"]), ctx)
        elif "callback_query" in update:
            await handle_callback(CallbackQuery(ctx.bot, update["callback_query"]), ctx)
    except Exception:  # noqa: BLE001 - one bad update must not stop the bot
        log.exception("Error while handling update %s", update.get("update_id"))


async def _with_backoff(what: str, attempt):
    """Retry `attempt()` until it succeeds, sleeping 1 s → 5 s between tries."""
    delay = BACKOFF_MIN
    while True:
        try:
            return await attempt()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - network blips, 5xx, 409…
            log.error("%s failed - %s; retrying in %.1f s", what, exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * BACKOFF_FACTOR, BACKOFF_MAX)


async def run_bot(
    bot: TelegramAPI,
    settings: Settings,
    session_factory,
    search: SearchBackend,
    queue: DownloadQueue,
) -> None:
    """Long polling; each update is handled in its own task so a slow
    download doesn't hold up everyone else."""
    ctx = BotContext(bot, settings, session_factory, search, queue)
    tasks: set[asyncio.Task] = set()
    log.info("Starting Telegram bot (long polling)")
    try:
        me = await _with_backoff("getMe", bot.get_me)
        ctx.username = me.get("username") or ""
        log.info("Run polling for bot @%s id=%s", ctx.username, me.get("id"))
        offset: int | None = None
        while True:
            updates = await _with_backoff(
                "Fetching updates",
                lambda: bot.get_updates(offset, POLL_TIMEOUT, ALLOWED_UPDATES),
            )
            for update in updates or []:
                offset = update["update_id"] + 1
                task = asyncio.create_task(_process_update(update, ctx))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.close()
