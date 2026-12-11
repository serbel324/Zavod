"""Inspect and integrate the exact branch revisions delivered by review."""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
import fcntl
from functools import partial
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .guard import guarded_command
from .protocol import BRANCH_FEATURE_BYTES, Invalid
from .runner import Control
from .workspace import BRANCH_REF_PREFIX, branch_paths_conflict, check_tree_overwrites, git, untracked_paths


GITHUB_TIMEOUT = 60
LOCAL_GIT_TIMEOUT = 60
TEMPORARY_TARGET_RECORD = "temporary-target"
DELIVERY_SCRATCH = "delivery-rebase"
PRIVATE_REF_UPDATE = ("-c", f"core.hooksPath={os.devnull}", "-c", "hook.reference-transaction.enabled=false", "update-ref")
MERGE_OPTIONS = ("--no-edit", "--no-autostash", "--no-overwrite-ignore", "--no-squash")
SCRATCH_CONFIG_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                      "GIT_CONFIG_COUNT": "0", "GIT_CONFIG_PARAMETERS": ""}
CONFIG_VALUE_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\b": "\\b"})
CONFIG_SUBSECTION_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"'})


class GitHubError(Invalid):
    def __init__(self, message, status=None, headers=None):
        super().__init__(message)
        self.status = status
        self.headers = headers or {}

    def is_ambiguous(self):
        return (self.status is None or self.status == HTTPStatus.REQUEST_TIMEOUT
                or self.status >= HTTPStatus.INTERNAL_SERVER_ERROR)

    def rate_limit_retry_at(self):
        retry_after = self.headers.get("retry-after")
        exhausted = self.headers.get("x-ratelimit-remaining") == "0"
        if self.status != HTTPStatus.TOO_MANY_REQUESTS and (
                self.status != HTTPStatus.FORBIDDEN or (retry_after is None and not exhausted)):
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


class GitRemoteTimeout(Invalid):
    pass


class MergePending(Invalid):
    def __init__(self, message, *, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


@contextmanager
def retry_github_reads():
    try:
        yield
    except GitHubError as error:
        retry_at = error.rate_limit_retry_at()
        if retry_at is None and not error.is_ambiguous():
            raise
        raise MergePending(f"Unable to read GitHub merge status. {error}", retry_at=retry_at) from error
    except (GitHubTimeout, GitRemoteTimeout, json.JSONDecodeError) as error:
        raise MergePending(f"Unable to read GitHub merge status. {error}") from error


def history_time_remaining(deadline, now):
    remaining = deadline - now
    if remaining <= 0:
        raise Invalid("GitHub pull request history timed out. Refresh the repository and retry.")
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


def network_git(checkout, *args, **kwargs):
    try:
        return git(checkout, *args, run=partial(subprocess.run, timeout=60), **kwargs)
    except subprocess.TimeoutExpired as error:
        raise GitRemoteTimeout("The Git remote timed out. Refresh the repository and retry.") from error


def run_guarded_local(control, args, **options):
    try:
        return control.run("git", args, timeout=LOCAL_GIT_TIMEOUT, **options)
    except subprocess.TimeoutExpired as error:
        raise Invalid(f"Git timed out after {LOCAL_GIT_TIMEOUT} seconds.") from error


def guarded_local_git(control=None, *, run_git=git, **kwargs):
    control = Control() if control is None else control
    return partial(run_git, run=partial(run_guarded_local, control), **kwargs)


def run_post_merge_hook(checkout, run_git, control):
    if "hook" in run_git(checkout, "--list-cmds=builtins").splitlines():
        run_git(checkout, "hook", "run", "--ignore-missing", "post-merge", "--", "0", preserve_output=True)
        return
    # Git 2.35 runs executable hook files but has no hook subcommand.
    hook = checkout / run_git(checkout, "rev-parse", "--git-path", "hooks/post-merge",
                              preserve_output=True).removesuffix("\n")
    if not os.access(hook, os.X_OK):
        return
    env = {**os.environ, "GIT_PREFIX": "", "GIT_TERMINAL_PROMPT": "0"}
    git_dir = run_git(checkout, "rev-parse", "--git-dir", preserve_output=True).removesuffix("\n")
    if git_dir != ".git":
        # Git exports the actual metadata directory for a linked worktree.
        env["GIT_DIR"] = git_dir
    # The shell also handles executable hook files that omit an interpreter line.
    result = run_guarded_local(control, ["sh", "-c", 'exec "$@"', "sh", str(hook), "0"], cwd=checkout,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               pass_fds=(), env=env)
    if result.returncode:
        raise Invalid(os.fsdecode(result.stdout).strip() or f"post-merge exited with status {result.returncode}.")


def same_repository(pull):
    # GitHub keeps repository IDs stable across renames and transfers. A deleted head repository has no ID.
    return pull["source_id"] is not None and pull["source_id"] == pull["base_id"]


def publication_branch(task):
    return task.get("publication_branch") or task["branch"]


@dataclass
class BranchStatus:
    ready: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    merged: list[dict] = field(default_factory=list)
    tip: str | None = None
    repository_id: int | None = None
    check_error: Invalid | None = None
    next_history_start: int | None = None


class Repository:
    def __init__(self, path, *, run_git=git):
        self.path = path
        self.remotes = [name for name in run_git(path, "remote", preserve_output=True).split("\n") if name]
        self.remote = None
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
            url = run_git(path, "remote", "get-url", "--", self.remote)
            self.connection, self.host, project_path = remote_location(url)
            self.project = hosted_project(self.host, project_path)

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
        except subprocess.TimeoutExpired as error:
            raise GitHubTimeout("GitHub timed out. Refresh the repository and retry.") from error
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
            if status is not None and status < HTTPStatus.BAD_REQUEST:
                # The last page may have succeeded before a transport or output failure.
                status, headers = None, {}
            raise GitHubError(result.stderr.strip() or "GitHub request failed. Check gh authentication on the server.",
                              status, headers)
        return output.strip()

    def open_pulls(self):
        rows = self.github("/pulls?state=open&per_page=100", "--paginate", "--include", "--jq",
                           '.[] | {number,title,draft,author:.user.login,head:.head.ref,revision:.head.sha,'
                           'source:.head.repo.full_name,base:.base.ref,source_id:.head.repo.id,base_id:.base.repo.id} | @json')
        return [{**pull, "same_repository": same_repository(pull)}
                for pull in map(json.loads, filter(None, rows.split("\n")))]

    def integration_target(self):
        if not self.project:
            return "main", None, None
        # A transferred repository can still be reached through an old remote URL.
        repository = json.loads(self.github("", "--include", "--jq", "{base:.default_branch,owner:.owner.login,id}"))
        return repository["base"], repository["owner"], repository["id"]

    def matches_pinned_repository(self, pin, repository_id, legacy_repository_ids, *, timeout):
        project = pin["project"]
        if project.split("/", 1)[0] != self.host:
            return False
        if "repository_id" in pin:
            return pin["repository_id"] == repository_id
        if project.casefold() == self.project.casefold():
            return True
        # Older pins only recorded the slug. GitHub redirects it after a rename
        # while the old name is available. Verify the ID before using the pin.
        if project not in legacy_repository_ids:
            legacy_repository_ids[project] = json.loads(
                self.github("", "--include", "--jq", ".id", project=project, timeout=timeout))
        return legacy_repository_ids[project] == repository_id

    def pinned_pull(self, task, base, number, repository_id):
        pull = json.loads(self.github(f"/pulls/{number}", "--include", "--jq",
                                     "{number,state,merged,merge_revision:.merge_commit_sha,base:.base.ref,"
                                     "head:.head.ref,revision:.head.sha,source_id:.head.repo.id,base_id:.base.repo.id}"))
        if (pull["number"] != number or pull["base"] != base or pull["head"] != publication_branch(task)
                or pull["revision"] != task["revision"] or not same_repository(pull)
                or pull["base_id"] != repository_id):
            if pull["merged"]:
                raise Invalid(f"GitHub merged PR #{number} with a different head or target than the approved delivery.")
            raise Invalid(f"PR #{number} changed since automatic merge started.")
        if not pull["merged"] and pull["state"] != "open":
            raise Invalid(f"PR #{number} was closed without merging.")
        return {**pull, "same_repository": True}

    def previously_merged(self, task, base, owner, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{publication_branch(task)}", "--paginate", "--include", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,revision:.head.sha} | @json",
                           timeout=timeout)
        return any(pr["revision"] == task["revision"] and same_repository(pr)
                   for pr in map(json.loads, filter(None, rows.split("\n"))))

    def pull_closed(self, number, repository_id, *, timeout):
        pull = json.loads(self.github(f"/pulls/{number}", "--include", "--jq", "{state,base_id:.base.repo.id}", timeout=timeout))
        return pull["state"] == "closed" and pull["base_id"] == repository_id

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

            def has_conflicts(revision, common):
                nonlocal checkout, attribute_options, isolate, use_merge_command, scratch_git
                if common == tip:
                    return False
                if checkout is None:
                    if not self.project:
                        checkout, tree_attributes = stack.enter_context(
                            self.local_target(base, run_git=run_git, check=check, probe=True))
                        if tree_attributes:
                            attribute_options = (f"--attr-source={tip}",)
                        use_merge_command = self.has_merge_options(checkout, base, run_git)
                    else:
                        checkout = self.path
                    isolate = use_merge_command or (
                        (automatic or not self.project) and self.has_merge_driver(checkout, run_git))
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

    def branch_status(self, tasks, base, owner, pulls, *, repository_id, history_start=None, merged_revision=None,
                      include_published=False, check_history=True, run_git=git, automatic=False, check=None):
        result = BranchStatus(repository_id=repository_id)
        if not tasks:
            return result
        refs = git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", BRANCH_REF_PREFIX,
                   preserve_output=True)
        heads = dict(line.split(" ", 1) for line in refs.split("\n") if line)
        published = {}
        open_pull_numbers = {pr["number"] for pr in pulls}
        for pr in pulls:
            if pr["same_repository"]:
                published.setdefault(pr["head"], []).append(pr)
        base_ref = f"refs/heads/{base}"
        if self.project:
            tracking_ref = f"refs/remotes/{self.remote}/{base}"
            network_git(self.path, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--",
                        self.remote, f"+{base_ref}:{tracking_ref}")
            base_ref = tracking_ref
        tip = git(self.path, "rev-parse", "--verify", base_ref + "^{commit}")
        result.tip = tip
        conflicts_only = merged_revision is not None
        if conflicts_only and git(self.path, "merge-base", "--is-ancestor", merged_revision, tip, absent_status=1) is None:
            raise Invalid(f"The current {base} tip does not contain the merged commit. Refresh the repository to check conflicts.")
        with self.conflict_probe(base, tip, run_git, automatic=automatic, check=check) as has_conflicts:
            self.scan_branches(result, tasks, heads, base, owner, published, open_pull_numbers, has_conflicts,
                               conflicts_only, history_start, include_published, check_history,
                               retry_scan_reads=automatic and conflicts_only)
        return result

    def scan_branches(self, result, tasks, heads, base, owner, published, open_pull_numbers, has_conflicts,
                      conflicts_only, history_start, include_published, check_history, *, retry_scan_reads):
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
        legacy_repository_ids = {}
        for task in tasks:
            branch, revision = task["branch"], task["revision"]
            approved_head = heads.get(BRANCH_REF_PREFIX + branch) == revision
            common = None
            if approved_head or git(self.path, "rev-parse", "--verify", "--quiet", revision + "^{commit}", absent_status=1):
                common = git(self.path, "merge-base", tip, revision, absent_status=1)
            if common == revision:
                result.merged.append(task)
                continue
            can_integrate = approved_head and common is not None
            # Only conflicting branches need GitHub history for post-merge scheduling.
            if conflicts_only and (not can_integrate or not has_conflicts(revision, common)):
                continue
            pinned = task.get("conflict_pull") if self.project and check_history else None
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
                        if self.previously_merged(task, base, owner, timeout=remaining):
                            result.merged.append(task)
                            continue
                        if pinned and can_integrate:
                            remaining = history_time_remaining(history_deadline, monotonic())
                            if not self.matches_pinned_repository(pinned, repository_id, legacy_repository_ids,
                                                                  timeout=remaining):
                                continue
                            if pinned["number"] not in open_pull_numbers:
                                # The open list alone cannot distinguish closure from a stale listing.
                                remaining = history_time_remaining(history_deadline, monotonic())
                                if not self.pull_closed(pinned["number"], repository_id, timeout=remaining):
                                    continue
                                pinned = None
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
            pull = None
            source = publication_branch(task) if self.project else branch
            source_pulls = published.get(source, [])
            if pinned:
                # A still-open pinned PR can be updated from the reviewed head, or
                # can already point at the delivered commit after a successful update.
                candidate = next((pr for pr in source_pulls if pr["number"] == pinned["number"]
                                  and pr["base"] == base and pr["base_id"] == repository_id), None)
                if not candidate:
                    continue
                # With the approved head already published, a fresh resolution
                # can use the live base even if GitHub retargeted the PR.
                if candidate["revision"] != revision:
                    if pinned["base"] != base or candidate["revision"] != pinned["revision"]:
                        continue
                    if git(
                        self.path, "merge-base", "--is-ancestor", pinned["revision"], revision, absent_status=1
                    ) is None:
                        continue
                pull = {"number": candidate["number"], "revision": candidate["revision"]}
            else:
                matching = [pr for pr in source_pulls if pr["revision"] == revision]
                candidate = next((pr for pr in matching if pr["base"] == base), None)
                if candidate:
                    pull = {"number": candidate["number"], "revision": revision}
                elif matching:
                    continue
            conflicted = conflicts_only or has_conflicts(revision, common)
            if conflicted and source_pulls and pull is None:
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
                remote_revision = remote_heads.get(source)
                if not remote_revision or all(pr["revision"] != remote_revision for pr in source_pulls):
                    continue
            if not include_published and not conflicted and pull is not None and pull["revision"] == revision:
                continue
            entry = {key: task[key] for key in ("id", "title", "branch", "revision")}
            entry["branch"] = source
            if pull:
                entry["pull"] = pull
            if conflicted:
                result.conflicts.append(entry)
            else:
                result.ready.append(entry)
        if start_index:
            result.ready.sort(key=lambda task: task["id"], reverse=True)
            result.conflicts.sort(key=lambda task: task["id"], reverse=True)

    def status(self, tasks, *, history_start=None):
        status = {
            "connection": self.connection, "remote": self.remote, "remotes": self.remotes,
            "host": self.host, "project": self.project,
            "checkout_branch": git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD", absent_status=1),
            "dirty": bool(git(self.path, "--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=normal", "--ignore-submodules=none")),
            "base": None, "pulls": [], "branches": [], "conflicts": [],
        }
        try:
            self.check_destination()
        except Invalid as error:
            status["branch_error"] = str(error)
            return status, [], history_start
        if self.project:
            try:
                status["pulls"] = self.open_pulls()
            except Invalid as error:
                status["pull_error"] = str(error)
        merged = []
        next_history_start = history_start
        try:
            status["base"], owner, repository_id = self.integration_target()
            if "pull_error" in status:
                status["branch_error"] = "Open pull requests must be available to check approved branches."
            else:
                result = self.branch_status(
                    tasks, status["base"], owner, status["pulls"], repository_id=repository_id, history_start=history_start)
                status["branches"] = result.ready
                status["conflicts"] = result.conflicts
                merged = result.merged
                next_history_start = result.next_history_start
                if result.check_error is not None:
                    status["branch_error"] = str(result.check_error)
        except Invalid as error:
            status["branch_error"] = str(error)
        return status, merged, next_history_start

    def check_destination(self):
        if self.connection == "multiple":
            raise Invalid("Set an origin remote to choose among this checkout’s remotes.")
        if self.connection == "network" and not self.project:
            raise Invalid("Remote integration requires a GitHub remote with an owner and repository name.")

    def delivery_status(self, task, project, base):
        self.check_destination()
        if project != self.project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
        target, owner, repository_id = self.integration_target()
        if target != base:
            raise Invalid("The target branch changed. Refresh before continuing.")
        return self.check_delivery(task, base, owner, repository_id)

    def auto_merge_target(self, destination):
        self.check_destination()
        if destination and destination["project"] != self.project:
            raise Invalid("The repository destination changed since automatic merge started.")
        if self.project and destination and destination.get("repository_id") is None:
            raise Invalid("This automatic merge was queued without a GitHub repository ID. "
                          "Verify the destination in Repository Overview before continuing manually.")
        base, owner, repository_id = self.integration_target()
        if self.project:
            if type(repository_id) is not int or repository_id <= 0:
                raise Invalid("GitHub did not report a valid repository ID.")
            if destination and destination["repository_id"] != repository_id:
                raise Invalid("The GitHub repository ID changed since automatic merge started.")
        return base, owner, repository_id

    def check_auto_merge_write(self, destination):
        with retry_github_reads():
            base, _, _ = self.auto_merge_target(destination)
            if base != destination["base"]:
                raise Invalid("The default target branch changed since automatic merge started.")

    def auto_merge_status(self, task, destination, *, run_git=git, check=None):
        with retry_github_reads():
            base, owner, repository_id = self.auto_merge_target(destination)
            pinned = None
            if destination and destination["number"] is not None:
                # The PUT may already have landed. Confirm it without a listing or a Git fetch.
                pinned = self.pinned_pull(task, destination["base"], destination["number"], repository_id)
                if pinned["merged"]:
                    if not pinned["merge_revision"]:
                        raise MergePending(f"GitHub has not reported the merge commit for PR #{pinned['number']}.")
                    return destination["base"], BranchStatus(merged=[task], tip=pinned["merge_revision"],
                                                             repository_id=repository_id)
            if destination and destination["base"] != base:
                raise Invalid("The default target branch changed since automatic merge started.")
            return base, self.check_delivery(
                task, base, owner, repository_id, include_published=True, pinned_open=pinned, run_git=run_git, automatic=True,
                check=check)

    def check_delivery(self, task, base, owner, repository_id, *, include_published=False, pinned_open=None, run_git=git,
                       automatic=False, check=None):
        pulls = [pinned_open] if pinned_open else []
        if self.project and pinned_open is None:
            pulls = self.open_pulls()
        result = self.branch_status([task], base, owner, pulls, repository_id=repository_id,
                                    include_published=include_published,
                                    check_history=pinned_open is None, run_git=run_git, automatic=automatic, check=check)
        if result.check_error is not None:
            raise result.check_error
        return result

    def conflict_target(self, task, project, base):
        result = self.delivery_status(task, project, base)
        if not result.conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return result.tip, result.conflicts[0].get("pull"), result.repository_id

    def conflicts_after_merge(self, tasks, base, merged_revision, *, run_git=git, automatic=False, check=None,
                              destination=None):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        with retry_github_reads() if automatic and self.project else nullcontext():
            if destination is None:
                target, owner, repository_id = self.integration_target()
            else:
                target, owner, repository_id = self.auto_merge_target(destination)
            if target != base:
                return BranchStatus()
            pulls = self.open_pulls() if self.project else []
            return self.branch_status(
                tasks, base, owner, pulls, repository_id=repository_id, merged_revision=merged_revision,
                run_git=run_git, automatic=automatic, check=check)

    def integrate(self, command, task, project, base, *, expected_pull=None, reserve_publication_branch):
        if (command in ("create-pr", "update-pr")) != bool(self.project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        ready = self.delivery_status(task, project, base).ready
        if not ready:
            raise Invalid("This branch is no longer ready. Refresh to see the current branches and PRs.")
        if command == "update-pr":
            pull = ready[0].get("pull")
            if not pull or pull != expected_pull:
                raise Invalid("The pull request changed. Refresh before updating it.")
            self.push_branch(task, previous_revision=pull["revision"])
            return {"number": pull["number"]}
        if self.project:
            if ready[0].get("pull"):
                raise Invalid("This branch already has an open pull request. Refresh before updating it.")
            return self.create_pr(task, base, reserve_publication_branch)
        return self.merge_branch(task, base)

    @contextmanager
    def local_target(self, base, *, run_git, check=None, probe=False):
        with local_target_lock(self.path, run_git, check) as (directory, lock_fd):
            recover_target(self.path, directory, check, lock_fd)
            with locked_local_target(self.path, base, run_git, directory, lock_fd, probe=probe) as target:
                yield target

    def target_checkout(self, base):
        return target_checkout(self.path, base, git)

    def remote_heads(self, *, run_git=None):
        if not self.project:
            return {}
        run_git = run_git or network_git
        refs = run_git(self.path, "ls-remote", "--heads", "--", self.remote, preserve_output=True)
        return {ref.removeprefix(BRANCH_REF_PREFIX): revision
                for revision, ref in (line.split("\t", 1) for line in refs.split("\n") if line)}


    def merge_branch(self, task, base, *, run_git=None, publish=nullcontext, automatic=False, control=None):
        control = Control() if control is None else control
        run_git = run_git or (guarded_local_git(control) if automatic else git)
        target_git = run_git if automatic else guarded_local_git(control)
        check = control.check if automatic else None
        with self.local_target(base, run_git=target_git, check=check) as (checkout, _):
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
                publish_checkout(checkout, base, head, revision, message, check, run_git)
            # Notification runs after the ref, index and worktree agree. A stopped
            # notification leaves a landed revision that the next turn can confirm.
            try:
                run_post_merge_hook(checkout, run_git, control)
            except Invalid as error:
                hook_error = str(error)
        tip = git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}", absent_status=1)
        if not tip or git(checkout, "merge-base", "--is-ancestor", task["revision"], tip, absent_status=1) is None:
            raise Invalid(f"Git completed the merge. The approved revision is missing from local {base}. Refresh the repository.")
        return {"revision": tip, "hook_error": hook_error} if hook_error else {"revision": tip}

    def create_pr(self, task, base, reserve_publication_branch, *, publish=nullcontext, automatic=False):
        branch = publication_branch(task)
        with retry_github_reads() if automatic else nullcontext():
            remote = self.remote_heads()
        parts = branch.split("/")
        feature_too_long = len(parts[-1].encode()) > BRANCH_FEATURE_BYTES
        overlaps = any(branch_paths_conflict(parts, name.split("/")) for name, revision in remote.items()
                       if name != branch or revision != task["revision"])
        if overlaps or (feature_too_long and remote.get(branch) != task["revision"]):
            branch = reserve_publication_branch(task, remote)
            task = {**task, "publication_branch": branch}
        # A previous attempt can have pushed the approved revision before its response was lost.
        if not automatic or remote.get(branch) != task["revision"]:
            self.push_branch(task, publish=publish, automatic=automatic)
        options = ("--include",) if automatic else ()
        try:
            with publish():
                number = self.github("/pulls", "--method", "POST", *options, "-f", f"base={base}",
                                     "-f", f"head={branch}", "-f", f"title={task['title']}",
                                     "-f", f"body={task['description']}", "--jq", ".number")
            result = {"number": int(number)}
            if branch != task["branch"]:
                result["branch"] = branch
            return result
        except GitHubError as error:
            retry_at = error.rate_limit_retry_at()
            if automatic and (retry_at is not None or error.is_ambiguous()):
                # The next attempt discovers an existing matching PR during delivery
                # validation before trying to create one again.
                raise MergePending(f"GitHub did not confirm pull request creation. {error}", retry_at=retry_at) from error
            raise
        except (GitHubTimeout, ValueError) as error:
            if automatic:
                raise MergePending(f"Could not confirm pull request publication. {error}") from error
            raise

    def push_branch(self, task, *, previous_revision=None, publish=nullcontext, automatic=False):
        push_urls = git(self.path, "remote", "get-url", "--push", "--all", "--", self.remote).splitlines()
        if len(push_urls) != 1:
            raise Invalid("Configure one push destination for this remote.")
        push_url = push_urls[0]
        _, host, path = remote_location(push_url)
        if (hosted_project(host, path) or "").casefold() != self.project.casefold():
            raise Invalid("The fetch and push destinations must identify the same GitHub repository.")
        ref = BRANCH_REF_PREFIX + publication_branch(task)
        # A new PR can publish an unused name or retry an already up-to-date push.
        # Updating a PR requires the exact remote tip previously checked for ancestry.
        options = ["--no-follow-tags", f"--force-with-lease={ref}:{previous_revision or ''}"]
        try:
            if automatic and previous_revision:
                # A timed-out update may have landed before the PR listing reflects it.
                remote_head = network_git(self.path, "ls-remote", "--refs", "--", self.remote, ref)
                if remote_head == f"{task['revision']}\t{ref}":
                    raise MergePending("Waiting for GitHub to report the updated pull request head.")
            if automatic:
                destination = self.verified_push(push_url)
            else:
                destination = nullcontext((("-c", f"remote.{self.remote}.mirror=false"), self.remote, None))
            with destination as (config, address, env), publish():
                network_git(self.path, *config, "push", *options, "--", address,
                            f"{task['revision']}:{ref}", env=env)
        except GitRemoteTimeout as error:
            if automatic:
                raise MergePending(f"Git did not confirm the pushed revision. {error}") from error
            raise

    @contextmanager
    def verified_push(self, push_url):
        # Git already applied URL rewrites when resolving the push destination.
        # Remove a one-use prefix during transport setup to recover that exact URL.
        alias = f"zavod-push-{uuid4().hex}"
        prefix = alias + ":"
        address = prefix + push_url
        rewrites = ("-c", f"url..insteadOf={prefix}", "-c", f"url..pushInsteadOf={prefix}")
        version = re.match(r"git version (\d+)\.(\d+)", git(self.path, "version"))
        if version and tuple(map(int, version.groups())) >= (2, 46):
            remote = f"remote.{self.remote}"
            # Keep the named remote valid even if its URLs are removed before dispatch.
            config = (*rewrites, f"--config-env={remote}.url=ZAVOD_PUSH_ADDRESS",
                      f"--config-env={remote}.pushurl=ZAVOD_PUSH_EMPTY", f"--config-env={remote}.pushurl=ZAVOD_PUSH_ADDRESS",
                      f"--config-env={remote}.mirror=ZAVOD_PUSH_EMPTY")
            yield config, self.remote, {"ZAVOD_PUSH_ADDRESS": address, "ZAVOD_PUSH_EMPTY": ""}
            return

        # Older Git appends push URLs even when the value is empty. Push through
        # a private remote with the same transport settings and pass the original
        # remote name and Git's ref input to its hook.
        config = [*rewrites, f"--config-env=remote.{alias}.url=ZAVOD_PUSH_ADDRESS",
                  f"--config-env=remote.{alias}.pushurl=ZAVOD_PUSH_ADDRESS"]
        env = {"ZAVOD_PUSH_ADDRESS": address, "ZAVOD_PUSH_CONFIG": os.environ.get("GIT_CONFIG_PARAMETERS")}
        for key in ("proxy", "proxyAuthMethod", "receivepack", "vcs"):
            values = git(self.path, "config", "--null", "--get-all", f"remote.{self.remote}.{key}",
                         absent_status=1, preserve_output=True)
            if values is not None:
                # Git uses the first receive-pack command and the last of the other settings.
                env_key = f"ZAVOD_PUSH_{key.upper()}"
                configured = values.removesuffix("\0").split("\0")
                env[env_key] = configured[0] if key == "receivepack" else configured[-1]
                config.append(f"--config-env=remote.{alias}.{key}={env_key}")
        with tempfile.TemporaryDirectory(prefix="zavod-push-") as hooks:
            hook = Path(hooks) / "pre-push"
            # Nested Git commands in the hook should see the original config.
            restore = ("unset GIT_CONFIG_PARAMETERS" if env["ZAVOD_PUSH_CONFIG"] is None
                       else 'export GIT_CONFIG_PARAMETERS="$ZAVOD_PUSH_CONFIG"')
            hook.write_text(f'#!/bin/sh\n{restore}\nunset {" ".join(env)}\n'
                            'hook=$(git rev-parse --path-format=absolute --git-path hooks/pre-push) || exit $?\n'
                            '[ -x "$hook" ] || exit 0\n'
                            f'exec "$hook" {shlex.quote(self.remote)} "$2"\n')
            hook.chmod(0o700)
            yield (*config, "-c", f"core.hooksPath={hooks}"), alias, env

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

    def merge_pull(self, number, project, base, revision, *, expected_branch=None, repository_id=None,
                   publish=nullcontext, automatic=False):
        if not self.project or self.project != project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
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
                                         "base_id:.base.repo.id,revision:.head.sha,mergeable}"))
        if pull["state"] != "open" or pull["draft"]:
            raise Invalid("Choose an open pull request that is ready for review.")
        if not revision or pull["revision"] != revision or pull["base"] != base:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        if (automatic or expected_branch is not None) and (pull["head"] != expected_branch or not same_repository(pull)):
            raise Invalid("The pull request does not match the approved task branch.")
        if repository_id is not None and pull["base_id"] != repository_id:
            raise Invalid("The pull request belongs to a different GitHub repository.")
        if pull["mergeable"] is False:
            raise Invalid("The pull request has merge conflicts.")
        if automatic and pull["mergeable"] is None:
            raise MergePending(f"GitHub is still calculating mergeability for PR #{number}.")
        if automatic and methods[0] == "rebase":
            # A clean final tree does not imply every intermediate commit can be replayed.
            with retry_github_reads():
                if not self.can_rebase_pull(pull["node_id"], base, revision):
                    methods.remove("rebase")
            if not methods:
                raise MergePending(f"GitHub cannot rebase PR #{number}, and {base} allows no other enabled merge method.")
        method = methods[0]
        # GitHub enforces the head SHA but has no conditional merge parameter for the base ref.
        unverified = f"GitHub reported merging PR #{number}. Unable to verify its target. Refresh the repository."
        try:
            with publish():
                result = json.loads(self.github(f"{endpoint}/merge", "--method", "PUT", *options,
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

        try:
            landed = json.loads(self.github(endpoint, "--jq", "{merged,base:.base.ref,base_id:.base.repo.id,revision:.head.sha}"))
        except (Invalid, json.JSONDecodeError) as error:
            if automatic:
                raise MergePending(unverified) from error
            raise Invalid(unverified) from error
        if landed.get("merged") is not True or landed.get("revision") != revision or not landed.get("base"):
            raise Invalid(unverified)
        if repository_id is not None and landed.get("base_id") != repository_id:
            raise Invalid(f"GitHub reported merging PR #{number} in a different repository.")
        if landed["base"] != base:
            raise Invalid(f"GitHub merged PR #{number} into {landed['base']}. The requested target was {base}.")

        branch = None
        if base == settings["base"] and same_repository(pull):
            branch = pull["head"]
        return {"number": number, "revision": result["sha"]}, branch


@contextmanager
def verified_delivery_conflict(checkout, branch, revision, run_git, *, reconciliations=(), check=None,
                               reserve_reconciliation_ref=None):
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
    with local_target_lock(checkout, run_git, check, wait_for_owner=True) as (directory, lock_fd), ExitStack() as verified:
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
                    recover_target(checkout, directory, check, lock_fd)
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
                editor = shlex.join((sys.executable, "-c", DELIVERY_SEQUENCE_EDITOR, str(record)))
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
    merges = scratch_git("rev-list", "--parents", "--merges", source, f"^{upstream}")
    onto_tree = scratch_git("rev-parse", f"{onto}^{{tree}}") if merges else None
    for line in merges.splitlines():
        merge, first_parent, *other_parents = line.split()
        reviewed_tree = scratch_git("rev-parse", f"{merge}^{{tree}}")
        if reviewed_tree == onto_tree and all(
                scratch_git("merge-base", "--is-ancestor", parent, onto, absent_status=1) is not None
                for parent in (first_parent, *other_parents)):
            # The replay already starts with the parents and their recorded resolution.
            continue
        natural_tree = natural_merge_tree(scratch_git, first_parent, other_parents)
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

        checkout_git("read-tree", "--reset", "-u", "HEAD")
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


def check_merge_checkout(checkout, base, *, run_git=git):
    base_ref = f"refs/heads/{base}"
    if run_git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != base_ref:
        raise Invalid(f"The {base} worktree changed. Refresh before merging.")
    git_dir = Path(run_git(checkout, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply", "rebase-merge")):
        raise Invalid(f"Finish the Git operation in {checkout} before merging.")
    if run_git(checkout, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
               "--ignore-submodules=none"):
        raise Invalid(f"Commit or stash changes in {checkout} before merging.")
    head = run_git(checkout, "rev-parse", "HEAD")
    return head, untracked_paths(checkout, run_git)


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


def target_publication_lock(directory, check, *, wait_for_owner=False):
    return publication_lock(directory, check, name="target.lock", wait_for_owner=wait_for_owner)


@contextmanager
def local_target_lock(checkout, run_git, check=None, *, wait_for_owner=False):
    directory = publication_directory(checkout, run_git)
    with target_publication_lock(directory, check, wait_for_owner=wait_for_owner) as lock_fd:
        yield directory, lock_fd


def recover_local_publication(path, *, run_git, check=None, temporary_only=False):
    directory = publication_directory(path, run_git)
    if temporary_only and not any((directory / name).exists() for name in (TEMPORARY_TARGET_RECORD, DELIVERY_SCRATCH)):
        return
    if directory.exists():
        with target_publication_lock(directory, check) as lock_fd:
            recover_target(path, directory, check, lock_fd)


def recover_target(path, directory, check, target_lock_fd):
    # Delivery owns this slot for the lifetime of the target lock. Its Git
    # guards inherit the lock so recovery can discard the mirror after a crash.
    scratch = directory / DELIVERY_SCRATCH
    if scratch.exists():
        shutil.rmtree(scratch)
    journal = directory / "transaction"
    record = directory / TEMPORARY_TARGET_RECORD
    if journal.exists():
        with publication_lock(directory, check) as lock_fd:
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


def target_checkout(path, base, run_git):
    checkout = run_git(path, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{base}",
                       preserve_output=True).removesuffix("\n")
    return Path(checkout) if checkout else None


@contextmanager
def locked_local_target(path, base, run_git, directory, lock_fd, *, probe=False, delivery_tip=None):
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
    options = ("--no-checkout",) if probe else ()
    hook_options = ()
    start = base
    if delivery_tip is not None:
        # A concurrent deletion must not make worktree add recreate main from
        # origin/main. Attach only the temporary HEAD after opening the pinned object.
        start = delivery_tip
        options = ("--detach", "--no-checkout")
        # Even --no-checkout fires reference-transaction hooks when Git sets HEAD.
        hook_options = ("-c", f"core.hooksPath={os.devnull}", "-c", "hook.reference-transaction.enabled=false",
                        "-c", "hook.post-checkout.enabled=false", "-c", "hook.post-index-change.enabled=false")
    try:
        run_git(path, *hook_options, "worktree", "add", "--quiet", *options, "--", str(checkout), start,
                pass_fds=(lock_fd,))
        if delivery_tip is not None:
            # Git can copy the source checkout's worktree configuration. This
            # temporary target represents an unchecked branch and has no overrides.
            git_dir = Path(run_git(checkout, "rev-parse", "--absolute-git-dir",
                                   preserve_output=True).removesuffix("\n"))
            (git_dir / "config.worktree").unlink(missing_ok=True)
            run_git(checkout, *hook_options, "symbolic-ref", "HEAD", f"refs/heads/{base}", pass_fds=(lock_fd,))
        tree_attributes = False
        if probe:
            version = re.match(r"git version (\d+)\.(\d+)", run_git(checkout, "version"))
            supports_tree_attributes = version is not None and tuple(map(int, version.groups())) >= (2, 43)
            attributes_file = run_git(checkout, "config", "--path", "--get", "core.attributesFile",
                                      absent_status=1)
            # Git 2.43 fixed merge-tree with --attr-source. A relative
            # attributes file can still need files from the checkout,
            # and an explicit attribute source takes precedence.
            tree_attributes = (supports_tree_attributes
                               and (not attributes_file or Path(attributes_file).is_absolute())
                               and "GIT_ATTR_SOURCE" not in os.environ
                               and run_git(checkout, "config", "--get", "attr.tree", absent_status=1) is None)
            if not tree_attributes:
                run_git(checkout, *hook_options, "read-tree", "--reset", "-u", "HEAD", pass_fds=(lock_fd,))
        yield checkout, tree_attributes
    finally:
        if not (directory / "transaction").exists():
            remove_temporary_target(path, directory, lock_fd)


@contextmanager
def publication_lock(directory, check, *, name="lock", wait_for_owner=False):
    directory.mkdir(exist_ok=True)
    with (directory / name).open("a") as lock:
        # A Git child can still be releasing locks after the parent dies. It
        # inherits this descriptor so recovery cannot race its final writes.
        deadline = monotonic() + LOCAL_GIT_TIMEOUT
        while True:
            if check:
                check()
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if not wait_for_owner and monotonic() >= deadline:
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


def publish_checkout(checkout, base, head, revision, message, check, run_git):
    index = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    directory = publication_directory(checkout, run_git)
    with publication_lock(directory, check) as lock_fd:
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
