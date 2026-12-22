"""What t3cc reads from a session's transcript, whichever agent wrote it."""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from t3cc.pull_requests import CreatedPullRequest

TEXT_BLOCK_TYPES = ("text", "input_text", "output_text")


@dataclass(frozen=True)
class Message:
    role: str
    text: str
    created_at: str


@dataclass(frozen=True)
class Transcript:
    path: Path
    stat: os.stat_result
    provider: str
    session_id: str
    title: str
    model: str | None
    cwd: str | None
    branch: str | None
    messages: tuple[Message, ...]
    updated_at: str
    pull_requests: tuple[CreatedPullRequest, ...] = ()

    @property
    def has_user_message(self) -> bool:
        return any(m.role == "user" for m in self.messages)


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        (block.get("text") or "").strip()
        for block in content
        if isinstance(block, dict) and block.get("type") in TEXT_BLOCK_TYPES
    ]
    return "\n".join(part for part in parts if part)


def records(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


def clean(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
