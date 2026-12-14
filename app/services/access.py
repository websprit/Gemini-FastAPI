"""One event-loop worker owns admission counters and the live client registry."""

import hashlib
import hmac
import time
from collections import Counter, deque
from contextvars import ContextVar
from dataclasses import dataclass, field

from fastapi import HTTPException

from app.utils import g_config


@dataclass
class RequestScope:
    owner: str
    model: str | None = None
    held: set[str] = field(default_factory=set)
    fetched: int = 0
    attachments: int = 0


current: ContextVar[RequestScope | None] = ContextVar("request_scope", default=None)
busy: Counter[str] = Counter()
active = 0
accepted = 0
rejected = 0
keys: dict[str, str] = {}
windows: dict[str, deque[float]] = {}


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def identity(api_key: str | None) -> str:
    if not api_key:
        raise HTTPException(401, "Missing API key")
    fingerprint = digest(api_key)
    primary = g_config.server.api_key
    if (primary and hmac.compare_digest(digest(primary), fingerprint)) or fingerprint in keys:
        return fingerprint
    raise HTTPException(403, "Invalid API key")


def admit(owner: str) -> RequestScope:
    global active, accepted, rejected
    now = time.monotonic()
    window = windows.setdefault(owner, deque())
    while window and window[0] <= now - 60:
        window.popleft()
    if (
        active >= g_config.server.max_concurrent
        or len(window) >= g_config.server.requests_per_minute
    ):
        rejected += 1
        raise HTTPException(429, "Capacity exceeded. Try again later.")
    window.append(now)
    active += 1
    accepted += 1
    return RequestScope(owner)


def reserve(client_id: str) -> bool:
    scope = current.get()
    if scope is None or client_id in scope.held:
        return True
    if busy[client_id] >= g_config.server.per_client:
        return False
    busy[client_id] += 1
    scope.held.add(client_id)
    return True


def release(client_id: str) -> None:
    scope = current.get()
    if scope and client_id in scope.held:
        scope.held.remove(client_id)
        busy[client_id] -= 1
        if not busy[client_id]:
            del busy[client_id]


def finish(scope: RequestScope) -> None:
    global active
    for client_id in tuple(scope.held):
        release(client_id)
    active -= 1
