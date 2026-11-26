"""Telegram bot behaviour, end to end over HTTP against a fake Bot API.

Real database, real ingest, real DownloadQueue (its worker isn't started —
tests fire the job callbacks themselves). Assertions are on what reaches
Telegram, so they hold regardless of the client library underneath.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from memehog.config import Settings
from memehog.core import clients as clients_svc
from memehog.core import submissions as subs_svc
from memehog.core.library import ingest_file
from memehog.core.queue import DownloadQueue
from memehog.db import create_engine, init_db
from memehog.db.models import Item, Job, Submission
from memehog.search import FtsSearch

import fake_telegram as tg
from conftest import make_png, write_png

OWNER = tg.user(111, "owner", "Ola")
OWNER2 = tg.user(222, None, "Second", "Owner")
GUEST = tg.user(999, "guest", "Gość")
NAMELESS_GUEST = tg.user(998, None, "Anna", "Nowak")


def make_bot(base_url: str):
    from memehog.bot.telegram import TelegramAPI

    return TelegramAPI(tg.BOT_TOKEN, base_url=base_url)


class Env:
    def __init__(self, server, settings, session_factory, search, queue, bot):
        self.tg = server
        self.settings = settings
        self.session_factory = session_factory
        self.search = search
        self.queue = queue
        self.bot = bot

    def replies_to(self, chat_id: int) -> list[str]:
        return [
            p.get("text") for p in self.tg.of("sendMessage")
            if p["chat_id"] == chat_id
        ]

    async def items(self) -> list[Item]:
        async with self.session_factory() as session:
            return list((await session.scalars(select(Item).order_by(Item.id))).all())

    async def seed_item(self, color: str = "purple") -> Item:
        src = write_png(self.settings.tmp_dir / f"seed-{color}.png", color)
        async with self.session_factory() as session:
            item, _ = await ingest_file(
                session, self.settings, self.search, src, origin="web"
            )
        return item


@pytest.fixture
async def server():
    fake = tg.FakeTelegram()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def start_bot(tmp_path, server):
    """start_bot(allowed="111,222") → Env with the bot polling the fake API."""
    started: list[tuple[asyncio.Task, object]] = []
    engines = []

    async def _start(allowed: str = "111,222", run: bool = True) -> Env:
        from memehog.bot import run_bot

        settings = Settings(
            api_token="t", data_dir=tmp_path / "data",
            allowed_telegram_ids=allowed, _env_file=None,
        )
        settings.ensure_dirs()
        engine = create_engine(settings.db_path)
        engines.append(engine)
        factory = await init_db(engine)
        search = FtsSearch()
        queue = DownloadQueue(factory, settings, search)
        bot = make_bot(server.base_url)
        env = Env(server, settings, factory, search, queue, bot)
        if run:
            task = asyncio.create_task(run_bot(bot, settings, factory, search, queue))
            started.append((task, bot))
            await server.wait_for("getUpdates")
        return env

    yield _start
    for task, _ in started:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    for engine in engines:
        await engine.dispose()


def reply_target(params: dict) -> int | None:
    """Message id a call replies to (Bot API 7+ reply_parameters, same chat)."""
    assert "reply_to_message_id" not in params
    reply = params.get("reply_parameters")
    if reply is None:
        return None
    assert reply["chat_id"] == params["chat_id"]
    return reply["message_id"]


def buttons(params: dict) -> list[tuple[str, str]]:
    markup = params["reply_markup"]
    return [(b["text"], b["callback_data"]) for row in markup["inline_keyboard"] for b in row]


# --- commands ------------------------------------------------------------------


@pytest.mark.parametrize("command", ["/start", "/help", "/start@memehog_test_bot",
                                     "/start some-deeplink"])
async def test_start_and_help(start_bot, command):
    env = await start_bot()
    env.tg.push(tg.text(OWNER, command))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["chat_id"] == 111
    assert sent["text"].startswith("🐗 *Memehog* at your service!\n\nSend me:")
    assert "/stats — library size" in sent["text"]
    assert sent["parse_mode"] == "Markdown"
    assert reply_target(sent) is None  # answer, not reply


async def test_stats_counts_items(start_bot):
    env = await start_bot()
    await env.seed_item("red")
    await env.seed_item("blue")
    env.tg.push(tg.text(OWNER, "/stats"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "📚 Library contains 2 item(s)."
    assert "parse_mode" not in sent


async def test_command_addressed_to_another_bot_is_plain_text(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(OWNER, "/stats@some_other_bot"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "🤔 Send me a link or a media file. /help for details."


async def test_unknown_command_gets_hint(start_bot):
    env = await start_bot()
    msg = tg.text(OWNER, "/frobnicate")
    env.tg.push(msg)
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "🤔 Send me a link or a media file. /help for details."
    assert reply_target(sent) == msg["message"]["message_id"]


async def test_command_in_caption_of_media_counts_as_command(start_bot):
    """aiogram's Command filter reads text *or* caption — keep that."""
    env = await start_bot()
    env.tg.push(tg.message(OWNER, sticker=tg.STICKER, caption="/stats"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "📚 Library contains 0 item(s)."


# --- whitelist / guests --------------------------------------------------------


async def test_guest_text_gets_hint_only(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(GUEST, "hej"))
    (sent,) = await env.tg.wait_for("sendMessage")
    await env.tg.settle()
    assert sent["chat_id"] == 999
    assert sent["text"].startswith("👋 You're not on the guest list")
    assert reply_target(sent) is None
    assert [c.method for c in env.tg.bot_calls()] == ["sendMessage"]


async def test_guest_link_is_never_downloaded(start_bot):
    env = await start_bot()
    body = "https://instagram.com/p/abc"
    env.tg.push(tg.text(GUEST, body, [tg.url_entity(body, body)]))
    (sent,) = await env.tg.wait_for("sendMessage")
    await env.tg.settle()
    assert sent["text"].startswith("👋 You're not on the guest list")
    async with env.session_factory() as session:
        assert (await session.scalars(select(Job))).all() == []


async def test_guest_commands_other_than_register_get_hint(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(GUEST, "/stats"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"].startswith("👋")


async def test_guest_non_media_message_gets_hint(start_bot):
    env = await start_bot()
    env.tg.push(tg.message(GUEST, sticker=tg.STICKER))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"].startswith("👋")


async def test_allowed_user_sticker_is_ignored(start_bot):
    env = await start_bot()
    env.tg.push(tg.message(OWNER, sticker=tg.STICKER))
    env.tg.push(tg.text(OWNER, "/stats"))
    await env.tg.wait_for("sendMessage")
    await env.tg.settle()
    assert env.replies_to(111) == ["📚 Library contains 0 item(s)."]


async def test_update_without_sender_is_ignored(start_bot):
    env = await start_bot()
    env.tg.push({"message": {"message_id": 1, "date": 0,
                             "chat": {"id": -100, "type": "channel"},
                             "text": "hi"}})
    env.tg.push(tg.text(OWNER, "/stats"))
    await env.tg.wait_for("sendMessage")
    await env.tg.settle()
    assert [p["chat_id"] for p in env.tg.of("sendMessage")] == [111]


async def test_approved_client_can_use_bot_but_is_not_admin(start_bot):
    env = await start_bot()
    async with env.session_factory() as session:
        await clients_svc.add_client(session, 999, username="guest")
    env.tg.push(tg.text(GUEST, "/stats"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "📚 Library contains 0 item(s)."

    env.tg.push(tg.callback(GUEST, "reg:ok:5"))
    env.tg.push(tg.callback(GUEST, "sub:ok:5"))
    answers = await env.tg.wait_for("answerCallbackQuery", 2)
    assert sorted(a["text"] for a in answers) == [
        "Only the owner can decide.", "Only the owner can vote."]
    assert all(a["show_alert"] is True for a in answers)


# --- registration --------------------------------------------------------------


async def test_register_request_notifies_all_owners(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(GUEST, "/register"))
    await env.tg.wait_for("sendMessage", 3)
    sent = env.tg.of("sendMessage")
    to_owners = [p for p in sent if p["chat_id"] in (111, 222)]
    assert len(to_owners) == 2
    for p in to_owners:
        assert p["text"] == "🔑 Access request: @guest (id 999) wants to use Memehog."
        assert buttons(p) == [("✅ Approve", "reg:ok:999"), ("❌ Reject", "reg:no:999")]
    assert env.replies_to(999) == [
        "📨 Request sent! You'll get a message when the owner decides."]

    async with env.session_factory() as session:
        client = await clients_svc.get_client(session, 999)
        assert client.status == "pending" and client.username == "guest"

    env.tg.push(tg.text(GUEST, "/REGISTER please"))
    await env.tg.wait_for("sendMessage", 4)
    assert env.replies_to(999)[-1] == (
        "⏳ Your request is already waiting for the owner's decision.")


async def test_register_uses_full_name_without_username(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(NAMELESS_GUEST, "/register"))
    await env.tg.wait_for("sendMessage", 3)
    to_owner = [p for p in env.tg.of("sendMessage") if p["chat_id"] == 111][0]
    assert to_owner["text"] == (
        "🔑 Access request: Anna Nowak (id 998) wants to use Memehog.")


async def test_register_one_owner_unreachable_still_confirms(start_bot):
    env = await start_bot()
    env.tg.failures["sendMessage"] = (
        lambda p: (403, "Forbidden: bot was blocked by the user")
        if p["chat_id"] == 111 else None)
    env.tg.push(tg.text(GUEST, "/register"))
    await env.tg.wait_for("sendMessage", 3)
    assert env.replies_to(999) == [
        "📨 Request sent! You'll get a message when the owner decides."]


async def test_register_without_owner_configured(start_bot):
    env = await start_bot(allowed="")
    env.tg.push(tg.text(GUEST, "/register"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"].startswith("🤷 There is no owner configured")


@pytest.mark.parametrize("action, verdict, note, status", [
    ("ok", "✅ Approved guest.", "🎉 You're in! Send me a meme link to get started. /help",
     "approved"),
    ("no", "❌ Rejected guest.", "🚫 The owner rejected your access request.", None),
])
async def test_register_decision(start_bot, action, verdict, note, status):
    env = await start_bot()
    async with env.session_factory() as session:
        await clients_svc.request_access(session, 999, "guest")
    cb = tg.callback(OWNER, f"reg:{action}:999",
                     msg_text="🔑 Access request: @guest", message_id=4242)
    env.tg.push(cb)
    (answer,) = await env.tg.wait_for("answerCallbackQuery")
    assert answer["callback_query_id"] == cb["callback_query"]["id"]
    assert answer["text"] == verdict
    assert answer.get("show_alert") in (None, False)

    (edit,) = env.tg.of("editMessageText")
    assert edit["chat_id"] == 111 and edit["message_id"] == 4242
    assert edit["text"] == f"🔑 Access request: @guest\n\n{verdict}"
    assert env.replies_to(999) == [note]

    async with env.session_factory() as session:
        client = await clients_svc.get_client(session, 999)
        assert (client.status if client else None) == status


async def test_register_decision_survives_failed_edit_and_blocked_user(start_bot):
    env = await start_bot()
    env.tg.failures["editMessageText"] = lambda p: (400, "Bad Request: message is not modified")
    env.tg.failures["sendMessage"] = lambda p: (403, "Forbidden: bot was blocked by the user")
    env.tg.push(tg.callback(OWNER, "reg:ok:999"))
    (answer,) = await env.tg.wait_for("answerCallbackQuery")
    assert answer["text"] == "✅ Approved 999."


async def test_approved_guest_gets_full_access(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(GUEST, "/register"))
    await env.tg.wait_for("sendMessage", 3)
    env.tg.push(tg.callback(OWNER, "reg:ok:999"))
    await env.tg.wait_for("answerCallbackQuery")
    env.tg.push(tg.text(GUEST, "/stats"))
    await env.tg.wait_for("sendMessage", where=lambda p: p["text"].startswith("📚"))


# --- owner media -------------------------------------------------------------


async def test_owner_photo_is_saved_with_caption_and_uploader(start_bot):
    env = await start_bot()
    env.tg.files["big"] = make_png("green", (300, 200))
    msg = tg.photo(OWNER, "big", caption="kot w kapeluszu")
    env.tg.push(msg)
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "✅ Saved to the library (#1)."
    assert reply_target(sent) == msg["message"]["message_id"]
    assert env.tg.of("getFile") == [{"file_id": "big"}]  # largest size, not the thumb

    (item,) = await env.items()
    assert item.origin == "telegram"
    assert item.caption == "kot w kapeluszu"
    assert item.uploader == "owner"
    assert item.width == 300 and item.height == 200
    assert not item.filename.startswith("spicy/")
    assert (env.settings.library_dir / item.filename).read_bytes() == env.tg.files["big"]
    assert list(env.settings.tmp_dir.iterdir()) == []

    env.tg.push(tg.photo(OWNER, "big"))
    await env.tg.wait_for("sendMessage", 2)
    assert env.replies_to(111)[-1] == "♻️ Already in the library (#1)."


async def test_owner_nsfw_caption_goes_spicy(start_bot):
    env = await start_bot()
    env.tg.files["x"] = make_png("orange")
    env.tg.push(tg.photo(OWNER, "x", caption="NSFW lol"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "✅ Saved to the library (#1). 🔥"
    (item,) = await env.items()
    assert item.filename.startswith("spicy/")


async def test_uploader_falls_back_to_full_name(start_bot):
    env = await start_bot()
    env.tg.files["x"] = make_png("teal")
    env.tg.push(tg.photo(OWNER2, "x"))
    await env.tg.wait_for("sendMessage")
    (item,) = await env.items()
    assert item.uploader == "Second Owner"


async def test_owner_image_document_keeps_its_name(start_bot):
    env = await start_bot()
    env.tg.files["doc"] = make_png("navy")
    env.tg.push(tg.document(OWNER, "doc", "image/png", name="moj_mem.png"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "✅ Saved to the library (#1)."
    (item,) = await env.items()
    assert item.media_type == "image"


async def test_owner_non_media_document_is_refused(start_bot):
    env = await start_bot()
    msg = tg.document(OWNER, "pdf", "application/pdf", name="a.pdf")
    env.tg.push(msg)
    (sent,) = await env.tg.wait_for("sendMessage")
    await env.tg.settle()
    assert sent["text"] == "🤷 I only accept images and videos."
    assert reply_target(sent) == msg["message"]["message_id"]
    assert env.tg.of("getFile") == []


async def test_owner_download_failure_is_reported(start_bot):
    env = await start_bot()
    env.tg.failures["getFile"] = lambda p: (400, "Bad Request: file is too big")
    env.tg.push(tg.photo(OWNER, "huge"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"].startswith("❌ Couldn't download the file from Telegram: ")
    assert "file is too big" in sent["text"]
    assert await env.items() == []


async def test_slow_download_does_not_block_other_updates(start_bot):
    env = await start_bot()
    env.tg.files["slow"] = make_png("maroon")
    env.tg.file_delay["slow"] = 1.0
    env.tg.push(tg.photo(OWNER, "slow"))
    await env.tg.wait_for("getFile")
    env.tg.push(tg.text(OWNER2, "/stats"))
    await env.tg.wait_for("sendMessage", 2, timeout=8)
    assert [p["chat_id"] for p in env.tg.of("sendMessage")] == [222, 111]


# --- links ---------------------------------------------------------------------


async def test_links_are_queued_and_status_updated(start_bot):
    env = await start_bot()
    a, b = "https://www.instagram.com/p/abc/", "https://vm.tiktok.com/ZM1/"
    body = f"zobacz {a} i {b}"
    msg = tg.text(OWNER, body, [tg.url_entity(body, a), tg.url_entity(body, b)])
    env.tg.push(msg)
    statuses = await env.tg.wait_for("sendMessage", 2)
    assert [s["text"] for s in statuses] == [f"⏳ Downloading…\n{a}", f"⏳ Downloading…\n{b}"]
    assert all(reply_target(s) == msg["message"]["message_id"] for s in statuses)

    async with env.session_factory() as session:
        jobs = list((await session.scalars(select(Job).order_by(Job.id))).all())
    assert [(j.url, j.origin, j.requested_by, j.spicy) for j in jobs] == [
        (a, "telegram", "owner", False), (b, "telegram", "owner", False)]

    # The queue worker would call these when the jobs finish.
    first, second = jobs
    first.status = "done"
    await env.queue._callbacks[first.id](first, [object(), object()])
    second.status = "error"
    second.error = "x" * 500
    await env.queue._callbacks[second.id](second, [])
    edits = await env.tg.wait_for("editMessageText", 2)
    status_ids = [m["message_id"] for m in env.tg.results("sendMessage")]
    assert edits[0]["text"] == "✅ Saved 2 file(s) to the library."
    assert edits[1]["text"] == "❌ Download failed:\n" + "x" * 300
    assert [(e["chat_id"], e["message_id"]) for e in edits] == [
        (111, status_ids[0]), (111, status_ids[1])]


async def test_link_status_edit_targets_the_status_message(start_bot):
    env = await start_bot()
    url = "https://example.com/meme"
    env.tg.push(tg.text(OWNER, url, [tg.url_entity(url, url)]))
    await env.tg.wait_for("sendMessage")
    (status,) = env.tg.results("sendMessage")
    async with env.session_factory() as session:
        (job,) = (await session.scalars(select(Job))).all()
    job.status = "duplicate"
    await env.queue._callbacks[job.id](job, [])
    (edit,) = await env.tg.wait_for("editMessageText")
    assert edit["text"] == "♻️ Already in the library."
    assert (edit["chat_id"], edit["message_id"]) == (111, status["message_id"])


async def test_failed_status_edit_is_swallowed(start_bot):
    env = await start_bot()
    url = "https://example.com/meme"
    env.tg.push(tg.text(OWNER, url, [tg.url_entity(url, url)]))
    await env.tg.wait_for("sendMessage")
    env.tg.failures["editMessageText"] = lambda p: (400, "Bad Request: message to edit not found")
    async with env.session_factory() as session:
        (job,) = (await session.scalars(select(Job))).all()
    job.status = "done"
    await env.queue._callbacks[job.id](job, [])  # must not raise


async def test_nsfw_link_goes_spicy(start_bot):
    env = await start_bot()
    url = "https://example.com/meme"
    body = f"nsfw {url}"
    env.tg.push(tg.text(OWNER, body, [tg.url_entity(body, url)]))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == f"⏳ Downloading into 🔥…\n{url}"
    async with env.session_factory() as session:
        (job,) = (await session.scalars(select(Job))).all()
    assert job.spicy is True


async def test_url_offsets_are_utf16(start_bot):
    """Telegram entity offsets count UTF-16 code units; emoji are 2 units."""
    env = await start_bot()
    url = "https://example.com/żółw?x=1"
    body = f"😀🐗 patrz: {url} 👍"
    env.tg.push(tg.text(OWNER, body, [tg.url_entity(body, url)]))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == f"⏳ Downloading…\n{url}"


async def test_text_link_entity_uses_hidden_url(start_bot):
    env = await start_bot()
    body = "kliknij tutaj"
    env.tg.push(tg.text(OWNER, body, [{"type": "text_link", "offset": 8, "length": 5,
                                       "url": "https://example.com/hidden"}]))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "⏳ Downloading…\nhttps://example.com/hidden"


async def test_text_without_links_gets_hint(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(OWNER, "example.com bez encji", entities=[]))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "🤔 Send me a link or a media file. /help for details."


# --- guest submissions -----------------------------------------------------------


async def test_guest_submission_full_accept_flow(start_bot):
    env = await start_bot()
    reward = await env.seed_item("purple")
    env.tg.files["gp"] = make_png("yellow")
    msg = tg.photo(GUEST, "gp", caption="lol")
    env.tg.push(msg)

    copies = await env.tg.wait_for("copyMessage", 2)
    (thanks,) = await env.tg.wait_for("sendMessage")
    assert thanks["chat_id"] == 999
    assert thanks["text"].startswith("📨 Thanks! Your meme is waiting")
    assert reply_target(thanks) == msg["message"]["message_id"]
    assert sorted(c["chat_id"] for c in copies) == [111, 222]
    for c in copies:
        assert c["from_chat_id"] == 999
        assert c["message_id"] == msg["message"]["message_id"]
        assert c["caption"] == "🗳 Meme submission #1 from @guest:\nlol"
        assert buttons(c) == [("👍", "sub:ok:1"), ("👎", "sub:no:1")]

    async with env.session_factory() as session:
        sub = await subs_svc.get_submission(session, 1)
        assert sub.status == "pending"
        assert sub.caption == "lol" and sub.submitter_name == "guest"
        refs = subs_svc.get_vote_msgs(sub)
    assert len(refs) == 2 and {r[0] for r in refs} == {111, 222}
    assert list(env.settings.tmp_dir.iterdir()) == []

    cb = tg.callback(OWNER, "sub:ok:1")
    env.tg.push(cb)
    (answer,) = await env.tg.wait_for("answerCallbackQuery")
    assert answer["text"] == "👍 Accepted submission #1 from guest."
    edits = env.tg.of("editMessageCaption")
    assert sorted((e["chat_id"], e["message_id"]) for e in edits) == sorted(refs)
    assert all(e["caption"] == answer["text"] for e in edits)
    assert all("reply_markup" not in e for e in edits)

    await env.tg.wait_for("sendPhoto")
    to_guest = env.replies_to(999)
    assert to_guest[-1] == "🎉 Your meme made it into the library! Here's one for you:"
    (gift,) = env.tg.of("sendPhoto")
    assert gift["chat_id"] == 999
    assert gift["caption"] == "Random pick from the stash 🐗"
    assert gift["photo"].content == (env.settings.library_dir / reward.filename).read_bytes()

    items = await env.items()
    assert len(items) == 2

    env.tg.push(tg.callback(OWNER2, "sub:no:1"))
    await env.tg.wait_for("answerCallbackQuery", 2)
    assert env.tg.of("answerCallbackQuery")[-1]["text"] == "Already decided."


async def test_guest_submission_reject_flow(start_bot):
    env = await start_bot()
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("copyMessage", 2)
    copies = env.tg.of("copyMessage")
    assert copies[0]["caption"] == "🗳 Meme submission #1 from @guest"
    await env.tg.wait_for("sendMessage")

    env.tg.push(tg.callback(OWNER, "sub:no:1"))
    (answer,) = await env.tg.wait_for("answerCallbackQuery")
    assert answer["text"] == "👎 Rejected submission #1 from guest."
    await env.tg.wait_for("sendMessage", 2)
    assert env.replies_to(999)[-1] == (
        "🚫 The owner passed on your meme this time. Feel free to try another!")
    assert env.tg.of("sendPhoto") == []
    async with env.session_factory() as session:
        sub = await subs_svc.get_submission(session, 1)
        assert sub.status == "rejected"
    assert await env.items() == []


async def test_accept_without_other_memes_sends_no_reward(start_bot):
    env = await start_bot()
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("copyMessage", 2)
    env.tg.push(tg.callback(OWNER, "sub:ok:1"))
    await env.tg.wait_for("answerCallbackQuery")
    await env.tg.settle()
    assert env.tg.of("sendPhoto") == env.tg.of("sendVideo") == env.tg.of("sendAnimation") == []


async def test_vote_caption_edit_falls_back_to_markup_edit(start_bot):
    env = await start_bot()
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("copyMessage", 2)
    env.tg.failures["editMessageCaption"] = lambda p: (400, "Bad Request: message can't be edited")
    env.tg.push(tg.callback(OWNER, "sub:no:1"))
    await env.tg.wait_for("answerCallbackQuery")
    marks = env.tg.of("editMessageReplyMarkup")
    assert len(marks) == 2
    assert all("reply_markup" not in m for m in marks)


async def test_guest_duplicate_submission(start_bot):
    env = await start_bot()
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("copyMessage", 2)
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("sendMessage", 2)
    assert env.replies_to(999)[-1] == (
        "♻️ We already have that one (or it's already in the queue). Try another!")


async def test_guest_non_media_document_refused(start_bot):
    env = await start_bot()
    env.tg.push(tg.document(GUEST, "z", "application/zip"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "🤷 I only accept images and videos."


async def test_guest_download_failure(start_bot):
    env = await start_bot()
    env.tg.failures["getFile"] = lambda p: (400, "Bad Request: file is too big")
    env.tg.push(tg.photo(GUEST, "big"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"] == "❌ Couldn't download the file from Telegram (20 MB max)."


async def test_guest_submission_without_owner(start_bot):
    env = await start_bot(allowed="")
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    (sent,) = await env.tg.wait_for("sendMessage")
    assert sent["text"].startswith("🤷 There is no owner configured")
    assert env.tg.of("copyMessage") == []


async def test_guest_submission_one_owner_unreachable(start_bot):
    env = await start_bot()
    env.tg.failures["copyMessage"] = (
        lambda p: (403, "Forbidden: bot can't initiate conversation with a user")
        if p["chat_id"] == 222 else None)
    env.tg.files["gp"] = make_png("yellow")
    env.tg.push(tg.photo(GUEST, "gp"))
    await env.tg.wait_for("sendMessage")
    async with env.session_factory() as session:
        sub = await subs_svc.get_submission(session, 1)
        assert [r[0] for r in subs_svc.get_vote_msgs(sub)] == [111]


# --- send_submission_votes (public web feed) ---------------------------------------


@pytest.mark.parametrize("filename, method, field", [
    ("a.png", "sendPhoto", "photo"),
    ("a.mp4", "sendVideo", "video"),
    ("a.gif", "sendAnimation", "animation"),
])
async def test_send_submission_votes_uploads_file(start_bot, filename, method, field):
    from memehog.bot import send_submission_votes

    env = await start_bot(run=False)
    content = b"fake-media-" + filename.encode()
    (env.settings.pending_dir / filename).write_bytes(content)
    async with env.session_factory() as session:
        sub = Submission(sha256="s" * 64, filename=filename, submitter_id=-5,
                         submitter_name="web:abcd")
        session.add(sub)
        await session.commit()
        await send_submission_votes(env.bot, env.settings, session, sub, header="🗳 hdr")

    calls = env.tg.of(method)
    assert sorted(c["chat_id"] for c in calls) == [111, 222]
    for c in calls:
        assert c[field].filename == filename
        assert c[field].content == content
        assert c["caption"] == "🗳 hdr"
        assert buttons(c) == [("👍", f"sub:ok:{sub.id}"), ("👎", f"sub:no:{sub.id}")]
    async with env.session_factory() as session:
        fresh = await subs_svc.get_submission(session, sub.id)
        assert sorted(r[0] for r in subs_svc.get_vote_msgs(fresh)) == [111, 222]


async def test_send_submission_votes_skips_unreachable_owner(start_bot):
    from memehog.bot import send_submission_votes

    env = await start_bot(run=False)
    env.tg.failures["sendPhoto"] = (
        lambda p: (403, "Forbidden") if p["chat_id"] == 111 else None)
    (env.settings.pending_dir / "b.jpg").write_bytes(b"jpg")
    async with env.session_factory() as session:
        sub = Submission(sha256="t" * 64, filename="b.jpg", submitter_id=-5)
        session.add(sub)
        await session.commit()
        await send_submission_votes(env.bot, env.settings, session, sub, header="h")
    async with env.session_factory() as session:
        fresh = await subs_svc.get_submission(session, sub.id)
        assert [r[0] for r in subs_svc.get_vote_msgs(fresh)] == [222]


# --- polling robustness -------------------------------------------------------------


async def test_polling_asks_only_for_used_update_types(start_bot):
    env = await start_bot()
    polls = env.tg.of("getUpdates")
    allowed = polls[0].get("allowed_updates")
    assert allowed is not None and set(allowed) == {"message", "callback_query"}


async def test_each_update_is_handled_once(start_bot):
    env = await start_bot()
    env.tg.push(tg.text(OWNER, "/stats"))
    await env.tg.wait_for("sendMessage")
    # Let several more polls go by; the update must not be redelivered.
    n = len(env.tg.of("getUpdates"))
    await env.tg.wait_for("getUpdates", n + 2)
    await env.tg.settle()
    assert len(env.tg.of("sendMessage")) == 1
    last_offset = env.tg.of("getUpdates")[-1]["offset"]
    assert last_offset == env.tg.updates[-1]["update_id"] + 1


async def test_polling_survives_api_errors(start_bot):
    env = await start_bot()
    failing = {"left": 2}

    def flaky(_params):
        if failing["left"] > 0:
            failing["left"] -= 1
            return (502, "Bad Gateway")
        return None

    env.tg.failures["getUpdates"] = flaky
    env.tg.push(tg.text(OWNER, "/stats"))
    await env.tg.wait_for("sendMessage", timeout=15)


async def test_handler_error_does_not_stop_polling(start_bot):
    env = await start_bot()
    env.tg.failures["sendMessage"] = (
        lambda p: (400, "Bad Request: chat not found") if p["chat_id"] == 999 else None)
    env.tg.push(tg.text(GUEST, "hej"))
    await env.tg.wait_for("sendMessage")
    env.tg.push(tg.text(OWNER, "/stats"))
    await env.tg.wait_for("sendMessage", 2)
    assert env.tg.of("sendMessage")[-1]["chat_id"] == 111


# --- the client itself ---------------------------------------------------------------


async def test_client_error_carries_description(server):
    from memehog.bot.telegram import TelegramError

    bot = make_bot(server.base_url)
    server.failures["sendMessage"] = lambda p: (400, "Bad Request: chat not found")
    with pytest.raises(TelegramError) as exc:
        await bot.send_message(1, "x")
    assert exc.value.code == 400
    assert str(exc.value) == "Telegram server says - Bad Request: chat not found"
    await bot.close()


async def test_client_wrong_token_is_an_error(server):
    from memehog.bot.telegram import TelegramAPI, TelegramError

    bot = TelegramAPI("1:wrong", base_url=server.base_url)
    with pytest.raises(TelegramError, match="Unauthorized"):
        await bot.get_me()
    await bot.close()


async def test_client_network_error(server):
    from memehog.bot.telegram import TelegramAPI, TelegramNetworkError

    bot = TelegramAPI(tg.BOT_TOKEN, base_url="http://127.0.0.1:9")  # discard port
    with pytest.raises(TelegramNetworkError, match="HTTP Client says"):
        await bot.get_me()
    await bot.close()


async def test_client_non_api_response(server):
    from memehog.bot.telegram import TelegramAPI, TelegramError

    bot = TelegramAPI(tg.BOT_TOKEN, base_url=server.base_url + "/nope")
    with pytest.raises(TelegramError, match="HTTP 404"):
        await bot.get_me()
    await bot.close()


async def test_client_download_and_cleanup(server, tmp_path):
    from memehog.bot.telegram import TelegramError

    bot = make_bot(server.base_url)
    server.files["f1"] = b"x" * 300_000
    dest = tmp_path / "f1.jpg"
    await bot.download("f1", dest)
    assert dest.read_bytes() == server.files["f1"]

    missing = tmp_path / "gone.jpg"
    with pytest.raises(TelegramError, match="HTTP 404"):
        await bot.download("not-there", missing)
    assert not missing.exists()  # no half-written file left behind
    await bot.close()


async def test_client_multipart_encodes_markup_and_omits_none(server, tmp_path):
    bot = make_bot(server.base_url)
    f = tmp_path / "m.mp4"
    f.write_bytes(b"vid")
    await bot.send_video(5, f, caption="zażółć 🐗",
                         reply_markup={"inline_keyboard": [[{"text": "a", "callback_data": "b"}]]})
    await bot.send_photo(5, f)
    video, photo = server.of("sendVideo")[0], server.of("sendPhoto")[0]
    assert video["caption"] == "zażółć 🐗"
    assert video["reply_markup"] == {"inline_keyboard": [[{"text": "a", "callback_data": "b"}]]}
    assert set(photo) == {"chat_id", "photo"}
    await bot.close()


async def test_bot_waits_for_network_at_startup(start_bot):
    """No network at boot (Pi before Wi-Fi) → keep retrying, don't crash."""
    env = await start_bot(run=False)
    from memehog.bot import run_bot

    tries = {"n": 0}

    def down(_p):
        tries["n"] += 1
        return (502, "Bad Gateway") if tries["n"] <= 2 else None

    env.tg.failures["getMe"] = down
    task = asyncio.create_task(run_bot(env.bot, env.settings, env.session_factory,
                                       env.search, env.queue))
    try:
        await env.tg.wait_for("getUpdates", timeout=10)
        env.tg.push(tg.text(OWNER, "/stats"))
        await env.tg.wait_for("sendMessage")
        assert tries["n"] == 3
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_bot_module_does_not_pull_heavy_deps():
    import subprocess
    import sys

    code = ("import sys, memehog.bot, memehog.__main__; "
            "print(sorted(m for m in ('aiogram', 'aiohttp', 'yt_dlp') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True)
    assert out.stdout.strip() == "[]"
