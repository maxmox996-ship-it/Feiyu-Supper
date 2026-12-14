import re
from dataclasses import dataclass


CQ_CODE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\]\r\n]*)?)\]")
MAX_ATTACHMENTS = 8

ATTACHMENT_LABELS = {
    "image": "图片",
    "mface": "表情包",
    "face": "表情",
    "record": "语音",
    "video": "视频",
    "file": "文件",
}


def account_id(value) -> str | None:
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        value = str(value)
        if 1 <= len(value) <= 20 and value.isascii() and value.isdecimal() and value[0] != "0":
            return value
    return None


@dataclass(frozen=True)
class Attachment:
    kind: str

    @property
    def label(self) -> str:
        return ATTACHMENT_LABELS[self.kind]


def render_markers(attachments) -> str:
    """Collapse attachments into compact markers such as `[图片] [图片×2]`."""
    counts: dict[str, int] = {}
    for attachment in attachments:
        counts[attachment.label] = counts.get(attachment.label, 0) + 1
    return " ".join(
        f"[{label}]" if total == 1 else f"[{label}×{total}]" for label, total in counts.items()
    )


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
            attachments.append(Attachment(kind))
    return ParsedMessage("".join(parts).strip(), tuple(attachments), mentioned)


def _from_cq(payload: str, bot_id: str) -> ParsedMessage:
    parts: list[str] = []
    attachments: list[Attachment] = []
    mentioned = False
    last = 0
    for match in CQ_CODE.finditer(payload):
        parts.append(payload[last:match.start()])
        last = match.end()
        name = match[1]
        fields = dict(part.split("=", 1) for part in match[2].split(",") if "=" in part)
        if name == "at":
            if fields.get("qq") == bot_id:
                mentioned = True
        elif name in ATTACHMENT_LABELS and len(attachments) < MAX_ATTACHMENTS:
            attachments.append(Attachment(name))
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
