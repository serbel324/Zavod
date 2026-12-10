"""Inspect and integrate the exact branch revisions delivered by review."""
from dataclasses import dataclass, field
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic
from urllib.parse import urlsplit

from .protocol import Invalid
from .workspace import git


GITHUB_TIMEOUT = 60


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


@dataclass(frozen=True)
class Fork:
    upstream_project: str
    upstream_remote: str
    upstream_details: dict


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
        self.source_project = self.project
        self.target_remote = self.remote
        self.fork = None
        self.source_details = None

    def repository_details(self, **options):
        return json.loads(self.github(
            "", "--jq", "{id,name,owner:.owner.login,base:.default_branch,"
            "source:(if .fork then {id:.source.id,name:.source.full_name} else null end)}", **options))

    def discover_fork(self, *, verify_source=False):
        if self.remote and not self.source_project:
            return None
        if len(self.remotes) < 2 and not (verify_source and self.source_project):
            return None
        projects = {self.remote: self.source_project} if self.remote else {}
        for remote in self.remotes:
            if remote == self.remote:
                continue
            url = git(self.path, "remote", "get-url", "--", remote)
            try:
                _, host, path = remote_location(url)
            except ValueError:
                continue
            project = hosted_project(host, path)
            if project:
                projects[remote] = project

        deadline = monotonic() + GITHUB_TIMEOUT
        known = {}

        def details_for(project):
            key = project.casefold()
            if key not in known:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise Invalid("GitHub repository discovery timed out. Refresh the repository and retry.")
                known[key] = self.repository_details(project=project, timeout=remaining)
            return known[key]

        primary = None
        sources = projects
        if self.source_project:
            primary = self.source_details = details_for(self.source_project)
            if primary.get("source"):
                # An explicit fork origin takes precedence over other forks of the same original.
                sources = {self.remote: self.source_project}
            else:
                sources = {name: project for name, project in projects.items()
                           if name != self.remote and project.startswith(self.host + "/")}

        match = None
        matched_identity = None
        for remote, project in sources.items():
            host = project.split("/", 1)[0]
            candidates = [(name, candidate) for name, candidate in projects.items()
                          if name != remote and candidate.startswith(host + "/")]
            if not candidates:
                continue
            details = details_for(project)
            source = details.get("source")
            if not source or not source.get("id") or not isinstance(source.get("name"), str):
                continue
            if primary is not None and remote != self.remote and source["id"] != primary["id"]:
                continue
            upstream = hosted_project(host, source["name"])
            if not upstream:
                continue
            identity = (host, details["id"])
            if identity == matched_identity:
                continue
            # Multiple aliases for the same original describe one pair. Prefer its current URL.
            candidates.sort(key=lambda item: item[1].casefold() != upstream.casefold())
            error = None
            for name, candidate in candidates:
                try:
                    upstream_details = details_for(candidate)
                except Invalid as failure:
                    error = failure
                    continue
                if upstream_details.get("id") != source["id"]:
                    continue
                if match is not None:
                    return None
                matched_identity = identity
                match = (remote, host, project, details, Fork(upstream, name, upstream_details))
                break
            else:
                if error is not None:
                    raise error
        if match is None:
            return None
        self.remote, self.host, self.source_project, self.source_details, fork = match
        self.project = self.source_project
        self.target_remote = self.remote
        self.connection = "network"
        return fork

    def select_upstream(self):
        self.project = self.fork.upstream_project
        self.target_remote = self.fork.upstream_remote

    def configure_destination(self, upstream_id):
        try:
            self.fork = self.discover_fork(verify_source=upstream_id is not None)
        except Invalid:
            if upstream_id is not None:
                raise
        if upstream_id is not None:
            if not self.fork or self.fork.upstream_details["id"] != upstream_id:
                raise Invalid("The saved original repository is unavailable. Restore its remote and refresh.")
            self.select_upstream()

    def can_reset_to_fork(self, upstream_id):
        source = self.source_details and self.source_details.get("source")
        return upstream_id is not None and bool(source and source.get("id") == upstream_id)

    def pr_preference(self, project, fork_project, upstream_id):
        try:
            self.configure_destination(upstream_id)
        except Invalid:
            if self.can_reset_to_fork(upstream_id) and project == fork_project == self.source_project:
                return None
            raise
        if not self.fork or fork_project != self.source_project:
            raise Invalid("The fork or its original remote changed. Refresh the repository and retry.")
        if project == self.source_project:
            return None
        if project == self.fork.upstream_project:
            return self.fork.upstream_details["id"]
        raise Invalid("The original repository changed. Refresh before choosing a pull request target.")

    def require_fork(self, project):
        fork = self.discover_fork()
        if not fork or project != self.source_project:
            raise Invalid("The fork or its original remote changed. Refresh the repository and retry.")
        return fork

    def check_project(self, project, source_project):
        if project != self.project or (self.project != self.source_project and source_project != self.source_project):
            raise Invalid("The repository destination changed. Refresh before continuing.")

    def is_delivery_pull(self, pull):
        if self.project == self.source_project:
            return same_repository(pull)
        return pull["source_id"] == self.source_details["id"] and pull["base_id"] == self.fork.upstream_details["id"]

    def upstream_head_prefix(self):
        # Original PRs have their own fork refs. Reopening a fork PR cannot attach it to these pushes.
        return f"zavod-upstream/{self.fork.upstream_details['id']}/"

    def delivery_head(self, branch):
        if self.project != self.source_project:
            return self.upstream_head_prefix() + branch
        return branch

    def github(self, endpoint="", *args, timeout=GITHUB_TIMEOUT, project=None):
        host, name = (project or self.project).split("/", 1)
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
            raise Invalid("GitHub timed out. Refresh the repository and retry.") from error
        if result.returncode:
            raise Invalid(result.stderr.strip() or "GitHub request failed. Check gh authentication on the server.")
        return result.stdout.strip()

    def open_pulls(self):
        rows = self.github("/pulls?state=open&per_page=100", "--paginate", "--jq",
                           '.[] | {number,title,draft,author:.user.login,head:.head.ref,revision:.head.sha,'
                           'source:.head.repo.full_name,base:.base.ref,source_id:.head.repo.id,base_id:.base.repo.id} | @json')
        return [{**pull, "same_repository": same_repository(pull)}
                for pull in map(json.loads, rows.splitlines())]

    def integration_target(self, *, use_discovery=False):
        if not self.project:
            return "main", None
        # A transferred repository can still be reached through an old remote URL.
        if self.project == self.source_project:
            if not use_discovery or self.source_details is None:
                self.source_details = self.repository_details()
            repository = self.source_details
        else:
            repository = self.fork.upstream_details if use_discovery else self.repository_details()
            if repository["id"] != self.fork.upstream_details["id"]:
                raise Invalid("The original repository changed. Refresh the repository and retry.")
        return repository["base"], repository["owner"]

    def previously_merged(self, task, base, owner, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        if self.project != self.source_project:
            owner = self.source_details["owner"]
        head = self.delivery_head(task["branch"])
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{head}", "--paginate", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,revision:.head.sha} | @json",
                           timeout=timeout)
        return any(pr["revision"] == task["revision"] and self.is_delivery_pull(pr)
                   for pr in map(json.loads, rows.splitlines()))

    def fetch_branch(self, remote, branch):
        tracking_ref = f"refs/remotes/{remote}/{branch}"
        network_git(self.path, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--",
                    remote, f"+refs/heads/{branch}:{tracking_ref}")
        return git(self.path, "rev-parse", "--verify", tracking_ref + "^{commit}")

    def has_merge_conflicts(self, tip, revision, common):
        return common != tip and git(
            self.path, "merge-tree", "--write-tree", tip, revision, absent_status=1
        ) is None

    def branch_status(self, tasks, base, owner, pulls, *, history_start=None, merged_revision=None):
        result = BranchStatus()
        if not tasks:
            return result
        refs = git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        heads = dict(line.split(" ", 1) for line in refs.splitlines())
        published = {}
        for pr in pulls:
            if self.is_delivery_pull(pr):
                published.setdefault(pr["head"], []).append(pr)
        if self.project:
            tip = self.fetch_branch(self.target_remote, base)
        else:
            tip = git(self.path, "rev-parse", "--verify", f"refs/heads/{base}^{{commit}}")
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
            head = self.delivery_head(branch)
            if head in published:
                pr = next((pr for pr in published[head] if pr["base"] == base), None)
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
            if not has_conflicts and pull is not None and pull["revision"] == revision:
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

    def status(self, tasks, *, history_start=None, upstream_id=None):
        destination_error = None
        try:
            self.configure_destination(upstream_id)
        except Invalid as error:
            destination_error = str(error)
        status = {
            "connection": self.connection, "remote": self.remote, "remotes": self.remotes,
            "host": self.host, "project": self.project if destination_error is None else None,
            "source_project": self.source_project,
            "checkout_branch": git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD", absent_status=1),
            "dirty": bool(git(self.path, "--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=normal", "--ignore-submodules=none")),
            "base": None, "pulls": [], "branches": [], "conflicts": [],
        }
        if destination_error is not None:
            status["destination_error"] = destination_error
            if self.can_reset_to_fork(upstream_id):
                status["can_reset_to_fork"] = True
            return status, [], history_start
        if self.fork:
            status["upstream_project"] = self.fork.upstream_project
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
            status["base"], owner = self.integration_target(use_discovery=True)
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

    def delivery_status(self, task, base):
        self.check_destination()
        target, owner = self.integration_target()
        if target != base:
            raise Invalid("The target branch changed. Refresh before continuing.")
        pulls = self.open_pulls() if self.project else []
        result = self.branch_status([task], base, owner, pulls)
        if result.history_error is not None:
            raise result.history_error
        return result

    def conflict_target(self, task, base):
        result = self.delivery_status(task, base)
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

    def integrate(self, command, task, base, *, expected_pull=None):
        if (command in ("create-pr", "update-pr")) != bool(self.project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        ready = self.delivery_status(task, base).ready
        if not ready:
            raise Invalid("This branch is no longer ready. Refresh to see the current branches and PRs.")
        if command == "update-pr":
            pull = ready[0].get("pull")
            if not pull or pull != expected_pull:
                raise Invalid("The pull request changed. Refresh before updating it.")
            self.push_revision(self.delivery_head(task["branch"]), task["revision"], previous_revision=pull["revision"])
            return {"number": pull["number"]}
        if self.project:
            if ready[0].get("pull"):
                raise Invalid("This branch already has an open pull request. Refresh before updating it.")
            return self.create_pr(task, base)
        checkout = git(self.path, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{base}")
        if checkout:
            return merge_in_checkout(Path(checkout), task, base)
        # Acquire main in its own worktree so another checked-out branch and its edits stay intact.
        with tempfile.TemporaryDirectory(prefix="zavod-merge-") as directory:
            checkout = Path(directory) / "checkout"
            git(self.path, "worktree", "add", "--quiet", "--", str(checkout), base)
            try:
                return merge_in_checkout(checkout, task, base)
            finally:
                git(self.path, "worktree", "remove", "--force", "--", str(checkout))

    def create_pr(self, task, base):
        head = self.delivery_head(task["branch"])
        self.push_revision(head, task["revision"])
        head_repo = []
        if self.project != self.source_project:
            head = f"{self.source_details['owner']}:{head}"
            head_repo = ["-f", f"head_repo={self.source_details['name']}"]
        number = self.github("/pulls", "--method", "POST", "-f", f"base={base}", "-f", f"head={head}", *head_repo,
                             "-f", f"title={task['title']}", "-f", f"body={task['description']}", "--jq", ".number")
        return {"number": int(number)}

    def push_revision(self, branch, revision, *, previous_revision=None):
        push_urls = git(self.path, "remote", "get-url", "--push", "--all", "--", self.remote).splitlines()
        if len(push_urls) != 1:
            raise Invalid("Configure one push destination for this remote.")
        _, host, path = remote_location(push_urls[0])
        if (hosted_project(host, path) or "").casefold() != self.source_project.casefold():
            raise Invalid("The fetch and push destinations must identify the same GitHub repository.")
        ref = f"refs/heads/{branch}"
        options = ["--no-follow-tags"]
        if previous_revision:
            # Callers verify ancestry. The lease also rejects any concurrent change to the ref.
            options.append(f"--force-with-lease={ref}:{previous_revision}")
        network_git(self.path, "-c", f"remote.{self.remote}.mirror=false", "push", *options, "--",
                    self.remote, f"{revision}:{ref}")

    def sync_fork(self, project, upstream_project):
        self.fork = self.require_fork(project)
        if upstream_project != self.fork.upstream_project:
            raise Invalid("The original repository changed. Refresh before syncing the fork.")
        self.select_upstream()
        upstream_base, _ = self.integration_target()
        base = self.source_details["base"]
        source_tip = self.fetch_branch(self.target_remote, upstream_base)
        fork_tip = self.fetch_branch(self.remote, base)
        common = git(self.path, "merge-base", fork_tip, source_tip, absent_status=1)
        if common == source_tip:
            return {"base": base, "updated": False}
        if common != fork_tip:
            raise Invalid(f"The fork's {base} branch has diverged from {upstream_base}. Sync requires a fast-forward.")
        self.push_revision(base, source_tip, previous_revision=fork_tip)
        return {"base": base, "updated": True}

    def merge_pull(self, number, base, revision):
        if not self.project:
            raise Invalid("Choose a GitHub repository before merging a pull request.")
        endpoint = f"/pulls/{number}"
        pull = json.loads(self.github(endpoint, "--jq",
                                     "{state,draft,base:.base.ref,head:.head.ref,source_id:.head.repo.id,base_id:.base.repo.id,"
                                     "revision:.head.sha,mergeable}"))
        if pull["state"] != "open" or pull["draft"]:
            raise Invalid("Choose an open pull request that is ready for review.")
        if not revision or pull["revision"] != revision or pull["base"] != base:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        if pull["mergeable"] is False:
            raise Invalid("The pull request has merge conflicts.")
        settings = json.loads(self.github("", "--jq", '{base:.default_branch, '
                                         'method:(if .allow_merge_commit then "merge" '
                                         'elif .allow_squash_merge then "squash" '
                                         'elif .allow_rebase_merge then "rebase" else null end)}'))
        method = settings["method"]
        if method not in ("merge", "squash", "rebase"):
            raise Invalid("GitHub did not report an enabled merge method for this repository.")
        # GitHub checks the expected head during the merge. The target needs a separate check.
        result = json.loads(self.github(f"{endpoint}/merge", "--method", "PUT",
                                       "-f", f"sha={revision}", "-f", f"merge_method={method}"))
        if result.get("merged") is not True:
            raise Invalid(result.get("message") or "GitHub did not merge the pull request.")

        unverified = f"GitHub reported merging PR #{number}. Unable to verify its target. Refresh the repository."
        try:
            landed = json.loads(self.github(endpoint, "--jq", "{merged,base:.base.ref,revision:.head.sha}"))
        except (Invalid, json.JSONDecodeError) as error:
            raise Invalid(unverified) from error
        if landed.get("merged") is not True or landed.get("revision") != revision or not landed.get("base"):
            raise Invalid(unverified)
        if landed["base"] != base:
            raise Invalid(f"GitHub merged PR #{number} into {landed['base']}. The requested target was {base}.")

        branch = None
        if base == settings["base"] and self.is_delivery_pull(pull):
            branch = pull["head"]
            if self.project != self.source_project:
                prefix = self.upstream_head_prefix()
                branch = branch.removeprefix(prefix) if branch.startswith(prefix) else None
        return {"number": number, "revision": result["sha"]}, branch


def merge_in_checkout(checkout, task, base):
    base_ref = f"refs/heads/{base}"
    if git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != base_ref:
        raise Invalid(f"The {base} worktree changed. Refresh before merging.")
    git_dir = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply", "rebase-merge")):
        raise Invalid(f"Finish the Git operation in {checkout} before merging.")
    if git(checkout, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise Invalid(f"Commit or stash changes in {checkout} before merging.")
    git(checkout, "merge", "--ff", "--no-edit", "--no-autostash", "--no-overwrite-ignore",
        "--no-squash", "--commit", "-m", f"Merge {task['branch']}", "--", task["revision"])
    tip = git(checkout, "rev-parse", "--verify", "--quiet", base_ref + "^{commit}", absent_status=1)
    if not tip or git(checkout, "merge-base", "--is-ancestor", task["revision"], tip, absent_status=1) is None:
        raise Invalid(f"Git completed the merge. The approved revision is missing from local {base}. Refresh the repository.")
    return {"revision": tip}
