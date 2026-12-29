"""Inspect and integrate the exact branch revisions delivered by review."""
from contextlib import ExitStack, contextmanager, nullcontext
import ctypes
from dataclasses import dataclass, field
import fcntl
from functools import partial
import hashlib
from http import HTTPStatus
import json
import logging
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .guard import guarded_command
from .protocol import BRANCH_FEATURE_BYTES, Invalid
from .runner import Control
from .workspace import (BRANCH_REF_PREFIX, branch_paths_conflict, check_tree_overwrites, git, pinned_directory,
                        untracked_paths)


GITHUB_TIMEOUT = 60
UNCERTAIN_WRITE = "The write may have succeeded. Check the PR on GitHub before retrying."
LOCAL_GIT_TIMEOUT = 60
TEMPORARY_REF_TIMEOUT = 8
VERIFIED_FETCH_REF_PREFIX = "refs/zavod/fetch/verified/"
VERIFIED_REMOTE_PREFIX = "zavod-verified-"
TEMPORARY_TARGET_RECORD = "temporary-target"
DELIVERY_SCRATCH = "delivery-rebase"
PRIVATE_REF_UPDATE = ("-c", f"core.hooksPath={os.devnull}", "-c", "hook.reference-transaction.enabled=false", "update-ref")
MERGE_OPTIONS = ("--no-edit", "--no-autostash", "--no-overwrite-ignore", "--no-squash")
SCRATCH_CONFIG_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                      "GIT_CONFIG_COUNT": "0", "GIT_CONFIG_PARAMETERS": ""}
CONFIG_VALUE_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\b": "\\b"})
CONFIG_SUBSECTION_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"'})

if sys.platform == "darwin":
    # Darwin's delete(2) refuses to unlink busy files, unlike POSIX unlink(2).
    delete_if_idle = getattr(ctypes.CDLL(None, use_errno=True), "__delete", None)
    if delete_if_idle is not None:
        delete_if_idle.argtypes = [ctypes.c_char_p]
        delete_if_idle.restype = ctypes.c_int


def graphql_rate_limited(response):
    # gh emits the unfiltered GraphQL body on server errors, even with --jq.
    # A partial result can mean a mutation ran before a nested field failed.
    try:
        body = json.loads(response)
    except json.JSONDecodeError:
        return False
    if not isinstance(body, dict) or body.get("data") is not None:
        return False
    errors = body.get("errors")
    return (isinstance(errors, list) and bool(errors)
            and all(isinstance(error, dict) and error.get("type") == "RATE_LIMITED" for error in errors))


class GitHubError(Invalid):
    def __init__(self, message, status=None, headers=None, *, response="", graphql=False,
                 read_operation=None, write_operation=None):
        self.graphql_rate_limited = graphql and status == HTTPStatus.OK and graphql_rate_limited(response)
        if status is not None and status < HTTPStatus.BAD_REQUEST and not self.graphql_rate_limited:
            # The last page may have succeeded before a transport or output failure.
            status, headers = None, {}
        self.status = status
        self.headers = headers or {}
        self.response = response
        operation = write_operation or read_operation
        if operation and not self.is_ambiguous():
            message = f"GitHub {operation} failed: {message}"
        elif write_operation:
            reason = f" (HTTP {status})" if status is not None else ""
            message = f"GitHub {write_operation} was not confirmed{reason}. {UNCERTAIN_WRITE}"
        super().__init__(message)

    def is_ambiguous(self):
        return (self.status is None or self.status == HTTPStatus.REQUEST_TIMEOUT
                or self.status >= HTTPStatus.INTERNAL_SERVER_ERROR)

    def rate_limit_retry_at(self):
        retry_after = self.headers.get("retry-after")
        exhausted = self.headers.get("x-ratelimit-remaining") == "0"
        forbidden = self.status == HTTPStatus.FORBIDDEN and (retry_after is not None or exhausted)
        if not (self.graphql_rate_limited or forbidden or self.status == HTTPStatus.TOO_MANY_REQUESTS):
            return None
        now = time()
        deadlines = []
        if retry_after is not None and re.fullmatch(r"[0-9]{1,12}", retry_after):
            deadlines.append(now + int(retry_after))
        reset = self.headers.get("x-ratelimit-reset", "")
        if exhausted and re.fullmatch(r"[0-9]{1,12}", reset):
            deadlines.append(int(reset))
        return max(deadlines, default=now + 60)


class GitHubTimeout(Invalid):
    pass


def github_operation(resource, args):
    # Only fixed labels may reach diagnostics. GraphQL reads and writes share an endpoint.
    match resource.split("/"):
        case ["graphql"]:
            query = next((arg.removeprefix("query=").lstrip() for arg in args if arg.startswith("query=")), "")
            if query.startswith("mutation") and "enablePullRequestAutoMerge(" in query:
                return "PR auto-merge request", True
            if query.startswith("query ZavodTaskPulls"):
                return "open task PR lookup", False
            if "canBeRebased" in query:
                return "PR rebase check", False
        case ["repos", _, _]:
            return "repository metadata lookup", False
        case ["repos", _, _, endpoint] if endpoint.startswith("pulls?state=open"):
            return "open PR listing", False
        case ["repos", _, _, "pulls"]:
            if args[:2] == ("--method", "POST"):
                return "PR creation", True
            return "PR history lookup", False
        case ["repos", _, _, "pulls", _, "merge"] if args[:2] == ("--method", "PUT"):
            return "PR merge", True
        case ["repos", _, _, "pulls", _]:
            return "PR lookup", False
        case ["repos", _, _, "rules", "branches", _]:
            return "branch rules lookup", False
    return "API request", False


def github_timeout_message(resource, args, timeout):
    operation, write = github_operation(resource, args)
    logging.getLogger(__name__).warning("GitHub timeout operation=%s timeout_seconds=%g", operation, timeout)
    message = f"GitHub {operation} timed out after {timeout:g} seconds."
    if write:
        return f"{message} {UNCERTAIN_WRITE}"
    return message + " Refresh the repository to check again."


class GitRemoteTimeout(Invalid):
    pass


class PullDestinationMismatch(Invalid):
    def __init__(self):
        super().__init__("The previously published pull request belongs to a different repository.")


class DirtyMergeCheckout(Invalid):
    def __init__(self, checkout):
        super().__init__(f"Commit or stash changes in {checkout} before merging.")
        self.checkout = checkout


class MergePending(Invalid):
    def __init__(self, message, *, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


def discovery_timeout(errors):
    return next((error for error in errors if isinstance(error, GitHubTimeout)), None)


class DestinationUnavailable(Invalid):
    def __init__(self, message, read_errors):
        self.read_errors = tuple(read_errors)
        timeout = discovery_timeout(self.read_errors)
        if timeout:
            message = f"Could not verify the pull request destination. {timeout}"
        super().__init__(message)


def github_read_retry(error):
    retry_at = None
    if isinstance(error, GitHubError):
        retry_at = error.rate_limit_retry_at()
        if retry_at is None and not error.is_ambiguous():
            return None
    elif not isinstance(error, (GitHubTimeout, GitRemoteTimeout, json.JSONDecodeError)):
        return None
    return MergePending(f"Unable to read GitHub merge status. {error}", retry_at=retry_at)


@contextmanager
def retry_github_reads():
    try:
        yield
    except (DestinationUnavailable, GitHubError, GitHubTimeout, GitRemoteTimeout, json.JSONDecodeError) as error:
        failures = error.read_errors if isinstance(error, DestinationUnavailable) else (error,)
        retries = (retry for failure in failures if (retry := github_read_retry(failure)) is not None)
        pending = max(retries, default=None, key=lambda retry: retry.retry_at or 0)
        if pending is None:
            raise
        raise pending from error


def history_time_remaining(deadline, now):
    remaining = deadline - now
    if remaining <= 0:
        raise Invalid(f"GitHub pull request history timed out after {GITHUB_TIMEOUT} seconds. "
                      "Refresh the repository and retry.")
    return remaining


def pull_lookup_timeout(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise GitHubTimeout(f"Listing open task pull requests timed out after {GITHUB_TIMEOUT} seconds. "
                            "Refresh the repository and retry.")
    return remaining


def remote_location(url):
    """Describe the transport without returning usernames, passwords, or query strings."""
    if re.match(r"^[a-zA-Z0-9+.-]+::", url):
        return "network", None, ""
    if "://" in url:
        parsed = urlsplit(url)
        if parsed.scheme == "file":
            return "filesystem", None, ""
        host, path = parsed.hostname, parsed.path
        if parsed.scheme == "ssh" and host == "ssh.github.com" and parsed.port == 443:
            host = "github.com"
    else:
        scp = re.fullmatch(r"(?:[^/@:]+@)?(\[[^\]]+\]|[^/:]+):(.+)", url)
        if not scp:
            return "filesystem", None, ""
        host, path = scp.groups()
    return "network", host.lower() if host else None, path.strip("/").removesuffix(".git")


def hosted_project(host, path):
    if host and re.fullmatch(r"[a-zA-Z0-9.-]+", host) and re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", path):
        if not any(part in (".", "..") for part in path.split("/")):
            return f"{host}/{path}"
    return None


def network_git(checkout, *args, environment=None, **options):
    def run(command, *, env, **options):
        return subprocess.run(command, env={**env, **(environment or {})}, timeout=60, **options)

    try:
        return git(checkout, *args, run=run, **options)
    except subprocess.TimeoutExpired as error:
        raise GitRemoteTimeout("The Git remote timed out. Refresh the repository and retry.") from error


def run_guarded_local(control, args, *, timeout=None, **options):
    if timeout is None:
        timeout = LOCAL_GIT_TIMEOUT
    try:
        return control.run("git", args, timeout=timeout, **options)
    except subprocess.TimeoutExpired as error:
        raise Invalid(f"Git timed out after {timeout} seconds.") from error


def guarded_local_git(control=None, *, run_git=git, timeout=None, **kwargs):
    control = Control() if control is None else control
    return partial(run_git, run=partial(run_guarded_local, control, timeout=timeout), **kwargs)


def run_worktree_hook(checkout, run_git, control, name, *args, pass_fds=()):
    if pass_fds:
        run_git = partial(run_git, pass_fds=pass_fds)
    if "hook" in run_git(checkout, "--list-cmds=builtins").splitlines():
        run_git(checkout, "hook", "run", "--ignore-missing", name, "--", *args, preserve_output=True)
        return
    # Git 2.35 runs executable hook files but has no hook subcommand.
    hook = checkout / run_git(checkout, "rev-parse", "--git-path", f"hooks/{name}",
                              preserve_output=True).removesuffix("\n")
    if not os.access(hook, os.X_OK):
        return
    env = {**os.environ, "GIT_PREFIX": "", "GIT_TERMINAL_PROMPT": "0"}
    git_dir = run_git(checkout, "rev-parse", "--git-dir", preserve_output=True).removesuffix("\n")
    if git_dir != ".git":
        # Git exports the actual metadata directory for a linked worktree.
        env["GIT_DIR"] = git_dir
    # The shell also handles executable hook files that omit an interpreter line.
    if control is None:
        control = Control()
    result = run_guarded_local(control, ["sh", "-c", 'exec "$@"', "sh", str(hook), *args], cwd=checkout,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               pass_fds=pass_fds, env=env)
    if result.returncode:
        raise Invalid(os.fsdecode(result.stdout).strip() or f"{name} exited with status {result.returncode}.")


def release_temporary_refs(checkout, *args, **options):
    try:
        # Cleanup must still run if the turn was canceled. Use a fresh, bounded control.
        guarded_local_git(timeout=TEMPORARY_REF_TIMEOUT)(checkout, "update-ref", "--no-deref", *args, **options)
    except (Invalid, OSError) as error:
        logging.getLogger(__name__).warning("Could not release temporary Git refs in %s: %s", checkout, error)


def temporary_ref_lock_path(checkout, run_git):
    return publication_directory(checkout, run_git) / "temporary-refs.lock"


@contextmanager
def protect_temporary_refs(checkout):
    path = temporary_ref_lock_path(checkout, guarded_local_git(timeout=TEMPORARY_REF_TIMEOUT))
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as lock:
        # Share the lock across linked worktrees and pass it to the Git
        # subprocess so recovery skips writers still exiting after server death.
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield (lock.fileno(),)


def recover_temporary_refs(checkout):
    run_git = guarded_local_git(timeout=TEMPORARY_REF_TIMEOUT)
    path = temporary_ref_lock_path(checkout, run_git)
    if not path.exists():
        return
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        # Only recover refs created under this lock by Zavod.
        tracking_prefix = f"refs/remotes/{VERIFIED_REMOTE_PREFIX}"
        rows = run_git(checkout, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)",
                       VERIFIED_FETCH_REF_PREFIX, tracking_prefix + "*/*", preserve_output=True)
        deletes = []
        for line in rows.splitlines():
            ref, tip, symref = line.split("\t")
            fetch_id = ref.removeprefix(VERIFIED_FETCH_REF_PREFIX)
            remote_id, _, tracked_tip = ref.removeprefix(tracking_prefix).partition("/")
            if not symref and (re.fullmatch(r"[a-f0-9]{32}", fetch_id)
                               or (re.fullmatch(r"[a-f0-9]{32}", remote_id) and tracked_tip == tip)):
                deletes.append(f"delete {ref} {tip}\n")
        if deletes:
            release_temporary_refs(checkout, "--stdin", input_text="".join(deletes), pass_fds=(lock.fileno(),))


@contextmanager
def submodule_check_refs(checkout, remote, alias, published_tips):
    # Git excludes --remotes=<push remote> when finding new gitlinks. Give the
    # temporary remote the configured tracking tips and the verified current tips.
    tracking_tips = git(checkout, "for-each-ref", "--format=%(objectname)", f"refs/remotes/{remote}/")
    tips = sorted(set(tracking_tips.splitlines()) | set(published_tips))
    refs = {f"refs/remotes/{alias}/{tip}": tip for tip in tips}
    with protect_temporary_refs(checkout) as pass_fds:
        try:
            guarded_local_git(timeout=TEMPORARY_REF_TIMEOUT, pass_fds=pass_fds)(
                checkout, "update-ref", "--stdin", input_text="".join(f"create {ref} {tip}\n" for ref, tip in refs.items()))
            yield pass_fds
        finally:
            release_temporary_refs(checkout, "--stdin", pass_fds=pass_fds,
                                   input_text="".join(f"delete {ref} {tip}\n" for ref, tip in refs.items()))


def git_at_verified_url(checkout, remote, url, command, *args, refspec=None, published_tips=(), **kwargs):
    alias = VERIFIED_REMOTE_PREFIX + uuid4().hex
    # get-url has already applied rewrites, so expand the alias only once.
    config_count = int(os.environ.get("GIT_CONFIG_COUNT") or "0")
    environment = {
        "GIT_CONFIG_COUNT": str(config_count + 1),
        f"GIT_CONFIG_KEY_{config_count}": f"url.{url}.insteadOf",
        f"GIT_CONFIG_VALUE_{config_count}": alias,
    }
    pushing = command == "push"
    # Isolate the submodule check's extra tracking tips from ordinary named-remote pushes.
    if pushing and not published_tips and "=" not in remote:
        override = [
            "-c", f"remote.{remote}.url=", "-c", f"remote.{remote}.url={alias}",
            "-c", f"remote.{remote}.pushurl=", "-c", f"remote.{remote}.pushurl={alias}",
            "-c", f"remote.{remote}.mirror=false",
        ]
        effective = git(checkout, *override, "remote", "get-url", "--push", "--all", "--", remote, preserve_output=True)
        if effective == alias + "\n":
            network_git(checkout, *override, command, *args, "--", remote, refspec, environment=environment)
            return

    # A separate remote also supports older Git, which appends command-line URLs
    # to named remotes. Keep the configured transport settings and verified URL.
    remote_settings = [("url", alias)]
    prefix = f"remote.{remote}."
    settings = git(checkout, "config", "--null", "--get-regexp", "^" + re.escape(prefix) + r"[^.]+$",
                   absent_status=1, preserve_output=True)
    if settings:
        for entry in settings.rstrip("\0").split("\0"):
            key, separator, value = entry.partition("\n")
            setting = key.removeprefix(prefix)
            if setting in ("url", "pushurl"):
                continue
            remote_settings.append((setting, value if separator else None))

    options = []
    with ExitStack() as stack:
        if pushing:
            remote_settings.extend((("pushurl", alias), ("mirror", "false")))
            for index, (setting, value) in enumerate(remote_settings):
                alias_key = f"remote.{alias}.{setting}"
                if value is None:
                    options.extend(("-c", alias_key))
                else:
                    variable = f"ZAVOD_GIT_REMOTE_SETTING_{index}"
                    environment[variable] = value
                    options.append(f"--config-env={alias_key}={variable}")
            hook = checkout / git(checkout, "rev-parse", "--git-path", "hooks/pre-push")
            if hook.is_file() and os.access(hook, os.X_OK):
                # Git supplies the actual URL and update list. Replace only the
                # temporary remote name before running the configured hook.
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="zavod-hooks-")))
                wrapper = directory / "pre-push"
                wrapper.write_text(
                    '#!/bin/sh\n'
                    'if [ "${ZAVOD_GIT_CONFIG_PARAMETERS+x}" ]; then\n'
                    '    export GIT_CONFIG_PARAMETERS="$ZAVOD_GIT_CONFIG_PARAMETERS"\n'
                    'else\n'
                    '    unset GIT_CONFIG_PARAMETERS\n'
                    'fi\n'
                    'export GIT_CONFIG_COUNT="$ZAVOD_GIT_CONFIG_COUNT"\n'
                    'exec "$ZAVOD_GIT_PRE_PUSH" "$ZAVOD_GIT_REMOTE" "$2"\n')
                wrapper.chmod(0o700)
                environment.update(ZAVOD_GIT_HOOKS=str(directory), ZAVOD_GIT_PRE_PUSH=str(hook), ZAVOD_GIT_REMOTE=remote)
                environment["ZAVOD_GIT_CONFIG_COUNT"] = str(config_count)
                if "GIT_CONFIG_PARAMETERS" in os.environ:
                    environment["ZAVOD_GIT_CONFIG_PARAMETERS"] = os.environ["GIT_CONFIG_PARAMETERS"]
                options.append("--config-env=core.hooksPath=ZAVOD_GIT_HOOKS")
        else:
            # Fetch children inherit command-scope config. Limit the temporary remote
            # to this Git directory so even a submodule's implicit remote stays the same.
            gitdir = git(checkout, "rev-parse", "--absolute-git-dir", preserve_output=True).removesuffix("\n")
            pattern = re.sub(r"([\\*?\[\]])", r"\\\1", gitdir)
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="zavod-fetch-")))
            config = directory / "remote"
            lines = [f'[remote "{alias}"]']
            for setting, value in remote_settings:
                if value is None:
                    lines.append(f"\t{setting}")
                else:
                    escaped = value.translate(CONFIG_VALUE_ESCAPES)
                    lines.append(f'\t{setting} = "{escaped}"')
            config.write_bytes(os.fsencode("\n".join(lines) + "\n"))
            environment.update({
                "GIT_CONFIG_COUNT": str(config_count + 2),
                f"GIT_CONFIG_KEY_{config_count + 1}": f"includeIf.gitdir:{pattern}.path",
                f"GIT_CONFIG_VALUE_{config_count + 1}": str(config),
            })
        if published_tips:
            kwargs["pass_fds"] = stack.enter_context(submodule_check_refs(checkout, remote, alias, published_tips))
        refs = (refspec,) if refspec is not None else ()
        return network_git(checkout, *options, command, *args, "--", alias, *refs, environment=environment, **kwargs)


def same_repository(pull):
    # GitHub keeps repository IDs stable across renames and transfers. A deleted head repository has no ID.
    return pull["source_id"] is not None and pull["source_id"] == pull["base_id"]


def original_head_prefix(original_id):
    return f"zavod-upstream/{original_id}/"


def retired_review_owner(publication, host, source_id, original_id, destination_id):
    if publication["host"] not in (None, host):
        return
    recorded_source = publication["source_id"]
    recorded_destination = publication["repository_id"]
    original_target = destination_id == original_id
    if publication.get("legacy_original"):
        if (original_target and publication.get("fork_id", source_id) == source_id
                and recorded_destination in (None, original_id) and recorded_source in (None, original_id)):
            return original_id
        return
    if recorded_destination == recorded_source == source_id:
        return source_id
    if original_target and recorded_destination == recorded_source == original_id:
        return original_id
    if publication["head"].startswith("zavod-upstream/"):
        # Older Original reservations can omit the fork ID. Only the verified
        # fork's own Original namespace can supply that missing association.
        if (original_id and publication["head"].startswith(original_head_prefix(original_id))
                and recorded_destination == original_id and recorded_source in (None, source_id)):
            return source_id
    elif recorded_destination is None and recorded_source in (None, source_id):
        return source_id


def review_pull_lookup(task, host, source_id, original_id, destination_id, pin, counterpart_pin):
    revisions = {task["revision"], *task["rework_revisions"], *task["pr_commits"]}
    if counterpart_pin:
        revisions.add(counterpart_pin["revision"])
    pinned = {}
    if pin:
        revisions.add(pin["revision"])
        pinned[pin["number"]] = revisions

    # Both publication branches live on the publishing repository, regardless
    # of the destination of an external PR or the remotes still configured.
    branches = task["publication_branches"]
    branch = task["branch"]
    fork_head = branches["fork"] or branch
    heads = {(source_id, branch): revisions, (source_id, fork_head): revisions}
    if original_id:
        head = original_head_prefix(original_id) + (branches["original"] or branch)
        heads[source_id, head] = revisions
    if destination_id == original_id:
        heads[original_id, fork_head] = revisions
        if task["legacy_publication_branch"]:
            heads[original_id, task["legacy_publication_branch"]] = revisions

    recorded = {}
    fallback = {}
    for publication in task["retired_publications"]:
        owner = retired_review_owner(publication, host, source_id, original_id, destination_id)
        if owner is None:
            continue
        head = publication["head"]
        revision = publication["revision"]
        recorded.setdefault((owner, head), set()).add(revision)
        if (destination_id == original_id and owner == source_id and publication["host"] == host
                and publication["repository_id"] == source_id):
            # Older reservations kept only the Fork record. A separate direct
            # Original record always takes precedence, even without a SHA.
            fallback.setdefault((original_id, head), set()).add(revision)

    for key, observed in (fallback | recorded).items():
        # Missing revisions cannot widen an observed restriction. Keep empty
        # restrictions so a pin cannot revive an unrelated collision.
        allowed = revisions if observed == {None} else revisions & observed
        heads.setdefault(key, allowed)
    return heads, pinned


@dataclass(frozen=True)
class HostedRemote:
    name: str
    url: str
    project: str
    details: dict

    @property
    def host(self):
        return self.project.split("/", 1)[0]

    @property
    def identity(self):
        # Repository IDs are scoped to a GitHub host.
        return f"{self.host}/{self.details['id']}"


@dataclass(frozen=True)
class Fork:
    upstream_project: str
    upstream: HostedRemote


@dataclass(frozen=True)
class ReadyBranch:
    entry: dict
    merge_bases: tuple[str, ...]
    push_destination: HostedRemote | None = None
    single_commit: bool = False
    repair_squash: bool = False


@dataclass
class BranchStatus:
    ready: list[ReadyBranch] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    conflict_pins: dict[int, dict] = field(default_factory=dict)
    merged: list[dict] = field(default_factory=list)
    published_heads: list[tuple[dict, dict]] = field(default_factory=list)
    recovered_updates: list[tuple[dict, dict]] = field(default_factory=list)
    tip: str | None = None
    repository_id: int | None = None
    check_error: Invalid | None = None
    next_history_start: int | None = None


class Repository:
    def __init__(self, path, *, run_git=git, defer_if_busy=False):
        self.path = path
        # A linked checkout can acquire the shared lock between recovery, probing and publication.
        self.defer_if_busy = defer_if_busy
        self.remotes = [name for name in run_git(path, "remote", preserve_output=True).split("\n") if name]
        self.remote = None
        self.remote_url = None
        self.project = None
        self.host = None
        self.connection = "local"
        if "origin" in self.remotes:
            self.remote = "origin"
        elif len(self.remotes) == 1:
            self.remote = self.remotes[0]
        elif self.remotes:
            self.connection = "multiple"
        if self.remote:
            self.remote_url = run_git(path, "remote", "get-url", "--", self.remote)
            self.connection, self.host, project_path = remote_location(self.remote_url)
            self.project = hosted_project(self.host, project_path)
        self.source_project = self.project
        self.fork = None
        self.source_details = None
        self.fork_identity = None
        self.discovery_warning = None
        self.origin_confirmation = None
        self.verified_details = {}
        self.discovery_failures = {}
        self.original_timeouts = {}
        self.legacy_repository_ids = {}

    def repository_details(self, **options):
        return json.loads(self.github(
            "", "--include", "--jq", "{id,node_id,name,allow_auto_merge,owner:.owner.login,base:.default_branch,"
            "source:(if .fork then {id:.source.id,name:.source.full_name} else null end)}", **options))

    def hosted_remotes(self, *, run_git=git):
        projects = {self.remote: (self.remote_url, self.source_project)} if self.source_project else {}
        for remote in self.remotes:
            if remote == self.remote:
                continue
            url = run_git(self.path, "remote", "get-url", "--", remote)
            try:
                _, host, path = remote_location(url)
            except ValueError:
                continue
            project = hosted_project(host, path)
            if project:
                projects[remote] = (url, project)
        return projects

    @staticmethod
    def projects_by_host(projects):
        projects_by_host = {}
        for _, project in projects.values():
            host = project.split("/", 1)[0]
            projects_by_host.setdefault(host, set()).add(project.casefold())
        return projects_by_host

    def submission_heads(self, upstream_id, fork_identity, *, run_git):
        projects = self.hosted_remotes(run_git=run_git)
        if upstream_id is not None or fork_identity or any(len(names) > 1 for names in self.projects_by_host(projects).values()):
            # The configured remote can be the original or a mirror. Check names
            # on the verified publishing remote when creating the PR.
            return None
        return self.remote_heads(run_git=run_git)

    def discover_fork(self, upstream_id, fork_identity):
        projects = self.hosted_remotes()
        projects_by_host = self.projects_by_host(projects)
        if fork_identity:
            pinned_host = fork_identity.split("/", 1)[0]
            eligible_hosts = projects_by_host.keys() & {pinned_host}
        elif upstream_id is not None:
            eligible_hosts = projects_by_host.keys()
        else:
            eligible_hosts = {host for host, names in projects_by_host.items() if len(names) > 1}
            if eligible_hosts and self.project:
                # Verify the configured fallback even if the candidates for a pair are on another host.
                eligible_hosts.add(self.host)
        pending = sum(len(projects_by_host[host]) for host in eligible_hosts)
        deadline = monotonic() + GITHUB_TIMEOUT
        failures = {}
        unavailable = []
        aliases = {}
        for remote, (url, project) in projects.items():
            if project.split("/", 1)[0] not in eligible_hosts:
                continue
            key = project.casefold()
            if key not in self.verified_details and key not in failures:
                try:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise GitHubTimeout(f"GitHub repository discovery timed out after {GITHUB_TIMEOUT} seconds. "
                                            "Refresh the repository and retry.")
                    # Leave time for the other remotes if this candidate does not respond.
                    details = self.repository_details(project=project, timeout=remaining / pending)
                    if not isinstance(details, dict) or not details.get("id"):
                        raise Invalid("GitHub did not report a repository identity.")
                    self.verified_details[key] = details
                except Invalid as error:
                    failures[key] = error
                except json.JSONDecodeError:
                    failures[key] = GitHubError("GitHub did not report valid repository metadata.")
                pending -= 1
            if key in failures:
                unavailable.append(remote)
                continue
            entry = HostedRemote(remote, url, project, self.verified_details[key])
            aliases.setdefault(entry.identity, []).append(entry)
            if remote == self.remote:
                self.source_details = entry.details

        if unavailable:
            self.discovery_warning = "Could not verify these GitHub remotes (" + ", ".join(unavailable) + ")."
        self.discovery_failures = failures
        self.original_timeouts.clear()
        timeouts_by_host = {}
        for project, error in failures.items():
            if isinstance(error, GitHubTimeout):
                timeouts_by_host.setdefault(project.split("/", 1)[0], error)
        original_ids = {}
        pairs = {}
        for identity, entries in aliases.items():
            # The primary remote is examined first, so aliases retain the configured origin preference.
            entry = entries[0]
            source = entry.details.get("source")
            if not source or not source.get("id") or not isinstance(source.get("name"), str):
                continue
            upstream = hosted_project(entry.host, source["name"])
            if not upstream:
                continue
            original_ids[identity] = source["id"]
            originals = aliases.get(f"{entry.host}/{source['id']}")
            if originals:
                # Redirected and current URLs for the same original count as one repository.
                original = min(originals, key=lambda candidate: candidate.project.casefold() != upstream.casefold())
                pairs[identity] = Fork(upstream, original)
                continue
            # A timed-out URL on this host may redirect to the missing original after a transfer.
            if timeout := discovery_timeout((failures.get(upstream.casefold()), timeouts_by_host.get(entry.host))):
                for alias in entries:
                    self.original_timeouts[alias.project.casefold()] = timeout

        primary = next((identity for identity, entries in aliases.items() if entries[0].name == self.remote), None)
        if fork_identity:
            selected = fork_identity if fork_identity in aliases else None
        else:
            # Legacy preferences stored only the original's ID. Recover a unique fork even without a complete pair.
            choices = set(pairs) if upstream_id is None else {
                identity for identity, original_id in original_ids.items() if original_id == upstream_id}
            if primary in choices:
                selected = primary
            elif len(choices) > 1:
                raise Invalid("Several GitHub forks match this checkout. Set the intended fork as origin to continue.")
            else:
                selected = next(iter(choices), None)
        if selected is None:
            if failures and not aliases and upstream_id is not None:
                raise DestinationUnavailable(str(next(iter(failures.values()))), failures.values())
            if failures and upstream_id is None and not fork_identity and primary not in original_ids:
                if primary is None:
                    raise DestinationUnavailable(
                        "Unable to determine the pull request destination. Review the configured remotes and refresh.",
                        failures.values())
                # An unavailable remote could be a fork. Keep the verified origin visible and
                # require explicit confirmation before directing an operation there.
                self.origin_confirmation = primary
            return None

        entry = aliases[selected][0]
        self.remote = entry.name
        self.remote_url = entry.url
        self.host = entry.host
        self.source_project = entry.project
        self.source_details = entry.details
        self.project = self.source_project
        self.connection = "network"
        self.fork_identity = selected
        return pairs.get(selected)

    def select_upstream(self):
        self.project = self.fork.upstream_project

    def configure_destination(self, upstream_id, fork_identity):
        self.fork = self.discover_fork(upstream_id, fork_identity)
        if fork_identity and self.fork_identity is None:
            raise DestinationUnavailable("The saved fork is unavailable. Restore its remote and refresh.",
                                         self.discovery_failures.values())
        if upstream_id is not None:
            if not self.fork or self.fork.upstream.details["id"] != upstream_id:
                failures = self.discovery_failures.values()
                if self.fork_identity:
                    # A failed lookup can still be an alias of this fork's original.
                    source = self.source_details.get("source") or {}
                    failures = (error for project, error in self.discovery_failures.items()
                                if source.get("id") == upstream_id and project.startswith(self.host + "/"))
                raise DestinationUnavailable("The saved original repository is unavailable. Restore its remote and refresh.",
                                             failures)
            self.select_upstream()

    def can_reset_to_fork(self, upstream_id):
        return upstream_id is not None and self.fork_identity is not None

    def project_timeout(self, *projects):
        keys = (project.casefold() for project in projects if isinstance(project, str))
        return discovery_timeout(self.discovery_failures.get(key) or self.original_timeouts.get(key) for key in keys)

    def raise_if_destination_timed_out(self, *projects):
        if timeout := self.project_timeout(*projects):
            raise Invalid(f"Could not verify the pull request destination. {timeout}") from timeout

    def check_fork(self, project):
        if not self.fork or project != self.source_project:
            timeout = self.project_timeout(project)
            if not self.fork and not timeout:
                timeout = discovery_timeout(self.discovery_failures.values())
            if timeout:
                raise Invalid(f"Could not verify the fork and its original remote. {timeout}") from timeout
            raise Invalid("The fork or its original remote changed. Refresh the repository and retry.")

    def pr_preference(self, project, fork_project, upstream_id, fork_identity):
        try:
            self.configure_destination(upstream_id, fork_identity)
        except Invalid:
            if self.can_reset_to_fork(upstream_id) and project == fork_project == self.source_project:
                return None, self.fork_identity
            raise
        self.check_fork(fork_project)
        if project == self.source_project:
            return None, self.fork_identity
        if project == self.fork.upstream_project:
            return self.fork.upstream.details["id"], self.fork_identity
        raise Invalid("The original repository changed. Refresh before choosing a pull request target.")

    def check_project(self, project, source_project, *, origin_confirmation):
        if project != self.project or (self.original_target and source_project != self.source_project):
            self.raise_if_destination_timed_out(project, source_project)
            raise Invalid("The repository destination changed. Refresh before continuing.")
        if self.origin_confirmation is not None and origin_confirmation != self.origin_confirmation:
            raise Invalid("Confirm the verified origin as the pull request destination before continuing.")

    def is_delivery_pull(self, pull):
        if not self.original_target:
            return same_repository(pull)
        return pull["source_id"] == self.source_details["id"] and pull["base_id"] == self.fork.upstream.details["id"]

    def is_legacy_original_pull(self, pull):
        return (self.original_target
                and pull["base_id"] == self.fork.upstream.details["id"] == pull.get("source_id"))

    def matches_legacy_original_pull(self, pull, pin, base):
        # A PR's head repository and ref are fixed. Its destination-scoped pin
        # identifies the older PR even if the task now uses a different fork ref.
        return (self.is_legacy_original_pull(pull) and pull.get("number") == pin["number"]
                and pull.get("base") == base == pin["base"])

    def upstream_head_prefix(self):
        # Original PRs have their own fork refs. Reopening a fork PR cannot attach it to these pushes.
        return original_head_prefix(self.fork.upstream.details["id"])

    @property
    def original_target(self):
        return self.project != self.source_project

    @property
    def publication_target(self):
        if self.original_target:
            return "original"
        return "fork"

    def delivery_head(self, task):
        branch = task["publication_branches"][self.publication_target] or task["branch"]
        if self.original_target:
            return self.upstream_head_prefix() + branch
        return branch

    def destination_details(self):
        return self.source_details if not self.original_target else self.fork.upstream.details

    def pull_pin(self, base, pull):
        if pull is None:
            return None
        return {**pull, "base": base, "host": self.host, "repository_id": self.destination_details()["id"]}

    def destination_pin(self, task, repository_id, *, timeout):
        pin, _ = self.resolve_pull_pins(task, repository_id, timeout=timeout)
        return pin

    def legacy_pin_id(self, pin, repository_id, *, timeout):
        project = pin.get("project")
        host = pin.get("host") or (project or "").split("/", 1)[0]
        if host != self.host:
            return None
        if "repository_id" in pin:
            return pin["repository_id"]
        if not project:
            return None
        key = project.casefold()
        if key == self.project.casefold():
            return repository_id
        if key in self.verified_details:
            return self.verified_details[key]["id"]
        if key in self.discovery_failures:
            return None
        # A legacy slug may redirect after a transfer. Verify its identity before reuse.
        if key not in self.legacy_repository_ids:
            self.legacy_repository_ids[key] = json.loads(self.github(
                "", "--include", "--jq", ".id", project=project, timeout=timeout))
        return self.legacy_repository_ids[key]

    def resolve_pull_pins(self, task, repository_id, *, timeout, counterpart_id=None):
        # Only review lookup requests the counterpart's revision. Its PR number
        # belongs to a different repository, even when both refs live on the fork.
        selected = None
        counterpart = None
        unmatched = False
        for saved in task["pull_pins"]:
            if saved["host"] == self.host and saved["repository_id"] == repository_id:
                selected = selected or saved
            elif counterpart_id and saved["host"] == self.host and saved["repository_id"] == counterpart_id:
                counterpart = saved
            else:
                unmatched = True

        # A newer publication supersedes a legacy pin for the same destination.
        pin = task["conflict_pull"]
        if pin and (not selected or (counterpart_id and not counterpart)):
            try:
                old_id = self.legacy_pin_id(pin, repository_id, timeout=timeout)
            except (Invalid, json.JSONDecodeError):
                if not selected:
                    raise
                # A failed optional lookup cannot invalidate a verified destination pin.
                return selected, counterpart
            if old_id == repository_id:
                selected = selected or pin
            elif counterpart_id and old_id == counterpart_id:
                counterpart = counterpart or pin
            else:
                unmatched = True
                if not selected and self.fork and old_id is not None and "repository_id" not in pin:
                    other = self.fork.upstream.details if not self.original_target else self.source_details
                    if old_id != other["id"]:
                        raise PullDestinationMismatch()
        if unmatched and not selected and not self.fork_identity:
            raise PullDestinationMismatch()
        return selected, counterpart

    def closed_pull(self, number, repository_id, *, timeout):
        pull = json.loads(self.github(f"/pulls/{number}", "--include", "--jq",
                                     "{number,state,merged,merge_revision:.merge_commit_sha,base:.base.ref,base_id:.base.repo.id,"
                                     "source_id:.head.repo.id,revision:.head.sha}", timeout=timeout))
        if pull["state"] == "closed" and pull["base_id"] == repository_id:
            return pull
        return None

    def github(self, endpoint="", *args, timeout=GITHUB_TIMEOUT, project=None):
        host, name = (project or self.project).split("/", 1)
        return self.github_api(f"repos/{name}{endpoint}", *args, timeout=timeout, host=host)

    def github_api(self, resource, *args, timeout=GITHUB_TIMEOUT, host=None):
        host = host or self.host
        env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
        # A registered Git remote can point to any host. gh's stored logins are host-specific,
        # but its enterprise token environment variables would also be sent to an unrelated host.
        if host != env.get("GH_HOST", "").lower():
            env.pop("GH_ENTERPRISE_TOKEN", None)
            env.pop("GITHUB_ENTERPRISE_TOKEN", None)
            if host != "github.com":
                env.pop("GH_TOKEN", None)
                env.pop("GITHUB_TOKEN", None)
        try:
            result = subprocess.run(
                ["gh", "api", "--hostname", host, resource, *args],
                cwd=self.path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
        except FileNotFoundError as error:
            raise Invalid("Install GitHub CLI (gh) on the server and run gh auth login.") from error
        except subprocess.TimeoutExpired:
            # Background checks log tracebacks. TimeoutExpired includes the full command.
            raise GitHubTimeout(github_timeout_message(resource, args, timeout)) from None
        output = result.stdout
        status = None
        headers = {}
        if "--include" in args:
            # gh interleaves headers with each page of JSON rows, including a failed page.
            pages = re.split(r"(?m)^HTTP/\S+ (\d{3})\b[^\n]*\n", output.replace("\r\n", "\n"))
            bodies = [pages[0]]
            for code, page in zip(pages[1::2], pages[2::2]):
                status = int(code)
                headers = {}
                raw_headers, _, body = ("\n" + page).partition("\n\n")
                for line in raw_headers.splitlines():
                    name, separator, value = line.partition(":")
                    if separator:
                        headers[name.lower()] = value.strip()
                bodies.append(body.strip())
            output = "\n".join(body for body in bodies if body)
        if result.returncode:
            operation, write = github_operation(resource, args)
            raise GitHubError(result.stderr.strip() or "GitHub request failed. Check gh authentication on the server.",
                              status, headers, response=output, graphql=resource == "graphql",
                              read_operation=None if write else operation, write_operation=operation if write else None)
        return output.strip()

    def open_pulls(self):
        rows = self.github("/pulls?state=open&per_page=100", "--paginate", "--include", "--jq",
                           '.[] | {number,title,draft,author:.user.login,head:.head.ref,revision:.head.sha,'
                           'source:.head.repo.full_name,base:.base.ref,source_id:.head.repo.id,base_id:.base.repo.id} | @json')
        return [{**pull, "same_repository": same_repository(pull)}
                for pull in map(json.loads, filter(None, rows.split("\n")))]

    def publication_heads(self, task, repository_id, source_id):
        # Additional heads identify publications without participating in branch readiness.
        yield (source_id, self.delivery_head(task)), None, False
        legacy_head = task["legacy_publication_branch"]
        if self.original_target:
            if legacy_head:
                yield (repository_id, legacy_head), None, False
            # The checkout may have published directly before adopting its fork.
            direct_head = task["publication_branches"]["fork"] or task["branch"]
            if direct_head != legacy_head:
                yield (repository_id, direct_head), None, True
        for publication in task.get("retired_publications", ()):
            recorded_host = publication["host"]
            if recorded_host is not None and recorded_host != self.host:
                continue
            revision = publication["revision"]
            if publication.get("legacy_original"):
                if self.original_target and publication.get("fork_id", source_id) == source_id:
                    yield (repository_id, publication["head"]), revision, True
                continue
            recorded_destination = publication["repository_id"]
            recorded_source = publication["source_id"]
            if (self.original_target and recorded_host == self.host
                    and recorded_destination == recorded_source == source_id):
                # Older reservations kept the displaced name only under Fork.
                # The verified Original may still have a direct PR on that head.
                recorded_destination = recorded_source = repository_id
            elif recorded_destination is None and not self.original_target:
                # An unprefixed reservation without a pin can only match within the publishing repository.
                recorded_destination = source_id
                recorded_source = source_id
            elif recorded_source is None and self.original_target and self.fork_identity:
                recorded_source = source_id
            # Direct publication to Original can predate the checkout's fork.
            if recorded_destination == repository_id and recorded_source in (source_id, repository_id):
                yield (recorded_source, publication["head"]), revision, True

    def overview_pulls(self, tasks):
        repository_id = self.destination_details()["id"]
        source_id = self.source_details["id"]
        paired_repository_id = None
        if self.fork:
            paired_repository_id = source_id if self.original_target else self.fork.upstream.details["id"]
        revisions_by_head = {}
        additional_revisions_by_head = {}
        pinned_numbers = set()
        deadline = monotonic() + GITHUB_TIMEOUT
        for task in tasks:
            pin = None
            if task["pull_pins"] or task["conflict_pull"]:
                try:
                    pin = self.destination_pin(task, repository_id, timeout=pull_lookup_timeout(deadline))
                except Invalid:
                    # The branch check reports an unverified legacy destination for delivered tasks.
                    pass
            # A release PR can still point to the previous approval during rework and after local reapproval.
            # The paired destination can supply an approved SHA, but its PR number belongs to that repository.
            revisions = {saved["revision"] for saved in task["pull_pins"]
                         if saved["host"] == self.host and saved["repository_id"] == paired_repository_id}
            revisions.update(task.get("rework_revisions", ()))
            revisions.update(task["pr_commits"])
            if pin:
                pinned_numbers.add(pin["number"])
                revisions.add(pin["revision"])
            if task["state"] in ("delivered", "merged"):
                revisions.add(task["revision"])
            if not revisions:
                continue
            for key, revision, additional in self.publication_heads(task, repository_id, source_id):
                heads = additional_revisions_by_head if additional else revisions_by_head
                if revision is None:
                    heads.setdefault(key, set()).update(revisions)
                elif revision in revisions:
                    heads.setdefault(key, set()).add(revision)

        heads = sorted({head for _, head in revisions_by_head.keys() | additional_revisions_by_head.keys()})
        candidates = []
        visible = []
        for pull in self.query_overview_pulls(heads, sorted(pinned_numbers), deadline):
            if pull["base_id"] != repository_id:
                continue
            pinned = pull["number"] in pinned_numbers
            key = (pull["source_id"], pull["head"])
            revisions = revisions_by_head.get(key)
            # Branch readiness also needs competing revisions on a task's publication head.
            if pinned or revisions is not None:
                candidates.append(pull)
            if (pinned or (revisions is not None and pull["revision"] in revisions)
                    or pull["revision"] in additional_revisions_by_head.get(key, ())):
                visible.append(pull)
        return candidates, visible

    def review_pulls(self, task):
        destination_id = self.destination_details()["id"]
        source_id = self.source_details["id"]
        original_id = (self.source_details.get("source") or {}).get("id")
        if not source_id or not destination_id or source_id == original_id:
            raise Invalid("GitHub did not report a valid repository identity.")
        if self.fork and self.fork.upstream.details["id"] != original_id:
            raise Invalid("The fork's original repository changed. Refresh and retry.")
        deadline = monotonic() + GITHUB_TIMEOUT
        counterpart_id = source_id if self.original_target else original_id
        pin, counterpart_pin = self.resolve_pull_pins(task, destination_id, timeout=pull_lookup_timeout(deadline),
                                                      counterpart_id=counterpart_id)
        lookup, pinned = review_pull_lookup(task, self.host, source_id, original_id, destination_id, pin, counterpart_pin)
        heads = sorted({head for (_, head), revisions in lookup.items() if revisions})
        matches = []
        for pull in self.query_overview_pulls(heads, sorted(pinned), deadline):
            if pull["base_id"] != destination_id or pull["source_id"] not in (source_id, destination_id):
                continue
            # A destination pin can identify a previous name, but cannot widen
            # the recorded revisions of a retired head.
            key = (pull["source_id"], pull["head"])
            if pull["revision"] in lookup.get(key, pinned.get(pull["number"], ())):
                matches.append(pull)
        return matches

    def review_pr_comments(self, task, base, selection):
        self.check_destination()
        if not self.project:
            raise Invalid("PR comments require a GitHub remote.")
        self.integration_target(use_discovery=True)
        pulls = self.review_pulls(task)
        destination = self.destination_details()["id"]
        choices = [dict(host=self.host, repository_id=destination, number=pull["number"],
                        revision=pull["revision"], title=pull["title"]) for pull in pulls]
        if selection is None and len(choices) != 1:
            return {"pulls": choices}
        if selection is not None and selection not in choices:
            raise Invalid("The selected pull request changed. Refresh the list and choose again.")
        choice = selection or choices[0]
        pull = pulls[choices.index(choice)]
        number = pull["number"]
        comments = []
        node_ids = []
        seen = set()
        unpublished = set()
        endpoints = [
            ("review", f"/pulls/{number}/reviews"),
            ("inline", f"/pulls/{number}/comments"),
            ("conversation", f"/issues/{number}/comments"),
        ]
        for kind, endpoint in endpoints:
            rows = self.github(endpoint + "?per_page=100", "--paginate", "--include", "--jq",
                               ".[] | {id,node_id,body,html_url,author:.user.login,state,submitted_at,"
                               "pull_request_review_id,path,subject_type,commit_id,side,start_side,line,start_line,"
                               "original_line,original_start_line,position} | @json")
            for row in filter(None, rows.split("\n")):
                item = json.loads(row)
                if kind == "review" and (item.get("state") == "PENDING" or not item.get("submitted_at")):
                    unpublished.add(item["id"])
                    continue
                if kind == "inline" and item.get("pull_request_review_id") in unpublished:
                    continue
                message = (item.get("body") or "").strip()
                key = f"{self.host}/{destination}/{number}/{kind}/{item['id']}"
                if not message or key in seen:
                    continue
                seen.add(key)
                url = item.get("html_url") or ""
                if not url.startswith("https://") or urlsplit(url).netloc.lower() != self.host:
                    raise Invalid("GitHub returned an invalid comment link.")
                source = dict(key=key, label=f"#{number} · @{item.get('author') or 'ghost'}", url=url)
                comment = dict(message=message, source=source)
                if kind == "inline":
                    self.review_location(comment, item, pull["revision"])
                comments.append(comment)
                node_ids.append(item.get("node_id"))
        self.check_feedback_repository(destination, node_ids)
        if any("path" in comment for comment in comments):
            self.review_blobs(pull, base, comments)
        # Comment endpoints are keyed by PR number, so their pages can outlive
        # the open PR comparison used to select and map this feedback.
        latest = self.query_overview_pulls([], [number], monotonic() + GITHUB_TIMEOUT)
        fields = ("number", "base_id", "base", "base_revision", "source_id", "head", "revision", "title")
        if not latest or any(latest[0].get(key) != pull.get(key) for key in fields):
            raise Invalid("The selected pull request changed. Refresh the list and choose again.")
        return {"pull": choice, "comments": comments}

    def check_feedback_repository(self, destination, node_ids):
        # A transferred repository's old name can be reused between REST pages.
        # Resolve the returned objects themselves, even if the original PR is unchanged.
        deadline = monotonic() + GITHUB_TIMEOUT
        for offset in range(0, len(node_ids), 100):
            batch = node_ids[offset:offset + 100]
            if not all(isinstance(node_id, str) and node_id for node_id in batch):
                raise Invalid("GitHub returned feedback without a node ID.")
            query = ("query ZavodFeedbackRepositories { nodes(ids: " + json.dumps(batch) + ") { "
                     "... on RepositoryNode { repository { databaseId } } } }")
            result = json.loads(self.github_api("graphql", "--include", "-f", f"query={query}",
                                                timeout=pull_lookup_timeout(deadline)))
            data = result.get("data") if isinstance(result, dict) else None
            expected = [{"repository": {"databaseId": destination}}] * len(batch)
            if not isinstance(data, dict) or result.get("errors") or data.get("nodes") != expected:
                raise Invalid("Could not verify the repository for all PR comments. Refresh and retry.")

    @staticmethod
    def review_location(comment, item, revision):
        # Keep GitHub's location in the attribution even if the draft cannot anchor it.
        label = f" · {item['path']}"
        end = item.get("line") or item.get("original_line")
        start = item.get("start_line") if item.get("line") else item.get("original_start_line")
        if end:
            lines = f"{start}–{end}" if start and start != end else str(end)
            label += f":{lines} {item.get('side') or ''}"
        comment["source"]["label"] += label
        if (item.get("subject_type") == "file" or not item.get("line") or item.get("position") is None
                or item.get("commit_id") != revision or (start and item.get("start_side") != item.get("side"))):
            return
        comment.update(path=item["path"], side=item.get("side"), line=start or end, end_line=end)

    def review_blobs(self, pull, base, comments):
        # A published squash or a withdrawn delivery can have a different tree.
        # Compare full blob IDs with the displayed patch, never just path and line.
        run_git = guarded_local_git(env={"GIT_NO_LAZY_FETCH": "1"})
        head = pull["revision"]
        tip = pull.get("base_revision")
        merge_base = None
        if tip:
            try:
                bases = run_git(self.path, "merge-base", "--all", tip, head).splitlines()
                if len(bases) == 1:
                    merge_base = bases[0]
            except Invalid:
                pass  # The target tip may not be present locally. Only RIGHT can be verified.
        try:
            raw = run_git(self.path, "diff", "--raw", "--no-abbrev", "--no-ext-diff", "--no-renames", "-z",
                          merge_base or base, head, "--", preserve_output=True)
        except Invalid:
            return  # Pruned publication. Keep the original locations as general feedback.
        fields = iter(raw.split("\0")[:-1])
        blobs = {}
        for header, path in zip(fields, fields):
            _, _, before, after, status = header.split()
            blobs[path, "RIGHT"] = after
            if merge_base and status in ("M", "D"):
                blobs[path, "LEFT"] = before
        for comment in comments:
            if "path" in comment:
                comment["blob"] = blobs.get((comment["path"], comment["side"]))

    def delivery_pulls(self, tasks, *, pin_errors=None):
        if not self.project or not tasks:
            return []
        deadline = monotonic() + GITHUB_TIMEOUT
        repository_id = self.destination_details()["id"]
        heads = set()
        numbers = set()
        for task in tasks:
            if task["pull_pins"] or task["conflict_pull"]:
                try:
                    pin = self.destination_pin(task, repository_id, timeout=pull_lookup_timeout(deadline))
                except (PullDestinationMismatch, GitHubError) as error:
                    if pin_errors is None or github_read_retry(error) is not None:
                        raise
                    # This head is omitted from the query. A later successful pin read
                    # cannot make the incomplete candidate set safe for this task.
                    pin_errors[task["id"]] = error
                    continue
                if pin:
                    numbers.add(pin["number"])
            heads.add(self.delivery_head(task))
            if self.original_target and task["legacy_publication_branch"]:
                heads.add(task["legacy_publication_branch"])
        if not heads:
            return []
        # Leave competing revisions and other bases for scan_branches to evaluate.
        return self.query_overview_pulls(sorted(heads), sorted(numbers), deadline)

    def query_overview_pulls(self, heads, numbers, deadline):
        # headRefName also finds PRs from forks with the same owner as the destination.
        # Batch connections and saved numbers to keep the request size bounded.
        destination = self.destination_details()
        lookups = [(number, None) for number in numbers] + [(head, None) for head in heads]
        pulls = {}
        for offset in range(0, len(lookups), 25):
            page = lookups[offset:offset + 25]
            while page:
                fields = []
                number_paths = []
                for index, (lookup, cursor) in enumerate(page):
                    if isinstance(lookup, int):
                        fields.append(f"pr{index}: pullRequest(number: {lookup}) {{ ...OverviewPull }}")
                        number_paths.append(["node", f"pr{index}"])
                    else:
                        after = f", after: {json.dumps(cursor)}" if cursor else ""
                        head = json.dumps(lookup, ensure_ascii=False)
                        fields.append(f"pr{index}: pullRequests(states: [OPEN], headRefName: {head}, first: 100{after}) "
                                      "{ nodes { ...OverviewPull } pageInfo { hasNextPage endCursor } }")
                query = (
                    "query ZavodTaskPulls($id: ID!) { node(id: $id) { ... on Repository { "
                    "databaseId " + " ".join(fields) + " } } } "
                    "fragment OverviewPull on PullRequest { number title state draft: isDraft author { login } "
                    "head: headRefName revision: headRefOid source: headRepository { nameWithOwner databaseId } "
                    "base: baseRefName base_revision: baseRefOid }"
                )
                try:
                    data = json.loads(self.github_api(
                        "graphql", "--include", "-f", f"query={query}", "-f", f"id={destination['node_id']}",
                        timeout=pull_lookup_timeout(deadline)))
                except GitHubError as error:
                    if error.status is not None or not error.response:
                        raise
                    # gh exits nonzero for partial GraphQL responses. Preserve the
                    # other results when a saved PR is missing.
                    data = json.loads(error.response)
                    errors = data.get("errors", ())
                    if not errors or any(failure.get("type") != "NOT_FOUND" or failure.get("path") not in number_paths
                                         for failure in errors):
                        raise
                else:
                    if not isinstance(data, dict) or data.get("errors"):
                        raise GitHubError("GitHub returned errors while listing task pull requests.")
                incomplete = "GitHub returned an incomplete list of task pull requests."
                response = (data.get("data") or {}).get("node")
                if not isinstance(response, dict) or not response.get("databaseId"):
                    raise GitHubError(incomplete)
                if response["databaseId"] != destination["id"]:
                    raise Invalid("The pull request destination changed. Refresh the repository and retry.")
                next_page = []
                for index, (lookup, cursor) in enumerate(page):
                    alias = f"pr{index}"
                    if alias not in response:
                        raise GitHubError(incomplete)
                    result = response[alias]
                    if isinstance(lookup, int):
                        rows = [result] if result is not None else []
                    else:
                        if not isinstance(result, dict) or not isinstance(result.get("nodes"), list):
                            raise GitHubError(incomplete)
                        rows = result["nodes"]
                        info = result.get("pageInfo")
                        if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
                            raise GitHubError(incomplete)
                        if info["hasNextPage"]:
                            after = info.get("endCursor")
                            if not isinstance(after, str) or not after or after == cursor:
                                raise GitHubError(incomplete)
                            next_page.append((lookup, after))
                    for pull in rows:
                        if not isinstance(pull, dict) or pull.get("state") not in ("OPEN", "CLOSED", "MERGED"):
                            raise GitHubError(incomplete)
                        if pull.pop("state") != "OPEN":
                            continue
                        if ("source" not in pull or "author" not in pull
                                or not all(pull.get(key) for key in ("number", "head", "revision", "base"))):
                            raise GitHubError(incomplete)
                        source = pull["source"] or {}
                        if pull["source"] is not None and not source.get("databaseId"):
                            raise GitHubError(incomplete)
                        pull.update(source=source.get("nameWithOwner"), author=(pull["author"] or {}).get("login"),
                                    source_id=source.get("databaseId"), base_id=response["databaseId"])
                        pull["same_repository"] = same_repository(pull)
                        pulls[pull["number"]] = pull
                page = next_page
        return sorted(pulls.values(), key=lambda pull: pull["number"], reverse=True)

    def integration_target(self, *, use_discovery=False):
        if not self.project:
            return "main"
        # A transferred repository can still be reached through an old remote URL.
        if not self.original_target:
            if not use_discovery or self.source_details is None:
                details = self.repository_details()
                verified = self.verified_details.get(self.source_project.casefold())
                if verified is not None and details["id"] != verified["id"]:
                    raise Invalid("The publishing repository changed. Refresh the repository and retry.")
                self.source_details = details
            repository = self.source_details
        else:
            repository = self.fork.upstream.details if use_discovery else self.repository_details()
            if repository["id"] != self.fork.upstream.details["id"]:
                raise Invalid("The original repository changed. Refresh the repository and retry.")
        return repository["base"]

    def pinned_pull(self, task, destination, repository_id, *, timeout=GITHUB_TIMEOUT):
        base, number = destination["base"], destination["number"]
        head = destination.get("head")
        if head is None:
            # Merge jobs saved before fork targeting published directly in the target repository.
            head = task["legacy_publication_branch"] if self.original_target else self.delivery_head(task)
        source_id = destination.get("source_id", repository_id)
        pull = json.loads(self.github(f"/pulls/{number}", "--include", "--jq",
                                     "{number,state,merged,commits,merge_revision:.merge_commit_sha,base:.base.ref,"
                                     "head:.head.ref,revision:.head.sha,source_id:.head.repo.id,base_id:.base.repo.id}",
                                     timeout=timeout))
        if (pull["number"] != number or pull["base"] != base or pull["head"] != head
                or pull["revision"] != destination.get("revision", task["revision"]) or pull["source_id"] != source_id
                or pull["base_id"] != repository_id):
            if pull["merged"]:
                raise Invalid(f"GitHub merged PR #{number} with a different head or target than the approved delivery.")
            raise Invalid(f"PR #{number} changed since automatic merge started.")
        if not pull["merged"] and pull["state"] != "open":
            raise Invalid(f"PR #{number} was closed without merging.")
        return {**pull, "same_repository": same_repository(pull)}

    def merged_pulls(self, base, owner, head, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{head}", "--paginate", "--include", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,head:.head.ref,base:.base.ref,"
                           "revision:.head.sha,merge_revision:.merge_commit_sha} | @json",
                           timeout=timeout)
        return map(json.loads, filter(None, rows.split("\n")))

    @contextmanager
    def branch_tip(self, branch, *, run_git=git):
        if not self.project:
            yield run_git(self.path, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
            return
        remote, url = self.remote, self.remote_url
        if self.original_target:
            remote, url = self.fork.upstream.name, self.fork.upstream.url
        with self.fetch_tip(remote, url, branch) as tip:
            yield tip

    @contextmanager
    def fetch_tip(self, remote, url, branch, *, superproject_only=False):
        # Keep the verified tip independent of concurrent updates to remote-tracking refs.
        ref = VERIFIED_FETCH_REF_PREFIX + uuid4().hex
        with protect_temporary_refs(self.path) as pass_fds:
            try:
                options = ["--no-tags", "--no-prune", "--no-write-fetch-head", "--refmap="]
                if superproject_only:
                    options.append("--no-recurse-submodules")
                git_at_verified_url(self.path, remote, url, "fetch", *options,
                                    refspec=f"+refs/heads/{branch}:{ref}", pass_fds=pass_fds)
                yield git(self.path, "rev-parse", "--verify", ref + "^{commit}")
            finally:
                release_temporary_refs(self.path, "-d", ref, pass_fds=pass_fds)

    def has_merge_driver(self, checkout, run_git):
        return bool(run_git(checkout, "config", "--name-only", "--get-regexp",
                            r"^merge\..*\.driver$", absent_status=1))

    def has_merge_options(self, checkout, base, run_git):
        return bool(run_git(checkout, "config", "--get", f"branch.{base}.mergeOptions", absent_status=1)
                    or run_git(checkout, "config", "--get", "pull.twohead", absent_status=1))

    @contextmanager
    def conflict_probe(self, base, tip, run_git, *, automatic, check):
        if not automatic and not self.project:
            # A temporary target checkout inherits the recovery lock while filters run.
            # The guard releases it after stopping Git if the server dies.
            run_git = guarded_local_git(run_git=run_git)
        with ExitStack() as stack:
            checkout = None
            attribute_options = ()
            isolate = False
            use_merge_command = False
            scratch_git = None

            def has_conflicts(revision, common=None):
                nonlocal checkout, attribute_options, isolate, use_merge_command, scratch_git
                if common == tip:
                    return False
                if self.project:
                    if scratch_git is None:
                        scratch_git = stack.enter_context(self.pr_merge_git(tip, run_git))
                    return scratch_git("merge-tree", "--write-tree", tip, revision, absent_status=1) is None
                if checkout is None:
                    checkout, tree_attributes = stack.enter_context(
                        self.local_target(base, run_git=run_git, check=check, probe=True))
                    if tree_attributes:
                        attribute_options = (f"--attr-source={tip}",)
                    use_merge_command = self.has_merge_options(checkout, base, run_git)
                    isolate = use_merge_command or self.has_merge_driver(checkout, run_git)
                if not isolate:
                    return run_git(checkout, *attribute_options, "merge-tree", "--write-tree", tip, revision,
                                   absent_status=1) is None

                if scratch_git is None:
                    _, scratch_git = stack.enter_context(isolated_merge_checkout(checkout, base, tip, run_git))
                else:
                    # Discard the previous strategy's merge state and any files left by drivers.
                    scratch_git("reset", "--hard", "--no-recurse-submodules", tip)
                    scratch_git("clean", "-ffdx")
                if not use_merge_command:
                    return scratch_git("merge-tree", "--write-tree", tip, revision, absent_status=1) is None
                return worktree_merge_conflicts(scratch_git, revision)

            yield has_conflicts

    def branch_status(self, tasks, base, pulls, fetch_refs, *, history_start=None, merged_revision=None,
                      include_published=False, check_history=True, run_git=git, automatic=False, check=None,
                      pin_errors=None):
        repository_id = self.destination_details()["id"] if self.project else None
        result = BranchStatus(repository_id=repository_id)
        if not tasks:
            return result
        refs = run_git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", BRANCH_REF_PREFIX, preserve_output=True)
        heads = dict(line.split(" ", 1) for line in refs.split("\n") if line)
        published = {}
        legacy_original_pulls = {}
        open_pulls = {pr["number"]: pr for pr in pulls}
        for pr in pulls:
            if self.is_delivery_pull(pr) and pr["base_id"] == repository_id:
                published.setdefault(pr["head"], []).append(pr)
            elif self.is_legacy_original_pull(pr) and pr["base"] == base:
                legacy_original_pulls[(pr["head"], pr["revision"])] = pr
        tip = fetch_refs.enter_context(self.branch_tip(base, run_git=run_git))
        result.tip = tip
        conflicts_only = merged_revision is not None
        if conflicts_only and run_git(self.path, "merge-base", "--is-ancestor", merged_revision, tip, absent_status=1) is None:
            raise Invalid(f"The current {base} tip does not contain the merged commit. Refresh the repository to check conflicts.")
        with self.conflict_probe(base, tip, run_git, automatic=automatic, check=check) as has_conflicts:
            self.scan_branches(result, tasks, heads, base, published, open_pulls, legacy_original_pulls, has_conflicts,
                               conflicts_only, history_start, include_published, check_history, run_git,
                               retry_scan_reads=automatic and conflicts_only, pin_errors=pin_errors)
        return result

    def approved_heads(self, task):
        revision = task["revision"]
        heads = {revision}
        if self.project:
            heads.update(sha for sha, reviewed in task["pr_commits"].items() if reviewed == revision)
        return heads

    def is_withdrawn_update(self, task, pin, pull):
        # A push can succeed before we save its pin. Withdrawal can then
        # supersede the reviewed revision before the next refresh sees it.
        head = pull["revision"]
        reviewed = task["pr_commits"].get(head, head)
        return (head != pin["revision"] and reviewed != task["revision"]
                and reviewed in task["withdrawn_revisions"])

    def can_update_pull(self, task, pin, pull, push_destination, run_git):
        head = pull["revision"]
        if head != pin["revision"]:
            if not self.is_withdrawn_update(task, pin, pull):
                return False
            # Squashed updates advance the PR ref separately from the reviewed
            # branch. Reject rewinds even when the older revision is known.
            self.ensure_pr_commit(pull["head"], head, push_destination, run_git)
            if run_git(self.path, "merge-base", "--is-ancestor", pin["revision"], head, absent_status=1) is None:
                return False
        previous = task["pr_commits"].get(head, head)
        return run_git(self.path, "merge-base", "--is-ancestor", previous, task["revision"], absent_status=1) is not None

    def scan_branches(self, result, tasks, heads, base, published, open_pulls, legacy_original_pulls, has_conflicts,
                      conflicts_only, history_start, include_published, check_history, run_git, *,
                      retry_scan_reads, pin_errors):
        tip = result.tip
        repository_id = result.repository_id
        start_index = 0
        if self.project and history_start is not None:
            # Tasks arrive newest first. Resume at the next older task if the deferred task disappeared.
            start_index = next((index for index, task in enumerate(tasks) if task["id"] <= history_start), 0)
            tasks = tasks[start_index:] + tasks[:start_index]
        # Bound remote history checks while still checking ancestry for every task.
        history_deadline = None
        remote_heads = None
        for task in tasks:
            branch, revision = task["branch"], task["revision"]
            approved_heads = self.approved_heads(task)
            legacy_head = task["legacy_publication_branch"] if self.original_target else None
            approved_head = heads.get(BRANCH_REF_PREFIX + branch) == revision
            common = None
            if approved_head or run_git(self.path, "rev-parse", "--verify", "--quiet", revision + "^{commit}", absent_status=1):
                common = run_git(self.path, "merge-base", "--all", tip, revision, absent_status=1)
            try:
                integrated = common == revision or any(
                    self.published_ancestor_merged(tip, sha, revision, run_git) for sha in approved_heads - {revision})
            except Invalid as error:
                if result.check_error is None:
                    result.check_error = error
                continue
            if integrated:
                result.merged.append(task)
                continue
            can_integrate = approved_head and common is not None
            # Only conflicting branches need GitHub history for post-merge scheduling.
            if conflicts_only and (not can_integrate or not has_conflicts(revision, common)):
                continue
            if pin_errors and task["id"] in pin_errors:
                if result.check_error is None:
                    result.check_error = pin_errors[task["id"]]
                continue
            source = self.delivery_head(task) if self.project else branch
            candidates = published.get(source, ())
            matching = [candidate for candidate in candidates if candidate["revision"] in approved_heads]
            pr = next((candidate for candidate in matching if candidate["base"] == base), None)
            pinned = None
            single_commit = False
            if self.project and check_history:
                now = monotonic()
                first_request = history_deadline is None
                if first_request:
                    history_deadline = now + GITHUB_TIMEOUT
                try:
                    remaining = history_time_remaining(history_deadline, now)
                except Invalid as error:
                    if result.next_history_start is None:
                        result.next_history_start = task["id"]
                    if result.check_error is None:
                        result.check_error = error
                    continue
                try:
                    with retry_github_reads() if retry_scan_reads else nullcontext():
                        def confirms_delivery(closed):
                            if closed.get("revision") not in approved_heads:
                                return False
                            if closed["revision"] != revision:
                                self.check_landed_merge(tip, closed.get("merge_revision"), revision, run_git)
                            return True

                        closed_pulls = self.merged_pulls(base, self.source_details["owner"], self.delivery_head(task),
                                                         timeout=remaining)
                        if any(pr["base_id"] == repository_id and self.is_delivery_pull(pr) and confirms_delivery(pr)
                               for pr in closed_pulls):
                            result.merged.append(task)
                            continue
                        if (can_integrate or self.original_target) and (task["pull_pins"] or task["conflict_pull"]):
                            remaining = history_time_remaining(history_deadline, monotonic())
                            pinned = self.destination_pin(task, repository_id, timeout=remaining)
                            if pinned and pinned["number"] not in open_pulls:
                                # The open list alone cannot distinguish closure from a stale listing.
                                remaining = history_time_remaining(history_deadline, monotonic())
                                closed = self.closed_pull(pinned["number"], repository_id, timeout=remaining)
                                if closed is None:
                                    continue
                                if (closed.get("merged") is True and self.matches_legacy_original_pull(closed, pinned, base)
                                        and confirms_delivery(closed)):
                                    result.merged.append(task)
                                    continue
                                pinned = None
                        if legacy_head and pinned is None:
                            remaining = history_time_remaining(history_deadline, monotonic())
                            closed_pulls = self.merged_pulls(base, self.fork.upstream.details["owner"], legacy_head,
                                                             timeout=remaining)
                            if any(self.is_legacy_original_pull(pr) and pr["head"] == legacy_head and pr["base"] == base
                                   and confirms_delivery(pr) for pr in closed_pulls):
                                result.merged.append(task)
                                continue
                        creation = pr if not pinned else None
                        if pinned and pinned.get("single_commit"):
                            # Manual creation or overview recovery can precede the merge job.
                            # Preserve the pin on refresh, recheck it before automatic reuse.
                            opened = open_pulls[pinned["number"]]
                            if pinned["base"] == base and pinned["revision"] == opened["revision"] in approved_heads:
                                single_commit = True
                                if include_published:
                                    creation = opened
                        if can_integrate and creation and creation["revision"] in task["pr_commits"]:
                            # The POST response may have been lost. The open list omits
                            # the count, and a target rewind can expose extra commits.
                            remaining = history_time_remaining(history_deadline, monotonic())
                            opened = self.pinned_pull(task, creation, repository_id, timeout=remaining)
                            if opened["merged"] or opened.get("commits") != 1:
                                raise Invalid(f"Could not confirm exactly one commit on open PR #{creation['number']}.")
                            single_commit = True
                except MergePending:
                    raise
                except Invalid as error:
                    # This task's merge status is unknown. Keep checking the other tasks.
                    if result.check_error is None:
                        result.check_error = error
                    if not first_request and monotonic() >= history_deadline:
                        # Give a failed check that used the remaining budget one full-budget attempt.
                        result.next_history_start = task["id"]
                    continue
            if not can_integrate:
                continue
            push_destination = None
            if pinned:
                pr = open_pulls[pinned["number"]]
                if pr["base"] != base:
                    continue
                if pr not in candidates:
                    if not self.matches_legacy_original_pull(pr, pinned, base):
                        continue
                    push_destination = self.fork.upstream
                if pr["revision"] not in approved_heads:
                    if pinned["base"] != base:
                        continue
                    try:
                        if not self.can_update_pull(task, pinned, pr, push_destination, run_git):
                            continue
                    except MergePending:
                        raise
                    except Invalid as error:
                        if result.check_error is None:
                            result.check_error = error
                        continue
                    if pr["revision"] != pinned["revision"]:
                        pinned = self.pull_pin(base, {"number": pr["number"], "revision": pr["revision"]})
                        result.recovered_updates.append((task, pinned))
            else:
                if pr is None and legacy_head:
                    pr = next((legacy_original_pulls[legacy_head, sha] for sha in approved_heads
                               if (legacy_head, sha) in legacy_original_pulls), None)
                    if pr is not None:
                        push_destination = self.fork.upstream
                if pr is None and matching:
                    continue
            if push_destination is not None:
                source = pr["head"]
            pull = {"number": pr["number"], "revision": pr["revision"]} if pr else None
            conflicted = conflicts_only or has_conflicts(revision, common)
            repair_squash = False
            if pull and pull["revision"] in approved_heads:
                pending = (pinned is not None and "auto_update" in pinned and pinned["revision"] == pull["revision"]
                           and self.matches_pending_update(pinned, pr, base, approved_heads))
                if include_published and not conflicted and pull["revision"] != revision:
                    # The squash can have an older merge base than the reviewed revision.
                    try:
                        self.ensure_pr_commit(source, pull["revision"], push_destination, run_git)
                        conflicted = has_conflicts(pull["revision"])
                    except MergePending:
                        raise
                    except Invalid as error:
                        if result.check_error is None:
                            result.check_error = error
                        continue
                    if conflicted and pending and common == tip:
                        # Reapproval kept the same tree. Only the PR needs a merge commit.
                        repair_squash = True
                        conflicted = False
                # Git can publish a head before Zavod commits the corresponding pin.
                # An unchanged head is not confirmation of a pending squash repair.
                pin = self.pull_pin(base, pull)
                if single_commit:
                    pin["single_commit"] = True
                if not pending and pin not in task["pull_pins"]:
                    result.published_heads.append((task, pin))
            if conflicted and candidates and pull is None:
                # Confirm that the open PR actually points to a competing ref before
                # resolving without a PR. The PR listing can lag behind the Git ref.
                if remote_heads is None:
                    try:
                        with retry_github_reads() if retry_scan_reads else nullcontext():
                            remote_heads = self.remote_heads()
                    except MergePending:
                        raise
                    except Invalid as error:
                        remote_heads = {}
                        if result.check_error is None:
                            result.check_error = error
                if all(candidate["revision"] != remote_heads.get(source) for candidate in candidates):
                    continue
            if not include_published and not conflicted and pull is not None and pull["revision"] in approved_heads:
                continue
            entry = {key: task[key] for key in ("id", "title", "branch", "revision")}
            entry["branch"] = source
            if pull:
                entry["pull"] = pull
            if conflicted:
                result.conflicts.append(entry)
                if pull:
                    pin = self.pull_pin(base, pull)
                    update = {"head": source, "source_id": pr["source_id"]}
                    # A second conflict must not publish a manual repair still awaiting Update PR.
                    if pull["revision"] in approved_heads or (pinned and pinned.get("auto_update") == update):
                        pin["auto_update"] = update
                    result.conflict_pins[task["id"]] = pin
            else:
                result.ready.append(ReadyBranch(entry, tuple(common.splitlines()), push_destination, single_commit,
                                                repair_squash))
        if start_index:
            result.ready.sort(key=lambda ready: ready.entry["id"], reverse=True)
            result.conflicts.sort(key=lambda task: task["id"], reverse=True)

    def checkout_status(self, *, run_git=git):
        return {
            "connection": self.connection, "remote": self.remote, "remotes": self.remotes,
            "host": self.host, "source_project": self.source_project,
            "checkout_branch": run_git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD", absent_status=1),
            "dirty": bool(run_git(self.path, "--no-optional-locks", "status", "--porcelain",
                                  "--untracked-files=normal", "--ignore-submodules=none")),
        }

    def status(self, tasks, *, history_start=None, upstream_id=None, fork_identity=None, origin_confirmation=None):
        result = BranchStatus(next_history_start=history_start)
        destination_error = None
        try:
            self.configure_destination(upstream_id, fork_identity)
        except Invalid as error:
            if origin_confirmation is not None and discovery_timeout(self.discovery_failures.values()):
                raise Invalid(str(error)) from error
            destination_error = str(error)
        if origin_confirmation is not None and (destination_error or origin_confirmation != self.origin_confirmation):
            raise Invalid("The verified origin changed. Refresh before confirming merged tasks.")
        status = self.checkout_status() | {
            "project": self.project if destination_error is None else None,
            "base": None, "pulls": [], "branches": [], "conflicts": [],
        }
        if self.discovery_warning:
            status["discovery_warning"] = self.discovery_warning
            if destination_error is None and (timeout := discovery_timeout(self.discovery_failures.values())):
                status["discovery_warning"] += f" {timeout}"
        if destination_error is not None:
            status["destination_error"] = destination_error
            if self.can_reset_to_fork(upstream_id):
                status["can_reset_to_fork"] = True
            return status, result
        if self.fork:
            status["upstream_project"] = self.fork.upstream_project
        if self.origin_confirmation is not None:
            status["origin_confirmation"] = self.origin_confirmation
        try:
            self.check_destination()
        except Invalid as error:
            status["branch_error"] = str(error)
            return status, result
        try:
            status["base"] = self.integration_target(use_discovery=True)
        except Invalid as error:
            status["branch_error"] = str(error)
            if self.project and tasks:
                status["pull_error"] = str(error)
            return status, result
        try:
            pulls = []
            if self.project:
                try:
                    pulls, status["pulls"] = self.overview_pulls(tasks)
                except (Invalid, json.JSONDecodeError) as error:
                    status["pull_error"] = str(error)
            if "pull_error" in status:
                status["branch_error"] = "Open pull requests must be available to check approved branches."
            else:
                with ExitStack() as fetch_refs:
                    result = self.branch_status(
                        [task for task in tasks if task["state"] == "delivered"],
                        status["base"], pulls, fetch_refs, history_start=history_start)
                status["branches"] = [ready.entry for ready in result.ready]
                status["conflicts"] = result.conflicts
                if self.origin_confirmation is not None and origin_confirmation is None and result.merged:
                    # Keep this history window available for a confirmed refresh.
                    status["merge_confirmation_required"] = True
                    result.merged.clear()
                    result.next_history_start = history_start
                if result.check_error is not None:
                    status["branch_error"] = str(result.check_error)
        except Invalid as error:
            status["branch_error"] = str(error)
        return status, result

    def check_destination(self):
        if self.connection == "multiple":
            raise Invalid("Set an origin remote to choose among this checkout’s remotes.")
        if self.connection == "network" and not self.project:
            raise Invalid("Remote integration requires a GitHub remote with an owner and repository name.")

    def delivery_status(self, task, base, fetch_refs):
        self.check_destination()
        target = self.integration_target()
        if target != base:
            raise Invalid("The target branch changed. Refresh before continuing.")
        return self.check_delivery(task, base, fetch_refs)

    def auto_merge_target(self, destination):
        self.check_destination()
        if destination:
            pinned_project = destination["project"]
            pinned_host = pinned_project.split("/", 1)[0] if pinned_project else None
            if (self.host if self.project else None) != pinned_host:
                self.raise_if_destination_timed_out(pinned_project)
                raise Invalid("The repository destination changed since automatic merge started.")
        if self.project and destination and destination.get("repository_id") is None:
            raise Invalid("This automatic merge was queued without a GitHub repository ID. "
                          "Verify the destination in Repository Overview before continuing manually.")
        base = self.integration_target()
        repository_id = self.destination_details()["id"] if self.project else None
        if self.project:
            if type(repository_id) is not int or repository_id <= 0:
                raise Invalid("GitHub did not report a valid repository ID.")
            if destination and destination["repository_id"] != repository_id:
                self.raise_if_destination_timed_out(pinned_project)
                raise Invalid("The GitHub repository ID changed since automatic merge started.")
            source_id = self.source_details["id"]
            if destination and destination.get("publishing_id", source_id) != source_id:
                raise Invalid("The publishing repository changed since automatic merge started.")
        return base, repository_id

    def check_auto_merge_confirmation(self, *, origin_confirmation=None):
        if self.origin_confirmation is not None and origin_confirmation != self.origin_confirmation:
            raise Invalid("Confirm the verified origin in Repository Overview before merging manually.")

    def check_auto_merge_write(self, destination, *, origin_confirmation=None):
        with retry_github_reads():
            self.check_auto_merge_confirmation(origin_confirmation=origin_confirmation)
            base, _ = self.auto_merge_target(destination)
            if self.original_target:
                source = self.repository_details(project=self.source_project)
                if source["id"] != self.source_details["id"]:
                    raise Invalid("The publishing repository changed since automatic merge started.")
            if base != destination["base"]:
                raise Invalid("The default target branch changed since automatic merge started.")

    def auto_merge_status(self, task, destination, fetch_refs, *, run_git=git, check=None):
        with retry_github_reads():
            base, repository_id = self.auto_merge_target(destination)
            pinned = None
            if destination and destination["number"] is not None:
                # The PUT may already have landed. Confirm the pinned PR directly.
                pinned = self.pinned_pull(task, destination, repository_id)
                if pinned["merged"]:
                    if not pinned["merge_revision"]:
                        raise MergePending(f"GitHub has not reported the merge commit for PR #{pinned['number']}.")
                    if pinned["revision"] != task["revision"]:
                        tip = fetch_refs.enter_context(self.branch_tip(destination["base"], run_git=run_git))
                        self.check_landed_merge(tip, pinned["merge_revision"], task["revision"], run_git)
                    return destination["base"], BranchStatus(merged=[task], tip=pinned["merge_revision"],
                                                             repository_id=repository_id)
            self.check_auto_merge_confirmation()
            if destination and destination["base"] != base:
                raise Invalid("The default target branch changed since automatic merge started.")
            return base, self.check_delivery(
                task, base, fetch_refs, include_published=True, pinned_open=pinned, run_git=run_git, automatic=True,
                check=check)

    def check_delivery(self, task, base, fetch_refs, *, include_published=False, pinned_open=None, run_git=git,
                       automatic=False, check=None):
        pulls = [pinned_open] if pinned_open is not None else self.delivery_pulls([task])
        if automatic and pinned_open is None:
            # Reapproval starts a fresh merge turn. It must not create a replacement
            # PR or switch destinations for a repair already bound to an open PR.
            approved_heads = self.approved_heads(task)
            for pin in task["pull_pins"]:
                if "auto_update" in pin and not any(
                        self.matches_pending_update(pin, pull, base, approved_heads) for pull in pulls):
                    raise Invalid("The pull request changed since conflict resolution started.")
        result = self.branch_status([task], base, pulls, fetch_refs,
                                    include_published=include_published,
                                    check_history=pinned_open is None, run_git=run_git, automatic=automatic, check=check)
        if result.check_error is not None:
            raise result.check_error
        return result

    def conflict_target(self, task, base, fetch_refs):
        result = self.delivery_status(task, base, fetch_refs)
        if not result.conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return result.tip, result.conflicts[0].get("pull")

    def matches_pending_update(self, pin, pull, base, approved_heads):
        update = pin["auto_update"]
        return (pin["host"] == self.host and pin["repository_id"] == self.destination_details()["id"] == pull["base_id"]
                and pin["base"] == base == pull["base"] and pin["number"] == pull["number"]
                and pull["head"] == update["head"] and pull["source_id"] == update["source_id"]
                and (pull["revision"] == pin["revision"] or pull["revision"] in approved_heads))

    def periodic_pull_status(self, tasks, fetch_refs, *, run_git, check, history_start):
        self.check_auto_merge_confirmation()
        base, repository_id = self.auto_merge_target(None)
        pulls, _ = self.overview_pulls(tasks)
        by_number = {pull["number"]: pull for pull in pulls if pull["base"] == base}
        heads = {(pull["head"], pull["revision"]) for pull in by_number.values()}
        candidates = []
        pending = {}
        for task in tasks:
            approved_heads = self.approved_heads(task)
            pin = next((pin for pin in task["pull_pins"]
                        if pin["host"] == self.host and pin["repository_id"] == repository_id), None)
            if pin:
                pull = by_number.get(pin["number"])
                if not pull or pin["base"] != base:
                    continue
                if self.is_withdrawn_update(task, pin, pull):
                    # Recover the observed predecessor only. The old automatic
                    # update lease does not authorize pushing the redelivery.
                    candidates.append(task)
                    continue
                if "auto_update" in pin:
                    if not self.matches_pending_update(pin, pull, base, approved_heads):
                        continue
                    pending[task["id"]] = pin
                elif pull["revision"] not in approved_heads:
                    # A manually resolved branch still needs a manual update.
                    continue
            elif not any((head, sha) in heads for head in (self.delivery_head(task), task["legacy_publication_branch"])
                         for sha in approved_heads):
                continue
            candidates.append(task)
        status = self.branch_status(candidates, base, pulls, fetch_refs, history_start=history_start,
                                    include_published=True, run_git=run_git, automatic=True, check=check)
        return base, status, pending

    def conflicts_after_merge(self, tasks, base, merged_revision, fetch_refs, *, run_git=git, automatic=False, check=None,
                              destination=None):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        with retry_github_reads() if automatic and self.project else nullcontext():
            if destination is None:
                target = self.integration_target()
            else:
                self.check_auto_merge_confirmation()
                target, _ = self.auto_merge_target(destination)
            if target != base:
                return BranchStatus()
            pin_errors = {}
            pulls = self.delivery_pulls(tasks, pin_errors=pin_errors)
            return self.branch_status(
                tasks, base, pulls, fetch_refs, merged_revision=merged_revision,
                run_git=run_git, automatic=automatic, check=check, pin_errors=pin_errors)

    def integrate(self, command, task, base, *, expected_pull=None, reserve_publication_branch, remember_pr_commit,
                  remember_creation=None):
        if (command in ("create-pr", "update-pr")) != bool(self.project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        with ExitStack() as fetch_refs:
            status = self.delivery_status(task, base, fetch_refs)
            if not status.ready:
                raise Invalid("This branch is no longer ready. Refresh to see the current branches and PRs.")
            ready = status.ready[0]
            pull = ready.entry.get("pull")
            fork_tip = status.tip if not self.original_target else None
            if command == "update-pr":
                if not pull or pull != expected_pull:
                    raise Invalid("The pull request changed. Refresh before updating it.")
                revision = self.pr_revision(task, ready, status.tip, remember_pr_commit)
                self.update_pull(revision, ready, status.tip)
                return {"number": pull["number"], "pull_revision": revision}
            if self.project:
                if pull:
                    raise Invalid("This branch already has an open pull request. Refresh before updating it.")
                revision = self.pr_revision(task, ready, status.tip, remember_pr_commit)
                result = self.create_pr(task, base, revision, reserve_publication_branch, fork_tip,
                                        remember_creation=remember_creation)
                return {**result, "pull_revision": revision}
        return self.merge_branch(task, base)

    def ensure_pr_commit(self, branch, revision, source, run_git):
        if run_git(self.path, "rev-parse", "--verify", "--quiet", revision + "^{commit}", absent_status=1):
            return
        remote, url = (source.name, source.url) if source else (self.remote, self.remote_url)
        with self.fetch_tip(remote, url, branch) as fetched:
            if fetched != revision:
                raise Invalid("The pull request changed. Refresh before continuing.")

    def pr_revision(self, task, ready, tip, remember_pr_commit, *, run_git=git):
        revision = task["revision"]
        pull = ready.entry.get("pull")
        parents = []
        if pull:
            previous = pull["revision"]
            reviewed = task["pr_commits"].get(previous, previous)
            if reviewed == previous:
                return revision
            self.ensure_pr_commit(ready.entry["branch"], previous, ready.push_destination, run_git)
            if reviewed == revision and not ready.repair_squash:
                self.check_pr_merge_tree(tip, previous, revision, run_git, merge_bases=ready.merge_bases)
                return previous
            # Keep updates fast-forward even though the original PR commit is
            # outside the reviewed history. Include the resolved target as well.
            parents.extend(("-p", previous))
        elif run_git(self.path, "rev-list", "--max-count=2", f"{tip}..{revision}") == revision:
            # Remember unsquashed creation attempts too, so recovery verifies
            # their count without imposing it on pre-existing PRs or updates.
            remember_pr_commit(task, revision)
            return revision

        if len(ready.merge_bases) == 1:
            # The merge base preserves the reviewed diff when the target advanced.
            parents.extend(("-p", ready.merge_bases[0]))
            tree = revision + "^{tree}"
        else:
            # In a criss-cross history Git combines the best bases. Picking any
            # one can lose deletions, so publish the clean merge on the fetched tip.
            # A local driver can resolve files differently from GitHub. Its
            # output must not become part of the published tree without review.
            if self.has_merge_driver(self.path, run_git):
                raise Invalid("Cannot squash multiple merge bases with custom merge drivers configured.")
            with self.pr_merge_git(tip, run_git) as merge_git:
                tree = merge_git("merge-tree", "--write-tree", "--no-messages", tip, revision)
            parents.extend(("-p", tip))

        # Reuse the reviewed metadata so retries produce the same object ID.
        metadata = run_git(self.path, "show", "-s", "--no-show-signature",
                           "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI", revision).split("\0")
        env = dict(zip(("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
                        "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE"), metadata, strict=True))
        commit = run_git(self.path, "commit-tree", tree, *parents, "-m", task["title"], env=env)
        # A push or PR creation can succeed without returning a response.
        remember_pr_commit(task, commit)
        return commit

    def published_ancestor_merged(self, tip, published, reviewed, run_git):
        # A direct Git merge can land the PR without a GitHub history entry.
        # Unmerged publication objects may have been pruned from the checkout.
        if not run_git(self.path, "rev-parse", "--verify", "--quiet", published + "^{commit}", absent_status=1):
            return False
        if run_git(self.path, "merge-base", "--is-ancestor", published, tip, absent_status=1) is None:
            return False
        # Find where the target first contained this head, including a fast-forward.
        # Later target commits may legitimately change the reviewed files again.
        path = run_git(self.path, "rev-list", "--first-parent", "--reverse", f"--ancestry-path={published}",
                       tip, "--not", published + "^@")
        self.check_landed_merge(tip, path.partition("\n")[0], reviewed, run_git)
        return True

    def check_landed_merge(self, tip, landed, reviewed, run_git):
        if (not landed or not re.fullmatch(r"[a-f0-9]{40}([a-f0-9]{24})?", landed)
                or run_git(self.path, "merge-base", "--is-ancestor", landed, tip, absent_status=1) is None):
            raise Invalid("Could not confirm the PR merge commit on the target branch. Refresh before continuing.")
        # The first parent is the actual target at integration, even if it moved
        # after the PR was checked. Merging the landed commit into it is a fast-forward.
        self.check_pr_merge_tree(landed + "^1", landed, reviewed, run_git)

    def check_pr_merge_tree(self, tip, published, reviewed, run_git, *, merge_bases=None):
        # A target advance can change the reviewed merge base without changing
        # the PR's commit count. Equal three-way inputs still give the same merge.
        if merge_bases is None:
            merge_bases = run_git(self.path, "merge-base", "--all", tip, reviewed).splitlines()
        if len(merge_bases) == 1:
            common = run_git(self.path, "merge-base", "--all", tip, published, absent_status=1)
            if common == merge_bases[0]:
                trees = run_git(self.path, "rev-parse", published + "^{tree}", reviewed + "^{tree}")
                published_tree, reviewed_tree = trees.splitlines()
                if published_tree == reviewed_tree:
                    return
        with self.pr_merge_git(tip, run_git) as merge_git:
            merge_tree = partial(merge_git, "merge-tree", "--write-tree", "--no-messages", tip, absent_status=1)
            expected = merge_tree(reviewed)
            if not expected or merge_tree(published) != expected:
                raise Invalid("The PR merge does not match the reviewed revision. Check the target before continuing.")

    @contextmanager
    def pr_merge_git(self, tip, run_git):
        # Even built-in merge rules can come from .git/info/attributes. Share
        # only objects and use the fetched target's attributes for hosted merges.
        env = dict.fromkeys(run_git(self.path, "rev-parse", "--local-env-vars").splitlines())
        env.update(SCRATCH_CONFIG_ENV)
        env.update(GIT_ATTR_SOURCE=None, GIT_ATTR_NOSYSTEM="1")
        with tempfile.TemporaryDirectory(prefix="zavod-pr-") as directory:
            scratch = Path(directory)
            modules = run_git(self.path, "rev-parse", "--verify", "--quiet", tip + ":.gitmodules", absent_status=1)
            configured_paths = modules and run_git(self.path, "config", "--local", "--bool", "--get",
                                                   "extensions.submodulePathConfig", absent_status=1) == "true"
            options = ("-c", "init.defaultSubmodulePathConfig=true") if configured_paths else ()
            object_format = run_git(self.path, "rev-parse", "--show-object-format")
            run_git(scratch, *options, "init", "--template=", f"--object-format={object_format}", env=env)
            objects = run_git(self.path, "rev-parse", "--path-format=absolute", "--git-path", "objects")
            merge_env = dict(env, GIT_OBJECT_DIRECTORY=objects)
            merge_git = partial(run_git, scratch, "-c", f"core.attributesFile={os.devnull}", env=merge_env)
            if not modules and supports_tree_attributes(self.path, run_git):
                merge_env["GIT_ATTR_SOURCE"] = tip
            else:
                # Older merge-tree reads attributes from the worktree, not the index.
                info = scratch / ".git/info"
                info.mkdir(exist_ok=True)
                (info / "sparse-checkout").write_text(".gitattributes\n/.gitmodules\n")
                merge_git("-c", "core.sparseCheckout=true", "read-tree", "--reset", "-u", tip)
            if modules:
                # Git needs the fetched submodule history to compare divergent gitlinks.
                clone = partial(run_git, scratch, "clone", "--quiet", "--shared", "--mirror", "--template=", "--",
                                env=dict(env, GIT_ALLOW_PROTOCOL="file"))
                mirror_submodules(self.path, scratch, run_git, merge_git, clone, configured_paths=configured_paths)
            yield merge_git

    def update_pull(self, revision, ready, base_tip, *, publish=nullcontext, automatic=False):
        published_tip = base_tip if not self.original_target or ready.push_destination is not None else None
        self.push_revision(ready.entry["branch"], revision, previous_revision=ready.entry["pull"]["revision"],
                           published_tip=published_tip, destination=ready.push_destination, publish=publish,
                           automatic=automatic)

    @contextmanager
    def local_target(self, base, *, run_git, check=None, probe=False, control=None):
        timeout = 0 if self.defer_if_busy else LOCAL_GIT_TIMEOUT
        with local_target_lock(self.path, run_git, check, timeout=timeout) as (directory, lock_fd):
            recover_target(self.path, directory, check, lock_fd, defer_if_busy=self.defer_if_busy)
            with locked_local_target(self.path, base, run_git, directory, lock_fd,
                                     probe=probe, control=control) as target:
                yield target

    def target_checkout(self, base):
        return target_checkout(self.path, base, git)

    def remote_heads(self, *, run_git=None, push_url=None):
        if not self.project:
            return {}
        if run_git is not None:
            # Submission only uses this probe for naming hints and checks again at publication.
            refs = run_git(self.path, "ls-remote", "--heads", "--", self.remote, preserve_output=True)
        else:
            refs = git_at_verified_url(self.path, self.remote, push_url or self.push_url(), "ls-remote", "--heads",
                                       preserve_output=True)
        return {ref.removeprefix(BRANCH_REF_PREFIX): revision
                for revision, ref in (line.split("\t", 1) for line in refs.split("\n") if line)}

    def merge_branch(self, task, base, *, run_git=None, publish=nullcontext, automatic=False, control=None):
        control = Control() if control is None else control
        run_git = run_git or (guarded_local_git(control) if automatic else git)
        target_git = run_git if automatic else guarded_local_git(control)
        check = control.check if automatic else None
        with self.local_target(base, run_git=target_git, check=check, control=control) as (checkout, _):
            return self.merge_in_checkout(checkout, task, base, run_git=run_git, publish=publish, automatic=automatic,
                                          control=control)

    def merge_in_checkout(self, checkout, task, base, *, run_git, publish, automatic, control):
        revision = task["revision"]
        head, untracked = check_merge_checkout(checkout, base, run_git=run_git)
        message = f"Merge {task['branch']}"
        options = ("--ff", "-m", message)
        hook_error = None
        if not automatic and not untracked:
            run_git(checkout, "merge", *options, *MERGE_OPTIONS, "--commit", "--", revision)
        else:
            if not automatic:
                # Checkout filters can block while holding the journal's lock.
                run_git = guarded_local_git(control, run_git=run_git)
            verify = run_git(checkout, "config", "--bool", "--get", "merge.verifySignatures", absent_status=1)
            divergent = run_git(checkout, "merge-base", "--is-ancestor", head, revision, absent_status=1) is None
            # With ignored files present, check the tree actually produced by
            # Git under the target's merge strategy before touching the checkout.
            if divergent or verify == "true" or self.has_merge_options(checkout, base, run_git):
                revision = prepare_local_merge(checkout, base, head, revision, options, run_git)
            with publish() as check:
                publish_checkout(checkout, base, head, revision, message, check, run_git,
                                 defer_if_busy=self.defer_if_busy)
            # Notification runs after the ref, index and worktree agree. A stopped
            # notification leaves a landed revision that the next turn can confirm.
            try:
                run_worktree_hook(checkout, run_git, control, "post-merge", "0")
            except Invalid as error:
                hook_error = str(error)
        tip = git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}", absent_status=1)
        if not tip or git(checkout, "merge-base", "--is-ancestor", task["revision"], tip, absent_status=1) is None:
            raise Invalid(f"Git completed the merge. The approved revision is missing from local {base}. Refresh the repository.")
        return {"revision": tip, "hook_error": hook_error} if hook_error else {"revision": tip}

    def can_enable_auto_merge(self, task, revision):
        # Synthetic squashes require a fresh merge-tree check whenever the target moves.
        return task["auto_merge"] and revision == task["revision"] and self.destination_details().get("allow_auto_merge")

    def create_pr(self, task, base, revision, reserve_publication_branch, fork_tip, *, publish=nullcontext, automatic=False,
                  remember_creation=None):
        original = self.original_target
        prefix = self.upstream_head_prefix() if original else ""
        head = self.delivery_head(task)
        push_url = self.push_url()
        with retry_github_reads() if automatic else nullcontext():
            remote = self.remote_heads(push_url=push_url)
        parts = head.split("/")
        previous_revision = remote.get(head, "")
        feature_too_long = len(parts[-1].encode()) > BRANCH_FEATURE_BYTES
        overlaps = any(branch_paths_conflict(parts, name.split("/")) for name, tip in remote.items()
                       if name != head or tip != revision)
        if overlaps or (feature_too_long and previous_revision != revision):
            if prefix and any(branch_paths_conflict(prefix.rstrip("/").split("/"), name.split("/"))
                              for name in remote if not name.startswith(prefix)):
                raise Invalid("An existing branch blocks the Original pull request branch namespace on the fork.")
            occupied = {name.removeprefix(prefix) for name in remote if name.startswith(prefix)}
            # Keep the observed old ref for Overview even if publishing the new ref fails.
            previous_publications = []
            if previous_revision:
                previous_publications.append(dict(host=self.host, repository_id=self.destination_details()["id"],
                                                  source_id=self.source_details["id"], head=head, revision=previous_revision))
            # The publishing repository reports its Original even when fork discovery skips a sole remote.
            upstream_id = (self.source_details.get("source") or {}).get("id")
            if not original and upstream_id and head != task["legacy_publication_branch"]:
                # The Fork ref's SHA says nothing about a direct Original PR. Overview checks the PR's SHA.
                previous_publications.append(dict(host=self.host, repository_id=upstream_id, source_id=upstream_id,
                                                  head=head, revision=None))
            branch = reserve_publication_branch(task, occupied, self.publication_target, prefix,
                                                previous_publications=previous_publications)
            head = prefix + branch
            previous_revision = ""
        # A new ref must still be absent, or already at the approved revision on retry.
        if not automatic or previous_revision != revision:
            self.push_revision(head, revision, previous_revision=previous_revision, published_tip=fork_tip,
                               push_url=push_url, publish=publish, automatic=automatic)
        pull_head = head
        head_repo = []
        if original:
            pull_head = f"{self.source_details['owner']}:{head}"
            head_repo = ["-f", f"head_repo={self.source_details['name']}"]
        if remember_creation is not None and not self.can_enable_auto_merge(task, revision):
            remember_creation = None
        # GitHub resolves both branch names at creation. A target rewind can
        # expose extra commits even when the head still matches the pushed SHA.
        confirmed = (f'select(.head.sha == "{revision}" and .head.ref == {json.dumps(head)} '
                     f'and .head.repo.id == {self.source_details["id"]} and .base.ref == {json.dumps(base)} '
                     f'and .base.repo.id == {self.destination_details()["id"]} and .commits == 1) | .number')
        try:
            with publish():
                if remember_creation is not None:
                    remember_creation(head)
                number = self.github("/pulls", "--method", "POST", "--include", "-f", f"base={base}", "-f", f"head={pull_head}",
                                     *head_repo, "-f", f"title={task['title']}", "-f", f"body={task['description']}",
                                     "--jq", confirmed)
            result = {"number": int(number)} if number else None
        except GitHubError as error:
            if remember_creation is not None and not error.is_ambiguous():
                remember_creation(None)
            retry_at = error.rate_limit_retry_at()
            if automatic and (retry_at is not None or error.is_ambiguous()):
                raise MergePending(f"GitHub did not confirm pull request creation. {error}", retry_at=retry_at) from error
            raise
        except (GitHubTimeout, ValueError) as error:
            if automatic:
                raise MergePending(f"Could not confirm pull request publication. {error}") from error
            raise
        if result is None:
            raise Invalid("The created pull request has a different head, target or commit count. Refresh before continuing.")
        if head != prefix + task["branch"]:
            result["branch"] = head
        return result

    def push_url(self, *, destination=None):
        remote, project = (destination.name, destination.project) if destination else (self.remote, self.source_project)
        push_urls = git(self.path, "remote", "get-url", "--push", "--all", "--", remote).splitlines()
        if len(push_urls) != 1:
            raise Invalid("Configure one push destination for this remote.")
        _, host, path = remote_location(push_urls[0])
        if (hosted_project(host, path) or "").casefold() != project.casefold():
            raise Invalid("The fetch and push destinations must identify the same GitHub repository.")
        return push_urls[0]

    def push_revision(self, branch, revision, *, previous_revision, published_tip, push_url=None, destination=None,
                      publish=nullcontext, automatic=False):
        ref = BRANCH_REF_PREFIX + branch
        recurse = git(self.path, "config", "--get", "push.recurseSubmodules", absent_status=1)
        if recurse is None:
            recursive_default = git(self.path, "config", "--bool", "--get", "submodule.recurse", absent_status=1)
            recurse = "on-demand" if recursive_default == "true" else "no"
        if recurse in ("on-demand", "only"):
            # Keep the availability check, but scope publishing to the verified superproject endpoint.
            recurse = "check"
        # Callers verify ancestry. The lease also rejects any concurrent change to the ref.
        options = ["--no-follow-tags", f"--recurse-submodules={recurse}", f"--force-with-lease={ref}:{previous_revision}"]
        push_url = push_url or self.push_url(destination=destination)
        remote = destination.name if destination else self.remote
        with ExitStack() as fetch_refs, retry_github_reads() if automatic else nullcontext():
            if automatic and previous_revision:
                remote_head = git_at_verified_url(self.path, remote, push_url, "ls-remote", "--refs", refspec=ref)
                if remote_head == f"{revision}\t{ref}":
                    raise MergePending("Waiting for GitHub to report the updated pull request head.")
            published_tips = ()
            if recurse == "check":
                if published_tip is None:
                    # Original PRs fetch the original for readiness, but only the fork's
                    # history counts as already published to the push destination.
                    published_tip = fetch_refs.enter_context(self.fetch_tip(
                        self.remote, self.remote_url, self.source_details["base"], superproject_only=True))
                published_tips = (published_tip,)
                if previous_revision:
                    published_tips += (previous_revision,)
            try:
                with publish():
                    git_at_verified_url(self.path, remote, push_url, "push", *options, refspec=f"{revision}:{ref}",
                                        published_tips=published_tips)
            except GitRemoteTimeout as error:
                if automatic:
                    raise MergePending(f"Git did not confirm the pushed revision. {error}") from error
                raise

    def sync_fork(self, project, upstream_project, upstream_id, fork_identity):
        self.configure_destination(upstream_id, fork_identity)
        self.check_fork(project)
        if upstream_project != self.fork.upstream_project:
            raise Invalid("The original repository changed. Refresh before syncing the fork.")
        self.select_upstream()
        upstream_base = self.integration_target()
        base = self.source_details["base"]
        # Discovery verified the repositories behind these URLs. A remote name can be repointed at any time.
        with (
            self.fetch_tip(self.fork.upstream.name, self.fork.upstream.url, upstream_base, superproject_only=True) as source_tip,
            self.fetch_tip(self.remote, self.remote_url, base, superproject_only=True) as fork_tip,
        ):
            common = git(self.path, "merge-base", fork_tip, source_tip, absent_status=1)
            if common == source_tip:
                return {"base": base, "updated": False}
            if common != fork_tip:
                raise Invalid(f"The fork's {base} branch has diverged from {upstream_base}. Sync requires a fast-forward.")
            self.push_revision(base, source_tip, previous_revision=fork_tip, published_tip=fork_tip)
        return {"base": base, "updated": True}

    def branch_merge_methods(self, base, methods):
        rows = self.github(f"/rules/branches/{quote(base, safe='')}?per_page=100", "--paginate", "--include",
                           "--jq", ".[] | {type, parameters} | @json")
        allowed = set(methods)
        # All applicable repository and organization rulesets are enforced together.
        for rule in map(json.loads, rows.splitlines()):
            if rule["type"] == "merge_queue":
                raise Invalid(f"GitHub requires a merge queue for {base}. Add the pull request to the queue in GitHub.")
            if rule["type"] == "required_linear_history":
                allowed.discard("merge")
            elif rule["type"] == "pull_request":
                configured = (rule.get("parameters") or {}).get("allowed_merge_methods")
                if configured is not None:
                    allowed.intersection_update(configured)
        return [method for method in methods if method in allowed]

    def can_rebase_pull(self, node_id, base, revision):
        query = "query($id: ID!) { node(id: $id) { ... on PullRequest { baseRefName headRefOid canBeRebased } } }"
        result = json.loads(self.github_api("graphql", "--include", "-f", f"query={query}",
                                            "-f", f"id={node_id}", "--jq", ".data.node"))
        if not result or result["baseRefName"] != base or result["headRefOid"] != revision:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        return result["canBeRebased"]

    def matches_publication(self, task, pull, *, require_pin_base):
        destination = pull["base_id"]
        details = self.destination_details()
        if details and destination != details["id"]:
            return False
        if not self.is_delivery_pull(pull) and not self.is_legacy_original_pull(pull):
            return False

        # A pin selects the PR for updates. Other publications of the same
        # reviewed change remain identifiable even after that pin is replaced.
        source = self.source_details["id"] if self.original_target else destination
        key = (pull["source_id"], pull["head"])
        for head, revision, _ in self.publication_heads(task, destination, source):
            if key == head and (revision is None or revision == pull["revision"]):
                return True

        # A direct Original pin cannot identify an unprefixed branch on the fork.
        if self.original_target and pull["source_id"] == source and not pull["head"].startswith(self.upstream_head_prefix()):
            return False
        try:
            pin = self.destination_pin(task, destination, timeout=GITHUB_TIMEOUT)
        except PullDestinationMismatch:
            return False
        return (pin is not None and pin["number"] == pull["number"]
                and (not require_pin_base or pin["base"] == pull["base"]))

    def pull_deliveries(self, pull, tasks):
        legacy = self.is_legacy_original_pull(pull)
        deliveries = []
        revision = pull["revision"]
        for task in tasks:
            if revision != task["revision"] and task["pr_commits"].get(revision) != task["revision"]:
                continue
            if not self.matches_publication(task, pull, require_pin_base=True):
                continue
            if revision != task["revision"]:
                self.ensure_pr_commit(pull["head"], revision, self.fork.upstream if legacy else None, git)
                with self.branch_tip(pull["base"]) as tip:
                    if tip != pull.get("base_revision"):
                        raise Invalid("The pull request target changed. Refresh before merging.")
                    self.check_pr_merge_tree(tip, revision, task["revision"], git)
            deliveries.append((task["branch"], task["revision"]))
        return deliveries

    def prepare_pull_merge(self, number, base, revision, *, expected_branch=None, repository_id=None, source_id=None,
                           automatic=False, single_commit=False, verified_tip=None, deliveries=(), enable_only=False):
        if not self.project:
            raise Invalid("Choose a GitHub repository before merging a pull request.")
        endpoint = f"/pulls/{number}"
        # A linear method also works when classic branch protection requires linear history
        # and the GitHub token cannot read the protection settings.
        preference = ("squash", "rebase", "merge") if automatic else ("merge", "squash", "rebase")
        options = ("--include",) if automatic else ()
        with retry_github_reads() if automatic else nullcontext():
            settings = json.loads(self.github("", *options, "--jq", "{base:.default_branch, merge:.allow_merge_commit, "
                                             "squash:.allow_squash_merge, rebase:.allow_rebase_merge}"))
            if automatic and settings["base"] != base:
                raise Invalid("The default branch changed since automatic merge started.")
            methods = [method for method in preference if settings.get(method) is True]
            if not methods:
                raise Invalid("GitHub did not report an enabled merge method for this repository.")
            if automatic:
                methods = self.branch_merge_methods(base, methods)
                if not methods:
                    raise Invalid(f"No repository-enabled merge method is allowed by the GitHub rules for {base}.")
            pull = json.loads(self.github(endpoint, *options, "--jq",
                                         "{node_id,state,draft,base:.base.ref,head:.head.ref,source_id:.head.repo.id,"
                                         "base_id:.base.repo.id,base_revision:.base.sha,revision:.head.sha,"
                                         "mergeable,commits,auto_merge,merged}"))
        if automatic and pull.get("merged") is True:
            # The next pinned read verifies the publication and obtains the landed commit for the conflict scan.
            raise MergePending(f"Confirming GitHub's merge of PR #{number}.")
        if pull["state"] != "open" or pull["draft"]:
            raise Invalid("Choose an open pull request that is ready for review.")
        if not revision or pull["revision"] != revision or pull["base"] != base:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        if automatic or expected_branch is not None:
            source_matches = pull["source_id"] == source_id if source_id is not None else same_repository(pull)
            if pull["head"] != expected_branch or not source_matches:
                raise Invalid("The pull request does not match the approved task branch.")
        if repository_id is not None and pull["base_id"] != repository_id:
            raise Invalid("The pull request belongs to a different GitHub repository.")
        if single_commit and pull.get("commits") != 1:
            raise Invalid(f"PR #{number} must contain exactly one commit before automatic merge.")
        if verified_tip is not None and pull.get("base_revision") != verified_tip:
            raise MergePending(f"The target of PR #{number} moved. Rechecking the published merge.")
        if pull["mergeable"] is False:
            raise Invalid("The pull request has merge conflicts.")
        pull["number"] = number
        merged = []
        if deliveries and base == settings["base"]:
            merged = self.pull_deliveries(pull, deliveries)
        if automatic and not enable_only:
            if pull.get("auto_merge"):
                raise MergePending(f"Waiting for GitHub to auto-merge PR #{number}.")
            if pull["mergeable"] is None:
                raise MergePending(f"GitHub is still calculating mergeability for PR #{number}.")
        if automatic and methods[0] == "rebase":
            # A clean final tree does not imply every intermediate commit can be replayed.
            with retry_github_reads():
                if not self.can_rebase_pull(pull["node_id"], base, revision):
                    methods.remove("rebase")
            if not methods:
                raise MergePending(f"GitHub cannot rebase PR #{number}, and {base} allows no other enabled merge method.")
        return pull, methods[0], merged

    def enable_pull_auto_merge(self, pin, head, *, publish):
        number, base, revision = pin["number"], pin["base"], pin["revision"]
        pull, method, _ = self.prepare_pull_merge(
            number, base, revision, expected_branch=head, repository_id=pin["repository_id"],
            source_id=self.source_details["id"], automatic=True, single_commit=True, enable_only=True)
        query = """mutation($id: ID!, $head: GitObjectID!, $method: PullRequestMergeMethod!) {
            enablePullRequestAutoMerge(input: {pullRequestId: $id, expectedHeadOid: $head, mergeMethod: $method}) {
                pullRequest { id baseRefName headRefOid autoMergeRequest { mergeMethod } }
            }
        }"""
        try:
            with publish():
                if pull.get("auto_merge"):
                    return
                result = json.loads(self.github_api(
                    "graphql", "--include", "-f", f"query={query}", "-f", f"id={pull['node_id']}",
                    "-f", f"head={revision}", "-f", f"method={method.upper()}",
                    "--jq", ".data.enablePullRequestAutoMerge.pullRequest"))
        except (GitHubError, GitHubTimeout, json.JSONDecodeError) as error:
            # Re-read the pinned PR before falling back to the existing merge flow.
            retry_at = error.rate_limit_retry_at() if isinstance(error, GitHubError) else None
            raise MergePending(f"GitHub did not confirm auto-merge for PR #{number}. {error}", retry_at=retry_at) from error
        if (not isinstance(result, dict) or result.get("id") != pull["node_id"] or result.get("baseRefName") != base
                or result.get("headRefOid") != revision or not result.get("autoMergeRequest")):
            raise MergePending(f"GitHub did not confirm auto-merge for the approved head and target of PR #{number}. "
                               "Auto-merge may already be active. Check the PR on GitHub before retrying.")

    def check_withdrawn_pull(self, pull, withdrawn):
        revision = pull["revision"]
        for task in withdrawn:
            reviewed = task["pr_commits"].get(revision, revision)
            if task["state"] in ("delivered", "merged") and reviewed == task["revision"]:
                continue
            # Withdrawal also protects release PRs and retargeted pins.
            if reviewed in task["rework_revisions"] and self.matches_publication(task, pull, require_pin_base=False):
                raise Invalid("This pull request contains a withdrawn delivery. Review the redelivery and update the PR.")

    def merge_pull(self, number, base, revision, *, expected_branch=None, repository_id=None, source_id=None,
                   publish=nullcontext, automatic=False, single_commit=False, verified_tip=None, deliveries=(),
                   withdrawn=()):
        pull, method, merged = self.prepare_pull_merge(
            number, base, revision, expected_branch=expected_branch, repository_id=repository_id, source_id=source_id,
            automatic=automatic, single_commit=single_commit, verified_tip=verified_tip, deliveries=deliveries)
        if withdrawn:
            self.check_withdrawn_pull(pull, withdrawn)
        endpoint = f"/pulls/{number}"
        # GitHub enforces the head SHA but has no conditional merge parameter for the base ref.
        unverified = f"GitHub reported merging PR #{number}. Unable to verify its target."
        try:
            with publish():
                result = json.loads(self.github(f"{endpoint}/merge", "--method", "PUT", "--include",
                                               "-f", f"sha={revision}", "-f", f"merge_method={method}"))
        except GitHubError as error:
            if automatic and (retry_at := error.rate_limit_retry_at()) is not None:
                raise MergePending(f"GitHub rate-limited the merge of PR #{number}. {error}", retry_at=retry_at) from error
            if automatic and error.status == HTTPStatus.METHOD_NOT_ALLOWED:
                raise MergePending(f"GitHub is blocking the merge of PR #{number}. {error}") from error
            if automatic and error.is_ambiguous():
                raise MergePending(f"GitHub did not confirm the merge of PR #{number}. {error}") from error
            raise
        except (GitHubTimeout, json.JSONDecodeError) as error:
            if automatic:
                raise MergePending(f"GitHub did not confirm the merge of PR #{number}. {error}") from error
            raise
        if result.get("merged") is not True:
            error_type = MergePending if automatic and result.get("merged") is False else Invalid
            raise error_type(result.get("message") or "GitHub did not merge the pull request.")

        options = ("--include",) if automatic else ()
        try:
            landed = json.loads(self.github(endpoint, *options, "--jq",
                                            "{merged,base:.base.ref,base_id:.base.repo.id,revision:.head.sha}"))
        except (Invalid, json.JSONDecodeError) as error:
            if isinstance(error, GitHubTimeout):
                unverified += f" {error}"
            else:
                unverified += " Refresh the repository."
            if automatic:
                retry_at = error.rate_limit_retry_at() if isinstance(error, GitHubError) else None
                raise MergePending(unverified, retry_at=retry_at) from error
            raise Invalid(unverified) from error
        if landed.get("merged") is not True or landed.get("revision") != revision or not landed.get("base"):
            raise Invalid(unverified + " Refresh the repository.")
        if repository_id is not None and landed.get("base_id") != repository_id:
            raise Invalid(f"GitHub reported merging PR #{number} in a different repository.")
        if landed["base"] != base:
            raise Invalid(f"GitHub merged PR #{number} into {landed['base']}. The requested target was {base}.")

        for _, reviewed_revision in merged:
            if reviewed_revision == revision:
                continue
            with self.branch_tip(base) as tip:
                self.check_landed_merge(tip, result["sha"], reviewed_revision, git)
        return {"number": number, "revision": result["sha"]}, merged


@contextmanager
def verified_delivery_conflict(checkout, branch, revision, run_git, *, reconciliations=(), check=None,
                               reserve_reconciliation_ref=None, defer_if_busy=False):
    """Keep the reviewed branch and local main stable through the approval handoff."""
    main = "refs/heads/main"
    task_ref = BRANCH_REF_PREFIX + branch
    branch_moved_message = (f"Task branch {branch!r} no longer points to the reviewed revision {revision}. "
                            "Restore the reviewed tip before retrying approval.")

    def target_ref():
        # A branch such as main/topic also prevents main from existing. In that
        # case Git can lock the existing branch, but not the directory named main.
        entries = run_git(checkout, "for-each-ref", "--ignore-case", "--format=%(refname) %(objectname)",
                          main, main + "/**", preserve_output=True)
        candidates = [line.split(" ", 1) for line in entries.split("\n") if line]
        # A loose Main or Main/topic can also resolve under the requested name
        # on a case-insensitive filesystem, even shadowing a packed main.
        # Prefer the literal spelling when both resolve to the same commit.
        candidates.sort(key=lambda entry: not entry[0].startswith(main))
        for ref, tip in candidates:
            lookup = main + ref[len(main):]
            if run_git(checkout, "show-ref", "--verify", "--hash", lookup, absent_status=128) == tip:
                return ref, tip
        return main, ""

    is_ancestor = partial(run_git, checkout, "merge-base", "--is-ancestor", absent_status=1)
    target_lock = local_target_lock(checkout, run_git, check, timeout=0 if defer_if_busy else None)
    with target_lock as (directory, lock_fd), ExitStack() as verified:
        while True:
            ref, tip = target_ref()
            lookup = main + ref[len(main):]
            updates = ""
            if task_ref not in (ref, lookup):
                # Lock an absent main first. Locking a packed Main/topic can
                # create its directory on a case-insensitive filesystem.
                updates = f"verify {lookup} {tip}\n"
            elif tip != revision:
                # The task ref itself guards main. Git accepts just one verify.
                raise Invalid(branch_moved_message)
            updates += f"verify {task_ref} {revision}\n"
            conflict = None
            try:
                divergent = (lookup == main and tip and
                             is_ancestor(tip, revision) is None and is_ancestor(revision, tip) is None)
                if divergent:
                    recover_target(checkout, directory, check, lock_fd, defer_if_busy=defer_if_busy)
                    if run_git(checkout, "merge-base", tip, revision, absent_status=1) is None:
                        # Local integration requires a common base, even for disjoint trees.
                        conflict = tip
                    else:
                        base = ref.removeprefix(BRANCH_REF_PREFIX)
                        with locked_local_target(checkout, base, run_git, directory, lock_fd,
                                                 probe=True, delivery_tip=tip) as (target_checkout, _):
                            probe_git = partial(run_git, pass_fds=(lock_fd,))
                            if has_delivery_rebase_conflicts(target_checkout, revision, tip, probe_git, base=base,
                                                             reconciliations=reconciliations,
                                                             scratch_directory=directory / DELIVERY_SCRATCH):
                                conflict = tip
                if conflict is not None and reserve_reconciliation_ref is not None:
                    # Pin before preparing the verification transaction. Reftable
                    # can hold a repository-wide write lock until that transaction ends.
                    run_git(checkout, *PRIVATE_REF_UPDATE, "--no-deref", reserve_reconciliation_ref(), conflict,
                            pass_fds=(lock_fd,))
                # External Git writers do not take Zavod's publication lock.
                # Prepare a read-only Git transaction after the expensive replay.
                verified.enter_context(prepared_ref_transaction(
                    checkout, task_ref, PRIVATE_REF_UPDATE, updates, check, lock_fd, commit=False))
            except Invalid as error:
                if run_git(checkout, "show-ref", "--verify", "--hash", task_ref, absent_status=128) != revision:
                    raise Invalid(branch_moved_message) from error
                if target_ref() != (ref, tip):
                    continue
                raise
            break
        yield conflict


class UnrelatedOctopusParents(Exception):
    """Git's octopus strategy needs a common base with the parents merged so far."""


def has_delivery_rebase_conflicts(checkout, revision, target, run_git, *, base, reconciliations=(), scratch_directory=None):
    # Replay the commits without changing the branch or the revision that was reviewed.
    with isolated_merge_checkout(checkout, base, target, run_git, run_hooks=False,
                                 scratch_directory=scratch_directory) as (scratch, scratch_git):
        # Rebase creates unsigned temporary commits, including the parents of recreated merges.
        scratch_git = partial(scratch_git, "-c", "user.name=Zavod", "-c", "user.email=zavod@localhost",
                              "-c", "commit.gpgSign=false", "-c", "merge.verifySignatures=false",
                              "-c", "rerere.enabled=false")
        # Rebase can skip a patch cherry-picked onto main even after another
        # main commit supersedes it. The original tip must merge under main's strategy.
        if worktree_merge_conflicts(scratch_git, revision, "--allow-unrelated-histories"):
            return True
        scratch_git("reset", "--hard", "--no-recurse-submodules", target)
        scratch_git("clean", "-ffdx")
        is_ancestor = partial(scratch_git, "merge-base", "--is-ancestor", absent_status=1)

        def rebase(upstream, source, *, onto=None):
            amendments = delivery_merge_amendments(scratch_git, upstream, source, onto=onto or upstream)
            options = []
            if onto is not None:
                options.extend(("--onto", onto))
            env = None
            if amendments:
                record = scratch / ".git" / "zavod-rebase-amendments"
                record.write_text(json.dumps(amendments))
                # Git starts the editor in the checkout, which may contain a project module named json.
                editor = shlex.join((sys.executable, "-I", "-c", DELIVERY_SEQUENCE_EDITOR, str(record)))
                env = {"GIT_SEQUENCE_EDITOR": editor}
                options.extend(("--interactive", "--empty=drop"))
            scratch_git("-c", "rebase.updateRefs=false", "-c", "core.abbrev=no", "rebase",
                        "--merge", "--no-fork-point", "--no-autostash", "--no-autosquash",
                        "--no-gpg-sign", "--rebase-merges=rebase-cousins", *options, upstream, source, env=env)

        def replay(revision, reconciliations):
            for index, reconciliation in enumerate(reconciliations):
                base = reconciliation["merge_target"]
                resolved = reconciliation["result_revision"]
                if is_ancestor(resolved, revision) is None:
                    continue
                if is_ancestor(base, target) is None:
                    # Check both histories against main before reusing a resolution
                    # made against a different branch, such as a hosted PR target.
                    replay(reconciliation["revision"], reconciliations[index + 1:])
                    rebase(target, base)
                    base = scratch_git("merge-base", target, resolved, absent_status=1)
                # Preserve the reviewed resolution after its inputs have been checked.
                parents = ("-p", base) if base is not None else ()
                source = scratch_git("commit-tree", f"{resolved}^{{tree}}", *parents, "-m", "Resolved task changes")
                rebase(target, source)
                if resolved != revision:
                    rebased = scratch_git("rev-parse", "HEAD")
                    # The remaining range excludes both histories already in rebased.
                    upstream = scratch_git("commit-tree", f"{resolved}^{{tree}}", "-p", resolved, "-p", target,
                                           "-m", "Checked task and main history")
                    rebase(upstream, revision, onto=rebased)
                return
            rebase(target, revision)

        try:
            replay(revision, reconciliations)
        except UnrelatedOctopusParents:
            return True
        except Invalid as error:
            if stopped_rebase_conflicts(scratch, scratch_git):
                return True
            raise Invalid(f"Could not rebase the reviewed revision on local main. {error}") from error
    return False


def stopped_rebase_conflicts(scratch, scratch_git):
    if scratch_git("ls-files", "--unmerged"):
        return True
    metadata = scratch / ".git"
    sequencer = metadata / "rebase-merge"
    stopped = sequencer / "stopped-sha"
    if not stopped.is_file():
        return False
    revision = stopped.read_text().strip()
    # A stopped step with no unmerged entries can also mean a Git error. Check the
    # three-way merge of the actual rebased parents, or of the patch being picked.
    merge_head = metadata / "MERGE_HEAD"
    if merge_head.is_file():
        heads = merge_head.read_text().splitlines()
    else:
        # A refused octopus can roll back the index and leave no MERGE_HEAD.
        # Its saved instruction names the rebased parents, including rewritten labels.
        heads = stopped_octopus_heads(sequencer, revision, scratch_git)
    if not heads:
        _, *parents = scratch_git("rev-list", "--parents", "-1", revision).split()
        if len(parents) != 1:
            return False
        # A pick uses the original parent as its base regardless of HEAD's actual ancestry.
        current = scratch_git("commit-tree", "HEAD^{tree}", "-p", parents[0], "-m", "Rebase position")
        return merge_tree_conflicts(scratch_git, current, revision)
    if len(heads) == 1:
        return merge_tree_conflicts(scratch_git, "HEAD", heads[0])
    if len(heads) > 1:
        current = scratch_git("rev-parse", "HEAD")
        # git merge drops duplicate and subsumed parents before running the strategy.
        independent = scratch_git("merge-base", "--independent", current, *heads).splitlines()
        incoming = [head for head in dict.fromkeys(heads) if head != current and head in independent]
        if len(incoming) == 1:
            return merge_tree_conflicts(scratch_git, current, incoming[0])
        if len(incoming) > 1:
            run_octopus(scratch_git, current, incoming, ok_status=(0, 1, 2))
            return bool(scratch_git("ls-files", "--unmerged"))
    return False


def stopped_octopus_heads(sequencer, revision, scratch_git):
    done = sequencer / "done"
    if not done.is_file():
        return []
    steps = done.read_bytes().splitlines()
    if not steps:
        return []
    words = steps[-1].split()
    if len(words) < 4:
        return []
    command, option, original, *labels = words
    if command not in (b"merge", b"m") or option != b"-C" or original != revision.encode("ascii"):
        return []
    heads = []
    for token in labels:
        if token == b"#":
            break
        label = os.fsdecode(token)
        head = scratch_git("show-ref", "--verify", "--hash", f"refs/rewritten/{label}", absent_status=128)
        if head is None:
            head = scratch_git("rev-parse", "--verify", "--end-of-options", f"{label}^{{commit}}")
        heads.append(head)
    return heads


def merge_tree_conflicts(scratch_git, current, incoming):
    return scratch_git("merge-tree", "--write-tree", "--allow-unrelated-histories", current, incoming,
                       absent_status=1) is None


# Insert the original edits after Git recreates each merge, before any later
# commits or branch labels use its tree. Git can also reduce a merge to a no-op
# when its topic is already upstream.
DELIVERY_SEQUENCE_EDITOR = """\
import json
from pathlib import Path
import sys

amendments = json.loads(Path(sys.argv[1]).read_text())
todo = Path(sys.argv[2])
lines = []
for line in todo.read_bytes().splitlines(keepends=True):
    lines.append(line)
    words = line.split(maxsplit=3)
    if len(words) >= 3 and words[0] in (b'merge', b'm') and words[1] == b'-C':
        amendment = amendments.pop(words[2].decode('ascii'), None)
        if amendment:
            lines.append(f'pick {amendment}\\n'.encode('ascii'))
if amendments:
    sys.exit('Git omitted a merge whose edits must be replayed')
todo.write_bytes(b''.join(lines))
"""


def delivery_merge_amendments(scratch_git, upstream, source, *, onto):
    amendments = {}
    merges = scratch_git("rev-list", "--merges", "--format=%H %T %P", "--no-commit-header", source, f"^{upstream}")
    onto_tree = scratch_git("rev-parse", f"{onto}^{{tree}}") if merges else None
    for line in merges.splitlines():
        merge, reviewed_tree, *parents = line.split()
        if not scratch_git("rev-list", "-1", *parents, f"^{onto}"):
            if reviewed_tree == onto_tree:
                continue
            # The same parents can have different resolutions. Match their order and the
            # recorded tree, including when further commits have since advanced the target.
            resolutions = scratch_git("rev-list", "--merges", "--ancestry-path", "--format=%T %P",
                                      "--no-commit-header", onto, "--not", *parents)
            if " ".join([reviewed_tree, *parents]) in resolutions.splitlines():
                continue
        natural_tree = natural_merge_tree(scratch_git, parents[0], parents[1:])
        if natural_tree != reviewed_tree:
            baseline = scratch_git("commit-tree", natural_tree, "-m", "Automatically merged tree")
            amendments[merge] = scratch_git("commit-tree", reviewed_tree, "-p", baseline, "-m", "Recorded merge edits")
    return amendments


def natural_merge_tree(scratch_git, first_parent, other_parents):
    scratch_git("switch", "--quiet", "--detach", "--no-recurse-submodules", first_parent)
    if len(other_parents) == 1:
        # merge-tree also supplies the tree with conflict markers for merges
        # that needed a manual resolution.
        output = scratch_git("merge-tree", "--write-tree", "--no-messages", "--allow-unrelated-histories",
                             first_parent, other_parents[0], ok_status=(0, 1))
        return output.split("\n", 1)[0]

    # Invoke Git's octopus strategy directly. When an early parent conflicts,
    # git merge restores the index before returning status 2. The strategy
    # leaves the unmerged stages for the caller to distinguish from Git errors.
    result = run_octopus(scratch_git, first_parent, other_parents, absent_status=1)
    if result is None:
        if not scratch_git("ls-files", "--unmerged"):
            # The strategy also exits 1 without index stages when a parent
            # shares no history with any earlier parent (e.g. an ours merge).
            for index, parent in enumerate(other_parents):
                if scratch_git("merge-base", parent, first_parent, *other_parents[:index], absent_status=1) is None:
                    raise UnrelatedOctopusParents
            raise Invalid("Git could not reconstruct the reviewed octopus merge.")
        # A conflict on the last parent can be replayed if main already
        # includes its resolution. Preserve the full first-parent delta.
        tree = scratch_git("rev-parse", f"{first_parent}^{{tree}}")
    else:
        tree = scratch_git("write-tree")
    scratch_git("reset", "--hard", "--quiet", "--no-recurse-submodules", first_parent)
    return tree


def run_octopus(scratch_git, first_parent, other_parents, **statuses):
    return scratch_git("-c", "submodule.recurse=false", "merge-octopus", "--", first_parent, *other_parents, **statuses)


@contextmanager
def scratch_checkout_directory(directory):
    if directory is None:
        with tempfile.TemporaryDirectory(prefix="zavod-merge-") as temporary:
            yield Path(temporary)
        return
    directory.mkdir(mode=0o700)
    try:
        yield directory
    finally:
        shutil.rmtree(directory)


@contextmanager
def isolated_merge_checkout(checkout, base, head, run_git, *, run_hooks=True, scratch_directory=None):
    # A linked worktree shares branch refs. A local mirror gives drivers and
    # validation hooks the real branch name without sharing writable refs.
    with scratch_checkout_directory(scratch_directory) as directory:
        scratch = directory / "checkout"
        scratch.mkdir()
        metadata = scratch / ".git"
        # A Git environment inherited from the launcher can otherwise redirect
        # the mirror's index, object directory or working tree into a live checkout.
        scratch_env = dict.fromkeys(run_git(checkout, "rev-parse", "--local-env-vars").splitlines())
        scratch_env.update(SCRATCH_CONFIG_ENV)
        scratch_git = partial(run_git, env=scratch_env)
        clone = partial(run_git, directory, env={**scratch_env, "GIT_ALLOW_PROTOCOL": "file"})
        clone_args = ("clone", "--quiet", "--shared", "--mirror", "--template=", "--")
        configured_paths = run_git(checkout, "config", "--local", "--bool", "--get",
                                   "extensions.submodulePathConfig", absent_status=1) == "true"
        # Initialize the mirror with Git's configured submodule layout when the
        # target uses it. Its gitdir mappings are private to the mirror.
        init_options = ("-c", "init.defaultSubmodulePathConfig=true") if configured_paths else ()
        clone(*init_options, *clone_args, str(checkout), str(metadata))
        scratch_git(scratch, "config", "--local", "--remove-section", "remote.origin")
        scratch_git(scratch, "config", "--local", "core.bare", "false")
        ref = f"refs/heads/{base}"
        scratch_git(scratch, "update-ref", ref, head)
        scratch_git(scratch, "symbolic-ref", "HEAD", ref)

        for name in ("info/attributes", "info/exclude", "info/sparse-checkout"):
            source = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", name))
            if source.is_file():
                (metadata / name).parent.mkdir(exist_ok=True)
                shutil.copyfile(source, metadata / name)

        # Ref validation and notification belong to the live publication. An
        # integration candidate can still use the merge and message hooks.
        deferred = {"post-merge", "reference-transaction"}
        hooks = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
        wrappers = directory / "hooks"
        wrappers.mkdir()
        # Dispatch via the real path so hooks can locate sibling files relative to $0.
        if run_hooks and hooks.is_dir():
            for hook in hooks.iterdir():
                if hook.name not in deferred and hook.is_file() and os.access(hook, os.X_OK):
                    wrapper = wrappers / hook.name
                    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(hook))} "$@"\n')
                    wrapper.chmod(0o700)

        # Resolve conditional includes in the target checkout, where both its Git
        # directory and branch are visible, before applying that policy to the mirror.
        config = run_git(checkout, "config", "--includes", "--null", "--list", preserve_output=True)
        with (metadata / "config").open("ab") as stream:
            stream.write(os.fsencode(scratch_merge_config(config, checkout, deferred, run_hooks=run_hooks)))

        def checkout_git(*args, env=None, **options):
            return run_git(scratch, "-c", f"core.hooksPath={wrappers}", *args,
                           env={**scratch_env, **(env or {})}, **options)

        # The submodule repositories are populated below.
        checkout_git("read-tree", "--reset", "-u", "--no-recurse-submodules", "HEAD")
        mirror_submodules(checkout, scratch, run_git, checkout_git, partial(clone, *clone_args),
                          configured_paths=configured_paths)
        yield scratch, checkout_git


def mirror_submodules(checkout, scratch, run_git, scratch_git, clone, *, configured_paths):
    paths = []
    has_gitmodules = False
    index = scratch_git("ls-files", "--stage", "-z", preserve_output=True)
    for entry in index.split("\0")[:-1]:
        stage, _, path = entry.partition("\t")
        if stage.startswith("160000 "):
            paths.append(path)
        elif path == ".gitmodules":
            has_gitmodules = stage.startswith("100")
    if not paths:
        return

    names = {}
    if has_gitmodules:
        config = scratch_git("config", "--no-includes", "--blob=:.gitmodules", "--null", "--get-regexp",
                             r"^submodule\..*\.path$", absent_status=1, preserve_output=True) or ""
        for item in config.split("\0")[:-1]:
            key, _, path = item.partition("\n")
            name = key.removeprefix("submodule.").removesuffix(".path")
            if all(part not in ("", ".", "..") for part in name.split("/")):
                names[path] = name

    modules = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "modules",
                           preserve_output=True).removesuffix("\n"))
    for module_index, path in enumerate(paths):
        name = names.get(path)
        # Git looks for a populated gitlink first and then for a named module.
        # The mirror gets its own refs and shares only the local object store.
        source = checkout / path / ".git"
        destination = scratch / path / ".git"
        if name is not None:
            if configured_paths:
                # Names can overlap (for example, library and library/child).
                # Give Git a distinct path for each name, even for absent modules.
                destination = scratch / ".git" / "modules" / str(module_index)
                key = f"submodule.{name}.gitdir"
                scratch_git("config", "--local", key, str(destination))
                if not source.exists():
                    configured = run_git(checkout, "config", "--get", key, absent_status=1, preserve_output=True)
                    if not configured:
                        continue
                    source = checkout / configured.removesuffix("\n")
            else:
                destination = scratch / ".git" / "modules" / name
                if not source.exists():
                    source = modules / name
        if not source.exists():
            continue
        git_dir = run_git(checkout, "rev-parse", "--resolve-git-dir", str(source), absent_status=128,
                          preserve_output=True)
        if git_dir is None:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        clone(str(checkout / git_dir.removesuffix("\n")), str(destination))
        scratch_git(f"--git-dir={destination}", "config", "--local", "--remove-section", "remote.origin")


def worktree_merge_conflicts(scratch_git, revision, *options):
    # Let Git apply the target's merge options and strategy. Stop before signing
    # the commit or running its hooks.
    result = scratch_git("merge", "--ff", *MERGE_OPTIONS, "--no-commit", "--no-verify-signatures",
                         *options, "--", revision, absent_status=1)
    if result is not None:
        return False
    # A split directory rename can stop the merge with every index entry at stage zero.
    merge_head = Path(scratch_git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
    if merge_head.is_file() and merge_head.read_text().splitlines() == [revision]:
        return True
    raise Invalid("Git could not check for conflicts with the configured merge strategy.")


def prepare_local_merge(checkout, base, head, revision, options, run_git):
    with isolated_merge_checkout(checkout, base, head, run_git) as (scratch, scratch_git):
        scratch_git("merge", *options, *MERGE_OPTIONS, "--commit", "--", revision)
        candidate, *parents = scratch_git("rev-list", "--parents", "-1", "HEAD").split()
        if candidate != revision:
            if parents != [head, revision]:
                raise Invalid("The prepared merge does not have the expected parents.")
            # Import the candidate objects without updating refs or FETCH_HEAD.
            run_git(checkout, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune", "--no-prune-tags",
                    "--no-auto-maintenance", "--no-recurse-submodules", "--refmap=", "--", str(scratch), candidate,
                    env={"GIT_ALLOW_PROTOCOL": "file"})
        return candidate


def scratch_merge_config(config, checkout, deferred_hooks, *, run_hooks):
    # The mirror owns the storage settings. Keep the target's effective config
    # order, repeated values and implicit booleans for merge and hook policy.
    paths = ("core.attributesfile", "gpg.ssh.allowedsignersfile", "gpg.ssh.revocationfile")
    entries = []
    for entry in config.split("\0")[:-1]:
        key, has_value, value = entry.partition("\n")
        section, _, remainder = key.partition(".")
        if section in ("include", "includeif", "extensions") or key in (
                "core.bare", "core.worktree", "core.repositoryformatversion", "core.hookspath"):
            continue
        if section == "submodule" and key.endswith(".gitdir"):
            continue
        if section == "hook" and (not run_hooks or (key.endswith(".event") and value in deferred_hooks)):
            continue
        if key in paths and value and not value.startswith(("~", "%(prefix)/")):
            value = str(checkout / value)
        subsection, _, name = remainder.rpartition(".")
        if subsection:
            section += f' "{subsection.translate(CONFIG_SUBSECTION_ESCAPES)}"'
        setting = f' = "{value.translate(CONFIG_VALUE_ESCAPES)}"' if has_value else ""
        entries.append(f"[{section}]\n\t{name}{setting}\n")
    return "".join(entries)


def check_index_flags(checkout, run_git):
    # Status can hide edits to assume-unchanged and skip-worktree entries.
    entries = run_git(checkout, "ls-files", "-v", "-z", preserve_output=True)
    if any(not entry.startswith("H ") for entry in entries.split("\0") if entry):
        raise Invalid("The worktree index may hide local edits. Check assume-unchanged and skip-worktree flags.")


def clean_checkout_head(checkout, base, *, run_git=git):
    base_ref = f"refs/heads/{base}"
    if run_git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != base_ref:
        raise Invalid(f"The {base} worktree changed. Refresh before merging.")
    git_dir = Path(run_git(checkout, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply", "rebase-merge")):
        raise Invalid(f"Finish the Git operation in {checkout} before merging.")
    if run_git(checkout, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
               "--ignore-submodules=none"):
        raise DirtyMergeCheckout(checkout)
    return run_git(checkout, "rev-parse", "HEAD")


def check_merge_checkout(checkout, base, *, run_git=git):
    head = clean_checkout_head(checkout, base, run_git=run_git)
    return head, untracked_paths(checkout, run_git)


def file_digest(stream):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.digest()


def check_captured_writers(path, probe):
    # The checkout name is gone. Check for writers that still have the inode
    # open before the final read, while rollback can still link the original.
    if sys.platform == "darwin" and delete_if_idle is not None:
        # Only the disposable link is removed on success.
        os.link(path, probe)
        if delete_if_idle(os.fsencode(probe)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), path)
    elif sys.platform == "linux" and hasattr(fcntl, "F_SETLEASE") and hasattr(fcntl, "F_SETSIG"):
        with path.open("rb") as stream:
            # A read lease conflicts with existing writers. Avoid the default
            # fatal SIGIO if another open races the lease before close.
            fcntl.fcntl(stream, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_RDLCK)
    else:
        raise Invalid("Cannot check for open writers during worktree cleanup.")


def restore_captured_file(files, path, checkout_fd):
    # Cleanup may already have removed empty parents. Never follow a
    # replacement symlink or resolve the checkout's former name on rollback.
    with ExitStack() as parents:
        parent = checkout_fd
        for name in path.parent.parts:
            try:
                os.mkdir(name, dir_fd=parent)
            except FileExistsError:
                pass
            parent = parents.enter_context(pinned_directory(name, dir_fd=parent))
        os.link(files / path, Path(path.name), dst_dir_fd=parent, follow_symlinks=False)


def remove_checkout_files(checkout, checkout_fd, revision, run_git, check_registration):
    # A writer can still reach the moved checkout through an open directory.
    # Capture each file by rename before comparing it with the approved tree.
    # Keep staging on the checkout filesystem and outside automatic cleanup
    # so a failed restore never discards the only copy of an edit.
    staging = Path(tempfile.mkdtemp(dir=checkout.parent, prefix=f"{checkout.name}-files-"))
    captured = set()
    fingerprints = {}
    validated = False
    try:
        files = staging / "files"
        files.mkdir()
        env = {"GIT_INDEX_FILE": str(staging / "index"), "GIT_WORK_TREE": str(files)}
        # A fresh index has no cached stat information from before the move.
        run_git(checkout, "read-tree", revision, env=env)
        tracked = set(run_git(checkout, "ls-files", "-z", preserve_output=True, env=env).split("\0"))
        for root, directories, names, parent in os.fwalk(".", dir_fd=checkout_fd):
            relative = Path(root)
            # Mirror empty submodule directories too, but move symlinks as files.
            (files / relative).mkdir(exist_ok=True)
            names.extend(name for name in directories if stat.S_ISLNK(os.lstat(name, dir_fd=parent).st_mode))
            for name in names:
                path = relative / name
                if str(path) not in tracked:
                    continue
                os.rename(name, files / path, src_dir_fd=parent)
                captured.add(path)
                # Fingerprint the actual checkout bytes before Git validates
                # them, since filters can make them differ from the blob.
                metadata = (files / path).lstat()
                if stat.S_ISREG(metadata.st_mode):
                    with (files / path).open("rb") as stream:
                        fingerprints[path] = (metadata.st_ctime_ns, file_digest(stream))
        if run_git(checkout, "diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", revision, "--",
                   absent_status=1, env=env) is None:
            raise Invalid("Tracked files changed during worktree cleanup.")
        # Keep every original linked until all checks pass. An unlinked edit
        # might be impossible to copy back on a full filesystem.
        for path, (changed_at, digest) in fingerprints.items():
            original = files / path
            if original.stat().st_ctime_ns != changed_at:
                raise Invalid("Tracked files changed during worktree cleanup.")
            check_captured_writers(original, staging / "probe")
            with original.open("rb") as stream:
                if file_digest(stream) != digest:
                    raise Invalid("Tracked files changed during worktree cleanup.")
        validated = True
        # Keep the originals for rollback until rmdir confirms there were no
        # late saves. Even the final .git move must target the pinned checkout.
        for _, directories, _, parent in os.fwalk(".", topdown=False, dir_fd=checkout_fd):
            for name in directories:
                os.rmdir(name, dir_fd=parent)
        check_registration(checkout / ".git")
        os.rename(".git", files / ".git", src_dir_fd=checkout_fd)
        captured.add(Path(".git"))
        check_registration(files / ".git")
        checkout.rmdir()
    except Exception:
        restore_error = None
        for path in captured:
            try:
                # Never replace a second save at the original name.
                restore_captured_file(files, path, checkout_fd)
            except FileExistsError as error:
                # Once validated, the captured version is already in Git.
                if not validated or path == Path(".git"):
                    restore_error = error
            except OSError as error:
                restore_error = error
        if restore_error:
            raise Invalid(f"Could not restore all captured files from {files}. {restore_error}") from restore_error
        shutil.rmtree(staging)
        raise
    shutil.rmtree(staging)


def remove_isolated_worktree(checkout, branch, revision, run_git, owner):
    with owner.lock_checkout(checkout) as worktree_lock:
        remove_worktree_files(checkout, branch, revision, run_git, owner, worktree_lock)
        try:
            deregister_worktree(checkout, owner, worktree_lock)
        except (OSError, ValueError) as error:
            raise Invalid(f"Could not deregister the removed worktree at {checkout}: {error}") from error


def deregister_worktree(checkout, owner, worktree_lock):
    # Never pass the vacated checkout path to Git: worktree remove would
    # recursively delete a new occupant, including its ignored files.
    registration = Path(owner.registration)
    owner.check_registration(checkout, registration, worktree_lock)
    if checkout.exists() or checkout.is_symlink():
        raise Invalid(f"The isolated worktree path {checkout} is occupied again.")
    retired = owner.retired_registration()
    if retired.exists() or retired.is_symlink():
        raise Invalid(f"The worktree metadata destination {retired} is occupied.")
    original = registration.lstat()
    registration.rename(retired)
    try:
        if (not os.path.samestat(original, retired.lstat())
                or not os.path.samestat((retired / "locked").lstat(), os.fstat(worktree_lock.fileno()))):
            raise Invalid("The worktree registration was replaced during cleanup.")
    except Exception:
        retired.rename(registration)
        raise
    shutil.rmtree(retired)


def remove_worktree_files(checkout, branch, revision, run_git, owner, worktree_lock):
    gitfile = checkout / ".git"
    link = gitfile.read_bytes()
    with pinned_directory(checkout) as checkout_fd, ExitStack() as cleanup:
        owner.check_directory(checkout, checkout_fd)
        # Keep the real index available for recovery and exclude concurrent staging.
        index = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))

        def check_registration(candidate):
            owner.check_checkout(checkout, index.parent, worktree_lock, checkout_fd=checkout_fd)
            if candidate.is_symlink() or candidate.read_bytes() != link:
                raise Invalid("The worktree registration changed during cleanup.")

        check_registration(gitfile)
        lock = index_lock_path(index)
        handle = cleanup.enter_context(lock.open("xb"))
        cleanup.callback(lock.unlink)
        # A retry can race an external ref update even after the checkout
        # moved. Verify HEAD and hold Git's locks through the filesystem write.
        cleanup.enter_context(prepared_ref_transaction(
            checkout, "HEAD", PRIVATE_REF_UPDATE, f"verify HEAD {revision}\n", None, handle.fileno(), commit=False))
        if run_git(checkout, "symbolic-ref", "--no-recurse", "HEAD") != BRANCH_REF_PREFIX + branch:
            raise Invalid("The worktree branch changed during cleanup.")
        if run_git(checkout, "diff", "--cached", "--quiet", "--no-ext-diff", "--ignore-submodules=none",
                   revision, "--", absent_status=1) is None:
            raise Invalid("The worktree index changed during cleanup.")
        check_registration(gitfile)
        remove_checkout_files(checkout, checkout_fd, revision, run_git, check_registration)


def prepare_ref_update(checkout, ref, head, revision, message, check, lock_fd):
    # Keep Git's ref locks through the checkout update. Updating the current
    # branch also locks HEAD for its reflog, so recheck its identity after prepare.
    updates = f"option no-deref\nupdate {ref} {revision} {head}\noption no-deref\nupdate ORIG_HEAD {head}\n"
    return prepared_ref_transaction(checkout, ref, ("update-ref", "-m", message), updates, check, lock_fd, commit=True)


@contextmanager
def prepared_ref_transaction(checkout, ref, git_command, updates, check, lock_fd, *, commit):
    args = ["git", "-C", str(checkout), *git_command, "--stdin"]
    # Keep the publication lock in the guard until Git exits, even if the
    # server dies while a reference-transaction hook delays acknowledgement.
    with (
        guarded_command("git", args, pass_fds=(lock_fd,)) as (command, guard_fds, cancel),
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                         start_new_session=True, pass_fds=guard_fds,
                         env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}) as process,
    ):
        try:
            process.stdin.write(b"start\n")
            process.stdin.flush()
            wait_for_ref_update(process, errors, ref, "start", check)
            process.stdin.write(os.fsencode(updates + "prepare\n"))
            process.stdin.flush()
            wait_for_ref_update(process, errors, ref, "prepare", check)
            yield
            if commit:
                process.stdin.write(b"commit\n")
                process.stdin.close()
                wait_for_ref_update(process, errors, ref, "commit", check)
        finally:
            # EOF normally aborts the transaction. Stop the group if a hook
            # is preventing Git from reading EOF or exiting.
            process.stdin.close()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                cancel.close()


def wait_for_ref_update(process, errors, ref, phase, check):
    deadline = monotonic() + LOCAL_GIT_TIMEOUT
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            if check:
                check()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise Invalid(f"Timed out waiting for Git to {phase} the update of {ref}.")
            if selector.select(min(0.1, remaining)):
                break
    if process.stdout.readline() != f"{phase}: ok\n".encode():
        errors.seek(0)
        raise Invalid(os.fsdecode(errors.read(4096)).strip() or f"Git could not {phase} the update of {ref}.")


def publication_directory(checkout, run_git):
    common_dir = run_git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common_dir) / "zavod-publication"


def target_publication_lock(directory, check, *, timeout=LOCAL_GIT_TIMEOUT):
    return publication_lock(directory, check, name="target.lock", timeout=timeout)


@contextmanager
def local_target_lock(checkout, run_git, check=None, *, timeout=LOCAL_GIT_TIMEOUT):
    directory = publication_directory(checkout, run_git)
    with target_publication_lock(directory, check, timeout=timeout) as lock_fd:
        yield directory, lock_fd


def recover_local_publication(path, *, run_git, check=None, temporary_only=False, defer_if_busy=False):
    directory = publication_directory(path, run_git)
    if temporary_only and not any((directory / name).exists() for name in (TEMPORARY_TARGET_RECORD, DELIVERY_SCRATCH)):
        return
    if directory.exists():
        with target_publication_lock(directory, check, timeout=0 if defer_if_busy else LOCAL_GIT_TIMEOUT) as lock_fd:
            recover_target(path, directory, check, lock_fd, defer_if_busy=defer_if_busy)


def recover_target(path, directory, check, target_lock_fd, *, defer_if_busy=False):
    # Delivery owns this slot for the lifetime of the target lock. Its Git
    # guards inherit the lock so recovery can discard the mirror after a crash.
    scratch = directory / DELIVERY_SCRATCH
    if scratch.exists():
        shutil.rmtree(scratch)
    journal = directory / "transaction"
    record = directory / TEMPORARY_TARGET_RECORD
    if journal.exists():
        # A Git child can outlive the owner of the outer target lock.
        with publication_lock(directory, check, timeout=0 if defer_if_busy else LOCAL_GIT_TIMEOUT) as lock_fd:
            if journal.exists():
                if record.exists() and json.loads(record.read_text()) == json.loads(journal.read_text())["checkout"]:
                    # The ref is authoritative. Once its writer exits, an
                    # owned checkout can be discarded regardless of its index.
                    remove_temporary_target(path, directory, target_lock_fd)
                    journal.unlink()
                    clear_publication_indexes(directory)
                    return
                reconcile_publication(directory, lock_fd)
    remove_temporary_target(path, directory, target_lock_fd)


def remove_temporary_target(path, directory, lock_fd):
    record = directory / TEMPORARY_TARGET_RECORD
    if not record.exists():
        return
    checkout = Path(json.loads(record.read_text()))
    if not checkout.is_absolute() or checkout.name != "checkout" or not checkout.parent.name.startswith("zavod-merge-"):
        raise Invalid("The saved temporary merge checkout path is invalid.")
    # A stopped worktree add can leave a registered path with a missing
    # checkout. Remove that registration by exact path, even if locked.
    cleanup_git = guarded_local_git(pass_fds=(lock_fd,))
    worktrees = cleanup_git(path, "worktree", "list", "--porcelain", "-z", absent_status=129, preserve_output=True)
    if worktrees is None:
        # Git before 2.36 rejects -z and prints raw paths in its line-based
        # listing. Compare the registered path directly, including any newlines.
        gitfile = os.fsencode(checkout / ".git")
        registered = False
        for gitdir in (directory.parent / "worktrees").glob("*/gitdir"):
            try:
                registered = gitdir.read_bytes().removesuffix(b"\n") == gitfile
            except FileNotFoundError:
                continue
            if registered:
                break
    else:
        registered = f"worktree {checkout}" in worktrees.split("\0")
    if registered:
        cleanup_git(path, "worktree", "remove", "--force", "--force", "--", str(checkout))
    if checkout.parent.exists():
        shutil.rmtree(checkout.parent)
    record.unlink()


def supports_tree_attributes(checkout, run_git):
    # Git 2.43 fixed merge-tree with --attr-source.
    version = re.match(r"git version (\d+)\.(\d+)", run_git(checkout, "version"))
    return version is not None and tuple(map(int, version.groups())) >= (2, 43)


def target_checkout(path, base, run_git):
    checkout = run_git(path, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{base}",
                       preserve_output=True).removesuffix("\n")
    return Path(checkout) if checkout else None


@contextmanager
def locked_local_target(path, base, run_git, directory, lock_fd, *, probe=False, delivery_tip=None, control=None):
    checkout = target_checkout(path, base, run_git)
    if checkout:
        yield checkout, False
        if probe and run_git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != f"refs/heads/{base}":
            raise Invalid(f"The {base} worktree changed during the conflict check.")
        return

    checkout = Path(tempfile.mkdtemp(prefix="zavod-merge-")).resolve() / "checkout"
    record = directory / TEMPORARY_TARGET_RECORD
    # Leave enough information for a new server to release the branch
    # even if this process stops before worktree add returns.
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps(str(checkout)))
    temporary.replace(record)
    options = ()
    hook_options = ()
    start = base
    if delivery_tip is not None:
        # A concurrent deletion must not make worktree add recreate main from
        # origin/main. Attach only the temporary HEAD after opening the pinned object.
        start = delivery_tip
        options = ("--detach",)
        # Even --no-checkout fires reference-transaction hooks when Git sets HEAD.
        hook_options = ("-c", f"core.hooksPath={os.devnull}", "-c", "hook.reference-transaction.enabled=false",
                        "-c", "hook.post-checkout.enabled=false", "-c", "hook.post-index-change.enabled=false")
    try:
        run_git(path, *hook_options, "worktree", "add", "--quiet", "--no-checkout", *options, "--", str(checkout), start,
                pass_fds=(lock_fd,))
        # A newly allocated target has no overrides of its own. Discard Git's copy
        # of the source worktree configuration before populating the checkout.
        git_dir = Path(run_git(checkout, "rev-parse", "--absolute-git-dir", preserve_output=True).removesuffix("\n"))
        (git_dir / "config.worktree").unlink(missing_ok=True)
        if delivery_tip is not None:
            run_git(checkout, *hook_options, "symbolic-ref", "HEAD", f"refs/heads/{base}", pass_fds=(lock_fd,))
        tree_attributes = False
        needs_checkout = not probe
        if probe:
            # The delivery mirror checks out the pinned tree itself, but resolves a
            # relative attributes file against this target's working directory.
            attributes_file = run_git(checkout, "config", "--path", "--get", "core.attributesFile", absent_status=1)
            needs_checkout = bool(attributes_file and not Path(attributes_file).is_absolute())
            if not needs_checkout and delivery_tip is None:
                tree_attributes = (supports_tree_attributes(checkout, run_git) and "GIT_ATTR_SOURCE" not in os.environ
                                   and run_git(checkout, "config", "--get", "attr.tree", absent_status=1) is None)
                needs_checkout = not tree_attributes
        if needs_checkout:
            head = delivery_tip or run_git(checkout, "rev-parse", "HEAD")
            # Like worktree add, populate only the superproject on initial checkout.
            run_git(checkout, *hook_options, "read-tree", "--reset", "-u", "--no-recurse-submodules", head,
                    pass_fds=(lock_fd,))
            if not probe:
                # Match worktree add's initial post-checkout notification for the populated tree.
                run_worktree_hook(checkout, run_git, control, "post-checkout", "0" * len(head), head, "1",
                                  pass_fds=(lock_fd,))
        yield checkout, tree_attributes
    finally:
        if not (directory / "transaction").exists():
            remove_temporary_target(path, directory, lock_fd)


@contextmanager
def publication_lock(directory, check, *, name="lock", timeout=LOCAL_GIT_TIMEOUT):
    directory.mkdir(exist_ok=True)
    with (directory / name).open("a") as lock:
        # A Git child can still be releasing locks after the parent dies. It
        # inherits this descriptor so recovery cannot race its final writes.
        deadline = None if timeout is None else monotonic() + timeout
        while True:
            if check:
                check()
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if timeout == 0:
                    raise MergePending("Waiting for shared publication to finish") from error
                if deadline is not None and monotonic() >= deadline:
                    raise Invalid("Timed out waiting for the interrupted local merge to stop.") from error
                sleep(0.1)
        yield lock.fileno()


def index_lock_path(index):
    return index.with_name(index.name + ".lock")


def clear_publication_indexes(directory):
    for name in ("original-index", "updated-index", "restored-index"):
        path = directory / name
        path.unlink(missing_ok=True)
        index_lock_path(path).unlink(missing_ok=True)


def finish_publication(directory, journal, lock):
    lock.unlink(missing_ok=True)
    journal.unlink()
    clear_publication_indexes(directory)


def reconcile_publication(directory, lock_fd):
    # A stopped turn can still repair the checkout with an independent deadline.
    run_git = guarded_local_git(pass_fds=(lock_fd,))
    journal = directory / "transaction"
    saved = json.loads(journal.read_text())
    checkout, index = Path(saved["checkout"]), Path(saved["index"])
    lock = index_lock_path(index)
    if not lock.exists() or not lock.samefile(directory / "lock"):
        # The record precedes acquisition and outlives release of our index lock.
        journal.unlink()
        clear_publication_indexes(directory)
        return False
    head, revision, ref = saved["head"], saved["revision"], saved["ref"]
    updated = directory / "updated-index"
    tip = run_git(checkout, "rev-parse", "--verify", "--quiet", ref, absent_status=1)
    if tip == revision:
        if updated.exists():
            updated.replace(index)
        elif run_git(checkout, "diff-index", "--cached", "--quiet", revision, "--", absent_status=1) is None:
            raise Invalid(f"Unable to recover the index for the interrupted merge in {checkout}.")
        finish_publication(directory, journal, lock)
        return True
    try:
        if tip != head:
            raise Invalid(f"The target changed during local merge publication in {checkout}. Check its status before retrying.")
        # Git installs this output index only after a successful checkout. A
        # refusal or incomplete checkout gives us no basis to overwrite files.
        # Leave those paths available as edits against the untouched real index.
        restored = directory / "restored-index"
        if updated.exists() and not restored.exists():
            if run_git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != ref:
                raise Invalid(f"The checkout changed during local merge publication in {checkout}.")
            index_lock_path(updated).unlink(missing_ok=True)
            checkout_git = partial(run_git, env={"GIT_INDEX_FILE": str(updated)})
            try:
                untracked = untracked_paths(checkout, checkout_git)
                if untracked:
                    check_tree_overwrites(checkout, revision, head, untracked, checkout_git)
                checkout_git(checkout, "read-tree", "-m", "-u", "--no-recurse-submodules", f"--index-output={restored}",
                             revision, head)
            except Invalid as error:
                raise Invalid(f"Unable to roll back the interrupted merge in {checkout}. "
                              f"Check local changes before retrying. {error}") from error
    finally:
        finish_publication(directory, journal, lock)
    return False


def publish_checkout(checkout, base, head, revision, message, check, run_git, *, defer_if_busy=False):
    index = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    directory = publication_directory(checkout, run_git)
    with publication_lock(directory, check, timeout=0 if defer_if_busy else LOCAL_GIT_TIMEOUT) as lock_fd:
        journal = directory / "transaction"
        if journal.exists():
            raise Invalid("An interrupted local merge needs recovery. Refresh the repository before merging.")
        ref = f"refs/heads/{base}"
        original = directory / "original-index"
        updated = directory / "updated-index"
        clear_publication_indexes(directory)
        # Record the expected ref and the checkout before acquiring its index lock.
        # Recovery installs the updated index only when the ref commit landed.
        temporary = journal.with_suffix(".tmp")
        temporary.write_text(json.dumps({"checkout": str(checkout), "index": str(index), "ref": ref,
                                         "head": head, "revision": revision}))
        temporary.replace(journal)
        try:
            os.link(directory / "lock", index_lock_path(index))
        except OSError as error:
            journal.unlink()
            raise Invalid(f"Unable to acquire the index lock in {checkout}. {error}") from error
        try:
            if index.exists():
                shutil.copyfile(index, original)
            with prepare_ref_update(checkout, ref, head, revision, message, check, lock_fd):
                current, untracked = check_merge_checkout(checkout, base, run_git=run_git)
                if current != head:
                    raise Invalid(f"The local {base} tip changed while preparing the merge.")
                if untracked:
                    check_tree_overwrites(checkout, head, revision, untracked, run_git)
                if check:
                    check()
                run_git(checkout, "read-tree", "-m", "-u", "--no-recurse-submodules", f"--index-output={updated}",
                        head, revision, env={"GIT_INDEX_FILE": str(original)}, pass_fds=(lock_fd,))
                if check:
                    check()
        except Exception:
            # Deletion waits for reconciliation. The ref may already have been committed.
            if not reconcile_publication(directory, lock_fd):
                raise
        else:
            updated.replace(index)
            finish_publication(directory, journal, index_lock_path(index))
