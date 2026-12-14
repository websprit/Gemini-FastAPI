"""Private immutable attachments. The API key fingerprint selects the storage namespace."""

import json
import mimetypes
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException

from app.services import access
from app.utils import g_config

MB = 1_000_000
_FILE_ID = re.compile(r"file-[0-9a-f]{32}")
_OWNER = re.compile(r"[0-9a-f]{64}")
_store_lock = threading.Lock()


def root() -> Path:
    path = Path(g_config.storage.path) / "uploads"
    if path.is_symlink():
        raise HTTPException(500, "Invalid upload directory")
    return path


def owner_dir() -> Path:
    scope = access.current.get()
    if scope is None or not _OWNER.fullmatch(scope.owner):
        raise HTTPException(401, "Missing API key")
    path = root() / scope.owner
    if path.is_symlink():
        raise HTTPException(500, "Invalid upload directory")
    return path


def require_space(directory: Path, size: int) -> None:
    if shutil.disk_usage(directory).free < size + 1024**3:
        raise HTTPException(507, "Insufficient free disk space")


def byte_limit(video: bool) -> int:
    limits = g_config.server
    return MB * min(
        limits.upload_total_mb, limits.upload_video_mb if video else limits.upload_file_mb
    )


def video_header(prefix: bytes) -> bool:
    """Recognize common video containers even for links without extensions."""
    return (
        (
            prefix[4:8] in (b"ftyp", b"moov", b"mdat", b"wide")
            and prefix[8:12] not in (b"heic", b"avif", b"mif1", b"M4A ")
        )
        or prefix.startswith((b"\x1aE\xdf\xa3", b"FLV", b"\x00\x00\x01\xba", b"\x30\x26\xb2\x75"))
        or (prefix.startswith(b"RIFF") and prefix[8:12] == b"AVI ")
        or (len(prefix) >= 189 and prefix[0] == prefix[188] == 0x47)
    )


def file_limit(name: str, prefix: bytes) -> int:
    media_type = mimetypes.guess_type(name)[0] or ""
    return byte_limit(media_type.startswith("video/") and video_header(prefix))


def check_size(name: str, size: int, prefix: bytes) -> None:
    limit = file_limit(name, prefix)
    if size > limit:
        raise HTTPException(413, f"Attachment exceeds {limit} bytes")


def check_path(path: Path) -> int:
    size = path.stat().st_size
    with path.open("rb") as handle:
        check_size(path.name, size, handle.read(256))
    return size


def _metadata(folder: Path) -> dict:
    return json.loads((folder / "metadata.json").read_bytes())


def _folders(owner: Path):
    for folder in owner.glob("file-*"):
        if _FILE_ID.fullmatch(folder.name) and not folder.is_symlink() and folder.is_dir():
            yield folder


def _sweep() -> tuple[int, int]:
    now = time.time()
    size = count = 0
    for owner in root().glob("*"):
        if not _OWNER.fullmatch(owner.name) or owner.is_symlink() or not owner.is_dir():
            continue
        for folder in _folders(owner):
            info = _metadata(folder)
            if info["expires_at"] <= now:
                shutil.rmtree(folder)
            else:
                size += info["bytes"]
                count += 1
        for pending in owner.glob(".pending-*"):
            if (
                pending.is_dir()
                and not pending.is_symlink()
                and pending.stat().st_mtime < now - 86400
            ):
                shutil.rmtree(pending)
    return size, count


def cleanup() -> None:
    with _store_lock:
        _sweep()


def save(source: BinaryIO, filename: str, purpose: str, size: int) -> dict:
    name = filename.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", "..") or not name.isprintable() or len(name.encode()) > 240:
        raise HTTPException(400, "Invalid filename")
    if size <= 0:
        raise HTTPException(400, "Empty file")
    check_size(name, size, source.read(256))
    source.seek(0)
    owner = owner_dir()
    root().mkdir(mode=0o700, parents=True, exist_ok=True)
    owner.mkdir(mode=0o700, exist_ok=True)
    with _store_lock:
        used, count = _sweep()
        if count >= 10000 or used + size > g_config.storage.upload_store_bytes:
            raise HTTPException(507, "File storage full. Delete unused files and retry.")
        require_space(owner, size)
        file_id = "file-" + uuid.uuid4().hex
        now = int(time.time())
        info = {
            "id": file_id,
            "object": "file",
            "bytes": size,
            "created_at": now,
            "expires_at": now + g_config.storage.upload_ttl_hours * 3600,
            "filename": name,
            "purpose": purpose,
            "status": "processed",
        }
        pending = Path(tempfile.mkdtemp(prefix=".pending-", dir=owner))
        try:
            (pending / "data").mkdir(mode=0o700)
            with (pending / "data" / name).open("xb") as output:
                (pending / "data" / name).chmod(0o600)
                shutil.copyfileobj(source, output, length=1024**2)
                if output.tell() != size:
                    raise HTTPException(400, "Incomplete file")
            (pending / "metadata.json").write_text(json.dumps(info))
            pending.rename(owner / file_id)
        finally:
            if pending.exists():
                shutil.rmtree(pending)
    return info


def lookup(file_id: str) -> tuple[dict, Path]:
    missing = HTTPException(404, "File not found or expired")
    if not _FILE_ID.fullmatch(file_id):
        raise missing
    folder = owner_dir() / file_id
    try:
        if folder.is_symlink():
            raise missing
        info = _metadata(folder)
        name = info["filename"]
        if info["expires_at"] <= time.time() or Path(name).name != name:
            raise missing
        path = folder / "data" / name
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise missing
    except FileNotFoundError:
        raise missing from None
    return info, path


def list_files(purpose: str | None, limit: int, order: str, after: str | None) -> dict:
    items = []
    for folder in _folders(owner_dir()):
        try:
            info = _metadata(folder)
        except FileNotFoundError:
            continue
        if info["expires_at"] > time.time() and (not purpose or info["purpose"] == purpose):
            items.append(info)
    items.sort(key=lambda i: (i["created_at"], i["id"]), reverse=order == "desc")
    if after:
        for index, item in enumerate(items):
            if item["id"] == after:
                items = items[index + 1 :]
                break
        else:
            raise HTTPException(404, "Unknown cursor")
    page = items[:limit]
    return {
        "object": "list",
        "data": page,
        "has_more": len(items) > limit,
        "first_id": page[0]["id"] if page else None,
        "last_id": page[-1]["id"] if page else None,
    }


def delete(file_id: str) -> dict:
    with _store_lock:
        lookup(file_id)
        shutil.rmtree(owner_dir() / file_id)
    return {"id": file_id, "object": "file", "deleted": True}
