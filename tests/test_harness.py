from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
import json
import os
import selectors
import shlex
import shutil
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
from zavod.runner import Control, Runner, prompt
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace, alternate_task_branch, git


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())


def git_with_bare_remote(remote, checkout, *args, **kwargs):
    # Exercise real Git transport in a private bare repo in place of GitHub.
    return git(checkout, *(str(remote) if arg == "origin" else arg for arg in args), **kwargs)


class ReviewPrompt(unittest.TestCase):
    def test_code_review_covers_the_pinned_diff_in_four_passes(self):
        context = {
            "task": {"base": "base-commit", "experiments": True},
            "turn": {"stage": "code_review", "revision": "reviewed-commit"},
            "thread": [{"speaker": "user", "body": "Include naïve inputs.\nCheck the boundary."}],
        }
        instructions, serialized = prompt(context).rsplit("\n", 1)
        self.assertEqual(json.loads(serialized), context)
        self.assertIn("`git diff <base> <revision>`", instructions)
        self.assertIn("task.base and turn.revision", instructions)
        self.assertIn("1. Code quality and dependencies", instructions)
        self.assertIn("2. Algorithms, protocols, and data structures", instructions)
        self.assertIn("3. Correctness", instructions)
        self.assertIn("4. Tests", instructions)
        self.assertIn("nonblocking follow-up experiment", instructions)
        self.assertIn("followup_scenario and pass_condition together", instructions)

    def test_both_review_stages_route_findings_and_evidence_through_harness(self):
        for stage in ("design_review", "code_review"):
            with self.subTest(stage=stage):
                instructions = prompt({"task": {"experiments": True}, "turn": {"stage": stage}, "build_slots": 0})
                self.assertIn("read-only worktree", instructions)
                self.assertIn("Do not edit files, run builds or tests", instructions)
                self.assertIn("only new, established blockers in open_issues", instructions)
                self.assertIn("resolve_issues only for verified fixes", instructions)
                self.assertIn("dismiss_issues only for findings opened by the reviewer", instructions)
                self.assertIn("request a focused experiment with setup", instructions)
                self.assertIn("put the scenario in message and its pass condition in pass_condition", instructions)
                self.assertIn("When build_slots is zero, an experiment waits for a local build slot", instructions)
        design = prompt({"task": {"experiments": True}, "turn": {"stage": "design_review"}})
        self.assertIn("latest design proposal", design)
        self.assertNotIn("git diff", design)
        self.assertNotIn("followup_scenario", design)

    def test_review_prompt_omits_experiment_instructions_when_disabled(self):
        for stage in ("design_review", "code_review"):
            with self.subTest(stage=stage):
                instructions, _ = prompt({"task": {"experiments": False}, "turn": {"stage": stage}}).rsplit("\n", 1)
                self.assertIn("Scheduled experiments are disabled for this task", instructions)
                self.assertNotIn("request a focused experiment", instructions)
                self.assertNotIn("pass_condition", instructions)
                self.assertNotIn("followup_scenario", instructions)


class ExperimentProtocol(unittest.TestCase):
    def test_disabled_tasks_reject_agent_experiment_responses(self):
        for stage, response in (
            ("implement", {"action": "experiment", "message": "Run checks", "pass_condition": "They pass",
                           "input_options": []}),
            ("code_review", {"action": "approve", "message": "Approved", "followup_scenario": "Run checks",
                             "pass_condition": "They pass", "open_issues": [], "resolve_issues": [],
                             "dismiss_issues": [], "input_options": []}),
        ):
            with self.subTest(stage=stage):
                validate_result(stage, response)
                with self.assertRaises(Invalid):
                    validate_result(stage, response, experiments=False)


class InputProtocol(unittest.TestCase):
    def test_suggested_answers_are_required_only_for_input_requests(self):
        response = {"action": "input", "message": "Which interface should we support?"}
        with self.assertRaises(Invalid):
            validate_result("implement", response, experiments=False)
        for options in ("Keep it", [], ["Keep it"], ["Keep it", " "], ["Keep it", False],
                        ["Keep it", " keep IT "], ["One", "Two", "Three", "Four"]):
            with self.subTest(options=options), self.assertRaises(Invalid):
                validate_result("implement", dict(response, input_options=options), experiments=False)
        options = ["Keep the old interface", "Use the new interface"]
        validate_result("implement", dict(response, input_options=options), experiments=False)
        with self.assertRaises(Invalid):
            validate_result("implement", dict(response, action="submit", input_options=options), experiments=False)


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

    def test_generated_branch_uses_title_and_avoids_ref_namespace_conflicts(self):
        git(self.repo, "branch", "source")
        git(self.repo, "branch", "source-2/tasks")
        git(self.repo, "branch", "source-2/TASKS-2/other")
        git(self.repo, "branch", "source-2/tasks-3/improve-trim-admission/child")

        first = self.submit("Improve TRIM admission!")
        second = self.submit("Improve TRIM admission!")
        fallback = self.submit("🚧")

        self.assertEqual(first["branch"], "source-2/tasks-3/improve-trim-admission-2")
        self.assertEqual(second["branch"], "source-2/tasks-3/improve-trim-admission-3")
        self.assertEqual(fallback["branch"], "source-2/tasks-3/task")
        for task in (first, second, fallback):
            self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/{task['branch']}"), task["base"])

    def test_invalid_or_taken_branch_keeps_task_as_draft(self):
        branch = "storage/disk/improve-trim-admission"
        with self.assertRaises(Invalid):
            self.cmd("draft", title="TRIM", branch="storage/disk")
        task = self.cmd("draft", title="TRIM", branch="storage/disk/bad..name")
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task["id"])

        self.cmd("edit", task=task["id"], branch=branch)
        git(self.repo, "branch", "Storage/Disk")
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task["id"])
        git(self.repo, "branch", "-D", "Storage/Disk")
        git(self.repo, "branch", "Storage/Disk/other")
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task["id"])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "draft")
        self.assertEqual(self.cmd("jobs"), [])

        git(self.repo, "branch", "-D", "Storage/Disk/other")
        self.cmd("submit", task=task["id"])
        git(self.repo, "branch", "-D", branch)
        duplicate = self.cmd("draft", title="Duplicate", branch=branch)
        with self.assertRaises(Invalid):
            self.cmd("submit", task=duplicate["id"])
        self.assertEqual(self.cmd("show", task=duplicate["id"])["state"], "draft")
        self.assertEqual(len(self.cmd("jobs")), 1)

    def test_branch_taken_during_submission_rolls_back_queued_turn(self):
        branch = "storage/disk/improve-trim-admission"
        task = self.cmd("draft", title="TRIM", branch=branch)
        competitor = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main for submission")
        main = git(self.repo, "rev-parse", "HEAD")
        create = self.ws.create_task_branch

        def claim_after_check(repository, name, revision, marker, run_git):
            git(repository, "branch", name, competitor)
            create(repository, name, revision, marker, run_git)

        with patch.object(self.ws, "create_task_branch", side_effect=claim_after_check):
            with self.assertRaises(Invalid):
                self.cmd("submit", task=task["id"])
        self.assertEqual(self.store.task(task["id"]), task)
        self.assertEqual(self.cmd("jobs"), [])
        ref = f"refs/heads/{branch}"
        self.assertEqual(git(self.repo, "rev-parse", ref), competitor)
        git(self.repo, "update-ref", ref, main, competitor)
        # A matching OID alone cannot prove this task reserved the ref.
        with self.assertRaisesRegex(Invalid, "overlaps"):
            self.cmd("submit", task=task["id"])

    def test_submit_preserves_an_unborn_branch_in_another_worktree(self):
        self.check_unborn_worktree_branch_is_reserved()

    def check_unborn_worktree_branch_is_reserved(self):
        branch = "source/tasks/improve-trim-admission"
        ref = f"refs/heads/{branch}"
        checkout = self.root / "other-worktree"
        git(self.repo, "worktree", "add", "--detach", str(checkout), "main")
        git(checkout, "switch", "--orphan", branch)
        task = self.cmd("draft", title="Explicit branch", branch=branch)

        with self.assertRaisesRegex(Invalid, "overlaps"):
            self.cmd("submit", task=task["id"])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "draft")
        self.assertEqual(self.cmd("jobs"), [])
        generated = self.submit("Improve TRIM admission")
        self.assertEqual(generated["branch"], branch + "-2")
        turn, = self.cmd("jobs")
        self.assertEqual((turn["task"], turn["status"]), (generated["id"], "queued"))
        self.assertEqual(git(checkout, "symbolic-ref", "HEAD"), ref)
        self.assertIsNone(git(checkout, "rev-parse", "--verify", "--quiet", "HEAD", absent_status=1))
        self.assertIsNone(git(self.repo, "rev-parse", "--verify", "--quiet", ref, absent_status=1))

    def test_submit_with_git_that_lacks_nul_worktree_listing(self):
        run = Control.run

        def legacy_git(control, kind, args, **kwargs):
            if args[3:] == ["worktree", "list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(args, 129, stdout=b"", stderr=b"error: unknown switch `z'")
            return run(control, kind, args, **kwargs)

        with patch.object(Control, "run", autospec=True, side_effect=legacy_git):
            self.check_unborn_worktree_branch_is_reserved()
            free = self.cmd("draft", title="Free branch", branch="storage/disk/admission")
            submitted = self.cmd("submit", task=free["id"])
            self.assertEqual(submitted["branch"], free["branch"])
            turn, = self.cmd("show", task=free["id"])["turns"]
            self.assertEqual((turn["status"], turn["revision"]), ("queued", submitted["base"]))

    def test_submit_cancels_stalled_reservation_and_recovers_it_after_restart(self):
        branch = "storage/disk/improve-trim-admission"
        task = self.cmd("draft", title="TRIM", branch=branch)
        base = git(self.repo, "rev-parse", "HEAD")
        self.cmd("add-repo", path=str(self.make_repo("other")))
        self.service.start()
        with ThreadPoolExecutor() as pool, self.blocked_commit_hooks(reference_phase="committed") as wait_for_hook:
            submission = pool.submit(self.cmd, "submit", task=task["id"])
            wait_for_hook()
            other = pool.submit(self.submit, "Other change", repo="other").result(timeout=8)
            self.wait(lambda: self.store.task(other["id"])["state"] == "delivered")
            self.assertEqual(self.cmd("show", task=task["id"])["turns"], [])
            self.stop_service_during_hook()
            with self.assertRaisesRegex(Invalid, "shutting down"):
                submission.result(timeout=8)

        self.close_store()
        self.open_store()
        self.assertEqual(self.store.task(task["id"]), task)
        git(self.repo, "commit", "--allow-empty", "-qm", "advance main after interruption")
        submitted = self.cmd("submit", task=task["id"])
        self.assertEqual((submitted["branch"], submitted["base"]), (branch, base))
        turns = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual([(turn["revision"], turn["status"]) for turn in turns], [(base, "queued")])

    def test_halt_interrupts_prepared_reservation_without_leaving_ref_lock(self):
        branch = "storage/disk/improve-trim-admission"
        task = self.cmd("draft", title="TRIM", branch=branch)
        with ThreadPoolExecutor() as pool, self.blocked_commit_hooks(reference_phase="prepared") as wait_for_hook:
            submission = pool.submit(self.cmd, "submit", task=task["id"])
            wait_for_hook()
            self.assertTrue(pool.submit(self.cmd, "halt").result(timeout=8)["halted"])
            with self.assertRaisesRegex(Invalid, "interrupted"):
                submission.result(timeout=8)
        self.assertEqual(self.store.task(task["id"]), task)
        self.assertEqual(self.cmd("jobs"), [])
        self.assertEqual(self.cmd("submit", task=task["id"])["branch"], branch)

    def test_case_equivalent_non_commit_tag_collision_is_reported_while_task_is_editable(self):
        branch = "source/tasks/trim"
        git(self.repo, "tag", "Source/Tasks/Trim", "HEAD^{tree}")
        task = self.cmd("draft", title="TRIM", branch=branch)
        with self.assertRaisesRegex(Invalid, "ambiguous"):
            self.cmd("submit", task=task["id"])
        self.assertEqual(self.store.task(task["id"]), task)
        self.assertEqual(self.cmd("jobs"), [])
        self.cmd("edit", task=task["id"], branch="")
        submitted = self.cmd("submit", task=task["id"])
        self.assertEqual(submitted["branch"], branch + "-2")

    def test_submit_checks_live_remote_heads_while_branch_is_editable(self):
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "--", str(remote))
        git(self.repo, "push", str(remote), "main:refs/heads/source/tasks/trim")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        branch = "source/tasks/trim"
        task = self.cmd("draft", title="TRIM", branch=branch)
        run = Control.run

        def transport(control, kind, args, **kwargs):
            if "ls-remote" in args:
                args = [*args[:-1], str(remote)]
            return run(control, kind, args, **kwargs)

        with patch.object(Control, "run", autospec=True, side_effect=transport):
            with self.assertRaisesRegex(Invalid, "overlaps"):
                self.cmd("submit", task=task["id"])
            self.assertEqual(self.store.task(task["id"]), task)
            self.assertEqual(self.cmd("jobs"), [])
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}"), "")
            self.cmd("edit", task=task["id"], branch="")
            submitted = self.cmd("submit", task=task["id"])
            self.assertEqual(submitted["branch"], branch + "-2")
            self.assertNotIn("warning", submitted)

    def test_submit_defers_remote_check_for_explicit_and_generated_names(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        unavailable = self.root / "unavailable.git"
        run = Control.run

        def transport(control, kind, args, **kwargs):
            if "ls-remote" in args:
                args = [*args[:-1], str(unavailable)]
            return run(control, kind, args, **kwargs)

        with patch.object(Control, "run", autospec=True, side_effect=transport):
            for requested, branch in (("storage/disk/trim", "storage/disk/trim"), (None, "source/tasks/trim")):
                with self.subTest(requested=requested):
                    task = self.cmd("draft", title="TRIM", branch=requested)
                    submitted = self.cmd("submit", task=task["id"])
                    self.assertEqual((submitted["state"], submitted["branch"]), ("active", branch))
                    self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/{branch}"), submitted["base"])
                    turn, = self.cmd("show", task=task["id"])["turns"]
                    self.assertEqual(turn["status"], "queued")
                    self.assertIn("check it again", submitted["warning"])
                    self.assertEqual(self.cmd("chat", task=task["id"])[-1]["body"], submitted["warning"])

    def test_submit_can_time_out_or_halt_a_stalled_remote_probe(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        started = threading.Event()
        run = Control.run

        def transport(control, kind, args, **kwargs):
            if "ls-remote" in args:
                args = [sys.executable, "-c", "import signal; signal.pause()"]
                started.set()
            return run(control, kind, args, **kwargs)

        with patch.object(Control, "run", autospec=True, side_effect=transport), ThreadPoolExecutor() as pool:
            stalled = self.cmd("draft", title="Stalled remote")
            with patch("zavod.service.SUBMISSION_REMOTE_TIMEOUT", 0.25), patch("zavod.service.SUBMISSION_TIMEOUT", 4):
                submitted = pool.submit(self.cmd, "submit", task=stalled["id"]).result(timeout=8)
            self.assertTrue(started.is_set())
            self.assertEqual(submitted["state"], "active")
            self.assertIn("warning", submitted)

            started.clear()
            cancelled = self.cmd("draft", title="Cancelled remote")
            submission = pool.submit(self.cmd, "submit", task=cancelled["id"])
            self.assertTrue(started.wait(5))
            self.cmd("halt")
            with self.assertRaisesRegex(Invalid, "interrupted"):
                submission.result(timeout=8)
            self.assertEqual(self.cmd("show", task=cancelled["id"])["turns"], [])
            self.assertEqual(self.store.task(cancelled["id"]), cancelled)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is needed to sign a Git commit")
    def test_submit_reserves_branch_from_signed_base_with_signature_display_enabled(self):
        key = self.root / "signing-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        allowed = self.root / "allowed-signers"
        allowed.write_text("test@example.invalid " + key.with_suffix(".pub").read_text())
        git(self.repo, "config", "gpg.format", "ssh")
        git(self.repo, "config", "gpg.ssh.allowedSignersFile", str(allowed))
        git(self.repo, "config", "user.signingKey", str(key))
        git(self.repo, "commit", "-S", "--allow-empty", "-qm", "Signed base")
        git(self.repo, "config", "log.showSignature", "true")
        base = git(self.repo, "rev-parse", "main")
        branch = "storage/disk/trim"
        draft = self.cmd("draft", title="TRIM", branch=branch)

        submitted = self.cmd("submit", task=draft["id"])
        self.assertEqual((submitted["state"], submitted["branch"], submitted["base"]), ("active", branch, base))
        self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/{branch}"), base)
        turn, = self.cmd("show", task=draft["id"])["turns"]
        self.assertEqual(turn["revision"], base)

    def test_requested_branch_names_the_worktree_and_delivery(self):
        branch = "storage/disk/fix\u2028trim"
        task = self.cmd("draft", title="Improve TRIM admission")
        self.assertEqual(self.cmd("edit", task=task["id"], branch=branch)["branch"], branch)
        self.assertEqual(self.cmd("submit", task=task["id"])["branch"], branch)

        self.service.start()
        self.wait_idle()
        worktree = self.ws.state / "worktrees" / str(task["id"])
        ref = f"refs/heads/{branch}"
        self.assertEqual(git(worktree, "symbolic-ref", "HEAD"), ref)
        delivery, = self.cmd("repository-status", repo="source")["branches"]
        self.assertEqual(delivery["branch"], branch)
        self.assertEqual(delivery["revision"], git(self.repo, "rev-parse", ref))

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
        compatible = self.submit("Compatible change", repo="source")
        self.wait_idle()
        with patch.object(Repository, "conflicts_after_merge", side_effect=Invalid("Conflict check failed")):
            result = self.cmd("merge-branch", **request)
        self.assertEqual(result, {"revision": git(self.repo, "rev-parse", "HEAD"),
                                  "conflict_check_error": "Conflict check failed"})
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), branch["revision"])
        self.assertEqual((self.repo / "feature").read_text(), "implemented\n")
        self.assertEqual([entry["id"] for entry in status()["branches"]], [compatible["id"]])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)

    def test_merge_queues_conflicting_deliveries_for_resolution_and_review(self):
        incoming, competitor, other_competitor, compatible = (
            self.submit(title) for title in ("cycle", "First competing change", "Second competing change", "cycle")
        )
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = {task["id"]: self.store.task(task["id"])["revision"]
                    for task in (incoming, competitor, other_competitor, compatible)}
        result = self.cmd("merge-branch", repo="source", task=incoming["id"], revision=approved[incoming["id"]],
                          base="main", project=None)
        self.assertEqual(self.cmd("show", task=incoming["id"])["state"], "merged")
        self.assertCountEqual(result["conflict_resolution_tasks"], [competitor["id"], other_competitor["id"]])
        target = git(self.repo, "rev-parse", "refs/heads/main")
        self.assertEqual(result["revision"], target)
        for task in (competitor, other_competitor):
            detail = self.cmd("show", task=task["id"])
            self.assertEqual(detail["state"], "active")
            job = detail["turns"][-1]
            self.assertEqual((job["stage"], job["status"], job["revision"], job["merge_target"]),
                             ("implement", "queued", approved[task["id"]], target))
            messages = [row for row in self.cmd("chat", task=task["id"]) if row["job"] == job["id"]]
            self.assertEqual([row["speaker"] for row in messages], ["scheduler", "scheduler"])
        status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["conflicts"], [])
        self.assertEqual([branch["id"] for branch in status["branches"]], [compatible["id"]])

        self.cmd("resume")
        self.wait_idle()
        for task in (competitor, other_competitor):
            detail = self.cmd("show", task=task["id"])
            self.assertEqual((detail["state"], detail["base"]), ("delivered", target))
            review = detail["turns"][-1]
            self.assertEqual((review["stage"], review["revision"], review["outcome"]),
                             ("code_review", detail["revision"], "approve"))

    def test_merge_with_automatic_resolution_disabled_leaves_conflicts_for_manual_scheduling(self):
        incoming = self.submit("cycle")
        competitor = self.submit("Competing implementation")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        self.cmd("config", auto_resolve_conflicts=False)
        self.close_store()
        self.open_store()
        self.assertIs(self.cmd("config")["auto_resolve_conflicts"], False)
        request = dict(repo="source", base="main", project=None)
        revision = self.store.task(incoming["id"])["revision"]
        with patch.object(Repository, "conflicts_after_merge") as check:
            result = self.cmd("merge-branch", **request, task=incoming["id"], revision=revision)
            check.assert_not_called()
        self.assertNotIn("conflict_resolution_tasks", result)
        conflict, = self.cmd("repository-status", repo="source")["conflicts"]
        self.assertEqual(conflict["id"], competitor["id"])
        job = self.cmd("resolve-conflicts", **request, task=competitor["id"], revision=conflict["revision"])
        self.assertEqual(job["merge_target"], result["revision"])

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
                return json.dumps(dict(base="stable", owner="team", id=1))
            if endpoint.startswith("/pulls?"):
                return json.dumps(dict(number=7, head=published["branch"], base="stable", source="team/project",
                                       revision=self.store.task(published["id"])["revision"], source_id=1, base_id=1))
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
                output = json.dumps(dict(base="stable", owner="team", id=1))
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

    def test_conflicting_delivery_returns_to_the_author_and_is_reviewed_again(self):
        (self.repo / ".gitattributes").write_text("feature -diff merge=text conflict-marker-size=11\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-qm", "Use text merges for a file with diffs disabled")
        draft = self.cmd("draft", title="conflict", experiments=False)
        task = self.cmd("submit", task=draft["id"])
        self.service.build_slots = 0
        self.service.start()
        self.wait_idle()
        status = self.cmd("repository-status", repo="source")
        branch, = status["branches"]
        self.assertEqual(status["conflicts"], [])
        request = dict(repo="source", task=task["id"], revision=branch["revision"], base="main", project=None)
        with self.assertRaises(Invalid):
            self.cmd("resolve-conflicts", **request)

        git(self.repo, "config", "merge.conflictStyle", "diff3")
        incoming = "independent implementation\n\nHeading\n=======\n\n<<<<<<<<<<< HEAD\n<<<<<<<<<<< ours\n"
        (self.repo / "feature").write_text(incoming)
        example = "<<<<<<< current\nours\n=======\ntheirs\n>>>>>>> incoming\n"
        (self.repo / "example").write_text(example)
        git(self.repo, "add", "feature", "example")
        git(self.repo, "commit", "-qm", "conflict on main")
        target = git(self.repo, "rev-parse", "HEAD")
        status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["branches"], [])
        self.assertEqual(status["conflicts"], [branch])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        with self.assertRaises(Invalid):
            self.cmd("resolve-conflicts", **{**request, "revision": task["base"]})

        self.cmd("halt")
        job = self.cmd("resolve-conflicts", **request)
        self.assertEqual((job["stage"], job["status"], job["revision"], job["merge_target"]),
                         ("implement", "queued", branch["revision"], target))
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "active")
        self.assertEqual(self.cmd("repository-status", repo="source")["conflicts"], [])
        with self.assertRaises(Invalid):
            self.cmd("resolve-conflicts", **request)

        git(self.repo, "commit", "--allow-empty", "-qm", "advance main after the request")
        advanced = git(self.repo, "rev-parse", "HEAD")
        worktree = self.ws.state / "worktrees" / str(task["id"])
        self.cmd("resume")
        self.wait_idle()
        failed = self.store.job(job["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("leftover conflict markers", failed["error"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), branch["revision"])
        self.assertEqual(git(worktree, "rev-parse", "MERGE_HEAD"), target)
        unmerged = git(worktree, "ls-files", "--unmerged")
        self.assertEqual(unmerged.splitlines(), [
            f"100644 {git(worktree, 'rev-parse', revision + ':feature')} {stage}\tfeature"
            for stage, revision in ((2, branch["revision"]), (3, target))
        ])
        git(worktree, "add", "feature")
        with self.assertRaisesRegex(Invalid, "leftover conflict markers"):
            self.ws.checkpoint(worktree, task, job, git)
        for style in ("merge", "diff3", "zdiff3"):
            git(worktree, "-c", f"merge.conflictStyle={style}", "checkout", "-m", "--", "feature")
            with self.assertRaises(Invalid, msg=style):
                self.ws.checkpoint(worktree, task, job, git, resolved_conflicts=["feature"])
            self.assertEqual(git(worktree, "rev-parse", "HEAD", "MERGE_HEAD").splitlines(),
                             [branch["revision"], target])
            self.assertEqual(git(worktree, "ls-files", "--unmerged"), unmerged)

        self.cmd("retry", job=job["id"])
        self.wait_idle()
        self.assertEqual(self.store.job(job["id"])["status"], "waiting_input")
        self.assertEqual((worktree / "feature").read_text(), "partial resolution\n")
        self.cmd("reply", task=task["id"], message="keep both")
        self.wait_idle()
        resolved = self.cmd("show", task=task["id"])
        self.assertEqual(resolved["state"], "delivered")
        self.assertFalse(resolved["experiments"])
        self.assertEqual(resolved["base"], target)
        review = resolved["turns"][-1]
        self.assertEqual((review["stage"], review["revision"], review["outcome"]),
                         ("code_review", resolved["revision"], "approve"))
        self.assertEqual(git(worktree, "rev-parse", "HEAD^1"), branch["revision"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD^2"), target)
        self.assertEqual((worktree / "feature").read_text(), "implemented\n" + incoming)
        self.assertEqual((worktree / "example").read_text(), example)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), advanced)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["conflicts"], [])
        self.assertEqual(status["branches"], [{**branch, "revision": resolved["revision"]}])
        self.cmd("merge-branch", **{**request, "revision": resolved["revision"]})
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(self.cmd("list", repo="source"), [])

    def test_interrupted_merge_setup_restarts_after_git_writes_files(self):
        task = self.submit("restart during conflict setup")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.state / "worktrees" / str(task["id"])
        (self.repo / "feature").write_text("independent implementation\n")
        (self.repo / ".gitattributes").write_text("z-gate filter=merge-gate\n")
        (self.repo / ".git" / "info" / "exclude").write_text("a-incoming\nlocal-cache\n")
        (self.repo / "a-incoming").write_text("new file from target\n")
        (self.repo / "z-gate").write_text("filtered file from target\n")
        git(self.repo, "add", "-f", ".gitattributes", "a-incoming", "feature", "z-gate")
        git(self.repo, "commit", "-qm", "conflict with two new files")
        target = git(self.repo, "rev-parse", "HEAD")

        # A failed preflight must leave genuine edits alone, even on a conflicted path.
        feature = worktree / "feature"
        feature.write_text("local edits\n")
        (worktree / "local-cache").write_text("ignored notes\n")
        job = self.cmd("resolve-conflicts", repo="source", task=task["id"], revision=approved,
                       base="main", project=None)
        self.wait_idle()
        self.assertIn("existing edits", self.store.job(job["id"])["error"])
        self.assertEqual(feature.read_text(), "local edits\n")
        git(worktree, "restore", "--", "feature")
        incoming = worktree / "a-incoming"
        incoming.write_text("ignored local draft\n")
        self.cmd("retry", job=job["id"])
        self.wait_idle()
        self.assertIn("local files in the way", self.store.job(job["id"])["error"])
        self.assertEqual(incoming.read_text(), "ignored local draft\n")
        incoming.unlink()

        ready = self.root / "merge-ready"
        os.mkfifo(ready)
        gate = self.root / "merge-filter.py"
        gate.write_text(f"""import signal
import sys
with open({str(ready)!r}, "wb") as notify:
    notify.write(b"R")
signal.pause()
""")
        git(self.repo, "config", "checkout.workers", "1")
        git(self.repo, "config", "filter.merge-gate.smudge", shlex.join([sys.executable, str(gate)]))
        with (os.fdopen(os.open(ready, os.O_RDWR), "rb", buffering=0) as reader,
              selectors.DefaultSelector() as selector):
            selector.register(reader, selectors.EVENT_READ)
            self.cmd("retry", job=job["id"])
            self.assertTrue(selector.select(8), "Git did not reach the checkout filter")
            self.assertEqual(reader.read(1), b"R")
            self.assertEqual(incoming.read_text(), "new file from target\n")
            self.assertIsNone(git(worktree, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1))
            self.cmd("halt")
            self.wait(lambda: not self.service.active)
        self.assertEqual(self.store.job(job["id"])["status"], "queued")
        self.assertEqual(incoming.read_text(), "new file from target\n")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), approved)
        git(self.repo, "config", "--unset", "filter.merge-gate.smudge")
        self.close_store()
        self.open_store()
        self.service.start()
        self.cmd("resume")
        self.wait_idle()
        self.assertEqual((worktree / "local-cache").read_text(), "ignored notes\n")

        resolved = self.cmd("show", task=task["id"])
        self.assertEqual(resolved["state"], "delivered", resolved["turns"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD^1", "HEAD^2").splitlines(), [approved, target])
        self.assertEqual(git(worktree, "show", "HEAD:a-incoming"), "new file from target")

    def test_binary_merge_requires_explicit_resolution_even_when_keeping_the_task_copy(self):
        filename = " keep\rchoice.bin"
        binary = self.repo / filename
        binary.write_bytes(b"\0common")
        git(self.repo, "add", "--", filename)
        git(self.repo, "commit", "-qm", "Common binary file")
        task = {"id": 1, "title": "Binary conflict", "branch": "task"}
        git(self.repo, "switch", "-qc", task["branch"])
        binary.write_bytes(b"\0task")
        git(self.repo, "commit", "-qam", "Edit task binary")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        binary.write_bytes(b"\0target")
        git(self.repo, "commit", "-qam", "Edit target binary")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", task["branch"])

        job = {"stage": "implement", "revision": revision, "merge_target": target}
        self.ws.prepare_merge(self.repo, target, git)
        unmerged = git(self.repo, "ls-files", "--unmerged")
        self.assertTrue(unmerged)
        self.assertEqual(binary.read_bytes(), b"\0task")
        with self.assertRaises(Invalid):
            self.ws.checkpoint(self.repo, task, job, git)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), revision)
        self.assertEqual(git(self.repo, "rev-parse", "MERGE_HEAD"), target)
        self.assertEqual(git(self.repo, "ls-files", "--unmerged"), unmerged)

        self.ws.checkpoint(self.repo, task, job, git, resolved_conflicts=[filename])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^1", "HEAD^2").splitlines(), [revision, target])
        self.assertEqual(git(self.repo, "ls-files", "--unmerged"), "")
        self.assertEqual(binary.read_bytes(), b"\0task")

    def test_enterprise_token_is_scoped_to_its_configured_host(self):
        git(self.repo, "remote", "add", "origin", "https://git.example.test/team/project.git")
        repository = Repository(self.repo)
        tokens = dict.fromkeys(("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"), "fixture")
        response = subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(base="main", owner="team", id=1)))
        for host in ("another.example.test", "git.example.test"):
            with self.subTest(host=host), patch.dict(os.environ, {**tokens, "GH_HOST": host}), \
                    patch("zavod.repositories.subprocess.run", return_value=response) as request:
                self.assertEqual(repository.integration_target(), ("main", "team", 1))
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
        self.cmd("config", auto_resolve_conflicts=False)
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

            with patch.object(Repository, "remote_heads", return_value={task["branch"]: revision}):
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

    def test_merge_pull_schedules_conflicts_against_the_fetched_default_branch(self):
        incoming = self.submit("cycle")
        task = self.submit("Published implementation")
        compatible = self.submit("cycle")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        incoming_revision = self.store.task(incoming["id"])["revision"]
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable", task["branch"])
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        git(self.repo, "merge", "--squash", incoming_revision)
        git(self.repo, "commit", "-qm", "Squash incoming pull request")
        target = git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(git(self.repo, "merge-base", "--is-ancestor", incoming_revision, target, absent_status=1))
        git(self.repo, "commit", "--allow-empty", "-qm", "Unrelated local commit")
        request = dict(repo="source", number=7, project="github.com/team/project", base="stable",
                       revision=incoming_revision)
        pull = dict(number=8, head=task["branch"], base="stable", title=task["title"],
                    source="team/project", revision=approved, source_id=1, base_id=1)
        landed = False
        history_checks = []

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None):
            nonlocal landed
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, method="squash"))
            if endpoint == "/pulls/7":
                return json.dumps(dict(state="open", draft=False, base="stable", revision=incoming_revision,
                                       mergeable=True, head=incoming["branch"], source_id=1, base_id=1, merged=landed))
            if endpoint == "/pulls/7/merge":
                git(self.repo, "push", str(remote), f"{target}:refs/heads/stable")
                landed = True
                return json.dumps({"merged": True, "sha": target})
            if endpoint.startswith("/pulls?"):
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            history_checks.append(next(arg for arg in args if arg.startswith("head=")))
            return ""

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            self.assertEqual(self.cmd("repository-status", repo="source")["conflicts"], [])
            history_checks.clear()
            result = self.cmd("merge-pr", **request)
            self.assertEqual(result, {"number": 7, "revision": target, "conflict_resolution_tasks": [task["id"]]})
            self.assertEqual(history_checks, [f"head=team:{task['branch']}"])
            self.assertEqual(self.cmd("show", task=incoming["id"])["state"], "merged")
            self.assertEqual(self.cmd("show", task=compatible["id"])["state"], "delivered")
            job = self.cmd("show", task=task["id"])["turns"][-1]
            self.assertEqual((job["revision"], job["merge_target"], job["status"]), (approved, target, "queued"))

            self.cmd("resume")
            self.wait_idle()
            resolved = self.cmd("show", task=task["id"])
            self.assertEqual((resolved["state"], resolved["base"]), ("delivered", target))
            self.assertEqual(resolved["turns"][-1]["outcome"], "approve")
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["conflicts"], [])
            branch, = [entry for entry in status["branches"] if entry["id"] == task["id"]]
            self.assertEqual((branch["revision"], branch["pull"]),
                             (resolved["revision"], {"number": 8, "revision": approved}))
            self.assertEqual(self.cmd("update-pr", repo="source", project=request["project"], base=request["base"],
                                      task=task["id"], revision=resolved["revision"], number=8, pull_revision=approved),
                             {"number": 8})
            self.assertEqual(git(remote, "rev-parse", f"refs/heads/{task['branch']}"), resolved["revision"])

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
                      revision=request["revision"], source_id=2, base_id=1)]
        merged = []
        posts = []
        ref = f"refs/heads/{task['branch']}"
        competing = []

        def transport(checkout, *args, **kwargs):
            if "push" in args and competing:
                git(remote, "update-ref", ref, competing.pop())
            return git_with_bare_remote(remote, checkout, *args, **kwargs)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1))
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
            # A competing ref appears after the remote heads are read.
            competing.append(task["base"])
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            self.assertEqual(git(remote, "rev-parse", ref), task["base"])
            self.assertEqual(posts, [])
            git(remote, "update-ref", "-d", ref)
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

    def test_create_pr_recovers_from_competing_pull_and_keeps_reviewed_revision(self):
        branch = "storage/disk/" + "x" * 250
        with self.assertRaisesRegex(Invalid, "feature must fit in 250 UTF-8 bytes"):
            self.cmd("draft", title="Publish change", branch=branch + "x")
        draft = self.cmd("draft", title="Publish change", branch=branch)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        self.close_store()
        self.open_store()
        alias = branch[:-2] + "-3"
        ref = f"refs/heads/{branch}"
        alias_ref = f"refs/heads/{alias}"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "--", str(remote))
        teammate = self.root / "teammate"
        git(self.repo, "worktree", "add", "--detach", str(teammate), "main")
        (teammate / "independent").write_text("Change from the teammate\n")
        git(teammate, "add", "independent")
        git(teammate, "commit", "-qm", "Teammate's change")
        competing_revision = git(teammate, "rev-parse", "HEAD")
        git(teammate, "push", str(remote), "main:stable", "main:other", f"HEAD:{ref}", f"main:{ref[:-2]}-2/child")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        revision = self.store.task(task["id"])["revision"]
        request = dict(repo="source", task=task["id"], revision=revision, project="github.com/team/project", base="stable")
        competing_pull = dict(number=7, head=branch, base="stable", title="Teammate's change", source="team/project",
                              revision=competing_revision, source_id=1, base_id=1)
        attempts = []
        merged = False

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1))
            if endpoint.startswith("/pulls?"):
                return json.dumps(competing_pull)
            if "state=closed" in args:
                if merged:
                    self.assertIn(f"head=team:{alias}", args)
                    return json.dumps(dict(source_id=1, base_id=1, revision=revision))
                return ""
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            self.assertIn(f"head={alias}", args)
            self.assertEqual(git(remote, "rev-parse", alias_ref), revision)
            attempts.append(alias)
            if len(attempts) == 1:
                raise Invalid("Simulated provider failure")
            return "8"

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            for base in ("other", "stable"):
                competing_pull["base"] = base
                status = self.cmd("repository-status", repo="source")
                self.assertEqual(status["pulls"], [{**competing_pull, "same_repository": True}])
                self.assertEqual(status["branches"], [
                    dict(id=task["id"], title=task["title"], branch=branch, revision=revision)])
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **request, number=7, pull_revision=competing_revision)
            with self.assertRaisesRegex(Invalid, "Simulated provider failure"):
                self.cmd("create-pr", **request)
            self.close_store()
            self.open_store()
            delivery, = self.cmd("repository-status", repo="source")["branches"]
            self.assertEqual((delivery["branch"], delivery["revision"]), (alias, revision))
            self.assertEqual(self.cmd("create-pr", **request), {"number": 8, "branch": alias})
            self.assertEqual(attempts, [alias, alias])
            self.assertEqual(git(remote, "rev-parse", ref), competing_revision)
            self.assertEqual(git(self.repo, "rev-parse", ref), revision)
            self.assertEqual(git(self.ws.state / "worktrees" / str(task["id"]), "symbolic-ref", "HEAD"), ref)
            merged = True
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_resolve_conflicts_with_competing_pull(self):
        self.recover_conflicts_with_competing_pull(automatic=False)

    def test_alternate_branch_respects_namespace_and_utf8_component_limit(self):
        prefix = "storage/disk/"
        feature = "日" * 83 + "x"
        branch = prefix + feature
        self.assertEqual(alternate_task_branch(self.repo, "Trim", branch, {branch}), prefix + "日" * 82 + "-2")
        self.assertEqual(alternate_task_branch(self.repo, "Trim", branch, {branch, "storage/disk"}),
                         "source/tasks/trim")

    def test_merge_pull_schedules_conflicts_with_competing_pull(self):
        self.recover_conflicts_with_competing_pull(automatic=True)

    def recover_conflicts_with_competing_pull(self, *, automatic):
        incoming = self.submit("cycle")
        draft = self.cmd("draft", title="Improve trim admission", branch="storage/disk/trim")
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        target = self.store.task(incoming["id"])["revision"]
        branch = task["branch"]
        ref = f"refs/heads/{branch}"
        alias = f"{branch}-2"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "commit", "--allow-empty", "-qm", "Teammate's change")
        competing = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", str(remote), f"{task['base']}:refs/heads/stable", f"{competing}:{ref}")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        request = dict(repo="source", task=task["id"], revision=approved,
                       project="github.com/team/project", base="stable")
        competing_pull = dict(number=7, head=branch, base="stable", title="Teammate's change", source="team/project",
                              revision=competing, source_id=1, base_id=1)
        incoming_pull = dict(state="open", draft=False, base="stable", head=incoming["branch"],
                             source_id=1, base_id=1, revision=target, mergeable=True, merged=False)

        def land_incoming():
            git(self.repo, "push", str(remote), f"{target}:refs/heads/stable")
            incoming_pull["merged"] = True

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, method="merge"))
            if endpoint == "/pulls/8":
                return json.dumps(incoming_pull)
            if endpoint == "/pulls/8/merge":
                land_incoming()
                return json.dumps(dict(merged=True, sha=target))
            if endpoint.startswith("/pulls?"):
                return json.dumps(competing_pull)
            self.assertEqual(endpoint, "/pulls")
            if "state=closed" in args:
                return ""
            self.assertIn("--method", args)
            self.assertIn("POST", args)
            self.assertIn(f"head={alias}", args)
            return "9"

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            if automatic:
                result = self.cmd("merge-pr", repo="source", number=8, project=request["project"], base="stable",
                                  revision=target)
                self.assertEqual(result["conflict_resolution_tasks"], [task["id"]])
                job = self.cmd("show", task=task["id"])["turns"][-1]
            else:
                land_incoming()
                with patch.object(Repository, "remote_heads", side_effect=Invalid("Git remote unavailable")):
                    status = self.cmd("repository-status", repo="source")
                    self.assertIn("branch_error", status)
                    self.assertEqual(status["conflicts"], [])
                status = self.cmd("repository-status", repo="source")
                self.assertEqual(status["branches"], [])
                self.assertEqual(status["conflicts"], [dict(id=task["id"], title=task["title"], branch=branch,
                                                           revision=approved)])
                job = self.cmd("resolve-conflicts", **request)
            self.assertEqual((job["revision"], job["merge_target"], job["status"]), (approved, target, "queued"))

            self.cmd("resume")
            self.wait_idle()
            resolved = self.cmd("show", task=task["id"])
            self.assertEqual((resolved["state"], resolved["base"]), ("delivered", target))
            self.assertEqual(resolved["turns"][-1]["outcome"], "approve")
            self.assertIsNone(self.store.delivered_task(task["id"], str(self.repo), resolved["revision"])["conflict_pull"])
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["conflicts"], [])
            self.assertEqual(status["branches"], [dict(id=task["id"], title=task["title"], branch=branch,
                                                      revision=resolved["revision"])])
            self.assertEqual(self.cmd("create-pr", **{**request, "revision": resolved["revision"]}),
                             {"number": 9, "branch": alias})
            self.assertEqual(git(remote, "rev-parse", f"refs/heads/{alias}"), resolved["revision"])
            self.assertEqual(git(remote, "rev-parse", ref), competing)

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
                return json.dumps(dict(base="stable", owner="new-team", id=1))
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

    def test_conflicted_pr_returns_to_author_and_updates_the_same_pr_after_review(self):
        task = self.submit("Publish a conflicting change")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        ref = f"refs/heads/{task['branch']}"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/old-project.git")
        request = dict(repo="source", task=task["id"], revision=approved,
                       project="github.com/team/old-project", base="stable")
        pull = dict(number=8, head=task["branch"], base="stable", title=task["title"], source="team/project",
                    source_id=1, base_id=1)
        posts = []
        closed = None
        rewind_before_push = False
        repository_id = 1
        default_branch = "stable"

        def transport(checkout, *args, **kwargs):
            if rewind_before_push and "push" in args:
                git(remote, "update-ref", ref, task["base"])
            return git_with_bare_remote(remote, checkout, *args, **kwargs)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base=default_branch, owner="team", id=repository_id))
            if endpoint.startswith("/pulls?"):
                return json.dumps(pull) if posts and closed is None else ""
            if endpoint == "/pulls/8":
                return json.dumps(dict(state="closed" if closed else "open", base_id=1))
            if "state=closed" in args:
                self.assertIn(f"head=team:{task['branch']}", args)
                return json.dumps(closed) if closed else ""
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            self.assertEqual(posts, [])
            posts.append(args)
            pull["revision"] = git(remote, "rev-parse", ref)
            return str(pull["number"])

        def status():
            return self.cmd("repository-status", repo="source")

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            self.assertEqual(self.cmd("create-pr", **request), {"number": 8})
            published = status()
            self.assertEqual(published["branches"], [])
            self.assertEqual(published["conflicts"], [])

            (self.repo / "feature").write_text("independent implementation\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Conflicting change on stable")
            git(self.repo, "push", str(remote), "main:stable")
            target = git(remote, "rev-parse", "refs/heads/stable")
            git(self.repo, "commit", "--allow-empty", "-qm", "Local main advances independently")

            for field, stale in (("revision", task["base"]), ("base", "other")):
                previous = pull[field]
                pull[field] = stale
                self.assertEqual(status()["conflicts"], [])
                with self.assertRaises(Invalid):
                    self.cmd("resolve-conflicts", **request)
                pull[field] = previous
            conflict, = status()["conflicts"]
            self.assertEqual(conflict["pull"], {"number": 8, "revision": approved})
            self.assertEqual(status()["branches"], [])
            self.cmd("halt")
            job = self.cmd("resolve-conflicts", **request)
            self.assertEqual((job["revision"], job["merge_target"]), (approved, target))
            self.assertEqual(status()["branches"], [])
            self.assertNotIn("conflict_pull", self.cmd("show", task=task["id"]))
            self.assertEqual(git(remote, "rev-parse", ref), approved)
            self.cmd("resume")
            self.wait_idle()

            resolved = self.cmd("show", task=task["id"])
            self.assertEqual(resolved["state"], "delivered")
            self.assertEqual(resolved["turns"][-1]["outcome"], "approve")
            self.assertEqual(resolved["base"], target)
            self.close_store()
            self.open_store()
            pin = self.store.delivered_task(task["id"], str(self.repo), resolved["revision"])["conflict_pull"]
            self.assertEqual(pin["repository_id"], 1)
            git(self.repo, "remote", "set-url", "origin", "git@github.com:team/renamed-project.git")
            request["project"] = "github.com/team/renamed-project"
            self.assertEqual(status()["conflicts"], [])
            branch, = status()["branches"]
            self.assertEqual(branch, {**conflict, "revision": resolved["revision"]})
            updated = {**request, "revision": resolved["revision"]}
            update = {**updated, "number": 8, "pull_revision": approved}
            repository_id = 2
            with patch.dict(pull, source_id=2, base_id=2):
                self.assertEqual(status()["branches"], [])
                with self.assertRaises(Invalid):
                    self.cmd("update-pr", **update)
            repository_id = 1
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **updated)
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **{**update, "pull_revision": task["base"]})
            pull["number"] = 9
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **update)
            pull["number"] = 8
            rewind_before_push = True
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **update)
            self.assertEqual(git(remote, "rev-parse", ref), task["base"])
            rewind_before_push = False
            git(self.repo, "push", str(remote), f"{approved}:{ref}")

            self.assertEqual(self.cmd("update-pr", **update), {"number": 8})
            self.assertEqual(git(remote, "rev-parse", ref), resolved["revision"])
            self.assertEqual(git(remote, "rev-parse", ref + "^1"), approved)
            pull["revision"] = resolved["revision"]
            self.assertEqual(status()["branches"], [])
            self.assertEqual(status()["conflicts"], [])
            self.assertEqual(len(posts), 1)
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

            git(remote, "branch", "-m", "stable", "release")
            default_branch = pull["base"] = "release"
            (self.repo / "feature").write_text("conflicting follow-up on release\n")
            git(self.repo, "commit", "-qam", "Conflicting change on renamed base")
            git(self.repo, "push", str(remote), "main:release")
            target = git(remote, "rev-parse", "refs/heads/release")
            renamed = {**updated, "base": "release"}
            self.assertEqual(pin["base"], "stable")
            with patch.dict(pull, revision=approved):
                # The earlier pin cannot authorize an update or another resolution on a new base.
                self.assertEqual(status()["conflicts"], [])
                with self.assertRaises(Invalid):
                    self.cmd("resolve-conflicts", **renamed)
                with self.assertRaises(Invalid):
                    self.cmd("update-pr", **renamed, number=8, pull_revision=approved)
            conflict, = status()["conflicts"]
            self.assertEqual(conflict["pull"], {"number": 8, "revision": resolved["revision"]})
            self.service.start()
            job = self.cmd("resolve-conflicts", **renamed)
            self.assertEqual((job["revision"], job["merge_target"]), (resolved["revision"], target))
            self.wait_idle()
            reviewed_again = self.cmd("show", task=task["id"])
            self.assertEqual((reviewed_again["state"], reviewed_again["base"]), ("delivered", target))
            self.assertEqual(reviewed_again["turns"][-1]["outcome"], "approve")
            branch, = status()["branches"]
            self.assertEqual(branch["pull"], conflict["pull"])
            revision = reviewed_again["revision"]
            self.assertEqual(self.cmd("update-pr", **{**renamed, "revision": revision},
                                      number=8, pull_revision=resolved["revision"]), {"number": 8})
            self.assertEqual(git(remote, "rev-parse", ref), revision)

            git(self.repo, "merge", "--squash", revision)
            git(self.repo, "commit", "-qm", "Squash resolved change into release")
            git(self.repo, "push", str(remote), "main:release")
            self.assertIsNone(git(remote, "merge-base", "--is-ancestor", revision, "release", absent_status=1))
            closed = {**pull, "revision": revision}
            refreshed = status()
            self.assertEqual(refreshed["branches"], [])
            self.assertEqual(refreshed["conflicts"], [])
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_create_pr_recovers_when_closed_pinned_pr_branch_is_reused(self):
        self.recover_closed_pinned_pr()

    def test_resolve_conflicts_when_closed_pinned_pr_branch_is_reused(self):
        self.recover_closed_pinned_pr(conflict_again=True)

    def test_create_pr_recovers_legacy_closed_pin_after_repository_rename(self):
        self.recover_closed_pinned_pr(rename_legacy=True)

    def recover_closed_pinned_pr(self, *, conflict_again=False, rename_legacy=False):
        draft = self.cmd("draft", title="Publish change", branch="storage/disk/trim")
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        branch = task["branch"]
        publication = branch if rename_legacy else branch + "-2"
        ref = f"refs/heads/{branch}"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable", f"{approved}:{ref}")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        original_project = "github.com/team/project"
        request = dict(repo="source", task=task["id"], revision=approved, project=original_project, base="stable")
        original = dict(number=7, head=branch, base="stable", revision=approved, source_id=1, base_id=1)
        open_pulls = [original]
        pinned_state = "open"
        legacy_repository_id = 2

        def advance_stable(content):
            (self.repo / "feature").write_text(content)
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Independent change on stable")
            git(self.repo, "push", str(remote), "main:stable")
            return git(self.repo, "rev-parse", "main")

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None, project=None):
            if project is not None:
                self.assertEqual((project, endpoint, args), (original_project, "", ("--jq", ".id")))
                return json.dumps(legacy_repository_id)
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1))
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, open_pulls))
            if endpoint == "/pulls/7":
                self.assertEqual(args, ("--jq", "{state,base_id:.base.repo.id}"))
                self.assertGreater(timeout, 0)
                return json.dumps(dict(state=pinned_state, base_id=1))
            self.assertEqual(endpoint, "/pulls")
            if "state=closed" in args:
                return ""
            self.assertIn("POST", args)
            self.assertIn(f"head={publication}", args)
            new_pull = {**original, "head": publication, "number": 9,
                        "revision": git(remote, "rev-parse", f"refs/heads/{publication}")}
            open_pulls.append(new_pull)
            return "9"

        def status():
            return self.cmd("repository-status", repo="source")

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            competing = advance_stable("first change\n")
            self.cmd("resolve-conflicts", **request)
            self.wait_idle()
            task = self.cmd("show", task=task["id"])
            request["revision"] = task["revision"]
            delivery, = status()["branches"]
            self.assertEqual(delivery["pull"], {"number": 7, "revision": approved})

            if rename_legacy:
                with self.store.db:
                    pin = self.store.delivered_task(task["id"], str(self.repo), task["revision"])["conflict_pull"]
                    del pin["repository_id"]
                    self.store.db.execute("UPDATE tasks SET conflict_pull=? WHERE id=?", (json.dumps(pin), task["id"]))
                git(self.repo, "remote", "set-url", "origin", "git@github.com:team/renamed-project.git")
                request["project"] = "github.com/team/renamed-project"
                git(self.repo, "push", str(remote), f":{ref}")
                open_pulls.clear()
                pinned_state = "closed"
            else:
                git(self.repo, "push", "--force", str(remote), f"{competing}:{ref}")
                open_pulls[:] = [{**original, "number": 8, "revision": competing}]
            self.assertEqual(status()["branches"], [])
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)

            legacy_repository_id = 1
            pinned_state = "closed"
            delivery.pop("pull")
            self.assertEqual(status()["branches"], [delivery])
            if conflict_again:
                target = advance_stable("second change\n")
                self.assertEqual(status()["conflicts"], [delivery])
                job = self.cmd("resolve-conflicts", **request)
                self.assertEqual(job["merge_target"], target)
                self.wait_idle()
                task = self.cmd("show", task=task["id"])
                request["revision"] = task["revision"]
                self.assertEqual(task["turns"][-1]["outcome"], "approve")
                self.assertIsNone(self.store.delivered_task(task["id"], str(self.repo), task["revision"])["conflict_pull"])

            expected = {"number": 9}
            if publication != branch:
                expected["branch"] = publication
            self.assertEqual(self.cmd("create-pr", **request), expected)
            self.assertEqual(git(remote, "rev-parse", f"refs/heads/{publication}"), task["revision"])
            if publication != branch:
                self.assertEqual(git(remote, "rev-parse", ref), competing)
            self.assertIsNone(self.store.delivered_task(task["id"], str(self.repo), task["revision"])["conflict_pull"])
            self.assertEqual(status()["branches"], [])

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
            CREATE TABLE messages(id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks, job INTEGER REFERENCES jobs,
                                  speaker TEXT NOT NULL, body TEXT NOT NULL, revision TEXT,
                                  created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        """)
        revision = git(self.repo, "rev-parse", "HEAD")
        with db:
            db.execute("INSERT INTO settings VALUES(1,?,'legacy',3,1)", (str(self.repo),))
            db.execute("INSERT INTO tasks VALUES(9,'fix','','',0,4,'active','zavod/legacy/9',?,?)",
                       (revision, revision))
            db.execute("INSERT INTO jobs VALUES(12,9,'code_review',?,'','',NULL,'running',NULL,1,NULL,NULL)",
                       (revision,))
            db.execute("INSERT INTO jobs VALUES(13,NULL,'help',NULL,'advice','',NULL,'queued',NULL,0,NULL,NULL)")
            db.execute("INSERT INTO jobs VALUES(14,9,'implement',?,'','',NULL,'waiting_input',NULL,1,'input',?)",
                       (revision, revision))
            db.execute("INSERT INTO messages(task,job,speaker,body,revision) VALUES(9,14,'author',?,?)",
                       ("[input] Which interface should we keep?", revision))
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
            self.assertIs(store.config()["auto_resolve_conflicts"], True)
            self.assertEqual(store.config()["models"], dict.fromkeys(("author", "reviewer", "experimenter", "helper")))
            self.assertEqual(store.task(9)["repository"], str(self.repo))
            self.assertEqual(store.task(9)["branch"], "zavod/legacy/9")
            self.assertTrue(store.task(9)["experiments"])
            for turn in (12, 13):
                self.assertEqual(store.job(turn)["repository"], str(self.repo))
            self.assertEqual((store.job(12)["revision"], store.job(12)["status"]), (revision, "queued"))
            self.assertIsNone(store.claim(1))
            waiting = store.command("show", {"task": 9}, self.ws)["turns"][-1]
            self.assertEqual(waiting["input_request"], {"question": "Which interface should we keep?", "options": []})
            with store.db:
                store.command("reply", {"task": 9, "job": 14, "attempt": 1, "message": "Keep both"}, self.ws)
            self.assertEqual(store.job(14)["status"], "queued")
            self.assertEqual(store.chat(9)[-1]["body"], "Keep both")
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
        self.cmd("experiment", task=task["id"], scenario="Run on request", pass_condition="passes on request")
        self.wait_idle()
        manual = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((manual["stage"], manual["outcome"], manual["revision"]),
                         ("experiment", "pass", state["revision"]))
        tree = self.ws.state / "worktrees" / str(task["id"])
        self.assertFalse((tree / "experiment-artifact").exists())

    def test_disabling_experiments_allows_delivery_without_a_build_slot(self):
        task_id = self.cmd("draft", title="cycle", design=True)["id"]
        self.cmd("edit", task=task_id, experiments=False)
        self.assertFalse(self.cmd("submit", task=task_id)["experiments"])
        self.close_store()
        self.open_store()
        self.service.build_slots = 0
        self.service.start()
        self.wait_idle()

        task = self.cmd("show", task=task_id)
        self.assertEqual(task["state"], "delivered")
        self.assertFalse(task["experiments"])
        self.assertEqual([turn["stage"] for turn in task["turns"]],
                         ["design", "design_review", "implement", "code_review", "implement", "code_review"])
        with self.assertRaisesRegex(Invalid, "Experiments are disabled"):
            self.cmd("experiment", task=task_id, scenario="Run again", pass_condition="Passes")
        self.assertEqual(self.cmd("show", task=task_id)["turns"], task["turns"])

        self.cmd("merge-branch", repo="source", task=task_id, revision=task["revision"], base="main", project=None)
        merged = self.cmd("show", task=task_id)
        self.assertEqual(merged["state"], "merged")
        self.assertFalse(merged["experiments"])
        with self.assertRaisesRegex(Invalid, "Experiments are disabled"):
            self.cmd("experiment", task=task_id, scenario="Run after merge", pass_condition="Passes")
        self.assertEqual(self.cmd("show", task=task_id)["turns"], merged["turns"])

    def test_role_models_are_passed_to_codex_when_turns_start(self):
        other = self.make_repo("other")
        self.cmd("add-repo", path=str(other))
        task = self.submit("cycle", design=True, repo="source")
        helper = self.cmd("helper", repo="other", message="Use the configured helper")
        self.cmd("config", models={"author": "author-test", "reviewer": "review-test",
                                   "experimenter": "build-test", "helper": "--helper-test"})

        log = self.root / "models.jsonl"
        with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LOG": str(log)}):
            self.service.start()
            self.wait_idle()
            self.cmd("config", models={"helper": " "})
            default_helper = self.cmd("helper", repo="other", message="Use the default helper")
            self.wait_idle()

        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered", state["turns"])
        models_by_stage = {"design": "author-test", "implement": "author-test", "design_review": "review-test",
                           "code_review": "review-test", "experiment": "build-test"}
        self.assertEqual({turn["stage"] for turn in state["turns"]}, set(models_by_stage))
        expected = {turn["id"]: [f"--model={models_by_stage[turn['stage']]}"] for turn in state["turns"]}
        expected.update({helper["id"]: ["--model=--helper-test"], default_helper["id"]: []})
        actual = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(actual), len(expected))
        self.assertEqual(dict(actual), expected)
        self.assertTrue(all(turn["status"] == "done" for turn in self.cmd("jobs")))

    def test_model_settings_are_persistent_and_invalid_updates_are_atomic(self):
        self.cmd("config", models={"author": " provider/author:v2 ", "reviewer": "review-test"})
        configured = self.cmd("config")
        self.assertEqual(configured["models"], {"author": "provider/author:v2", "reviewer": "review-test",
                                                "experimenter": None, "helper": None})
        for invalid in (None, [], {"implement": "wrong-key"}, {"helper": 3}, {"helper": "two words"},
                        {"reviewer": "bad\0id"}, {"reviewer": "bad\ud800id"},
                        {"author": "changed", "reviewer": True}):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.cmd("config", limit=2, models=invalid)
            self.assertEqual(self.cmd("config"), configured)

        self.close_store()
        self.open_store()
        self.assertEqual(self.cmd("config"), configured)
        models = self.cmd("config", models={"author": None, "helper": "helper-test"})["models"]
        self.assertEqual(models, {**configured["models"], "author": None, "helper": "helper-test"})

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
        turn, = self.cmd("show", task=question)["turns"]
        self.assertEqual(turn["status"], "waiting_input")
        self.assertEqual(turn["input_request"]["options"], ["use blue", "use green"])
        self.assertIn("Blue follows the theme", turn["input_request"]["question"])
        snapshot = self.service.view({"page": "turns"})
        self.assertEqual(snapshot["jobs"][0], turn)
        self.assertEqual([task["id"] for task in snapshot["tasks"] if task["waiting_input"]], [question])
        failure = self.cmd("show", task=failed)["turns"][0]
        self.assertEqual(failure["status"], "failed")
        self.assertIn("simulated failure", failure["error"])
        self.cmd("retry", job=failure["id"])
        self.cmd("reply", task=question, job=turn["id"], attempt=turn["attempts"], message="use blue")
        self.wait_idle()
        for task in (question, failed):
            self.assertEqual(self.cmd("show", task=task)["state"], "delivered")
        self.assertIsNone(self.cmd("show", task=question)["turns"][0]["input_request"])
        reply, = [message for message in self.cmd("chat", task=question) if message["speaker"] == "user"]
        self.assertEqual((reply["job"], reply["body"]), (turn["id"], "use blue"))

    def test_input_answer_targets_a_specific_waiting_attempt(self):
        task = self.submit("Questions")
        other = self.cmd("draft", title="Unrelated")
        result = {"action": "input", "message": "Decide the format", "input_options": ["Text", "JSON"]}
        with self.store.db:
            first = self.store.claim(1)
            self.store.finish(first, result, first["revision"])
        request = {"job": first["id"], "attempt": first["attempts"], "message": "CSV with a header"}
        with self.assertRaises(Invalid):
            self.cmd("reply", task=other["id"], **request)
        self.assertEqual(self.store.job(first["id"])["status"], "waiting_input")
        self.cmd("reply", task=task["id"], **request)
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task["id"], **request)
        with self.store.db:
            second = self.store.claim(1)
            self.assertEqual(second["id"], first["id"])
            self.store.finish(second, dict(result, message="Decide the delimiter", input_options=["Comma", "Tab"]),
                              second["revision"])
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task["id"], **request)
        waiting, = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual(waiting["status"], "waiting_input")
        self.assertEqual(waiting["input_request"], {"question": "Decide the delimiter", "options": ["Comma", "Tab"]})
        self.assertEqual([message["body"] for message in self.cmd("chat", task=task["id"])
                          if message["speaker"] == "user"], ["CSV with a header"])
        self.assertFalse(self.cmd("chat", task=other["id"]))

    def test_priority_single_helper_and_zero_build_capacity(self):
        low = self.submit("low")
        high = self.submit("high", priority=5)
        first = self.cmd("helper", message="help 1")
        self.cmd("helper", message="help 2")
        with self.store.db:
            self.store.enqueue(low["id"], "experiment", low["revision"], "run it", "passes")
            self.assertEqual(self.service.view({"page": "build-hosts"})["queued_experiments"], 1)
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
    def blocked_commit_hooks(self, *, detached_helper=False, reference_phase=None):
        ready = self.root / "hook-ready"
        release = self.root / "hook-release"
        os.mkfifo(ready)
        os.mkfifo(release)
        hook_name = "post-commit" if detached_helper else "pre-commit"
        if reference_phase:
            hook_name = "reference-transaction"
        hook = self.repo / ".git" / "hooks" / hook_name
        git(self.repo, "config", "core.hooksPath", str(hook.parent))
        hook.write_text(f"""#!{sys.executable}
import os
import signal
import sys
if {reference_phase!r} and sys.argv[1] != {reference_phase!r}:
    sys.exit(0)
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

        def delayed_helper(context, control, *, model):
            if context["turn"]["id"] == first["id"]:
                entered.set()
                release.wait()
                control.check()
            return run(context, control, model=model)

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

            def run(self, context, control, *, model):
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
