import json
import shutil
import tempfile
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path

from resumove import checkout
from resumove.checkout import Which
from resumove.gitstate import GitState, normalize_origin, origin_url, remote_urls
from resumove.transcript import relocate

from t3cc import importer
from t3cc.claude import transcript as claude_transcript
from t3cc.claude.store import ClaudeStore
from t3cc.errors import T3ccError
from t3cc.paths import Paths
from t3cc.send import archive, hooks
from t3cc.send.archive import Manifest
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


def hook_variables(manifest: Manifest, cwd: str) -> dict[str, str]:
    return {
        "T3CC_SESSION": manifest.session_id,
        "T3CC_ENV": manifest.environment or "",
        "T3CC_BRANCH": (manifest.git or {}).get("branch") or "",
        "T3CC_REMOTE_DIR": cwd,
    }


def find_project(projects: list[Project], manifest: Manifest, state: GitState | None) -> Project | None:
    if manifest.target_root:
        root = str(Path(manifest.target_root).expanduser().resolve())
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


def place(manifest: Manifest, staging: Path, cwd: Path, store: ClaudeStore) -> Path:
    if store.by_session_id(manifest.session_id):
        raise T3ccError(f"session {manifest.session_id} is already on this environment")
    dest = store.session_path(cwd, manifest.session_id)
    artifacts = dest.with_suffix("")
    data = relocate(
        (staging / archive.TRANSCRIPT).read_bytes(),
        Path(manifest.source_artifacts),
        artifacts,
        manifest.source_cwd,
        cwd,
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (staging / archive.ARTIFACTS).is_dir():
        shutil.copytree(staging / archive.ARTIFACTS, artifacts)
    dest.write_bytes(data)
    return dest


def _discard(path: Path) -> None:
    path.unlink(missing_ok=True)
    shutil.rmtree(path.with_suffix(""), ignore_errors=True)


def _clone(manifest: Manifest, state: GitState | None) -> str:
    assert manifest.clone is not None
    if state is None or state.origin is None:
        raise T3ccError("--clone needs a session that ran in a checkout with an origin")
    return checkout.clone(state, Path(manifest.clone).expanduser())


def receive(archive_path: Path, paths: Paths, which: Which = shutil.which) -> Received:
    staging = Path(tempfile.mkdtemp(prefix="t3cc-receive-"))
    try:
        manifest = archive.extract(archive_path, staging)
        state = GitState.from_dict(manifest.git) if manifest.git else None
        store = ClaudeStore(paths.claude_projects)
        with closing(db.connect(paths, write=True)) as con:
            repo = T3Repository(con)
            project = find_project(repo.projects(), manifest, state)
            cloned = False
            if project is None:
                if not manifest.clone:
                    wanted = manifest.target_root or normalize_origin(state.origin if state and state.origin else "")
                    raise T3ccError(f"no T3 project here for {wanted}: add one, or send with --clone PATH")
                root, cloned = _clone(manifest, state), True
            else:
                root = project.workspace_root
            if state is None:
                cwd, created = Path(root), False
            else:
                payload = staging / archive.PAYLOAD
                cwd, created = checkout.prepare(root, state, payload, manifest.payload, which)
            failure = hooks.run(manifest.hooks.get("post-checkout"), str(cwd), hook_variables(manifest, str(cwd)))
            if failure:
                raise T3ccError(f"post-checkout hook {failure}")
            placed = place(manifest, staging, cwd, store)
            try:
                options = importer.ImportOptions(project=root, create_project=cloned)
                plan = importer.plan_import(
                    repo, [claude_transcript.parse(placed)], options, t3_worktrees=paths.t3_worktrees
                )
                if not plan.items:
                    raise T3ccError(f"T3 Code would not import the session: {plan.skipped[0][1].value}")
                result = importer.apply_import(repo, store, plan)[0]
            except BaseException:
                _discard(placed)
                raise
        warnings = []
        failure = hooks.run(manifest.hooks.get("post-import"), str(cwd), hook_variables(manifest, str(cwd)))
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
