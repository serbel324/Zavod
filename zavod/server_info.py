from datetime import datetime, timezone
from functools import partial
import os
from pathlib import Path
import re
import subprocess
import threading
from time import monotonic

from .protocol import Invalid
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


def startup_revision():
    try:
        package = Path(__file__).resolve().parent
        stamp = package / "_build_revision"
        if stamp.is_file():
            revision = stamp.read_text(encoding="ascii").strip()
        else:
            # Only the loaded package's checkout can identify the server. Ignore
            # ambient Git overrides and prevent discovery in parent directories.
            env = {name: None for name in os.environ if name.startswith("GIT_")}
            checkout_git = partial(git, package.parent, "--git-dir=.git",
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


def server_info():
    return {"server_started_at": datetime.now(timezone.utc).isoformat(), "server_revision": startup_revision(),
            "supports_retry_attempt": True, "supports_targeted_reply": True}
