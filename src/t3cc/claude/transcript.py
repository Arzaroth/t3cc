"""Read a Claude Code transcript the way T3 Code's own AgentSessionScanner does, minus its 200-message cap."""

from pathlib import Path
from typing import Any

from t3cc import pull_requests, timeutil
from t3cc.pull_requests import CreatedPullRequest
from t3cc.t3.repo import CLAUDE_PROVIDER
from t3cc.transcripts import Message, Transcript, clean, extract_text, records

DEFAULT_MODEL = "claude-opus-5-5"


def _tool_output(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(block.get("text") or "" for block in content if isinstance(block, dict))


def parse(path: Path) -> Transcript:
    stat = path.stat()
    fallback = timeutil.from_epoch(stat.st_mtime)
    session_id = path.stem
    ai_title = custom_title = model = cwd = branch = None
    messages: list[Message] = []
    commands: dict[str, str] = {}
    created: dict[str, CreatedPullRequest] = {}
    for record in records(path):
        if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
            continue
        session_id = clean(record.get("sessionId")) or session_id
        ai_title = clean(record.get("aiTitle")) or ai_title
        custom_title = clean(record.get("customTitle")) or custom_title
        cwd = cwd or clean(record.get("cwd")) or None
        branch = clean(record.get("gitBranch")) or branch
        message = record.get("message")
        if not isinstance(message, dict):
            message = {}
        record_model = clean(message.get("model"))
        if record_model and record_model != "<synthetic>":
            model = record_model
        if record.get("type") not in ("user", "assistant"):
            continue
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                tool_input = block.get("input")
                command = tool_input.get("command") if isinstance(tool_input, dict) else None
                if isinstance(command, str):
                    commands[str(block.get("id"))] = command
            elif block.get("type") == "tool_result" and (command := commands.get(str(block.get("tool_use_id")))):
                at = timeutil.normalize(record.get("timestamp"), fallback)
                for pr in pull_requests.created_by(command, _tool_output(block.get("content"))):
                    created.setdefault(pr.key, CreatedPullRequest(pr.host, pr.repository, pr.number, pr.url, at))
        text = extract_text(content)
        if text:
            messages.append(Message(record["type"], text, timeutil.normalize(record.get("timestamp"), fallback)))
    first_user = next((m for m in messages if m.role == "user"), None)
    derived = first_user.text.split("\n")[0][:100].strip() if first_user else ""
    return Transcript(
        path=path,
        stat=stat,
        provider=CLAUDE_PROVIDER,
        session_id=session_id,
        title=custom_title or ai_title or derived or "Imported thread",
        model=model,
        cwd=cwd,
        branch=branch,
        messages=tuple(messages),
        updated_at=fallback,
        pull_requests=tuple(created.values()),
    )
