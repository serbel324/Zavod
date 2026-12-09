"""Inspect and integrate the exact branch revisions delivered by review."""
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from .protocol import Invalid
from .workspace import git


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

    def github(self, endpoint="", *args):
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
                cwd=self.path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, env=env)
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
                           'source:.head.repo.full_name,base:.base.ref} | @json')
        return [json.loads(row) for row in rows.splitlines()]

    def base_branch(self):
        return self.github("", "--jq", ".default_branch") if self.project else "main"

    def previously_merged(self, task, base):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        owner = self.project.split("/")[1]
        revisions = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                                "-f", f"head={owner}:{task['branch']}", "--paginate", "--jq",
                                ".[] | select(.merged_at != null) | .head.sha")
        return task["revision"] in revisions.splitlines()

    def has_merge_conflicts(self, tip, revision, common):
        return common != tip and git(
            self.path, "merge-tree", "--write-tree", tip, revision, absent_status=1
        ) is None

    def branch_status(self, tasks, base, pulls):
        refs = git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        heads = dict(line.split(" ", 1) for line in refs.splitlines())
        published = {}
        if self.project:
            name = self.project.split("/", 1)[1].casefold()
            for pr in pulls:
                if (pr["source"] or "").casefold() == name:
                    published.setdefault(pr["head"], []).append(pr)
        candidates = []
        for task in tasks:
            branch, revision = task["branch"], task["revision"]
            if heads.get(f"refs/heads/{branch}") != revision:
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
            candidates.append((task, pull))
        if not candidates:
            return [], [], None
        base_ref = f"refs/heads/{base}"
        if self.project:
            tracking_ref = f"refs/remotes/{self.remote}/{base}"
            network_git(self.path, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "--",
                        self.remote, f"+{base_ref}:{tracking_ref}")
            base_ref = tracking_ref
        tip = git(self.path, "rev-parse", "--verify", base_ref + "^{commit}")
        ready = []
        conflicts = []
        for task, pull in candidates:
            revision = task["revision"]
            common = git(self.path, "merge-base", tip, revision, absent_status=1)
            if not common or common == revision:
                continue
            published_at_revision = pull is not None and pull["revision"] == revision
            if published_at_revision and not self.has_merge_conflicts(tip, revision, common):
                continue
            if self.project and self.previously_merged(task, base):
                continue
            branch = {key: task[key] for key in ("id", "title", "branch", "revision")}
            if pull:
                branch["pull"] = pull
            if published_at_revision or self.has_merge_conflicts(tip, revision, common):
                conflicts.append(branch)
            else:
                ready.append(branch)
        return ready, conflicts, tip

    def status(self, tasks):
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
            return status
        if self.project:
            try:
                status["pulls"] = self.open_pulls()
            except Invalid as error:
                status["pull_error"] = str(error)
        try:
            status["base"] = self.base_branch()
            if "pull_error" in status:
                status["branch_error"] = "Open pull requests must be available to check approved branches."
            else:
                status["branches"], status["conflicts"], _ = self.branch_status(tasks, status["base"], status["pulls"])
        except Invalid as error:
            status["branch_error"] = str(error)
        return status

    def check_destination(self):
        if self.connection == "multiple":
            raise Invalid("Set an origin remote to choose among this checkout’s remotes.")
        if self.connection == "network" and not self.project:
            raise Invalid("Remote integration requires a GitHub remote with an owner and repository name.")

    def delivery_status(self, task, project, base):
        self.check_destination()
        if project != self.project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
        if self.base_branch() != base:
            raise Invalid("The target branch changed. Refresh before continuing.")
        pulls = self.open_pulls() if self.project else []
        return self.branch_status([task], base, pulls)

    def conflict_target(self, task, project, base):
        _, conflicts, tip = self.delivery_status(task, project, base)
        if not conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return tip, conflicts[0].get("pull")

    def conflicts_after_merge(self, tasks, base, merged_revision):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        if self.base_branch() != base:
            return [], None
        pulls = self.open_pulls() if self.project else []
        _, conflicts, tip = self.branch_status(tasks, base, pulls)
        if tip and git(self.path, "merge-base", "--is-ancestor", merged_revision, tip, absent_status=1) is None:
            raise Invalid(f"The current {base} tip does not contain the merged commit. Refresh the repository to check conflicts.")
        return conflicts, tip

    def integrate(self, command, task, project, base, *, expected_pull=None):
        if (command in ("create-pr", "update-pr")) != bool(self.project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        ready, _, _ = self.delivery_status(task, project, base)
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
        self.push_branch(task)
        number = self.github("/pulls", "--method", "POST", "-f", f"base={base}", "-f", f"head={task['branch']}",
                             "-f", f"title={task['title']}", "-f", f"body={task['description']}", "--jq", ".number")
        return {"number": int(number)}

    def push_branch(self, task, *, previous_revision=None):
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
        network_git(self.path, "-c", f"remote.{self.remote}.mirror=false", "push", *options, "--",
                    self.remote, f"{task['revision']}:{ref}")

    def merge_pull(self, number, project, base, revision):
        if not self.project or self.project != project:
            raise Invalid("The repository destination changed. Refresh before continuing.")
        endpoint = f"/pulls/{number}"
        pull = json.loads(self.github(endpoint, "--jq",
                                     "{state,draft,base:.base.ref,revision:.head.sha,mergeable}"))
        if pull["state"] != "open" or pull["draft"]:
            raise Invalid("Choose an open pull request that is ready for review.")
        if not revision or pull["revision"] != revision or pull["base"] != base:
            raise Invalid("The pull request changed. Refresh and review it before merging.")
        if pull["mergeable"] is False:
            raise Invalid("The pull request has merge conflicts.")
        method = self.github("", "--jq", 'if .allow_merge_commit then "merge" '
                             'elif .allow_squash_merge then "squash" '
                             'elif .allow_rebase_merge then "rebase" else empty end')
        if method not in ("merge", "squash", "rebase"):
            raise Invalid("GitHub did not report an enabled merge method for this repository.")
        # GitHub compares the expected head again as part of the merge itself.
        result = json.loads(self.github(f"{endpoint}/merge", "--method", "PUT",
                                       "-f", f"sha={revision}", "-f", f"merge_method={method}"))
        if result.get("merged") is not True:
            raise Invalid(result.get("message") or "GitHub did not merge the pull request.")
        return {"number": number, "revision": result["sha"]}


def merge_in_checkout(checkout, task, base):
    if git(checkout, "symbolic-ref", "--quiet", "HEAD", absent_status=1) != f"refs/heads/{base}":
        raise Invalid(f"The {base} worktree changed. Refresh before merging.")
    git_dir = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply", "rebase-merge")):
        raise Invalid(f"Finish the Git operation in {checkout} before merging.")
    if git(checkout, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise Invalid(f"Commit or stash changes in {checkout} before merging.")
    git(checkout, "merge", "--ff", "--no-edit", "--no-autostash", "--no-overwrite-ignore",
        "--no-squash", "--commit", "-m", f"Merge {task['branch']}", "--", task["revision"])
    return {"revision": git(checkout, "rev-parse", "HEAD")}
