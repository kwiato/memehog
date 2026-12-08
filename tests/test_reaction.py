"""💬 reaction memes: hidden from the gallery, own view, independent of 🔥."""

from conftest import write_png

from memehog.core import items as items_svc
from memehog.core.library import ingest_file


async def _make(settings, session, search, color, **kw):
    item, _ = await ingest_file(
        session, settings, search,
        write_png(settings.tmp_dir / f"{color}.png", color=color),
        origin="web", caption=f"{color} cat", **kw,
    )
    return item


async def _ids(session, search, **kw):
    return {i.id for i in await items_svc.list_items(session, search, **kw)}


async def test_reaction_view_is_separate(settings, session_factory, search):
    async with session_factory() as session:
        normal = await _make(settings, session, search, "red")
        reaction = await _make(settings, session, search, "blue", reaction=True)
        spicy_reaction = await _make(
            settings, session, search, "green", reaction=True, spicy=True
        )
        assert not reaction.filename.startswith("spicy/")  # no folder split

        assert await _ids(session, search) == {normal.id}
        assert await _ids(session, search, q="cat") == {normal.id}
        assert await _ids(session, search, reaction=True) == {reaction.id}
        assert await _ids(session, search, reaction=True, q="cat") == {reaction.id}
        assert await _ids(session, search, reaction=True, spicy=True) == {
            spicy_reaction.id
        }
        assert await _ids(session, search, spicy=True) == set()

        # never sent as a random thank-you, never in the public random feed
        for _ in range(5):
            assert (await items_svc.random_item(session)).id == normal.id
        feed = await items_svc.random_feed(session, seed=3)
        assert [i.id for i in feed] == [normal.id]


async def test_toggle_reaction(settings, session_factory, search):
    async with session_factory() as session:
        item = await _make(settings, session, search, "red")
        item = await items_svc.toggle_reaction(session, search, item)
        assert "reaction" in {t.name for t in item.tags}
        assert await _ids(session, search) == set()
        item = await items_svc.toggle_reaction(session, search, item)
        assert "reaction" not in {t.name for t in item.tags}
        assert await _ids(session, search) == {item.id}


async def test_reaction_tag_protected_and_hidden(settings, session_factory, search):
    async with session_factory() as session:
        await _make(settings, session, search, "red", reaction=True)
        assert await items_svc.delete_tag(session, search, "reaction") == 0
        assert "reaction" not in {t.name for t in await items_svc.all_tags(session)}


async def test_web_flow(client, settings, session_factory, search):
    async with session_factory() as session:
        item = await _make(settings, session, search, "red")
        item_id = item.id

    resp = await client.post(f"/ui/items/{item_id}/reaction")
    assert resp.status_code == 200
    assert "reaction-btn active" in resp.text

    grid = await client.get("/ui/items?reaction=1")
    assert f'data-id="{item_id}"' in grid.text

    default = await client.get("/ui/items")
    assert f'data-id="{item_id}"' not in default.text

    from conftest import make_png

    resp = await client.post(
        "/ui/upload",
        files={"files": ("x.png", make_png("blue"), "image/png")},
        data={"reaction": "1"},
        headers={"x-requested-with": "XMLHttpRequest"},
    )
    assert resp.json()["added"] == 1
    async with session_factory() as session:
        assert len(await items_svc.list_items(session, search, reaction=True)) == 2

    page = await client.get("/")
    assert "toggleReaction" in page.text
    assert "/static/style.css?v=" in page.text  # cache-buster for new classes


async def test_api_reaction_param(client, settings, session_factory, search):
    from conftest import TEST_TOKEN

    async with session_factory() as session:
        r = await _make(settings, session, search, "blue", reaction=True)
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    resp = await client.get("/api/v1/items?reaction=true", headers=headers)
    assert [i["id"] for i in resp.json()["items"]] == [r.id]
    resp = await client.get("/api/v1/items", headers=headers)
    assert resp.json()["items"] == []
