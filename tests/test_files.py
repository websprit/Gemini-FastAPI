"""Exercise multipart requests against isolated storage, with no upstream network."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import MODEL
from fastapi import HTTPException

from app.services import access, uploads, upstream
from app.utils import g_config

FILES = "/v1/files"
AUTH = {"Authorization": "Bearer test-key"}
OTHER = {"Authorization": "Bearer other-key"}


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(g_config.storage, "path", str(tmp_path / "lmdb"))
    monkeypatch.setattr(access, "keys", {access.digest("other-key"): "other"})


def upload(api, name="example.pdf", data=b"sample", **kwargs):
    return api.post(FILES, data={"purpose": "user_data"}, files={"file": (name, data)}, **kwargs)


def chat(api, *ids, headers=AUTH):
    return api.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "summarize"},
                        *({"type": "file", "file": {"file_id": fid}} for fid in ids),
                    ],
                }
            ],
        },
    )


def test_files_crud_and_key_isolation(api):
    assert api.http.post(FILES, files={"file": ("a", b"1")}).status_code == 401
    assert upload(api, data=b"").status_code == 400
    assert api.post(FILES, json={"file": "bad"}).status_code == 415
    response = upload(api, "../../example.pdf")
    assert response.status_code == 200, response.text
    info = response.json()
    fid = info["id"]
    assert fid.startswith("file-")
    assert info["filename"] == "example.pdf"
    assert info["bytes"] == 6
    assert info["expires_at"] - info["created_at"] == 48 * 3600
    assert "no-store" in response.headers["cache-control"]
    url = f"{FILES}/{fid}"
    assert api.get(url, headers=AUTH).json() == info
    assert api.get(url + "/content", headers=AUTH).content == b"sample"
    assert api.get(FILES, headers=OTHER).json()["data"] == []
    assert api.get(url, headers=OTHER).status_code == 404
    assert api.get(url + "/content", headers=OTHER).status_code == 404
    assert api.http.delete(url, headers=OTHER).status_code == 404
    assert chat(api, fid, headers=OTHER).status_code == 404
    assert not api.upstream.sent
    assert api.http.delete(url, headers=AUTH).json()["deleted"]
    assert api.get(url, headers=AUTH).status_code == 404
    assert chat(api, fid).status_code == 404


def test_files_listing_expiry_and_capacity(api, monkeypatch):
    monkeypatch.setattr(g_config.storage, "upload_store_bytes", 12)
    one = upload(api).json()
    two = upload(api).json()
    assert upload(api).status_code == 507
    page = api.get(FILES + "?limit=1", headers=AUTH).json()
    assert page["has_more"]
    tail = api.get(FILES + "?after=" + page["last_id"], headers=AUTH).json()
    assert not tail["has_more"]
    assert {page["first_id"], tail["first_id"]} == {one["id"], two["id"]}
    monkeypatch.setattr(uploads, "time", SimpleNamespace(time=lambda: two["expires_at"] + 1))
    assert api.get(FILES + "/" + one["id"], headers=AUTH).status_code == 404
    assert api.get(FILES, headers=AUTH).json()["data"] == []
    uploads.cleanup()
    assert not list(uploads.root().glob("*/*"))


@pytest.mark.parametrize("style", ["chat", "input_file", "input_image"])
def test_files_sent_to_model(api, style):
    info = upload(api, "image.png").json()
    fid = info["id"]
    if style == "chat":
        response = chat(api, fid)
    else:
        response = api.post(
            "/v1/responses",
            json={
                "model": MODEL,
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "summarize"},
                            {"type": style, "file_id": fid},
                        ],
                    }
                ],
            },
        )
    assert response.status_code == 200, response.text
    (path,) = api.upstream.sent[-1].files
    assert path.name == "image.png"
    assert path.read_bytes() == b"sample"


def test_attachment_limits_and_multiple_sources(api, monkeypatch):
    monkeypatch.setattr(g_config.server, "upload_file_mb", 1)
    monkeypatch.setattr(g_config.server, "upload_video_mb", 2)
    monkeypatch.setattr(g_config.server, "upload_total_mb", 2)
    monkeypatch.setattr(g_config.server, "upload_max_files", 2)
    data = b"x" * 1_000_000
    assert upload(api, data=data + b"x").status_code == 413
    assert upload(api, "fake.mp4", data + b"x").status_code == 413
    video = upload(api, "sample.mp4", b"\x00\x00\x00\x18ftypisom" + data).json()["id"]
    first = upload(api, data=data).json()["id"]
    assert chat(api, first, first).status_code == 200
    assert chat(api, first, video).status_code == 413
    small = upload(api).json()["id"]
    assert chat(api, small, small, small).status_code == 413
    assert chat(api, "../secret").status_code == 404
    assert (
        api.post(
            "/v1/chat/completions",
            json={
                "model": MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"file_id": first, "file_data": "aGk="}}
                        ],
                    }
                ],
            },
        ).status_code
        == 400
    )
    assert upload(api, data=data * 3).status_code == 413


def test_video_size_boundary_without_allocating_a_video():
    uploads.check_size("video.mp4", 2_000_000_000, b"\0\0\0\x18ftypisom")
    with pytest.raises(HTTPException) as error:
        uploads.check_size("video.mp4", 2_000_000_001, b"\0\0\0\x18ftypisom")
    assert error.value.status_code == 413


def test_upstream_uses_a_disk_backed_multipart_body(tmp_path, monkeypatch):
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"sample")
    parts = []

    class Mime:
        def addpart(self, **kw):
            parts.append(kw)

        def close(self):
            parts.append("closed")

    async def post(**kw):
        assert isinstance(kw["multipart"], Mime)
        return SimpleNamespace(raise_for_status=lambda: None, text="uploaded")

    monkeypatch.setattr(upstream, "CurlMime", Mime)
    monkeypatch.setattr(Path, "read_bytes", lambda *_: pytest.fail("unbounded read"))
    client: Any = SimpleNamespace(post=post)
    assert asyncio.run(upstream.webapi_client.upload_file(path, client, "test")) == "uploaded"
    assert parts[0]["local_path"] == path
    assert "data" not in parts[0]
    assert parts[-1] == "closed"


def test_mixed_inline_and_stored_parts_share_the_budget(api, monkeypatch):
    monkeypatch.setattr(g_config.server, "upload_total_mb", 1)
    fid = upload(api, data=b"x" * 1_000_000).json()["id"]
    reply = api.post(
        "/v1/responses",
        json={
            "model": MODEL,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_file", "file_id": fid},
                        {"type": "input_file", "file_data": "aGk=", "filename": "text.txt"},
                    ],
                }
            ],
        },
    )
    assert reply.status_code == 413
    assert not api.upstream.sent


def test_invalid_multipart_is_refused(api):
    headers = {**AUTH, "Content-Type": "multipart/form-data; boundary=abc"}
    data = b'--abc\r\nContent-Disposition: form-data; name="file"; filename="m.txt"\r\n\r\ntest'
    assert api.post(FILES, content=data, headers=headers).status_code == 400
    assert api.post(FILES, files=[("file", ("a", b"x")), ("file", ("b", b"y"))]).status_code == 400
    assert api.get(FILES, headers=AUTH).json()["data"] == []


def test_references_with_other_sources_are_ambiguous(api):
    fid = upload(api).json()["id"]
    bad = {"type": "input_file", "file_id": fid, "file_url": "https://example.com/file"}
    result = api.post(
        "/v1/responses", json={"model": MODEL, "input": [{"role": "user", "content": [bad]}]}
    )
    assert result.status_code == 400
    assert not api.upstream.sent
