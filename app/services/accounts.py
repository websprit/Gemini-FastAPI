"""Reload only explicitly enrolled, server-provisioned account files."""

import asyncio
import os
import re
import stat
from contextlib import suppress

from loguru import logger

from app.utils import g_config
from app.utils.config import GeminiClientSettings

from . import access, control
from .client import GeminiClientWrapper
from .pool import GeminiClientPool
from .pool import lock as lock

statuses: dict[str, str] = {}
versions: dict[str, str] = {}
MAX_CREDENTIAL_BYTES = 65536


def configured():
    return {c.id: c for c in g_config.gemini.clients}


def valid_account_id(name: str) -> bool:
    return (
        len(name) <= control.ACCOUNT_MAX_LENGTH
        and re.fullmatch(control.ACCOUNT_PATTERN, name) is not None
    )


def available_files() -> list[str]:
    folder = control.directory() / "accounts"
    excluded = set(configured()) | set(control.state.accounts)
    return sorted(
        p.stem
        for p in folder.glob("*.cookie")
        if p.stem not in excluded
        and valid_account_id(p.stem)
        and not p.is_symlink()
        and p.is_file()
    )[:64]


def read_account(name: str) -> GeminiClientSettings:
    if not valid_account_id(name):
        raise ValueError("Invalid account ID")
    path = control.directory() / "accounts" / f"{name}.cookie"
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or (os.name == "posix" and info.st_mode & 0o077)
        or info.st_size > MAX_CREDENTIAL_BYTES
    ):
        raise ValueError("Expected a private regular file")
    with path.open("rb") as f:
        value = f.read(MAX_CREDENTIAL_BYTES + 1)
    if len(value) > MAX_CREDENTIAL_BYTES:
        raise ValueError("Account file too large")
    return GeminiClientSettings(id=name, cookies=value.decode().strip())


async def _connect(pool: GeminiClientPool, cfg: GeminiClientSettings) -> GeminiClientWrapper | None:
    candidate = None
    ready = False
    try:
        candidate = GeminiClientWrapper(client_id=cfg.id, **cfg.model_dump(exclude={"id"}))
        async with asyncio.timeout(45):
            ready = await pool._start(candidate) and candidate.is_healthy()
        return candidate if ready else None
    except Exception:
        # Upstream errors may include credentials. Do not forward or log their text.
        return None
    finally:
        if candidate is not None and not ready:
            with suppress(Exception):
                await candidate.close()


async def provision(name: str, data: bytes, *, replace: bool) -> str:
    """Validate a manually supplied credential before touching the active file or client."""
    if not valid_account_id(name) or len(data) > MAX_CREDENTIAL_BYTES:
        raise ValueError("Invalid credential")
    value = data.decode("utf-8-sig").strip()
    if not value.isascii() or not value.isprintable() or value.lower().startswith("cookie:"):
        raise ValueError("Expected a single header value")
    cfg = GeminiClientSettings(id=name, cookies=value)
    if lock.locked():
        return "busy"
    async with lock:
        if name in configured() or name not in control.state.accounts:
            return "unknown"
        if not control.state.accounts[name]:
            return "disabled"
        if access.busy[name]:
            return "busy"
        path = control.directory() / "accounts" / f"{name}.cookie"
        if path.parent.is_symlink() or path.is_symlink():
            raise OSError("Unsafe credential path")
        if not replace and path.exists():
            raise FileExistsError
        pool = GeminiClientPool()
        old = pool._id_map.get(name)
        pool.changing.add(name)
        try:
            candidate = await _connect(pool, cfg)
            if candidate is None:
                return "failed"
            try:
                await asyncio.to_thread(
                    control.write_private, path, value.encode(), replace=replace
                )
            except BaseException:
                with suppress(Exception):
                    await candidate.close()
                raise
            pool.replace(name, candidate)
            versions[name] = access.digest(value)
            statuses[name] = "ready"
            if old:
                with suppress(Exception):
                    await old.close()
            return "ready"
        finally:
            pool.changing.discard(name)


async def sync(name: str, force: bool = False) -> str:
    async with lock:
        pool = GeminiClientPool()
        base = configured()
        if name not in base and name not in control.state.accounts:
            return "unknown"
        enabled = (
            name not in control.state.disabled if name in base else control.state.accounts[name]
        )
        old = pool._id_map.get(name)
        new = None
        result = "disabled"
        version = None
        cfg = None
        if enabled:
            try:
                cfg = base.get(name) or await asyncio.to_thread(read_account, name)
                version = access.digest(cfg.cookies or "")
                if not force and old and old.is_healthy() and version == versions.get(name):
                    return statuses.get(name, "ready")
                result = "ready"
            except FileNotFoundError:
                result = "missing"
            except (OSError, ValueError):
                result = "invalid"
        if access.busy[name]:
            statuses[name] = "waiting"
            return "waiting"
        pool.changing.add(name)
        statuses[name] = "checking"
        try:
            if cfg is not None:
                new = await _connect(pool, cfg)
                if new is None:
                    result = "failed"
            pool.replace(name, new)
            if old:
                await old.close()
            if version and new:
                versions[name] = version
            else:
                versions.pop(name, None)
            statuses[name] = result
            return result
        finally:
            pool.changing.discard(name)


async def watch():
    while True:
        for name, enabled in tuple(control.state.accounts.items()):
            if enabled:
                try:
                    await sync(name)
                except Exception:
                    logger.error("Account reload failed")
        await asyncio.sleep(30)
