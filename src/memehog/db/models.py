from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Item(Base):
    """A single media file in the library."""

    __tablename__ = "items"

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # Path relative to the library dir, e.g. "2026/07/ab12cd34ef56ab78.jpg"
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(16))  # image | video | animation
    mime: Mapped[str] = mapped_column(String(64))
    file_size: Mapped[int] = mapped_column(Integer)
    source_url: Mapped[str | None] = mapped_column(Text, default=None)
    origin: Mapped[str] = mapped_column(String(16))  # telegram | web | api
    caption: Mapped[str | None] = mapped_column(Text, default=None)
    uploader: Mapped[str | None] = mapped_column(String(128), default=None)
    width: Mapped[int | None] = mapped_column(Integer, default=None)
    height: Mapped[int | None] = mapped_column(Integer, default=None)
    duration: Mapped[float | None] = mapped_column(Float, default=None)
    thumb_filename: Mapped[str | None] = mapped_column(String(255), default=None)
    # 64-bit dHash as 16-char hex — near-duplicate detection (see core.phash).
    # NULL for items ingested before the column existed (nightly backfill)
    # or whose pixels couldn't be read.
    phash: Mapped[str | None] = mapped_column(String(16), default=None, index=True)
    # ISO 639-1 code of the meme text's language, detected by the first model
    # that indexes the item (NULL until then / when the meme has no text).
    lang: Mapped[str | None] = mapped_column(String(8), default=None)
    # pending → the nightly indexer (OCR / embeddings, future) should process it
    index_status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    tags: Mapped[list[Tag]] = relationship(
        secondary="item_tags", back_populates="items", lazy="selectin"
    )


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    items: Mapped[list[Item]] = relationship(
        secondary="item_tags", back_populates="tags", lazy="selectin"
    )


class TagAlias(Base):
    """A merged-away tag name that now means `tag_id`. Aliases are not tags:
    they never show up in lists, but adding one (by hand or by the AI)
    attaches the canonical tag, and searching for one finds its memes."""

    __tablename__ = "tag_aliases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), index=True
    )


class BlockedTag(Base):
    """A tag name that is never attached again — the AI's proposals and
    manual adds with this name are dropped."""

    __tablename__ = "blocked_tags"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ItemTag(Base):
    __tablename__ = "item_tags"

    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[int] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )
    # Who attached the tag: "user" (bot caption, web UI) or "ai" (the indexer).
    source: Mapped[str] = mapped_column(String(8), default="user")


class Embedding(Base):
    """Vector embeddings for semantic search (populated by a future indexer)."""

    __tablename__ = "embeddings"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(64))
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VlmProfile(Base):
    """A saved vision-model connection (endpoint + model + API key).

    Every profile with `active` set is run by the nightly indexer, each
    keeping its own copy of OCR/description text (`vlm_texts` + `vlm_fts`) —
    search can then use one model's data or all of them, and one provider
    having a bad night doesn't leave memes unindexed. The benchmark runs
    across all saved profiles regardless of `active`."""

    __tablename__ = "vlm_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    base_url: Mapped[str] = mapped_column(Text)
    api_key: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VlmText(Base):
    """One model's OCR+description blob for one item.

    The searchable copy lives in the `vlm_fts` FTS5 table; this row is the
    source of truth — its presence means the profile has processed the item,
    which is how the indexer builds its per-profile work queue."""

    __tablename__ = "vlm_texts"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.id", ondelete="CASCADE"), index=True
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("vlm_profiles.id", ondelete="CASCADE"), index=True
    )
    # `text` is the combined searchable blob; ocr_text/description keep the
    # parts separate for display (empty on rows from before the split).
    text: Mapped[str] = mapped_column(Text, default="")
    ocr_text: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VlmError(Base):
    """A failed indexing attempt, kept for the per-model health badge.

    kind: "response" — the model answered but with junk (unparseable JSON,
    moderation output...); "connection" — HTTP errors / timeouts that survived
    the retries. Pruned after a week by the nightly run."""

    __tablename__ = "vlm_errors"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("vlm_profiles.id", ondelete="CASCADE"), index=True
    )
    item_id: Mapped[int | None] = mapped_column(
        ForeignKey("items.id", ondelete="SET NULL"), default=None
    )
    kind: Mapped[str] = mapped_column(String(16))  # response | connection
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VlmSample(Base):
    """One vision model's take on one meme, produced by the settings-page
    benchmark — stored so different models can be compared side by side."""

    __tablename__ = "vlm_samples"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("items.id", ondelete="CASCADE"), index=True
    )
    model_label: Mapped[str] = mapped_column(String(128))
    ocr_text: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Visitor(Base):
    """Anonymous public-feed visitor (signed cookie or hashed IP).

    `served` counts memes shown today (reset on day rollover); `credits` is a
    consumable pool earned by "Feed the hog!" uploads, spent once the daily
    limit is exceeded."""

    __tablename__ = "visitors"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), default="")
    served: Mapped[int] = mapped_column(Integer, default=0)
    credits: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AppSetting(Base):
    """Runtime-editable settings (web UI) that override .env defaults."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class TelegramClient(Base):
    """Additional Telegram users allowed to use the bot (besides the owner
    IDs from ALLOWED_TELEGRAM_IDS). Rows are created either manually in the
    web settings (status=approved) or via /register (status=pending)."""

    __tablename__ = "telegram_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(128), default=None)
    note: Mapped[str | None] = mapped_column(String(255), default=None)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | approved
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Submission(Base):
    """A meme sent by a non-whitelisted Telegram user, quarantined in the
    pending dir until the owner votes 👍/👎. Only on approval does the file
    get ingested into the library proper."""

    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    # Path relative to the pending dir (quarantine, not the library).
    filename: Mapped[str] = mapped_column(String(255))
    caption: Mapped[str | None] = mapped_column(Text, default=None)
    submitter_id: Mapped[int] = mapped_column(index=True)
    submitter_name: Mapped[str | None] = mapped_column(String(128), default=None)
    status: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending | approved | rejected
    item_id: Mapped[int | None] = mapped_column(
        ForeignKey("items.id", ondelete="SET NULL"), default=None
    )
    # JSON list of [chat_id, message_id] pairs of the owner vote messages,
    # so they can be edited once a decision is made.
    vote_msgs: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Candidate(Base):
    """A meme found by the crawler, waiting in the swipe inbox.

    Only a local thumbnail is stored until the owner swipes right — then the
    full file is downloaded and ingested through the normal pipeline. Each
    day's crawl builds a fresh batch (`day`); unswiped leftovers from earlier
    days are purged so the inbox never turns into an infinite backlog."""

    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(64))  # "reddit:memes", "rss:<host>"
    # Post/page the meme came from (credit + debugging), and the direct media.
    page_url: Mapped[str] = mapped_column(Text, default="")
    media_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="")
    score: Mapped[int] = mapped_column(Integer, default=0)  # upvotes etc.
    phash: Mapped[str | None] = mapped_column(String(16), default=None)
    # Local thumbnail relative to the candidates dir.
    thumb_filename: Mapped[str | None] = mapped_column(String(255), default=None)
    day: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD batch
    status: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending | accepted | rejected
    item_id: Mapped[int | None] = mapped_column(
        ForeignKey("items.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RejectedHash(Base):
    """Fingerprint of a meme swiped left — never offered again, from any
    source, in any re-encode."""

    __tablename__ = "rejected_hashes"

    id: Mapped[int] = mapped_column(primary_key=True)
    phash: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Job(Base):
    """A queued URL download request."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending | running | done | duplicate | error
    error: Mapped[str | None] = mapped_column(Text, default=None)
    origin: Mapped[str] = mapped_column(String(16))  # telegram | web | api
    requested_by: Mapped[str | None] = mapped_column(String(128), default=None)
    # Ingest the downloaded files straight into the spicy stash.
    spicy: Mapped[bool] = mapped_column(Boolean, default=False)
    # …and/or tag them as reaction memes.
    reaction: Mapped[bool] = mapped_column(Boolean, default=False)
    item_id: Mapped[int | None] = mapped_column(
        ForeignKey("items.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )
