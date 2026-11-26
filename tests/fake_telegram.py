"""In-process fake of the Telegram Bot API, served over real HTTP.

The bot tests talk to this server exactly like the bot talks to
api.telegram.org: same URL layout (/bot<token>/<method>, /file/bot<token>/…),
same envelope ({"ok": true, "result": …}), JSON or multipart bodies. That keeps
the tests independent of which client library the bot uses — they pin down
the wire behaviour, which is what Telegram actually sees.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import UploadFile

BOT_TOKEN = "123456:TEST-token_abcdefghijklmnopqrstuvwxyz"
BOT_USER = {
    "id": 123456,
    "is_bot": True,
    "first_name": "Memehog",
    "username": "memehog_test_bot",
}

# getMe-only fields (aiogram 3.x validates them as required).
GET_ME_EXTRA = {
    name: False for name in (
        "can_join_groups", "can_read_all_group_messages", "supports_guest_queries",
        "supports_inline_queries", "needs_inline_query_location",
        "can_connect_to_business", "has_main_web_app", "has_topics_enabled",
        "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
        "supports_join_request_queries",
    )
}


@dataclass
class Upload:
    filename: str
    content: bytes


@dataclass
class Call:
    method: str
    params: dict[str, Any]
    result: Any = None
    at: float = field(default_factory=time.monotonic)


def _normalize(value: Any) -> Any:
    """Multipart sends every scalar as a string; JSON sends native types.
    Decode JSON-looking strings so tests compare one shape either way."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


class FakeTelegram:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.updates: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.file_delay: dict[str, float] = {}
        # method -> callable(params) returning None (default reply) or
        # (error_code, description) to fail the call.
        self.failures: dict[str, Callable[[dict], tuple[int, str] | None]] = {}
        self._update_ids = itertools.count(1000)
        self._message_ids = itertools.count(5000)
        self._new_update = asyncio.Event()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.base_url = ""
        self.app = self._build_app()

    # --- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.01)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            await self._task

    # --- test helpers ------------------------------------------------------

    def push(self, update: dict) -> dict:
        update = {"update_id": next(self._update_ids), **update}
        self.updates.append(update)
        self._new_update.set()
        return update

    def results(self, method: str) -> list[Any]:
        return [c.result for c in self.calls if c.method == method]

    def of(self, method: str) -> list[dict]:
        return [c.params for c in self.calls if c.method == method]

    def bot_calls(self) -> list[Call]:
        """Everything except the polling/bootstrapping noise."""
        return [c for c in self.calls if c.method not in ("getUpdates", "getMe")]

    async def wait_for(
        self,
        method: str,
        count: int = 1,
        where: Callable[[dict], bool] | None = None,
        timeout: float = 5.0,
    ) -> list[dict]:
        deadline = time.monotonic() + timeout
        while True:
            found = [p for p in self.of(method) if where is None or where(p)]
            if len(found) >= count:
                return found
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"timed out waiting for {count}× {method}; calls so far: "
                    f"{[(c.method, c.params) for c in self.bot_calls()]}"
                )
            await asyncio.sleep(0.01)

    async def settle(self, quiet: float = 0.3) -> None:
        """Wait until the bot stops making (non-polling) calls."""
        last = -1
        while True:
            n = len(self.bot_calls())
            if n == last:
                return
            last = n
            await asyncio.sleep(quiet)

    # --- server ------------------------------------------------------------

    def _message(self, chat_id: Any, **extra: Any) -> dict:
        return {
            "message_id": next(self._message_ids),
            "date": int(time.time()),
            "chat": {"id": int(chat_id), "type": "private"},
            "from": BOT_USER,
            **extra,
        }

    async def _reply(self, method: str, params: dict) -> Any:
        if method == "getMe":
            return {**BOT_USER, **GET_ME_EXTRA}
        if method == "getUpdates":
            offset = int(params.get("offset") or 0)
            wait = min(float(params.get("timeout") or 0), 0.5)
            deadline = time.monotonic() + wait
            while True:
                pending = [u for u in self.updates if u["update_id"] >= offset]
                if pending or time.monotonic() >= deadline:
                    return pending
                self._new_update.clear()
                try:
                    await asyncio.wait_for(
                        self._new_update.wait(), deadline - time.monotonic()
                    )
                except asyncio.TimeoutError:
                    pass
        if method == "getFile":
            file_id = params["file_id"]
            return {
                "file_id": file_id,
                "file_unique_id": f"u-{file_id}",
                "file_size": len(self.files.get(file_id, b"")),
                "file_path": f"documents/{file_id}.bin",
            }
        if method in ("sendMessage", "editMessageText"):
            return self._message(params["chat_id"], text=params.get("text"))
        if method in ("sendPhoto", "sendVideo", "sendAnimation"):
            return self._message(params["chat_id"], caption=params.get("caption"))
        if method == "copyMessage":
            return {"message_id": next(self._message_ids)}
        if method == "editMessageCaption":
            return self._message(params["chat_id"], caption=params.get("caption"))
        # answerCallbackQuery, editMessageReplyMarkup, deleteWebhook, close…
        return True

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        @app.api_route("/bot{token}/{method}", methods=["GET", "POST"])
        async def api(token: str, method: str, request: Request):
            if token != BOT_TOKEN:
                return JSONResponse(
                    {"ok": False, "error_code": 401, "description": "Unauthorized"},
                    status_code=401,
                )
            params: dict[str, Any] = dict(request.query_params)
            ctype = request.headers.get("content-type", "")
            if "application/json" in ctype:
                body = await request.body()
                if body:
                    params.update(json.loads(body))
            elif "form" in ctype:
                form = await request.form()
                for key, value in form.multi_items():
                    if isinstance(value, UploadFile):
                        params[key] = Upload(value.filename or "", await value.read())
                    else:
                        params[key] = value
            # "photo": "attach://f1" + a part named f1 is the same upload as
            # a part named "photo" — Telegram accepts both.
            for key, value in list(params.items()):
                if isinstance(value, str) and value.startswith("attach://"):
                    params[key] = params.pop(value.removeprefix("attach://"))
            params = {k: _normalize(v) for k, v in params.items()}
            # Field order and presence are compared by tests; drop nulls the
            # way Telegram ignores them.
            params = {k: v for k, v in params.items() if v is not None}
            call = Call(method, params)
            self.calls.append(call)

            fail = self.failures.get(method)
            error = fail(params) if fail else None
            if error is not None:
                code, description = error
                return JSONResponse(
                    {"ok": False, "error_code": code, "description": description},
                    status_code=code,
                )
            call.result = await self._reply(method, params)
            return {"ok": True, "result": call.result}

        @app.get("/file/bot{token}/{path:path}")
        async def file(token: str, path: str):
            file_id = path.rsplit("/", 1)[-1].removesuffix(".bin")
            if token != BOT_TOKEN or file_id not in self.files:
                return Response(status_code=404)
            delay = self.file_delay.get(file_id)
            if delay:
                await asyncio.sleep(delay)
            return Response(self.files[file_id], media_type="application/octet-stream")

        return app


# --- update builders ---------------------------------------------------------

_msg_ids = itertools.count(1)


def user(uid: int, username: str | None = None, first: str = "Jan",
         last: str | None = None) -> dict:
    u = {"id": uid, "is_bot": False, "first_name": first}
    if username:
        u["username"] = username
    if last:
        u["last_name"] = last
    return u


def message(sender: dict, **fields: Any) -> dict:
    return {
        "message": {
            "message_id": next(_msg_ids),
            "date": int(time.time()),
            "chat": {"id": sender["id"], "type": "private"},
            "from": sender,
            **fields,
        }
    }


def text(sender: dict, body: str, entities: list[dict] | None = None) -> dict:
    fields: dict[str, Any] = {"text": body}
    if entities is not None:
        fields["entities"] = entities
    elif body.startswith("/"):
        cmd = body.split()[0]
        fields["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(cmd)}
        ]
    return message(sender, **fields)


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def url_entity(body: str, url: str) -> dict:
    start = body.index(url)
    return {
        "type": "url",
        "offset": utf16_len(body[:start]),
        "length": utf16_len(url),
    }


STICKER = {"file_id": "st", "file_unique_id": "stu", "type": "regular",
           "width": 512, "height": 512, "is_animated": False, "is_video": False}


def photo(sender: dict, file_id: str, caption: str | None = None) -> dict:
    fields: dict[str, Any] = {
        "photo": [
            {"file_id": f"{file_id}-small", "file_unique_id": "s", "width": 90, "height": 90},
            {"file_id": file_id, "file_unique_id": "b", "width": 800, "height": 600},
        ]
    }
    if caption is not None:
        fields["caption"] = caption
    return message(sender, **fields)


def document(sender: dict, file_id: str, mime: str, name: str | None = None,
             caption: str | None = None) -> dict:
    doc: dict[str, Any] = {"file_id": file_id, "file_unique_id": "d", "mime_type": mime}
    if name:
        doc["file_name"] = name
    fields: dict[str, Any] = {"document": doc}
    if caption is not None:
        fields["caption"] = caption
    return message(sender, **fields)


def callback(sender: dict, data: str, msg_text: str = "🔑 Access request",
             chat_id: int | None = None, message_id: int = 77) -> dict:
    return {
        "callback_query": {
            "id": f"cb-{next(_msg_ids)}",
            "from": sender,
            "chat_instance": "ci",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": int(time.time()),
                "chat": {"id": chat_id or sender["id"], "type": "private"},
                "from": BOT_USER,
                "text": msg_text,
            },
        }
    }
