"""Local bootstrap and atomic, allowlisted operator settings. No Google cookies in state."""

import os
import secrets
import tempfile
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.utils import g_config
from app.utils.config import ChatMode, GuestMode, UploadLimits

from . import access

SHORT_NAME = r"[A-Za-z0-9_-]{1,48}"
# Account IDs double as filenames. Support common ASCII email addresses, keeping
# path separators and empty dot-separated components out of the allowlist.
_LOCAL = r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
ACCOUNT_PATTERN = rf"^(?:{SHORT_NAME}|{_LOCAL}@{_LABEL}(?:\.{_LABEL})+)$"
ACCOUNT_MAX_LENGTH = 200
type Name = Annotated[str, Field(pattern=rf"^{SHORT_NAME}$")]
type AccountID = Annotated[str, Field(pattern=ACCOUNT_PATTERN, max_length=ACCOUNT_MAX_LENGTH)]


class Settings(UploadLimits):
    model_config = ConfigDict(extra="forbid")
    requests_per_minute: int = Field(ge=1, le=60000)
    max_concurrent: int = Field(ge=1, le=512)
    per_client: int = Field(ge=1, le=64)
    media_ttl: int = Field(ge=30, le=86400)
    chat_mode: ChatMode
    guest_mode: GuestMode
    auto_delete_ttl: int = Field(ge=60, le=31536000)
    retention_days: int = Field(ge=0, le=3650)
    extended_thinking: bool

    @classmethod
    def read(cls):
        return cls.model_validate(
            {
                k: getattr(group, k)
                for group in (g_config.server, g_config.storage, g_config.gemini)
                for k in cls.model_fields
                if hasattr(group, k)
            }
        )

    def apply(self):
        for group in (g_config.server, g_config.storage, g_config.gemini):
            for k in self.model_fields_set:
                if hasattr(group, k):
                    setattr(group, k, getattr(self, k))


def write_private(path: Path, data: bytes, *, replace: bool = True):
    """Publish a complete owner-only file, optionally refusing to overwrite."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            if replace:
                tmp.replace(path)
            else:
                os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class Control(BaseModel):
    settings: Settings | None = None
    keys: dict[str, Name] = Field(default_factory=dict, max_length=200)
    accounts: dict[AccountID, bool] = Field(default_factory=dict, max_length=64)
    disabled: set[str] = Field(default_factory=set)

    def save(self):
        global state
        write_private(directory() / "control.json", self.model_dump_json().encode())
        state = self
        self.apply()

    def apply(self):
        access.keys = self.keys.copy()
        if self.settings:
            self.settings.apply()


state = Control()
storage_key: bytes | None = None


def directory() -> Path:
    return Path(g_config.server.secrets_dir)


def _secret(name: str) -> str:
    path = directory() / name
    if not path.exists():
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(secrets.token_hex(32) + "\n")
    if path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o077):
        raise RuntimeError(f"Require private permissions (0600) for {name}")
    return path.read_text().strip()


def bootstrap():
    global state, storage_key
    server = g_config.server
    root = directory()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (
        root.is_symlink()
        or (root / "accounts").is_symlink()
        or (root / "control.json").is_symlink()
    ):
        raise RuntimeError("Use a dedicated credential directory")
    (root / "accounts").mkdir(exist_ok=True, mode=0o700)
    if server.host in {"127.0.0.1", "::1", "localhost"}:
        server.admin_key = server.admin_key or _secret("admin.key")
        server.api_key = server.api_key or _secret("api.key")
    if any(
        k and (not k.isascii() or not k.isprintable() or " " in k)
        for k in (server.api_key, server.admin_key)
    ):
        raise RuntimeError("Use printable ASCII keys without spaces")
    if not server.api_key or len(server.api_key) < 24:
        raise RuntimeError("Configure CONFIG_SERVER__API_KEY with at least 24 characters")
    if server.admin_key is not None and (
        len(server.admin_key) < 24 or server.admin_key == server.api_key
    ):
        raise RuntimeError("Use an independent admin key of at least 24 characters")
    storage_key = bytes.fromhex(_secret("storage.key"))
    if len(storage_key) != 32:
        raise RuntimeError("Invalid storage key")
    path = root / "control.json"
    state = Control.model_validate_json(path.read_bytes()) if path.exists() else Control()
    state.apply()
