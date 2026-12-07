from contextlib import contextmanager
import os
import selectors
import sqlite3
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from zavod.protocol import DRAFT_FIELDS, Invalid, validate_result
from zavod.runner import Control, Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace, git


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())


class Harness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.make_repo("source")
        self.ws = Workspace(self.root / "state")
        self.ws.state.mkdir()
        self.service = None
        self.open_store()
        self.addCleanup(self.close_store)
        self.cmd("add-repo", path=str(self.repo))

    def make_repo(self, path):
        repo = self.root / path
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "test@example.invalid")
        git(repo, "config", "user.name", "Test")
        git(repo, "commit", "--allow-empty", "-qm", path)
        return repo

    def open_store(self):
        self.store = Store(self.ws.state / "state.db")
        self.runner = Runner(self.ws, FAKE)
        self.service = Service(self.store, self.runner, self.ws, 1)

    def close_store(self):
        if self.service.scheduler.is_alive():
            self.service.close()
        self.store.db.close()

    def cmd(self, command, **data):
        return self.service.command(command, data)

    def submit(self, title, priority=0, design=False, repo=None):
        task = self.cmd("draft", title=title, description="Make a change", criteria="Works", design=design, repo=repo)
        return self.cmd("submit", task=task["id"], priority=priority)

    def wait(self, predicate):
        with self.service.changed:
            self.assertTrue(self.service.changed.wait_for(predicate, timeout=15), self.cmd("jobs"))

    def wait_idle(self):
        self.wait(lambda: not self.service.active and not self.store.rows(
            "SELECT id FROM jobs WHERE status IN ('queued','running')"))

    def test_submit_uses_saved_priority_and_main_at_submission(self):
        task = self.cmd("draft", title="late binding", revision="   ", priority="")
        self.assertEqual(task["priority"], 0)
        self.cmd("edit", task=task["id"], priority=-4)
        git(self.repo, "branch", "feature")
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main after draft")
        main = git(self.repo, "rev-parse", "refs/heads/main")
        git(self.repo, "checkout", "-q", "feature")
        self.assertNotEqual(main, git(self.repo, "rev-parse", "HEAD"))
        submitted = self.cmd("submit", task=task["id"])
        self.assertEqual((submitted["base"], submitted["revision"], submitted["priority"]), (main, main, -4))
        turns = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual([(t["revision"], t["status"]) for t in turns], [(main, "queued")])
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task["id"])
        self.assertEqual(len(self.cmd("jobs")), 1)

        task = self.cmd("draft", title="clear revision", revision="feature", priority=3)
        submitted = self.cmd("submit", task=task["id"], revision=" ", priority=7)
        self.assertEqual((submitted["base"], submitted["priority"]), (main, 7))

    def test_missing_main_and_repairing_explicit_revision(self):
        git(self.repo, "branch", "-m", "stable")
        git(self.repo, "tag", "main")
        task = self.cmd("draft", title="explicit base")
        with self.assertRaisesRegex(Invalid, "local main branch"):
            self.cmd("submit", task=task["id"])
        self.cmd("edit", task=task["id"], revision="unknown")
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.cmd("submit", task=task["id"])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "draft")
        self.assertEqual(self.cmd("jobs"), [])
        self.cmd("edit", task=task["id"], revision=" stable ")
        submitted = self.cmd("submit", task=task["id"])
        self.assertEqual(submitted["base"], git(self.repo, "rev-parse", "stable"))

    def test_helper_can_edit_saved_draft_or_give_advice(self):
        task = self.cmd("draft", title="Parser", criteria="Parse lists.", priority=9)
        self.service.start()
        advice = self.cmd("helper", task=task["id"], message="Suggest improvements")
        self.wait_idle()
        self.assertEqual(self.store.job(advice["id"])["outcome"], "reply")
        self.assertEqual(self.store.task(task["id"]), task)
        edit = self.cmd("helper", task=task["id"], message="Add an empty-input criterion")
        self.wait_idle()
        self.assertEqual(self.store.job(edit["id"])["outcome"], "edit_draft")
        self.assertEqual(self.store.task(task["id"]), {**task, "criteria": "Parse lists.\nEmpty input returns an empty list."})

    def test_helper_edit_respects_concurrent_edits_and_submission(self):
        task = self.cmd("draft", title="Parser", criteria="Original")
        changes = {**dict.fromkeys(DRAFT_FIELDS), "criteria": "Proposed"}
        result = {"action": "edit_draft", "message": "Updated criteria", "draft_changes": changes}
        validate_result("help", result, editable_draft=True)
        with self.assertRaises(Invalid):
            validate_result("help", result)
        for submit in (False, True):
            self.cmd("helper", task=task["id"], message="Update criteria")
            with self.store.db:
                job = self.store.claim(1)
            snapshot = self.store.context(job)["task"]
            if submit:
                self.cmd("submit", task=task["id"])
            else:
                self.cmd("edit", task=task["id"], criteria="Human edit")
            with self.store.db:
                self.store.finish(job, result, None, draft_snapshot=snapshot)
            self.assertEqual(self.store.job(job["id"])["outcome"], "reply")
            self.assertEqual(self.store.task(task["id"])["criteria"], "Human edit")
            self.assertIn("Proposed", self.store.chat(task["id"])[-1]["body"])

    def test_two_repositories_share_scheduler_and_keep_their_own_turns(self):
        second = self.make_repo("other")
        self.cmd("add-repo", path=str(second))
        first_task = self.submit("first change", repo="source")
        second_task = self.submit("cycle", repo="other", design=True)
        helper = self.cmd("helper", task=second_task["id"], message="inspect the checkout")
        global_helper = self.cmd("helper", repo="other", message="which checkout?")
        self.assertEqual(helper["repository"], str(second))
        self.assertEqual(global_helper["repository"], str(second))
        self.cmd("config", limit=2)
        self.service.start()
        self.wait_idle()
        for task, repo, other in ((first_task, self.repo, second), (second_task, second, self.repo)):
            self.assertEqual(task["base"], git(repo, "rev-parse", "HEAD"))
            state = self.cmd("show", task=task["id"])
            self.assertEqual(state["state"], "delivered", state["turns"])
            self.assertEqual(git(repo, "rev-parse", state["branch"]), state["revision"])
            self.assertEqual(git(other, "branch", "--list", state["branch"]), "")
            self.assertTrue(all(turn["repository"] == str(repo) for turn in state["turns"]))
        scoped = self.service.view({"page": "turns", "repo": "other", "task": first_task["id"]})
        self.assertEqual([task["id"] for task in scoped["tasks"]], [second_task["id"]])
        self.assertEqual(scoped["detail"]["id"], second_task["id"])
        self.assertTrue(all(turn["repository"] == str(second) for turn in scoped["jobs"]))
        self.assertEqual(sum(turn["outcome"] == "pass" for turn in scoped["jobs"]), 2)
        self.assertEqual(self.store.job(global_helper["id"])["outcome"], "reply")

    def test_repository_selection_handles_ambiguous_names_and_path_aliases(self):
        other = self.make_repo("vendor/source")
        alias = self.root / "alias"
        alias.symlink_to(other, target_is_directory=True)
        self.cmd("add-repo", path=str(alias))
        self.cmd("add-repo", path=str(other))
        self.assertCountEqual(self.cmd("repos"), [str(other), str(self.repo)])
        for selector in (None, "source", "absent"):
            with self.subTest(selector=selector), self.assertRaises(Invalid):
                self.cmd("draft", title="ambiguous", repo=selector)
        draft = self.cmd("draft", title="pinned", repo=str(other))
        with self.assertRaises(Invalid):
            self.cmd("edit", task=draft["id"], repo=str(self.repo))
        with self.assertRaises(Invalid):
            self.cmd("add-repo", path=str(self.root))
        self.assertEqual(self.cmd("list", repo=str(self.repo)), [])
        self.assertEqual(self.cmd("helper", message="General question")["repository"], str(self.repo))

    def test_migrates_existing_assignments_using_saved_checkout(self):
        second = self.make_repo("new")
        legacy = self.root / "old.db"
        db = sqlite3.connect(legacy)
        db.executescript("""
            CREATE TABLE settings(id INTEGER PRIMARY KEY, repository TEXT NOT NULL, instance TEXT,
                                  parallelism INTEGER, halted INTEGER);
            CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT, description TEXT, criteria TEXT,
                               design INTEGER, priority INTEGER, state TEXT, branch TEXT, base TEXT, revision TEXT);
            CREATE TABLE jobs(id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks, stage TEXT, revision TEXT,
                              request TEXT, pass_condition TEXT, resume_stage TEXT, status TEXT, error TEXT,
                              attempts INTEGER, outcome TEXT, result_revision TEXT);
        """)
        revision = git(self.repo, "rev-parse", "HEAD")
        with db:
            db.execute("INSERT INTO settings VALUES(1,?,'legacy',3,1)", (str(self.repo),))
            db.execute("INSERT INTO tasks VALUES(9,'fix','','',0,4,'active','zavod/legacy/9',?,?)",
                       (revision, revision))
            db.execute("INSERT INTO jobs VALUES(12,9,'code_review',?,'','',NULL,'running',NULL,1,NULL,NULL)",
                       (revision,))
            db.execute("INSERT INTO jobs VALUES(13,NULL,'help',NULL,'advice','',NULL,'queued',NULL,0,NULL,NULL)")
        db.close()
        store = Store(legacy)
        try:
            self.assertEqual(store.repositories(), [str(self.repo)])
            with store.db:
                store.command("add-repo", {"path": str(second)}, self.ws)
                store.command("remove-repo", {"repo": str(self.repo)}, self.ws)
        finally:
            store.db.close()
        store = Store(legacy)
        try:
            self.assertEqual(store.repositories(), [str(second)])
            self.assertEqual(store.config()["repository"], str(second))
            self.assertEqual(store.config()["parallelism"], 3)
            self.assertEqual(store.config()["halted"], 1)
            self.assertEqual(store.task(9)["repository"], str(self.repo))
            self.assertEqual(store.task(9)["branch"], "zavod/legacy/9")
            for turn in (12, 13):
                self.assertEqual(store.job(turn)["repository"], str(self.repo))
            self.assertEqual((store.job(12)["revision"], store.job(12)["status"]), (revision, "queued"))
            self.assertIsNone(store.claim(1))
        finally:
            store.db.close()

    def test_removed_repository_yields_helper_slot_and_resumes_after_readd(self):
        second = self.make_repo("other")
        self.cmd("add-repo", path=str(second))
        task = self.submit("first task", repo="source")
        first = self.cmd("helper", repo="source", message="review this task")
        with self.store.db:
            author = self.store.claim(1)
        self.cmd("remove-repo", repo="source")
        result, revision = self.runner.run(self.store.context(author), Control())
        with self.store.db:
            self.store.finish(author, result, revision)
        self.assertEqual(self.cmd("show", task=task["id"])["turns"][-1]["status"], "queued")
        other = self.cmd("helper", message="general question")
        self.assertEqual(other["repository"], str(second))
        with self.store.db:
            self.assertEqual(self.store.claim(1)["id"], other["id"])
            self.assertIsNone(self.store.claim(1))
            self.store.finish(other, {"action": "reply", "message": "done"}, None)
        self.cmd("add-repo", path=str(self.repo))
        self.service.start()
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
        self.assertEqual(self.store.job(first["id"])["attempts"], 1)

    def test_upgrades_registered_list_from_previous_server(self):
        legacy = self.root / "multi.db"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE repositories(path TEXT PRIMARY KEY NOT NULL)")
            for path in (self.repo, self.root / "offline-checkout"):
                db.execute("INSERT INTO repositories VALUES(?)", (str(path),))
        db.close()
        store = Store(legacy)
        try:
            self.assertCountEqual(store.repositories(), [str(self.repo), str(self.root / "offline-checkout")])
            self.assertEqual(store.config()["repository"], str(self.repo))
        finally:
            store.db.close()

    def test_delete_discards_task_history_and_reserves_ids_across_restart(self):
        keep = self.cmd("draft", title="keep")
        global_helper = self.cmd("helper", message="general advice")
        task = self.submit("question")
        task_id = task["id"]
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        self.cmd("issue", task=task_id, message="clarify the requirement")
        helper = self.cmd("helper", task=task_id, message="help with the question")
        self.cmd("remove-repo", repo=str(self.repo))
        self.assertEqual(self.cmd("delete", task=task_id), {"id": task_id})
        self.close_store()
        self.open_store()

        with self.assertRaises(Invalid):
            self.cmd("show", task=task_id)
        self.assertEqual(self.store.chat(task_id), [])
        self.assertEqual(self.store.issues(task_id), [])
        self.assertEqual([job["id"] for job in self.cmd("jobs")], [global_helper["id"]])
        self.assertTrue(self.store.chat(None))
        self.assertEqual(self.service.view({"task": task_id})["detail"]["id"], keep["id"])
        tree = self.ws.state / "worktrees" / str(task_id)
        self.assertEqual(git(tree, "symbolic-ref", "--short", "HEAD"), task["branch"])

        self.cmd("add-repo", path=str(self.repo))
        next_task = self.submit("new task")
        self.assertGreater(next_task["id"], task_id)
        self.assertGreater(self.cmd("jobs")[-1]["id"], helper["id"])
        with self.assertRaises(Invalid):
            self.cmd("delete", task=task_id)
        self.assertEqual(self.cmd("show", task=next_task["id"])["state"], "active")

    def test_restart_at_committed_handoff(self):
        task = self.submit("recover")
        with self.store.db:
            author = self.store.claim(1)
        result, revision = self.runner.run(self.store.context(author), Control())
        with self.store.db:
            self.store.finish(author, result, revision)
        self.close_store()  # Stop between the durable handoff and any reviewer invocation.
        self.open_store()
        self.service.start()
        self.wait_idle()
        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered")
        self.assertEqual([(t["stage"], t["attempts"]) for t in state["turns"]],
                         [("implement", 1), ("code_review", 1)])
        self.assertEqual(revision, state["turns"][1]["revision"])
        self.assertEqual(git(self.repo, "rev-parse", state["branch"]), revision)
        self.assertFalse((self.repo / "feature").exists())

    def test_design_revision_cycle_and_both_experiment_paths(self):
        task = self.submit("cycle", design=True)
        self.service.start()
        self.wait_idle()
        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered")
        self.assertEqual(state["issues"][0]["state"], "resolved")
        self.assertEqual([turn["stage"] for turn in state["turns"]],
                         ["design", "design_review", "implement", "code_review", "implement",
                          "code_review", "experiment", "code_review", "experiment"])
        experiments = [t for t in state["turns"] if t["stage"] == "experiment"]
        for turn in experiments:
            self.assertEqual((turn["outcome"], turn["revision"]), ("pass", state["revision"]))
        reviews = [t["revision"] for t in state["turns"] if t["stage"] == "code_review"]
        self.assertNotEqual(reviews[0], reviews[1])
        tree = self.ws.state / "worktrees" / str(task["id"])
        self.assertFalse((tree / "experiment-artifact").exists())

    def test_issue_dismissal_belongs_to_opener_and_approval_race(self):
        task = self.submit("issue")["id"]
        self.cmd("issue", task=task, message="User finding")
        with self.store.db:
            reviewer_issue = self.store.new_issue(task, "reviewer", "Reviewer finding")
        user_issue = self.store.issues(task)[0]["id"]
        with self.assertRaises(Invalid):
            self.cmd("dismiss", task=task, issue=reviewer_issue, reason="unimportant")
        with self.assertRaises(Invalid), self.store.db:
            self.store.close_issue(task, user_issue, "reviewer", "dismissed", "unimportant")
        self.cmd("dismiss", task=task, issue=user_issue, reason="Requirement withdrawn")
        with self.store.db:
            self.store.close_issue(task, reviewer_issue, "reviewer", "dismissed", "Agreed with author")
            author = self.store.claim(1)
            self.store.finish(author, {"action": "submit", "message": "ready"}, author["revision"])
            review = self.store.claim(1)
        self.cmd("issue", task=task, message="New finding during review")
        with self.store.db:
            self.store.finish(review, {"action": "approve", "message": "ready"}, review["revision"])
        turns = self.cmd("show", task=task)["turns"]
        self.assertEqual((turns[-1]["stage"], turns[-1]["status"]), ("implement", "queued"))
        self.assertEqual(self.store.task(task)["state"], "active")

    def test_input_releases_slot_and_failure_requires_retry(self):
        question = self.submit("question", priority=2)["id"]
        failed = self.submit("broken")["id"]
        self.service.start()
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=question)["turns"][0]["status"], "waiting_input")
        failure = self.cmd("show", task=failed)["turns"][0]
        self.assertEqual(failure["status"], "failed")
        self.assertIn("simulated failure", failure["error"])
        self.cmd("retry", job=failure["id"])
        self.cmd("reply", task=question, message="use blue")
        self.wait_idle()
        for task in (question, failed):
            self.assertEqual(self.cmd("show", task=task)["state"], "delivered")

    def test_priority_single_helper_and_zero_build_capacity(self):
        low = self.submit("low")
        high = self.submit("high", priority=5)
        first = self.cmd("helper", message="help 1")
        self.cmd("helper", message="help 2")
        with self.store.db:
            self.store.enqueue(low["id"], "experiment", low["revision"], "run it", "passes")
            self.assertEqual(self.store.claim(0)["task"], high["id"])
            self.assertEqual(self.store.claim(0)["task"], low["id"])
            self.assertEqual(self.store.claim(0)["id"], first["id"])
            self.assertIsNone(self.store.claim(0))
            self.assertEqual(self.store.claim(1)["stage"], "experiment")
        with self.assertRaises(Invalid):
            self.cmd("config", limit=0)

    def start_paused_author(self):
        task = self.submit("pause")
        pipe = self.root / "ready"
        os.mkfifo(pipe)
        ready = threading.Event()

        def read_ready():
            with pipe.open() as stream:
                if stream.readline().strip() == "started":
                    ready.set()

        threading.Thread(target=read_ready, daemon=True).start()
        with patch.dict(os.environ, {"ZAVOD_TEST_PIPE": str(pipe)}):
            self.service.start()
            self.assertTrue(ready.wait(8))
        return task

    @contextmanager
    def blocked_commit_hooks(self, *, detached_helper=False):
        ready = self.root / "hook-ready"
        release = self.root / "hook-release"
        os.mkfifo(ready)
        os.mkfifo(release)
        hook_name = "post-commit" if detached_helper else "pre-commit"
        hook = self.repo / ".git" / "hooks" / hook_name
        git(self.repo, "config", "core.hooksPath", str(hook.parent))
        hook.write_text(f"""#!{sys.executable}
import os
import signal
if {detached_helper!r}:
    if os.fork():
        os._exit(0)
    os.setsid()
    os.close(1)  # Keep Git's captured stderr open after the hook exits.
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(release)!r}, "rb") as gate:
    with open({str(ready)!r}, "wb") as notify:
        notify.write(b"R")
    gate.read()
""")
        hook.chmod(0o755)
        # Both ends stay open between notifications. Closing the release FIFO lets
        # every surviving hook finish, including on an assertion failure.
        with (
            os.fdopen(os.open(ready, os.O_RDWR), "rb", buffering=0) as reader,
            os.fdopen(os.open(release, os.O_RDWR), "wb"),
            selectors.DefaultSelector() as selector,
        ):
            selector.register(reader, selectors.EVENT_READ)

            def wait_for_hook():
                self.assertTrue(selector.select(8), "Commit hook did not start")
                self.assertEqual(reader.read(1), b"R")

            try:
                yield wait_for_hook
            finally:
                hook.unlink()

    def test_delete_interrupts_only_the_selected_task(self):
        task = self.submit("delete during commit")
        other = self.submit("other task")
        self.cmd("config", limit=2)
        with self.blocked_commit_hooks() as wait_for_hook:
            self.service.start()
            wait_for_hook()
            wait_for_hook()
            self.cmd("delete", task=task["id"])
            self.wait(lambda: all(job["task"] != task["id"] for job, _ in self.service.active.values()))
        self.wait_idle()
        survivor = self.cmd("show", task=other["id"])
        self.assertEqual(survivor["state"], "delivered", survivor["turns"])
        self.assertEqual(survivor["turns"][0]["attempts"], 1)
        self.assertEqual({job["task"] for job in self.cmd("jobs")}, {other["id"]})
        self.assertEqual(self.store.chat(task["id"]), [])
        tree = self.ws.state / "worktrees" / str(task["id"])
        self.assertEqual((tree / "feature").read_text(), "implemented\n")
        self.assertEqual(git(tree, "rev-parse", "HEAD"), task["base"])

    def stop_service_during_hook(self):
        closing = threading.Thread(target=self.service.close)
        closing.start()
        closing.join(8)
        self.assertFalse(closing.is_alive(), "Shutdown waited on the commit hook")

    def test_restart_interrupts_commit_hook_and_resumes(self):
        task = self.submit("restart during commit")
        with self.blocked_commit_hooks() as wait_for_hook:
            self.service.start()
            wait_for_hook()
            self.stop_service_during_hook()
        self.close_store()
        self.open_store()
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        self.assertEqual(detail["turns"][0]["attempts"], 2)
        self.assertEqual(git(self.repo, "show", detail["branch"] + ":feature"), "implemented")

    def test_detached_hook_stderr_does_not_block_delete_or_restart(self):
        deleted = self.submit("delete with detached helper")
        resumed = self.submit("restart with detached helper")
        with self.blocked_commit_hooks(detached_helper=True) as wait_for_hook:
            self.service.start()
            wait_for_hook()
            self.cmd("delete", task=deleted["id"])
            wait_for_hook()  # The second author has acquired the only slot.
            self.stop_service_during_hook()
            self.close_store()
            self.open_store()
            self.service.start()
            self.wait_idle()
            detail = self.cmd("show", task=resumed["id"])
            self.assertEqual(detail["state"], "delivered", detail["turns"])
            self.assertEqual(detail["turns"][0]["attempts"], 2)

    def test_post_commit_notification_can_finish_after_delivery(self):
        notification = self.root / "notification"
        os.mkfifo(notification)
        hook = self.repo / ".git" / "hooks" / "post-commit"
        git(self.repo, "config", "core.hooksPath", str(hook.parent))
        hook.write_text("""#!/bin/sh
exec </dev/null >/dev/null 2>&1
printf N > "$ZAVOD_TEST_NOTIFICATION" &
""")
        hook.chmod(0o755)
        task = self.submit("notify after commit")
        with patch.dict(os.environ, {"ZAVOD_TEST_NOTIFICATION": str(notification)}):
            self.service.start()
            try:
                self.wait_idle()
            finally:
                # The hook's background writer cannot send until this reader opens the FIFO.
                reader = os.open(notification, os.O_RDONLY | os.O_NONBLOCK)
                self.addCleanup(os.close, reader)
            detail = self.cmd("show", task=task["id"])
            self.assertEqual(detail["state"], "delivered", detail["turns"])
            with selectors.DefaultSelector() as selector:
                selector.register(reader, selectors.EVENT_READ)
                self.assertTrue(selector.select(5), "Background post-commit notification was lost")
                self.assertEqual(os.read(reader, 1), b"N")

    def test_deleted_helper_releases_its_slot_only_after_exit(self):
        task = self.cmd("draft", title="delete while helper runs")
        first = self.cmd("helper", task=task["id"], message="inspect draft")
        entered = threading.Event()
        release = threading.Event()
        run = self.runner.run

        def delayed_helper(context, control):
            if context["turn"]["id"] == first["id"]:
                entered.set()
                release.wait()
                control.check()
            return run(context, control)

        with patch.object(self.runner, "run", delayed_helper):
            self.cmd("config", limit=3)
            self.service.start()
            try:
                self.assertTrue(entered.wait(5))
                self.cmd("delete", task=task["id"])
                next_helper = self.cmd("helper", message="general advice")
                other = self.submit("other task")
                self.wait(lambda: self.store.task(other["id"])["state"] == "delivered")
                self.assertEqual(self.store.job(next_helper["id"])["status"], "queued")
            finally:
                release.set()
            self.wait_idle()
        self.assertEqual(self.store.job(next_helper["id"])["outcome"], "reply")

    def test_halt_interrupts_agent_and_resume_preserves_work(self):
        task = self.start_paused_author()
        self.cmd("halt")
        self.wait(lambda: not self.service.active)
        self.assertEqual(self.cmd("show", task=task["id"])["turns"][0]["status"], "queued")
        self.close_store()
        self.open_store()
        self.assertTrue(self.cmd("config")["halted"])
        self.service.start()
        self.cmd("resume")
        self.wait_idle()
        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered")
        self.assertEqual(state["turns"][0]["attempts"], 2)
        self.assertEqual(git(self.repo, "show", f"{state['branch']}:partial"), "saved")

    def test_live_parallel_limit(self):
        class Gate:
            def __init__(self):
                self.gates = {title: threading.Event() for title in ("a", "b", "c")}

            def run(self, context, control):
                title = context["task"]["title"]
                if not self.gates[title].wait(10):
                    raise RuntimeError("Gate timed out")
                return {"action": "input", "message": "A question"}, context["turn"]["revision"]

        runner = Gate()
        self.service.runner = runner
        second = self.make_repo("second")
        self.cmd("add-repo", path=str(second))
        for title in runner.gates:
            self.submit(title, repo="second" if title == "b" else "source")
        self.service.start()
        self.wait(lambda: len(self.service.active) == 1)
        self.cmd("config", limit=2)
        self.wait(lambda: len(self.service.active) == 2)
        self.cmd("config", limit=1)
        runner.gates["a"].set()
        self.wait(lambda: len(self.service.active) == 1)
        self.assertEqual(self.cmd("jobs")[-1]["status"], "queued")
        runner.gates["b"].set()
        runner.gates["c"].set()
        self.wait_idle()
