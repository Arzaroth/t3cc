import hashlib
import os

import pytest
from resumove import transport
from resumove.errors import MoveError

from fake_t3 import FakeT3
from t3cc.remote.catalog import Environment
from t3cc.remote.rpc import Connection
from t3cc.remote.shell import RemoteShell
from t3cc.send.sender import CHANNEL

SEND = """#!/bin/sh
[ -n "$FAIL_SEND_CODE" ] && { echo "no code for you"; exit 4; }
for last; do :; done
cp "$last" "$SPOOL/7-fake-code"
echo "Wormhole code is: 7-fake-code"
[ -n "$SEND_WAITS" ] && sleep 30
exit ${SEND_EXIT:-0}
"""
RECEIVE = """#!/bin/sh
[ -e "$SPOOL/FAIL_RECEIVE" ] && { echo "receive broke"; exit 2; }
while [ $# -gt 1 ]; do [ "$1" = -o ] && dest=$2; shift; done
if [ -e "$SPOOL/CORRUPT" ]; then echo corrupt > "$dest"; else cp "$SPOOL/$1" "$dest"; fi
"""


@pytest.fixture
def tools(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    for name in ("wyrm", "wormhole"):
        script = bin_dir / name
        script.write_text(
            '#!/bin/sh\nmode=$1; shift\n[ "$mode" = send ] && exec "$0-send" "$@"\nexec "$0-receive" "$@"\n'
        )
        (bin_dir / f"{name}-send").write_text(SEND)
        (bin_dir / f"{name}-receive").write_text(RECEIVE)
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    monkeypatch.setenv("SPOOL", str(spool))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return bin_dir


@pytest.fixture
def shell(tmp_path, tools):
    with (
        FakeT3() as server,
        Connection.open(Environment("e", "fake", "h", server.ws_url, "tok"), timeout=10) as conn,
        RemoteShell(conn, cwd=str(tmp_path)) as remote,
    ):
        yield remote


@pytest.fixture
def archive_file(tmp_path):
    path = tmp_path / "session.tar.xz"
    path.write_bytes(os.urandom(20_000))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def send(shell, archive_file, tmp_path, **kwargs):
    path, digest = archive_file
    dest = tmp_path / "out" / "a.tar.xz"
    dest.parent.mkdir(exist_ok=True)
    result = transport.send(path, str(dest), shell, sha256=digest, direct=CHANNEL, **kwargs)
    return result, dest


def test_prefers_wyrm_over_the_terminal(shell, archive_file, tmp_path):
    result, dest = send(shell, archive_file, tmp_path)
    assert result.used == "wyrm" and dest.read_bytes() == archive_file[0].read_bytes()


def test_without_tools_uses_the_channel(shell, archive_file, tmp_path):
    seen = []
    result, dest = send(shell, archive_file, tmp_path, which=lambda name: None, progress=lambda *a: seen.append(a))
    assert result.used == "channel" and seen and dest.read_bytes() == archive_file[0].read_bytes()


def test_a_failed_terminal_upload_falls_through(shell, archive_file, tmp_path):
    path, digest = archive_file
    with pytest.raises(MoveError, match="channel: "):
        transport.send(
            path, str(tmp_path / "missing" / "a"), shell, sha256=digest, which=lambda name: None, direct=CHANNEL
        )
