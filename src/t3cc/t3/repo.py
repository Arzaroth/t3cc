import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from t3cc.errors import T3ccError
from t3cc.t3.events import EventWriter, ThreadEvent, new_id

CLAUDE_PROVIDER = "claudeAgent"
CODEX_PROVIDER = "codex"
FINISHED_RUNS = ("completed", "cancelled", "failed", "interrupted", "rolled_back")


@dataclass(frozen=True)
class Project:
    id: str
    title: str
    workspace_root: str


@dataclass(frozen=True)
class NewProject:
    """A project to create for a workspace root no T3 project covers yet."""

    workspace_root: str

    @property
    def title(self) -> str:
        return Path(self.workspace_root).name or self.workspace_root


@dataclass(frozen=True)
class Thread:
    id: str
    title: str
    branch: str | None
    worktree_path: str | None
    model: str | None
    updated_at: str
    workspace_root: str
    provider: str | None
    resume_session_id: str | None
    runtime_cwd: str | None
    imported_from: str | None = None


@dataclass(frozen=True)
class ThreadMessage:
    role: str
    text: str
    attachment_names: tuple[str, ...]
    created_at: str


def _json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(value: str | None) -> list:
    try:
        parsed = json.loads(value or "[]")
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def _attachment_names(attachments: object) -> tuple[str, ...]:
    if not isinstance(attachments, list):
        return ()
    return tuple(str(a.get("name") or a.get("type") or "file") for a in attachments if isinstance(a, dict))


def _imported_from(runtime_payload: dict) -> str | None:
    transcripts = runtime_payload.get("importedTranscripts")
    if not isinstance(transcripts, list) or not transcripts or not isinstance(transcripts[0], dict):
        return None
    path = transcripts[0].get("filePath")
    return path if isinstance(path, str) else None


def pick_threads(
    threads: list[Thread],
    refs: list[str],
    *,
    noun: str = "threads",
    keys: Callable[[Thread], tuple[str | None, ...]] = lambda t: (t.id,),
) -> list[Thread]:
    """Every thread when refs is empty, else the one thread each ref names exactly or by prefix."""
    if not refs:
        return threads
    selected = []
    for ref in refs:
        hits = [t for t in threads if ref in keys(t)] or [
            t for t in threads if any(key and key.startswith(ref) for key in keys(t))
        ]
        if len(hits) != 1:
            raise T3ccError(f"'{ref}' matches {len(hits)} {noun}")
        selected.append(hits[0])
    return selected


def imported_thread_id(session_id: str, provider: str = CLAUDE_PROVIDER) -> str:
    return f"import:{provider}:{session_id}"


def provider_thread_id(driver: str, provider_instance_id: str, native_thread_id: str) -> str:
    parts = ("provider", driver, "provider-instance", provider_instance_id, "native-thread", native_thread_id)
    return ":".join(["provider-thread", *(quote(part, safe="!*'()") for part in parts)])


class T3Repository:
    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self.events = EventWriter(con)

    def projects(self) -> list[Project]:
        rows = self.con.execute(
            "SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
        ).fetchall()
        return [Project(r["project_id"], r["title"], r["workspace_root"]) for r in rows]

    def native_session_ids(self) -> set[str]:
        """Claude and Codex sessions T3 Code started itself, whatever its thread ids look like."""
        cursors = self.con.execute("SELECT resume_cursor_json FROM provider_session_runtime")
        native = {sid for (cursor,) in cursors if isinstance(sid := _json(cursor).get("resume"), str)}
        provider_threads = self.con.execute(
            "SELECT json_extract(payload_json, '$.nativeThreadRef.nativeId') FROM "
            "orchestration_v2_projection_provider_threads WHERE driver IN (?, ?)",
            (CLAUDE_PROVIDER, CODEX_PROVIDER),
        )
        return native | {sid for (sid,) in provider_threads if sid}

    def imported_session_ids(self) -> set[str]:
        prefixes = [imported_thread_id("", provider) for provider in (CLAUDE_PROVIDER, CODEX_PROVIDER)]
        rows = self.con.execute(
            "SELECT thread_id FROM orchestration_v2_projection_threads WHERE thread_id GLOB ? OR thread_id GLOB ?",
            [f"{prefix}*" for prefix in prefixes],
        )
        return {thread_id.rsplit(":", 1)[1] for (thread_id,) in rows}

    def create_project(self, new: NewProject, now: str) -> Project:
        project = Project(new_id(), new.title, new.workspace_root)
        self.events.project_created(
            {
                "projectId": project.id,
                "title": project.title,
                "workspaceRoot": project.workspace_root,
                "defaultModelSelection": None,
                "faviconPath": None,
                "projectIcon": None,
                "scripts": [],
                "createdAt": now,
                "updatedAt": now,
            }
        )
        return project

    def bind_session(
        self, *, provider: str, thread_id: str, session_id: str, cwd: str, source: dict, last_seen_at: str
    ) -> None:
        if provider == CLAUDE_PROVIDER:
            cursor = {"threadId": thread_id, "resume": session_id}
        else:
            cursor = {"threadId": session_id}
        self.con.execute(
            """INSERT INTO provider_session_runtime (thread_id, provider_name, provider_instance_id, adapter_key,
                 runtime_mode, status, last_seen_at, resume_cursor_json, runtime_payload_json)
               VALUES (?, ?, ?, ?, 'full-access', 'stopped', ?, ?, ?)
               ON CONFLICT (thread_id) DO NOTHING""",
            (
                thread_id,
                provider,
                provider,
                provider,
                last_seen_at,
                json.dumps(cursor),
                json.dumps({"cwd": cwd, "importedTranscripts": [source]}),
            ),
        )

    def threads(self) -> list[Thread]:
        rows = self.con.execute(
            """SELECT t.thread_id, t.title, t.payload_json, t.updated_at, p.workspace_root,
                      pt.driver, pt.payload_json AS provider_thread_json,
                      r.provider_name, r.resume_cursor_json, r.runtime_payload_json
               FROM orchestration_v2_projection_threads t
               JOIN projection_projects p ON p.project_id = t.project_id
               LEFT JOIN orchestration_v2_projection_provider_threads pt
                 ON pt.provider_thread_id = t.active_provider_thread_id
               LEFT JOIN provider_session_runtime r ON r.thread_id = t.thread_id
               WHERE t.deleted_at IS NULL
                 AND json_extract(t.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent'
                 AND json_extract(t.payload_json, '$.lineage.sideChat') IS NOT 1
               ORDER BY t.updated_at DESC, t.thread_id"""
        ).fetchall()
        threads = []
        for r in rows:
            payload = _json(r["payload_json"])
            native_ref = _json(r["provider_thread_json"]).get("nativeThreadRef")
            native_id = native_ref.get("nativeId") if isinstance(native_ref, dict) else None
            model_selection = payload.get("modelSelection")
            runtime_payload = _json(r["runtime_payload_json"])
            threads.append(
                Thread(
                    id=r["thread_id"],
                    title=r["title"],
                    branch=payload.get("branch"),
                    worktree_path=payload.get("worktreePath"),
                    model=model_selection.get("model") if isinstance(model_selection, dict) else None,
                    updated_at=r["updated_at"],
                    workspace_root=r["workspace_root"],
                    provider=r["driver"] or r["provider_name"],
                    resume_session_id=native_id or _json(r["resume_cursor_json"]).get("resume"),
                    runtime_cwd=runtime_payload.get("cwd"),
                    imported_from=_imported_from(runtime_payload),
                )
            )
        return threads

    def legacy_import_pending(self, thread_id: str) -> bool:
        """Whether T3 has yet to move this thread's messages over from its 0.0.x tables."""
        row = self.con.execute(
            "SELECT 1 FROM orchestration_v2_legacy_imports WHERE thread_id = ? AND transcript_imported_at IS NULL",
            (thread_id,),
        ).fetchone()
        return row is not None

    def has_unfinished_run(self, thread_id: str) -> bool:
        row = self.con.execute(
            f"""SELECT 1 FROM orchestration_v2_projection_runs
                WHERE thread_id = ? AND status NOT IN ({", ".join("?" * len(FINISHED_RUNS))}) LIMIT 1""",
            (thread_id, *FINISHED_RUNS),
        ).fetchone()
        return row is not None

    def last_ordinal(self, thread_id: str) -> int:
        return self.con.execute(
            "SELECT COALESCE(MAX(ordinal), 0) FROM orchestration_v2_turn_item_positions WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()[0]

    def active_provider_thread(self, thread_id: str) -> dict:
        row = self.con.execute(
            """SELECT pt.payload_json FROM orchestration_v2_projection_threads t
               JOIN orchestration_v2_projection_provider_threads pt
                 ON pt.provider_thread_id = t.active_provider_thread_id
               WHERE t.thread_id = ?""",
            (thread_id,),
        ).fetchone()
        return _json(row[0]) if row else {}

    def thread_messages(self, thread_id: str) -> list[ThreadMessage]:
        if self.legacy_import_pending(thread_id):
            rows = self.con.execute(
                """SELECT role, text, attachments_json, created_at FROM projection_thread_messages
                   WHERE thread_id = ? AND role IN ('user', 'assistant')
                   ORDER BY created_at, message_id""",
                (thread_id,),
            ).fetchall()
            return [
                ThreadMessage(
                    r["role"], r["text"], _attachment_names(_json_list(r["attachments_json"])), r["created_at"]
                )
                for r in rows
            ]
        rows = self.con.execute(
            """SELECT role, payload_json, created_at FROM orchestration_v2_projection_messages
               WHERE thread_id = ? AND streaming = 0
                 AND (role = 'assistant'
                      OR (role = 'user' AND COALESCE(json_extract(payload_json, '$.createdBy'), 'user') = 'user'))
               ORDER BY created_at, message_id""",
            (thread_id,),
        ).fetchall()
        messages = []
        for r in rows:
            payload = _json(r["payload_json"])
            names = _attachment_names(payload.get("attachments"))
            messages.append(ThreadMessage(r["role"], str(payload.get("text") or ""), names, r["created_at"]))
        return messages

    def auto_settles(self, thread_id: str) -> bool:
        return self._thread_payload(thread_id).get("autoSettleDisabledAt") is None

    def pull_request_keys(self, thread_id: str) -> set[str]:
        """Keys of the PRs the thread links now or that t3cc ever linked to it, so an unlinked PR stays unlinked."""
        linked_by_t3cc = self.con.execute(
            """SELECT payload_json FROM orchestration_events
               WHERE aggregate_kind = 'thread' AND stream_id = ?
                 AND event_type IN ('thread.created', 'thread.pull-request-synced')
                 AND (event_id GLOB 'agent-session-import:*' OR event_id GLOB 't3cc:pull-request-link:*')""",
            (thread_id,),
        ).fetchall()
        payloads = [self._thread_payload(thread_id), *(_json(row[0]) for row in linked_by_t3cc)]
        return {
            f"{link['host']}/{link['repository']}#{link['number']}".lower()
            for payload in payloads
            for link in payload.get("pullRequests") or []
        }

    def link_pull_requests(self, thread_id: str, links: list[dict], now: str) -> None:
        thread = self._thread_payload(thread_id)
        thread |= {"pullRequests": [*(thread.get("pullRequests") or []), *links], "updatedAt": now}
        event = ThreadEvent(
            f"t3cc:pull-request-link:{new_id()}",
            "thread.pull-request-synced",
            now,
            thread,
            provider_instance_id=thread["providerInstanceId"],
        )
        self.events.thread_events(thread_id, [event], now)

    def _thread_payload(self, thread_id: str) -> dict:
        row = self.con.execute(
            "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        return _json(row[0] if row else None)
