import argparse
import datetime as dt
import json
import os
import sys
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path
from typing import TextIO

from resumove.errors import MoveError

from t3cc import __version__, capabilities, exporter, history, importer, refresh, sync, timeutil
from t3cc.claude.store import ClaudeStore
from t3cc.errors import T3ccError
from t3cc.exporter import ExportKind
from t3cc.history import HistoryState
from t3cc.paths import Paths
from t3cc.remote import links
from t3cc.send import hooks, receive, sender
from t3cc.sessions import AGENTS, Sessions
from t3cc.sync import SyncState
from t3cc.t3 import db
from t3cc.t3.repo import CODEX_PROVIDER, T3Repository, Thread


def _warn_if_running(paths: Paths, out: TextIO) -> None:
    pid = db.running_server_pid(paths.t3_runtime)
    if pid:
        print(f"T3 Code is running (server pid {pid}): windows already open show the changes after a reload", file=out)


def _refresh_windows(
    repo: T3Repository, paths: Paths, out: TextIO, thread_ids: list[str], project_ids: Iterable[str] = ()
) -> bool:
    try:
        running = refresh.open_windows(repo, paths, thread_ids, project_ids)
    except T3ccError as error:
        print(f"T3 Code is running, but its open windows may not show the changes: {error}", file=out)
        return True
    if running:
        print("T3 Code is running: its open windows show the changes", file=out)
    return running


def _summary(counts: dict[str, int]) -> str:
    return ", ".join(f"{key}: {value}" for key, value in counts.items())


def cmd_list_claude(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    return _list_sessions("claude", args.limit, paths, out)


def cmd_list_codex(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    return _list_sessions("codex", args.limit, paths, out)


def _list_sessions(agent: str, limit: int, paths: Paths, out: TextIO) -> int:
    sessions = Sessions(paths)
    with closing(db.connect(paths, write=False)) as con:
        repo = T3Repository(con)
        native, imported = repo.native_session_ids(), repo.imported_session_ids()
    shown = 0
    for path in sessions.all_transcripts(agent):
        if shown >= limit:
            break
        t = sessions.parse(path)
        if not t.messages:
            continue
        shown += 1
        state = "imported" if t.session_id in imported else "t3" if t.session_id in native else "-"
        print(
            f"{t.session_id}  {t.updated_at[:16]}  {state:8}  {len(t.messages):5} msgs  "
            f"{t.cwd or '?'}  {t.title[:60]!r}",
            file=out,
        )
    return 0


def cmd_list_t3(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    with closing(db.connect(paths, write=False)) as con:
        threads = exporter.select_threads(T3Repository(con).threads(), [], args.project)
    store = ClaudeStore(paths.claude_projects)
    for thread in threads[: args.limit]:
        kind = "claude" if exporter.native_transcript(store, thread) else thread.provider or "-"
        print(f"{thread.id:<60}  {thread.updated_at[:16]}  {kind:12}  {thread.title[:60]!r}", file=out)
    return 0


def _import_sources(args: argparse.Namespace, sessions: Sessions) -> list[Path]:
    if args.all:
        paths = sessions.all_transcripts(args.agent)
        if args.since:
            cutoff = dt.datetime.fromisoformat(args.since).timestamp()
            paths = [p for p in paths if p.stat().st_mtime >= cutoff]
        return paths
    if not args.sessions:
        raise T3ccError("give session ids/paths, or --all")
    return [sessions.find(ref) for ref in args.sessions]


def cmd_import(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    sessions = Sessions(paths)
    sources = _import_sources(args, sessions)
    with closing(db.connect(paths, write=not args.dry_run, allow_unknown_schema=args.allow_unknown_schema)) as con:
        repo = T3Repository(con)
        options = importer.ImportOptions(args.project, args.create_project, args.no_worktree)
        plan = importer.plan_import(
            repo, (sessions.parse(p) for p in sources), options, t3_worktrees=paths.t3_worktrees
        )
        if args.all:
            _print_missing_projects(plan, out)
        else:
            for t, reason in plan.skipped:
                print(f"skip {t.session_id}: {reason.value} ({t.cwd or '?'})", file=out)
        if args.dry_run or not plan.items:
            for item in plan.items:
                print(f"would import {_describe(item)}", file=out)
            print(_summary(plan.counts()), file=out)
            return 0
        print(f"backup: {db.backup(con, paths.t3_db)}", file=out)
        results = importer.apply_import(repo, sessions.claude, plan)
        for result in results:
            copied = f" (transcript copied to {result.copied_to.parent.name})" if result.copied_to else ""
            print(f"imported {_describe(result.item)}{copied}", file=out)
        running = _refresh_windows(
            repo, paths, out, [r.item.thread_id for r in results], importer.created_projects(results)
        )
    print(_summary(plan.counts()), file=out)
    if not running:
        print("Start T3 Code: it picks the new threads up on startup.", file=out)
    return 0


def _print_missing_projects(plan: importer.ImportPlan, out: TextIO) -> None:
    missing = plan.missing_projects()
    if missing:
        print("no T3 project for these directories (sessions):", file=out)
        for cwd, count in missing.most_common(15):
            print(f"  {count:5}  {cwd}", file=out)


def _describe(item: importer.PlannedImport) -> str:
    t = item.transcript
    worktree = f" worktree={item.placement.worktree}" if item.placement.worktree else ""
    return f"{t.session_id} -> {item.project.title}: {t.title[:60]!r} [{len(t.messages)} msgs]{worktree}"


def cmd_export(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    if not args.threads and not args.all:
        raise T3ccError("give thread ids (see `t3cc list-t3`), or --all")
    store = ClaudeStore(paths.claude_projects)
    with closing(db.connect(paths, write=False)) as con:
        repo = T3Repository(con)
        threads = exporter.select_threads(repo.threads(), args.threads, args.project)
        if not threads:
            raise T3ccError("no threads selected")
        for thread in threads:
            result = exporter.export_thread(
                repo, store, thread, target=args.to, flatten=args.flatten, dry_run=args.dry_run
            )
            print(_export_line(thread, result, args.dry_run), file=out)
    return 0


def cmd_sync(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    if not args.threads and not args.all:
        raise T3ccError("give imported thread or session ids, or --all")
    sessions = Sessions(paths)
    unresolved = backed_up = False
    with closing(db.connect(paths, write=not args.dry_run, allow_unknown_schema=args.allow_unknown_schema)) as con:
        repo = T3Repository(con)
        for thread in sync.select_imported(repo.threads(), args.threads):
            result = sync.sync_thread(sessions.claude, thread, force=args.force, dry_run=args.dry_run)
            unresolved |= result.unresolved
            line = f"{thread.resume_session_id}  {_sync_message(result)}"
            transcript = result.settled_transcript
            if transcript and thread.provider == CODEX_PROVIDER:
                line += "; messages are not compared for Codex"
            elif transcript:
                messages = sessions.parse(transcript).messages
                found = history.check(repo, thread, messages, force=args.force)
                if found.adds and not args.dry_run:
                    if not backed_up:
                        _warn_if_running(paths, out)
                        print(f"backup: {db.backup(con, paths.t3_db)}", file=out)
                        backed_up = True
                    found = history.catch_up(repo, thread, transcript.stem, messages, force=args.force)
                unresolved |= found.unresolved
                line += _history_message(found, args.dry_run)
            print(line, file=out)
    return 1 if unresolved else 0


def cmd_link_prs(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    if not args.threads and not args.all:
        raise T3ccError("give imported thread or session ids, or --all")
    with closing(db.connect(paths, write=not args.dry_run, allow_unknown_schema=args.allow_unknown_schema)) as con:
        repo = T3Repository(con)
        selected = sync.select_imported(repo.threads(), args.threads)
        gone = [t for t in selected if t.imported_from and not Path(t.imported_from).is_file()]
        planned = [(t, importer.missing_pull_requests(repo, t, Sessions(paths))) for t in selected if t not in gone]
        planned = [(thread, prs) for thread, prs in planned if prs]
        if planned and not args.dry_run:
            print(f"backup: {db.backup(con, paths.t3_db)}", file=out)
            now = timeutil.now_iso()
            for thread, prs in planned:
                with con:
                    repo.link_pull_requests(thread.id, [importer.pull_request_link(pr) for pr in prs], now)
            _refresh_windows(repo, paths, out, [thread.id for thread, _ in planned])
        verb = "would link" if args.dry_run else "linked"
        for thread, prs in planned:
            print(f"{thread.resume_session_id}  {verb} {', '.join(pr.url for pr in prs)}", file=out)
        for thread in gone:
            print(f"{thread.resume_session_id}  skipped, its transcript is gone: {thread.imported_from}", file=out)
    print(f"{len(planned)} threads with new pull requests", file=out)
    return 0


def cmd_capabilities(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    print(json.dumps(capabilities.describe()), file=out)
    return 0


def _environment_status(t3: links.LocalT3, env: links.Environment) -> str:
    notes: list[str] = []
    try:
        with links.connect(t3.pair(env), notes, timeout=15) as shell:
            status = capabilities.probe(shell).status()
    except T3ccError as error:
        return f"unreachable: {error}"
    return "; ".join([status, *notes])


def cmd_envs(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    with links.local(paths) as t3:
        environments = t3.environments()
        if not environments:
            print(f"no environment is linked to the T3 Code here; {links.LINK_HINT}", file=out)
        for env in environments:
            status = "-" if args.no_probe else _environment_status(t3, env)
            print(f"{env.label:<20}  {env.urls[0]:<32}  {status}", file=out)
    return 0


def default_archive_dir(env: dict[str, str] | os._Environ[str] = os.environ) -> Path:
    state = Path(env["XDG_STATE_HOME"]) if env.get("XDG_STATE_HOME") else Path.home() / ".local" / "state"
    return state / "t3cc" / "moved"


def _progress(sent: int, total: int) -> None:
    if sys.stderr.isatty():
        end = "\n" if sent >= total else ""
        print(f"\rsending through the terminal: {sent * 100 // max(total, 1)}%", end=end, file=sys.stderr, flush=True)


def cmd_send(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    options = sender.SendOptions(
        env=args.env,
        transport=args.transport,
        dirty=args.dirty,
        copy=args.copy,
        archive_to=Path(args.archive).expanduser() if args.archive else None,
        map=args.map,
        clone=args.clone,
        config=None if args.no_hooks else hooks.config_path(),
        dry_run=args.dry_run,
    )
    result = sender.send(args.session, options, paths, progress=_progress)
    prepared = result.prepared
    if result.received is None:
        payload = ", ".join(prepared.manifest.payload) or "none"
        print(
            f"would send {prepared.session_id} to {args.env}: {len(prepared.data)} bytes, payload: {payload}", file=out
        )
        return 0
    received = result.received
    print(
        f"sent {prepared.session_id} to {args.env} over {result.transport}: "
        f"thread {received['thread_id']} in {received['cwd']}",
        file=out,
    )
    if result.removed:
        archived = f", archived to {result.archived}" if result.archived else ""
        print(f"removed the local copy{archived}", file=out)
    for note in result.notes:
        print(f"note: {note}", file=out)
    return 0


def cmd_receive(args: argparse.Namespace, paths: Paths, out: TextIO) -> int:
    print(receive.receive(Path(args.archive), paths).to_json(), file=out)
    return 0


def _resume_command(thread: Thread) -> str:
    command = "codex resume" if thread.provider == CODEX_PROVIDER else "claude --resume"
    return f"{command} {thread.resume_session_id}"


SYNC_ACTIONS = {
    SyncState.FAST_FORWARD: "fast-forward",
    SyncState.BEHIND: "update T3's copy",
    SyncState.DIVERGED: "overwrite diverged original",
}


def _sync_message(result: sync.SyncResult) -> str:
    state = result.state
    if state is SyncState.SAME_FILE:
        return "same transcript"
    if state is SyncState.IN_SYNC:
        return "transcripts in sync"
    if state is SyncState.FORKED:
        return f"T3 moved to another session, resume it with: {_resume_command(result.thread)}"
    if state is SyncState.MISSING:
        missing = [str(p) for p in dict.fromkeys((result.original, result.t3_copy)) if not p.is_file()]
        return f"missing transcript: {', '.join(missing)}"
    if state is SyncState.DIVERGED and not result.replaces:
        return "diverged: both sides changed. --force takes T3's version (the original is backed up)"
    action = SYNC_ACTIONS[state]
    if result.blocked_by:
        return f"{action} blocked: claude (pid {result.blocked_by}) has the session open"
    if result.backup:
        return f"{action} done, backup: {result.backup.name}"
    return f"would {action}"


def _history_message(found: history.History, dry_run: bool) -> str:
    count = f"{len(found.missing)} message{'' if len(found.missing) == 1 else 's'}"
    if found.adds:
        return f"; {'would add' if dry_run else 'added'} {count} to T3"
    if found.state is HistoryState.DIVERGED:
        return f"; T3's thread diverged: {count} from Claude Code and others only in T3. --force adds them after T3's"
    if found.state is HistoryState.RUNNING:
        return f"; T3 misses {count}, but the thread is running there: sync again once it is done"
    if found.state is HistoryState.PENDING:
        return "; T3 has not migrated this thread yet: open it in T3 first"
    return "; T3 shows all of it"


def _export_line(thread: Thread, result: exporter.ExportResult | None, dry_run: bool) -> str:
    head = f"{thread.id[:36]:<36}"
    if result is None:
        return f"{head}  skipped: no text messages"
    resume = f"cd {result.cwd} && claude --resume {result.session_id}   # {thread.title[:50]!r}"
    if result.kind is ExportKind.NATIVE:
        return f"{head}  already a Claude Code session: {resume}"
    if result.kind is ExportKind.COPIED:
        verb = "would copy" if dry_run else "copied"
        return f"{head}  {verb} to {result.path.parent.name}: {resume}"
    verb = "would write" if dry_run else "wrote"
    return f"{head}  {verb} {result.turns} turns: {resume}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="t3cc", description="Move conversation history between Claude Code, Codex and T3 Code."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list-claude", help="list Claude Code sessions and their T3 status")
    p.add_argument("-n", "--limit", type=int, default=30)
    p.set_defaults(func=cmd_list_claude)

    p = sub.add_parser("list-codex", help="list Codex sessions and their T3 status")
    p.add_argument("-n", "--limit", type=int, default=30)
    p.set_defaults(func=cmd_list_codex)

    p = sub.add_parser("list-t3", help="list T3 Code threads")
    p.add_argument("-n", "--limit", type=int, default=30)
    p.add_argument("--project", help="workspace root to filter on")
    p.set_defaults(func=cmd_list_t3)

    p = sub.add_parser("import", help="Claude Code and Codex sessions -> T3 Code threads")
    p.add_argument("sessions", nargs="*", help="session ids, id prefixes or .jsonl paths")
    p.add_argument("--all", action="store_true", help="every session not already in T3")
    p.add_argument("--agent", choices=AGENTS, help="with --all: only this agent's sessions")
    p.add_argument("--since", help="with --all: only sessions modified since this ISO date")
    p.add_argument("--project", help="target T3 project (id, title or workspace root) instead of matching by cwd")
    p.add_argument("--create-project", action="store_true", help="create the T3 project when none matches")
    p.add_argument("--no-worktree", action="store_true", help="run imported threads from the project root")
    p.add_argument("--allow-unknown-schema", action="store_true", help="write into an untested T3 schema version")
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("export", help="T3 Code threads -> resumable Claude Code sessions")
    p.add_argument("threads", nargs="*", help="thread ids or prefixes")
    p.add_argument("--all", action="store_true")
    p.add_argument("--project", help="only threads of this workspace root")
    p.add_argument("--to", help="directory to resume from (default: the thread's worktree or project root)")
    p.add_argument(
        "--flatten", action="store_true", help="rebuild from T3 messages even when a Claude transcript exists"
    )
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("sync", help="bring imported threads and their sessions up to date with each other")
    p.add_argument("threads", nargs="*", help="imported thread ids, session ids or prefixes")
    p.add_argument("--all", action="store_true", help="every imported thread")
    p.add_argument("--force", action="store_true", help="settle diverged threads, after a backup")
    p.add_argument("--allow-unknown-schema", action="store_true", help="write into an untested T3 schema version")
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("link-prs", help="link the PRs imported sessions opened to their T3 threads")
    p.add_argument("threads", nargs="*", help="imported thread ids, session ids or prefixes")
    p.add_argument("--all", action="store_true", help="every imported thread")
    p.add_argument("--allow-unknown-schema", action="store_true", help="write into an untested T3 schema version")
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_link_prs)

    p = sub.add_parser("envs", help="list the environments linked to the T3 Code here")
    p.add_argument("--no-probe", action="store_true", help="do not connect to check their t3cc")
    p.set_defaults(func=cmd_envs)

    p = sub.add_parser("send", help="move a session into a linked T3 Code environment")
    p.add_argument("session", help="session id, id prefix or .jsonl path")
    p.add_argument("--env", required=True, help="environment label or id (see `t3cc envs`)")
    p.add_argument(
        "--transport", choices=sender.TRANSPORTS, help="force a transport (default: the fastest both sides have)"
    )
    p.add_argument("--dirty", action="store_true", help="carry unpushed commits and uncommitted or untracked files")
    p.add_argument("--copy", action="store_true", help="keep the local copy")
    p.add_argument(
        "--archive",
        nargs="?",
        const=str(default_archive_dir()),
        help="keep a tarball of what was moved (default directory: ~/.local/state/t3cc/moved)",
    )
    p.add_argument("--map", help="LOCAL=REMOTE: where the session's checkout lives on the environment")
    p.add_argument("--clone", help="clone the origin there and create the T3 project when the environment has none")
    p.add_argument("--no-hooks", action="store_true", help="ignore the hooks in ~/.config/t3cc/config.toml")
    p.add_argument("-n", "--dry-run", action="store_true")
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("receive", help="import a session archive another t3cc sent (run by `t3cc send`)")
    p.add_argument("archive", help="the .tar.xz session archive")
    p.set_defaults(func=cmd_receive)

    p = sub.add_parser("capabilities", help="print what this t3cc supports, as JSON")
    p.set_defaults(func=cmd_capabilities)
    return parser


def main(argv: Sequence[str] | None = None, paths: Paths | None = None, out: TextIO | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args, paths or Paths.from_env(), out or sys.stdout)
    except MoveError as error:
        print(f"t3cc: {error}", file=sys.stderr)
        return 1
