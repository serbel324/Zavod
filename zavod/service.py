import threading
import uuid

from .protocol import Invalid, nonempty
from .runner import Control, Interrupted


class ShuttingDown(Invalid):
    pass


class Service:
    def __init__(self, store, runner, workspace, build_slots):
        self.store = store
        self.runner = runner
        self.workspace = workspace
        self.build_slots = build_slots
        self.changed = threading.Condition()
        self.active = {}
        self.closing = False
        self.epoch = uuid.uuid4().hex
        self.serial = 0
        self.scheduler = threading.Thread(target=self.dispatch, name="scheduler")

    def start(self):
        self.scheduler.start()

    def command(self, name, data):
        with self.changed:
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            with self.store.db:
                result = self.store.command(name, data, self.workspace)
            if name in ("halt", "delete"):
                for job, control in self.active.values():
                    if name == "halt" or job["task"] == result["id"]:
                        control.cancel()
            if name not in ("repos", "list", "show", "chat", "jobs") and (name != "config" or data):
                self.notify()
            return result

    def notify(self):
        self.serial += 1
        self.changed.notify_all()

    def version(self):
        return f"{self.epoch}-{self.serial}"

    def view(self, data):
        """One consistent browser view, optionally held until something changes."""
        with self.changed:
            if data.get("after") == self.version():
                self.changed.wait_for(lambda: self.closing or data["after"] != self.version(), timeout=20)
            if self.closing:
                raise ShuttingDown("Server is shutting down")
            version = self.version()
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
            tasks = self.store.command("list", scope, self.workspace)
            task_id = data.get("task")
            if not any(task["id"] == task_id for task in tasks):
                task_id = tasks[-1]["id"] if tasks else None
            detail = self.store.command("show", {"task": task_id}, self.workspace) if task_id is not None else None
            page = data.get("page", "tasks")
            return {"version": version, "tasks": tasks, "detail": detail, "config": config,
                    "repositories": self.store.repositories(), "repo": repository,
                    "counts": self.store.one("""SELECT count(*) FILTER (WHERE status='queued') AS queued,
                                                count(*) FILTER (WHERE status='waiting_input') AS waiting FROM jobs
                                                WHERE (? IS NULL OR repository=?)""", repository, repository),
                    "active": len(self.active), "build_slots": self.build_slots,
                    "thread": self.store.chat(task_id) if page == "tasks" and detail else [],
                    "helper": self.store.chat(None) if page == "helper" else [],
                    "jobs": self.store.command("jobs", scope, self.workspace) if page == "turns" else []}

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
                        threading.Thread(target=self.work, args=(job, control),
                                         name=f"turn-{job['id']}").start()
                        self.notify()
                        continue
                self.changed.wait()

    def work(self, job, control):
        turn = job["id"]
        try:
            with self.changed:
                control.check()
                context = self.store.context(job)
                context["build_slots"] = self.build_slots
            result, revision = self.runner.run(context, control)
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
            for _, control in self.active.values():
                control.cancel()
            self.changed.notify_all()
            self.changed.wait_for(lambda: not self.active)
        self.scheduler.join()
