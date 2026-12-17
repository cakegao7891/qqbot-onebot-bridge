"""OneBot v11 <-> QQ official-bot event/message conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
import time
from typing import Any, Iterable

from .store import IdStore

AT_PATTERN = re.compile(r"<@([^>]+)>")
CQ_PATTERN = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\]]*)?)\]")


@dataclass(slots=True)
class MediaItem:
    file_type: int
    name: str
    source: str  # http(s) URL, local path, or base64://...
    kind: str = "image"


@dataclass(slots=True)
class OutboundMessage:
    text: str = ""
    media: list[MediaItem] = field(default_factory=list)
    reply_official_id: str = ""
    ref_idx: str = ""


def _timestamp(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").strip()
    if not text:
        return int(time.time())
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return int(time.time())


def _clean_name(value: str, default: str) -> str:
    name = (value or "").strip().replace("\\", "_").replace("/", "_")
    return name[:120] or default


def content_segments(content: str, store: IdStore) -> list[dict[str, Any]]:
    """Convert QQ's ``<@openid>`` mentions into OneBot ``at`` segments."""

    text = content or ""
    segments: list[dict[str, Any]] = []
    cursor = 0
    for match in AT_PATTERN.finditer(text):
        if match.start() > cursor:
            chunk = text[cursor : match.start()]
            if chunk:
                segments.append({"type": "text", "data": {"text": chunk}})
        target = match.group(1)
        if target == "all":
            segments.append({"type": "at", "data": {"qq": "all"}})
        else:
            user_id = store.user_id(target)
            segments.append(
                {
                    "type": "at",
                    "data": {
                        "qq": user_id,
                        "user_id": user_id,
                        "nickname": store.user_info(user_id).get("nickname", ""),
                    },
                }
            )
        cursor = match.end()
    if cursor < len(text):
        chunk = text[cursor:]
        if chunk:
            segments.append({"type": "text", "data": {"text": chunk}})
    if not segments:
        segments.append({"type": "text", "data": {"text": text}})
    return segments


def attachment_segments(attachments: Any) -> list[dict[str, Any]]:
    if not isinstance(attachments, list):
        return []
    result: list[dict[str, Any]] = []
    for item in attachments:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        voice_url = str(item.get("voice_wav_url") or "").strip()
        content_type = str(item.get("content_type") or "").strip().lower()
        filename = _clean_name(str(item.get("filename") or ""), "file")
        if content_type == "voice" or content_type.startswith("audio/"):
            if voice_url or url:
                result.append(
                    {
                        "type": "record",
                        "data": {
                            "file": voice_url or url,
                            "url": voice_url or url,
                            "name": filename,
                        },
                    }
                )
        elif content_type.startswith("image/"):
            if url:
                result.append(
                    {
                        "type": "image",
                        "data": {
                            "file": url,
                            "url": url,
                            "sub_type": 0,
                            "summary": "[图片]",
                            "width": item.get("width", 0),
                            "height": item.get("height", 0),
                        },
                    }
                )
        elif content_type.startswith("video/"):
            if url:
                result.append(
                    {
                        "type": "video",
                        "data": {"file": url, "url": url, "name": filename},
                    }
                )
        elif url:
            result.append(
                {
                    "type": "file",
                    "data": {
                        "file": url,
                        "url": url,
                        "name": filename,
                        "size": item.get("size", 0),
                    },
                }
            )
    return result


def _ark_text(ark: Any) -> str:
    if not isinstance(ark, dict):
        return ""
    prompt = str(ark.get("prompt") or "").strip()
    if prompt:
        return f"[卡片] {prompt}"
    fields = ark.get("fields")
    if isinstance(fields, dict):
        title = str(fields.get("title") or "").strip()
        desc = str(fields.get("desc") or "").strip()
        if title or desc:
            return "[卡片] " + " ".join(part for part in (title, desc) if part)
    name = str(ark.get("ark_name") or "").strip()
    return f"[卡片] {name}" if name else "[卡片]"


def build_message_segments(payload: dict[str, Any], store: IdStore) -> list[dict[str, Any]]:
    """Build the ``message`` array expected by the NapCat adapter."""

    content = str(payload.get("content") or "")
    segments = content_segments(content, store)
    segments.extend(attachment_segments(payload.get("attachments")))

    ark_text = _ark_text(payload.get("ark_data"))
    if ark_text:
        segments.append({"type": "text", "data": {"text": ark_text}})

    elements = payload.get("msg_elements")
    if isinstance(elements, list) and elements:
        for element in elements[:4]:
            if not isinstance(element, dict):
                continue
            inner = str(element.get("content") or "").strip()
            if inner:
                segments.append({"type": "text", "data": {"text": f"[引用] {inner}"}})
            segments.extend(attachment_segments(element.get("attachments")))

    if not segments:
        segments.append({"type": "text", "data": {"text": ""}})
    return segments


def _ref_idx(payload: dict[str, Any]) -> str:
    scene = payload.get("message_scene")
    if not isinstance(scene, dict):
        return ""
    ext = scene.get("ext")
    if not isinstance(ext, list):
        return ""
    for item in ext:
        text = str(item or "")
        if text.startswith("ref_msg_idx="):
            return text.split("=", 1)[1].strip()
        if text.startswith("msg_idx="):
            # msg_idx is the reference index for the *current* message.  It is
            # useful for message_reference when replying to somebody else.
            continue
    return ""


def event_to_onebot(
    event_type: str,
    data: dict[str, Any],
    store: IdStore,
    self_id: str,
    self_name: str = "QQBot",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Convert a QQ dispatch event into a NapCat/OneBot message event."""

    if not isinstance(data, dict):
        return None, {}
    event_type = event_type.upper()

    is_group = event_type.startswith("GROUP_")
    is_private = event_type.startswith("C2C_")
    if not is_group and not is_private:
        return None, {}
    if event_type in {"GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT", "GROUP_MSG_RECEIVE", "GROUP_MSG_REJECT"}:
        return None, {}

    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    group_openid = str(data.get("group_openid") or "").strip()
    author_openid = str(
        author.get("member_openid")
        or author.get("user_openid")
        or author.get("id")
        or ""
    ).strip()
    if not author_openid:
        return None, {}

    nickname = str(author.get("username") or author.get("nickname") or "").strip()
    role = str(author.get("member_role") or "member").strip() or "member"
    user_id = store.user_id(author_openid, nickname, role)
    group_id = store.group_id(group_openid) if group_openid else ""
    group_name = store.group_name(group_id) if group_id else ""

    official_id = str(data.get("id") or "").strip()
    if not official_id:
        official_id = f"local-{time.time_ns()}"
    ref_idx = _ref_idx(data)
    content = str(data.get("content") or "").strip()
    message_id = store.message_id(official_id, "group" if is_group else "private", group_openid or author_openid, author_openid, ref_idx, content)

    message = build_message_segments(data, store)
    # QQ strips the @机器人 prefix from GROUP_AT_MESSAGE_CREATE content.  MaiBot
    # decides whether it was mentioned from the OneBot "at" segment, so put a
    # synthetic at-self segment back at the front.
    self_mentioned = event_type == "GROUP_AT_MESSAGE_CREATE"
    if not self_mentioned and is_group:
        mentions = data.get("mentions")
        if isinstance(mentions, list):
            for mention in mentions:
                if not isinstance(mention, dict):
                    continue
                if (
                    bool(mention.get("is_you"))
                    or bool(mention.get("bot"))
                    or str(mention.get("username") or "") == self_name
                ):
                    self_mentioned = True
                    break
    if self_mentioned:
        message.insert(0, {"type": "at", "data": {"qq": str(self_id)}})
    raw_message = content
    timestamp = _timestamp(data.get("timestamp"))

    sender = {
        "user_id": int(user_id),
        "nickname": nickname or f"QQ用户 {user_id}",
        "card": nickname or "",
        "role": role if is_group else "member",
    }
    payload = {
        "time": timestamp,
        "self_id": int(self_id) if str(self_id).isdigit() else self_id,
        "post_type": "message",
        "message_type": "group" if is_group else "private",
        "sub_type": "normal" if is_group else "friend",
        "message_id": int(message_id),
        "real_id": official_id,
        "user_id": int(user_id),
        "raw_message": raw_message,
        "font": 0,
        "sender": sender,
        "message": message,
        "to_me": self_mentioned,
        "group_name": group_name,
    }
    if group_id:
        payload["group_id"] = int(group_id)

    meta = {
        "official_id": official_id,
        "target_openid": group_openid or author_openid,
        "scope": "group" if is_group else "private",
        "user_openid": author_openid,
        "ref_idx": ref_idx,
        "timestamp": float(timestamp),
        "text": content,
        "event_type": event_type,
        "self_name": self_name,
    }
    return payload, meta


# --------------------------------------------------------------- outbound
def _cq_to_segments(text: str) -> list[dict[str, Any]]:
    """Best-effort support for CQ-coded strings; arrays are the normal path."""

    segments: list[dict[str, Any]] = []
    cursor = 0
    for match in CQ_PATTERN.finditer(text):
        if match.start() > cursor:
            segments.append({"type": "text", "data": {"text": text[cursor : match.start()]}})
        kind = match.group(1)
        params: dict[str, str] = {}
        for pair in match.group(2).lstrip(",").split(","):
            if "=" in pair:
                key, value = pair.split("=", 1)
                params[key.strip()] = value.strip()
        segments.append({"type": kind, "data": params})
        cursor = match.end()
    if cursor < len(text):
        segments.append({"type": "text", "data": {"text": text[cursor:]}})
    return segments


def _media_name(segment: dict[str, Any], default: str) -> str:
    data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
    return _clean_name(str(data.get("name") or data.get("file") or ""), default)


def _source(segment: dict[str, Any]) -> str:
    data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
    return str(data.get("file") or data.get("url") or "").strip()


def build_outbound(message: Any, store: IdStore) -> OutboundMessage:
    """Convert an OneBot message array into official-bot text/media parts."""

    if isinstance(message, str):
        segments = _cq_to_segments(message)
    elif isinstance(message, list):
        segments = [item for item in message if isinstance(item, dict)]
    else:
        segments = []

    out = OutboundMessage()
    text_parts: list[str] = []
    for segment in segments:
        kind = str(segment.get("type") or "").strip().lower()
        data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
        if kind == "text":
            text_parts.append(str(data.get("text") or ""))
        elif kind == "at":
            qq = str(data.get("qq") or data.get("user_id") or "").strip()
            if qq == "all":
                text_parts.append("<@all>")
            elif qq:
                openid = store.user_openid(qq)
                text_parts.append(f"<@{openid}>" if openid else f"@{qq}")
        elif kind in {"image", "imageurl"}:
            source = _source(segment)
            if source:
                out.media.append(MediaItem(1, _media_name(segment, "image.png"), source, "image"))
        elif kind in {"record", "voice", "voiceurl"}:
            source = _source(segment)
            if source:
                out.media.append(MediaItem(3, _media_name(segment, "voice.silk"), source, "voice"))
        elif kind in {"video", "videourl"}:
            source = _source(segment)
            if source:
                out.media.append(MediaItem(2, _media_name(segment, "video.mp4"), source, "video"))
        elif kind == "file":
            source = _source(segment)
            if source:
                out.media.append(MediaItem(4, _media_name(segment, "file.bin"), source, "file"))
        elif kind == "reply":
            target = str(data.get("id") or data.get("message_id") or "").strip()
            record = store.message(target)
            if record:
                out.reply_official_id = record.official_id
                out.ref_idx = record.ref_idx
        elif kind in {"face", "emoji"}:
            face_id = str(data.get("id") or "").strip()
            text_parts.append(f"[face:{face_id}]" if face_id else "[表情]")
        elif kind in {"json", "xml", "markdown"}:
            text_parts.append(f"[{kind}]")
        elif kind == "forward":
            text_parts.append("[合并转发]")
    out.text = "".join(text_parts)
    return out


def iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)
