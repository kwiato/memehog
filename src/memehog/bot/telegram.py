"""Minimal Telegram Bot API client on httpx.

Replaces aiogram, whose import alone builds pydantic models for the whole Bot
API (~130 MB RSS on a Pi). The bot uses a dozen methods; updates stay plain
dicts behind three thin wrappers (User, Message, CallbackQuery).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
# Per-request timeout; long polling adds its own wait on top.
REQUEST_TIMEOUT = 60.0
# Uploads (videos up to 50 MB) over a Pi's uplink can take a while.
UPLOAD_TIMEOUT = 300.0

InlineKeyboard = dict[str, Any]


class TelegramError(Exception):
    """The API answered ok=false (or something that isn't the API at all)."""

    def __init__(self, method: str, code: int | None, description: str) -> None:
        self.method = method
        self.code = code
        self.description = description
        # Same wording aiogram used — it shows up in bot replies and logs.
        super().__init__(f"Telegram server says - {description}")


class TelegramNetworkError(TelegramError):
    def __init__(self, method: str, exc: Exception) -> None:
        super().__init__(method, None, f"{type(exc).__name__}: {exc}")
        self.args = (f"HTTP Client says - {type(exc).__name__}: {exc}",)

    def __str__(self) -> str:
        return self.args[0]


def inline_keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboard:
    """inline_keyboard([("👍", "sub:ok:1"), ("👎", "sub:no:1")]) → reply_markup."""
    return {
        "inline_keyboard": [
            [{"text": text, "callback_data": data} for text, data in row]
            for row in rows
        ]
    }


def _form_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


class TelegramAPI:
    def __init__(self, token: str, *, base_url: str = API_BASE) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=10.0)
        )

    async def close(self) -> None:
        await self._client.aclose()

    # --- transport -----------------------------------------------------------

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        files: dict[str, Path] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}/bot{self.token}/{method}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = httpx.Timeout(timeout, connect=10.0)
        handles = []
        try:
            if files:
                handles = [(field, path.open("rb"), path.name)
                           for field, path in files.items()]
                kwargs["data"] = {k: _form_value(v) for k, v in clean.items()}
                kwargs["files"] = {field: (name, fh) for field, fh, name in handles}
                kwargs.setdefault("timeout", httpx.Timeout(UPLOAD_TIMEOUT, connect=10.0))
            else:
                kwargs["json"] = clean
            response = await self._client.post(url, **kwargs)
        except httpx.HTTPError as exc:
            raise TelegramNetworkError(method, exc) from exc
        finally:
            for _, fh, _ in handles:
                fh.close()

        try:
            payload = response.json()
        except ValueError:
            raise TelegramError(
                method, response.status_code, f"HTTP {response.status_code}"
            ) from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            payload = payload if isinstance(payload, dict) else {}
            raise TelegramError(
                method,
                payload.get("error_code", response.status_code),
                payload.get("description") or f"HTTP {response.status_code}",
            )
        return payload.get("result")

    # --- methods the bot uses -------------------------------------------------

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def get_updates(
        self, offset: int | None, timeout: int, allowed_updates: list[str]
    ) -> list[dict]:
        return await self.call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": allowed_updates},
            timeout=REQUEST_TIMEOUT + timeout,
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboard | None = None,
        reply_to: int | None = None,
    ) -> dict:
        return await self.call("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
            "reply_parameters": (
                {"message_id": reply_to, "chat_id": chat_id} if reply_to else None
            ),
        })

    async def _send_file(
        self, method: str, field: str, chat_id: int, path: Path,
        caption: str | None, reply_markup: InlineKeyboard | None,
    ) -> dict:
        return await self.call(
            method,
            {"chat_id": chat_id, "caption": caption, "reply_markup": reply_markup},
            files={field: Path(path)},
        )

    async def send_photo(self, chat_id: int, path: Path, *, caption: str | None = None,
                         reply_markup: InlineKeyboard | None = None) -> dict:
        return await self._send_file("sendPhoto", "photo", chat_id, path,
                                     caption, reply_markup)

    async def send_video(self, chat_id: int, path: Path, *, caption: str | None = None,
                         reply_markup: InlineKeyboard | None = None) -> dict:
        return await self._send_file("sendVideo", "video", chat_id, path,
                                     caption, reply_markup)

    async def send_animation(self, chat_id: int, path: Path, *, caption: str | None = None,
                             reply_markup: InlineKeyboard | None = None) -> dict:
        return await self._send_file("sendAnimation", "animation", chat_id, path,
                                     caption, reply_markup)

    async def copy_message(
        self, chat_id: int, from_chat_id: int, message_id: int, *,
        caption: str | None = None, reply_markup: InlineKeyboard | None = None,
    ) -> dict:
        return await self.call("copyMessage", {
            "chat_id": chat_id,
            "from_chat_id": from_chat_id,
            "message_id": message_id,
            "caption": caption,
            "reply_markup": reply_markup,
        })

    async def edit_message_text(self, chat_id: int, message_id: int, text: str) -> Any:
        return await self.call("editMessageText", {
            "chat_id": chat_id, "message_id": message_id, "text": text,
        })

    async def edit_message_caption(
        self, chat_id: int, message_id: int, caption: str
    ) -> Any:
        """Without reply_markup Telegram drops the inline keyboard too."""
        return await self.call("editMessageCaption", {
            "chat_id": chat_id, "message_id": message_id, "caption": caption,
        })

    async def edit_message_reply_markup(self, chat_id: int, message_id: int) -> Any:
        """Remove the inline keyboard."""
        return await self.call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id,
        })

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None,
        show_alert: bool | None = None,
    ) -> Any:
        return await self.call("answerCallbackQuery", {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert,
        })

    async def download(self, file_id: str, destination: Path) -> None:
        """getFile + stream the file to `destination` (bot API limit: 20 MB)."""
        info = await self.call("getFile", {"file_id": file_id})
        file_path = (info or {}).get("file_path")
        if not file_path:
            raise TelegramError("getFile", None, "no file_path in getFile result")
        url = f"{self.base_url}/file/bot{self.token}/{file_path}"
        destination = Path(destination)
        try:
            async with self._client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise TelegramError(
                        "download", response.status_code,
                        f"HTTP {response.status_code} while downloading the file",
                    )
                with destination.open("wb") as fh:
                    async for chunk in response.aiter_bytes():
                        fh.write(chunk)
        except httpx.HTTPError as exc:
            destination.unlink(missing_ok=True)
            raise TelegramNetworkError("download", exc) from exc
        except TelegramError:
            destination.unlink(missing_ok=True)
            raise


# --- update wrappers -------------------------------------------------------------


class User:
    __slots__ = ("id", "username", "first_name", "last_name")

    def __init__(self, raw: dict) -> None:
        self.id: int = raw["id"]
        self.username: str | None = raw.get("username")
        self.first_name: str = raw.get("first_name") or ""
        self.last_name: str | None = raw.get("last_name")

    @property
    def full_name(self) -> str:
        if self.last_name:
            return f"{self.first_name} {self.last_name}"
        return self.first_name


class Message:
    """A received or sent message; media fields stay raw Bot API dicts."""

    def __init__(self, api: TelegramAPI, raw: dict) -> None:
        self.api = api
        self.raw = raw
        self.message_id: int = raw["message_id"]
        self.chat_id: int = raw["chat"]["id"]
        sender = raw.get("from")
        self.from_user: User | None = User(sender) if sender else None
        self.text: str | None = raw.get("text")
        self.caption: str | None = raw.get("caption")
        self.entities: list[dict] = raw.get("entities") or []
        self.caption_entities: list[dict] = raw.get("caption_entities") or []
        self.photo: list[dict] | None = raw.get("photo")
        self.video: dict | None = raw.get("video")
        self.animation: dict | None = raw.get("animation")
        self.document: dict | None = raw.get("document")

    async def answer(self, text: str, **kwargs: Any) -> "Message":
        sent = await self.api.send_message(self.chat_id, text, **kwargs)
        return Message(self.api, sent)

    async def reply(self, text: str, **kwargs: Any) -> "Message":
        sent = await self.api.send_message(
            self.chat_id, text, reply_to=self.message_id, **kwargs
        )
        return Message(self.api, sent)

    async def edit_text(self, text: str) -> None:
        await self.api.edit_message_text(self.chat_id, self.message_id, text)


class CallbackQuery:
    def __init__(self, api: TelegramAPI, raw: dict) -> None:
        self.api = api
        self.id: str = raw["id"]
        self.from_user = User(raw["from"])
        self.data: str | None = raw.get("data")
        msg = raw.get("message")
        self.message: Message | None = (
            Message(api, msg) if msg and msg.get("chat") else None
        )

    async def answer(self, text: str | None = None, show_alert: bool | None = None) -> None:
        await self.api.answer_callback_query(self.id, text, show_alert)
