from collections import defaultdict
from contextlib import ExitStack
import logging

from functools import partial
import subprocess
import threading
import uuid

from .build_hosts import BuildHostMonitor
from .protocol import ROLES, Invalid, draft_values, integer, nonempty
from .quotas import ProviderQuotas
from .repositories import Repository
from .runner import Control, Interrupted
from .workspace import alternate_task_branch, git, local_branches


SUBMISSION_TIMEOUT = 25
SUBMISSION_REMOTE_TIMEOUT = 8
MERGE_REF_TIMEOUT = 8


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
        self.instance = store.config()["instance"]
        self.merge_target_prefix = f"refs/zavod/merge-targets/{self.instance}/"
        self.provider_quotas = ProviderQuotas(runner.codex)
        # A Build Hosts view reads scheduler and probe state under the same lock.
        lock = threading.RLock()
        self.changed = threading.Condition(lock)
        self.build_hosts_changed = threading.Condition(lock)
        self.active = {}
        self.submissions = {}
        self.repository_locks = defaultdict(threading.Lock)
        self.repository_history_starts = {}
        self.repository_version = 0
        self.closing = False
        self.epoch = uuid.uuid4().hex
        self.serial = 0
        self.build_hosts_serial = 0
        self.scheduler = threading.Thread(target=self.dispatch, name="scheduler")
        self.build_hosts = BuildHostMonitor(self.build_hosts_changed, self.notify_build_hosts,
                                            lambda: self.closing, store.build_hosts())

    def start(self):
        self.reconcile_merge_targets()
        self.scheduler.start()
        self.build_hosts.start()

    def command(self, name, data):
        if name == "provider-quotas":
            return self.provider_quotas.read()
        if name == "submit":
            return self.submit(data)
        if name in ("repository-status", "set-pr-target", "sync-fork", "merge-branch", "create-pr", "merge-pr",
                    "resolve-conflicts", "update-pr"):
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
            deleted_jobs = []
            if name == "delete":
                jobs = self.store.rows("""SELECT id,repository FROM jobs
                                          WHERE task=? AND merge_target IS NOT NULL""",
                                       integer(data.get("task"), "task"))
                deleted_jobs = [job for job in jobs if job["id"] not in self.active]
            with self.store.db:
                result = self.store.command(name, data, self.workspace)
            if name in ("halt", "delete"):
                operations = [(job["task"], control) for job, control in self.active.values()]
                for task_id, control in [*operations, *self.submissions.values()]:
                    if name == "halt" or task_id == result["id"]:
                        control.cancel()
            if name not in ("repos", "list", "show", "chat", "jobs") and (name != "config" or data):
                self.notify()
        if deleted_jobs:
            self.release_deleted_merge_targets(deleted_jobs)
        return result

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
            })
            saved = self.store.branch_reservation(task_id)
            upstream_id, fork_identity = self.store.pr_target(path)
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
                result = self.store.queue_submission(task, options["priority"], branch, revision)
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

    def reserve_publication_branch(self, task, occupied, target, prefix):
        path = task["repository"]
        local = local_branches(path)
        with self.changed:
            reserved = self.store.reserved_branches(path)
        branch = alternate_task_branch(path, task["title"], task["branch"], local | reserved | occupied)
        with self.changed, self.store.db:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            self.store.delivered_task(task["id"], path, task["revision"])
            if path in self.submissions or self.store.reserved_branches(path) != reserved:
                raise Invalid("Task branch reservations changed. Retry creating the pull request.")
            self.store.set_publication_branch(task, branch, target=target, head=prefix + branch)
            self.repository_version += 1
            self.notify()
        return branch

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
                    tasks = self.store.delivered_tasks(path)
                    history_start = self.repository_history_starts.get(path)
                elif name in ("merge-branch", "create-pr", "resolve-conflicts", "update-pr"):
                    task = self.store.delivered_task(data.get("task"), path, data.get("revision"))
            repository = Repository(self.workspace.checkout(path))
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
                    self.repository_version += 1
                    self.notify()
                return {"project": project}
            if name == "sync-fork":
                result = repository.sync_fork(source_project, data.get("upstream_project"), upstream_id, fork_identity)
                with self.changed:
                    self.repository_version += 1
                    self.notify()
                return result
            if name != "repository-status":
                repository.configure_destination(upstream_id, fork_identity)
                repository.check_project(project, source_project, origin_confirmation=data.get("origin_confirmation"))
            base = data.get("base")
            merged = []
            if name == "repository-status":
                result, branch_status = repository.status(
                    tasks, history_start=history_start, upstream_id=upstream_id, fork_identity=fork_identity,
                    origin_confirmation=data.get("origin_confirmation"))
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
                result, branch = repository.merge_pull(number, base, revision)
                if branch is not None:
                    merged.append((branch, revision))
            else:
                expected_pull = None
                if name == "update-pr":
                    expected_pull = {"number": integer(data.get("number"), "number"),
                                     "revision": data.get("pull_revision")}
                result = repository.integrate(name, task, base, expected_pull=expected_pull,
                                              reserve_publication_branch=self.reserve_publication_branch)
                if name == "merge-branch":
                    merged.append((task["branch"], task["revision"]))
            with self.changed:
                with self.store.db:
                    if name == "repository-status":
                        for published_task, pin in branch_status.published_heads:
                            self.store.remember_pull(published_task, pin)
                    publication_target = repository.publication_target if name == "merge-pr" else None
                    updated = sum(self.store.mark_merged(path, branch, revision, publication_target=publication_target)
                                  for branch, revision in merged)
                    if name in ("create-pr", "update-pr"):
                        pin = repository.pull_pin(base, {"number": result["number"], "revision": task["revision"]})
                        self.store.remember_pull(task, pin)
                if name == "repository-status":
                    if branch_status.next_history_start is None:
                        self.repository_history_starts.pop(path, None)
                    else:
                        self.repository_history_starts[path] = branch_status.next_history_start
                    if updated:
                        self.notify()
                    return result
            try:
                # Mark the merged delivery before scanning so a squash or rebase is already accounted for.
                if name in ("merge-branch", "merge-pr"):
                    result.update(self.schedule_post_merge_conflicts(repository, path, base, result["revision"], fetch_refs))
            finally:
                with self.changed:
                    self.repository_version += 1
                    self.notify()
            return result

    def schedule_post_merge_conflicts(self, repository, path, base, merged_revision, fetch_refs):
        with self.changed:
            if not self.store.config()["auto_resolve_conflicts"]:
                return {}
            tasks = self.store.delivered_tasks(path)
        if not tasks:
            return {}
        try:
            status = repository.conflicts_after_merge(tasks, base, merged_revision, fetch_refs)
        except Invalid as error:
            return {"conflict_check_error": str(error)}
        result = {}
        if status.check_error is not None:
            result["conflict_check_error"] = str(status.check_error)
        if not status.conflicts:
            return result

        by_id = {task["id"]: task for task in tasks}
        candidates = [(by_id[conflict["id"]], repository.pull_pin(base, conflict.get("pull")))
                      for conflict in status.conflicts]
        try:
            queued = self.queue_conflict_resolutions(path, base, status.tip, candidates, automatic=True)
        except Invalid as error:
            return {"conflict_check_error": str(error)}
        if queued:
            result["conflict_resolution_tasks"] = [job["task"] for job in queued]
        return result

    def queue_conflict_resolutions(self, path, base, target, candidates, *, automatic=False):
        # Reserve durable IDs before running Git. A turn becomes visible only after its ref exists.
        with self.changed:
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
                if self.closing:
                    raise ShuttingDown("Server is shutting down")
                if automatic and (not self.store.config()["auto_resolve_conflicts"] or path not in self.store.repositories()):
                    return []
                self.store.select_repository(path)
                with self.store.db:
                    for (candidate, pin), reservation in zip(candidates, pending):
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
                if queued and not automatic:
                    self.repository_version += 1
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
                    merge_ref_git(checkout, "update-ref", "--no-deref", "--stdin", input_text="".join(updates))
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
                merge_ref_git(checkout, "update-ref", "--no-deref", "--stdin", input_text=updates)
        except (Invalid, OSError) as error:
            logging.getLogger(__name__).warning("Could not release merge targets in %s: %s", repository, error)

    def release_merge_target(self, job):
        try:
            checkout = self.workspace.checkout(job["repository"], run_git=merge_ref_git)
            merge_ref_git(checkout, "update-ref", "--no-deref", "-d", self.merge_target_ref(job))
        except (Invalid, OSError) as error:
            logging.getLogger(__name__).warning("Could not release merge target for turn %s: %s", job["id"], error)

    def notify(self):
        self.serial += 1
        self.changed.notify_all()
        self.build_hosts_changed.notify_all()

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
                if not config["halted"] and len(self.active) < config["parallelism"]:
                    # A deleted turn still owns its slots until its worker exits.
                    active_stages = [job["stage"] for job, _ in self.active.values()]
                    with self.store.db:
                        job = self.store.claim(self.build_slots, active_stages)
                    if job:
                        control = Control()
                        self.active[job["id"]] = (job, control)
                        model = config["models"][ROLES[job["stage"]]]
                        threading.Thread(target=self.work, args=(job, control, model),
                                         name=f"turn-{job['id']}").start()
                        self.notify()
                        continue
                self.changed.wait()

    def work(self, job, control, model):
        turn = job["id"]
        try:
            with self.changed:
                control.check()
                context = self.store.context(job)
                context["build_slots"] = self.build_slots
            result, revision = self.runner.run(context, control, model=model)
            with self.changed, self.store.db:
                control.check()
                self.store.finish(job, result, revision, draft_snapshot=context["task"])
        except Exception as error:
            with self.changed, self.store.db:
                if isinstance(error, Interrupted) or control.stopped:
                    updated = self.store.db.execute("UPDATE jobs SET status='queued' WHERE id=?", (turn,))
                    if updated.rowcount:
                        self.store.message(job["task"], "scheduler", f"Interrupted turn #{turn}; queued for resume.",
                                           job["revision"], turn)
                else:
                    self.store.db.execute("UPDATE jobs SET status='failed',error=? WHERE id=?",
                                          (str(error), turn))
                    self.store.message(job["task"], "scheduler", f"Turn #{turn} failed: {error}",
                                       job["revision"], turn)
        finally:
            with self.changed:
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
