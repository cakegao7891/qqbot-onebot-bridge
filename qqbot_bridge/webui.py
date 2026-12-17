"""Local web control panel for the QQ official-bot / OneBot bridge."""

from __future__ import annotations

import hmac
import json
import logging
from pathlib import Path
import time
from typing import Any

from aiohttp import web

from .config import BridgeConfig
from .onebot_server import OneBotServer
from .qqbot import QQBotAPI
from .store import IdStore

LOG = logging.getLogger("qqbot.webui")
STATIC_DIR = Path(__file__).with_name("webui")


class WebUIServer:
    """Small authenticated dashboard served from 127.0.0.1:3002."""

    def __init__(
        self,
        config: BridgeConfig,
        store: IdStore,
        api: QQBotAPI,
        bridge: OneBotServer,
    ) -> None:
        self.config = config
        self.store = store
        self.api = api
        self.bridge = bridge
        self.token = config.control_token
        self.app = web.Application(client_max_size=4 * 1024 * 1024)
        self.app.router.add_get("/", self._index)
        self.app.router.add_get("/favicon.ico", self._favicon)
        self.app.router.add_post("/api/login", self._login)
        self.app.router.add_get("/api/overview", self._overview)
        self.app.router.add_get("/api/events", self._events)
        self.app.router.add_get("/api/logs", self._logs)
        self.app.router.add_get("/api/targets", self._targets)
        self.app.router.add_post("/api/send", self._send)
        self.app.router.add_post("/api/action", self._action)
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.config.webui_host, self.config.webui_port)
        await site.start()
        LOG.info("操控网页 WebUI 监听 http://%s:%s", self.config.webui_host, self.config.webui_port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------- helpers
    def _authorized(self, request: web.Request) -> bool:
        if not self.token:
            return True
        header = request.headers.get("X-WebUI-Token", "").strip()
        if not header:
            auth = request.headers.get("Authorization", "")
            header = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return bool(header) and hmac.compare_digest(header, self.token)

    def _unauthorized(self) -> web.Response:
        return web.json_response({"ok": False, "error": "未登录或访问令牌无效"}, status=401)

    @staticmethod
    def _no_cache(response: web.Response) -> web.Response:
        response.headers["Cache-Control"] = "no-store"
        return response

    def _log_tail(self, lines: int) -> list[str]:
        path = self.config.data_dir.parent / "logs" / "bridge.log"
        if not path.exists():
            return []
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return [f"读取日志失败: {exc}"]
        return content.splitlines()[-lines:]

    # -------------------------------------------------------------- routes
    async def _index(self, request: web.Request) -> web.Response:
        path = STATIC_DIR / "index.html"
        if not path.exists():
            return web.Response(status=500, text="WebUI asset missing")
        return self._no_cache(web.Response(text=path.read_text(encoding="utf-8"), content_type="text/html"))

    async def _favicon(self, request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def _login(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)
        supplied = str((body or {}).get("token") or "")
        if not self.token or hmac.compare_digest(supplied, self.token):
            return web.json_response({"ok": True, "token_required": bool(self.token)})
        return web.json_response({"ok": False, "error": "访问令牌不正确"}, status=401)

    async def _overview(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        snapshot = self.bridge.snapshot()
        snapshot.update(
            {
                "webui_host": self.config.webui_host,
                "webui_port": self.config.webui_port,
                "webui_token_required": bool(self.token),
                "version": "1.1.0",
                "server_time": int(time.time()),
            }
        )
        return self._no_cache(web.json_response({"ok": True, **snapshot}))

    async def _events(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        try:
            limit = max(1, min(200, int(request.query.get("limit", "50"))))
        except ValueError:
            limit = 50
        return self._no_cache(web.json_response({"ok": True, "events": list(self.bridge.recent_events)[:limit]}))

    async def _logs(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        try:
            lines = max(1, min(1000, int(request.query.get("lines", "200"))))
        except ValueError:
            lines = 200
        return self._no_cache(web.json_response({"ok": True, "lines": self._log_tail(lines)}))

    async def _targets(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        return self._no_cache(
            web.json_response({"ok": True, "groups": self.store.list_groups(), "users": self.store.list_users()})
        )

    async def _send(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"success": False, "error": "请求格式错误"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"success": False, "error": "请求格式错误"}, status=400)
        scope = str(body.get("scope") or "group").strip().lower()
        target = str(body.get("target") if body.get("target") is not None else "").strip()
        text = str(body.get("text") or "")
        image_url = str(body.get("image_url") or "").strip()
        if scope not in {"group", "private"}:
            return web.json_response({"success": False, "error": "scope 必须为 group 或 private"}, status=400)
        if not target:
            return web.json_response({"success": False, "error": "缺少目标群/用户 ID"}, status=400)
        if not text and not image_url:
            return web.json_response({"success": False, "error": "消息内容不能为空"}, status=400)
        segments: list[dict[str, Any]] = []
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if image_url:
            segments.append({"type": "image", "data": {"file": image_url, "url": image_url}})
        action = "send_group_msg" if scope == "group" else "send_private_msg"
        params: dict[str, Any] = {"message": segments}
        params["group_id" if scope == "group" else "user_id"] = target
        response = await self.bridge.execute_action(action, params)
        if response.get("status") == "ok":
            return self._no_cache(web.json_response({"success": True, "data": response.get("data")}))
        return self._no_cache(
            web.json_response(
                {
                    "success": False,
                    "error": response.get("message") or "发送失败",
                    "retcode": response.get("retcode", 100),
                    "data": response.get("data"),
                }
            )
        )

    async def _action(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._unauthorized()
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"status": "failed", "retcode": 1400, "message": "请求格式错误"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"status": "failed", "retcode": 1400, "message": "请求格式错误"}, status=400)
        action = str(body.get("action") or "").strip()
        if not action:
            return web.json_response({"status": "failed", "retcode": 1400, "message": "缺少 action"})
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        response = await self.bridge.execute_action(action, params)
        return self._no_cache(web.json_response(response))
