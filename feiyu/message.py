import re
from dataclasses import dataclass


CQ_CODE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\]\r\n]*)?)\]")
MAX_ATTACHMENTS = 8
FACE_MARKER = re.compile(r"\[表情[:：]([^\[\]\r\n]{1,8})\]")

ATTACHMENT_LABELS = {
    "image": "图片",
    "mface": "表情包",
    "face": "表情",
    "record": "语音",
    "video": "视频",
    "file": "文件",
}

# QQ 系统表情 ID -> 中文名。用于把入站表情变可读、把回复里的 [表情:微笑] 发成 QQ 表情。
QQ_FACES = {
    0: "惊讶", 1: "撇嘴", 2: "色", 3: "发呆", 4: "得意", 5: "流泪", 6: "害羞",
    7: "闭嘴", 8: "睡", 9: "大哭", 10: "尴尬", 11: "发怒", 12: "调皮", 13: "呲牙",
    14: "微笑", 15: "难过", 16: "酷", 18: "抓狂", 19: "吐", 20: "偷笑", 21: "可爱",
    22: "白眼", 23: "傲慢", 24: "饥饿", 25: "困", 26: "惊恐", 27: "流汗", 28: "憨笑",
    29: "悠闲", 30: "奋斗", 31: "咒骂", 32: "疑问", 33: "嘘", 34: "晕", 35: "折磨",
    36: "衰", 37: "骷髅", 38: "敲打", 39: "再见", 41: "发抖", 42: "爱情", 43: "跳跳",
    46: "猪头", 49: "拥抱", 53: "蛋糕", 54: "闪电", 55: "炸弹", 56: "刀", 57: "足球",
    59: "便便", 60: "咖啡", 61: "饭", 63: "玫瑰", 64: "凋谢", 66: "爱心", 67: "心碎",
    69: "礼物", 74: "太阳", 75: "月亮", 76: "赞", 77: "踩", 78: "握手", 79: "胜利",
    85: "飞吻", 86: "怄火", 89: "西瓜", 96: "冷汗", 97: "擦汗", 98: "抠鼻", 99: "鼓掌",
    100: "糗大了", 101: "坏笑", 102: "左哼哼", 103: "右哼哼", 104: "哈欠", 105: "鄙视",
    106: "委屈", 107: "快哭了", 108: "阴险", 109: "亲亲", 110: "吓", 111: "可怜",
    112: "菜刀", 113: "啤酒", 114: "篮球", 115: "乒乓", 116: "示爱", 117: "瓢虫",
    118: "抱拳", 119: "勾引", 120: "拳头", 121: "差劲", 122: "爱你", 123: "NO",
    124: "OK", 125: "转圈", 126: "磕头", 127: "回头", 128: "跳绳", 129: "投降",
    130: "激动", 131: "乱舞", 132: "献吻", 133: "左太极", 134: "右太极", 136: "双喜",
    137: "鞭炮", 138: "灯笼", 140: "K歌", 141: "购物", 142: "邮件", 143: "帅",
    144: "喝彩", 145: "祈祷", 146: "爆筋", 147: "棒棒糖", 148: "喝奶", 151: "飞机",
    158: "钞票", 168: "药", 169: "手枪", 171: "茶", 172: "眨眼睛", 173: "泪奔",
    174: "无奈", 175: "卖萌", 176: "小纠结", 177: "喷血", 178: "斜眼笑", 179: "doge",
    180: "惊喜", 181: "骚扰", 182: "笑哭", 183: "我最美", 184: "点赞", 185: "无聊",
    186: "托腮", 187: "托脸", 188: "吃瓜", 189: "送花", 190: "害怕", 191: "花痴",
    192: "小激动", 193: "拉钩", 194: "飙泪", 195: "我不看", 196: "宝宝", 197: "哈哈",
    198: "乖",
}
FACE_IDS = {name: face_id for face_id, name in QQ_FACES.items()}


def account_id(value) -> str | None:
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        value = str(value)
        if 1 <= len(value) <= 20 and value.isascii() and value.isdecimal() and value[0] != "0":
            return value
    return None


def _clean_detail(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("[", "").replace("]", "").replace("×", "")
    return " ".join(text.split())[:12]


def _face_detail(value) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return QQ_FACES.get(value, "")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return QQ_FACES.get(int(value), "")
    return ""


@dataclass(frozen=True)
class Attachment:
    kind: str
    url: str | None = None
    file: str | None = None
    detail: str = ""

    @property
    def label(self) -> str:
        return ATTACHMENT_LABELS[self.kind]

    @property
    def marker(self) -> str:
        return f"[{self.label}:{self.detail}]" if self.detail else f"[{self.label}]"


def render_markers(attachments) -> str:
    """Collapse attachments into compact markers such as `[图片] [图片×2]`."""
    counts: dict[str, int] = {}
    for attachment in attachments:
        counts[attachment.marker] = counts.get(attachment.marker, 0) + 1
    rendered = []
    for marker, total in counts.items():
        if total == 1:
            rendered.append(marker)
        else:
            rendered.append(f"{marker[:-1]}×{total}]")
    return " ".join(rendered)


@dataclass(frozen=True)
class ParsedMessage:
    text: str
    attachments: tuple[Attachment, ...] = ()
    mentioned: bool = False

    @property
    def has_content(self) -> bool:
        return bool(self.text or self.attachments)

    @property
    def markers(self) -> list[str]:
        rendered = render_markers(self.attachments)
        return rendered.split(" ") if rendered else []

    @property
    def prompt(self) -> str:
        return " ".join(part for part in (self.text, render_markers(self.attachments)) if part)

    @property
    def modality(self) -> str:
        labels = list(dict.fromkeys(attachment.label for attachment in self.attachments))
        if not labels:
            return "文本"
        return f"文本+{'+'.join(labels)}" if self.text else "+".join(labels)


def _text_field(data: dict, *names) -> str | None:
    for name in names:
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _build_attachment(kind: str, data: dict) -> Attachment:
    url = _text_field(data, "url")
    file = _text_field(data, "file")
    detail = ""
    if kind == "face":
        detail = _face_detail(data.get("id"))
    elif kind == "mface":
        detail = _clean_detail(data.get("summary"))
    return Attachment(kind, url, file, detail)


def _from_segments(payload: list, bot_id: str) -> ParsedMessage:
    parts: list[str] = []
    attachments: list[Attachment] = []
    mentioned = False
    for segment in payload:
        if not isinstance(segment, dict):
            continue
        data = segment.get("data")
        if not isinstance(data, dict):
            continue
        kind = segment.get("type")
        if kind == "text":
            text = data.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif kind == "at":
            if account_id(data.get("qq")) == bot_id:
                mentioned = True
        elif kind in ATTACHMENT_LABELS and len(attachments) < MAX_ATTACHMENTS:
            attachments.append(_build_attachment(kind, data))
    return ParsedMessage("".join(parts).strip(), tuple(attachments), mentioned)


def _unescape_cq(value: str) -> str:
    return (
        value.replace("&#44;", ",")
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&amp;", "&")
    )


def _from_cq(payload: str, bot_id: str) -> ParsedMessage:
    parts: list[str] = []
    attachments: list[Attachment] = []
    mentioned = False
    last = 0
    for match in CQ_CODE.finditer(payload):
        parts.append(payload[last:match.start()])
        last = match.end()
        name = match[1]
        fields = {
            key: _unescape_cq(value)
            for part in match[2].split(",")
            if "=" in part
            for key, value in (part.split("=", 1),)
        }
        if name == "at":
            if fields.get("qq") == bot_id:
                mentioned = True
        elif name in ATTACHMENT_LABELS and len(attachments) < MAX_ATTACHMENTS:
            attachments.append(_build_attachment(name, fields))
    parts.append(payload[last:])
    text = "".join(parts).replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")
    return ParsedMessage(text.strip(), tuple(attachments), mentioned)


def parse_content(payload, bot_id: str) -> ParsedMessage:
    """Normalize an OneBot message (segment array or CQ string) into text plus attachments."""
    if isinstance(payload, list):
        return _from_segments(payload, bot_id)
    if isinstance(payload, str):
        return _from_cq(payload, bot_id)
    return ParsedMessage("")


def reply_segments(text: str) -> list[dict]:
    """Turn `你好[表情:微笑]` into OneBot segments, keeping unknown markers as plain text."""
    segments: list[dict] = []
    buffer: list[str] = []
    last = 0

    def flush():
        chunk = "".join(buffer)
        buffer.clear()
        if chunk:
            segments.append({"type": "text", "data": {"text": chunk}})

    for match in FACE_MARKER.finditer(text):
        name = match.group(1).strip()
        face_id = FACE_IDS.get(name)
        if face_id is None:
            continue
        buffer.append(text[last:match.start()])
        flush()
        segments.append({"type": "face", "data": {"id": str(face_id)}})
        last = match.end()
    buffer.append(text[last:])
    flush()
    return segments or [{"type": "text", "data": {"text": text}}]
