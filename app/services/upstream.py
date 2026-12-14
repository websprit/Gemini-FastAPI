"""Compatibility hooks for the pinned upstream. Covered by test_upstream_patches."""

import importlib
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import gemini_webapi.client as webapi_client
from curl_cffi.requests import Response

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
