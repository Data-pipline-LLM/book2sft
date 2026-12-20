"""Versioned RabbitMQ request and response for OpenAI-compatible model calls."""

import json
import re
from dataclasses import asdict, dataclass


REPLY_QUEUE = re.compile(r"q\.llm\.responses\.[a-z0-9-]{1,64}$")
PATHS = {"/v1/chat/completions", "/v1/models"}
PROFILES = {"ocr", "chunker", "sft"}


@dataclass(frozen=True)
class LLMRequest:
    request_id: str
    schema_version: int
    profile: str
    reply_to: str
    path: str
    body: dict | None

    def __post_init__(self):
        if (
            not self.request_id
            or self.schema_version != 1
            or self.profile not in PROFILES
            or not REPLY_QUEUE.fullmatch(self.reply_to)
            or self.path not in PATHS
            or (self.path.endswith("completions") and not isinstance(self.body, dict))
            or (self.path.endswith("models") and self.body is not None)
        ):
            raise ValueError("invalid LLM request")

    @classmethod
    def from_json(cls, data: bytes):
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("LLM request must be an object")
        return cls(**value)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=False, allow_nan=False).encode()


@dataclass(frozen=True)
class LLMResponse:
    request_id: str
    schema_version: int
    status: int
    body: dict

    def __post_init__(self):
        if (
            not self.request_id
            or self.schema_version != 1
            or not 100 <= self.status <= 599
            or not isinstance(self.body, dict)
        ):
            raise ValueError("invalid LLM response")

    @classmethod
    def from_json(cls, data: bytes):
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("LLM response must be an object")
        return cls(**value)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=False, allow_nan=False).encode()
