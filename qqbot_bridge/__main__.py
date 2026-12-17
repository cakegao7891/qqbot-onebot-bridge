"""Entry point: ``python -m qqbot_bridge``."""

from __future__ import annotations

import argparse
import asyncio
import faulthandler
import logging
from logging.handlers import RotatingFileHandler
import sys
from pathlib import Path

from .config import load_config
from .onebot_server import OneBotServer
from .qqbot import QQBotAPI
from .store import IdStore
from .webui import WebUIServer

_FAULT_FILE = None


def _configure_logging(level: str, log_dir: Path) -> Path:
    """Log to a rotating UTF-8 file, plus the console when one exists.

    The file handler is essential for the hidden (pythonw) startup mode: it
    also prevents a frozen Windows console in QuickEdit/selection mode from
    blocking the whole asyncio event loop on a stdout write.
    """

    global _FAULT_FILE
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "bridge.log"

    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
    ]
    if sys.stdout is not None:
        stream = logging.StreamHandler(sys.stdout)
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        handlers.append(stream)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    try:
        _FAULT_FILE = open(log_dir / "crash.log", "a", encoding="utf-8")  # noqa: SIM115
        faulthandler.enable(file=_FAULT_FILE, all_threads=True)
    except Exception:
        _FAULT_FILE = None
    return log_path


async def _run(config_path: str | None) -> int:
    config = load_config(config_path)
    log_path = _configure_logging(config.log_level, config.data_dir.parent / "logs")
    logger = logging.getLogger("qqbot.bridge")

    logger.info("QQ 官方机器人 -> NapCat/OneBot v11 桥接启动 (pid=%s)", __import__("os").getpid())
    logger.info("日志文件: %s", log_path)
    logger.info("OneBot 监听: ws://%s:%s", config.onebot_host, config.onebot_port)
    logger.info("数据目录: %s", config.data_dir)
    if not config.configured:
        logger.error("缺少 AppID/AppSecret：请编辑 config.toml 的 [qqbot] 或设置 QQBOT_APPID / QQBOT_SECRET")
    if not config.onebot_token:
        logger.warning("OneBot access token 为空；仅建议在本机回环地址使用")

    store = IdStore(config.data_dir / "id_map.json", config.group_aliases, config.user_aliases)
    api = QQBotAPI(config, store, _noop_event)
    server = OneBotServer(config, store, api)
    api.on_event = server.push_event
    webui = WebUIServer(config, store, api, server)

    await server.start()
    await webui.start()
    await api.start()
    logger.info("操控网页: http://%s:%s", config.webui_host, config.webui_port)
    if not config.control_token:
        logger.warning("WebUI/OneBot 访问令牌为空；仅建议在回环地址使用")

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("正在关闭桥接…")
        await api.stop()
        await webui.stop()
        await server.stop()
    return 0


async def _noop_event(event_type: str, data: dict) -> None:
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ 官方机器人 -> NapCat/OneBot v11 桥接")
    parser.add_argument("--config", default=None, help="config.toml 路径")
    parser.add_argument("--check", action="store_true", help="只校验配置并退出")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.check:
        print(f"config: {'OK' if config.configured else 'MISSING appid/secret'}")
        print(f"onebot: ws://{config.onebot_host}:{config.onebot_port}")
        print(f"token: {'set' if config.onebot_token else 'empty'}")
        print(f"data: {config.data_dir}")
        return 0 if config.configured else 2

    try:
        return asyncio.run(_run(args.config))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
