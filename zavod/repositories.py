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

from .protocol import BRANCH_FEATURE_BYTES, Invalid
from .workspace import BRANCH_REF_PREFIX, branch_paths_conflict, git


GITHUB_TIMEOUT = 60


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
        raise Invalid("The Git remote timed out. Refresh the repository and retry.") from error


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
                for pull in map(json.loads, filter(None, rows.split("\n")))]

    def integration_target(self):
        if not self.project:
            return "main", None, None
        # A transferred repository can still be reached through an old remote URL.
        repository = json.loads(self.github("", "--jq", "{base:.default_branch,owner:.owner.login,id}"))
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
            legacy_repository_ids[project] = json.loads(self.github("", "--jq", ".id", project=project, timeout=timeout))
        return legacy_repository_ids[project] == repository_id

    def previously_merged(self, task, base, owner, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{publication_branch(task)}", "--paginate", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,revision:.head.sha} | @json",
                           timeout=timeout)
        return any(pr["revision"] == task["revision"] and same_repository(pr)
                   for pr in map(json.loads, filter(None, rows.split("\n"))))

    def pull_closed(self, number, repository_id, *, timeout):
        pull = json.loads(self.github(f"/pulls/{number}", "--jq", "{state,base_id:.base.repo.id}", timeout=timeout))
        return pull["state"] == "closed" and pull["base_id"] == repository_id

    def has_merge_conflicts(self, tip, revision, common):
        return common != tip and git(
            self.path, "merge-tree", "--write-tree", tip, revision, absent_status=1
        ) is None

    def branch_status(self, tasks, base, owner, pulls, *, repository_id, history_start=None, merged_revision=None):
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
            if conflicts_only and (not can_integrate or not self.has_merge_conflicts(tip, revision, common)):
                continue
            pinned = task.get("conflict_pull") if self.project else None
            if self.project:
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
            has_conflicts = conflicts_only or self.has_merge_conflicts(tip, revision, common)
            if has_conflicts and source_pulls and pull is None:
                # Confirm that the open PR actually points to a competing ref before
                # resolving without a PR. The PR listing can lag behind the Git ref.
                if remote_heads is None:
                    try:
                        remote_heads = self.remote_heads()
                    except Invalid as error:
                        remote_heads = {}
                        if result.check_error is None:
                            result.check_error = error
                remote_revision = remote_heads.get(source)
                if not remote_revision or all(pr["revision"] != remote_revision for pr in source_pulls):
                    continue
            if not has_conflicts and pull is not None and pull["revision"] == revision:
                continue
            entry = {key: task[key] for key in ("id", "title", "branch", "revision")}
            entry["branch"] = source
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
        pulls = self.open_pulls() if self.project else []
        result = self.branch_status([task], base, owner, pulls, repository_id=repository_id)
        if result.check_error is not None:
            raise result.check_error
        return result

    def conflict_target(self, task, project, base):
        result = self.delivery_status(task, project, base)
        if not result.conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return result.tip, result.conflicts[0].get("pull"), result.repository_id

    def conflicts_after_merge(self, tasks, base, merged_revision):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        target, owner, repository_id = self.integration_target()
        if target != base:
            return BranchStatus()
        pulls = self.open_pulls() if self.project else []
        return self.branch_status(tasks, base, owner, pulls, repository_id=repository_id, merged_revision=merged_revision)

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

    def remote_heads(self, *, run_git=None):
        if not self.project:
            return {}
        run_git = run_git or network_git
        refs = run_git(self.path, "ls-remote", "--heads", "--", self.remote, preserve_output=True)
        return {ref.removeprefix(BRANCH_REF_PREFIX): revision
                for revision, ref in (line.split("\t", 1) for line in refs.split("\n") if line)}

    def create_pr(self, task, base, reserve_publication_branch):
        branch = publication_branch(task)
        remote = self.remote_heads()
        parts = branch.split("/")
        feature_too_long = len(parts[-1].encode()) > BRANCH_FEATURE_BYTES
        overlaps = any(branch_paths_conflict(parts, name.split("/")) for name, revision in remote.items()
                       if name != branch or revision != task["revision"])
        if overlaps or (feature_too_long and remote.get(branch) != task["revision"]):
            branch = reserve_publication_branch(task, remote)
            task = {**task, "publication_branch": branch}
        self.push_branch(task)
        number = self.github("/pulls", "--method", "POST", "-f", f"base={base}", "-f", f"head={branch}",
                             "-f", f"title={task['title']}", "-f", f"body={task['description']}", "--jq", ".number")
        result = {"number": int(number)}
        if branch != task["branch"]:
            result["branch"] = branch
        return result

    def push_branch(self, task, *, previous_revision=None):
        push_urls = git(self.path, "remote", "get-url", "--push", "--all", "--", self.remote).splitlines()
        if len(push_urls) != 1:
            raise Invalid("Configure one push destination for this remote.")
        _, host, path = remote_location(push_urls[0])
        if (hosted_project(host, path) or "").casefold() != self.project.casefold():
            raise Invalid("The fetch and push destinations must identify the same GitHub repository.")
        ref = BRANCH_REF_PREFIX + publication_branch(task)
        # A new PR can publish an unused name or retry an already up-to-date push.
        # Updating a PR requires the exact remote tip previously checked for ancestry.
        options = ["--no-follow-tags", f"--force-with-lease={ref}:{previous_revision or ''}"]
        network_git(self.path, "-c", f"remote.{self.remote}.mirror=false", "push", *options, "--",
                    self.remote, f"{task['revision']}:{ref}")

    def merge_pull(self, number, project, base, revision):
        if not self.project or self.project != project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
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
        if base == settings["base"] and same_repository(pull):
            branch = pull["head"]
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
