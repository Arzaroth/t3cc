"""Add to an imported thread the messages its session gained in Claude Code since T3 Code last saw it.

T3 shows the messages in its own database and does not read the transcript again after an import.
"""

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from t3cc import timeutil
from t3cc.t3.events import ThreadEvent, new_id
from t3cc.t3.imported import message_events, native_thread
from t3cc.t3.repo import CLAUDE_PROVIDER, T3Repository, Thread, ThreadMessage
from t3cc.transcripts import Message


class HistoryState(StrEnum):
    IN_SYNC = "in-sync"
    BEHIND = "behind"
    DIVERGED = "diverged"
    RUNNING = "running"
    PENDING = "pending"


@dataclass(frozen=True)
class History:
    state: HistoryState
    missing: tuple[Message, ...] = ()
    force: bool = False

    @property
    def adds(self) -> bool:
        return self.state is HistoryState.BEHIND or (self.state is HistoryState.DIVERGED and self.force)

    @property
    def unresolved(self) -> bool:
        return self.state is not HistoryState.IN_SYNC and not self.adds


def _keys(messages: tuple[Message, ...] | list[ThreadMessage]) -> list[tuple[str, str]]:
    return [(m.role, " ".join(m.text.split())) for m in messages]


def _shared_end(transcript: list[tuple[str, str]], shown: list[tuple[str, str]]) -> tuple[int, int]:
    """Where each side stands after their longest common subsequence, at its earliest.

    Sessions repeat short messages, so a later match must not win over an earlier one: it would hide what lies between.
    """
    start = 0
    while start < min(len(transcript), len(shown)) and transcript[start] == shown[start]:
        start += 1
    rest = shown[start:]
    lengths = [0] * (len(rest) + 1)
    longest, end = 0, (start, start)
    for position, message in enumerate(transcript[start:], start + 1):
        diagonal = 0
        for i, other in enumerate(rest, 1):
            above = lengths[i]
            lengths[i] = diagonal + 1 if message == other else max(above, lengths[i - 1])
            diagonal = above
        if lengths[-1] > longest:
            longest = lengths[-1]
            end = (position, start + lengths.index(longest))
    return end


def compare(transcript: tuple[Message, ...], shown: list[ThreadMessage]) -> tuple[HistoryState, tuple[Message, ...]]:
    """What the transcript holds past the last message both sides share.

    Earlier differences are expected: T3 words slash commands and context handoffs its own way.
    """
    transcript_end, shown_end = _shared_end(_keys(transcript), _keys(shown))
    missing = transcript[transcript_end:]
    if not any(m.role == "assistant" for m in missing):
        return HistoryState.IN_SYNC, ()
    return (HistoryState.DIVERGED if shown[shown_end:] else HistoryState.BEHIND), missing


def check(repo: T3Repository, thread: Thread, transcript: tuple[Message, ...], *, force: bool = False) -> History:
    if repo.legacy_import_pending(thread.id):
        return History(HistoryState.PENDING)
    state, missing = compare(transcript, repo.thread_messages(thread.id))
    if missing and repo.has_unfinished_run(thread.id):
        return History(HistoryState.RUNNING, missing)
    return History(state, missing, force)


def _add(repo: T3Repository, thread: Thread, session_id: str, missing: tuple[Message, ...], now: str) -> None:
    updated_at = max(thread.updated_at, *(m.created_at for m in missing))
    fresh = native_thread(thread.id, CLAUDE_PROVIDER, session_id, missing[0].created_at, updated_at)
    current = repo.active_provider_thread(thread.id) or fresh
    # Without a native session T3 starts a new one; a conversation head would cut the session before the new messages.
    resumed = {
        **current,
        "nativeThreadRef": current["nativeThreadRef"] or fresh["nativeThreadRef"],
        "nativeConversationHeadRef": None,
        "updatedAt": updated_at,
    }
    start = repo.last_ordinal(thread.id)
    events = [event for index, m in enumerate(missing, start) for event in message_events(thread.id, index, m)]
    events.append(
        ThreadEvent(
            f"t3cc:history:{new_id()}",
            "provider-thread.updated",
            updated_at,
            resumed,
            driver=resumed["driver"],
            provider_instance_id=resumed["providerInstanceId"],
        )
    )
    repo.events.thread_events(thread.id, events, now)


def catch_up(
    repo: T3Repository,
    thread: Thread,
    session_id: str,
    transcript: tuple[Message, ...],
    *,
    force: bool = False,
    now: str | None = None,
) -> History:
    con: sqlite3.Connection = repo.con
    with con:
        con.execute("BEGIN IMMEDIATE")
        history = check(repo, thread, transcript, force=force)
        if history.adds:
            _add(repo, thread, session_id, history.missing, now or timeutil.now_iso())
    return history
