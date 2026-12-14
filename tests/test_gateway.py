"""Operator, tenant and persistence boundaries, with no Google or browser credentials."""

import asyncio
import os
import re
from collections import Counter, deque
from types import SimpleNamespace

import pytest
from conftest import CLIENT_ID, MODEL, reply
from fastapi import HTTPException
from fastapi.testclient import TestClient
from gemini_webapi.types import WebImage

from app.main import create_app
from app.models import AppMessage
from app.server import admin, media
from app.services import access, accounts, control
from app.services.client import GeminiClientWrapper
from app.services.lmdb import LMDBConversationStore
from app.services.pool import GeminiClientPool
from app.utils import g_config
from app.utils.config import ChatMode
from app.utils.logging import _redact

ADMIN = "operator-test-key-" + ("x" * 32)
AUTH = {"Authorization": "Bearer " + ADMIN}
CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "First"}]}
URL = "/v1/chat/completions"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for section in ("server", "gemini", "storage"):
        monkeypatch.setattr(g_config, section, getattr(g_config, section).model_copy(deep=True))
    g_config.server.secrets_dir = str(tmp_path / "private")
    g_config.server.admin_key = ADMIN
    g_config.server.api_key = "service-test-" + ("a" * 32)
    g_config.server.host = "127.0.0.1"
    g_config.storage.path = str(tmp_path / "lmdb")
    monkeypatch.setattr(control, "state", control.Control())
    monkeypatch.setattr(control, "storage_key", None)
    monkeypatch.setattr(accounts, "versions", {})
    monkeypatch.setattr(accounts, "statuses", {})
    monkeypatch.setattr(accounts, "lock", asyncio.Lock())
    monkeypatch.setattr(media, "_ephemeral", {})
    monkeypatch.setattr(access, "keys", {})
    monkeypatch.setattr(access, "busy", Counter())
    for key in ("active", "rejected", "accepted"):
        monkeypatch.setattr(access, key, 0)
    control.bootstrap()


@pytest.fixture
def console(tmp_path, monkeypatch):
    g_config.gemini.clients = []
    pool = GeminiClientPool.__new__(GeminiClientPool)
    pool.__init__()
    db = LMDBConversationStore.open_isolated(str(tmp_path / "admin"))
    monkeypatch.setattr(admin, "GeminiClientPool", lambda: pool)
    monkeypatch.setattr(accounts, "GeminiClientPool", lambda: pool)
    monkeypatch.setattr(admin, "LMDBConversationStore", lambda: db)
    monkeypatch.setattr(media, "MEDIA_STORE_DIR", tmp_path)
    app = create_app()
    app.state.cleanup = asyncio.Event()
    http = TestClient(app, base_url="https://gateway.test", raise_server_exceptions=True)
    try:
        yield http
    finally:
        db.close()
        http.close()


def test_bootstrap_requires_separate_keys_for_remote_deployment():
    server = g_config.server
    server.host = "0.0.0.0"
    server.api_key = None
    with pytest.raises(RuntimeError, match="API_KEY"):
        control.bootstrap()
    server.api_key = ADMIN
    with pytest.raises(RuntimeError, match="independent"):
        control.bootstrap()


def test_local_bootstrap_persists_private_keys():
    server = g_config.server
    server.admin_key = server.api_key = None
    control.bootstrap()
    first = server.admin_key, server.api_key
    assert first[0] != first[1]
    server.admin_key = server.api_key = None
    control.bootstrap()
    assert (server.admin_key, server.api_key) == first
    if os.name == "posix":
        assert all(p.stat().st_mode & 0o077 == 0 for p in control.directory().glob("*.key"))


def test_root_serves_console_login_without_an_account(console):
    home = console.get("/", follow_redirects=False)
    assert home.status_code == 200
    assert home.headers["content-type"].startswith("text/html")
    assert "登录管理控制台" in home.text
    assert home.content == console.get("/admin").content
    assert console.head("/").status_code == 200
    assert console.get("/admin/api/state").status_code == 401


def test_console_separates_keys_and_disallows_cross_site_requests(console):
    assert console.get("/admin").status_code == 200
    assert console.get("/admin/api/state").status_code == 401
    assert (
        console.get(
            "/admin/api/state", headers={"Authorization": f"Bearer {g_config.server.api_key}"}
        ).status_code
        == 401
    )
    assert (
        console.get(
            "/admin/api/state", headers={**AUTH, "Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    assert console.get("/v1/models", headers=AUTH).status_code == 403
    assert console.post("/admin/api/keys", content=b"{").status_code == 401
    state = console.get("/admin/api/state", headers=AUTH)
    assert state.headers["cache-control"] == "no-store"
    assert ADMIN not in state.text
    assert g_config.server.api_key not in state.text


def test_settings_validate_before_atomic_save_and_survive_restart(console):
    settings = console.get("/admin/api/state", headers=AUTH).json()["settings"]
    path = "/admin/api/settings"
    for extra in ({"per_client": 0}, {"admin_key": "new-secret"}):
        response = console.put(path, json={**settings, **extra}, headers=AUTH)
        assert response.status_code == 400
        assert "new-secret" not in response.text
    assert console.put(path, json={**settings, "per_client": 7}, headers=AUTH).status_code == 200
    g_config.server.per_client = 3
    control.bootstrap()
    assert g_config.server.per_client == 7


def test_key_create_revoke_and_restart(console):
    path = "/admin/api/keys"
    key = console.post(path, json={"name": "dev"}, headers=AUTH).json()["key"]
    assert key not in (control.directory() / "control.json").read_text()
    assert key not in console.get("/admin/api/state", headers=AUTH).text
    control.bootstrap()
    assert access.identity(key) == access.digest(key)
    assert console.delete(path + "/dev", headers=AUTH).status_code == 200
    control.bootstrap()
    with pytest.raises(HTTPException):
        access.identity(key)


def test_email_account_persists_without_changing_key_labels(console):
    name = "first.last@example.com"
    body = {"name": name}
    assert console.post("/admin/api/keys", json=body, headers=AUTH).status_code == 400
    response = console.post("/admin/api/accounts", json=body, headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"status": "missing"}
    control.bootstrap()
    assert control.state.accounts == {name: True}


@pytest.fixture
def starts(monkeypatch):
    starts = []

    class Fake:
        def __init__(self, client_id, cookies, **kwargs):
            self.id = client_id
            self.rejected = "rejected-test-value" in cookies
            self.closed = False

        def is_healthy(self):
            return not self.closed

        def list_models(self):
            return []

        async def init(self):
            starts.append(self)
            if self.rejected:
                raise RuntimeError("rejected-test-value")

        async def close(self):
            self.closed = True

    monkeypatch.setattr(accounts, "GeminiClientWrapper", Fake)
    return starts


@pytest.mark.parametrize("name", ["work", "first.last+dev@example.com"])
def test_file_enrollment_refresh_and_removal(console, starts, name):
    path = control.directory() / "accounts" / f"{name}.cookie"
    path.write_text("__Secure-1PSID=first-test-value")
    path.chmod(0o600)
    endpoint = "/admin/api/accounts"
    assert console.get("/admin/api/state", headers=AUTH).json()["available_files"] == [name]
    assert console.post(endpoint, json={"name": name}, headers=AUTH).json()["status"] == "ready"
    assert len(starts) == 1
    assert "first-test-value" not in console.get("/admin/api/state", headers=AUTH).text
    assert "first-test-value" not in (control.directory() / "control.json").read_text()
    path.write_text("__Secure-1PSID=second-test-value")
    access.busy[name] = 1
    assert asyncio.run(accounts.sync(name)) == "waiting"
    assert not starts[0].closed
    access.busy[name] = 0
    assert asyncio.run(accounts.sync(name)) == "ready"
    assert len(starts) == 2
    assert starts[0].closed
    path.write_text("invalid")
    assert asyncio.run(accounts.sync(name)) == "invalid"
    assert starts[-1].closed
    assert console.post(f"{endpoint}/{name}/disable", headers=AUTH).status_code == 200
    assert console.post(f"{endpoint}/{name}/remove", headers=AUTH).status_code == 200
    assert path.exists()


UPLOAD = {**AUTH, "Content-Type": "application/octet-stream"}


def test_import_credential_and_preserve_live_client_on_failure(console, starts, monkeypatch):
    name = "first.last+dev@example.com"
    path = control.directory() / "accounts" / f"{name}.cookie"
    url = "/admin/api/accounts/first.last%2Bdev%40example.com/credential"
    assert console.post("/admin/api/accounts", json={"name": name}, headers=AUTH).json() == {
        "status": "missing"
    }
    first = b"__Secure-1PSID=first-test-value"
    response = console.put(url, content=first + b"\r\n", headers=UPLOAD)
    assert response.json() == {"status": "ready"}
    assert response.headers["cache-control"] == "no-store"
    assert path.read_bytes() == first
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert first not in (control.directory() / "control.json").read_bytes()
    assert first not in console.get("/admin/api/state", headers=AUTH).content
    assert asyncio.run(accounts.sync(name)) == "ready"
    assert len(starts) == 1
    assert console.put(url, content=first, headers=UPLOAD).status_code == 409
    update = url + "?replace=true"
    rejected = console.put(update, content=b"__Secure-1PSID=rejected-test-value", headers=UPLOAD)
    assert rejected.status_code == 502
    assert "rejected-test-value" not in rejected.text
    assert starts[1].closed
    assert not starts[0].closed
    assert accounts.statuses[name] == "ready"
    second = b"__Secure-1PSID=second-test-value"
    with monkeypatch.context() as scoped:

        def fail(*args, **kwargs):
            raise OSError("test disk full")

        scoped.setattr(control, "write_private", fail)
        assert console.put(update, content=second, headers=UPLOAD).status_code == 500
    assert path.read_bytes() == first
    assert starts[2].closed
    assert not starts[0].closed
    assert console.put(update, content=second, headers=UPLOAD).json() == {"status": "ready"}
    assert path.read_bytes() == second
    assert starts[0].closed
    assert not starts[-1].closed
    assert console.get(url, headers=AUTH).status_code == 405


def test_import_rejects_invalid_requests_without_saving_or_connecting(console, starts):
    base = "/admin/api/accounts"
    url = base + "/work/credential"
    value = b"__Secure-1PSID=private-test-data"
    assert console.put(url, content=value).status_code == 401
    cross_site = {**UPLOAD, "Sec-Fetch-Site": "cross-site"}
    assert console.put(url, content=value, headers=cross_site).status_code == 403
    assert console.put(url, content=value, headers=AUTH).status_code == 415
    assert console.put(url, content=value, headers=UPLOAD).status_code == 404
    assert console.post(base, json={"name": "work"}, headers=AUTH).status_code == 200
    for data in (b"", b"private-test-data", b"\xff", value + b"\nother=1", b"Cookie: " + value):
        response = console.put(url, content=data, headers=UPLOAD)
        assert response.status_code == 400
        assert "private-test-data" not in response.text
    oversized = value + b"x" * accounts.MAX_CREDENTIAL_BYTES
    assert console.put(url, content=oversized, headers=UPLOAD).status_code == 413
    access.busy["work"] = 1
    assert console.put(url, content=value, headers=UPLOAD).status_code == 409
    access.busy["work"] = 0
    folder = control.directory() / "accounts"
    if os.name == "posix":
        link = folder / "work.cookie"
        link.symlink_to(control.directory() / "control.json")
        assert console.put(url + "?replace=true", content=value, headers=UPLOAD).status_code == 500
        link.unlink()
    assert console.post(base + "/work/disable", headers=AUTH).status_code == 200
    assert console.put(url, content=value, headers=UPLOAD).status_code == 409
    assert not list(folder.iterdir())
    assert not starts


def test_file_account_path_and_mode(console):
    for name in (
        "../test",
        "one/other",
        "a.b",
        "",
        "a" * 49,
        "a..b@example.com",
        "a/b@example.com",
        "a@@example.com",
        "a@-example.com",
        "a@example..com",
        "a" * 200 + "@example.com",
    ):
        assert (
            console.post("/admin/api/accounts", json={"name": name}, headers=AUTH).status_code
            == 400
        )
    if os.name == "posix":
        path = control.directory() / "accounts" / "work.cookie"
        path.write_text("__Secure-1PSID=test")
        path.chmod(0o644)
        with pytest.raises(ValueError, match="private"):
            accounts.read_account("work")


@pytest.mark.parametrize("stream", [False, True])
def test_reuse_is_scoped_to_an_authenticated_key(api, stream):
    access.keys[access.digest("second")] = "second"
    other = {"Authorization": "Bearer second"}
    messages = [
        *CHAT["messages"],
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "Next"},
    ]
    assert api.post(URL, json={**CHAT, "stream": stream}).status_code == 200
    body = {**CHAT, "messages": messages, "stream": stream}
    assert api.post(URL, json=body, headers=other).status_code == 200
    assert api.post(URL, json=body).status_code == 200
    assert [turn.continues for turn in api.upstream.sent] == [None, None, "c_1"]
    assert access.active == 0
    assert not access.busy


def test_temporary_mode_leaves_no_chat_or_published_files(api):
    g_config.gemini.chat_mode = ChatMode.TEMPORARY
    api.upstream.replies.append(
        reply("Image", web_images=[WebImage(url="http://img/a", title="A")])
    )
    text = api.post(URL, json=CHAT).json()["choices"][0]["message"]["content"]
    url = re.search(r"(/media/[^)]+)", text)
    assert url
    assert api.get(url[1]).content == b"http://img/a"
    assert api.store.keys() == []
    assert not list(media.MEDIA_STORE_DIR.iterdir())


def test_compact_encrypted_records_survive_reopening(tmp_path):
    path = str(tmp_path / "vault")
    store = LMDBConversationStore.open_isolated(path)
    messages = [
        AppMessage(role="user", content="sensitive-prompt"),
        AppMessage(role="assistant", content="answer"),
    ]
    store.store(CLIENT_ID, MODEL, messages, ["remote-identifier"])
    key = store.keys()[0]
    with store._env.begin() as txn:
        value = txn.get(key.encode())
        assert value
        assert value.startswith(b"GFA1")
        assert b"remote-identifier" not in value
    store.close()
    reopened = LMDBConversationStore.open_isolated(path)
    try:
        record = reopened.find(MODEL, messages)
        assert record
        assert not record.messages
        assert record.metadata == ["remote-identifier"]
    finally:
        reopened.close()


def test_media_expiration_and_key_revocation(api, monkeypatch):
    key = "second"
    access.keys[access.digest(key)] = "dev"
    api.upstream.replies.append(
        reply("Image", web_images=[WebImage(url="http://img/a", title="A")])
    )
    text = api.post(URL, json=CHAT, headers={"Authorization": "Bearer second"}).json()["choices"][
        0
    ]["message"]["content"]
    link = re.search(r"(/media/[^)]+)", text)
    assert link
    assert api.get(link[1]).status_code == 200
    access.keys.clear()
    assert api.get(link[1]).status_code == 403
    access.keys[access.digest(key)] = "dev"
    monkeypatch.setattr(media, "time", SimpleNamespace(time=lambda: 10**12))
    assert api.get(link[1]).status_code == 403


def test_cleanup_preserves_unmanaged_files(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "MEDIA_STORE_DIR", tmp_path)
    target = tmp_path / "personal.jpg"
    target.write_bytes(b"private")
    os.utime(target, (0, 0))
    assert media.cleanup_expired_media(1) == 0
    assert target.exists()


def test_failed_deletion_is_recoverable(tmp_path):
    store = LMDBConversationStore.open_isolated(str(tmp_path / "retry"))
    try:
        with store._env.begin(write=True) as txn:
            txn.put(b"pending_del:test", b"client")
        for _ in range(store.MAX_REMOTE_DELETION_ATTEMPTS):
            store.record_pending_deletion_failure("test")
        assert store.failed_deletions() == 1
        assert store.failed_deletions(retry=True) == 1
        assert store.get_pending_deletions() == [("client", "test")]
    finally:
        store.close()


def test_rate_limit_and_global_admission(api):
    g_config.server.requests_per_minute = 1
    assert api.post(URL, json=CHAT).status_code == 200
    assert api.post(URL, json=CHAT).status_code == 429
    access.windows.clear()
    access.active = g_config.server.max_concurrent
    assert api.post(URL, json=CHAT).status_code == 429
    assert len(api.upstream.sent) == 1


def test_least_loaded_and_busy_accounts():
    pool = GeminiClientPool.__new__(GeminiClientPool)
    a, b = (GeminiClientWrapper(client_id=k) for k in ("a", "b"))
    a._running = b._running = True
    pool._round_robin = deque([a, b])
    pool._id_map = {"a": a, "b": b}
    access.busy["a"] = 1
    g_config.server.per_client = 1
    scope = access.admit("one")
    token = access.current.set(scope)
    try:
        assert asyncio.run(pool.acquire()) is b
        with pytest.raises(RuntimeError, match="busy"):
            asyncio.run(pool.acquire("a"))
        second = access.admit("two")
        inner = access.current.set(second)
        try:
            with pytest.raises(HTTPException) as error:
                asyncio.run(pool.acquire())
        finally:
            access.finish(second)
            access.current.reset(inner)
        assert error.value.status_code == 429
    finally:
        access.finish(scope)
        access.current.reset(token)
    assert access.busy == {"a": 1}


def test_redaction():
    assert "secret-value" not in _redact("GET /?key=secret-value&token=secret-value")
    assert "secret-value" not in _redact("Authorization: Bearer secret-value")
