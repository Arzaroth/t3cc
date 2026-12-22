import pytest

from fake_t3 import FakeT3
from t3cc.errors import T3ccError
from t3cc.remote import links
from t3cc.remote.links import Environment, Grant
from t3cc.remote.rpc import Connection


@pytest.fixture
def server():
    with FakeT3() as fake:
        yield fake


@pytest.fixture
def linked(world, server, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch)
    return server


def grant(server, *urls):
    return Grant("box", urls or (server.url,), "one-time")


def test_local_session_is_narrow_short_and_revoked(world, linked):
    with links.local(world.paths) as t3:
        assert t3.environments() == [Environment("env-1", "box", (linked.url,))]
        assert t3.pair(t3.environments()[0]) == grant(linked)
    issue, revoke = linked.commands()
    assert "--scope access:write --scope terminal:read" in issue and "--ttl 5m" in issue
    assert revoke == f"auth session revoke local-1 --base-dir {world.paths.t3_home}"


def test_local_session_is_revoked_after_a_failure(world, linked):
    with pytest.raises(T3ccError, match="stop"), links.local(world.paths):
        raise T3ccError("stop")
    assert "revoke local-1" in linked.commands()[-1]


def test_connect_asks_for_a_terminal_only_and_revokes_it(linked):
    notes = []
    with links.connect(grant(linked), notes) as shell:
        assert shell.check("echo hi") == "hi\n"
    assert linked.redeemed[0]["scope"] == "terminal:read terminal:operate"
    assert linked.commands() == ["auth session revoke remote-1"]
    assert notes == []


def test_connect_tries_the_next_address(linked):
    with links.connect(grant(linked, "http://127.0.0.1:1", f"{linked.url}/"), []) as shell:
        assert shell.run("true").ok


def test_connect_with_a_spent_code(linked):
    with links.connect(grant(linked), []):
        pass
    with (
        pytest.raises(T3ccError, match=r"box refused the login \(HTTP 401\)"),
        links.connect(grant(linked), []),
    ):
        pass


def test_a_session_left_behind_is_said_with_the_failure(linked, monkeypatch):
    monkeypatch.setattr(links, "REVOKE_TIMEOUT", 0.3)
    monkeypatch.setattr(links, "_revoke_command", lambda session: "true")
    with pytest.raises(T3ccError, match=r"stop \(box still lists t3cc"), links.connect(grant(linked), []):
        raise T3ccError("stop")


def test_an_interrupted_block_still_revokes(linked):
    with pytest.raises(KeyboardInterrupt), links.connect(grant(linked), []):
        raise KeyboardInterrupt
    assert linked.commands() == ["auth session revoke remote-1"]


def test_an_unanswered_check_counts_as_left_behind(linked, monkeypatch):
    notes = []
    monkeypatch.setattr(links, "REVOKE_TIMEOUT", 0)
    real = links._http

    def http(label, url, token=None, form=None):
        if shells:
            raise OSError("gone")
        return real(label, url, token, form)

    shells = []
    monkeypatch.setattr(links, "_http", http)
    with links.connect(grant(linked), notes) as shell:
        shells.append(shell)
    assert len(notes) == 1


def test_a_refused_check_means_the_session_is_gone(linked, monkeypatch):
    notes = []
    with links.connect(grant(linked), notes):

        def refused(*args):
            raise T3ccError("HTTP 401")

        monkeypatch.setattr(links, "_http", refused)
    assert notes == []


@pytest.mark.parametrize("broken", ["connection", "shell"])
def test_a_failed_open_says_what_stays(linked, monkeypatch, broken):
    def refuse(*args):
        raise T3ccError("no")

    if broken == "connection":
        monkeypatch.setattr(Connection, "open", refuse)
    else:
        monkeypatch.setattr(links.RemoteShell, "open", refuse)
    with pytest.raises(T3ccError, match=r"no \(box still lists t3cc"), links.connect(grant(linked), []):
        pass


@pytest.mark.parametrize(
    ("reason", "expected"),
    [("link_access", "below full access"), ("version", "too old"), ("later", "T3 Code answered later")],
)
def test_pair_unsupported(world, linked, reason, expected):
    linked.pairing = {"type": "unsupported", "reason": reason}
    with links.local(world.paths) as t3, pytest.raises(T3ccError, match=f"^box: .*{expected}"):
        t3.pair(t3.environments()[0])


def test_local_needs_a_running_t3(world):
    world.paths.t3_runtime.unlink(missing_ok=True)
    with pytest.raises(T3ccError, match="T3 Code is not running here"), links.local(world.paths):
        pass


@pytest.mark.parametrize("content", ["{", "{}", "[]"])
def test_local_with_a_bad_runtime_file(world, content):
    world.paths.t3_runtime.write_text(content)
    with pytest.raises(T3ccError, match="could not read"), links.local(world.paths):
        pass


def test_local_falls_back_to_the_t3_on_path(world, linked, tmp_path, monkeypatch):
    bundled = next(world.paths.t3_home.glob("runtime/versions/*/t3"))
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    moved = tmp_path / "bin" / "t3"
    moved.parent.mkdir(exist_ok=True)
    bundled.rename(moved)
    with pytest.raises(T3ccError, match="`t3` command was not found"), links.local(world.paths):
        pass
    monkeypatch.setenv("PATH", f"{moved.parent}:/usr/bin:/bin")
    with links.local(world.paths) as t3:
        assert t3.environments()


def test_local_when_t3_fails(world, linked):
    linked.log.with_name("t3.log.broken").touch()
    with pytest.raises(T3ccError, match="`t3 auth session issue` failed"), links.local(world.paths):
        pass
    next(world.paths.t3_home.glob("runtime/versions/*/t3")).write_text("#!/nowhere\n")
    with pytest.raises(T3ccError, match="could not run"), links.local(world.paths):
        pass


def test_find():
    environments = [Environment("abc1", "Box", ()), Environment("abd2", "other", ())]
    assert links.find(environments, "box").environment_id == "abc1"
    assert links.find(environments, "abd").label == "other"
    with pytest.raises(T3ccError, match=r"'ab' is ambiguous \(known: Box, other\)"):
        links.find(environments, "ab")
    with pytest.raises(T3ccError, match=r"'x' is not linked .*\(linked: none\); link it with"):
        links.find([], "x")
