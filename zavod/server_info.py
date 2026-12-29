from datetime import datetime, timezone
from functools import partial
import os
from pathlib import Path
import re
import subprocess
import threading
from time import monotonic

from .protocol import Invalid
from .repositories import (Repository, check_index_flags, clean_checkout_head, guarded_local_git, publish_checkout,
                           recover_local_publication)
from .workspace import git


class ApiActivity:
    """Process-local totals. Recording a response must never wake view polls."""

    def __init__(self):
        self.started = monotonic()
        self.lock = threading.Lock()
        self.responses = {"2xx": 0, "4xx": 0, "5xx": 0}
        self.commands = 0
        self.elapsed = 0.0

    def record(self, code, duration):
        with self.lock:
            self.responses[f"{code // 100}xx"] += 1
            if duration is not None:
                self.commands += 1
                self.elapsed += duration

    def snapshot(self):
        with self.lock:
            return {"uptime_seconds": int(monotonic() - self.started),
                    "requests": sum(self.responses.values()), **self.responses,
                    "mean_command_ms": self.elapsed * 1000 / self.commands if self.commands else None}


def server_checkout():
    return Path(__file__).resolve().parents[1]


def startup_revision(checkout):
    try:
        stamp = checkout / "zavod" / "_build_revision"
        if stamp.is_file():
            revision = stamp.read_text(encoding="ascii").strip()
        else:
            # Only the loaded package's checkout can identify the server. Ignore
            # ambient Git overrides and prevent discovery in parent directories.
            env = {name: None for name in os.environ if name.startswith("GIT_")}
            checkout_git = partial(git, checkout, "--git-dir=.git",
                                   env=env, run=partial(subprocess.run, timeout=5))
            revision = checkout_git("rev-parse", "--verify", "HEAD^{commit}")
            # An archive unpacked into another checkout can share its .git directory.
            if checkout_git("cat-file", "-t", f"{revision}:zavod/server.py") != "blob":
                return None
    except (OSError, Invalid, UnicodeError, subprocess.TimeoutExpired):
        return None
    if len(revision) in (40, 64) and re.fullmatch(r"[0-9a-fA-F]+", revision):
        return revision.lower()
    return None


def update_source(checkout, run_git):
    # The publication helpers use the process environment. Never let a Git
    # override redirect a server update to another repository or index.
    if (checkout / "zavod" / "_build_revision").exists() or not (checkout / ".git").exists():
        return None
    if any(name in os.environ for name in run_git(checkout, "rev-parse", "--local-env-vars").splitlines()):
        return None
    if Path(run_git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
        return None
    source = Repository(checkout, run_git=run_git)
    if source.remote == "origin" and source.host == "github.com" and source.project:
        return source
    return None


def update_checkout(checkout, project):
    run_git = guarded_local_git()
    source = update_source(checkout, run_git)
    if not source or source.project != project:
        raise Invalid("The server's GitHub origin changed. Check the Zavod checkout before updating.")
    recover_local_publication(checkout, run_git=run_git)
    check_index_flags(checkout, run_git)
    head = clean_checkout_head(checkout, "main", run_git=run_git)
    with source.fetch_tip(source.remote, source.remote_url, "main", superproject_only=True) as tip:
        if run_git(checkout, "cat-file", "-t", f"{tip}:zavod/server.py") != "blob":
            raise Invalid("GitHub main does not contain the Zavod server.")
        if head != tip:
            if run_git(checkout, "merge-base", "--is-ancestor", head, tip, absent_status=1) is None:
                raise Invalid("The server's main branch has local commits. Updating requires a fast-forward.")
            # Publication locks the expected main tip and rechecks the worktree
            # after the fetch, including ignored files in the way of the update.
            check_index_flags(checkout, run_git)
            publish_checkout(checkout, "main", head, tip, "Update Zavod server", None, run_git)
    # Deleting the temporary fetch ref can run hooks, even when main was current.
    try:
        check_index_flags(checkout, run_git)
        current = clean_checkout_head(checkout, "main", run_git=run_git)
    except Invalid as error:
        raise Invalid("Could not verify the updated checkout. Main may have advanced. "
                      f"Resolve any local changes and retry Update server. {error}") from error
    if current != tip:
        raise Invalid("Main changed during the update. Review the checkout and retry Update server.")
    return tip


def server_info(checkout):
    revision = startup_revision(checkout)
    source = None
    if revision:
        try:
            source = update_source(checkout, partial(git, run=partial(subprocess.run, timeout=5)))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return {"server_started_at": datetime.now(timezone.utc).isoformat(), "server_revision": revision,
            "server_update_project": source.project if source else None,
            "supports_retry_attempt": True, "supports_targeted_reply": True}
