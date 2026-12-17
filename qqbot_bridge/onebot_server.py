"""OneBot v11 transports: forward WS, HTTP API and optional reverse WS."""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import json
import logging
import time
from typing import Any

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from .config import BridgeConfig
from .convert import event_to_onebot
from .onebot import ActionHandler, UnsupportedAction
from .qqbot import QQBotAPI, QQBotError
from .store import IdStore

LOG = logging.getLogger("qqbot.onebot")


class OneBotServer:
    """Expose the bridge through all common OneBot v11 transports.

    * Forward WebSocket: clients connect to ``ws://host:3001/``.
    * HTTP API: ``POST http://host:3000/<action>`` (and GET for convenience).
    * Reverse WebSocket: bridge connects outward to configured URLs.
    * Both transports share the exact same action handler and event payloads.
    """

    def __init__(self, config: BridgeConfig, store: IdStore, api: QQBotAPI) -> None:
        self.config = config
        self.store = store
        self.api = api
        self.handler = ActionHandler(api, store, config)
        self.started_at = time.time()
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=200)
        self.stats: dict[str, Any] = {
            "events": 0,
            "actions_ok": 0,
            "actions_failed": 0,
            "last_event_at": 0.0,
            "last_action": "",
            "last_error": "",
        }
        self.app = self._build_app(with_ws=True)
        self.http_app = (
            self._build_app(with_ws=False)
            if self.config.onebot_http_port and self.config.onebot_http_port != self.config.onebot_port
            else None
        )
        self._runner: web.AppRunner | None = None
        self._http_runner: web.AppRunner | None = None
        self._clients: set[web.WebSocketResponse] = set()
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._reverse_tasks: list[asyncio.Task[Any]] = []
        self._reverse_session: ClientSession | None = None
        self._closing = False

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self._closing = False
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.config.onebot_host, self.config.onebot_port)
        await site.start()
        LOG.info("OneBot v11 WebSocket 监听 ws://%s:%s", self.config.onebot_host, self.config.onebot_port)

        if self.http_app is not None:
            self._http_runner = web.AppRunner(self.http_app)
            await self._http_runner.setup()
            http_site = web.TCPSite(self._http_runner, self.config.onebot_host, self.config.onebot_http_port)
            await http_site.start()
            LOG.info(
                "OneBot v11 HTTP API 监听 http://%s:%s/<action>",
                self.config.onebot_host,
                self.config.onebot_http_port,
            )

        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="onebot.heartbeat")
        if self.config.reverse_ws_urls:
            self._reverse_session = ClientSession(timeout=ClientTimeout(total=None, connect=20))
            for index, url in enumerate(self.config.reverse_ws_urls):
                task = asyncio.create_task(
                    self._reverse_ws_loop(url), name=f"onebot.reverse.{index}"
                )
                self._reverse_tasks.append(task)
            LOG.info("反向 WebSocket 已配置 %d 个地址", len(self.config.reverse_ws_urls))

    async def stop(self) -> None:
        self._closing = True
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass
            self._heartbeat_task = None
        for task in self._reverse_tasks:
            task.cancel()
        for task in self._reverse_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._reverse_tasks.clear()
        if self._reverse_session is not None:
            await self._reverse_session.close()
            self._reverse_session = None
        for client in list(self._clients):
            await client.close()
        self._clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._http_runner is not None:
            await self._http_runner.cleanup()
            self._http_runner = None

    # --------------------------------------------------------------- routes
    def _build_app(self, with_ws: bool) -> web.Application:
        app = web.Application()
        if with_ws:
            app.router.add_get("/", self._ws_handler)
            app.router.add_get("/ws", self._ws_handler)
            app.router.add_get("/onebot/v11/ws", self._ws_handler)
        app.router.add_get("/health", self._health)
        app.router.add_get("/api/health", self._health)
        app.router.add_post("/api/action", self._http_action)
        app.router.add_get("/api/action", self._http_action)
        # OneBot v11 HTTP API convention: /<action> on the HTTP port.
        app.router.add_post("/{action}", self._http_action)
        app.router.add_get("/{action}", self._http_action)
        return app

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "online": self.api.online,
                "bot_id": self.api.bot_id,
                "bot_name": self.api.bot_name,
                "clients": len(self._clients),
                "last_error": self.api.last_error,
                "uptime_seconds": round(time.time() - self.started_at, 1),
                "events": self.stats["events"],
                "actions_ok": self.stats["actions_ok"],
                "actions_failed": self.stats["actions_failed"],
            }
        )

    # --------------------------------------------------------------- HTTP API
    def _authorized(self, request: web.Request) -> bool:
        expected = self.config.onebot_token
        if not expected:
            return True
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = request.query.get("access_token", "")
        return hmac.compare_digest(token, expected)

    @staticmethod
    def _coerce_param(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text.startswith(("[", "{")):
            try:
                return json.loads(text)
            except ValueError:
                return value
        if text.lower() in {"true", "false"}:
            return text.lower() == "true"
        if text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:
                return value
        return value

    async def _http_action(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response(
                {"status": "failed", "retcode": 401, "data": None, "message": "Unauthorized"},
                status=401,
            )
        path_action = str(request.match_info.get("action") or "").strip()
        payload: dict[str, Any] = {}
        try:
            if request.method == "POST" and request.can_read_body:
                content_type = (request.content_type or "").lower()
                if "json" in content_type:
                    raw = await request.json()
                    if isinstance(raw, dict):
                        payload = raw
                else:
                    post = await request.post()
                    payload = dict(post)
            elif request.method == "GET":
                payload = dict(request.query)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("OneBot HTTP 请求体解析失败: %s", exc)
            return web.json_response(
                {"status": "failed", "retcode": 1400, "data": None, "message": f"请求体无效: {exc}"},
                status=400,
            )

        if path_action and path_action not in {"api", "action"}:
            action = path_action
            raw_params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
            params = {str(k): self._coerce_param(v) for k, v in raw_params.items() if k != "access_token"}
            echo = payload.get("echo")
        else:
            action = str(payload.get("action") or "").strip()
            raw_params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            params = dict(raw_params)
            echo = payload.get("echo")

        if not action:
            return web.json_response(
                {"status": "failed", "retcode": 1400, "data": None, "message": "缺少 action"},
                status=400,
            )
        response = await self.execute_action(action, params)
        if echo is not None:
            response["echo"] = echo
        LOG.debug("OneBot HTTP action=%s -> status=%s retcode=%s", action, response["status"], response["retcode"])
        return web.json_response(response)

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        echo: Any = None,
    ) -> dict[str, Any]:
        """Run one OneBot action and wrap it in the v11 response envelope."""

        action = (action or "").strip()
        params = params if isinstance(params, dict) else {}
        try:
            data = await self.handler.handle(action, params)
            response = {"status": "ok", "retcode": 0, "data": data, "echo": echo, "message": ""}
            self.stats["actions_ok"] += 1
            self.stats["last_action"] = action
            return response
        except UnsupportedAction as exc:
            self.stats["actions_failed"] += 1
            self.stats["last_action"] = action
            self.stats["last_error"] = str(exc)
            return {
                "status": "failed",
                "retcode": 1404,
                "data": None,
                "echo": echo,
                "message": str(exc),
                "wording": str(exc),
            }
        except QQBotError as exc:
            LOG.warning("动作 %s 调用官方接口失败: %s", action, exc)
            self.stats["actions_failed"] += 1
            self.stats["last_action"] = action
            self.stats["last_error"] = str(exc)
            return {
                "status": "failed",
                "retcode": int(exc.code) if str(exc.code).isdigit() else 100,
                "data": None,
                "echo": echo,
                "message": str(exc),
                "wording": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            LOG.exception("动作 %s 执行失败", action)
            self.stats["actions_failed"] += 1
            self.stats["last_action"] = action
            self.stats["last_error"] = str(exc)
            return {
                "status": "failed",
                "retcode": 100,
                "data": None,
                "echo": echo,
                "message": str(exc),
                "wording": str(exc),
            }

    # ----------------------------------------------------------- WebSocket
    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse | web.Response:
        if not self._authorized(request):
            return web.json_response({"status": "failed", "retcode": 401, "message": "Unauthorized"}, status=401)
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        await self._serve_ws(ws, str(request.remote))
        return ws

    async def _serve_ws(self, ws: web.WebSocketResponse, remote: str) -> None:
        self._clients.add(ws)
        LOG.info("OneBot 客户端已连接: %s", remote)
        try:
            await self._send_lifecycle(ws)
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(message.data)
                except ValueError:
                    LOG.warning("收到非 JSON OneBot 请求")
                    continue
                if not isinstance(payload, dict):
                    continue
                asyncio.create_task(self._handle_request(ws, payload), name="onebot.action")
        finally:
            self._clients.discard(ws)
            LOG.info("OneBot 客户端已断开: %s", remote)

    async def _send_lifecycle(self, ws: web.WebSocketResponse) -> None:
        await ws.send_json(
            {
                "post_type": "meta_event",
                "meta_event_type": "lifecycle",
                "sub_type": "connect",
                "time": int(time.time()),
                "self_id": int(self.api.bot_id) if self.api.bot_id.isdigit() else 1000000000,
            }
        )

    async def _handle_request(self, ws: web.WebSocketResponse, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip()
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        echo = payload.get("echo")
        response = await self.execute_action(action, params, echo)
        if not ws.closed:
            try:
                await ws.send_json(response)
            except Exception:
                self._clients.discard(ws)

    # ---------------------------------------------------------- reverse WS
    async def _reverse_ws_loop(self, url: str) -> None:
        headers: dict[str, str] = {}
        if self.config.onebot_token:
            headers["Authorization"] = f"Bearer {self.config.onebot_token}"
        while not self._closing:
            session = self._reverse_session
            if session is None:
                return
            try:
                async with session.ws_connect(
                    url,
                    headers=headers,
                    heartbeat=30,
                    max_msg_size=16 * 1024 * 1024,
                ) as ws:
                    LOG.info("OneBot 反向 WebSocket 已连接: %s", url)
                    await self._serve_ws(ws, f"reverse:{url}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOG.warning("OneBot 反向 WebSocket %s 连接失败/断开: %s", url, exc)
            if self._closing:
                break
            await asyncio.sleep(max(1.0, self.config.reverse_ws_reconnect_seconds))

    # --------------------------------------------------------------- events
    async def push_event(self, event_type: str, data: dict[str, Any]) -> None:
        payload, meta = event_to_onebot(event_type, data, self.store, self.api.bot_id, self.api.bot_name)
        if not payload:
            return
        LOG.info(
            "收到 %s: scope=%s group=%s user=%s text=%r",
            event_type,
            meta.get("scope"),
            payload.get("group_id", ""),
            payload.get("user_id", ""),
            meta.get("text", "")[:80],
        )
        if meta.get("scope") == "group" and meta.get("target_openid"):
            LOG.info(
                "群消息映射: group_openid=%s -> group_id=%s",
                meta["target_openid"],
                payload.get("group_id"),
            )
        if meta.get("user_openid"):
            LOG.debug("用户消息映射: member_openid=%s -> user_id=%s", meta["user_openid"], payload.get("user_id"))
        self.handler.remember_inbound(meta)
        self.stats["events"] += 1
        self.stats["last_event_at"] = time.time()
        self.recent_events.appendleft(
            {
                "time": int(time.time()),
                "official_type": event_type,
                "message_type": payload.get("message_type", ""),
                "group_id": payload.get("group_id", 0),
                "user_id": payload.get("user_id", 0),
                "sender": (payload.get("sender") or {}).get("nickname", ""),
                "text": str(meta.get("text") or "")[:300],
                "message_id": payload.get("message_id", 0),
                "to_me": bool(payload.get("to_me")),
            }
        )
        await self.broadcast(payload)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        dead: list[web.WebSocketResponse] = []
        for client in list(self._clients):
            if client.closed:
                dead.append(client)
                continue
            try:
                await client.send_json(payload)
            except Exception:
                dead.append(client)
        for client in dead:
            self._clients.discard(client)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            payload = {
                "post_type": "meta_event",
                "meta_event_type": "heartbeat",
                "time": int(time.time()),
                "self_id": int(self.api.bot_id) if self.api.bot_id.isdigit() else 1000000000,
                "status": {
                    "online": self.api.online,
                    "good": self.api.online,
                },
                "interval": 30000,
            }
            await self.broadcast(payload)

    # -------------------------------------------------------------- snapshot
    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "online": self.api.online,
            "bot_id": self.api.bot_id,
            "bot_name": self.api.bot_name,
            "last_error": self.api.last_error,
            "started_at": self.started_at,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "clients": len(self._clients),
            "onebot_host": self.config.onebot_host,
            "onebot_ws_port": self.config.onebot_port,
            "onebot_http_port": self.config.onebot_http_port,
            "webui_port": self.config.webui_port,
            "reverse_ws_count": len(self.config.reverse_ws_urls),
            "stats": dict(self.stats),
            "groups": self.store.list_groups(),
            "users": self.store.list_users(),
        }
