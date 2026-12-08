"""Tag groups (merge → aliases) and blocked tags."""

from conftest import write_png
from sqlalchemy import select

from memehog.core import items as items_svc
from memehog.core.indexer import _apply_ai_tags
from memehog.core.library import ingest_file
from memehog.db.models import ItemTag, Tag, TagAlias


async def _item(settings, session, search, color, tags=(), source="user"):
    item, _ = await ingest_file(
        session, settings, search,
        write_png(settings.tmp_dir / f"{color}.png", color=color), origin="web",
    )
    item_id = item.id
    for name in tags:
        item = await items_svc.get_item(session, item_id)
        await items_svc.add_tag(session, search, item, name)
    if source == "ai":
        for link in await session.scalars(
            select(ItemTag).where(ItemTag.item_id == item_id)
        ):
            link.source = "ai"
        await session.commit()
    return item_id


async def _names(session, item_id):
    item = await items_svc.get_item(session, item_id)
    return {t.name for t in item.tags}


async def test_merge_moves_memes_and_creates_aliases(settings, session_factory, search):
    async with session_factory() as session:
        a = await _item(settings, session, search, "red", ["kot"])
        b = await _item(settings, session, search, "blue", ["kotek"], source="ai")
        c = await _item(settings, session, search, "green", ["kot", "koty"])

        touched = await items_svc.merge_tags(session, search, "kot", ["kotek", "koty", "kot"])
        assert touched == 2  # b and c (a already had "kot" only)

        assert await _names(session, a) == {"kot"}
        assert await _names(session, b) == {"kot"}
        assert await _names(session, c) == {"kot"}
        # b's link was the AI's and stays marked as such
        assert await items_svc.ai_tag_names(session, b) == {"kot"}
        assert await session.scalar(select(Tag).where(Tag.name == "kotek")) is None

        stats = {t["name"]: t for t in await items_svc.tag_stats(session)}
        assert stats["kot"]["items"] == 3
        assert stats["kot"]["aliases"] == ["kotek", "koty"]
        assert "kotek" not in stats

        # an alias is still searchable and still works as a gallery filter
        assert {i.id for i in await items_svc.list_items(session, search, q="kotek")} == {a, b, c}
        assert {i.id for i in await items_svc.list_items(session, search, tag="koty")} == {a, b, c}


async def test_merge_keeps_user_source_over_ai(settings, session_factory, search):
    async with session_factory() as session:
        a = await _item(settings, session, search, "red", ["pies"], source="ai")
        b = await _item(settings, session, search, "blue")
        item_b = await items_svc.get_item(session, b)
        await items_svc.add_tag(session, search, item_b, "piesek")
        item_a = await items_svc.get_item(session, a)
        await items_svc.add_tag(session, search, item_a, "piesek")  # user link on a

        await items_svc.merge_tags(session, search, "pies", ["piesek"])
        assert await items_svc.ai_tag_names(session, a) == set()


async def test_alias_resolves_on_add_and_for_ai(settings, session_factory, search):
    async with session_factory() as session:
        a = await _item(settings, session, search, "red", ["kot"])
        await _item(settings, session, search, "blue", ["kotek"])
        await items_svc.merge_tags(session, search, "kot", ["kotek"])

        fresh = await _item(settings, session, search, "green", ["Kotek"])
        assert await _names(session, fresh) == {"kot"}

        item = await items_svc.get_item(session, a)
        added = await _apply_ai_tags(session, search, item, ["kotek", "kot", "nowy"])
        assert added == ["nowy"]


async def test_merging_into_a_tag_with_aliases_moves_them(settings, session_factory, search):
    async with session_factory() as session:
        await _item(settings, session, search, "red", ["a1"])
        await _item(settings, session, search, "blue", ["a2"])
        await _item(settings, session, search, "green", ["b"])
        await items_svc.merge_tags(session, search, "a1", ["a2"])
        await items_svc.merge_tags(session, search, "b", ["a1"])
        aliases = dict((await session.execute(select(TagAlias.name, Tag.name).join(Tag))).all())
        assert aliases == {"a1": "b", "a2": "b"}


async def test_remove_alias_frees_the_name(settings, session_factory, search):
    async with session_factory() as session:
        await _item(settings, session, search, "red", ["kot"])
        await _item(settings, session, search, "blue", ["kotek"])
        await items_svc.merge_tags(session, search, "kot", ["kotek"])
        await items_svc.remove_alias(session, search, "kotek")
        fresh = await _item(settings, session, search, "green", ["kotek"])
        assert await _names(session, fresh) == {"kotek"}


async def test_block_removes_everywhere_and_refuses_new(settings, session_factory, search):
    async with session_factory() as session:
        a = await _item(settings, session, search, "red", ["meme", "kot"])
        b = await _item(settings, session, search, "blue", ["memes"])
        await items_svc.merge_tags(session, search, "meme", ["memes"])

        touched = await items_svc.block_tags(session, search, ["meme"])
        assert touched == 2
        assert await _names(session, a) == {"kot"}
        assert await _names(session, b) == set()
        # the alias is blocked along with its tag
        assert await items_svc.blocked_tags(session) == ["meme", "memes"]
        assert await items_svc.list_items(session, search, q="meme") == []

        item = await items_svc.get_item(session, a)
        await items_svc.add_tag(session, search, item, "Meme")
        assert await _names(session, a) == {"kot"}
        item = await items_svc.get_item(session, a)
        assert await _apply_ai_tags(session, search, item, ["memes", "funny"]) == ["funny"]

        await items_svc.unblock_tag(session, "meme")
        item = await items_svc.get_item(session, a)
        await items_svc.add_tag(session, search, item, "meme")
        assert "meme" in await _names(session, a)


async def test_system_tags_cannot_be_merged_or_blocked(settings, session_factory, search):
    async with session_factory() as session:
        a, _ = await ingest_file(
            session, settings, search,
            write_png(settings.tmp_dir / "s.png", color="magenta"),
            origin="web", spicy=True, reaction=True,
        )
        a_id = a.id
        await _item(settings, session, search, "red", ["kot"])
        assert await items_svc.merge_tags(session, search, "kot", ["spicy", "reaction"]) == 0
        assert await items_svc.merge_tags(session, search, "reaction", ["kot"]) == 0
        assert await items_svc.block_tags(session, search, ["spicy", "reaction"]) == 0
        assert await _names(session, a_id) == {"spicy", "reaction"}


async def test_unused_merge_target_survives_clean(settings, session_factory, search):
    async with session_factory() as session:
        a = await _item(settings, session, search, "red", ["kot"])
        await _item(settings, session, search, "blue", ["kotek"])
        await items_svc.merge_tags(session, search, "kotek", ["kot"])
        # now drop every "kotek" link by hand; the tag keeps its alias
        for item_id in (a,):
            item = await items_svc.get_item(session, item_id)
            await items_svc.remove_tag(session, search, item, "kotek")
        await items_svc.clean_unused_tags(session)
        assert await session.scalar(select(Tag).where(Tag.name == "kotek")) is not None


async def test_settings_endpoints(client, settings, session_factory, search):
    async with session_factory() as session:
        await _item(settings, session, search, "red", ["kot"])
        await _item(settings, session, search, "blue", ["kotek"])
        await _item(settings, session, search, "green", ["nuda"])

    page = await client.get("/settings?tab=tags")
    assert 'name="names" value="kot"' in page.text
    assert "Blocked tags" in page.text
    assert "built-in method" not in page.text  # t.items must be the count

    resp = await client.post(
        "/ui/tags/merge", data={"names": ["kot", "kotek"], "target": "kot"}
    )
    assert resp.status_code == 200
    assert "also:" in resp.text and "kotek" in resp.text
    assert "Merged kotek into" in resp.text

    resp = await client.post("/ui/tags/block", data={"names": ["nuda"]})
    assert 'hx-post="/ui/tags/blocked/nuda/delete"' in resp.text

    resp = await client.post("/ui/tags/blocked/nuda/delete")
    assert "/ui/tags/blocked/nuda/delete" not in resp.text

    resp = await client.post("/ui/tags/aliases/kotek/delete")
    assert "also:" not in resp.text
