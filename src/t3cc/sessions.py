"""The sessions of both agents, found by id and read whichever agent wrote them."""

from pathlib import Path

from t3cc.claude import transcript as claude_transcript
from t3cc.claude.store import ClaudeStore
from t3cc.codex import transcript as codex_transcript
from t3cc.codex.store import CodexStore
from t3cc.errors import T3ccError
from t3cc.paths import Paths
from t3cc.transcripts import Transcript

AGENTS = ("claude", "codex")


class Sessions:
    def __init__(self, paths: Paths):
        self.claude = ClaudeStore(paths.claude_projects)
        self.codex = CodexStore(paths.codex_home)

    def all_transcripts(self, agent: str | None = None) -> list[Path]:
        found = self.claude.all_transcripts() if agent != "codex" else []
        if agent != "claude":
            found += self.codex.all_transcripts()
        return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)

    def find(self, ref: str) -> Path:
        rollout = self.codex.match(ref)
        if rollout is None:
            return self.claude.find(ref)
        if not Path(ref).suffix and self.claude.has(ref):
            raise T3ccError(f"'{ref}' is ambiguous: both a Claude Code and a Codex session match")
        return rollout

    def parse(self, path: Path) -> Transcript:
        if self.codex.is_rollout(path):
            return codex_transcript.parse(path, self.codex)
        return claude_transcript.parse(path)
