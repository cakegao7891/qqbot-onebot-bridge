"""NapCat-compatible OneBot v11 action handler."""

from __future__ import annotations

import logging
import time
from typing import Any

from .config import BridgeConfig
from .convert import build_outbound
from .qqbot import QQBotAPI, QQBotError
from .store import IdStore

LOG = logging.getLogger("qqbot.onebot")


class UnsupportedAction(RuntimeError):
    pass


class ActionHandler:
    """Implements the subset of OneBot v11 used by MaiBot's NapCat adapter."""

    def __init__(self, api: QQBotAPI, store: IdStore, config: BridgeConfig) -> None:
        self.api = api
        self.store = store
        self.config = config
        self._passive: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------- passive
    def remember_inbound(self, meta: dict[str, Any]) -> None:
        target = str(meta.get("target_openid") or "")
        official_id = str(meta.get("official_id") or "")
        if not target or not official_id:
            return
        self._passive[target] = {
            "official_id": official_id,
            "timestamp": float(meta.get("timestamp") or time.time()),
            "seq": 0,
        }

    def _passive_payload(self, target_openid: str) -> dict[str, Any] | None:
        item = self._passive.get(target_openid)
        if not item:
            return None
        if time.time() - float(item.get("timestamp") or 0) > self.config.passive_reply_seconds:
            self._passive.pop(target_openid, None)
            return None
        seq = int(item.get("seq") or 0) + 1
        if seq > 5:
            # Official QQ allows at most five passive replies per inbound msg.
            return None
        item["seq"] = seq
        return {"msg_id": str(item["official_id"]), "msg_seq": seq}

    # ---------------------------------------------------------------- main
    async def handle(self, action: str, params: dict[str, Any]) -> Any:
        action = (action or "").strip()
        if action == "get_login_info":
            return {"user_id": int(self.api.bot_id) if self.api.bot_id.isdigit() else 1000000000, "nickname": self.api.bot_name}
        if action == "get_version_info":
            return {
                "app_name": "qqbot-napcat-bridge",
                "app_version": "1.1.0",
                "protocol_version": "v11",
                "qqnt_version": "official-bot",
            }
        if action == "get_status":
            return {
                "online": self.api.online,
                "good": self.api.online,
                "retcode": 0 if self.api.online else 1,
                "msg": self.api.last_error or ("ok" if self.api.online else "官方机器人未连接"),
            }
        if action == "can_send_image":
            return {"yes": True}
        if action == "can_send_record":
            return {"yes": True}
        if action == "get_cookies":
            return {"cookies": ""}
        if action == "get_csrf_token":
            return {"token": 0}
        if action == "get_group_list":
            return self.store.list_groups()
        if action == "get_friend_list":
            return self.store.list_users()
        if action == "get_group_info":
            return await self._get_group_info(params)
        if action == "get_group_detail_info":
            return await self._get_group_detail_info(params)
        if action == "get_group_member_info":
            return self._get_group_member_info(params)
        if action == "get_group_member_list":
            return self.store.list_users()
        if action == "get_stranger_info":
            return self._get_stranger_info(params)
        if action == "get_msg":
            return self._get_msg(params)
        if action == "delete_msg":
            return await self._delete_msg(params)
        if action == "send_msg":
            return await self._send_msg(params)
        if action == "send_group_msg":
            return await self._send_to("group", params)
        if action == "send_private_msg":
            return await self._send_to("private", params)
        if action == "get_group_at_all_remain":
            return {
                "can_at_all": False,
                "remain_at_all_count_for_group": 0,
                "remain_at_all_count_for_uin": 0,
            }
        if action == "send_like":
            raise UnsupportedAction("QQ 官方机器人不支持名片点赞")
        if action == "send_poke":
            raise UnsupportedAction("QQ 官方机器人不支持戳一戳")
        if action == "set_group_ban":
            raise UnsupportedAction("QQ 官方机器人接口不支持群禁言（如已申请白名单请自行扩展）")
        if action == "set_group_kick":
            raise UnsupportedAction("QQ 官方机器人接口不支持踢人")
        if action == "set_group_card":
            raise UnsupportedAction("QQ 官方机器人接口不支持设置群名片")
        if action == "set_group_name":
            raise UnsupportedAction("QQ 官方机器人接口不支持修改群名")
        if action == "set_group_admin":
            raise UnsupportedAction("QQ 官方机器人接口不支持设置管理员")
        if action == "set_group_leave":
            raise UnsupportedAction("QQ 官方机器人接口不支持主动退群")
        if action == "set_group_whole_ban":
            raise UnsupportedAction("QQ 官方机器人接口不支持全员禁言")
        if action == "get_forward_msg":
            raise UnsupportedAction("QQ 官方机器人不提供 NapCat 合并转发读取接口")
        if action == "send_group_forward_msg":
            raise UnsupportedAction("QQ 官方机器人不支持 NapCat 合并转发")
        if action == "send_private_forward_msg":
            raise UnsupportedAction("QQ 官方机器人不支持 NapCat 合并转发")
        if action == "get_image":
            raise UnsupportedAction("QQ 官方机器人不提供 get_image")
        if action == "get_record":
            raise UnsupportedAction("QQ 官方机器人不提供 get_record")
        if action == "get_group_file_system_info":
            raise UnsupportedAction("QQ 官方机器人不提供群文件 API")
        if action == "get_group_root_files":
            raise UnsupportedAction("QQ 官方机器人不提供群文件 API")
        raise UnsupportedAction(f"QQ 官方机器人桥接暂不支持动作: {action}")

    # ------------------------------------------------------------- queries
    async def _get_group_info(self, params: dict[str, Any]) -> dict[str, Any]:
        numeric = str(params.get("group_id") or "").strip()
        openid = self.store.group_openid(numeric)
        info: dict[str, Any] = {}
        if openid:
            try:
                info = await self.api.request("GET", f"/v2/groups/{openid}/info")
            except QQBotError as exc:
                LOG.debug("get_group_info 官方接口不可用: %s", exc)
        name = str(info.get("group_name") or self.store.group_name(numeric) or f"QQ群 {numeric}")
        if numeric:
            self.store.set_group_name(numeric, name)
        return {
            "group_id": int(numeric) if numeric.isdigit() else 0,
            "group_name": name,
            "member_count": int(info.get("group_member_num") or 0),
            "max_member_count": 0,
        }

    async def _get_group_detail_info(self, params: dict[str, Any]) -> dict[str, Any]:
        info = await self._get_group_info(params)
        info.update(
            {
                "group_memo": "",
                "group_create_time": 0,
                "group_level": 0,
                "max_member_count": 0,
            }
        )
        return info

    def _get_group_member_info(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = str(params.get("group_id") or "").strip()
        user_id = str(params.get("user_id") or "").strip()
        entry = self.store.user_info(user_id)
        nickname = str(entry.get("nickname") or f"QQ用户 {user_id}")
        return {
            "group_id": int(group_id) if group_id.isdigit() else 0,
            "user_id": int(user_id) if user_id.isdigit() else 0,
            "nickname": nickname,
            "card": nickname,
            "role": str(entry.get("role") or "member"),
            "join_time": 0,
            "last_sent_time": 0,
        }

    def _get_stranger_info(self, params: dict[str, Any]) -> dict[str, Any]:
        user_id = str(params.get("user_id") or "").strip()
        entry = self.store.user_info(user_id)
        return {
            "user_id": int(user_id) if user_id.isdigit() else 0,
            "nickname": str(entry.get("nickname") or f"QQ用户 {user_id}"),
            "sex": "unknown",
            "age": 0,
        }

    def _get_msg(self, params: dict[str, Any]) -> dict[str, Any]:
        message_id = str(params.get("message_id") or "").strip()
        record = self.store.message(message_id)
        if record is None:
            raise UnsupportedAction("消息不在桥接缓存中")
        if record.user_openid:
            user_numeric = next(
                (key for key, value in self.store.users.items() if value.get("openid") == record.user_openid),
                "",
            )
            user = self.store.user_info(user_numeric) if user_numeric else {}
            user_id = int(user_numeric) if user_numeric.isdigit() else 0
        else:
            user = {}
            user_id = 0
        return {
            "message_id": int(record.message_id),
            "real_id": record.official_id,
            "time": int(record.timestamp),
            "message_type": "group" if record.scope == "group" else "private",
            "sender": {
                "user_id": user_id,
                "nickname": str(user.get("nickname") or ""),
            },
            "message": [{"type": "text", "data": {"text": record.text}}],
            "raw_message": record.text,
        }

    async def _delete_msg(self, params: dict[str, Any]) -> None:
        message_id = str(params.get("message_id") or "").strip()
        record = self.store.message(message_id)
        if record is None:
            raise UnsupportedAction("消息不在桥接缓存中，无法撤回")
        await self.api.delete_message(record.scope, record.target_openid, record.official_id)

    # ------------------------------------------------------------- sending
    async def _send_msg(self, params: dict[str, Any]) -> dict[str, Any]:
        if str(params.get("group_id") or "").strip():
            return await self._send_to("group", params)
        if str(params.get("user_id") or "").strip():
            return await self._send_to("private", params)
        message_type = str(params.get("message_type") or "").strip()
        if message_type in {"group", "private"}:
            return await self._send_to(message_type, params)
        raise UnsupportedAction("send_msg 缺少 group_id/user_id/message_type")

    async def _send_to(self, scope: str, params: dict[str, Any]) -> dict[str, Any]:
        if scope == "group":
            numeric = str(params.get("group_id") or "").strip()
            target_openid = self.store.group_openid(numeric)
            label = f"群 {numeric}"
        else:
            numeric = str(params.get("user_id") or "").strip()
            target_openid = self.store.user_openid(numeric)
            label = f"用户 {numeric}"
        if not target_openid:
            raise UnsupportedAction(f"未知的 {label}，请先收到该目标的消息或配置 aliases")

        outbound = build_outbound(params.get("message"), self.store)
        if not outbound.text and not outbound.media:
            raise UnsupportedAction("消息为空")
        LOG.info("发送 %s -> %s: text=%r media=%d", scope, target_openid, outbound.text[:80], len(outbound.media))

        responses: list[dict[str, Any]] = []
        if outbound.text:
            passive = self._passive_payload(target_openid)
            responses.append(await self.api.send_text(scope, target_openid, outbound.text, passive))
            LOG.info("文本已发送: official_id=%s passive=%s", responses[-1].get("id") if responses[-1] else "", bool(passive))
        for media in outbound.media:
            passive = self._passive_payload(target_openid)
            responses.append(await self.api.send_media(scope, target_openid, media, passive))
            LOG.info("媒体已发送: kind=%s official_id=%s", media.kind, responses[-1].get("id") if responses[-1] else "")
        last = responses[-1] if responses else {}
        official_id = str(last.get("id") or "").strip() if isinstance(last, dict) else ""
        pseudo = ""
        if official_id:
            pseudo = self.store.message_id(official_id, scope, target_openid, self.api.bot_id, "", outbound.text)
        return {
            "message_id": int(pseudo) if pseudo.isdigit() else 0,
            "real_id": official_id,
        }
