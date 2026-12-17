# 肥鱼 Super

肥鱼 Super 是一个可自部署的 QQ AI 机器人。协议端通过 OneBot 11 反向 WebSocket 上报 QQ 消息，肥鱼 Super 处理文字、图片、表情和语音，调用 OpenAI 兼容模型，再把回复发回 QQ。没有 QQ 时也可以用控制台的网页聊天，同样支持带图片和语音。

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
            f"FEIYU_API_TOKEN={token_urlsafe(24)}\n"
            "FEIYU_MODEL_API_KEY=\n"
        )
PY
```

如模型服务需要密钥，在 `.env` 中填写 `FEIYU_MODEL_API_KEY`。`FEIYU_ADMIN_TOKEN` 用于控制台登录，`FEIYU_ONEBOT_TOKEN` 用于协议端连接，`FEIYU_API_TOKEN`（可选）用于开启开放接口；三枚 Token 都至少 16 位 ASCII 字符且互不相同，`FEIYU_API_TOKEN` 留空时开放接口返回 503。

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

> 协议端说明（2026-12）：NapCatQQ 官方仓库已停止维护并清空，官方 Releases 不再提供下载。肥鱼 Super 对接的是 OneBot 11 标准，不绑定某个实现；如果你本机已有旧版 NapCat（如 v4.18.x）或其他兼容 OneBot 11 的协议端，按下面的步骤接入即可，也可以先用网页聊天和测试验证功能。

1. 启动协议端并登录用于机器人的 QQ 账号。打开 NapCat 的 **网络配置 → 新建 → WebSocket 客户端**（其他协议端选择「反向 WebSocket」），启用连接。
2. 同机运行时填入 `ws://127.0.0.1:8000/onebot/v11/ws`，把 `FEIYU_ONEBOT_TOKEN` 填到 Token 字段。消息上报格式可选数组。客户端通过同一连接收发事件和 API 响应。
3. 如果协议端也在同一台机器的 Docker 里，先运行 `docker network connect feiyu-super_default 你的容器名`，再把连接地址设为 `ws://feiyu:8000/onebot/v11/ws`。跨主机部署时，使用协议端能访问的肥鱼地址，按部署环境调整监听地址或端口映射。控制台的复制地址基于浏览器当前访问的域名。
4. 控制台显示已连接后，在机器人 QQ 私聊发送 `/ping`。收到 `pong · 肥鱼 Super 在线` 即确认收发成功，无需先配置模型。协议端掉线后会按其设置重连。

参考 [NapCat 反向 WebSocket 接入说明](https://docs.astrbot.app/platform/aiocqhttp.html)。协议端只需要使用通用（Universal）反向 WebSocket 客户端角色。

## 配置模型和消息

- 在「模型与消息」填写服务商的 API 根地址和模型 ID，例如 `https://api.openai.com/v1`。保存后到「模型试聊」发送一条文本验证。环境变量里的 API Key 在重启服务后生效。
- 私聊默认启用。需要群聊时，填入允许使用的群号，并在对应群里 `@机器人` 后发送文本。群号列表留空时，群聊关闭。开启「群聊陪伴」后，启用群里未 `@` 的聊天也会被读取并用于偶尔主动接话，详见下一节。
- 最近的对话轮数可配置为 1–20。私聊按好友隔离，群聊按群隔离，同一群的成员共用上下文。私聊可用 `/reset` 清理上下文，群聊由群主或管理员 `@机器人 /reset` 清理。
- 「运行日志」显示 OneBot 连接、发送失败和模型错误。日志不记录聊天原文或密钥。用于多轮对话的消息保存在 SQLite 数据库中。
- 「多模态」一栏可配置图片与语音：勾选「图片交给视觉模型理解」后，收到图片会先下载（单张最大 5 MB，最多 4 张）并以 `image_url` 形式交给模型；模型不支持图片输入（HTTP 400/422）时会记住该模型并自动回退成 `[图片]` 文字标记，不影响正常聊天。填写「语音转写模型」后，收到的语音（mp3/wav/ogg/webm/m4a/flac）会先调用同一 API 根地址的 `/audio/transcriptions` 接口转成文字再交给模型；留空则语音只以 `[语音]` 标记出现。语音仅在同时配置了模型地址与语音转写模型时才会转写。

## 群聊陪伴（围观与主动冒泡）

肥鱼是陪伴型机器人：除了被 `@` 时回答问题，还可以安静地读群聊，偶尔自然地冒个泡。

- 开启后（默认开启），肥鱼会读取「启用的 QQ 群」里的所有聊天（只记录文字和 `[图片]`/`[表情:微笑]` 这类标记，不下载附件），按群存入 SQLite 的 `group_messages` 表，每群最多保留最近 400 条，不占用对话轮数，也不涨熟悉度。
- `@机器人` 的回复路径保持原样：仍按该群历史上下文回答；回复也会记入群聊记录，让肥鱼记得自己刚说过什么。
- 主动冒泡是克制的：群里安静几秒后才评估；肥鱼刚在群里说过话（`@` 回复或上次冒泡）后需等待「冒泡最短间隔」（默认 10 分钟）；两次发言之间至少要有「至少先看几条消息」（默认 4 条）条群友新消息；每次评估按「开口概率」（默认 0.35，有人提问时临时提高 1.5 倍）抽签；每小时最多冒泡 8 次（在控制台「群聊陪伴」里可调高到 20 次）。
- 抽中后模型会看最近 20 条群聊记录，判断有没有相关、有用、有趣或能接梗的话：不适合就输出 `[沉默]` 不说话，且 3 分钟内不再重复询问模型；适合就只回一句（不超过 50 字，最多带一个 `[表情:名称]`）。发送成功会记入运行日志「群聊主动冒泡」并让情绪 +1。
- 控制台「模型与消息」可开关「群聊陪伴」并调整以上四个参数。关闭后不再读取或记录群聊，只保留原来的 `@` 回复。

## 网页聊天与肥鱼状态

- 「网页聊天」不用 QQ 也能直接对话，会话标识为 `web:console`，与 QQ 私聊、群聊的上下文完全隔离。可用「清空对话」单独重置。
- 网页聊天支持添加图片（最多 4 张，单张 5 MB，JPG/PNG/WebP/GIF）和录制语音（单段 10 MB 以内，需要浏览器允许麦克风；须先配置语音转写模型）。语音会显示转写文字，图片是否真正送入模型会在回复下方提示。
- 「肥鱼的状态」把机器人自己的情况直观展示出来：
  - 表情脸与活动状态（正在聊天 / 安静待机 / 独自待着 / 休息中），正在聊天时会眨眼。
  - 情绪值：每次成功回复 +3，闲置每 3 小时 -1，下限 12 上限 98。回落会在读取时结算并记入 `mood_log`，面板上能看到 24 小时情绪曲线、24 小时净变化、最近一次变化的原因（网页聊天 / QQ 回复 / 闲置 N 小时）以及下次回落倒计时。
  - 熟悉度：按累计记住的对话轮数分五档（初次见面 0 / 有点面熟 5 / 渐渐熟络 20 / 老朋友 50 / 形影不离 100），不会随闲置回落，面板显示当前档位、进度和距离下一档还差几轮。
  - 记忆轮数、今日互动次数、会话数。
- 表情与表情包：QQ 系统表情会按 ID 映射成中文名，例如 `[表情:微笑]`；表情包尽量带上摘要，例如 `[表情包:狗头]`。图片、语音、视频、文件会转成 `[图片]`、`[语音×2]` 这类标记，附件说明写入上下文，历史记录不会保存原始附件数据。
- 模型回复里可以出现 `[表情:微笑]`、`[表情:呲牙]` 这类标记（模型提示词里会自动附上一句使用提示），发送到 QQ 时会转换成真正的 QQ 表情消息段；不认识的标记按普通文字保留。
- 相关接口：`GET /api/chat`、`POST /api/chat`（`prompt` 可为空，可附带 `images` 数据 URL 数组与 `audio` 数据 URL）、`POST /api/chat/reset`、`GET /api/persona`。

## 平台接入、开放接口与实时通道

QQ、网页聊天和外部系统共用同一套对话引擎（`feiyu/conversation.py`）：同样的历史记忆、情绪与熟悉度，只是会话按来源隔离。控制台「平台接入」会列出每个渠道的连接状态、能力标签和接口地址。

**多平台 HTTP 接入**（需先配置 `FEIYU_API_TOKEN` 并重启）：

```sh
curl -X POST http://127.0.0.1:8000/api/v1/messages \
  -H "Authorization: Bearer $FEIYU_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"platform": "dingtalk", "user_id": "alice", "text": "你好"}'
```

- 字段：`platform`（平台标签，1–24 位小写字母/数字/`-`/`_`，默认 `generic`）、`user_id`、`group_id`、`session_id`（至少提供其中一个身份字段）、`text`、`images`（最多 4 个图片，支持 `data:image/...;base64,...` 或 http(s) 地址）、`audio`（音频 data URL 或 http(s) 地址，需要已配置语音转写模型）。文本上限 4000 字。
- 会话标识：群聊 `api:<platform>:group:<group_id>`（同群共享上下文），私聊 `api:<platform>:private:<session_id 或 user_id>`；同一用户在不同平台、不同群互不串话。
- 返回：`reply`、`session`、`platform`、`elapsed_ms`、`multimodal`、`fallback`、`transcript`、`mood`、`mood_label`。模型未配置统一返回 400，模型调用失败返回 502。
- 其他接口（同样使用 `Authorization: Bearer <FEIYU_API_TOKEN>`）：`GET /api/v1/meta`（能力与渠道状态）、`GET /api/v1/persona`（完整角色状态）、`GET /api/v1/sessions?limit=50`（会话列表，含平台/范围/轮数）、`POST /api/v1/sessions/reset`（`{"session": "..."}` 清空指定会话）、`GET /api/v1/events?limit=20`（最近的运行日志）。

**实时通信**：`GET /api/v1/stream` 是 Server-Sent Events 长连接，可用控制台登录 Cookie 或开放接口 Bearer Token 鉴权。连接后先收到 `event: ready`，之后每次状态变化（新消息、日志、情绪、设置）推送一条 `event: update`，空闲时每 15 秒发送 keepalive 注释。控制台用 EventSource 实时刷新界面，断线时自动回退为 30 秒轮询，并在「平台接入」右上角显示当前状态。

## 验证

```sh
.venv/bin/python -m unittest discover -s tests -v
```

集成测试模拟 NapCat WebSocket 和 OpenAI 兼容请求，无需 QQ 账号或付费模型。真实部署时，按顺序发送 `/ping`、连续两条私聊消息，以及启用群里带和不带 `@` 的消息。
