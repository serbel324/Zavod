from pathlib import Path
import tempfile
import unittest

from zavod.protocol import Invalid
from zavod.store import Store


class ReviewBudget(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.db.close())

    def restart(self):
        self.store.db.close()
        self.store = Store(self.path)

    def submit(self, **settings):
        with self.store.db:
            self.store.register(str(self.path.parent))
            draft = self.store.command("draft", dict(title="Preserve drafts", **settings), None)
            self.task_id = draft["id"]
            self.store.queue_submission(draft, 0, "drafts", "0" * 40, auto_merge=False)

    def task(self):
        return self.store.task(self.task_id)

    def claim(self, stage):
        with self.store.db:
            turn = self.store.claim(1)
        self.assertIsNotNone(turn, stage)
        self.assertEqual(turn["stage"], stage)
        return turn

    def finish(self, turn, action, *, revision=None, message="Reviewed", **result):
        with self.store.db:
            self.store.finish(turn, dict(action=action, message=message, **result), revision or turn["revision"])

    def implementation(self, revision):
        self.finish(self.claim("implement"), "submit", revision=revision)
        return self.claim("code_review")

    def assess(self, decision, reason, *, issue=None):
        verdict = dict(candidate=1, decision=decision, issue=issue, reason=reason)
        self.finish(self.claim("sceptic"), "assess", verdicts=[verdict])

    def test_sceptic_gets_evidence_and_only_the_current_attempt_can_record_a_verdict(self):
        self.submit()
        checks = [dict(check="Restart", outcome="passed", detail="")]
        self.finish(self.claim("implement"), "submit", revision="1" * 40, author_checks=checks)
        review = self.claim("code_review")
        with self.store.db:
            clarification = self.store.message(self.task_id, "user", "Keep unsaved drafts", job=review["id"])
        self.finish(review, "changes", message="I am certain", open_issues=["Draft lost"])
        interrupted = self.claim("sceptic")
        self.restart()
        resumed = self.claim("sceptic")
        context = self.store.context(resumed)
        self.assertEqual(context["turn"]["review_batch"]["candidates"], ["Draft lost"])
        self.assertEqual(context["author_report"]["checks"], checks)
        self.assertIn(clarification, [message["id"] for message in context["thread"]])
        self.assertFalse(any(message["speaker"] == "reviewer" for message in context["thread"]))
        verdicts = [dict(candidate=1, decision="reject", issue=None, reason="Draft restored on restart")]
        with self.assertRaises(Invalid):
            self.finish(interrupted, "assess", verdicts=verdicts)
        self.finish(resumed, "assess", verdicts=verdicts)
        with self.assertRaises(Invalid):
            self.finish(resumed, "assess", verdicts=verdicts)
        self.assertEqual(self.store.job(resumed["id"])["review_batch"]["verdicts"], verdicts)
        self.assertEqual(self.task()["state"], "delivered")

    def test_third_failed_round_requires_a_reviewed_design_before_code_rework(self):
        self.submit()
        previous = []
        for number in range(1, 4):
            review = self.implementation(str(number) * 40)
            context = self.store.context(review)
            if number == 1:
                self.assertEqual(context["review_mode"], "initial")
            else:
                self.assertEqual(context["review_mode"], "focused")
                self.assertEqual(context["previous_review_revision"], str(number - 1) * 40)
            blocker = f"Draft lost on retry {number}"
            self.finish(review, "changes", resolve_issues=previous, open_issues=[blocker])
            self.assertEqual(self.task()["failed_code_reviews"], number - 1)
            if number == 3:
                interrupted = self.claim("sceptic")
                self.restart()
                self.assertEqual(self.store.job(interrupted["id"])["status"], "queued")
            self.assess("block", blocker)
            self.assertEqual(self.task()["failed_code_reviews"], number)
            previous = [issue["id"] for issue in self.store.issues(self.task_id) if issue["state"] == "open"]
            self.assertEqual(len(previous), 1)

        self.restart()
        task = self.task()
        self.assertEqual((task["failed_code_reviews"], task["redesign_count"]), (3, 1))
        design = self.claim("design")
        self.assertEqual(design["revision"], "3" * 40)
        self.finish(design, "submit", message="Restore the draft after failure.")
        initial = self.claim("design_review")
        self.finish(initial, "changes", open_issues=["Recovery also needs to survive restart"])
        self.assess("block", "Restart loses the in-memory backup")
        code, plan = self.store.issues(self.task_id)[-2:]
        self.assertEqual((code["scope"], plan["scope"]), ("code", "design"))
        self.assertEqual(self.task()["failed_code_reviews"], 3)
        self.finish(self.claim("design"), "submit", message="Persist before sending and recover on startup.")
        revised = self.claim("design_review")
        self.assertNotEqual(initial["request_message"], revised["request_message"])
        with self.assertRaises(Invalid):
            self.finish(revised, "approve", resolve_issues=[code["id"], plan["id"]])
        self.finish(revised, "approve", resolve_issues=[plan["id"]])
        self.restart()
        self.assertEqual(self.task()["approved_design_message"], revised["request_message"])
        self.assertEqual(self.task()["failed_code_reviews"], 0)
        self.assertEqual([issue["state"] for issue in self.store.issues(self.task_id)[-2:]], ["open", "resolved"])
        review = self.implementation("4" * 40)
        self.assertEqual(self.store.context(review)["review_mode"], "redesigned")
        self.finish(review, "approve", resolve_issues=[code["id"]])
        self.assertEqual(self.task()["state"], "delivered")
        self.assertIsNone(self.store.claim(1))

    def test_deferred_legacy_approval_does_not_invent_new_verdicts(self):
        self.submit()
        review = self.implementation("1" * 40)
        self.finish(review, "changes", open_issues=["Rename field"])
        sceptic = self.claim("sceptic")
        result = dict(action="assess", message="Already handled",
                      verdicts=[dict(candidate=1, decision="filter", reason="No regression")])
        with self.store.db:
            self.store.defer_publication(sceptic, 0, "Busy checkout", dict(result=result))
        self.restart()
        resumed = self.claim("sceptic")
        self.finish(resumed, **resumed["pending_review"]["result"])
        self.assertEqual(self.task()["state"], "delivered")
        self.assertNotIn("verdicts", self.store.job(resumed["id"])["review_batch"])
        self.assertTrue(any("No regression" in msg["body"] for msg in self.store.chat(self.task_id)))

    def test_existing_blocker_can_trigger_a_second_redesign(self):
        self.submit()
        review = self.implementation("1" * 40)
        self.finish(review, "changes", open_issues=["Draft lost"])
        self.assess("block", "Draft lost")
        issue, = self.store.issues(self.task_id)
        # A fresh submission costs a round even if its commit did not change.
        for revision in ("1", "3"):
            review = self.implementation(revision * 40)
            self.finish(review, "changes", open_issues=[], blocking_issues=[issue["id"]])
        self.finish(self.claim("design"), "submit", message="Persist pending drafts")
        self.finish(self.claim("design_review"), "approve")
        for count, revision in enumerate(("4", "5", "6"), start=1):
            review = self.implementation(revision * 40)
            self.finish(review, "changes", open_issues=[], blocking_issues=[issue["id"]])
            self.assertEqual(self.task()["failed_code_reviews"], count)
        self.assertEqual(self.task()["redesign_count"], 2)
        self.assertEqual(self.claim("design")["revision"], "6" * 40)
        self.assertEqual(self.store.issues(self.task_id), [issue])

    def test_experiment_and_filtered_candidates_do_not_exhaust_the_budget(self):
        self.submit()
        review = self.implementation("1" * 40)
        self.finish(review, "changes", open_issues=["Draft lost"])
        self.assess("block", "Draft lost")
        issue, = self.store.issues(self.task_id)
        review = self.implementation("2" * 40)
        self.finish(review, "changes", open_issues=["Retry loses the same draft"])
        self.assess("duplicate", "Already covered", issue=issue["id"])
        self.assertEqual(self.store.issues(self.task_id), [issue])
        review = self.implementation("3" * 40)
        self.finish(review, "experiment", message="Retry after restart", pass_condition="Draft remains")
        self.finish(self.claim("experiment"), "pass")
        resumed = self.claim("code_review")
        self.assertEqual(self.store.context(resumed)["previous_review_revision"], "2" * 40)
        self.assertEqual(self.task()["failed_code_reviews"], 2)
        self.finish(resumed, "changes", resolve_issues=[issue["id"]], open_issues=["Rename field"])
        self.assess("advisory", "Optional cleanup")
        self.assertEqual(self.task()["state"], "delivered")
        self.assertEqual((self.task()["failed_code_reviews"], self.task()["redesign_count"]), (0, 0))

    def test_delivery_conflict_starts_a_fresh_budget_and_full_review(self):
        self.submit()
        self.finish(self.implementation("1" * 40), "changes", open_issues=["Draft lost"])
        self.assess("block", "Draft lost")
        issue, = self.store.issues(self.task_id)
        review = self.implementation("2" * 40)
        approval = dict(action="approve", message="Draft preserved", resolve_issues=[issue["id"]])
        target = "a" * 40
        with self.store.db:
            self.store.finish(review, approval, review["revision"], delivery_conflict_target=target)
        self.assertEqual(self.task()["failed_code_reviews"], 0)
        repair = self.claim("implement")
        self.assertEqual(repair["merge_target"], target)
        self.finish(repair, "submit", revision="3" * 40)
        context = self.store.context(self.claim("code_review"))
        self.assertEqual(context["task"]["base"], target)
        self.assertEqual(context["review_mode"], "initial")

    def approve_design_with_human_gate(self, proposal, failures):
        self.finish(self.claim("design"), "submit", message=proposal)
        review = self.claim("design_review")
        self.finish(review, "approve")
        gate = self.store.turns(task=self.task_id)[-1]
        self.assertEqual((gate["stage"], gate["status"]), ("human_design_review", "waiting_input"))
        self.assertEqual(self.task()["failed_code_reviews"], failures)
        with self.store.db:
            self.store.review_design(self.task(), dict(job=gate["id"], decision="approve"))
        self.assertEqual(self.task()["approved_design_message"], review["request_message"])
        self.assertEqual(self.task()["failed_code_reviews"], 0)

    def test_draft_issue_follows_the_initial_stage_selected_at_submission(self):
        with self.store.db:
            self.store.register(str(self.path.parent))
            draft = self.store.command("draft", dict(title="Preserve drafts"), None)
            self.task_id = draft["id"]
            self.store.open_user_issue(draft, "Preserve the old format")
            self.store.update_draft(draft, dict(human_design_review=True))
            self.store.queue_submission(self.task(), 0, "drafts", "0" * 40, auto_merge=False)
        self.finish(self.claim("design"), "submit")
        self.finish(self.claim("design_review"), "approve")
        issue, = self.store.issues(self.task_id)
        self.assertEqual((issue["scope"], issue["state"]), ("design", "open"))
        self.assertIn(f"#{issue['id']}", self.claim("design")["request"])

    def test_opted_in_human_design_gate_resets_budget_only_after_approval(self):
        self.submit(human_design_review=True)
        self.approve_design_with_human_gate("Cache pending drafts", failures=0)
        for number in range(1, 4):
            review = self.implementation(str(number) * 40)
            blocker = f"Draft lost on retry {number}"
            self.finish(review, "changes", open_issues=[blocker])
            self.assess("block", blocker)
        self.approve_design_with_human_gate("Persist pending drafts", failures=3)
        self.assertEqual(self.claim("implement")["revision"], "3" * 40)

    def test_human_code_review_rework_does_not_consume_automated_rounds(self):
        self.submit(human_code_review=True)
        for number in range(1, 4):
            revision = str(number) * 40
            self.finish(self.claim("implement"), "submit", revision=revision)
            gate = self.store.turns(task=self.task_id)[-1]
            self.assertEqual(gate["stage"], "human_code_review")
            task = self.task()
            feedback = dict(job=gate["id"], base=task["base"], revision=revision,
                            decision="changes", message=f"Check retry {number}")
            with self.store.db:
                self.store.review_code(task, feedback)
        self.assertEqual(self.task()["failed_code_reviews"], 0)
        self.assertEqual(self.claim("implement")["revision"], "3" * 40)

    def test_upgrade_preserves_open_design_and_code_blockers(self):
        self.submit(design=True)
        design_task = self.task_id
        self.finish(self.claim("design"), "submit")
        self.finish(self.claim("design_review"), "changes", open_issues=["Clarify recovery"])
        self.assess("block", "Clarify recovery")
        self.claim("design")
        self.submit()
        self.finish(self.implementation("1" * 40), "changes", open_issues=["Draft lost"])
        self.assess("block", "Draft lost")
        self.store.db.executescript("""
            DROP INDEX approved_design_messages;
            ALTER TABLE tasks DROP COLUMN approved_design_message;
            ALTER TABLE tasks DROP COLUMN failed_code_reviews;
            ALTER TABLE tasks DROP COLUMN redesign_count;
            ALTER TABLE issues DROP COLUMN scope;
        """)
        self.restart()
        self.assertEqual(self.store.issues(design_task)[0]["scope"], "design")
        self.assertEqual(self.store.issues(self.task_id)[0]["scope"], "code")
        self.assertEqual(self.task()["failed_code_reviews"], 0)
        self.assertEqual(self.claim("design")["task"], design_task)
        self.assertEqual(self.claim("implement")["task"], self.task_id)
