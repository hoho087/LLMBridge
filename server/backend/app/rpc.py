"""JSON-RPC 2.0 (https://www.jsonrpc.org/specification) over a WebRTC DataChannel.

- Requests carry an `id`; the response echoes it.
- Notifications have no `id` and get no response. The server uses them for streaming
  (chat.delta, chat.done, documents.status, ...).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Protocol

log = logging.getLogger(__name__)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
# Implementation-defined server errors (-32000 .. -32099)
NOT_FOUND = -32004
CONFLICT = -32009
UNAVAILABLE = -32010
RESPONSE_TOO_LARGE = -32011

# One JSON-RPC message must fit in one DataChannel message. Browsers and libwebrtc commonly
# negotiate a maximum of 256 KiB; stay a little below it.
MAX_MESSAGE_BYTES = 255 * 1024


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_obj(self) -> dict:
        err: dict = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class Session(Protocol):
    """What an RPC handler may use from the connection that called it."""

    device_id: str

    @property
    def is_open(self) -> bool: ...

    def notify(self, method: str, params: dict) -> None: ...


Handler = Callable[[Session, dict], Awaitable[Any]]


def param(params: dict, name: str, kind: type | tuple[type, ...], *, required: bool = True, default: Any = None) -> Any:
    """Fetch and type-check one parameter, raising INVALID_PARAMS on mismatch."""
    if name not in params or params[name] is None:
        if required:
            raise RpcError(INVALID_PARAMS, f"missing parameter '{name}'")
        return default
    value = params[name]
    # bool is a subclass of int; do not accept true/false where a number is expected.
    if isinstance(value, bool) and kind in (int, float, (int, float)):
        raise RpcError(INVALID_PARAMS, f"parameter '{name}' has the wrong type")
    if not isinstance(value, kind):
        raise RpcError(INVALID_PARAMS, f"parameter '{name}' has the wrong type")
    return value


class Dispatcher:
    def __init__(self) -> None:
        self._methods: dict[str, Handler] = {}

    def register(self, name: str, handler: Handler) -> None:
        if name in self._methods:
            raise ValueError(f"duplicate RPC method {name}")
        self._methods[name] = handler

    @property
    def method_names(self) -> list[str]:
        return sorted(self._methods)

    async def handle(self, session: Session, raw: str) -> str | None:
        """Process one incoming DataChannel message; return the response text, if any."""
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return _dump(_error(None, RpcError(PARSE_ERROR, "parse error")))

        if isinstance(message, list):
            if not message:
                return _dump(_error(None, RpcError(INVALID_REQUEST, "empty batch")))
            responses = [r for r in [await self._handle_one(session, m) for m in message] if r is not None]
            if not responses:
                return None
            responses = [self._bounded(r) for r in responses]
            text = _dump(responses)
            if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
                return _dump([_error(r.get("id"), _too_large()) for r in responses])
            return text

        response = await self._handle_one(session, message)
        if response is None:
            return None
        return _dump(self._bounded(response))

    @staticmethod
    def _bounded(response: dict) -> dict:
        """Replace a response that would not fit in one DataChannel message with an error."""
        if len(_dump(response).encode("utf-8")) > MAX_MESSAGE_BYTES:
            log.error("RPC response id=%s exceeds %d bytes; replaced with an error", response.get("id"), MAX_MESSAGE_BYTES)
            return _error(response.get("id"), _too_large())
        return response

    async def _handle_one(self, session: Session, message: Any) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(message.get("id") if isinstance(message, dict) else None,
                          RpcError(INVALID_REQUEST, "invalid request"))

        is_notification = "id" not in message
        request_id = message.get("id")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return None if is_notification else _error(request_id, RpcError(INVALID_PARAMS, "params must be an object"))

        handler = self._methods.get(message["method"])
        if handler is None:
            return None if is_notification else _error(request_id, RpcError(METHOD_NOT_FOUND, "method not found"))

        try:
            result = await handler(session, params)
        except RpcError as exc:
            return None if is_notification else _error(request_id, exc)
        except Exception:
            log.exception("RPC %s failed", message["method"])
            return None if is_notification else _error(request_id, RpcError(INTERNAL_ERROR, "internal error"))

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _too_large() -> RpcError:
    return RpcError(RESPONSE_TOO_LARGE, "response too large for one message; request a smaller page")


def notification(method: str, params: dict) -> str:
    return _dump({"jsonrpc": "2.0", "method": method, "params": params})


def _error(request_id: Any, exc: RpcError) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": exc.to_obj()}


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
