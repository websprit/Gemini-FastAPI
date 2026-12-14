"""Self-hosted operator console. No session cookies or credential readback endpoints."""

import asyncio
import hmac
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from app.server.middleware import _bearer_token, error_response
from app.services import GeminiClientPool, LMDBConversationStore, access, accounts, control
from app.utils import g_config

from .chat import available_models
from .media import media_usage

ROOT = Path(__file__).parent / "static"
pages = APIRouter(include_in_schema=False)
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
}


@pages.api_route("/", methods=["GET", "HEAD"])
@pages.get("/admin")
@pages.get("/admin/")
async def index():
    return FileResponse(ROOT / "index.html", headers=HEADERS)


@pages.get("/admin/assets/{asset}")
async def assets(asset: str):
    if asset not in ("console.css", "console.js", "mark.svg"):
        raise HTTPException(404)
    return FileResponse(ROOT / asset, headers=HEADERS)


def authorize(request: Request):
    expected = g_config.server.admin_key
    if not expected:
        raise HTTPException(403, "管理台未启用。请配置独立管理密钥")
    if request.url.scheme != "https" and (
        not request.client or request.client.host not in ("127.0.0.1", "::1")
    ):
        raise HTTPException(403, "远程管理需要 HTTPS")
    if not hmac.compare_digest((_bearer_token(request) or "").encode(), expected.encode()):
        raise HTTPException(401, "管理密钥无效")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403, "请从本站访问")


class AdminGuard:
    """Check operator privileges before parsing any control-plane body."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or not get_route_path(scope).startswith("/admin/api/"):
            await self.app(scope, receive, send)
            return

        async def no_store(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(HEADERS)
            await send(message)

        try:
            authorize(Request(scope))
        except HTTPException as exc:
            await error_response(scope["path"], exc.status_code, exc.detail)(
                scope, receive, no_store
            )
            return
        await self.app(scope, receive, no_store)


router = APIRouter(prefix="/admin/api", dependencies=[Depends(authorize)], include_in_schema=False)


@router.get("/state")
async def inspect_state():
    pool = GeminiClientPool()
    store = LMDBConversationStore()
    base = accounts.configured()
    health = pool.status()
    rows = []
    for name in [*base, *control.state.accounts]:
        managed = name not in base
        enabled = control.state.accounts.get(name, name not in control.state.disabled)
        rows.append(
            {
                "id": name,
                "managed": managed,
                "enabled": enabled,
                "healthy": health.get(name, False),
                "source": "file" if managed else "config" if base[name].cookies else "guest",
                "status": accounts.statuses.get(name, "ready" if health.get(name) else "offline"),
                "busy": access.busy[name],
            }
        )
    return {
        "accounts": rows,
        "models": [m.id for m in available_models(pool)],
        "keys": list(control.state.keys.values()),
        "settings": control.Settings.read(),
        "traffic": {
            "active": access.active,
            "accepted": access.accepted,
            "rejected": access.rejected,
        },
        "storage": store.stats(),
        "pending": len(store.get_pending_deletions()),
        "media_bytes": await asyncio.to_thread(media_usage),
        "media_max": g_config.storage.media_max_bytes,
        "upload_ttl_hours": g_config.storage.upload_ttl_hours,
        "upload_store_bytes": g_config.storage.upload_store_bytes,
        "json_body_bytes": g_config.server.max_request_body_bytes,
        "auto_refresh": g_config.gemini.auto_refresh,
        "available_files": accounts.available_files(),
        "account_pattern": control.ACCOUNT_PATTERN,
        "account_max_length": control.ACCOUNT_MAX_LENGTH,
        "credential_max_bytes": accounts.MAX_CREDENTIAL_BYTES,
        "key_pattern": rf"^{control.SHORT_NAME}$",
    }


@router.put("/settings")
async def update(settings: control.Settings, request: Request):
    if access.active:
        raise HTTPException(409, "仍有请求处理中。请稍后再保存")
    next_state = control.state.model_copy(deep=True)
    next_state.settings = settings
    next_state.save()
    request.app.state.cleanup.set()
    return settings


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: control.Name


@router.post("/keys")
async def issue(entry: Entry):
    state = control.state.model_copy(deep=True)
    if entry.name in state.keys.values() or len(state.keys) >= 200:
        raise HTTPException(409, "名称重复或密钥数量已达上限")
    key = "gfa_" + secrets.token_urlsafe(32)
    state.keys[access.digest(key)] = entry.name
    state.save()
    return {"key": key}


@router.delete("/keys/{name}")
async def revoke(name: control.Name):
    state = control.state.model_copy(deep=True)
    for fingerprint, label in state.keys.items():
        if label == name:
            del state.keys[fingerprint]
            state.save()
            access.windows.pop(fingerprint, None)
            return {"ok": True}
    raise HTTPException(404, "密钥不存在")


class AccountEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: control.AccountID


@router.post("/accounts")
async def enroll(entry: AccountEntry):
    name = entry.name
    state = control.state.model_copy(deep=True)
    if name in accounts.configured() or name in state.accounts or len(state.accounts) >= 64:
        raise HTTPException(409, "账号 ID 重复或已达上限")
    state.accounts[name] = True
    state.save()
    return {"status": await accounts.sync(name)}


@router.put("/accounts/{name}/credential")
async def import_credential(name: control.AccountID, request: Request, replace: bool = False):
    # Read only the selected contents. No multipart filename, form logging or disk spooling.
    if request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(415, "请使用管理台导入凭证")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > accounts.MAX_CREDENTIAL_BYTES:
            raise HTTPException(413, "凭证不能超过 64 KiB")
        data.extend(chunk)
    try:
        status = await accounts.provision(name, bytes(data), replace=replace)
    except ValueError:
        raise HTTPException(400, "凭证格式有误。请提供单行 Cookie 值。去掉 Cookie: 前缀") from None
    except FileExistsError:
        raise HTTPException(409, "已有凭证文件。请刷新后选择更新凭证") from None
    except OSError:
        raise HTTPException(500, "凭证保存失败。请检查凭证目录和写入权限") from None
    if status == "unknown":
        raise HTTPException(404, "请选择已登记的文件账号")
    if status == "disabled":
        raise HTTPException(409, "请先启用该账号")
    if status == "busy":
        raise HTTPException(409, "账号正在使用或检查中。请稍后重试")
    if status != "ready":
        raise HTTPException(502, "验证未通过。请检查凭证是否有效及服务网络连接。未更改凭证文件")
    return {"status": status}


@router.post("/accounts/{name}/{action}")
async def operate(name: str, action: str):
    state = control.state.model_copy(deep=True)
    if (name not in accounts.configured() and name not in state.accounts) or action not in {
        "enable",
        "disable",
        "check",
        "remove",
    }:
        raise HTTPException(404, "账号或操作不存在")
    if accounts.lock.locked() or access.busy[name]:
        raise HTTPException(409, "账号忙。请稍后重试")
    if action == "remove":
        if name not in state.accounts or state.accounts[name]:
            raise HTTPException(409, "仅可移除已停用的文件账号")
        del state.accounts[name]
        state.save()
        accounts.statuses.pop(name, None)
        return {"ok": True}
    if action != "check":
        if name in state.accounts:
            state.accounts[name] = action == "enable"
        elif action == "enable":
            state.disabled.discard(name)
        else:
            state.disabled.add(name)
        state.save()
    return {"status": await accounts.sync(name, True)}


@router.post("/retry")
async def retry(request: Request):
    count = LMDBConversationStore().failed_deletions(retry=True)
    request.app.state.cleanup.set()
    return {"count": count}
