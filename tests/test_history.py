import json

import pytest

from conftest import assistant, user
from t3cc import history
from t3cc.history import HistoryState
from t3cc.t3 import db
from t3cc.t3.repo import T3Repository, ThreadMessage
from t3cc.transcripts import Message
from test_cli import run

SID = "aaaaaaaa-0000-4000-8000-000000000001"
THREAD = f"import:claudeAgent:{SID}"
FIRST = [user("hello", "2026-09-01T10:00:00.000Z"), assistant("hi", "2026-09-01T10:00:01.000Z")]
LATER = [user("more", "2026-09-02T10:00:00.000Z"), assistant("done", "2026-09-02T10:00:01.000Z")]


def said(*pairs):
    return tuple(Message(role, text, "t") for role, text in pairs)


def shown(*pairs):
    return [ThreadMessage(role, text, (), "t") for role, text in pairs]


@pytest.fixture
def imported(world, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    world.project(root)
    world.transcript(root, FIRST, SID)
    assert run(world, "import", SID)[0] == 0
    world.root_dir = root
    return world


def continue_in_claude(world, records=LATER):
    return world.transcript(world.root_dir, [*FIRST, *records], SID)


def texts(world):
    return [m.text for m in T3Repository(world.db()).thread_messages(THREAD)]


def payload(world, table):
    return json.loads(world.db().execute(f"SELECT payload_json FROM orchestration_v2_projection_{table}").fetchone()[0])


def add_run(world, status):
    with world.db() as con:
        con.execute(
            "INSERT INTO orchestration_v2_projection_runs (run_id, thread_id, ordinal, provider, status, requested_at,"
            " payload_json) VALUES ('r', ?, 1, 'claudeAgent', ?, 'x', '{}')",
            (THREAD, status),
        )


def add_t3_message(world, text):
    message = {"role": "user", "text": text, "createdBy": "user"}
    with world.db() as con:
        con.execute(
            "INSERT INTO orchestration_v2_projection_messages (message_id, thread_id, role, streaming, created_at,"
            " updated_at, payload_json) VALUES ('t3', ?, 'user', 0, '2026-09-01T11:00:00.000Z', 'x', ?)",
            (THREAD, json.dumps(message)),
        )


A, B, C = ("user", "a"), ("assistant", "b"), ("assistant", "c")


@pytest.mark.parametrize(
    ("transcript", "in_t3", "state", "missing"),
    [
        ((A, B), (A, B), HistoryState.IN_SYNC, 0),
        ((A, ("assistant", "b\n c")), (A, ("assistant", "b c")), HistoryState.IN_SYNC, 0),
        ((A, B, C), (A, B), HistoryState.BEHIND, 1),
        ((A, B, C), (A, B, ("user", "x")), HistoryState.DIVERGED, 1),
        ((A, B), (A, B, ("user", "x")), HistoryState.IN_SYNC, 0),
        ((A, B, ("user", "/model")), (A, B), HistoryState.IN_SYNC, 0),
        ((("user", "<command-name>/x</command-name>"), B), (("user", "$x"), B), HistoryState.IN_SYNC, 0),
        ((A, B, C, A, B), (A, B), HistoryState.BEHIND, 3),
        ((("user", "/x"), B, ("user", "note"), C, A, B, C), (("user", "$x"), B, C), HistoryState.BEHIND, 3),
        ((A, B), (), HistoryState.BEHIND, 2),
        ((A, B), (C,), HistoryState.DIVERGED, 2),
    ],
)
def test_compare(transcript, in_t3, state, missing):
    found, messages = history.compare(said(*transcript), shown(*in_t3))
    assert (found, len(messages)) == (state, missing)


def test_sync_adds_what_claude_code_added(imported):
    before = continue_in_claude(imported).read_bytes()
    assert run(imported, "sync", SID, "--dry-run") == (0, f"{SID}  same transcript; would add 2 messages to T3\n")
    assert texts(imported) == ["hello", "hi"]
    code, out = run(imported, "sync", SID)
    assert code == 0 and "backup: " in out and out.endswith(f"{SID}  same transcript; added 2 messages to T3\n")
    assert texts(imported) == ["hello", "hi", "more", "done"]
    assert run(imported, "sync", "--all") == (0, f"{SID}  same transcript; T3 shows all of it\n")
    assert continue_in_claude(imported).read_bytes() == before

    con = imported.db()
    ordinals = con.execute("SELECT ordinal FROM orchestration_v2_projection_turn_items ORDER BY ordinal").fetchall()
    assert [o for (o,) in ordinals] == [1, 2, 3, 4]
    thread = payload(imported, "threads")
    assert (thread["updatedAt"], thread["settledOverride"]) == ("2026-09-02T10:00:01.000Z", "settled")


def test_sync_while_t3_runs(imported, monkeypatch):
    monkeypatch.setattr(db, "running_server_pid", lambda runtime: 42)
    continue_in_claude(imported)
    code, out = run(imported, "sync", SID)
    assert code == 0 and "server pid 42): windows already open show the changes after a reload" in out


def test_sync_places_messages_after_t3s_own_runs(imported):
    with imported.db() as con:
        con.execute("INSERT INTO orchestration_v2_turn_item_positions VALUES (?, 'run-item', 1000007)", (THREAD,))
    add_run(imported, "completed")
    continue_in_claude(imported)
    assert run(imported, "sync", SID)[0] == 0
    rows = imported.db().execute("SELECT MAX(ordinal) FROM orchestration_v2_projection_turn_items")
    assert rows.fetchone()[0] == 1000009


def test_sync_attaches_the_session_to_a_thread_from_t3_0_0(imported):
    with imported.db() as con:
        con.execute("DELETE FROM orchestration_v2_projection_provider_threads")
        con.execute(
            "UPDATE orchestration_v2_projection_threads SET active_provider_thread_id = NULL,"
            " payload_json = json_set(payload_json, '$.activeProviderThreadId', NULL)"
        )
    continue_in_claude(imported)
    assert run(imported, "sync", SID)[0] == 0
    native = payload(imported, "provider_threads")
    assert native["nativeThreadRef"]["nativeId"] == SID
    assert payload(imported, "threads")["activeProviderThreadId"] == native["id"]


def test_sync_clears_the_conversation_head(imported):
    with imported.db() as con:
        con.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json ="
            " json_set(payload_json, '$.nativeConversationHeadRef', json_object('nativeId', 'old'), '$.status', 'kept')"
        )
    continue_in_claude(imported)
    assert run(imported, "sync", SID)[0] == 0
    native = payload(imported, "provider_threads")
    assert (native["nativeConversationHeadRef"], native["status"]) == (None, "kept")


def test_sync_leaves_a_diverged_thread_alone_without_force(imported):
    add_t3_message(imported, "only in T3")
    continue_in_claude(imported)
    code, out = run(imported, "sync", SID)
    assert code == 1 and "T3's thread diverged: 2 messages from Claude Code" in out and "backup" not in out
    assert texts(imported) == ["hello", "hi", "only in T3"]
    assert run(imported, "sync", SID, "--force")[0] == 0
    assert texts(imported) == ["hello", "hi", "only in T3", "more", "done"]
    assert run(imported, "sync", SID)[0] == 0


def test_sync_waits_for_a_running_thread(imported):
    add_run(imported, "running")
    assert run(imported, "sync", SID)[0] == 0
    continue_in_claude(imported, LATER[1:])
    code, out = run(imported, "sync", SID, "--force")
    assert code == 1 and "T3 misses 1 message, but the thread is running there" in out
    assert texts(imported) == ["hello", "hi"]


def test_sync_waits_for_t3_to_migrate_the_thread(imported):
    with imported.db() as con:
        con.execute(
            "INSERT INTO orchestration_v2_legacy_imports (thread_id, source_updated_at, shell_imported_at)"
            " VALUES (?, 'x', 'x')",
            (THREAD,),
        )
    continue_in_claude(imported)
    code, out = run(imported, "sync", SID)
    assert code == 1 and "open it in T3 first" in out


def test_catch_up_checks_again_under_the_write_lock(imported):
    repo = T3Repository(imported.db())
    thread = repo.threads()[0]
    messages = said(("user", "hello"), ("assistant", "hi"))
    assert history.catch_up(repo, thread, SID, messages).state is HistoryState.IN_SYNC
    assert texts(imported) == ["hello", "hi"]


def test_sync_backs_the_database_up_once(imported):
    other = "bbbbbbbb-0000-4000-8000-000000000002"
    imported.transcript(imported.root_dir, FIRST, other)
    assert run(imported, "import", other)[0] == 0
    continue_in_claude(imported)
    imported.transcript(imported.root_dir, [*FIRST, *LATER], other)
    code, out = run(imported, "sync", "--all")
    assert (code, out.count("backup: "), out.count("added 2 messages")) == (0, 1, 2)
