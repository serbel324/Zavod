from datetime import datetime, timezone
from functools import partial
import os
from pathlib import Path
import re
import subprocess

from .protocol import Invalid
from .workspace import git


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
