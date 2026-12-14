import asyncio
import mimetypes
import os
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from filelock import FileLock
from loguru import logger

from .server import admin
from .server.chat import router as chat_router
from .server.files import router as files_router
from .server.gemini import router as gemini_router
from .server.health import router as health_router
from .server.media import cleanup_expired_media
from .server.media import router as media_router
from .server.middleware import (
    AdmissionMiddleware,
    GoogleClientsOnV1Middleware,
    RequestBodyLimitMiddleware,
    add_exception_handlers,
)
from .services import GeminiClientPool, LMDBConversationStore, accounts, control, uploads
from .utils import g_config
from .utils.config import ChatMode, GeminiGemPolicyMode

# Canonical audio MIME types: Python's platform mapping yields legacy "x-"
# types (audio/x-wav, audio/x-aac, audio/x-flac) that Google's upload
# endpoint does not classify as audio, so the attached file never reaches
# the model as an audible attachment. Registered at import time.
for _ext, _mime in (
    (".wav", "audio/wav"),
    (".aac", "audio/aac"),
    (".flac", "audio/flac"),
    (".m4a", "audio/mp4"),
):
    mimetypes.add_type(_mime, _ext)

RETENTION_CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60


def _get_cleanup_interval() -> int:
    """Seconds between cleanup passes: 6 hours, or half of `auto_delete_ttl` (at least a minute)
    when chats are deleted after that long."""
    interval = RETENTION_CLEANUP_INTERVAL_SECONDS
    if g_config.gemini.chat_mode == ChatMode.AUTO_DELETE:
        interval = min(interval, max(60, g_config.gemini.auto_delete_ttl // 2))
    return interval


async def _run_retention_cleanup(wakeup: asyncio.Event | None = None) -> None:
    """Enforce local retention, remote chat deletion, media expiry and managed-gem cleanup, at
    startup and then periodically, until cancelled."""
    wakeup = wakeup or asyncio.Event()
    store = LMDBConversationStore()
    pool = GeminiClientPool()
    gems = g_config.gemini.gems
    gem_cleanup = gems.policy != GeminiGemPolicyMode.OFF and gems.cleanup.enabled
    next_gem_cleanup = 0.0
    interval = _get_cleanup_interval()
    logger.info(
        f"Starting LMDB retention cleanup task (retention={g_config.storage.retention_days} day(s), "
        f"auto_delete_ttl={g_config.gemini.auto_delete_ttl}s, interval={interval}s)."
    )

    while True:
        try:
            await asyncio.to_thread(uploads.cleanup)
        except Exception:
            logger.error("Could not clean up expired uploads")
        try:
            _, to_delete = await asyncio.to_thread(store.cleanup_expired)
            for client_id, cid in to_delete:
                if await pool.delete_chat(client_id, cid):
                    store.remove_pending_deletion(cid)
                else:
                    store.record_pending_deletion_failure(cid)
                await asyncio.sleep(0.1)

            if g_config.gemini.chat_mode == ChatMode.AUTO_DELETE:
                await asyncio.to_thread(cleanup_expired_media, g_config.gemini.auto_delete_ttl)
            else:
                await asyncio.to_thread(
                    cleanup_expired_media, g_config.storage.retention_days * 24 * 60 * 60
                )
        except Exception:
            logger.exception("LMDB retention cleanup task failed.")

        if gem_cleanup and time.monotonic() >= next_gem_cleanup:
            # On its own clock: in auto_delete mode this loop can come round every minute.
            next_gem_cleanup = time.monotonic() + RETENTION_CLEANUP_INTERVAL_SECONDS
            await pool.delete_unused_gems()

        with suppress(TimeoutError):
            await asyncio.wait_for(wakeup.wait(), timeout=_get_cleanup_interval())
        wakeup.clear()


@asynccontextmanager
async def lifespan(app: FastAPI):
    root = Path(g_config.storage.path)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Counters, leases and the maintenance loops have one owner.
    with FileLock(str(root / ".worker.lock"), timeout=0):
        control.bootstrap()
        cache = Path(
            os.environ.setdefault("GEMINI_COOKIE_PATH", str(control.directory() / "cache"))
        )
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        if set(accounts.configured()) & control.state.accounts.keys():
            raise RuntimeError("Duplicate configured and managed account IDs")
        if g_config.gemini.gems.policy != GeminiGemPolicyMode.OFF:
            logger.warning(
                "Gem support depends on the upstream account. Disable it if unavailable."
            )
        pool = GeminiClientPool()
        store = LMDBConversationStore()
        store.prune_stale_indexes()
        app.state.cleanup = asyncio.Event()
        tasks = [
            asyncio.create_task(pool.init()),
            asyncio.create_task(accounts.watch()),
            asyncio.create_task(_run_retention_cleanup(app.state.cleanup)),
        ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await pool.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Gemini API Server",
        description="OpenAI-compatible API for Gemini Web",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Order matters: the last middleware added is the outermost, so the body limit has to be
    # registered first for its 413 to still pass back out through CORS, and before the `/v1`
    # routing for the 413 to be in the envelope of the API that was called.
    app.add_middleware(admin.AdminGuard)
    app.add_middleware(AdmissionMiddleware)
    app.add_middleware(
        RequestBodyLimitMiddleware, max_body_bytes=g_config.server.max_request_body_bytes
    )
    app.add_middleware(GoogleClientsOnV1Middleware)
    if (cors := g_config.cors).enabled:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors.allow_origins,
            allow_credentials=cors.allow_credentials,
            allow_methods=cors.allow_methods,
            allow_headers=cors.allow_headers,
        )
    add_exception_handlers(app)

    app.include_router(admin.pages)
    app.include_router(admin.router)
    app.include_router(health_router, tags=["Health"])
    app.include_router(chat_router, tags=["Chat"])
    app.include_router(files_router, tags=["Files"])
    app.include_router(media_router, tags=["Media"])
    app.include_router(gemini_router, tags=["Gemini"])

    return app
