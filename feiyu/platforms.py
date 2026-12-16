import re


MAX_TEXT = 4000
MAX_ID = 64
PLATFORM_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:@-]{1,64}$")

CAPABILITIES = ("文字", "图片", "表情", "语音", "群聊", "多平台")


def platform_label(value: str) -> str:
    label = (value or "generic").strip().lower()
    if not PLATFORM_LABEL.match(label):
        raise ValueError("platform 只能使用 1-24 位小写字母、数字、连字符或下划线")
    return label


def valid_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if not IDENTIFIER.match(text):
        raise ValueError("会话标识只能包含字母、数字和 _ . : @ -，最长 64 位")
    return text


def api_session_key(platform: str, *, user_id: str | None = None, group_id: str | None = None,
                    session_id: str | None = None) -> str:
    """Namespace every external conversation so platforms, groups and users never share context."""
    if group_id:
        return f"api:{platform}:group:{group_id}"
    return f"api:{platform}:private:{session_id or user_id}"


def describe_session(key: str) -> dict:
    """Turn an internal session key back into platform / scope / target for listings."""
    if key == "web:console":
        return {"platform": "web", "scope": "console", "target": "console"}
    parts = key.split(":")
    if parts[0] == "api" and len(parts) >= 4 and parts[2] in ("group", "private"):
        return {"platform": f"api:{parts[1]}", "scope": parts[2], "target": ":".join(parts[3:])}
    if len(parts) >= 3 and parts[1] in ("group", "private"):
        return {"platform": "qq", "scope": parts[1], "target": ":".join(parts[2:])}
    return {"platform": "other", "scope": "session", "target": key}


def channel_catalog(*, qq: dict, api_enabled: bool, web_session: str) -> list[dict]:
    """Describe every channel that currently feeds the same conversation engine."""
    return [
        {
            "id": "qq",
            "label": "QQ · OneBot 11",
            "connected": bool(qq.get("connected")),
            "capabilities": ["文字", "图片", "表情", "语音", "群聊"],
            "detail": f"机器人 QQ {qq['bot_id']}" if qq.get("bot_id") else "反向 WebSocket，等待协议端连接",
            "endpoint": "/onebot/v11/ws",
        },
        {
            "id": "web",
            "label": "网页控制台",
            "connected": True,
            "capabilities": ["文字", "图片", "语音"],
            "detail": f"会话 {web_session}，与 QQ 和其他平台相互隔离",
            "endpoint": "/api/chat",
        },
        {
            "id": "api",
            "label": "开放接口 / Webhook",
            "connected": api_enabled,
            "capabilities": ["文字", "图片", "语音", "群聊", "多平台"],
            "detail": "已启用，Bearer Token 鉴权" if api_enabled else "未启用：在环境变量设置 FEIYU_API_TOKEN 后重启",
            "endpoint": "/api/v1/messages",
        },
    ]
