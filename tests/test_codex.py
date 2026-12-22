import io
import json

import pytest

from conftest import MR, codex_item, codex_message, codex_record, user
from gitrepo import isolated_git  # noqa: F401
from t3cc import cli, sync
from t3cc.claude.store import ClaudeStore
from t3cc.codex.store import CodexStore
from t3cc.errors import T3ccError
from t3cc.importer import ImportOptions, apply_import, plan_import
from t3cc.paths import Paths
from t3cc.sessions import Sessions
from t3cc.sync import SyncState
from t3cc.t3.repo import T3Repository

pytestmark = pytest.mark.usefixtures("isolated_git")

CID = "01a293f7-ba9d-7510-b526-463450220139"
OTHER = "01a29400-0000-7510-b526-463450220139"
SETUP = (
    "# AGENTS.md instructions for /r\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>\n"
    "<environment_context>x</environment_context>"
)
CHAT = [codex_message("user", "hello"), codex_message("assistant", "hi")]


def parse(world, records, **options):
    return Sessions(world.paths).parse(world.rollout("/r", records, CID, **options))


def run(world, *argv):
    out = io.StringIO()
    code = cli.main(list(argv), paths=world.paths, out=out)
    return code, out.getvalue()


def test_paths_follow_codex_home(tmp_path):
    assert Paths.from_env({}, tmp_path).codex_home == tmp_path / ".codex"
    assert Paths.from_env({"CODEX_HOME": "/c"}, tmp_path).codex_home.as_posix() == "/c"


def test_parse_keeps_what_was_typed_once(world):
    t = parse(
        world,
        [
            codex_message("developer", "be nice"),
            codex_message("user", SETUP),
            codex_record("turn_context", cwd="/r/sub", model="gpt-a"),
            codex_message("user", "  fix it\nplease "),
            codex_item("UserMessage", content=[{"type": "text", "text": "fix it\nplease"}]),
            codex_record("event_msg", type="user_message", message="fix it\nplease"),
            codex_record("event_msg", type="user_message", message="  "),
            codex_message("assistant", "on it"),
            codex_message("assistant", ""),
            codex_record("turn_context", cwd="", model="gpt-b"),
            codex_message("user", "and that"),
            "not json\n",
            codex_record("event_msg", type="item_completed", item=None),
            {"type": "event_msg", "payload": None},
        ],
    )
    assert [(m.role, m.text) for m in t.messages] == [
        ("user", "fix it\nplease"),
        ("assistant", "on it"),
        ("user", "and that"),
    ]
    assert (t.provider, t.session_id, t.title, t.model) == ("codex", CID, "fix it", "gpt-b")
    assert (t.cwd, t.branch) == ("/r/sub", "feat")


def test_parse_without_prompts(world):
    t = parse(world, [codex_message("user", SETUP)])
    assert (t.messages, t.title, t.model) == ((), "Imported thread", None)


def test_parse_takes_the_title_after_the_preamble_or_the_thread_name(world):
    records = [codex_message("user", f"{SETUP}\n## My request for Codex:\nship it"), codex_message("assistant", "ok")]
    assert parse(world, records).title == "ship it"
    index = world.paths.codex_home / "session_index.jsonl"
    index.write_text(json.dumps({"id": CID, "thread_name": "Shipping"}) + "\n")
    assert parse(world, records).title == "Shipping"


def test_parse_finds_created_pull_requests(world):
    command = ["/usr/bin/zsh", "-lc", "glab mr create --fill"]
    t = parse(
        world,
        [
            codex_item("CommandExecution", command=command, aggregated_output=f"{MR}/7\n"),
            codex_item("CommandExecution", command="glab mr create", aggregated_output=f"{MR}/8\n"),
            codex_item("CommandExecution", command=[], aggregated_output=f"{MR}/9\n"),
        ],
    )
    assert [pr.number for pr in t.pull_requests] == [7, 8]


def test_store_lookup(world, tmp_path):
    store = CodexStore(world.paths.codex_home)
    assert store.all_transcripts() == [] and store.match(CID) is None
    path = world.rollout("/r", CHAT, CID)
    child = world.rollout("/r", CHAT, OTHER, source={"subagent": {"thread_spawn": {}}})
    broken = world.rollout("/r", ["{}\n"], "01b00000-0000-7510-b526-463450220139", meta=False)
    (path.parent / "rollout-odd.jsonl").write_text("")
    assert set(store.all_transcripts()) == {path, broken}
    assert store.match(CID) == store.match(CID[:10]) == store.match(str(path)) == path
    with pytest.raises(T3ccError, match="ambiguous"):
        store.match("01a29")
    with pytest.raises(T3ccError, match="is a Codex subagent"):
        store.match(child.stem[-36:])
    other = tmp_path / "x.jsonl"
    other.write_text("")
    assert store.match(str(other)) is None


def test_sessions_cover_both_agents(world):
    sessions = Sessions(world.paths)
    codex = world.rollout("/r", CHAT, CID)
    claude = world.transcript("/r", [user("q")], "01a40000-4444-4444-8444-444444444444")
    assert set(sessions.all_transcripts()) == {codex, claude}
    assert sessions.all_transcripts("codex") == [codex] and sessions.all_transcripts("claude") == [claude]
    assert sessions.find(str(codex)) == codex and sessions.find("01a4") == claude
    with pytest.raises(T3ccError, match="both a Claude Code and a Codex session"):
        sessions.find("01a")


def imported(world, root, cwd=None):
    path = world.rollout(cwd or root, CHAT, CID)
    repo = T3Repository(world.db())
    plan = plan_import(
        repo, [Sessions(world.paths).parse(path)], ImportOptions(), t3_worktrees=world.paths.t3_worktrees
    )
    results = apply_import(repo, ClaudeStore(world.paths.claude_projects), plan)
    return path, repo, results


def test_import_binds_the_codex_session(world):
    world.project("/r")
    path, repo, [result] = imported(world, "/r", "/r/gone")
    assert result.item.thread_id == f"import:codex:{CID}" and result.copied_to is None
    row = repo.con.execute("SELECT * FROM provider_session_runtime").fetchone()
    assert (row["provider_name"], row["adapter_key"]) == ("codex", "codex")
    assert json.loads(row["resume_cursor_json"]) == {"threadId": CID}
    [thread] = repo.threads()
    assert (thread.provider, thread.resume_session_id, thread.model) == ("codex", CID, "gpt-6.3-astra")
    assert thread.imported_from == str(path)
    assert [m.text for m in repo.thread_messages(thread.id)] == ["hello", "hi"]
    assert repo.imported_session_ids() == {CID} and CID in repo.native_session_ids()
    assert imported(world, "/r")[2] == []


def test_sync_has_nothing_to_copy(world):
    world.project("/r")
    path, repo, _ = imported(world, "/r")
    store = ClaudeStore(world.paths.claude_projects)
    [thread] = repo.threads()
    assert sync.sync_thread(store, thread).state is SyncState.SAME_FILE
    assert "in sync" in run(world, "sync", "--all")[1]
    path.unlink()
    assert sync.sync_thread(store, thread).state is SyncState.MISSING
    assert run(world, "sync", "--all")[1].count(str(path)) == 1
    repo.con.execute(
        "UPDATE orchestration_v2_projection_provider_threads SET payload_json ="
        " json_set(payload_json, '$.nativeThreadRef.nativeId', ?)",
        (OTHER,),
    )
    repo.con.commit()
    assert f"codex resume {OTHER}" in run(world, "sync", "--all")[1]


def test_cli_lists_and_imports_codex_sessions(world):
    world.project("/r")
    world.rollout("/r", CHAT, CID)
    world.transcript("/r", [user("q")])
    listed = run(world, "list-codex")[1]
    assert CID in listed and len(listed.splitlines()) == 1
    assert "import: 1" in run(world, "import", "--all", "--agent", "codex", "-n")[1]
    assert "import: 2" in run(world, "import", "--all", "-n")[1]
    assert f"imported {CID}" in run(world, "import", CID)[1]
    assert "imported" in run(world, "list-codex")[1]
