import os
import subprocess
from pathlib import Path

from .protocol import Invalid


def git(cwd, *args, run=subprocess.run, pass_fds=(), absent_status=None, null_terminated=False):
    result = run(["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL,
                 capture_output=True, text=not null_terminated, pass_fds=pass_fds,
                 env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if result.returncode == absent_status:
        return None
    if result.returncode:
        raise Invalid(os.fsdecode(result.stderr).strip() or f"git {args[0]} failed ({result.returncode})")
    if null_terminated:
        return os.fsdecode(result.stdout)
    return result.stdout.strip()


class Workspace:
    def __init__(self, state):
        self.state = Path(state).expanduser().resolve()

    def repository_path(self, path, run_git=git):
        repo = Path(run_git(Path(path).expanduser(), "rev-parse", "--show-toplevel")).resolve()
        if self.state.is_relative_to(repo):
            raise Invalid("Choose a state directory outside the managed checkout")
        if any(repo.is_relative_to(self.state / name) for name in ("worktrees", "scratch")):
            raise Invalid("Register the source checkout outside Zavod's managed worktrees and scratch space")
        return str(repo)

    def checkout(self, repository, run_git=git):
        if self.repository_path(repository, run_git) != repository:
            raise Invalid(f"The registered checkout has moved: {repository}")
        return Path(repository)

    def resolve_revision(self, repository, revision):
        checkout = self.checkout(repository)
        ref = revision or "refs/heads/main"
        try:
            return git(checkout, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        except Invalid as error:
            if revision is None:
                raise Invalid(f"The local main branch in {checkout} has no commit. "
                              "Create main with a commit, or set an existing revision in Edit draft.") from error
            raise Invalid(f"Could not resolve {revision!r} to a commit in {checkout}. "
                          "Check the branch, tag, or commit in Edit draft.") from error

    def prepare(self, task, job, run_git):
        path = self.state / "worktrees" / str(task["id"])
        path.parent.mkdir(exist_ok=True)
        branch = task["branch"]
        repo = Path(task["repository"])
        if not path.exists():
            existing = run_git(repo, "branch", "--list", branch)
            if existing:
                run_git(repo, "worktree", "add", str(path), branch)
            else:
                run_git(repo, "worktree", "add", "-b", branch, str(path), task["base"])
        if Path(run_git(path, "rev-parse", "--show-toplevel")).resolve() != path:
            raise Invalid("Unexpected task worktree location")
        source_git = repo / run_git(repo, "rev-parse", "--git-common-dir")
        worktree_git = path / run_git(path, "rev-parse", "--git-common-dir")
        if source_git.resolve() != worktree_git.resolve():
            raise Invalid("The task worktree belongs to another repository")
        self.check(path, task, job, run_git)
        if job["merge_target"]:
            self.prepare_merge(path, job["merge_target"], run_git)
        return path

    def prepare_merge(self, path, target, run_git):
        pending = run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1)
        if pending:
            if pending != target:
                raise Invalid("The task worktree already has a different merge in progress")
            return  # Keep the author's partial resolution across retries and input requests.
        if run_git(path, "merge-base", "--is-ancestor", target, "HEAD", absent_status=1) is not None:
            return  # The merge was committed before this turn was interrupted.
        if run_git(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
            raise Invalid("Commit or stash existing edits in the task worktree before resolving conflicts")
        run_git(path, "merge", "--no-commit", "--no-ff", "--no-autostash", "--no-overwrite-ignore",
                "--no-squash", "--no-rerere-autoupdate", "--", target, absent_status=1)
        if run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1) != target:
            raise Invalid("Git could not start the requested merge in the task worktree")

    def check(self, path, task, job, run_git):
        if run_git(path, "symbolic-ref", "--short", "HEAD") != task["branch"]:
            raise Invalid("The task worktree is on a different branch")
        head = run_git(path, "rev-parse", "HEAD")
        if job["stage"] == "implement":
            # A stopped author may already have made a commit in its private branch.
            run_git(path, "merge-base", "--is-ancestor", job["revision"], head)
        elif head != job["revision"] or run_git(path, "status", "--porcelain"):
            raise Invalid("Review requires the clean worktree at the assigned revision")
        return head

    def checkpoint(self, path, task, job, run_git, *, resolved_conflicts=()):
        head = self.check(path, task, job, run_git)
        target = job["merge_target"]
        pending = None
        if target:
            pending = run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1)
            if pending and pending != target:
                raise Invalid("The merge in progress targets a different commit")
            if pending:
                self.check_merge_resolution(path, head, run_git, resolved_conflicts)
            elif run_git(path, "merge-base", "--is-ancestor", target, head, absent_status=1) is None:
                raise Invalid("Merge the requested target before submitting conflict resolution")
        run_git(path, "add", "--all")
        if pending or run_git(path, "diff", "--cached", "--name-only"):
            run_git(path, "commit", "-m", f"Task {task['id']}: {task['title']}")
            head = run_git(path, "rev-parse", "HEAD")
        if run_git(path, "status", "--porcelain"):
            raise Invalid("The task worktree still contains uncommitted changes")
        return head

    def check_merge_resolution(self, path, head, run_git, resolved_conflicts):
        unmerged = conflict_paths(path, "--unmerged", run_git)
        conflicted = sorted(unmerged | conflict_paths(path, "--resolve-undo", run_git))
        if conflicted and run_git(path, "--no-optional-locks", "--literal-pathspecs", "-c",
                                  "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab",
                                  "diff", "--no-ext-diff", "--check", head, "--", *conflicted, absent_status=2) is None:
            raise Invalid("Remove leftover conflict markers from the task worktree before submitting")
        # Git can leave a provisional version in the worktree without adding any markers.
        missing = unmerged.difference(resolved_conflicts)
        if missing:
            paths = ", ".join(repr(name) for name in sorted(missing))
            raise Invalid(f"Record an explicit resolution in resolved_conflicts for each unmerged path: {paths}")


def conflict_paths(path, option, run_git):
    entries = run_git(path, "ls-files", option, "-z", null_terminated=True)
    return {entry.split("\t", 1)[1] for entry in entries.split("\0") if entry}
