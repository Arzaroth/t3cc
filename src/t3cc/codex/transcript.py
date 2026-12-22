"""Read a Codex rollout the way T3 Code's own AgentSessionScanner does, minus its 200-message cap.

Codex can record a prompt several times: as an event, as an item, and as the model's input, where the setup
context it injects looks like a prompt too. The event or the item is what the user typed, so it wins.
"""

import re
from pathlib import Path
from typing import Any

from t3cc import pull_requests, timeutil
from t3cc.codex.store import CodexStore, rollout_id
from t3cc.pull_requests import CreatedPullRequest
from t3cc.t3.repo import CODEX_PROVIDER
from t3cc.transcripts import Message, Transcript, clean, extract_text, records

DEFAULT_MODEL = "gpt-6.3-astra"
SETUP_CONTEXT = re.compile(
    r"^(?:\s*(?:<(recommended_plugins|environment_context|user_instructions|INSTRUCTIONS|in-app-browser-context"
    r"|external_codex_apps_open_page|image|user_action)(?:\s[^>]*)?>[\s\S]*?</\1>"
    r"|# AGENTS\.md instructions\b[^\n]*|## My request for Codex:))+"
)


def _command(item: dict) -> str:
    command = item.get("command")
    if isinstance(command, list) and command:
        return str(command[-1])
    return clean(command)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def parse(path: Path, store: CodexStore) -> Transcript:
    stat = path.stat()
    fallback = timeutil.from_epoch(stat.st_mtime)
    session_id = rollout_id(path) or path.stem
    model = cwd = branch = None
    messages: list[Message] = []
    typed: list[Message] = []
    sent: list[Message] = []
    created: dict[str, CreatedPullRequest] = {}

    def end_prompt() -> None:
        texts = dict.fromkeys(m.text for m in typed)
        messages.extend(next(m for m in typed if m.text == text) for text in texts)
        if not typed:
            messages.extend(m for m in sent if SETUP_CONTEXT.sub("", m.text).strip())
        typed.clear()
        sent.clear()

    for record in records(path):
        payload = _dict(record.get("payload"))
        kind, name = record.get("type"), payload.get("type")
        at = timeutil.normalize(record.get("timestamp"), fallback)
        if kind == "session_meta":
            cwd = clean(payload.get("cwd")) or cwd
            branch = clean(_dict(payload.get("git")).get("branch")) or branch
        elif kind == "turn_context":
            cwd = clean(payload.get("cwd")) or cwd
            model = clean(payload.get("model")) or model
        elif kind == "event_msg" and name == "user_message":
            typed.append(Message("user", clean(payload.get("message")), at))
        elif kind == "event_msg" and name == "item_completed":
            item = _dict(payload.get("item"))
            if item.get("type") == "UserMessage":
                typed.append(Message("user", extract_text(item.get("content")), at))
            elif item.get("type") == "CommandExecution":
                for pr in pull_requests.created_by(_command(item), clean(item.get("aggregated_output"))):
                    created.setdefault(pr.key, CreatedPullRequest(pr.host, pr.repository, pr.number, pr.url, at))
        elif kind == "response_item" and name == "message":
            text = extract_text(payload.get("content"))
            if text and payload.get("role") == "user":
                sent.append(Message("user", text, at))
            elif text and payload.get("role") == "assistant":
                end_prompt()
                messages.append(Message("assistant", text, at))
        typed = [m for m in typed if m.text]
    end_prompt()

    first_user = next((m for m in messages if m.role == "user"), None)
    request = SETUP_CONTEXT.sub("", first_user.text).strip() if first_user else ""
    return Transcript(
        path=path,
        stat=stat,
        provider=CODEX_PROVIDER,
        session_id=session_id,
        title=store.thread_name(session_id) or request.split("\n")[0][:100].strip() or "Imported thread",
        model=model,
        cwd=cwd,
        branch=branch,
        messages=tuple(messages),
        updated_at=fallback,
        pull_requests=tuple(created.values()),
    )
