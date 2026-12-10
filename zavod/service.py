from collections import defaultdict
from functools import partial
import subprocess
import threading
import uuid

from .build_hosts import BuildHostMonitor
from .protocol import ROLES, Invalid, draft_values, integer, nonempty
from .quotas import ProviderQuotas
from .repositories import Repository, publication_branch
from .runner import Control, Interrupted
from .workspace import alternate_task_branch, git, local_branches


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
            with self.store.db:
                result = self.store.command(name, data, self.workspace)
            if name in ("halt", "delete"):
                operations = [(job["task"], control) for job, control in self.active.values()]
                for task_id, control in [*operations, *self.submissions.values()]:
                    if name == "halt" or task_id == result["id"]:
                        control.cancel()
            if name not in ("repos", "list", "show", "chat", "jobs") and (name != "config" or data):
                self.notify()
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

    def reserve_publication_branch(self, task, remote):
        path = task["repository"]
        local = local_branches(path)
        with self.changed:
            reserved = self.store.reserved_branches(path)
        branch = alternate_task_branch(path, task["title"], task["branch"], local | reserved | remote.keys())
        with self.changed, self.store.db:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            self.store.delivered_task(task["id"], path, task["revision"])
            if path in self.submissions or self.store.reserved_branches(path) != reserved:
                raise Invalid("Task branch reservations changed. Retry creating the pull request.")
            self.store.set_publication_branch(task, branch)
            self.repository_version += 1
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
                    self.repository_version += 1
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
                with self.changed:
                    self.repository_version += 1
                    self.notify()
            return result

    def schedule_post_merge_conflicts(self, repository, path, base, merged_revision):
        with self.changed:
            if not self.store.config()["auto_resolve_conflicts"]:
                return {}
            tasks = self.store.delivered_tasks(path)
        if not tasks:
            return {}
        try:
            status = repository.conflicts_after_merge(tasks, base, merged_revision)
        except Invalid as error:
            return {"conflict_check_error": str(error)}
        result = {}
        if status.check_error is not None:
            result["conflict_check_error"] = str(status.check_error)
        if not status.conflicts:
            return result

        with self.changed, self.store.db:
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
