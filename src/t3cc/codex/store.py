"""Codex's sessions: one rollout file each, filed by date whatever folder they ran in."""

import json
import re
from pathlib import Path

from resumove import codex

from t3cc.errors import T3ccError

ROLLOUT_ID = re.compile(r"-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def rollout_id(path: Path) -> str | None:
    match = ROLLOUT_ID.search(path.stem)
    return match[1] if match else None


def is_subagent(path: Path) -> bool:
    with path.open("rb") as fh:
        try:
            source = json.loads(fh.readline())["payload"]["source"]
        except (ValueError, KeyError, TypeError):
            return False
    return isinstance(source, dict) and "subagent" in source


class CodexStore:
    def __init__(self, home: Path):
        self.home = home

    def _rollouts(self) -> dict[str, Path]:
        found = {rollout_id(path): path for path in self.home.glob("sessions/*/*/*/rollout-*.jsonl")}
        return {session_id: path for session_id, path in found.items() if session_id}

    @staticmethod
    def is_rollout(path: Path) -> bool:
        return path.name.startswith("rollout-") and rollout_id(path) is not None

    def all_transcripts(self) -> list[Path]:
        paths = [path for path in self._rollouts().values() if not is_subagent(path)]
        return sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)

    def match(self, ref: str) -> Path | None:
        """The rollout a path, a session id or an id prefix names, if any."""
        candidate = Path(ref).expanduser()
        if candidate.suffix == ".jsonl" and candidate.is_file():
            return candidate if self.is_rollout(candidate) else None
        hits = {session_id: path for session_id, path in self._rollouts().items() if session_id.startswith(ref)}
        if len(hits) > 1:
            raise T3ccError(f"'{ref}' is ambiguous: {', '.join(sorted(hits)[:5])}")
        for path in hits.values():
            if is_subagent(path):
                raise T3ccError(f"{rollout_id(path)} is a Codex subagent: use the session that spawned it")
            return path
        return None

    def thread_name(self, session_id: str) -> str | None:
        return codex.thread_name(self.home, session_id)
