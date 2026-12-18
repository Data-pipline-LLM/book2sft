"""Versioned messages shared by the edge, tracker, and workers."""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Envelope:
    event_id: str
    event_type: str
    schema_version: int
    job_id: str
    book_id: str
    chunk_id: str | None
    attempt: int
    epoch: int
    idempotency_key: str
    payload: dict

    def __post_init__(self):
        if self.schema_version != 1 or self.attempt < 1 or self.epoch < 0:
            raise ValueError("unsupported message version or invalid attempt/epoch")
        if not all(
            (
                self.event_id,
                self.event_type,
                self.job_id,
                self.book_id,
                self.idempotency_key,
            )
        ):
            raise ValueError("missing message identity")
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be an object")

    @classmethod
    def from_json(cls, data: bytes):
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("message must be an object")
        return cls(**value)

    def to_json(self) -> bytes:
        from dataclasses import asdict

        return json.dumps(
            asdict(self),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
