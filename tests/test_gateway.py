from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from aiohttp import WSMsgType, web

from qqbot_bridge.config import BridgeConfig
from qqbot_bridge.qqbot import QQBotAPI
from qqbot_bridge.store import IdStore


class MockGateway:
    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_post("/app/getAppAccessToken", self._token)
        self.app.router.add_get("/gateway", self._gateway)
        self.app.router.add_get("/ws", self._ws)
        self.runner: web.AppRunner | None = None
        self.identify: dict | None = None
        self.ws: web.WebSocketResponse | None = None
        self.identify_event = asyncio.Event()

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 33002)
        await site.start()

    async def stop(self) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self.runner is not None:
            await self.runner.cleanup()

    async def _token(self, request: web.Request) -> web.Response:
        body = await request.json()
        assert body["appId"] == "test-app"
        assert body["clientSecret"] == "test-secret"
        return web.json_response({"access_token": "test-access-token", "expires_in": "7200"})

    async def _gateway(self, request: web.Request) -> web.Response:
        return web.json_response({"url": "ws://127.0.0.1:33002/ws"})

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 45000}})
        msg = await ws.receive()
        if msg.type == WSMsgType.TEXT:
            self.identify = json.loads(msg.data)
            self.identify_event.set()
        await ws.send_json(
            {
                "op": 0,
                "s": 1,
                "t": "READY",
                "d": {
                    "version": 1,
                    "session_id": "session-1",
                    "user": {"id": "6158788878435714165", "username": "测试机器人", "bot": True},
                    "shard": [0, 0],
                },
            }
        )
        await asyncio.sleep(0.2)
        await ws.send_json(
            {
                "op": 0,
                "s": 2,
                "t": "GROUP_AT_MESSAGE_CREATE",
                "d": {
                    "id": "ROBOT1.0_event",
                    "author": {
                        "member_openid": "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4",
                        "username": "小明",
                        "member_role": "member",
                    },
                    "content": "你好",
                    "group_openid": "B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5",
                    "timestamp": "2026-10-23T10:00:00+08:00",
                },
            }
        )
        async for _ in ws:
            pass
        return ws


class ReadyStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_event_restores_ready_when_resume_has_no_resumed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = BridgeConfig(appid="a", secret="b", data_dir=Path(folder))
            events: list[tuple[str, dict]] = []
            api = QQBotAPI(config, IdStore(Path(folder) / "ids.json"), lambda t, d: _record(events, t, d))
            api.ready = False
            await api._on_payload(
                {
                    "op": 0,
                    "s": 2,
                    "t": "C2C_MESSAGE_CREATE",
                    "d": {"id": "ROBOT1.0_x", "content": "x", "author": {"user_openid": "U"}},
                }
            )
            self.assertTrue(api.ready)
            self.assertEqual(events[0][0], "C2C_MESSAGE_CREATE")


async def _record(events: list[tuple[str, dict]], event_type: str, data: dict) -> None:
    events.append((event_type, data))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mock = MockGateway()
        await self.mock.start()
        self.events: list[tuple[str, dict]] = []
        self.config = BridgeConfig(
            appid="test-app",
            secret="test-secret",
            onebot_host="127.0.0.1",
            onebot_port=33003,
            data_dir=Path(self.tmp.name),
            api_base="http://127.0.0.1:33002",
            token_url="http://127.0.0.1:33002/app/getAppAccessToken",
        )
        self.store = IdStore(Path(self.tmp.name) / "ids.json")
        self.api = QQBotAPI(self.config, self.store, self._on_event)

    async def asyncTearDown(self) -> None:
        await self.api.stop()
        await self.mock.stop()
        self.tmp.cleanup()

    async def _on_event(self, event_type: str, data: dict) -> None:
        self.events.append((event_type, data))

    async def test_identify_ready_and_group_event(self) -> None:
        await self.api.start()
        await asyncio.wait_for(self.mock.identify_event.wait(), timeout=8)
        assert self.mock.identify is not None
        self.assertEqual(self.mock.identify["op"], 2)
        self.assertEqual(self.mock.identify["d"]["token"], "QQBot test-access-token")
        self.assertEqual(self.mock.identify["d"]["intents"], 1 << 25)

        for _ in range(50):
            if self.api.ready and self.events:
                break
            await asyncio.sleep(0.1)
        self.assertTrue(self.api.ready)
        self.assertEqual(self.api.bot_id, "6158788878435714165")
        self.assertEqual(self.api.bot_name, "测试机器人")
        self.assertTrue(self.events)
        self.assertEqual(self.events[0][0], "GROUP_AT_MESSAGE_CREATE")
        self.assertEqual(self.events[0][1]["content"], "你好")


if __name__ == "__main__":
    unittest.main()
