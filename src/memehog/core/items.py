from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from sqlalchemy import case
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..config import Settings
from ..db.models import BlockedTag, Item, ItemTag, Tag, TagAlias
from ..search.base import SearchBackend
from .library import REACTION_TAG, SPICY_TAG, SYSTEM_TAGS, delete_item_files
from .media import make_thumbnail, probe, sha256_file

PAGE_SIZE = 60


def _tagged_ids(name: str):
    return (
        select(ItemTag.item_id)
        .join(Tag, Tag.id == ItemTag.tag_id)
        .where(Tag.name == name)
    )


def normalize_tag_name(raw: str) -> str:
    return " ".join(raw.lower().split())[:64]


async def resolve_tag_name(session: AsyncSession, raw: str) -> str | None:
    """The name a tag should be stored under: aliases map to their canonical
    tag, blocked names (and empty input) give None. System tags pass as-is."""
    name = normalize_tag_name(raw)
    if not name:
        return None
    if name in SYSTEM_TAGS:
        return name
    if await session.get(BlockedTag, name) is not None:
        return None
    canonical = await session.scalar(
        select(Tag.name)
        .join(TagAlias, TagAlias.tag_id == Tag.id)
        .where(TagAlias.name == name)
    )
    return canonical or name


async def list_items(
    session: AsyncSession,
    search: SearchBackend,
    *,
    q: str = "",
    tag: str = "",
    media_type: str = "",
    spicy: bool = False,
    reaction: bool = False,
    lang: str = "",
    page: int = 1,
    page_size: int = PAGE_SIZE,
    model_profile_id: int | None = None,
) -> list[Item]:
    offset = (max(page, 1) - 1) * page_size

    if q.strip():
        # Over-fetch from FTS so post-filters (tag/type/spicy) can still fill a page.
        ids = await search.search(
            session, q, limit=page_size * 4 + offset, offset=0,
            profile_id=model_profile_id,
        )
        if not ids:
            return []
        stmt = (
            select(Item)
            .where(Item.id.in_(ids))
            .options(selectinload(Item.tags))
        )
        stmt = _apply_filters(
            stmt, tag=tag, media_type=media_type, spicy=spicy,
            reaction=reaction, lang=lang,
        )
        rows = (await session.scalars(stmt)).all()
        by_id = {item.id: item for item in rows}
        ordered = [by_id[i] for i in ids if i in by_id]
        return ordered[offset : offset + page_size]

    stmt = (
        select(Item)
        .options(selectinload(Item.tags))
        .order_by(Item.created_at.desc(), Item.id.desc())
        .limit(page_size)
        .offset(offset)
    )
    stmt = _apply_filters(
        stmt, tag=tag, media_type=media_type, spicy=spicy,
        reaction=reaction, lang=lang,
    )
    return list((await session.scalars(stmt)).all())


def _apply_filters(
    stmt,
    *,
    tag: str,
    media_type: str,
    spicy: bool,
    reaction: bool = False,
    lang: str = "",
):
    """Spicy and reaction are two independent switches: on shows only memes
    with that system tag, off hides them — so the default view has neither
    and both on shows spicy reactions."""
    if media_type:
        stmt = stmt.where(Item.media_type == media_type)
    if lang:
        stmt = stmt.where(Item.lang == lang)
    if tag:
        name = normalize_tag_name(tag)
        # An old link to a merged-away tag still finds its memes.
        aliased = select(TagAlias.tag_id).where(TagAlias.name == name)
        stmt = stmt.where(
            Item.id.in_(
                select(ItemTag.item_id)
                .join(Tag, Tag.id == ItemTag.tag_id)
                .where((Tag.name == name) | Tag.id.in_(aliased))
            )
        )
    for system_tag, wanted in ((SPICY_TAG, spicy), (REACTION_TAG, reaction)):
        if wanted:
            stmt = stmt.where(Item.id.in_(_tagged_ids(system_tag)))
        else:
            stmt = stmt.where(Item.id.not_in(_tagged_ids(system_tag)))
    return stmt


async def random_feed(
    session: AsyncSession,
    *,
    seed: int,
    tag: str = "",
    page: int = 1,
    page_size: int = PAGE_SIZE,
) -> list[Item]:
    """Stable pseudo-random ordering for the public feed: the seed is drawn
    once per feed session and carried in the query string, so infinite scroll
    pages never repeat or reshuffle. Spicy and reactions are always excluded."""
    stmt = (
        select(Item)
        .options(selectinload(Item.tags))
        .order_by((Item.id * seed) % 999983, Item.id)
        .limit(page_size)
        .offset((max(page, 1) - 1) * page_size)
    )
    stmt = _apply_filters(stmt, tag=tag, media_type="", spicy=False)
    return list((await session.scalars(stmt)).all())


async def random_item(
    session: AsyncSession,
    *,
    spicy: bool = False,
    reaction: bool = False,
    exclude_id: int | None = None,
) -> Item | None:
    stmt = (
        select(Item)
        .options(selectinload(Item.tags))
        .order_by(func.random())
        .limit(1)
    )
    if exclude_id is not None:
        stmt = stmt.where(Item.id != exclude_id)
    stmt = _apply_filters(
        stmt, tag="", media_type="", spicy=spicy, reaction=reaction
    )
    return await session.scalar(stmt)


async def get_item(session: AsyncSession, item_id: int) -> Item | None:
    return await session.scalar(
        select(Item).where(Item.id == item_id).options(selectinload(Item.tags))
    )


async def count_items(session: AsyncSession) -> int:
    return (await session.scalar(select(func.count(Item.id)))) or 0


async def ai_tag_names(session: AsyncSession, item_id: int) -> set[str]:
    """Names of this item's tags that were attached by the AI indexer."""
    rows = await session.execute(
        select(Tag.name)
        .join(ItemTag, ItemTag.tag_id == Tag.id)
        .where(ItemTag.item_id == item_id, ItemTag.source == "ai")
    )
    return {name for (name,) in rows}


async def all_tags(session: AsyncSession, include_system: bool = False) -> list[Tag]:
    stmt = select(Tag).order_by(Tag.name)
    if not include_system:
        stmt = stmt.where(Tag.name.not_in(SYSTEM_TAGS))
    return list((await session.scalars(stmt)).all())


async def replace_item_file(
    session: AsyncSession,
    settings: Settings,
    search: SearchBackend,
    item: Item,
    src_path: Path,
) -> tuple[bool, str]:
    """Swap an item's media file for a new version (e.g. a crop): new sha,
    new filename in the same folder, fresh thumbnail, FTS reindex. Returns
    (ok, message) — a content collision with another item refuses the swap."""
    new_sha = await asyncio.to_thread(sha256_file, src_path)
    collision = await session.scalar(
        select(Item).where(Item.sha256 == new_sha, Item.id != item.id)
    )
    if collision is not None:
        src_path.unlink(missing_ok=True)
        return False, f"identical to meme #{collision.id} — nothing changed"

    old_rel, old_thumb = item.filename, item.thumb_filename
    new_rel = str(
        Path(old_rel).parent / f"{new_sha[:16]}{src_path.suffix.lower()}"
    ).replace("\\", "/")
    dest = settings.library_dir / new_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(shutil.move, str(src_path), str(dest))

    info = await asyncio.to_thread(probe, dest)
    new_thumb = f"{new_sha[:16]}.jpg"
    thumb_ok = await asyncio.to_thread(
        make_thumbnail, dest, settings.thumbs_dir / new_thumb, info.media_type
    )

    item.sha256 = new_sha
    item.filename = new_rel
    item.mime = info.mime
    item.file_size = dest.stat().st_size
    item.width = info.width
    item.height = info.height
    item.thumb_filename = new_thumb if thumb_ok else None
    await search.index_item(session, item, tags=[t.name for t in item.tags])
    await session.commit()

    if old_rel != new_rel:
        (settings.library_dir / old_rel).unlink(missing_ok=True)
    if old_thumb and old_thumb != new_thumb:
        (settings.thumbs_dir / old_thumb).unlink(missing_ok=True)
    return True, new_rel


async def tag_stats(session: AsyncSession) -> list[dict]:
    """All tags with usage counts, most-used first: name, items, ai_items,
    aliases (merged-away names), system (built-in, not editable)."""
    aliases: dict[int, list[str]] = {}
    for tag_id, alias in await session.execute(
        select(TagAlias.tag_id, TagAlias.name).order_by(TagAlias.name)
    ):
        aliases.setdefault(tag_id, []).append(alias)
    rows = await session.execute(
        select(
            Tag.id,
            Tag.name,
            func.count(ItemTag.item_id),
            func.coalesce(
                func.sum(case((ItemTag.source == "ai", 1), else_=0)), 0
            ),
        )
        .join(ItemTag, ItemTag.tag_id == Tag.id, isouter=True)
        .group_by(Tag.id)
        .order_by(func.count(ItemTag.item_id).desc(), Tag.name)
    )
    return [
        {
            "name": name,
            "items": items,
            "ai_items": ai_items,
            "aliases": aliases.get(tag_id, []),
            "system": name in SYSTEM_TAGS,
        }
        for tag_id, name, items, ai_items in rows
    ]


async def delete_tag(
    session: AsyncSession, search: SearchBackend, name: str
) -> int:
    """Remove a tag everywhere; returns how many items were affected.

    System tags (spicy, reaction) are never deleted this way — they drive
    file placement and the hidden views. The tag's aliases go with it."""
    tag = await _editable_tag(session, name)
    if tag is None:
        return 0
    item_ids = await _drop_tag(session, tag)
    await _reindex_many(session, search, item_ids)
    await session.commit()
    return len(item_ids)


async def _editable_tag(session: AsyncSession, name: str) -> Tag | None:
    name = normalize_tag_name(name)
    if not name or name in SYSTEM_TAGS:
        return None
    return await session.scalar(select(Tag).where(Tag.name == name))


async def _drop_tag(session: AsyncSession, tag: Tag) -> set[int]:
    """Delete a tag, its links and aliases; returns the affected item ids
    (the caller reindexes them)."""
    item_ids = set(
        await session.scalars(
            select(ItemTag.item_id).where(ItemTag.tag_id == tag.id)
        )
    )
    await session.execute(sa_delete(ItemTag).where(ItemTag.tag_id == tag.id))
    await session.execute(sa_delete(TagAlias).where(TagAlias.tag_id == tag.id))
    await session.execute(sa_delete(Tag).where(Tag.id == tag.id))
    await session.flush()
    return item_ids


async def _reindex_many(
    session: AsyncSession, search: SearchBackend, item_ids
) -> None:
    session.expire_all()
    for item_id in item_ids:
        item = await get_item(session, item_id)
        if item is not None:
            await search.index_item(
                session, item, tags=[t.name for t in item.tags]
            )


async def merge_tags(
    session: AsyncSession, search: SearchBackend, target: str, names: list[str]
) -> int:
    """Fold `names` into `target`: their memes get the target tag, the tags
    themselves disappear and their names become aliases of the target (as do
    any aliases they had). Returns how many memes were touched.

    A link keeps source "user" if any merged link on that meme was the
    user's, so AI-tag clean-ups never undo a hand-made tag."""
    into = await _editable_tag(session, target)
    if into is None:
        return 0
    touched: set[int] = set()
    for raw in names:
        tag = await _editable_tag(session, raw)
        if tag is None or tag.id == into.id:
            continue
        links = (
            await session.execute(
                select(ItemTag.item_id, ItemTag.source).where(
                    ItemTag.tag_id == tag.id
                )
            )
        ).all()
        for item_id, source in links:
            existing = await session.get(ItemTag, (item_id, into.id))
            if existing is None:
                session.add(ItemTag(item_id=item_id, tag_id=into.id, source=source))
            elif source == "user":
                existing.source = "user"
            touched.add(item_id)
        await session.execute(
            sa_update(TagAlias)
            .where(TagAlias.tag_id == tag.id)
            .values(tag_id=into.id)
        )
        old_name = tag.name
        await session.execute(sa_delete(ItemTag).where(ItemTag.tag_id == tag.id))
        await session.execute(sa_delete(Tag).where(Tag.id == tag.id))
        await session.flush()
        session.add(TagAlias(name=old_name, tag_id=into.id))
        await session.flush()
    # Every meme with the target gets the new aliases in its search text.
    await session.flush()
    await _reindex_many(
        session, search,
        set(
            await session.scalars(
                select(ItemTag.item_id).where(ItemTag.tag_id == into.id)
            )
        ),
    )
    await session.commit()
    return len(touched)


async def remove_alias(session: AsyncSession, search: SearchBackend, name: str) -> None:
    """Forget an alias: the name becomes free again (memes keep the
    canonical tag)."""
    alias = await session.get(TagAlias, normalize_tag_name(name))
    if alias is None:
        return
    item_ids = set(
        await session.scalars(
            select(ItemTag.item_id).where(ItemTag.tag_id == alias.tag_id)
        )
    )
    await session.delete(alias)
    await session.flush()
    await _reindex_many(session, search, item_ids)
    await session.commit()


async def block_tags(
    session: AsyncSession, search: SearchBackend, names: list[str]
) -> int:
    """Remove the tags from every meme and block their names (and their
    aliases') for good. Returns how many memes were touched."""
    touched: set[int] = set()
    for raw in names:
        name = normalize_tag_name(raw)
        if not name or name in SYSTEM_TAGS:
            continue
        blocked = {name}
        tag = await session.scalar(select(Tag).where(Tag.name == name))
        if tag is not None:
            blocked.update(
                await session.scalars(
                    select(TagAlias.name).where(TagAlias.tag_id == tag.id)
                )
            )
            touched |= await _drop_tag(session, tag)
        for b in blocked:
            if await session.get(BlockedTag, b) is None:
                session.add(BlockedTag(name=b))
        await session.flush()
    await _reindex_many(session, search, touched)
    await session.commit()
    return len(touched)


async def unblock_tag(session: AsyncSession, name: str) -> None:
    await session.execute(
        sa_delete(BlockedTag).where(BlockedTag.name == normalize_tag_name(name))
    )
    await session.commit()


async def blocked_tags(session: AsyncSession) -> list[str]:
    return list(await session.scalars(select(BlockedTag.name).order_by(BlockedTag.name)))


async def clean_unused_tags(session: AsyncSession) -> int:
    """Delete every tag that isn't attached to any item; returns the count."""
    used = select(ItemTag.tag_id).distinct()
    unused_ids = list(
        await session.scalars(
            select(Tag.id).where(
                Tag.id.not_in(used),
                Tag.name.not_in(SYSTEM_TAGS),
                # A tag that others were merged into keeps its aliases.
                Tag.id.not_in(select(TagAlias.tag_id)),
            )
        )
    )
    if unused_ids:
        await session.execute(sa_delete(Tag).where(Tag.id.in_(unused_ids)))
        await session.commit()
    return len(unused_ids)


async def delete_item(
    session: AsyncSession, settings: Settings, search: SearchBackend, item: Item
) -> None:
    await delete_item_files(settings, item)
    await search.remove_item(session, item.id)
    await session.execute(sa_delete(ItemTag).where(ItemTag.item_id == item.id))
    # Statement delete instead of session.delete(item): the ORM cascade would
    # try to lazy-load relationships, which is forbidden under asyncio.
    await session.execute(sa_delete(Item).where(Item.id == item.id))
    session.expunge(item)
    await session.commit()


async def add_tag(
    session: AsyncSession, search: SearchBackend, item: Item, name: str
) -> Item:
    resolved = await resolve_tag_name(session, name)
    if resolved is None:  # empty or blocked
        return item
    name = resolved
    tag = await session.scalar(select(Tag).where(Tag.name == name))
    if tag is None:
        tag = Tag(name=name)
        session.add(tag)
        await session.flush()
    linked = await session.scalar(
        select(ItemTag).where(ItemTag.item_id == item.id, ItemTag.tag_id == tag.id)
    )
    if linked is None:
        session.add(ItemTag(item_id=item.id, tag_id=tag.id))
        await session.flush()
    return await _reindex(session, search, item.id)


async def remove_tag(
    session: AsyncSession, search: SearchBackend, item: Item, name: str
) -> Item:
    tag = await session.scalar(select(Tag).where(Tag.name == normalize_tag_name(name)))
    if tag is not None:
        await session.execute(
            sa_delete(ItemTag).where(
                ItemTag.item_id == item.id, ItemTag.tag_id == tag.id
            )
        )
    return await _reindex(session, search, item.id)


async def toggle_spicy(
    session: AsyncSession, settings: Settings, search: SearchBackend, item: Item
) -> Item:
    make_spicy = SPICY_TAG not in {t.name for t in item.tags}
    await _move_item_file(session, settings, item, spicy=make_spicy)
    if make_spicy:
        return await add_tag(session, search, item, SPICY_TAG)
    return await remove_tag(session, search, item, SPICY_TAG)


async def toggle_reaction(
    session: AsyncSession, search: SearchBackend, item: Item
) -> Item:
    if REACTION_TAG in {t.name for t in item.tags}:
        return await remove_tag(session, search, item, REACTION_TAG)
    return await add_tag(session, search, item, REACTION_TAG)


async def _move_item_file(
    session: AsyncSession, settings: Settings, item: Item, *, spicy: bool
) -> None:
    """Keep the on-disk split in sync with the tag: spicy files live under
    "spicy/" in the library. Missing files are left alone (path unchanged)."""
    old_rel = item.filename
    prefix = f"{SPICY_TAG}/"
    if spicy:
        new_rel = old_rel if old_rel.startswith(prefix) else prefix + old_rel
    else:
        new_rel = old_rel.removeprefix(prefix)
    src = settings.library_dir / old_rel
    if new_rel == old_rel or not src.exists():
        return
    dest = settings.library_dir / new_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(shutil.move, str(src), str(dest))
    item.filename = new_rel
    await session.flush()


async def _reindex(session: AsyncSession, search: SearchBackend, item_id: int) -> Item:
    session.expire_all()
    item = await get_item(session, item_id)
    assert item is not None
    await search.index_item(session, item, tags=[t.name for t in item.tags])
    await session.commit()
    return item
