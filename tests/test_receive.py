import dataclasses
import io
import json
from pathlib import Path

import pytest
from resumove import archive, gitstate
from resumove.archive import Manifest
from resumove.errors import MoveError

from conftest import assistant, user
from gitrepo import commit, git, isolated_git, origin_and_clone  # noqa: F401
from t3cc import cli
from t3cc.claude.store import ClaudeStore
from t3cc.errors import T3ccError
from t3cc.send import receive
from t3cc.send.extras import Extras
from t3cc.t3.repo import T3Repository

pytestmark = pytest.mark.usefixtures("isolated_git")

SID = "33333333-3333-4333-8333-333333333333"


class Setup:
    def __init__(self, world, tmp_path):
        self.world = world
        self.tmp = tmp_path
        self.origin, self.local = origin_and_clone(tmp_path / "local")
        self.remote = tmp_path / "remote" / "app"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.remote))
        self.project = world.project(str(self.remote))
        self.store = ClaudeStore(world.paths.claude_projects)

    def source(self, cwd: Path, records=None) -> Path:
        path = self.tmp / "src-claude" / "proj" / f"{SID}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        artifacts = path.with_suffix("")
        if records is None:
            see = {"type": "user", "message": {"role": "user", "content": f"see {artifacts}/tool-results/r.txt"}}
            records = [user("hello"), assistant("hi"), see]
        lines = [{"sessionId": SID, "cwd": str(cwd), **r} for r in records]
        path.write_text("".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
        if any("tool-results" in json.dumps(r) for r in records):
            (artifacts / "tool-results").mkdir(parents=True, exist_ok=True)
            (artifacts / "tool-results" / "r.txt").write_text("result")
        return path

    def archive(self, cwd: Path, *, dirty_ok=True, records=None, branch=None, **extra) -> Path:
        transcript = self.source(cwd, records)
        state = gitstate.inspect(str(cwd), branch=branch)
        payload = gitstate.payload(state) if state and dirty_ok else {}
        manifest = Manifest(
            SID,
            str(cwd),
            str(transcript.with_suffix("")),
            archive.sha256(transcript.read_bytes()),
            git=state.as_dict() if state else None,
            payload=sorted(payload),
            extra=Extras(**extra).as_extra(),
        )
        path = self.tmp / "incoming.tar.xz"
        path.write_bytes(archive.build(transcript, manifest, payload))
        return path

    def receive(self, path: Path, which=lambda name: None):
        return receive.receive(path, self.world.paths, which=which)

    def threads(self):
        return T3Repository(self.world.db()).imported_session_ids()


@pytest.fixture
def setup(world, tmp_path):
    return Setup(world, tmp_path)


def test_receive_into_the_project_root(setup):
    hooks = {"post-checkout": "touch checked-out", "post-import": "echo nope >&2; exit 3"}
    result = setup.receive(setup.archive(setup.local, hooks=hooks))
    assert result.cwd == str(setup.remote) and not result.worktree_created and not result.cloned
    assert result.thread_id == f"import:claudeAgent:{SID}" and result.project == str(setup.remote)
    assert result.warnings == ["post-import hook `echo nope >&2; exit 3` failed (3): nope"]
    assert (setup.remote / "checked-out").exists()
    placed = Path(result.transcript)
    assert placed == setup.store.session_path(setup.remote, SID)
    text = placed.read_text()
    assert f'"cwd":"{setup.remote}"' in text and str(setup.local) not in text
    assert f"{placed.with_suffix('')}/tool-results/r.txt" in text
    assert (placed.with_suffix("") / "tool-results" / "r.txt").read_text() == "result"
    assert setup.threads() == {SID}
    assert json.loads(result.to_json())["cwd"] == str(setup.remote)


def make_feature(setup, name="feature/x"):
    worktree = setup.local.parent / "app.worktrees" / name
    git(setup.local, "worktree", "add", "-q", "-b", name, str(worktree))
    commit(worktree, "feature.txt", "work")
    (worktree / "README").write_text("edited")
    (worktree / "notes").mkdir()
    (worktree / "notes" / "n.txt").write_text("untracked")
    (worktree / "sub").mkdir()
    return worktree


def test_receive_unpushed_work_into_a_new_worktree(setup):
    worktree = make_feature(setup)
    result = setup.receive(setup.archive(worktree / "notes"))
    target = setup.remote.parent / "app.worktrees" / "feature" / "x"
    assert result.worktree_created and result.cwd == str(target / "notes")
    assert (target / "feature.txt").read_text() == "work"
    assert (target / "README").read_text() == "edited"
    assert (target / "notes" / "n.txt").read_text() == "untracked"
    assert setup.threads() == {SID}


def test_receive_detached(setup):
    git(setup.local, "checkout", "-q", "--detach")
    assert setup.receive(setup.archive(setup.local)).cwd == str(setup.remote)


def test_receive_with_a_map_and_no_git(setup):
    plain = setup.tmp / "plain"
    plain.mkdir()
    result = setup.receive(setup.archive(plain, target_root=str(setup.remote)))
    assert result.cwd == str(setup.remote)


def test_receive_without_origin_or_map(setup):
    plain = setup.tmp / "plain"
    plain.mkdir()
    with pytest.raises(T3ccError, match="--map LOCAL=REMOTE"):
        setup.receive(setup.archive(plain))


def test_receive_map_without_a_project(setup):
    with pytest.raises(T3ccError, match=r"no T3 project here for /nowhere: add one, or send with --clone PATH"):
        setup.receive(setup.archive(setup.local, target_root="/nowhere"))


def test_receive_without_a_matching_project(setup):
    with setup.world.db() as con:
        con.execute("UPDATE projection_projects SET deleted_at = 'x'")
    with pytest.raises(T3ccError, match="no T3 project here for "):
        setup.receive(setup.archive(setup.local))


def test_receive_clones_and_creates_the_project(setup):
    with setup.world.db() as con:
        con.execute("UPDATE projection_projects SET deleted_at = 'x'")
    clone = setup.tmp / "remote" / "fresh"
    result = setup.receive(setup.archive(setup.local, clone=str(clone)))
    assert result.cloned and result.project == str(clone) and (clone / "README").exists()
    with pytest.raises(MoveError, match="already exists"):
        receive._clone(Extras(clone=str(clone)), gitstate.inspect(str(setup.local)))
    with pytest.raises(T3ccError, match="--clone needs"):
        receive._clone(Extras(clone=str(clone)), None)


def test_receive_refuses_ambiguous_origins(setup):
    twin = setup.tmp / "remote" / "twin"
    git(setup.tmp, "clone", "-q", str(setup.origin), str(twin))
    setup.world.project(str(twin))
    setup.world.project(str(setup.tmp / "gone"))
    with pytest.raises(T3ccError, match="several T3 projects"):
        setup.receive(setup.archive(setup.local))


def test_receive_refuses_a_session_already_here(setup):
    setup.world.transcript("/elsewhere", [user("x")], SID)
    with pytest.raises(MoveError, match="is already here"):
        setup.receive(setup.archive(setup.local))


def test_receive_discards_what_t3_would_not_import(setup):
    with pytest.raises(T3ccError, match="would not import the session: empty"):
        setup.receive(setup.archive(setup.local, records=[{"type": "mode"}]))
    assert setup.store.by_session_id(SID) is None


def test_receive_stops_on_a_failed_post_checkout_hook(setup):
    with pytest.raises(T3ccError, match="post-checkout hook `false` failed"):
        setup.receive(setup.archive(setup.local, hooks={"post-checkout": "false"}))
    assert setup.store.by_session_id(SID) is None


def test_cli_receive(setup, capsys):
    out = io.StringIO()
    assert cli.main(["receive", str(setup.archive(setup.local))], paths=setup.world.paths, out=out) == 0
    assert json.loads(out.getvalue())["thread_id"] == f"import:claudeAgent:{SID}"
    assert cli.main(["receive", str(setup.tmp / "missing.tar.xz")], paths=setup.world.paths, out=out) == 1
    assert "could not read the session archive" in capsys.readouterr().err


def test_receive_matches_a_project_through_another_remote(setup):
    git(setup.remote, "remote", "set-url", "origin", "git@mirror.example.com:Someone/App.git")
    git(setup.remote, "remote", "add", "upstream", str(setup.origin))
    assert setup.receive(setup.archive(setup.local)).project == str(setup.remote)


def test_receive_prefers_the_project_with_the_same_origin(setup):
    twin = setup.tmp / "remote" / "fork"
    git(setup.tmp, "clone", "-q", str(setup.origin), str(twin))
    git(twin, "remote", "set-url", "origin", "https://example.com/fork/app.git")
    git(twin, "remote", "add", "upstream", str(setup.origin))
    setup.world.project(str(twin))
    assert setup.receive(setup.archive(setup.local)).project == str(setup.remote)


def test_receive_the_branch_the_session_last_ran_on(setup):
    git(setup.local, "checkout", "-q", "-b", "topic")
    tip = commit(setup.local, "topic.txt", "topic work")
    git(setup.local, "checkout", "-q", "main")
    result = setup.receive(setup.archive(setup.local, branch="topic"))
    target = setup.remote.parent / "app.worktrees" / "topic"
    assert result.cwd == str(target) and result.worktree_created
    assert git(target, "rev-parse", "HEAD").strip() == tip


def test_receive_fast_forwards_a_project_root_behind(setup):
    tip = commit(setup.local, "later.txt")
    git(setup.local, "push", "-q", "origin", "main")
    result = setup.receive(setup.archive(setup.local))
    assert result.cwd == str(setup.remote) and not result.worktree_created
    assert git(setup.remote, "rev-parse", "HEAD").strip() == tip


def test_receive_refuses_malformed_t3cc_fields(setup):
    path = setup.archive(setup.local)
    staging = setup.tmp / "staging"
    manifest = archive.extract(path, staging)
    bad = dataclasses.replace(manifest, extra={"t3cc": {"bogus": 1}})
    path.write_bytes(archive.build(setup.source(setup.local), bad, {}))
    with pytest.raises(T3ccError, match="t3cc fields are malformed"):
        setup.receive(path)


def test_receive_announces_the_thread_to_open_windows(setup, live_t3):
    received = setup.receive(setup.archive(setup.local))
    assert received.warnings == []
    assert [command["threadId"] for command in live_t3.announced] == [received.thread_id]


def test_receive_warns_when_open_windows_stay_behind(setup, live_t3):
    del live_t3.handlers["orchestration.dispatchCommand"]
    received = setup.receive(setup.archive(setup.local))
    assert setup.threads() == {SID}
    assert received.warnings == [
        "open T3 Code windows there may not show the thread: no method orchestration.dispatchCommand"
    ]
