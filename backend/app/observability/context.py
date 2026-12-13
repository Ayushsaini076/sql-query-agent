"""Per-request correlation id, carried in a ContextVar so it follows async tasks and the
worker threads LangGraph runs synchronous nodes in (they copy the current context)."""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar, Token

REQUEST_ID_HEADER = "X-Request-ID"
# Client-supplied ids are accepted only if short and drawn from a safe alphabet, so an
# arbitrary header value can never end up in logs or span attributes.
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_request_id() -> str | None:
    return _request_id.get()


def set_request_id(request_id: str) -> Token:
    return _request_id.set(request_id)


def reset_request_id(token: Token) -> None:
    _request_id.reset(token)


def resolve_request_id(incoming: str | None) -> str:
    """The client's X-Request-ID if it is well-formed, otherwise a fresh UUID."""
    if incoming and _VALID_REQUEST_ID.match(incoming):
        return incoming
    return uuid.uuid4().hex
