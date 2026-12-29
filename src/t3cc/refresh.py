from collections.abc import Iterable

from t3cc.paths import Paths
from t3cc.remote import links
from t3cc.t3 import db
from t3cc.t3.repo import T3Repository


def open_windows(repo: T3Repository, paths: Paths, thread_ids: Iterable[str], project_ids: Iterable[str] = ()) -> bool:
    """Has a running T3 Code announce what t3cc wrote, False when none runs.

    T3 only pushes the events it writes itself, and its later ones move a window's cursor past t3cc's for good:
    the window resumes from that cursor even after a restart.
    """
    if db.running_server_pid(paths.t3_runtime) is None:
        return False
    with links.local(paths, links.ORCHESTRATION_SCOPES) as t3:
        for project_id in project_ids:
            t3.announce_project(project_id)
        for thread_id in thread_ids:
            t3.announce_thread(thread_id, auto_settle=repo.auto_settles(thread_id))
    return True
