from collections import defaultdict
from contextlib import ExitStack, contextmanager
from functools import partial
import json
import logging
from pathlib import Path
import subprocess
import tempfile
import threading
from time import time
import uuid

from . import build_hosts, build_transport, builder, cluster_hosts, clusters, prorab, repositories, ydb_deploy
from .models import ModelCatalog, validate_model_choices
from .protocol import MODEL_FIELDS, Invalid, draft_values, integer, nonempty
from .quotas import ProviderQuotas
from .repositories import (GitHubError, MergePending, Repository, guarded_local_git, recover_local_publication,
                           recover_temporary_refs, retry_github_reads)
from .review_diff import decode_task_diff, review_blobs, review_context, review_line_counts, review_preview
from .runner import AgentExit, Control, Interrupted
from .server_info import ApiActivity, server_checkout, server_info, update_checkout
from .ssh_hosts import HostMonitor, host_key
from .workspace import alternate_task_branch, git, local_branches


AUTO_MERGE_RETRY_INTERVAL = 30
PULL_CHECK_INTERVAL = 5 * 60
SUBMISSION_TIMEOUT = 25
SUBMISSION_REMOTE_TIMEOUT = 8
MERGE_REF_TIMEOUT = 8
TASK_DIFF_LIMIT = 512 * 1024


class ShuttingDown(Invalid):
    pass


def merge_ref_git(checkout, *args, **options):
    run = partial(Control().run, "git", timeout=MERGE_REF_TIMEOUT)
    try:
        return git(checkout, *args, run=run, **options)
    except subprocess.TimeoutExpired as error:
        raise Invalid("Git timed out while updating the retained merge target. Retry the operation.") from error


class Service:
    def __init__(self, store, runner, workspace, build_slots):
        self.store = store
        self.runner = runner
        self.workspace = workspace
        self.build_slots = build_slots
        self.api_activity = ApiActivity()
        self.server_checkout = server_checkout()
        self.server_info = server_info(self.server_checkout)
        self.instance = store.config()["instance"]
        self.merge_target_prefix = f"refs/zavod/merge-targets/{self.instance}/"
        self.provider_quotas = ProviderQuotas(runner.codex)
        self.model_catalog = ModelCatalog(runner.codex)
        # Host views read scheduler and probe state under the same lock.
        lock = threading.RLock()
        self.changed = threading.Condition(lock)
        self.build_hosts_changed = threading.Condition(lock)
        self.cluster_hosts_changed = threading.Condition(lock)
        self.active = {}
        self.deleting = set()
        self.publishing_local = set()
        self.publishing_remote = set()
        self.submissions = {}
        self.repository_locks = defaultdict(threading.Lock)
        self.repository_history_starts = {}
        self.pull_history_starts = {}
        self.repository_version = 0
        self.repository_versions = {}
        self.closing = False
        self.epoch = uuid.uuid4().hex
        self.serial = 0
        self.build_hosts_serial = 0
        self.cluster_hosts_serial = 0
        self.builder = builder.Builder(self)
        self.scheduler = threading.Thread(target=self.dispatch, name="scheduler")
        self.pull_control = Control()
        self.head_monitor = threading.Thread(target=self.monitor_heads, name="prorab-heads")
        self.pull_monitor = threading.Thread(target=self.monitor_pulls, name="pull-monitor")
        self.excluded_machines = store.excluded_machines()
        self.build_hosts = HostMonitor(self.build_hosts_changed, self.notify_build_hosts,
                                       lambda: self.closing, store.build_hosts(), "build", build_hosts)
        self.cluster_hosts = HostMonitor(self.cluster_hosts_changed, self.notify_cluster_hosts,
                                         lambda: self.closing, self.cluster_connections(), "cluster", cluster_hosts)

    def start(self):
        recovery_git = guarded_local_git()
        # Pin intent is durable before Git takes a shared writer lock. Recover
        # it before other startup ref writes, even for an unregistered checkout.
        for row in self.store.rows("""SELECT DISTINCT b.repository FROM build_pins p
                                      JOIN build_attempts t ON t.id=p.attempt JOIN builds b ON b.id=t.build"""):
            path = row["repository"]
            try:
                checkout = self.workspace.checkout(path, run_git=recovery_git)
                build_transport.recover_pin_staging(checkout, self.instance, recovery_git)
            except (Invalid, OSError) as error:
                logging.getLogger(__name__).warning("Could not recover Builder source locks in %s: %s", path, error)
        self.reconcile_merge_targets()

        # A claimed merge can create a temporary checkout after unregistering.
        # Release it on restart even if its turn is ineligible to run.
        for path in self.store.repositories(include_unregistered=True):
            try:
                checkout = self.workspace.checkout(path, run_git=recovery_git)
            except Invalid:
                continue
            try:
                recover_temporary_refs(checkout)
            except (Invalid, OSError) as error:
                logging.getLogger(__name__).warning("Could not recover temporary Git refs in %s: %s", path, error)
            try:
                # Release temporary target and delivery checkouts even when the queue is halted
                # or a crash interrupted a scan after its merge was recorded.
                recover_local_publication(checkout, run_git=recovery_git, temporary_only=True)
            except (Invalid, OSError, ValueError) as error:
                logging.getLogger(__name__).warning("Could not recover the temporary Git checkouts for %s: %s", path, error)
        self.scheduler.start()
        self.pull_monitor.start()
        self.head_monitor.start()
        self.build_hosts.start()
        self.cluster_hosts.start()

    def command(self, name, data):
        if name == "provider-quotas":
            return self.provider_quotas.read()
        if name == "model-catalog":
            return self.model_catalog.read()
        if name == "submit":
            return self.submit(data)
        if name == "task-diff":
            return self.task_diff(data)
        if name == "review-pr-comments":
            return self.review_pr_comments(data)
        if name == "review-code" and "delivery_version" in data:
            with self.changed:
                path = self.store.command_task(data)["repository"]
                lock = self.repository_locks[path]
            # Publication may be committing a merge. Reread the task after it
            # releases the checkout, without holding the scheduler lock while waiting.
            with lock, self.changed:
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                with self.store.db:
                    result = self.store.command(name, data, self.workspace)
                if result["decision"] == "changes":
                    self.invalidate_repository(path)
                self.notify()
                return result
        if name == "checkout-status":
            with self.changed:
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                path = self.store.select_repository(nonempty(data.get("repo"), "repo"))
            # This read-only preview must not queue behind remote checks or perform recovery.
            run_git = guarded_local_git(env={"GIT_NO_LAZY_FETCH": "1"})
            checkout = self.workspace.checkout(path, run_git)
            return Repository(checkout, run_git=run_git).checkout_status(run_git=run_git)
        if name == "cleanup-worktree":
            with self.changed:
                task = self.store.command_task(data)
                if task["state"] != "merged":
                    raise Invalid("Only merged tasks are eligible for worktree cleanup.")
                lock = self.repository_locks[task["repository"]]
            with lock:
                with self.changed:
                    if self.closing:
                        raise ShuttingDown("Server is shutting down")
                    self.store.select_repository(task["repository"])
                return self.remove_merged_worktree(task)
        if name in ("repository-status", "set-pr-target", "sync-fork", "merge-branch", "create-pr", "merge-pr",
                    "resolve-conflicts", "update-pr"):
            return self.repository_command(name, data)
        catalog = None
        if name == "config" and MODEL_FIELDS.keys() & data.keys():
            # Check the incoming values before taking the scheduler lock. Model-specific
            # validation still uses the merged settings inside the write transaction.
            self.model_catalog.validate_reasoning_overrides(data)
            catalog = self.model_catalog.read()
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if name in ("build", "builds", "trust-builds", "build-environment", "cancel-build", "retry-build"):
                with self.store.db:
                    result = self.builder.command(name, data)
                if name == "build-environment":
                    self.build_hosts.configure(self.store.build_hosts())
                if name != "builds":
                    self.notify()
                if name in ("build", "retry-build") and self.scheduler.is_alive():
                    # Acknowledging a queued request promises that its source remains
                    # available even if the caller moves the last ordinary Git ref.
                    self.changed.wait_for(lambda: self.closing or self.builder.source_retained(result["build"])
                                          or self.store.one("SELECT status FROM build_requests WHERE id=?",
                                                            result["request"])["status"] != "pending")
                    if self.closing:
                        raise ShuttingDown("Server is shutting down")
                return result
            if name in ("add-cluster", "edit-cluster", "remove-cluster", "confirm-cluster-cleanup"):
                with self.store.db:
                    result = clusters.configure(self.store, name, data, self.cluster_snapshot())
                self.update_excluded_machines(reconfigure=True)
                self.notify()
                return result
            if name in ("add-cluster-host", "edit-cluster-host", "remove-cluster-host"):
                with self.store.db:
                    result = self.store.configure_host(name, data)
                self.cluster_hosts.configure(self.cluster_connections())
                self.notify_cluster_hosts()
                return result
            if name in ("add-build-host", "edit-build-host", "remove-build-host"):
                with self.store.db:
                    result = self.store.configure_host(name, data)
                self.build_hosts.configure(self.store.build_hosts())
                if self.update_excluded_machines():
                    self.notify_cluster_hosts()
                self.notify_build_hosts()
                return result
            if name in ("check-build-host", "check-cluster-host"):
                host = integer(data.get("host"), "host")
                monitor = self.build_hosts if name == "check-build-host" else self.cluster_hosts
                monitor.refresh(host)
                monitor.changed.notify_all()
                return {"id": host}
            if name == "delete":
                # Check before cancellation under the scheduler lock. Drafts never wait for publication.
                result, deleted_jobs = self.delete_task(self.store.task_for_deletion(data))
            else:
                deleted_jobs = []
                with self.store.db:
                    result = self.store.command(name, data, self.workspace)
                    if catalog is not None:
                        validate_model_choices(data, result, catalog)
                    if name == "config":
                        result.update(self.experiment_status())
                if name in ("show", "jobs"):
                    self.describe_clusters(result["turns"] if name == "show" else result)
                if name in ("config", "halt", "resume"):
                    result.update(self.server_info)
                if name == "halt":
                    self.builder.cancel(keep_pinning=True)
                    for _, control in [*self.active.values(), *self.submissions.values()]:
                        control.cancel()
                if name == "halt" or (name == "config" and not result["auto_resolve_conflicts"]):
                    self.pull_control.cancel()
                if name == "prorab":
                    if data.get("action", "show") != "show":
                        self.notify()
                    return self.describe_prorab(result)
                if name not in ("repos", "list", "show", "chat", "jobs") and (name != "config" or data):
                    self.notify()
        if deleted_jobs:
            self.release_deleted_merge_targets(deleted_jobs)
        return result

    def review_pr_comments(self, data):
        def snapshot():
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            task = self.store.command_task(data)
            self.store.check_review_target(task, data)
            path = task["repository"]
            publication, = self.store.delivered_tasks(path, review_task=task["id"])
            return path, self.store.pr_target(path), publication

        with self.changed:
            path, preference, publication = snapshot()
        repository = Repository(self.workspace.checkout(path))
        repository.configure_destination(*preference)
        result = repository.review_pr_comments(publication, data["base"], data.get("pull"))
        with self.changed:
            if snapshot() != (path, preference, publication):
                raise Invalid("The publication changed. Refresh the pull request list.")
        return result

    def task_diff(self, data):
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            task = self.store.command_task(data)
            if task["state"] == "draft" or not task["base"] or not task["revision"]:
                raise Invalid("Submit the task to compare its commits.")
            if task["repository"] not in self.store.repositories():
                raise Invalid("Add the repository again to view changes.")
            if data.get("base") != task["base"] or data.get("revision") != task["revision"]:
                raise Invalid("The task comparison has changed. Refresh the task.")

            structured = data.get("structured") is True or "context" in data
            annotations = self.store.review_files(task) if structured else []

        # Compare the saved commits outside the scheduler lock. Neither checkout needs to be clean.
        run_git = guarded_local_git()
        checkout = self.workspace.checkout(task["repository"], run_git)
        with tempfile.NamedTemporaryFile() as output:
            options = ("--numstat", "-z", "--patch") if structured else ()
            run_git(checkout, "-c", "core.quotePath=false", "diff", *options, "--src-prefix=a/", "--dst-prefix=b/",
                    "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--full-index",
                    "--ignore-submodules=none", "--submodule=short", f"--output={output.name}",
                    task["base"], task["revision"], "--")
            if structured:
                preview = review_preview(output, annotations, TASK_DIFF_LIMIT)
                blobs = review_blobs(preview)
                if "context" in data:
                    return review_context(checkout, blobs, data["context"], TASK_DIFF_LIMIT)
                if blobs:
                    try:
                        preview["line_counts"] = review_line_counts(checkout, run_git, blobs)
                    except Invalid as error:
                        # A failed context lookup must not hide the patch itself.
                        logging.getLogger(__name__).warning("Could not count review lines: %s", error)
                # Only inspect local remote URLs here. Authentication and discovery are on demand.
                try:
                    if Repository(checkout, run_git=run_git).hosted_remotes(run_git=run_git):
                        preview["hosted"] = True
                except ValueError:
                    pass  # A broken remote must not prevent reviewing the local comparison.
                return preview
            patch = output.read(TASK_DIFF_LIMIT + 1)
        return {"diff": decode_task_diff(patch[:TASK_DIFF_LIMIT]), "truncated": len(patch) > TASK_DIFF_LIMIT}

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
                jobs = self.store.rows("SELECT id,repository FROM jobs WHERE task=? AND merge_target IS NOT NULL", task_id)
                inactive = [job for job in jobs if job["id"] not in self.active]
                return self.store.delete_task(task_id), inactive
        finally:
            self.deleting.remove(task_id)
            self.notify()

    def submit(self, data, *, managed=None, worker=None):
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if worker is not None:
                worker.check()
            task = self.store.draft_for_submission(data)
            prorab.check_submission(self.store, task, managed)
            path, task_id = task["repository"], task["id"]
            for setting in ("human_design_review", "human_code_review"):
                if setting in data and draft_values({setting: data[setting]})[setting] != bool(task[setting]):
                    raise Invalid(f"The {setting.replace('_', ' ')} setting has changed. Review the draft and submit it again.")
            if "expected_auto_merge" in data:
                expected = data["expected_auto_merge"]
                if type(expected) is not bool:
                    raise Invalid("expected_auto_merge must be a boolean")
                if expected != bool(task["auto_merge"]):
                    raise Invalid("The automatic merge setting has changed. Refresh and review the draft before retrying.")
            if path in self.submissions:
                if managed:
                    raise Interrupted()
                raise Invalid("Another submission is in progress in this checkout. Retry shortly.")
            options = draft_values({
                "priority": data.get("priority", task["priority"]),
                "revision": data.get("revision", task["revision"]),
                "branch": task["branch"],
                "auto_merge": data.get("auto_merge", bool(task["auto_merge"])),
            })
            saved = self.store.branch_reservation(task_id)
            upstream_id, fork_identity = self.store.pr_target(path)
            # Halt and deletion cancel both controls under this lock. The submission deadline
            # cancels only Git, so a timeout fails the turn instead of requeuing it as interrupted.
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
                remote = repository.submission_heads(upstream_id, fork_identity, run_git=probe_git)
            except (Invalid, subprocess.TimeoutExpired):
                control.check()
                remote = {}
                warning = ("Remote branch availability could not be checked. "
                           "Zavod will check it again when you create a pull request.")
            if remote is None:
                remote = {}
                warning = ("Zavod will verify the publishing remote and check branch availability "
                           "when you create a pull request.")
            # Revalidate the editable draft after checking the remote.
            with self.changed:
                control.check()
                self.check_submission(data, task, managed)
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
                    self.check_submission(data, task, managed)
                    self.store.save_branch_reservation(
                        task_id, dict(branch=branch, revision=revision, request=request, marker=marker))
                self.workspace.create_task_branch(checkout, branch, revision, marker, run_git)
            if not self.workspace.owns_task_branch(checkout, branch, revision, marker, run_git):
                raise Invalid(f"Could not verify the reservation for {branch!r}. Check the branch and retry.")
            with self.changed, self.store.db:
                control.check()
                self.check_submission(data, task, managed)
                # An occupied path on a new task's first turn is never a legacy checkout.
                self.workspace.reserve_worktree(task)
                result = self.store.queue_submission(task, options["priority"], branch, revision,
                                                     auto_merge=options["auto_merge"])
                if managed:
                    self.store.db.execute("UPDATE jobs SET status='done',outcome='submitted',result_revision=? WHERE id=?",
                                          (revision, managed["id"]))
                    prorab.task_event(self.store, task_id, "submitted", revision, managed["id"])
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
                    if worker is not None and not worker.stopped:
                        raise Invalid("Submission timed out. Retry the submission turn.") from error
                raise Invalid("Submission interrupted or timed out. Retry the draft.") from error
            raise
        finally:
            timer.cancel()
            with self.changed:
                del self.submissions[path]
                self.changed.notify_all()

    def check_submission(self, data, task, managed=None):
        prorab.check_submission(self.store, task, managed)
        if self.store.draft_for_submission(data) != task:
            raise Invalid("The draft changed during submission. Submit the updated draft.")

    def reserve_publication_branch(self, task, occupied, target, prefix, *, previous_publications, control=None, run_git=git):
        path = task["repository"]
        local = local_branches(path, run_git)
        with self.changed:
            reserved = self.store.reserved_branches(path)
        branch = alternate_task_branch(path, task["title"], task["branch"], local | reserved | occupied)
        with self.changed, self.store.db:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if control is not None:
                if task["id"] in self.deleting:
                    raise Interrupted()
                control.check()
            current = self.store.delivered_task(task["id"], path, task["revision"])
            if (path in self.submissions or self.store.reserved_branches(path) != reserved
                    or current["publication_branches"][target] != task["publication_branches"][target]):
                raise Invalid("Task branch reservations changed. Retry creating the pull request.")
            self.store.set_publication_branch(current, branch, target=target, head=prefix + branch,
                                              previous_publications=previous_publications)
            self.invalidate_repository(path)
            self.notify()
        return branch

    def remember_pr_commit(self, task, revision):
        with self.changed, self.store.db:
            self.store.remember_pr_commit(task, revision)

    def repository_command(self, name, data):
        with self.changed:
            path = self.store.select_repository(nonempty(data.get("repo"), "repo"))
            lock = self.repository_locks[path]
        # Git and the hosting service can take time. Only serialize work on this checkout.
        with lock, ExitStack() as fetch_refs:
            with self.changed:
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                self.store.select_repository(path)
                upstream_id, fork_identity = self.store.pr_target(path)
                if name == "repository-status":
                    tasks = self.store.delivered_tasks(path, include_publications=True)
                    history_start = self.repository_history_starts.get(path)
                elif name == "merge-pr":
                    tasks = self.store.delivered_tasks(path, include_retired=True)
                    withdrawn = self.store.withdrawn_publications(path)
                elif name in ("merge-branch", "create-pr", "resolve-conflicts", "update-pr"):
                    task = self.store.delivered_task(data.get("task"), path, data.get("revision"))
            repository = Repository(self.workspace.checkout(path))
            recover_local_publication(repository.path, run_git=guarded_local_git())
            project = data.get("project")
            source_project = data.get("source_project")
            if name == "set-pr-target":
                upstream_id, fork_identity = repository.pr_preference(project, source_project, upstream_id, fork_identity)
                with self.changed, self.store.db:
                    if self.closing:
                        raise ShuttingDown("Server is shutting down")
                    self.store.select_repository(path)
                    self.store.set_pr_target(path, upstream_id, fork_identity)
                    self.repository_history_starts.pop(path, None)
                    self.invalidate_repository(path)
                    self.notify()
                return {"project": project}
            if name == "sync-fork":
                result = repository.sync_fork(source_project, data.get("upstream_project"), upstream_id, fork_identity)
                linked = self.linked_checkouts(path)
                with self.changed:
                    self.invalidate_repository(path, linked=linked)
                    self.notify()
                return result
            origin_confirmation = data.get("origin_confirmation")
            if name != "repository-status":
                repository.configure_destination(upstream_id, fork_identity)
                repository.check_project(project, source_project, origin_confirmation=origin_confirmation)
            base = data.get("base")
            merged = []
            if name == "repository-status":
                result, branch_status = repository.status(
                    tasks, history_start=history_start, upstream_id=upstream_id, fork_identity=fork_identity,
                    origin_confirmation=origin_confirmation)
                merged = [(task["branch"], task["revision"]) for task in branch_status.merged]
            elif name == "resolve-conflicts":
                target, pull = repository.conflict_target(task, base, fetch_refs)
                pin = repository.pull_pin(base, pull)
                job, = self.queue_conflict_resolutions(path, base, target, [(task, pin)])
                return job
            elif name == "merge-pr":
                number = integer(data.get("number"), "number")
                if number <= 0:
                    raise Invalid("Choose a positive pull request number.")
                revision = data.get("revision")
                details = repository.destination_details()
                result, merged = repository.merge_pull(
                    number, base, revision, repository_id=details["id"] if details else None, deliveries=tasks,
                    withdrawn=withdrawn)
            else:
                destination = None
                enable_jobs = ()

                def remember_creation(head):
                    nonlocal destination, enable_jobs
                    # The POST may succeed without returning a number. Use the actual reserved ref.
                    with self.changed, self.store.db:
                        if head is None:
                            del destination["creating_head"]
                            self.store.save_auto_merge_destinations(enable_jobs, destination)
                            return
                        destination = repository.pull_pin(base, {"number": None, "creating_head": head,
                                                                "project": repository.project,
                                                                "source_id": repository.source_details["id"]})
                        if repository.original_target:
                            destination["publishing_id"] = destination["source_id"]
                        enable_jobs = self.store.pin_manual_auto_merge(task, destination)

                expected_pull = None
                if name == "update-pr":
                    expected_pull = {"number": integer(data.get("number"), "number"),
                                     "revision": data.get("pull_revision")}
                result = repository.integrate(name, task, base, expected_pull=expected_pull,
                                              reserve_publication_branch=self.reserve_publication_branch,
                                              remember_pr_commit=self.remember_pr_commit,
                                              remember_creation=remember_creation)
                if name == "merge-branch":
                    merged.append((task["branch"], task["revision"]))
            with self.changed:
                with self.store.db:
                    if name == "repository-status":
                        for published_task, pin in branch_status.published_heads + branch_status.recovered_updates:
                            self.store.remember_pull(published_task, pin)
                    merged_tasks = []
                    for branch, revision in merged:
                        merged_tasks.extend(self.store.mark_merged(path, branch, revision))
                    if name in ("create-pr", "update-pr"):
                        pull = {"number": result["number"], "revision": result.pop("pull_revision")}
                        pin = repository.pull_pin(base, pull)
                        if name == "create-pr":
                            pin["single_commit"] = True
                            if destination is not None:
                                # Pin before preparation so even a failed rules read leaves a retryable request.
                                destination.update(pin, head=destination.pop("creating_head"), enable_auto_merge=True)
                                self.store.save_auto_merge_destinations(enable_jobs, destination)
                        self.store.remember_pull(task, pin)
                if name == "repository-status":
                    if branch_status.next_history_start is None:
                        self.repository_history_starts.pop(path, None)
                    else:
                        self.repository_history_starts[path] = branch_status.next_history_start
                    if merged_tasks:
                        self.notify()
            for merged_task in merged_tasks:
                self.remove_merged_worktree(merged_task)
            if name == "repository-status":
                return result
            try:
                if name == "create-pr" and task["auto_merge"]:
                    if task["autonomous"]:
                        result["warning"] = "Automatic merge is handled by the scheduled Prorab merge turn."
                    elif pin["revision"] != task["revision"]:
                        result["warning"] = ("GitHub auto-merge was left off because Zavod must recheck "
                                             "the squash against the target.")
                    elif destination is None:
                        result["warning"] = ("Check auto-merge on GitHub. The target repository does not report "
                                             "auto-merge as enabled.")
                    else:
                        publish = partial(self.publish_remote, repository, task["id"], Control(), destination,
                                          manual_revision=task["revision"], origin_confirmation=origin_confirmation,
                                          enable_jobs=enable_jobs)
                        try:
                            repository.enable_pull_auto_merge(pin, destination["head"], publish=publish)
                            result["auto_merge"] = True
                        except Invalid as error:
                            if enable_jobs and isinstance(error, MergePending) and destination.get("enable_auto_merge"):
                                retry_at = max(time() + AUTO_MERGE_RETRY_INTERVAL, error.retry_at or 0)
                                with self.changed, self.store.db:
                                    self.store.save_auto_merge_destinations(enable_jobs, destination, retry_at=retry_at,
                                                                            reason=str(error))
                            result["warning"] = f"Check auto-merge on GitHub. {error}"
                # Mark the merged delivery before scanning so a squash or rebase is already accounted for.
                if name in ("merge-branch", "merge-pr"):
                    result.update(self.schedule_post_merge_conflicts(repository, path, base, result["revision"], fetch_refs))
            finally:
                linked = self.linked_checkouts(path)
                with self.changed:
                    self.invalidate_repository(path, linked=linked)
                    self.notify()
            return result

    def remove_merged_worktree(self, task, control=None):
        # All callers hold the repository lock. Revalidate after the merge
        # transaction or a retry's wait, then keep deletion behind this write.
        path = self.workspace.task_worktree(task)
        task_id = task["id"]
        result = {"task": task_id, "revision": task["revision"], "path": str(path)}
        try:
            with self.changed:
                current = self.store.task(task_id)
                if (task_id in self.deleting or current["state"] != "merged"
                        or any(current[key] != task[key] for key in ("repository", "branch", "revision"))):
                    raise Invalid("The task is no longer eligible for worktree cleanup.")
                self.publishing_local.add(task_id)
            try:
                result["outcome"] = self.clean_task_checkout(current, path, control)
            finally:
                with self.changed:
                    self.publishing_local.remove(task_id)
                    self.changed.notify_all()
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).warning("Could not remove merged task worktree %s: %s", path, error)
            result.update(outcome="kept", reason=str(error))
        return result

    def clean_task_checkout(self, task, path, control):
        if path.is_symlink() or (path / ".git").is_symlink():
            raise Invalid("The managed worktree path is a symbolic link.")
        run_git = guarded_local_git(control)
        repo = self.workspace.checkout(task["repository"], run_git)
        if not path.exists():
            self.workspace.check_worktree_absent(task, repo, path, run_git)
            return "absent"

        def check_checkout(checkout):
            self.workspace.validate_worktree(repo, checkout, run_git)
            try:
                head, untracked = repositories.check_merge_checkout(checkout, task["branch"], run_git=run_git)
            except repositories.DirtyMergeCheckout as error:
                raise Invalid("The worktree has local changes or untracked files.") from error
            if head != task["revision"]:
                raise Invalid("The worktree changed since approval.")
            if untracked:
                raise Invalid(f"The worktree contains extra files, including {min(untracked)!r}.")
            repositories.check_index_flags(checkout, run_git)

        check_checkout(path)
        owner = self.workspace.worktree_owner(task, path, run_git)
        common = Path(run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        if Path(owner.registration).parent != common / "worktrees":
            raise Invalid("The task is not a linked worktree of the registered repository.")
        # Git removes ignored files even without --force. Separate the checkout
        # from saves to its original path before checking it one last time.
        isolated = path.with_name(f".{path.name}-{uuid.uuid4().hex}")
        try:
            owner.move_checkout(path, isolated)
            check_checkout(isolated)
            repositories.remove_isolated_worktree(isolated, task["branch"], task["revision"], run_git, owner)
            return "removed"
        finally:
            try:
                if isolated.exists():
                    # The automatic merge's control may already be cancelled.
                    restore_git = guarded_local_git()
                    owner.check_checkout(isolated, Path(restore_git(isolated, "rev-parse", "--absolute-git-dir")))
                    owner.move_checkout(isolated, path)
            except (OSError, ValueError) as error:
                raise Invalid(f"Could not restore {path} from {isolated}: {error}") from error

    def monitor_heads(self):
        while True:
            with self.changed:
                if self.changed.wait_for(lambda: self.closing, timeout=30):
                    return
                paths = [] if self.store.config()["halted"] else prorab.enabled(self.store)
            for path in paths:
                try:
                    revision = self.workspace.resolve_revision(path, None, merge_ref_git)
                except (Invalid, OSError):
                    continue
                with self.changed, self.store.db:
                    if self.closing:
                        return
                    if prorab.observe_head(self.store, path, revision):
                        self.notify()

    def monitor_pulls(self):
        while True:
            with self.changed:
                if self.changed.wait_for(lambda: self.closing, timeout=PULL_CHECK_INTERVAL):
                    return
                paths = self.store.repositories()
            for path in paths:
                try:
                    self.check_pulls(path)
                except Interrupted:
                    break
                except Exception:
                    logging.getLogger(__name__).exception("Could not check pull requests in %s", path)

    def check_pulls(self, path, *, update=None, worker=None):
        with ExitStack() as fetch_refs:
            with self.changed:
                config = self.store.config()
                if self.closing or config["halted"] or not config["auto_resolve_conflicts"]:
                    return
                # Never wait for the checkout lock while holding the scheduler lock.
                lock = self.repository_locks[path]
                if path not in self.store.repositories():
                    return
                if not lock.acquire(blocking=False):
                    if update:
                        raise MergePending("Waiting for checkout publication to finish")
                    return
                fetch_refs.callback(lock.release)
                control = worker or Control()
                if worker is None:
                    self.pull_control = control
                preference = self.store.pr_target(path)
                tasks = self.store.periodic_pull_tasks(path)
                if update:
                    tasks = [task for task in tasks if task["id"] == update["task"] and task["revision"] == update["revision"]]
            if not tasks:
                return
            run_git = guarded_local_git(control)
            repository = Repository(self.workspace.checkout(path, run_git), run_git=run_git)
            repository.configure_destination(*preference)
            if not repository.project:
                return
            base, status, pending = repository.periodic_pull_status(
                tasks, fetch_refs, run_git=run_git, check=control.check, history_start=self.pull_history_starts.get(path))
            self.pull_history_starts[path] = status.next_history_start
            if status.check_error:
                logging.getLogger(__name__).warning("Incomplete PR check in %s: %s", path, status.check_error)
            if status.recovered_updates:
                with self.changed:
                    with self.store.db:
                        for task, pin in status.recovered_updates:
                            self.store.remember_pull(task, pin)
                    self.invalidate_repository(path)
                    self.notify()
            by_id = {task["id"]: task for task in tasks}
            candidates = [(by_id[task_id], pin) for task_id, pin in status.conflict_pins.items()]
            if candidates:
                self.queue_conflict_resolutions(path, base, status.tip, candidates, automatic=True, check=control.check)
            for ready in status.ready:
                task_id = ready.entry["id"]
                if task_id in pending:
                    if by_id[task_id]["autonomous"] and not update:
                        with self.changed, self.store.db:
                            if not self.store.rows("SELECT 1 FROM jobs WHERE task=? AND stage='update_pull' AND status!='done'",
                                                   task_id):
                                revision = by_id[task_id]["revision"]
                                self.store.delivered_task(task_id, path, revision)
                                turn = self.store.enqueue(task_id, "update_pull", revision)
                                self.store.save_auto_merge_destination({"id": turn}, pending[task_id])
                                self.notify()
                        continue
                    if update and pending[task_id] != json.loads(update["auto_merge_destination"]):
                        # A newer resolution or a manually changed PR owns a different lease.
                        continue
                    try:
                        self.update_resolved_pull(repository, by_id[task_id], pending[task_id], ready, status.tip,
                                                  control, run_git)
                    except (Invalid, OSError) as error:
                        if update:
                            raise
                        logging.getLogger(__name__).warning("Could not update PR for task %s: %s", task_id, error)

    def update_resolved_pull(self, repository, task, pin, ready, tip, control, run_git):
        path, task_id, revision = str(repository.path), task["id"], task["revision"]
        destination = {**pin, **pin["auto_update"], "project": repository.project}
        number = pin["number"]
        control.check()
        pr_revision = repository.pr_revision(task, ready, tip, self.remember_pr_commit, run_git=run_git)

        def record_update():
            with self.changed, self.store.db:
                current = self.store.delivered_task(task_id, path, revision)
                updated = repository.pull_pin(pin["base"], {"number": number, "revision": pr_revision})
                self.store.remember_pull(current, updated)
                self.store.message(task_id, "scheduler", f"Confirmed reviewed conflict resolution on PR #{number}.", revision)

        @contextmanager
        def publish():
            with self.publish_pull_update(repository, task, control, destination):
                with self.changed:
                    control.check()
                    self.store.select_repository(path)
                    self.store.delivered_task(task_id, path, revision)
                    if task["autonomous"] and not self.store.config()["auto_resolve_conflicts"]:
                        raise Invalid("Automatic conflict resolution was disabled")
                yield
                record_update()

        control.check()
        already_published = ready.entry["pull"]["revision"] == pr_revision
        if already_published:
            # A previous push may have succeeded before its transaction committed.
            record_update()
        else:
            repository.update_pull(pr_revision, ready, tip, publish=publish, automatic=True)
        with self.changed:
            if already_published:
                self.invalidate_repository(path)
            self.notify()

    def schedule_post_merge_conflicts(self, repository, path, base, merged_revision, fetch_refs, *, run_git=git, automatic=False,
                                      check=None, destination=None):
        with self.changed:
            if not self.store.config()["auto_resolve_conflicts"]:
                return {}
            tasks = self.store.delivered_tasks(path)
        if not tasks:
            return {}
        try:
            status = repository.conflicts_after_merge(
                tasks, base, merged_revision, fetch_refs, run_git=run_git, automatic=automatic,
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

        by_id = {task["id"]: task for task in tasks}
        candidates = [(by_id[conflict["id"]], status.conflict_pins.get(conflict["id"]))
                      for conflict in status.conflicts]
        try:
            queued = self.queue_conflict_resolutions(path, base, status.tip, candidates, automatic=True, check=check)
        except Invalid as error:
            return {"conflict_check_error": str(error)}
        if queued:
            result["conflict_resolution_tasks"] = [job["task"] for job in queued]
        return result

    def queue_conflict_resolutions(self, path, base, target, candidates, *, automatic=False, check=None):
        # Reserve durable IDs before running Git. A turn becomes visible only after its ref exists.
        with self.changed:
            if check is not None:
                check()
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            if automatic and not self.store.config()["auto_resolve_conflicts"]:
                return []
            with self.store.db:
                pending = [dict(id=self.store.next_id("jobs"), repository=path) for _ in candidates]
        with ExitStack() as cleanup:
            cleanup.callback(self.release_deleted_merge_targets, pending)
            updates = "".join(f"create {self.merge_target_ref(job)} {target}\n" for job in pending)
            merge_ref_git(path, "update-ref", "--no-deref", "--stdin", input_text=updates)
            queued = []
            with self.changed:
                if check is not None:
                    check()
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                if automatic and (not self.store.config()["auto_resolve_conflicts"] or path not in self.store.repositories()):
                    return []
                self.store.select_repository(path)
                with self.store.db:
                    for (candidate, pin), reservation in zip(candidates, pending):
                        if candidate["id"] in self.deleting:
                            if automatic:
                                continue
                            raise Invalid("The task is being deleted.")
                        try:
                            task = self.store.delivered_task(candidate["id"], path, candidate["revision"])
                        except Invalid:
                            if automatic:
                                continue
                            raise
                        queued.append(self.store.queue_conflict_resolution(
                            task, base, target, pin, job_id=reservation["id"], automatic=automatic))
                queued_ids = {job["id"] for job in queued}
                pending[:] = [job for job in pending if job["id"] not in queued_ids]
                if queued:
                    self.invalidate_repository(path)
                    self.notify()
            return queued

    def merge_target_ref(self, job):
        return f"{self.merge_target_prefix}{job['id']}"

    def reconcile_merge_targets(self):
        # Run before accepting work. IDs are global to this state directory, and
        # multiple registered worktrees can share the same Git refs.
        retained = {self.merge_target_ref(job) for job in self.store.rows(
            "SELECT id FROM jobs WHERE merge_target IS NOT NULL AND status!='done'")}
        for row in self.store.rows("SELECT path FROM repositories"):
            repository = row["path"]
            try:
                checkout = self.workspace.checkout(repository, run_git=merge_ref_git)
                refs = merge_ref_git(checkout, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)",
                                     self.merge_target_prefix, preserve_output=True)
                updates = []
                for line in filter(None, refs.split("\n")):
                    ref, tip, symref = line.split("\t")
                    suffix = ref.removeprefix(self.merge_target_prefix)
                    if not symref and suffix.isascii() and suffix.isdecimal() and ref not in retained:
                        updates.append(f"delete {ref} {tip}\n")
                if updates:
                    merge_ref_git(checkout, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "--stdin",
                                  input_text="".join(updates))
            except (Invalid, OSError) as error:
                logging.getLogger(__name__).warning("Could not reconcile merge targets in %s: %s", repository, error)

    def release_deleted_merge_targets(self, jobs):
        if not jobs:
            return
        repository = jobs[0]["repository"]
        refs = {self.merge_target_ref(job) for job in jobs}
        try:
            checkout = self.workspace.checkout(repository, run_git=merge_ref_git)
            # Skip already released refs while including any left by an interrupted worker cleanup.
            remaining = merge_ref_git(checkout, "for-each-ref", "--format=%(refname)", *refs).splitlines()
            updates = "".join(f"delete {ref}\n" for ref in remaining if ref in refs)
            if updates:
                merge_ref_git(checkout, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "--stdin", input_text=updates)
        except (Invalid, OSError) as error:
            logging.getLogger(__name__).warning("Could not release merge targets in %s: %s", repository, error)

    def release_merge_target(self, job):
        try:
            checkout = self.workspace.checkout(job["repository"], run_git=merge_ref_git)
            merge_ref_git(checkout, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "-d", self.merge_target_ref(job))
        except (Invalid, OSError) as error:
            logging.getLogger(__name__).warning("Could not release merge target for turn %s: %s", job["id"], error)

    def notify(self):
        self.serial += 1
        self.changed.notify_all()
        self.build_hosts_changed.notify_all()
        self.cluster_hosts_changed.notify_all()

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

    def cluster_connections(self):
        hosts = self.store.cluster_hosts()
        for host in hosts:
            if host["expected_machine"] in self.excluded_machines:
                host["blocked"] = True
        return hosts

    def cluster_snapshot(self):
        hosts = self.cluster_hosts.snapshot()
        for host in hosts:
            if host.get("blocked") or host.get("identity", {}).get("machine") in self.excluded_machines:
                host.update(status="host unavailable",
                            error="This machine is registered as a build host or awaiting manual cleanup.")
        return {host["id"]: host for host in hosts}

    def describe_clusters(self, turns):
        inventory = None
        for turn in turns:
            if turn.get("cluster") and turn["status"] == "queued":
                dependencies = self.store.rows("""SELECT r.id,r.status,r.build,r.manual_retry,r.manual_error,b.state,t.log
                    FROM build_requests r
                    JOIN builds b ON r.build=b.id LEFT JOIN build_attempts t ON t.id=b.current WHERE r.job=?""", turn["id"])
                if dependencies:
                    dependency = dependencies[0]
                    turn["build"] = dependency["build"]
                    turn["build_request"] = dependency["id"]
                    if dependency["status"] == "pending":
                        if dependency["manual_retry"] > time():
                            turn["waiting"] = f"Waiting to retry manual ydbd inspection. {dependency['manual_error']}"
                        else:
                            turn["waiting"] = f"Waiting for build #{dependency['build']} ({dependency['state']})"
                            if dependency["state"] in ("waiting", "retrying"):
                                turn["waiting"] += " " + dependency["log"]
                        continue
                if inventory is None:
                    inventory = clusters.inventory(self.store, self.cluster_snapshot())
                reserved = next((item for item in inventory if item["job"] == turn["id"]), None)
                if reserved and reserved.get("manual_cleanup"):
                    turn["waiting"] = "Waiting for operator confirmation in Clusters"
                elif reserved:
                    turn["waiting"] = "Waiting for the previous attempt to finish"
                else:
                    _, turn["waiting"] = clusters.match(turn["cluster"], inventory, turn["repository"])

    def update_excluded_machines(self, *, reconfigure=False):
        machines = self.store.excluded_machines()
        if machines == self.excluded_machines and not reconfigure:
            return False
        self.excluded_machines = machines
        self.cluster_hosts.configure(self.cluster_connections())
        for member in self.store.rows("""SELECT r.job,m.machine FROM reservations r
                                          JOIN cluster_members m ON m.cluster=r.cluster WHERE r.manual_cleanup=0"""):
            if member["machine"] in machines and member["job"] in self.active:
                self.active[member["job"]][1].cancel()
        return True

    def notify_build_hosts(self, host=None, sample=None):
        # Remember aliases across restarts and failed checks. A build server
        # becoming unreachable does not grant permission to deploy there.
        if sample and sample.get("machine"):
            with self.store.db:
                added = self.store.db.execute("INSERT OR IGNORE INTO build_host_machines VALUES(?,?)",
                                              (host, sample["machine"]))
            if added.rowcount and self.update_excluded_machines():
                self.notify_cluster_hosts()
        self.changed.notify_all()
        self.build_hosts_serial += 1
        self.build_hosts_changed.notify_all()

    def notify_cluster_hosts(self, host=None, sample=None):
        if sample and sample.get("identity"):
            identity = sample["identity"]
            hostname = self.cluster_hosts.hosts[host].config["hostname"]
            with self.store.db:
                # Even an unassigned connection can identify a restricted builder's IP.
                added = self.store.db.execute("INSERT OR IGNORE INTO observed_addresses VALUES(?,?,?)",
                                              (host_key(hostname), host_key(identity["address"]), identity["machine"]))
                clusters.remember_addresses(self.store, identity["machine"], hostname, identity["address"])
            if added.rowcount:
                self.update_excluded_machines()
        if self.store.rows("SELECT 1 FROM jobs WHERE status='queued' AND cluster IS NOT NULL LIMIT 1"):
            self.notify()
        self.cluster_hosts_serial += 1
        self.cluster_hosts_changed.notify_all()

    def version(self, page):
        version = f"{self.epoch}-{self.serial}"
        if page == "build-hosts":
            return f"{version}-build-hosts-{self.build_hosts_serial}"
        if page == "clusters":
            return f"{version}-clusters-{self.cluster_hosts_serial}"
        return version

    def effective_build_slots(self, config):
        return self.build_slots if config["allow_local_builds"] else 0

    def experiment_status(self):
        return {
            "build_slots": self.build_slots,
            "active_experiments": sum(job["stage"] == "experiment" for job, _ in self.active.values()),
            "queued_experiments": self.store.one(
                "SELECT count(*) AS queued FROM jobs WHERE stage='experiment' AND status='queued'")["queued"],
        }

    def distributed_experiments(self):
        active = sum("cluster" in job for job, _ in self.active.values())
        queued = self.store.one(
            "SELECT count(*) AS queued FROM jobs WHERE cluster IS NOT NULL AND status='queued'")["queued"]
        return active, queued

    def host_view(self, page, experiments):
        active, queued = self.distributed_experiments()
        if page == "build-hosts":
            builders = self.build_hosts.snapshot()
            for host in builders:
                if builder.observed(host):
                    host["builder_key"] = builder.environment_key(host)
                host.pop("machine", None)
                if settings := self.store.rows("""SELECT workspace,pool,capacity,min_bytes,version
                                                  FROM build_environments WHERE host=?""", host["id"]):
                    host["environment"] = settings[0]
            return {"build_hosts": builders,
                    "active_experiments": experiments["active_experiments"] - active,
                    "queued_experiments": experiments["queued_experiments"] - queued}

        hosts = self.cluster_snapshot()
        inventory = clusters.inventory(self.store, hosts)
        for host in hosts.values():
            if clusters.observed(host):
                host["member_key"] = clusters.member_key(host)
            host.pop("identity", None)
            del host["expected_machine"], host["expected_account"]
        return {"clusters": inventory, "cluster_hosts": list(hosts.values()),
                "active_distributed": active, "queued_distributed": queued}

    def describe_prorab(self, snapshot):
        self.describe_clusters(snapshot["turns"])
        config = self.store.config()
        policy = snapshot["policy"]
        active = sum(job.get("autonomous", 0) for job, _ in self.active.values())
        snapshot["active"] = active
        reasons = [(not policy["enabled"], "Disabled"), (policy["paused"], "Paused"),
                   (config["halted"], "Scheduler halted"), (active >= config["prorab_limit"], "Prorab limit reached"),
                   (len(self.active) >= config["parallelism"], "Waiting for agent capacity"),
                   (snapshot["available"] > time(), "Cooling down")]
        snapshot["waiting"] = next((reason for blocked, reason in reasons if blocked), "")
        running = [f"{job['stage']} #{job['id']}" for job, _ in self.active.values()
                   if job["repository"] == snapshot["repository"] and job.get("autonomous")]
        if running:
            snapshot["waiting"] = "Running " + ", ".join(running)
        for turn in snapshot["turns"]:
            if turn["status"] != "queued":
                continue
            if turn["stage"] == "experiment" and not turn.get("cluster"):
                turn["waiting"] = "Waiting for local build capacity"
            if turn["autonomous"]:
                try:
                    prorab.check_permissions(policy, turn["stage"], turn.get("cluster"))
                    if turn["stage"] == "prorab_submit" and self.store.task(turn["task"])["auto_merge"]:
                        prorab.check_permissions(policy, "auto_merge")
                    if turn.get("cluster") and prorab.uncertain_ydb(self.store, snapshot["repository"]):
                        turn["waiting"] = "Reconcile the uncertain run in Clusters"
                except Invalid as error:
                    turn["waiting"] = str(error)
        return snapshot

    def view(self, data):
        """One consistent browser view, optionally held until something changes."""
        page = data.get("page", "tasks")
        changed = self.changed
        if page == "build-hosts":
            changed = self.build_hosts_changed
        elif page == "clusters":
            changed = self.cluster_hosts_changed
        with changed:
            if data.get("after") == self.version(page):
                changed.wait_for(lambda: self.closing or data["after"] != self.version(page), timeout=20)
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            version = self.version(page)
            if page == "dashboard":
                runtime = self.api_activity.snapshot()
                runtime["scheduler_alive"] = self.scheduler.is_alive()
                if version == data.get("after"):
                    return {"version": version, "dashboard": {"runtime": runtime}}
            if version == data.get("after"):
                return {"version": version}
            experiments = self.experiment_status()
            config = self.store.config() | self.server_info | experiments
            repository = None
            if page != "dashboard" and data.get("repo") is not None:
                selector = nonempty(data["repo"], "repo")
                # Another client may unregister the checkout while a filtered view is open.
                if not self.store.rows("SELECT 1 FROM repositories WHERE path=? AND registered=0", selector):
                    repository = self.store.select_repository(selector)
            scope = {"repo": repository}
            tasks = []
            detail = None
            missing_task = None
            host_info = {"build_slots": self.build_slots}
            if page == "dashboard":
                active, queued = self.distributed_experiments()
                dashboard = self.store.dashboard()
                dashboard.update(runtime=runtime, effective_build_slots=self.effective_build_slots(config),
                                 active_distributed=active, queued_distributed=queued)
                host_info["dashboard"] = dashboard
                counts = {"queued": dashboard["turns"].get("queued", 0),
                          "waiting": dashboard["turns"].get("waiting_input", 0)}
            elif page == "builds":
                host_info["builder"] = self.builder.snapshot()
            elif page in ("build-hosts", "clusters"):
                host_info.update(self.host_view(page, experiments))
            else:
                tasks = self.store.command("list", {**scope, "include_merged": data.get("include_merged", False)},
                                           self.workspace)
                task_id = data.get("task")
                exact_task = data.get("exact_task", False)
                if type(exact_task) is not bool:
                    raise Invalid("exact_task must be a boolean")
                prefer_attention = data.get("prefer_attention", False)
                if type(prefer_attention) is not bool:
                    raise Invalid("prefer_attention must be a boolean")
                if page == "tasks" and exact_task:
                    # A permalink identifies a task independently of the visible queue.
                    if task_id is not None and not self.store.rows(
                            "SELECT 1 FROM tasks WHERE id=?", integer(task_id, "task")):
                        # Older servers can return empty detail just because the filtered queue is empty.
                        missing_task = task_id
                        task_id = None
                elif page == "tasks" and prefer_attention and task_id is None and tasks:
                    # Select from the same snapshot as the sidebar, without loading every task's history.
                    task_id = next((task["id"] for task in reversed(tasks)
                                    if any(group["status"] in ("failed", "waiting_input")
                                           for group in task["turn_summary"])), tasks[-1]["id"])
                elif not any(task["id"] == task_id for task in tasks):
                    task_id = tasks[-1]["id"] if tasks else None
                if task_id is not None:
                    detail = self.store.command("show", {"task": task_id}, self.workspace)
            if page == "prorab" and repository:
                host_info["prorab"] = self.describe_prorab(prorab.snapshot(self.store, repository))
            jobs = self.store.command("jobs", scope, self.workspace) if page == "turns" else []
            self.describe_clusters(jobs)
            if detail:
                self.describe_clusters(detail["turns"])
            if page != "dashboard":
                counts = self.store.one("""SELECT count(*) FILTER (WHERE status='queued') AS queued,
                                           count(*) FILTER (WHERE status='waiting_input') AS waiting FROM jobs
                                           WHERE (? IS NULL OR repository=?)""", repository, repository)
            return {"version": version, "tasks": tasks, "detail": detail, "config": config,
                    "missing_task": missing_task,
                    "repositories": self.store.repositories(), "repo": repository,
                    "repository_version": self.repository_version,
                    "repository_versions": dict(self.repository_versions),
                    "counts": counts,
                    "active": len(self.active),
                    "thread": self.store.chat(detail["id"]) if page == "tasks" and detail else [],
                    "helper": self.store.chat(None) if page == "helper" else [],
                    "jobs": jobs,
                    **host_info}

    def dispatch(self):
        with self.changed:
            while not self.closing:
                config = self.store.config()
                with self.store.db:
                    timeout = self.builder.tick()
                if not config["halted"] and len(self.active) < config["parallelism"]:
                    # A turn can be requeued before its worker releases its control and slots.
                    checked_at = time()
                    active_stages = [job["stage"] for job, _ in self.active.values() if not job.get("cluster")]
                    before_claim = self.store.db.total_changes
                    with self.store.db:
                        job = self.store.claim(self.effective_build_slots(config), active_stages,
                                               deleting=self.deleting, active_ids=self.active, config=config,
                                               cluster_hosts=self.cluster_snapshot(), submitting=self.submissions)
                    if job:
                        control = Control()
                        self.active[job["id"]] = (job, control)
                        threading.Thread(target=self.work, args=(job, control, config),
                                         name=f"turn-{job['id']}").start()
                        self.notify()
                        continue
                    # An expired Prorab batch can enqueue a submission even when
                    # the autonomous limit prevents claiming it on this wake.
                    if self.store.db.total_changes != before_claim:
                        self.notify()
                    retry_at = self.store.next_retry_at(deleting=self.deleting, active_ids=self.active, after=checked_at)
                    deadlines = [due for due in (retry_at, prorab.next_wake(self.store, checked_at)) if due is not None]
                    if deadlines:
                        timeout = min(timeout, threading.TIMEOUT_MAX, max(0.05, min(deadlines) - time()))
                self.changed.wait(timeout)

    def agent_context(self, job, config):
        context = self.store.context(job)
        context["build_slots"] = self.effective_build_slots(config)
        cluster_hosts = self.cluster_snapshot()
        inventory = clusters.inventory(self.store, cluster_hosts)
        context["clusters"] = clusters.capabilities(inventory, job["repository"])
        builders = self.store.allowed_build_hosts(job["repository"], cluster_hosts=cluster_hosts.values())
        if builders is not None:
            context["build_hosts"] = builders
        return context

    def plan(self, job, control, record_settings):
        repo = job["repository"]
        run_git = partial(git, run=partial(control.run, "git", timeout=10))
        checkout = self.workspace.checkout(repo, run_git)
        revision = self.workspace.resolve_revision(checkout, job["revision"], run_git)
        with self.changed, self.store.db:
            control.check()
            current = prorab.state(self.store, repo)
            item = prorab.investigation(self.store, repo, job["investigation"])
            if current["version"] != job["policy_version"] or item["version"] != job["investigation_version"]:
                raise Interrupted()
            if not job["revision"] and not current["head"]:
                prorab.observe_head(self.store, repo, revision)
            job["revision"] = revision
            self.store.db.execute("UPDATE jobs SET revision=? WHERE id=?", (revision, job["id"]))
            self.store.db.execute("UPDATE investigations SET revision=? WHERE id=?", (revision, item["id"]))
            context = self.agent_context(job, self.store.config())
            self.notify()
        result, _ = self.runner.run(context, control, record_settings)
        evidence = None
        unavailable = False
        retry_at = None
        with self.changed:
            control.check()
            authorized = prorab.allowed(self.store, job, context)
        if authorized and "discussion" not in context and result["action"] in ("inspect", "issues"):
            try:
                evidence = prorab.read_evidence(job, result, context["policy"], control)
            except (OSError, Invalid, subprocess.TimeoutExpired) as error:
                evidence = f"Source unavailable: {error}"
                unavailable = True
                if isinstance(error, GitHubError):
                    retry_at = error.rate_limit_retry_at()
        with self.changed, self.store.db:
            control.check()
            prorab.finish_plan(self.store, job, context, result, evidence, unavailable)
            if retry_at:
                self.store.db.execute("UPDATE investigations SET due=max(?,due) WHERE id=? AND status='idle'",
                                      (retry_at, job["investigation"]))

    def work(self, job, control, config):
        turn = job["id"]
        pending_review = job.get("pending_review")

        def record_model_settings(settings):
            with self.changed, self.store.db:
                control.check()
                self.store.record_launch_settings(job, settings)
                self.notify()

        try:
            if pending_review:
                self.finish_code_approval(job, control=control, **pending_review)
                return
            if job["stage"] == "prorab":
                self.plan(job, control, record_model_settings)
                return
            if job["stage"] == "prorab_submit":
                self.submit({"task": job["task"]}, managed=job, worker=control)
                return
            if job["stage"] == "update_pull":
                self.check_pulls(job["repository"], update=job, worker=control)
                with self.changed, self.store.db:
                    control.check()
                    self.store.db.execute("UPDATE jobs SET status='done',outcome='checked' WHERE id=?", (turn,))
                return
            if job["stage"] == "auto_merge":
                self.auto_merge(job, control)
                return
            with self.changed:
                control.check()
                if job["autonomous"] and job["stage"] == "experiment":
                    self.store.select_repository(job["repository"])
                    prorab.check_permissions(prorab.state(self.store, job["repository"])["policy"], "experiment", job.get("cluster"))
                context = self.agent_context(job, config)
                context["allow_local_builds"] = config["allow_local_builds"]
                if job["autonomous"] and context["task"] and context["task"]["experiments"]:
                    policy = prorab.state(self.store, job["repository"])["policy"]
                    permissions = [kind for kind in ("local", "cluster") if policy["code"] and policy[kind + "_experiments"]]
                    context["experiment_permissions"] = permissions
                    context["task"]["experiments"] = bool(permissions)
            if job.get("cluster"):
                result, recovery_required = self.run_ydb_experiment(
                    job, context, control, record_model_settings, config["ydb_root"])
                revision = job["revision"]
            else:
                result, revision = self.runner.run(context, control, record_model_settings)
            stage = job["stage"]
            review_stage = job["review_batch"]["stage"] if stage == "sceptic" else stage
            if review_stage == "code_review" and result["action"] in ("changes", "approve", "assess"):
                branch = context["task"]["branch"]
                if job["autonomous"]:
                    # A saved decision must never close a finding opened after the agent's snapshot.
                    closing = set(result.get("resolve_issues", ())) | set(result.get("dismiss_issues", ()))
                    if closing - {issue["id"] for issue in context["issues"] if issue["state"] == "open"}:
                        raise Invalid("Review decisions must refer to issues open in the reviewed task.")
                    pending_review = dict(result=result, revision=revision, branch=branch)
                self.finish_code_approval(job, result, revision, branch, control)
            else:
                with self.changed, self.store.db:
                    control.check()
                    self.store.finish(job, result, revision, draft_snapshot=context["task"])
                    if job.get("cluster") and not recovery_required:
                        # Release only with a committed result and a known installation state.
                        self.store.db.execute("DELETE FROM reservations WHERE run=?",
                                              (job["assignment"]["run"],))
        except Exception as error:
            with self.changed, self.store.db:
                if job["task"] in self.deleting:
                    return
                if job["autonomous"] and job.get("cluster"):
                    if self.store.rows("SELECT 1 FROM jobs WHERE id=? AND status='running'", turn):
                        self.store.interrupt_ydb(job)
                    return
                if isinstance(error, Interrupted) or control.stopped:
                    if job["stage"] == "prorab":
                        self.store.db.execute("UPDATE jobs SET status='done',outcome='interrupted' WHERE id=?", (turn,))
                        self.store.message(None, "scheduler", "Planning interrupted", job["revision"], turn)
                        return
                    if job.get("cluster"):
                        if self.store.rows("SELECT 1 FROM jobs WHERE id=? AND status='running'", turn):
                            self.store.interrupt_ydb(job)
                        return
                    updated = self.store.db.execute("UPDATE jobs SET status='queued' WHERE id=? AND status='running'",
                                                    (turn,))
                    if updated.rowcount:
                        if job.get("investigation"):
                            prorab.cancel_obsolete_experiments(self.store)
                            if self.store.job(turn)["status"] == "done":
                                return
                        self.store.message(job["task"], "scheduler", f"Interrupted turn #{turn}; queued for resume.",
                                           job["revision"], turn)
                elif isinstance(error, MergePending):
                    retry_at = time() + AUTO_MERGE_RETRY_INTERVAL
                    if error.retry_at is not None:
                        retry_at = max(retry_at, error.retry_at)
                    self.store.defer_publication(job, retry_at, str(error), pending_review)
                else:
                    updated = self.store.db.execute("""UPDATE jobs SET status='failed',error=?
                                                       WHERE id=? AND status='running'""", (str(error), turn))
                    if updated.rowcount:
                        # The thread is fed back to agents. Keep Codex's own diagnostic on the turn.
                        reason = error.summary if isinstance(error, AgentExit) else str(error)
                        if job["investigation"] is not None:
                            prorab.fail(self.store, job, reason)
                        elif job["task"]:
                            prorab.task_event(self.store, job["task"], f"turn #{turn} failed: {reason}", job["revision"], turn)
                        self.store.message(job["task"], "scheduler", f"Turn #{turn} failed: {reason}",
                                           job["revision"], turn)
        finally:
            with self.changed:
                if job.get("cluster"):
                    with self.store.db:
                        # Interrupted updates and queries may still be running remotely.
                        self.store.db.execute("DELETE FROM build_readers WHERE run=?", (job["assignment"]["run"],))
                        held = self.store.db.execute("UPDATE reservations SET cleaning=1,manual_cleanup=1 WHERE run=?",
                                                     (job["assignment"]["run"],))
                    if held.rowcount:
                        self.update_excluded_machines()
                release_target = job["merge_target"] and not self.store.rows(
                    "SELECT 1 FROM jobs WHERE id=? AND status!='done'", turn)
                if not release_target:
                    # Delete takes over cleanup once the worker releases its slot.
                    del self.active[turn]
                    self.notify()
            if release_target:
                self.release_merge_target(job)
                with self.changed:
                    del self.active[turn]
                    self.notify()

    def acquire_checkout(self, lock, job, control):
        # A manual merge can hold the checkout lock while a user hook is running.
        if job["autonomous"]:
            if not lock.acquire(blocking=False):
                raise MergePending("Waiting for checkout publication to finish")
        else:
            while not lock.acquire(timeout=0.1):
                control.check()

    def finish_code_approval(self, job, result, revision, branch, control):
        task, path = job["task"], job["repository"]

        def check_review():
            control.check()
            if job.get("pending_review"):
                current = self.store.task(task)
                if (current["state"] != "active" or current["repository"] != path or current["branch"] != branch
                        or current["revision"] != revision or job["revision"] != revision):
                    raise Invalid("The task changed while delivery was deferred.")

        with self.changed:
            check_review()
            if self.store.has_open_issues(task, after_review=result):
                with self.store.db:
                    self.store.finish(job, result, revision)
                return
            reconciliations = self.store.completed_reconciliations(task)
            lock = self.repository_locks[path]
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

            self.acquire_checkout(lock, job, control)
            locks.callback(lock.release)
            conflict_target = None
            probe_error = None
            try:
                run_git = guarded_local_git(control)
                checkout = self.workspace.checkout(path, run_git)
                conflict_target = locks.enter_context(repositories.verified_delivery_conflict(
                    checkout, branch, revision, run_git, check=control.check, reconciliations=reconciliations,
                    reserve_reconciliation_ref=reserve_reconciliation_ref, defer_if_busy=job["autonomous"]))
            except (Invalid, OSError) as error:
                probe_error = error

            with self.changed, self.store.db:
                check_review()
                # A finding opened during the probe takes precedence even if Git failed.
                if probe_error is not None and not self.store.has_open_issues(task, after_review=result):
                    raise probe_error
                queued = self.store.finish(job, result, revision, delivery_conflict_target=conflict_target,
                                           reconciliation_job_id=reconciliation["id"] if reconciliation else None)
            if queued is not None:
                cleanup.pop_all()  # The queued turn now owns the ref.

    def check_publication(self, task_id):
        task = self.store.task(task_id)
        if task["autonomous"]:
            self.store.select_repository(task["repository"])
            prorab.check_permissions(prorab.state(self.store, task["repository"])["policy"], "auto_merge")

    @contextmanager
    def publish_local(self, path, task_id, control):
        with self.changed:
            if task_id in self.deleting:
                raise Interrupted()
            control.check()
            self.check_publication(task_id)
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
    def publish_remote(self, repository, task_id, control, destination, *, manual_revision=None, origin_confirmation=None,
                       enable_jobs=()):
        control.check()
        repository.check_auto_merge_write(destination, origin_confirmation=origin_confirmation)
        with self.changed:
            if manual_revision is not None:
                task = self.store.delivered_task(task_id, str(repository.path), manual_revision)
                if task_id in self.deleting or not task["auto_merge"]:
                    raise Invalid("The task is no longer awaiting automatic merge.")
            if task_id in self.deleting:
                raise Interrupted()
            control.check()
            self.check_publication(task_id)
            if enable_jobs:
                # Retry failed preparation, but reconcile a possibly sent mutation by reading the pinned PR.
                del destination["enable_auto_merge"]
                with self.store.db:
                    self.store.save_auto_merge_destinations(enable_jobs, destination)
            self.publishing_remote.add(task_id)
        may_have_changed = True
        try:
            yield
        except GitHubError as error:
            may_have_changed = error.is_ambiguous()
            if enable_jobs and (retry_at := error.rate_limit_retry_at()) is not None:
                # GitHub explicitly rejected the mutation, so it is safe to retry after the deadline.
                with self.changed, self.store.db:
                    pending = {**destination, "enable_auto_merge": True}
                    self.store.save_auto_merge_destinations(enable_jobs, pending, retry_at=retry_at,
                                                            reason="Waiting for GitHub's rate limit to reset.")
            raise
        finally:
            path = str(repository.path)
            linked = self.linked_checkouts(path) if may_have_changed else ()
            with self.changed:
                self.publishing_remote.remove(task_id)
                if may_have_changed:
                    self.invalidate_repository(path, linked=linked)

    @contextmanager
    def publish_pull_update(self, repository, task, control, destination):
        with self.publish_remote(repository, task["id"], control, destination):
            # The Git lease cannot detect a PR closed or retargeted during readiness checks.
            pull = repository.pinned_pull(task, destination, destination["repository_id"])
            if pull["merged"]:
                raise Invalid(f"PR #{destination['number']} was already merged.")
            with self.changed:
                self.check_publication(task["id"])
            control.check()
            yield

    def auto_merge(self, job, control):
        path, task_id, revision = job["repository"], job["task"], job["revision"]
        scan_revision = job["auto_merge_scan_revision"]
        with self.changed:
            lock = self.repository_locks[path]
        # Serialize with manual integration and post-merge conflict scheduling.
        with ExitStack() as fetch_refs:
            self.acquire_checkout(lock, job, control)
            fetch_refs.callback(lock.release)
            with self.changed:
                control.check()
                # Manual creation may have pinned and deferred this job while it waited for the checkout.
                current = self.store.job(job["id"])
                if current["retry_at"] > time():
                    reason = current["error"] or "Waiting to retry automatic merge."
                    raise MergePending(reason, retry_at=current["retry_at"])
                destination = json.loads(current["auto_merge_destination"] or "null")
                upstream_id, fork_identity = self.store.pr_target(path)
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
            repository = Repository(self.workspace.checkout(path, run_git), run_git=run_git,
                                    defer_if_busy=job["autonomous"])
            recover_local_publication(repository.path, run_git=run_git, check=control.check,
                                      defer_if_busy=job["autonomous"])
            with retry_github_reads():
                repository.configure_destination(upstream_id, fork_identity)
            if scan_revision is not None:
                self.finish_auto_merge_scan(job, repository, destination, scan_revision, fetch_refs, run_git, control)
                return

            base, status = repository.auto_merge_status(task, destination, fetch_refs, run_git=run_git, check=control.check)
            if reconciling and not status.merged:
                raise MergePending(f"Waiting for GitHub to confirm the merge of PR #{destination['number']}.")
            with self.changed, self.store.db:
                control.check()
                if destination is None:
                    destination = {"project": repository.project, "repository_id": status.repository_id,
                                   "base": base, "number": None}
                    if repository.original_target:
                        destination["publishing_id"] = repository.source_details["id"]
                    self.store.pin_auto_merge_destination(job, destination)

            if status.conflicts:
                pin = status.conflict_pins.get(task_id)
                queued = self.queue_conflict_resolutions(path, base, status.tip, [(task, pin)], automatic=True,
                                                         check=control.check)
                if queued:
                    with self.changed, self.store.db:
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
                ready = status.ready[0]
                pull = ready.entry.get("pull")
                pinned_number = destination["number"]
                if pinned_number is not None and (not pull or pull["number"] != pinned_number):
                    raise Invalid("The pull request changed since automatic merge started.")
                source = ready.push_destination
                source_id = source.details["id"] if source else repository.source_details["id"]
                with retry_github_reads():
                    pr_revision = repository.pr_revision(task, ready, status.tip, self.remember_pr_commit, run_git=run_git)
                if pull:
                    number = pull["number"]
                    head = ready.entry["branch"]
                else:
                    def remember_creation(head):
                        # The POST can succeed without returning a number. Record the actual ref after
                        # any branch reservation, scoped to this job's approved SHA and destination.
                        with self.changed, self.store.db:
                            if head is None:
                                destination.pop("creating_head", None)
                            else:
                                destination["creating_head"] = head
                            self.store.save_auto_merge_destination(job, destination)

                    reserve = partial(self.reserve_publication_branch, control=control, run_git=run_git)
                    fork_tip = status.tip if not repository.original_target else None
                    created = repository.create_pr(task, base, pr_revision, reserve, fork_tip, publish=publish,
                                                   automatic=True, remember_creation=remember_creation)
                    number = created["number"]
                    head = created.get("branch", repository.delivery_head(task))
                if pinned_number is None:
                    destination = {**destination, "number": number, "head": head, "source_id": source_id}
                if pull and pull["revision"] != pr_revision:
                    publish_update = partial(self.publish_pull_update, repository, task, control,
                                             {**destination, "revision": pull["revision"]})
                    repository.update_pull(pr_revision, ready, status.tip, publish=publish_update, automatic=True)
                with self.changed, self.store.db:
                    control.check()
                    pin = repository.pull_pin(base, {"number": number, "revision": pr_revision})
                    if not pull or ready.single_commit or destination.get("single_commit"):
                        pin["single_commit"] = True
                    self.store.remember_pull(task, pin)
                    if pinned_number is None:
                        creating_head = destination.pop("creating_head", None)
                        publishing_id = destination.get("publishing_id", destination["repository_id"])
                        recovered_creation = (pull and ready.single_commit and pull["revision"] == revision
                                              and head == creating_head and source_id == publishing_id)
                        if pin.get("single_commit"):
                            destination["single_commit"] = True
                        # A squash can diverge from the reviewed merge as the target moves.
                        # Keep it on the path that rechecks the merge tree before each PUT.
                        if pr_revision != revision:
                            destination["revision"] = pr_revision
                        elif (not pull or recovered_creation) and repository.can_enable_auto_merge(task, pr_revision):
                            destination["enable_auto_merge"] = True
                        self.store.save_auto_merge_destination(job, destination)
                if destination.get("enable_auto_merge"):
                    enable = partial(self.publish_remote, repository, task_id, control, destination, enable_jobs=(job,))
                    repository.enable_pull_auto_merge(pin, head, publish=enable)
                    raise MergePending(f"Waiting for GitHub to auto-merge PR #{number}.")
                result, _ = repository.merge_pull(number, base, pr_revision, expected_branch=head, source_id=source_id,
                                                  publish=publish, automatic=True,
                                                  single_commit=destination.get("single_commit", False),
                                                  verified_tip=status.tip if pr_revision != revision else None,
                                                  repository_id=destination["repository_id"])
                merged_revision = result["revision"]
                if pr_revision != revision:
                    with retry_github_reads(), repository.branch_tip(base, run_git=run_git) as tip:
                        repository.check_landed_merge(tip, merged_revision, revision, run_git)
                message = f"Automatically merged pull request #{number} into {base}."
            else:
                publish = partial(self.publish_local, path, task_id, control)
                try:
                    result = repository.merge_branch(task, base, run_git=run_git, publish=publish, automatic=True,
                                                     control=control)
                except repositories.DirtyMergeCheckout as error:
                    # The final check also precedes read-tree and only escapes after the ref transaction aborts.
                    raise MergePending(f"Waiting for a clean local {base} checkout. "
                                       f"{error.checkout} has uncommitted changes.") from error
                merged_revision = result["revision"]
                message = f"Automatically merged the approved revision into local {base}."
                if "hook_error" in result:
                    message += f" The post-merge hook reported an error. {result['hook_error']}"

            with self.changed, self.store.db:
                if task_id in self.deleting:
                    return
                # Checkpoint the landed revision with the state transition. A resumed
                # turn starts at the scan and never submits the merge again.
                newly_merged = self.store.record_auto_merge(job, merged_revision, message)
                self.notify()
            if newly_merged:
                self.remove_merged_worktree(task, control)
            self.finish_auto_merge_scan(job, repository, destination, merged_revision, fetch_refs, run_git, control)

    def finish_auto_merge_scan(self, job, repository, destination, merged_revision, fetch_refs, run_git, control):
        control.check()
        result = self.schedule_post_merge_conflicts(
            repository, job["repository"], destination["base"], merged_revision, fetch_refs, run_git=run_git, automatic=True,
            check=control.check, destination=destination)
        with self.changed, self.store.db:
            control.check()
            if "conflict_check_error" in result:
                self.store.message(job["task"], "scheduler", f"Post-merge conflict check: {result['conflict_check_error']}",
                                   job["revision"], job["id"])
            self.store.finish_auto_merge(job, "merged")

    def run_ydb_experiment(self, job, context, control, record_model_settings, ydb_root):
        run = job["assignment"]["run"]
        with self.changed:
            control.check()
            reservation = self.store.one("SELECT snapshot FROM reservations WHERE job=? AND run=? AND cleaning=0",
                                         job["id"], run)
        snapshot = json.loads(reservation["snapshot"])
        if snapshot.get("artifact"):
            snapshot["bundle"] = self.builder.cache.path(snapshot["artifact"])
        evidence = ydb_deploy.execute(job, snapshot, control, ydb_root)
        title = f"{snapshot['name']} · run {run}"
        # Preserve the measurements even if the evaluator fails or the server restarts.
        with self.changed, self.store.db:
            control.check()
            if evidence.get("recovery_required"):
                if job["autonomous"]:
                    self.store.db.execute("UPDATE jobs SET uncertain=1 WHERE id=?", (job["id"],))
                self.store.db.execute("UPDATE reservations SET error=? WHERE run=?", (evidence["failure"], run))
            self.store.message(job["task"], "scheduler", f"{title} · YDB results\n"
                               + json.dumps(evidence, ensure_ascii=False, indent=2), job["revision"], job["id"])
            self.notify()
        if not evidence["ok"]:
            result = {"action": "inconclusive", "message": evidence["failure"]}
        else:
            # Evaluation checks out source again. Deployment may have outlived the grant.
            if job["autonomous"]:
                with self.changed:
                    try:
                        self.store.select_repository(job["repository"])
                        policy = prorab.state(self.store, job["repository"])["policy"]
                        prorab.check_permissions(policy, "experiment", job["cluster"])
                    except Invalid as error:
                        return {"action": "inconclusive", "message": f"{title} · Evaluation skipped. {error}"}, False
            context["distributed_evidence"] = evidence
            try:
                result, _ = self.runner.run(context, control, record_model_settings)
            except subprocess.TimeoutExpired:
                result = {"action": "inconclusive", "message": "Evidence evaluation timed out."}
        return {**result, "message": f"{title} · " + result["message"]}, evidence.get("recovery_required", False)

    def update_server(self, data):
        project = self.server_info["server_update_project"]
        if not project:
            raise Invalid("Updating requires a native Zavod checkout with a GitHub origin.")
        if data.get("server_started_at") != self.server_info["server_started_at"]:
            raise Invalid("The server has restarted. Reopen Scheduler to review the current server.")
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            lock = self.repository_locks[str(self.server_checkout)]
            if not lock.acquire(blocking=False):
                raise Invalid("The Zavod checkout is busy. Retry when the repository operation finishes.")
        # Zavod can itself be a managed repository. Stop scheduling before
        # releasing its checkout to any waiting publication.
        try:
            revision = update_checkout(self.server_checkout, project)
            self.begin_shutdown()
            return revision
        finally:
            lock.release()

    def begin_shutdown(self):
        with self.changed:
            if self.closing:
                return
            self.closing = True
            self.builder.cancel()
            self.pull_control.cancel()
            for _, control in [*self.active.values(), *self.submissions.values()]:
                control.cancel()
            self.changed.notify_all()
            self.build_hosts_changed.notify_all()
            self.cluster_hosts_changed.notify_all()

    def close(self):
        self.begin_shutdown()
        with self.changed:
            self.changed.wait_for(lambda: not self.active and not self.submissions and not self.builder.active)
        self.scheduler.join()
        self.pull_monitor.join()
        self.head_monitor.join()
        self.build_hosts.join()
        self.cluster_hosts.join()
