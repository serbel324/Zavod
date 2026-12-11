from collections import defaultdict
from contextlib import ExitStack, contextmanager
from functools import partial
import json
import logging
import subprocess
import threading
from time import time
import uuid

from . import repositories
from .build_hosts import BuildHostMonitor
from .protocol import ROLES, Invalid, draft_values, integer, nonempty
from .quotas import ProviderQuotas
from .repositories import (GitHubError, MergePending, Repository, guarded_local_git, publication_branch,
                           recover_local_publication)
from .runner import Control, Interrupted
from .workspace import alternate_task_branch, git, local_branches


GITHUB_MERGE_RETRY_INTERVAL = 30
SUBMISSION_TIMEOUT = 25
SUBMISSION_REMOTE_TIMEOUT = 8


class ShuttingDown(Invalid):
    pass


class Service:
    def __init__(self, store, runner, workspace, build_slots):
        self.store = store
        self.runner = runner
        self.workspace = workspace
        self.build_slots = build_slots
        self.instance = store.config()["instance"]
        self.merge_target_prefix = f"refs/zavod/merge-targets/{self.instance}/"
        self.provider_quotas = ProviderQuotas(runner.codex)
        # A Build Hosts view reads scheduler and probe state under the same lock.
        lock = threading.RLock()
        self.changed = threading.Condition(lock)
        self.build_hosts_changed = threading.Condition(lock)
        self.active = {}
        self.deleting = set()
        self.publishing_local = set()
        self.publishing_remote = set()
        self.submissions = {}
        self.repository_locks = defaultdict(threading.Lock)
        self.repository_history_starts = {}
        self.repository_version = 0
        self.repository_versions = {}
        self.closing = False
        self.epoch = uuid.uuid4().hex
        self.serial = 0
        self.build_hosts_serial = 0
        self.scheduler = threading.Thread(target=self.dispatch, name="scheduler")
        self.build_hosts = BuildHostMonitor(self.build_hosts_changed, self.notify_build_hosts,
                                            lambda: self.closing, store.build_hosts())

    def start(self):
        self.reconcile_merge_targets()
        recovery_git = guarded_local_git()
        # A claimed merge can create a temporary checkout after unregistering.
        # Release it on restart even if its turn is ineligible to run.
        for path in self.store.repositories(include_unregistered=True):
            try:
                checkout = self.workspace.checkout(path, run_git=recovery_git)
            except Invalid:
                continue
            try:
                # Release owned probe checkouts even when the queue is halted
                # or a crash interrupted a scan after its merge was recorded.
                recover_local_publication(checkout, run_git=recovery_git, temporary_only=True)
            except (Invalid, OSError, ValueError) as error:
                logging.getLogger(__name__).warning("Could not recover the temporary Git checkouts for %s: %s", path, error)
        self.scheduler.start()
        self.build_hosts.start()

    def command(self, name, data):
        if name == "provider-quotas":
            return self.provider_quotas.read()
        if name == "submit":
            return self.submit(data)
        if name in ("repository-status", "merge-branch", "create-pr", "merge-pr", "resolve-conflicts", "update-pr"):
            return self.repository_command(name, data)
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if name in ("add-build-host", "edit-build-host", "remove-build-host"):
                with self.store.db:
                    result = self.store.configure_build_host(name, data)
                self.build_hosts.configure(self.store.build_hosts())
                self.notify_build_hosts()
                return result
            if name == "check-build-host":
                host = integer(data.get("host"), "host")
                self.build_hosts.refresh(host)
                self.build_hosts_changed.notify_all()
                return {"id": host}
            if name == "delete":
                return self.delete_task(self.store.command_task(data)["id"])
            with self.store.db:
                result = self.store.command(name, data, self.workspace)
            if name == "halt":
                for _, control in [*self.active.values(), *self.submissions.values()]:
                    control.cancel()
            if name not in ("repos", "list", "show", "chat", "jobs") and (name != "config" or data):
                self.notify()
            return result

    def delete_task(self, task_id):
        if task_id in self.deleting:
            raise Invalid("This task is already being deleted.")
        if task_id in self.publishing_remote:
            raise Invalid("A GitHub write is in progress and may take effect. "
                          "Check the pull request after the request finishes before deleting the task.")
        # Keep deletion visible while the wait releases the scheduler lock. A
        # canceled worker must never hand the task back to a fresh control.
        self.deleting.add(task_id)
        try:
            operations = [(job["task"], control) for job, control in self.active.values()]
            for active_task, control in [*operations, *self.submissions.values()]:
                if active_task == task_id:
                    control.cancel()
            self.changed.wait_for(lambda: task_id not in self.publishing_local)
            with self.store.db:
                return self.store.delete_task(task_id)
        finally:
            self.deleting.remove(task_id)
            self.notify()

    def submit(self, data):
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            task = self.store.draft_for_submission(data)
            path, task_id = task["repository"], task["id"]
            if path in self.submissions:
                raise Invalid("Another submission is in progress in this checkout. Retry shortly.")
            options = draft_values({
                "priority": data.get("priority", task["priority"]),
                "revision": data.get("revision", task["revision"]),
                "branch": task["branch"],
                "auto_merge": data.get("auto_merge", bool(task["auto_merge"])),
            })
            saved = self.store.branch_reservation(task_id)
            control = Control()
            self.submissions[path] = (task_id, control)

        timer = threading.Timer(SUBMISSION_TIMEOUT, control.cancel)
        run_git = partial(git, run=partial(control.run, "git"))
        try:
            timer.start()
            checkout = self.workspace.checkout(path, run_git)
            repository = Repository(checkout, run_git=run_git)
            probe_git = partial(git, run=partial(control.run, "git", timeout=SUBMISSION_REMOTE_TIMEOUT))
            warning = None
            try:
                remote = repository.remote_heads(run_git=probe_git)
            except (Invalid, subprocess.TimeoutExpired):
                control.check()
                remote = {}
                warning = ("Remote branch availability could not be checked. "
                           "Zavod will check it again when you create a pull request.")
            # Revalidate the editable draft after checking the remote.
            with self.changed:
                control.check()
                self.check_submission(data, task)
                reserved = self.store.reserved_branches(path)
            requested = options["branch"]
            request = [requested, None if requested else task["title"], options["revision"]]
            recovered = None
            if saved and saved["request"] == request and self.workspace.owns_task_branch(
                checkout, saved["branch"], saved["revision"], saved["marker"], run_git
            ):
                recovered = saved["branch"]
            branch = self.workspace.task_branch(checkout, task["title"], requested, reserved | remote.keys(),
                                                recovered, run_git)
            if branch == recovered:
                revision = saved["revision"]
                marker = saved["marker"]
            else:
                revision = self.workspace.resolve_revision(checkout, options["revision"], run_git)
                marker = f"Zavod reservation {uuid.uuid4().hex}"
                # Commit the reservation before entering Git. No scheduler lock or
                # database transaction is held while a ref hook runs.
                with self.changed, self.store.db:
                    control.check()
                    self.check_submission(data, task)
                    self.store.save_branch_reservation(
                        task_id, dict(branch=branch, revision=revision, request=request, marker=marker))
                self.workspace.create_task_branch(checkout, branch, revision, marker, run_git)
            if not self.workspace.owns_task_branch(checkout, branch, revision, marker, run_git):
                raise Invalid(f"Could not verify the reservation for {branch!r}. Check the branch and retry.")
            with self.changed, self.store.db:
                control.check()
                self.check_submission(data, task)
                result = self.store.queue_submission(task, options["priority"], branch, revision,
                                                     auto_merge=options["auto_merge"])
                if warning:
                    self.store.message(task_id, "scheduler", warning, revision)
                    result["warning"] = warning
                self.notify()
                return result
        except (Invalid, Interrupted) as error:
            if control.stopped:
                with self.changed:
                    if self.closing:
                        raise ShuttingDown("Server is shutting down") from error
                raise Invalid("Submission interrupted or timed out. Retry the draft.") from error
            raise
        finally:
            timer.cancel()
            with self.changed:
                del self.submissions[path]
                self.changed.notify_all()

    def check_submission(self, data, task):
        if self.store.draft_for_submission(data) != task:
            raise Invalid("The draft changed during submission. Submit the updated draft.")

    def reserve_publication_branch(self, task, remote, *, control=None, run_git=git):
        path = task["repository"]
        local = local_branches(path, run_git)
        with self.changed:
            reserved = self.store.reserved_branches(path)
        branch = alternate_task_branch(path, task["title"], task["branch"], local | reserved | remote.keys())
        with self.changed, self.store.db:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if control is not None:
                if task["id"] in self.deleting:
                    raise Interrupted()
                control.check()
            self.store.delivered_task(task["id"], path, task["revision"])
            if path in self.submissions or self.store.reserved_branches(path) != reserved:
                raise Invalid("Task branch reservations changed. Retry creating the pull request.")
            self.store.set_publication_branch(task, branch)
            self.invalidate_repository(path)
            self.notify()
        return branch

    def repository_command(self, name, data):
        with self.changed:
            path = self.store.select_repository(nonempty(data.get("repo"), "repo"))
            lock = self.repository_locks[path]
        # Git and the hosting service can take time. Only serialize work on this checkout.
        with lock:
            with self.changed:
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                self.store.select_repository(path)
                if name == "repository-status":
                    tasks = self.store.delivered_tasks(path)
                    history_start = self.repository_history_starts.get(path)
                elif name != "merge-pr":
                    task = self.store.delivered_task(data.get("task"), path, data.get("revision"))
            repository = Repository(self.workspace.checkout(path))
            recover_local_publication(repository.path, run_git=git)
            base = data.get("base")
            merged = []
            if name == "repository-status":
                result, landed, next_history_start = repository.status(tasks, history_start=history_start)
                merged = [(publication_branch(task), task["revision"]) for task in landed]
            elif name == "resolve-conflicts":
                target, pull, repository_id = repository.conflict_target(task, data.get("project"), base)
                with self.changed:
                    if self.closing:
                        raise ShuttingDown("Server is shutting down")
                    self.store.select_repository(path)
                    task = self.store.delivered_task(task["id"], path, task["revision"])
                    with self.store.db:
                        job = self.store.queue_conflict_resolution(task, repository.project, base, target, pull,
                                                                   repository_id=repository_id)
                    self.invalidate_repository(path)
                    self.notify()
                    return job
            elif name == "merge-pr":
                number = integer(data.get("number"), "number")
                if number <= 0:
                    raise Invalid("Choose a positive pull request number.")
                revision = data.get("revision")
                result, branch = repository.merge_pull(number, data.get("project"), base, revision)
                if branch is not None:
                    merged.append((branch, revision))
            else:
                expected_pull = None
                if name == "update-pr":
                    expected_pull = {"number": integer(data.get("number"), "number"),
                                     "revision": data.get("pull_revision")}
                result = repository.integrate(name, task, data.get("project"), base, expected_pull=expected_pull,
                                              reserve_publication_branch=self.reserve_publication_branch)
                if name == "merge-branch":
                    merged.append((publication_branch(task), task["revision"]))
            with self.changed:
                with self.store.db:
                    updated = sum(self.store.mark_merged(path, branch, revision) for branch, revision in merged)
                    if name == "create-pr" and task["conflict_pull"]:
                        # Creation can replace a closed pin even when it reuses the same branch name.
                        self.store.clear_conflict_pull(task)
                if name == "repository-status":
                    if next_history_start is None:
                        self.repository_history_starts.pop(path, None)
                    else:
                        self.repository_history_starts[path] = next_history_start
                    if updated:
                        self.notify()
                    return result
            try:
                # Mark the merged delivery before scanning so a squash or rebase is already accounted for.
                if name in ("merge-branch", "merge-pr"):
                    result.update(self.schedule_post_merge_conflicts(repository, path, base, result["revision"]))
            finally:
                linked = self.linked_checkouts(path)
                with self.changed:
                    self.invalidate_repository(path, linked=linked)
                    self.notify()
            return result

    def schedule_post_merge_conflicts(self, repository, path, base, merged_revision, *, run_git=git, automatic=False,
                                      check=None, destination=None):
        with self.changed:
            if not self.store.config()["auto_resolve_conflicts"]:
                return {}
            tasks = self.store.delivered_tasks(path)
        if not tasks:
            return {}
        try:
            status = repository.conflicts_after_merge(tasks, base, merged_revision, run_git=run_git, automatic=automatic,
                                                      check=check, destination=destination)
        except MergePending:
            raise
        except Invalid as error:
            return {"conflict_check_error": str(error)}
        result = {}
        if status.check_error is not None:
            result["conflict_check_error"] = str(status.check_error)
        if not status.conflicts:
            return result

        with self.changed, self.store.db:
            if check is not None:
                check()
            if not self.store.config()["auto_resolve_conflicts"] or path not in self.store.repositories():
                return result
            # Tasks can be deleted or change state while Git and GitHub are being queried.
            delivered = {task["id"]: task["revision"] for task in self.store.delivered_tasks(path)}
            queued = []
            for task in status.conflicts:
                if delivered.get(task["id"]) != task["revision"]:
                    continue
                self.store.queue_conflict_resolution(task, repository.project, base, status.tip, task.get("pull"),
                                                     repository_id=status.repository_id, automatic=True)
                queued.append(task["id"])
            if queued:
                result["conflict_resolution_tasks"] = queued
        return result

    def notify(self):
        self.serial += 1
        self.changed.notify_all()
        self.build_hosts_changed.notify_all()

    def linked_checkouts(self, path):
        try:
            worktrees = git(path, "worktree", "list", "--porcelain", "-z", absent_status=129, preserve_output=True)
            if worktrees is not None:
                return {record.partition("\0")[0].removeprefix("worktree ")
                        for record in worktrees.split("\0\0") if record.startswith("worktree ")}
            # Older Git prints raw worktree paths, which can contain newlines.
            # Use the Git directory identity of registered checkouts instead.
            common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", preserve_output=True)
        except (Invalid, OSError):
            return set()
        with self.changed:
            repositories = self.store.repositories()
        linked = set()
        for checkout in repositories:
            if checkout != path:
                try:
                    if git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir",
                           preserve_output=True) == common:
                        linked.add(checkout)
                except (Invalid, OSError):
                    continue
        return linked

    def invalidate_repository(self, path, *, linked=()):
        self.repository_version += 1
        self.repository_versions[path] = self.repository_version
        if linked:
            for checkout in set(self.store.repositories()).intersection(linked):
                self.repository_versions[checkout] = self.repository_version

    def notify_build_hosts(self):
        self.build_hosts_serial += 1
        self.build_hosts_changed.notify_all()

    def version(self, page):
        version = f"{self.epoch}-{self.serial}"
        if page == "build-hosts":
            return f"{version}-build-hosts-{self.build_hosts_serial}"
        return version

    def view(self, data):
        """One consistent browser view, optionally held until something changes."""
        page = data.get("page", "tasks")
        changed = self.build_hosts_changed if page == "build-hosts" else self.changed
        with changed:
            if data.get("after") == self.version(page):
                changed.wait_for(lambda: self.closing or data["after"] != self.version(page), timeout=20)
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            version = self.version(page)
            if version == data.get("after"):
                return {"version": version}
            config = self.store.config()
            repository = None
            if data.get("repo") is not None:
                selector = nonempty(data["repo"], "repo")
                # Another client may unregister the checkout while a filtered view is open.
                if not self.store.rows("SELECT 1 FROM repositories WHERE path=? AND registered=0", selector):
                    repository = self.store.select_repository(selector)
            scope = {"repo": repository}
            tasks = []
            detail = None
            build_hosts = {}
            if page == "build-hosts":
                build_hosts = {
                    "build_hosts": self.build_hosts.snapshot(),
                    "active_experiments": sum(job["stage"] == "experiment" for job, _ in self.active.values()),
                    "queued_experiments": self.store.one(
                        "SELECT count(*) AS queued FROM jobs WHERE stage='experiment' AND status='queued'")["queued"],
                }
            else:
                tasks = self.store.command("list", {**scope, "include_merged": data.get("include_merged", False)},
                                           self.workspace)
                task_id = data.get("task")
                if not any(task["id"] == task_id for task in tasks):
                    task_id = tasks[-1]["id"] if tasks else None
                if task_id is not None:
                    detail = self.store.command("show", {"task": task_id}, self.workspace)
            return {"version": version, "tasks": tasks, "detail": detail, "config": config,
                    "repositories": self.store.repositories(), "repo": repository,
                    "repository_version": self.repository_version,
                    "repository_versions": dict(self.repository_versions),
                    "counts": self.store.one("""SELECT count(*) FILTER (WHERE status='queued') AS queued,
                                                count(*) FILTER (WHERE status='waiting_input') AS waiting FROM jobs
                                                WHERE (? IS NULL OR repository=?)""", repository, repository),
                    "active": len(self.active), "build_slots": self.build_slots,
                    "thread": self.store.chat(detail["id"]) if page == "tasks" and detail else [],
                    "helper": self.store.chat(None) if page == "helper" else [],
                    "jobs": self.store.command("jobs", scope, self.workspace) if page == "turns" else [],
                    **build_hosts}

    def dispatch(self):
        with self.changed:
            while not self.closing:
                config = self.store.config()
                timeout = None
                if not config["halted"] and len(self.active) < config["parallelism"]:
                    # A deleted turn still owns its slots until its worker exits.
                    active_stages = [job["stage"] for job, _ in self.active.values()]
                    with self.store.db:
                        job = self.store.claim(self.build_slots, active_stages, deleting=self.deleting)
                    if job:
                        control = Control()
                        self.active[job["id"]] = (job, control)
                        model = config["models"][ROLES[job["stage"]]] if job["stage"] != "auto_merge" else None
                        threading.Thread(target=self.work, args=(job, control, model),
                                         name=f"turn-{job['id']}").start()
                        self.notify()
                        continue
                    retry_at = self.store.next_retry_at(deleting=self.deleting)
                    if retry_at is not None:
                        timeout = min(threading.TIMEOUT_MAX, max(0, retry_at - time()))
                self.changed.wait(timeout)

    def work(self, job, control, model):
        turn = job["id"]
        try:
            if job["stage"] == "auto_merge":
                self.auto_merge(job, control)
                return
            with self.changed:
                control.check()
                context = self.store.context(job)
                context["build_slots"] = self.build_slots
            result, revision = self.runner.run(context, control, model=model)
            if job["stage"] == "code_review" and result["action"] == "approve":
                self.finish_code_approval(job, result, revision, context["task"]["branch"], control)
            else:
                with self.changed, self.store.db:
                    control.check()
                    self.store.finish(job, result, revision, draft_snapshot=context["task"])
                if job["merge_target"] and result["action"] != "input":
                    self.release_merge_target(job)
        except Exception as error:
            with self.changed, self.store.db:
                if job["task"] in self.deleting:
                    return
                if isinstance(error, Interrupted) or control.stopped:
                    updated = self.store.db.execute("UPDATE jobs SET status='queued' WHERE id=? AND status='running'",
                                                    (turn,))
                    if updated.rowcount:
                        self.store.message(job["task"], "scheduler", f"Interrupted turn #{turn}; queued for resume.",
                                           job["revision"], turn)
                elif isinstance(error, MergePending):
                    retry_at = time() + GITHUB_MERGE_RETRY_INTERVAL
                    if error.retry_at is not None:
                        retry_at = max(retry_at, error.retry_at)
                    self.store.defer_auto_merge(job, retry_at, str(error))
                else:
                    updated = self.store.db.execute("""UPDATE jobs SET status='failed',error=?
                                                       WHERE id=? AND status='running'""", (str(error), turn))
                    if updated.rowcount:
                        self.store.message(job["task"], "scheduler", f"Turn #{turn} failed: {error}",
                                           job["revision"], turn)
        finally:
            with self.changed:
                del self.active[turn]
                self.notify()

    def finish_code_approval(self, job, result, revision, branch, control):
        task, path = job["task"], job["repository"]
        with self.changed:
            control.check()
            if self.store.has_open_issues(task, after_review=result):
                with self.store.db:
                    self.store.finish(job, result, revision)
                return
            reconciliations = self.store.completed_reconciliations(task)
            lock = self.repository_locks[path]
        # A manual merge can hold the checkout lock while a user hook is running.
        with ExitStack() as cleanup, ExitStack() as locks:
            reconciliation = None

            def reserve_reconciliation_ref():
                nonlocal reconciliation
                if reconciliation is None:
                    # The reservation must survive a rollback of the approval so a
                    # later turn cannot reuse the ref left by an interrupted write.
                    with self.changed, self.store.db:
                        control.check()
                        reconciliation = {"id": self.store.next_id("jobs"), "repository": path}
                    cleanup.callback(self.release_merge_target, reconciliation)
                return self.merge_target_ref(reconciliation)

            while not lock.acquire(timeout=0.1):
                control.check()
            locks.callback(lock.release)
            conflict_target = None
            probe_error = None
            try:
                run_git = guarded_local_git(control)
                checkout = self.workspace.checkout(path, run_git)
                conflict_target = locks.enter_context(repositories.verified_delivery_conflict(
                    checkout, branch, revision, run_git, check=control.check, reconciliations=reconciliations,
                    reserve_reconciliation_ref=reserve_reconciliation_ref))
            except (Invalid, OSError) as error:
                probe_error = error

            with self.changed, self.store.db:
                control.check()
                # A finding opened during the probe takes precedence even if Git failed.
                if probe_error is not None and not self.store.has_open_issues(task, after_review=result):
                    raise probe_error
                queued = self.store.finish(job, result, revision, delivery_conflict_target=conflict_target,
                                           reconciliation_job_id=reconciliation["id"] if reconciliation else None)
            if queued is not None:
                cleanup.pop_all()  # The queued turn now owns the ref.

    def merge_target_ref(self, job):
        return f"{self.merge_target_prefix}{job['id']}"

    def reconcile_merge_targets(self):
        # IDs are global to this state directory. Linked checkouts can share the refs.
        retained = {self.merge_target_ref(job) for job in self.store.rows(
            "SELECT id FROM jobs WHERE merge_target IS NOT NULL AND status!='done'")}
        run_git = guarded_local_git()
        for path in self.store.repositories(include_unregistered=True):
            try:
                checkout = self.workspace.checkout(path, run_git)
                refs = run_git(checkout, "for-each-ref", "--format=%(refname) %(objectname)", self.merge_target_prefix)
                for entry in refs.splitlines():
                    ref, target = entry.split()
                    suffix = ref.removeprefix(self.merge_target_prefix)
                    if suffix.isascii() and suffix.isdecimal() and ref not in retained:
                        run_git(checkout, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "-d", ref, target)
            except (Invalid, OSError) as error:
                logging.getLogger(__name__).warning("Could not reconcile merge targets in %s: %s", path, error)

    def release_merge_target(self, job):
        ref = self.merge_target_ref(job)
        try:
            run_git = guarded_local_git()
            checkout = self.workspace.checkout(job["repository"], run_git)
            run_git(checkout, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "-d", ref)
        except (Invalid, OSError) as error:
            logging.getLogger(__name__).warning("Could not release merge target for turn %s: %s", job["id"], error)

    @contextmanager
    def publish_local(self, path, task_id, control):
        with self.changed:
            if task_id in self.deleting:
                raise Interrupted()
            control.check()
            self.publishing_local.add(task_id)
        try:
            yield control.check
        finally:
            linked = self.linked_checkouts(path)
            with self.changed:
                self.publishing_local.remove(task_id)
                self.invalidate_repository(path, linked=linked)
                self.changed.notify_all()

    @contextmanager
    def publish_remote(self, repository, task_id, control, destination):
        control.check()
        repository.check_auto_merge_write(destination)
        with self.changed:
            if task_id in self.deleting:
                raise Interrupted()
            control.check()
            self.publishing_remote.add(task_id)
        may_have_changed = True
        try:
            yield
        except GitHubError as error:
            may_have_changed = error.is_ambiguous()
            raise
        finally:
            path = str(repository.path)
            linked = self.linked_checkouts(path) if may_have_changed else ()
            with self.changed:
                self.publishing_remote.remove(task_id)
                if may_have_changed:
                    self.invalidate_repository(path, linked=linked)

    def auto_merge(self, job, control):
        path, task_id, revision = job["repository"], job["task"], job["revision"]
        destination = json.loads(job["auto_merge_destination"] or "null")
        scan_revision = job["auto_merge_scan_revision"]
        with self.changed:
            lock = self.repository_locks[path]
        # Serialize with manual integration and post-merge conflict scheduling.
        with lock:
            if scan_revision is None:
                with self.changed, self.store.db:
                    control.check()
                    task = self.store.task(task_id)
                    # Overview can record a landed PR ahead of its merge turn.
                    reconciling = (task["state"] == "merged" and destination is not None
                                   and destination["number"] is not None)
                    if task["revision"] != revision or (task["state"] != "delivered" and not reconciling):
                        self.store.finish_auto_merge(job, "skipped", "The revision is no longer awaiting merge.")
                        return
                    task = self.store.delivered_task(task_id, path, revision, allow_merged=reconciling)

            run_git = guarded_local_git(control)
            repository = Repository(self.workspace.checkout(path, run_git), run_git=run_git)
            recover_local_publication(repository.path, run_git=run_git, check=control.check)
            if scan_revision is not None:
                self.finish_auto_merge_scan(job, repository, destination, scan_revision, run_git, control)
                return

            base, status = repository.auto_merge_status(task, destination, run_git=run_git, check=control.check)
            if reconciling and not status.merged:
                raise MergePending(f"Waiting for GitHub to confirm the merge of PR #{destination['number']}.")
            with self.changed, self.store.db:
                control.check()
                if destination is None:
                    # The project includes the GitHub host. The ID survives a rename or transfer.
                    destination = {"project": repository.project, "repository_id": status.repository_id,
                                   "base": base, "number": None}
                    self.store.pin_auto_merge_destination(job, destination)
                if status.conflicts and self.store.config()["auto_resolve_conflicts"]:
                    self.store.queue_conflict_resolution(task, repository.project, base, status.tip,
                                                         status.conflicts[0].get("pull"),
                                                         repository_id=status.repository_id, automatic=True)
                    self.store.finish_auto_merge(job, "conflicts", "Automatic merge needs conflict resolution and review.")
                    return

            if status.merged:
                # A previous attempt can land the revision before recording its result.
                merged_revision = status.tip
                message = f"Confirmed that the approved revision is already merged into {base}."
            elif status.conflicts:
                raise Invalid("The approved revision has merge conflicts. Resolve them before merging.")
            elif not status.ready:
                raise Invalid("The approved branch or its pull request changed. Check the repository before merging.")
            elif repository.project:
                publish = partial(self.publish_remote, repository, task_id, control, destination)
                pull = status.ready[0].get("pull")
                pinned_number = destination["number"]
                if pinned_number is not None and (not pull or pull["number"] != pinned_number):
                    raise Invalid("The pull request changed since automatic merge started.")
                if pull:
                    number = pull["number"]
                    if pull["revision"] != revision:
                        repository.push_branch(task, previous_revision=pull["revision"], publish=publish, automatic=True)
                else:
                    reserve = partial(self.reserve_publication_branch, control=control, run_git=run_git)
                    created = repository.create_pr(task, base, reserve, publish=publish, automatic=True)
                    number = created["number"]
                    if "branch" in created:
                        task["publication_branch"] = created["branch"]
                with self.changed, self.store.db:
                    control.check()
                    if not pull and task["conflict_pull"]:
                        self.store.clear_conflict_pull(task)
                    if pinned_number is None:
                        destination = {**destination, "number": number}
                        self.store.pin_auto_merge_destination(job, destination)
                result, _ = repository.merge_pull(number, repository.project, base, revision,
                                                  expected_branch=publication_branch(task), publish=publish,
                                                  automatic=True, repository_id=destination["repository_id"])
                merged_revision = result["revision"]
                message = f"Automatically merged pull request #{number} into {base}."
            else:
                publish = partial(self.publish_local, path, task_id, control)
                result = repository.merge_branch(task, base, run_git=run_git, publish=publish, automatic=True,
                                                 control=control)
                merged_revision = result["revision"]
                message = f"Automatically merged the approved revision into local {base}."
                if "hook_error" in result:
                    message += f" The post-merge hook reported an error. {result['hook_error']}"

            with self.changed, self.store.db:
                if task_id in self.deleting:
                    return
                # Checkpoint the landed revision with the state transition. A resumed
                # turn starts at the scan and never submits the merge again.
                self.store.record_auto_merge(job, publication_branch(task), merged_revision, message)
                self.notify()
            self.finish_auto_merge_scan(job, repository, destination, merged_revision, run_git, control)

    def finish_auto_merge_scan(self, job, repository, destination, merged_revision, run_git, control):
        control.check()
        result = self.schedule_post_merge_conflicts(
            repository, job["repository"], destination["base"], merged_revision, run_git=run_git, automatic=True,
            check=control.check, destination=destination)
        with self.changed, self.store.db:
            control.check()
            if "conflict_check_error" in result:
                self.store.message(job["task"], "scheduler", f"Post-merge conflict check: {result['conflict_check_error']}",
                                   job["revision"], job["id"])
            self.store.finish_auto_merge(job, "merged")

    def close(self):
        with self.changed:
            self.closing = True
            for _, control in [*self.active.values(), *self.submissions.values()]:
                control.cancel()
            self.changed.notify_all()
            self.build_hosts_changed.notify_all()
            self.changed.wait_for(lambda: not self.active and not self.submissions)
        self.scheduler.join()
        self.build_hosts.join()
