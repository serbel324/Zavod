"""Inspect and integrate the exact branch revisions delivered by review."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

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


def network_git(checkout, *args, environment=None):
    def run(command, *, env, **options):
        return subprocess.run(command, env={**env, **(environment or {})}, timeout=60, **options)

    try:
        return git(checkout, *args, run=run)
    except subprocess.TimeoutExpired as error:
        raise Invalid("The Git remote timed out. Refresh the repository and retry.") from error


def git_at_verified_url(checkout, remote, url, command, *args, refspec):
    alias = f"zavod-endpoint/{uuid4().hex}"
    # get-url has already applied rewrites, so expand the alias only once.
    config_count = int(os.environ.get("GIT_CONFIG_COUNT") or "0")
    environment = {
        "GIT_CONFIG_COUNT": str(config_count + 1),
        f"GIT_CONFIG_KEY_{config_count}": f"url.{url}.insteadOf",
        f"GIT_CONFIG_VALUE_{config_count}": alias,
    }
    pushing = command == "push"
    if pushing:
        override = [
            "-c", f"remote.{remote}.url=", "-c", f"remote.{remote}.url={alias}",
            "-c", f"remote.{remote}.pushurl=", "-c", f"remote.{remote}.pushurl={alias}",
            "-c", f"remote.{remote}.mirror=false",
        ]
        effective = git(checkout, *override, "remote", "get-url", "--push", "--all", "--", remote, preserve_output=True)
        if effective == alias + "\n":
            network_git(checkout, *override, command, *args, "--", remote, refspec, environment=environment)
            return

    # Older Git appends command-line URLs to named remotes. Give Git a separate
    # remote with just the verified URL and the configured transport settings.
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
                    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
                    lines.append(f'\t{setting} = "{escaped}"')
            config.write_bytes(os.fsencode("\n".join(lines) + "\n"))
            environment.update({
                "GIT_CONFIG_COUNT": str(config_count + 2),
                f"GIT_CONFIG_KEY_{config_count + 1}": f"includeIf.gitdir:{pattern}.path",
                f"GIT_CONFIG_VALUE_{config_count + 1}": str(config),
            })
        network_git(checkout, *options, command, *args, "--", alias, refspec, environment=environment)


def same_repository(pull):
    # GitHub keeps repository IDs stable across renames and transfers. A deleted head repository has no ID.
    return pull["source_id"] is not None and pull["source_id"] == pull["base_id"]


@dataclass
class BranchStatus:
    ready: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    merged: list[dict] = field(default_factory=list)
    published_heads: list[tuple[dict, dict]] = field(default_factory=list)
    tip: str | None = None
    history_error: Invalid | None = None
    next_history_start: int | None = None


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


class Repository:
    def __init__(self, path):
        self.path = path
        self.remotes = git(path, "remote").splitlines()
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
            self.remote_url = git(path, "remote", "get-url", "--", self.remote)
            self.connection, self.host, project_path = remote_location(self.remote_url)
            self.project = hosted_project(self.host, project_path)
        self.source_project = self.project
        self.fork = None
        self.source_details = None
        self.fork_identity = None
        self.discovery_warning = None
        self.origin_confirmation = None
        self.verified_details = {}
        self.unverified_projects = set()

    def repository_details(self, **options):
        return json.loads(self.github(
            "", "--jq", "{id,name,owner:.owner.login,base:.default_branch,"
            "source:(if .fork then {id:.source.id,name:.source.full_name} else null end)}", **options))

    def hosted_remotes(self):
        projects = {self.remote: (self.remote_url, self.source_project)} if self.source_project else {}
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
                projects[remote] = (url, project)
        return projects

    def discover_fork(self, upstream_id, fork_identity):
        projects = self.hosted_remotes()
        projects_by_host = {}
        for _, project in projects.values():
            host = project.split("/", 1)[0]
            projects_by_host.setdefault(host, set()).add(project.casefold())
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
                        raise Invalid("GitHub repository discovery timed out. Refresh the repository and retry.")
                    # Leave time for the other remotes if this candidate does not respond.
                    details = self.repository_details(project=project, timeout=remaining / pending)
                    if not isinstance(details, dict) or not details.get("id"):
                        raise Invalid("GitHub did not report a repository identity.")
                    self.verified_details[key] = details
                except Invalid as error:
                    failures[key] = error
                except json.JSONDecodeError:
                    failures[key] = Invalid("GitHub did not report valid repository metadata.")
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
            self.unverified_projects.update(failures)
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
                raise next(iter(failures.values()))
            if failures and upstream_id is None and not fork_identity and primary not in original_ids:
                if primary is None:
                    raise Invalid("Unable to determine the pull request destination. Review the configured remotes and refresh.")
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
            raise Invalid("The saved fork is unavailable. Restore its remote and refresh.")
        if upstream_id is not None:
            if not self.fork or self.fork.upstream.details["id"] != upstream_id:
                raise Invalid("The saved original repository is unavailable. Restore its remote and refresh.")
            self.select_upstream()

    def can_reset_to_fork(self, upstream_id):
        return upstream_id is not None and self.fork_identity is not None

    def pr_preference(self, project, fork_project, upstream_id, fork_identity):
        try:
            self.configure_destination(upstream_id, fork_identity)
        except Invalid:
            if self.can_reset_to_fork(upstream_id) and project == fork_project == self.source_project:
                return None, self.fork_identity
            raise
        if not self.fork or fork_project != self.source_project:
            raise Invalid("The fork or its original remote changed. Refresh the repository and retry.")
        if project == self.source_project:
            return None, self.fork_identity
        if project == self.fork.upstream_project:
            return self.fork.upstream.details["id"], self.fork_identity
        raise Invalid("The original repository changed. Refresh before choosing a pull request target.")

    def check_project(self, project, source_project, *, origin_confirmation):
        if project != self.project or (self.project != self.source_project and source_project != self.source_project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        if self.origin_confirmation is not None and origin_confirmation != self.origin_confirmation:
            raise Invalid("Confirm the verified origin as the pull request destination before continuing.")

    def is_delivery_pull(self, pull):
        if self.project == self.source_project:
            return same_repository(pull)
        return pull["source_id"] == self.source_details["id"] and pull["base_id"] == self.fork.upstream.details["id"]

    def upstream_head_prefix(self):
        # Original PRs have their own fork refs. Reopening a fork PR cannot attach it to these pushes.
        return f"zavod-upstream/{self.fork.upstream.details['id']}/"

    def delivery_head(self, branch):
        if self.project != self.source_project:
            return self.upstream_head_prefix() + branch
        return branch

    def pull_pin(self, base, pull):
        if pull is None:
            return None
        details = self.source_details if self.project == self.source_project else self.fork.upstream.details
        return {**pull, "base": base, "host": self.host, "repository_id": details["id"]}

    def matches_pull_pin(self, task, pull, base, repository_id):
        expected = {**pull, "base": base}
        # A newer publication supersedes any legacy pin for the same destination.
        for pin in task["pull_pins"]:
            if pin["host"] == self.host and pin["repository_id"] == repository_id:
                return all(pin[key] == value for key, value in expected.items())

        pin = task["conflict_pull"]
        if not pin or any(pin[key] != value for key, value in expected.items()):
            return False
        if "repository_id" in pin:
            return pin["host"] == self.host and pin["repository_id"] == repository_id

        # Older pins contain a repository slug. Accept redirects only if they resolve to the same ID.
        project = pin.get("project")
        if project == self.project:
            return True
        if not project or not project.startswith(self.host + "/"):
            return False
        key = project.casefold()
        if key in self.unverified_projects:
            return False
        if key not in self.verified_details:
            try:
                self.verified_details[key] = self.repository_details(project=project)
            except (Invalid, json.JSONDecodeError):
                self.unverified_projects.add(key)
                return False
        return self.verified_details[key].get("id") == repository_id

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
            return "main"
        # A transferred repository can still be reached through an old remote URL.
        if self.project == self.source_project:
            if not use_discovery or self.source_details is None:
                self.source_details = self.repository_details()
            repository = self.source_details
        else:
            repository = self.fork.upstream.details if use_discovery else self.repository_details()
            if repository["id"] != self.fork.upstream.details["id"]:
                raise Invalid("The original repository changed. Refresh the repository and retry.")
        return repository["base"]

    def previously_merged(self, task, base, *, timeout):
        # Squash and rebase merges do not preserve the delivered SHA in the base history.
        owner = self.source_details["owner"]
        head = self.delivery_head(task["branch"])
        rows = self.github("/pulls", "--method", "GET", "-f", "state=closed", "-f", f"base={base}",
                           "-f", f"head={owner}:{head}", "--paginate", "--jq",
                           ".[] | select(.merged_at != null) | "
                           "{source_id:.head.repo.id,base_id:.base.repo.id,revision:.head.sha} | @json",
                           timeout=timeout)
        return any(pr["revision"] == task["revision"] and self.is_delivery_pull(pr)
                   for pr in map(json.loads, rows.splitlines()))

    @contextmanager
    def branch_tip(self, branch):
        if not self.project:
            yield git(self.path, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
            return
        remote, url = self.remote, self.remote_url
        if self.project != self.source_project:
            remote, url = self.fork.upstream.name, self.fork.upstream.url
        with self.fetch_tip(remote, url, branch) as tip:
            yield tip

    @contextmanager
    def fetch_tip(self, remote, url, branch, *, superproject_only=False):
        # Keep the verified tip independent of concurrent updates to remote-tracking refs.
        ref = f"refs/zavod/fetch/{uuid4().hex}"
        try:
            options = ["--no-tags", "--no-prune", "--no-write-fetch-head", "--refmap="]
            if superproject_only:
                options.append("--no-recurse-submodules")
            git_at_verified_url(self.path, remote, url, "fetch", *options, refspec=f"+refs/heads/{branch}:{ref}")
            yield git(self.path, "rev-parse", "--verify", ref + "^{commit}")
        finally:
            git(self.path, "update-ref", "-d", ref)

    def has_merge_conflicts(self, tip, revision, common):
        return common != tip and git(
            self.path, "merge-tree", "--write-tree", tip, revision, absent_status=1
        ) is None

    def branch_status(self, tasks, base, pulls, fetch_refs, *, history_start=None, merged_revision=None):
        result = BranchStatus()
        if not tasks:
            return result
        refs = git(self.path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        heads = dict(line.split(" ", 1) for line in refs.splitlines())
        published = {}
        for pr in pulls:
            if self.is_delivery_pull(pr):
                published.setdefault(pr["head"], []).append(pr)
        tip = fetch_refs.enter_context(self.branch_tip(base))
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
            candidates = published.get(self.delivery_head(branch), ())
            pr = next((candidate for candidate in candidates if candidate["base"] == base), None)
            pull = {"number": pr["number"], "revision": pr["revision"]} if pr else None
            if pull and pull["revision"] == revision:
                # Git can publish a head before Zavod commits the corresponding pin.
                pin = self.pull_pin(base, pull)
                if pin["repository_id"] == pr["base_id"] and pin not in task["pull_pins"]:
                    result.published_heads.append((task, pin))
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
                    if self.previously_merged(task, base, timeout=remaining):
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
            if not can_integrate or (candidates and not pull):
                continue
            if pull and pull["revision"] != revision:
                if not self.matches_pull_pin(task, pull, base, pr["base_id"]):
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

    def status(self, tasks, *, history_start=None, upstream_id=None, fork_identity=None, origin_confirmation=None):
        result = BranchStatus(next_history_start=history_start)
        destination_error = None
        try:
            self.configure_destination(upstream_id, fork_identity)
        except Invalid as error:
            destination_error = str(error)
        if origin_confirmation is not None and (destination_error or origin_confirmation != self.origin_confirmation):
            raise Invalid("The verified origin changed. Refresh before confirming merged tasks.")
        status = {
            "connection": self.connection, "remote": self.remote, "remotes": self.remotes,
            "host": self.host, "project": self.project if destination_error is None else None,
            "source_project": self.source_project,
            "checkout_branch": git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD", absent_status=1),
            "dirty": bool(git(self.path, "--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=normal", "--ignore-submodules=none")),
            "base": None, "pulls": [], "branches": [], "conflicts": [],
        }
        if self.discovery_warning:
            status["discovery_warning"] = self.discovery_warning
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
        if self.project:
            try:
                status["pulls"] = self.open_pulls()
            except Invalid as error:
                status["pull_error"] = str(error)
        try:
            status["base"] = self.integration_target(use_discovery=True)
            if "pull_error" in status:
                status["branch_error"] = "Open pull requests must be available to check approved branches."
            else:
                with ExitStack() as fetch_refs:
                    result = self.branch_status(
                        tasks, status["base"], status["pulls"], fetch_refs, history_start=history_start)
                status["branches"] = result.ready
                status["conflicts"] = result.conflicts
                if self.origin_confirmation is not None and origin_confirmation is None and result.merged:
                    # Keep this history window available for a confirmed refresh.
                    status["merge_confirmation_required"] = True
                    result.merged.clear()
                    result.next_history_start = history_start
                if result.history_error is not None:
                    status["branch_error"] = str(result.history_error)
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
        pulls = self.open_pulls() if self.project else []
        result = self.branch_status([task], base, pulls, fetch_refs)
        if result.history_error is not None:
            raise result.history_error
        return result

    def conflict_target(self, task, base, fetch_refs):
        result = self.delivery_status(task, base, fetch_refs)
        if not result.conflicts:
            raise Invalid("This approved branch no longer has merge conflicts. Refresh to see the current branches and PRs.")
        return result.tip, result.conflicts[0].get("pull")

    def conflicts_after_merge(self, tasks, base, merged_revision, fetch_refs):
        # Delivered branches integrate into the default target. Other PR bases are independent.
        target = self.integration_target()
        if target != base:
            return BranchStatus()
        pulls = self.open_pulls() if self.project else []
        return self.branch_status(tasks, base, pulls, fetch_refs, merged_revision=merged_revision)

    def integrate(self, command, task, base, *, expected_pull=None):
        if (command in ("create-pr", "update-pr")) != bool(self.project):
            raise Invalid("The repository destination changed. Refresh before continuing.")
        with ExitStack() as fetch_refs:
            ready = self.delivery_status(task, base, fetch_refs).ready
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
        recurse = git(self.path, "config", "--get", "push.recurseSubmodules", absent_status=1)
        if recurse is None:
            recursive_default = git(self.path, "config", "--bool", "--get", "submodule.recurse", absent_status=1)
            recurse = "on-demand" if recursive_default == "true" else "no"
        if recurse in ("on-demand", "only"):
            # Keep the availability check, but scope publishing to the verified superproject endpoint.
            recurse = "check"
        options = ["--no-follow-tags", f"--recurse-submodules={recurse}"]
        if previous_revision:
            # Callers verify ancestry. The lease also rejects any concurrent change to the ref.
            options.append(f"--force-with-lease={ref}:{previous_revision}")
        git_at_verified_url(self.path, self.remote, push_urls[0], "push", *options, refspec=f"{revision}:{ref}")

    def sync_fork(self, project, upstream_project, upstream_id, fork_identity):
        self.configure_destination(upstream_id, fork_identity)
        if not self.fork or project != self.source_project:
            raise Invalid("The fork or its original remote changed. Refresh the repository and retry.")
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
