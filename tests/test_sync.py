import dataclasses
import datetime as dt
import json
import os
from pathlib import Path

import pytest

from t3cc.claude.store import ClaudeStore
from t3cc.errors import T3ccError
from t3cc.sync import SyncResult, SyncState, compare, select_imported, session_pid, sync_thread, t3_cwd
from t3cc.t3.repo import Thread

SID = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"
NOW = dt.datetime(2026, 9, 25, 12, 0, 0)

BASE = Thread(
    id=f"import:claudeAgent:{SID}",
    title="T",
    branch=None,
    worktree_path=None,
    model=None,
    updated_at="u",
    workspace_root="/root",
    provider="claudeAgent",
    resume_session_id=SID,
    runtime_cwd="/root",
    imported_from=None,
)


def write(path: Path, lines: list[bytes] | None) -> Path:
    if lines is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(line + b"\n" for line in lines))
    return path


def setup(world, original, t3_copy, **thread_fields):
    store = ClaudeStore(world.paths.claude_projects)
    original_path = write(store.session_path("/started-here", SID), original)
    thread = dataclasses.replace(BASE, imported_from=str(original_path), **thread_fields)
    copy_path = write(store.session_path(t3_cwd(thread), SID), t3_copy)
    return store, thread, original_path, copy_path


def fake_proc(tmp_path: Path, processes: dict[str, bytes | None]) -> Path:
    proc = tmp_path / "proc"
    proc.mkdir()
    for name, cmdline in processes.items():
        (proc / name).mkdir(parents=True)
        if cmdline is not None:
            (proc / name / "cmdline").write_bytes(cmdline)
    return proc


def test_compare():
    assert compare([b"a", b"b"], [b"a", b"b"]) is SyncState.IN_SYNC
    assert compare([b"a"], [b"a", b"b"]) is SyncState.FAST_FORWARD
    assert compare([], [b"a"]) is SyncState.FAST_FORWARD
    assert compare([b"a", b"b"], [b"a"]) is SyncState.BEHIND
    assert compare([b"a", b"b"], [b"a", b"c"]) is SyncState.DIVERGED


def test_session_pid(tmp_path):
    proc = fake_proc(
        tmp_path,
        {
            "self": b"x",
            str(os.getpid()): b"/usr/bin/claude\0--resume\0" + SID.encode(),
            "10": None,
            "11": b"/usr/bin/t3cc\0sync\0" + SID.encode(),
            "12": b"/usr/bin/claude\0--resume\0" + OTHER.encode(),
            "13": b"node\0/opt/claude\0--session-id=" + SID.encode(),
        },
    )
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    assert session_pid(SID, sessions, proc) == 13
    assert session_pid("cccccccc-0000-4000-8000-000000000003", sessions, proc) is None


def test_session_pid_reads_claude_codes_session_registry(tmp_path):
    proc = fake_proc(tmp_path, {"4242": b"/usr/bin/claude\0", "4343": b"/usr/bin/claude\0"})
    for pid in ("4242", "4343"):
        (proc / pid / "stat").write_text(f"{pid} (claude) " + " ".join(["S"] + ["0"] * 18 + ["777"] + ["0"] * 5))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "1.json").write_text("not json")
    (sessions / "2.json").write_text("[]")
    (sessions / "3.json").write_text(json.dumps({"pid": 4343, "sessionId": OTHER, "procStart": "777"}))
    (sessions / "4.json").write_text(json.dumps({"pid": 4343, "sessionId": SID, "procStart": "123"}))
    assert session_pid(SID, sessions, proc) is None
    (sessions / "5.json").write_text(json.dumps({"pid": 4242, "sessionId": SID, "procStart": "777"}))
    assert session_pid(SID, sessions, proc) == 4242


def test_select_imported():
    native = dataclasses.replace(BASE, id="native", resume_session_id=OTHER)
    first = dataclasses.replace(BASE, imported_from="/a.jsonl")
    second = dataclasses.replace(BASE, id="import:claudeAgent:x", resume_session_id=None, imported_from="/b.jsonl")
    threads = [native, first, second]
    assert select_imported(threads, []) == [first, second]
    assert select_imported(threads, [SID]) == [first]
    assert select_imported(threads, [first.id]) == [first]
    assert select_imported(threads, ["aaaa"]) == [first]
    assert select_imported(threads, ["import:claudeAgent:x"]) == [second]
    with pytest.raises(T3ccError, match="matches 2"):
        select_imported(threads, ["import:"])
    with pytest.raises(T3ccError, match="matches 0"):
        select_imported(threads, [OTHER])


def test_t3_cwd_prefers_the_recorded_cwd():
    assert t3_cwd(dataclasses.replace(BASE, runtime_cwd="/rc", worktree_path="/wt")) == "/rc"
    no_runtime = dataclasses.replace(BASE, runtime_cwd=None, worktree_path="/wt")
    assert t3_cwd(no_runtime) == "/wt"
    assert t3_cwd(dataclasses.replace(no_runtime, worktree_path=None)) == "/root"


@pytest.mark.parametrize(
    ("state", "fields", "unresolved"),
    [
        (SyncState.IN_SYNC, {}, False),
        (SyncState.DIVERGED, {}, True),
        (SyncState.DIVERGED, {"replaces": True}, False),
        (SyncState.FAST_FORWARD, {"replaces": True, "blocked_by": 3}, True),
    ],
)
def test_sync_result_unresolved(state, fields, unresolved):
    assert SyncResult(BASE, state, Path("/o"), Path("/c"), **fields).unresolved is unresolved


@pytest.mark.parametrize("fields", [{"imported_from": None}, {"imported_from": "/x", "resume_session_id": None}])
def test_sync_rejects_threads_that_were_not_imported(fields):
    with pytest.raises(T3ccError, match="not imported"):
        sync_thread(ClaudeStore(Path("/p")), dataclasses.replace(BASE, **fields))


def test_sync_reports_forked_sessions(world):
    store, thread, *_ = setup(world, [b"a"], [b"a", b"b"])
    forked = dataclasses.replace(thread, resume_session_id=OTHER)
    assert sync_thread(store, forked).state is SyncState.FORKED


def test_sync_same_file(world):
    store, thread, *_ = setup(world, [b"a"], None, runtime_cwd="/started-here")
    assert sync_thread(store, thread).state is SyncState.SAME_FILE


@pytest.mark.parametrize(("original", "t3_copy"), [(None, [b"a"]), ([b"a"], None)])
def test_sync_missing_files(world, original, t3_copy):
    store, thread, *_ = setup(world, original, t3_copy)
    assert sync_thread(store, thread).state is SyncState.MISSING


@pytest.mark.parametrize(
    ("original", "t3_copy", "force", "expected"),
    [
        ([b"a", b"b"], [b"a", b"b"], True, SyncState.IN_SYNC),
        ([b"a", b"b"], [b"a", b"c"], False, SyncState.DIVERGED),
    ],
)
def test_sync_leaves_the_original_alone(world, original, t3_copy, force, expected):
    store, thread, original_path, _ = setup(world, original, t3_copy)
    before = original_path.read_bytes()
    result = sync_thread(store, thread, force=force)
    assert (result.state, result.replaces, result.backup) == (expected, False, None)
    assert original_path.read_bytes() == before


def test_sync_dry_run_writes_nothing(world):
    store, thread, original_path, _ = setup(world, [b"a"], [b"a", b"b"])
    result = sync_thread(store, thread, dry_run=True)
    assert (result.state, result.replaces, result.backup) == (SyncState.FAST_FORWARD, True, None)
    assert original_path.read_bytes() == b"a\n"


@pytest.mark.parametrize(
    ("original", "force", "expected"),
    [([b"a"], False, SyncState.FAST_FORWARD), ([b"a", b"x"], True, SyncState.DIVERGED)],
)
def test_sync_replaces_the_original_after_a_backup(world, tmp_path, original, force, expected):
    store, thread, original_path, copy_path = setup(world, original, [b"a", b"b", b"c"])
    before = original_path.read_bytes()
    result = sync_thread(store, thread, force=force, now=NOW, proc_root=fake_proc(tmp_path, {}))
    assert (result.state, result.replaces) == (expected, True)
    backup = original_path.with_name(f"{SID}.jsonl.t3cc-20260925-120000.bak")
    assert result.backup == backup
    assert backup.read_bytes() == before
    assert original_path.read_bytes() == copy_path.read_bytes()
    assert sorted(p.name for p in original_path.parent.iterdir()) == [f"{SID}.jsonl", backup.name]


def test_sync_updates_t3s_copy_after_a_backup(world, tmp_path):
    store, thread, original_path, copy_path = setup(world, [b"a", b"b"], [b"a"])
    result = sync_thread(store, thread, now=NOW, proc_root=fake_proc(tmp_path, {}))
    assert (result.state, result.replaces, result.settled_transcript) == (SyncState.BEHIND, True, original_path)
    backup = copy_path.with_name(f"{SID}.jsonl.t3cc-20260925-120000.bak")
    assert result.backup == backup
    assert backup.read_bytes() == b"a\n"
    assert copy_path.read_bytes() == original_path.read_bytes() == b"a\nb\n"


@pytest.mark.parametrize(
    ("state", "fields", "expected"),
    [
        (SyncState.SAME_FILE, {}, "/o"),
        (SyncState.IN_SYNC, {}, "/o"),
        (SyncState.FAST_FORWARD, {"replaces": True}, "/c"),
        (SyncState.FAST_FORWARD, {"replaces": True, "blocked_by": 3}, None),
        (SyncState.DIVERGED, {"replaces": True}, "/c"),
        (SyncState.DIVERGED, {}, None),
        (SyncState.FORKED, {}, None),
        (SyncState.MISSING, {}, None),
    ],
)
def test_settled_transcript(state, fields, expected):
    transcript = SyncResult(BASE, state, Path("/o"), Path("/c"), **fields).settled_transcript
    assert transcript == (Path(expected) if expected else None)


def test_sync_waits_for_a_running_session(world, tmp_path):
    store, thread, original_path, _ = setup(world, [b"a"], [b"a", b"b"])
    proc = fake_proc(tmp_path, {"42": b"claude\0--resume\0" + SID.encode()})
    result = sync_thread(store, thread, proc_root=proc)
    assert (result.state, result.blocked_by, result.backup) == (SyncState.FAST_FORWARD, 42, None)
    assert original_path.read_bytes() == b"a\n"
