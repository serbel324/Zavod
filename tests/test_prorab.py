from contextlib import ExitStack
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from zavod import prorab, repositories
from zavod.__main__ import main
from zavod.protocol import Invalid, validate_result
from zavod.repositories import Repository
from zavod.runner import Control, Runner
from zavod.server import Handler
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace, git


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())
YDB = dict(deployment="ydb", min_hosts=1, labels=[])
FINDING = dict(title="Empty input", description="Handle empty lists", criteria="Return an empty list",
               impact="Avoid a crash", evidence="See failing case", **prorab.WORKFLOW)


def answer(action, argument="", **values):
    return dict(action=action, argument=argument, message="Next step", memory=None, cluster=None,
                finding=None, pass_condition="") | values


class ProrabTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.workspace = Workspace(self.root)
        self.repo = str(self.root / "source")
        Path(self.repo).mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        self.file = Path(self.repo) / "sample"
        self.file.write_text("committed")
        git(self.repo, "add", "sample")
        git(self.repo, "commit", "-qm", "base")
        self.revision = git(self.repo, "rev-parse", "HEAD")
        self.now = 1000
        stack.enter_context(patch("zavod.prorab.time", side_effect=lambda: self.now))
        self.start()
        self.addCleanup(self.close)
        self.store.register(self.repo)
        self.store.db.commit()

    def start(self):
        self.store = Store(self.root / "state.db")
        self.service = Service(self.store, Runner(self.workspace, FAKE), self.workspace, 1)

    def close(self):
        if self.service.scheduler.is_alive():
            self.service.close()
        self.store.db.close()

    def command(self, action="show", **data):
        return self.service.command("prorab", dict(repo=self.repo, action=action) | data)

    def enable(self, **settings):
        return self.command("config", settings=dict(enabled=True, instructions="Find defects", cooldown=0) | settings)

    def claim(self, slots=1, **options):
        with self.store.db:
            return self.store.claim(slots, **options)

    def run_job(self, job):
        control = Control()
        self.service.active[job["id"]] = (job, control)
        self.service.work(job, control, self.store.config())
        return self.store.job(job["id"])

    def plan(self, result, callback=None):
        def agent(context, control, report):
            if callback:
                callback(context)
            return result, context["turn"]["revision"]
        with patch.object(self.service.runner, "run", agent):
            job = self.claim()
            self.assertEqual(job["stage"], "prorab")
            return self.run_job(job)

    def test_scheduling_and_finding_context_without_sqlite_json_functions(self):
        def deny_json(action, name, function, database, source):
            if action == sqlite3.SQLITE_FUNCTION and function.startswith("json"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store.db.set_authorizer(deny_json)
        self.command("disable")
        self.assertIsNone(self.claim())
        self.assertIsNone(prorab.next_wake(self.store))
        self.service.command("helper", dict(repo=self.repo, message="Human request"))
        self.assertEqual(self.run_job(self.claim())["outcome"], "reply")
        self.enable()
        self.assertEqual(prorab.enabled(self.store), [self.repo])
        self.plan(answer("propose", finding=FINDING))
        self.command("run")
        observed = []
        self.plan(answer("done"), observed.append)
        self.assertEqual(observed[0]["findings"], [dict(id=1, status="pending", task=None, title=FINDING["title"])])
        self.command("pause")
        self.assertFalse(prorab.enabled(self.store))
        self.assertIsNone(prorab.next_wake(self.store))

    def test_cli_gui_persist_disabled_defaults_and_settings(self):
        self.assertFalse(self.command()["policy"]["enabled"])
        self.assertIsNone(self.claim())
        with self.assertRaises(Invalid):
            self.command("enable")

        def send(request, timeout):
            # Exercise the actual authenticated HTTP command handler without a listening socket.
            handler = Handler.__new__(Handler)
            handler.server = SimpleNamespace(service=self.service, token="test")
            handler.headers = dict(request.header_items())
            handler.headers["Content-Length"] = str(len(request.data))
            handler.path = request.selector
            handler.request_version = "HTTP/1.1"
            handler.rfile = BytesIO(request.data)
            handler.wfile = BytesIO()
            handler.log_request = lambda *args: None
            handler.do_POST()
            headers, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
            self.assertIn(b"200 OK", headers, body)
            return BytesIO(body)

        with (patch("urllib.request.urlopen", side_effect=send), patch.dict("os.environ", ZAVOD_TOKEN="test"),
              patch("sys.stdout", new_callable=StringIO)):
            self.assertEqual(main(["config", "--prorab-limit", "0", "--prorab-model", "listed-fast",
                                   "--prorab-fast-mode", "on", "--prorab-reasoning-effort", "high"]), 0)
            self.assertEqual(main(["prorab", "config", "--repo", self.repo, "--enabled", "--instructions", "Look",
                                   "--code", "--external", "--sources", "org/project", "--max-findings", "3",
                                   "--release-size", "3", "--release-wait", "600"]), 0)
        self.close()
        self.start()
        view = self.service.view(dict(page="prorab", repo=self.repo))
        self.assertEqual(view["config"]["models"]["prorab"], "listed-fast")
        self.assertEqual(view["config"]["reasoning_efforts"]["prorab"], "high")
        self.assertTrue(view["config"]["fast_modes"]["prorab"])
        self.assertEqual(view["config"]["prorab_limit"], 0)
        self.assertEqual(view["prorab"]["policy"]["sources"], ["org/project"])
        self.assertEqual(view["prorab"]["policy"]["max_findings"], 3)
        self.assertEqual(view["prorab"]["policy"]["release_size"], 3)
        self.assertEqual(view["prorab"]["policy"]["release_wait"], 600)
        for settings in (dict(release_size=0), dict(release_wait=-1)):
            with self.assertRaises(Invalid):
                self.command("config", settings=settings)
        self.assertIsNone(self.claim())
        with self.assertRaises(Invalid):
            self.service.command("config", {"prorab_limit": -1})

    def test_single_slot_experiment_and_human_approval_at_zero(self):
        self.enable(code=True, local_experiments=True)
        for action in ("open", "experiment", "pass", "propose"):
            completed = self.run_job(self.claim())
            self.assertEqual(completed["outcome"], action, completed)
            self.assertEqual(completed["revision"], self.revision)
        self.assertFalse(self.store.list_tasks(None, True))
        self.assertFalse(self.store.chat(None))
        snapshot = self.command()
        finding, = snapshot["findings"]
        self.assertTrue(any(event["speaker"] == "experimenter" and event["investigation"] == finding["investigation"]
                            for event in snapshot["events"]))
        self.service.command("config", {"prorab_limit": 0})
        decision = dict(finding=finding["id"], version=finding["version"])
        updated = self.command("approve", **decision, changes={"title": "Handle empty input"})["findings"][0]
        self.assertFalse(self.store.list_tasks(None, True))
        with self.assertRaises(Invalid):
            self.command("schedule", **decision)
        decision.update(version=updated["version"])
        task = self.command("schedule", **decision)["findings"][0]["task"]
        self.assertEqual(task, self.command("schedule", **decision)["findings"][0]["task"])
        with self.assertRaises(Invalid):
            self.service.command("submit", {"task": task})
        with self.assertRaises(Invalid):
            self.service.command("edit", {"task": task, "title": "stale"})
        self.file.write_text("new main")
        git(self.repo, "commit", "-qam", "advance")
        self.close()
        self.start()
        for stage in ("prorab_submit", "implement", "code_review"):
            job = self.claim()
            self.assertEqual(job["stage"], stage)
            self.assertFalse(job["autonomous"])
            self.assertEqual(self.run_job(job)["status"], "done")
        delivered = self.store.task(task)
        self.assertEqual(delivered["base"], self.revision)
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual(delivered["title"], "Handle empty input")
        self.assertIsNone(self.claim())
        self.service.command("delete", {"task": task})
        self.assertEqual(self.command("schedule", **decision)["findings"][0]["status"], "deleted")
        self.assertFalse(self.store.list_tasks(None, True))

    def test_managed_draft_discussion_and_human_code_review_preserve_autonomous_limits(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING | dict(human_code_review=True)))
        self.service.command("config", {"prorab_limit": 0})
        draft = self.store.task(1)
        self.service.command("reply", dict(task=1, message="Add an empty-input criterion", waiting=[]))
        self.assertEqual(self.run_job(self.claim())["outcome"], "reply")
        self.assertEqual(self.store.task(1), draft)
        self.assertIsNone(self.claim())

        self.service.command("config", {"prorab_limit": 1})
        for stage in ("prorab_submit", "implement"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        review = self.store.turns(task=1)[-1]
        self.assertEqual((review["stage"], review["status"]), ("human_code_review", "waiting_input"))
        self.assertIsNone(self.claim())
        self.service.command("config", {"prorab_limit": 0})
        decision = dict(task=1, job=review["id"], base=self.revision, revision=review["revision"], decision="approve")
        self.service.command("review-code", decision)
        with self.assertRaises(Invalid):
            self.service.command("review-code", decision)
        self.assertEqual(self.store.job(review["id"])["result_revision"], review["revision"])
        self.assertIsNone(self.claim())
        self.service.command("config", {"prorab_limit": 1})
        automated = self.claim()
        self.assertEqual((automated["stage"], automated["revision"]), ("code_review", review["revision"]))
        self.assertTrue(automated["autonomous"])
        self.assertEqual(self.run_job(automated)["outcome"], "approve")
        self.assertEqual(self.store.task(1)["state"], "delivered")

    def test_autonomous_policy_uses_normal_review_and_merge_chain(self):
        self.enable(code=True, submit=True, auto_merge=True)
        for stage in ("prorab", "prorab_submit", "implement", "code_review", "auto_merge"):
            job = self.claim()
            self.assertEqual(job["stage"], stage)
            self.assertTrue(job["autonomous"])
            self.service.command("config", {"prorab_limit": 0})
            self.assertIsNone(self.claim())
            result = self.run_job(job)
            self.assertEqual(result["status"], "done", result)
            self.assertIsNone(self.claim())
            self.service.command("config", {"prorab_limit": 1})
        self.assertEqual(self.store.task(1)["state"], "merged")
        self.assertTrue(any("merged" in entry["body"] for entry in self.command()["events"]))

    def queue_release(self):
        self.enable(submit=True, auto_merge=True, release_size=2)
        first = FINDING | dict(auto_merge=True)
        second = first | dict(title="Duplicates", description="Handle repeats", criteria="Keep one", priority=3)
        self.plan(answer("submit", finding=first))
        self.assertFalse(self.store.list_tasks(None, True))
        self.command("run")
        self.plan(answer("submit", finding=second))
        snapshot = self.command()
        self.assertEqual([item["proposal"] for item in snapshot["findings"]], [second, first])
        self.assertEqual([item["task"] for item in snapshot["findings"]], [1, 1])
        self.assertEqual([item["waiting_task"] for item in snapshot["investigations"]], [None, 1, 1])
        with self.assertRaises(Invalid):
            self.command("message", investigation=2, finding=1, version=1, message="Hold this finding")
        self.assertEqual(len(self.store.list_tasks(None, True)), 1)
        task = self.store.task(1)
        self.assertEqual(task["priority"], 3)
        for finding in (first, second):
            self.assertIn(finding["description"], task["description"])
            self.assertIn(finding["criteria"], task["criteria"])

    def assert_release_events(self, outcome, revision):
        events = [entry for entry in self.command()["events"] if entry["body"] == f"Task #1 {outcome}"]
        self.assertCountEqual([(entry["investigation"], entry["revision"]) for entry in events],
                              [(2, revision), (3, revision)])

    def test_release_retry_reuses_branch_and_reports_local_delivery_to_all_owners(self):
        self.queue_release()
        create = self.workspace.create_task_branch

        def fail_after_creation(*args):
            create(*args)
            raise Invalid("interrupted")

        with patch.object(self.workspace, "create_task_branch", side_effect=fail_after_creation):
            failed = self.run_job(self.claim())
        self.assertEqual(failed["status"], "failed")
        self.assert_release_events(f"turn #{failed['id']} failed: interrupted", self.revision)
        reserved = self.store.branch_reservation(1)
        self.service.command("retry", dict(job=failed["id"]))
        self.close()
        self.start()
        for stage in ("prorab_submit", "implement", "code_review", "auto_merge"):
            job = self.claim()
            self.assertTrue(job["autonomous"])
            self.assertEqual(job["stage"], stage)
            result = self.run_job(job)
            self.assertEqual(result["status"], "done", result)
        task = self.store.task(1)
        self.assertEqual((task["branch"], task["state"]), (reserved["branch"], "merged"))
        self.assertEqual(len(self.store.turns(task=1)), 4)
        self.assert_release_events("submitted", self.revision)
        self.assert_release_events("delivered", task["revision"])
        self.assert_release_events("merged", task["revision"])
        self.service.command("delete", dict(task=1))
        self.assert_release_events("deleted", None)
        self.assertEqual([item["status"] for item in self.command()["findings"]], ["deleted", "deleted"])

    def test_release_opens_and_merges_one_github_pull_for_reviewed_revision(self):
        self.queue_release()
        for stage in ("prorab_submit", "implement", "code_review"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        task = self.store.task(1)
        revision = task["revision"]

        def destination(repository, *args):
            repository.host = "github.com"
            repository.project = repository.source_project = "github.com/owner/project"
            repository.source_details = {"id": 9}

        status = repositories.BranchStatus(ready=[repositories.ReadyBranch(task, (self.revision,))],
                                           repository_id=9, tip=self.revision)
        with (patch.object(Repository, "configure_destination", destination),
              patch.object(Repository, "auto_merge_status", return_value=("main", status)),
              patch.object(Repository, "pr_revision", return_value=revision),
              patch.object(Repository, "create_pr", return_value={"number": 12}) as create,
              patch.object(Repository, "merge_pull", return_value=({"revision": "landed"}, None)) as merge,
              patch.object(self.service, "schedule_post_merge_conflicts", return_value={})):
            result = self.run_job(self.claim())
        self.assertEqual(result["outcome"], "merged", result)
        create.assert_called_once()
        self.assertEqual(create.call_args.args[2], revision)
        merge.assert_called_once()
        self.assertEqual(merge.call_args.args, (12, "main", revision))
        self.assertEqual(json.loads(result["auto_merge_destination"])["number"], 12)
        self.assert_release_events("merged", revision)

    def test_batch_deadline_refreshes_after_discussion(self):
        self.enable(submit=True, release_size=3, release_wait=60)
        self.plan(answer("submit", finding=FINDING))
        self.now = 1050
        self.command("run")
        self.plan(answer("submit", finding=FINDING | dict(priority=3)))

        def view():
            return self.service.view(dict(page="prorab", repo=self.repo))["prorab"]["findings"]

        second, first = view()
        self.assertEqual((first["release_due"], second["release_due"]), (1060, 1110))
        self.assertEqual((first["batch_due"], second["batch_due"]), (1060, 1060))
        self.command("message", investigation=first["investigation"], finding=first["id"],
                     version=first["version"], message="Hold this finding")
        second, first = view()
        self.assertNotIn("batch_due", first)
        self.assertEqual((second["release_due"], second["batch_due"]), (1110, 1110))
        self.assertEqual(prorab.next_wake(self.store), 1110)

    def test_batch_deadlines_follow_size_boundaries_while_capacity_is_blocked(self):
        self.enable(submit=True, release_size=3, release_wait=60, max_tasks=0)
        for arrival in (1000, 1010, 1020, 1030):
            self.now = arrival
            self.command("run")
            self.plan(answer("submit", finding=FINDING))
        # A shorter wait can give the newest member the earliest deadline in its batch.
        self.command("config", settings=dict(release_wait=40))
        self.now = 1040
        self.command("run")
        self.plan(answer("submit", finding=FINDING))
        self.assertEqual([row["batch_due"] for row in self.command()["findings"]], [1080, 1080, 1060, 1060, 1060])
        updated = self.command("reject", finding=1, version=1, message="Withdraw first")
        self.assertEqual([row.get("batch_due") for row in updated["findings"]], [1080, 1070, 1070, 1070, None])

    def test_partial_release_deadline_survives_restart_capacity_and_permission_changes(self):
        self.enable(submit=True, auto_merge=True, release_size=3, release_wait=60)
        self.plan(answer("submit", finding=FINDING | dict(auto_merge=True)))
        self.command("run")
        self.now += 30
        self.plan(answer("submit", finding=FINDING | dict(auto_merge=True, title="Second")))
        self.assertEqual(prorab.next_wake(self.store), 1060)
        self.assertEqual(self.command()["usage"]["findings"], 2)
        self.assertIsNone(self.claim())
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main")
        self.close()
        self.start()
        self.assertEqual(prorab.next_wake(self.store), 1060)
        self.command("config", settings=dict(max_tasks=0))
        self.now = 1060
        self.assertIsNone(self.claim())
        self.command("config", settings=dict(max_tasks=1, submit=False))
        self.assertIsNone(self.claim())
        self.assertEqual([row["batch_due"] for row in self.command()["findings"]], [1060, 1060])
        self.command("config", settings=dict(submit=True, auto_merge=False))
        self.assertIsNone(self.claim())
        self.assertFalse(self.store.list_tasks(None, True))
        self.command("config", settings=dict(auto_merge=True))
        submit = self.claim()
        self.assertEqual((submit["stage"], submit["revision"]), ("prorab_submit", self.revision))
        self.close()
        self.start()
        result = self.run_job(self.claim())
        self.assertEqual((result["id"], result["result_revision"]), (submit["id"], self.revision))
        self.assertEqual(self.store.task(1)["base"], self.revision)
        self.assert_release_events("submitted", self.revision)

    def test_release_separates_checkouts_revisions_workflows_and_manual_decisions(self):
        self.enable(submit=True, release_size=2, max_findings=10)
        self.plan(answer("submit", finding=FINDING))
        other = self.repo + "-other"
        git(self.repo, "clone", "-q", self.repo, other)
        self.store.register(other)
        self.command("config", repo=other, settings=dict(enabled=True, instructions="Other", submit=True, release_size=2))
        self.now += 1
        self.plan(answer("submit", finding=FINDING))
        self.assertEqual(self.command(repo=other)["findings"][0]["status"], "batching")
        for setting in ("design", "human_design_review", "human_code_review", "experiments"):
            self.now += 1
            self.command("run")
            self.plan(answer("submit", finding=FINDING | {setting: True}))
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main")
        self.now += 1
        self.command("run")
        self.plan(answer("submit", finding=FINDING))
        self.assertFalse(self.store.list_tasks(None, True))
        for repo in (self.repo, other):
            for row in self.command(repo=repo)["findings"]:
                self.assertEqual(row["batch_due"], row["release_due"])
        self.command("schedule", finding=1, version=1)
        self.assertFalse(self.store.task(1)["autonomous"])
        self.assertEqual(self.store.task(1)["title"], FINDING["title"])
        self.assertEqual(self.command()["usage"]["findings"], 5)
        self.assertEqual(self.command(repo=other)["usage"]["findings"], 1)

    def test_release_discussion_withdraws_finding_before_deadline(self):
        self.enable(submit=True, release_size=2, release_wait=10)
        self.plan(answer("submit", finding=FINDING))
        self.command("message", investigation=2, finding=1, version=1, message="Check the impact first")
        self.now += 10
        result = self.plan(answer("submit", finding=FINDING))
        self.assertEqual(result["outcome"], "reply")
        self.assertFalse(self.store.list_tasks(None, True))
        self.assertEqual(self.command()["findings"][0]["status"], "pending")
        with self.assertRaises(Invalid):
            self.command("schedule", finding=1, version=1)

    def test_expired_release_notifies_dashboard_even_without_a_claim(self):
        self.service.command("config", dict(limit=2, prorab_limit=1))
        self.enable(submit=True, release_size=2, release_wait=10)
        self.plan(answer("submit", finding=FINDING))
        self.command("run")
        busy = self.claim()
        self.service.active[busy["id"]] = (busy, Control())
        before = self.service.view({"page": "dashboard"})
        self.now += 10
        # Stop after dispatch reaches its first idle wait with one free worker.
        with patch.object(self.service.changed, "wait", side_effect=StopIteration), self.assertRaises(StopIteration):
            self.service.dispatch()
        after = self.service.view({"page": "dashboard"})
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual(after["active"], 1)
        self.assertEqual(after["dashboard"]["tasks"], {"draft": 1})
        self.assertEqual(after["dashboard"]["stages"]["prorab_submit"], {"queued": 1})

    def test_expired_release_progresses_on_task_deletion_without_planning(self):
        self.enable(submit=True, release_size=2, release_wait=10)
        self.plan(answer("propose", finding=FINDING))
        self.command("run")
        self.plan(answer("submit", finding=FINDING | dict(title="Separate")))
        self.command("schedule", finding=1, version=1)
        self.now += 10
        self.assertFalse(self.claim()["autonomous"])
        self.assertIsNone(self.claim())
        self.assertEqual(self.command()["findings"][0]["status"], "batching")
        self.service.command("delete", dict(task=1))
        job = self.claim()
        self.assertEqual((job["stage"], job["task"]), ("prorab_submit", 2))
        self.assertEqual(self.store.task(2)["title"], "Separate")
        self.assertEqual([item["waiting_task"] for item in self.command()["investigations"]], [None, None, 2])

    def test_upgrade_preserves_existing_task_and_allows_shared_release(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING))
        before = self.store.task(1)
        with self.store.db:
            self.store.db.execute("DROP INDEX pending_releases")
            self.store.db.execute("ALTER TABLE findings DROP COLUMN release_due")
            self.store.db.execute("CREATE UNIQUE INDEX old_task_link ON findings(task)")
        self.close()
        self.start()
        self.assertEqual(self.store.task(1), before)
        self.assertEqual(self.store.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.run_job(self.claim())["outcome"], "submitted")
        self.service.command("delete", dict(task=1))
        self.command("config", settings=dict(release_size=2))
        for title in ("First", "Second"):
            self.command("run")
            self.plan(answer("submit", finding=FINDING | dict(title=title)))
        self.assertEqual([item["task"] for item in self.command()["findings"]], [2, 2, 1])
        self.assertEqual(self.store.rows("PRAGMA foreign_key_check"), [])

    def queue_autonomous_review(self):
        self.enable(submit=True)
        for stage in ("prorab", "prorab_submit", "implement"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        return self.store.turns(task=1)[-1]

    def test_busy_checkout_defers_autonomous_approval(self):
        review = self.queue_autonomous_review()
        self.check_deferred_delivery(review, self.service.repository_locks[self.repo], "approve")

    def test_linked_publication_defers_autonomous_sceptic_approval(self):
        self.queue_autonomous_review()
        review = self.claim()
        with self.store.db:
            self.store.finish(review, dict(action="changes", message="Consider a rename",
                                           open_issues=["Rename the parser module"]), review["revision"])
        sceptic = self.store.turns(task=1)[-1]
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-qb", "linked", str(linked))
        self.check_deferred_delivery(sceptic, repositories.local_target_lock(linked, git), "assess")

    def check_deferred_delivery(self, turn, lock, outcome):
        with patch.object(self.service.runner, "run", wraps=self.service.runner.run) as run:
            self.check_deferred_publication(turn, lock, outcome)
            self.assertEqual(sum(call.args[0]["turn"]["id"] == turn["id"] for call in run.call_args_list), 1)
        with self.service.changed:
            task = self.store.task(1)
            self.assertEqual((task["state"], task["revision"]), ("delivered", turn["revision"]))
            self.assertEqual([entry["revision"] for entry in self.store.chat(1)
                              if entry["job"] == turn["id"] and entry["speaker"] in ("reviewer", "sceptic")],
                             [turn["revision"]])

    def test_busy_checkout_defers_autonomous_merge_and_releases_only_slot(self):
        self.check_deferred_merge(self.service.repository_locks[self.repo])

    def test_linked_publication_defers_autonomous_merge_and_releases_only_slot(self):
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-qb", "linked", str(linked))
        self.check_deferred_merge(repositories.local_target_lock(linked, git))

    def queue_autonomous_merge(self):
        self.enable(submit=True, auto_merge=True)
        for stage in ("prorab", "prorab_submit", "implement", "code_review"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        merge = self.store.turns(task=1)[-1]
        self.assertEqual(merge["stage"], "auto_merge")
        return merge

    def check_deferred_merge(self, lock):
        merge = self.queue_autonomous_merge()
        approved = self.store.task(1)["revision"]
        manual = self.check_deferred_publication(merge, lock, "merged")
        with self.service.changed:
            self.assertEqual(self.store.task(1)["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "main^1", "main^2").splitlines(), [manual, approved])

    def test_autonomous_merge_retries_contention_after_initial_recovery(self):
        merge = self.queue_autonomous_merge()
        git(self.repo, "commit", "--allow-empty", "-qm", "Diverge before conflict probe")
        manual = git(self.repo, "rev-parse", "main")
        directory = repositories.publication_directory(self.repo, git)
        local_target = Repository.local_target

        def contend(repository, base, **options):
            # Another writer can win either acquisition after the initial recovery releases the lock.
            if options.get("probe", False) == block_probe:
                locks.enter_context(repositories.target_publication_lock(directory, None))
            return local_target(repository, base, **options)

        def expect_deferral():
            deferred = self.run_job(self.claim())
            self.assertEqual((deferred["id"], deferred["status"]), (merge["id"], "queued"), deferred)
            self.assertGreater(deferred["retry_at"], clock.return_value)
            self.assertEqual(git(self.repo, "rev-parse", "main"), manual)
            clock.return_value = deferred["retry_at"]

        with (patch("zavod.store.time", return_value=self.now) as clock, patch("zavod.service.time", clock),
              patch.object(repositories, "sleep", side_effect=AssertionError("Unexpected lock wait"))):
            for block_probe in (True, False):
                with ExitStack() as locks, patch.object(Repository, "local_target", contend):
                    expect_deferral()
            with repositories.publication_lock(directory, None):
                journal = directory / "transaction"
                journal.touch()
                expect_deferral()
                journal.unlink()
                expect_deferral()
            finished = self.run_job(self.claim())
        self.assertEqual((finished["outcome"], finished["result_revision"]), ("merged", merge["revision"]))
        self.assertEqual(git(self.repo, "rev-parse", "main^1", "main^2").splitlines(), [manual, merge["revision"]])

    def check_deferred_publication(self, turn, lock, outcome):
        self.assertEqual(self.store.config()["parallelism"], 1)
        self.command("open", message="Independent")
        with (patch("zavod.store.time", side_effect=lambda: self.now),
              patch("zavod.service.time", side_effect=lambda: self.now)):
            with lock:
                self.service.start()
                with self.service.changed:
                    self.assertTrue(self.service.changed.wait_for(lambda: self.store.rows(
                        "SELECT 1 FROM investigations WHERE subject='Independent' AND status='commit'"), 10))
                    deferred = self.store.job(turn["id"])
                    self.assertEqual(deferred["status"], "queued")
                    self.assertGreater(deferred["retry_at"], self.now)
                    self.service.command("helper", dict(repo=self.repo, message="Human request"))
                    self.assertTrue(self.service.changed.wait_for(lambda: self.store.rows(
                        "SELECT 1 FROM jobs WHERE stage='help' AND outcome='reply'"), 10))
                self.assertEqual(git(self.repo, "rev-parse", "main"), self.revision)
                git(self.repo, "commit", "--allow-empty", "-qm", "Manual update")
                manual = git(self.repo, "rev-parse", "main")
            with self.service.changed:
                self.now = deferred["retry_at"]
                self.service.notify()
                self.assertTrue(self.service.changed.wait_for(
                    lambda: self.store.job(turn["id"])["outcome"] == outcome, 10))
                finished = self.store.job(turn["id"])
                self.assertEqual(finished["result_revision"], turn["revision"])
                self.assertEqual(finished["model_info"], deferred["model_info"])
            return manual

    def test_deferred_review_rechecks_issues_after_restart(self):
        review = self.queue_autonomous_review()
        self.service.command("issue", dict(task=1, message="Check empty lists"))
        with self.service.repository_locks[self.repo]:
            deferred = self.run_job(self.claim())
        self.assertEqual(deferred["status"], "queued")
        self.close()
        self.start()
        self.service.command("dismiss", dict(task=1, issue=1, reason="Already covered"))
        dismissed, = self.store.issues(1)
        self.service.command("issue", dict(task=1, message="Cover missing values"))
        with (patch("zavod.store.time", return_value=deferred["retry_at"]),
              patch.object(self.service.runner, "run") as run):
            finished = self.run_job(self.claim())
            run.assert_not_called()
        self.assertEqual((finished["id"], finished["result_revision"]), (review["id"], review["revision"]))
        self.assertEqual(self.store.task(1)["state"], "active")
        previous, new = self.store.issues(1)
        self.assertEqual(previous, dismissed)
        self.assertEqual(new["state"], "open")
        self.assertEqual(self.store.turns(task=1)[-1]["stage"], "implement")

    def test_delivery_retry_defers_while_an_interrupted_publication_still_owns_its_journal(self):
        review = self.queue_autonomous_review()
        with self.service.repository_locks[self.repo]:
            deferred = self.run_job(self.claim())
        git(self.repo, "commit", "--allow-empty", "-qm", "Manual update")
        directory = repositories.publication_directory(self.repo, git)
        journal = directory / "transaction"
        with (patch.object(self.service.runner, "run") as run,
              patch("zavod.store.time", return_value=deferred["retry_at"]) as clock,
              patch("zavod.service.time", clock)):
            with (repositories.publication_lock(directory, None),
                  patch.object(repositories, "sleep", side_effect=AssertionError("Unexpected lock wait"))):
                journal.touch()
                retry = self.run_job(self.claim())
                self.assertEqual((retry["id"], retry["status"]), (review["id"], "queued"))
                self.assertGreater(retry["retry_at"], deferred["retry_at"])
                journal.unlink()
            clock.return_value = retry["retry_at"]
            finished = self.run_job(self.claim())
            run.assert_not_called()
        self.assertEqual((finished["outcome"], finished["result_revision"]), ("approve", review["revision"]))

    def test_deferred_review_cannot_deliver_a_moved_branch(self):
        review = self.queue_autonomous_review()
        with self.service.repository_locks[self.repo]:
            deferred = self.run_job(self.claim())
        task_ref = "refs/heads/" + self.store.task(1)["branch"]
        git(self.repo, "update-ref", task_ref, self.revision, review["revision"])
        with patch("zavod.store.time", return_value=deferred["retry_at"]):
            failed = self.run_job(self.claim())
        self.assertEqual((failed["id"], failed["status"], failed["result_revision"]), (review["id"], "failed", None))
        self.assertEqual(self.store.task(1)["state"], "active")
        self.assertEqual(git(self.repo, "rev-parse", task_ref), self.revision)
        self.assertFalse(any(entry["speaker"] == "reviewer" for entry in self.store.chat(1)))
        git(self.repo, "update-ref", task_ref, review["revision"], self.revision)
        self.service.command("retry", dict(job=review["id"]))
        with patch.object(self.service.runner, "run") as run:
            finished = self.run_job(self.claim())
            run.assert_not_called()
        self.assertEqual((finished["outcome"], finished["result_revision"]), ("approve", review["revision"]))
        self.assertEqual(self.store.task(1)["state"], "delivered")

    def test_scheduled_task_waits_are_independent_of_general_task_notifications(self):
        self.enable(max_tasks=2)
        for subject in ("First", "Second", "Watch all"):
            self.command("open", message=subject)
        for title in ("First", "Second"):
            self.plan(answer("propose", finding=FINDING | {"title": title}))
        self.plan(answer("wait", "task"))
        for finding in (1, 2):
            self.command("schedule", finding=finding, version=1)
        scheduled = self.command()["investigations"]
        self.assertEqual([item["waiting_task"] for item in scheduled], [None, 1, 2, None])
        # Upgrade a database where both kinds of wait were stored as status='task'.
        with self.store.db:
            self.store.db.execute("ALTER TABLE investigations DROP COLUMN waiting_task")
        self.close()
        self.start()
        self.assertEqual(self.command()["investigations"], scheduled)
        self.service.command("delete", {"task": 1})
        _, first, unchanged, watcher = self.command()["investigations"]
        self.assertEqual(unchanged, scheduled[2])
        self.assertEqual((first["status"], watcher["status"]), ("ready", "ready"))
        self.assertIsNone(first["waiting_task"])
        self.service.command("delete", {"task": 2})
        self.assertEqual(self.command()["investigations"][2]["status"], "ready")

    def test_done_reconsiders_concurrent_merge_only_for_its_investigation(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING))
        for stage in ("prorab_submit", "implement", "code_review"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        revision = self.store.task(1)["revision"]

        def merge(context):
            with self.store.db:
                self.store.mark_task_merged(1, revision)

        interrupted = self.plan(answer("done"), merge)
        self.assertEqual(interrupted["outcome"], "continue")
        self.close()
        self.start()
        observed = []
        result = self.plan(answer("done"), observed.append)
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["investigation"], interrupted["investigation"])
        self.assertTrue(any(entry["speaker"] == "task" and entry["revision"] == revision and "merged" in entry["body"]
                            for entry in observed[0]["thread"]))
        self.command("open", message="Unrelated")
        result = self.plan(answer("done"), lambda context: self.service.command("delete", {"task": 1}))
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(self.command()["investigations"][1]["status"], "ready")

    def test_commit_during_exploration_done_skips_idle_backoff_but_keeps_cooldown(self):
        self.enable(cooldown=10)

        def advance(context):
            git(self.repo, "commit", "--allow-empty", "-qm", "advance")
            with self.store.db:
                prorab.observe_head(self.store, self.repo, git(self.repo, "rev-parse", "HEAD"))

        result = self.plan(answer("done"), advance)
        self.assertEqual(result["revision"], self.revision)
        self.assertEqual(prorab.next_wake(self.store), self.now + 10)
        self.assertIsNone(self.claim())
        self.now += 10
        result = self.plan(answer("done"))
        self.assertEqual(result["revision"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(prorab.next_wake(self.store), self.now + 900)

        # A timer starts the next turn while the persisted status is still idle.
        self.now += 900
        interrupted = self.plan(answer("done"), advance)
        self.assertEqual(interrupted["result_revision"], result["revision"])
        self.assertEqual(prorab.next_wake(self.store), self.now + 10)
        self.assertIsNone(self.claim())
        self.now += 10
        resumed = self.plan(answer("done"))
        self.assertEqual(resumed["revision"], git(self.repo, "rev-parse", "HEAD"))

    def test_submission_timeout_releases_single_slot_and_retry_reuses_branch(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING))
        self.command("open", message="Independent")
        create = self.workspace.create_task_branch

        def expire(*args):
            create(*args)
            timer.Timer.call_args.args[1]()

        with (patch("zavod.service.threading") as timer,
              patch.object(self.workspace, "create_task_branch", side_effect=expire)):
            failed = self.run_job(self.claim())
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.store.task(1)["state"], "draft")
        reservation = self.store.branch_reservation(1)
        # The failure first wakes the submission's own investigation.
        owner = self.command()["findings"][0]["investigation"]
        self.assertEqual(self.plan(answer("done"))["investigation"], owner)
        independent = self.plan(answer("done"))
        self.assertEqual(prorab.investigation(self.store, self.repo, independent["investigation"])["subject"], "Independent")
        self.service.command("retry", {"job": failed["id"]})
        with patch.object(self.workspace, "create_task_branch", wraps=create) as recreate:
            submitted = self.run_job(self.claim())
        recreate.assert_not_called()
        self.assertEqual(submitted["outcome"], "submitted")
        self.assertEqual(submitted["result_revision"], reservation["revision"])
        self.assertEqual(self.store.task(1)["branch"], reservation["branch"])
        self.assertEqual(self.workspace.worktree_record(self.store.task(1)).read_bytes(), b"")
        self.assertEqual([job["stage"] for job in self.store.turns(task=1)], ["prorab_submit", "implement"])

    def test_halt_during_managed_submission_still_requeues(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING))

        def halt(*args, **kwargs):
            self.service.command("halt", {})
            return {}

        with patch.object(Repository, "submission_heads", side_effect=halt):
            interrupted = self.run_job(self.claim())
        self.assertEqual(interrupted["status"], "queued")
        self.assertIsNone(self.store.branch_reservation(1))
        self.service.command("resume", {})
        self.assertEqual(self.run_job(self.claim())["outcome"], "submitted")

    def test_pause_during_review_preserves_delivery_without_optional_experiment(self):
        self.enable(submit=True, code=True, local_experiments=True, auto_merge=True)
        self.plan(answer("submit", finding=FINDING | dict(experiments=True, auto_merge=True)))
        self.run_job(self.claim())
        revision = self.run_job(self.claim())["result_revision"]

        def approve(context, control, report):
            self.command("pause")
            return dict(action="approve", message="Ready", followup_scenario="Measure", pass_condition="OK"), revision

        with patch.object(self.service.runner, "run", approve):
            review = self.run_job(self.claim())
        self.assertEqual((review["outcome"], review["result_revision"]), ("approve", revision))
        self.assertEqual(self.store.task(1)["state"], "delivered")
        self.assertTrue(any(message["job"] == review["id"] and message["revision"] == revision
                            and "Skipped follow-up" in message["body"] for message in self.store.chat(1)))
        self.assertIsNone(self.claim())
        self.command("resume")
        self.assertFalse(any(job["stage"] == "experiment" for job in self.store.turns(task=1)))
        self.assertEqual(self.claim()["stage"], "auto_merge")

    def test_memory_conflict_and_policy_change_during_turn(self):
        self.enable(submit=True)
        def edit(context):
            self.command("memory", memory="human", version=context["memory_version"])
        self.plan(answer("continue", memory="model"), edit)
        self.assertEqual(self.command()["memory"], "human")
        self.assertTrue(self.command(search="Unapplied")["events"])
        with self.assertRaises(Invalid):
            self.command("memory", memory="lost update", version=0)
        with self.assertRaises(Invalid):
            self.command("memory", memory="é" * 17000, version=1)
        result = self.plan(answer("submit", finding=FINDING), lambda context: self.command("pause"))
        self.assertEqual(result["outcome"], "stale")
        self.assertFalse(self.command()["findings"])
        self.command("resume")
        result = self.plan(answer("ask"), lambda context: self.command("message", message="Change focus"))
        self.assertEqual(result["outcome"], "stale")
        self.assertEqual(self.command()["investigations"][0]["status"], "ready")

    def test_revoke_submission_between_remote_probe_and_reservation(self):
        self.enable(submit=True)
        self.plan(answer("submit", finding=FINDING))
        def revoke(*args, **kwargs):
            self.command("config", settings={"submit": False})
            return {}
        with patch.object(Repository, "submission_heads", side_effect=revoke):
            job = self.run_job(self.claim())
        self.assertEqual(job["status"], "failed")
        self.assertIsNone(self.store.branch_reservation(1))
        self.assertEqual(self.store.task(1)["state"], "draft")
        self.service.command("retry", {"job": job["id"]})
        self.assertNotEqual(self.claim()["stage"], "prorab_submit")
        self.command("config", settings={"submit": True})
        self.service.command("config", {"prorab_limit": 2})
        self.assertEqual(self.run_job(self.claim())["outcome"], "submitted")
        self.assertEqual(len(self.store.list_tasks(None, True)), 1)

    def test_denied_code_blocks_both_experiment_paths_and_direct_inspection(self):
        self.enable(local_experiments=True, cluster_experiments=True)
        for cluster in (YDB, None):
            result = self.plan(answer("experiment", message="SELECT 1", pass_condition="one", cluster=cluster))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(self.command()["usage"]["experiments"], 0)
            self.command("run")
        with patch("zavod.prorab.subprocess.Popen") as popen:
            with self.assertRaises(Invalid):
                prorab.read_evidence(result, answer("inspect", "file sample"), self.command()["policy"], Control())
            popen.assert_not_called()
        with self.assertRaises(Invalid):
            validate_result("prorab", answer("done", enabled=True), clusters=True)

    def test_tree_reads_and_external_evidence_are_scoped(self):
        self.enable(code=True, external=True, sources=["owner/repo"])
        self.file.write_text("uncommitted")
        self.plan(answer("inspect", "file sample"))
        self.assertIn("committed", self.command()["events"][1]["body"])
        self.assertFalse(self.command(search="uncommitted")["events"])
        with patch.object(Repository, "github", return_value="Issue 42") as github:
            self.plan(answer("issues", "owner/repo 42/comments"))
            github.assert_called_once_with("/issues/42/comments?per_page=20", "--include",
                                           project="github.com/owner/repo", timeout=10)
            self.plan(answer("issues", "other/repo"))
            self.assertEqual(github.call_count, 1)
        self.assertTrue(self.command(search="Source unavailable")["events"])
        self.assertIsNone(self.claim())
        other = self.repo + "-other"
        self.store.register(other)
        self.assertFalse(self.command(repo=other)["events"])
        with self.assertRaises(Invalid):
            self.command("message", repo=other, investigation=1, message="wrong checkout")

    def test_finding_feedback_preserves_independent_source_backoff(self):
        self.enable(cooldown=10, external=True, sources=["owner/repo"])
        self.plan(answer("propose", finding=FINDING))
        self.command("open", message="Check upstream issues")
        self.now += 10
        limited = repositories.GitHubError("Limited", 429, {"retry-after": "3600"})
        with (patch("zavod.repositories.time", return_value=self.now),
              patch.object(Repository, "github", side_effect=limited)):
            self.plan(answer("issues", "owner/repo"))
        waiting = self.command()["investigations"][-1]
        self.assertEqual((waiting["status"], waiting["failures"], waiting["due"]), ("idle", 1, self.now + 3600))

        self.now += 10
        research = self.command("investigate", finding=1, version=1, message="Measure it")
        discovery, owner, other = research["investigations"]
        self.assertEqual(other, waiting)
        self.assertEqual((discovery["status"], owner["status"]), ("ready", "ready"))
        self.assertEqual(self.plan(answer("done"))["investigation"], owner["id"])
        self.now += 10
        self.assertEqual(self.plan(answer("done"))["investigation"], discovery["id"])

        self.now += 10
        finding, = self.command()["findings"]
        rejected = self.command("reject", finding=finding["id"], version=finding["version"], message="Too rare")
        discovery, owner, other = rejected["investigations"]
        self.assertEqual(other, waiting)
        self.assertEqual((discovery["status"], owner["status"]), ("ready", "done"))
        self.assertEqual(self.plan(answer("wait", "commit"))["investigation"], discovery["id"])
        self.close()
        self.start()
        self.now = waiting["due"] - 1
        self.assertIsNone(self.claim())
        self.assertEqual(prorab.next_wake(self.store), waiting["due"])
        self.now += 1
        self.assertEqual(self.claim()["investigation"], waiting["id"])

    def test_finding_feedback_leaves_failed_exploration_in_backoff(self):
        self.enable(external=True, sources=["owner/repo"])
        self.command("open", message="Check empty input")
        self.plan(answer("propose", finding=FINDING))
        with patch.object(Repository, "github", side_effect=OSError("Offline")):
            self.plan(answer("issues", "owner/repo"))
        waiting = self.command()["investigations"][0]
        self.assertEqual(waiting["failures"], 1)
        rejected = self.command("reject", finding=1, version=1, message="Too rare")
        self.assertEqual(rejected["investigations"][0], waiting)
        self.assertIsNone(self.claim())

    def test_sleep_cooldown_commit_and_backoff_survive_restart(self):
        self.enable(cooldown=10)
        self.plan(answer("wait", "1100"))
        self.service.command("config", {"limit": 4})
        self.assertEqual(prorab.next_wake(self.store), 1100)
        self.close()
        self.start()
        self.now = 1099
        self.assertIsNone(self.claim())
        self.now = 1100
        self.plan(answer("wait", "commit"))
        with self.store.db:
            self.assertTrue(prorab.observe_head(self.store, self.repo, "new"))
            self.assertFalse(prorab.observe_head(self.store, self.repo, "new"))
        self.command("run")
        self.assertIsNone(self.claim())
        self.now += 10
        self.plan(answer("done"))
        self.assertEqual(prorab.next_wake(self.store), self.now + 900)
        self.service.command("remove-repo", {"repo": self.repo})
        self.service.command("add-repo", {"path": self.repo})
        self.assertFalse(self.command()["policy"]["enabled"])

    def test_human_priority_fair_rotation_live_slots_and_blocked_experiment(self):
        self.enable(code=True, local_experiments=True)
        other = self.repo + "-other"
        self.store.register(other)
        self.command("config", repo=other, settings=dict(enabled=True, instructions="Other", cooldown=0))
        self.service.command("helper", dict(repo=self.repo, message="Human request"))
        self.assertEqual(self.claim()["stage"], "help")
        first = self.claim()
        self.assertEqual(first["repository"], self.repo)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='done' WHERE id=?", (first["id"],))
        self.assertIsNone(self.claim(active_ids=[first["id"]]))
        second = self.claim()
        self.assertEqual(second["repository"], other)
        self.command("pause", repo=other)
        self.service.command("config", {"prorab_limit": 2})
        self.plan(answer("experiment", pass_condition="yes"))
        self.command("open", message="Independent")
        ready = self.claim(0)
        self.assertEqual(ready["stage"], "prorab")
        self.assertEqual(self.store.context(ready)["investigation"]["subject"], "Independent")
        self.service.command("config", {"prorab_limit": 4})
        self.assertIsNone(self.claim(0))
        self.assertEqual(self.claim(1)["stage"], "experiment")

    def test_halt_restart_and_interrupted_ydb_never_replay(self):
        self.enable(code=True, cluster_experiments=True)
        self.service.command("halt", {})
        self.assertIsNone(self.claim())
        self.service.command("resume", {})
        self.plan(answer("experiment", cluster=YDB, message="SELECT 42", pass_condition="42"))
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='running' WHERE stage='experiment'")
        self.close()
        self.start()
        job = self.store.job(2)
        self.assertEqual(job["outcome"], "inconclusive")
        self.assertTrue(job["uncertain"])
        with self.assertRaises(Invalid):
            self.service.command("retry", {"job": job["id"]})
        self.assertEqual(self.plan(answer("experiment", cluster=YDB, message="SELECT 42", pass_condition="42"))["status"],
                         "failed")
        self.assertFalse(self.store.chat(None))

    def test_research_revises_the_same_finding_and_keeps_rejection(self):
        self.enable(submit=True)
        self.plan(answer("propose", finding=FINDING))
        self.command("investigate", finding=1, version=1, message="Measure it")
        self.plan(answer("submit", finding=FINDING | {"impact": "Measured"}))
        finding, = self.command()["findings"]
        self.assertEqual(finding["status"], "pending")
        self.command("reject", finding=1, version=finding["version"], message="Too rare")
        self.assertTrue(self.command(search="Too rare")["events"])
        self.assertFalse(self.store.list_tasks(None, True))

    def test_rejection_during_research_keeps_late_evidence_without_reopening(self):
        self.enable(code=True, local_experiments=True)
        self.plan(answer("propose", finding=FINDING))
        self.command("investigate", finding=1, version=1, message="Measure it")
        self.plan(answer("experiment", pass_condition="yes"))
        job = self.claim()
        self.assertEqual(job["stage"], "experiment")
        self.command("reject", finding=1, version=2, message="Already fixed")
        with self.store.db:
            self.store.finish(job, dict(action="pass", message="Late measurement"), self.revision)
        snapshot = self.command(search="Late measurement")
        self.assertEqual(snapshot["events"][0]["job"], job["id"])
        self.assertEqual(snapshot["findings"][0]["status"], "rejected")
        self.assertEqual(prorab.investigation(self.store, self.repo, job["investigation"])["status"], "done")

    def test_rejection_cancels_queued_research(self):
        self.enable(code=True, local_experiments=True)
        self.plan(answer("propose", finding=FINDING))
        self.command("investigate", finding=1, version=1, message="Measure it")
        self.plan(answer("experiment", pass_condition="yes"))
        self.command("reject", finding=1, version=2, message="Already fixed")
        self.assertEqual(self.command()["usage"]["experiments"], 0)
        self.assertEqual(self.store.job(3)["outcome"], "cancelled")

    def test_manual_pr_creation_defers_implicit_merge_to_authorized_worker(self):
        self.enable(submit=True, auto_merge=True)
        for stage in ("prorab", "prorab_submit", "implement", "code_review"):
            result = self.run_job(self.claim())
            self.assertEqual(result["stage"], stage)
        task = self.store.task(1)
        revision = task["revision"]

        def destination(repository, *args):
            repository.host = "github.com"
            repository.project = "github.com/owner/project"
            repository.source_project = repository.project
            repository.source_details = {"id": 9}

        def create(name, record, base, **options):
            options["remember_creation"](record["branch"])
            return dict(number=12, pull_revision=revision)

        with (patch.object(Repository, "configure_destination", destination),
              patch.object(Repository, "integrate", side_effect=create),
              patch.object(Repository, "enable_pull_auto_merge") as enable):
            for limit, permitted in ((0, True), (1, False)):
                self.service.command("config", {"prorab_limit": limit})
                self.command("config", settings={"auto_merge": permitted})
                result = self.service.command("create-pr", dict(task=1, revision=revision, repo=self.repo,
                                                                base="main", project="github.com/owner/project"))
                self.assertEqual(result["number"], 12)
                enable.assert_not_called()
                if not limit:
                    self.assertIsNone(self.claim())
                else:
                    other = self.claim()
                    self.assertEqual(other["stage"], "prorab")
                    self.run_job(other)
                self.assertEqual(self.store.job(5)["status"], "queued")
            self.command("config", settings={"auto_merge": True})
            merge = self.claim()
            self.assertEqual(merge["stage"], "auto_merge")
            self.assertEqual(json.loads(merge["auto_merge_destination"])["number"], 12)
            self.command("config", settings={"auto_merge": False})
            with self.assertRaises(Invalid), self.service.publish_local(self.repo, 1, Control()):
                self.fail("revoked while merge preparation was in progress")

    def test_dispatch_progress_with_one_worker_and_zero_local_capacity(self):
        self.service.build_slots = 0
        self.enable(code=True, local_experiments=True)
        self.service.start()
        with self.service.changed:
            self.assertTrue(self.service.changed.wait_for(lambda: prorab.usage(self.store, self.repo)["experiments"], 10))
            self.command("open", message="Second subject")
            self.assertTrue(self.service.changed.wait_for(
                lambda: self.store.rows("SELECT id FROM investigations WHERE subject='Second subject' AND last_turn>0"), 10))
            self.service.command("halt", {})
            self.assertTrue(self.service.changed.wait_for(lambda: not self.service.active, 10))
            self.service.build_slots = 1
            self.service.command("resume", {})
            self.assertTrue(self.service.changed.wait_for(
                lambda: self.store.rows("SELECT id FROM jobs WHERE stage='experiment' AND outcome='pass'"), 10))

    def test_discussion_cannot_submit_or_mutate_a_pending_finding(self):
        self.enable(submit=True)
        self.plan(answer("propose", finding=FINDING))
        self.command("message", investigation=2, message="What would this cost?")
        result = self.plan(answer("submit", finding=FINDING), lambda context: self.assertEqual(context["discussion"], FINDING))
        self.assertEqual(result["outcome"], "reply")
        self.assertEqual(self.command()["findings"][0]["version"], 1)
        self.assertFalse(self.store.list_tasks(None, True))
        self.command("message", investigation=2, message="More details")
        rejected = self.plan(answer("done"), lambda context: self.command(
            "reject", finding=1, version=1, message="Too expensive"))
        self.assertEqual(rejected["outcome"], "stale")
        self.assertEqual(self.command()["findings"][0]["status"], "rejected")

    def test_exploration_retains_read_pin_and_approval_reuses_interrupted_branch(self):
        self.enable(code=True)
        self.plan(answer("inspect", "file sample"))
        self.file.write_text("changed")
        git(self.repo, "commit", "-qam", "advance main")
        with self.store.db:
            prorab.observe_head(self.store, self.repo, git(self.repo, "rev-parse", "HEAD"))
        result = self.plan(answer("propose", finding=FINDING))
        self.assertEqual(result["revision"], self.revision)
        self.command("schedule", finding=1, version=1)
        with self.assertRaises(Invalid):
            self.command("schedule", finding=1, version=1, changes={"title": "different"})
        submit = self.claim()
        original = self.workspace.create_task_branch
        def crash(*args):
            original(*args)
            raise RuntimeError("interrupted after reservation")
        with patch.object(self.workspace, "create_task_branch", side_effect=crash), self.assertRaises(RuntimeError):
            self.service.submit({"task": 1}, managed=submit)
        self.close()
        self.start()
        self.assertEqual(self.run_job(self.claim())["outcome"], "submitted")
        branches = git(self.repo, "branch", "--format=%(refname:short)").splitlines()
        self.assertCountEqual(branches, ["main", self.store.task(1)["branch"]])
        self.assertEqual(self.store.task(1)["base"], self.revision)

    def test_zero_bounds_reject_new_work_and_preserve_pending_finding(self):
        self.enable(max_findings=0, max_tasks=0, max_experiments=0, local_experiments=True, code=True)
        self.assertEqual(self.plan(answer("propose", finding=FINDING))["status"], "failed")
        self.command("run")
        self.assertEqual(self.plan(answer("experiment", pass_condition="yes"))["status"], "failed")
        self.command("config", settings={"max_findings": 1})
        self.command("run")
        self.plan(answer("propose", finding=FINDING))
        with self.assertRaises(Invalid):
            self.command("schedule", finding=1, version=1)
        self.assertEqual(self.command()["findings"][0]["status"], "pending")
        self.assertFalse(self.store.list_tasks(None, True))

    def test_commit_arriving_during_turn_does_not_get_lost_at_wait_handoff(self):
        self.enable()
        def advance(context):
            git(self.repo, "commit", "--allow-empty", "-qm", "advance")
            with self.store.db:
                prorab.observe_head(self.store, self.repo, git(self.repo, "rev-parse", "HEAD"))
        self.plan(answer("wait", "commit"), advance)
        result = self.plan(answer("wait", "commit"))
        self.assertNotEqual(result["revision"], self.revision)
        self.assertIsNone(self.claim())

    def test_automatic_pr_update_keeps_the_selected_pull_and_uses_an_autonomous_slot(self):
        self.enable(submit=True, auto_merge=True)
        self.plan(answer("submit", finding=FINDING))
        for stage in ("prorab_submit", "implement", "code_review"):
            self.assertEqual(self.run_job(self.claim())["stage"], stage)
        ready = SimpleNamespace(entry={"id": 1})
        status = SimpleNamespace(ready=[ready], check_error=None, conflict_pins={}, next_history_start=None, tip="tip")
        pending = {1: dict(number=7, revision=self.revision, base="main", auto_update={"head": "feature"})}
        def destination(repository, *args):
            repository.project = "github.com/owner/project"
        with (patch.object(Repository, "configure_destination", destination),
              patch.object(Repository, "periodic_pull_status", return_value=("main", status, pending)),
              patch.object(self.service, "update_resolved_pull") as publish):
            self.service.command("config", {"prorab_limit": 0})
            self.service.check_pulls(self.repo)
            self.service.check_pulls(self.repo)
            self.assertIsNone(self.claim())
            publish.assert_not_called()
            self.service.command("config", {"prorab_limit": 1})
            update = self.claim()
            self.assertTrue(update["autonomous"])
            self.assertEqual(update["stage"], "update_pull")
            self.assertEqual(json.loads(update["auto_merge_destination"]), pending[1])
            pending[1]["number"] = 8
            self.run_job(update)
            publish.assert_not_called()
            self.service.check_pulls(self.repo)
            self.run_job(self.claim())
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[2]["number"], 8)

    def test_agent_experiment_and_retry_keep_task_origin_and_current_permissions(self):
        self.enable(submit=True, code=True, local_experiments=True)
        self.plan(answer("submit", finding=FINDING | {"experiments": True}))
        self.run_job(self.claim())
        author = self.claim()
        with self.store.db:
            self.store.finish(author, dict(action="experiment", message="Measure", pass_condition="passes"), self.revision)
        self.command("config", settings={"code": False})
        self.assertIsNone(self.claim())
        self.command("config", settings={"code": True})
        experiment = self.claim()
        self.assertEqual(experiment["stage"], "experiment")
        self.assertTrue(experiment["autonomous"])
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='failed' WHERE id=?", (experiment["id"],))
        self.service.command("retry", {"job": experiment["id"]})
        self.command("pause")
        self.assertIsNone(self.claim())
        self.command("resume")
        self.service.command("config", {"prorab_limit": 0})
        self.assertIsNone(self.claim())
        self.service.command("config", {"prorab_limit": 1})
        retry = self.claim()
        self.assertEqual(retry["id"], experiment["id"])
        self.assertTrue(retry["autonomous"])
        self.assertEqual(self.run_job(retry)["outcome"], "pass")
        self.assertTrue(self.claim()["autonomous"])
