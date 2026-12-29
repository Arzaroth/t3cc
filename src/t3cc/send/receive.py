import json
import shutil
import tempfile
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from resumove import archive, checkout
from resumove.archive import Manifest
from resumove.checkout import Which
from resumove.gitstate import GitState, normalize_origin, origin_url, remote_urls
from resumove.receiver import codex_session, place, place_codex, refuse_existing_codex

from t3cc import importer, refresh
from t3cc.errors import T3ccError
from t3cc.paths import Paths
from t3cc.send import hooks
from t3cc.send.extras import Extras
from t3cc.sessions import Sessions
from t3cc.t3 import db
from t3cc.t3.repo import Project, T3Repository


@dataclass(frozen=True)
class Received:
    thread_id: str
    project: str
    cwd: str
    transcript: str
    worktree_created: bool = False
    cloned: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def hook_variables(manifest: Manifest, extras: Extras, cwd: str) -> dict[str, str]:
    return {
        "T3CC_SESSION": manifest.session_id,
        "T3CC_ENV": extras.environment or "",
        "T3CC_BRANCH": (manifest.git or {}).get("branch") or "",
        "T3CC_REMOTE_DIR": cwd,
    }


def find_project(projects: list[Project], extras: Extras, state: GitState | None) -> Project | None:
    if extras.target_root:
        root = str(Path(extras.target_root).expanduser().resolve())
        return next((p for p in projects if p.workspace_root == root), None)
    if state is None or state.origin is None:
        raise T3ccError("the session did not run in a checkout with an origin: send it with --map LOCAL=REMOTE")
    origin = normalize_origin(state.origin)
    wanted = set(state.remotes) | {origin}
    remotes = {p.workspace_root: remote_urls(p.workspace_root) for p in projects if Path(p.workspace_root).is_dir()}
    matches = [p for p in projects if remotes.get(p.workspace_root, set()) & wanted]
    if len(matches) > 1:
        matches = [p for p in matches if origin_url(p.workspace_root) == origin] or matches
    if len(matches) > 1:
        roots = ", ".join(p.workspace_root for p in matches)
        raise T3ccError(f"several T3 projects share a remote with {origin}: {roots}; pick one with --map")
    return matches[0] if matches else None


def _discard(manifest: Manifest, path: Path, paths: Paths) -> None:
    if manifest.codex is not None:
        codex_session(paths.codex_home, manifest).remove()
        return
    path.unlink(missing_ok=True)
    shutil.rmtree(path.with_suffix(""), ignore_errors=True)


def _clone(extras: Extras, state: GitState | None) -> str:
    assert extras.clone is not None
    if state is None or state.origin is None:
        raise T3ccError("--clone needs a session that ran in a checkout with an origin")
    return checkout.clone(state, Path(extras.clone).expanduser())


def receive(archive_path: Path, paths: Paths, which: Which = shutil.which) -> Received:
    staging = Path(tempfile.mkdtemp(prefix="t3cc-receive-"))
    try:
        manifest = archive.extract(archive_path, staging)
        extras = Extras.of(manifest)
        state = GitState.from_dict(manifest.git) if manifest.git else None
        sessions = Sessions(paths)
        if manifest.codex is not None:
            refuse_existing_codex(paths.codex_home, manifest)
        with closing(db.connect(paths, write=True)) as con:
            repo = T3Repository(con)
            project = find_project(repo.projects(), extras, state)
            cloned = False
            if project is None:
                if not extras.clone:
                    wanted = extras.target_root or normalize_origin(state.origin if state and state.origin else "")
                    raise T3ccError(f"no T3 project here for {wanted}: add one, or send with --clone PATH")
                root, cloned = _clone(extras, state), True
            else:
                root = project.workspace_root
            if state is None:
                cwd, created = Path(root), False
            else:
                payload = staging / archive.PAYLOAD
                cwd, created = checkout.prepare(root, state, payload, manifest.payload, which)
            variables = hook_variables(manifest, extras, str(cwd))
            failure = hooks.run(extras.hooks.get("post-checkout"), str(cwd), variables)
            if failure:
                raise T3ccError(f"post-checkout hook {failure}")
            if manifest.codex is not None:
                placed = place_codex(manifest, staging, cwd, paths.codex_home)
            else:
                placed = place(manifest, staging, cwd, paths.claude_projects)
            try:
                options = importer.ImportOptions(project=root, create_project=cloned)
                parsed = sessions.parse(placed)
                if manifest.codex is not None:
                    parsed = replace(parsed, branch=state.branch if state else None)
                plan = importer.plan_import(repo, [parsed], options, t3_worktrees=paths.t3_worktrees)
                if not plan.items:
                    raise T3ccError(f"T3 Code would not import the session: {plan.skipped[0][1].value}")
                result = importer.apply_import(repo, sessions.claude, plan)[0]
            except BaseException:
                _discard(manifest, placed, paths)
                raise
            warnings = []
            try:
                refresh.open_windows(repo, paths, [result.item.thread_id], importer.created_projects([result]))
            except T3ccError as error:
                warnings.append(f"open T3 Code windows there may not show the thread: {error}")
        failure = hooks.run(extras.hooks.get("post-import"), str(cwd), variables)
        if failure:
            warnings.append(f"post-import hook {failure}")
        return Received(
            thread_id=result.item.thread_id,
            project=result.project.workspace_root,
            cwd=str(cwd),
            transcript=str(placed),
            worktree_created=created,
            cloned=cloned,
            warnings=warnings,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)
