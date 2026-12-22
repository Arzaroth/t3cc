import io
import json
import socket

import pytest

from fake_t3 import FakeT3
from t3cc import capabilities, cli
from t3cc.capabilities import Peer
from t3cc.remote import links

CAPS = {"t3cc": "9.9.9", "protocol": 1, "features": ["import.live", "receive.2"]}


def run(world, *argv):
    out = io.StringIO()
    code = cli.main(list(argv), paths=world.paths, out=out)
    return code, out.getvalue()


def fake_t3cc(tmp_path, monkeypatch, script):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if script is not None:
        tool = bin_dir / "t3cc"
        tool.write_text(f"#!/bin/sh\n{script}\n")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


@pytest.fixture
def server():
    with FakeT3() as fake:
        yield fake


def test_envs_reports_a_current_t3cc(world, server, tmp_path, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch)
    fake_t3cc(tmp_path, monkeypatch, f"echo '{json.dumps(CAPS)}'")
    code, out = run(world, "envs")
    assert code == 0
    assert out.split(None, 2) == ["box", f"http://127.0.0.1:{server.port}", "t3cc 9.9.9, protocol 1\n"]


def test_envs_reports_an_old_t3cc(world, server, tmp_path, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch)
    fake_t3cc(tmp_path, monkeypatch, '[ "$1" = --version ] && echo "t3cc 0.3.0" || exit 2')
    out = run(world, "envs")[1]
    assert "t3cc 0.3.0, too old, upgrade it with: uv tool install --force git+https://github.com/Arzaroth/t3cc@v" in out


def test_envs_reports_a_missing_t3cc(world, server, tmp_path, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch)
    fake_t3cc(tmp_path, monkeypatch, None)
    assert "no t3cc, install it with: uv tool install" in run(world, "envs")[1]


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_envs_reports_unreachable_environments(world, server, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch, url=f"http://127.0.0.1:{closed_port()}")
    assert "unreachable: box is unreachable" in run(world, "envs")[1]
    assert run(world, "envs", "--no-probe")[1].rstrip().endswith("-")


def test_envs_says_when_its_session_stays(world, server, tmp_path, monkeypatch):
    monkeypatch.setattr(links, "REVOKE_TIMEOUT", 0)
    monkeypatch.setattr(links, "_revoke_command", lambda session: "true")
    server.link(world.paths.t3_home, monkeypatch)
    fake_t3cc(tmp_path, monkeypatch, f"echo '{json.dumps(CAPS)}'")
    assert "t3cc 9.9.9, protocol 1; box still lists t3cc under Settings" in run(world, "envs")[1]


def test_envs_without_environments(world, server, monkeypatch):
    server.link(world.paths.t3_home, monkeypatch)
    server.links = []
    code, out = run(world, "envs")
    assert code == 0 and "no environment is linked" in out and "t3 environment link" in out


def test_peer_missing():
    peer = Peer("1.0", 1, frozenset({"a"}))
    assert peer.missing({"a", "c", "b"}) == ["b", "c"]
    assert capabilities.install_command("1.2.3").endswith("@v1.2.3")
