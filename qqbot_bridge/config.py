"""Configuration loading for the QQ official-bot -> OneBot v11 bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import tomllib


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None else value.strip()


@dataclass(slots=True)
class BridgeConfig:
    """Runtime settings.

    The bridge deliberately keeps the same 127.0.0.1:3001 WebSocket contract
    that the MaiBot NapCat adapter already uses, so nothing on the MaiBot side
    has to change except the access token.
    """

    appid: str = ""
    secret: str = ""
    onebot_host: str = "127.0.0.1"
    onebot_port: int = 3001
    onebot_token: str = ""
    api_base: str = "https://api.bot.qq.com"
    token_url: str = "https://api.bot.qq.com/app/getAppAccessToken"
    sandbox: bool = False
    bot_id: str = ""
    passive_reply_seconds: float = 290.0
    request_timeout: float = 30.0
    log_level: str = "INFO"
    data_dir: Path = field(default_factory=lambda: Path("data"))
    group_aliases: dict[str, str] = field(default_factory=dict)
    user_aliases: dict[str, str] = field(default_factory=dict)
    maibot_config: str = ""
    update_maibot_account: bool = False
    # OneBot v11 HTTP API and optional reverse-WebSocket endpoints.
    onebot_http_port: int = 3000
    reverse_ws_urls: list[str] = field(default_factory=list)
    reverse_ws_reconnect_seconds: float = 5.0
    # Local web control panel.
    webui_host: str = "127.0.0.1"
    webui_port: int = 3002
    webui_token: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.appid and self.secret)

    @property
    def control_token(self) -> str:
        """Token for the web panel; falls back to the OneBot token."""

        return self.webui_token or self.onebot_token


def _aliases(raw: dict, key: str) -> dict[str, str]:
    table = raw.get("aliases", {})
    if not isinstance(table, dict):
        return {}
    section = table.get(key, {})
    if not isinstance(section, dict):
        return {}
    result: dict[str, str] = {}
    for alias, openid in section.items():
        alias_text = str(alias).strip()
        openid_text = str(openid).strip()
        if alias_text and openid_text:
            result[alias_text] = openid_text
    return result


def load_config(path: str | Path | None = None) -> BridgeConfig:
    """Load TOML config, then apply environment overrides."""

    config_path = Path(path or os.environ.get("QQBOT_BRIDGE_CONFIG", "config.toml"))
    raw: dict = {}
    if config_path.exists():
        with config_path.open("rb") as handle:
            raw = tomllib.load(handle)

    qqbot = raw.get("qqbot", {}) if isinstance(raw.get("qqbot", {}), dict) else {}
    server = raw.get("server", {}) if isinstance(raw.get("server", {}), dict) else {}
    bridge = raw.get("bridge", {}) if isinstance(raw.get("bridge", {}), dict) else {}
    log = raw.get("log", {}) if isinstance(raw.get("log", {}), dict) else {}
    integration = raw.get("integration", {}) if isinstance(raw.get("integration", {}), dict) else {}
    onebot = raw.get("onebot", {}) if isinstance(raw.get("onebot", {}), dict) else {}
    webui = raw.get("webui", {}) if isinstance(raw.get("webui", {}), dict) else {}

    config = BridgeConfig(
        appid=str(qqbot.get("appid", "") or "").strip(),
        secret=str(qqbot.get("secret", "") or "").strip(),
        onebot_host=str(server.get("host", "127.0.0.1") or "127.0.0.1").strip(),
        onebot_port=int(server.get("port", 3001) or 3001),
        onebot_token=str(server.get("token", "") or "").strip(),
        api_base=str(qqbot.get("api_base", "https://api.bot.qq.com") or "https://api.bot.qq.com").strip().rstrip("/"),
        token_url=str(
            qqbot.get("token_url", "https://api.bot.qq.com/app/getAppAccessToken")
            or "https://api.bot.qq.com/app/getAppAccessToken"
        ).strip(),
        sandbox=bool(qqbot.get("sandbox", False)),
        bot_id=str(qqbot.get("bot_id", "") or "").strip(),
        passive_reply_seconds=float(bridge.get("passive_reply_seconds", 290.0) or 290.0),
        request_timeout=float(bridge.get("request_timeout", 30.0) or 30.0),
        log_level=str(log.get("level", "INFO") or "INFO").upper(),
        data_dir=Path(str(bridge.get("data_dir", "data") or "data")),
        group_aliases=_aliases(raw, "groups"),
        user_aliases=_aliases(raw, "users"),
        maibot_config=str(integration.get("maibot_config", "") or "").strip(),
        update_maibot_account=bool(integration.get("update_maibot_account", False)),
        onebot_http_port=int(onebot.get("http_port", 3000) or 3000),
        reverse_ws_urls=[str(item).strip() for item in onebot.get("reverse_ws_urls", []) if str(item).strip()]
        if isinstance(onebot.get("reverse_ws_urls", []), list)
        else [],
        reverse_ws_reconnect_seconds=float(onebot.get("reverse_ws_reconnect_seconds", 5.0) or 5.0),
        webui_host=str(webui.get("host", "127.0.0.1") or "127.0.0.1").strip(),
        webui_port=int(webui.get("port", 3002) or 3002),
        webui_token=str(webui.get("token", "") or "").strip(),
    )

    config.appid = _env("QQBOT_APPID", config.appid)
    config.secret = _env("QQBOT_SECRET", config.secret)
    config.onebot_host = _env("QQBOT_ONEBOT_HOST", config.onebot_host)
    config.onebot_port = int(_env("QQBOT_ONEBOT_PORT", str(config.onebot_port)) or config.onebot_port)
    config.onebot_token = _env("QQBOT_ONEBOT_TOKEN", config.onebot_token)
    config.api_base = _env("QQBOT_API_BASE", config.api_base).rstrip("/")
    config.token_url = _env("QQBOT_TOKEN_URL", config.token_url)
    config.bot_id = _env("QQBOT_BOT_ID", config.bot_id)
    config.log_level = _env("QQBOT_LOG_LEVEL", config.log_level).upper()
    config.data_dir = Path(_env("QQBOT_DATA_DIR", str(config.data_dir)))
    config.maibot_config = _env("QQBOT_MAIBOT_CONFIG", config.maibot_config)
    config.update_maibot_account = _env(
        "QQBOT_UPDATE_MAIBOT_ACCOUNT", "1" if config.update_maibot_account else "0"
    ) not in {"0", "false", "False", ""}
    config.sandbox = _env("QQBOT_SANDBOX", "1" if config.sandbox else "0") not in {"0", "false", "False", ""}
    config.passive_reply_seconds = float(
        _env("QQBOT_PASSIVE_REPLY_SECONDS", str(config.passive_reply_seconds)) or config.passive_reply_seconds
    )
    config.request_timeout = float(_env("QQBOT_REQUEST_TIMEOUT", str(config.request_timeout)) or config.request_timeout)
    config.onebot_http_port = int(_env("QQBOT_HTTP_PORT", str(config.onebot_http_port)) or config.onebot_http_port)
    reverse_env = _env("QQBOT_REVERSE_WS_URLS", "")
    if reverse_env:
        config.reverse_ws_urls = [item.strip() for item in reverse_env.split(",") if item.strip()]
    config.reverse_ws_reconnect_seconds = float(
        _env("QQBOT_REVERSE_WS_RECONNECT", str(config.reverse_ws_reconnect_seconds))
        or config.reverse_ws_reconnect_seconds
    )
    config.webui_host = _env("QQBOT_WEBUI_HOST", config.webui_host)
    config.webui_port = int(_env("QQBOT_WEBUI_PORT", str(config.webui_port)) or config.webui_port)
    config.webui_token = _env("QQBOT_WEBUI_TOKEN", config.webui_token)

    if not config.data_dir.is_absolute():
        config.data_dir = (config_path.parent / config.data_dir).resolve()
    return config
