import contextlib
import json
import shlex
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

from t3cc.errors import T3ccError
from t3cc.paths import Paths
from t3cc.remote.rpc import Connection, Endpoint
from t3cc.remote.shell import RemoteShell

CLIENT_LABEL = "t3cc"
TERMINAL_SCOPES = ("terminal:read", "terminal:operate")
LOCAL_SCOPES = ("access:read", "access:write", *TERMINAL_SCOPES)
ORCHESTRATION_SCOPES = ("orchestration:operate",)
LOCAL_TTL = "5m"
HTTP_TIMEOUT = 20.0
REVOKE_TIMEOUT = 15.0
LINK_HINT = "link it with: t3 environment link <url> --pairing-code <code from `t3 pair` there> --access full-access"
UNSUPPORTED = {
    "link_access": "its link is below full access, which T3 Code needs to let t3cc in",
    "version": "its T3 Code is too old to let t3cc in over the link, update it",
    "refused": "its T3 Code refused to let t3cc in over the link",
    "unreachable": "the local T3 Code cannot reach it",
}


@dataclass(frozen=True)
class Environment:
    environment_id: str
    label: str
    urls: tuple[str, ...]


@dataclass(frozen=True)
class Grant:
    """A one-time way into a linked environment, good for a few minutes."""

    label: str
    urls: tuple[str, ...]
    credential: str = field(repr=False)


class LocalT3:
    def __init__(self, conn: Connection):
        self._conn = conn

    def environments(self) -> list[Environment]:
        links = self._conn.call("peerLinks.list", {})["links"]
        return [Environment(link["environmentId"], link["label"], tuple(link["urls"])) for link in links]

    def pair(self, env: Environment) -> Grant:
        answer = self._conn.call("peerLinks.pairClient", {"environmentId": env.environment_id})
        if answer["type"] != "credential":
            reason = answer.get("reason")
            raise T3ccError(f"{env.label}: {UNSUPPORTED.get(reason, f'T3 Code answered {reason}')}")
        return Grant(env.label, tuple(answer["urls"]), answer["credential"])

    def announce_project(self, project_id: str) -> None:
        self._conn.call(
            "projects.mutate", {"type": "project.update", "commandId": _command_id(), "projectId": project_id}
        )

    def announce_thread(self, thread_id: str, *, auto_settle: bool) -> None:
        """Set `auto_settle` to the value the thread has: T3 then publishes it with nothing changed, dates included."""
        self._conn.call(
            "orchestration.dispatchCommand",
            {
                "type": "thread.auto-settle.set",
                "commandId": _command_id(),
                "threadId": thread_id,
                "enabled": auto_settle,
            },
        )


def _command_id() -> str:
    return f"t3cc:{uuid.uuid4()}"


def _t3(command: str, paths: Paths, *args: str) -> str:
    try:
        result = subprocess.run(
            [command, *args, "--base-dir", str(paths.t3_home)], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise T3ccError(f"could not run {command}: {error}") from None
    if result.returncode != 0:
        raise T3ccError(f"`t3 {' '.join(args[:3])}` failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout


@contextlib.contextmanager
def local(paths: Paths, scopes: tuple[str, ...] = LOCAL_SCOPES) -> Iterator[LocalT3]:
    """The T3 Code running here, through a session of its own that ends with the block."""
    try:
        runtime = json.loads(paths.t3_runtime.read_text())
        origin, version = runtime["origin"], runtime["serverVersion"]
    except FileNotFoundError:
        raise T3ccError("T3 Code is not running here: t3cc reaches other environments through it") from None
    except (ValueError, KeyError, TypeError) as error:
        raise T3ccError(f"could not read {paths.t3_runtime}: {error!r}") from None
    bundled = paths.t3_home / "runtime" / "versions" / version / "t3"
    command = str(bundled) if bundled.is_file() else shutil.which("t3")
    if command is None:
        raise T3ccError("the `t3` command was not found")
    scope_args = [arg for scope in scopes for arg in ("--scope", scope)]
    session = json.loads(
        _t3(
            command,
            paths,
            "auth",
            "session",
            "issue",
            *scope_args,
            "--ttl",
            LOCAL_TTL,
            "--label",
            CLIENT_LABEL,
            "--json",
        )
    )
    try:
        with Connection.open(Endpoint("the local T3 Code", origin, session["token"])) as conn:
            yield LocalT3(conn)
    finally:
        with contextlib.suppress(T3ccError):
            _t3(command, paths, "auth", "session", "revoke", session["sessionId"])


def _http(label: str, url: str, token: str | None = None, form: dict[str, str] | None = None) -> dict:
    headers = {"User-Agent": CLIENT_LABEL} | ({"Authorization": f"Bearer {token}"} if token else {})
    body = urllib.parse.urlencode(form).encode() if form else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=HTTP_TIMEOUT) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise T3ccError(f"{label} refused the login (HTTP {error.code})") from None


def _redeem(grant: Grant) -> tuple[Endpoint, str]:
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": grant.credential,
        "subject_token_type": "urn:t3:params:oauth:token-type:environment-bootstrap",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "scope": " ".join(TERMINAL_SCOPES),
        "client_label": CLIENT_LABEL,
    }
    failure: Exception | None = None
    for url in grant.urls:
        base = url.rstrip("/")
        try:
            token = _http(grant.label, f"{base}/oauth/token", form=form)["access_token"]
            session = _http(grant.label, f"{base}/api/auth/session", token)["sessionId"]
            return Endpoint(grant.label, base, token), session
        except (OSError, ValueError, KeyError) as error:
            failure = error
    raise T3ccError(f"{grant.label} is unreachable: {failure}")


def _revoke_command(session: str) -> str:
    return (
        'h=${T3CODE_HOME:-$HOME/.t3}; v=$(sed -n \'s/.*"serverVersion": *"\\([^"]*\\)".*/\\1/p\' '
        '"$h/userdata/server-runtime.json"); t=$h/runtime/versions/$v/t3; [ -x "$t" ] || t=t3; '
        f'"$t" auth session revoke {shlex.quote(session)}'
    )


def _end(shell: RemoteShell, endpoint: Endpoint, session: str) -> bool:
    """T3 Code drops the connection with the session, so the shell revokes it and then exits on its own."""
    with contextlib.suppress(T3ccError):
        shell.write(f"{_revoke_command(session)} >/dev/null 2>&1; exit\r")
    deadline = time.monotonic() + REVOKE_TIMEOUT
    while True:
        try:
            if not _http(endpoint.label, f"{endpoint.url}/api/auth/session", endpoint.token).get("authenticated"):
                return True
        except T3ccError:
            return True
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


@contextlib.contextmanager
def connect(grant: Grant, notes: list[str], timeout: float = 30.0) -> Iterator[RemoteShell]:
    """A shell on the environment. Its session there is revoked with the block, or `notes` says it was not."""
    endpoint, session = _redeem(grant)
    left = f"{grant.label} still lists t3cc under Settings, Sharing & access: revoke it there"
    try:
        conn = Connection.open(endpoint, timeout)
    except T3ccError as error:
        raise T3ccError(f"{error} ({left})") from None
    with conn:
        shell = RemoteShell(conn)
        try:
            shell.open()
        except T3ccError as error:
            shell.close()
            raise T3ccError(f"{error} ({left})") from None
        try:
            yield shell
        except T3ccError as error:
            if _end(shell, endpoint, session):
                raise
            raise T3ccError(f"{error} ({left})") from None
        except BaseException:
            _end(shell, endpoint, session)
            raise
        if not _end(shell, endpoint, session):
            notes.append(left)


def find(environments: list[Environment], name: str) -> Environment:
    lowered = name.lower()
    matches = [e for e in environments if e.label.lower() == lowered] or [
        e for e in environments if e.environment_id.startswith(name)
    ]
    if len(matches) == 1:
        return matches[0]
    known = ", ".join(sorted(e.label for e in environments)) or "none"
    if matches:
        raise T3ccError(f"{name!r} is ambiguous (known: {known})")
    raise T3ccError(f"{name!r} is not linked to the T3 Code here (linked: {known}); {LINK_HINT}")
