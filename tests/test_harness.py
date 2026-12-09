from contextlib import contextmanager
import json
import os
import selectors
import sqlite3
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from zavod.protocol import DRAFT_FIELDS, Invalid, validate_result
from zavod.repositories import Repository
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

    def test_merge_uses_approved_tip_and_preserves_checkout_edits(self):
        task = self.submit("approved change")
        def status():
            return self.cmd("repository-status", repo="source")

        self.assertEqual(status()["connection"], "local")
        self.assertEqual(status()["branches"], [])
        self.service.start()
        self.wait_idle()
        branch, = status()["branches"]
        self.assertEqual(branch["id"], task["id"])
        request = dict(repo="source", task=branch["id"], revision=branch["revision"], base="main", project=None)
        git(self.repo, "remote", "add", "origin", str(self.root / "imported-checkout"))
        self.assertIsNone(status()["project"])
        self.assertEqual(status()["connection"], "filesystem")
        self.assertEqual(status()["remote"], "origin")
        other = self.make_repo("other")
        self.cmd("add-repo", path=str(other))
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **{**request, "repo": "other"})
        with self.assertRaises(Invalid):
            self.cmd("create-pr", **request)
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **{**request, "revision": task["base"]})
        (self.repo / "notes").write_text("local edits")
        self.assertTrue(status()["dirty"])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)
        self.assertEqual((self.repo / "notes").read_text(), "local edits")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), task["base"])
        git(self.repo, "add", "notes")
        git(self.repo, "commit", "-qm", "advance main independently")

        worktree = self.ws.state / "worktrees" / str(task["id"])
        git(worktree, "commit", "--allow-empty", "-qm", "unreviewed follow-up")
        self.assertEqual(status()["branches"], [])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)
        git(worktree, "reset", "--soft", branch["revision"])
        self.assertEqual(status()["branches"], [branch])
        self.cmd("merge-branch", **request)
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), branch["revision"])
        self.assertEqual((self.repo / "feature").read_text(), "implemented\n")
        self.assertEqual(status()["branches"], [])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)

    def test_merge_after_checkout_switch_keeps_task_delivered(self):
        task = self.submit("merge when the checkout switches")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])
        git(self.repo, "branch", "release")

        def switch_before_merge(checkout, *args, **kwargs):
            if args[0] == "merge":
                self.assertEqual(git(checkout, "branch", "--show-current"), "main")
                git(checkout, "switch", "-q", "release")
            return git(checkout, *args, **kwargs)

        request = dict(repo="source", task=task["id"], revision=approved["revision"], base="main", project=None)
        with patch("zavod.repositories.git", side_effect=switch_before_merge), self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/release"), approved["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), task["base"])
        branch, = self.cmd("repository-status", repo="source")["branches"]
        self.assertEqual(branch["id"], task["id"])
        self.assertEqual(self.cmd("list", repo="source")[0]["state"], "delivered")

        self.assertEqual(self.cmd("merge-branch", **request), {"revision": approved["revision"]})
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), approved["revision"])
        self.assertEqual(git(self.repo, "branch", "--show-current"), "release")
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_refresh_detects_external_merge_after_task_branch_deletion(self):
        task = self.submit("merge outside Zavod")
        self.service.start()
        self.wait_idle()
        approved = self.cmd("show", task=task["id"])
        git(self.repo, "branch", "integration", approved["revision"])
        git(self.repo, "worktree", "remove", str(self.ws.state / "worktrees" / str(task["id"])))
        git(self.repo, "branch", "-D", task["branch"])
        self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

        other = self.make_repo("other")
        self.cmd("add-repo", path=str(other))
        draft = self.cmd("draft", title="still queued", repo="other")
        git(self.repo, "merge", "--ff-only", "integration")
        before = self.service.view({})["version"]
        self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
        self.assertNotEqual(self.service.view({})["version"], before)
        snapshot = self.service.view({"after": before, "task": task["id"]})
        self.assertEqual([row["id"] for row in snapshot["tasks"]], [draft["id"]])
        self.assertEqual(snapshot["detail"]["id"], draft["id"])
        self.assertEqual(self.cmd("list", repo="source"), [])
        self.assertEqual([row["id"] for row in self.cmd("list", repo="other", include_merged=True)], [draft["id"]])
        archived = self.service.view({"repo": "source", "include_merged": True})
        self.assertEqual([(row["id"], row["state"]) for row in archived["tasks"]], [(task["id"], "merged")])
        self.assertEqual(archived["detail"]["revision"], approved["revision"])
        self.assertTrue(archived["thread"])
        self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
        self.assertEqual(self.service.view({})["version"], snapshot["version"])

        self.close_store()
        self.open_store()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        with self.assertRaises(Invalid):
            self.cmd("issue", task=task["id"], message="open a new task instead")
        self.cmd("experiment", task=task["id"], scenario="rerun the checks", pass_condition="passes")
        followup = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((followup["stage"], followup["revision"]), ("experiment", approved["revision"]))

    def test_refresh_keeps_merge_confirmations_when_github_history_fails(self):
        ancestral = self.submit("merged on GitHub with ancestry")
        squashed = self.submit("merged on GitHub by squash")
        ready_after = self.submit("verified after a failed lookup")
        unresolved = self.submit("unpublished branch with unavailable history")
        published = self.submit("open PR with unavailable history")
        ready_before = self.submit("verified before a failed lookup")
        self.service.start()
        self.wait_idle()
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        git(self.repo, "update-ref", "refs/remotes/origin/stable", self.store.task(ancestral["id"])["revision"])
        squash_revision = self.store.task(squashed["id"])["revision"]
        failures = []

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team"))
            if endpoint.startswith("/pulls?"):
                return json.dumps(dict(head=published["branch"], source="team/project", source_id=1, base_id=1))
            if f"head=team:{squashed['branch']}" in args:
                return json.dumps(dict(source_id=1, base_id=1, revision=squash_revision))
            if any(f"head=team:{task['branch']}" in args for task in (ready_before, ready_after)):
                return ""
            failures.append(next(arg for arg in args if arg.startswith("head=")))
            raise Invalid("Simulated history lookup failure")

        with patch("zavod.repositories.network_git"), patch.object(Repository, "github", side_effect=github):
            status = self.cmd("repository-status", repo="source")
        self.assertCountEqual(failures, [f"head=team:{task['branch']}" for task in (published, unresolved)])
        self.assertIn("branch_error", status)
        self.assertEqual([branch["id"] for branch in status["branches"]], [ready_before["id"], ready_after["id"]])
        self.assertCountEqual([(row["id"], row["state"]) for row in self.cmd("list", repo="source")],
                              [(task["id"], "delivered") for task in (ready_before, ready_after, published, unresolved)])
        for task in (ancestral, squashed):
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_refresh_shares_a_deadline_across_github_history_requests(self):
        ancestral = self.submit("merged by ancestry, checked after the deadline")
        older_ready = self.submit("ready after deferred history is checked")
        older_squashed = self.submit("merged by squash, with deferred history")
        skipped = self.submit("would also time out")
        stalled = self.submit("history stalls")
        squashed = self.submit("merged by squash, checked before the deadline")
        ready = self.submit("ready before the deadline")
        self.service.start()
        self.wait_idle()
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        git(self.repo, "update-ref", "refs/remotes/origin/stable", self.store.task(ancestral["id"])["revision"])
        squash_revisions = {f"head=team:{task['branch']}": self.store.task(task["id"])["revision"]
                            for task in (squashed, older_squashed)}
        history_calls = []
        now = 100.0

        def run_gh(command, *, timeout, **kwargs):
            nonlocal now
            endpoint = command[4]
            if endpoint == "repos/team/project":
                output = json.dumps(dict(base="stable", owner="team"))
            elif endpoint == "repos/team/project/pulls?state=open&per_page=100":
                output = ""
            else:
                self.assertEqual(endpoint, "repos/team/project/pulls")
                head = next(arg for arg in command if arg.startswith("head="))
                history_calls.append((head, timeout))
                if head == f"head=team:{ready['branch']}":
                    now += 10
                    output = ""
                elif head in squash_revisions:
                    now += 5
                    output = json.dumps(dict(source_id=1, base_id=1, revision=squash_revisions[head]))
                elif head == f"head=team:{older_ready['branch']}":
                    now += timeout
                    output = ""
                else:
                    now += timeout
                    raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, stdout=output)

        with patch("zavod.repositories.network_git"), patch("zavod.repositories.monotonic", side_effect=lambda: now), \
                patch("zavod.repositories.subprocess.run", side_effect=run_gh):
            initial = self.cmd("repository-status", repo="source")
            self.assertEqual(self.cmd("show", task=ancestral["id"])["state"], "merged")
            self.assertEqual(self.cmd("show", task=squashed["id"])["state"], "merged")
            self.assertEqual(self.cmd("show", task=older_squashed["id"])["state"], "delivered")
            retried = self.cmd("repository-status", repo="source")
            next_stall = self.cmd("repository-status", repo="source")
            resumed = self.cmd("repository-status", repo="source")
            self.assertEqual(self.cmd("show", task=older_squashed["id"])["state"], "merged")
            wrapped = self.cmd("repository-status", repo="source")

        self.assertEqual(history_calls, [(f"head=team:{task['branch']}", timeout) for task, timeout in (
            (ready, 60), (squashed, 50), (stalled, 45), (stalled, 60), (skipped, 60),
            (older_squashed, 60), (older_ready, 55), (ready, 60), (stalled, 50),
        )])
        for status, expected in ((initial, [ready]), (retried, []), (next_stall, []),
                                 (resumed, [older_ready]), (wrapped, [ready])):
            self.assertIn("branch_error", status)
            self.assertEqual([branch["id"] for branch in status["branches"]], [task["id"] for task in expected])
        self.assertCountEqual([row["id"] for row in self.cmd("list", repo="source")],
                              [ready["id"], stalled["id"], skipped["id"], older_ready["id"]])

    def test_conflicting_delivery_keeps_main_and_index_intact(self):
        task = self.submit("conflict")
        self.service.start()
        self.wait_idle()
        (self.repo / "feature").write_text("independent implementation")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "conflict on main")
        before = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", repo="source", task=task["id"], base="main",
                     revision=self.store.task(task["id"])["revision"])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_enterprise_token_is_scoped_to_its_configured_host(self):
        git(self.repo, "remote", "add", "origin", "https://git.example.test/team/project.git")
        repository = Repository(self.repo)
        tokens = dict.fromkeys(("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"), "fixture")
        response = subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(base="main", owner="team")))
        for host in ("another.example.test", "git.example.test"):
            with self.subTest(host=host), patch.dict(os.environ, {**tokens, "GH_HOST": host}), \
                    patch("zavod.repositories.subprocess.run", return_value=response) as request:
                self.assertEqual(repository.integration_target(), ("main", "team"))
                for key in tokens:
                    self.assertEqual(key in request.call_args.kwargs["env"], host == "git.example.test")

    def test_remote_status_retains_checkout_details_when_github_is_unavailable(self):
        git(self.repo, "remote", "add", "origin", "https://user:fixture@github.com/team/project.git")
        with patch.object(Repository, "github", side_effect=Invalid("GitHub unavailable")):
            status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["connection"], "network")
        self.assertEqual(status["project"], "github.com/team/project")
        self.assertEqual(status["host"], "github.com")
        self.assertEqual(status["checkout_branch"], "main")
        self.assertFalse(status["dirty"])
        self.assertNotIn("fixture", json.dumps(status))
        self.assertIn("pull_error", status)
        self.assertIn("branch_error", status)

        git(self.repo, "remote", "rename", "origin", "upstream")
        git(self.repo, "remote", "add", "fork", "git@github.com:someone/project.git")
        status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["connection"], "multiple")
        self.assertCountEqual(status["remotes"], ["upstream", "fork"])
        self.assertIsNone(status["base"])
        self.assertIn("branch_error", status)

    def test_merge_pull_pins_reviewed_request_and_rechecks_provider_state(self):
        task = self.submit("merge the approved GitHub pull request")
        self.service.start()
        self.wait_idle()
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        revision = self.cmd("show", task=task["id"])["revision"]
        merge_revision = "2" * 40
        number = 7
        request = dict(repo="source", number=number, project="github.com/team/project", base="stable", revision=revision)
        pull = dict(state="open", draft=False, base="stable", revision=revision, mergeable=True,
                    head=task["branch"], source_id=1, base_id=1)
        settings = {"base": "stable", "method": "squash"}
        outcome = {"merged": True, "sha": merge_revision}
        confirmation = {"merged": True, "base": "stable", "revision": revision}
        pending_confirmation = False
        confirmation_unavailable = False
        writes = []

        def github(endpoint="", *args):
            nonlocal pending_confirmation
            if endpoint == f"/pulls/{number}":
                if pending_confirmation:
                    pending_confirmation = False
                    if confirmation_unavailable:
                        raise Invalid("Simulated confirmation failure")
                    return json.dumps(confirmation)
                return json.dumps(pull)
            if not endpoint:
                return json.dumps(settings)
            self.assertEqual(endpoint, f"/pulls/{number}/merge")
            writes.append(args)
            pending_confirmation = outcome["merged"]
            return json.dumps(outcome)

        with patch.object(Repository, "github", side_effect=github):
            before = self.service.view({})
            for changed in (
                {"project": "github.com/other/project"}, {"base": "main"}, {"revision": "3" * 40}, {"number": 0},
            ):
                with self.subTest(changed=changed), self.assertRaises(Invalid):
                    self.cmd("merge-pr", **{**request, **changed})
            for field, rejected in (("draft", True), ("state", "closed"), ("mergeable", False)):
                with self.subTest(field=field), patch.dict(pull, {field: rejected}), self.assertRaises(Invalid):
                    self.cmd("merge-pr", **request)
            self.assertEqual(writes, [])
            with patch.dict(outcome, merged=False), self.assertRaises(Invalid):
                self.cmd("merge-pr", **request)
            self.assertEqual(self.service.view({})["repository_version"], before["repository_version"])
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

            # A retarget can leave the head SHA intact while changing where GitHub merges it.
            for field, rejected in (("base", "release"), ("merged", False), ("revision", task["base"])):
                with self.subTest(field=field), patch.dict(confirmation, {field: rejected}):
                    with self.assertRaises(Invalid):
                        self.cmd("merge-pr", **request)
                    self.assertEqual(self.cmd("list", repo="source")[0]["state"], "delivered")
            confirmation_unavailable = True
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", **request)
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
            confirmation_unavailable = False

            expected = {"number": 7, "revision": merge_revision}
            writes.clear()
            for record, field, value in ((pull, "source_id", 2), (settings, "base", "main"),
                                         (pull, "head", "other-branch")):
                with self.subTest(field=field), patch.dict(record, {field: value}):
                    self.assertEqual(self.cmd("merge-pr", **request), expected)
                    self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
            self.assertEqual(self.cmd("merge-pr", **request), expected)
            self.assertEqual(writes, [("--method", "PUT", "-f", f"sha={revision}", "-f", "merge_method=squash")] * 4)
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
            self.assertGreater(self.service.view({})["repository_version"], before["repository_version"])

            rebased = self.submit("merge the approved GitHub pull request by rebase")
            self.wait_idle()
            rebase_head = self.store.task(rebased["id"])["revision"]
            number = 8
            settings["method"] = "rebase"
            pull.update(head=rebased["branch"], revision=rebase_head)
            confirmation["revision"] = rebase_head
            self.assertEqual(self.cmd("merge-pr", **{**request, "number": number, "revision": rebase_head}),
                             {"number": number, "revision": merge_revision})
            self.assertEqual(writes[-1], ("--method", "PUT", "-f", f"sha={rebase_head}", "-f", "merge_method=rebase"))
            self.assertEqual(self.cmd("show", task=rebased["id"])["state"], "merged")

    def test_create_pr_pushes_pinned_branch_and_recovers_after_api_failure(self):
        task = self.submit("publish change")
        self.service.start()
        self.wait_idle()
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        # GitHub reports the new repository name while the checkout still uses the original URL.
        git(self.repo, "remote", "add", "origin", "git@github.com:team/old-project.git")
        request = dict(repo="source", task=task["id"], revision=self.store.task(task["id"])["revision"],
                       project="github.com/team/old-project", base="stable")
        pulls = [dict(number=7, head=task["branch"], base="stable", title="From fork", source="team/fork",
                      source_id=2, base_id=1)]
        merged = []
        posts = []

        def transport(checkout, *args):
            # Exercise real Git transport in a private bare repo in place of GitHub.
            args = [str(remote) if arg == "origin" else arg for arg in args]
            return git(checkout, *args)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team"))
            if endpoint.startswith("/pulls?"):
                return "\n".join(json.dumps(pr) for pr in pulls)
            if "state=closed" in args:
                self.assertIn(f"head=team:{task['branch']}", args)
                self.assertIn("base=stable", args)
                return "\n".join(json.dumps(pr) for pr in merged)
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            self.assertIn(f"head={task['branch']}", args)
            self.assertIn("base=stable", args)
            self.assertIn("title=publish change", args)
            self.assertEqual(git(remote, "rev-parse", task["branch"]), request["revision"])
            posts.append(args)
            if len(posts) == 1:
                raise Invalid("Simulated provider failure")
            pulls.append({**pulls[0], "number": 8, "source": "team/project", "source_id": 1})
            return "8"

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["project"], request["project"])
            self.assertEqual(status["pulls"], [{**pulls[0], "same_repository": False}])
            self.assertEqual([branch["id"] for branch in status["branches"]], [task["id"]])
            with self.assertRaises(Invalid):
                self.cmd("merge-branch", **request)
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **{**request, "base": "main"})
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            self.assertEqual(git(remote, "rev-parse", task["branch"]), request["revision"])
            self.assertEqual(self.cmd("create-pr", **request), {"number": 8})
            published = self.cmd("repository-status", repo="source")
            self.assertEqual(published["branches"], [])
            self.assertEqual([pr["same_repository"] for pr in published["pulls"]], [False, True])
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            self.assertEqual(len(posts), 2)
            pulls.pop()
            merged.extend([dict(source_id=1, base_id=1, revision=task["base"]),
                           dict(source_id=2, base_id=1, revision=request["revision"]),
                           dict(source_id=None, base_id=1, revision=request["revision"])])
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], status["branches"])
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
            git(self.repo, "merge", "--squash", request["revision"])
            git(self.repo, "commit", "-qm", "Squash from GitHub")
            git(self.repo, "push", str(remote), "main:stable")
            self.assertIsNone(git(remote, "merge-base", "--is-ancestor", request["revision"], "stable", absent_status=1))
            merged.append(dict(source_id=1, base_id=1, revision=request["revision"]))
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_refresh_detects_squash_merge_after_repository_transfer(self):
        task = self.submit("merged after the repository transfer")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        origin = "git@github.com:old-team/project.git"
        git(self.repo, "remote", "add", "origin", origin)
        git(self.repo, "merge", "--squash", revision)
        git(self.repo, "commit", "-qm", "Squash from GitHub after transfer")
        git(self.repo, "update-ref", "refs/remotes/origin/stable", "HEAD")
        self.assertIsNone(git(self.repo, "merge-base", "--is-ancestor", revision, "HEAD", absent_status=1))

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="new-team"))
            if endpoint.startswith("/pulls?"):
                return ""
            self.assertIn("state=closed", args)
            self.assertIn("base=stable", args)
            self.assertIn(f"head=new-team:{task['branch']}", args)
            return json.dumps(dict(source_id=1, base_id=1, revision=revision))

        with patch("zavod.repositories.network_git"), patch.object(Repository, "github", side_effect=github):
            status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["project"], "github.com/old-team/project")
        self.assertEqual(git(self.repo, "remote", "get-url", "origin"), origin)
        self.assertEqual(status["branches"], [])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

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
