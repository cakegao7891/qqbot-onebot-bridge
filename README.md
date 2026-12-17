# QQBotBridge

把 **QQ 开放平台官方机器人** 接到 **NapCat / OneBot v11** 客户端，并自带一个本机 Web 控制台。

```text
QQ 用户
  ⇄ QQ 官方机器人 OpenAPI + WebSocket Gateway
  ⇄ QQBotBridge
       ├─ OneBot v11 正向 WebSocket   ws://127.0.0.1:3001
       ├─ OneBot v11 HTTP API         http://127.0.0.1:3000/<action>
       ├─ OneBot v11 反向 WebSocket   可配置，主动外连
       └─ Web 控制台                  http://127.0.0.1:3002
  ⇄ MaiBot / NoneBot / 其他 OneBot v11 客户端
```

## 特性

- **保留 NapCat 接口**：MaiBot 的 `maibot-team_napcat-adapter` 无需改代码，仍连接 `ws://127.0.0.1:3001`。
- **OneBot v11 多传输**：正向 WS、HTTP API、反向 WS 共用同一套动作和事件。
- **官方 QQ 机器人**：AppID/AppSecret 获取 access token，连接官方 WebSocket Gateway，REST API 发送消息。
- **群聊全量消息**：支持 `GROUP_MESSAGE_CREATE`（非 @ 消息）以及 `GROUP_AT_MESSAGE_CREATE`、`C2C_MESSAGE_CREATE`。
- **Web 控制台**：查看网关状态、客户端数、事件、日志、群/用户 ID；直接发群聊/私聊消息；在线调用任意 OneBot 动作。
- **OpenID 映射**：官方 OpenID 稳定派生为 63 位数字 ID，支持自定义别名。
- **被动回复与媒体**：5 分钟被动窗口、`msg_seq` 计数、URL/ base64 图片、语音/视频/文件上传。

## 快速开始

环境：Python 3.11+（在 3.13 上测试），依赖只有 `aiohttp`。

```powershell
git clone https://github.com/<your-account>/qqbot-onebot-bridge.git
cd qqbot-onebot-bridge
python -m pip install -r requirements.txt
Copy-Item config.example.toml config.toml
```

编辑 `config.toml`，填写：

```toml
[qqbot]
appid = "你的 AppID"
secret = "你的 AppSecret"

[server]
token = "换成长随机字符串"
```

启动：

```powershell
python -m qqbot_bridge
```

Windows 可双击 `start.bat`（`pythonw` 无控制台后台启动）；`status.bat` 查看状态，`restart.bat` 重启。
日志写入 `logs/bridge.log`。

启动成功后：

| 服务 | 地址 |
| --- | --- |
| OneBot v11 正向 WS | `ws://127.0.0.1:3001/` |
| OneBot v11 HTTP API | `http://127.0.0.1:3000/<action>` |
| Web 控制台 | `http://127.0.0.1:3002/` |

## 官方机器人准备

1. 在 [QQ 开放平台](https://q.qq.com/) 创建机器人，获取 AppID / AppSecret。
2. 在开放平台把「群聊」加入服务范围。
3. 把机器人拉进群；未认证主体只能进创建者本人是群主/管理员的群。
4. **用手机 QQ** 进入目标群 → 群设置 → 机器人 → 选择机器人：
   - 把「机器人可获取的群聊消息范围」设置为 **获取群内全部消息**（否则只能收到 @ 消息；只有群主能改，PC QQ 没有入口）；
   - 建议开启「允许机器人主动在群聊内发言」。
5. 在机器人资料页/群设置中开启「接收所有消息」相关选项。
6. 启动桥后，给机器人发消息验证。

> 官方机器人不暴露真实 QQ 号/群号，只提供 `group_openid` / `member_openid`；桥会派生稳定数字 ID，见 `data/id_map.json`。

## Web 控制台

打开 <http://127.0.0.1:3002/>，输入 `config.toml` 的 `[server].token`（或单独的 `[webui].token`）登录。

功能：

- 网关在线状态、机器人 ID/昵称、OneBot 客户端数量、运行时间；
- 最近事件列表，点击即可填入发送目标；
- 直接发送群聊/私聊文本和图片 URL（走 `send_group_msg` / `send_private_msg`）；
- 查看 `logs/bridge.log` 日志尾部；
- 复制已知群/用户 ID；
- 高级：JSON 调用任意 OneBot 动作（如 `{"action":"get_group_list","params":{}}`）。

控制台默认只监听 `127.0.0.1`，并使用令牌鉴权；不要直接暴露到公网。

## OneBot v11 兼容性

### 正向 WebSocket

```text
ws://127.0.0.1:3001/
Header: Authorization: Bearer <token>
或:     ws://127.0.0.1:3001/?access_token=<token>
```

动作请求：

```json
{"action":"send_group_msg","params":{"group_id":123,"message":[{"type":"text","data":{"text":"你好"}}]},"echo":"1"}
```

事件为标准 OneBot v11 消息/通知/元事件。心跳每 30 秒一次。

### HTTP API

```powershell
curl -X POST http://127.0.0.1:3000/get_login_info `
  -H "Authorization: Bearer <token>" `
  -H "Content-Type: application/json" -d "{}"

curl -X POST http://127.0.0.1:3000/send_group_msg `
  -H "Authorization: Bearer <token>" `
  -H "Content-Type: application/json" `
  -d '{"group_id":123,"message":[{"type":"text","data":{"text":"你好"}}]}'
```

同时支持 `GET /<action>?access_token=...&group_id=...`；也支持 `POST /api/action` 的 `{action, params}` 格式。响应是标准 OneBot 信封：

```json
{"status":"ok","retcode":0,"data":{},"echo":null,"message":""}
```

鉴权失败返回 HTTP 401；业务失败返回 `status:"failed"` 和非零 `retcode`。

### 反向 WebSocket

在 `config.toml` 配置：

```toml
[onebot]
reverse_ws_urls = ["ws://127.0.0.1:8080/onebot/v11/ws"]
```

桥启动后主动连接这些地址并推送事件；对端可以反向下发动作请求。断线按 `reverse_ws_reconnect_seconds` 重连，连接时带 `Authorization: Bearer <token>`。

### 已实现动作

`get_login_info`、`get_version_info`、`get_status`、`send_msg`、`send_group_msg`、`send_private_msg`、`get_group_list`、`get_group_info`、`get_group_detail_info`、`get_group_member_info`、`get_group_member_list`、`get_stranger_info`、`get_friend_list`、`get_msg`、`delete_msg`、`can_send_image`、`can_send_record`、`get_group_at_all_remain`、`get_cookies`、`get_csrf_token`。

官方接口没有的能力（改群名、踢人、禁言、设置管理员、合并转发读取等）返回 `retcode=1404` 和明确原因。

## 配置参考

| 段 | 键 | 说明 |
| --- | --- | --- |
| `[qqbot]` | `appid` / `secret` | 官方机器人凭据，必填 |
| `[server]` | `host` / `port` / `token` | 正向 WS + 与 WebUI 共用的令牌 |
| `[onebot]` | `http_port` | HTTP API 端口，默认 3000 |
| `[onebot]` | `reverse_ws_urls` | 反向 WS 地址列表 |
| `[webui]` | `host` / `port` / `token` | 控制台地址；`token` 留空则复用 `[server].token` |
| `[bridge]` | `data_dir` / `passive_reply_seconds` | 数据目录、被动回复窗口 |
| `[integration]` | `maibot_config` / `update_maibot_account` | 可选，READY 后同步 MaiBot 的 `qq_account` |
| `[aliases.groups]` | `"数字别名" = "openid"` | 为 Group OpenID 指定固定数字 ID |
| `[aliases.users]` | `"数字别名" = "openid"` | 为用户 OpenID 指定固定数字 ID |

所有关键项都支持环境变量覆盖：`QQBOT_APPID`、`QQBOT_SECRET`、`QQBOT_ONEBOT_TOKEN`、`QQBOT_HTTP_PORT`、`QQBOT_WEBUI_PORT`、`QQBOT_WEBUI_TOKEN`、`QQBOT_REVERSE_WS_URLS`。

## 限制与注意事项

1. **群全量消息需要 QQ 群侧设置**：默认只有 `@机器人` 的消息；必须由群主在手机 QQ 开启「获取群内全部消息」。见上文。
2. **被动回复窗口 5 分钟、最多 5 次**。超时后桥会尝试主动消息；未认证机器人的主动群消息可能被官方以 `40034105` 拒绝。
3. **官方机器人不暴露真实 QQ 号/群号**：MaiBot 侧看到的是哈希派生的数字 ID，不是原群号。
4. **不支持 NapCat 的 QQNT 专属能力**：改群名、踢人、禁言、设置管理员、读取任意群文件、合并转发读取等。
5. **令牌就是控制机器人发消息的凭据**。不要把 `config.toml`、`data/`、`logs/` 提交到仓库；仓库的 `.gitignore` 已排除它们。
6. 官方接口/权限会随平台调整；若收不到群消息，先看控制台日志里是 `GROUP_AT_MESSAGE_CREATE` 还是 `GROUP_MESSAGE_CREATE`。

## 开发与测试

```powershell
python -m unittest discover -s tests -v
```

测试覆盖 OpenID 稳定映射、群/私聊/全量消息转换、@/引用/图片出站、被动回复次数、正向 WS 鉴权与动作往返、HTTP API、反向 WS、WebUI 登录/发送/日志/高级动作。

## 项目结构

```text
qqbot_bridge/
  __main__.py        启动入口、文件日志
  config.py          TOML + 环境变量配置
  store.py           OpenID ↔ 数字 ID、消息缓存
  convert.py         OneBot v11 事件/消息段转换
  onebot.py          OneBot 动作实现
  onebot_server.py   正向 WS / HTTP / 反向 WS 传输
  qqbot.py           官方 OpenAPI + Gateway 客户端
  webui.py           控制台后端 API
  webui/index.html   控制台单页
tests/               19 项单元/集成测试
config.example.toml  示例配置（不含凭据）
```

## 安全声明

本项目是非官方第三方互操作项目，与腾讯/QQ 无隶属或授权关系。使用官方机器人接口请遵守 QQ 开放平台协议与运营规范；不要用未授权的方式绕过平台限制。仓库只包含源码与示例配置，不包含任何真实 AppSecret、token、群号或用户数据。

## License

MIT
