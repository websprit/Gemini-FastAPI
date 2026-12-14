"""OpenAI-compatible private files for use in model inputs."""

import asyncio
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.server.middleware import verify_api_key
from app.services import uploads


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/v1/files", dependencies=[Depends(verify_api_key), Depends(private)])


class AttachmentParser(MultiPartParser):
    """Cut off oversize parts while streaming, before they fill the spool directory."""

    complete = False
    received = 0
    prefix = b""
    limit: int | None = None
    next_space_check = 1024**2

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        file = self._current_part.file
        if file is not None:
            self.received += end - start
            if self.limit is None:
                self.prefix += data[start : min(end, start + 256 - len(self.prefix))]
                if len(self.prefix) == 256:
                    self.limit = uploads.file_limit(file.filename or "", self.prefix)
            if self.limit is not None and self.received > self.limit:
                raise HTTPException(413, f"Attachment exceeds {self.limit} bytes")
            if self.received >= self.next_space_check:
                uploads.require_space(Path(tempfile.gettempdir()), 32 * uploads.MB)
                self.next_space_check = self.received + 32 * uploads.MB
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True


@router.post(
    "",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "purpose": {
                                "type": "string",
                                "default": "user_data",
                                "enum": ["user_data", "assistants", "vision"],
                            },
                        },
                    }
                }
            },
        }
    },
)
async def create_file(request: Request):
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(415, "Expected multipart/form-data")
    parser = AttachmentParser(
        request.headers, request.stream(), max_files=1, max_fields=1, max_part_size=4096
    )
    try:
        form = await parser.parse()
    except (MultiPartException, MultipartParseError, ValueError) as exc:
        raise HTTPException(
            400, "Invalid multipart form. Send one file and an optional purpose"
        ) from exc
    try:
        if not parser.complete:
            raise HTTPException(400, "Incomplete multipart form")
        file = form.get("file")
        purpose = form.get("purpose", "user_data")
        if not isinstance(file, UploadFile) or not file.filename:
            raise HTTPException(400, "A single file field is required")
        if (
            set(form) - {"file", "purpose"}
            or not isinstance(purpose, str)
            or purpose not in ("user_data", "assistants", "vision")
        ):
            raise HTTPException(400, "Use file and purpose (user_data, assistants or vision)")
        return await asyncio.to_thread(
            uploads.save, file.file, file.filename, purpose, file.size or 0
        )
    finally:
        await form.close()


@router.get("")
def list_files(
    purpose: str | None = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 10000,
    order: Literal["asc", "desc"] = "desc",
    after: str | None = None,
):
    return uploads.list_files(purpose, limit, order, after)


@router.get("/{file_id}")
def get_file(file_id: str):
    return uploads.lookup(file_id)[0]


@router.get("/{file_id}/content")
def download_file(file_id: str):
    info, path = uploads.lookup(file_id)
    return FileResponse(
        path,
        filename=info["filename"],
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/{file_id}")
def delete_file(file_id: str):
    return uploads.delete(file_id)
