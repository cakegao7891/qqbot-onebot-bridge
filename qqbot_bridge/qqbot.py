"""Minimal async client for the official QQ bot OpenAPI + WebSocket gateway."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable

import aiohttp

from .config import BridgeConfig
from .convert import MediaItem
from .store import IdStore

LOG = logging.getLogger("qqbot.api")


class QQBotError(RuntimeError):
    def __init__(self, message: str, code: int | str = 0, status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class QQBotAPI:
    """Owns the access token, REST calls, gateway session and reconnects."""

    def __init__(
        self,
        config: BridgeConfig,
        store: IdStore,
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]],
    ) -> None:
        self.config = config
        self.store = store
        self.on_event = on_event
        self.session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._token = ""
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._session_id = ""
        self._seq: int | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_interval = 45.0
        self._hello = asyncio.Event()
        self._seen: set[str] = set()
        self._seen_order: list[str] = []
        self.ready = False
        self.bot_id = config.bot_id or "1000000000"
        self.bot_name = "QQBot"
        self.last_error = ""

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._closed = False
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_read=90)
        )
        self._task = asyncio.create_task(self._run_forever(), name="qqbot.gateway")

    async def stop(self) -> None:
        self._closed = True
        task = self._task
        self._task = None
        ws = self._ws
        if ws is not None and not ws.closed:
            await ws.close()
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.session is not None:
            await self.session.close()
            self.session = None
        self.ready = False

    @property
    def online(self) -> bool:
        return self.ready and self._ws is not None and not self._ws.closed

    # ---------------------------------------------------------------- token
    async def access_token(self, force: bool = False) -> str:
        if not self.config.configured:
            raise QQBotError("尚未配置 qqbot.appid / qqbot.secret", "NOT_CONFIGURED")
        async with self._token_lock:
            now = time.time()
            if not force and self._token and now < self._token_expires_at - 60:
                return self._token
            if self.session is None:
                raise QQBotError("HTTP session 尚未初始化")
            body = {"appId": self.config.appid, "clientSecret": self.config.secret}
            try:
                async with self.session.post(self.config.token_url, json=body) as response:
                    data = await self._json(response)
            except aiohttp.ClientError as exc:
                raise QQBotError(f"获取 access_token 网络错误: {exc}") from exc
            token = str(data.get("access_token") or "").strip()
            if not token:
                raise QQBotError(
                    f"获取 access_token 失败: {data.get('message') or data.get('code') or data}",
                    data.get("code", 0),
                )
            try:
                expires = int(data.get("expires_in") or 7200)
            except (TypeError, ValueError):
                expires = 7200
            self._token = token
            self._token_expires_at = now + max(60, expires)
            LOG.info("已获取官方机器人 access_token（%ss 有效）", expires)
            return token

    # -------------------------------------------------------------- REST API
    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        retry_auth: bool = True,
    ) -> Any:
        if self.session is None:
            raise QQBotError("HTTP session 尚未初始化")
        token = await self.access_token()
        url = f"{self.config.api_base}{path}"
        headers = {
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": self.config.appid,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.config.request_timeout)
        try:
            async with self.session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=timeout,
            ) as response:
                data = await self._json(response)
                if response.status in {401, 403} and retry_auth:
                    LOG.warning("官方接口返回 %s，刷新 access_token 后重试一次", response.status)
                    await self.access_token(force=True)
                    return await self.request(
                        method,
                        path,
                        json_body=json_body,
                        params=params,
                        retry_auth=False,
                    )
                if response.status >= 400:
                    code = data.get("code") or data.get("err_code") or response.status
                    message = data.get("message") or data.get("msg") or response.reason
                    raise QQBotError(f"{method} {path} 失败: {message}", code, response.status)
                if isinstance(data, dict) and data.get("code") not in (None, 0, "0"):
                    raise QQBotError(
                        f"{method} {path} 失败: {data.get('message') or data.get('msg') or data}",
                        data.get("code"),
                    )
                return data
        except aiohttp.ClientError as exc:
            raise QQBotError(f"{method} {path} 网络错误: {exc}") from exc

    @staticmethod
    async def _json(response: aiohttp.ClientResponse) -> Any:
        text = await response.text()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {"message": text[:500]}

    async def gateway(self) -> str:
        data = await self.request("GET", "/gateway")
        url = str(data.get("url") or "").strip()
        if not url:
            raise QQBotError(f"获取 gateway 失败: {data}")
        return url

    # ------------------------------------------------------------- sending
    async def send_text(
        self,
        scope: str,
        target_openid: str,
        content: str,
        passive: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"msg_type": 0, "content": content[:1900]}
        if passive:
            body.update(passive)
        return await self._send(scope, target_openid, body)

    async def send_media(
        self,
        scope: str,
        target_openid: str,
        item: MediaItem,
        passive: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        upload = await self.upload_media(scope, target_openid, item)
        file_info = str(upload.get("file_info") or "").strip()
        if not file_info:
            raise QQBotError(f"上传媒体未返回 file_info: {upload}")
        body: dict[str, Any] = {"msg_type": 7, "media": {"file_info": file_info}}
        if passive:
            body.update(passive)
        return await self._send(scope, target_openid, body)

    async def _send(self, scope: str, target_openid: str, body: dict[str, Any]) -> dict[str, Any]:
        if scope == "group":
            path = f"/v2/groups/{target_openid}/messages"
        else:
            path = f"/v2/users/{target_openid}/messages"
        data = await self.request("POST", path, json_body=body)
        if not isinstance(data, dict):
            return {}
        return data

    async def delete_message(self, scope: str, target_openid: str, official_id: str) -> None:
        if scope == "group":
            path = f"/v2/groups/{target_openid}/messages/{official_id}"
        else:
            path = f"/v2/users/{target_openid}/messages/{official_id}"
        await self.request("DELETE", path)

    async def upload_media(
        self,
        scope: str,
        target_openid: str,
        item: MediaItem,
    ) -> dict[str, Any]:
        """Upload a URL or a local/base64 payload, returning ``file_info``."""

        source = item.source.strip()
        if source.startswith("base64://"):
            raw = base64.b64decode(source[len("base64://") :])
            return await self._upload_bytes(scope, target_openid, item, raw)
        if source.startswith("data:") and ";base64," in source:
            raw = base64.b64decode(source.split(";base64,", 1)[1])
            return await self._upload_bytes(scope, target_openid, item, raw)
        if source.startswith(("http://", "https://")):
            if scope == "group":
                path = f"/v2/groups/{target_openid}/files"
            else:
                path = f"/v2/users/{target_openid}/files"
            body = {"file_type": item.file_type, "url": source, "srv_send_msg": False}
            return await self.request("POST", path, json_body=body)
        path = Path(source)
        if path.exists():
            return await self._upload_bytes(scope, target_openid, item, path.read_bytes())
        raise QQBotError(f"不支持的媒体来源: {source[:120]}")

    async def _upload_bytes(
        self,
        scope: str,
        target_openid: str,
        item: MediaItem,
        raw: bytes,
    ) -> dict[str, Any]:
        if not raw:
            raise QQBotError("媒体内容为空")
        name = item.name or "file.bin"
        if "." not in name:
            guessed = mimetypes.guess_extension("image/png" if item.file_type == 1 else "application/octet-stream")
            name += guessed or ".bin"
        md5 = hashlib.md5(raw).hexdigest()
        sha1 = hashlib.sha1(raw).hexdigest()
        md5_10m = hashlib.md5(raw[:10002432]).hexdigest()
        if scope == "group":
            prepare_path = f"/v2/groups/{target_openid}/upload_prepare"
            finish_path = f"/v2/groups/{target_openid}/upload_part_finish"
            files_path = f"/v2/groups/{target_openid}/files"
        else:
            prepare_path = f"/v2/users/{target_openid}/upload_prepare"
            finish_path = f"/v2/users/{target_openid}/upload_part_finish"
            files_path = f"/v2/users/{target_openid}/files"

        # The official API accepts direct base64 up to 5 MiB and this path is
        # considerably more reliable than chunked merge for small images.
        if len(raw) <= 5 * 1024 * 1024:
            direct = await self.request(
                "POST",
                files_path,
                json_body={
                    "file_type": item.file_type,
                    "file_name": name,
                    "file_data": base64.b64encode(raw).decode("ascii"),
                },
            )
            if direct.get("file_info"):
                return direct

        prepare = await self.request(
            "POST",
            prepare_path,
            json_body={
                "file_type": item.file_type,
                "file_size": str(len(raw)),
                "file_name": name,
                "md5": md5,
                "sha1": sha1,
                "md5_10m": md5_10m,
            },
        )
        upload_id = str(prepare.get("upload_id") or "").strip()
        if not upload_id:
            raise QQBotError(f"upload_prepare 未返回 upload_id: {prepare}")
        parts = prepare.get("parts")
        if not isinstance(parts, list) or not parts:
            raise QQBotError(f"upload_prepare 未返回分片: {prepare}")

        for part in parts:
            if not isinstance(part, dict):
                continue
            index = int(part.get("index") or 0)
            presigned = str(part.get("presigned_url") or "").strip()
            block_size = int(part.get("block_size") or 0) or (5 * 1024 * 1024)
            chunk = raw[index * block_size : (index + 1) * block_size]
            if not presigned:
                raise QQBotError("upload_prepare 分片缺少 presigned_url")
            async with self.session.put(presigned, data=chunk) as put_response:
                if put_response.status >= 400:
                    text = await put_response.text()
                    raise QQBotError(f"分片 {index} 上传失败: HTTP {put_response.status} {text[:200]}")
            await self.request(
                "POST",
                finish_path,
                json_body={
                    "upload_id": upload_id,
                    "part_index": index,
                    "block_size": str(len(chunk)),
                    "md5": hashlib.md5(chunk).hexdigest(),
                },
            )

        return await self.request(
            "POST",
            files_path,
            json_body={
                "file_type": item.file_type,
                "file_name": name,
                "upload_id": upload_id,
                "srv_send_msg": False,
            },
        )

    # ---------------------------------------------------------- gateway loop
    async def _run_forever(self) -> None:
        backoff = 2.0
        while not self._closed:
            if not self.config.configured:
                self.ready = False
                self.last_error = "未配置 AppID/AppSecret"
                LOG.error("未配置 qqbot.appid/qqbot.secret；请在 config.toml 或环境变量中填写")
                await asyncio.sleep(30)
                continue
            try:
                await self._connect_once()
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except QQBotError as exc:
                self.last_error = str(exc)
                self.ready = False
                LOG.error("官方机器人连接失败: %s", exc)
                if exc.code in {4004, 4013, 4014, 4914, 4915}:
                    await asyncio.sleep(30)
                else:
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 1.7)
            except Exception as exc:  # noqa: BLE001 - keep the bridge alive
                self.last_error = str(exc)
                self.ready = False
                LOG.exception("官方机器人连接异常: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.7)
            finally:
                self.ready = False
                if self._ws is not None and not self._ws.closed:
                    await self._ws.close()
                self._ws = None

    async def _connect_once(self) -> None:
        gateway = await self.gateway()
        assert self.session is not None
        async with self.session.ws_connect(gateway, heartbeat=None, max_msg_size=0) as ws:
            self._ws = ws
            self._hello = asyncio.Event()
            LOG.info("已连接 QQ 官方 WebSocket gateway")
            heartbeat = asyncio.create_task(self._heartbeat_loop(ws), name="qqbot.heartbeat")
            try:
                async for message in ws:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        await self._on_payload(json.loads(message.data))
                    elif message.type in {
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.ERROR,
                    }:
                        break
            finally:
                heartbeat.cancel()
                try:
                    await heartbeat
                except (asyncio.CancelledError, Exception):
                    pass
                self._ws = None
                self.ready = False

    async def _on_payload(self, payload: dict[str, Any]) -> None:
        op = payload.get("op")
        if op == 10:
            data = payload.get("d") if isinstance(payload.get("d"), dict) else {}
            try:
                self._heartbeat_interval = max(5.0, float(data.get("heartbeat_interval", 45000)) / 1000.0)
            except (TypeError, ValueError):
                self._heartbeat_interval = 45.0
            self._hello.set()
            ws = self._ws
            if ws is None:
                return
            if self._session_id and self._seq is not None:
                LOG.info("尝试恢复 QQ gateway 会话")
                await self.resume(ws)
            else:
                await self.identify(ws)
            # A live authenticated gateway is enough to keep the OneBot
            # heartbeat "online"; otherwise every op=7 reconnect leaves the
            # adapter thinking the bot is offline until the next group event.
            self.ready = True
            self.last_error = ""
            return
        if op == 11:
            return
        if op == 7:
            LOG.warning("QQ gateway 要求重连")
            ws = self._ws
            if ws is not None:
                await ws.close()
            return
        if op == 9:
            LOG.warning("QQ gateway 会话失效，将重新 identify")
            self._session_id = ""
            self._seq = None
            ws = self._ws
            if ws is not None:
                await ws.close()
            return
        if op == 1:
            # The gateway asks for an immediate heartbeat.
            if self._ws is not None:
                await self._send_heartbeat(self._ws)
            return
        if op != 0:
            return

        seq = payload.get("s")
        if isinstance(seq, int):
            self._seq = seq
        event_type = str(payload.get("t") or "")
        data = payload.get("d")
        if not isinstance(data, dict):
            return

        # Any dispatch proves the gateway session is alive.  QQ sometimes
        # withholds RESUMED after a resume, so relying only on READY/RESUMED
        # leaves ready=false while events keep flowing; the adapter heartbeat
        # then disables the gateway route and MaiBot falls back to the legacy
        # send chain.
        if not self.ready:
            LOG.info("收到网关事件 %s，恢复 online 状态", event_type or "<unknown>")
        self.ready = True
        self.last_error = ""

        if event_type == "READY":
            user = data.get("user") if isinstance(data.get("user"), dict) else {}
            self._session_id = str(data.get("session_id") or "")
            bot_id = str(user.get("id") or "").strip()
            if bot_id:
                self.bot_id = bot_id
            self.bot_name = str(user.get("username") or "QQBot")
            self.ready = True
            self.last_error = ""
            LOG.info("官方机器人已就绪: %s (%s), session=%s", self.bot_name, self.bot_id, self._session_id)
            self._sync_maibot_account()
            return
        if event_type == "RESUMED":
            self.ready = True
            LOG.info("QQ gateway 会话已恢复")
            return

        dedupe = f"{event_type}:{data.get('id') or ''}:{data.get('group_openid') or ''}"
        if data.get("id"):
            if dedupe in self._seen:
                return
            self._seen.add(dedupe)
            self._seen_order.append(dedupe)
            if len(self._seen_order) > 4000:
                for old in self._seen_order[:2000]:
                    self._seen.discard(old)
                del self._seen_order[:2000]
        try:
            await self.on_event(event_type, data)
        except Exception:  # noqa: BLE001
            LOG.exception("处理官方事件 %s 失败", event_type)

    def _sync_maibot_account(self) -> None:
        """Optionally update MaiBot's qq_account after READY."""

        if not self.config.update_maibot_account or not self.config.maibot_config or not self.bot_id:
            return
        path = Path(self.config.maibot_config)
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if not path.exists():
            LOG.warning("MaiBot 配置不存在，跳过 qq_account 同步: %s", path)
            return
        try:
            text = path.read_text(encoding="utf-8")
            pattern = re.compile(r'(?m)^(\s*qq_account\s*=\s*)"[^"]*"')
            if not pattern.search(text):
                LOG.warning("MaiBot 配置中未找到 qq_account，跳过同步: %s", path)
                return
            updated = pattern.sub(lambda match: f'{match.group(1)}"{self.bot_id}"', text, count=1)
            if updated != text:
                backup = path.with_suffix(path.suffix + ".napcat-backup")
                if not backup.exists():
                    backup.write_text(text, encoding="utf-8")
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(updated, encoding="utf-8")
                tmp.replace(path)
                LOG.info("已把 MaiBot 的 qq_account 更新为官方机器人 ID: %s（原配置备份 %s）", self.bot_id, backup.name)
        except OSError as exc:
            LOG.warning("同步 MaiBot qq_account 失败: %s", exc)

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        # Wait for Hello so we know the interval.
        try:
            await asyncio.wait_for(self._hello.wait(), timeout=30)
            while not ws.closed:
                await asyncio.sleep(self._heartbeat_interval)
                await self._send_heartbeat(ws)
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def _send_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        if ws.closed:
            return
        await ws.send_json({"op": 1, "d": self._seq})

    # -------------------------------------------------------------- identify
    async def identify(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        token = await self.access_token()
        await ws.send_json(
            {
                "op": 2,
                "d": {
                    "token": f"QQBot {token}",
                    "intents": 1 << 25,
                    "shard": [0, 1],
                    "properties": {
                        "$os": "windows",
                        "$browser": "qqbot-napcat-bridge",
                        "$device": "qqbot-napcat-bridge",
                    },
                },
            }
        )

    async def resume(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        token = await self.access_token()
        await ws.send_json(
            {
                "op": 6,
                "d": {
                    "token": f"QQBot {token}",
                    "session_id": self._session_id,
                    "seq": self._seq or 0,
                },
            }
        )
