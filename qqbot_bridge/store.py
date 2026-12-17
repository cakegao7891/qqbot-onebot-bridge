"""Stable numeric-ID mapping between QQ OpenIDs and OneBot IDs.

Official QQ bots never expose an ordinary QQ group number or QQ user number.
They expose opaque OpenIDs.  NapCat/OneBot clients such as MaiBot insist on
positive integer IDs, so this module derives deterministic 63-bit numeric IDs
from each OpenID and persists the reverse mapping.

If you want a friendly, stable group number for allow/deny lists, put an alias
in config.toml:

    [aliases.groups]
    "900001" = "THE_REAL_GROUP_OPENID"

The bridge then reports 900001 as the group_id instead of the derived hash.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any


def stable_numeric_id(namespace: str, value: str) -> str:
    """Return a deterministic positive 63-bit decimal ID."""

    digest = hashlib.sha256(f"{namespace}:{value}".encode("utf-8")).digest()
    number = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
    return str(number or 1)


@dataclass(slots=True)
class MessageRecord:
    message_id: str
    official_id: str
    scope: str  # "group" | "private"
    target_openid: str  # group_openid or user_openid
    user_openid: str = ""
    ref_idx: str = ""
    timestamp: float = 0.0
    text: str = ""


class IdStore:
    """Persistent OpenID <-> numeric-ID registry."""

    def __init__(
        self,
        path: str | Path,
        group_aliases: dict[str, str] | None = None,
        user_aliases: dict[str, str] | None = None,
    ) -> None:
        self.path = Path(path)
        self.group_aliases = dict(group_aliases or {})
        self.user_aliases = dict(user_aliases or {})
        self._lock = threading.RLock()
        self.groups: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self._message_counter = 0
        self._load()

    # ------------------------------------------------------------------ I/O
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw.get("groups"), dict):
            self.groups = {str(k): v for k, v in raw["groups"].items() if isinstance(v, dict)}
        if isinstance(raw.get("users"), dict):
            self.users = {str(k): v for k, v in raw["users"].items() if isinstance(v, dict)}
        if isinstance(raw.get("messages"), dict):
            self.messages = {str(k): v for k, v in raw["messages"].items() if isinstance(v, dict)}

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "groups": self.groups,
                "users": self.users,
                "messages": self.messages,
            }
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    # --------------------------------------------------------------- groups
    def _alias_for(self, openid: str, aliases: dict[str, str]) -> str:
        for alias, candidate in aliases.items():
            if candidate == openid:
                return alias
        return ""

    def group_id(self, openid: str, name: str = "") -> str:
        openid = (openid or "").strip()
        if not openid:
            return ""
        with self._lock:
            for numeric, entry in self.groups.items():
                if entry.get("openid") == openid:
                    if name and not entry.get("name"):
                        entry["name"] = name
                        self.save()
                    return numeric
            alias = self._alias_for(openid, self.group_aliases)
            numeric = alias or stable_numeric_id("group", openid)
            self.groups[numeric] = {"openid": openid, "name": name or f"QQ群 {numeric}"}
            self.save()
            return numeric

    def group_openid(self, numeric: str | int) -> str:
        text = str(numeric).strip()
        if not text:
            return ""
        entry = self.groups.get(text)
        if entry and entry.get("openid"):
            return str(entry["openid"])
        if text in self.group_aliases:
            return self.group_aliases[text]
        # Permit callers that already hold an OpenID.
        if len(text) >= 24 and not text.isdigit():
            return text
        return ""

    def group_name(self, numeric: str | int) -> str:
        entry = self.groups.get(str(numeric))
        return str(entry.get("name") or "") if entry else ""

    def set_group_name(self, numeric: str | int, name: str) -> None:
        numeric = str(numeric)
        entry = self.groups.setdefault(numeric, {"openid": "", "name": ""})
        if name and entry.get("name") != name:
            entry["name"] = name
            self.save()

    def list_groups(self) -> list[dict[str, Any]]:
        result = []
        for numeric, entry in self.groups.items():
            if not entry.get("openid"):
                continue
            result.append(
                {
                    "group_id": int(numeric),
                    "group_name": entry.get("name") or f"QQ群 {numeric}",
                    "member_count": int(entry.get("member_count") or 0),
                    "max_member_count": int(entry.get("max_member_count") or 0),
                }
            )
        return result

    # ---------------------------------------------------------------- users
    def user_id(self, openid: str, nickname: str = "", role: str = "") -> str:
        openid = (openid or "").strip()
        if not openid:
            return ""
        with self._lock:
            for numeric, entry in self.users.items():
                if entry.get("openid") == openid:
                    changed = False
                    if nickname and not entry.get("nickname"):
                        entry["nickname"] = nickname
                        changed = True
                    if role and entry.get("role") != role:
                        entry["role"] = role
                        changed = True
                    if changed:
                        self.save()
                    return numeric
            alias = self._alias_for(openid, self.user_aliases)
            numeric = alias or stable_numeric_id("user", openid)
            self.users[numeric] = {
                "openid": openid,
                "nickname": nickname or f"QQ用户 {numeric}",
                "role": role or "member",
            }
            self.save()
            return numeric

    def user_openid(self, numeric: str | int) -> str:
        text = str(numeric).strip()
        if not text:
            return ""
        entry = self.users.get(text)
        if entry and entry.get("openid"):
            return str(entry["openid"])
        if text in self.user_aliases:
            return self.user_aliases[text]
        if len(text) >= 24 and not text.isdigit():
            return text
        return ""

    def user_info(self, numeric: str | int) -> dict[str, Any]:
        entry = self.users.get(str(numeric), {})
        return dict(entry)

    def list_users(self) -> list[dict[str, Any]]:
        result = []
        for numeric, entry in self.users.items():
            if not entry.get("openid"):
                continue
            result.append(
                {
                    "user_id": int(numeric),
                    "nickname": entry.get("nickname") or f"QQ用户 {numeric}",
                    "remark": "",
                }
            )
        return result

    # ------------------------------------------------------------- messages
    def message_id(
        self,
        official_id: str,
        scope: str,
        target_openid: str,
        user_openid: str = "",
        ref_idx: str = "",
        text: str = "",
    ) -> str:
        with self._lock:
            for numeric, entry in self.messages.items():
                if entry.get("official_id") == official_id and entry.get("scope") == scope:
                    return numeric
            self._message_counter = (self._message_counter + 1) % 1000
            numeric = str((time.time_ns() // 1_000_000) * 1000 + self._message_counter)
            self.messages[numeric] = {
                "official_id": official_id,
                "scope": scope,
                "target_openid": target_openid,
                "user_openid": user_openid,
                "ref_idx": ref_idx,
                "timestamp": time.time(),
                "text": text[:200],
            }
            if len(self.messages) > 5000:
                for key in list(self.messages)[: len(self.messages) - 5000]:
                    self.messages.pop(key, None)
            self.save()
            return numeric

    def message(self, numeric: str | int) -> MessageRecord | None:
        entry = self.messages.get(str(numeric))
        if not entry:
            return None
        return MessageRecord(
            message_id=str(numeric),
            official_id=str(entry.get("official_id") or ""),
            scope=str(entry.get("scope") or ""),
            target_openid=str(entry.get("target_openid") or ""),
            user_openid=str(entry.get("user_openid") or ""),
            ref_idx=str(entry.get("ref_idx") or ""),
            timestamp=float(entry.get("timestamp") or 0.0),
            text=str(entry.get("text") or ""),
        )
