"""Compatibility hooks for the pinned upstream. Covered by test_upstream_patches."""

import importlib
import io
import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import gemini_webapi.client as webapi_client
from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession, Response
from gemini_webapi.constants import Endpoint, Headers

# gemini-webapi 2.1.1 removes the link Google leaves where generated media goes only up to its
# first number, so ".../image_generation_content/0_974" left "_974" in the reply. This pattern
# takes the whole link; it can go once the library's own does.
webapi_client.ARTIFACTS_RE = re.compile(r"https?://googleusercontent\.com/(?:\w+/)+\d+(?:_\d+)*\n*")

# Since about 2026-11-19 Google sends cookies it no longer accepts to its sign-in page, which
# carries the same init values as Gemini, so gemini-webapi 2.1.1 takes it for a signed-in session.
# Read as a failed attempt, it lets the library try the next cookie source: the configured
# cookies after a stale cache. HanaokaYuzu/Gemini-API#382 does the same; this goes with it.
_token_module = vars(importlib.import_module("gemini_webapi.utils.get_access_token"))
_extract_init_values = _token_module["_extract_payload"]


def _gemini_init_values(response: Response):
    if urlparse(str(response.url)).hostname != "gemini.google.com":
        return None
    return _extract_init_values(response)


_token_module["_extract_payload"] = _gemini_init_values

# Without a __Secure-1PSID, gemini-webapi 2.1.1 signs in with the most recently cached cookies,
# which belong to whichever account was cached last. A client configured without cookies is a
# guest, so that lookup finds nothing.
_token_module["_get_cookie_cache_dir"] = lambda: Path(os.devnull)

# The pinned client gathers uploads concurrently and calls Path.read_bytes() for
# every one. Let libcurl read paths on demand instead of buffering entire videos.
_upload_in_memory = webapi_client.upload_file


async def upload_file(
    file: str | Path | bytes | io.BytesIO,
    client: AsyncSession,
    push_id: str,
    filename: str | None = None,
    verbose: bool = False,
) -> str:
    if not isinstance(file, str | Path):
        return await _upload_in_memory(file, client, push_id, filename, verbose)
    path = Path(file)
    name = filename or path.name
    part = CurlMime()
    try:
        part.addpart(
            name="file",
            filename=name,
            local_path=path,
            content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        )
        response = await client.post(
            url=Endpoint.UPLOAD,
            headers={**Headers.REFERER.value, **Headers.UPLOAD.value, "Push-ID": push_id},
            multipart=part,
            allow_redirects=True,
        )
        response.raise_for_status()
        return response.text
    finally:
        part.close()


webapi_client.__dict__["upload_file"] = upload_file
