import asyncio
from collections import deque

from fastapi import HTTPException
from loguru import logger

from app.utils import g_config
from app.utils.singleton import Singleton

from . import access, control
from .client import GeminiClientWrapper

lock = asyncio.Lock()


class GeminiClientPool(metaclass=Singleton):
    """Pool of GeminiClient instances identified by unique ids."""

    def __init__(self) -> None:
        self.clients = [
            GeminiClientWrapper(client_id=c.id, **c.model_dump(exclude={"id"}))
            for c in g_config.gemini.clients
            if c.id not in control.state.disabled
        ]
        self.changing: set[str] = set()
        self._id_map = {client.id: client for client in self.clients}
        self._round_robin = deque(self.clients)

    @staticmethod
    async def _start(client: GeminiClientWrapper) -> bool:
        """Initialize a client; False if that failed, which `client.init` has logged."""
        try:
            await client.init()
            return True
        except Exception:
            return False

    async def init(self) -> None:
        for client in tuple(self.clients):
            if not client.running() and self._id_map.get(client.id) is client:
                async with lock:
                    if self._id_map.get(client.id) is client:
                        await self._start(client)

    def replace(self, client_id: str, replacement: GeminiClientWrapper | None):
        self.clients = [c for c in self.clients if c.id != client_id]
        if replacement:
            self.clients.append(replacement)
        self._id_map = {c.id: c for c in self.clients}
        self._round_robin = deque(self.clients)

    async def acquire(
        self, client_id: str | None = None, require_account: bool = False
    ) -> GeminiClientWrapper:
        if client_id:
            if client_id not in self._id_map:
                raise ValueError("Client not available")
            candidates = [self._id_map[client_id]]
        else:
            candidates = sorted(
                (c for c in self._round_robin if c.has_account or not require_account),
                key=lambda c: (not c.has_account, access.busy[c.id]),
            )
            self._round_robin.rotate(-1)
        full = False
        for client in candidates:
            if (
                client.id in getattr(self, "changing", ())
                or self._id_map.get(client.id) is not client
            ):
                continue
            if not access.reserve(client.id):
                if client_id:
                    raise RuntimeError("Selected account is busy")
                full = True
                continue
            if await self._ensure_client_ready(client):
                scope = access.current.get()
                if (
                    scope is None
                    or not scope.model
                    or any(
                        m.model_name == scope.model and m.is_available
                        for m in client.list_models() or []
                    )
                ):
                    return client
            access.release(client.id)
        if full:
            access.rejected += 1
            raise HTTPException(429, "All eligible accounts are busy")
        raise RuntimeError("No available Gemini account")

    async def _ensure_client_ready(self, client: GeminiClientWrapper) -> bool:
        """Make sure the client is running, attempting a restart if needed."""
        if client.signed_out():
            # Under the lock `init` holds, so a restart another request has started is waited for,
            # not closed under it. The restart signs in again with the client's latest cookies,
            # and fails while Google rejects them: the client is not used as a guest meanwhile.
            async with client._lock:
                if client.signed_out():
                    logger.error(
                        f"Google no longer accepts the cookies of Gemini client {client.id}; "
                        "restarting it."
                    )
                    await client.close()
        if client.running():
            return True
        # The library's `init` holds a lock, and returns early when the client is already running.
        if await self._start(client):
            logger.info(f"Restarted Gemini client {client.id} after it stopped.")
            return True
        return False

    async def close(self) -> None:
        logger.info(f"Closing {len(self.clients)} Gemini clients...")
        await asyncio.gather(
            *(client.close() for client in self.clients if client.running()),
            return_exceptions=True,
        )
        logger.info("All Gemini clients closed.")

    def status(self) -> dict[str, bool]:
        result = {client.id: client.is_healthy() for client in self.clients}
        for name, enabled in control.state.accounts.items():
            if enabled:
                result.setdefault(name, False)
        return result

    async def delete_unused_gems(self) -> None:
        """Run the managed-gem cleanup on every account; one failing does not stop the rest."""
        for client in self.clients:
            try:
                if await self._ensure_client_ready(client):
                    await client.delete_unused_gems()
            except Exception as e:
                logger.warning(f"Managed gem cleanup failed for client {client.id}: {e}")

    async def delete_chat(self, client_id: str, cid: str) -> bool:
        """Delete a chat from its client's Google account. False means try again later; True
        that it is settled: deleted, or already absent."""
        client = self._id_map.get(client_id)
        if not client:
            logger.warning(
                f"Cannot delete chat {cid}: client {client_id} not found in pool. "
                "Keeping pending deletion."
            )
            return False
        if client.is_guest() or client.id in self.changing:
            logger.warning(
                f"Cannot delete remote chat {cid}: client {client_id} is signed out or a guest"
            )
            return False
        try:
            if not await self._ensure_client_ready(client):
                logger.warning(
                    f"Cannot delete chat {cid}: client {client_id} is stopped and could not be restarted"
                )
                return False
            await client.delete_chat(cid)
            logger.info(f"Deleted remote chat {cid} on Google for client {client_id}")
            return True
        except Exception as e:
            logger.warning(f"Failed to delete remote chat {cid} for client {client_id}: {e}")
            return False
