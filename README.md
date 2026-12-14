# 肥鱼 Super

肥鱼 Super 是一个可自部署的 QQ AI 机器人。NapCatQQ 登录 QQ 并通过 OneBot 11 发送事件，肥鱼 Super 处理对话、调用 OpenAI 兼容模型，再把纯文本回复发回 QQ。

## 启动

在项目目录生成本地配置。命令会保留已有的 `.env`。

```sh
python3 - <<'PY'
from os import O_CREAT, O_EXCL, O_WRONLY, fdopen, open
from secrets import token_urlsafe

try:
    fd = open(".env", O_WRONLY | O_CREAT | O_EXCL, 0o600)
except FileExistsError:
    print(".env 已存在")
else:
    with fdopen(fd, "w") as file:
        file.write(
            f"FEIYU_ADMIN_TOKEN={token_urlsafe(24)}\n"
            f"FEIYU_ONEBOT_TOKEN={token_urlsafe(24)}\n"
            "FEIYU_MODEL_API_KEY=\n"
        )
PY
```

如模型服务需要密钥，在 `.env` 中填写 `FEIYU_MODEL_API_KEY`。两个 Token 分别用于控制台登录和 NapCat 连接。

使用 Docker Compose 启动：

```sh
docker compose up -d --build
```

也可以用 Python 3.12 本地运行：

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn feiyu.main:app --env-file .env --host 127.0.0.1 --port 8000 --ws-max-size 262144
```

打开 [本地控制台](http://127.0.0.1:8000)，用 `FEIYU_ADMIN_TOKEN` 登录。SQLite 在本地使用 `data/feiyu.sqlite3`，Compose 使用 `feiyu-data` 数据卷。启动一个肥鱼 Super 进程即可。

## 接入 QQ

1. 启动 NapCatQQ 并登录用于机器人的 QQ 账号。打开 NapCat 的 **网络配置 → 新建 → WebSocket 客户端**，启用连接。
2. 同机运行时填入 `ws://127.0.0.1:8000/onebot/v11/ws`，把 `FEIYU_ONEBOT_TOKEN` 填到 NapCat 的 Token 字段。消息上报格式可选数组。客户端通过同一连接收发事件和 API 响应。
3. 如果 NapCat 也在同一台机器的 Docker 里，先运行 `docker network connect feiyu-super_default 你的NapCat容器名`，再把 NapCat 的连接地址设为 `ws://feiyu:8000/onebot/v11/ws`。跨主机部署时，使用 NapCat 能访问的肥鱼地址，按部署环境调整监听地址或端口映射。控制台的复制地址基于浏览器当前访问的域名。
4. 控制台显示已连接后，在机器人 QQ 私聊发送 `/ping`。收到 `pong · 肥鱼 Super 在线` 即确认收发成功，无需先配置模型。NapCat 掉线后会按其设置重连。

参考 [NapCatQQ](https://github.com/NapNeko/NapCatQQ) 和 [NapCat 反向 WebSocket 接入说明](https://docs.astrbot.app/platform/aiocqhttp.html)。

## 配置模型和消息

- 在「模型与消息」填写服务商的 API 根地址和模型 ID，例如 `https://api.openai.com/v1`。保存后到「模型试聊」发送一条文本验证。环境变量里的 API Key 在重启服务后生效。
- 私聊默认启用。需要群聊时，填入允许使用的群号，并在对应群里 `@机器人` 后发送文本。群号列表留空时，群聊关闭。
- 最近的对话轮数可配置为 1–20。私聊按好友隔离，群聊按群隔离，同一群的成员共用上下文。私聊可用 `/reset` 清理上下文，群聊由群主或管理员 `@机器人 /reset` 清理。
- 「运行日志」显示 OneBot 连接、发送失败和模型错误。日志不记录聊天原文或密钥。用于多轮对话的消息保存在 SQLite 数据库中。

## 网页聊天与肥鱼状态

- 「网页聊天」不用 QQ 也能直接对话，会话标识为 `web:console`，与 QQ 私聊、群聊的上下文完全隔离。可用「清空对话」单独重置。
- 「肥鱼的状态」把机器人自己的情况展示出来：情绪值（每次成功回复 +3，闲置每 3 小时 -1，下限 12 上限 98）、记忆轮数与会话数、今日互动次数、活动状态（正在聊天 / 安静待机 / 独自待着 / 休息中）。
- 多模态消息（图片、表情、表情包、语音、视频、文件）会被转成 `[图片]`、`[语音×2]` 这类标记送进模型，纯附件消息也不会被丢弃；当前模型只接收文本，附件内容本身不参与推理。
- 相关接口：`GET /api/chat`、`POST /api/chat`、`POST /api/chat/reset`、`GET /api/persona`。

## 验证

```sh
.venv/bin/python -m unittest discover -s tests -v
```

集成测试模拟 NapCat WebSocket 和 OpenAI 兼容请求，无需 QQ 账号或付费模型。真实部署时，按顺序发送 `/ping`、连续两条私聊消息，以及启用群里带和不带 `@` 的消息。
