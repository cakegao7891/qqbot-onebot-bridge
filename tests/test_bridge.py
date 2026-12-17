from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest

import aiohttp
from aiohttp import web

from qqbot_bridge.config import BridgeConfig
from qqbot_bridge.convert import build_outbound, event_to_onebot
from qqbot_bridge.onebot import ActionHandler, UnsupportedAction
from qqbot_bridge.onebot_server import OneBotServer
from qqbot_bridge.qqbot import QQBotAPI
from qqbot_bridge.store import IdStore
from qqbot_bridge.webui import WebUIServer


GROUP_OPENID = "B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5"
USER_A = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"
USER_B = "C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5F6"


class FakeAPI:
    bot_id = "6158788878435714165"
    bot_name = "测试机器人"
    online = True
    last_error = ""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def request(self, *args, **kwargs):
        return {}

    async def send_text(self, scope, target, content, passive=None):
        self.sent.append({"scope": scope, "target": target, "content": content, "passive": passive})
        return {"id": f"ROBOT1.0_{len(self.sent)}"}

    async def send_media(self, scope, target, item, passive=None):
        self.sent.append({"scope": scope, "target": target, "media": item.source, "passive": passive})
        return {"id": f"ROBOT1.0_MEDIA_{len(self.sent)}"}

    async def delete_message(self, *args):
        return None


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = IdStore(Path(self.tmp.name) / "ids.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ids_are_stable_and_reversible(self) -> None:
        first = self.store.group_id(GROUP_OPENID, "测试群")
        second = self.store.group_id(GROUP_OPENID)
        self.assertEqual(first, second)
        self.assertTrue(first.isdigit())
        self.assertEqual(self.store.group_openid(first), GROUP_OPENID)
        self.assertEqual(self.store.group_name(first), "测试群")

    def test_aliases(self) -> None:
        store = IdStore(
            Path(self.tmp.name) / "aliased.json",
            group_aliases={"900001": GROUP_OPENID},
        )
        self.assertEqual(store.group_id(GROUP_OPENID), "900001")
        self.assertEqual(store.group_openid("900001"), GROUP_OPENID)

    def test_message_ids_are_unique(self) -> None:
        first = self.store.message_id("ROBOT1.0_a", "group", GROUP_OPENID)
        second = self.store.message_id("ROBOT1.0_b", "group", GROUP_OPENID)
        self.assertNotEqual(first, second)
        self.assertEqual(self.store.message(first).official_id, "ROBOT1.0_a")


class ConvertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = IdStore(Path(self.tmp.name) / "ids.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_group_at_event(self) -> None:
        data = {
            "id": "ROBOT1.0_abc",
            "author": {
                "member_openid": USER_A,
                "username": "小明",
                "member_role": "admin",
            },
            "content": "你好 <@" + USER_B + "> 在吗",
            "group_openid": GROUP_OPENID,
            "timestamp": "2026-10-23T10:00:00+08:00",
            "message_scene": {"ext": ["msg_idx=REFIDX_x"]},
        }
        payload, meta = event_to_onebot("GROUP_AT_MESSAGE_CREATE", data, self.store, "6158788878435714165")
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["post_type"], "message")
        self.assertEqual(payload["message_type"], "group")
        self.assertTrue(payload["to_me"])
        self.assertEqual(payload["group_id"], int(self.store.group_id(GROUP_OPENID)))
        self.assertEqual(payload["sender"]["nickname"], "小明")
        self.assertEqual(payload["message"][0], {"type": "at", "data": {"qq": "6158788878435714165"}})
        self.assertEqual(payload["message"][1], {"type": "text", "data": {"text": "你好 "}})
        self.assertEqual(payload["message"][2]["type"], "at")
        self.assertEqual(payload["message"][2]["data"]["qq"], self.store.user_id(USER_B))

    def test_full_group_message_without_mention(self) -> None:
        data = {
            "id": "ROBOT1.0_full",
            "author": {
                "member_openid": USER_A,
                "username": "小明",
                "member_role": "member",
            },
            "content": "今天天气不错",
            "group_openid": GROUP_OPENID,
            "timestamp": "2026-12-08T10:00:00+08:00",
        }
        payload, _ = event_to_onebot("GROUP_MESSAGE_CREATE", data, self.store, "6158788878435714165")
        assert payload is not None
        self.assertFalse(payload["to_me"])
        self.assertEqual(payload["message"][0], {"type": "text", "data": {"text": "今天天气不错"}})

    def test_full_group_message_mention_is_you(self) -> None:
        data = {
            "id": "ROBOT1.0_full_at",
            "author": {
                "member_openid": USER_A,
                "username": "小明",
                "member_role": "member",
            },
            "content": " 你好",
            "group_openid": GROUP_OPENID,
            "mentions": [{"is_you": True, "member_openid": "BOT", "username": "饼干"}],
            "timestamp": "2026-12-08T10:00:00+08:00",
        }
        payload, _ = event_to_onebot(
            "GROUP_MESSAGE_CREATE", data, self.store, "6158788878435714165", self_name="饼干"
        )
        assert payload is not None
        self.assertTrue(payload["to_me"])
        self.assertEqual(payload["message"][0], {"type": "at", "data": {"qq": "6158788878435714165"}})

    def test_private_event_with_image(self) -> None:
        data = {
            "id": "ROBOT1.0_private",
            "author": {"user_openid": USER_A, "username": "小红"},
            "content": "看图",
            "timestamp": "2026-10-23T10:00:00+08:00",
            "attachments": [
                {
                    "content_type": "image/jpeg",
                    "url": "https://example.com/a.jpg",
                    "filename": "a.jpg",
                    "width": 100,
                    "height": 100,
                }
            ],
        }
        payload, meta = event_to_onebot("C2C_MESSAGE_CREATE", data, self.store, "6158788878435714165")
        assert payload is not None
        self.assertEqual(payload["message_type"], "private")
        self.assertEqual(payload["sub_type"], "friend")
        self.assertNotIn("group_id", payload)
        self.assertEqual(payload["message"][1]["type"], "image")
        self.assertEqual(meta["scope"], "private")

    def test_outbound_at_and_reply(self) -> None:
        group = self.store.group_id(GROUP_OPENID)
        user = self.store.user_id(USER_B)
        message = self.store.message_id("ROBOT1.0_old", "group", GROUP_OPENID)
        out = build_outbound(
            [
                {"type": "text", "data": {"text": "回复 "}},
                {"type": "at", "data": {"qq": user}},
                {"type": "reply", "data": {"id": message}},
                {"type": "image", "data": {"file": "base64://aGVsbG8=", "name": "x.png"}},
            ],
            self.store,
        )
        assert out is not None
        self.assertEqual(out.text, f"回复 <@{USER_B}>")
        self.assertEqual(len(out.media), 1)
        self.assertEqual(out.media[0].file_type, 1)
        self.assertEqual(out.reply_official_id, "ROBOT1.0_old")

    def test_passive_reply_limit(self) -> None:
        config = BridgeConfig(passive_reply_seconds=300)
        store = IdStore(Path(self.tmp.name) / "passive.json")
        handler = ActionHandler(FakeAPI(), store, config)
        handler.remember_inbound(
            {"target_openid": GROUP_OPENID, "official_id": "ROBOT1.0_x", "timestamp": time.time()}
        )
        seqs = [handler._passive_payload(GROUP_OPENID) for _ in range(6)]
        self.assertEqual([item and item["msg_seq"] for item in seqs], [1, 2, 3, 4, 5, None])


class MaiBotSyncTests(unittest.TestCase):
    def test_updates_qq_account_and_keeps_backup(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config_path = Path(folder) / "bot_config.toml"
            original = '[bot]\nplatform = "qq"\nqq_account = "2323149549"\nnickname = "饼干"\n'
            config_path.write_text(original, encoding="utf-8")
            config = BridgeConfig(
                bot_id="6158788878435714165",
                maibot_config=str(config_path),
                update_maibot_account=True,
            )
            api = QQBotAPI(config, IdStore(Path(folder) / "ids.json"), lambda *_: None)  # type: ignore[arg-type]
            api.bot_id = "6158788878435714165"
            api._sync_maibot_account()
            updated = config_path.read_text(encoding="utf-8")
            self.assertIn('qq_account = "6158788878435714165"', updated)
            self.assertTrue((config_path.parent / "bot_config.toml.napcat-backup").exists())


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = BridgeConfig(
            onebot_host="127.0.0.1",
            onebot_port=33001,
            onebot_http_port=33004,
            onebot_token="test-token",
            data_dir=Path(self.tmp.name),
        )
        self.store = IdStore(Path(self.tmp.name) / "ids.json")
        self.api = FakeAPI()
        self.server = OneBotServer(self.config, self.store, self.api)
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        self.tmp.cleanup()

    async def test_action_roundtrip(self) -> None:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                "ws://127.0.0.1:33001/",
                headers={"Authorization": "Bearer test-token"},
            ) as ws:
                hello = await ws.receive_json(timeout=5)
                self.assertEqual(hello["meta_event_type"], "lifecycle")
                await ws.send_json({"action": "get_login_info", "params": {}, "echo": "e1"})
                response = await ws.receive_json(timeout=5)
                self.assertEqual(response["status"], "ok")
                self.assertEqual(response["echo"], "e1")
                self.assertEqual(response["data"]["nickname"], "测试机器人")

    async def test_auth_rejects_bad_token(self) -> None:
        async with aiohttp.ClientSession() as session:
            response = await session.get("http://127.0.0.1:33001/health")
            self.assertEqual(response.status, 200)
            with self.assertRaises(aiohttp.WSServerHandshakeError) as caught:
                await session.ws_connect("ws://127.0.0.1:33001/")
            self.assertEqual(caught.exception.status, 401)

    async def test_http_api_roundtrip(self) -> None:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": "Bearer test-token"}
            async with session.post("http://127.0.0.1:33004/get_login_info", json={}, headers=headers) as resp:
                data = await resp.json()
                self.assertEqual(resp.status, 200)
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["data"]["nickname"], "测试机器人")
            async with session.get("http://127.0.0.1:33004/get_group_list", headers=headers) as resp:
                data = await resp.json()
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["data"], [])
            async with session.post("http://127.0.0.1:33004/get_login_info", json={}) as resp:
                self.assertEqual(resp.status, 401)
            async with session.get("http://127.0.0.1:33001/health") as resp:
                health = await resp.json()
                self.assertTrue(health["ok"])
                self.assertIn("actions_ok", health)

    async def test_http_send_action(self) -> None:
        user = self.store.user_id(USER_A, "小明")
        headers = {"Authorization": "Bearer test-token"}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "http://127.0.0.1:33004/send_private_msg",
                headers=headers,
                json={"user_id": int(user), "message": [{"type": "text", "data": {"text": "经 HTTP 发送"}}]},
            ) as resp:
                data = await resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(self.api.sent[-1]["content"], "经 HTTP 发送")


class WebUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = BridgeConfig(
            onebot_host="127.0.0.1",
            onebot_port=33011,
            onebot_http_port=33012,
            webui_host="127.0.0.1",
            webui_port=33013,
            onebot_token="web-token",
            data_dir=Path(self.tmp.name),
        )
        self.store = IdStore(Path(self.tmp.name) / "ids.json")
        self.api = FakeAPI()
        self.bridge = OneBotServer(self.config, self.store, self.api)
        self.webui = WebUIServer(self.config, self.store, self.api, self.bridge)
        await self.bridge.start()
        await self.webui.start()

    async def asyncTearDown(self) -> None:
        await self.webui.stop()
        await self.bridge.stop()
        self.tmp.cleanup()

    async def test_index_login_and_auth(self) -> None:
        async with aiohttp.ClientSession() as session:
            async with session.get("http://127.0.0.1:33013/") as resp:
                html = await resp.text()
                self.assertEqual(resp.status, 200)
                self.assertIn("QQ Bot Bridge 控制台", html)
            async with session.get("http://127.0.0.1:33013/api/overview") as resp:
                self.assertEqual(resp.status, 401)
            async with session.post(
                "http://127.0.0.1:33013/api/login", json={"token": "wrong"}
            ) as resp:
                self.assertEqual(resp.status, 401)
            async with session.post(
                "http://127.0.0.1:33013/api/login", json={"token": "web-token"}
            ) as resp:
                self.assertTrue((await resp.json())["ok"])
            async with session.get(
                "http://127.0.0.1:33013/api/overview",
                headers={"X-WebUI-Token": "web-token"},
            ) as resp:
                data = await resp.json()
                self.assertTrue(data["ok"])
                self.assertEqual(data["bot_name"], "测试机器人")
                self.assertEqual(data["onebot_http_port"], 33012)

    async def test_send_from_web_panel(self) -> None:
        user = self.store.user_id(USER_A, "小明")
        headers = {"X-WebUI-Token": "web-token"}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "http://127.0.0.1:33013/api/send",
                headers=headers,
                json={"scope": "private", "target": user, "text": "网页发送测试"},
            ) as resp:
                data = await resp.json()
                self.assertTrue(data["success"], data)
                self.assertEqual(self.api.sent[-1]["content"], "网页发送测试")
            async with session.get("http://127.0.0.1:33013/api/events", headers=headers) as resp:
                self.assertTrue((await resp.json())["ok"])
            async with session.get("http://127.0.0.1:33013/api/logs?lines=20", headers=headers) as resp:
                self.assertTrue((await resp.json())["ok"])
            async with session.post(
                "http://127.0.0.1:33013/api/action",
                headers=headers,
                json={"action": "get_group_list", "params": {}},
            ) as resp:
                data = await resp.json()
                self.assertEqual(data["status"], "ok")


class ReverseWSTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_connects_out_and_answers_actions(self) -> None:
        messages: asyncio.Queue = asyncio.Queue()

        async def client_ws(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json()
            await messages.put(("hello", hello))
            await ws.send_json({"action": "get_login_info", "params": {}, "echo": "reverse-1"})
            response = await ws.receive_json()
            await messages.put(("response", response))
            await asyncio.sleep(1)
            await ws.close()
            return ws

        client_app = web.Application()
        client_app.router.add_get("/ws", client_ws)
        client_runner = web.AppRunner(client_app)
        await client_runner.setup()
        await web.TCPSite(client_runner, "127.0.0.1", 33021).start()

        with tempfile.TemporaryDirectory() as folder:
            config = BridgeConfig(
                onebot_host="127.0.0.1",
                onebot_port=33022,
                onebot_http_port=33023,
                onebot_token="rev-token",
                reverse_ws_urls=["ws://127.0.0.1:33021/ws"],
                data_dir=Path(folder),
            )
            api = FakeAPI()
            bridge = OneBotServer(config, IdStore(Path(folder) / "ids.json"), api)
            await bridge.start()
            try:
                kind, hello = await asyncio.wait_for(messages.get(), timeout=5)
                self.assertEqual(kind, "hello")
                self.assertEqual(hello["post_type"], "meta_event")
                kind, response = await asyncio.wait_for(messages.get(), timeout=5)
                self.assertEqual(kind, "response")
                self.assertEqual(response["echo"], "reverse-1")
                self.assertEqual(response["status"], "ok")
                self.assertEqual(response["data"]["nickname"], "测试机器人")
            finally:
                await bridge.stop()
                await client_runner.cleanup()


if __name__ == "__main__":
    unittest.main()
