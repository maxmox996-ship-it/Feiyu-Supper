from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
import os

from pydantic import BaseModel, Field, field_validator


WS_PATH = "/onebot/v11/ws"
BOT_NAME = "肥鱼 Super"
VERSION = "0.1.0"
SILENCE = "[沉默]"


@dataclass(frozen=True)
class Runtime:
    admin_token: str = field(repr=False)
    onebot_token: str = field(repr=False)
    model_api_key: str = field(repr=False)
    database: Path
    api_token: str = ""
    model_timeout: float = 35.0
    action_timeout: float = 10.0
    media_timeout: float = 10.0

    @classmethod
    def from_env(cls):
        return cls(
            admin_token=os.getenv("FEIYU_ADMIN_TOKEN", "").strip(),
            onebot_token=os.getenv("FEIYU_ONEBOT_TOKEN", "").strip(),
            model_api_key=os.getenv("FEIYU_MODEL_API_KEY", "").strip(),
            database=Path(os.getenv("FEIYU_DB_PATH", "data/feiyu.sqlite3")),
            api_token=os.getenv("FEIYU_API_TOKEN", "").strip(),
        )

    def validate(self):
        for name, value in (
            ("FEIYU_ADMIN_TOKEN", self.admin_token),
            ("FEIYU_ONEBOT_TOKEN", self.onebot_token),
        ):
            if len(value) < 16 or not value.isascii() or any(c.isspace() for c in value):
                raise RuntimeError(f"{name} 需使用至少 16 个无空格的 ASCII 字符")
        if self.admin_token == self.onebot_token:
            raise RuntimeError("管理后台和 OneBot 需要使用不同的 Token")
        if self.api_token:
            if len(self.api_token) < 16 or not self.api_token.isascii() or any(c.isspace() for c in self.api_token):
                raise RuntimeError("FEIYU_API_TOKEN 需使用至少 16 个无空格的 ASCII 字符")
            if self.api_token in (self.admin_token, self.onebot_token):
                raise RuntimeError("开放接口需要与后台、OneBot 不同的 Token")


class Settings(BaseModel):
    model_base_url: str = Field(default="", max_length=500)
    model_name: str = Field(default="", max_length=150)
    system_prompt: str = Field(
        default="你是肥鱼 Super。请用清晰、自然的中文回答问题。",
        max_length=5000,
    )
    private_enabled: bool = True
    group_ids: list[str] = Field(default_factory=list, max_length=100)
    history_turns: int = Field(default=8, ge=1, le=20)
    vision_enabled: bool = True
    audio_model: str = Field(default="", max_length=100)
    proactive_enabled: bool = True
    proactive_cooldown_minutes: int = Field(default=10, ge=1, le=120)
    proactive_min_messages: int = Field(default=4, ge=2, le=50)
    proactive_chance: float = Field(default=0.35, ge=0.05, le=1.0)
    proactive_max_per_hour: int = Field(default=3, ge=1, le=20)

    @field_validator("model_base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        if any(c.isspace() for c in value):
            raise ValueError("API 地址不能含有空格")
        parts = urlsplit(value)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path.endswith("/chat/completions")
        ):
            raise ValueError("请填写 HTTP(S) API 根地址，例如 https://api.openai.com/v1")
        # Accessing port also rejects an invalid or out-of-range port.
        if parts.port == 0:
            raise ValueError("API 地址的端口无效")
        return value

    @field_validator("model_name", "system_prompt", "audio_model")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("group_ids")
    @classmethod
    def validate_groups(cls, values: list[str]) -> list[str]:
        groups = dict.fromkeys(value.strip() for value in values)
        if any(
            not 1 <= len(value) <= 20 or not value.isascii() or not value.isdecimal()
            or value.startswith("0")
            for value in groups
        ):
            raise ValueError("群号需使用正整数")
        return list(groups)

    @property
    def model_ready(self) -> bool:
        return bool(self.model_base_url and self.model_name)
