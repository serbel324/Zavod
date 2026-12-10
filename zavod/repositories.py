"""Inspect and integrate the exact branch revisions delivered by review."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
from time import monotonic
from urllib.parse import urlsplit

from .protocol import Invalid
from .runner import Control
from .workspace import check_merge_overwrites, git, untracked_paths


GITHUB_TIMEOUT = 60
LOCAL_GIT_TIMEOUT = 60
MERGE_OPTIONS = ("--no-edit", "--no-autostash", "--no-overwrite-ignore", "--no-squash", "--commit")


class GitHubError(Invalid):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class GitHubTimeout(Invalid):
    pass


class MergePending(Invalid):
    pass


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


def network_git(checkout, *args):
    try:
        return git(checkout, *args, run=partial(subprocess.run, timeout=60))
    except subprocess.TimeoutExpired as error:
        raise Invalid("The Git remote timed out. Refresh the repository and retry.") from error


def same_repository(pull):
    # GitHub keeps repository IDs stable across renames and transfers. A deleted head repository has no ID.
    return pull["source_id"] is not None and pull["source_id"] == pull["base_id"]


@dataclass
class BranchStatus:
    ready: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    merged: list[dict] = field(default_factory=list)
    tip: str | None = None
    history_error: Invalid | None = None
    next_history_start: int | None = None


class Repository:
    def __init__(self, path):
        self.path = path
        self.remotes = git(path, "remote").splitlines()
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
            url = git(path, "remote", "get-url", "--", self.remote)
            self.connection, self.host, project_path = remote_location(url)
            self.project = hosted_project(self.host, project_path)

    def github(self, endpoint="", *args, timeout=GITHUB_TIMEOUT):
        host, name = self.project.split("/", 1)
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
                ["gh", "api", "--hostname", host, f"repos/{name}{endpoint}", *args],
                cwd=self.path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
        except FileNotFoundError as error:
            raise Invalid("Install GitHub CLI (gh) on the server and run gh auth login.") from error
        except subprocess.TimeoutExpired as error:
            raise GitHubTimeout("GitHub timed out. Refresh the repository and retry.") from error
        output = result.stdout
        status = None
        if "--include" in args:
            # gh prints the HTTP status line and headers even when it exits with an error.
            headers, _, output = output.partition("\n\n")
            match = re.match(r"HTTP/\S+ (\d{3})\b", headers)
            if match:
                status = int(match[1])
        if result.returncode:
            raise GitHubError(result.stderr.strip() or "GitHub request failed. Check gh authentication on the server.",
                              status)
        return output.strip()

    def open_pulls(self):
        rows = self.github("/pulls?state=open&per_page=100", "--paginate", "--jq",
                           '.[] | {number,title,draft,author:.user.login,head:.head.ref,revision:.head.sha,'
                           'source:.head.repo.full_name,base:.base.ref,source_id:.head.repo.id,base_id:.base.repo.id} | @json')
        return [{**pull, "same_repository": same_repository(pull)}
                for pull in map(json.loads, rows.splitlines())]

    def integration_target(self):
        if not self.project:
            return "main", None
        # A transferred repository can still be reached through an old remote URL.
        repository = json.loads(self.github("", "--jq", "{base:.default_branch,owner:.owner.login}"))
        return repository["base"], repository["owner"]

    def previously_merged(self, task, base, owner, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{task['branch']}", "--paginate", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,revision:.head.sha} | @json",
                           timeout=timeout)
        return any(pr["revision"] == task["revision"] and same_repository(pr)
                   for pr in map(json.loads, rows.splitlines()))

    def has_merge_conflicts(self, tip, revision, common):
        return common != tip and git(
            self.path, "merge-tree", "--write-tree", tip, revision, absent_status=1
        ) is None

    def branch_status(self, tasks, base, owner, pulls, *, history_start=None, merged_revision=None,
                      include_published=False):
        result = BranchStatus()
        if not tasks:
            return result
        refs = git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        heads = dict(line.split(" ", 1) for line in refs.splitlines())
        published = {}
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
        start_index = 0
        if self.project and history_start is not None:
            # Tasks arrive newest first. Resume at the next older task if the deferred task disappeared.
            start_index = next((index for index, task in enumerate(tasks) if task["id"] <= history_start), 0)
            tasks = tasks[start_index:] + tasks[:start_index]
        # Bound remote history checks while still checking ancestry for every task.
        history_deadline = None
        for task in tasks:
            branch, revision = task["branch"], task["revision"]
            approved_head = heads.get(f"refs/heads/{branch}") == revision
            common = None
            if approved_head or git(self.path, "rev-parse", "--verify", "--quiet", revision + "^{commit}", absent_status=1):
                common = git(self.path, "merge-base", tip, revision, absent_status=1)
            if common == revision:
                result.merged.append(task)
                continue
            can_integrate = approved_head and common is not None
            # Only conflicting branches need GitHub history for post-merge scheduling.
            if conflicts_only and (not can_integrate or not self.has_merge_conflicts(tip, revision, common)):
                continue
            if self.project:
                now = monotonic()
                first_request = history_deadline is None
                if first_request:
                    history_deadline = now + GITHUB_TIMEOUT
                remaining = history_deadline - now
                if remaining <= 0:
                    if result.next_history_start is None:
                        result.next_history_start = task["id"]
                    if result.history_error is None:
                        result.history_error = Invalid(
                            "GitHub pull request history timed out. Refresh the repository and retry.")
                    continue
                try:
                    if self.previously_merged(task, base, owner, timeout=remaining):
                        result.merged.append(task)
                        continue
                except Invalid as error:
                    # This task's merge status is unknown. Keep checking the other tasks.
                    if result.history_error is None:
                        result.history_error = error
                    if not first_request and monotonic() >= history_deadline:
                        # Give a failed check that used the remaining budget one full-budget attempt.
                        result.next_history_start = task["id"]
                    continue
            if not can_integrate:
                continue
            pull = None
            if branch in published:
                pr = next((pr for pr in published[branch] if pr["base"] == base), None)
                if pr is None:
                    continue
                pull = {"number": pr["number"], "revision": pr["revision"]}
                if pull["revision"] != revision:
                    # A PR can still be at the head pinned when this task went back to the author.
                    if task.get("conflict_pull") != {**pull, "project": self.project, "base": base}:
                        continue
                    if git(self.path, "merge-base", "--is-ancestor", pull["revision"], revision,
                           absent_status=1) is None:
                        continue
            has_conflicts = conflicts_only or self.has_merge_conflicts(tip, revision, common)
            if not include_published and not has_conflicts and pull is not None and pull["revision"] == revision:
                continue
            entry = {key: task[key] for key in ("id", "title", "branch", "revision")}
            if pull:
                entry["pull"] = pull
            if has_conflicts:
                result.conflicts.append(entry)
            else:
                result.ready.append(entry)
        if start_index:
            result.ready.sort(key=lambda task: task["id"], reverse=True)
            result.conflicts.sort(key=lambda task: task["id"], reverse=True)
        return result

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
            status["base"], owner = self.integration_target()
            if "pull_error" in status:
                status["branch_error"] = "Open pull requests must be available to check approved branches."
            else:
                result = self.branch_status(
                    tasks, status["base"], owner, status["pulls"], history_start=history_start)
                status["branches"] = result.ready
                status["conflicts"] = result.conflicts
                merged = result.merged
                next_history_start = result.next_history_start
                if result.history_error is not None:
                    status["branch_error"] = str(result.history_error)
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
        target, owner = self.integration_target()
        if target != base:
            raise Invalid("The target branch changed. Refresh before continuing.")
        return self.check_delivery(task, base, owner)

    def auto_merge_status(self, task, destination):
        self.check_destination()
        if destination and destination["project"] != self.project:
            raise Invalid("The repository destination changed since automatic merge started.")
        base, owner = self.integration_target()
        if destination and destination["base"] != base:
            raise Invalid("The default target branch changed since automatic merge started.")
        return base, self.check_delivery(task, base, owner, include_published=True)

    def check_delivery(self, task, base, owner, *, include_published=False):
        pulls = self.open_pulls() if self.project else []
        result = self.branch_status([task], base, owner, pulls, include_published=include_published)
        if result.history_error is not None:
            raise result.history_error
        return result

    def conflict_target(self, task, project, base):
        result = self.delivery_status(task, project, base)
        if not result.conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return result.tip, result.conflicts[0].get("pull")

    def conflicts_after_merge(self, tasks, base, merged_revision):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        target, owner = self.integration_target()
        if target != base:
            return BranchStatus()
        pulls = self.open_pulls() if self.project else []
        return self.branch_status(tasks, base, owner, pulls, merged_revision=merged_revision)

    def integrate(self, command, task, project, base, *, expected_pull=None):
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
            return self.create_pr(task, base)
        return self.merge_branch(task, base)

    @contextmanager
    def temporary_worktree(self, ref, *, detached=False, run_git=git):
        with tempfile.TemporaryDirectory(prefix="zavod-merge-") as directory:
            checkout = Path(directory) / "checkout"
            options = ("--detach",) if detached else ()
            try:
                # Automatic integration can stop while checkout hooks run during worktree creation.
                run_git(self.path, "worktree", "add", "--quiet", *options, "--", str(checkout), ref)
                yield checkout
            finally:
                if checkout.exists():
                    git(self.path, "worktree", "remove", "--force", "--", str(checkout))

    def merge_branch(self, task, base, *, run_git=None, publish=nullcontext):
        checkout = git(self.path, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{base}")
        if checkout:
            return self.merge_in_checkout(Path(checkout), task, base, run_git=run_git, publish=publish)
        # Acquire main in its own worktree so another checked-out branch and its edits stay intact.
        with self.temporary_worktree(base, run_git=run_git or git) as checkout:
            return self.merge_in_checkout(checkout, task, base, run_git=run_git, publish=publish)

    def merge_in_checkout(self, checkout, task, base, *, run_git, publish):
        revision = task["revision"]
        head, _ = check_merge_checkout(checkout, base, revision, run_git=run_git or git)
        message = f"Merge {task['branch']}"
        options = ("--ff", "-m", message)
        hook_error = None
        if run_git is None:
            git(checkout, "merge", *options, *MERGE_OPTIONS, "--", revision)
        else:
            divergent = git(checkout, "merge-base", "--is-ancestor", head, revision, absent_status=1) is None
            # Git can change the index and files before its pre-merge hook. Cancellation
            # during that phase must leave only a disposable checkout to clean up.
            preparation = self.temporary_worktree(head, detached=True, run_git=run_git) if divergent else nullcontext()
            with preparation as scratch:
                if scratch is not None:
                    run_git(scratch, "merge", *options, *MERGE_OPTIONS, "--", revision)
                    candidate, *parents = git(scratch, "rev-list", "--parents", "-1", "HEAD").split()
                    if parents != [head, revision]:
                        raise Invalid("The prepared merge does not have the expected parents.")
                    revision = candidate
                with publish() as check:
                    publish_checkout(checkout, base, head, revision, message, check, run_git)
                # Notification runs after the ref, index and worktree agree. A stopped
                # notification leaves a landed revision that the next turn can confirm.
                try:
                    run_git(checkout, "hook", "run", "--ignore-missing", "post-merge", "--", "0")
                except Invalid as error:
                    hook_error = str(error)
        tip = git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}^{{commit}}", absent_status=1)
        if not tip or git(checkout, "merge-base", "--is-ancestor", task["revision"], tip, absent_status=1) is None:
            raise Invalid(f"Git completed the merge. The approved revision is missing from local {base}. Refresh the repository.")
        return {"revision": tip, "hook_error": hook_error} if hook_error else {"revision": tip}

    def create_pr(self, task, base, *, publish=nullcontext):
        self.push_branch(task, publish=publish)
        with publish():
            number = self.github("/pulls", "--method", "POST", "-f", f"base={base}", "-f", f"head={task['branch']}",
                                 "-f", f"title={task['title']}", "-f", f"body={task['description']}", "--jq", ".number")
        return {"number": int(number)}

    def push_branch(self, task, *, previous_revision=None, publish=nullcontext):
        push_urls = git(self.path, "remote", "get-url", "--push", "--all", "--", self.remote).splitlines()
        if len(push_urls) != 1:
            raise Invalid("Configure one push destination for this remote.")
        _, host, path = remote_location(push_urls[0])
        if (hosted_project(host, path) or "").casefold() != self.project.casefold():
            raise Invalid("The fetch and push destinations must identify the same GitHub repository.")
        ref = f"refs/heads/{task['branch']}"
        options = ["--no-follow-tags"]
        if previous_revision:
            # branch_status already verified ancestry. The lease also rejects a concurrent rewind.
            options.append(f"--force-with-lease={ref}:{previous_revision}")
        with publish():
            network_git(self.path, "-c", f"remote.{self.remote}.mirror=false", "push", *options, "--",
                        self.remote, f"{task['revision']}:{ref}")

    def merge_pull(self, number, project, base, revision, *, expected_branch=None, publish=nullcontext):
        if not self.project or self.project != project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
        endpoint = f"/pulls/{number}"
        automatic = expected_branch is not None
        # A linear method also works when classic branch protection requires linear history
        # and the GitHub token cannot read the protection settings.
        methods = ("squash", "rebase", "merge") if automatic else ("merge", "squash", "rebase")
        settings = json.loads(self.github("", "--jq", "{base:.default_branch, merge:.allow_merge_commit, "
                                         "squash:.allow_squash_merge, rebase:.allow_rebase_merge}"))
        if automatic and settings["base"] != base:
            raise Invalid("The default branch changed since automatic merge started.")
        pull = json.loads(self.github(endpoint, "--jq",
                                     "{state,draft,base:.base.ref,head:.head.ref,source_id:.head.repo.id,base_id:.base.repo.id,"
                                     "revision:.head.sha,mergeable}"))
        if pull["state"] != "open" or pull["draft"]:
            raise Invalid("Choose an open pull request that is ready for review.")
        if not revision or pull["revision"] != revision or pull["base"] != base:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        if automatic and (pull["head"] != expected_branch or not same_repository(pull)):
            raise Invalid("The pull request does not match the approved task branch.")
        if pull["mergeable"] is False:
            raise Invalid("The pull request has merge conflicts.")
        if automatic and pull["mergeable"] is None:
            raise MergePending(f"GitHub is still calculating mergeability for PR #{number}.")
        method = next((name for name in methods if settings.get(name) is True), None)
        if method is None:
            raise Invalid("GitHub did not report an enabled merge method for this repository.")
        # GitHub enforces the head SHA but has no conditional merge parameter for the base ref.
        unverified = f"GitHub reported merging PR #{number}. Unable to verify its target. Refresh the repository."
        options = ("--include",) if automatic else ()
        try:
            with publish():
                result = json.loads(self.github(f"{endpoint}/merge", "--method", "PUT", *options,
                                               "-f", f"sha={revision}", "-f", f"merge_method={method}"))
        except GitHubError as error:
            if automatic and error.status == HTTPStatus.METHOD_NOT_ALLOWED:
                raise MergePending(f"GitHub is blocking the merge of PR #{number}. {error}") from error
            if automatic and error.status is not None and error.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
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
            landed = json.loads(self.github(endpoint, "--jq", "{merged,base:.base.ref,revision:.head.sha}"))
        except (Invalid, json.JSONDecodeError) as error:
            if automatic:
                raise MergePending(unverified) from error
            raise Invalid(unverified) from error
        if landed.get("merged") is not True or landed.get("revision") != revision or not landed.get("base"):
            raise Invalid(unverified)
        if landed["base"] != base:
            raise Invalid(f"GitHub merged PR #{number} into {landed['base']}. The requested target was {base}.")

        branch = None
        if base == settings["base"] and same_repository(pull):
            branch = pull["head"]
        return {"number": number, "revision": result["sha"]}, branch


def check_merge_checkout(checkout, base, revision, *, run_git=git):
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
    untracked = untracked_paths(checkout, run_git)
    if untracked:
        check_merge_overwrites(checkout, head, revision, untracked, run_git)
    return head, untracked


@contextmanager
def prepare_ref_update(checkout, ref, head, revision, message, check):
    # Keep Git's ref locks through the checkout update. Updating the current
    # branch also locks HEAD for its reflog, so recheck its identity after prepare.
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        ["git", "-C", str(checkout), "update-ref", "-m", message, "--stdin"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, start_new_session=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    ) as process:
        try:
            updates = f"option no-deref\nupdate {ref} {revision} {head}\noption no-deref\nupdate ORIG_HEAD {head}\n"
            process.stdin.write((updates + "prepare\n").encode())
            process.stdin.flush()
            wait_for_ref_update(process, errors, ref, "prepare", check)
            yield
            process.stdin.write(b"commit\n")
            process.stdin.close()
            wait_for_ref_update(process, errors, ref, "commit", check)
        finally:
            if process.poll() is None:
                # EOF normally aborts the transaction and releases the ref locks.
                process.stdin.close()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        process.wait(timeout=2)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
                    finally:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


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


def publish_checkout(checkout, base, head, revision, message, check, run_git):
    index = Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    lock = index.with_name(index.name + ".lock")
    ref = f"refs/heads/{base}"
    try:
        lock.touch(exist_ok=False)
    except FileExistsError as error:
        raise Invalid(f"Another Git operation is using the index in {checkout}.") from error
    try:
        with tempfile.TemporaryDirectory(prefix="zavod-index-", dir=index.parent) as directory:
            staged_index = Path(directory) / "index"
            if index.exists():
                shutil.copyfile(index, staged_index)
            index_env = {"GIT_INDEX_FILE": str(staged_index)}
            previous_untracked = None
            try:
                with prepare_ref_update(checkout, ref, head, revision, message, check):
                    current, untracked = check_merge_checkout(checkout, base, revision, run_git=run_git)
                    if current != head:
                        raise Invalid(f"The local {base} tip changed while preparing the merge.")
                    if check:
                        check()
                    previous_untracked = untracked
                    run_git(checkout, "read-tree", "-m", "-u", "--no-recurse-submodules", head, revision, env=index_env)
                    if check:
                        check()
            except Exception:
                if previous_untracked is None:
                    raise
                # Delete waits for reconciliation. Use an independent deadline
                # so the stopped turn can still repair the checkout.
                repair_git = partial(git, run=partial(Control().run, "git", timeout=LOCAL_GIT_TIMEOUT))
                if repair_git(checkout, "rev-parse", "--verify", ref) != revision:
                    # A failed checkout can leave added files before it writes the
                    # staged index. Remove only incoming paths absent before publication.
                    staged_index.with_suffix(".lock").unlink(missing_ok=True)
                    checkout_git = partial(repair_git, env=index_env)
                    checkout_git(checkout, "read-tree", "--reset", "-u", "--no-recurse-submodules", head)
                    added = repair_git(checkout, "diff", "--name-only", "--diff-filter=A", "--no-renames", "-z",
                                       head, revision, "--", preserve_output=True).split("\0")
                    for name in (untracked_paths(checkout, checkout_git) - previous_untracked).intersection(added):
                        (checkout / name).unlink()
                    raise
                # Git can commit the ref before the final acknowledgement arrives.
            staged_index.replace(index)
    finally:
        lock.unlink()
