from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import errno
from functools import partial
from io import BytesIO
import json
import os
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from zavod import guard, repositories
from zavod.protocol import DRAFT_FIELDS, Invalid, result_schema, validate_result
from zavod.repositories import (VERIFIED_FETCH_REF_PREFIX, VERIFIED_REMOTE_PREFIX, GitHubError, GitHubTimeout,
                                GitRemoteTimeout, MergePending, Repository, check_merge_checkout, hosted_project,
                                isolated_merge_checkout, network_git, prepare_ref_update, remote_location,
                                retry_github_reads, submodule_check_refs)
from zavod.review_diff import default_kind
from zavod.runner import Control, Runner, prompt, reported_model_settings
from zavod.server import Handler
from zavod.service import Service
from zavod.store import DraftConflict, Store
from zavod.workspace import Workspace, alternate_task_branch, apfs_identity, git, pinned_directory, registered_worktree


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())
QUERY_OVERVIEW_PULLS = Repository.query_overview_pulls
APFS_IDENTITY = ("1234567890abcdef" * 2, 1_700_000_000_123_456_789)


def fixture_overview_pulls(repository, heads, numbers, deadline):
    # Existing GitHub fixtures supply the provider's open PR dataset.
    if not heads and not numbers:
        return []
    return [pull for pull in repository.open_pulls() if pull["head"] in heads or pull["number"] in numbers]


def endpoint_config_key(environment):
    key, = (name for name, value in environment.items()
            if name.startswith("GIT_CONFIG_KEY_") and value.startswith("url.") and value.endswith(".insteadOf"))
    return key


def transport_endpoint(environment):
    return environment[endpoint_config_key(environment)].removeprefix("url.").removesuffix(".insteadOf")


def local_transport(checkout, args, remote, environment, **options):
    config = {**environment, endpoint_config_key(environment): f"url.{remote}.insteadOf"}
    return network_git(checkout, *args, environment=config, **options)

def git_with_bare_remote(remote, checkout, *args, environment=None, **options):
    # Exercise real Git transport in a private bare repo in place of GitHub.
    return local_transport(checkout, args, remote, environment, **options)


def git_with_legacy_push_url(checkout, *args, **options):
    if "get-url" in args and "--push" in args:
        # Older Git appends URL settings instead of honoring the empty reset.
        key = f"remote.{args[-1]}.pushurl="
        values = [arg.removeprefix(key) for arg in args if arg.startswith(key)]
        if values:
            return "\n".join(values) + "\n"
    return git(checkout, *args, **options)


class ImplementationPrompt(unittest.TestCase):
    def test_rework_traces_related_paths_within_open_issue_scope(self):
        context = {
            "task": {"experiments": False, "criteria": "Retrying PR creation must not create a duplicate."},
            "turn": {"stage": "implement"},
            "issues": [{"id": 7, "state": "open", "body": "A lost response can lead to duplicate automatic PRs."}],
        }
        instructions, serialized = prompt(context).rsplit("\n", 1)
        self.assertEqual(json.loads(serialized), context)
        self.assertIn("multiple supported entry points", instructions)
        self.assertIn("trace the same requirement through each relevant path", instructions)
        self.assertIn("including retries or recovery where applicable", instructions)
        self.assertIn("When fixing a blocker, check other supported paths for the same cause", instructions)
        self.assertIn("Limit review-driven rework to the task's currently open issues", instructions)

    def test_rework_checks_prerequisites_even_with_experiments_disabled(self):
        context = {"turn": {"stage": "implement", "merge_target": "target"}, "task": {"experiments": False},
                   "allow_local_builds": False}
        instructions, _ = prompt(context).rsplit("\n", 1)
        self.assertIn("check whether the missing prerequisite changed", instructions)
        self.assertIn("skip the repeat", instructions)
        self.assertIn("feasible targeted checks", instructions)
        self.assertIn("A prior check is not evidence that a different revision passed", instructions)
        self.assertIn("author_checks for the final worktree", instructions)
        self.assertIn("Do not build or run tests on the Zavod server", instructions)
        self.assertIn("Scheduled experiments are disabled", instructions)

    def test_delayed_write_check_in_assembled_instructions(self):
        for allowed in (True, False):
            with self.subTest(allow_local_builds=allowed):
                context = {"turn": {"stage": "implement"}, "task": {"experiments": False},
                           "allow_local_builds": allowed}
                instructions, _ = prompt(context).rsplit("\n", 1)
                self.assertIn("If your change involves a delayed or concurrent write", instructions)
                self.assertIn("resource, revision, or value the user acted on", instructions)
                self.assertIn("through to the write and its recorded result", instructions)
                self.assertIn("one plausible intervening change", instructions)
                self.assertIn("focused regression check when warranted", instructions)
                self.assertIn("which outcome remains unverified and why", instructions)

    def test_path_checks_are_specific_to_implementation_and_code_review(self):
        for stage in ("design", "implement", "design_review", "code_review", "sceptic", "experiment", "help"):
            with self.subTest(stage=stage):
                context = {"turn": {"stage": stage}, "task": {"state": "active", "experiments": True}}
                instructions, _ = prompt(context).rsplit("\n", 1)
                self.assertEqual("delayed or concurrent write" in instructions, stage == "implement")
                self.assertEqual("multiple supported entry points" in instructions, stage == "implement")
                self.assertEqual("When fixing a blocker" in instructions, stage == "implement")
                self.assertEqual("review_files" in instructions, stage == "implement")
                self.assertEqual("disprove each required outcome" in instructions, stage == "code_review")
                self.assertEqual("cited limitation" in instructions, stage == "code_review")
                self.assertEqual("For a confirmed defect" in instructions, stage == "code_review")


class ReviewPrompt(unittest.TestCase):
    def assert_code_review(self, instructions):
        self.assertIn("Decide only code issues", instructions)
        self.assertIn("Before returning approve or changes, check the whole change against the acceptance criteria",
                      instructions)
        self.assertIn("verify integration across affected paths", instructions)
        self.assertIn("material regressions at any round", instructions)
        self.assertIn("For a confirmed defect, check related supported paths for the same cause in this pass",
                      instructions)
        self.assertIn("Report concrete evidence from affected paths together, without speculation or duplicate issues",
                      instructions)
        self.assertIn("1. Code quality and dependencies", instructions)
        self.assertIn("2. Algorithms, protocols, and data structures", instructions)
        self.assertIn("3. Correctness", instructions)
        self.assertIn("4. Tests", instructions)
        self.assertIn("Reassess existing open findings using their IDs", instructions)

    def assert_full_code_review(self, instructions):
        self.assert_code_review(instructions)
        self.assertIn("Inspect the entire committed change", instructions)
        self.assertIn("`git diff <base> <revision>`", instructions)
        self.assertIn("task.base and turn.revision", instructions)
        self.assertIn("disprove each required outcome on this pinned diff", instructions)
        self.assertIn("whether any cited limitation contradicts a requirement, even if previously accepted", instructions)
        self.assertNotIn("Focus on the delta", instructions)

    def test_code_review_covers_the_pinned_diff_in_four_passes(self):
        context = {
            "task": {"base": "base-commit", "experiments": True},
            "turn": {"stage": "code_review", "revision": "reviewed-commit"},
            "thread": [{"speaker": "user", "body": "Include naïve inputs.\nCheck the boundary."}],
        }
        instructions, serialized = prompt(context).rsplit("\n", 1)
        self.assertEqual(json.loads(serialized), context)
        self.assert_full_code_review(instructions)
        self.assertIn("Make the review self-contained", instructions)
        self.assertIn("nonblocking follow-up experiment", instructions)
        self.assertIn("Justify the follow-up against prior results and host capabilities", instructions)
        self.assertIn("followup_scenario and pass_condition together", instructions)

    def test_focused_re_review_checks_fixes_and_integration(self):
        prior_review = {"job": 129, "speaker": "reviewer", "revision": "preview-v1",
                        "body": "Issue #7: preview lowercases the branch. Accepted limitation: preview can show "
                                "a stale cached target."}
        for revision, update in (
            ("preview-v2", "Preserved branch spelling in preview."),
            ("publish-v3", "Preserved branch spelling and used the cached target for publication too."),
        ):
            with self.subTest(revision=revision):
                context = {
                    "task": {"base": "base-commit", "experiments": False,
                             "criteria": "Preview and publication must use the current target."},
                    "turn": {"stage": "code_review", "revision": revision},
                    "review_mode": "focused", "previous_review_revision": prior_review["revision"],
                    "thread": [prior_review, {"speaker": "author", "revision": revision, "body": update}],
                    "issues": [{"id": 7, "state": "open", "body": "Preview lowercases the branch"}],
                }
                instructions, serialized = prompt(context).rsplit("\n", 1)
                self.assertEqual(json.loads(serialized), context)
                self.assert_code_review(instructions)
                self.assertIn("Focus on the delta from previous_review_revision to turn.revision", instructions)
                self.assertIn("open code issues and affected callers", instructions)
                self.assertIn("For verified fixes, cite the code or assertions", instructions)
                self.assertIn("For a settled concern, explain the new evidence", instructions)
                self.assertNotIn("Inspect the entire committed change", instructions)

    def test_full_review_after_redesign_or_without_a_prior_revision(self):
        for mode in ("initial", "redesigned", "focused"):
            with self.subTest(mode=mode):
                context = {"task": {"experiments": False, "approved_design_message": 19},
                           "turn": {"stage": "code_review"}, "review_mode": mode}
                if mode == "redesigned":
                    context["previous_review_revision"] = "old-approach"
                instructions, _ = prompt(context).rsplit("\n", 1)
                self.assert_full_code_review(instructions)
                self.assertIn("last approved design is in message #19", instructions)
                self.assertEqual("Verify the approved redesign" in instructions, mode == "redesigned")

    def test_mandatory_redesign_reconsiders_the_solution_without_external_waits(self):
        for stage in ("design", "design_review"):
            for count in (1, 2, 3, 4):
                with self.subTest(stage=stage, count=count):
                    context = {"task": {"experiments": True, "failed_code_reviews": 3, "redesign_count": count,
                                        "approved_design_message": 19 if count > 1 else None},
                               "turn": {"stage": stage, "request_message": 42}, "clusters": [],
                               "issues": [{"id": 7, "state": "open", "scope": "code"}]}
                    instructions, serialized = prompt(context).rsplit("\n", 1)
                    self.assertEqual(json.loads(serialized), context)
                    self.assertIn(f"Redesign #{count} follows 3 unsuccessful code reviews", instructions)
                    self.assertIn("patterns across open and resolved issues", instructions)
                    self.assertIn("invariants", instructions)
                    self.assertIn("keep, replace and remove", instructions)
                    self.assertIn("For each open code issue ID, identify the planned remedy", instructions)
                    self.assertEqual("last approved design is in message #19" in instructions, count > 1)
                    self.assertEqual("structurally different alternative" in instructions, count >= 2)
                    self.assertEqual("Derive a solution from the original requirements" in instructions, count >= 3)
                    self.assertNotIn("Use input", instructions)
                    self.assertNotIn("request a focused experiment", instructions)
                    self.assertNotIn("pass_condition", instructions)
                    if stage == "design":
                        self.assertIn("Rethink the whole solution", instructions)
                        self.assertNotIn("Limit review-driven rework", instructions)
                    else:
                        self.assertIn("proposal under review is in message #42", instructions)
                        self.assertIn("Code issues are read-only", instructions)
                        self.assertIn("Approve only a feasible redesign", instructions)

    def test_implementation_follows_approved_plan(self):
        context = {"task": {"experiments": False, "failed_code_reviews": 0, "redesign_count": 1,
                            "approved_design_message": 42}, "turn": {"stage": "implement"}}
        instructions, _ = prompt(context).rsplit("\n", 1)
        self.assertIn("last approved design is in message #42", instructions)
        self.assertIn("Follow that plan, including replacements and removals", instructions)
        self.assertNotIn("Rethink the whole solution", instructions)

    def test_both_review_stages_route_findings_and_evidence_through_harness(self):
        for stage in ("design_review", "code_review"):
            with self.subTest(stage=stage):
                instructions = prompt({"task": {"experiments": True}, "turn": {"stage": stage}, "build_slots": 0})
                self.assertIn("read-only worktree", instructions)
                self.assertIn("Do not edit files, run builds or tests", instructions)
                self.assertIn("only new, established blockers in open_issues", instructions)
                self.assertIn("each entry concise and self-contained", instructions)
                self.assertIn("smallest demonstrable failure", instructions)
                self.assertIn("requirement or supported behavior, triggering conditions, location, evidence and consequence",
                              instructions)
                self.assertIn("Separate genuinely distinct failures", instructions)
                self.assertIn("Group variants with a common cause", instructions)
                self.assertIn("Leave optional remedies, implementation preferences and test plans out", instructions)
                self.assertIn("resolve_issues only for verified fixes", instructions)
                self.assertIn("dismiss_issues only for findings opened by the reviewer", instructions)
                self.assertIn("The sceptic will assess new candidates", instructions)
                self.assertIn("request a focused experiment with setup", instructions)
                self.assertIn("put the scenario in message and its pass condition in pass_condition", instructions)
                self.assertIn("When build_slots is zero, an experiment waits for a local build slot", instructions)
        design = prompt({"task": {"experiments": True}, "turn": {"stage": "design_review"}})
        self.assertIn("latest design proposal", design)
        self.assertNotIn("git diff", design)
        self.assertNotIn("compare each pass with prior code reviews", design)
        self.assertNotIn("followup_scenario", design)

    def test_sceptic_checks_each_premise_against_the_reviewed_design_or_code(self):
        for stage, proposal in (("design_review", 17), ("code_review", None)):
            with self.subTest(stage=stage):
                batch = {"stage": stage, "turn": 23, "candidates": ["Rename the parser", "Empty input fails"]}
                context = {"task": {"base": "base-commit", "experiments": False},
                           "turn": {"stage": "sceptic", "revision": "reviewed-commit",
                                    "request_message": proposal, "review_batch": batch},
                           "thread": [{"id": 17, "speaker": "author", "body": "Parser design"}],
                           "issues": [{"id": 4, "state": "open", "body": "Preserve the public API"}]}
                instructions, serialized = prompt(context).rsplit("\n", 1)
                self.assertEqual(json.loads(serialized), context)
                self.assertEqual("proposal under review is in message #17" in instructions, proposal is not None)
                self.assertIn("Work read-only, without builds or tests", instructions)
                self.assertIn("Independently test each premise", instructions)
                self.assertIn("reviewed design in the thread or the pinned diff from task.base to turn.revision",
                              instructions)
                self.assertIn("trace whether the trigger is reachable", instructions)
                self.assertIn("counterevidence such as a guard, an unsupported input or an existing issue", instructions)
                self.assertIn("evidence proves an unmet requirement or a material regression", instructions)
                self.assertIn("Narrow overstated claims to the proven failure", instructions)
                self.assertIn("no filtering quota", instructions)
                self.assertIn("Never waive a serious defect because it is rare or costly to fix", instructions)
                self.assertIn("one verdict per candidate in order", instructions)
                self.assertIn("Do not prescribe a fix", instructions)
                self.assertIn("trigger, location, decisive evidence and consequence", instructions)
                self.assertIn("failed premise or decisive counterevidence", instructions)
                self.assertIn("Include issue in every verdict, null except for duplicate", instructions)
                self.assertIn("existing open issue in the same scope", instructions)
                self.assertIn("group the evidence into one block and mark the remaining variants advisory", instructions)
                self.assertIn("Choose advisory for a valid nonblocking observation", instructions)
                self.assertIn("Choose reject for unsupported claims", instructions)

    def test_requesters_reconsider_a_loopback_run_previously_blocked_at_the_same_commit(self):
        revision = "reviewed-commit"
        history = [
            {"job": 94, "revision": revision, "speaker": "reviewer",
             "body": "[experiment] Start the server on loopback and connect with the client."},
            {"job": 95, "revision": revision, "speaker": "experimenter",
             "body": "[inconclusive] Local bind was denied before the client could connect."},
        ]
        for stage in ("design", "implement", "design_review", "code_review"):
            with self.subTest(stage=stage):
                context = {"task": {"experiments": True}, "turn": {"stage": stage, "revision": revision},
                           "thread": history, "build_slots": 1}
                instructions, serialized = prompt(context).rsplit("\n", 1)
                self.assertEqual(json.loads(serialized)["thread"], history)
                self.assertIn("run on the Zavod host", instructions)
                self.assertIn("prior results from the thread by turn and revision", instructions)
                self.assertIn("what new evidence the run can establish", instructions)
                self.assertIn("observe the pass condition on this host", instructions)
                self.assertIn("check an unknown prerequisite", instructions)
                self.assertIn("equivalent run was blocked", instructions)
                self.assertIn("repeat only if", instructions)
                self.assertIn("changed prerequisite", instructions)
                self.assertIn("revision change relevant to that failure", instructions)
                self.assertIn("method available here that can observe the pass condition", instructions)
                self.assertIn("omit the request", instructions)

    def test_experimenter_can_check_handler_behavior_in_process_when_loopback_is_blocked(self):
        turn = {"stage": "experiment", "revision": "reviewed-commit",
                "request": "Use the in-process client if this host still denies a loopback listener.",
                "pass_condition": "The handler returns status 404 for an unknown route."}
        context = {"task": {"experiments": True}, "turn": turn,
                   "thread": [{"job": 95, "revision": turn["revision"], "speaker": "experimenter",
                               "body": "[inconclusive] Loopback bind failed before the handler ran."}]}
        instructions, serialized = prompt(context).rsplit("\n", 1)
        self.assertEqual(json.loads(serialized)["turn"], turn)
        self.assertIn("check an unknown prerequisite", instructions)
        self.assertIn("alternative method when it can observe the requested behavior", instructions)
        self.assertIn("method, commands, observations, and limits", instructions)
        self.assertIn("pass when the observations meet the pass condition", instructions)
        self.assertIn("fail when they contradict it", instructions)
        self.assertIn("unmet prerequisite prevents that observation, choose inconclusive", instructions)
        self.assertIn("the assertion left untested", instructions)

    def test_requester_prompt_omits_experiment_instructions_when_disabled(self):
        for stage in ("design", "implement", "design_review", "code_review"):
            with self.subTest(stage=stage):
                instructions, _ = prompt({"task": {"experiments": False}, "turn": {"stage": stage},
                                          "clusters": []}).rsplit("\n", 1)
                self.assertIn("Scheduled experiments are disabled for this task", instructions)
                self.assertNotIn("request a focused experiment", instructions)
                self.assertNotIn("pass_condition", instructions)
                self.assertNotIn("followup_scenario", instructions)
                self.assertNotIn("YQL", instructions)

    def test_ydb_experiments_request_literal_queries_and_evaluate_only_recorded_results(self):
        context = {"task": {"experiments": True}, "clusters": []}
        for stage in ("implement", "code_review"):
            with self.subTest(stage=stage):
                instructions, _ = prompt({**context, "turn": {"stage": stage}}).rsplit("\n", 1)
                self.assertIn('{"deployment": "ydb", "min_hosts": 1, "labels": []}', instructions)
                self.assertIn("ydbd_slice", instructions)
                self.assertIn("pre-staged artifact for the pinned revision", instructions)
                self.assertIn("Supply only literal YQL in message", instructions)
                self.assertEqual("literal YQL in followup_scenario" in instructions, stage == "code_review")
                self.assertIn("never wipe the database", instructions)
                self.assertNotIn(".zavod/experiment", instructions)
        instructions, _ = prompt({**context, "turn": {"stage": "experiment"},
                                  "distributed_evidence": {"query": {"output": "1"}}}).rsplit("\n", 1)
        self.assertIn("solely from distributed_evidence", instructions)
        self.assertIn("Do not execute commands or run additional tests", instructions)
        self.assertIn("YDB data persists across runs", instructions)
        self.assertNotIn("cross-node", instructions)

    def test_local_build_policy_reaches_author_and_helper_prompts(self):
        instruction = "Do not build or run tests on the Zavod server."
        for stage in ("implement", "design", "help"):
            for allowed in (False, True):
                with self.subTest(stage=stage, allowed=allowed):
                    context = {"task": {"experiments": True} if stage != "help" else None,
                               "turn": {"stage": stage}, "allow_local_builds": allowed}
                    instructions, _ = prompt(context).rsplit("\n", 1)
                    self.assertEqual(instruction in instructions, not allowed)

    def test_build_host_restrictions_reach_every_role_and_distributed_evaluators(self):
        for stage in ("design", "implement", "design_review", "code_review", "sceptic", "help", "experiment"):
            context = {"turn": {"stage": stage}, "clusters": [],
                       "task": None if stage == "help" else {"experiments": stage == "experiment"}}
            cases = [context]
            if stage == "experiment":
                cases.append({**context, "distributed_evidence": {}})
            for case in cases:
                with self.subTest(stage=stage, distributed="distributed_evidence" in case):
                    instructions, _ = prompt(case).rsplit("\n", 1)
                    self.assertIn("Build hosts are shared servers for builds and tests only", instructions)
                    self.assertIn("Never deploy to build hosts, format disks, or modify the shared environment",
                                  instructions)
                    self.assertIn("Do not SSH directly to build or cluster hosts", instructions)
                    self.assertIn("Leave distributed deployments to Zavod", instructions)
                    self.assertIn("dedicated to that cluster and never shared with other users or clusters", instructions)


class AuthorChecksProtocol(unittest.TestCase):
    def test_only_implementation_submissions_report_checks(self):
        for stage in ("design", "code_review", "experiment", "help"):
            self.assertNotIn("author_checks", result_schema(stage)["properties"])
        schema = result_schema("implement", experiments=False, resolve_conflicts=True)
        self.assertIn("author_checks", schema["required"])
        item = schema["properties"]["author_checks"]["items"]
        self.assertEqual(set(item["required"]), {"check", "outcome", "detail"})
        self.assertFalse(item["additionalProperties"])
        result = dict(action="submit", message="Ready", input_options=[], resolved_conflicts=["feature"], review_files=[],
                      author_checks=[dict(check="Unit tests", outcome="failed", detail="One failure"),
                                     dict(check="Integration", outcome="blocked", detail="Missing library")])
        validate_result("implement", result, experiments=False, resolve_conflicts=True)
        with self.assertRaises(Invalid):
            validate_result("implement", dict(result, action="propose_design"), experiments=False, resolve_conflicts=True)

    def test_missing_review_hints_only_exclude_conventional_tests_and_support(self):
        for kind, paths in {
            "production": ["testing.py", "docs/test_plan.md", "tests/README.md", "contest/a", "shared/runner.cpp"],
            "test_support": ["conftest.py", "src/__mocks__/store.js", "test_harness/runner.cpp", "a/testdata/file"],
            "test": ["tests.py", "test_cli.py", "tests/abc", "unit/foo_ut.cpp", "store.spec.ts", "src/app.test.js", "a_test.go"],
        }.items():
            for path in paths:
                self.assertEqual(default_kind(path.encode()), kind, path)

    def test_review_files_are_private_bounded_implementation_hints(self):
        self.assertNotIn("review_files", result_schema("code_review")["properties"])
        result = dict(action="submit", message="Ready", input_options=[],
                      author_checks=[dict(check="Unit tests", outcome="passed", detail="")])
        entry = dict(path="tests/a.py", kind="test")
        validate_result("implement", dict(result, review_files=[entry]), experiments=False)
        for files in (None, {}, [entry] * 1001, [None], [dict(entry, extra=1)], [dict(entry, kind="ignore")],
                      *([dict(entry, path=path)] for path in ("", 1, "/abs", "a//b", "../b", "a\0b", "x" * 4097))):
            with self.subTest(files=files), self.assertRaises(Invalid):
                validate_result("implement", dict(result, review_files=files), experiments=False)
        with self.assertRaises(Invalid):
            validate_result("implement", dict(result, action="propose_design", author_checks=[], review_files=[entry]),
                            experiments=False)

    def test_report_requires_explicit_bounded_checks_and_reasons_for_gaps(self):
        result = dict(action="submit", message="Tests passed", input_options=[], review_files=[])
        check = dict(check="Unit tests", outcome="passed", detail="")
        with self.assertRaises(Invalid):
            validate_result("implement", result, experiments=False)
        for checks in (None, [], "passed", [check] * 7, [None], [{"check": "Unit tests"}],
                       [dict(check, extra=True)], [dict(check, outcome="unknown")], [dict(check, check=" ")],
                       [dict(check, outcome="blocked")], [dict(check, outcome="omitted", detail="  ")],
                       [dict(check, detail=False)], [dict(check, check="x" * 121)], [dict(check, detail="x" * 241)]):
            with self.subTest(checks=checks), self.assertRaises(Invalid):
                validate_result("implement", dict(result, author_checks=checks), experiments=False)


class ReviewProtocol(unittest.TestCase):
    def test_agent_cluster_requests_require_ydb_and_at_least_one_host(self):
        schema = result_schema("implement", clusters=True)["properties"]["cluster"]
        self.assertEqual(schema["properties"]["deployment"]["enum"], ["ydb"])
        self.assertIn("deployment", schema["required"])
        self.assertEqual(schema["properties"]["min_hosts"]["minimum"], 1)
        request = {"min_hosts": 1, "labels": [], "deployment": "ydb"}
        response = dict(action="experiment", message="SELECT 1;", pass_condition="one row", input_options=[],
                        author_checks=[], review_files=[])
        validate_result("implement", dict(response, cluster=request), clusters=True)
        validate_result("implement", dict(response, cluster=None), clusters=True)
        for cluster in ({"min_hosts": 2, "labels": []}, dict(request, deployment="podman"),
                        dict(request, deployment="bare-metal"), dict(request, min_hosts=0),
                        dict(request, min_hosts=True), dict(request, image="demo")):
            with self.subTest(cluster=cluster), self.assertRaises(Invalid):
                validate_result("implement", dict(response, cluster=cluster), clusters=True)

    def test_changes_requires_new_candidates_or_open_issue_ids(self):
        issues = [{"id": 7, "state": "open", "scope": "design"}, {"id": 8, "state": "resolved", "scope": "design"},
                  {"id": 9, "state": "open", "scope": "code"}]
        review = dict(action="changes", message="Review complete", input_options=[], pass_condition="",
                      open_issues=[], blocking_issues=[7], resolve_issues=[], dismiss_issues=[])
        validate_result("design_review", review, issues=issues)
        validate_result("design_review", dict(review, blocking_issues=[], open_issues=["New failure"]))
        for edits in ({"blocking_issues": []}, {"blocking_issues": [8]}, {"blocking_issues": [9]},
                      {"resolve_issues": [7]}, {"action": "approve"},
                      {"action": "experiment", "blocking_issues": [], "open_issues": ["Unscreened"], "pass_condition": "passes"}):
            with self.subTest(edits=edits), self.assertRaises(Invalid):
                validate_result("design_review", dict(review, **edits), issues=issues)

    def test_sceptic_must_decide_each_candidate_once_with_a_reason(self):
        first = dict(candidate=1, decision="block", issue=None, reason="Breaks empty input")
        second = dict(candidate=2, decision="reject", issue=None, reason="Outside the requested change")
        validate_result("sceptic", dict(action="assess", message="Done", verdicts=[first, second]),
                        candidates=["Empty input", "Unrelated cleanup"])
        for verdicts in ([first], [second, first], [first, first], [first, dict(second, reason=" ")],
                         [first, dict(second, decision="open")], [dict(first, issue=7), second],
                         [first, dict(second, decision="duplicate")]):
            with self.subTest(verdicts=verdicts), self.assertRaises(Invalid):
                validate_result("sceptic", dict(action="assess", message="Done", verdicts=verdicts),
                                candidates=["Empty input", "Unrelated cleanup"])

    def test_duplicates_must_link_to_an_open_issue_in_the_reviewed_scope(self):
        issues = [dict(id=1, scope="code", state="open"), dict(id=2, scope="code", state="resolved"),
                  dict(id=3, scope="design", state="open")]
        verdict = dict(candidate=1, decision="duplicate", issue=1, reason="Same failure on empty input")
        options = dict(issues=issues, candidates=["Missing token"], review_stage="code_review")
        result = dict(action="assess", message="Already reported", verdicts=[verdict])
        validate_result("sceptic", result, **options)
        for issue in (True, 2, 3, 4):
            with self.subTest(issue=issue), self.assertRaises(Invalid):
                validate_result("sceptic", dict(result, verdicts=[dict(verdict, issue=issue)]), **options)

    def test_mandatory_design_cannot_pause_for_input_or_unscheduled_experiments(self):
        for stage, actions in (("design", ["submit"]), ("design_review", ["approve", "changes"])):
            schema = result_schema(stage, redesign=True, clusters=True)
            self.assertEqual(schema["properties"]["action"]["enum"], actions)
            for field in ("input_options", "pass_condition", "cluster"):
                self.assertNotIn(field, schema["required"])


class ExperimentProtocol(unittest.TestCase):
    def test_disabled_tasks_reject_agent_experiment_responses(self):
        for stage, response in (
            ("implement", {"action": "experiment", "message": "Run checks", "pass_condition": "They pass",
                           "input_options": [], "author_checks": [], "review_files": []}),
            ("code_review", {"action": "approve", "message": "Approved", "followup_scenario": "Run checks",
                             "pass_condition": "They pass", "open_issues": [], "resolve_issues": [],
                             "dismiss_issues": [], "blocking_issues": [], "input_options": []}),
        ):
            with self.subTest(stage=stage):
                validate_result(stage, response)
                with self.assertRaises(Invalid):
                    validate_result(stage, response, experiments=False)


class InputProtocol(unittest.TestCase):
    def test_suggested_answers_are_required_only_for_input_requests(self):
        response = {"action": "input", "message": "Which interface should we support?", "author_checks": [], "review_files": []}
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


class ModelAttribution(unittest.TestCase):
    def test_preserves_reported_custom_effort_case_and_escapes(self):
        startup = (
            rb'2026-01-01T10:00:00Z INFO codex.exec{}: codex_exec: Codex initialized with event: '
            rb'SessionConfiguredEvent { thread_name: None, model: "custom-model", '
            rb'model_provider_id: "fixture", service_tier: None, cwd: "/fixture", '
            rb'reasoning_effort: Some(Custom("Deep \"Re\u{301}view\" \\custom")), rollout_path: None }'
        )
        self.assertEqual(reported_model_settings(BytesIO(startup)), {
            "effective_model": "custom-model", "effective_reasoning_effort": 'Deep "Re\u0301view" \\custom',
            "effective_fast_mode": False,
        })


class Harness(unittest.TestCase):
    def setUp(self):
        overview = patch.object(Repository, "query_overview_pulls", fixture_overview_pulls)
        overview.start()
        self.addCleanup(overview.stop)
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

    def test_task_diff_uses_only_the_recorded_commits(self):
        task = self.cmd("draft", title="Review changes", revision="main")
        with self.assertRaises(Invalid):
            self.cmd("task-diff", task=task["id"], base=None, revision="main")
        task = self.cmd("submit", task=task["id"])
        git(self.repo, "switch", task["branch"])
        feature = self.repo / "feature"
        feature.write_bytes(b"review this\xff\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Submitted change")
        revision = git(self.repo, "rev-parse", "HEAD")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)

        feature.write_text("later commit\n")
        git(self.repo, "commit", "-qam", "Branch moved")
        feature.write_text("unsaved work\n")
        git(self.repo, "config", "diff.external", "false")
        git(self.repo, "config", "diff.noprefix", "true")
        request = dict(task=task["id"], base=task["base"], revision=revision)
        version = self.service.version("tasks")
        result = self.cmd("task-diff", **request)
        self.assertIn("diff --git a/feature b/feature", result["diff"])
        self.assertIn(".." + git(self.repo, "rev-parse", f"{revision}:feature"), result["diff"])
        self.assertIn("+review this\ufffd\n", result["diff"])
        self.assertNotIn("later commit", result["diff"])
        self.assertNotIn("unsaved work", result["diff"])
        self.assertFalse(result["truncated"])
        self.assertEqual(self.service.version("tasks"), version)
        with patch("zavod.service.TASK_DIFF_LIMIT", 10):
            self.assertEqual(self.cmd("task-diff", **request), {"diff": "diff --git", "truncated": True})
        for field in ("base", "revision"):
            with self.assertRaises(Invalid):
                self.cmd("task-diff", **{**request, field: "HEAD"})
        self.cmd("remove-repo", repo=str(self.repo))
        with self.assertRaises(Invalid):
            self.cmd("task-diff", **request)

    def test_diff_context_reads_only_the_displayed_revision_after_a_rename(self):
        source = b"x" * 1024 + b"\r\n".join([b"line %d" % number for number in range(1, 50)] + [b"", b"last\xff"])
        (self.repo / "before").write_bytes(source)
        git(self.repo, "add", "before")
        git(self.repo, "commit", "-qm", "Base")
        task = self.submit("Read context")
        git(self.repo, "switch", task["branch"])
        name = "after\tname"
        git(self.repo, "mv", "before", name)
        (self.repo / name).write_bytes(source.replace(b"line 25", b"inserted\r\nchanged"))
        git(self.repo, "commit", "-qam", "Rename and edit")
        revision = git(self.repo, "rev-parse", "HEAD")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)
        request = dict(task=task["id"], base=task["base"], revision=revision)
        blob = git(self.repo, "rev-parse", f"{revision}:{name}")
        preview = self.cmd("task-diff", structured=True, **request)
        self.assertEqual(preview["line_counts"], {blob: 52})
        self.assertNotIn("line 48", preview["files"][0]["diff"])
        with patch("zavod.service.review_line_counts", side_effect=Invalid("Git timed out")), self.assertLogs("zavod.service"):
            self.assertEqual(self.cmd("task-diff", structured=True, **request)["files"], preview["files"])

        (self.repo / name).write_text("later change")
        git(self.repo, "commit", "-qam", "Branch moved")
        (self.repo / name).write_text("unsaved work")
        context = dict(blob=blob, start=49, count=4)
        self.assertEqual(self.cmd("task-diff", context=context, **request),
                         {"lines": ["line 48", "line 49", "", "last\ufffd"]})
        with patch("zavod.service.TASK_DIFF_LIMIT", 512):
            with self.assertRaises(Invalid):
                self.cmd("task-diff", context=dict(blob=blob, start=1, count=1), **request)
            self.assertEqual(self.cmd("task-diff", context=dict(blob=blob, start=2, count=1), **request),
                             {"lines": ["line 2"]})
        for invalid in [dict(blob=git(self.repo, "rev-parse", f"HEAD:{name}")),
                        dict(start=0), dict(start=53), dict(count=31), dict(count=True)]:
            with self.assertRaises(Invalid):
                self.cmd("task-diff", context={**context, **invalid}, **request)
        with self.assertRaises(Invalid):
            self.cmd("task-diff", context=context, **{**request, "revision": "HEAD"})

    def test_structured_diff_uses_git_paths_full_totals_and_private_submission_order(self):
        for name in ("before", "removed", "mode"):
            (self.repo / name).write_text(name + "\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "Base")
        task = self.submit("Review")
        git(self.repo, "switch", task["branch"])
        unusual = "new \tname\n.py"
        git(self.repo, "mv", "before", unusual)
        git(self.repo, "rm", "removed")
        for path in ("a.py", "test_api.py", "tests/example", "shared", "runner"):
            (self.repo / path).parent.mkdir(exist_ok=True)
            (self.repo / path).write_text("one\ntwo\n")
        (self.repo / "blob").write_bytes(b"\0binary")
        git(self.repo, "add", ".")
        git(self.repo, "update-index", "--chmod=+x", "mode")
        git(self.repo, "commit", "-qm", "Review changes")
        revision = git(self.repo, "rev-parse", "HEAD")
        request = dict(task=task["id"], base=task["base"], revision=revision, structured=True)
        with self.store.db:
            author = self.store.claim(1)
            self.store.finish(author, dict(action="input", message="Choose", input_options=["A", "B"]), revision)
        checkpoint = self.cmd("task-diff", **request)
        self.assertEqual(checkpoint["totals"]["production"], dict(files=7, added=6, removed=1))
        self.cmd("reply", task=task["id"], message="A")
        annotations = [dict(path=path, kind=kind) for path, kind in [
            ("removed", "test"), ("runner", "test_support"), ("shared", "production"),
            ("unknown-private", "test"), ("shared", "test"), (unusual, "test"), ("test_api.py", "production")]]
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready", review_files=annotations,
                              author_checks=[dict(check="Check", outcome="passed", detail="")]), revision)
            reviewer = self.store.claim(1)
            context = self.store.context(reviewer)
        for payload in (self.cmd("show", task=task["id"]), context, self.store.chat(task["id"]), self.cmd("jobs")):
            self.assertNotIn("review_files", json.dumps(payload))
            self.assertNotIn("unknown-private", json.dumps(payload))
        result = self.cmd("task-diff", **request)
        self.assertNotIn("unknown-private", json.dumps(result))
        self.assertEqual(result["totals"], dict(all=dict(files=9, added=10, removed=1),
                                               production=dict(files=5, added=6, removed=0)))
        self.assertFalse(result["truncated"])
        expected = ["shared", "test_api.py", "a.py", "blob", "mode", "removed", "runner", "before", "tests/example"]
        for file, path in zip(result["files"], expected, strict=True):
            self.assertIn("a/" + path, file["diff"].splitlines()[0])
        self.assertEqual([file["kind"] for file in result["files"]], ["production"] * 5 + [
            "test", "test_support", "test", "test"])
        with patch("zavod.service.TASK_DIFF_LIMIT", 40):
            short = self.cmd("task-diff", **request)
        self.assertEqual(short["totals"], result["totals"])
        self.assertEqual(short["files"], [dict(kind="production", diff=result["files"][0]["diff"][:40], clipped=True)])
        self.assertTrue(short["truncated"])

        # A later submission can correct the reading order without creating a commit.
        self.cmd("issue", task=task["id"], message="Recheck the file list")
        with self.store.db:
            self.store.finish(reviewer, dict(action="approve", message="Checked"), revision)
            self.store.finish(self.store.claim(1), dict(action="submit", message="No change", review_files=[]), revision)
        self.assertEqual(self.cmd("task-diff", **request), checkpoint)

    def test_unmatched_diff_sections_keep_original_patch_and_full_totals(self):
        (self.repo / "file").write_text("old\n")
        (self.repo / "test_api.py").write_text("before\n")
        git(self.repo, "add", "file", "test_api.py")
        git(self.repo, "commit", "-qm", "Base")
        task = self.submit("Type change")
        (self.repo / "file").unlink()
        (self.repo / "file").symlink_to("target")
        (self.repo / "test_api.py").write_text("after\nmore\n")
        git(self.repo, "commit", "-qam", "Replace file with symlink")
        revision = git(self.repo, "rev-parse", "HEAD")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)
        request = dict(task=task["id"], base=task["base"], revision=revision)
        totals = dict(all=dict(files=2, added=3, removed=2), production=dict(files=1, added=1, removed=1))
        original = self.cmd("task-diff", **request)
        self.assertEqual(original["diff"].count("diff --git "), 3)
        blob = git(self.repo, "rev-parse", f"{revision}:test_api.py")
        self.assertEqual(self.cmd("task-diff", structured=True, **request),
                         dict(original, unclassified=True, totals=totals, line_counts={blob: 2}))
        with patch("zavod.service.TASK_DIFF_LIMIT", 40):
            self.assertEqual(self.cmd("task-diff", structured=True, **request),
                             dict(diff=original["diff"][:40], truncated=True, unclassified=True, totals=totals))

    def test_task_diff_keeps_non_utf8_review_paths_distinct(self):
        task = self.submit("Review filenames")
        # Build the tree directly so the host filesystem need not support these names.
        blob = git(self.repo, "hash-object", "-w", "--stdin", input_text="content\n")
        names = [r'"file\376"', r'"file\377"', r'"file\\xfe"', "file\ufffd"]
        tree = git(self.repo, "mktree", input_text="".join(f"100644 blob {blob}\t{name}\n" for name in names))
        revision = git(self.repo, "commit-tree", tree, "-p", task["base"], "-m", "Add files")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)

        diff = self.cmd("task-diff", task=task["id"], base=task["base"], revision=revision)["diff"]
        paths = [line[4:] for line in diff.split("\n") if line.startswith("+++ ")]
        self.assertCountEqual(paths, [r"b/file\xfe", r"b/file\xff", r'"b/file\\xfe"', "b/file\ufffd"])
        result = self.cmd("task-diff", task=task["id"], base=task["base"], revision=revision, structured=True)
        self.assertEqual(len(result["files"]), 4)
        self.assertEqual("".join(file["diff"] for file in result["files"]), diff)

    def test_review_line_records_the_selected_side_and_rejects_an_outdated_comparison(self):
        task = self.submit("Review a line")
        task_id = task["id"]
        revision = "b" * 40
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)
            review = self.store.claim(1)
        request = dict(task=task_id, base=task["base"], revision=revision, path="old file", line=9,
                       side="base", action="issue", message="Preserve the fallback")
        result = self.cmd("review-line", **request)
        issue, = self.store.issues(task_id)
        self.assertEqual((issue["id"], issue["opener"], issue["state"]), (result["issue"], "user", "open"))
        self.assertIn(f"old file:9 (base {task['base']}", issue["body"])
        self.assertIn("Preserve the fallback", issue["body"])
        self.assertEqual(self.store.chat(task_id)[-1]["revision"], revision)
        with self.store.db:
            self.store.finish(review, dict(action="approve", message="Reviewed"), revision)
            author = self.store.claim(1)
        helper = self.cmd("review-line", **{**request, "action": "helper", "side": "revision",
                                           "path": "new file", "message": "Why?"})
        self.assertEqual(helper["revision"], revision)
        self.assertEqual(helper["request"], f"new file:9 (revision {revision})\nWhy?")
        self.assertEqual(self.store.chat(task_id)[-1]["body"], helper["request"])
        with self.store.db:
            self.store.finish(author, dict(action="submit", message="Updated"), "c" * 40)
        before = self.cmd("show", task=task_id), self.store.chat(task_id)
        for action in ("issue", "helper"):
            for changes in ({}, {"revision": "c" * 40, "base": "d" * 40}):
                with self.assertRaises(Invalid):
                    self.cmd("review-line", **{**request, **changes, "action": action})
        self.assertEqual((self.cmd("show", task=task_id), self.store.chat(task_id)), before)
        with self.store.db:
            queued = self.store.claim(1)
            self.assertEqual(queued["id"], helper["id"])
            self.store.finish(queued, dict(action="reply", message="Explained"), queued["revision"])
        self.assertEqual(self.store.chat(task_id)[-1]["revision"], revision)
        self.assertEqual(self.store.task(task_id)["revision"], "c" * 40)

    def test_chat_routes_to_helper_or_the_displayed_questions_but_never_both(self):
        task = self.submit("Route discussion")["id"]
        self.cmd("reply", task=task, message="Explain this task", waiting=[])
        author, helper = self.store.turns(task=task)
        self.assertEqual((helper["stage"], helper["request"]), ("help", "Explain this task"))
        with self.store.db:
            question = self.store.claim(1)
            self.store.finish(question, dict(action="input", message="Which?", input_options=["A", "B"]),
                              question["revision"])
        self.assertEqual(question["id"], author["id"])
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task, message="Another helper request", waiting=[])
        waiting = [dict(id=author["id"], attempts=1)]
        self.cmd("reply", task=task, message="A", waiting=waiting)
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task, message="A", waiting=waiting)
        self.assertEqual([(turn["stage"], turn["status"]) for turn in self.store.turns(task=task)],
                         [("implement", "queued"), ("help", "queued")])
        self.assertEqual([msg["body"] for msg in self.store.chat(task) if msg["speaker"] == "user"],
                         ["Explain this task", "A"])

    def test_review_pr_comments_active_external_pull_and_paginated_feedback(self):
        (self.repo / "file").write_text("before\n")
        git(self.repo, "add", "file")
        git(self.repo, "commit", "-qm", "Base")
        task = self.submit("External PR")
        (self.repo / "file").write_text("after\nnext\n")
        git(self.repo, "commit", "-qam", "Changes")
        revision = git(self.repo, "rev-parse", "HEAD")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)
        target = dict(task=task["id"], base=task["base"], revision=revision)
        self.assertNotIn("hosted", self.cmd("task-diff", **target, structured=True))
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=7, head=task["branch"], title="External", state="OPEN", base="main",
                    revision=revision, base_revision=task["base"], source=dict(databaseId=1), author=None)
        unrelated = [dict(pull, number=8, state="CLOSED"), dict(pull, number=9, state="MERGED"),
                     dict(pull, number=10, source=dict(databaseId=2)), dict(pull, number=11, revision=task["base"])]
        pulls = unrelated.copy()
        url = "https://github.com/team/project/pull/7#discussion_r1"
        inline = dict(id=1, node_id="C1", author="ana", html_url=url, body="Check this", path="file", position=3,
                      commit_id=revision, side="RIGHT", start_side="RIGHT", start_line=1, line=2)
        reply = dict(inline, id=2, node_id="C2", body="Reply", side="LEFT", start_line=None, line=1)
        outdated = dict(inline, id=3, node_id="C3", position=None, line=None, original_line=4, original_start_line=3)
        file_note = dict(inline, id=4, node_id="C4", line=None, subject_type="file")
        pages = {
            "pulls/7/reviews": [[dict(id=1, node_id="R1", body="Verdict", html_url=url, submitted_at="today",
                                      state="COMMENTED"),
                                 dict(id=2, body="Private", state="PENDING")]],
            "pulls/7/comments": [[inline, reply], [reply, outdated, file_note, dict(inline, id=5, body=" "),
                                                   dict(inline, id=6, pull_request_review_id=2)]],
            "issues/7/comments": [[dict(id=1, node_id="I1", author=None, html_url=url, body="Conversation")]],
        }
        run = subprocess.run
        reads = []
        latest = pull
        feedback_nodes = [dict(repository=dict(databaseId=1)) for _ in range(6)]

        def github(command, **options):
            if command[0] != "gh":
                return run(command, **options)
            self.assertFalse(self.service.changed._is_owned())
            self.assertEqual(command[:4], ["gh", "api", "--hostname", "github.com"])
            self.assertGreater(options["timeout"], 0)
            endpoint = command[4]
            if endpoint == "graphql" and "ZavodFeedbackRepositories" in " ".join(command):
                self.assertEqual(reads, list(pages))
                self.assertIn('nodes(ids: ["R1", "C1", "C2", "C3", "C4", "I1"])', " ".join(command))
                self.assertIn("... on RepositoryNode { repository { databaseId } }", " ".join(command))
                output = json.dumps(dict(data=dict(nodes=feedback_nodes)))
            elif endpoint == "graphql":
                if "pullRequest(number: 7)" in " ".join(command):
                    self.assertEqual(reads, list(pages))
                    node = dict(databaseId=1, pr0=latest)
                else:
                    self.assertIn(f'headRefName: "{task["branch"]}"', " ".join(command))
                    node = dict(databaseId=1, pr0=dict(nodes=pulls, pageInfo=dict(hasNextPage=False)))
                output = json.dumps(dict(data=dict(node=node)))
            elif endpoint == "repos/team/project":
                output = json.dumps(dict(id=1, node_id="R_project", base="main"))
            else:
                self.assertIn("--paginate", command)
                self.assertIn("--include", command)
                self.assertNotIn("--method", command)
                self.assertIn("node_id", command[-1])
                key = endpoint.removeprefix("repos/team/project/").removesuffix("?per_page=100")
                reads.append(key)
                output = "".join("HTTP/2 200 OK\n\n" + "".join(json.dumps(item) + "\n" for item in page)
                                 for page in pages[key])
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

        with (patch.object(Repository, "query_overview_pulls", QUERY_OVERVIEW_PULLS),
              patch("zavod.repositories.subprocess.run", side_effect=github)):
            preview = self.cmd("task-diff", **target, structured=True)
            self.assertTrue(preview["hosted"])
            self.assertEqual(self.cmd("review-pr-comments", **target), {"pulls": []})
            self.assertFalse(reads)
            pulls.append(pull)
            result = self.cmd("review-pr-comments", **target)
            # The selected PR is unchanged, but the old repository name now
            # resolves to another repository with its own issue or PR #7.
            for index in (0, 3, 5):
                with self.subTest(replaced=index):
                    reads.clear()
                    feedback_nodes[index] = dict(repository=dict(databaseId=2))
                    with self.assertRaises(Invalid):
                        self.cmd("review-pr-comments", **target, pull=result["pull"])
                    self.assertEqual(reads, list(pages))
                    feedback_nodes[index] = dict(repository=dict(databaseId=1))
            for change in (dict(state="CLOSED"), dict(state="MERGED"), dict(revision="c" * 40),
                           dict(source=dict(databaseId=2)), dict(head="other"), dict(base_revision="d" * 40)):
                with self.subTest(change=change):
                    reads.clear()
                    latest = dict(pull, **change)
                    with self.assertRaises(Invalid):
                        self.cmd("review-pr-comments", **target, pull=result["pull"])
                    self.assertEqual(reads, list(pages))
            reads.clear()
            latest = None
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **target)
            self.assertEqual(reads, list(pages))
            latest = pull
            reads.clear()
            self.assertEqual(self.cmd("review-pr-comments", **target), result)
        self.assertEqual(reads, list(pages))
        self.assertEqual(result["pull"]["number"], 7)
        review, right, left, old, file, conversation = result["comments"]
        self.assertEqual(right["blob"], git(self.repo, "rev-parse", revision + ":file"))
        self.assertEqual(preview["line_counts"], {right["blob"]: 2})
        self.assertEqual(left["blob"], git(self.repo, "rev-parse", task["base"] + ":file"))
        self.assertEqual((right["line"], right["end_line"]), (1, 2))
        self.assertNotIn("blob", old)
        self.assertIn("file:3–4 RIGHT", old["source"]["label"])
        self.assertNotIn("blob", file)
        self.assertEqual([conversation["message"], review["message"]], ["Conversation", "Verdict"])
        self.assertEqual(len({item["source"]["key"] for item in result["comments"]}), 6)
        self.assertEqual(right["source"]["key"], "github.com/1/7/inline/1")
        self.assertFalse(self.store.issues(task["id"]))

    def test_review_pr_comments_require_a_verified_repository_in_every_batch(self):
        repository = Repository(self.repo)
        ids = [f"C{index}" for index in range(101)]
        verified = dict(repository=dict(databaseId=1))
        first = json.dumps(dict(data=dict(nodes=[verified] * 100)))
        for tail in ([], [None], [dict(repository=dict(databaseId=2))]):
            last = json.dumps(dict(data=dict(nodes=tail)))
            with self.subTest(tail=tail), patch.object(repository, "github_api", side_effect=[first, last]) as read:
                with self.assertRaises(Invalid):
                    repository.check_feedback_repository(1, ids)
                self.assertIn('nodes(ids: ["C100"])', read.call_args.args[-1])

    def test_review_pr_comments_keep_external_pull_after_pre_delivery_rework(self):
        task_id = self.cmd("draft", title="External review", human_code_review=True)["id"]
        task = self.cmd("submit", task=task_id)
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        previous = "a" * 40
        current = "b" * 40
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), previous)
        pending = self.store.turns(task=task_id)[-1]
        self.cmd("review-code", task=task_id, base=task["base"], revision=previous, job=pending["id"],
                 decision="changes", message="Revise")
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Revised"), current)
        self.close_store()
        self.open_store()
        pending = self.store.turns(task=task_id)[-1]
        pull = dict(number=7, head=task["branch"], base_id=1, source_id=1, revision=previous, title="External")
        comment = dict(id=1, node_id="I1", body="Feedback",
                       html_url="https://github.com/team/project/pull/7#issuecomment-1")
        verified = dict(data=dict(nodes=[dict(repository=dict(databaseId=1))]))
        with (patch.object(Repository, "repository_details", return_value=dict(id=1, base="main")),
              patch.object(Repository, "open_pulls", return_value=[pull]),
              patch.object(Repository, "github_api", return_value=json.dumps(verified)),
              patch.object(Repository, "github", side_effect=["", "", json.dumps(comment)])):
            result = self.cmd("review-pr-comments", task=task_id, base=task["base"], revision=current, job=pending["id"])
        self.assertEqual(result["pull"]["revision"], previous)
        self.assertEqual(result["comments"][0]["message"], "Feedback")
        self.assertEqual(self.store.delivered_tasks(str(self.repo), include_publications=True), [])

    def test_review_pr_comments_fork_selection_and_previous_publications(self):
        task = self.submit("Publish")
        target = self.review_delivery(task["id"])
        path = str(self.repo)
        delivery = self.store.delivered_task(task["id"], path, target["revision"])
        _, details, _ = self.configure_fork_remotes()
        squash = "b" * 40
        head = "zavod-upstream/1/alternate"
        pin = dict(host="github.com", repository_id=1, number=6, revision=squash, base="stable")
        with self.store.db:
            self.store.set_publication_branch(delivery, "alternate", target="original", head=head)
            self.store.remember_pr_commit(delivery, squash)
            self.store.remember_pull(delivery, pin)
            self.store.set_pr_target(path, 1, "github.com/2")
        self.cmd("review-code", **target, decision="changes", message="Revise")
        current = self.review_delivery(task["id"])
        pull = dict(number=7, head=head, base_id=1, source_id=2, revision=squash, title="Squashed")
        pulls = [pull, dict(pull, number=6, head="old-name"), dict(pull, number=8, revision=target["revision"]),
                 dict(pull, number=9, source_id=3), dict(pull, number=10, base_id=2),
                 dict(pull, number=11, head=task["branch"], revision=current["revision"]),
                 dict(pull, number=12, head=task["branch"], revision=target["revision"]),
                 dict(pull, number=13, head=task["branch"], revision=target["revision"], source_id=3),
                 dict(pull, number=14, head=task["branch"], revision=task["base"])]
        reads = []

        def github(repository, endpoint="", *args, project=None, **options):
            if not endpoint:
                return json.dumps(details[(project or repository.project).casefold()])
            reads.append((repository.project.casefold(), endpoint))
            return ""

        with (patch.object(Repository, "github", autospec=True, side_effect=github),
              patch.object(Repository, "open_pulls", return_value=pulls)):
            choices = self.cmd("review-pr-comments", **current)["pulls"]
            self.assertEqual([choice["number"] for choice in choices], [7, 6, 8, 11, 12])
            self.assertFalse(reads)
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **current, pull=dict(choices[0], repository_id=2))
            self.assertEqual(self.cmd("review-pr-comments", **current, pull=choices[1])["comments"], [])
            self.assertEqual(len(reads), 3)
            self.assertTrue(all(project == "github.com/team/project" and "/6/" in endpoint
                                for project, endpoint in reads))
            self.assertEqual(self.cmd("review-pr-comments", **current, pull=choices[-1])["pull"]["number"], 12)
            with self.store.db:
                self.store.set_pr_target(path, None, "github.com/2")
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **current, pull=choices[1])
            pulls[:] = [dict(pull, base_id=2, head=task["branch"], revision=current["revision"])]
            self.assertEqual(self.cmd("review-pr-comments", **current)["pull"]["repository_id"], 2)
            self.assertEqual(reads[-1][0], "github.com/team/fork")

            # An external Fork PR can reuse the prefixed ref published for Original.
            external = dict(pull, base_id=2, number=10)
            pulls[:] = [external, dict(external, number=6, head="unrelated"), dict(external, number=15, source_id=3),
                        dict(external, number=16, revision=task["base"]), pull]
            result = self.cmd("review-pr-comments", **current)
            self.assertEqual((result["pull"]["repository_id"], result["pull"]["number"]), (2, 10))
            self.assertTrue(all(project == "github.com/team/fork" and "/10/" in endpoint
                                for project, endpoint in reads[-3:]))

            previous = dict(host="github.com", repository_id=1, source_id=2, head=head, revision=squash)
            recovered = dict(previous, host=None, source_id=None, head="zavod-upstream/1/" + task["branch"])
            other_fork = dict(previous, source_id=3, head="zavod-upstream/1/other")
            with self.store.db:
                delivery = self.store.delivered_task(task["id"], path, current["revision"])
                self.store.set_publication_branch(delivery, "replacement", target="original",
                                                  head="zavod-upstream/1/replacement",
                                                  previous_publications=[previous, recovered, other_fork])
            self.close_store()
            self.open_store()
            pulls.extend([dict(external, number=17, head=recovered["head"]),
                          dict(external, number=18, head=other_fork["head"]),
                          dict(external, number=19, revision=current["revision"])])
            choices = self.cmd("review-pr-comments", **current)["pulls"]
            self.assertEqual([choice["number"] for choice in choices], [10, 17])
            self.assertEqual(self.cmd("review-pr-comments", **current, pull=result["pull"]), result)

    def test_review_pr_comments_original_from_alternate_fork_branch(self):
        task = self.submit("Publish from alternate fork ref")
        target = self.review_delivery(task["id"])
        path = str(self.repo)
        delivery = self.store.delivered_task(task["id"], path, target["revision"])
        _, details, _ = self.configure_fork_remotes()
        alternate = task["branch"] + "-2"
        pin = dict(host="github.com", repository_id=2, number=6, revision=target["revision"], base="fork-main")
        with self.store.db:
            self.store.set_publication_branch(delivery, alternate, target="fork", head=alternate)
            self.store.remember_pull(delivery, pin)
            self.store.set_pr_target(path, 1, "github.com/2")
        pull = dict(number=7, head=alternate, base_id=1, source_id=2, revision=target["revision"], title="External")
        pulls = [pull, dict(pull, number=6, head="unrelated"), dict(pull, number=8, source_id=3),
                 dict(pull, number=9, revision=task["base"]), dict(pull, number=10, base_id=2)]
        comment = dict(id=1, node_id="I1", body="From Original", html_url="https://github.com/team/project/pull/7")

        def github(repository, endpoint="", *args, project=None, **options):
            if not endpoint:
                return json.dumps(details[(project or repository.project).casefold()])
            self.assertEqual(repository.project.casefold(), "github.com/team/project")
            return json.dumps(comment) if endpoint.startswith("/issues/7/comments") else ""

        verified = dict(data=dict(nodes=[dict(repository=dict(databaseId=1))]))
        with (patch.object(Repository, "github", autospec=True, side_effect=github),
              patch.object(Repository, "github_api", return_value=json.dumps(verified)),
              patch.object(Repository, "open_pulls", return_value=pulls)):
            result = self.cmd("review-pr-comments", **target)
            self.assertEqual(result["comments"][0]["source"]["key"], "github.com/1/7/conversation/1")
            replacement = task["branch"] + "-3"
            previous = dict(host="github.com", repository_id=2, source_id=2, head=alternate, revision=target["revision"])
            recovered = dict(previous, host=None, repository_id=None, source_id=None, head=alternate + "-old")
            with self.store.db:
                self.store.set_publication_branch(delivery, replacement, target="fork", head=replacement,
                                                  previous_publications=[previous, recovered])
            self.close_store()
            self.open_store()
            pulls.append(dict(pull, number=11, head=recovered["head"]))
            choices = self.cmd("review-pr-comments", **target)["pulls"]
            self.assertEqual([choice["number"] for choice in choices], [7, 11])
            self.assertEqual(self.cmd("review-pr-comments", **target, pull=result["pull"]), result)

    def test_review_pr_comments_after_original_collision_and_reset_to_named_fork(self):
        task = self.submit("Publish before reset")
        target = self.review_delivery(task["id"])
        remotes, details, _ = self.configure_fork_remotes("fork")
        fork, original = "github.com/team/fork", "github.com/team/project"
        mirror = "github.com/unrelated/project"
        git(self.repo, "remote", "add", "mirror", f"https://{mirror}.git")
        details[mirror] = dict(id=3, base="main", owner="unrelated")
        occupied = "zavod-upstream/1/" + task["branch"]
        alternate = occupied + "-2"
        git(remotes["fork"], "update-ref", "refs/heads/" + occupied, task["base"])
        reads = []
        comment = dict(id=1, node_id="I1", body="Feedback", html_url="https://github.com/team/fork/pull/10")

        def github(repository, endpoint="", *args, project=None, **options):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            if endpoint.startswith("/pulls?") or "state=closed" in args:
                return ""
            if endpoint == "/pulls":
                self.assertEqual(project, original)
                self.assertIn("POST", args)
                self.assertIn(f"head=team:{alternate}", args)
                return "6"
            self.assertEqual(project, fork)
            reads.append(endpoint)
            return json.dumps(comment) if endpoint.startswith("/issues/10/comments") else ""

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            created = self.cmd("create-pr", repo="source", task=task["id"], revision=target["revision"],
                               source_project=fork, project=original, base="stable")
            self.assertEqual(created, {"number": 6, "branch": alternate})
            revision = git(remotes["fork"], "rev-parse", alternate)
            self.assertEqual(revision, target["revision"])
            git(self.repo, "remote", "remove", "canonical")
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **target)
            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            self.close_store()
            self.open_store()
            self.assertEqual(self.store.pr_target(str(self.repo)), (None, "github.com/2"))
            delivery = self.store.delivered_task(task["id"], str(self.repo), revision)
            self.assertEqual([(pin["repository_id"], pin["number"]) for pin in delivery["pull_pins"]], [(1, 6)])

            # Original #6 closed. Fork #10 reuses its head, while Fork #6 is unrelated.
            external = dict(number=10, head=alternate, base_id=2, source_id=2, revision=revision, title="External")
            pulls = [external, dict(external, number=6, head="unrelated")]
            verified = dict(data=dict(nodes=[dict(repository=dict(databaseId=2))]))
            with (patch.object(Repository, "query_overview_pulls", autospec=True,
                               side_effect=fixture_overview_pulls) as query,
                  patch.object(Repository, "open_pulls", return_value=pulls),
                  patch.object(Repository, "github_api", return_value=json.dumps(verified))):
                result = self.cmd("review-pr-comments", **target)
                repository, heads, numbers, _ = query.call_args_list[0].args
                self.assertEqual((repository.remote, repository.source_details["id"]), ("fork", 2))
                self.assertIn(alternate, heads)
                self.assertEqual(numbers, [])
                self.assertEqual(result["pull"]["number"], 10)
                self.assertEqual(result["comments"][0]["source"]["key"], "github.com/2/10/conversation/1")
                self.assertEqual(reads, ["/pulls/10/reviews?per_page=100", "/pulls/10/comments?per_page=100",
                                         "/issues/10/comments?per_page=100"])

    def test_review_pr_comments_query_and_accept_only_verified_heads_and_pins(self):
        _, details, _ = self.configure_fork_remotes()
        prefix = "zavod-upstream/1/"
        original_pin = dict(host="github.com", repository_id=1, number=6, revision="original-pin")
        fork_pin = dict(original_pin, repository_id=2, number=7, revision="fork-pin")
        retired = dict(host="github.com", source_id=2, repository_id=1, head=prefix + "old", revision="previous")
        task = dict(branch="task", revision="current", rework_revisions=["previous"], pr_commits={"squash": "previous"},
                    publication_branches=dict(fork="fork-alt", original="original-alt"), legacy_publication_branch="legacy",
                    conflict_pull=None, pull_pins=[original_pin, fork_pin,
                                                  dict(original_pin, host="other.com", number=8, revision="foreign"),
                                                  dict(original_pin, repository_id=3, number=9, revision="other")],
                    retired_publications=[
                        retired, dict(retired, host=None, source_id=None, head=prefix + "recovered"),
                        dict(retired, repository_id=2, head="old-fork"),
                        dict(retired, source_id=1, head="direct"),
                        dict(retired, source_id=1, head="direct", revision=None),
                        dict(retired, repository_id=2, head="direct", revision="current"),
                        dict(retired, repository_id=2, head="unversioned", revision="unrelated"),
                        dict(retired, source_id=1, head="unversioned", revision=None),
                        dict(retired, source_id=None, repository_id=None, legacy_original=True, head="old-direct"),
                        dict(retired, source_id=3, head=prefix + "other-fork"),
                        dict(retired, host="other.com", head=prefix + "foreign"),
                        dict(retired, repository_id=3, head=prefix + "wrong-destination"),
                        dict(retired, source_id=None, head="zavod-upstream/3/wrong-original"),
                        dict(retired, source_id=3, repository_id=None, head="wrong-source"),
                        dict(retired, revision="unrelated", head=prefix + "unrelated"),
                    ])

        def metadata(*, project, **options):
            return details[project.casefold()]

        for mode in ("original", "fork", "reset", "unknown-original"):
            with self.subTest(mode=mode):
                if mode == "reset":
                    git(self.repo, "remote", "remove", "canonical")
                if mode == "unknown-original":
                    details["github.com/team/fork"].pop("source")
                repository = Repository(self.repo)
                upstream = 1 if mode == "original" else None
                with patch.object(repository, "repository_details", side_effect=metadata):
                    repository.configure_destination(upstream, "github.com/2")
                destination = upstream or 2
                pin, counterpart = (original_pin, fork_pin) if upstream else (fork_pin, original_pin)

                def pull(number, head, revision="current", source=2, base=destination):
                    return dict(number=number, head=head, revision=revision, source_id=source, base_id=base)

                heads = {"task", "fork-alt", "old-fork", "direct"}
                expected = [pull(10, "task", "previous"), pull(11, "fork-alt", "squash"),
                            pull(12, "old-fork", "previous"), pull(pin["number"], "pinned", pin["revision"]),
                            pull(31, "direct")]
                rejected = [pull(counterpart["number"], "unrelated"), pull(13, "task", "foreign"),
                            pull(14, "task", "other"), pull(15, "old-fork"), pull(16, "fork-alt", source=3),
                            pull(17, "task", base=3), pull(18, "direct", "previous"), pull(19, "old-direct", "previous"),
                            pull(20, prefix + "old"), pull(21, prefix + "recovered", "previous", source=3)]
                prefixed = [pull(22, prefix + "original-alt", counterpart["revision"]),
                            pull(23, prefix + "old", "previous"), pull(24, prefix + "recovered", "previous"),
                            pull(25, "task", counterpart["revision"])]
                if mode == "unknown-original":
                    rejected.extend(prefixed)
                else:
                    heads.update(row["head"] for row in prefixed)
                    expected.extend(prefixed)
                if upstream:
                    heads.update(("legacy", "old-direct", "unversioned"))
                    expected.extend([pull(26, "legacy", source=1), pull(27, "direct", "previous", source=1),
                                     pull(28, "old-direct", "previous", source=1), pull(29, "unversioned", source=1)])
                    rejected.append(pull(30, "direct", source=1))
                with patch.object(repository, "query_overview_pulls", return_value=expected + rejected) as query:
                    self.assertEqual(repository.review_pulls(task), expected)
                    self.assertEqual(query.call_args.args[:2], (sorted(heads), [pin["number"]]))
                    mismatches = [dict(source_id=3), dict(revision="unrelated"), dict(head="old-fork")]
                    if mode != "unknown-original":
                        mismatches.append(dict(head=prefix + "unrelated"))
                    for mismatch in mismatches:
                        query.return_value = [dict(pull(pin["number"], "pinned"), **mismatch)]
                        self.assertEqual(repository.review_pulls(task), [])

    def test_review_pr_comments_sole_fork_and_legacy_destination_pin(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:team/fork.git")
        repository = Repository(self.repo)
        repository.configure_destination(None, None)
        details = dict(id=2, base="main", source=dict(id=1, name="team/project"))
        with patch.object(repository, "repository_details", return_value=details):
            repository.integration_target(use_discovery=True)
        pin = dict(host="github.com", repository_id=1, number=6, revision="published")
        task = dict(branch="task", revision="current", rework_revisions=[], pr_commits={}, retired_publications=[],
                    publication_branches=dict(fork=None, original=None), legacy_publication_branch=None,
                    conflict_pull=None, pull_pins=[pin])
        external = dict(number=10, head="zavod-upstream/1/task", revision="published", base_id=2, source_id=2)
        legacy = dict(external, number=11, head="old-name", revision="previous")
        with patch.object(repository, "query_overview_pulls", return_value=[external, legacy]) as query:
            self.assertEqual(repository.review_pulls(task), [external])
            self.assertEqual(query.call_args.args[:2], (["task", external["head"]], []))
            task["conflict_pull"] = dict(project="github.com/team/previous-name", number=11, revision="previous")
            with patch.object(repository, "github", side_effect=GitHubTimeout("Unavailable")):
                with self.assertRaises(GitHubTimeout):
                    repository.review_pulls(task)
            query.assert_called_once()
            with patch.object(repository, "github", return_value="2") as verify:
                self.assertEqual(repository.review_pulls(task), [external, legacy])
                self.assertEqual(query.call_args.args[1], [11])
                self.assertGreater(verify.call_args.kwargs["timeout"], 0)

            # A modern Fork pin supersedes only a legacy Fork pin. A legacy
            # Original pin may still supply a revision, never a Fork PR number.
            fork_pin = dict(pin, repository_id=2, number=12, revision="current")
            task.update(pull_pins=[fork_pin], conflict_pull=dict(project="github.com/team/project", number=11,
                                                                revision="published"))
            with patch.object(repository, "github", side_effect=GitHubTimeout("Unavailable")):
                self.assertEqual(repository.review_pulls(task), [])
            with patch.object(repository, "github", return_value="1"):
                self.assertEqual(repository.review_pulls(task), [external])
                self.assertEqual(query.call_args.args[1], [12])
            task.update(pull_pins=[], conflict_pull=pin)
            self.assertEqual(repository.review_pulls(task), [external])
            self.assertEqual(query.call_args.args[1], [])
            with self.assertRaises(repositories.PullDestinationMismatch):
                repository.review_pulls(dict(task, conflict_pull=dict(pin, host="other.com")))

    def test_review_pr_comments_sole_fork_with_legacy_original_pin(self):
        task = self.submit("Keep fork feedback after removing Original")
        target = self.review_delivery(task["id"])
        _, details, _ = self.configure_fork_remotes()
        original = "github.com/team/project"
        pin = dict(project=original, base="stable", number=7, revision="previous")
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET conflict_pull=? WHERE id=?", (json.dumps(pin), task["id"]))
        git(self.repo, "remote", "remove", "canonical")
        self.close_store()
        self.open_store()
        self.assertEqual(self.store.pr_target(str(self.repo)), (None, None))
        external = dict(number=10, head=task["branch"], revision=target["revision"], base_id=2, source_id=2, title="Fork")
        pulls = [external, dict(external, number=11, revision="previous"), dict(external, number=7, head="unrelated")]
        comment = dict(id=1, node_id="I1", body="Feedback", html_url="https://github.com/team/fork/pull/10")

        def github(repository, endpoint="", *args, project=None, **options):
            if project:
                self.assertEqual(project, original)
                return "1"
            self.assertEqual(repository.project.casefold(), "github.com/team/fork")
            return json.dumps(comment) if endpoint.startswith("/issues/10/comments") else ""

        verified = dict(data=dict(nodes=[dict(repository=dict(databaseId=2))]))
        with (patch.object(Repository, "repository_details", return_value=details["github.com/team/fork"]),
              patch.object(Repository, "github", autospec=True, side_effect=github),
              patch.object(Repository, "github_api", return_value=json.dumps(verified)),
              patch.object(Repository, "query_overview_pulls", autospec=True, side_effect=fixture_overview_pulls) as query,
              patch.object(Repository, "open_pulls", return_value=pulls)):
            choices = self.cmd("review-pr-comments", **target)["pulls"]
            self.assertEqual(query.call_args.args[2], [])
            self.assertEqual([choice["number"] for choice in choices], [10, 11])
            result = self.cmd("review-pr-comments", **target, pull=choices[0])
            self.assertEqual(result["comments"][0]["source"]["key"], "github.com/2/10/conversation/1")
            with (patch.object(Repository, "github", return_value="3"),
                  self.assertRaises(repositories.PullDestinationMismatch)):
                self.cmd("review-pr-comments", **target)

    def test_review_pr_comments_failures_and_same_revision_stale_delivery(self):
        task = self.submit("Stale import")
        target = self.review_delivery(task["id"])
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=7, head=task["branch"], base_id=1, source_id=1, revision=target["revision"], title="PR")
        with (patch.object(Repository, "repository_details", return_value=dict(id=1, base="main")),
              patch.object(Repository, "open_pulls", return_value=[pull]),
              patch.object(Repository, "github", side_effect=["", GitHubTimeout("Unavailable")])):
            with self.assertRaises(GitHubTimeout):
                self.cmd("review-pr-comments", **target)
        self.assertEqual(self.store.delivery_version(task["id"]), target["delivery_version"])

        def approve(*args):
            self.cmd("review-code", **target, decision="approve")
            return {"comments": []}

        with patch.object(Repository, "review_pr_comments", side_effect=approve) as read:
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **target)
            with self.assertRaises(Invalid):
                self.cmd("review-pr-comments", **target)
            read.assert_called_once()

    def test_general_review_comments_preserve_feedback_and_delivery_rules(self):
        task = self.submit("Review comments")["id"]
        target = self.review_delivery(task)
        source = dict(key="github.com/1/7/review/1", label="#7 · @ana", url="https://github.com/team/project/pull/7")
        general = dict(general=True, message="Edited", source=source)
        inline = dict(path="file", side="revision", line=4, message="Local", source=source)
        for invalid in [dict(message="No location"), dict(general, message=" "), dict(general, line=1)]:
            with self.assertRaises(Invalid):
                self.cmd("review-code", **target, decision="changes", comments=[general, invalid])
        self.cmd("review-code", **target, decision="approve", comments=[general, inline])
        self.assertFalse(self.store.issues(task))
        body = self.store.chat(task)[-1]["body"]
        self.assertIn("Edited", body)
        self.assertEqual(body.count(source["url"]), 2)
        target["delivery_version"] = self.store.delivery_version(task)
        self.cmd("review-code", **target, decision="changes", comments=[general, inline], message="Summary")
        summary, issue, line = self.store.issues(task)
        self.assertEqual(summary["body"], "Summary")
        self.assertIn("Edited", issue["body"])
        self.assertIn(source["label"], issue["body"])
        self.assertIn("file:4", line["body"])
        self.assertEqual(self.store.task(task)["state"], "active")
        self.assertEqual(self.store.turns(task=task)[-1]["stage"], "implement")

    def test_review_batch_during_automated_review_uses_the_existing_issue_handoff(self):
        task = self.submit("Review during automation")
        revision = "b" * 40
        with self.store.db:
            self.store.finish(self.store.claim(1), dict(action="submit", message="Ready"), revision)
            review = self.store.claim(1)
        comparison = dict(task=task["id"], base=task["base"], revision=revision)
        comment = dict(path="file", side="revision", line=4, end_line=6, message="Check these together")
        helper = self.cmd("review-line", **comparison, **comment, action="helper")
        self.assertIn(f"file:4-6 (revision {revision})", helper["request"])
        self.cmd("review-code", **comparison, decision="approve", comments=[comment])
        self.assertFalse(self.store.issues(task["id"]))
        self.assertIn(helper["request"], self.store.chat(task["id"])[-1]["body"])
        self.cmd("review-code", **comparison, decision="changes", comments=[comment], message="Handle missing rows")
        self.assertEqual(len(self.store.issues(task["id"])), 2)
        self.assertEqual([turn["outcome"] for turn in self.store.turns() if turn["stage"] == "human_code_review"],
                         ["approve", "changes"])
        with self.store.db:
            self.store.finish(review, dict(action="approve", message="Reviewed"), revision)
        self.assertEqual([turn["stage"] for turn in self.store.turns() if turn["status"] == "queued"],
                         ["help", "implement"])

    def test_human_code_review_survives_restart_and_pins_an_atomic_batch_to_the_reviewed_turn(self):
        task = self.cmd("draft", title="Check human feedback", human_code_review=True)["id"]
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task, human_code_review=False)
        base = self.cmd("submit", task=task, human_code_review=True)["base"]
        self.service.start()
        self.wait_idle()
        author, review = self.cmd("show", task=task)["turns"]
        revision = author["result_revision"]
        self.assertEqual((review["stage"], review["status"], review["revision"]),
                         ("human_code_review", "waiting_input", revision))
        self.close_store()
        self.open_store()
        self.cmd("reply", task=task, message="Explain this diff.")
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task, job=review["id"], attempt=0, message="Approved")
        helper = self.cmd("show", task=task)["turns"][-1]
        self.assertEqual((helper["stage"], helper["request"], helper["revision"]),
                         ("help", "Explain this diff.", revision))
        self.assertEqual(self.store.job(review["id"])["status"], "waiting_input")
        comments = [dict(path="feature", side="revision", line=1, message="Handle empty input"),
                    dict(path="old", side="base", line=3, end_line=5, message="Keep the fallback")]
        request = dict(task=task, base=base, revision=revision, job=review["id"], decision="changes", comments=comments)
        before = self.cmd("show", task=task), self.store.chat(task)
        for invalid in [dict(base="other"), dict(revision="other"), dict(job=helper["id"]), dict(comments=[]),
                        dict(decision="other"), dict(comments=[comments[0], None]),
                        *(dict(comments=[comments[0], dict(comments[1], end_line=end)]) for end in (2, True, "4"))]:
            with self.assertRaises(Invalid):
                self.cmd("review-code", **{**request, **invalid})
        self.assertEqual((self.cmd("show", task=task), self.store.chat(task)), before)
        result = self.cmd("review-code", **request)
        issues = self.store.issues(task)
        self.assertEqual(result["issues"], [issue["id"] for issue in issues])
        self.assertEqual([issue["opener"] for issue in issues], ["user", "user"])
        self.assertIn(f"old:3-5 (base {base}, removed in {revision})", issues[1]["body"])
        self.assertEqual(self.store.job(review["id"])["outcome"], "changes")
        with self.assertRaises(Invalid):
            self.cmd("review-code", **request)
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task)
        revised = detail["turns"][-1]
        self.assertEqual((revised["stage"], revised["status"]), ("human_code_review", "waiting_input"))
        self.assertNotEqual(revised["revision"], revision)
        self.assertEqual(self.store.job(helper["id"])["outcome"], "reply")
        self.assertEqual([msg["body"] for msg in self.store.chat(task)
                          if msg["job"] == helper["id"] and msg["speaker"] == "user"], ["Explain this diff."])
        with self.assertRaises(Invalid):
            self.cmd("review-code", **dict(request, decision="approve", job=revised["id"]))
        self.cmd("review-code", task=task, base=base, revision=revised["revision"], job=revised["id"],
                 decision="approve", message="Looks good", comments=[comments[0]])
        self.wait_idle()
        detail = self.cmd("show", task=task)
        self.assertEqual(detail["state"], "delivered")
        self.assertEqual([turn["stage"] for turn in detail["turns"]][-3:],
                         ["implement", "human_code_review", "code_review"])
        self.assertEqual(self.store.job(revised["id"])["result_revision"], detail["revision"])
        self.assertEqual([issue["state"] for issue in detail["issues"]], ["resolved", "resolved"])
        self.assertIn("Looks good", next(msg["body"] for msg in self.store.chat(task)
                                         if msg["job"] == revised["id"] and msg["speaker"] == "user"))

    def review_delivery(self, task_id, *, commits=1):
        task = self.store.task(task_id)
        if commits:
            git(self.repo, "switch", task["branch"])
            for index in range(commits):
                with (self.repo / "feature").open("a") as feature:
                    feature.write(f"Change {index}\n")
                git(self.repo, "add", "feature")
                git(self.repo, "commit", "-qm", "Change")
            git(self.repo, "switch", "main")
        revision = git(self.repo, "rev-parse", task["branch"])
        comparison = dict(task=task_id, base=task["base"], revision=revision)
        with self.store.db:
            author = self.store.claim(1)
            self.assertEqual((author["stage"], author["task"], author["revision"]),
                             ("implement", task_id, task["revision"]))
            self.store.finish(author, dict(action="submit", message="Ready"), revision)
        if task["human_code_review"]:
            pending = self.store.turns(task=task_id)[-1]
            self.assertEqual((pending["stage"], pending["status"]), ("human_code_review", "waiting_input"))
            self.cmd("review-code", **comparison, job=pending["id"], decision="approve")
        with self.store.db:
            review = self.store.claim(1)
            self.assertEqual(review["stage"], "code_review")
            issues = [issue["id"] for issue in self.store.issues(task_id) if issue["state"] == "open"]
            self.store.finish(review, dict(action="approve", message="Reviewed", resolve_issues=issues), revision)
        detail = self.cmd("show", task=task_id)
        self.assertEqual(detail["delivery_version"], review["id"])
        return dict(**comparison, delivery_version=detail["delivery_version"])

    def test_delivered_review_decisions_and_same_commit_redelivery(self):
        for human in (False, True):
            task = self.cmd("draft", title="Review delivery", human_code_review=human)["id"]
            self.cmd("submit", task=task)
            target = self.review_delivery(task)
            before = self.store.task(task)
            self.assertEqual(self.service.view({"task": task})["detail"]["delivery_version"], target["delivery_version"])
            comment = dict(path="feature", side="revision", line=1, message="Check empty input")
            self.cmd("review-code", **target, decision="approve", message="Looks good", comments=[comment])
            detail = self.cmd("show", task=task)
            self.assertEqual(self.store.task(task), before)
            self.assertFalse(detail["issues"])
            self.assertTrue(all(turn["status"] == "done" for turn in detail["turns"]))
            approved = detail["turns"][-1]
            self.assertEqual((approved["delivery_event"], approved["id"]), ("approved", detail["delivery_version"]))
            messages = [row for row in self.store.chat(task) if row["job"] == approved["id"]]
            self.assertEqual([row["speaker"] for row in messages], ["user"])
            self.assertIn(comment["message"], messages[0]["body"])
            with self.assertRaises(Invalid):
                self.cmd("review-code", **target, decision="approve")
            current = dict(target, delivery_version=approved["id"])
            version = self.service.repository_version
            result = self.cmd("review-code", **current, decision="changes", message="Fix this", comments=[comment])
            self.assertGreater(self.service.repository_version, version)
            self.assertEqual(self.store.task(task), dict(before, state="active"))
            active = self.cmd("show", task=task)
            self.assertNotIn("delivery_version", active)
            self.assertEqual([(issue["scope"], issue["state"]) for issue in active["issues"]], [("code", "open")] * 2)
            self.assertEqual(result["issues"], [issue["id"] for issue in active["issues"]])
            withdrawal, author = active["turns"][-2:]
            self.assertEqual((withdrawal["delivery_event"], withdrawal["result_revision"]), ("withdrawn", target["revision"]))
            self.assertEqual((author["stage"], author["status"]), ("implement", "queued"))
            # Overview and merge protection must not depend on issue message metadata.
            with self.store.db:
                self.store.db.execute("UPDATE messages SET revision=NULL WHERE job=?", (withdrawal["id"],))
            for publications in (self.store.delivered_tasks(str(self.repo), include_publications=True),
                                 self.store.withdrawn_publications(str(self.repo))):
                saved = next(row for row in publications if row["id"] == task)
                self.assertEqual(saved["rework_revisions"], [target["revision"]])
            with self.assertRaises(Invalid):
                self.cmd("review-code", **current, decision="changes", message="Replay")
            redelivery = self.review_delivery(task, commits=0)
            self.assertGreater(redelivery["delivery_version"], current["delivery_version"])
            with self.assertRaises(Invalid):
                self.cmd("review-code", **current, decision="approve")
            self.cmd("review-code", **redelivery, decision="approve")

    def test_delivered_review_validation_legacy_version_and_rollback(self):
        task = self.submit("Existing delivery")["id"]
        target = self.review_delivery(task)
        self.store.db.execute("DROP INDEX task_delivery_events")
        self.store.db.execute("ALTER TABLE jobs DROP COLUMN delivery_event")
        self.close_store()
        self.open_store()
        target["delivery_version"] = 0
        self.assertEqual(self.cmd("show", task=task)["delivery_version"], 0)
        request = dict(target, decision="changes", message="Fix it")
        before = self.cmd("show", task=task), self.store.chat(task)
        for invalid in [dict(base="other"), dict(revision="other"), dict(job=1), dict(delivery_version=False),
                        dict(delivery_version=1), dict(message="  "), dict(comments=[None])]:
            with self.assertRaises(Invalid):
                self.cmd("review-code", **dict(request, **invalid))
        with self.assertRaises(Invalid):
            self.cmd("review-code", **{key: value for key, value in request.items() if key != "delivery_version"})
        with self.assertRaises(Invalid):
            self.cmd("review-line", **target, action="issue", path="feature", line=1, side="revision", message="Fix")
        with self.store.db:
            self.store.db.execute("""CREATE TRIGGER reject_author BEFORE INSERT ON jobs WHEN NEW.stage='implement'
                                     BEGIN SELECT raise(ABORT, 'queue failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.cmd("review-code", **request)
        self.assertEqual((self.cmd("show", task=task), self.store.chat(task)), before)
        self.cmd("review-code", **target, decision="approve")
        self.cmd("remove-repo", repo="source")
        self.assertNotIn("delivery_version", self.cmd("show", task=task))
        with self.assertRaises(Invalid):
            self.cmd("review-code", **dict(target, delivery_version=self.store.delivery_version(task)), decision="approve")
        self.cmd("add-repo", path=str(self.repo))
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET auto_merge=1 WHERE id=?", (task,))
        self.assertNotIn("delivery_version", self.cmd("show", task=task))
        with self.assertRaises(Invalid):
            self.cmd("review-code", **dict(target, delivery_version=self.store.delivery_version(task)), decision="approve")

    def race_checkout_commands(self, first, second):
        # Hold the first command just inside the real checkout lock until the
        # second has reached the same lock, before either reads publication state.
        lock = self.service.repository_locks[str(self.repo)]
        entered = threading.Event()
        waiting = threading.Event()

        class Gate:
            def __enter__(self):
                if entered.is_set():
                    waiting.set()
                if not lock.acquire(timeout=10):
                    raise AssertionError("Checkout lock timed out")
                entered.set()
                if not waiting.wait(10):
                    lock.release()
                    raise AssertionError("Second command did not reach checkout lock")

            def __exit__(self, *args):
                lock.release()

        with patch.dict(self.service.repository_locks, {str(self.repo): Gate()}), ThreadPoolExecutor(2) as pool:
            winner = pool.submit(self.cmd, first[0], **first[1])
            self.assertTrue(entered.wait(10))
            follower = pool.submit(self.cmd, second[0], **second[1])
            return winner.result(), follower

    def test_delivered_review_serializes_with_reviews_and_local_merge(self):
        task = self.submit("Local race")["id"]
        target = self.review_delivery(task)
        merge = ("merge-branch", dict(repo="source", task=task, base="main", revision=target["revision"]))
        changes = ("review-code", dict(target, decision="changes", message="Handle missing rows"))
        _, replay = self.race_checkout_commands(changes, changes)
        with self.assertRaises(Invalid):
            replay.result()
        self.assertEqual(len(self.store.issues(task)), 1)
        self.assertEqual([job["stage"] for job in self.store.turns() if job["status"] == "queued"], ["implement"])
        for command in (merge, ("resolve-conflicts", merge[1])):
            target = self.review_delivery(task, commits=0)
            changes = ("review-code", dict(target, decision="changes", message="Check again"))
            _, stale = self.race_checkout_commands(changes, command)
            with self.assertRaises(Invalid):
                stale.result()
            self.assertEqual(git(self.repo, "rev-parse", "main"), target["base"])
        target = self.review_delivery(task, commits=0)
        changes = ("review-code", dict(target, decision="changes", message="Too late"))
        _, stale = self.race_checkout_commands(merge, changes)
        with self.assertRaises(Invalid):
            stale.result()
        self.assertEqual(git(self.repo, "rev-parse", "main"), target["revision"])
        detail = self.cmd("show", task=task)
        self.assertEqual(detail["state"], "merged")
        self.assertNotIn("delivery_version", detail)
        self.assertTrue(all(turn["status"] == "done" for turn in detail["turns"]))

    def test_delivered_review_serializes_with_pr_publication_update_and_merge(self):
        task = self.submit("Publish reviewed changes")["id"]
        target = self.review_delivery(task, commits=2)
        branch = self.store.task(task)["branch"]
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(remote))
        git(self.repo, "push", str(remote), "main")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        destination = dict(repo="source", project="github.com/team/project", base="main")
        pull = dict(number=7, head=branch, source_id=1, base_id=1, base="main", base_revision=target["base"],
                    state="open", draft=False, mergeable=True, merged=False, commits=1)
        writes = []

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, owner="team", base="main", merge=True))
            if endpoint.startswith("/pulls?"):
                return json.dumps(pull) if "revision" in pull else ""
            if "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args:
                pull["revision"] = git(remote, "rev-parse", branch)
                return "7"
            if endpoint in ("/pulls/7", "/pulls/8", "/pulls/9"):
                return json.dumps(pull)
            if endpoint == "/pulls/8/merge":
                self.assertEqual(pull["source_id"], 2)
                pull["merged"] = True
                return json.dumps(dict(merged=True, sha="a" * 40))
            if endpoint == "/pulls/9/merge":
                self.assertIn(f"sha={pull['revision']}", args)
                writes.append(pull["revision"])
                pull["merged"] = True
                return json.dumps(dict(merged=True, sha="b" * 40))
            self.assertEqual(endpoint, "/pulls/7/merge")
            writes.append(pull["revision"])
            landed = git(remote, "commit-tree", pull["revision"] + "^{tree}", "-p", "main", "-p", pull["revision"],
                         "-m", "Merge PR", env={"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                                               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"})
            git(remote, "update-ref", "refs/heads/main", landed)
            pull["merged"] = True
            return json.dumps(dict(merged=True, sha=landed))

        def withdraw():
            return "review-code", dict(target, decision="changes", message="Rework this")

        with (patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            create = ("create-pr", dict(destination, task=task, revision=target["revision"]))
            _, blocked = self.race_checkout_commands(withdraw(), create)
            with self.assertRaises(Invalid):
                blocked.result()
            self.assertNotIn("revision", pull)
            target = self.review_delivery(task, commits=0)
            _, withdrawal = self.race_checkout_commands(create, withdraw())
            withdrawal.result()
            squash = self.assert_squashed_pr(remote, branch, target["base"], target["revision"])
            self.assertFalse(self.store.delivered_tasks(str(self.repo)))
            merge = dict(destination, revision=squash, number=7)
            # Even without a current delivery, both the pin and independently
            # published heads must block the merge, including on a release base.
            for number, head, revision in [(7, "old-name", squash), (8, branch, squash), (8, branch, target["revision"])]:
                with patch.dict(pull, head=head, revision=revision, base="release"), self.assertRaises(Invalid):
                    self.cmd("merge-pr", **dict(merge, number=number, revision=revision, base="release"))
            with patch.dict(pull, source_id=2, base="release"):
                unrelated = self.cmd("merge-pr", **dict(merge, number=8, base="release"))
                self.assertEqual(unrelated["number"], 8)
            target = self.review_delivery(task)
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", **merge)
            update = ("update-pr", dict(destination, task=task, revision=target["revision"], number=7, pull_revision=squash))
            _, blocked = self.race_checkout_commands(withdraw(), update)
            with self.assertRaises(Invalid):
                blocked.result()
            self.assertEqual(git(remote, "rev-parse", branch), squash)
            target = self.review_delivery(task, commits=0)
            _, withdrawal = self.race_checkout_commands(update, withdraw())
            withdrawal.result()
            pull["revision"] = git(remote, "rev-parse", branch)
            self.assertNotEqual(pull["revision"], squash)
            target = self.review_delivery(task, commits=0)
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], pull["revision"])
            self.assertEqual(saved["pr_commits"][pull["revision"]], target["revision"])
            merge = ("merge-pr", dict(merge, revision=pull["revision"]))
            _, blocked = self.race_checkout_commands(withdraw(), merge)
            with self.assertRaises(Invalid):
                blocked.result()
            self.assertEqual(writes, [])
            target = self.review_delivery(task, commits=0)
            _, blocked = self.race_checkout_commands(merge, withdraw())
            with self.assertRaises(Invalid):
                blocked.result()
            self.assertEqual(writes, [pull["revision"]])
            self.assertEqual(self.store.task(task)["state"], "merged")

            # Integration preserves the reapproval of the current squash only.
            with patch.dict(pull, number=9, base="release", merged=False):
                release = dict(destination, number=9, base="release")
                with patch.dict(pull, revision=squash), self.assertRaises(Invalid):
                    self.cmd("merge-pr", **release, revision=squash)
                result = self.cmd("merge-pr", **release, revision=pull["revision"])
                self.assertEqual(result["number"], 9)
                self.assertEqual(writes, [pull["revision"]] * 2)

    @contextmanager
    def interrupted_review_update(self, *, commits):
        task = self.submit("Recover an interrupted PR update")
        initial = self.review_delivery(task["id"], commits=commits)
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(remote))
        git(self.repo, "push", str(remote), "main")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        destination = dict(repo="source", project="github.com/team/project", base="main")
        pull = dict(number=7, head=task["branch"], source_id=1, base_id=1, base="main",
                    state="open", draft=False, mergeable=True, merged=False)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, owner="team", base="main", merge=True))
            if endpoint.startswith("/pulls?") or endpoint == "/pulls/7":
                return json.dumps(pull) if "revision" in pull else ""
            if "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args:
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                return "7"
            self.fail(f"Unexpected GitHub write to {endpoint}")

        def lose_push_response(checkout, *args, **kwargs):
            result = git_with_bare_remote(remote, checkout, *args, **kwargs)
            if "push" in args:
                raise GitRemoteTimeout("Lost the successful update response")
            return result

        with (patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            self.cmd("create-pr", **destination, task=task["id"], revision=initial["revision"])
            original = pull["revision"]
            self.cmd("review-code", **initial, decision="changes", message="First revision")
            intermediate = self.review_delivery(task["id"])
            with patch("zavod.repositories.network_git", lose_push_response), self.assertRaises(GitRemoteTimeout):
                self.cmd("update-pr", **destination, task=task["id"], revision=intermediate["revision"],
                         number=7, pull_revision=original)
            published = git(remote, "rev-parse", task["branch"])
            pull["revision"] = published
            self.assertNotEqual(published, original)
            self.cmd("review-code", **intermediate, decision="changes", message="Second revision")
            current = self.review_delivery(task["id"])
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], original)
            self.assertEqual(saved["pr_commits"].get(published, published), intermediate["revision"])
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", **destination, number=7, revision=published)
            update = dict(destination, task=task["id"], revision=current["revision"], number=7, pull_revision=published)
            yield remote, pull, update
            updated = git(remote, "rev-parse", task["branch"])
            self.assertEqual(git(remote, "rev-parse", updated + "^1"), published)
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], updated)
            self.assertEqual(saved["pr_commits"].get(updated, updated), current["revision"])

    def test_update_pr_recovers_withdrawn_squash_without_refresh_and_checks_lease(self):
        with self.interrupted_review_update(commits=2) as (remote, pull, update):
            ref = "refs/heads/" + pull["head"]
            published = pull["revision"]
            for mismatch in (dict(source_id=2), dict(base_id=2), dict(base="release")):
                with patch.dict(pull, mismatch), self.assertRaises(Invalid):
                    self.cmd("update-pr", **update)
            # The listing still advertises the interrupted update, but Git has moved on.
            previous = git(remote, "rev-parse", published + "^1")
            git(remote, "update-ref", ref, previous, published)
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **update)
            self.assertEqual(git(remote, "rev-parse", ref), previous)
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], previous)
            git(remote, "update-ref", ref, published, previous)
            self.assertEqual(self.cmd("update-pr", **update), {"number": 7})

    def test_overview_recovers_withdrawn_direct_update_for_manual_publication(self):
        with self.interrupted_review_update(commits=1) as (_, pull, update):
            ready, = self.cmd("repository-status", repo="source")["branches"]
            self.assertEqual(ready["pull"], dict(number=7, revision=pull["revision"]))
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], pull["revision"])
            # A stale listing of the earlier withdrawal must not roll the recovered pin back.
            previous = git(self.repo, "rev-parse", pull["revision"] + "^1")
            with patch.dict(pull, revision=previous):
                self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
                with self.assertRaises(Invalid):
                    self.cmd("update-pr", **dict(update, pull_revision=previous))
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], pull["revision"])
            self.assertEqual(self.cmd("update-pr", **update), {"number": 7})

    def test_periodic_check_recovers_withdrawn_squash_without_publishing_redelivery(self):
        with self.interrupted_review_update(commits=2) as (remote, pull, update):
            self.service.check_pulls(str(self.repo))
            saved, = self.store.delivered_tasks(str(self.repo))
            self.assertEqual(saved["pull_pins"][0]["revision"], pull["revision"])
            self.assertEqual(git(remote, "rev-parse", pull["head"]), pull["revision"])
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", repo="source", project=update["project"], base="main", number=7,
                         revision=pull["revision"])
            self.assertEqual(self.cmd("update-pr", **update), {"number": 7})

    def test_pinned_direct_original_merge_prevents_withdrawal_after_adopting_fork(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=False)

    def test_unpinned_direct_original_merge_prevents_withdrawal_after_lost_creation_response(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=True)

    def test_unpinned_direct_original_merge_prevents_withdrawal_after_fork_reserves_new_head(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=True, replace_head=True)

    def test_direct_original_merge_prevents_withdrawal_with_another_fork_pr_pinned(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=True, publish_fork=True)

    def test_withdrawal_blocks_both_original_prs_and_keeps_fork_pr_updatable(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=True, publish_fork=True, withdraw_first=True)

    def test_direct_original_merge_prevents_withdrawal_after_lost_replacement_of_closed_pr(self):
        self.check_direct_original_merge_prevents_withdrawal(lost_response=True, closed_pin=True)

    def check_direct_original_merge_prevents_withdrawal(self, *, lost_response, replace_head=False,
                                                        publish_fork=False, withdraw_first=False, closed_pin=False):
        task = self.submit("Publish directly before adopting a fork")
        target = self.review_delivery(task["id"], commits=2)
        remotes, details, _ = self.configure_fork_remotes("workfork", "origin")
        fork, original = "github.com/team/fork", "github.com/team/project"
        git(self.repo, "remote", "remove", "workfork")
        git(self.repo, "remote", "set-url", "origin", f"https://{original}.git")
        destination = dict(repo="source", project=original, base="stable")
        pull = dict(head=task["branch"], source_id=1, base_id=1, base="stable", base_revision=task["base"],
                    state="open", draft=False, mergeable=True, merged=False, commits=1)
        fork_head = "zavod-upstream/1/" + task["branch"]
        pulls = {}
        writes = []

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(dict(details[project], squash=True))
            self.assertEqual(project, original)
            if endpoint.startswith("/pulls?"):
                return "\n".join(json.dumps(dict(data, number=number)) for number, data in pulls.items()
                                 if data["state"] == "open")
            if "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args:
                if repository.original_target:
                    self.assertIn(f"head=team:{fork_head}", args)
                    revision = self.assert_squashed_pr(remotes["workfork"], fork_head, task["base"], target["revision"])
                    pulls[8] = dict(pull, head=fork_head, source_id=2, revision=revision)
                    return "8"
                pull["revision"] = self.assert_squashed_pr(remotes["origin"], task["branch"], task["base"],
                                                           target["revision"])
                if closed_pin and not pulls:
                    pulls[6] = pull.copy()
                    return "6"
                pulls[7] = pull
                if lost_response:
                    raise GitHubTimeout("Lost the creation response")
                return "7"
            if endpoint in ("/pulls/6", "/pulls/7", "/pulls/8"):
                number = int(endpoint.split("/")[-1])
                data = pulls[number]
                if "number" in args[-1]:
                    return json.dumps(dict(data, number=number))
                return json.dumps(data)
            writes.append(endpoint)
            self.assertEqual(endpoint, "/pulls/7/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            git(remotes["origin"], "update-ref", "refs/heads/stable", pull["revision"])
            pull["merged"] = True
            return json.dumps(dict(merged=True, sha=pull["revision"]))

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            create = dict(destination, task=task["id"], revision=target["revision"])
            if closed_pin:
                self.assertEqual(self.cmd("create-pr", **create)["number"], 6)
                pulls[6]["state"] = "closed"
            if lost_response:
                with self.assertRaises(GitHubTimeout):
                    self.cmd("create-pr", **create)
            else:
                self.cmd("create-pr", **create)
            git(self.repo, "remote", "add", "workfork", f"https://{fork}.git")
            if replace_head:
                # Reserving a different fork ref retains the old direct Original head for Overview.
                previous = dict(host="github.com", repository_id=1, source_id=1, head=task["branch"], revision=None)
                replacement = task["branch"] + "-2"
                with self.store.db:
                    self.store.set_publication_branch(self.store.task(task["id"]), replacement, target="fork", head=replacement,
                                                      previous_publications=[previous])
            self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
            if lost_response:
                status = self.cmd("repository-status", repo="source")
                self.assertEqual([(pr["number"], pr["revision"]) for pr in status["pulls"]], [(7, pull["revision"])])
            if replace_head:
                with patch.object(Repository, "query_overview_pulls", return_value=[]) as query:
                    self.service.check_pulls(str(self.repo))
                heads, numbers, _ = query.call_args.args
                self.assertIn(fork_head, heads)
                self.assertNotIn(task["branch"], heads)
                self.assertEqual(numbers, [])
            if publish_fork:
                self.assertEqual(self.cmd("create-pr", **create, source_project=fork)["number"], 8)
                status = self.cmd("repository-status", repo="source")
                self.assertEqual([(pr["number"], pr["head"]) for pr in status["pulls"]],
                                 [(7, task["branch"]), (8, fork_head)])
            saved, = self.store.delivered_tasks(str(self.repo), include_publications=True)
            self.assertIsNone(saved["legacy_publication_branch"])
            self.assertEqual(saved["pr_commits"][pull["revision"]], target["revision"])
            expected = [] if lost_response else [7]
            if publish_fork:
                expected = [8]
            if closed_pin:
                expected = [6]
            self.assertEqual([pin["number"] for pin in saved["pull_pins"]], expected)
            repository = Repository(self.repo)
            repository.configure_destination(*self.store.pr_target(str(self.repo)))
            mismatches = [dict(revision=task["base"]), dict(source_id=2), dict(source_id=3), dict(base_id=2),
                          dict(number=9, head="unrelated")]
            if replace_head:
                retired, = saved["retired_publications"]
                with patch.dict(retired, revision=task["base"]):
                    self.assertEqual(repository.pull_deliveries(dict(pull, number=7), [saved]), [])
            if not lost_response:
                mismatches.append(dict(head="old-name", base="release"))
                self.assertEqual(repository.pull_deliveries(dict(pull, number=7, head="old-name"), [saved]),
                                 [(task["branch"], target["revision"])])
            for mismatch in mismatches:
                with self.subTest(mismatch=mismatch):
                    self.assertEqual(repository.pull_deliveries({**pull, "number": 7, **mismatch}, [saved]), [])

            merge = ("merge-pr", dict(destination, source_project=fork, number=7, revision=pull["revision"]))
            with patch.dict(pull, base_revision=target["revision"]), self.assertRaises(Invalid):
                self.cmd(merge[0], **merge[1])
            self.assertEqual(git(remotes["origin"], "rev-parse", "stable"), task["base"])
            if publish_fork:
                wrong_tree = git(self.repo, "rev-parse", target["revision"] + "^")
                with patch.dict(saved["pr_commits"], {wrong_tree: target["revision"]}), self.assertRaises(Invalid):
                    repository.pull_deliveries(dict(pull, number=7, revision=wrong_tree), [saved])
            changes = ("review-code", dict(target, decision="changes", message="Too late"))
            if withdraw_first:
                _, blocked = self.race_checkout_commands(changes, merge)
                with self.assertRaises(Invalid):
                    blocked.result()
                with self.assertRaises(Invalid):
                    self.cmd("merge-pr", **dict(merge[1], number=8, revision=pulls[8]["revision"]))
                self.assertEqual(writes, [])
                self.assertEqual(self.store.task(task["id"])["state"], "active")
                redelivery = self.review_delivery(task["id"])
                saved, = self.store.delivered_tasks(str(self.repo))
                self.assertEqual(saved["pull_pins"][0]["number"], 8)
                self.assertEqual(self.cmd("update-pr", **destination, task=task["id"], revision=redelivery["revision"],
                                          source_project=fork, number=8, pull_revision=pulls[8]["revision"]), {"number": 8})
                updated = git(remotes["workfork"], "rev-parse", fork_head)
                self.assertNotEqual(updated, pulls[8]["revision"])
                saved, = self.store.delivered_tasks(str(self.repo))
                self.assertEqual(saved["pr_commits"][updated], redelivery["revision"])
                self.assertEqual(saved["pull_pins"][0]["revision"], updated)
                return
            result, stale = self.race_checkout_commands(merge, changes)
            self.assertEqual(writes, ["/pulls/7/merge"])
            self.assertEqual(result["revision"], pull["revision"])
            with self.assertRaises(Invalid):
                stale.result()
            self.assertEqual(self.store.task(task["id"])["state"], "merged")
            self.assertFalse(self.store.issues(task["id"]))
            self.assertTrue(all(turn["status"] == "done" for turn in self.store.turns(task=task["id"])))

    def test_draft_title_is_generated_and_used_for_submission(self):
        description = "\n  Handle   empty input\nReturn an empty result."
        task = self.cmd("draft", description=description)
        task_id = task["id"]
        self.assertEqual(task["title"], "Handle empty input")
        self.assertEqual(self.cmd("show", task=task_id)["description"], description)

        task = self.cmd("edit", task=task_id, description="Handle missing input")
        self.assertEqual(task["title"], "Handle empty input")
        task = self.cmd("edit", task=task_id, title="")
        self.assertEqual(task["title"], "Handle missing input")
        task = self.cmd("edit", task=task_id, title=" ", description="Handle malformed input")
        self.assertEqual(task["title"], "Handle malformed input")
        self.assertEqual(self.cmd("submit", task=task_id)["branch"], "source/tasks/handle-malformed-input")

        manual = self.cmd("draft", title="Manual title", description=description)
        self.assertEqual(manual["title"], "Manual title")

    def test_generated_draft_title_shortens_long_lines(self):
        summary = "Improve" + " snapshot" * 8
        for description, expected in (
            (summary + " synchronization", summary),
            ("日" * 100, "日" * 80),
            ("Fix https://example.invalid/" + "x" * 80, "Fix https://example.invalid/" + "x" * 52),
            ("\n\tFix\0  login\r\nExplain the failure", "Fix login"),
            ("\0\b\x1b\x9b\nFix\b login\x1b\r\nExplain the failure", "Fix login"),
        ):
            with self.subTest(description=description):
                task = self.cmd("draft", title=" \t", description=description)
                self.assertEqual(task["title"], expected)
                self.assertEqual(task["description"], description)

    def test_invalid_title_or_description_does_not_save_a_draft_change(self):
        for fields in ({}, {"title": "  ", "description": "\n\t"}, {"description": "\0\x1b\b"},
                       {"title": 42, "description": "A description"}, {"description": False}):
            with self.subTest(fields=fields), self.assertRaises(Invalid):
                self.cmd("draft", **fields)
        self.assertEqual(self.cmd("list"), [])

        task = self.cmd("draft", title="A title", description="A description")
        with self.assertRaises(Invalid):
            self.cmd("edit", task=task["id"], title="", description="", priority=5)
        saved = self.cmd("show", task=task["id"])
        self.assertEqual((saved["title"], saved["description"], saved["priority"]),
                         (task["title"], task["description"], task["priority"]))

    def test_browser_draft_edits_compare_only_changed_fields_before_any_write(self):
        draft = self.cmd("draft", title="Parser", criteria="Original")
        task = draft["id"]
        first = self.cmd("edit-draft", task=task, criteria="First", expected={"criteria": "Original"})
        version = self.service.version("tasks")
        with self.assertRaises(DraftConflict) as conflict:
            self.cmd("edit-draft", task=task, title="Second", criteria="Second", auto_merge=True,
                     expected={"title": "Parser", "criteria": "Original", "auto_merge": False})
        self.assertEqual(conflict.exception.conflicts, {"criteria": "First"})
        self.assertEqual(self.store.task(task), first)
        self.assertEqual(self.service.version("tasks"), version)

        updated = self.cmd("edit-draft", task=task, priority=5, expected={"priority": 0})
        self.assertEqual(updated, {**first, "priority": 5})
        compatible = self.cmd("edit-draft", task=task, criteria="First", title="New title",
                              expected={"criteria": "Original", "title": "Parser"})
        self.assertEqual(compatible, {**updated, "title": "New title"})
        submitted = self.cmd("submit", task=task)
        with self.assertRaises(Invalid):
            self.cmd("edit-draft", task=task, criteria="Late", expected={"criteria": "First"})
        self.assertEqual(self.store.task(task), submitted)

    def test_browser_draft_clear_rechecks_reviewed_criteria_and_keeps_disjoint_refs(self):
        task = self.cmd("draft", title="Parser", branch="area/name/topic\ufeff", revision="\ufeffmain")["id"]
        first = self.cmd("edit", task=task, criteria="First", branch="area/name/other", revision="other")
        with self.assertRaises(DraftConflict) as conflict:
            self.cmd("edit-draft", task=task, title="New", criteria="Mine",
                     expected={"title": "Parser", "criteria": ""})
        self.assertEqual(conflict.exception.conflicts, {"criteria": "First"})
        newer = self.cmd("edit", task=task, criteria="Helper")
        with self.assertRaises(DraftConflict) as retry:
            self.cmd("edit-draft", task=task, title="New", criteria="",
                     expected={"title": "Parser", **conflict.exception.conflicts})
        self.assertEqual(self.store.task(task), newer)
        saved = self.cmd("edit-draft", task=task, title="New", criteria="",
                         expected={"title": "Parser", **retry.exception.conflicts})
        self.assertEqual(saved, {**first, "title": "New", "criteria": ""})

    def post(self, command, status=200, *, headers=None, server=None, **data):
        body = json.dumps(data).encode()
        handler = Handler.__new__(Handler)
        handler.server = server or SimpleNamespace(service=self.service, token="test")
        handler.headers = {"Authorization": "Bearer test", "Content-Length": str(len(body)), **(headers or {})}
        handler.path = "/api/" + command
        handler.request_version = "HTTP/1.1"
        handler.rfile = BytesIO(body)
        handler.wfile = BytesIO()
        handler.log_request = lambda *args: None
        handler.do_POST()
        response_headers, response = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(response_headers.split()[1]), status, response)
        return json.loads(response)

    def test_dashboard_runtime_samples_and_restart(self):
        self.cmd("remove-repo", repo=str(self.repo))
        first = self.post("view", page="dashboard")
        runtime = first["dashboard"]["runtime"]
        self.assertEqual((runtime["requests"], runtime["mean_command_ms"]), (0, None))
        self.assertEqual((first["repositories"], first["dashboard"]["tasks"], first["dashboard"]["turns"]),
                         ([], {}, {}))
        version = first["version"]
        with patch("zavod.server.monotonic", side_effect=[10, 30, 30, 30.25, 31, 31.5]):
            self.post("view", 401, headers={"Authorization": "Bearer invalid"}, page="dashboard")
            self.post("repos")
            self.post("unknown", 400)
        with (patch.object(self.service.changed, "wait_for", return_value=False) as wait,
              patch.object(self.store, "dashboard", side_effect=AssertionError),
              patch.object(self.service.scheduler, "is_alive", return_value=True),
              patch("zavod.server_info.monotonic", return_value=self.service.api_activity.started + 65)):
            sample = self.post("view", page="dashboard", after=version)
            wait.assert_called_once()
            self.assertEqual(sample, {"version": version, "dashboard": {"runtime": {
                "requests": 4, "2xx": 2, "4xx": 2, "5xx": 0, "mean_command_ms": 375,
                "uptime_seconds": 65, "scheduler_alive": True}}})
            self.assertEqual(self.post("view", after=version), {"version": version})
        self.cmd("add-repo", path=str(self.repo))
        self.cmd("draft", title="Retained")
        before = self.post("view", page="dashboard", after=version)
        self.close_store()
        self.open_store()
        after = self.post("view", page="dashboard", after=before["version"])
        self.assertNotEqual(before["version"], after["version"])
        self.assertEqual(after["dashboard"]["tasks"], {"draft": 1})
        self.assertEqual(after["dashboard"]["runtime"]["requests"], 0)

    def test_dashboard_concurrent_responses_do_not_wake_viewers(self):
        version = self.service.version("dashboard")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: self.post("repos"), range(100)))
        with (patch.object(self.service, "command", side_effect=RuntimeError),
              patch.object(Handler, "log_error"), self.assertRaises(RuntimeError)):
            self.post("repos")
        sample = self.post("view", page="dashboard")
        self.assertEqual(sample["version"], version)
        runtime = sample["dashboard"]["runtime"]
        self.assertEqual((runtime["requests"], runtime["2xx"], runtime["5xx"]), (101, 100, 1))

    def test_dashboard_global_history_and_experiment_capacity(self):
        task = self.submit("Work")
        self.cmd("helper", message="Taskless")
        with self.store.db:
            self.store.claim(1)
            self.store.enqueue(task["id"], "experiment", task["revision"],
                               cluster=dict(deployment="ydb", min_hosts=1, labels=[]))
            self.store.enqueue(task["id"], "experiment", task["revision"])
            self.store.db.execute("UPDATE jobs SET retry_at=? WHERE stage='experiment'", (time() + 600,))
        self.cmd("remove-repo", repo=str(self.repo))
        self.cmd("config", allow_local_builds=False)
        self.cmd("halt")
        self.service.active = {1: (dict(stage="experiment"), None), 2: (dict(stage="experiment", cluster={}), None)}
        with (patch.object(self.store, "command", side_effect=AssertionError),
              patch.object(self.store, "chat", side_effect=AssertionError),
              patch.object(self.service, "cluster_snapshot", side_effect=AssertionError),
              patch("subprocess.run", side_effect=AssertionError)):
            snapshot = self.service.view(dict(page="dashboard", repo="ignored", task=task["id"]))
        self.service.active.clear()
        dashboard = snapshot["dashboard"]
        self.assertEqual((snapshot["tasks"], snapshot["detail"], snapshot["jobs"], snapshot["repositories"]),
                         ([], None, [], []))
        self.assertEqual(snapshot["counts"], dict(queued=3, waiting=0))
        self.assertTrue(snapshot["config"]["halted"])
        self.assertEqual((snapshot["active"], snapshot["build_slots"], dashboard["effective_build_slots"]), (2, 1, 0))
        self.assertEqual((snapshot["config"]["active_experiments"], dashboard["active_distributed"]), (2, 1))
        self.assertEqual((snapshot["config"]["queued_experiments"], dashboard["queued_distributed"]), (2, 1))
        self.assertEqual(dashboard["tasks"], {"active": 1})
        self.assertEqual(dashboard["turns"], dict(running=1, queued=3))
        self.assertEqual(dashboard["stages"], {"implement": {"running": 1}, "help": {"queued": 1},
                                               "experiment": {"queued": 2}})
        self.cmd("delete", task=task["id"])
        updated = self.service.view(dict(page="dashboard", after=snapshot["version"]))["dashboard"]
        self.assertEqual((updated["tasks"], updated["stages"]), ({}, {"help": {"queued": 1}}))

    def test_legacy_browser_edit_after_restart_cannot_overwrite_a_newer_draft(self):
        task = self.post("draft", title="Parser", criteria="Original")["id"]
        self.close_store()
        self.open_store()
        current = self.post("edit-draft", headers={"Origin": "http://localhost:8765"},
                            task=task, criteria="First", expected={"criteria": "Original"})
        version = self.service.version("tasks")
        # A reconnected old tab posts its patch to the CLI endpoint without originals.
        for headers in ({"Origin": "http://localhost:8765"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Mode": "cors"}):
            with self.subTest(headers=headers):
                error = self.post("edit", 400, headers=headers, task=task, title="New", criteria="Stale")
                self.assertIn("Copy your unsaved changes", error["error"])
                self.assertIn("reload", error["error"])
                self.assertEqual(self.store.task(task), current)
                self.assertEqual(self.service.version("tasks"), version)
        cli = self.post("edit", headers={"User-Agent": "Python-urllib/3.10"}, task=task, criteria="CLI")
        self.assertEqual(cli, {**current, "criteria": "CLI"})

    def test_legacy_browser_delete_after_restart_preserves_changed_and_submitted_drafts(self):
        edited = self.post("draft", title="Parser")["id"]
        submitted = self.post("draft", title="Compiler")["id"]
        self.close_store()
        self.open_store()
        browser = {"Origin": "http://localhost:8765"}
        for task in (edited, submitted):
            opening = self.post("view", headers=browser, task=task)["detail"]
            if task == submitted:
                self.post("submit", task=task)
            else:
                self.post("edit", task=task, criteria="Keep this change")
            before = self.post("view", task=task)
            # The old tab sends only the ID, even if submission won the race.
            for headers in (browser, {"Origin": "null"}, {"Sec-Fetch-Site": "same-origin"},
                            {"Sec-Fetch-Mode": "cors"}):
                with self.subTest(task=task, headers=headers):
                    error = self.post("delete", 400, headers=headers, task=task)
                    self.assertIn("reload", error["error"])
                    self.assertIn("review", error["error"])
            self.post("delete", 400, headers=browser, task=task, expected_draft_version=opening["draft_version"])
            if task == edited:
                self.post("delete", 400, headers=browser, task=task, expected_submitted=True)
                guard = {"expected_draft_version": before["detail"]["draft_version"]}
            else:
                self.post("delete", 400, headers=browser, task=task, expected_submitted=False)
                guard = {"expected_submitted": True}
            self.assertEqual(self.post("view", task=task), before)
            self.assertEqual(self.post("delete", headers=browser, task=task, **guard), {"id": task})

    def test_browser_draft_delete_and_unguarded_cli_and_api_delete(self):
        browser = {"Sec-Fetch-Site": "same-origin"}
        task = self.post("draft", title="Unchanged")["id"]
        version = self.post("view", headers=browser, task=task)["detail"]["draft_version"]
        self.assertEqual(self.post("delete", headers=browser, task=task, expected_draft_version=version), {"id": task})
        for headers in ({}, {"User-Agent": "Python-urllib/3.10"}):
            task = self.post("draft", title="Unguarded")["id"]
            self.assertEqual(self.post("delete", headers=headers, task=task), {"id": task})

    def test_large_draft_comparisons_fit_compatible_saves_and_recheck_reviewed_text(self):
        task = self.post("draft", title="Parser")["id"]
        originals = {key: char * (800 * 1024) for key, char in (("description", "D"), ("criteria", "C"))}
        for key, value in originals.items():
            self.post("edit-draft", task=task, **{key: value}, expected={key: ""})
        opening = self.post("view", task=task)["detail"]
        expected = opening["draft_guards"]
        self.assertEqual(expected.keys(), originals.keys())
        self.assertLess(len(json.dumps(expected)), 256)
        self.post("edit-draft", 400, task=task, criteria=expected["criteria"], expected={"criteria": ""})
        self.post("edit-draft", 400, task=task, criteria="Mine", expected={"criteria": {"sha256": ""}})
        shortened = {key: value[:300 * 1024] for key, value in originals.items()}
        for key, value in shortened.items():
            current = self.post("edit-draft", task=task, **{key: value}, expected={key: expected[key]})
        compatible = self.post("edit-draft", task=task, **shortened, expected=expected)
        self.assertEqual(compatible, current)

        patch = dict(task=task, title="New", criteria="Mine")
        conflict = self.post("edit-draft", 409, **patch, expected={"title": "Parser", "criteria": expected["criteria"]})
        self.assertEqual(conflict["conflicts"], {"criteria": shortened["criteria"]})
        self.assertEqual(self.store.task(task), current)
        newer = self.post("edit", task=task, criteria=shortened["criteria"] + "!")
        retry = self.post("edit-draft", 409, **patch, expected={"title": "Parser", **conflict["draft_guards"]})
        self.assertEqual(retry["conflicts"], {"criteria": newer["criteria"]})
        self.assertEqual(self.store.task(task), newer)
        saved = self.post("edit-draft", **patch, expected={"title": "Parser", **retry["draft_guards"]})
        self.assertEqual(saved, {**newer, "title": "New", "criteria": "Mine"})

    def test_browser_draft_http_preserves_exact_priorities_on_conflict_and_retry(self):
        post = self.post
        original = 2**53 + 1
        task = post("draft", title="Parser", priority=original)["id"]
        opening = post("view", task=task)["detail"]["priority"]
        self.assertEqual(opening, str(original))
        current = post("edit", task=task, priority=original - 1)
        self.assertEqual(current["priority"], original - 1)
        # A tab left open across a server upgrade can send a rounded JSON number.
        post("edit-draft", 400, task=task, priority=7, expected={"priority": original - 1})
        conflict = post("edit-draft", 409, task=task, title="New", priority=7,
                        expected={"title": "Parser", "priority": opening})
        self.assertEqual(conflict["conflicts"], {"priority": str(original - 1)})
        self.assertEqual(self.store.task(task), current)
        reviewed = conflict["conflicts"]
        for priority in (-(2**63), 2**63 - 1, original):
            saved = post("edit-draft", task=task, priority=str(priority), expected=reviewed)
            self.assertEqual(saved["priority"], str(priority))
            self.assertEqual(self.store.task(task)["priority"], priority)
            reviewed = {"priority": saved["priority"]}
        for invalid in ("7.5", str(2**63), str(-2**63 - 1)):
            post("edit-draft", 400, task=task, priority=invalid, expected=reviewed)
        saved = post("edit-draft", task=task, priority=7, expected={"priority": opening})
        self.assertEqual(saved["priority"], 7)

    def test_browser_draft_edit_requires_complete_comparison_and_uses_effective_values(self):
        task = self.cmd("draft", title="Old", description="Derived")["id"]
        saved = self.cmd("edit", task=task, title="Derived", revision="feature", branch="area/name/test")
        for comparison in ({}, {"expected": None}, {"expected": {}}, {"expected": {"title": 1}},
                           {"expected": {"title": "Old", "criteria": ""}}):
            with self.subTest(comparison=comparison), self.assertRaises(Invalid):
                self.cmd("edit-draft", task=task, title="Other", **comparison)
        self.assertEqual(self.store.task(task), saved)
        result = self.cmd("edit-draft", task=task, title="", revision=" feature ", branch="area/name/test",
                          expected={"title": "Old", "revision": None, "branch": None})
        self.assertEqual(result, saved)
        with self.assertRaises(DraftConflict) as conflict:
            self.cmd("edit-draft", task=task, title="", description="Different", revision="other",
                     expected={"title": "Old", "description": "Derived", "revision": None})
        self.assertEqual(conflict.exception.conflicts, {"title": "Derived", "revision": "feature"})
        self.assertEqual(self.store.task(task), saved)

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

    def test_auto_merge_is_an_opt_in_draft_setting(self):
        task = self.cmd("draft", title="Automatic merge settings")
        self.assertFalse(task["auto_merge"])
        self.assertNotIn("auto_merge", DRAFT_FIELDS)
        task = self.cmd("edit", task=task["id"], auto_merge=True)
        self.assertTrue(task["auto_merge"])
        with self.assertRaises(Invalid):
            self.cmd("submit", task=task["id"], auto_merge="false")
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "draft")
        self.assertFalse(self.cmd("submit", task=task["id"], auto_merge=False)["auto_merge"])
        task = self.cmd("draft", title="Enable on submission")
        self.assertTrue(self.cmd("submit", task=task["id"], auto_merge=True)["auto_merge"])

    def test_submit_checks_the_automatic_merge_setting_before_reserving_a_branch(self):
        for displayed in (False, True):
            with self.subTest(displayed=displayed):
                draft = self.cmd("draft", title="Review automatic merge", auto_merge=displayed)
                task_id = draft["id"]
                edited = self.cmd("edit", task=task_id, auto_merge=not displayed)
                with patch.object(self.ws, "checkout") as checkout:
                    with self.assertRaisesRegex(Invalid, "automatic merge setting has changed.*review"):
                        self.cmd("submit", task=task_id, expected_auto_merge=displayed)
                    checkout.assert_not_called()
                self.assertIsNone(self.store.branch_reservation(task_id))
                self.assertEqual(self.store.task(task_id), edited)
                self.assertEqual(self.cmd("show", task=task_id)["turns"], [])

                submitted = self.cmd("submit", task=task_id, expected_auto_merge=not displayed)
                self.assertEqual(submitted["auto_merge"], edited["auto_merge"])
                saved = self.cmd("show", task=task_id)
                self.assertEqual(saved["auto_merge"], edited["auto_merge"])
                self.assertEqual([turn["status"] for turn in saved["turns"]], ["queued"])

    def test_submit_requires_a_boolean_automatic_merge_expectation(self):
        task = self.cmd("draft", title="Check expectation")
        for invalid in (None, 0, "false"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(Invalid, "expected_auto_merge must be a boolean"):
                self.cmd("submit", task=task["id"], expected_auto_merge=invalid)
        self.assertEqual(self.cmd("jobs"), [])

    def test_submit_rechecks_automatic_merge_after_the_remote_probe(self):
        task_id = self.cmd("draft", title="Edit during submission", auto_merge=False)["id"]

        def change_draft(*args, **kwargs):
            self.cmd("edit", task=task_id, auto_merge=True)
            return {}

        with patch.object(Repository, "submission_heads", side_effect=change_draft):
            with self.assertRaisesRegex(Invalid, "draft changed during submission"):
                self.cmd("submit", task=task_id, expected_auto_merge=False)
        saved = self.cmd("show", task=task_id)
        self.assertEqual((saved["state"], saved["auto_merge"], saved["turns"]), ("draft", True, []))
        self.assertIsNone(self.store.branch_reservation(task_id))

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
        self.service.start()
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

    def test_generated_branch_uses_title_and_avoids_ref_namespace_conflicts(self):
        git(self.repo, "branch", "source")
        git(self.repo, "branch", "source-2/tasks")
        git(self.repo, "branch", "source-2/TASKS-2/other")
        git(self.repo, "branch", "source-2/tasks-3/improve-trim-admission/child")

        first = self.submit("Improve the TRIM admission!")
        second = self.submit("Improve TRIM admission!")
        fallback = self.submit("🚧")

        self.assertEqual(first["branch"], "source-2/tasks-3/improve-trim-admission-2")
        self.assertEqual(second["branch"], "source-2/tasks-3/improve-trim-admission-3")
        self.assertEqual(fallback["branch"], "source-2/tasks-3/task")
        for task in (first, second, fallback):
            self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/{task['branch']}"), task["base"])

    def test_generated_branch_shortens_the_feature(self):
        for title, feature in (
            ("Shorten the feature part in branch name", "shorten-feature-part-branch-name"),
            ("Improve synchronization for database snapshots on replicas", "improve-synchronization-database"),
            ("日" * 50, "日" * 40),
            ("The", "the"),
        ):
            with self.subTest(title=title):
                task = self.submit(title)
                branch = f"source/tasks/{feature}"
                self.assertEqual(task["branch"], branch)
                self.assertEqual(git(self.repo, "rev-parse", f"refs/heads/{branch}"), task["base"])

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
        with self.assertRaises(DraftConflict) as conflict:
            self.cmd("edit-draft", task=task["id"], criteria="Browser edit", expected={"criteria": task["criteria"]})
        saved = self.cmd("edit-draft", task=task["id"], priority=10, expected={"priority": task["priority"]})
        self.assertEqual(conflict.exception.conflicts, {"criteria": saved["criteria"]})
        self.assertEqual(saved["criteria"], "Parse lists.\nEmpty input returns an empty list.")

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
        self.assertFalse(worktree.exists())
        registrations = git(self.repo, "worktree", "list", "--porcelain").splitlines()
        self.assertNotIn(f"worktree {worktree}", registrations)
        self.assertNotIn(f"branch refs/heads/{task['branch']}", registrations)
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), branch["revision"])
        self.assertTrue(self.ws.task_worktree(compatible).is_dir())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), branch["revision"])
        self.assertEqual((self.repo / "feature").read_text(), "implemented\n")
        self.assertEqual([entry["id"] for entry in status()["branches"]], [compatible["id"]])
        with self.assertRaises(Invalid):
            self.cmd("merge-branch", **request)

    def add_python_module(self):
        (self.repo / "task_module.py").write_text("value = 1\n")
        (self.repo / ".gitignore").write_text("__pycache__/\n*.pyc\nsettings.local\n")
        git(self.repo, "add", ".gitignore", "task_module.py")
        git(self.repo, "commit", "-qm", "Add Python module")

    def test_manual_merge_cleans_up_after_python_checks(self):
        self.check_python_worktree_cleanup(automatic=False)

    def test_automatic_merge_cleans_up_after_python_checks(self):
        self.check_python_worktree_cleanup(automatic=True)

    def check_python_worktree_cleanup(self, *, automatic):
        self.add_python_module()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexec python3 -c 'import task_module'\n")
        hook.chmod(0o755)
        draft = self.cmd("draft", title="Run Python checks", auto_merge=automatic)
        task = self.cmd("submit", task=draft["id"])
        with patch.dict(os.environ, PYTHONDONTWRITEBYTECODE="", PYTHONPYCACHEPREFIX=""):
            self.service.start()
            self.wait_idle()
        if not automatic:
            revision = self.store.task(task["id"])["revision"]
            self.cmd("merge-branch", repo="source", task=task["id"], revision=revision, base="main", project=None)
        merged = self.store.task(task["id"])
        self.assertEqual(merged["state"], "merged", self.cmd("jobs"))
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), merged["revision"])
        self.assertFalse(self.ws.task_worktree(task).exists())
        registrations = git(self.repo, "worktree", "list", "--porcelain").splitlines()
        self.assertNotIn(f"branch refs/heads/{task['branch']}", registrations)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin filesystem attributes")
    def test_apfs_identity_survives_rename(self):
        # Determine support independently so a broken decoder cannot skip the test.
        device = subprocess.check_output(["df", "-P", self.root], text=True).splitlines()[-1].split()[0]
        mounts = subprocess.check_output(["/sbin/mount"], text=True).splitlines()
        mount, = (line for line in mounts if line.startswith(device + " on "))
        options = mount.rsplit(" (", 1)[1].rstrip(")").split(", ")
        if options[0] != "apfs" or "local" not in options:
            self.skipTest("Temporary directory is not on local APFS")
        path = self.root / "directory"
        path.mkdir()
        with pinned_directory(path) as directory:
            uuid, created_ns = apfs_identity(directory)
        self.assertRegex(uuid, "^[0-9a-f]{32}$")
        self.assertNotEqual(int(uuid, 16), 0)
        self.assertAlmostEqual(created_ns / 1_000_000_000, path.stat().st_birthtime, places=5)
        moved = path.rename(self.root / "renamed")
        with pinned_directory(moved) as directory:
            self.assertEqual(apfs_identity(directory), (uuid, created_ns))

    @patch("zavod.workspace.apfs_identity", return_value=APFS_IDENTITY)
    def test_apfs_renumbering_across_restart_cleanup_and_restoration(self, identity):
        task = self.start_paused_author()
        self.cmd("halt")
        self.wait(lambda: not self.service.active)
        self.close_store()
        path = self.ws.task_worktree(task)
        record = self.ws.worktree_record(task)
        fields = json.loads(record.read_text())
        self.assertEqual((fields["volume_uuid"], fields["created_ns"]), APFS_IDENTITY)
        fields["device"] += 1  # Only the persisted device changed relative to the live mount.
        record.write_text(json.dumps(fields))
        self.ws = Workspace(self.ws.state)
        self.open_store()
        self.service.start()
        self.cmd("resume")
        self.wait_idle()
        self.assertEqual(git(path, "show", "HEAD:partial"), "saved")
        self.assertEqual(json.loads(record.read_text()), fields)

        git(self.repo, "merge", "--no-edit", task["branch"])
        identity.return_value = ("f" * 32, fields["created_ns"])
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
            kept = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(kept["outcome"], "kept")
        self.assertIn("APFS", kept["reason"])
        self.assertEqual((path / "partial").read_text(), "saved")
        identity.return_value = APFS_IDENTITY

        def late_save(checkout, base, **kwargs):
            result = check_merge_checkout(checkout, base, **kwargs)
            if checkout != path:
                (checkout / "partial").write_text("late edit")
            return result

        with (patch("zavod.repositories.check_merge_checkout", late_save),
              self.assertLogs("zavod.service", level="WARNING")):
            self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "kept")
        self.assertEqual((path / "partial").read_text(), "late edit")
        self.assertEqual(registered_worktree(Path(fields["registration"])), path)
        self.assertEqual(json.loads(record.read_text()), fields)
        git(path, "restore", "partial")
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "removed")
        self.assertFalse(path.exists())
        self.assertFalse(Path(fields["registration"]).exists())
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "absent")

    def prepare_owned_worktree(self, identity):
        task = self.submit("Verify ownership")
        job = dict(stage="implement", revision=task["revision"], merge_target=None)
        with patch("zavod.workspace.apfs_identity", return_value=identity):
            path = self.ws.prepare(task, job, git)
        (path / "notes").write_text("private")
        return task, path, self.ws.worktree_record(task)

    def test_apfs_rejects_missing_or_changed_identity_even_on_same_device(self):
        task, path, record = self.prepare_owned_worktree(APFS_IDENTITY)
        original = json.loads(record.read_text())
        uuid, created_ns = APFS_IDENTITY
        partial = original.copy()
        del partial["created_ns"]
        for fields, identity in (
            (original, None), (original, ("f" * 32, created_ns)), (original, (uuid, created_ns + 1)),
            (dict(original, inode=original["inode"] + 1), APFS_IDENTITY), (partial, APFS_IDENTITY),
            (dict(original, volume_uuid=None, created_ns=None), APFS_IDENTITY),
            (dict(original, created_ns=float(created_ns)), APFS_IDENTITY),
        ):
            with (self.subTest(fields=fields, identity=identity),
                  patch("zavod.workspace.apfs_identity", return_value=identity)):
                record.write_text(json.dumps(fields))
                with self.assertRaises(Invalid) as failure:
                    self.ws.worktree_owner(task, path, git)
                self.assertIn(str(path), str(failure.exception))
                self.assertIn("git worktree list --porcelain", str(failure.exception))
                self.assertEqual(json.loads(record.read_text()), fields)
                self.assertEqual((path / "notes").read_text(), "private")

    def test_apfs_renumbering_still_requires_git_ownership(self):
        task, path, record = self.prepare_owned_worktree(APFS_IDENTITY)
        fields = json.loads(record.read_text())
        fields["device"] += 1
        record.write_text(json.dumps(fields))
        registration = Path(fields["registration"])
        for name, value in (("locked", "private"), ("zavod-owner", "other"), ("gitdir", str(self.root / "other/.git"))):
            with self.subTest(name=name), patch("zavod.workspace.apfs_identity", return_value=APFS_IDENTITY):
                evidence = registration / name
                original = evidence.read_bytes() if evidence.exists() else None
                evidence.write_text(value)
                with self.assertRaises(Invalid):
                    self.ws.worktree_owner(task, path, git)
                self.assertEqual(evidence.read_text(), value)
                self.assertEqual(json.loads(record.read_text()), fields)
                self.assertEqual((path / "notes").read_text(), "private")
                if original is None:
                    evidence.unlink()
                else:
                    evidence.write_bytes(original)

    def test_apfs_upgrade_requires_strict_legacy_match_and_preserves_token(self):
        task, path, record = self.prepare_owned_worktree(None)
        original = json.loads(record.read_text())
        self.assertEqual(set(original), {"device", "inode", "registration", "token"})
        registration = Path(original["registration"])
        marker = registration / "zavod-owner"
        record.write_text(json.dumps(dict(original, device=original["device"] + 1)))
        mismatched = record.read_bytes()
        for identity in (None, APFS_IDENTITY):
            with patch("zavod.workspace.apfs_identity", return_value=identity), self.assertRaises(Invalid):
                self.ws.worktree_owner(task, path, git)
            self.assertEqual(record.read_bytes(), mismatched)
        record.write_text(json.dumps(original))
        with patch("zavod.workspace.apfs_identity", return_value=APFS_IDENTITY):
            marker.write_text("another owner")
            with self.assertRaises(Invalid):
                self.ws.worktree_owner(task, path, git)
            self.assertEqual(json.loads(record.read_text()), original)
            marker.write_text(original["token"])
            self.ws.worktree_owner(task, path, git)
        self.assertEqual(json.loads(record.read_text()), dict(original, volume_uuid=APFS_IDENTITY[0],
                                                              created_ns=APFS_IDENTITY[1]))
        self.assertEqual(marker.read_text(), original["token"])
        self.assertEqual((path / "notes").read_text(), "private")

    def test_apfs_upgrade_rechecks_pinned_checkout_and_record_before_publication(self):
        task, path, record = self.prepare_owned_worktree(None)
        original = record.read_bytes()
        registration = Path(json.loads(original)["registration"])
        saved = self.root / "saved"

        def replace_checkout(directory):
            if (registration / "locked").exists():
                path.rename(saved)
                shutil.copytree(saved, path)
            return APFS_IDENTITY

        with patch("zavod.workspace.apfs_identity", replace_checkout), self.assertRaises(Invalid):
            self.ws.worktree_owner(task, path, git)
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual((saved / "notes").read_text(), "private")
        path.rename(self.root / "replacement")
        saved.rename(path)
        changed = json.dumps(dict(json.loads(original), token="a" * 32))

        def replace_record(directory):
            if (registration / "locked").exists():
                record.write_text(changed)
            return APFS_IDENTITY

        with patch("zavod.workspace.apfs_identity", replace_record), self.assertRaises(Invalid):
            self.ws.worktree_owner(task, path, git)
        self.assertEqual(record.read_text(), changed)
        self.assertFalse((registration / "locked").exists())

    def test_retry_merged_cleanup_preserves_old_bytecode_until_cleared(self):
        self.add_python_module()
        task = self.submit("Old Python checkout")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        # Simulate a checkout from before Zavod recorded ownership.
        self.ws.worktree_record(task).unlink()
        (Path(git(worktree, "rev-parse", "--absolute-git-dir")) / "zavod-owner").unlink()
        subprocess.run([sys.executable, "-E", "-c", "import task_module"], cwd=worktree, check=True)
        cache, = (worktree / "__pycache__").glob("task_module.*.pyc")
        contents = cache.read_bytes()
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertEqual(git(worktree, "ls-files", "--others"), str(cache.relative_to(worktree)))
        git(self.repo, "merge", "--no-edit", task["branch"])
        with self.assertLogs("zavod.service", level="WARNING") as warnings:
            self.cmd("repository-status", repo="source")
            kept = self.cmd("cleanup-worktree", task=task["id"])
        self.assertIn(cache.name, warnings.output[0])
        self.assertEqual(kept["outcome"], "kept")
        self.assertIn(cache.name, kept["reason"])
        self.assertEqual(cache.read_bytes(), contents)
        merged = self.cmd("show", task=task["id"])
        self.assertEqual(merged["state"], "merged")
        cache.unlink()
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "removed")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "absent")
        self.assertEqual(self.cmd("show", task=task["id"]), merged)
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), merged["revision"])

    def test_cleanup_retry_rejects_unmerged_tasks_and_rechecks_after_waiting(self):
        task = self.submit("Delete during retry")
        worktree = self.ws.task_worktree(task)
        with self.assertRaises(Invalid):
            self.cmd("cleanup-worktree", task=task["id"])
        self.service.start()
        self.wait_idle()
        with self.assertRaises(Invalid):
            self.cmd("cleanup-worktree", task=task["id"])
        git(self.repo, "worktree", "lock", str(worktree))
        git(self.repo, "merge", "--no-edit", task["branch"])
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        git(self.repo, "worktree", "unlock", str(worktree))

        @contextmanager
        def delete_before_lock():
            self.cmd("delete", task=task["id"])
            yield

        with (patch.dict(self.service.repository_locks, {str(self.repo): delete_before_lock()}),
              self.assertLogs("zavod.service", level="WARNING")):
            self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "kept")
        with self.assertRaises(Invalid):
            self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(git(worktree, "branch", "--show-current"), task["branch"])

    def test_cleanup_retry_preserves_replaced_checkout_and_late_branch_switch(self):
        task = self.submit("Keep another checkout")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        blocker = worktree / "notes"
        blocker.write_text("local")
        git(self.repo, "merge", "--no-edit", task["branch"])
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        blocker.unlink()
        saved = self.root / "saved"
        git(self.repo, "worktree", "move", str(worktree), str(saved))
        git(self.repo, "clone", "-q", "--branch", task["branch"], str(self.repo), str(worktree))
        with self.assertLogs("zavod.service", level="WARNING"):
            self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "kept")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), git(saved, "rev-parse", "HEAD"))
        worktree.rename(self.root / "clone")
        git(self.repo, "worktree", "move", str(saved), str(worktree))

        def switch_after_check(checkout, base, **kwargs):
            result = check_merge_checkout(checkout, base, **kwargs)
            if checkout != worktree:
                git(checkout, "switch", "-qc", "local")
            return result

        with (patch("zavod.repositories.check_merge_checkout", side_effect=switch_after_check),
              self.assertLogs("zavod.service", level="WARNING")):
            self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "kept")
        self.assertEqual(git(worktree, "branch", "--show-current"), "local")
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")

    def test_cleanup_retry_preserves_a_replacement_on_the_same_branch_after_restart(self):
        task = self.submit("Keep a replacement linked checkout")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        (worktree / "notes").write_text("private")
        git(self.repo, "merge", "--no-edit", task["branch"])
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        merged = self.cmd("show", task=task["id"])
        self.close_store()
        self.open_store()

        saved = self.root / "saved"
        git(self.repo, "worktree", "move", str(worktree), str(saved))
        git(saved, "switch", "--detach")
        git(self.repo, "worktree", "add", str(worktree), task["branch"])
        registrations = git(self.repo, "worktree", "list", "--porcelain")
        with self.assertLogs("zavod.service", level="WARNING"):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(result["outcome"], "kept")
        self.assertIn("original", result["reason"])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), merged["revision"])
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")
        self.assertEqual((saved / "notes").read_text(), "private")
        self.assertEqual(self.cmd("show", task=task["id"]), merged)

        # A legacy task has no token. The replacement's private HEAD log
        # must not be mistaken for the original task's shared branch log.
        self.ws.worktree_record(task).unlink()
        with self.assertLogs("zavod.service", level="WARNING"):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(result["outcome"], "kept")
        self.assertIn("Cannot verify", result["reason"])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)

    def test_first_author_rejects_an_occupied_path_until_the_checkout_is_moved(self):
        task = self.submit("Occupied checkout")
        worktree = self.ws.task_worktree(task)
        git(self.repo, "worktree", "add", str(worktree), task["branch"])
        self.service.start()
        self.wait_idle()
        turn, = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual(turn["status"], "failed")
        self.assertNotIn("worktree lock --reason", turn["error"])
        self.assertFalse((worktree / "feature").exists())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), task["base"])

        saved = self.root / "saved"
        git(self.repo, "worktree", "move", str(worktree), str(saved))
        git(saved, "switch", "--detach")
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        git(self.repo, "merge", "--no-edit", task["branch"])
        self.cmd("repository-status", repo="source")
        self.assertEqual(self.store.task(task["id"])["state"], "merged")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(saved, "rev-parse", "HEAD"), task["base"])

    def test_interrupted_worktree_creation_preserves_work_until_checkout_is_released(self):
        self.check_interrupted_worktree_creation(design=False, extra_commit=True)

    def test_interrupted_design_worktree_creation_reports_recovery_with_untracked_work(self):
        self.check_interrupted_worktree_creation(design=True, extra_commit=False)

    def test_interrupted_design_worktree_creation_restores_assigned_revision_after_backup(self):
        self.check_interrupted_worktree_creation(design=True, extra_commit=True)

    def check_interrupted_worktree_creation(self, *, design, extra_commit):
        task = self.submit("Interrupted checkout", design=design)
        path = self.ws.task_worktree(task)
        with self.store.db:
            turn = self.store.claim(1)
        self.assertEqual(turn["stage"], "design" if design else "implement")

        def stop_after_add(checkout, *args, **kwargs):
            result = git(checkout, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                raise InterruptedError
            return result

        with self.assertRaises(InterruptedError):
            self.ws.prepare(task, turn, stop_after_add)
        self.close_store()
        self.assertEqual(self.ws.worktree_record(task).read_bytes(), b"")
        registration = Path(git(path, "rev-parse", "--absolute-git-dir"))
        lock = (registration / "locked").read_bytes()
        self.assertTrue(lock.startswith(b"Zavod creating worktree "))
        if extra_commit:
            (path / "notes").write_text("committed")
            git(path, "add", "notes")
            git(path, "commit", "-qm", "Save work before restart")
            (path / "notes").write_text("edited")
        revision = git(path, "rev-parse", "HEAD")
        (path / "draft").write_text("untracked")
        if not extra_commit:
            self.assertEqual(revision, turn["revision"])
            self.assertEqual(git(path, "status", "--porcelain"), "?? draft")
        refs = git(self.repo, "show-ref")
        worktrees = git(self.repo, "worktree", "list", "--porcelain")
        restore = None
        if design and extra_commit:
            restore = ["git", "-C", str(self.repo), "update-ref", "--no-deref",
                       "refs/heads/" + task["branch"], turn["revision"], revision]
        self.open_store()
        self.service.start()
        for attempt in (2, 3):
            if attempt == 3:
                self.cmd("retry", job=turn["id"])
            self.wait_idle()
            failed = self.store.job(turn["id"])
            self.assertEqual((failed["status"], failed["attempts"]), ("failed", attempt))
            message = failed["error"]
            for hint in (task["branch"], shlex.join(["git", "-C", str(self.repo), "worktree", "list", "--porcelain"]),
                         shlex.join(["git", "-C", str(path), "log", "--oneline"]),
                         shlex.join(["git", "-C", str(path), "status", "--ignored"]),
                         "Zavod creating worktree", "worktree unlock", "Back up commits", "edits", "worktree move",
                         "switch --detach", "Do not delete the task branch"):
                self.assertIn(hint, message)
            self.assertNotIn("worktree lock --reason", message)
            if restore:
                self.assertIn(f"assigned revision {turn['revision']}", message)
                self.assertIn(f"backup contains {revision}", message)
                self.assertIn(shlex.join(restore), message.splitlines())
            else:
                self.assertNotIn("update-ref", message)
            self.assertEqual(git(self.repo, "show-ref"), refs)
            self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), worktrees)
            self.assertEqual((registration / "locked").read_bytes(), lock)
            self.assertEqual(self.ws.worktree_record(task).read_bytes(), b"")
            self.assertFalse((registration / "zavod-owner").exists())
            if extra_commit:
                self.assertEqual((path / "notes").read_text(), "edited")
            self.assertEqual((path / "draft").read_text(), "untracked")
            self.assertFalse((path / "feature").exists())

        saved = self.root / "saved"
        git(self.repo, "branch", "backup", revision)
        git(self.repo, "worktree", "unlock", str(path))
        git(self.repo, "worktree", "move", str(path), str(saved))
        git(saved, "switch", "--detach")
        if restore:
            subprocess.run(restore, check=True)
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.store.task(task["id"])["state"], "delivered", self.cmd("jobs"))
        self.ws.read_worktree_owner(task).check_checkout(path, Path(git(path, "rev-parse", "--absolute-git-dir")))
        self.assertEqual(git(path, "rev-parse", "HEAD^"), turn["revision"] if design else revision)
        self.assertEqual(git(self.repo, "rev-parse", "backup"), revision)
        self.assertEqual(git(saved, "rev-parse", "HEAD"), revision)
        if extra_commit:
            self.assertEqual((saved / "notes").read_text(), "edited")
        self.assertEqual((saved / "draft").read_text(), "untracked")

    def test_legacy_design_approval_resumes_after_worktree_confirmation(self):
        draft = self.cmd("draft", title="Upgrade during design review", human_design_review=True)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        proposal = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual(proposal["stage"], "human_design_review")
        self.reopen_without_worktree_owner(task)
        self.cmd("review-design", task=task["id"], job=proposal["id"], decision="approve")
        self.service.start()
        self.confirm_legacy_worktree(task)
        git(self.repo, "merge", "--no-edit", task["branch"])
        self.cmd("repository-status", repo="source")
        self.assertEqual(self.store.task(task["id"])["state"], "merged")
        self.assertFalse(self.ws.task_worktree(task).exists())

    def test_legacy_interrupted_author_resumes_with_partial_work_after_confirmation(self):
        task = self.start_paused_author()
        self.cmd("halt")
        self.wait(lambda: not self.service.active)
        self.reopen_without_worktree_owner(task)
        self.service.start()
        self.cmd("resume")
        self.confirm_legacy_worktree(task)
        self.assertEqual(git(self.repo, "show", f"{task['branch']}:partial"), "saved")

    def claim_first_review(self, task):
        with self.store.db:
            author = self.store.claim(1)
        result, revision = self.runner.run(self.store.context(author), Control())
        with self.store.db:
            self.store.finish(author, result, revision)
            review = self.store.claim(1)
        self.assertEqual((review["task"], review["stage"]), (task["id"], "code_review"))
        return review

    def test_legacy_review_after_conflict_resolution_resumes_after_confirmation(self):
        task = self.submit("Upgrade after reconciliation")
        review = self.claim_first_review(task)
        (self.repo / "feature").write_text("incoming\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflicting main change")
        target = git(self.repo, "rev-parse", "HEAD")
        with self.store.db:
            self.store.finish(review, dict(action="approve", message="Ready"), review["revision"],
                              delivery_conflict_target=target)
            resolution = self.store.claim(1)
        result, revision = self.runner.run(self.store.context(resolution), Control())
        with self.store.db:
            self.store.finish(resolution, result, revision)
        self.assertEqual(self.store.task(task["id"])["base"], target)
        self.reopen_without_worktree_owner(task, head=revision)
        self.service.start()
        self.confirm_legacy_worktree(task, stage="code_review")
        self.assertEqual(self.store.task(task["id"])["revision"], revision)
        self.assertEqual(git(self.repo, "show", f"{revision}:feature"), "implemented\nincoming")

    def test_legacy_interrupted_second_checkpoint_resumes_after_confirmation(self):
        task = self.submit("Upgrade during rework")
        review = self.claim_first_review(task)
        self.cmd("issue", task=task["id"], message="Revise feature")
        with self.store.db:
            self.store.finish(review, dict(action="approve", message="Ready"), review["revision"])
            rework = self.store.claim(1)
        _, revision = self.runner.run(self.store.context(rework), Control())
        # Stop after the Git commit but before the database handoff.
        self.assertNotEqual(revision, review["revision"])
        self.assertEqual(self.store.task(task["id"])["revision"], review["revision"])
        path = self.ws.task_worktree(task)
        (path / "partial").write_text("saved")
        self.reopen_without_worktree_owner(task, head=revision)
        self.service.start()
        self.confirm_legacy_worktree(task)
        delivered = self.store.task(task["id"])["revision"]
        self.assertEqual(self.store.job(rework["id"])["result_revision"], delivered)
        self.assertEqual(git(path, "rev-parse", f"{delivered}^"), revision)
        self.assertEqual(git(path, "show", f"{delivered}:feature"), "revised")
        self.assertEqual(git(path, "show", f"{delivered}:partial"), "saved")

    def test_legacy_confirmation_does_not_transfer_to_a_replacement(self):
        task = self.start_paused_author()
        self.cmd("halt")
        self.wait(lambda: not self.service.active)
        self.reopen_without_worktree_owner(task)
        self.service.start()
        self.cmd("resume")
        turn, command = self.legacy_confirmation_request(task)
        path = self.ws.task_worktree(task)
        saved = self.root / "saved"
        git(self.repo, "worktree", "move", str(path), str(saved))
        git(saved, "switch", "--detach")
        git(self.repo, "worktree", "add", str(path), task["branch"])
        subprocess.run(command, check=True)
        registrations = git(self.repo, "worktree", "list", "--porcelain")
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.store.job(turn["id"])["status"], "failed")
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertFalse(self.ws.worktree_record(task).exists())
        self.assertFalse((path / "feature").exists())
        self.assertEqual((saved / "partial").read_text(), "saved")

    def reopen_without_worktree_owner(self, task, *, head=None):
        self.close_store()
        path = self.ws.task_worktree(task)
        self.assertEqual(git(path, "rev-parse", "HEAD"), head or task["base"])
        self.ws.worktree_record(task).unlink()
        (Path(git(path, "rev-parse", "--absolute-git-dir")) / "zavod-owner").unlink()
        self.open_store()

    def legacy_confirmation_request(self, task, *, stage="implement"):
        self.wait_idle()
        turn = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((turn["stage"], turn["status"]), (stage, "failed"))
        path = self.ws.task_worktree(task)
        self.assertFalse(self.ws.worktree_record(task).exists())
        if git(path, "rev-parse", "HEAD") == task["base"]:
            self.assertFalse((path / "feature").exists())
        command = shlex.split(turn["error"].splitlines()[-1])
        self.assertEqual(command[:6], ["git", "-C", str(self.repo), "worktree", "lock", "--reason"])
        self.assertEqual(command[7:], [str(path)])
        return turn, command

    def confirm_legacy_worktree(self, task, *, stage="implement"):
        turn, command = self.legacy_confirmation_request(task, stage=stage)
        subprocess.run(command, check=True)
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.store.task(task["id"])["state"], "delivered", self.cmd("jobs"))
        path = self.ws.task_worktree(task)
        self.ws.read_worktree_owner(task).check_checkout(path, Path(git(path, "rev-parse", "--absolute-git-dir")))

    def test_first_author_retry_does_not_claim_a_replacement_after_worktree_add(self):
        task = self.submit("Keep the replacement checkout")
        worktree = self.ws.task_worktree(task)

        def replace_after_add(checkout, *args, **kwargs):
            result = git(checkout, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                git(self.repo, "worktree", "unlock", str(worktree))
                git(self.repo, "worktree", "remove", str(worktree))
                git(self.repo, "worktree", "add", str(worktree), task["branch"])
            return result

        with patch("zavod.runner.git", replace_after_add):
            self.service.start()
            self.wait_idle()
        turn, = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual(turn["status"], "failed")
        registration = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        registrations = git(self.repo, "worktree", "list", "--porcelain")
        self.close_store()
        self.ws = Workspace(self.ws.state)
        self.open_store()
        self.cmd("retry", job=turn["id"])
        with patch.object(self.runner, "invoke", wraps=self.runner.invoke) as invoke:
            self.service.start()
            self.wait_idle()
            invoke.assert_not_called()
        retried, = self.cmd("show", task=task["id"])["turns"]
        self.assertEqual((retried["status"], retried["attempts"]), ("failed", 2))
        self.assertFalse((worktree / "feature").exists())
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)

        # Even matching historical checkpoint evidence cannot undo the failed creation.
        (worktree / "feature").write_text("private\n")
        git(worktree, "add", "feature")
        git(worktree, "commit", "-qm", f"Task {task['id']}: {task['title']}")
        revision = git(worktree, "rev-parse", "HEAD")
        self.assertTrue(self.ws.has_legacy_checkpoint(dict(task, revision=revision), worktree, registration, git))
        with self.assertRaises(Invalid):
            self.service.clean_task_checkout(dict(task, revision=revision), worktree, None)
        self.assertFalse((registration / "zavod-owner").exists())
        self.assertEqual(registered_worktree(registration), worktree)
        self.assertEqual((worktree / "feature").read_text(), "private\n")

    def test_review_does_not_claim_a_replacement_after_worktree_add(self):
        self.check_replacement_after_worktree_add(locked=False)

    def test_review_preserves_a_replacement_lock_after_worktree_add(self):
        self.check_replacement_after_worktree_add(locked=True)

    def check_replacement_after_worktree_add(self, *, locked):
        task = self.submit("Recreate the review checkout")
        self.service.start()
        self.wait_idle()
        task = self.store.task(task["id"])
        worktree = self.ws.task_worktree(task)
        registration = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        owner = self.ws.read_worktree_owner(task)
        git(self.repo, "worktree", "remove", str(worktree))
        review = dict(stage="code_review", revision=task["revision"], merge_target=None)

        def replace_after_add(checkout, *args, **kwargs):
            result = git(checkout, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                # Replace even a locked checkout before prepare can pin either directory.
                if (registration / "locked").exists():
                    git(self.repo, "worktree", "unlock", str(worktree))
                git(self.repo, "worktree", "remove", str(worktree))
                git(self.repo, "worktree", "add", str(worktree), task["branch"])
                if locked:
                    git(self.repo, "worktree", "lock", "--reason", "private", str(worktree))
            return result

        with self.assertRaises(Invalid):
            self.ws.prepare(task, review, replace_after_add)
        self.assertEqual(self.ws.read_worktree_owner(task), owner)
        self.assertEqual(Path(git(worktree, "rev-parse", "--absolute-git-dir")), registration)
        self.assertFalse((registration / "zavod-owner").exists())
        if locked:
            self.assertEqual((registration / "locked").read_text().strip(), "private")
            git(self.repo, "worktree", "unlock", str(worktree))
        git(self.repo, "merge", "--no-edit", task["branch"])
        registrations = git(self.repo, "worktree", "list", "--porcelain")
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(result["outcome"], "kept")
        self.assertEqual(self.store.task(task["id"])["state"], "merged")
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), task["revision"])
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")

    def test_legacy_cleanup_preserves_a_replacement_before_recording_ownership(self):
        self.check_legacy_replacement(registration_only=False)

    def test_legacy_cleanup_preserves_a_replaced_registration_for_the_same_directory(self):
        self.check_legacy_replacement(registration_only=True)

    def check_legacy_replacement(self, *, registration_only):
        task = self.submit("Replace a legacy checkout")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        registration = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        self.ws.worktree_record(task).unlink()
        (registration / "zavod-owner").unlink()
        git(self.repo, "merge", "--no-edit", task["branch"])
        blocker = worktree / "notes"
        blocker.write_text("local")
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        blocker.unlink()
        merged = self.cmd("show", task=task["id"])
        self.assertEqual(merged["state"], "merged")
        record = self.ws.record_worktree
        registrations = None

        def replace_before_record(*args, **kwargs):
            nonlocal registrations
            if registration_only:
                saved = registration.rename(self.root / "saved")
                shutil.copytree(saved, registration)
            else:
                git(self.repo, "worktree", "remove", str(worktree))
                git(self.repo, "worktree", "add", str(worktree), task["branch"])
            self.assertEqual(Path(git(worktree, "rev-parse", "--absolute-git-dir")), registration)
            registrations = git(self.repo, "worktree", "list", "--porcelain")
            return record(*args, **kwargs)

        with (patch.object(self.ws, "record_worktree", replace_before_record),
              self.assertLogs("zavod.service", level="WARNING")):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertIsNotNone(registrations)
        self.assertEqual(result["outcome"], "kept")
        self.assertFalse(self.ws.worktree_record(task).exists())
        self.assertFalse((registration / "zavod-owner").exists())
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), merged["revision"])
        self.assertEqual(self.cmd("show", task=task["id"]), merged)

    def test_cleanup_preserves_a_replacement_at_the_isolation_move(self):
        self.check_cleanup_replacement(deregister=False)

    def test_cleanup_preserves_a_replacement_at_deregistration(self):
        self.check_cleanup_replacement(deregister=True)

    def test_cleanup_preserves_a_replacement_at_gitfile_removal(self):
        (self.repo / "nested").mkdir()
        (self.repo / "nested/file").write_text("original")
        git(self.repo, "add", "nested/file")
        git(self.repo, "commit", "-qm", "Include a nested file")
        task = self.submit("Replace the isolated directory at the last write")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        registration = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        link = (worktree / ".git").read_bytes()
        git(self.repo, "merge", "--no-edit", task["branch"])
        blocker = worktree / "notes"
        blocker.touch()
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        blocker.unlink()
        merged = self.cmd("show", task=task["id"])
        other = self.root / "other"
        git(self.repo, "worktree", "add", "--detach", str(other), task["base"])
        (other / "nested/file").write_text("other edit")
        (self.repo / ".git/info/exclude").write_text("settings.local\n")
        (other / "settings.local").write_text("private")
        other_registration = Path(git(other, "rev-parse", "--absolute-git-dir"))
        saved = self.root / "saved"
        isolated = None
        other_link = None
        rename = os.rename

        def replace_at_gitfile(source, target, **kwargs):
            nonlocal isolated, other_link
            if Path(source).name == ".git" and isolated is None:
                isolated = registered_worktree(registration)
                isolated.rename(saved)
                # A filesystem mover need not respect Git's worktree lock.
                other.rename(isolated)
                (other_registration / "gitdir").write_bytes(os.fsencode(isolated / ".git") + b"\n")
                other_link = (isolated / ".git").read_bytes()
            return rename(source, target, **kwargs)

        with patch("os.rename", replace_at_gitfile), self.assertLogs("zavod.service", level="WARNING"):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertIsNotNone(isolated)
        self.assertEqual(result["outcome"], "kept")
        self.assertEqual((isolated / ".git").read_bytes(), other_link)
        self.assertEqual(registered_worktree(other_registration), isolated)
        self.assertEqual(git(isolated, "rev-parse", "HEAD"), task["base"])
        self.assertEqual((isolated / "settings.local").read_text(), "private")
        self.assertEqual((isolated / "nested/file").read_text(), "other edit")
        self.assertFalse((isolated / "feature").exists())
        self.assertEqual((saved / ".git").read_bytes(), link)
        self.assertEqual((saved / "nested/file").read_text(), "original")
        self.assertEqual((saved / "feature").read_text(), "implemented\n")
        self.assertEqual(self.cmd("show", task=task["id"]), merged)

    def check_cleanup_replacement(self, *, deregister):
        task = self.submit("Replace a checkout during cleanup")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        registration = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        (self.repo / ".git/info/exclude").write_text("settings.local\n")
        git(self.repo, "merge", "--no-edit", task["branch"])
        git(self.repo, "worktree", "lock", str(worktree))
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        git(self.repo, "worktree", "unlock", str(worktree))
        merged = self.cmd("show", task=task["id"])
        saved = self.root / "saved"
        rename = Path.rename
        replacement = None
        registrations = None

        def replace_before_rename(source, destination):
            nonlocal replacement, registrations
            if replacement is None and source == (registration if deregister else worktree):
                replacement = registered_worktree(registration)
                # Simulate a competing mover already past Git's lock check.
                git(self.repo, "worktree", "unlock", str(replacement))
                if deregister:
                    self.assertFalse(replacement.exists())
                    git(self.repo, "worktree", "remove", str(replacement))
                    # Reuse even the original administrative directory name.
                    temporary = self.root / registration.name
                    git(self.repo, "worktree", "add", str(temporary), task["branch"])
                    git(self.repo, "worktree", "move", str(temporary), str(replacement))
                    self.assertEqual(Path(git(replacement, "rev-parse", "--absolute-git-dir")), registration)
                else:
                    git(self.repo, "worktree", "move", str(worktree), str(saved))
                    git(saved, "switch", "--detach")
                    git(self.repo, "worktree", "add", str(worktree), task["branch"])
                (replacement / "settings.local").write_text("private")
                registrations = git(self.repo, "worktree", "list", "--porcelain")
            return rename(source, destination)

        with (patch.object(Path, "rename", replace_before_rename),
              self.assertLogs("zavod.service", level="WARNING")):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertIsNotNone(replacement)
        self.assertEqual(result["outcome"], "kept")
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual((replacement / "settings.local").read_text(), "private")
        self.assertEqual((replacement / "feature").read_text(), "implemented\n")
        self.assertEqual(git(replacement, "rev-parse", "HEAD"), merged["revision"])
        if not deregister:
            self.assertEqual((saved / "feature").read_text(), "implemented\n")
            self.assertEqual(list(worktree.parent.iterdir()), [worktree])
        self.assertEqual(self.cmd("show", task=task["id"]), merged)

    def test_cleanup_rechecks_ownership_after_isolation(self):
        task = self.submit("Replace the checkout during cleanup")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        git(self.repo, "merge", "--no-edit", task["branch"])
        saved = self.root / "saved"
        isolated = None

        def replace_after_check(checkout, base, **kwargs):
            nonlocal isolated
            result = check_merge_checkout(checkout, base, **kwargs)
            if base == task["branch"] and checkout != worktree:
                isolated = checkout
                git(self.repo, "worktree", "move", str(checkout), str(saved))
                git(saved, "switch", "--detach")
                git(self.repo, "worktree", "add", str(checkout), task["branch"])
            return result

        with (patch("zavod.repositories.check_merge_checkout", side_effect=replace_after_check),
              self.assertLogs("zavod.service", level="WARNING")):
            self.cmd("repository-status", repo="source")
        self.assertIsNotNone(isolated)
        self.assertFalse(worktree.exists())
        registrations = git(self.repo, "worktree", "list", "--porcelain")
        for checkout in (saved, isolated):
            self.assertIn(f"worktree {checkout}\n", registrations)
            self.assertEqual((checkout / "feature").read_text(), "implemented\n")
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_cleanup_retry_reports_failed_restoration(self):
        task = self.submit("Lock the isolated checkout")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        git(self.repo, "merge", "--no-edit", task["branch"])

        def lock_after_move(checkout, base, **kwargs):
            result = check_merge_checkout(checkout, base, **kwargs)
            if base == task["branch"] and checkout != worktree:
                git(self.repo, "worktree", "lock", str(checkout))
            return result

        with (patch("zavod.repositories.check_merge_checkout", side_effect=lock_after_move),
              self.assertLogs("zavod.service", level="WARNING")):
            self.cmd("repository-status", repo="source")
        isolated, = worktree.parent.iterdir()
        self.assertFalse(worktree.exists())
        with self.assertLogs("zavod.service", level="WARNING"):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(result["outcome"], "kept")
        self.assertIn(str(isolated), result["reason"])
        self.assertIn("locked", result["reason"])
        self.assertEqual((isolated / "feature").read_text(), "implemented\n")
        self.assertIn("locked", git(self.repo, "worktree", "list", "--porcelain"))
        git(self.repo, "worktree", "unlock", str(isolated))
        git(self.repo, "worktree", "move", str(isolated), str(worktree))
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "removed")

    def test_cleanup_retry_reports_failed_deregistration(self):
        task = self.submit("Leave only a Git registration")
        self.service.start()
        self.wait_idle()
        worktree = self.ws.task_worktree(task)
        git(self.repo, "merge", "--no-edit", task["branch"])
        isolated = None

        def fail_remove(checkout, owner, worktree_lock):
            nonlocal isolated
            isolated = checkout
            raise Invalid("Simulated deregistration failure")

        with (patch("zavod.repositories.deregister_worktree", fail_remove),
              self.assertLogs("zavod.service", level="WARNING")):
            self.cmd("repository-status", repo="source")
        self.assertIsNotNone(isolated)
        self.assertFalse(worktree.exists())
        self.assertFalse(isolated.exists())
        self.close_store()
        self.open_store()
        with self.assertLogs("zavod.service", level="WARNING"):
            result = self.cmd("cleanup-worktree", task=task["id"])
        self.assertEqual(result["outcome"], "kept")
        self.assertIn(str(isolated), result["reason"])
        self.assertIn("registration", result["reason"])
        self.assertIn(f"worktree {isolated}\n", git(self.repo, "worktree", "list", "--porcelain"))
        git(self.repo, "worktree", "remove", "--", str(isolated))
        self.assertEqual(self.cmd("cleanup-worktree", task=task["id"])["outcome"], "absent")
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), result["revision"])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_merge_preserves_a_task_worktree_advanced_during_integration(self):
        task = self.submit("Follow-up during merge")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        integrate = Repository.integrate

        def advance_after_merge(*args, **kwargs):
            result = integrate(*args, **kwargs)
            git(worktree, "commit", "--allow-empty", "-qm", "Start follow-up")
            return result

        with (patch.object(Repository, "integrate", autospec=True, side_effect=advance_after_merge),
              self.assertLogs("zavod.service", level="WARNING")):
            result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved, base="main", project=None)
        self.assertEqual(result, {"revision": approved})
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertEqual(git(worktree, "rev-parse", "HEAD^"), approved)

    def test_merge_preserves_an_ignored_file_saved_after_the_worktree_check(self):
        self.check_ignored_save_during_cleanup(after_move=False)

    def test_merge_preserves_an_ignored_file_saved_through_an_open_directory_after_the_final_check(self):
        self.check_ignored_save_during_cleanup(after_move=True)

    def check_ignored_save_during_cleanup(self, *, after_move):
        task = self.submit("Save settings during cleanup")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        (self.repo / ".git/info/exclude").write_text("settings.local\n")
        settings = worktree / "settings.local"
        directory = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)

        def save_after_check(checkout, base, **kwargs):
            result = check_merge_checkout(checkout, base, **kwargs)
            if checkout == worktree and not after_move:
                settings.write_text("private")
            elif base == task["branch"] and checkout != worktree:
                self.assertFalse(worktree.exists())
                if after_move:
                    descriptor = os.open(settings.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd=directory)
                    with os.fdopen(descriptor, "w") as stream:
                        stream.write("private")
            return result

        with (patch("zavod.repositories.check_merge_checkout", side_effect=save_after_check),
              self.assertLogs("zavod.service", level="WARNING")):
            result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved, base="main", project=None)
        self.assertEqual(result, {"revision": approved})
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertEqual(settings.read_text(), "private")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), approved)
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")
        self.assertIn(f"worktree {worktree}\n", git(self.repo, "worktree", "list", "--porcelain"))

    def test_merge_preserves_a_tracked_save_during_worktree_removal(self):
        self.check_tracked_save_during_cleanup(recreate=False)

    def test_merge_preserves_a_tracked_path_recreated_during_worktree_removal(self):
        self.check_tracked_save_during_cleanup(recreate=True)

    def check_tracked_save_during_cleanup(self, *, recreate):
        (self.repo / "notes").write_text("original\n")
        git(self.repo, "add", "notes")
        git(self.repo, "commit", "-qm", "Add a second tracked file")
        task = self.submit("Edit during cleanup")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        directory = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        expected = {"notes": "original\n", "feature": "implemented\n"}
        rename = os.rename
        saved = None

        def save_after_first_move(source, target, **kwargs):
            nonlocal saved
            rename(source, target, **kwargs)
            if saved is not None or source not in expected:
                return
            self.assertNotIn(source, os.listdir(directory))
            saved = source if recreate else next(name for name in expected if name != source)
            flags = os.O_CREAT | os.O_EXCL if recreate else os.O_TRUNC
            descriptor = os.open(saved, os.O_WRONLY | flags, dir_fd=directory)
            with os.fdopen(descriptor, "w") as stream:
                stream.write("saved during cleanup\n")

        with (patch("zavod.repositories.os.rename", save_after_first_move),
              self.assertLogs("zavod.service", level="WARNING")):
            result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved, base="main", project=None)
        self.assertIsNotNone(saved)
        self.assertEqual(result, {"revision": approved})
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), approved)
        expected[saved] = "saved during cleanup\n"
        for name, contents in expected.items():
            self.assertEqual((worktree / name).read_text(), contents)
        self.assertEqual(list(worktree.parent.iterdir()), [worktree])

    def test_merge_preserves_a_tracked_append_through_an_open_file_at_unlink(self):
        # The root file passes validation before cleanup reaches the open file.
        (self.repo / "nested").mkdir()
        (self.repo / "nested/feature").write_text("original\n")
        git(self.repo, "add", "nested/feature")
        git(self.repo, "commit", "-qm", "Add nested file")
        task = self.submit("Append during cleanup")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        feature = worktree / "nested/feature"
        unlink = os.unlink

        def partial_copy(source, destination):
            destination.write(source.read(3))
            raise OSError(errno.ENOSPC, "No space left on device")

        with feature.open("a") as writer:
            original = os.fstat(writer.fileno())

            def save_before_unlink(path, *, dir_fd=None):
                if (not writer.closed and Path(path).name == feature.name
                        and os.path.samestat(os.stat(path, dir_fd=dir_fd), original)):
                    writer.write("saved during cleanup\n")
                    writer.close()
                unlink(path, dir_fd=dir_fd)

            with (patch("zavod.repositories.os.unlink", save_before_unlink),
                  patch("zavod.repositories.shutil.copyfileobj", partial_copy),
                  self.assertLogs("zavod.service", level="WARNING")):
                result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved,
                                  base="main", project=None)
            self.assertTrue(writer.closed)
        self.assertEqual(result, {"revision": approved})
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertEqual(feature.read_text(), "original\nsaved during cleanup\n")
        self.assertTrue(os.path.samestat(original, feature.stat()))
        self.assertEqual((worktree / "feature").read_text(), "implemented\n")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), approved)
        self.assertEqual(list(worktree.parent.iterdir()), [worktree])

    def test_merge_retains_the_edited_original_if_rollback_cannot_link_it(self):
        task = self.submit("Append before cleanup runs out of space")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        feature = worktree / "feature"
        check_writers = repositories.check_captured_writers
        link = os.link
        retained = None

        with feature.open("a") as writer:
            original = os.fstat(writer.fileno())

            def save_before_check(path, probe):
                if os.path.samestat(path.stat(), original):
                    writer.write("saved during cleanup\n")
                    writer.close()
                check_writers(path, probe)

            def fail_restore(source, target, **kwargs):
                nonlocal retained
                if target.name == feature.name and os.path.samestat(source.stat(), original):
                    retained = source
                    raise OSError(errno.ENOSPC, "No space left on device")
                link(source, target, **kwargs)

            with (patch("zavod.repositories.check_captured_writers", save_before_check),
                  patch("zavod.repositories.os.link", fail_restore),
                  self.assertLogs("zavod.service", level="WARNING") as warnings):
                result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved,
                                  base="main", project=None)
        self.assertEqual(result, {"revision": approved})
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertIsNotNone(retained)
        self.assertTrue(os.path.samestat(original, retained.stat()))
        self.assertEqual(retained.read_text(), "implemented\nsaved during cleanup\n")
        self.assertIn(str(retained.parent), "\n".join(warnings.output))
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), approved)

    def test_refresh_preserves_tracked_edits_hidden_from_git_status(self):
        task = self.submit("Edit a file marked assume-unchanged")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        worktree = self.ws.task_worktree(task)
        git(worktree, "update-index", "--assume-unchanged", "feature")
        (worktree / "feature").write_text("local edit")
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        git(self.repo, "merge", "--no-edit", task["branch"])

        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
        merged = self.store.task(task["id"])
        self.assertEqual((merged["state"], merged["revision"]), ("merged", approved))
        self.assertEqual((worktree / "feature").read_text(), "local edit")
        self.assertEqual(git(worktree, "ls-files", "-v", "feature"), "h feature")

    def test_refresh_removes_only_clean_worktrees_after_external_merges(self):
        clean = self.submit("Clean delivery")
        edited = self.submit("Local edits after delivery")
        locked = self.submit("Locked delivery")
        ignored = self.submit("Ignored local files")
        self.service.start()
        self.wait_idle()
        for task in (clean, edited, locked, ignored):
            git(self.repo, "merge", "--no-edit", task["branch"])
        (self.ws.task_worktree(clean) / "empty" / "nested").mkdir(parents=True)
        notes = self.ws.task_worktree(edited) / "notes"
        notes.write_text("unsaved")
        git(self.repo, "worktree", "lock", str(self.ws.task_worktree(locked)))
        (self.repo / ".git/info/exclude").write_text("settings.local\n")
        settings = self.ws.task_worktree(ignored) / "settings.local"
        settings.write_text("private")
        with self.assertLogs("zavod.service", level="WARNING"):
            self.cmd("repository-status", repo="source")
            for task in (edited, locked, ignored):
                result = self.cmd("cleanup-worktree", task=task["id"])
                self.assertEqual(result["outcome"], "kept")
                self.assertTrue(result["reason"])
        for task in (clean, edited, locked, ignored):
            self.assertEqual(self.store.task(task["id"])["state"], "merged")
        self.assertFalse(self.ws.task_worktree(clean).exists())
        self.assertTrue(self.ws.task_worktree(locked).is_dir())
        self.assertEqual(notes.read_text(), "unsaved")
        self.assertEqual(settings.read_text(), "private")

    def test_manual_fast_forward_releases_the_target_with_legacy_git(self):
        task = self.submit("Fast-forward an unchecked target")
        git(self.repo, "switch", "-qc", "development")
        unrelated = self.root / "other worktree" / "checkout"
        git(self.repo, "worktree", "add", "--detach", str(unrelated), task["base"])
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]

        git_executable = shutil.which("git")
        bin_dir = self.root / "legacy-git"
        bin_dir.mkdir()
        shim = bin_dir / "git"
        shim.write_text(
            '#!/bin/sh\n'
            'if [ "$3 $4 $5 $6" = "worktree list --porcelain -z" ]; then exit 129; fi\n'
            f'exec {shlex.quote(git_executable)} "$@"\n'
        )
        shim.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            overview = self.cmd("repository-status", repo="source")
            self.assertEqual([branch["id"] for branch in overview["branches"]], [task["id"]])
            self.assertEqual(self.cmd("merge-branch", repo="source", task=task["id"], revision=revision,
                                      base="main", project=None), {"revision": revision})
            overview = self.cmd("repository-status", repo="source")
            self.assertEqual(overview["branches"], [])
            git(self.repo, "switch", "main")

        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), revision)
        self.assertEqual(git(unrelated, "rev-parse", "HEAD"), task["base"])

    def test_manual_merge_checks_ignored_collisions_against_the_configured_strategy(self):
        task = self.submit("The ours strategy keeps the target tree")
        (self.repo / ".gitignore").write_text("feature\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "Ignore a local file on main")
        (self.repo / "feature").write_text("Keep these local bytes\n")
        git(self.repo, "config", "branch.main.mergeOptions", "-s ours")
        target = git(self.repo, "rev-parse", "HEAD")

        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        result = self.cmd("merge-branch", repo="source", task=task["id"], revision=revision, base="main", project=None)

        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), result["revision"])
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", "HEAD").split()[1:], [target, revision])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^{tree}"), git(self.repo, "rev-parse", f"{target}^{{tree}}"))
        self.assertEqual((self.repo / "feature").read_text(), "Keep these local bytes\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_manual_journaled_fast_forward_runs_the_legacy_target_hook_after_publication(self):
        task = self.submit("Fast-forward and notify from the target checkout")
        git(self.repo, "switch", "-qc", "development")
        target = self.root / "target checkout"
        git(self.repo, "worktree", "add", str(target), "main")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(target, "config", "--worktree", "core.hooksPath", "merge hooks")
        hooks = target / "merge hooks"
        hooks.mkdir()
        exclude = Path(git(target, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        with exclude.open("a") as stream:
            stream.write("\n/merge hooks/\n/local-settings\n")
        ignored = target / "local-settings"
        ignored.write_bytes(b"operator settings\0\n")
        notifications = self.root / "merge notifications"
        hook = self.root / "notify-merge"
        hook.write_text('#!/bin/sh\n'
                        'printf "%s\\n" "$PWD" "$(git rev-parse HEAD)" "$1" "$(dirname "$0")" "$GIT_DIR" '
                        f'>> {shlex.quote(str(notifications))}\n'
                        'echo "Notification delivery failed" >&2\nexit 17\n')
        hook.chmod(0o700)
        (hooks / "post-merge").symlink_to(hook)
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]

        git_executable = shutil.which("git")
        bin_dir = self.root / "legacy-git"
        bin_dir.mkdir()
        shim = bin_dir / "git"
        shim.write_text('#!/bin/sh\ncase "$3" in\n'
                        f'  --list-cmds=builtins) {shlex.quote(git_executable)} "$@" | sed \'/^hook$/d\'; exit $? ;;\n'
                        '  hook) exit 1 ;;\n'
                        f'esac\nexec {shlex.quote(git_executable)} "$@"\n')
        shim.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            result = self.cmd("merge-branch", repo="source", task=task["id"], revision=revision,
                              base="main", project=None)

        self.assertEqual(result, {"revision": revision, "hook_error": "Notification delivery failed"})
        self.assertEqual(notifications.read_text().splitlines(),
                         [str(target), revision, "0", str(hooks), git(target, "rev-parse", "--git-dir")])
        self.assertEqual(ignored.read_bytes(), b"operator settings\0\n")
        self.assertEqual(git(target, "status", "--porcelain"), "")
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_auto_merge_invalidates_overviews_for_linked_worktrees_only(self):
        linked = self.root / "linked checkout"
        git(self.repo, "worktree", "add", "-b", "observer", str(linked), "main")
        self.cmd("add-repo", path=str(linked))
        unrelated = self.make_repo("unrelated")
        self.cmd("add-repo", path=str(unrelated))
        draft = self.cmd("draft", title="Merge to the shared main branch", auto_merge=True, repo="source")
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()

        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        versions = self.service.view({"repo": str(linked)})["repository_versions"]
        self.assertEqual(set(versions), {str(self.repo), str(linked)})
        self.assertEqual(versions[str(self.repo)], versions[str(linked)])

    def test_enable_auto_merge_during_review_merges_only_the_final_approved_revision(self):
        task = self.cmd("draft", title="cycle", experiments=False)["id"]
        self.cmd("submit", task=task)
        run = self.runner.run

        def enable_during_first_review(context, control, record_model):
            if context["turn"]["stage"] == "code_review" and not context["issues"]:
                before = self.cmd("show", task=task)
                for _ in range(2):
                    self.assertTrue(self.cmd("enable-auto-merge", task=task)["auto_merge"])
                self.assertEqual(self.cmd("show", task=task), dict(before, auto_merge=1))
            return run(context, control, record_model)

        with patch.object(self.runner, "run", enable_during_first_review):
            self.service.start()
            self.wait_idle()

        result = self.cmd("show", task=task)
        first, final = [turn for turn in result["turns"] if turn["stage"] == "code_review"]
        self.assertEqual((first["outcome"], final["outcome"]), ("changes", "approve"))
        self.assertNotEqual(first["revision"], final["revision"])
        merge, = [turn for turn in result["turns"] if turn["stage"] == "auto_merge"]
        self.assertEqual((result["state"], merge["outcome"]), ("merged", "merged"))
        self.assertEqual(merge["revision"], final["revision"])
        self.assertEqual(merge["result_revision"], final["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), final["revision"])

    def test_enable_auto_merge_rejects_drafts_and_late_requests(self):
        task = self.cmd("draft", title="Manual merge")["id"]

        def reject(state):
            before = self.cmd("show", task=task)
            self.assertEqual((before["state"], before["auto_merge"]), (state, 0))
            with self.assertRaises(Invalid):
                self.cmd("enable-auto-merge", task=task)
            self.assertEqual(self.cmd("show", task=task), before)

        reject("draft")
        submitted = self.cmd("submit", task=task)
        with self.store.db:
            for action in ("submit", "approve"):
                turn = self.store.claim(0)
                self.store.finish(turn, {"action": action, "message": action}, turn["revision"])
        reject("delivered")
        with self.store.db:
            self.store.mark_merged(submitted["repository"], submitted["branch"], submitted["revision"])
        reject("merged")

    def control_merge_clock(self):
        now = int(time())
        for module in ("zavod.service", "zavod.store"):
            clock = patch(f"{module}.time", side_effect=lambda: now)
            clock.start()
            self.addCleanup(clock.stop)

        def advance_to_retry():
            nonlocal now
            with self.service.changed:
                deadline = self.store.next_retry_at()
                self.assertGreater(deadline, now)
                now = deadline
                self.service.notify()

        return advance_to_retry

    def wait_deferred_merge(self, task, *, after=0):
        self.wait(lambda: not self.service.active and (self.store.next_retry_at() or 0) > after)
        self.assertFalse(self.service.repository_locks[task["repository"]].locked())
        return self.cmd("show", task=task["id"])["turns"][-1]

    def test_auto_merge_follows_final_code_approval_and_retries_blocked_local_merge(self):
        draft = self.cmd("draft", title="cycle", design=True, experiments=False, auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        notes = self.repo / "notes"
        notes.write_text("uncommitted")
        retry = self.control_merge_clock()
        self.service.start()
        merge = self.wait_deferred_merge(task)

        approved = self.cmd("show", task=task["id"])
        self.assertEqual(approved["state"], "delivered")
        self.assertEqual(approved["issues"][0]["state"], "resolved")
        self.assertEqual([(turn["stage"], turn["outcome"]) for turn in approved["turns"][:-1]], [
            ("design", "submit"), ("design_review", "approve"), ("implement", "submit"),
            ("code_review", "changes"), ("sceptic", "assess"), ("implement", "submit"), ("code_review", "approve"),
        ])
        self.assertEqual((merge["stage"], merge["status"], merge["revision"]),
                         ("auto_merge", "queued", approved["revision"]))
        self.assertIn(str(self.repo), merge["error"])
        listed, = self.cmd("list")
        self.assertEqual(listed["deferred_auto_merge"], {"retry_at": merge["retry_at"], "reason": merge["error"]})
        self.assertEqual(json.loads(merge["auto_merge_destination"]),
                         {"project": None, "repository_id": None, "base": "main", "number": None})
        discussion = self.cmd("chat", task=task["id"])
        retry()
        pending = self.wait_deferred_merge(task, after=merge["retry_at"])
        self.assertEqual(pending, {**merge, "attempts": 2, "retry_at": pending["retry_at"]})
        self.assertEqual(self.cmd("chat", task=task["id"]), discussion)
        self.assertTrue(self.ws.task_worktree(task).is_dir())
        self.assertEqual(notes.read_text(), "uncommitted")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), task["base"])

        self.cmd("halt")
        self.close_store()
        self.open_store()
        self.assertEqual(self.store.job(merge["id"]), pending)
        self.assertIsNone(self.store.claim(1))
        notes.unlink()
        listed, = self.service.view({"repo": "source"})["tasks"]
        self.assertEqual(listed["auto_merge"], 1)
        self.assertEqual((listed["state"], listed["turn_summary"]),
                         ("delivered", [{"stage": "auto_merge", "status": "queued", "count": 1}]))
        self.assertEqual(listed["deferred_auto_merge"], {"retry_at": pending["retry_at"], "reason": pending["error"]})
        self.service.start()
        retry()
        self.assertTrue(self.cmd("config")["halted"])
        self.assertEqual(self.store.job(merge["id"]), pending)
        self.cmd("resume")
        self.wait_idle()
        landed = self.cmd("show", task=task["id"])
        self.assertEqual(landed["state"], "merged")
        listed, = self.cmd("list", include_merged=True)
        self.assertNotIn("deferred_auto_merge", listed)
        finished = landed["turns"][-1]
        self.assertEqual((finished["id"], finished["attempts"], finished["outcome"], finished["result_revision"]),
                         (merge["id"], 3, "merged", approved["revision"]))
        self.assertFalse(self.ws.task_worktree(task).exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), approved["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "ORIG_HEAD"), task["base"])

    def test_deferred_auto_merge_skips_a_manual_merge_after_staged_changes_are_committed(self):
        draft = self.cmd("draft", title="Merge manually while waiting", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        notes = self.repo / "notes"
        notes.write_text("staged")
        git(self.repo, "add", "notes")
        retry = self.control_merge_clock()
        with patch.object(self.service, "schedule_post_merge_conflicts",
                          wraps=self.service.schedule_post_merge_conflicts) as scan:
            self.service.start()
            pending = self.wait_deferred_merge(task)
            request = dict(repo="source", task=task["id"], revision=pending["revision"], base="main", project=None)
            with self.assertRaises(repositories.DirtyMergeCheckout):
                self.cmd("merge-branch", **request)
            self.assertEqual(git(self.repo, "show", ":notes"), "staged")
            self.assertEqual(notes.read_text(), "staged")
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), task["base"])
            git(self.repo, "commit", "-qm", "Save my notes")
            result = self.cmd("merge-branch", **request)
            retry()
            self.wait_idle()
            scan.assert_called_once()

        self.assertEqual(self.store.job(pending["id"])["outcome"], "skipped")
        self.assertEqual(git(self.repo, "rev-parse", "main"), result["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main^2"), pending["revision"])

    def test_auto_merge_defers_a_late_unstaged_edit_and_rechecks_conflicts_on_retry(self):
        feature = self.repo / "feature"
        feature.write_text("original")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Track feature")
        draft = self.cmd("draft", title="Edit during publication", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        retry = self.control_merge_clock()

        @contextmanager
        def edit_after_prepare(*args):
            with prepare_ref_update(*args):
                feature.write_text("independent edit")
                yield

        with patch("zavod.repositories.prepare_ref_update", edit_after_prepare):
            self.service.start()
            pending = self.wait_deferred_merge(task)
        self.assertEqual(git(self.repo, "rev-parse", "main"), task["base"])
        self.assertEqual(git(self.repo, "show", ":feature"), "original")
        self.assertEqual(feature.read_text(), "independent edit")
        self.assertFalse((self.repo / ".git/index.lock").exists())
        self.assertFalse((self.repo / ".git/zavod-publication/transaction").exists())

        git(self.repo, "commit", "-qam", "Keep independent edit")
        target = git(self.repo, "rev-parse", "HEAD")
        retry()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        deferred, resolution, review, merge = detail["turns"][-4:]
        self.assertEqual((deferred["id"], deferred["outcome"]), (pending["id"], "conflicts"))
        self.assertEqual(resolution["merge_target"], target)
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))
        self.assertNotEqual(review["revision"], pending["revision"])
        self.assertEqual((merge["outcome"], merge["result_revision"]), ("merged", review["revision"]))
        self.assertEqual(git(self.repo, "rev-parse", "main"), review["revision"])
        self.assertEqual(feature.read_text(), "implemented\nindependent edit\n")

    def test_auto_merge_does_not_defer_an_ongoing_git_operation_with_edits(self):
        draft = self.cmd("draft", title="Ongoing cherry-pick", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        marker = self.repo / ".git/CHERRY_PICK_HEAD"
        marker.write_text(task["base"] + "\n")
        notes = self.repo / "notes"
        notes.write_text("in progress")
        self.service.start()
        self.wait_idle()
        turn = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((turn["stage"], turn["status"], turn["retry_at"]), ("auto_merge", "failed", 0))
        self.assertEqual(marker.read_text().strip(), task["base"])
        self.assertEqual(notes.read_text(), "in progress")
        self.assertEqual(git(self.repo, "rev-parse", "main"), task["base"])

    @contextmanager
    def advance_main_on_auto_merge(self, target):
        previous = git(self.repo, "rev-parse", "refs/heads/main")
        auto_merge = self.service.auto_merge

        def advance_then_merge(job, control):
            if git(self.repo, "rev-parse", "refs/heads/main") == previous:
                if git(self.repo, "symbolic-ref", "HEAD") == "refs/heads/main":
                    git(self.repo, "merge", "--ff-only", target)
                else:
                    git(self.repo, "update-ref", "refs/heads/main", target, previous)
            auto_merge(job, control)

        with patch.object(self.service, "auto_merge", advance_then_merge):
            yield

    def test_delivery_checks_current_main_and_resolves_conflicts_before_auto_merge(self):
        draft = self.cmd("draft", title="Conflicting change", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        # The post-merge scheduling setting does not bypass the delivery check.
        self.cmd("config", auto_resolve_conflicts=False)
        invoke = self.runner.invoke

        def advance_main_after_review(path, temp, context, control, lock_fd, on_model_settings):
            result = invoke(path, temp, context, control, lock_fd, on_model_settings)
            if context["turn"]["stage"] == "code_review":
                if context["task"]["base"] == task["base"]:
                    (self.repo / "feature").write_text("new main content\n")
                    git(self.repo, "add", "feature")
                    git(self.repo, "commit", "-qm", "Advance main during review")
                else:
                    git(self.repo, "commit", "--allow-empty", "-qm", "Advance main after resolution")
            return result

        with patch.object(self.runner, "invoke", advance_main_after_review):
            self.service.start()
            self.wait_idle()

        landed = self.cmd("show", task=task["id"])
        self.assertEqual(landed["state"], "merged", landed["turns"])
        _, original, resolution, review, merge = landed["turns"]
        self.assertEqual((original["stage"], original["outcome"]), ("code_review", "approve"))
        self.assertEqual(resolution["merge_target"], git(self.repo, "rev-parse", "main^1^"))
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))
        self.assertEqual((merge["stage"], merge["outcome"]), ("auto_merge", "merged"))
        self.assertEqual(merge["revision"], review["revision"])
        self.assertNotEqual(merge["revision"], original["revision"])
        self.assertEqual([msg["job"] for msg in self.cmd("chat", task=task["id"])
                          if msg["body"] == "Delivered reviewed revision on the local task branch."], [review["id"]])
        self.assertEqual((self.repo / "feature").read_text(), "implemented\nnew main content\n")

    def make_split_directory_rename(self, *, revert_addition=False):
        git(self.repo, "config", "merge.directoryRenames", "true")
        (self.repo / "z").mkdir()
        for name in ("a", "b"):
            (self.repo / "z" / name).write_text(name + "\n")
        git(self.repo, "add", "z")
        git(self.repo, "commit", "-qm", "Common directory")
        git(self.repo, "switch", "-qc", "task")
        (self.repo / "z/d").write_text("new file\n")
        git(self.repo, "add", "z/d")
        git(self.repo, "commit", "-qm", "Add a file to the directory")
        if revert_addition:
            git(self.repo, "revert", "--no-edit", "HEAD")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        for name, destination in (("a", "left"), ("b", "right")):
            (self.repo / destination).mkdir()
            git(self.repo, "mv", f"z/{name}", destination)
        git(self.repo, "commit", "-qm", "Split the directory evenly on main")
        return revision, git(self.repo, "rev-parse", "main")

    def test_delivery_checks_a_split_directory_rename_in_an_intermediate_commit(self):
        revision, target = self.make_split_directory_rename(revert_addition=True)
        self.assertEqual(self.delivery_conflict(revision), target)

    def test_delivery_checks_a_split_directory_rename_when_recreating_a_merge(self):
        addition, split = self.make_split_directory_rename()
        git(self.repo, "branch", "-m", "split")
        self.assertIsNone(git(self.repo, "merge", "--no-commit", addition, absent_status=1))
        git(self.repo, "mv", "z/d", "left/d")
        git(self.repo, "commit", "-qm", "Choose a directory for the new file")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-qc", "main", f"{split}^")
        (self.repo / "main-only").write_text("independent addition\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qm", "Advance main independently of both parents")
        self.assertEqual(self.delivery_conflict(revision, branch="split"), git(self.repo, "rev-parse", "main"))

    def test_delivery_returns_a_split_directory_rename_to_the_author(self):
        revision, target = self.make_split_directory_rename()
        draft = self.cmd("draft", title="Place the new file", revision=revision)
        task = self.cmd("submit", task=draft["id"])
        invoke = self.runner.invoke

        def choose_directory(path, temp, context, control, lock_fd, on_model_settings):
            if context["turn"]["merge_target"]:
                self.assertEqual(git(path, "rev-parse", "MERGE_HEAD"), target)
                self.assertEqual(git(path, "ls-files", "--unmerged"), "")
                git(path, "mv", "z/d", "left/d")
            return invoke(path, temp, context, control, lock_fd, on_model_settings)

        with patch.object(self.runner, "invoke", choose_directory):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, initial_review, resolution, final_review = detail["turns"]
        self.assertEqual((resolution["stage"], resolution["revision"], resolution["merge_target"]),
                         ("implement", initial_review["revision"], target))
        self.assertEqual((final_review["stage"], final_review["revision"]), ("code_review", detail["revision"]))
        self.assertEqual(git(self.repo, "rev-parse", f"{detail['revision']}^2"), target)
        self.assertEqual(git(self.repo, "show", f"{detail['revision']}:left/d"), "new file")

    def test_delivery_preserves_an_error_when_git_stops_on_a_clean_pick(self):
        git(self.repo, "branch", "task")
        for branch in ("task", "main"):
            git(self.repo, "switch", branch)
            (self.repo / "same").write_text("identical change\n")
            git(self.repo, "add", "same")
            git(self.repo, "commit", "-qm", f"Add file on {branch}")
        revision = git(self.repo, "rev-parse", "task")
        target = git(self.repo, "rev-parse", "main")
        stopped_commits = []

        def stop_on_empty_pick(path, *args, **options):
            if "rebase" in args:
                start = args.index("rebase") + 1
                args = (*args[:start], "--reapply-cherry-picks", "--empty=ask", *args[start:])
                try:
                    return git(path, *args, **options)
                finally:
                    stopped_commits.append((Path(path) / ".git/rebase-merge/stopped-sha").read_text().strip())
            return git(path, *args, **options)

        with self.assertRaises(Invalid):
            repositories.has_delivery_rebase_conflicts(self.repo, revision, target, stop_on_empty_pick, base="main")
        self.assertEqual(stopped_commits, [revision])

    def test_auto_merge_returns_conflicting_delivery_for_review_when_main_advances(self):
        draft = self.cmd("draft", title="Conflicting change", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "switch", "-qc", "next-main")
        (self.repo / "feature").write_text("new main content\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Advance main")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        git(self.repo, "config", "branch.main.mergeOptions", "-s ort")
        with self.advance_main_on_auto_merge(target):
            self.service.start()
            self.wait_idle()

        landed = self.cmd("show", task=task["id"])
        self.assertEqual(landed["state"], "merged", landed["turns"])
        original, resolution, review, merge = landed["turns"][2:]
        self.assertEqual((original["stage"], original["outcome"]), ("auto_merge", "conflicts"))
        self.assertEqual(resolution["merge_target"], target)
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))
        self.assertEqual((merge["stage"], merge["outcome"]), ("auto_merge", "merged"))
        self.assertEqual(merge["revision"], review["revision"])
        self.assertNotEqual(merge["revision"], original["revision"])
        self.assertEqual((self.repo / "feature").read_text(), "implemented\nnew main content\n")

    def test_clean_delivery_rebase_preserves_the_approved_revision_and_checkout(self):
        task = self.submit("Check a clean rebase")
        (self.repo / "main-only").write_text("new main content\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qm", "Advance main independently")
        target = git(self.repo, "rev-parse", "main")
        hook = self.repo / ".git" / "hooks" / "pre-rebase"
        hook.write_text("#!/bin/sh\nexit 2\n")
        hook.chmod(0o700)
        (self.repo / "main-only").write_text("local edit\n")
        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        author, review = detail["turns"]
        self.assertEqual(detail["revision"], review["revision"])
        self.assertEqual(detail["revision"], author["result_revision"])
        worktree = self.ws.state / "worktrees" / str(task["id"])
        self.assertEqual(git(worktree, "symbolic-ref", "--short", "HEAD"), task["branch"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD", "HEAD^").splitlines(), [detail["revision"], task["base"]])
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "rev-parse", "main"), target)
        self.assertEqual((self.repo / "main-only").read_text(), "local edit\n")

    def test_delivery_with_recursive_submodule_updates(self):
        dependency = self.add_active_uninitialized_submodule()
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "dependency")
        git(self.repo, "config", "submodule.recurse", "true")
        task = self.submit("Deliver with recursive submodule updates")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        target = git(self.repo, "rev-parse", "main")

        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        author, review = detail["turns"]
        self.assertEqual(detail["revision"], author["result_revision"])
        self.assertEqual(detail["revision"], review["result_revision"])
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), detail["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main", "main:dependency").splitlines(), [target, dependency])
        self.assertEqual(git(self.repo / "dependency", "rev-parse", "HEAD"), dependency)

    def add_active_uninitialized_submodule(self):
        module = self.make_repo("dependency")
        revision = git(module, "rev-parse", "HEAD")
        (self.repo / ".gitmodules").write_text(f"[submodule \"dependency\"]\n\tpath = dependency\n\turl = {module}\n")
        git(self.repo, "add", ".gitmodules")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{revision},dependency")
        git(self.repo, "commit", "-qm", "Track an uninitialized submodule")
        git(self.repo, "config", "submodule.dependency.active", "true")
        return revision

    def delivery_conflict(self, revision, *, branch="task", reconciliations=()):
        with repositories.verified_delivery_conflict(self.repo, branch, revision, git,
                                                     reconciliations=reconciliations) as tip:
            return tip

    def test_delivery_ignores_the_registered_release_branch_merge_driver(self):
        self.check_delivery_from_release(linked_main=False)

    def test_delivery_does_not_restore_main_deleted_during_target_checkout_setup(self):
        git(self.repo, "switch", "-qc", "task")
        git(self.repo, "commit", "-qm", "Task change", "--allow-empty")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        git(self.repo, "commit", "-qm", "Main change", "--allow-empty")
        tip = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "remote", "add", "origin", str(self.repo))
        git(self.repo, "update-ref", "refs/remotes/origin/main", tip)
        git(self.repo, "switch", "-qc", "release")

        def delete_before_worktree_add(path, *args, **kwargs):
            if "worktree" in args and "add" in args:
                git(self.repo, "update-ref", "-d", "refs/heads/main", tip)
            return git(path, *args, **kwargs)

        with repositories.verified_delivery_conflict(self.repo, "task", revision, delete_before_worktree_add) as conflict:
            self.assertIsNone(conflict)
        self.assertIsNone(git(self.repo, "rev-parse", "--verify", "--quiet", "refs/heads/main", absent_status=1))
        self.assertIsNone(git(self.repo, "config", "--get", "branch.main.remote", absent_status=1))

    def test_delivery_uses_the_linked_main_worktree_merge_driver(self):
        self.check_delivery_from_release(linked_main=True)

    def test_delivery_ignores_release_worktree_config_when_main_has_no_checkout(self):
        self.check_delivery_from_release(linked_main=False, release_worktree_policy=True)

    def test_delivery_only_populates_an_unchecked_target_for_a_relative_attributes_file(self):
        (self.repo / "merge-policy").write_text("feature merge=union\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", "merge-policy", "feature")
        git(self.repo, "commit", "-qm", "Common contents")
        git(self.repo, "switch", "-qc", "task")
        (self.repo / "feature").write_text("task edit\n")
        git(self.repo, "commit", "-qam", "Edit the task")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        (self.repo / "feature").write_text("main edit\n")
        git(self.repo, "commit", "-qam", "Edit main")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-qc", "release")

        def legacy_git(checkout, *args, **kwargs):
            if args == ("version",):
                return "git version 2.38.0"
            if "read-tree" in args and (checkout / ".git").is_file():
                populated.append(checkout)
            return git(checkout, *args, **kwargs)

        for attributes, expected in ((None, target), ("merge-policy", None)):
            with self.subTest(attributes=attributes):
                populated = []
                if attributes:
                    git(self.repo, "config", "core.attributesFile", attributes)
                with repositories.verified_delivery_conflict(self.repo, "task", revision, legacy_git) as conflict:
                    self.assertEqual(conflict, expected)
                self.assertEqual(len(populated), int(attributes is not None))

    def test_delivery_checks_the_reviewed_tip_with_mains_merge_strategy(self):
        self.check_delivery_uses_branch_strategy("main")

    def test_delivery_uses_gits_case_matching_for_main(self):
        git(self.repo, "branch", "-M", "Main")
        self.check_delivery_uses_branch_strategy("Main")

    def check_delivery_uses_branch_strategy(self, branch):
        source = self.repo / "source.txt"
        source.write_text("original\n")
        git(self.repo, "add", source.name)
        git(self.repo, "commit", "-qm", "Common file")
        git(self.repo, "switch", "-qc", "task")
        source.write_text("updated\n")
        git(self.repo, "commit", "-qam", "Edit the original path")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", branch)
        git(self.repo, "mv", source.name, "renamed.txt")
        git(self.repo, "commit", "-qm", "Rename the file on main")
        # A normal rebase follows the rename. The resolve strategy reports a
        # modify/delete conflict when integrating the exact reviewed revision.
        git(self.repo, "config", f"branch.{branch}.mergeOptions", "-s resolve")
        tip = git(self.repo, "rev-parse", "--verify", "--quiet", "refs/heads/main", absent_status=1)
        with repositories.verified_delivery_conflict(self.repo, "task", revision, git) as conflict:
            self.assertEqual(conflict, tip)
            self.assertIsNone(git(self.repo, "-c", "core.filesRefLockTimeout=0", "update-ref",
                                  "refs/heads/main", revision, tip or "0" * len(revision), absent_status=128))

    def check_delivery_from_release(self, *, linked_main, release_worktree_policy=False):
        feature = self.repo / "feature"
        feature.write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Common starting contents")
        task = self.submit("Check the target worktree's merge policy")
        feature.write_text("changed on main\n")
        git(self.repo, "commit", "-qam", "Advance main")
        target = git(self.repo, "rev-parse", "main")
        git(self.repo, "switch", "-qc", "release")
        feature.write_text("local release edit\n")
        if linked_main:
            main = self.root / "main checkout"
            git(self.repo, "worktree", "add", str(main), "main")
            git(self.repo, "config", "extensions.worktreeConfig", "true")
            git(main, "config", "--worktree", "merge.default", "union")
        elif release_worktree_policy:
            policy = self.root / "main.gitconfig"
            git(self.repo, "config", "--file", str(policy), "merge.default", "text")
            git(self.repo, "config", "includeIf.onbranch:main.path", str(policy))
            git(self.repo, "config", "extensions.worktreeConfig", "true")
            git(self.repo, "config", "--worktree", "merge.default", "union")
        else:
            policy = self.root / "release.gitconfig"
            git(self.repo, "config", "--file", str(policy), "merge.default", "union")
            git(self.repo, "config", "includeIf.onbranch:release.path", str(policy))

        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        if linked_main:
            author, review = detail["turns"]
            self.assertEqual(author["result_revision"], review["revision"])
            self.assertEqual(git(main, "symbolic-ref", "--short", "HEAD"), "main")
        else:
            self.assertEqual(len(detail["turns"]), 4, detail["turns"])
            _, original_review, resolution, review = detail["turns"]
            self.assertEqual((resolution["stage"], resolution["revision"], resolution["merge_target"]),
                             ("implement", original_review["revision"], target))
            self.assertIsNone(Repository(self.repo).target_checkout("main"))
        self.assertEqual(detail["revision"], review["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), target)
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD"), "release")
        self.assertEqual(feature.read_text(), "local release edit\n")
        if release_worktree_policy:
            self.assertEqual(git(self.repo, "config", "--worktree", "--get", "merge.default"), "union")

    def make_reverted_task_edit(self, *, topic_merge=None):
        (self.repo / "shared").write_text("original\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        if topic_merge:
            git(self.repo, "switch", "-qc", "topic")
            (self.repo / "topic-only").write_text("merged task change\n")
            git(self.repo, "add", "topic-only")
            git(self.repo, "commit", "-qm", "Independent topic change")
        git(self.repo, "switch", "-qc", "task", "main")
        if topic_merge == "before edit":
            git(self.repo, "merge", "--no-ff", "-m", "Merge topic changes", "topic")
        (self.repo / "shared").write_text("temporary task edit\n")
        git(self.repo, "commit", "-qam", "Edit the shared file on the task branch")
        git(self.repo, "revert", "--no-edit", "HEAD")
        if topic_merge == "after revert":
            git(self.repo, "merge", "--no-ff", "-m", "Merge topic changes", "topic")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        (self.repo / "shared").write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit the shared file on main")
        return revision

    def test_delivery_rebase_checks_intermediate_commits_even_when_the_final_merge_is_clean(self):
        revision = self.make_reverted_task_edit()
        target = git(self.repo, "rev-parse", "main")
        draft = self.cmd("draft", title="Check each commit in the delivery rebase", revision=revision)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, original, resolution, review = detail["turns"]
        self.assertEqual(resolution["merge_target"], target)
        self.assertEqual(resolution["revision"], original["revision"])
        self.assertEqual(review["revision"], detail["revision"])
        self.assertEqual(git(self.repo, "show", f"{detail['revision']}:shared"), "main's change")
        self.assertEqual(git(self.repo, "show", f"{detail['revision']}:feature"), "implemented")

    def test_delivery_rebase_checks_intermediate_commits_after_a_merge(self):
        revision = self.make_reverted_task_edit(topic_merge="before edit")
        self.assertEqual(self.delivery_conflict(revision),
                         git(self.repo, "rev-parse", "main"))

    def test_delivery_rebase_checks_intermediate_commits_before_a_topic_merge(self):
        revision = self.make_reverted_task_edit(topic_merge="after revert")
        self.assertEqual(self.delivery_conflict(revision),
                         git(self.repo, "rev-parse", "main"))

    def test_delivery_rebase_checks_an_edit_made_in_a_merge_commit(self):
        revision = self.make_task_merge_edit(conflicting=True)
        self.assertEqual(self.delivery_conflict(revision), git(self.repo, "rev-parse", "main"))

    def test_delivery_rebase_preserves_a_merge_edit_for_later_task_commits(self):
        (self.repo / "json.py").touch()
        git(self.repo, "add", "json.py")
        git(self.repo, "commit", "-qm", "Add the project's JSON module")
        revision = self.make_task_merge_edit(conflicting=False)
        draft = self.cmd("draft", title="Deliver the merge and its follow-up edit", revision=revision)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        author, review = detail["turns"]
        self.assertEqual(detail["revision"], author["result_revision"])
        self.assertEqual(detail["revision"], review["revision"])

    def test_delivery_rebase_preserves_a_merge_edit_when_the_topic_is_upstream(self):
        revision = self.make_task_merge_edit(conflicting=False, upstream_topic=True)
        self.assertIsNone(self.delivery_conflict(revision))

    def test_delivery_rebase_checks_an_edit_made_in_an_octopus_merge(self):
        revision = self.make_task_merge_edit(conflicting=True, octopus=True)
        self.assertEqual(self.delivery_conflict(revision), git(self.repo, "rev-parse", "main"))

    def make_task_merge_edit(self, *, conflicting, upstream_topic=False, octopus=False):
        (self.repo / "shared").write_text("original\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        topics = ["topic", "another-topic"] if octopus else ["topic"]
        for topic in topics:
            git(self.repo, "switch", "-qc", topic, "main")
            topic_file = f"{topic}-only"
            (self.repo / topic_file).write_text("topic change\n")
            git(self.repo, "add", topic_file)
            git(self.repo, "commit", "-qm", "Independent topic change")
        git(self.repo, "switch", "-qc", "task", "main")
        (self.repo / "task-only").write_text("task change\n")
        git(self.repo, "add", "task-only")
        git(self.repo, "commit", "-qm", "Independent task change")
        git(self.repo, "merge", "--no-ff", "--no-commit", *topics)
        (self.repo / "shared").write_text("task's merge edit\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Merge topic and edit the shared file")
        if conflicting:
            git(self.repo, "restore", "--source=main", "--", "shared")
            git(self.repo, "commit", "-qam", "Restore the original shared contents")
        else:
            (self.repo / "shared").write_text("follow-up edit\n")
            git(self.repo, "commit", "-qam", "Update the merge edit")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        if conflicting:
            # Rebase can skip the restore already cherry-picked onto main. Only
            # the intermediate edit in the task merge should now conflict.
            git(self.repo, "restore", "--source=task^", "--", "shared")
            git(self.repo, "commit", "-qam", "Temporarily use the task contents")
            git(self.repo, "cherry-pick", revision)
            (self.repo / "shared").write_text("main's change\n")
            git(self.repo, "commit", "-qam", "Edit the same file on main")
            merged_tree = git(self.repo, "merge-tree", "--write-tree", "main", revision)
            self.assertEqual(git(self.repo, "show", f"{merged_tree}:shared"), "main's change")
        elif upstream_topic:
            # Git can drop the redundant merge. Its recorded edit still needs to replay.
            git(self.repo, "merge", "--ff-only", "topic")
        else:
            git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        return revision

    def test_delivery_resolves_a_cherry_pick_superseded_on_main(self):
        task = self.submit("Resolve a superseded cherry-pick")
        invoke = self.runner.invoke

        def supersede_after_review(path, temp, context, control, lock_fd, on_model_settings):
            result = invoke(path, temp, context, control, lock_fd, on_model_settings)
            if context["turn"]["stage"] == "code_review" and context["task"]["base"] == task["base"]:
                git(self.repo, "cherry-pick", "-x", context["turn"]["revision"])
                (self.repo / "feature").write_text("superseded on main\n")
                git(self.repo, "commit", "-qam", "Replace the cherry-picked change")
            return result

        with patch.object(self.runner, "invoke", supersede_after_review):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, initial_review, resolution, final_review = detail["turns"]
        self.assertEqual((resolution["revision"], resolution["merge_target"]),
                         (initial_review["revision"], git(self.repo, "rev-parse", "main")))
        self.assertEqual(final_review["revision"], detail["revision"])
        self.assertEqual(git(self.repo, "show", f"{detail['revision']}:feature"), "implemented\nsuperseded on main")

    def test_delivery_routes_a_refused_octopus_replay_to_resolution(self):
        self.check_refused_octopus_replay(unrelated=False)

    def test_delivery_routes_an_octopus_with_unrelated_parents_to_resolution(self):
        self.check_refused_octopus_replay(unrelated=True)

    def test_delivery_routes_a_conflict_between_rebased_octopus_parents_to_resolution(self):
        (self.repo / "shared").write_text("0\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        task = self.submit("Resolve a conflict introduced by replaying the octopus")
        git(self.repo, "switch", "-qc", "topic-one")
        (self.repo / "shared").write_text("2\n")
        git(self.repo, "commit", "-qam", "Change the topic line")
        (self.repo / "shared").write_text("1\n")
        git(self.repo, "commit", "-qam", "Bring the topic line into agreement")
        git(self.repo, "switch", "-qc", "topic-two", task["base"])
        (self.repo / "topic-only").write_text("independent change\n")
        git(self.repo, "add", "topic-only")
        git(self.repo, "commit", "-qm", "Add an independent file")
        git(self.repo, "switch", "main")
        (self.repo / "shared").write_text("2\n")
        (self.repo / "main-only").write_text("independent change on main\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qam", "Change the line and add a file on main")
        git(self.repo, "cherry-pick", "-x", "topic-one")
        (self.repo / "shared").write_text("0\n")
        git(self.repo, "commit", "-qam", "Restore the original line")
        target = git(self.repo, "rev-parse", "main")
        invoke = self.runner.invoke

        def merge_topics(path, temp, context, control, lock_fd, on_model_settings):
            turn = context["turn"]
            if turn["stage"] == "implement" and not turn["merge_target"]:
                (path / "shared").write_text("1\n")
                git(path, "commit", "-qam", "Change the task line")
                git(path, "merge", "--no-edit", "topic-one", "topic-two")
            return invoke(path, temp, context, control, lock_fd, on_model_settings)

        with patch.object(self.runner, "invoke", merge_topics):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, initial_review, resolution, final_review = detail["turns"]
        merged_tree = git(self.repo, "merge-tree", "--write-tree", target, initial_review["revision"])
        self.assertEqual(git(self.repo, "show", f"{merged_tree}:shared"), "1")
        self.assertEqual((resolution["revision"], resolution["merge_target"]), (initial_review["revision"], target))
        self.assertEqual(final_review["revision"], detail["revision"])

    def test_delivery_replays_a_signed_octopus_with_verification_enabled_on_main(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("SSH signing requires ssh-keygen")
        key = self.root / "signing-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        allowed = self.root / "allowed-signers"
        allowed.write_text(f"test@example.invalid {key.with_suffix('.pub').read_text()}")
        git(self.repo, "config", "gpg.format", "ssh")
        git(self.repo, "config", "user.signingKey", str(key))
        git(self.repo, "config", "gpg.ssh.allowedSignersFile", str(allowed))
        git(self.repo, "config", "commit.gpgSign", "true")
        task = self.submit("Deliver a signed octopus")
        for branch in ("topic-one", "topic-two", "main"):
            if branch == "main":
                git(self.repo, "switch", "main")
            else:
                git(self.repo, "switch", "-qc", branch, task["base"])
            (self.repo / branch).write_text(f"{branch} contents\n")
            git(self.repo, "add", branch)
            git(self.repo, "commit", "-qm", f"Advance {branch} independently")
        git(self.repo, "config", "merge.verifySignatures", "true")
        invoke = self.runner.invoke

        def merge_topics(path, temp, context, control, lock_fd, on_model_settings):
            if context["turn"]["stage"] == "implement":
                (path / "task-only").write_text("task contents\n")
                git(path, "add", "task-only")
                git(path, "commit", "-qm", "Advance the first parent independently")
                git(path, "merge", "--no-edit", "topic-one", "topic-two")
            return invoke(path, temp, context, control, lock_fd, on_model_settings)

        with patch.object(self.runner, "invoke", merge_topics):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        author, review = detail["turns"]
        self.assertEqual(detail["revision"], author["result_revision"])
        self.assertEqual(detail["revision"], review["revision"])
        octopus = git(self.repo, "rev-parse", f"{detail['revision']}^")
        parents = git(self.repo, "rev-list", "--parents", "-1", octopus).split()[1:]
        self.assertEqual(len(parents), 3)
        for commit in (detail["revision"], octopus, *parents):
            git(self.repo, "verify-commit", commit)
        self.assertEqual(git(self.repo, "config", "--bool", "merge.verifySignatures"), "true")

    def test_delivery_does_not_reconstruct_an_octopus_already_resolved_on_main(self):
        (self.repo / "shared").write_text("0\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        base = git(self.repo, "rev-parse", "HEAD")
        for branch, path, value in (("first-parent", "shared", "1"), ("topic-one", "shared", "2"),
                                    ("topic-two", "independent", "3")):
            git(self.repo, "switch", "-qc", branch, base)
            (self.repo / path).write_text(value + "\n")
            git(self.repo, "add", path)
            git(self.repo, "commit", "-qm", f"Advance {branch}")
        git(self.repo, "switch", "-qc", "task", "first-parent")
        git(self.repo, "merge", "-s", "ours", "-m", "Record the resolution on task", "topic-one", "topic-two")
        revision = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        git(self.repo, "merge", "--ff-only", "first-parent")
        git(self.repo, "merge", "-s", "ours", "-m", "Record the same resolution on main", "topic-one", "topic-two")
        self.assertNotEqual(git(self.repo, "rev-parse", "main"), revision)
        self.assertEqual(git(self.repo, "rev-parse", "main^{tree}"), git(self.repo, "rev-parse", f"{revision}^{{tree}}"))
        self.assertIsNone(self.delivery_conflict(revision))
        (self.repo / "main-only").write_text("later independent change\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qm", "Advance main past the shared resolution")
        with patch.object(repositories, "natural_merge_tree", wraps=repositories.natural_merge_tree) as reconstruct:
            self.assertIsNone(self.delivery_conflict(revision))
            reconstruct.assert_not_called()

    def check_refused_octopus_replay(self, *, unrelated):
        (self.repo / "shared").write_text("initial contents\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        task = self.submit("Reconcile a hand-built octopus")
        for topic, filename in (("topic-one", "shared"), ("topic-two", "independent")):
            if unrelated:
                git(self.repo, "switch", "--orphan", topic)
            else:
                git(self.repo, "switch", "-qc", topic, task["base"])
            (self.repo / filename).write_text("topic contents\n")
            git(self.repo, "add", filename)
            git(self.repo, "commit", "-qm", topic)
        git(self.repo, "switch", "main")
        (self.repo / "main-only").write_text("main contents\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qm", "Advance main independently")
        invoke = self.runner.invoke

        def merge_topics(path, temp, context, control, lock_fd, on_model_settings):
            turn = context["turn"]
            if turn["stage"] == "implement" and not turn["merge_target"]:
                (path / "shared").write_text("task contents\n")
                git(path, "add", "shared")
                git(path, "commit", "-qm", "Conflict with the first topic")
                git(path, "merge", "--no-edit", "--allow-unrelated-histories", "-s", "ours", "topic-one", "topic-two")
            return invoke(path, temp, context, control, lock_fd, on_model_settings)

        with patch.object(self.runner, "invoke", merge_topics):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, initial_review, resolution, final_review = detail["turns"]
        merged_tree = git(self.repo, "merge-tree", "--write-tree", "main", initial_review["revision"])
        self.assertEqual(git(self.repo, "show", f"{merged_tree}:main-only"), "main contents")
        self.assertEqual((resolution["revision"], resolution["merge_target"]),
                         (initial_review["revision"], git(self.repo, "rev-parse", "main")))
        self.assertEqual(final_review["revision"], detail["revision"])
        self.assertEqual(git(self.repo, "show", f"{detail['revision']}:shared"), "task contents")

    def test_delivery_skips_replay_when_main_contains_the_reviewed_revision(self):
        task = self.submit("Already integrated review")
        invoke = self.runner.invoke

        def integrate_during_review(path, temp, context, control, lock_fd, on_model_settings):
            result = invoke(path, temp, context, control, lock_fd, on_model_settings)
            if context["turn"]["stage"] == "code_review":
                git(self.repo, "merge", "--ff-only", context["turn"]["revision"])
                git(self.repo, "commit", "--allow-empty", "-qm", "Advance past the reviewed revision")
            return result

        with (patch.object(self.runner, "invoke", integrate_during_review),
              patch.object(repositories, "has_delivery_rebase_conflicts", return_value=False) as probe):
            self.service.start()
            self.wait_idle()

        probe.assert_not_called()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        author, review = detail["turns"]
        self.assertEqual(detail["revision"], author["result_revision"])
        self.assertEqual(detail["revision"], review["revision"])

    def test_delivery_rebase_only_replays_remaining_task_commits_after_resolution(self):
        (self.repo / "shared").write_text("original\n")
        git(self.repo, "add", "shared")
        git(self.repo, "commit", "-qm", "Common starting contents")
        git(self.repo, "switch", "-qc", "task")
        (self.repo / "feature").write_text("task edit\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Make task edit")
        git(self.repo, "switch", "main")
        git(self.repo, "commit", "--allow-empty", "-qm", "Initial resolution target")
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "shared").write_text("first update\n")
        git(self.repo, "commit", "-qam", "Update the shared file")
        later = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "shared").write_text("second update\n")
        git(self.repo, "commit", "-qam", "Update the shared file again")
        git(self.repo, "switch", "task")
        git(self.repo, "merge", "--no-ff", "-m", "Reconcile with main", base)
        resolved = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "merge", "--no-ff", "-m", "Merge additional main commits", later)
        revision = git(self.repo, "rev-parse", "HEAD")
        reconciliations = [{"merge_target": base, "result_revision": resolved}]
        self.assertIsNone(self.delivery_conflict(revision, reconciliations=reconciliations))

        (self.repo / "shared").write_text("temporary task edit\n")
        git(self.repo, "commit", "-qam", "Edit the shared file on the task branch")
        git(self.repo, "revert", "--no-edit", "HEAD")
        revision = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.delivery_conflict(revision, reconciliations=reconciliations),
                         git(self.repo, "rev-parse", "main"))

    def test_delivery_resolves_conflicts_from_an_unrelated_starting_revision(self):
        self.check_delivery_from_unrelated_start(conflicting=True)

    def test_delivery_reconciles_disjoint_unrelated_histories(self):
        self.check_delivery_from_unrelated_start(conflicting=False)

    def check_delivery_from_unrelated_start(self, *, conflicting):
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Add feature on main")
        target = git(self.repo, "rev-parse", "main")
        git(self.repo, "switch", "--orphan", "independent")
        starting_file = "feature" if conflicting else "independent"
        (self.repo / starting_file).write_text("task's starting content\n")
        git(self.repo, "add", starting_file)
        git(self.repo, "commit", "-qm", "Add feature on independent branch")
        git(self.repo, "switch", "main")
        (self.repo / ".git" / "info" / "exclude").write_text("private-note\n")
        draft = self.cmd("draft", title="Reconcile an unrelated branch", revision="independent")
        task = self.cmd("submit", task=draft["id"])
        invoke = self.runner.invoke

        def leave_ignored_file(path, temp, context, control, lock_fd, on_model_settings):
            result = invoke(path, temp, context, control, lock_fd, on_model_settings)
            if context["turn"]["stage"] == "implement" and not context["turn"]["merge_target"]:
                # Exercise the overwrite preview as well as the real merge.
                (path / "private-note").write_text("preserved\n")
                if not conflicting:
                    (path / "feature").unlink()
                    (path / "independent").write_text("implemented\n")
            return result

        with patch.object(self.runner, "invoke", leave_ignored_file):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, initial_review, resolution, final_review = detail["turns"]
        self.assertEqual((resolution["revision"], resolution["merge_target"]), (initial_review["revision"], target))
        self.assertEqual(detail["revision"], final_review["revision"])
        self.assertEqual(git(self.repo, "rev-parse", f"{detail['revision']}^2"), target)
        if conflicting:
            self.assertEqual(git(self.repo, "show", f"{detail['revision']}:feature"), "implemented\nmain's change")
        else:
            self.assertEqual(git(self.repo, "show", f"{detail['revision']}:feature"), "main's change")
            self.assertEqual(git(self.repo, "show", f"{detail['revision']}:independent"), "implemented")
        worktree = self.ws.state / "worktrees" / str(task["id"])
        self.assertEqual((worktree / "private-note").read_text(), "preserved\n")

    def test_delivery_rebase_checks_task_commits_before_reusing_a_hosted_resolution(self):
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Common starting contents")
        git(self.repo, "switch", "-qc", "stable")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance the hosted branch")
        hosted = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        git(self.repo, "switch", "-qc", "task")
        (self.repo / "feature").write_text("temporary task edit\n")
        git(self.repo, "commit", "-qam", "Edit feature on the task branch")
        git(self.repo, "revert", "--no-edit", "HEAD")
        before_merge = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "merge", "--no-ff", "-m", "Reconcile with the hosted branch", hosted)
        resolved = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit feature on main")
        reconciliations = [{"revision": before_merge, "merge_target": hosted, "result_revision": resolved}]
        self.assertEqual(self.delivery_conflict(resolved, reconciliations=reconciliations),
                         git(self.repo, "rev-parse", "main"))

    def test_delivery_rechecks_main_if_it_changes_during_the_probe(self):
        task = self.submit("Main advances during delivery")
        git(self.repo, "commit", "--allow-empty", "-qm", "First advance")
        initial = git(self.repo, "rev-parse", "main")
        checked = []
        check = repositories.has_delivery_rebase_conflicts

        def advance_after_check(path, revision, target, run_git, **options):
            conflicts = check(path, revision, target, run_git, **options)
            checked.append((target, conflicts))
            if target == initial:
                (self.repo / "feature").write_text("new main content\n")
                git(self.repo, "add", "feature")
                git(self.repo, "commit", "-qm", "Second advance conflicts")
            return conflicts

        with patch.object(repositories, "has_delivery_rebase_conflicts", advance_after_check):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        target = git(self.repo, "rev-parse", "main")
        self.assertEqual(checked, [(initial, False), (target, True)])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        _, original, resolution, review = detail["turns"]
        self.assertEqual(resolution["merge_target"], target)
        self.assertEqual(resolution["revision"], original["revision"])
        self.assertEqual(review["revision"], detail["revision"])

    def test_delivery_checks_main_after_the_sceptic_filters_all_blockers(self):
        task = self.submit("Check delivery after filtering blockers")
        run = self.runner.run

        def advance_during_review(context, control, record_model):
            result, revision = run(context, control, record_model)
            stage = context["turn"]["stage"]
            if stage == "code_review" and git(self.repo, "rev-parse", "main") == task["base"]:
                result.update(action="changes", open_issues=["Rename the parser module"])
            elif stage == "sceptic":
                (self.repo / "feature").write_text("new main content\n")
                git(self.repo, "add", "feature")
                git(self.repo, "commit", "-qm", "Advance main with a conflicting edit")
            return result, revision

        with patch.object(self.runner, "run", advance_during_review):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual([(turn["stage"], turn["outcome"]) for turn in detail["turns"]], [
            ("implement", "submit"), ("code_review", "changes"), ("sceptic", "assess"),
            ("implement", "submit"), ("code_review", "approve"),
        ])
        _, review, assessment, resolution, approval = detail["turns"]
        target = git(self.repo, "rev-parse", "main")
        self.assertEqual(assessment["result_revision"], review["revision"])
        self.assertEqual((resolution["revision"], resolution["merge_target"]), (review["revision"], target))
        self.assertEqual((detail["state"], detail["revision"]), ("delivered", approval["revision"]))
        self.assertEqual(git(self.repo, "show", "-s", "--format=%P", detail["revision"]).split(),
                         [review["revision"], target])

    def test_delivery_rebase_failure_blocks_delivery_and_can_be_retried(self):
        task = self.submit("Retry a failed rebase check")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        git(self.repo, "config", "rebase.abbreviateCommands", "invalid boolean")
        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "active")
        author, review = detail["turns"]
        self.assertEqual((review["stage"], review["status"]), ("code_review", "failed"))
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), author["result_revision"])
        git(self.repo, "config", "--unset", "rebase.abbreviateCommands")
        self.cmd("retry", job=review["id"])
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["revision"]), ("delivered", author["result_revision"]))

    def test_delivery_keeps_queued_reconciliation_target_through_prune_and_restart(self):
        task = self.submit("Reconcile a rewritten main")
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflicting main tip")
        target = git(self.repo, "rev-parse", "main")
        finish = self.store.finish

        def halt_after_queue(job, *args, **kwargs):
            queued = finish(job, *args, **kwargs)
            if queued is not None:
                # Set the scheduler flag in the handoff transaction without canceling the worker.
                self.store.command("halt", {}, self.ws)
            return queued

        with patch.object(self.store, "finish", halt_after_queue):
            self.service.start()
            self.wait(lambda: self.store.config()["halted"] and not self.service.active)
        detail = self.cmd("show", task=task["id"])
        _, review, resolution = detail["turns"]
        self.assertEqual((resolution["status"], resolution["merge_target"]), ("queued", target))

        pin = self.service.merge_target_ref(resolution)
        self.assertEqual(git(self.repo, "rev-parse", pin), target)
        stale_pin = self.service.merge_target_ref(review)
        git(self.repo, "update-ref", stale_pin, task["base"])
        self.close_store()
        git(self.repo, "reset", "--hard", task["base"])
        git(self.repo, "update-ref", "-d", "ORIG_HEAD")
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        self.assertEqual(git(self.repo, "for-each-ref", "--contains", target, "--format=%(refname)"), pin)
        unreachable = git(self.repo, "commit-tree", f"{target}^{{tree}}", "-m", "Unreferenced control commit")
        git(self.repo, "prune", "--expire=now")
        self.assertIsNone(git(self.repo, "rev-parse", "--quiet", "--verify", unreachable + "^{commit}",
                              absent_status=1))

        self.open_store()
        self.service.start()
        self.assertIsNone(git(self.repo, "show-ref", "--verify", "--hash", stale_pin, absent_status=128))
        self.assertEqual(git(self.repo, "rev-parse", pin), target)
        self.cmd("resume")
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", detail["revision"]).split()[1:],
                         [review["revision"], target])
        self.assertIsNone(git(self.repo, "show-ref", "--verify", "--hash", pin, absent_status=128))

    def test_delivery_fails_if_the_task_branch_moves_during_the_probe(self):
        task = self.submit("Task branch moves after review")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        task_ref = f"refs/heads/{task['branch']}"
        checked = []
        check = repositories.has_delivery_rebase_conflicts

        def move_refs_after_probe(path, revision, target, run_git, **options):
            conflict = check(path, revision, target, run_git, **options)
            checked.append(revision)
            if len(checked) == 1:
                git(self.repo, "update-ref", task_ref, task["base"], revision)
                git(self.repo, "commit", "--allow-empty", "-qm", "Advance main after the probe")
            return conflict

        with patch.object(repositories, "has_delivery_rebase_conflicts", move_refs_after_probe):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        author, review = detail["turns"]
        self.assertEqual((detail["state"], review["status"]), ("active", "failed"))
        self.assertEqual(checked, [author["result_revision"]])
        self.assertEqual(git(self.repo, "rev-parse", task_ref), task["base"])
        git(self.repo, "update-ref", task_ref, review["revision"], task["base"])
        self.cmd("retry", job=review["id"])
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

    def test_external_git_cannot_move_main_or_task_while_approval_is_recorded(self):
        task = self.submit("Guard both branches until delivery is recorded")
        base = task["base"]
        next_tip = git(self.repo, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "External update")
        finish = self.store.finish
        writes = []

        def finish_with_external_writer(job, *args, **kwargs):
            finish(job, *args, **kwargs)
            if job["stage"] == "code_review":
                writes.append(git(self.repo, "-c", "core.filesRefLockTimeout=0", "update-ref",
                                  "refs/heads/main", next_tip, base, absent_status=128))
                writes.append(git(self.repo, "-c", "core.filesRefLockTimeout=0", "update-ref",
                                  f"refs/heads/{task['branch']}", next_tip, job["revision"], absent_status=128))

        with patch.object(self.store, "finish", finish_with_external_writer):
            self.service.start()
            self.wait_idle()

        self.assertEqual(writes, [None, None])
        delivery = self.cmd("show", task=task["id"])
        self.assertEqual(delivery["state"], "delivered")
        git(self.repo, "update-ref", "refs/heads/main", next_tip, base)
        git(self.repo, "update-ref", f"refs/heads/{task['branch']}", next_tip, delivery["revision"])

    def test_halt_interrupts_approval_waiting_for_the_checkout_lock(self):
        task = self.submit("Interrupt approval waiting on a manual merge")
        started = threading.Event()
        finish_approval = self.service.finish_code_approval

        def observe_approval(*args):
            started.set()
            finish_approval(*args)

        with self.service.repository_locks[str(self.repo)], patch.object(self.service, "finish_code_approval",
                                                                         observe_approval):
            self.service.start()
            self.assertTrue(started.wait(15), self.cmd("jobs"))
            self.cmd("halt")
            self.wait(lambda: not self.service.active)
            detail = self.cmd("show", task=task["id"])
            self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("active", "queued"))

        self.cmd("resume")
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["attempts"]), ("delivered", 2))

    def test_halt_interrupts_auto_merge_waiting_for_the_checkout_lock(self):
        draft = self.cmd("draft", title="Interrupt automatic merge", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        ready = threading.Event()
        locked = threading.Event()
        waiting = threading.Event()
        auto_merge = self.service.auto_merge

        def wait_for_holder(job, control):
            check = control.check

            def observe_check():
                check()
                waiting.set()

            ready.set()
            if not locked.wait(15):
                raise TimeoutError("Checkout lock was not taken")
            with patch.object(control, "check", observe_check):
                auto_merge(job, control)

        with patch.object(repositories, "publish_checkout", wraps=repositories.publish_checkout) as publish:
            with patch.object(self.service, "auto_merge", wait_for_holder):
                self.service.start()
                self.assertTrue(ready.wait(15), self.cmd("jobs"))
                with self.service.repository_locks[str(self.repo)]:
                    locked.set()
                    # Let the worker check cancellation after a timed-out acquisition.
                    self.assertTrue(waiting.wait(5), self.cmd("jobs"))
                    approved = self.cmd("show", task=task["id"])
                    merge = approved["turns"][-1]
                    self.assertEqual((merge["stage"], merge["status"]), ("auto_merge", "running"))
                    self.cmd("halt")
                    self.wait(lambda: not self.service.active)
                    paused = self.cmd("show", task=task["id"])
                    queued = paused["turns"][-1]
                    self.assertEqual((paused["state"], queued["id"], queued["status"], queued["revision"]),
                                     ("delivered", merge["id"], "queued", approved["revision"]))
                    self.assertEqual(git(self.repo, "rev-parse", "main"), task["base"])
                    publish.assert_not_called()

            self.cmd("resume")
            self.wait_idle()
            publish.assert_called_once()

        landed = self.cmd("show", task=task["id"])
        finished = landed["turns"][-1]
        self.assertEqual((landed["state"], finished["id"], finished["attempts"], finished["outcome"]),
                         ("merged", merge["id"], 2, "merged"))
        self.assertEqual(finished["result_revision"], approved["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), approved["revision"])

    def test_delivery_waits_for_the_shared_publication_lock_past_the_git_deadline(self):
        task = self.submit("Approval waits for another checkout to finish")
        directory = repositories.publication_directory(self.repo, git)
        waited = threading.Event()
        release = threading.Event()
        flock = repositories.fcntl.flock
        monotonic = repositories.monotonic
        elapsed = 0

        def lock_with_contention(file, flags):
            nonlocal elapsed
            try:
                flock(file, flags)
            except BlockingIOError:
                elapsed = 2 * repositories.LOCAL_GIT_TIMEOUT
                raise

        def wait_until_released(seconds):
            waited.set()
            if not release.wait(10):
                raise AssertionError("The test did not release the publication lock")

        with (patch.object(repositories.fcntl, "flock", lock_with_contention),
              patch.object(repositories, "monotonic", lambda: monotonic() + elapsed),
              patch.object(repositories, "sleep", wait_until_released)):
            try:
                with repositories.target_publication_lock(directory, None):
                    self.service.start()
                    self.assertTrue(waited.wait(10), self.cmd("jobs"))
            finally:
                release.set()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["attempts"]), ("delivered", 1))

    def test_delivery_without_main_when_a_branch_uses_its_namespace(self):
        revision = git(self.repo, "rev-parse", "HEAD")
        for namespace in ("main", "Main"):
            with self.subTest(namespace=namespace):
                git(self.repo, "branch", "-m", "release")
                git(self.repo, "branch", "-m", f"{namespace}/stable")
                self.assertIsNone(self.delivery_conflict(revision, branch=f"{namespace}/stable"))
                git(self.repo, "pack-refs", "--all")
                self.assertIsNone(self.delivery_conflict(revision, branch=f"{namespace}/stable"))

    def test_delivery_skips_rebase_when_a_finding_opens_during_review(self):
        self.check_approval_with_finding(when="review")

    def test_delivery_checks_for_findings_after_a_clean_rebase(self):
        self.check_approval_with_finding(when="probe")

    def test_delivery_checks_for_findings_after_a_failed_rebase(self):
        self.check_approval_with_finding(when="failed probe")

    def test_delivery_checks_for_findings_after_a_scratch_checkout_failure(self):
        self.check_approval_with_finding(when="scratch failure")

    def test_delivery_checks_for_findings_after_a_target_lock_failure(self):
        self.check_approval_with_finding(when="lock failure")

    def check_approval_with_finding(self, *, when):
        task = self.submit("Approval with a concurrent finding")
        task_id = task["id"]
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        invoke = self.runner.invoke
        check_conflicts = repositories.has_delivery_rebase_conflicts
        isolated_merge_checkout = repositories.isolated_merge_checkout
        publication_lock = repositories.publication_lock
        reviews = []
        probed = []

        def review_with_finding(path, temp, context, control, lock_fd, on_model_settings):
            result = invoke(path, temp, context, control, lock_fd, on_model_settings)
            if context["turn"]["stage"] == "code_review":
                reviews.append(context["turn"]["revision"])
                if len(reviews) == 1 and when == "review":
                    self.cmd("issue", task=task_id, message="Cover the boundary case.")
                elif len(reviews) == 2:
                    result["resolve_issues"] = [issue["id"] for issue in context["issues"] if issue["state"] == "open"]
            return result

        def probe(path, revision, target, run_git, **options):
            probed.append(revision)
            if len(reviews) == 1 and when in ("probe", "review", "failed probe"):
                if when != "review":
                    self.cmd("issue", task=task_id, message="Cover the boundary case.")
                if when != "probe":
                    raise Invalid("Rebase failed")
            return check_conflicts(path, revision, target, run_git, **options)

        def open_scratch(*args, **kwargs):
            if len(reviews) == 1 and when == "scratch failure":
                self.cmd("issue", task=task_id, message="Cover the boundary case.")
                raise OSError("Unable to create the scratch checkout")
            return isolated_merge_checkout(*args, **kwargs)

        def open_lock(*args, **kwargs):
            if len(reviews) == 1 and when == "lock failure":
                self.cmd("issue", task=task_id, message="Cover the boundary case.")
                raise PermissionError("Unable to open the target lock")
            return publication_lock(*args, **kwargs)

        with (patch.object(self.runner, "invoke", review_with_finding),
              patch.object(repositories, "isolated_merge_checkout", open_scratch),
              patch.object(repositories, "publication_lock", open_lock),
              patch.object(repositories, "has_delivery_rebase_conflicts", probe)):
            if when == "review":
                # The author handoff can finish while a manual merge owns the checkout.
                with self.service.repository_locks[str(self.repo)]:
                    self.service.start()
                    self.wait(lambda: self.store.rows(
                        "SELECT id FROM jobs WHERE task=? AND stage='code_review' AND status='done'", task_id))
            else:
                self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task_id)
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        expected_probes = reviews[1:] if when in ("review", "lock failure") else reviews
        self.assertEqual(probed, expected_probes)
        _, initial_review, author, final_review = detail["turns"]
        self.assertEqual((initial_review["status"], author["merge_target"]), ("done", None))
        self.assertEqual(detail["revision"], final_review["revision"])
        self.assertEqual(detail["issues"][0]["state"], "resolved")

    def test_local_publication_in_linked_checkout_waits_for_delivery(self):
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-qb", "linked", str(linked))
        self.cmd("add-repo", path=str(linked))
        merging = self.submit("Land a change from the linked checkout", repo="linked")
        self.service.start()
        self.wait_idle()
        candidate = self.cmd("show", task=merging["id"])
        initial = git(self.repo, "rev-parse", "main")
        probe_complete = threading.Event()
        resume_delivery = threading.Event()
        merge_waiting = threading.Event()
        flock = repositories.fcntl.flock
        verified_delivery_conflict = repositories.verified_delivery_conflict

        @contextmanager
        def wait_before_delivery(*args, **kwargs):
            with verified_delivery_conflict(*args, **kwargs) as conflict:
                probe_complete.set()
                if not resume_delivery.wait(15):
                    raise AssertionError("Timed out waiting to record approval")
                yield conflict

        def observe_lock(*args):
            try:
                return flock(*args)
            except BlockingIOError:
                if threading.current_thread().name.startswith("linked-merge"):
                    merge_waiting.set()
                raise

        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="linked-merge") as executor,
              patch.object(repositories, "verified_delivery_conflict", wait_before_delivery),
              patch.object(repositories.fcntl, "flock", observe_lock)):
            task = self.submit("Deliver from the original checkout", repo="source")
            try:
                self.assertTrue(probe_complete.wait(15), self.cmd("jobs"))
                merge = executor.submit(self.cmd, "merge-branch", repo="linked", task=candidate["id"],
                                        revision=candidate["revision"], base="main", project=None)
                self.assertTrue(merge_waiting.wait(15))
                self.assertEqual(git(self.repo, "rev-parse", "main"), initial)
                self.assertEqual(self.cmd("show", task=task["id"])["state"], "active")
            finally:
                resume_delivery.set()
            self.assertEqual(merge.result(timeout=15)["revision"], candidate["revision"])

        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), candidate["revision"])

    def test_auto_merge_resolves_divergent_submodule_updates(self):
        self.check_divergent_submodule_merge(embedded=False)

    def test_auto_merge_resolves_embedded_submodule_with_a_configured_strategy(self):
        git(self.repo, "config", "branch.main.mergeOptions", "-s ort")
        self.check_divergent_submodule_merge(embedded=True)

    def test_auto_merge_resolves_submodules_with_nested_names_and_configured_gitdirs(self):
        git(self.repo, "-c", "init.defaultSubmodulePathConfig=true", "init", "-q")
        if git(self.repo, "config", "--bool", "--get", "extensions.submodulePathConfig", absent_status=1) != "true":
            self.skipTest("Git requires the submodulePathConfig extension")
        self.check_divergent_submodule_merge(embedded=False, configured_paths=True)

    def check_divergent_submodule_merge(self, *, embedded, configured_paths=False):
        dependency = self.make_repo("dependency")
        first = git(dependency, "rev-parse", "HEAD")
        git(dependency, "commit", "--allow-empty", "-qm", "Second dependency revision")
        second = git(dependency, "rev-parse", "HEAD")
        git(dependency, "commit", "--allow-empty", "-qm", "Third dependency revision")
        third = git(dependency, "rev-parse", "HEAD")
        submodules = [("library/dependency", "vendor/dependency with spaces")]
        if configured_paths:
            submodules.append(("library", "vendor/other dependency"))
        for name, subpath in submodules:
            if embedded:
                git(self.repo, "clone", "-q", "--", str(dependency), subpath)
            else:
                git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "--name", name,
                    "--", str(dependency), subpath)
            git(self.repo / subpath, "switch", "--detach", first)
        git(self.repo, "-c", "advice.addEmbeddedRepo=false", "add", "--all")
        git(self.repo, "commit", "-qm", "Add dependency at the common ancestor")

        task = self.cmd("submit", task=self.cmd("draft", title="Update the dependency", auto_merge=True)["id"])
        topic = self.root / "topic"
        git(self.repo, "worktree", "add", "-q", str(topic), task["branch"])
        for _, subpath in submodules:
            git(topic, "update-index", "--cacheinfo", f"160000,{third},{subpath}")
        git(topic, "commit", "-qm", "Update dependency on the approved branch")
        approved = git(topic, "rev-parse", "HEAD")
        git(self.repo, "worktree", "remove", str(topic))

        for _, subpath in submodules:
            git(self.repo / subpath, "switch", "--detach", second)
        git(self.repo, "commit", "-qam", "Independently update dependency on main")
        target = git(self.repo, "rev-parse", "HEAD")
        module_refs = {subpath: git(self.repo / subpath, "show-ref") for _, subpath in submodules}
        with self.store.db:
            author = self.store.claim(1)
            self.store.finish(author, {"action": "submit", "message": "Updated dependency"}, approved)
            review = self.store.claim(1)
            self.store.finish(review, {"action": "approve", "message": "Approved"}, approved)

        self.service.start()
        self.wait_idle()

        landed = self.cmd("show", task=task["id"])
        self.assertEqual((landed["state"], landed["turns"][-1]["outcome"]), ("merged", "merged"), landed["turns"])
        self.assertEqual(git(self.repo, "rev-parse", "main^1", "main^2").splitlines(), [target, approved])
        for _, subpath in submodules:
            self.assertEqual(git(self.repo, "rev-parse", f"main:{subpath}", f":{subpath}").splitlines(), [third, third])
            self.assertEqual(git(self.repo / subpath, "rev-parse", "HEAD"), second)
            self.assertEqual(git(self.repo / subpath, "show-ref"), module_refs[subpath])

    def test_auto_merge_preserves_ignored_collision_in_divergent_target(self):
        self.check_divergent_auto_merge_hooks(configured=False)

    def test_auto_merge_defers_configured_post_merge_hooks(self):
        self.check_divergent_auto_merge_hooks(configured=True)

    def test_auto_merge_runs_target_only_validation_from_linked_worktree(self):
        draft = self.cmd("draft", title="Validate in the target worktree", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        target = self.make_linked_merge_target()
        tip = git(target, "rev-parse", "HEAD")
        index = Path(git(target, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        original_index = index.read_bytes()
        validation = self.root / "validation"
        notification = self.root / "notification"
        reject = self.root / "reject"
        reject.touch()
        validate = (f'test -f feature && git symbolic-ref --quiet --short HEAD >> {shlex.quote(str(validation))}\n'
                    'if test "$(git symbolic-ref --quiet --short HEAD)" = main; then\n'
                    f'    test ! -f {shlex.quote(str(reject))}\n'
                    'fi')
        notify = self.root / "notify"
        notify.write_text('#!/bin/sh\n'
                          'printf "%s\\n" "$(git rev-parse --show-toplevel)" "$(git rev-parse main)" "$1" '
                          f'>> {shlex.quote(str(notification))}\n')
        notify.chmod(0o700)
        for name, event, command in (("validate", "pre-merge-commit", validate),
                                     ("notify", "post-merge", shlex.quote(str(notify)))):
            git(target, "config", "--worktree", f"hook.{name}.event", event)
            git(target, "config", "--worktree", f"hook.{name}.command", command)
        probe = subprocess.run(["git", "-C", str(target), "hook", "list", "post-merge"], capture_output=True)
        if probe.returncode:
            self.skipTest("Git does not support configured hooks")

        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
        self.assertEqual(git(target, "rev-parse", "HEAD"), tip)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual((target / "baseline").read_text(), "already tracked\n")
        self.assertFalse((target / "feature").exists())
        self.assertEqual(git(target, "status", "--porcelain"), "")
        self.assertEqual(validation.read_text().splitlines(), ["main"])
        self.assertFalse(notification.exists())

        reject.unlink()
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(target, "rev-parse", "HEAD^1", "HEAD^2").splitlines(), [tip, detail["revision"]])
        self.assertEqual(validation.read_text().splitlines(), ["main", "main"])
        self.assertEqual(notification.read_text().splitlines(), [str(target), git(target, "rev-parse", "HEAD"), "0"])
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD"), "registered")
        self.assertFalse((self.repo / "feature").exists())

    def make_linked_merge_target(self):
        git(self.repo, "switch", "-c", "registered")
        target = self.root / "target"
        git(self.repo, "worktree", "add", str(target), "main")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        (target / "baseline").write_text("already tracked\n")
        git(target, "add", "baseline")
        git(target, "commit", "-qm", "Diverge from the approved branch")
        return target

    def check_divergent_auto_merge_hooks(self, *, configured):
        draft = self.cmd("draft", title="Track a previously ignored file", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        (self.repo / ".gitignore").write_text("/feature\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "Ignore the local feature file")
        target = git(self.repo, "rev-parse", "HEAD")
        feature = self.repo / "feature"
        original = b"private local data\0\n"
        feature.write_bytes(original)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        hooks = self.root / "merge hooks"
        hooks.mkdir()
        validations = self.root / "pre-merge"
        notifications = self.root / "post-merge"
        pre_merge = hooks / "pre-merge-commit"
        pre_merge.write_text('#!/bin/sh\n'
                             'test "$(git symbolic-ref --quiet --short HEAD)" = main || exit 1\n'
                             f'printf "validated\\n" >> {shlex.quote(str(validations))}\n')
        pre_merge.chmod(0o700)
        post_merge = hooks / "post-merge"
        post_merge.write_text('#!/bin/sh\n'
                              'printf "%s\\n" "$(git rev-parse --show-toplevel)" "$(git rev-parse main)" "$1" '
                              f'>> {shlex.quote(str(notifications))}\n')
        post_merge.chmod(0o700)
        if configured:
            git(self.repo, "config", "hook.validate.event", "pre-merge-commit")
            git(self.repo, "config", "hook.validate.command", shlex.quote(str(pre_merge)))
            git(self.repo, "config", "hook.notify.event", "post-merge")
            git(self.repo, "config", "hook.notify.command", shlex.quote(str(post_merge)))
            probe = subprocess.run(["git", "-C", str(self.repo), "hook", "list", "post-merge"], capture_output=True)
            if probe.returncode:
                self.skipTest("Git does not support configured hooks")
        else:
            git(self.repo, "config", "core.hooksPath", str(hooks))

        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
        self.assertIn("'feature'", turn["error"])
        self.assertEqual(feature.read_bytes(), original)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(validations.read_text().splitlines(), ["validated"])
        self.assertFalse(notifications.exists())

        backup = self.repo / ".git" / "saved-feature"
        feature.rename(backup)
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^1", "HEAD^2").splitlines(), [target, detail["revision"]])
        self.assertEqual(feature.read_bytes(), b"implemented\n")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(validations.read_text().splitlines(), ["validated", "validated"])
        self.assertEqual(notifications.read_text().splitlines(), [str(self.repo), git(self.repo, "rev-parse", "HEAD"), "0"])

    def test_auto_merge_rejects_checkout_switch_before_publication(self):
        draft = self.cmd("draft", title="Switch checkout during automatic merge", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "branch", "release")
        publish = self.service.publish_local

        def switch_and_publish(*args):
            git(self.repo, "switch", "-q", "release")
            return publish(*args)

        with patch.object(self.service, "publish_local", side_effect=switch_and_publish):
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "failed"))
        self.assertEqual(git(self.repo, "symbolic-ref", "HEAD"), "refs/heads/release")
        self.assertEqual(git(self.repo, "rev-parse", "main", "release").splitlines(), [target, target])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / "feature").exists())

    def test_auto_merge_restores_checkout_if_ref_update_aborts(self):
        self.abort_local_publication(edit_after_checkout=False)

    def test_auto_merge_preserves_a_file_edited_after_checkout_if_ref_update_aborts(self):
        self.abort_local_publication(edit_after_checkout=True)

    def abort_local_publication(self, *, edit_after_checkout):
        draft = self.cmd("draft", title="Abort local ref update", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        feature = self.repo / "feature"
        local_edit = b"edit saved after Git updated the worktree\n"

        @contextmanager
        def abort_transaction(*args):
            with prepare_ref_update(*args):
                yield
                self.assertEqual(feature.read_text(), "implemented\n")
                with self.assertRaises(Invalid):
                    git(self.repo, "symbolic-ref", "HEAD", "refs/heads/another-branch")
                if edit_after_checkout:
                    feature.write_bytes(local_edit)
                raise Invalid("Aborted before committing the branch update")

        with patch("zavod.repositories.prepare_ref_update", side_effect=abort_transaction):
            self.service.start()
            self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "failed"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), task["base"])
        self.assertFalse((self.repo / ".git" / "index.lock").exists())
        if edit_after_checkout:
            self.assertIn("Check local changes", detail["turns"][-1]["error"])
            self.assertEqual(git(self.repo, "status", "--porcelain"), "?? feature")
            self.assertEqual(feature.read_bytes(), local_edit)
        else:
            self.assertIn("Aborted before committing", detail["turns"][-1]["error"])
            self.assertEqual(git(self.repo, "status", "--porcelain"), "")
            self.assertFalse(feature.exists())

    def test_auto_merge_preserves_a_tracked_edit_made_after_preflight(self):
        feature = self.repo / "feature"
        feature.write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Track feature before the task changes it")
        draft = self.cmd("draft", title="Concurrent tracked edit", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        edited = b"unsaved-to-git editor contents\0\n"
        index_lock = self.repo / ".git" / "index.lock"

        def edit_after_preflight(*args, **kwargs):
            result = check_merge_checkout(*args, **kwargs)
            if index_lock.exists():
                feature.write_bytes(edited)
            return result

        with patch("zavod.repositories.check_merge_checkout", side_effect=edit_after_preflight):
            self.service.start()
            self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "failed"))
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), task["base"])
        self.assertEqual(git(self.repo, "show", ":feature"), "original")
        self.assertEqual(feature.read_bytes(), edited)
        self.assertFalse(index_lock.exists())

    def test_auto_merge_recovers_process_death_before_ref_commit(self):
        self.recover_local_publication_after_process_death(phase="before")

    def test_auto_merge_recovers_process_death_after_ref_commit(self):
        self.recover_local_publication_after_process_death(phase="after")

    def test_auto_merge_recovers_process_death_during_committed_ref_hook(self):
        self.recover_local_publication_after_process_death(phase="committed-hook")

    def test_auto_merge_releases_an_unchecked_target_after_process_death_before_commit(self):
        self.recover_local_publication_after_process_death(phase="before", checkout_target=False)

    def test_auto_merge_releases_an_unchecked_target_after_process_death_in_committed_hook(self):
        self.recover_local_publication_after_process_death(phase="committed-hook", checkout_target=False)

    def test_auto_merge_releases_an_unregistered_target_after_process_death(self):
        self.recover_local_publication_after_process_death(phase="before", checkout_target=False, unregister=True)

    def test_auto_merge_honors_target_checkout_signature_verification(self):
        self.check_auto_merge_signature_policy("merge.verifySignatures", "true")

    def test_auto_merge_honors_target_branch_signature_verification(self):
        self.check_auto_merge_signature_policy(
            "branch.main.mergeOptions", '--no-verify-signatures "--verify-signatures" -m "--no-verify-signatures"')

    def test_auto_merge_rejects_signer_revoked_by_target_branch_config(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("SSH signing requires ssh-keygen")
        baseline = self.repo / "baseline"
        baseline.write_text("already tracked\n")
        git(self.repo, "add", "baseline")
        git(self.repo, "commit", "-qm", "Populate the index")
        draft = self.cmd("draft", title="Reject a revoked signer", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])

        metadata = self.repo / ".git"
        index = metadata / "index"
        original_index = index.read_bytes()
        key = self.root / "signing-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        public_key = key.with_suffix(".pub").read_text()
        allowed = metadata / "allowed-signers"
        allowed.write_text(f"test@example.invalid {public_key}")
        (metadata / "revoked").write_text(public_key)
        git(self.repo, "config", "merge.verifySignatures", "true")
        git(self.repo, "config", "gpg.ssh.allowedSignersFile", str(allowed))
        git(self.repo, "config", "includeIf.onbranch:main.path", "main-trust")
        git(self.repo, "config", "--file", str(metadata / "main-trust"), "gpg.ssh.revocationFile", ".git/revoked")

        git(self.repo, "config", "extensions.worktreeConfig", "true")
        turn, = self.cmd("show", task=task["id"])["turns"]
        author = self.ws.prepare(task, turn, git)
        git(author, "config", "--worktree", "gpg.format", "ssh")
        git(author, "config", "--worktree", "user.signingKey", str(key))
        git(author, "config", "--worktree", "commit.gpgSign", "true")

        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), task["base"])
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual(baseline.read_text(), "already tracked\n")
        self.assertFalse((self.repo / "feature").exists())
        git(author, "verify-commit", detail["revision"])
        with self.assertRaises(Invalid):
            git(self.repo, "merge", "--ff-only", detail["revision"])

        git(self.repo, "config", "--unset", "includeIf.onbranch:main.path")
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), detail["revision"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_auto_merge_probes_with_the_target_branch_merge_driver(self):
        self.check_target_branch_merge_driver(checkout_target=True)

    def test_auto_merge_probes_with_the_driver_for_an_unchecked_out_target(self):
        self.check_target_branch_merge_driver(checkout_target=False)

    def test_publication_to_unchecked_main_with_recursive_submodule_updates(self):
        dependency = self.add_active_uninitialized_submodule()
        git(self.repo, "config", "submodule.recurse", "true")
        task = self.submit("Publish with recursive submodule updates")
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        approved = detail["revision"]

        (self.repo / "main-only").write_text("new main content\n")
        git(self.repo, "add", "main-only")
        git(self.repo, "commit", "-qm", "Advance main after approval")
        target = git(self.repo, "rev-parse", "main")
        git(self.repo, "switch", "-qc", "release")

        result = self.cmd("merge-branch", repo="source", task=task["id"], revision=approved, base="main", project=None)

        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["revision"]), ("merged", approved))
        self.assertEqual(git(self.repo, "rev-parse", "main", "main^1", "main^2", "main:dependency").splitlines(),
                         [result["revision"], target, approved, dependency])
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD"), "release")
        self.assertIsNone(Repository(self.repo).target_checkout("main"))

    def test_delivery_scan_and_publication_share_the_unchecked_targets_merge_policy(self):
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Common contents")
        draft = self.cmd("draft", title="Use main's union driver through publication", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        (self.repo / "feature").write_text("main edit\n")
        git(self.repo, "commit", "-qam", "Change the same line on main")
        target = git(self.repo, "rev-parse", "main")
        git(self.repo, "switch", "-qc", "release")
        policy = self.root / "main.gitconfig"
        git(self.repo, "config", "--file", str(policy), "merge.default", "union")
        git(self.repo, "config", "includeIf.onbranch:main.path", str(policy))
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(self.repo, "config", "--worktree", "merge.default", "text")
        notification = self.root / "checkout-notification"
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text('#!/bin/sh\nif test "$(git symbolic-ref --short HEAD)" = main; then\n'
                        '    test -f feature && echo "$(git config merge.default)" "$@" '
                        f'>> {shlex.quote(str(notification))}\nfi\n')
        hook.chmod(0o700)

        self.service.start()
        self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "merged", detail["turns"])
        author, review, publication = detail["turns"]
        self.assertEqual(author["result_revision"], review["revision"])
        self.assertEqual(publication["revision"], review["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "main^1", "main^2").splitlines(), [target, review["revision"]])
        self.assertCountEqual(git(self.repo, "show", "main:feature").splitlines(), ["main edit", "implemented"])
        self.assertEqual(notification.read_text().split(), ["union", "0" * len(target), target, "1"])
        self.assertEqual(git(self.repo, "config", "--worktree", "--get", "merge.default"), "text")

    def test_auto_merge_probes_with_the_target_branch_strategy_options(self):
        feature = self.repo / "feature"
        feature.write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Common feature")
        git(self.repo, "switch", "-qc", "topic")
        (self.repo / "incoming-only").write_text("keep incoming changes\n")
        git(self.repo, "add", "incoming-only")
        git(self.repo, "commit", "-qm", "Independent incoming change")
        draft = self.cmd("draft", title="Merge with the target strategy options", revision="topic", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "switch", "main")
        previous = git(self.repo, "rev-parse", "HEAD")
        feature.write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit feature on main")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "reset", "--hard", previous)
        config = self.root / "main.gitconfig"
        git(self.repo, "config", "--file", str(config), "branch.main.mergeOptions", '"-Xours"')
        git(self.repo, "config", "includeIf.onbranch:main.path", str(config))
        git(self.repo, "switch", "-qc", "release")

        with self.advance_main_on_auto_merge(target):
            self.service.start()
            self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "merged", detail["turns"])
        self.assertEqual([(turn["stage"], turn["outcome"]) for turn in detail["turns"]],
                         [("implement", "submit"), ("code_review", "approve"), ("auto_merge", "merged")])
        self.assertEqual(git(self.repo, "rev-parse", "main^1", "main^2").splitlines(), [target, detail["revision"]])
        self.assertEqual(git(self.repo, "show", "main:feature"), "main's change")
        self.assertEqual(git(self.repo, "show", "main:incoming-only"), "keep incoming changes")
        self.assertIsNone(Repository(self.repo).target_checkout("main"))

    def test_conflict_scan_reuses_the_unchecked_target_and_reads_its_attributes(self):
        (self.repo / ".gitattributes").write_text("feature merge=union\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", ".gitattributes", "feature")
        git(self.repo, "commit", "-qm", "Select the union merge driver")
        first = self.submit("First delivery")
        second = self.submit("Second delivery")
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit feature on main")
        git(self.repo, "switch", "-qc", "release")
        (self.repo / ".gitattributes").write_text("feature -merge\n")
        git(self.repo, "commit", "-qam", "Use different attributes on release")
        self.service.start()
        self.wait_idle()

        notification = self.root / "post-checkout"
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(notification))}\n')
        hook.chmod(0o700)
        tasks = [self.store.task(task["id"]) for task in (first, second)]
        repository = Repository(self.repo)
        native_version = git(self.repo, "version")
        native_supports_attr_source = tuple(map(int, native_version.split()[2].split(".")[:2])) >= (2, 43)
        for version, tree_attributes in ((native_version, native_supports_attr_source), ("git version 2.38.0", False)):
            calls = []

            def run_git(checkout, *args, **kwargs):
                calls.append(args)
                return version if args == ("version",) else git(checkout, *args, **kwargs)

            with (self.subTest(version=version), ExitStack() as fetch_refs,
                  patch.object(repository, "local_target", wraps=repository.local_target) as target):
                status = repository.branch_status(tasks, "main", [], fetch_refs, run_git=run_git)
                self.assertEqual(target.call_count, 1)
                self.assertEqual(sum(args[0] == "read-tree" for args in calls), 0 if tree_attributes else 1)
                self.assertEqual([ready.entry["id"] for ready in status.ready], [first["id"], second["id"]])
                self.assertEqual(status.conflicts, [])
                self.assertFalse(notification.exists())
                self.assertIsNone(repository.target_checkout("main"))

        if native_supports_attr_source:
            with patch.dict(os.environ, {"GIT_ATTR_SOURCE": "release"}), ExitStack() as fetch_refs:
                status = repository.branch_status(tasks, "main", [], fetch_refs)
            self.assertEqual(status.ready, [])
            self.assertEqual([task["id"] for task in status.conflicts], [first["id"], second["id"]])

    def test_conflict_scan_reuses_its_mirror_with_a_clean_worktree_for_each_probe(self):
        (self.repo / ".gitattributes").write_text("feature merge=probe\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", ".gitattributes", "feature")
        git(self.repo, "commit", "-qm", "Select a custom merge driver")
        first = self.submit("First delivery")
        second = self.submit("Second delivery")
        self.service.start()
        self.wait_idle()
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit feature on main")

        driver = self.root / "merge-driver"
        driver.write_text('#!/bin/sh\ntest ! -e probe-marker || exit 1\ntouch probe-marker\ncp "$1" "$2"\n')
        driver.chmod(0o700)
        git(self.repo, "config", "merge.probe.driver", f"{shlex.quote(str(driver))} %B %A")
        git(self.repo, "config", "branch.main.mergeOptions", "-Xours")
        tasks = [self.store.task(task["id"]) for task in (first, second)]
        with (patch("zavod.repositories.isolated_merge_checkout", wraps=isolated_merge_checkout) as mirror,
              ExitStack() as fetch_refs):
            status = Repository(self.repo).branch_status(tasks, "main", [], fetch_refs)
        self.assertEqual(mirror.call_count, 1)
        self.assertEqual([ready.entry["id"] for ready in status.ready], [first["id"], second["id"]])
        self.assertEqual(status.conflicts, [])
        self.assertFalse((self.repo / "probe-marker").exists())

    def test_overview_releases_an_unchecked_target_after_process_death_in_smudge_filter(self):
        (self.repo / ".gitattributes").write_text("with-filter filter=overview\n")
        (self.repo / "with-filter").write_text("target file\n")
        git(self.repo, "add", ".gitattributes", "with-filter")
        git(self.repo, "commit", "-qm", "Add a file with a checkout filter")
        task = self.submit("Divergent delivery")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-qc", "release")
        self.service.start()
        self.wait_idle()
        self.close_store()

        worker = """
import sys
from zavod.runner import Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace

workspace = Workspace(sys.argv[1])
service = Service(Store(workspace.state / 'state.db'), Runner(workspace, sys.argv[2]), workspace, 1)
service.command('repository-status', {'repo': 'source'})
"""
        # A regular status check runs in the registered checkout before reaching the fallback.
        # Only the temporary checkout of main should invoke the filter.
        git(self.repo, "config", "attr.tree", "main")
        with self.blocked_commit_hooks(hook_name="overview-smudge") as wait_for_filter:
            filter_path = self.repo / ".git" / "hooks" / "overview-smudge"
            config = self.root / "main.gitconfig"
            git(self.repo, "config", "--file", str(config), "filter.overview.smudge", shlex.quote(str(filter_path)))
            git(self.repo, "config", "includeIf.onbranch:main.path", str(config))
            with subprocess.Popen([sys.executable, "-c", worker, str(self.ws.state), FAKE]) as process:
                try:
                    wait_for_filter()
                    checkout = Repository(self.repo).target_checkout("main")
                    self.assertIsNotNone(checkout)
                    process.kill()
                    self.assertEqual(process.wait(timeout=8), -signal.SIGKILL)
                finally:
                    if process.poll() is None:
                        process.kill()
            self.open_store()
            with patch("zavod.repositories.LOCAL_GIT_TIMEOUT", 5):
                self.service.start()
            self.assertIsNone(Repository(self.repo).target_checkout("main"))
            self.assertFalse(checkout.exists())
            self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD"), "release")
        git(self.repo, "config", "--unset", "includeIf.onbranch:main.path")
        git(self.repo, "switch", "main")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
        self.assertEqual((self.repo / "with-filter").read_text(), "target file\n")
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")

    def test_manual_merge_recovers_after_process_death_in_journaled_checkout(self):
        (self.repo / ".gitignore").write_text("local-cache\n")
        (self.repo / ".gitattributes").write_text("feature filter=manual-merge\n")
        git(self.repo, "add", ".gitignore", ".gitattributes")
        git(self.repo, "commit", "-qm", "Configure checkout attributes")
        ignored = self.repo / "local-cache"
        ignored.write_bytes(b"operator data\x00\n")
        task = self.submit("Manual journaled merge")
        self.service.start()
        self.wait_idle()
        task = self.store.task(task["id"])
        self.close_store()
        staged = git(self.repo, "ls-files", "--stage")

        worker = """
import sys
from zavod.runner import Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace

workspace = Workspace(sys.argv[1])
service = Service(Store(workspace.state / 'state.db'), Runner(workspace, sys.argv[2]), workspace, 1)
service.command('merge-branch', {'repo': 'source', 'task': int(sys.argv[3]), 'base': 'main', 'revision': sys.argv[4]})
"""
        with self.blocked_commit_hooks(hook_name="manual-smudge") as wait_for_filter:
            filter_path = self.repo / ".git" / "hooks" / "manual-smudge"
            git(self.repo, "config", "filter.manual-merge.smudge", shlex.quote(str(filter_path)))
            index_lock = self.repo / ".git" / "index.lock"
            journal = self.repo / ".git" / "zavod-publication" / "transaction"
            with subprocess.Popen([sys.executable, "-c", worker, str(self.ws.state), FAKE,
                                   str(task["id"]), task["revision"]]) as process:
                try:
                    wait_for_filter()
                    self.assertTrue(journal.exists())
                    self.assertTrue(index_lock.exists())
                    self.assertEqual(git(self.repo, "rev-parse", "main"), task["base"])
                    process.kill()
                    self.assertEqual(process.wait(timeout=8), -signal.SIGKILL)
                finally:
                    if process.poll() is None:
                        process.kill()
            self.open_store()
            with patch("zavod.repositories.LOCAL_GIT_TIMEOUT", 5):
                self.service.start()
                status = self.cmd("repository-status", repo="source")
            self.assertEqual([branch["id"] for branch in status["branches"]], [task["id"]])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            self.assertFalse(index_lock.exists())
            self.assertFalse(journal.exists())
            self.assertEqual(git(self.repo, "rev-parse", "main"), task["base"])
            self.assertEqual(git(self.repo, "ls-files", "--stage"), staged)
            self.assertEqual(ignored.read_bytes(), b"operator data\x00\n")

    def check_target_branch_merge_driver(self, *, checkout_target):
        (self.repo / ".gitattributes").write_text("feature merge=main-only\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", ".gitattributes", "feature")
        git(self.repo, "commit", "-qm", "Select a target-specific merge driver")
        driver = self.root / "merge-driver"
        driver.write_text('#!/bin/sh\ntest "$(git symbolic-ref --short HEAD)" = main && cp "$1" "$2"\n')
        driver.chmod(0o700)
        config = self.root / "main.gitconfig"
        git(self.repo, "config", "--file", str(config), "merge.main-only.driver", f"{shlex.quote(str(driver))} %B %A")
        git(self.repo, "config", "includeIf.onbranch:main.path", str(config))

        draft = self.cmd("draft", title="Merge with target driver", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        (self.repo / "feature").write_text("main's change\n")
        git(self.repo, "commit", "-qam", "Edit feature on main")
        target = git(self.repo, "rev-parse", "refs/heads/main")
        git(self.repo, "reset", "--hard", task["base"])
        if not checkout_target:
            git(self.repo, "switch", "-qc", "release", target)

        with self.advance_main_on_auto_merge(target):
            self.service.start()
            self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "merged", detail["turns"])
        self.assertEqual([(turn["stage"], turn["outcome"]) for turn in detail["turns"][-2:]],
                         [("code_review", "approve"), ("auto_merge", "merged")])
        self.assertEqual(git(self.repo, "rev-list", "--parents", "-1", "main").split()[1:],
                         [target, detail["revision"]])
        self.assertEqual(git(self.repo, "show", "main:feature"), "implemented")
        if not checkout_target:
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
            self.assertEqual((self.repo / "feature").read_text(), "main's change\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_auto_merge_signs_divergent_candidate_using_target_branch_options(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("SSH signing requires ssh-keygen")
        draft = self.cmd("draft", title="Sign the merge commit", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        target = self.make_linked_merge_target()
        tip = git(target, "rev-parse", "HEAD")
        index = Path(git(target, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        original_index = index.read_bytes()
        key = self.root / "signing-key"
        git(target, "config", "--worktree", "gpg.format", "ssh")
        git(target, "config", "--worktree", "user.signingKey", str(key))
        git(target, "config", "--worktree", "branch.main.mergeOptions", '"--gpg-sign"')

        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
        self.assertIn(str(key), turn["error"])
        self.assertEqual(git(target, "rev-parse", "HEAD"), tip)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertFalse((target / "feature").exists())
        self.assertEqual((target / "baseline").read_text(), "already tracked\n")

        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        allowed = self.root / "allowed-signers"
        allowed.write_text(f"test@example.invalid {key.with_suffix('.pub').read_text()}")
        git(target, "config", "--worktree", "gpg.ssh.allowedSignersFile", str(allowed))
        self.cmd("retry", job=turn["id"])
        self.wait_idle()
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
        self.assertEqual(git(target, "rev-parse", "HEAD^1", "HEAD^2").splitlines(), [tip, detail["revision"]])
        git(target, "verify-commit", "HEAD")
        self.assertEqual(git(target, "status", "--porcelain"), "")

    def check_auto_merge_signature_policy(self, key, value):
        baseline = self.repo / "baseline"
        baseline.write_text("already tracked\n")
        git(self.repo, "add", "baseline")
        git(self.repo, "commit", "-qm", "Populate the index")
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(self.repo, "config", "--worktree", key, value)
        draft = self.cmd("draft", title="Reject an unsigned fast-forward", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        index = self.repo / ".git" / "index"
        original_index = index.read_bytes()

        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "failed"))
        with self.assertRaises(Invalid):
            git(self.repo, "merge", "--ff-only", detail["revision"])
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), task["base"])
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual(baseline.read_text(), "already tracked\n")
        self.assertFalse((self.repo / "feature").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def recover_local_publication_after_process_death(self, *, phase, checkout_target=True, unregister=False):
        (self.repo / "baseline").write_text("already tracked\n")
        git(self.repo, "add", "baseline")
        git(self.repo, "commit", "-qm", "Populate the original index")
        draft = self.cmd("draft", title="Resume publication after process death", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        if not checkout_target:
            git(self.repo, "switch", "-qc", "release")
        registered_index = (self.repo / ".git" / "index").read_bytes()
        self.close_store()
        worker = """
from contextlib import contextmanager
import os
import sys
import threading
from unittest.mock import patch
from zavod.repositories import prepare_ref_update
from zavod.runner import Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace

@contextmanager
def interrupt(*args):
    with prepare_ref_update(*args):
        yield
        if sys.argv[3] == 'before':
            if sys.argv[4] == 'unregister':
                service.command('remove-repo', {'repo': 'source'})
            os.write(1, b'R')
            threading.Event().wait()
    if sys.argv[3] == 'after':
        os.write(1, b'R')
        threading.Event().wait()

workspace = Workspace(sys.argv[1])
service = Service(Store(workspace.state / 'state.db'), Runner(workspace, sys.argv[2]), workspace, 1)
with patch('zavod.repositories.prepare_ref_update', side_effect=interrupt):
    service.start()
    service.scheduler.join()
"""
        check_delivery = Repository.check_delivery
        recovered = []

        def observe_recovery(repository, *args, **kwargs):
            if checkout_target:
                recovered.append((git(self.repo, "status", "--porcelain"), git(self.repo, "ls-files"),
                                  (self.repo / ".git" / "index.lock").exists()))
            else:
                recovered.append(repository.target_checkout("main"))
            return check_delivery(repository, *args, **kwargs)

        hook = self.blocked_commit_hooks(hook_name="reference-transaction") if phase == "committed-hook" else nullcontext()
        commit_ref = phase != "before"
        with hook as wait_for_hook:
            with subprocess.Popen([sys.executable, "-c", worker, str(self.ws.state), FAKE, phase,
                                   "unregister" if unregister else ""],
                                  stdout=subprocess.PIPE) as process:
                try:
                    if wait_for_hook is not None:
                        wait_for_hook()
                    else:
                        with selectors.DefaultSelector() as selector:
                            selector.register(process.stdout, selectors.EVENT_READ)
                            self.assertTrue(selector.select(10), "Ref update did not reach the crash point")
                            self.assertEqual(os.read(process.stdout.fileno(), 1), b"R")
                    process.kill()
                    self.assertEqual(process.wait(timeout=20), -signal.SIGKILL)
                finally:
                    if process.poll() is None:
                        process.kill()
            self.open_store()
            approved = git(self.repo, "rev-parse", task["branch"])
            checkout = Repository(self.repo).target_checkout("main")
            self.assertIsNotNone(checkout)
            self.assertEqual(git(checkout, "rev-parse", "HEAD"), approved if commit_ref else task["base"])
            self.assertEqual(git(checkout, "ls-files"), "baseline")
            self.assertEqual((checkout / "feature").read_text(), "implemented\n")
            index_lock = Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index.lock"))
            self.assertTrue(index_lock.exists())

            with (patch.object(Repository, "check_delivery", autospec=True, side_effect=observe_recovery),
                  patch("zavod.repositories.LOCAL_GIT_TIMEOUT", 8)):
                if not checkout_target and not unregister:
                    self.cmd("halt")
                self.service.start()
                if not checkout_target:
                    self.assertIsNone(Repository(self.repo).target_checkout("main"))
                    self.assertFalse(checkout.exists())
                    self.assertEqual(self.store.task(task["id"])["state"], "delivered")
                    if unregister:
                        with self.service.changed, self.store.db:
                            self.assertEqual(self.cmd("repos"), [])
                            turn = self.cmd("show", task=task["id"])["turns"][-1]
                            self.assertEqual((turn["stage"], turn["status"], turn["attempts"]),
                                             ("auto_merge", "queued", 1))
                            self.assertIsNone(self.store.claim(self.service.build_slots))
                        git(self.repo, "switch", "main")
                        git(self.repo, "switch", "release")
                        self.cmd("add-repo", path=str(self.repo))
                    else:
                        self.cmd("resume")
                self.wait_idle()
        if checkout_target:
            self.assertEqual(recovered, [("", "baseline\nfeature" if commit_ref else "baseline", False)])
        else:
            self.assertEqual(recovered, [None])
            self.assertFalse(checkout.exists())
            self.assertFalse(index_lock.exists())
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), task["base"])
            self.assertEqual((self.repo / ".git" / "index").read_bytes(), registered_index)
            self.assertFalse((self.repo / "feature").exists())
            git(self.repo, "switch", "main")
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["attempts"]), ("merged", 2))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), approved)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_remove_repository_does_not_stop_a_claimed_auto_merge(self):
        draft = self.cmd("draft", title="Merge during unregister", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        ready = threading.Event()
        release = threading.Event()
        run = self.service.auto_merge

        def delayed_merge(job, control):
            ready.set()
            if not release.wait(8):
                raise TimeoutError("Automatic merge did not resume")
            run(job, control)

        with patch.object(self.service, "auto_merge", side_effect=delayed_merge):
            self.service.start()
            try:
                self.assertTrue(ready.wait(8))
                self.cmd("remove-repo", repo="source")
            finally:
                release.set()
            self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), detail["revision"])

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
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/zavod/merge-targets"),
                         result["revision"])
        self.cmd("delete", task=competitor["id"])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), "")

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
        self.assertIsNone(snapshot["missing_task"])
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
        self.assertEqual(self.cmd("config")["queued_experiments"], 1)
        self.assertEqual(self.service.view({"page": "build-hosts"})["queued_experiments"], 1)

        self.cmd("remove-repo", repo="source")
        linked = self.service.view({"task": task["id"], "exact_task": True, "repo": "other"})
        self.assertIsNone(linked["missing_task"])
        self.assertEqual(linked["repositories"], [str(other)])
        self.assertEqual([row["id"] for row in linked["tasks"]], [draft["id"]])
        self.assertEqual(linked["detail"], self.cmd("show", task=task["id"]))
        self.assertEqual(linked["thread"], self.cmd("chat", task=task["id"]))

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
        tip = self.store.task(ancestral["id"])["revision"]
        squash_revision = self.store.task(squashed["id"])["revision"]
        failures = []

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team"))
            if endpoint.startswith("/pulls?"):
                return json.dumps(dict(number=7, head=published["branch"], base="stable", source="team/project",
                                       revision=self.store.task(published["id"])["revision"], source_id=1, base_id=1))
            if f"head=team:{squashed['branch']}" in args:
                return json.dumps(dict(source_id=1, base_id=1, revision=squash_revision))
            if any(f"head=team:{task['branch']}" in args for task in (ready_before, ready_after)):
                return ""
            failures.append(next(arg for arg in args if arg.startswith("head=")))
            raise Invalid("Simulated history lookup failure")

        with patch.object(Repository, "branch_tip", return_value=nullcontext(tip)), \
                patch.object(Repository, "github", side_effect=github):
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
        tip = self.store.task(ancestral["id"])["revision"]
        squash_revisions = {f"head=team:{task['branch']}": self.store.task(task["id"])["revision"]
                            for task in (squashed, older_squashed)}
        history_calls = []
        now = 100.0

        run = subprocess.run

        def run_gh(command, *, timeout=None, **kwargs):
            nonlocal now
            if command[0] != "gh":
                return run(command, timeout=timeout, **kwargs)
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

        with patch.object(Repository, "branch_tip", return_value=nullcontext(tip)), \
                patch("zavod.repositories.monotonic", side_effect=lambda: now), \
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
        previous = self.cmd("show", task=task["id"])["author_report"]
        self.assertEqual(previous["revision"], branch["revision"])
        self.assertNotEqual(previous["turn"], job["id"])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/zavod/merge-targets"), target)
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
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/zavod/merge-targets"), target)
        self.assertEqual((worktree / "feature").read_text(), "partial resolution\n")
        self.cmd("reply", task=task["id"], message="keep both")
        self.wait_idle()
        resolved = self.cmd("show", task=task["id"])
        self.assertEqual(resolved["state"], "delivered")
        self.assertFalse(resolved["experiments"])
        self.assertEqual(resolved["base"], target)
        review = resolved["turns"][-1]
        self.assertEqual(self.store.review_files(resolved), [dict(path="feature", kind="production")])
        self.assertEqual(self.store.review_files(dict(resolved, base=task["base"])), [])
        self.assertEqual(resolved["author_report"], {
            "turn": job["id"], "revision": git(worktree, "rev-parse", "HEAD"),
            "checks": [{"check": "Inspect merge", "outcome": "passed", "detail": ""}]})
        self.assertEqual((review["stage"], review["revision"], review["outcome"]),
                         ("code_review", resolved["revision"], "approve"))
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), "")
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

    def test_conflict_queue_revalidates_task_after_the_ref_hook(self):
        task = self.submit("Conflict while another client deletes the task")
        self.service.start()
        self.wait_idle()
        (self.repo / "feature").write_text("replacement on main\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflict on main")
        approved = self.store.task(task["id"])["revision"]
        request = dict(repo="source", task=task["id"], revision=approved, base="main", project=None)

        with ThreadPoolExecutor() as pool:
            with self.blocked_commit_hooks(reference_phase="prepared") as wait_for_hook:
                queue = pool.submit(self.cmd, "resolve-conflicts", **request)
                wait_for_hook()
                view = pool.submit(self.service.view, {}).result(timeout=3)
                self.assertEqual(view["tasks"][0]["state"], "delivered")
                deleted = pool.submit(self.cmd, "delete", task=task["id"]).result(timeout=3)
                self.assertEqual(deleted["id"], task["id"])
            with self.assertRaises(Invalid):
                queue.result(timeout=5)
        self.assertEqual(self.cmd("jobs"), [])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), "")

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
                self.assertEqual(repository.integration_target(), "main")
                for key in tokens:
                    self.assertEqual(key in request.call_args.kwargs["env"], host == "git.example.test")

    def test_github_merge_uses_http_status_from_response_headers(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        denied = subprocess.CompletedProcess([], 1, stdout="HTTP/2.0 405 Method Not Allowed\n\n{}", stderr="Rejected")
        success = subprocess.CompletedProcess([], 0, stdout='HTTP/2.0 200 OK\n\n{"merged":true}\n')
        with patch("zavod.repositories.subprocess.run", side_effect=[denied, success]):
            with self.assertRaises(GitHubError) as error:
                repository.github("/pulls/8/merge", "--include")
            self.assertEqual(error.exception.status, 405)
            self.assertEqual(repository.github("/pulls/8/merge", "--include"), '{"merged":true}')

    def test_github_rate_limit_uses_retry_after_and_reset_headers(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        for status, headers, retry in (
                (429, "Retry-After: 80\r\n", 1080),
                (403, "X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 1090\r\n", 1090),
                (429, "", 1060),
                (403, "X-RateLimit-Remaining: 100\r\n", None)):
            with self.subTest(status=status, headers=headers):
                response = subprocess.CompletedProcess(
                    [], 1, stdout=f"HTTP/2.0 {status} Error\n{headers}\r\n{{}}", stderr="Rejected")
                with (patch("zavod.repositories.time", return_value=1000),
                      patch("zavod.repositories.subprocess.run", return_value=response),
                      self.assertRaises(GitHubError) as error):
                    repository.github("/pulls/8/merge", "--include")
                with patch("zavod.repositories.time", return_value=1000):
                    self.assertEqual(error.exception.rate_limit_retry_at(), retry)

    def test_exhausted_quota_does_not_make_an_ambiguous_graphql_write_retryable(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        headers = "HTTP/2 200 OK\r\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 1090\r\n\r\n"
        for body in ('{"errors":', '{"errors":[{"type":"FORBIDDEN"}]}',
                     '{"data":{"enablePullRequestAutoMerge":{"pullRequest":null}},"errors":[{"type":"RATE_LIMITED"}]}'):
            response = subprocess.CompletedProcess([], 1, stdout=headers + body, stderr="Request failed")
            with self.subTest(body=body), patch("zavod.repositories.subprocess.run", return_value=response):
                with self.assertRaises(GitHubError) as error:
                    repository.github_api("graphql", "--include")
                self.assertTrue(error.exception.is_ambiguous())
                self.assertIsNone(error.exception.rate_limit_retry_at())

    def test_paginated_github_reads_keep_rows_and_use_the_failing_pages_rate_limit(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        first = 'HTTP/2.0 200 OK\r\nX-RateLimit-Remaining: 1\r\n\r\n{"number":1,"source_id":2,"base_id":2}\n\n'
        second = 'HTTP/2.0 200 OK\n\n{"number":2,"source_id":2,"base_id":2}\n'
        limited = 'HTTP/2.0 429 Too Many Requests\nRetry-After: 150\n\n{}\n'
        responses = [subprocess.CompletedProcess([], 0, stdout=first + second),
                     subprocess.CompletedProcess([], 1, stdout=first + limited, stderr="Rate limit"),
                     subprocess.CompletedProcess([], 1, stdout=first, stderr="Connection closed")]
        with (patch("zavod.repositories.time", return_value=1000),
              patch("zavod.repositories.subprocess.run", side_effect=responses) as request):
            self.assertEqual([pull["number"] for pull in repository.open_pulls()], [1, 2])
            with self.assertRaises(MergePending) as pending, retry_github_reads():
                repository.open_pulls()
            with self.assertRaises(MergePending) as interrupted, retry_github_reads():
                repository.open_pulls()
            for call in request.call_args_list:
                self.assertIn("--include", call.args[0])
        self.assertEqual(pending.exception.retry_at, 1150)
        self.assertIsNone(interrupted.exception.retry_at)

    def test_checkout_status_does_not_wait_for_remote_checks_or_run_recovery(self):
        git(self.repo, "remote", "add", "origin", "https://user:fixture@github.com/team/project.git")
        git(self.repo, "remote", "add", "upstream", "git@github.com:original/project.git")
        (self.repo / "notes").write_text("unfinished")
        with (ThreadPoolExecutor(1) as pool, self.service.repository_locks[str(self.repo)],
              patch.object(Repository, "configure_destination") as discover,
              patch("zavod.service.recover_local_publication") as recover):
            preview = pool.submit(self.cmd, "checkout-status", repo="source").result(timeout=5)
        discover.assert_not_called()
        recover.assert_not_called()
        self.assertEqual(preview, {
            "connection": "network", "remote": "origin", "remotes": ["origin", "upstream"],
            "host": "github.com", "source_project": "github.com/team/project",
            "checkout_branch": "main", "dirty": True,
        })
        self.cmd("remove-repo", repo="source")
        with self.assertRaises(Invalid):
            self.cmd("checkout-status", repo=str(self.repo))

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
        self.assertEqual(status["pulls"], [])
        self.assertIn("branch_error", status)

        git(self.repo, "remote", "rename", "origin", "upstream")
        git(self.repo, "remote", "add", "fork", "git@github.com:someone/project.git")
        with patch.object(Repository, "github", side_effect=Invalid("GitHub unavailable")):
            status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["connection"], "multiple")
        self.assertCountEqual(status["remotes"], ["upstream", "fork"])
        self.assertIsNone(status["base"])
        self.assertIn("destination_error", status)

    def test_discovery_skips_remotes_without_a_same_host_candidate(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        git(self.repo, "remote", "add", "mirror", str(self.root / "mirror.git"))
        git(self.repo, "remote", "add", "other-host", "https://git.example.test/team/project.git")

        def github(endpoint="", *args, timeout=None):
            return "" if endpoint else json.dumps(dict(id=1, base="main", owner="team"))

        with (patch.object(Repository, "query_overview_pulls", QUERY_OVERVIEW_PULLS),
              patch.object(Repository, "github", side_effect=github) as gh,
              patch.object(Repository, "github_api") as graphql):
            status = self.cmd("repository-status", repo="source")
        graphql.assert_not_called()
        self.assertEqual(status["project"], "github.com/team/project")
        self.assertNotIn("upstream_project", status)
        self.assertNotIn("discovery_warning", status)
        self.assertEqual(status["pulls"], [])
        self.assertEqual([call.args[0] for call in gh.call_args_list], [""])

    def test_overview_queries_only_task_heads_and_destination_pins(self):
        task = self.submit("Publish a task using a reserved head")
        previous = self.submit("Published to the current target")
        elsewhere = self.submit("Published to a different target")
        missing = self.submit("Previously published PR is missing")
        self.service.start()
        self.wait_idle()
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        path = str(self.repo)
        revision = self.store.task(task["id"])["revision"]
        previous_revision = self.store.task(previous["id"])["revision"]
        alias = task["branch"] + "-2"
        with self.store.db:
            delivery = self.store.delivered_task(task["id"], path, revision)
            self.store.set_publication_branch(delivery, alias, target="fork", head=alias)
            for entry, repository_id, number in ((previous, 1, 3), (elsewhere, 2, 4), (missing, 1, 5)):
                approved = self.store.task(entry["id"])["revision"]
                delivery = self.store.delivered_task(entry["id"], path, approved)
                self.store.remember_pull(delivery, dict(host="github.com", repository_id=repository_id,
                                                        base="stable", number=number, revision=approved))
                self.store.mark_merged(path, entry["branch"], approved)

        source = dict(nameWithOwner="team/project", databaseId=1)
        approved_pull = dict(number=7, head=alias, revision=revision, state="OPEN", source=source,
                             title="Task PR", draft=False, base="stable", author=dict(login="author"))
        pinned_pull = dict(approved_pull, number=3, head=previous["branch"], revision=task["base"])
        competing = dict(approved_pull, number=8, revision=task["base"])
        other_fork = dict(approved_pull, number=9, source=dict(nameWithOwner="other/project", databaseId=2))
        heads = sorted([alias, previous["branch"], elsewhere["branch"], missing["branch"]])

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, node_id="R_project", base="stable", owner="team"))
            self.assertEqual(endpoint, "/pulls")
            return ""

        def respond(query):
            if len(queries) == 1:
                self.assertIn("pullRequest(number: 3)", query)
                self.assertIn("pullRequest(number: 5)", query)
                self.assertEqual(query.count("pullRequest(number:"), 2)
                self.assertEqual(query.count("headRefName:"), len(heads))
                node = dict(databaseId=1, pr0=pinned_pull, pr1=None)
                for index, head in enumerate(heads, start=2):
                    self.assertIn(f'pr{index}: pullRequests(states: [OPEN], headRefName: {json.dumps(head)}', query)
                    response = dict(nodes=[], pageInfo=dict(hasNextPage=False))
                    if head == alias:
                        response = dict(nodes=[competing, other_fork],
                                        pageInfo=dict(hasNextPage=True, endCursor="next-page"))
                    node[f"pr{index}"] = response
                body = dict(data=dict(node=node), errors=[dict(type="NOT_FOUND", path=["node", "pr1"])])
                return subprocess.CompletedProcess([], 1, stdout="HTTP/2 200 OK\n\n" + json.dumps(body),
                                                   stderr="Missing pull request")
            self.assertIn(f"headRefName: {json.dumps(alias)}", query)
            self.assertEqual(query.count("headRefName:"), 1)
            self.assertIn('after: "next-page"', query)
            self.assertNotIn("pullRequest(number:", query)
            return dict(databaseId=1, pr0=dict(nodes=[approved_pull], pageInfo=dict(hasNextPage=False)))

        with (self.scoped_pull_queries(respond) as queries,
              patch.object(Repository, "branch_tip", return_value=nullcontext(task["base"])),
              patch.object(Repository, "github", side_effect=github)):
            status = self.cmd("repository-status", repo="source")
        self.assertEqual(len(queries), 2)
        self.assertEqual([(pr["number"], pr["revision"]) for pr in status["pulls"]],
                         [(7, revision), (3, task["base"])])
        self.assertEqual(status["pulls"][0]["source"], "team/project")
        self.assertEqual(status["pulls"][0]["author"], "author")
        self.assertEqual(status["branches"], [])
        self.assertNotIn("branch_error", status)
        self.assertEqual(self.store.delivered_task(task["id"], path, revision)["pull_pins"],
                         [dict(host="github.com", repository_id=1, base="stable", number=7, revision=revision)])
        previous_delivery = self.store.delivered_task(previous["id"], path, previous_revision, allow_merged=True)
        self.assertEqual(previous_delivery["pull_pins"][0]["revision"], previous_revision)

    @contextmanager
    def scoped_pull_queries(self, respond):
        run = subprocess.run
        queries = []

        def run_gh(command, **options):
            if command[0] != "gh":
                return run(command, **options)
            self.assertEqual(command[4], "graphql")
            self.assertIn("id=R_project", command)
            self.assertIn("--include", command)
            self.assertGreater(options["timeout"], 0)
            self.assertLessEqual(options["timeout"], repositories.GITHUB_TIMEOUT)
            query = next(arg.removeprefix("query=") for arg in command if arg.startswith("query="))
            queries.append(query)
            node = respond(query)
            if isinstance(node, subprocess.CompletedProcess):
                return node
            body = json.dumps(dict(data=dict(node=node)))
            return subprocess.CompletedProcess(command, 0, stdout="HTTP/2 200 OK\n\n" + body)

        with (patch.object(Repository, "query_overview_pulls", QUERY_OVERVIEW_PULLS),
              patch("zavod.repositories.subprocess.run", side_effect=run_gh)):
            yield queries

    def test_delivery_queries_only_the_reserved_fork_head_and_destination_pin(self):
        task = self.submit("Publish from a reserved fork ref")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        details[original]["node_id"] = "R_project"
        alias = task["branch"] + "-2"
        head = "zavod-upstream/1/" + alias
        request = dict(repo="source", project=original, source_project=fork, base="stable",
                       task=task["id"], revision=revision)
        previous = task["base"]
        pin = dict(host="github.com", repository_id=1, number=7, base="stable", revision=previous)
        with self.store.db:
            delivery = self.store.delivered_task(task["id"], str(self.repo), revision)
            self.store.set_publication_branch(delivery, alias, target="original", head=head)
            self.store.remember_pull(delivery, dict(pin, repository_id=2, number=8))
            self.store.remember_pull(self.store.delivered_task(task["id"], str(self.repo), revision), pin)
        pull = dict(number=7, state="OPEN", head=head, base="stable", revision=previous, draft=False,
                    source=dict(nameWithOwner="team/fork", databaseId=2), author=None, title="Previous delivery")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            if not endpoint:
                return json.dumps(details[(project or repository.project).casefold()])
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            self.assertIn(f"head=team:{head}", args)
            return ""

        def respond(query):
            self.assertEqual(query.count("headRefName:"), 1)
            self.assertIn(f'headRefName: "{head}", first: 100', query)
            self.assertEqual(query.count("pullRequest(number:"), 1)
            self.assertIn("pr0: pullRequest(number: 7)", query)
            return dict(databaseId=1, pr0=pull, pr1=dict(nodes=[pull], pageInfo=dict(hasNextPage=False)))

        with (patch.object(Repository, "github", autospec=True, side_effect=github),
              self.scoped_pull_queries(respond) as queries):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            for command in ("create-pr", "resolve-conflicts"):
                with self.assertRaises(Invalid):
                    self.cmd(command, **request)
            # GitHub still reports the old PR revision after a teammate moved the fork ref.
            ref = "refs/heads/" + head
            git(self.repo, "commit", "--allow-empty", "-qm", "Concurrent change")
            competing = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "push", str(remotes["origin"]), f"HEAD:{ref}")
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **request, number=7, pull_revision=previous)
            self.assertEqual(git(remotes["origin"], "rev-parse", ref), competing)
            delivery = self.store.delivered_task(task["id"], str(self.repo), revision)
            self.assertIn(pin, delivery["pull_pins"])
            git(remotes["origin"], "update-ref", ref, previous, competing)
            self.assertEqual(self.cmd("update-pr", **request, number=7, pull_revision=previous), {"number": 7})
            self.assertEqual(git(remotes["origin"], "rev-parse", ref), revision)
            delivery = self.store.delivered_task(task["id"], str(self.repo), revision)
            self.assertIn(dict(pin, revision=revision), delivery["pull_pins"])
            self.assertEqual(len(queries), 4)

    def test_delivery_paginates_only_the_task_head_and_requires_every_page(self):
        task = self.submit("Find a release PR on the second scoped page")
        self.service.start()
        self.wait_idle()
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        revision = self.store.task(task["id"])["revision"]
        delivery = self.store.delivered_task(task["id"], str(self.repo), revision)
        head = task["branch"]
        request = dict(repo="source", project="github.com/team/project", base="stable", task=task["id"], revision=revision)
        pull = dict(number=7, state="OPEN", head=head, base="release", revision=revision, draft=False,
                    source=dict(nameWithOwner="team/project", databaseId=1), author=None, title="Release PR")
        others = [dict(pull, number=100 + index, source=dict(databaseId=index + 2, nameWithOwner=f"fork{index}/project"))
                  for index in range(100)]

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, node_id="R_project"))
            if endpoint == "/pulls/7":
                return json.dumps(dict(pull, state="open", base="stable", merged=False, source_id=1, base_id=1))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            self.assertIn(f"head=team:{head}", args)
            return ""

        def respond(query):
            self.assertEqual(query.count("pullRequests("), 1)
            self.assertIn(f'pullRequests(states: [OPEN], headRefName: "{head}", first: 100', query)
            self.assertNotIn("pullRequest(number:", query)
            scoped = [row for row in upstream if row["head"] == head]
            if "after:" not in query:
                return dict(databaseId=1, pr0=dict(nodes=scoped[:100], pageInfo=dict(hasNextPage=True, endCursor="next")))
            self.assertIn('after: "next"', query)
            if failure == "timeout":
                raise subprocess.TimeoutExpired("gh", 60)
            if failure == "throttled":
                return subprocess.CompletedProcess([], 1, stdout="HTTP/2 429 Error\nRetry-After: 90\n\n{}", stderr="Limited")
            if failure == "partial":
                return dict(databaseId=1)
            if failure == "missing cursor":
                return dict(databaseId=1, pr0=dict(nodes=[], pageInfo=dict(hasNextPage=True, endCursor=None)))
            if failure == "missing source ID":
                return dict(databaseId=1, pr0=dict(nodes=[dict(pull, source={})], pageInfo=dict(hasNextPage=False)))
            return dict(databaseId=1, pr0=dict(nodes=scoped[100:], pageInfo=dict(hasNextPage=False)))

        repository = Repository(self.repo)
        failure = None
        with (self.scoped_pull_queries(respond) as queries, patch.object(Repository, "github", side_effect=github),
              patch.object(Repository, "branch_tip", return_value=nullcontext(task["base"])),
              patch.object(Repository, "create_pr") as create, ExitStack() as refs):
            for pages in (1, 20):
                upstream = others + [dict(head=f"unrelated-{index}") for index in range(pages * 100)] + [pull]
                queries.clear()
                with self.assertRaisesRegex(Invalid, "no longer ready"):
                    self.cmd("create-pr", **request)
                self.assertEqual(len(queries), 2)
            queries.clear()
            repository.conflicts_after_merge([], "stable", task["base"], refs)
            destination = dict(project=request["project"], repository_id=1, base="stable", number=7, head=head)
            _, status = repository.auto_merge_status(delivery, destination, refs)
            self.assertEqual(status.ready[0].entry["pull"]["number"], 7)
            self.assertEqual(queries, [])
            for failure in ("timeout", "throttled", "partial", "missing cursor", "missing source ID"):
                with self.subTest(failure=failure), self.assertRaises((GitHubTimeout, GitHubError)):
                    self.cmd("create-pr", **request)
                with self.assertRaises(MergePending) as pending:
                    repository.auto_merge_status(delivery, None, refs)
                if failure == "throttled":
                    self.assertIsNotNone(pending.exception.retry_at)
            create.assert_not_called()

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
        settings = {"base": "stable", "squash": True}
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
            self.assertTrue(self.ws.task_worktree(task).is_dir())
            self.assertEqual(self.cmd("merge-pr", **request), expected)
            self.assertFalse(self.ws.task_worktree(task).exists())
            self.assertEqual(writes, [("--method", "PUT", "--include", "-f", f"sha={revision}",
                                       "-f", "merge_method=squash")] * 4)
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
            self.assertGreater(self.service.view({})["repository_version"], before["repository_version"])

            with patch.object(Repository, "remote_heads", return_value={task["branch"]: revision}):
                rebased = self.submit("merge the approved GitHub pull request by rebase")
            self.wait_idle()
            rebase_head = self.store.task(rebased["id"])["revision"]
            number = 8
            settings.update(squash=False, rebase=True)
            pull.update(head=rebased["branch"], revision=rebase_head)
            confirmation["revision"] = rebase_head
            self.assertEqual(self.cmd("merge-pr", **{**request, "number": number, "revision": rebase_head}),
                             {"number": number, "revision": merge_revision})
            self.assertEqual(writes[-1], ("--method", "PUT", "--include", "-f", f"sha={rebase_head}",
                                          "-f", "merge_method=rebase"))
            self.assertEqual(self.cmd("show", task=rebased["id"])["state"], "merged")

    def test_periodic_pull_check_reviews_then_pushes_only_the_original_head(self):
        task = self.submit("Publish a feature")
        unpublished = self.submit("Local feature")
        self.service.start()
        self.wait_idle()
        path = str(self.repo)
        approved = self.store.task(task["id"])["revision"]
        remotes, details, transport = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        head = "zavod-upstream/1/" + task["branch"]
        ref = "refs/heads/" + head
        remote = remotes["origin"]
        pull = dict(number=7, head=head, base="stable", source_id=2, base_id=1, state="open", merged=False)
        git(self.repo, "push", str(remote), f"{approved}:{ref}", task["branch"])

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            if endpoint.startswith("/pulls?") or endpoint == "/pulls/7":
                if project != original:
                    return ""
                return json.dumps(dict(pull, revision=git(remote, "rev-parse", ref)))
            self.assertIn("state=closed", args)
            return ""

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo=path, source_project=fork, project=original)
            initial = self.cmd("jobs")
            self.service.check_pulls(path)
            self.assertEqual(self.cmd("jobs"), initial)
            (self.repo / "feature").write_text("outside change\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Merge another PR outside Zavod")
            git(self.repo, "push", str(remotes["canonical"]), "main:stable")
            target = git(self.repo, "rev-parse", "HEAD")
            self.cmd("config", auto_resolve_conflicts=False)
            self.service.check_pulls(path)
            self.cmd("config", auto_resolve_conflicts=True)
            self.cmd("halt")
            self.service.check_pulls(path)
            self.assertEqual(self.cmd("jobs"), initial)
            self.cmd("resume")
            self.service.check_pulls(path)
            self.wait_idle()
            resolved = self.cmd("show", task=task["id"])
            resolution, review = resolved["turns"][-2:]
            self.assertEqual((resolution["revision"], resolution["merge_target"]), (approved, target))
            self.assertEqual((review["outcome"], review["revision"]), ("approve", resolved["revision"]))
            self.assertEqual(len(self.cmd("show", task=unpublished["id"])["turns"]), 2)
            self.assertEqual(git(remote, "rev-parse", ref), approved)
            self.close_store()
            self.open_store()
            self.cmd("set-pr-target", repo=path, source_project=fork, project=fork)
            self.service.check_pulls(path)
            self.cmd("set-pr-target", repo=path, source_project=fork, project=original)
            with patch.dict(pull, number=8):
                self.service.check_pulls(path)
            self.assertEqual(git(remote, "rev-parse", ref), approved)

            # Move the branch after the last GitHub read, immediately before Git checks the lease.
            competing = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-m", "New PR work")
            git(self.repo, "push", str(remote), f"{competing}:refs/heads/other")
            send = transport.side_effect

            def race(checkout, *args, **options):
                if "push" in args:
                    git(remote, "update-ref", ref, competing, approved)
                return send(checkout, *args, **options)

            before = self.store.chat(task["id"])
            with patch("zavod.repositories.network_git", side_effect=race), self.assertLogs("zavod.service", level="WARNING"):
                self.service.check_pulls(path)
            self.assertEqual(git(remote, "rev-parse", ref), competing)
            self.assertEqual(self.store.chat(task["id"]), before)
            pin, = self.store.delivered_task(task["id"], path, resolved["revision"])["pull_pins"]
            self.assertEqual(pin["revision"], approved)

            git(remote, "update-ref", ref, approved, competing)
            # Interrupt recording after a successful push. The monitor must reconcile without pushing twice.
            with patch.object(self.store, "remember_pull", side_effect=sqlite3.OperationalError), \
                    self.assertRaises(sqlite3.OperationalError):
                self.service.check_pulls(path)
            self.assertEqual(git(remote, "rev-parse", ref), resolved["revision"])
            self.assertEqual(self.store.chat(task["id"]), before)
            transport.reset_mock()
            with patch("zavod.service.PULL_CHECK_INTERVAL", 0.01):
                self.service.start()
                try:
                    self.wait(lambda: len(self.store.chat(task["id"])) > len(before))
                finally:
                    self.service.close()
            self.assertFalse(any("push" in call.args for call in transport.call_args_list))
            self.assertEqual(git(remote, "rev-parse", task["branch"]), approved)
            pin, = self.store.delivered_task(task["id"], path, resolved["revision"])["pull_pins"]
            self.assertEqual(pin, dict(host="github.com", repository_id=1, base="stable", number=7,
                                       revision=resolved["revision"]))
            self.close_store()
            self.open_store()
            self.service.check_pulls(path)
            confirmation, = self.store.chat(task["id"])[len(before):]
            self.assertEqual(confirmation["revision"], resolved["revision"])
            self.assertIn("PR #7", confirmation["body"])

    def test_periodic_pull_check_recovers_a_squashed_pr_update(self):
        self.check_periodic_squashed_pr_update(target_in_review=False)

    def test_periodic_pull_check_repairs_a_conflict_only_in_the_squashed_head(self):
        self.check_periodic_squashed_pr_update(target_in_review=True)

    def check_periodic_squashed_pr_update(self, *, target_in_review):
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(remote))
        git(self.repo, "push", str(remote), "main")
        if target_in_review:
            (self.repo / "feature").write_text("initial version\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Add feature on local main")
        draft = self.cmd("draft", title="cycle", experiments=False)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        path = str(self.repo)
        approved = self.store.task(task["id"])["revision"]
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=7, head=task["branch"], base="main", source_id=1, base_id=1,
                    state="open", merged=False)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, owner="team", base="main"))
            if "POST" in args:
                pull["commits"] = 1
                return "7"
            if endpoint.startswith("/pulls?") or endpoint == "/pulls/7":
                if "commits" not in pull:
                    return ""
                return json.dumps(dict(pull, revision=git(remote, "rev-parse", task["branch"])))
            self.assertIn("state=closed", args)
            return ""

        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)) as transport,
              patch.object(Repository, "github", side_effect=github)):
            self.cmd("create-pr", repo=path, project="github.com/team/project", base="main",
                     task=task["id"], revision=approved)
            original = self.assert_squashed_pr(remote, task["branch"], git(remote, "rev-parse", "main"), approved)
            if not target_in_review:
                (self.repo / "feature").write_text("outside change\n")
                git(self.repo, "add", "feature")
                git(self.repo, "commit", "-qm", "Another PR lands")
            git(self.repo, "push", str(remote), "main")
            self.assertIsNone(git(remote, "merge-tree", "--write-tree", "main", original, absent_status=1))
            self.service.check_pulls(path)
            self.wait_idle()
            detail = self.cmd("show", task=task["id"])
            reviewed = detail["revision"]
            repair, review = detail["turns"][-2:]
            self.assertEqual(repair["merge_target"], git(remote, "rev-parse", "main"))
            self.assertEqual((review["outcome"], review["revision"]), ("approve", reviewed))
            self.assertEqual(git(remote, "rev-parse", task["branch"]), original)
            if target_in_review:
                self.assertEqual(reviewed, approved)
                self.cmd("repository-status", repo=path)
            else:
                self.assertNotEqual(reviewed, approved)
            with (patch.object(self.store, "remember_pull", side_effect=sqlite3.OperationalError),
                  self.assertRaises(sqlite3.OperationalError)):
                self.service.check_pulls(path)
            published = git(remote, "rev-parse", task["branch"])
            self.assertEqual(git(remote, "rev-parse", published + "^1"), original)
            self.assertEqual(git(remote, "rev-parse", published + "^{tree}"),
                             git(self.repo, "rev-parse", reviewed + "^{tree}"))
            self.assertEqual(git(remote, "merge-tree", "--write-tree", "main", published),
                             git(self.repo, "rev-parse", reviewed + "^{tree}"))
            self.assertEqual(git(self.repo, "rev-parse", task["branch"]), reviewed)
            delivery = self.store.delivered_task(task["id"], path, reviewed)
            self.assertEqual(delivery["pr_commits"][published], reviewed)
            self.assertEqual(delivery["pull_pins"][0]["revision"], original)

            transport.reset_mock()
            self.service.check_pulls(path)
            self.assertFalse(any("push" in call.args for call in transport.call_args_list))
            pin, = self.store.delivered_task(task["id"], path, reviewed)["pull_pins"]
            self.assertEqual(pin["revision"], published)
            self.assertNotIn("auto_update", pin)
            self.assertEqual(self.store.chat(task["id"])[-1]["revision"], reviewed)

    def test_post_merge_scan_isolates_a_stale_legacy_pin(self):
        self.check_post_merge_legacy_pin(missing=False)

    def test_post_merge_scan_isolates_a_missing_legacy_repository(self):
        self.check_post_merge_legacy_pin(missing=True)

    def check_post_merge_legacy_pin(self, *, missing):
        unpublished = self.submit("Unpublished conflict")
        stale = self.submit("Legacy publication")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        path = str(self.repo)
        approved = self.store.task(unpublished["id"])["revision"]
        revision = self.store.task(stale["id"])["revision"]
        pin = dict(project="github.com/team/old", number=7, base="stable", revision=revision)
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET conflict_pull=? WHERE id=?", (json.dumps(pin), stale["id"]))
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        (self.repo / "feature").write_text("Merged change\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflicts with both deliveries")
        target = git(self.repo, "rev-parse", "HEAD")

        def github(endpoint="", *args, timeout=None, project=None):
            if project:
                self.assertEqual(project, pin["project"])
                if transient:
                    raise transient
                legacy_lookups.append(project)
                if missing:
                    raise GitHubError("Legacy repository not found", status=404)
                return "2"
            if not endpoint:
                return json.dumps(dict(id=1, node_id="R_project", base="stable", owner="team"))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            return ""

        def respond(query):
            self.assertNotIn("pullRequest(number:", query)
            self.assertEqual(query.count("headRefName:"), 1)
            self.assertIn(f'headRefName: "{unpublished["branch"]}"', query)
            return dict(databaseId=1, pr0=dict(nodes=[], pageInfo=dict(hasNextPage=False)))

        def scan():
            with ExitStack() as refs:
                return self.service.schedule_post_merge_conflicts(Repository(self.repo), path, "stable", target, refs,
                                                                  automatic=True)

        with (self.scoped_pull_queries(respond) as queries, patch.object(Repository, "github", side_effect=github),
              patch.object(Repository, "branch_tip", return_value=nullcontext(target))):
            legacy_lookups = []
            for transient in (GitHubTimeout("Legacy repository lookup timed out"), GitHubError("Limited", status=429)):
                with self.assertRaises(MergePending):
                    scan()
                self.assertEqual(queries, [])
                self.assertEqual(len(self.store.delivered_tasks(path)), 2)
            transient = None
            result = scan()
        self.assertEqual(legacy_lookups, [pin["project"]])
        self.assertEqual(len(queries), 1)
        self.assertEqual(result["conflict_resolution_tasks"], [unpublished["id"]])
        self.assertIn("conflict_check_error", result)
        job = self.cmd("show", task=unpublished["id"])["turns"][-1]
        self.assertEqual((job["revision"], job["merge_target"], job["status"]), (approved, target, "queued"))
        self.assertEqual(self.store.delivered_task(stale["id"], path, revision)["conflict_pull"], pin)

    def test_post_merge_conflict_preserves_manual_and_automatic_publication(self):
        manual = self.submit("Manual repair")
        automatic = self.submit("Automatic repair")
        self.service.start()
        self.wait_idle()
        path = str(self.repo)
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        git(self.repo, "push", str(remote), manual["branch"], automatic["branch"])
        original = git(remote, "rev-parse", manual["branch"])
        request = dict(repo=path, project="github.com/team/project", base="stable", task=manual["id"])

        def pull(number, task):
            return dict(number=number, head=task["branch"], base="stable", source_id=1, base_id=1,
                        state="open", merged=False, revision=git(remote, "rev-parse", task["branch"]))

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, owner="team", base="stable"))
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, [pull(7, manual), pull(8, automatic)]))
            if endpoint in ("/pulls/7", "/pulls/8"):
                return json.dumps(pull(7, manual) if endpoint == "/pulls/7" else pull(8, automatic))
            self.assertIn("state=closed", args)
            return ""

        def advance_target(change):
            (self.repo / "feature").write_text(change + "\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", change)
            git(self.repo, "push", str(remote), "main:stable")
            return git(self.repo, "rev-parse", "HEAD")

        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            advance_target("First conflict")
            self.cmd("resolve-conflicts", **request, revision=original)
            self.wait_idle()
            self.service.check_pulls(path)
            self.wait_idle()
            first = self.store.task(manual["id"])["revision"]
            self.assertNotEqual(first, original)
            self.assertNotEqual(self.store.task(automatic["id"])["revision"], git(remote, "rev-parse", automatic["branch"]))

            # Another merge lands before either reviewed repair has been pushed.
            target = advance_target("Second conflict")
            with ExitStack() as refs:
                result = self.service.schedule_post_merge_conflicts(Repository(self.repo), path, "stable", target, refs)
            self.assertCountEqual(result["conflict_resolution_tasks"], [manual["id"], automatic["id"]])
            self.wait_idle()
            self.service.check_pulls(path)
            for task in (manual, automatic):
                reviewed = self.cmd("show", task=task["id"])
                repair, review = reviewed["turns"][-2:]
                self.assertEqual((repair["merge_target"], review["outcome"]), (target, "approve"))
                expected = original if task == manual else reviewed["revision"]
                self.assertEqual(git(remote, "rev-parse", task["branch"]), expected)
                pin, = self.store.delivered_task(task["id"], path, reviewed["revision"])["pull_pins"]
                self.assertEqual(pin["revision"], expected)
                self.assertNotIn("auto_update", pin)
            final = self.store.task(manual["id"])["revision"]
            git(self.repo, "merge-base", "--is-ancestor", first, final)
            self.cmd("update-pr", **request, number=7, revision=final, pull_revision=original)
            self.assertEqual(git(remote, "rev-parse", manual["branch"]), final)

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

        def transport(checkout, *args, environment=None, **options):
            self.assertEqual(transport_endpoint(environment), "git@github.com:team/project.git")
            return local_transport(checkout, args, remote, environment, **options)

        def github(endpoint="", *args, timeout=None):
            nonlocal landed
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=True))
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
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/zavod/merge-targets"), target)

            self.cmd("resume")
            self.wait_idle()
            resolved = self.cmd("show", task=task["id"])
            self.assertEqual((resolved["state"], resolved["base"]), ("delivered", target))
            self.assertEqual(resolved["turns"][-1]["outcome"], "approve")
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), "")
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["conflicts"], [])
            branch, = [entry for entry in status["branches"] if entry["id"] == task["id"]]
            self.assertEqual((branch["revision"], branch["pull"]),
                             (resolved["revision"], {"number": 8, "revision": approved}))
            self.assertEqual(self.cmd("update-pr", repo="source", project=request["project"], base=request["base"],
                                      task=task["id"], revision=resolved["revision"], number=8, pull_revision=approved),
                             {"number": 8})
            self.assertEqual(git(remote, "rev-parse", f"refs/heads/{task['branch']}"), resolved["revision"])

    def assert_squashed_pr(self, remote, branch, base, approved):
        head = git(remote, "rev-parse", f"refs/heads/{branch}")
        self.assertNotEqual(head, approved)
        self.assertEqual(git(remote, "rev-list", f"{base}..{head}"), head)
        self.assertEqual(git(remote, "rev-parse", head + "^{tree}"), git(self.repo, "rev-parse", approved + "^{tree}"))
        self.assertEqual(git(remote, "show", "-s", "--format=%P", head), git(self.repo, "merge-base", base, approved))
        return head

    def make_multiple_merge_bases(self):
        root = git(self.repo, "rev-parse", "HEAD")
        for branch, name in (("main", "a"), ("stable", "b")):
            if branch == "stable":
                git(self.repo, "switch", "-qc", branch, root)
            (self.repo / name).write_text(name)
            git(self.repo, "add", name)
            git(self.repo, "commit", "-qm", f"Add {name}")
        second = git(self.repo, "rev-parse", "stable")
        git(self.repo, "merge", "-qm", "Remote merge", "main")
        (self.repo / "remote-only").write_text("keep")
        git(self.repo, "add", "remote-only")
        git(self.repo, "commit", "-qm", "Advance target")
        git(self.repo, "switch", "main")
        git(self.repo, "merge", "-qm", "Local merge", second)

    @contextmanager
    def multiple_base_pr(self, task, approved):
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "stable")
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team"))
            return "8" if "POST" in args else ""

        request = dict(repo="source", project="github.com/team/project", base="stable", task=task["id"], revision=approved)
        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            yield remote, request

    def test_create_pr_uses_only_target_attributes_for_multiple_merge_bases(self):
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Common feature")
        self.make_multiple_merge_bases()
        git(self.repo, "switch", "stable")
        (self.repo / "feature").write_text("target\n")
        git(self.repo, "commit", "-qam", "Edit feature on target")
        git(self.repo, "switch", "main")
        task = self.submit("Edit feature on task")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        self.assertEqual(len(git(self.repo, "merge-base", "--all", "stable", approved).splitlines()), 2)
        attributes = self.repo / ".git/info/attributes"
        attributes.write_text("feature merge=union\n")
        local = git(self.repo, "merge-tree", "--write-tree", "stable", approved)
        self.assertEqual(git(self.repo, "show", local + ":feature"), "target\nimplemented")
        with self.multiple_base_pr(task, approved) as (remote, request):
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            self.assertEqual(git(remote, "for-each-ref", "--format=%(refname)"), "refs/heads/stable")
            status = self.cmd("repository-status", repo="source")
            self.assertEqual([entry["revision"] for entry in status["conflicts"]], [approved])
            self.assertEqual(self.store.delivered_task(task["id"], str(self.repo), approved)["pr_commits"], {})

            # Now the target explicitly requests union, while the checkout forbids it.
            git(self.repo, "switch", "stable")
            (self.repo / ".gitattributes").write_text("feature merge=union\n")
            git(self.repo, "add", ".gitattributes")
            git(self.repo, "commit", "-qm", "Use union on the target")
            git(self.repo, "push", str(remote), "stable")
            git(self.repo, "switch", "main")
            attributes.write_text("feature -merge\n")
            with patch("zavod.repositories.supports_tree_attributes", return_value=False):
                status = self.cmd("repository-status", repo="source")
                self.assertEqual([entry["revision"] for entry in status["branches"]], [approved])
            self.cmd("create-pr", **request)
        published = git(remote, "rev-parse", task["branch"])
        self.assertEqual(git(remote, "rev-list", f"stable..{published}"), published)
        self.assertEqual(git(remote, "show", published + ":feature"), "target\nimplemented")
        delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
        self.assertEqual(delivery["pr_commits"], {published: approved})

    def test_create_pr_preserves_both_deletions_across_multiple_merge_bases(self):
        self.make_multiple_merge_bases()
        task = self.submit("Delete both files")
        invoke = self.runner.invoke

        def delete_files(path, temp, context, *args, **kwargs):
            if context["turn"]["stage"] == "implement":
                git(path, "rm", "a", "b")
            return invoke(path, temp, context, *args, **kwargs)

        with patch.object(self.runner, "invoke", side_effect=delete_files):
            self.service.start()
            self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        self.assertEqual(len(git(self.repo, "merge-base", "--all", "stable", approved).splitlines()), 2)
        expected = git(self.repo, "merge-tree", "--write-tree", "stable", approved)
        self.assertEqual(git(self.repo, "ls-tree", "--name-only", expected).splitlines(), ["feature", "remote-only"])
        with self.multiple_base_pr(task, approved) as (remote, request):
            git(self.repo, "config", "merge.custom.driver", "true")
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            self.assertEqual(git(remote, "for-each-ref", "--format=%(refname)"), "refs/heads/stable")
            git(self.repo, "config", "--unset", "merge.custom.driver")
            self.cmd("create-pr", **request)
        published = git(remote, "rev-parse", task["branch"])
        self.assertEqual(git(remote, "rev-list", f"stable..{published}"), published)
        self.assertEqual(git(remote, "merge-tree", "--write-tree", "stable", published), expected)
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), approved)

    @unittest.skipUnless(shutil.which("jq"), "Exercise the GitHub CLI response filter with jq")
    def test_auto_merge_rejects_a_target_rewind_during_pr_creation(self):
        self.check_target_rewind_during_creation(lose_response=False)

    def test_auto_merge_rejects_a_target_rewind_after_lost_creation_response(self):
        self.check_target_rewind_during_creation(lose_response=True)

    def test_auto_merge_checks_unsquashed_pr_after_lost_creation_response(self):
        self.check_target_rewind_during_creation(lose_response=True, squash=False)

    def test_auto_merge_rejects_rewind_after_overview_recovers_creation(self):
        self.check_target_rewind_during_creation(lose_response=True, refresh=True)

    def test_auto_merge_rejects_rewind_after_manual_creation(self):
        self.check_target_rewind_during_creation(lose_response=False, manual=True)

    def check_target_rewind_during_creation(self, *, lose_response, squash=True, refresh=False, manual=False):
        root = git(self.repo, "rev-parse", "main")
        (self.repo / "removed").write_text("must not return")
        git(self.repo, "add", "removed")
        git(self.repo, "commit", "-qm", "Commit removed during publication")
        draft = self.cmd("draft", title="cycle" if squash else "One change", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        pull = {}
        writes = []
        now = time()
        defer_listing = manual

        def rewind():
            git(remote, "update-ref", "refs/heads/stable", root, task["base"])
            pull["base_revision"] = root
            pull["commits"] = int(git(remote, "rev-list", "--count", f"stable..{pull['revision']}"))

        def github(endpoint="", *args, timeout=None):
            nonlocal defer_listing
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team", squash=True))
            if endpoint.startswith("/pulls?"):
                if defer_listing:
                    defer_listing = False
                    raise GitHubTimeout("Listing temporarily unavailable")
                return json.dumps(pull) if pull else ""
            if "state=closed" in args or endpoint.startswith("/rules/"):
                return ""
            if endpoint == "/pulls/8":
                return json.dumps(pull)
            writes.append(endpoint)
            self.assertEqual(endpoint, "/pulls")
            approved = git(self.repo, "rev-parse", task["branch"])
            if squash:
                published = self.assert_squashed_pr(remote, task["branch"], task["base"], approved)
            else:
                published = git(remote, "rev-parse", task["branch"])
                self.assertEqual(published, approved)
            pull.update(number=8, head=task["branch"], revision=published, source_id=1, base="stable", base_id=1,
                        base_revision=task["base"], commits=1, state="open", merged=False, mergeable=True, draft=False)
            if manual:
                return "8"
            if not refresh:
                rewind()
            if lose_response:
                raise GitHubTimeout("Connection closed after creation")

            def filter_response(commits):
                response = dict(number=8, commits=commits, head=dict(ref=task["branch"], sha=published, repo=dict(id=1)),
                                base=dict(ref="stable", sha=root, repo=dict(id=1)))
                return subprocess.check_output(["jq", "-r", args[args.index("--jq") + 1]],
                                               input=json.dumps(response), text=True).strip()

            self.assertEqual(filter_response(1), "8")
            return filter_response(pull["commits"])

        def deferred():
            return self.store.rows("SELECT retry_at FROM jobs WHERE stage='auto_merge' AND status='queued' AND retry_at>0")

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            self.service.start()
            if lose_response or manual:
                self.wait(deferred)
                if refresh or manual:
                    approved = self.store.task(task["id"])["revision"]
                    if manual:
                        self.cmd("create-pr", repo="source", project="github.com/team/project", base="stable",
                                 task=task["id"], revision=approved)
                    self.cmd("repository-status", repo="source")
                    delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
                    pin, = delivery["pull_pins"]
                    self.assertEqual((pin["number"], pin["revision"]), (8, pull["revision"]))
                    rewind()
                with self.service.changed:
                    now = deferred()[0]["retry_at"]
                    self.service.notify()
            self.wait_idle()
            self.cmd("repository-status", repo="source")
        self.assertEqual(writes, ["/pulls"])
        self.assertEqual(pull["commits"], 2)
        self.assertEqual(git(remote, "rev-parse", "stable"), root)
        job, = self.store.rows("SELECT * FROM jobs WHERE stage='auto_merge'")
        self.assertEqual((job["status"], job["attempts"]), ("failed", 2 if lose_response or manual else 1))
        if manual:
            self.assertIsNone(job["auto_merge_destination"])
        else:
            self.assertIsNone(json.loads(job["auto_merge_destination"])["number"])
        delivery = self.store.delivered_task(task["id"], str(self.repo), job["revision"])
        self.assertEqual(delivery["pull_pins"], [pin] if refresh or manual else [])

    def test_auto_merge_confirms_a_divergent_squash_with_an_unused_driver(self):
        self.check_divergent_squash("automatic")

    def test_manual_merge_confirms_a_divergent_squash_with_an_unused_driver(self):
        self.check_divergent_squash("manual")

    def test_refresh_confirms_a_divergent_squash_with_an_unused_driver(self):
        self.check_divergent_squash("refresh")

    def test_manual_merge_ignores_a_checkout_local_binary_override(self):
        self.check_divergent_squash("manual", binary_override=True)

    def test_refresh_ignores_a_checkout_local_binary_override(self):
        self.check_divergent_squash("refresh", binary_override=True)

    def check_divergent_squash(self, mode, *, binary_override=False):
        if binary_override:
            (self.repo / "shared").write_text("first\nmiddle\nlast\n")
            git(self.repo, "add", "shared")
            git(self.repo, "commit", "-qm", "Common text")
            git(self.repo, "branch", "stable")
            (self.repo / "shared").write_text("reviewed\nmiddle\nlast\n")
            git(self.repo, "commit", "-qam", "Edit first line")
        draft = self.cmd("draft", title="cycle", auto_merge=mode == "automatic", experiments=False)
        task = self.cmd("submit", task=draft["id"])
        if binary_override:
            git(self.repo, "switch", "stable")
            (self.repo / "shared").write_text("first\nmiddle\ntarget\n")
        else:
            git(self.repo, "switch", "-qc", "stable")
            (self.repo / "target-only").write_text("keep")
            git(self.repo, "add", "target-only")
            git(self.repo, "config", "merge.unused.driver", "true")
        git(self.repo, "commit", "-qam", "Advance the remote target")
        target = git(self.repo, "rev-parse", "stable")
        git(self.repo, "switch", "main")
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "stable^:refs/heads/stable" if binary_override else "stable")
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        pull = {}

        def land():
            tree = git(remote, "merge-tree", "--write-tree", target, pull["revision"])
            if binary_override:
                self.assertEqual(git(remote, "show", tree + ":shared"), "reviewed\nmiddle\ntarget")
            else:
                self.assertEqual(git(remote, "ls-tree", "--name-only", tree), "feature\ntarget-only")
            landed = git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                         "commit-tree", tree, "-p", target, "-m", "Squash on divergent target")
            git(remote, "update-ref", "refs/heads/stable", landed, target)
            pull.update(merged=True, state="closed", merge_revision=landed)
            return landed

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team", squash=True))
            if endpoint.startswith("/pulls?") or endpoint.startswith("/rules/"):
                return ""
            if "state=closed" in args:
                return json.dumps(pull) if pull.get("merged") else ""
            if endpoint == "/pulls":
                approved = git(self.repo, "rev-parse", task["branch"])
                if binary_override:
                    git(self.repo, "push", str(remote), "stable")
                    (self.repo / ".git/info/attributes").write_text("shared -merge\n")
                    self.assertIsNone(git(self.repo, "merge-tree", "--write-tree", target, approved, absent_status=1))
                published = self.assert_squashed_pr(remote, task["branch"], target, approved)
                pull.update(number=8, head=task["branch"], revision=published, source_id=1, base="stable", base_id=1,
                            base_revision=target, commits=1, state="open", merged=False, mergeable=True, draft=False)
                return "8"
            if endpoint == "/pulls/8":
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            return json.dumps(dict(merged=True, sha=land()))

        request = dict(repo="source", project="github.com/team/project", base="stable")
        schedule = self.service.schedule_post_merge_conflicts
        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github),
              patch.object(self.service, "schedule_post_merge_conflicts", wraps=schedule) as scan):
            self.service.start()
            self.wait_idle()
            if mode != "automatic":
                approved = self.store.task(task["id"])["revision"]
                self.cmd("create-pr", **request, task=task["id"], revision=approved)
                if mode == "manual":
                    result = self.cmd("merge-pr", **request, number=8, revision=pull["revision"])
                    self.assertEqual(result["revision"], pull["merge_revision"])
                else:
                    land()
                    self.assertNotIn("branch_error", self.cmd("repository-status", repo="source"))
            detail = self.cmd("show", task=task["id"])
            self.assertEqual(detail["state"], "merged", detail["turns"][-1])
            self.assertEqual(detail["revision"], git(self.repo, "rev-parse", task["branch"]))
            self.assertFalse(self.ws.task_worktree(task).exists())
            if mode != "refresh":
                scan.assert_called_once()
                self.assertEqual(scan.call_args.args[3], pull["merge_revision"])

    def test_landed_merge_cannot_use_a_local_driver_to_discard_a_reviewed_change(self):
        (self.repo / ".gitattributes").write_text("feature merge=local\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", ".gitattributes", "feature")
        git(self.repo, "commit", "-qm", "Common feature")
        git(self.repo, "switch", "-qc", "review")
        (self.repo / "feature").write_text("reviewed\n")
        git(self.repo, "commit", "-qam", "Edit feature on task")
        reviewed = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")
        (self.repo / "feature").write_text("target\n")
        git(self.repo, "commit", "-qam", "Edit feature on target")
        git(self.repo, "config", "merge.local.driver", "true")
        # The local driver silently keeps the target's version of the file.
        tree = git(self.repo, "merge-tree", "--write-tree", "main", reviewed)
        self.assertEqual(tree, git(self.repo, "rev-parse", "main^{tree}"))
        landed = git(self.repo, "commit-tree", tree, "-p", "main", "-m", "Drop the task change")
        with self.assertRaises(Invalid):
            Repository(self.repo).check_landed_merge(landed, landed, reviewed, git)

    def test_auto_merge_stops_when_a_target_advance_changes_the_squashed_deletion(self):
        self.check_squashed_deletion(automatic=True)

    def test_manual_merge_does_not_credit_a_target_advance_during_the_merge(self):
        self.check_squashed_deletion(automatic=False)

    def check_squashed_deletion(self, *, automatic):
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        (self.repo / "obsolete").write_text("remove me")
        git(self.repo, "add", "obsolete")
        git(self.repo, "commit", "-qm", "Add obsolete file on local main")
        draft = self.cmd("draft", title="Remove obsolete file", auto_merge=automatic, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        invoke = self.runner.invoke
        pull = {}
        writes = []

        def delete_file(path, temp, context, *args, **kwargs):
            if context["turn"]["stage"] == "implement":
                git(path, "rm", "obsolete")
            return invoke(path, temp, context, *args, **kwargs)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team", squash=True, allow_auto_merge=True))
            if "state=closed" in args:
                return json.dumps(pull) if pull.get("merged") else ""
            if endpoint.startswith("/pulls?") or endpoint.startswith("/rules/"):
                return ""
            if endpoint == "/pulls/8":
                return json.dumps(dict(pull, base_revision=git(remote, "rev-parse", "stable")))
            writes.append(endpoint)
            if endpoint == "/pulls":
                published = git(remote, "rev-parse", task["branch"])
                pull.update(number=8, node_id="PR_fixture", head=task["branch"], revision=published, source_id=1,
                            base="stable", base_id=1, commits=1, state="open", merged=False, mergeable=True, draft=False)
                return "8"
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            self.assertEqual(len(writes), 2)
            git(self.repo, "push", str(remote), "main:stable")
            if automatic:
                raise GitHubError("Required checks are pending", status=405)
            # GitHub can accept the checked head against a new target during the PUT.
            tree = git(remote, "merge-tree", "--write-tree", "stable", pull["revision"])
            landed = git(remote, "commit-tree", tree, "-p", "stable", "-m", "Squash on advanced target")
            git(remote, "update-ref", "refs/heads/stable", landed)
            pull.update(merged=True, state="closed", merge_revision=landed)
            return json.dumps(dict(merged=True, sha=landed))

        def merge_manually():
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", repo="source", project="github.com/team/project", number=8, base="stable",
                         revision=pull["revision"])
            self.assertEqual(writes, ["/pulls", "/pulls/8/merge"])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            self.assertTrue(self.ws.task_worktree(task).is_dir())

        with (patch("zavod.service.AUTO_MERGE_RETRY_INTERVAL", 0.1),
              patch.object(self.runner, "invoke", side_effect=delete_file),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github),
              patch.object(Repository, "github_api") as mutation):
            self.service.start()
            self.wait_idle()
            mutation.assert_not_called()
            if not automatic:
                approved = self.store.task(task["id"])["revision"]
                self.cmd("create-pr", repo="source", project="github.com/team/project", base="stable",
                         task=task["id"], revision=approved)
                merge_manually()
                self.assertEqual(git(remote, "rev-parse", "stable"), pull["merge_revision"])
                self.cmd("repository-status", repo="source")
                self.assertEqual(self.store.task(task["id"])["state"], "delivered")
                self.assertTrue(self.ws.task_worktree(task).is_dir())
                return

        detail = self.cmd("show", task=task["id"])
        job = detail["turns"][-1]
        self.assertEqual((detail["state"], job["status"], job["attempts"]), ("delivered", "failed", 2))
        self.assertEqual(git(remote, "rev-parse", "stable"), task["base"])
        self.assertEqual(git(remote, "rev-list", "stable.." + pull["revision"]), pull["revision"])
        reviewed = git(self.repo, "merge-tree", "--write-tree", task["base"], detail["revision"])
        published = git(remote, "merge-tree", "--write-tree", "stable", pull["revision"])
        self.assertEqual(git(self.repo, "ls-tree", "--name-only", reviewed), "feature")
        self.assertEqual(git(remote, "ls-tree", "--name-only", published), "feature\nobsolete")
        self.assertEqual(writes, ["/pulls", "/pulls/8/merge"])

        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github)):
            merge_manually()
            # A direct Git merge can be visible through ancestry alone.
            landed = git(remote, "commit-tree", published, "-p", task["base"], "-p", pull["revision"], "-m", "Merge")
            git(remote, "update-ref", "refs/heads/stable", landed)
            self.cmd("repository-status", repo="source")
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            self.assertTrue(self.ws.task_worktree(task).is_dir())

    def test_create_pr_does_not_pin_a_squashed_head_replaced_before_opening(self):
        draft = self.cmd("draft", title="cycle", experiments=False)
        task = self.cmd("submit", task=draft["id"])
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        branch = task["branch"]

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team"))
            if "POST" not in args:
                return ""
            published = self.assert_squashed_pr(remote, branch, task["base"], approved)
            git(remote, "update-ref", f"refs/heads/{branch}", task["base"], published)
            # The create response now carries a different SHA, so the jq filter returns no number.
            self.assertIn(f'select(.head.sha == "{published}"', args[-1])
            return ""

        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github),
              self.assertRaisesRegex(Invalid, "different head")):
            self.cmd("create-pr", repo="source", project="github.com/team/project", base="stable",
                     task=task["id"], revision=approved)
        self.assertEqual(git(remote, "rev-parse", branch), task["base"])
        self.assertEqual(git(self.repo, "rev-parse", branch), approved)
        self.assertEqual(self.store.delivered_task(task["id"], str(self.repo), approved)["pull_pins"], [])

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

        def transport(checkout, *args, environment=None, **options):
            # Exercise real Git transport in a private bare repo in place of GitHub.
            self.assertEqual(transport_endpoint(environment), "git@github.com:team/old-project.git")
            if "push" in args and competing:
                git(remote, "update-ref", ref, competing.pop())
            return local_transport(checkout, args, remote, environment, **options)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team", allow_auto_merge=True))
            if endpoint.startswith("/pulls?"):
                return "\n".join(json.dumps(pr) for pr in pulls)
            if "state=closed" in args:
                self.assertIn(f"head=team:{task['branch']}", args)
                self.assertIn("base=stable", args)
                return "\n".join(json.dumps(pr) for pr in merged)
            if endpoint == "/pulls/8":
                return json.dumps(dict(state="closed", base_id=1))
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
            self.assertEqual(status["pulls"], [])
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
            self.assertEqual(published["pulls"], [{**pulls[1], "same_repository": True}])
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

    def test_verified_origin_supports_pr_operations_with_an_unavailable_secondary_remote(self):
        self.check_confirmed_origin_creation(replace_origin=False)

    def test_confirmed_origin_cannot_be_replaced_before_enabling_auto_merge(self):
        self.check_confirmed_origin_creation(replace_origin=True)

    def check_confirmed_origin_creation(self, *, replace_origin):
        draft = self.cmd("draft", title="Publish to the verified origin", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        self.cmd("config", auto_resolve_conflicts=False)
        ref = f"refs/heads/{task['branch']}"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        project = "github.com/team/project"
        stale = "github.com/team/deleted"
        git(self.repo, "remote", "add", "origin", f"https://{project}.git")
        git(self.repo, "remote", "add", "stale", f"https://{stale}.git")
        details = dict(id=1, base="stable", owner="team", squash=True, allow_auto_merge=True)
        opened = False
        merged = False
        merge_revision = "2" * 40

        def github(repository, endpoint="", *args, timeout=None, project=None):
            nonlocal opened, merged
            if project == stale:
                self.assertEqual(endpoint, "")
                raise Invalid("gh: Not Found (HTTP 404)")
            self.assertEqual(project or repository.project, "github.com/team/project")
            if not endpoint:
                return json.dumps(details)
            if "state=closed" in args or endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint == "/pulls" and "POST" in args:
                self.assertEqual(git(remote, "rev-parse", ref), approved)
                opened = True
                return "8"
            if endpoint == "/pulls/8/merge":
                self.assertIn(f"sha={git(remote, 'rev-parse', ref)}", args)
                merged = True
                return json.dumps(dict(merged=True, sha=merge_revision))
            pull = dict(number=8, node_id="PR_origin", commits=1, head=task["branch"], base="stable", title=task["title"],
                        source="team/project", source_id=1, base_id=1, state="open", draft=False,
                        mergeable=True, merged=merged, revision=git(remote, "rev-parse", ref) if opened else None)
            if endpoint.startswith("/pulls?"):
                return json.dumps(pull) if opened and not merged else ""
            self.assertEqual(endpoint, "/pulls/8")
            if replace_origin:
                # The same URL resolves to a different repository after the PR read.
                details["id"] = 2
            return json.dumps(pull)

        def transport(checkout, *args, environment=None, **options):
            self.assertEqual(transport_endpoint(environment), f"https://{project}.git")
            return local_transport(checkout, args, remote, environment, **options)

        with (patch.object(Repository, "github", autospec=True, side_effect=github),
              patch.object(Repository, "github_api") as mutation,
              patch("zavod.repositories.network_git", side_effect=transport) as network):
            self.service.start()
            self.wait_idle()
            approved = self.store.task(task["id"])["revision"]
            request = dict(repo="source", project=project, base="stable", task=task["id"], revision=approved)
            status = self.cmd("repository-status", repo="source")
            self.assertIn("stale", status["discovery_warning"])
            self.assertNotIn("destination_error", status)
            self.assertEqual((status["project"], status["base"]), (project, "stable"))
            self.assertEqual([branch["id"] for branch in status["branches"]], [task["id"]])
            self.assertEqual(status["origin_confirmation"], "github.com/1")
            network.reset_mock()
            for confirmation in (None, "github.com/2"):
                with self.assertRaises(Invalid):
                    self.cmd("create-pr", **request, origin_confirmation=confirmation)
            network.assert_not_called()
            self.assertFalse(opened)
            mutation.assert_not_called()
            request["origin_confirmation"] = status["origin_confirmation"]
            mutation.return_value = json.dumps(dict(id="PR_origin", baseRefName="stable", headRefOid=approved,
                                                    autoMergeRequest=dict(mergeMethod="SQUASH")))
            result = self.cmd("create-pr", **request)
            if replace_origin:
                self.assertEqual(result["number"], 8)
                self.assertIn("warning", result)
                mutation.assert_not_called()
                pin, = self.store.delivered_task(task["id"], str(self.repo), approved)["pull_pins"]
                self.assertEqual((pin["repository_id"], pin["number"], pin["revision"]), (1, 8, approved))
                return
            self.assertEqual(result, {"number": 8, "auto_merge": True})
            mutation.assert_called_once()
            query = next(arg for arg in mutation.call_args.args if arg.startswith("query="))
            self.assertIn("enablePullRequestAutoMerge", query)
            self.assertIn("expectedHeadOid: $head", query)
            self.assertIn("id=PR_origin", mutation.call_args.args)
            self.assertIn(f"head={approved}", mutation.call_args.args)
            status = self.cmd("repository-status", repo="source")
            self.assertEqual([pr["number"] for pr in status["pulls"]], [8])

            (self.repo / "feature").write_text("independent implementation\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Conflicting change on stable")
            git(self.repo, "push", str(remote), "main:stable")
            self.cmd("resolve-conflicts", **request)
            self.wait_idle()
            status = self.cmd("repository-status", repo="source")
            branch, = status["branches"]
            self.assertEqual(branch["pull"], {"number": 8, "revision": approved})
            update = {**request, "revision": branch["revision"], "number": 8, "pull_revision": approved}
            self.assertEqual(self.cmd("update-pr", **update), {"number": 8})
            self.assertEqual(git(remote, "rev-parse", ref), branch["revision"])
            self.assertEqual(self.cmd("merge-pr", **update), {"number": 8, "revision": merge_revision})
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

    def test_secondary_host_failure_allows_confirmed_delivery_and_merge_reconciliation_on_origin(self):
        task = self.submit("Publish to origin when discovery on another host fails")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        project_url = "github.com/team/project"
        other = "github.example.com/team/project"
        stale = "github.example.com/team/fork"
        for name, remote_project in (("origin", project_url), ("other", other), ("stale", stale)):
            git(self.repo, "remote", "add", name, f"https://{remote_project}.git")
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        pull = dict(number=4, head="another-branch", base="stable", source_id=1, base_id=1)
        closed = []
        stale_available = False

        def github(repository, endpoint="", *args, timeout=None, project=None):
            destination = project or repository.project
            if not endpoint:
                if destination == stale:
                    if not stale_available:
                        raise Invalid("gh: Not Found (HTTP 404)")
                    return json.dumps(dict(id=2, base="fork-main", owner="team",
                                           source=dict(id=1, name="team/project")))
                self.assertIn(destination, (project_url, other))
                return json.dumps(dict(id=1, base="stable", owner="team"))
            if destination == stale:
                self.assertTrue(stale_available)
                self.assertTrue(endpoint.startswith("/pulls?"))
                return ""
            self.assertEqual(destination, project_url)
            if endpoint.startswith("/pulls?"):
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls")
            if "state=closed" in args:
                return "\n".join(map(json.dumps, closed))
            self.assertIn("POST", args)
            self.assertEqual(git(remote, "rev-parse", task["branch"]), approved)
            return "8"

        def transport(checkout, *args, environment=None, **options):
            self.assertEqual(transport_endpoint(environment), f"https://{project_url}.git")
            return local_transport(checkout, args, remote, environment, **options)

        request = dict(repo="source", project=project_url, base="stable", task=task["id"], revision=approved)
        with patch.object(Repository, "github", autospec=True, side_effect=github), \
                patch("zavod.repositories.network_git", side_effect=transport) as network:
            status = self.cmd("repository-status", repo="source")
            self.assertNotIn("destination_error", status)
            self.assertIn("stale", status["discovery_warning"])
            self.assertEqual((status["project"], status["base"]), (project_url, "stable"))
            self.assertEqual(status["pulls"], [])
            self.assertEqual([branch["id"] for branch in status["branches"]], [task["id"]])
            confirmation = status["origin_confirmation"]
            self.assertEqual(confirmation, "github.com/1")
            network.reset_mock()
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request)
            network.assert_not_called()
            self.assertEqual(self.cmd("create-pr", **request, origin_confirmation=confirmation), {"number": 8})

            git(self.repo, "merge", "--squash", approved)
            git(self.repo, "commit", "-qm", "Squash from GitHub")
            git(self.repo, "push", str(remote), "main:stable")
            self.assertIsNone(git(remote, "merge-base", "--is-ancestor", approved, "stable", absent_status=1))
            closed.append(dict(source_id=1, base_id=1, revision=approved))
            status = self.cmd("repository-status", repo="source")
            self.assertTrue(status["merge_confirmation_required"])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            with self.assertRaises(Invalid):
                self.cmd("repository-status", repo="source", origin_confirmation="github.example.com/1")
            stale_available = True
            with self.assertRaises(Invalid):
                self.cmd("repository-status", repo="source", origin_confirmation=confirmation)
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            stale_available = False
            status = self.cmd("repository-status", repo="source", origin_confirmation=confirmation)
            self.assertNotIn("merge_confirmation_required", status)
            self.assertEqual(self.store.task(task["id"])["state"], "merged")
            stale_available = True
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["upstream_project"]), (stale, other))
            self.assertNotIn("origin_confirmation", status)

    def configure_fork_remotes(self, fork_remote="origin", upstream_remote="canonical"):
        remotes = {fork_remote: self.root / "fork.git", upstream_remote: self.root / "upstream=original.git"}
        for remote, base in ((fork_remote, "fork-main"), (upstream_remote, "stable")):
            git(self.repo, "init", "--bare", "-q", "-b", base, str(remotes[remote]))
            git(self.repo, "push", str(remotes[remote]), f"main:{base}")
        git(self.repo, "remote", "add", fork_remote, "git@github.com:team/fork.git")
        git(self.repo, "remote", "add", upstream_remote, "https://github.com/Team/Project.git")
        details = {
            "github.com/team/fork": dict(id=2, base="fork-main", name="fork", owner="team",
                                         source=dict(id=1, name="team/project")),
            "github.com/team/project": dict(id=1, base="stable", name="project", owner="team"),
        }

        def transport(checkout, *args, environment=None, **options):
            endpoint = transport_endpoint(environment)
            connection, host, path = remote_location(endpoint)
            if connection == "network":
                project = hosted_project(host, path).casefold()
                endpoint = {1: remotes[upstream_remote], 2: remotes[fork_remote]}[details[project]["id"]]
            return local_transport(checkout, args, endpoint, environment, **options)

        mock = patch("zavod.repositories.network_git", side_effect=transport)
        self.addCleanup(mock.stop)
        return remotes, details, mock.start()

    def test_fork_pr_destination_is_saved_and_keeps_the_head_on_the_fork(self):
        task = self.submit("publish from a fork")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        self.close_store()
        self.open_store()
        fork, original = "github.com/team/fork", "github.com/team/project"
        remotes, details, transport = self.configure_fork_remotes("workfork", "origin")
        deleted = "github.com/team/deleted"
        git(self.repo, "remote", "add", "stale", f"https://{deleted}.git")
        unavailable = {deleted}
        branch = task["branch"]
        heads = {fork: branch, original: "zavod-upstream/1/" + branch}
        request = dict(repo="source", task=task["id"], revision=revision, source_project=fork)
        pulls = {fork: [], original: [dict(number=9, head=branch, revision=revision, base="stable",
                                           source="other/project", source_id=3, base_id=1)]}
        closed = []
        posts = []
        metadata_reads = []

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                metadata_reads.append(project)
                if project in unavailable:
                    raise Invalid("gh: Not Found (HTTP 404)")
                return json.dumps(details[project])
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, pulls[project]))
            if "state=closed" in args:
                expected_head = branch if fork in unavailable else heads[project]
                self.assertIn(f"head=team:{expected_head}", args)
                return "\n".join(map(json.dumps, closed)) if project == original else ""
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            self.assertIn(f"base={details[project]['base']}", args)
            head = heads[project]
            self.assertIn(f"head={head}" if project == fork else f"head=team:{head}", args)
            self.assertEqual("head_repo=fork" in args, project == original)
            self.assertEqual(git(remotes["workfork"], "rev-parse", head), revision)
            self.assertIsNone(git(remotes["origin"], "show-ref", "--verify", "--quiet",
                                  "refs/heads/" + head, absent_status=1))
            posts.append(project)
            pulls[project].append(dict(number=10, head=head, revision=revision, base=details[project]["base"],
                                       source="team/fork", source_id=2, base_id=details[project]["id"]))
            return "10"

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["upstream_project"], status["base"]),
                             (fork, original, "fork-main"))
            self.assertEqual(status["remote"], "workfork")
            self.assertIn("stale", status["discovery_warning"])
            self.assertNotIn("destination_error", status)

            unavailable.add(fork)
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["project"], "github.com/Team/Project")
            self.assertEqual(status["origin_confirmation"], "github.com/1")
            transport.reset_mock()
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request, project=status["project"], base=status["base"])
            transport.assert_not_called()
            unavailable.remove(fork)

            self.assertEqual(self.cmd("create-pr", **request, project=fork, base="fork-main"), {"number": 10})
            with self.assertRaises(Invalid):
                self.cmd("set-pr-target", repo="source", source_project=fork, project="github.com/other/project")
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            self.close_store()
            self.open_store()
            git(self.repo, "remote", "add", "secondary-fork", "https://github.example.com/team/fork.git")
            git(self.repo, "remote", "add", "secondary-original", "https://github.example.com/team/project.git")

            metadata_reads.clear()
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["base"], status["source_project"]), (original, "stable", fork))
            self.assertCountEqual(metadata_reads, [fork, original, deleted])
            self.assertEqual([entry["id"] for entry in status["branches"]], [task["id"]])
            self.assertEqual(transport_endpoint(transport.call_args.kwargs["environment"]), "https://github.com/Team/Project.git")
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request, project=fork, base="fork-main")
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **{**request, "source_project": "github.com/other/fork"}, project=original, base="stable")
            self.assertEqual(self.cmd("create-pr", **request, project=original, base="stable"), {"number": 10})
            published = self.cmd("repository-status", repo="source")
            self.assertEqual(published["branches"], [])
            self.assertEqual([pr["number"] for pr in published["pulls"]], [10])
            self.assertEqual(posts, [fork, original])

            closed.append(pulls[original].pop(0))
            self.cmd("repository-status", repo="source")
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            closed.append(pulls[original].pop())
            self.cmd("repository-status", repo="source")
            self.assertEqual(self.store.task(task["id"])["state"], "merged")
            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            self.assertEqual(self.cmd("repository-status", repo="source")["project"], fork)

    def test_removed_saved_fork_never_routes_delivery_to_original(self):
        task = self.submit("Publish only to the saved fork")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        fork, original = "github.com/team/fork", "github.com/team/project"
        remotes, details, transport = self.configure_fork_remotes("workfork", "origin")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            if endpoint:
                self.assertEqual(repository.project, fork)
                return "8" if "POST" in args else ""
            return json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            git(self.repo, "remote", "remove", "workfork")
            self.close_store()
            self.open_store()
            self.assertEqual(self.store.pr_target(str(self.repo)), (None, "github.com/2"))
            status = self.cmd("repository-status", repo="source")
            self.assertIn("destination_error", status)
            self.assertIsNone(status["project"])
            self.assertEqual(status["checkout_branch"], "main")
            self.assertNotIn("origin_confirmation", status)
            request = dict(repo="source", task=task["id"], revision=revision)
            with self.assertRaises(Invalid):
                self.cmd("create-pr", **request, project="github.com/Team/Project", base="stable",
                         origin_confirmation="github.com/1")
            transport.assert_not_called()

            git(self.repo, "remote", "add", "workfork", f"https://{fork}.git")
            self.assertEqual(self.cmd("create-pr", **request, project=fork, base="fork-main"), {"number": 8})
            self.assertEqual(git(remotes["workfork"], "rev-parse", task["branch"]), revision)
            self.assertIsNone(git(remotes["origin"], "show-ref", "--verify", "--quiet",
                                  f"refs/heads/{task['branch']}", absent_status=1))

    def test_fork_rediscovery_timeout_blocks_actions_even_with_a_verified_fallback(self):
        task = self.submit("Publish through the named fork")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        _, details, transport = self.configure_fork_remotes("fork")
        origin = "github.com/elsewhere/project"
        git(self.repo, "remote", "add", "origin", f"https://{origin}.git")
        details[origin] = dict(id=3, base="main")
        fork, original = "github.com/team/fork", "github.com/team/project"
        failure = GitHubTimeout("GitHub repository metadata lookup timed out after 24 seconds.")
        unavailable = None

        def metadata(repository, *, project=None, timeout=None):
            key = (project or repository.project).casefold()
            if key == unavailable:
                raise failure
            return details[key]

        with (patch.object(Repository, "repository_details", autospec=True, side_effect=metadata),
              patch.object(Repository, "integrate") as write, patch.object(Repository, "github_api") as api):
            repository = Repository(self.repo)
            repository.configure_destination(None, None)
            base, repository_id = repository.auto_merge_target(None)
            self.assertEqual((repository.project, repository_id, base), (fork, 2, "fork-main"))
            destination = dict(project=fork, repository_id=repository_id, base=base, number=8)

            # A timeout on another remote must not hide an ID mismatch for a verified pair.
            unavailable = origin
            repository = Repository(self.repo)
            repository.configure_destination(None, None)
            with ExitStack() as fetch_refs, self.assertRaisesRegex(Invalid, "GitHub repository ID changed"):
                repository.auto_merge_status(task, dict(destination, repository_id=5), fetch_refs)

            # After a transfer the configured URL still points to the original by ID.
            cases = ((original, "team/project"), (fork, "team/project"), (original, "new/project"))
            for unavailable, source_name in cases:
                details[fork]["source"]["name"] = source_name
                with self.subTest(action="create-pr", unavailable=unavailable, source=source_name):
                    with self.assertRaises(Invalid) as raised:
                        self.cmd("create-pr", repo="source", project=fork, source_project=fork, base="fork-main",
                                 task=task["id"], revision=revision)
                    self.assertIs(type(raised.exception), Invalid)
                    self.assertIs(raised.exception.__cause__, failure)
                    self.assertIn(str(failure), str(raised.exception))

                with self.subTest(action="auto-merge", unavailable=unavailable, source=source_name):
                    repository = Repository(self.repo)
                    repository.configure_destination(None, None)
                    self.assertEqual(repository.project, origin)
                    with ExitStack() as fetch_refs, self.assertRaises(Invalid) as raised:
                        repository.auto_merge_status(task, destination, fetch_refs)
                    self.assertIs(type(raised.exception), Invalid)
                    self.assertIs(raised.exception.__cause__, failure)
                    self.assertIn(str(failure), str(raised.exception))
            unavailable = fork
            with self.assertRaisesRegex(Invalid, "Confirm the verified origin"):
                self.cmd("create-pr", repo="source", project=origin, base="main", task=task["id"], revision=revision)
            with self.assertRaisesRegex(Invalid, "destination changed"):
                self.cmd("create-pr", repo="source", project="github.com/old/project", base="main",
                         task=task["id"], revision=revision)
            write.assert_not_called()

            details[origin]["source"] = dict(id=4, name="elsewhere/original")
            details["github.com/elsewhere/original"] = dict(id=4, base="main")
            git(self.repo, "remote", "add", "other", "https://github.com/elsewhere/original.git")
            for unavailable, source_name in cases:
                details[fork]["source"]["name"] = source_name
                with self.subTest(action="set-pr-target", unavailable=unavailable, source=source_name):
                    with self.assertRaises(Invalid) as raised:
                        self.cmd("set-pr-target", repo="source", project=f"github.com/{source_name}", source_project=fork)
                    self.assertIs(raised.exception.__cause__, failure)
                    self.assertIn(str(failure), str(raised.exception))
            self.assertEqual(self.store.pr_target(str(self.repo)), (None, None))
            api.assert_not_called()
            transport.assert_not_called()

    def test_named_fork_pair_routes_delivery_and_sync_with_an_unrelated_origin(self):
        task = self.submit("Publish through the named fork")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        fork, original = "github.com/team/fork", "github.com/team/project"
        unrelated = "github.com/elsewhere/project"
        remotes, details, transport = self.configure_fork_remotes("fork", "upstream")
        upstream_url = "ssh://git@ssh.github.com:443/team/project.git"
        git(self.repo, "remote", "set-url", "fork", "https://github.com/team/fork.git")
        git(self.repo, "remote", "set-url", "upstream", upstream_url)
        details[unrelated] = dict(id=3, base="main", owner="elsewhere")
        mirror = self.root / "mirror.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(mirror))
        git(self.repo, "push", str(mirror), "main:main")
        git(self.repo, "remote", "add", "origin", str(mirror))

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            self.assertEqual(project, fork)
            if endpoint == "/pulls/10":
                return json.dumps(dict(state="closed", base_id=2))
            return "10" if "POST" in args else ""

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            for url in (str(mirror), f"https://{unrelated}.git"):
                with self.subTest(origin=url):
                    git(self.repo, "remote", "set-url", "origin", url)
                    git(self.repo, "commit", "--allow-empty", "-qm", "Upstream advances")
                    tip = git(self.repo, "rev-parse", "HEAD")
                    git(self.repo, "push", str(remotes["upstream"]), "HEAD:stable")
                    status = self.cmd("repository-status", repo="source")
                    self.assertEqual((status["remote"], status["project"], status["upstream_project"]),
                                     ("fork", fork, original))
                    self.assertEqual(self.cmd("create-pr", repo="source", task=task["id"], revision=revision,
                                              project=fork, source_project=fork, base="fork-main"), {"number": 10})
                    self.assertEqual(self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=original),
                                     {"base": "fork-main", "updated": True})
                    self.assertEqual(git(remotes["fork"], "rev-parse", task["branch"]), revision)
                    self.assertEqual(git(remotes["fork"], "rev-parse", "fork-main"), tip)
                    for remote in (mirror, remotes["upstream"]):
                        self.assertIsNone(git(remote, "show-ref", "--verify", "--quiet",
                                              f"refs/heads/{task['branch']}", absent_status=1))
            self.assertFalse(any("origin" in call.args for call in transport.call_args_list))
            self.assertIn(upstream_url, [transport_endpoint(call.kwargs["environment"]) for call in transport.call_args_list])

    def test_original_pr_create_and_update_leave_a_reopened_fork_pr_at_its_reviewed_revision(self):
        task = self.submit("Publish from a fork and resolve upstream conflicts")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        branch = task["branch"]
        remotes, details, transport = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        original_head = "zavod-upstream/1/" + branch
        request = dict(repo="source", task=task["id"], revision=approved, source_project=fork)
        pulls = {fork: [], original: []}
        posts = []
        fail_create = False
        merged = False

        def github(repository, endpoint="", *args, timeout=None, project=None):
            nonlocal merged
            project = (project or repository.project).casefold()
            if not endpoint:
                if args == ("--include", "--jq", ".id"):
                    return json.dumps(details[project]["id"])
                return json.dumps({**details[project], "squash": True})
            if endpoint.startswith("/pulls?"):
                return "\n".join(json.dumps({**pull, "revision": git(remotes["origin"], "rev-parse", pull["head"])})
                                 for pull in pulls[project])
            if "state=closed" in args:
                self.assertIn(f"head=team:{branch if project == fork else original_head}", args)
                return ""
            if endpoint == "/pulls/2":
                pull, = pulls[original]
                return json.dumps({**pull, "state": "open", "draft": False, "mergeable": True, "merged": merged,
                                   "base_revision": git(remotes["canonical"], "rev-parse", "stable"),
                                   "revision": git(remotes["origin"], "rev-parse", pull["head"])})
            if endpoint == "/pulls/2/merge":
                git(self.repo, "merge", "--squash", new_head)
                git(self.repo, "commit", "-qm", "Merge updated PR")
                git(self.repo, "push", str(remotes["canonical"]), "main:stable")
                merged = True
                return json.dumps({"merged": True, "sha": git(self.repo, "rev-parse", "main")})
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            head = branch if project == fork else original_head
            self.assertIn(f"head={head}" if project == fork else f"head=team:{head}", args)
            if fail_create:
                raise Invalid("Simulated provider failure")
            posts.append(project)
            pulls[project].append(dict(number=len(posts), head=head, base=details[project]["base"],
                                       source_id=2, base_id=details[project]["id"]))
            return str(len(posts))

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.assertEqual(self.cmd("create-pr", **request, project=fork, base="fork-main"), {"number": 1})
            (self.repo / "feature").write_text("independent implementation\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Conflicting change on stable")
            git(self.repo, "push", str(remotes["canonical"]), "main:stable")
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            original_request = {**request, "project": original, "base": "stable"}
            self.cmd("resolve-conflicts", **original_request)
            self.wait_idle()
            resolved = self.store.task(task["id"])
            self.assertEqual(resolved["state"], "delivered")
            self.assertEqual(git(self.repo, "rev-parse", resolved["revision"] + "^1"), approved)
            original_request["revision"] = resolved["revision"]

            fork_pull = pulls[fork].pop()
            git_transport = transport.side_effect

            def reopen_at_push(checkout, *args, environment=None, **options):
                if "push" in args and not pulls[fork]:
                    pulls[fork].append(fork_pull)
                return git_transport(checkout, *args, environment=environment, **options)

            transport.side_effect = reopen_at_push
            fail_create = True
            with self.assertRaisesRegex(Invalid, "Simulated provider failure"):
                self.cmd("create-pr", **original_request)
            self.assertEqual(pulls[fork], [fork_pull])
            self.assertEqual(posts, [fork])
            self.assertEqual(git(remotes["origin"], "rev-parse", branch), approved)
            published = self.assert_squashed_pr(remotes["origin"], original_head, resolved["base"], resolved["revision"])
            fail_create = False
            self.assertEqual(self.cmd("create-pr", **original_request), {"number": 2})

            (self.repo / "feature").write_text("new upstream line\nindependent implementation\n")
            git(self.repo, "commit", "-qam", "Conflict with the reviewed resolution")
            git(self.repo, "push", str(remotes["canonical"]), "main:stable")
            self.cmd("resolve-conflicts", **original_request)
            self.wait_idle()
            updated = self.store.task(task["id"])
            self.assertEqual(updated["state"], "delivered")
            self.assertEqual(git(self.repo, "rev-parse", updated["revision"] + "^1"), resolved["revision"])
            update = {**original_request, "revision": updated["revision"], "number": 2,
                      "pull_revision": published}

            transferred = "github.com/new/project"
            details[fork]["source"]["name"] = "new/project"
            details[transferred] = {**details[original], "owner": "new"}
            pulls[transferred] = pulls[original]
            git(self.repo, "remote", "set-url", "canonical", f"https://{transferred}.git")
            # Existing slug-based pins still work while the old URL redirects to the same repository.
            delivery = self.store.delivered_task(task["id"], str(self.repo), updated["revision"])
            legacy_pin = dict(project=original, base="stable", number=2, revision=published)
            with self.store.db:
                self.store.db.execute("UPDATE tasks SET conflict_pull=?,pull_pins=NULL WHERE id=?",
                                      (json.dumps(legacy_pin), task["id"]))
            self.assertEqual([entry["id"] for entry in self.cmd("repository-status", repo="source")["branches"]], [task["id"]])
            details[original] = {**details[original], "id": 9}
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
            with self.store.db:
                self.store.db.execute("UPDATE tasks SET conflict_pull=?,pull_pins=? WHERE id=?",
                                      (json.dumps(delivery["conflict_pull"]), json.dumps(delivery["pull_pins"]), task["id"]))
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["project"], transferred)
            self.assertEqual([entry["id"] for entry in status["branches"]], [task["id"]])
            update["project"] = transferred
            self.assertEqual(self.cmd("update-pr", **update), {"number": 2})
            new_head = git(remotes["origin"], "rev-parse", original_head)
            self.assertEqual(git(remotes["origin"], "rev-parse", new_head + "^1"), published)
            self.assertEqual(git(remotes["origin"], "rev-parse", new_head + "^{tree}"),
                             git(self.repo, "rev-parse", updated["revision"] + "^{tree}"))
            self.assertEqual(git(remotes["origin"], "rev-parse", branch), approved)
            self.assertEqual(posts, [fork, original])
            self.cmd("config", auto_resolve_conflicts=False)
            self.cmd("merge-pr", repo="source", project=transferred, source_project=fork, base="stable",
                     number=2, revision=new_head)
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

    def test_original_target_updates_a_pinned_pr_opened_directly_before_upgrade(self):
        self.update_pr_opened_directly_before_upgrade(already_pinned=True)

    def test_original_target_pins_a_pre_upgrade_pr_during_its_first_conflict(self):
        self.update_pr_opened_directly_before_upgrade(already_pinned=False)

    def test_fork_collision_preserves_the_pre_upgrade_original_head(self):
        self.update_pr_opened_directly_before_upgrade(already_pinned=False, fork_collision=True)

    def reopen_pre_fork_store(self):
        # Reopen the populated fixture with the schema from before legacy heads were tracked.
        columns = {row["name"] for row in self.store.rows("PRAGMA table_info(tasks)")}
        if "legacy_publication_branch" in columns:
            with self.store.db:
                self.store.db.execute("ALTER TABLE tasks DROP COLUMN legacy_publication_branch")
        self.close_store()
        self.open_store()

    def test_overview_keeps_unpinned_legacy_release_pull_after_task_merges(self):
        self.check_overview_keeps_unpinned_release_pull_after_task_merges(original_target=True, legacy=True)

    def test_overview_keeps_unpinned_current_release_pull_after_task_merges(self):
        self.check_overview_keeps_unpinned_release_pull_after_task_merges(original_target=False)

    def test_overview_keeps_unpinned_current_original_release_pull_after_task_merges(self):
        self.check_overview_keeps_unpinned_release_pull_after_task_merges(original_target=True)

    def approve_reworked_revision(self, task_id, revision):
        with self.store.db:
            queued, = self.store.rows("SELECT id FROM jobs WHERE task=? AND stage='code_review' AND status='queued'",
                                      task_id)
            review = self.store.claim(1)
            self.assertEqual((review["id"], review["revision"]), (queued["id"], revision))
            self.store.finish(review, dict(action="approve", message="Approved"), revision)
        self.assertEqual(self.store.task(task_id)["state"], "delivered")

    def test_overview_keeps_unpinned_release_pull_during_conflict_rework(self):
        task = self.submit("Keep the release PR visible during rework")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        head = task["branch"]
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        (self.repo / "feature").write_text("replacement on stable\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflict on stable")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", str(remote), "main:stable", f"{task['base']}:refs/heads/release",
            f"{approved}:refs/heads/{head}")
        project = "github.com/team/project"
        git(self.repo, "remote", "add", "origin", f"https://{project}.git")

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="stable", owner="team", merge=True))
            if endpoint.startswith("/pulls?") or endpoint == "/pulls/8":
                pull = dict(head=head, revision=git(remote, "rev-parse", head), draft=False, source_id=1, base_id=1)
                release = dict(pull, number=8, base="release")
                if endpoint == "/pulls/8":
                    return json.dumps(dict(release, state="open", mergeable=True))
                return "\n".join(map(json.dumps, [dict(pull, number=7, base="stable"), release]))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            return ""

        request = dict(repo="source", project=project)
        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github) as gh):
            before = self.cmd("repository-status", repo="source")
            self.assertEqual([(pr["number"], pr["base"], pr["revision"]) for pr in before["pulls"]],
                             [(7, "stable", approved), (8, "release", approved)])
            job = self.cmd("resolve-conflicts", **request, task=task["id"], base="stable", revision=approved)
            self.assertEqual((job["revision"], job["merge_target"], job["status"]), (approved, target, "queued"))
            self.assertEqual(git(self.repo, "rev-parse", self.service.merge_target_ref(job)), target)
            after = self.cmd("repository-status", repo="source")
            self.assertEqual(after["pulls"], before["pulls"])
            self.assertEqual((after["branches"], after["conflicts"]), ([], []))

            reworked = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-p", target,
                           "-m", "Resolve the conflict")
            with self.store.db:
                self.store.finish(job, dict(action="submit", message="Ready for review"), reworked)
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], before["pulls"])

            git(self.repo, "update-ref", f"refs/heads/{head}", reworked, approved)
            self.approve_reworked_revision(task["id"], reworked)
            after_approval = self.cmd("repository-status", repo="source")["pulls"]
            self.assertEqual(after_approval, before["pulls"])
            _, release = after_approval

            git(self.repo, "push", str(remote), f"{reworked}:refs/heads/{head}")
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", **request, number=release["number"], base=release["base"],
                         revision=release["revision"])
            self.assertEqual(gh.call_args.args[0], "/pulls/8")
            saved = self.store.delivered_task(task["id"], str(self.repo), reworked)
            self.assertEqual(saved["pull_pins"], [dict(number=7, base="stable", revision=approved,
                                                       host="github.com", repository_id=1)])
            pulls = self.cmd("repository-status", repo="source")["pulls"]
            self.assertEqual([(pr["number"], pr["revision"]) for pr in pulls], [(7, reworked), (8, reworked)])
            saved = self.store.delivered_task(task["id"], str(self.repo), reworked)
            self.assertEqual(saved["pull_pins"], [dict(number=7, base="stable", revision=reworked,
                                                       host="github.com", repository_id=1)])

    def test_overview_keeps_unpinned_original_release_pull_during_fork_conflict_rework(self):
        self.check_overview_keeps_original_release_pull_during_fork_rework(has_fork_pull=True)

    def test_overview_keeps_unpinned_original_release_pull_without_a_fork_pull(self):
        self.check_overview_keeps_original_release_pull_during_fork_rework(has_fork_pull=False)

    def test_overview_recovers_original_release_pull_after_pre_upgrade_head_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2")

    def test_overview_recovers_original_release_pull_with_legacy_destination_preference(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork=None)

    def test_overview_recovers_fork_release_pull_after_pre_upgrade_head_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=False, saved_fork="github.com/2")

    def test_overview_recovers_fork_release_pull_without_a_saved_fork(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=False, saved_fork=None)

    def test_overview_recovers_original_release_pull_after_failed_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork=None,
                                                               create_failed=True)

    def test_overview_recovers_fork_release_pull_after_failed_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=False, saved_fork=None,
                                                               create_failed=True, schema_version=1)

    def test_overview_recovers_direct_original_release_pull_after_pre_fork_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True)

    def test_overview_recovers_direct_original_release_pull_in_previously_upgraded_store(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True, schema_version=2)

    def test_overview_recovers_direct_original_release_pull_without_a_legacy_head(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True, schema_version=3)

    def test_overview_recovers_direct_original_release_pull_after_replacement_pin_advances(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True, schema_version=4, pin_advanced=True)

    def test_overview_recovers_direct_original_release_pull_after_failed_replacement(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True, schema_version=5, create_failed=True)

    def test_overview_recovers_failed_direct_replacement_before_selecting_original(self):
        self.check_overview_recovers_release_pull_after_upgrade(original_target=True, saved_fork="github.com/2",
                                                               direct_original=True, schema_version=5, create_failed=True,
                                                               select_original_after_upgrade=True)

    def test_overview_keeps_direct_original_release_pull_after_fork_reserves_new_head(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(original_available=True)

    def test_overview_keeps_direct_original_release_pull_when_fork_reserves_head_without_original(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(original_available=False)

    def test_overview_keeps_direct_original_release_pull_when_automatic_fork_reserves_head_without_original(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(
            original_available=False, saved_preference=False)

    def test_overview_recovers_direct_original_release_pull_after_pre_upgrade_fork_reservation(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(
            original_available=False, saved_preference=False, schema_version=0)

    def test_overview_recovers_direct_original_release_pull_after_prior_fork_only_recovery(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(
            original_available=False, saved_preference=False, schema_version=6)

    def test_overview_recovers_fork_only_history_after_selecting_original_before_upgrade(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(
            original_available=False, saved_preference=False, schema_version=6, select_original_before_upgrade=True)

    def test_overview_finds_release_pull_after_an_earlier_upgrade_skipped_original_history(self):
        self.check_overview_keeps_direct_original_release_pull_after_fork_reservation(
            original_available=False, saved_preference=False, schema_version=7, select_original_before_upgrade=True)

    def check_overview_keeps_direct_original_release_pull_after_fork_reservation(self, *, original_available,
                                                                                saved_preference=True, schema_version=None,
                                                                                select_original_before_upgrade=False):
        task = self.submit("Keep the unchanged direct Original release PR")
        base, head = task["base"], task["branch"]
        approved = git(self.repo, "commit-tree", base + "^{tree}", "-p", base, "-m", "Approved")
        remotes, details, _ = self.configure_fork_remotes("workfork", "origin")
        fork, original = "github.com/team/fork", "github.com/team/project"
        git(self.repo, "remote", "remove", "workfork")
        git(self.repo, "update-ref", f"refs/heads/{head}", approved)
        git(self.repo, "push", str(remotes["origin"]), f"{approved}:refs/heads/{head}")
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET state='delivered', revision=? WHERE id=?", (approved, task["id"]))
        fork_pin = dict(number=12, base="fork-main", revision=approved, host="github.com", repository_id=2)

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(dict(details[project], merge=True))
            if project == fork:
                if endpoint.startswith("/pulls?"):
                    return ""
                self.assertEqual(endpoint, "/pulls")
                if "POST" in args:
                    self.assertIn("base=fork-main", args)
                    replacement, = (arg.removeprefix("head=") for arg in args if arg.startswith("head="))
                    self.assertNotEqual(replacement, head)
                    self.assertEqual(git(remotes["workfork"], "rev-parse", replacement), approved)
                    return "12"
                self.assertIn("state=closed", args)
                return ""
            self.assertEqual(project, original)
            release = dict(number=8, head=head, base="release", source_id=1, base_id=1, draft=False, title="Release",
                           revision=git(remotes["origin"], "rev-parse", head))
            if endpoint == "/pulls/8":
                return json.dumps(dict(release, state="open", mergeable=True))
            if endpoint.startswith(("/pulls/8/", "/issues/8/")):
                if endpoint.startswith("/issues/8/comments"):
                    return json.dumps(dict(id=1, node_id="I1", body="Release feedback",
                                           html_url="https://github.com/team/project/pull/8"))
                return ""
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, [release, dict(release, number=9, source_id=2),
                                                   dict(release, number=10, base_id=3),
                                                   dict(release, number=11, head=head + "-unrelated")]))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            return ""

        with patch.object(Repository, "github", autospec=True, side_effect=github) as gh:
            before, = self.cmd("repository-status", repo="source")["pulls"]
            self.assertEqual((before["number"], before["revision"]), (8, approved))
            git(self.repo, "remote", "add", "workfork", f"https://{fork}.git")
            if saved_preference:
                self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
                status = self.cmd("repository-status", repo="source")
                self.assertEqual((status["project"], status["source_project"]), (original, fork))
                self.assertEqual(status["pulls"], [before])
            else:
                status = self.cmd("repository-status", repo="source")
                self.assertEqual((status["project"], status["upstream_project"]), (fork, original))

            git(self.repo, "push", str(remotes["workfork"]), f"{base}:refs/heads/{head}")
            if not original_available:
                original_url = git(self.repo, "remote", "get-url", "origin")
                git(self.repo, "remote", "remove", "origin")
            if saved_preference:
                if not original_available:
                    status = self.cmd("repository-status", repo="source")
                    self.assertIn("destination_error", status)
                    self.assertTrue(status["can_reset_to_fork"])
                self.cmd("set-pr-target", repo="source", project=fork, source_project=fork)
            else:
                status = self.cmd("repository-status", repo="source")
                self.assertEqual((status["project"], status["base"]), (fork, "fork-main"))
            if schema_version is None:
                created = self.cmd("create-pr", repo="source", project=fork, source_project=fork,
                                   base="fork-main", task=task["id"], revision=approved)
                fork_pin["single_commit"] = True
                self.assertEqual(created["number"], 12)
                replacement = created["branch"]
            else:
                # The old writer saved the replacement and Fork pin, with no Original preference.
                replacement = head + "-2"
                git(self.repo, "push", str(remotes["workfork"]), f"{approved}:refs/heads/{replacement}")
                with self.store.db:
                    self.store.db.execute("UPDATE tasks SET publication_branch=?,pull_pins=? WHERE id=?",
                                          (replacement, json.dumps([fork_pin]), task["id"]))
                    self.store.message(task["id"], "scheduler", "Delivered reviewed revision on the local task branch.",
                                       approved)
                    self.store.message(task["id"], "scheduler",
                                       f"Using {replacement} for publication because the previous name is unavailable.",
                                       approved)
                    if schema_version == 0:
                        self.store.db.execute("ALTER TABLE tasks DROP COLUMN retired_publications")
                    else:
                        recovered = dict(host="github.com", repository_id=2, source_id=2, head=head, revision=approved)
                        self.store.db.execute("UPDATE tasks SET retired_publications=? WHERE id=?",
                                              (json.dumps([recovered]), task["id"]))
                    self.store.db.execute(f"PRAGMA user_version={schema_version}")
            if not saved_preference:
                self.assertEqual(self.store.pr_target(str(self.repo)), (None, None))
            self.assertEqual(git(remotes["workfork"], "rev-parse", replacement), approved)
            self.assertEqual(git(remotes["workfork"], "rev-parse", head), base)
            self.assertEqual(git(remotes["origin"], "rev-parse", head), approved)
            if select_original_before_upgrade:
                git(self.repo, "remote", "add", "origin", original_url)
                self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
                self.assertEqual(self.store.pr_target(str(self.repo)), (1, "github.com/2"))
            self.close_store()
            self.open_store()
            if not select_original_before_upgrade:
                if not original_available:
                    git(self.repo, "remote", "add", "origin", original_url)
                self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], [before])

            target = dict(task=task["id"], base=base, revision=approved,
                          delivery_version=self.store.delivery_version(task["id"]))
            choices = self.cmd("review-pr-comments", **target)["pulls"]
            self.assertEqual([choice["number"] for choice in choices], [8, 9])
            verified = dict(data=dict(nodes=[dict(repository=dict(databaseId=1))]))
            with patch.object(Repository, "github_api", return_value=json.dumps(verified)):
                result = self.cmd("review-pr-comments", **target, pull=choices[0])
            self.assertEqual(result["comments"][0]["source"]["key"], "github.com/1/8/conversation/1")

            advanced = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-m", "Advance release PR")
            git(self.repo, "push", str(remotes["origin"]), f"{advanced}:refs/heads/{head}")
            with self.assertRaisesRegex(Invalid, "pull request changed"):
                self.cmd("merge-pr", repo="source", project=original, source_project=fork,
                         number=before["number"], base=before["base"], revision=before["revision"])
            self.assertEqual(gh.call_args.args[1], "/pulls/8")
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], [])

        saved, = self.store.delivered_tasks(str(self.repo), include_publications=True)
        self.assertEqual(self.store.pr_target(str(self.repo)), (1, "github.com/2"))
        self.assertEqual(saved["revision"], approved)
        self.assertIsNone(saved["legacy_publication_branch"])
        self.assertEqual(saved["publication_branches"]["fork"], replacement)
        self.assertEqual(saved["pull_pins"], [fork_pin])
        if schema_version is None:
            self.assertEqual(saved["retired_publications"], [
                dict(host="github.com", repository_id=2, source_id=2, head=head, revision=base),
                dict(host="github.com", repository_id=1, source_id=1, head=head, revision=None),
            ])
        elif select_original_before_upgrade:
            self.assertEqual(saved["retired_publications"], [
                dict(host="github.com", repository_id=2, source_id=2, head=head, revision=approved),
            ])
        else:
            self.assertIn(dict(host="github.com", repository_id=None, source_id=None, head=head, revision=approved,
                               legacy_original=True, fork_id=2), saved["retired_publications"])

    def test_overview_keeps_direct_original_release_pull_after_adopting_fork(self):
        task = self.submit("Keep the direct Original release PR")
        approved = git(self.repo, "commit-tree", task["base"] + "^{tree}", "-p", task["base"], "-m", "Approved")
        reworked = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-m", "Reapproved")
        remotes, details, _ = self.configure_fork_remotes("workfork", "origin")
        fork, original = "github.com/team/fork", "github.com/team/project"
        git(self.repo, "remote", "remove", "workfork")
        git(self.repo, "remote", "set-url", "origin", f"https://{original}.git")
        head = task["branch"]
        git(self.repo, "push", str(remotes["origin"]), f"{approved}:refs/heads/{head}")
        git(self.repo, "update-ref", f"refs/heads/{head}", reworked)
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET state='delivered', revision=? WHERE id=?", (reworked, task["id"]))
            self.store.enqueue(task["id"], "implement", approved, merge_target=task["base"])
        release = dict(number=8, head=head, base="release", revision=approved, source_id=1, base_id=1, draft=False)
        pulls = [release]

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            self.assertEqual(project, original)
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, pulls))
            self.assertEqual(endpoint, "/pulls")
            if "POST" not in args:
                self.assertIn("state=closed", args)
                return ""
            self.assertIn("base=stable", args)
            replacement, = (arg.removeprefix("head=") for arg in args if arg.startswith("head="))
            self.assertNotEqual(replacement, head)
            published = self.assert_squashed_pr(remotes["origin"], replacement, task["base"], reworked)
            pulls.append(dict(release, number=10, head=replacement, base="stable", revision=published))
            return "10"

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            result = self.cmd("create-pr", repo="source", project=original, base="stable",
                              task=task["id"], revision=reworked)
            self.assertEqual(result["number"], 10)
            self.assertEqual(git(remotes["origin"], "rev-parse", head), approved)
            git(self.repo, "remote", "add", "workfork", f"https://{fork}.git")
            self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
            status = self.cmd("repository-status", repo="source")
            published = pulls[-1]["revision"]
            self.assertEqual([(pr["number"], pr["revision"]) for pr in status["pulls"]], [(8, approved), (10, published)])

        saved, = self.store.delivered_tasks(str(self.repo), include_publications=True)
        self.assertIsNone(saved["legacy_publication_branch"])
        self.assertEqual(saved["retired_publications"], [dict(host="github.com", repository_id=1, source_id=1,
                                                             head=head, revision=approved)])
        self.assertEqual(saved["pull_pins"], [dict(host="github.com", repository_id=1, number=10,
                                                  base="stable", revision=published, single_commit=True)])

    def check_overview_recovers_release_pull_after_upgrade(self, *, original_target, saved_fork,
                                                          create_failed=False, schema_version=0, direct_original=False,
                                                          pin_advanced=False, select_original_after_upgrade=False):
        task = self.submit("Recover the release PR on upgrade")
        approved = git(self.repo, "commit-tree", task["base"] + "^{tree}", "-p", task["base"], "-m", "Approved")
        reworked = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-m", "Reapproved")
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        project = original if original_target else fork
        prefix = "zavod-upstream/1/" if original_target and not direct_original else ""
        column = "upstream_publication_branch" if prefix else "publication_branch"
        publication_remote = remotes["canonical" if direct_original else "origin"]
        head = prefix + task["branch"]
        replacement_branch = task["branch"] + "-2"
        replacement = prefix + replacement_branch
        destination_id = details[project]["id"]
        base = details[project]["base"]
        current = reworked
        if pin_advanced:
            current = git(self.repo, "commit-tree", reworked + "^{tree}", "-p", reworked, "-m", "Update the replacement PR")
        git(self.repo, "update-ref", f"refs/heads/{task['branch']}", current)
        git(self.repo, "push", str(publication_remote), f"{approved}:refs/heads/{head}")
        pins = None
        if not create_failed:
            git(self.repo, "push", str(publication_remote), f"{current}:refs/heads/{replacement}")
            pins = [dict(number=10, base=base, revision=current, host="github.com", repository_id=destination_id)]
            if direct_original and schema_version == 3:
                # Repository IDs can collide across hosts. Keep the reservation SHA as a tie-breaker.
                pins.append(dict(pins[0], host="github.example", revision=approved))

        # Seed the rows written by the old service independently of the current writer.
        with self.store.db:
            self.store.db.execute("UPDATE repositories SET pr_upstream=?, pr_fork=? WHERE path=?",
                                  (destination_id if original_target and not select_original_after_upgrade else None,
                                   saved_fork, str(self.repo)))
            self.store.db.execute(f"UPDATE tasks SET state='delivered', revision=?, {column}=?, pull_pins=? WHERE id=?",
                                  (current, replacement_branch, json.dumps(pins) if pins else None, task["id"]))
            self.store.db.execute("""INSERT INTO jobs(task, stage, revision, status, merge_target, repository)
                                     VALUES (?, 'implement', ?, 'done', ?, ?)""",
                                  (task["id"], approved, task["base"], str(self.repo)))
            job_id = self.store.db.execute("SELECT last_insert_rowid()").fetchone()[0]
            self.store.db.executemany("INSERT INTO messages(task, job, speaker, body, revision) VALUES (?, ?, ?, ?, ?)", [
                (task["id"], None, "scheduler", "Delivered reviewed revision on the local task branch.", approved),
                (task["id"], job_id, "scheduler", f"Queued implement turn #{job_id}.", approved),
                (task["id"], None, "scheduler", "Delivered reviewed revision on the local task branch.", reworked),
                (task["id"], None, "scheduler",
                 f"Using {replacement} for publication because the previous name is unavailable.", reworked),
            ])
            if pin_advanced:
                self.store.db.execute("""INSERT INTO messages(task, speaker, body, revision)
                                         VALUES (?, 'scheduler', 'Delivered reviewed revision on the local task branch.', ?)""",
                                      (task["id"], current))
            # Also exercise a store opened by the earlier, Original-only migration.
            if schema_version < 2 and (saved_fork or original_target):
                self.store.db.execute("ALTER TABLE tasks DROP COLUMN retired_publications")
            if direct_original and schema_version == 0:
                self.store.db.execute("ALTER TABLE tasks DROP COLUMN legacy_publication_branch")
            if direct_original and schema_version == 2:
                fork_head = task["branch"] + "-3"
                fork_record = dict(host="github.com", repository_id=2, source_id=2, head=head, revision=approved)
                self.store.db.execute("""UPDATE tasks SET legacy_publication_branch=?, publication_branch=?,
                                         retired_publications=? WHERE id=?""",
                                      (replacement_branch, fork_head, json.dumps([fork_record]), task["id"]))
                self.store.db.execute("""INSERT INTO messages(task, speaker, body, revision)
                                         VALUES (?, 'scheduler', ?, ?)""",
                                      (task["id"], f"Using {fork_head} for publication because the previous name is unavailable.",
                                       reworked))
            if direct_original and schema_version >= 3:
                fork_record = dict(host="github.com", repository_id=2, source_id=2, head=head, revision=approved)
                self.store.db.execute("UPDATE tasks SET retired_publications=? WHERE id=?",
                                      (json.dumps([fork_record]), task["id"]))
            self.store.db.execute(f"PRAGMA user_version={schema_version}")
        self.close_store()
        self.open_store()

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(dict(details[project], merge=True))
            release = dict(number=8, head=head, base="release", revision=git(publication_remote, "rev-parse", head),
                           source_id=destination_id if direct_original else 2, base_id=destination_id, draft=False)
            if endpoint == "/pulls/8":
                return json.dumps(dict(release, state="open", mergeable=True))
            if endpoint.startswith("/pulls?"):
                pulls = [release, dict(release, number=9, source_id=2 if direct_original else 3),
                         dict(release, number=11, base_id=3)]
                if not create_failed:
                    pulls.append(dict(release, number=10, head=replacement, base=base, revision=current))
                return "\n".join(map(json.dumps, pulls))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            return ""

        with patch.object(Repository, "github", autospec=True, side_effect=github) as gh:
            if select_original_after_upgrade:
                self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["source_project"]), (project, fork))
            expected = [(8, head, approved)]
            if not create_failed:
                expected.append((10, replacement, current))
            self.assertEqual([(pull["number"], pull["head"], pull["revision"]) for pull in status["pulls"]], expected)
            release, *remaining = status["pulls"]

            unapproved = git(self.repo, "commit-tree", current + "^{tree}", "-p", current, "-m", "Revise the release PR")
            git(self.repo, "push", str(publication_remote), f"{unapproved}:refs/heads/{head}")
            with self.assertRaisesRegex(Invalid, "pull request changed"):
                self.cmd("merge-pr", repo="source", project=project, source_project=fork,
                         number=release["number"], base=release["base"], revision=release["revision"])
            self.assertEqual(gh.call_args.args[1], "/pulls/8")
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], remaining)

        saved, = self.store.delivered_tasks(str(self.repo), include_publications=True)
        if select_original_after_upgrade:
            self.assertIn(dict(host="github.com", repository_id=None, source_id=None,
                               head=head, revision=approved, legacy_original=True), saved["retired_publications"])
        elif direct_original and schema_version >= 3:
            self.assertIsNone(saved["legacy_publication_branch"])
            self.assertIn(dict(host="github.com", repository_id=destination_id, source_id=destination_id,
                               head=head, revision=approved), saved["retired_publications"])
        else:
            self.assertIn(approved, {record["revision"] for record in saved["retired_publications"]
                                     if record["head"] == head and bool(record.get("legacy_original")) == direct_original})
        if direct_original and schema_version < 3:
            self.assertEqual({record["head"] for record in saved["retired_publications"]
                              if record.get("legacy_original")}, {head})
        self.assertNotIn(unapproved, {record["revision"] for record in saved["retired_publications"]})
        self.assertEqual(saved["pull_pins"], pins or [])
        if create_failed and not direct_original:
            self.assertIn(dict(host=None, repository_id=destination_id if original_target else None,
                               source_id=None, head=head, revision=approved), saved["retired_publications"])

    def check_overview_keeps_original_release_pull_during_fork_rework(self, *, has_fork_pull):
        task = self.submit("Keep the Original release PR visible during Fork rework")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        head = task["branch"]
        original_head = "zavod-upstream/1/" + head
        (self.repo / "feature").write_text("replacement on Fork\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflict on Fork")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", str(remotes["origin"]), "main:fork-main", f"{approved}:refs/heads/{head}",
            f"{approved}:refs/heads/{original_head}")
        git(self.repo, "push", str(remotes["canonical"]), f"{task['base']}:refs/heads/release")

        fork_pull = dict(number=7, head=head, base="fork-main", source_id=2, base_id=2, revision=approved, draft=False)
        release_pull = dict(fork_pull, number=8, head=original_head, base="release", base_id=1)
        unrelated = dict(release_pull, number=7, head="unrelated")
        wrong_source = dict(release_pull, number=9, source_id=3)
        original_pulls = []

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(dict(details[project], merge=True))
            if project == original and (endpoint.startswith("/pulls?") or endpoint == "/pulls/8"):
                release = dict(release_pull, revision=git(remotes["origin"], "rev-parse", original_head))
                if endpoint == "/pulls/8":
                    return json.dumps(dict(release, state="open", mergeable=True))
                return "\n".join(map(json.dumps, [release, unrelated, wrong_source, *original_pulls]))
            if endpoint.startswith("/pulls?"):
                self.assertEqual(project, fork)
                if not has_fork_pull:
                    return ""
                return json.dumps(dict(fork_pull, revision=git(remotes["origin"], "rev-parse", head)))
            self.assertEqual(endpoint, "/pulls")
            if "POST" in args:
                self.assertEqual(project, original)
                self.assertIn("base=stable", args)
                self.assertIn("head_repo=fork", args)
                posted_head, = (arg.removeprefix("head=team:") for arg in args if arg.startswith("head=team:"))
                self.assertNotEqual(posted_head, original_head)
                revision = git(remotes["origin"], "rev-parse", posted_head)
                original_pulls.append(dict(release_pull, number=10, head=posted_head, base="stable", revision=revision))
                return "10"
            self.assertIn("state=closed", args)
            return ""

        request = dict(repo="source", source_project=fork)
        with patch.object(Repository, "github", autospec=True, side_effect=github) as gh:
            self.cmd("set-pr-target", **request, project=original)
            before, = self.cmd("repository-status", repo="source")["pulls"]
            self.assertEqual((before["number"], before["base"], before["revision"]), (8, "release", approved))

            self.cmd("set-pr-target", **request, project=fork)
            job = self.cmd("resolve-conflicts", **request, project=fork, task=task["id"], base="fork-main",
                           revision=approved)
            self.assertEqual((job["revision"], job["merge_target"]), (approved, target))
            self.assertEqual(git(self.repo, "rev-parse", self.service.merge_target_ref(job)), target)
            self.cmd("set-pr-target", **request, project=original)
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["pulls"], [before])
            self.assertEqual((status["branches"], status["conflicts"]), ([], []))
            saved, = self.store.delivered_tasks(str(self.repo), include_publications=True)
            self.assertEqual((saved["state"], saved["revision"]), ("active", approved))
            fork_pin = dict(number=7, base="fork-main", revision=approved, host="github.com", repository_id=2)
            self.assertEqual(saved["pull_pins"], [fork_pin] if has_fork_pull else [])

            reworked = git(self.repo, "commit-tree", approved + "^{tree}", "-p", approved, "-p", target,
                           "-m", "Resolve the Fork conflict")
            if not has_fork_pull:
                with self.store.db:
                    self.store.finish(job, dict(action="input", message="Review this resolution", input_options=[]), reworked)
                self.assertEqual(self.store.job(job["id"])["revision"], reworked)
                self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], [before])
                self.cmd("reply", task=task["id"], job=job["id"], attempt=job["attempts"], message="Proceed")
                job = self.store.job(job["id"])
            with self.store.db:
                self.store.finish(job, dict(action="submit", message="Ready for review"), reworked)
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], [before])

            git(self.repo, "update-ref", f"refs/heads/{head}", reworked, approved)
            self.approve_reworked_revision(task["id"], reworked)
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], [before])

            expected_after_advance = []
            if has_fork_pull:
                self.cmd("set-pr-target", **request, project=fork)
                self.assertEqual(self.cmd("update-pr", **request, project=fork, task=task["id"], base="fork-main",
                                          revision=reworked, number=7, pull_revision=approved), {"number": 7})
                self.cmd("set-pr-target", **request, project=original)
                self.assertEqual(git(remotes["origin"], "rev-parse", head), reworked)
                self.assertEqual(git(remotes["origin"], "rev-parse", original_head), approved)
                saved = self.store.delivered_task(task["id"], str(self.repo), reworked)
                self.assertEqual(saved["pull_pins"], [dict(fork_pin, revision=reworked)])
                status = self.cmd("repository-status", repo="source")
                self.assertEqual(status["pulls"], [before])
                ready, = status["branches"]
                self.assertEqual((ready["id"], ready["revision"]), (task["id"], reworked))
                created = self.cmd("create-pr", **request, project=original, task=task["id"], base="stable",
                                   revision=ready["revision"])
                self.assertEqual(created, {"number": 10, "branch": original_pulls[0]["head"]})
                self.assertEqual(git(remotes["origin"], "rev-parse", original_head), approved)
                published = self.assert_squashed_pr(remotes["origin"], created["branch"], task["base"], reworked)
                self.close_store()
                self.open_store()
                pulls = self.cmd("repository-status", repo="source")["pulls"]
                self.assertEqual([pull["number"] for pull in pulls], [8, 10])
                release, new_pull = pulls
                self.assertEqual(release, before)
                self.assertEqual((new_pull["number"], new_pull["base"], new_pull["head"], new_pull["revision"]),
                                 (10, "stable", created["branch"], published))
                original_pin = dict(number=10, base="stable", revision=published, host="github.com", repository_id=1,
                                    single_commit=True)
                saved = self.store.delivered_task(task["id"], str(self.repo), reworked)
                self.assertEqual(saved["pull_pins"], [dict(fork_pin, revision=reworked), original_pin])
                expected_after_advance = [new_pull]

            unapproved = git(self.repo, "commit-tree", reworked + "^{tree}", "-p", reworked,
                             "-m", "Advance the Original PR independently")
            git(self.repo, "push", str(remotes["origin"]), f"{unapproved}:refs/heads/{original_head}")
            with self.assertRaisesRegex(Invalid, "pull request changed"):
                self.cmd("merge-pr", **request, project=original, number=before["number"], base=before["base"],
                         revision=before["revision"])
            self.assertEqual(gh.call_args.args[1], "/pulls/8")
            self.assertEqual(git(remotes["canonical"], "rev-parse", "release"), task["base"])
            self.assertEqual(self.cmd("repository-status", repo="source")["pulls"], expected_after_advance)

    def check_overview_keeps_unpinned_release_pull_after_task_merges(self, *, original_target, legacy=False):
        task = self.submit("Keep the release PR visible")
        self.service.start()
        self.wait_idle()
        task = self.store.task(task["id"])
        revision = task["revision"]
        branch = task["branch"] + "-2"
        target = "original" if original_target and not legacy else "fork"
        head = "zavod-upstream/1/" + branch if target == "original" else branch
        with self.store.db:
            self.store.set_publication_branch(task, branch, target=target, head=head)
        if legacy:
            self.reopen_pre_fork_store()
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        destination = original if original_target else fork
        target_remote = remotes["canonical" if original_target else "origin"]
        head_remote = remotes["canonical" if legacy else "origin"]
        git(self.repo, "push", str(head_remote), f"{revision}:refs/heads/{head}")
        git(self.repo, "push", str(target_remote), "main:release")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            self.assertEqual(project, destination)
            if endpoint.startswith("/pulls?"):
                return json.dumps(dict(number=7, head=head, base="release", source_id=1 if legacy else 2,
                                       base_id=details[destination]["id"],
                                       revision=git(head_remote, "rev-parse", head), draft=False))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            return ""

        def refresh(expected_state):
            status = self.cmd("repository-status", repo="source")
            self.assertNotIn("pull_error", status)
            self.assertNotIn("branch_error", status)
            saved = self.store.delivered_task(task["id"], str(self.repo), revision, allow_merged=True)
            self.assertEqual((saved["state"], saved["pull_pins"], saved["conflict_pull"]), (expected_state, [], None))
            return status

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=destination)
            before, = refresh("delivered")["pulls"]
            self.assertEqual((before["number"], before["base"], before["revision"]), (7, "release", revision))
            default_base = details[destination]["base"]
            git(self.repo, "push", str(target_remote), f"{revision}:{default_base}")
            self.assertEqual(refresh("merged")["pulls"], [before])
            after = refresh("merged")
            self.assertEqual(after["pulls"], [before])
            self.assertEqual((after["branches"], after["conflicts"]), ([], []))

            advanced = git(self.repo, "commit-tree", revision + "^{tree}", "-p", revision, "-m", "Advance the PR head")
            git(self.repo, "push", str(head_remote), f"{advanced}:refs/heads/{head}")
            self.assertEqual(refresh("merged")["pulls"], [])

    def test_refresh_reconciles_an_unpinned_pre_upgrade_original_squash_merge(self):
        self.check_pre_upgrade_original_squash_merge(manual=False)

    def test_merge_pr_records_a_pre_upgrade_original_squash_merge_immediately(self):
        self.check_pre_upgrade_original_squash_merge(manual=True)

    def check_pre_upgrade_original_squash_merge(self, *, manual):
        task = self.submit("Recognize the original squash merge")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        remotes, details, _ = self.configure_fork_remotes("workfork", "origin")
        fork, original = "github.com/team/fork", "github.com/team/project"
        head = task["branch"]
        git(self.repo, "push", str(remotes["origin"]), f"{approved}:refs/heads/{head}")
        def squash_merge():
            git(self.repo, "merge", "--squash", head)
            git(self.repo, "commit", "-qm", "Squash merge the original pull request")
            git(self.repo, "push", str(remotes["origin"]), "main:stable", f":refs/heads/{head}")
            self.assertIsNone(git(self.repo, "merge-base", "--is-ancestor", approved, "main", absent_status=1))
            return git(self.repo, "rev-parse", "main")

        landed = None if manual else squash_merge()
        self.reopen_pre_fork_store()
        delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
        self.assertEqual((delivery["conflict_pull"], delivery["pull_pins"]), (None, []))

        pull = dict(head=head, base="stable", source_id=1, base_id=1, revision=approved)
        closed = [{**pull, **mismatch} for mismatch in
                  (dict(head=head + "-2"), dict(base="next"), dict(source_id=2), dict(base_id=2, source_id=2),
                   dict(revision=task["base"]))]

        def github(repository, endpoint="", *args, timeout=None, project=None):
            nonlocal landed
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps({**details[project], "squash": True})
            self.assertEqual(project, original)
            if endpoint.startswith("/pulls?"):
                return ""
            if endpoint == "/pulls/8":
                return json.dumps({**pull, "number": 8, "state": "closed" if landed else "open",
                                   "draft": False, "mergeable": True, "merged": bool(landed), "merge_revision": landed})
            if endpoint == "/pulls/8/merge":
                self.assertIn("merge_method=squash", args)
                landed = squash_merge()
                return json.dumps(dict(merged=True, sha=landed))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("state=closed", args)
            self.assertIn("base=stable", args)
            if f"head=team:{head}" in args:
                return "\n".join(map(json.dumps, closed))
            self.assertIn(f"head=team:zavod-upstream/1/{head}", args)
            return ""

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            if manual:
                result = self.cmd("merge-pr", repo="source", project=original, source_project=fork,
                                  number=8, base="stable", revision=approved)
                self.assertEqual(result["revision"], landed)
                self.assertEqual(self.store.task(task["id"])["state"], "merged")
                return
            repository = Repository(self.repo)
            repository.configure_destination(*self.store.pr_target(str(self.repo)))
            legacy_destination = dict(project=original, repository_id=1, base="stable", number=8)
            with ExitStack() as fetch_refs:
                _, merge_status = repository.auto_merge_status(delivery, legacy_destination, fetch_refs)
            self.assertEqual(merge_status.merged, [delivery])
            self.assertEqual(merge_status.tip, landed)
            status = self.cmd("repository-status", repo="source")
            self.assertEqual([entry["id"] for entry in status["branches"]], [task["id"]])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            closed.append(pull)
            status = self.cmd("repository-status", repo="source")
            self.assertNotIn("branch_error", status)
            self.assertEqual(status["branches"], [])
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

    def update_pr_opened_directly_before_upgrade(self, *, already_pinned, fork_collision=False):
        task = self.submit("Update an existing same-repository PR")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        branch = task["branch"]
        approved = self.store.task(task["id"])["revision"]
        remotes, details, transport = self.configure_fork_remotes("workfork", "origin")
        fork, original = "github.com/team/fork", "github.com/team/project"
        legacy_head = branch + "-2"
        git(self.repo, "push", str(remotes["origin"]), f"{approved}:refs/heads/{legacy_head}")
        git(self.repo, "push", str(remotes["workfork"]), branch)
        (self.repo / "feature").write_text("independent implementation\n")
        git(self.repo, "add", "feature")
        git(self.repo, "commit", "-qm", "Conflicting change on stable")
        git(self.repo, "push", str(remotes["origin"]), "main:stable")
        target = git(self.repo, "rev-parse", "main")
        pull = dict(number=7, head=legacy_head, base="stable", source_id=1, base_id=1)
        with self.store.db:
            self.store.set_publication_branch(task, legacy_head, target="fork", head=legacy_head)
            if already_pinned:
                legacy_pin = dict(project=original, base="stable", number=7, revision=approved)
                job_id = self.store.next_id("jobs")
                git(self.repo, "update-ref", self.service.merge_target_ref({"id": job_id}), target)
                self.store.queue_conflict_resolution(task, "stable", target, None, job_id=job_id)
                self.store.db.execute("UPDATE tasks SET conflict_pull=? WHERE id=?", (json.dumps(legacy_pin), task["id"]))
        self.reopen_pre_fork_store()
        merged = False
        other_pulls = []
        fork_posts = []
        fork_pins = []

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            if endpoint.startswith("/pulls?"):
                if project == original and not merged:
                    if other_pulls:
                        return "\n".join(map(json.dumps, other_pulls))
                    return json.dumps({**pull, "revision": git(remotes["origin"], "rev-parse", legacy_head)})
                return ""
            if endpoint == "/pulls" and "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args and project == fork and fork_collision:
                fork_posts.append(next(arg.removeprefix("head=") for arg in args if arg.startswith("head=")))
                return "8"
            if endpoint == "/pulls/7" and merged:
                return json.dumps({**pull, "state": "closed", "merged": True, "revision": revision})
            self.fail(f"Unexpected GitHub request: {project} {endpoint} {args}")

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            fork_remote = remotes["workfork"]
            if fork_collision:
                git(fork_remote, "update-ref", f"refs/heads/{legacy_head}", task["base"])
                request = dict(repo="source", source_project=fork, project=fork, base="fork-main",
                               task=task["id"], revision=approved)
                publication = self.cmd("create-pr", **request)
                self.assertEqual(publication["number"], 8)
                self.assertNotEqual(publication["branch"], legacy_head)
                self.assertEqual(fork_posts, [publication["branch"]])
                self.assertEqual(git(fork_remote, "rev-parse", publication["branch"]), approved)
                self.assertEqual(git(fork_remote, "rev-parse", legacy_head), task["base"])
                fork_pins.append(dict(number=8, revision=approved, base="fork-main", host="github.com", repository_id=2,
                                      single_commit=True))
                self.close_store()
                self.open_store()
            fork_refs = git(fork_remote, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
            self.service.start()
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            request = dict(repo="source", source_project=fork, project=original, base="stable",
                           task=task["id"], revision=approved)
            if not already_pinned:
                mismatches = (dict(head=branch), dict(base="next"), dict(revision=target), dict(source_id=99),
                              dict(base_id=99), dict(source_id=99, base_id=99))
                other_pulls = [{**pull, "number": number, "revision": approved, **mismatch}
                               for number, mismatch in enumerate(mismatches, start=10)]
                conflict, = self.cmd("repository-status", repo="source")["conflicts"]
                self.assertNotIn("pull", conflict)
                other_pulls = []
                delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
                self.assertEqual((delivery["conflict_pull"], delivery["pull_pins"]), (None, fork_pins))
                # Queue directly so a preceding status refresh cannot supply the pin.
                job = self.cmd("resolve-conflicts", **request)
                self.assertEqual(job["merge_target"], target)
                row = self.store.one("SELECT pull_pins FROM tasks WHERE id=?", task["id"])
                pin = dict(number=7, revision=approved, base="stable", host="github.com", repository_id=1)
                self.assertEqual(json.loads(row["pull_pins"] or "[]"), [*fork_pins, pin])
            self.cmd("resume")
            self.wait_idle()
            reviewed = self.store.task(task["id"])
            revision = reviewed["revision"]
            self.assertEqual((reviewed["state"], git(self.repo, "rev-parse", revision + "^1")), ("delivered", approved))
            request["revision"] = revision
            ready, = self.cmd("repository-status", repo="source")["branches"]
            self.assertEqual((ready["branch"], ready["pull"]), (legacy_head, {"number": 7, "revision": approved}))
            with self.assertRaisesRegex(Invalid, "already has an open pull request"):
                self.cmd("create-pr", **request)
            pull["source_id"] = 99
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **request, number=7, pull_revision=approved)
            pull["source_id"] = 1
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **request, number=7, pull_revision=revision)
            self.assertEqual(git(remotes["origin"], "rev-parse", legacy_head), approved)

            git_transport = transport.side_effect

            def advance_head_before_push(checkout, *args, environment=None, **options):
                if "push" in args:
                    git(remotes["origin"], "update-ref", f"refs/heads/{legacy_head}", target, approved)
                return git_transport(checkout, *args, environment=environment, **options)

            transport.side_effect = advance_head_before_push
            with self.assertRaises(Invalid):
                self.cmd("update-pr", **request, number=7, pull_revision=approved)
            self.assertEqual(git(remotes["origin"], "rev-parse", legacy_head), target)
            git(remotes["origin"], "update-ref", f"refs/heads/{legacy_head}", approved, target)
            transport.side_effect = git_transport
            self.assertEqual(self.cmd("update-pr", **request, number=7, pull_revision=approved), {"number": 7})
            self.assertEqual(git(remotes["origin"], "rev-parse", legacy_head), revision)
            self.assertEqual(git(fork_remote, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"),
                             fork_refs)
            merged = True
            self.cmd("repository-status", repo="source")
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

    def test_original_pr_can_use_an_alternate_head_without_renaming_the_fork_pr(self):
        branch = "storage/disk/trim"
        remotes, details, _ = self.configure_fork_remotes("workfork", "origin")
        git(remotes["origin"], "update-ref", f"refs/heads/{branch}", git(self.repo, "rev-parse", "main"))
        draft = self.cmd("draft", title="Improve trim", branch=branch)
        task = self.cmd("submit", task=draft["id"])
        self.assertIn("will verify the publishing remote", task["warning"])
        self.assertEqual(task["branch"], branch)
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        fork, original = "github.com/team/fork", "github.com/team/project"
        occupied = "zavod-upstream/1/" + branch
        alternate = occupied + "-2"
        fork_remote = remotes["workfork"]
        git(fork_remote, "update-ref", f"refs/heads/{occupied}", task["base"])
        request = dict(repo="source", task=task["id"], revision=revision, source_project=fork)
        pulls = {}
        merged = False

        def github(repository, endpoint="", *args, timeout=None, project=None):
            nonlocal merged
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps({**details[project], "squash": True})
            if endpoint.startswith("/pulls?"):
                return json.dumps(pulls[project]) if project in pulls else ""
            if "state=closed" in args:
                head = pulls.get(project, {}).get("head", occupied if project == original else branch)
                self.assertIn(f"head=team:{head}", args)
                return ""
            if endpoint == "/pulls/2":
                return json.dumps({**pulls[original], "merged": merged})
            if endpoint == "/pulls/2/merge":
                merged = True
                return json.dumps(dict(merged=True, sha="2" * 40))
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            head = alternate if project == original else branch
            self.assertIn(f"head=team:{head}" if project == original else f"head={head}", args)
            self.assertEqual(git(fork_remote, "rev-parse", head), revision)
            number = len(pulls) + 1
            pulls[project] = dict(number=number, head=head, revision=revision, base=details[project]["base"],
                                  source_id=2, base_id=details[project]["id"], state="open", draft=False, mergeable=True)
            return str(number)

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.assertEqual(self.cmd("create-pr", **request, project=fork, base="fork-main"), {"number": 1})
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            original_request = dict(project=original, base="stable")
            self.assertEqual(self.cmd("create-pr", **request, **original_request), {"number": 2, "branch": alternate})
            self.assertEqual(git(fork_remote, "rev-parse", occupied), task["base"])
            self.assertEqual(git(fork_remote, "rev-parse", branch), revision)
            self.assertEqual(git(self.repo, "rev-parse", branch), revision)
            self.close_store()
            self.open_store()
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            self.cmd("config", auto_resolve_conflicts=False)
            self.cmd("merge-pr", repo="source", source_project=fork, number=2, revision=revision, **original_request)
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

    def test_refresh_uses_the_verified_original_when_its_remote_is_repointed(self):
        task = self.submit("Revision present only in a substitute repository")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        remotes, details, transport = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        substituted = self.root / "substituted.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(substituted))
        git(self.repo, "push", str(substituted), f"{revision}:refs/heads/stable")
        run = transport.side_effect

        def repoint_original_during_fetch(checkout, *args, environment=None, **options):
            git(self.repo, "remote", "set-url", "canonical", str(substituted))
            result = run(checkout, *args, environment=environment, **options)
            git(self.repo, "update-ref", "refs/remotes/canonical/stable", revision)
            return result

        def github(repository, endpoint="", *args, timeout=None, project=None):
            return "" if endpoint else json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            with patch("zavod.repositories.network_git", side_effect=repoint_original_during_fetch) as fetch:
                status = self.cmd("repository-status", repo="source")
            fetch.assert_called_once()
            self.assertEqual(status["project"], original)
            self.assertEqual([entry["id"] for entry in status["branches"]], [task["id"]])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            self.assertEqual(git(remotes["canonical"], "rev-parse", "stable"), task["base"])
            self.assertEqual(git(substituted, "rev-parse", "stable"), revision)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/fetch"), "")

    def test_refresh_fetches_missing_merge_history_from_the_submodule_origin(self):
        module = self.make_repo("module")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "dependency")
        git(self.repo, "commit", "-qm", "Add dependency")
        checkout = self.repo / "dependency"
        module_base = git(checkout, "rev-parse", "HEAD")

        task = self.submit("Advance the dependency in a reviewed change")
        git(module, "commit", "--allow-empty", "-qm", "Reviewed dependency")
        reviewed = git(module, "rev-parse", "HEAD")
        git(checkout, "fetch", "origin")
        git(self.repo, "checkout", "-q", task["branch"])
        git(self.repo, "update-index", "--cacheinfo", f"160000,{reviewed},dependency")
        git(self.repo, "commit", "-qm", "Use reviewed dependency")
        git(self.repo, "checkout", "-q", "main")
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]

        upstream = self.root / "upstream.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(upstream))
        git(self.repo, "push", str(upstream), "main")
        producer = self.root / "producer"
        git(self.repo, "clone", "-q", str(upstream), str(producer))
        git(module, "commit", "--allow-empty", "-qm", "Newer dependency")
        incoming = git(module, "rev-parse", "HEAD")
        git(producer, "update-index", "--cacheinfo", f"160000,{incoming},dependency")
        git(producer, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Use newer dependency")
        git(producer, "push", "origin", "main")

        project = "github.com/team/project"
        url = f"https://{project}.git"
        git(self.repo, "remote", "add", "origin", url)
        git(self.repo, "remote", "add", "origin.mirror", str(producer))
        git(self.repo, "config", "fetch.recurseSubmodules", "true")
        git(self.repo, "config", "protocol.file.allow", "always")
        self.assertIsNone(git(checkout, "rev-parse", "--verify", "--quiet", incoming + "^{commit}", absent_status=1))

        def transport(checkout, *args, environment=None, **options):
            self.assertEqual(transport_endpoint(environment), url)
            return local_transport(checkout, args, upstream, environment, **options)

        def github(endpoint="", *args, timeout=None, project=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="main", name="project", owner="team"))
            if "--method" in args and "POST" in args:
                self.assertEqual(endpoint, "/pulls")
                return "1"
            self.assertTrue(endpoint.startswith("/pulls"))
            return ""

        with patch("zavod.repositories.network_git", side_effect=transport), patch.object(Repository, "github", side_effect=github):
            status = self.cmd("repository-status", repo="source")
            self.assertEqual([entry["id"] for entry in status["branches"]], [task["id"]], status)
            self.assertEqual(status["conflicts"], [])
            self.assertEqual(git(checkout, "remote", "get-url", "origin"), str(module))
            self.assertEqual(git(checkout, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes"),
                             f"refs/remotes/origin/HEAD {incoming}\nrefs/remotes/origin/main {incoming}")

            # A detached submodule with one remote also relies on Git's implicit remote selection.
            git(checkout, "remote", "rename", "origin", "library")
            git(checkout, "checkout", "--detach", "-q")
            git(module, "commit", "--allow-empty", "-qm", "Dependency advances again")
            latest = git(module, "rev-parse", "HEAD")
            git(producer, "update-index", "--cacheinfo", f"160000,{latest},dependency")
            git(producer, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Use latest dependency")
            git(producer, "push", "origin", "main")
            self.assertIsNone(git(checkout, "rev-parse", "--verify", "--quiet", latest + "^{commit}", absent_status=1))
            result = self.cmd("create-pr", repo="source", project=project, base="main", task=task["id"], revision=revision)
            self.assertEqual(result, {"number": 1})
            self.assertEqual(git(checkout, "rev-parse", "refs/remotes/library/main"), latest)
        published = self.assert_squashed_pr(upstream, task["branch"], git(upstream, "rev-parse", "main"), revision)
        self.assertEqual(git(upstream, "rev-parse", f"{published}:dependency"), reviewed)
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), module_base)
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/fetch"), "")

    def test_upstream_conflict_review_keeps_both_prs_eligible_for_update(self):
        task = self.submit("Publish the same change to the fork and original")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        branch = task["branch"]
        upstream_head = "zavod-upstream/1/" + branch
        pulls = {}

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            if endpoint.startswith("/pulls?"):
                pull = pulls.get(project)
                if pull is None:
                    return ""
                head_revision = git(remotes["origin"], "rev-parse", pull["head"])
                return json.dumps({**pull, "revision": head_revision})
            if "state=closed" in args:
                return ""
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            head = branch if project == fork else upstream_head
            number = len(pulls) + 1
            pulls[project] = dict(number=number, head=head, base=details[project]["base"],
                                  source_id=2, base_id=details[project]["id"])
            return str(number)

        request = dict(repo="source", task=task["id"], revision=approved, source_project=fork)
        fork_request = dict(request, project=fork, base="fork-main")
        original_request = dict(request, project=original, base="stable")
        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.assertEqual(self.cmd("create-pr", **fork_request), {"number": 1})
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            self.assertEqual(self.cmd("create-pr", **original_request), {"number": 2})

            (self.repo / "feature").write_text("independent implementation\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Conflicting change on stable")
            git(self.repo, "push", str(remotes["canonical"]), "main:stable")
            self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=original)
            self.cmd("resolve-conflicts", **original_request)
            self.wait_idle()
            reviewed = self.store.task(task["id"])["revision"]
            self.assertEqual(git(self.repo, "rev-parse", reviewed + "^1"), approved)

            self.close_store()
            self.open_store()
            for destination, delivery, number, head, other_head in (
                    (fork, fork_request, 1, branch, upstream_head),
                    (original, original_request, 2, upstream_head, branch)):
                self.cmd("set-pr-target", repo="source", source_project=fork, project=destination)
                ready, = self.cmd("repository-status", repo="source")["branches"]
                self.assertEqual((ready["revision"], ready["pull"]), (reviewed, {"number": number, "revision": approved}))
                other_revision = git(remotes["origin"], "rev-parse", other_head)
                update = dict(delivery, revision=reviewed, number=number, pull_revision=approved)
                with self.assertRaises(Invalid):
                    self.cmd("update-pr", **dict(update, pull_revision=reviewed))
                self.assertEqual(git(remotes["origin"], "rev-parse", head), approved)
                if destination == fork:
                    with patch.object(self.store, "remember_pull", side_effect=sqlite3.OperationalError), \
                            self.assertRaises(sqlite3.OperationalError):
                        self.cmd("update-pr", **update)
                    self.close_store()
                    self.open_store()
                else:
                    self.assertEqual(self.cmd("update-pr", **update), {"number": number})
                self.assertEqual(git(remotes["origin"], "rev-parse", head), reviewed)
                self.assertEqual(git(remotes["origin"], "rev-parse", other_head), other_revision)
                self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
                git(remotes["origin"], "update-ref", f"refs/heads/{head}", approved)
                self.assertEqual(self.cmd("repository-status", repo="source")["branches"], [])
                with self.assertRaises(Invalid):
                    self.cmd("update-pr", **update)
                git(remotes["origin"], "update-ref", f"refs/heads/{head}", reviewed)

            (self.repo / "feature").write_text("a second conflicting implementation\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Second conflict on stable")
            git(self.repo, "push", str(remotes["canonical"]), "main:stable")
            self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=original)
            self.cmd("resolve-conflicts", **dict(original_request, revision=reviewed))
            self.service.start()
            self.wait_idle()
            latest = self.store.task(task["id"])["revision"]
            self.assertNotEqual(latest, reviewed)
            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            ready, = self.cmd("repository-status", repo="source")["branches"]
            self.assertEqual(ready["pull"], {"number": 1, "revision": reviewed})
            self.assertEqual(self.cmd("update-pr", **dict(fork_request, revision=latest, number=1, pull_revision=reviewed)),
                             {"number": 1})
            self.assertEqual(git(remotes["origin"], "rev-parse", branch), latest)
            self.assertEqual(git(remotes["origin"], "rev-parse", upstream_head), reviewed)

    def test_queued_original_conflict_retains_its_target_and_a_legacy_fork_pin(self):
        task = self.submit("Publish a change before upgrading")
        self.service.start()
        self.wait_idle()
        self.cmd("halt")
        approved = self.store.task(task["id"])["revision"]
        branch = task["branch"]
        remotes, details, _ = self.configure_fork_remotes()
        fork, original = "github.com/team/fork", "github.com/team/project"
        git(self.repo, "push", str(remotes["origin"]), branch)
        legacy = dict(project=fork, base="fork-main", number=7, revision=approved)
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET conflict_pull=? WHERE id=?", (json.dumps(legacy), task["id"]))
        pull = dict(number=7, base="fork-main", head=branch, source_id=2, base_id=2)

        upstream = self.root / "original-checkout"
        git(self.repo, "clone", "--no-local", "-q", str(remotes["canonical"]), str(upstream))
        (upstream / "feature").write_text("independent implementation\n")
        git(upstream, "add", "feature")
        git(upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Original conflict")
        target = git(upstream, "rev-parse", "HEAD")
        git(upstream, "push", "origin", "stable")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            project = (project or repository.project).casefold()
            if not endpoint:
                return json.dumps(details[project])
            if project == fork and endpoint.startswith("/pulls?"):
                return json.dumps({**pull, "revision": git(remotes["origin"], "rev-parse", branch)})
            return ""

        self.assertIsNone(git(self.repo, "cat-file", "-e", target, absent_status=1))
        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            request = dict(repo="source", source_project=fork, project=original, base="stable",
                           task=task["id"], revision=approved)
            with patch("zavod.service.git", side_effect=Invalid("Git could not pin the merge target")), self.assertRaises(Invalid):
                self.cmd("resolve-conflicts", **request)
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            job = self.cmd("resolve-conflicts", **request)
            self.assertEqual(job["merge_target"], target)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/fetch"), "")
            with self.store.db:
                orphan = self.service.merge_target_ref({"id": self.store.next_id("jobs")})
            foreign = "refs/zavod/merge-targets/another-instance/1"
            git(self.repo, "update-ref", orphan, target)
            git(self.repo, "update-ref", foreign, approved)
            self.close_store()
            git(self.repo, "prune", "--expire=now")
            self.assertEqual(git(self.repo, "rev-parse", "--verify", target + "^{commit}"), target)
            self.open_store()
            self.service.start()
            self.assertIsNone(git(self.repo, "show-ref", "--verify", "--quiet", orphan, absent_status=1))
            self.assertEqual(git(self.repo, "rev-parse", foreign), approved)
            self.assertEqual(git(self.repo, "rev-parse", self.service.merge_target_ref(job)), target)
            self.cmd("resume")
            self.wait_idle()
            reviewed = self.store.task(task["id"])
            self.assertEqual((reviewed["state"], reviewed["base"]), ("delivered", target))
            self.assertEqual(git(self.repo, "rev-parse", reviewed["revision"] + "^2"), target)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), foreign)

            self.cmd("set-pr-target", repo="source", source_project=fork, project=fork)
            ready, = self.cmd("repository-status", repo="source")["branches"]
            self.assertEqual(ready["pull"], {"number": 7, "revision": approved})
            self.assertEqual(self.cmd("update-pr", repo="source", project=fork, base="fork-main", task=task["id"],
                                      revision=reviewed["revision"], number=7, pull_revision=approved), {"number": 7})
            self.assertEqual(git(remotes["origin"], "rev-parse", branch), reviewed["revision"])
            # A completed turn can leave its ref behind if cleanup was interrupted.
            git(self.repo, "update-ref", self.service.merge_target_ref(job), target)
            self.cmd("delete", task=task["id"])
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/merge-targets"), foreign)

    def test_multiple_possible_forks_require_an_explicit_origin(self):
        remotes, details, transport = self.configure_fork_remotes("fork")
        fork, original = "github.com/team/fork", "github.com/team/project"
        git(self.repo, "remote", "add", "archive", "https://github.com/old/project.git")
        details["github.com/old/project"] = details[original]
        remotes["archive"] = remotes["canonical"]

        def github(repository, endpoint="", *args, timeout=None, project=None):
            return "" if endpoint else json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["upstream_project"]), (fork, original))
            self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=original)
            self.assertEqual([transport_endpoint(call.kwargs["environment"]) for call in transport.call_args_list],
                             ["https://github.com/Team/Project.git", "git@github.com:team/fork.git"])

            git(self.repo, "remote", "add", "second-fork", "git@github.com:someone/fork.git")
            details["github.com/someone/fork"] = {**details[fork], "id": 3, "owner": "someone"}
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["connection"], "multiple")
            self.assertIsNone(status["project"])
            self.assertNotIn("upstream_project", status)
            self.assertIn("destination_error", status)
            with self.assertRaises(Invalid):
                self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=original)
            git(self.repo, "remote", "rename", "fork", "origin")
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["upstream_project"]), (fork, original))

    def test_saved_original_survives_transfer_and_fails_closed_when_unavailable(self):
        _, details, transport = self.configure_fork_remotes()
        fork, original, transferred = "github.com/team/fork", "github.com/team/project", "github.com/new/project"
        fail = False

        def github(repository, endpoint="", *args, timeout=None, project=None):
            if fail:
                raise Invalid("GitHub unavailable")
            return "" if endpoint else json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            details[fork]["source"]["name"] = "new/project"
            details[original]["owner"] = "new"
            details[transferred] = details[original].copy()
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["project"], status["upstream_project"]), (transferred, transferred))
            self.assertEqual(status["base"], "stable")
            self.assertEqual(self.cmd("sync-fork", repo="source", source_project=fork, upstream_project=transferred),
                             {"base": "fork-main", "updated": False})

            (self.repo / "notes").write_text("unfinished")
            transport.reset_mock()
            fail = True
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["connection"], status["remote"], status["source_project"]),
                             ("network", "origin", fork))
            self.assertEqual(status["checkout_branch"], "main")
            self.assertTrue(status["dirty"])
            self.assertEqual(status["destination_error"], "GitHub unavailable")
            self.assertNotIn("can_reset_to_fork", status)
            self.assertIsNone(status["base"])
            self.assertIsNone(status["project"])
            self.assertEqual((status["branches"], status["pulls"]), ([], []))
            with self.assertRaises(Invalid):
                self.cmd("merge-pr", repo="source", project=transferred, source_project=fork, number=1, base="stable")
            transport.assert_not_called()

            fail = False
            details[original]["id"] = 3  # The old URL now points to a different repository.
            status = self.cmd("repository-status", repo="source")
            self.assertIn("destination_error", status)
            self.assertIsNone(status["project"])
            self.assertEqual(self.store.pr_target(str(self.repo)), (1, "github.com/2"))

            git(self.repo, "remote", "remove", "canonical")
            status = self.cmd("repository-status", repo="source")
            self.assertIn("destination_error", status)
            self.assertTrue(status["can_reset_to_fork"])
            self.assertIsNone(status["project"])
            with self.assertRaises(Invalid):
                self.cmd("set-pr-target", repo="source", source_project="github.com/other/fork", project=fork)
            self.assertEqual(self.store.pr_target(str(self.repo)), (1, "github.com/2"))
            self.assertEqual(self.cmd("set-pr-target", repo="source", source_project=fork, project=fork), {"project": fork})
            self.assertEqual(self.store.pr_target(str(self.repo)), (None, "github.com/2"))
            status = self.cmd("repository-status", repo="source")
            self.assertEqual(status["project"], fork)
            self.assertEqual(status["base"], "fork-main")
            self.assertNotIn("destination_error", status)

    def test_reset_recovers_the_named_fork_after_removing_the_original_remote(self):
        _, details, _ = self.configure_fork_remotes("fork")
        fork, original = "github.com/team/fork", "github.com/team/project"
        unrelated = "github.com/unrelated/project"
        git(self.repo, "remote", "add", "mirror", f"https://{unrelated}.git")
        details[unrelated] = dict(id=3, base="main", owner="unrelated")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            return "" if endpoint else json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            self.cmd("set-pr-target", repo="source", source_project=fork, project=original)
            git(self.repo, "remote", "remove", "canonical")
            status = self.cmd("repository-status", repo="source")
            self.assertIn("destination_error", status)
            self.assertTrue(status["can_reset_to_fork"])
            self.assertEqual((status["remote"], status["source_project"]), ("fork", fork))

            # Existing saved Original preferences may only contain the original's ID.
            with self.store.db:
                self.store.set_pr_target(str(self.repo), 1, None)
            status = self.cmd("repository-status", repo="source")
            self.assertTrue(status["can_reset_to_fork"])
            self.assertEqual(self.cmd("set-pr-target", repo="source", source_project=fork, project=fork), {"project": fork})
            self.close_store()
            self.open_store()
            self.assertEqual(self.store.pr_target(str(self.repo)), (None, "github.com/2"))
            status = self.cmd("repository-status", repo="source")
            self.assertEqual((status["remote"], status["project"], status["base"]), ("fork", fork, "fork-main"))
            self.assertNotIn("destination_error", status)

    def test_sync_fork_fast_forwards_only_the_remote_default_branch(self):
        remotes, details, transport = self.configure_fork_remotes("fork")
        git(self.repo, "config", "remote.fork.mirror", "true")
        fork, original = "github.com/team/fork", "github.com/team/project"
        request = dict(repo="source", source_project=fork, upstream_project=original)
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-qb", "local-upstream")
        git(self.repo, "commit", "--allow-empty", "-qm", "Upstream advances")
        tip = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", str(remotes["canonical"]), "HEAD:stable")
        git(self.repo, "checkout", "-qb", "personal", base)
        (self.repo / "notes").write_text("unfinished")
        git(self.repo, "push", str(remotes["fork"]), "HEAD:personal")
        self.assertEqual(git(remotes["fork"], "rev-parse", "fork-main"), base)

        def github(repository, endpoint="", *args, timeout=None, project=None):
            if endpoint.startswith("/pulls?"):
                return ""
            self.assertEqual(endpoint, "")
            return json.dumps(details[(project or repository.project).casefold()])

        with patch.object(Repository, "github", autospec=True, side_effect=github):
            git(self.repo, "remote", "set-url", "canonical", "https://github.com/unrelated/project.git")
            details["github.com/unrelated/project"] = dict(id=3, base="main", owner="unrelated")
            self.assertNotIn("upstream_project", self.cmd("repository-status", repo="source"))
            with self.assertRaises(Invalid):
                self.cmd("sync-fork", **request)
            self.assertEqual(transport.call_count, 0)
            git(self.repo, "remote", "set-url", "canonical", "https://github.com/team/project.git")

            substituted = self.root / "substituted.git"
            git(self.repo, "init", "--bare", "-q", "-b", "stable", str(substituted))
            alternate_tip = git(self.repo, "commit-tree", base + "^{tree}", "-p", base, "-m", "Unrelated upstream")
            git(self.repo, "push", str(substituted), f"{alternate_tip}:refs/heads/stable",
                f"{base}:refs/heads/fork-main")
            fetch_rewrite = f"url.{substituted}.insteadOf"
            push_rewrite = f"url.{substituted}.pushInsteadOf"
            git(self.repo, "config", fetch_rewrite, str(remotes["canonical"]))
            git(self.repo, "config", push_rewrite, str(remotes["fork"]))
            run = transport.side_effect
            repointed = False

            def change_urls_during_sync(checkout, *args, environment=None, **options):
                nonlocal repointed
                if "fetch" in args and not repointed:
                    git(self.repo, "remote", "set-url", "canonical", str(substituted))
                    repointed = True
                if "push" in args:
                    git(self.repo, "remote", "set-url", "--push", "fork", str(substituted))
                return run(checkout, *args, environment=environment, **options)

            git(self.repo, "config", "push.recurseSubmodules", "only")
            with patch("zavod.repositories.network_git", side_effect=change_urls_during_sync):
                self.assertEqual(self.cmd("sync-fork", **request), {"base": "fork-main", "updated": True})
            git(self.repo, "config", "--unset", "push.recurseSubmodules")
            git(self.repo, "remote", "set-url", "canonical", "https://github.com/team/project.git")
            git(self.repo, "config", "--unset", "remote.fork.pushurl")
            git(self.repo, "config", "--unset", fetch_rewrite)
            git(self.repo, "config", "--unset", push_rewrite)
            self.assertEqual(git(remotes["fork"], "rev-parse", "fork-main"), tip)
            self.assertEqual(git(substituted, "rev-parse", "fork-main"), base)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/fetch"), "")
            self.assertEqual(git(remotes["fork"], "rev-parse", "personal"), base)
            self.assertEqual(git(remotes["fork"], "for-each-ref", "--format=%(refname)"),
                             "refs/heads/fork-main\nrefs/heads/personal")
            self.assertEqual(git(self.repo, "rev-parse", "main"), base)
            self.assertEqual(git(self.repo, "branch", "--show-current"), "personal")
            self.assertEqual((self.repo / "notes").read_text(), "unfinished")
            self.assertEqual(self.cmd("sync-fork", **request), {"base": "fork-main", "updated": False})

            git(self.repo, "commit", "--allow-empty", "-qm", "Fork-only commit")
            fork_tip = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "push", "--force", str(remotes["fork"]), "HEAD:fork-main")
            with self.assertRaises(Invalid):
                self.cmd("sync-fork", **request)
            self.assertEqual(git(remotes["fork"], "rev-parse", "fork-main"), fork_tip)
            self.assertEqual(git(remotes["canonical"], "rev-parse", "stable"), tip)

            git(remotes["fork"], "update-ref", "refs/heads/fork-main", base)
            def advance_fork_before_push(checkout, *args, environment=None, **options):
                if "push" in args:
                    git(remotes["fork"], "update-ref", "refs/heads/fork-main", fork_tip)
                return run(checkout, *args, environment=environment, **options)

            with patch("zavod.repositories.network_git", side_effect=advance_fork_before_push), self.assertRaises(Invalid):
                self.cmd("sync-fork", **request)
            self.assertEqual(git(remotes["fork"], "rev-parse", "fork-main"), fork_tip)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/zavod/fetch"), "")

    def test_sync_fork_checks_submodule_commits_without_publishing_them(self):
        module = self.make_repo("module")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "dependency")
        git(self.repo, "commit", "-qm", "Add dependency")
        remotes, details, _ = self.configure_fork_remotes()
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-ref", "refs/remotes/origin/fork-main", base)
        checkout = self.repo / "dependency"
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "Unpublished dependency")
        git(self.repo, "add", "dependency")
        git(self.repo, "commit", "-qm", "Use the new dependency")
        tip = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "--no-recurse-submodules", str(remotes["canonical"]), "main:stable")
        git(self.repo, "config", "push.recurseSubmodules", "only")

        def github(repository, endpoint="", *args, timeout=None, project=None):
            self.assertEqual(endpoint, "")
            return json.dumps(details[(project or repository.project).casefold()])

        request = dict(repo="source", source_project="github.com/team/fork", upstream_project="github.com/team/project")
        with patch("zavod.repositories.git", side_effect=git_with_legacy_push_url), \
                patch.object(Repository, "github", autospec=True, side_effect=github):
            with self.assertRaisesRegex(Invalid, "submodule"):
                self.cmd("sync-fork", **request)
            self.assertEqual(git(remotes["origin"], "rev-parse", "fork-main"), base)
            self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/remotes"),
                             "refs/remotes/origin/fork-main")
            self.assertEqual(git(module, "for-each-ref", "--format=%(refname)", "refs/heads"), "refs/heads/main")
            git(checkout, "push", "origin", "HEAD:published")
            self.assertEqual(self.cmd("sync-fork", **request), {"base": "fork-main", "updated": True})
            self.assertEqual(git(remotes["origin"], "rev-parse", "fork-main"), tip)

    def test_create_pr_checks_submodules_against_the_fetched_base_with_stale_tracking(self):
        module = self.make_repo("module")
        stale = git(self.repo, "rev-parse", "main")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "dependency")
        checkout = self.repo / "dependency"
        current = git(checkout, "rev-parse", "HEAD")
        obsolete = git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                       "commit-tree", "HEAD^{tree}", "-m", "Obsolete dependency")
        git(checkout, "update-ref", "refs/heads/obsolete", obsolete)
        git(self.repo, "update-index", "--cacheinfo", f"160000,{obsolete},dependency")
        git(self.repo, "commit", "-qm", "Use obsolete dependency")
        git(self.repo, "add", "dependency")
        git(self.repo, "commit", "-qm", "Replace obsolete dependency")
        base = git(self.repo, "rev-parse", "main")
        task = self.submit("Publish a change that leaves the dependency untouched")
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "Unpublished dependency")
        git(self.repo, "add", "dependency")
        git(self.repo, "commit", "-qm", "Use the unpublished dependency")
        unpublished = self.submit("Publish a change with a new dependency")
        git(self.repo, "reset", "--mixed", base)
        git(checkout, "checkout", "-q", current)
        self.service.start()
        self.wait_idle()
        revision = self.store.task(task["id"])["revision"]
        self.assertEqual(git(self.repo, "rev-parse", f"{revision}:dependency"), current)
        self.assertEqual(git(checkout, "rev-list", obsolete, "--not", "--remotes"), obsolete)

        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(remote))
        git(self.repo, "push", str(remote), "main")
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "fetch", "--no-recurse-submodules", "origin")
        tracking_refs = set(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines())
        git(self.repo, "config", "push.recurseSubmodules", "check")
        ref = f"refs/heads/{task['branch']}"
        git(self.repo, "push", "--dry-run", "origin", f"{revision}:{ref}")
        git(self.repo, "update-ref", "refs/remotes/origin/main", stale)
        project = "github.com/team/project"
        url = f"https://{project}.git"
        git(self.repo, "remote", "set-url", "origin", url)
        module_refs = git(module, "for-each-ref", "--format=%(refname) %(objectname)")
        substitute = self.root / "substitute.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(substitute))

        def transport(checkout, *args, environment=None, **options):
            self.assertEqual(transport_endpoint(environment), url)
            if "push" in args:
                git(checkout, "remote", "set-url", "--push", "origin", str(substitute))
            return local_transport(checkout, args, remote, environment, **options)

        def github(endpoint="", *args, timeout=None, project=None):
            if not endpoint:
                return json.dumps(dict(id=1, base="main", name="project", owner="team"))
            return "1" if "POST" in args else ""

        with patch("zavod.repositories.network_git", side_effect=transport), \
                patch.object(Repository, "github", side_effect=github):
            self.assertEqual(self.cmd("create-pr", repo="source", task=task["id"], project=project,
                                      base="main", revision=revision), {"number": 1})
            self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/main"), stale)
            git(self.repo, "remote", "set-url", "--push", "origin", url)
            git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
            unpublished_revision = self.store.task(unpublished["id"])["revision"]
            with self.assertRaisesRegex(Invalid, "submodule"):
                self.cmd("create-pr", repo="source", task=unpublished["id"], project=project,
                         base="main", revision=unpublished_revision)
            self.assertIsNone(git(remote, "rev-parse", "--verify", "--quiet",
                                  f"refs/heads/{unpublished['branch']}", absent_status=1))

        self.assertEqual(git(remote, "rev-parse", ref), revision)
        self.assertEqual(git(remote, "rev-parse", "main"), base)
        self.assertEqual(git(substitute, "for-each-ref", "--format=%(refname)"), "")
        self.assertEqual(git(module, "for-each-ref", "--format=%(refname) %(objectname)"), module_refs)
        self.assertEqual(set(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines()),
                         tracking_refs - {"refs/remotes/origin/main", "refs/remotes/origin/HEAD"}
                         | {f"refs/remotes/origin/{task['branch']}"})

    def test_stalled_temporary_ref_cleanup_preserves_the_operation_result(self):
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "main", str(remote))
        git(self.repo, "push", str(remote), "main")
        git(self.repo, "remote", "add", "origin", str(remote))
        tip = git(self.repo, "rev-parse", "main")
        hook = self.repo / git(self.repo, "rev-parse", "--git-path", "hooks/reference-transaction")
        hook.write_text(
            "#!/bin/sh\n"
            '[ "$1" = prepared ] || exit 0\n'
            "while read -r old new ref; do\n"
            '  case "$new" in *[!0]*) continue;; esac\n'
            '  case "$ref" in\n'
            "    refs/zavod/fetch/*|refs/remotes/zavod-verified-*/*) exec sleep 15;;\n"
            "  esac\n"
            "done\n")
        hook.chmod(0o700)

        alias = VERIFIED_REMOTE_PREFIX + "1" * 32
        pending = MergePending("Retry publication", retry_at=42)
        with patch("zavod.repositories.TEMPORARY_REF_TIMEOUT", 1), self.assertLogs("zavod.repositories") as logs:
            with Repository(self.repo).fetch_tip("origin", str(remote), "main") as fetched:
                self.assertEqual(fetched, tip)
            with self.assertRaises(MergePending) as error, submodule_check_refs(
                    self.repo, "origin", alias, (tip,)):
                raise pending
        self.assertIs(error.exception, pending)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all("Git timed out" in message for message in logs.output), logs.output)
        hook.unlink()

        def temporary_refs():
            return set(git(self.repo, "for-each-ref", "--format=%(refname)", VERIFIED_FETCH_REF_PREFIX,
                           f"refs/remotes/{VERIFIED_REMOTE_PREFIX}*/*").splitlines())

        abandoned = temporary_refs()
        self.assertIn(f"refs/remotes/{alias}/{tip}", abandoned)
        self.assertEqual(len(abandoned), 2)
        unrelated = f"refs/remotes/{alias}/main"
        git(self.repo, "update-ref", unrelated, tip)
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "--detach", str(linked), tip)
        with Repository(linked).fetch_tip("origin", str(remote), "main") as fetched:
            self.assertEqual(fetched, tip)
            active = temporary_refs()
            self.assertEqual(len(active - abandoned - {unrelated}), 1)
            self.service.start()
            self.assertEqual(temporary_refs(), active)

        self.close_store()
        self.open_store()
        self.service.start()
        self.assertEqual(temporary_refs(), {unrelated})

    def test_auto_merge_defers_discovery_timeouts_with_and_without_a_saved_fork(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/alice/project.git")
        git(self.repo, "remote", "add", "upstream", "https://github.com/team/project.git")
        for upstream, fork in ((None, None), (None, "github.com/30"), (31, "github.com/30")):
            with self.subTest(upstream=upstream, fork=fork):
                repository = Repository(self.repo)
                failures = [GitHubTimeout("Origin timed out"), GitHubTimeout("Upstream timed out")]
                with (patch.object(repository, "github", side_effect=failures),
                      self.assertRaises(MergePending) as pending, retry_github_reads()):
                    repository.configure_destination(upstream, fork)
                self.assertEqual(pending.exception.__cause__.read_errors, tuple(failures))
                self.assertIsNone(pending.exception.retry_at)

        repository = Repository(self.repo)
        with (patch.object(repository, "github", side_effect=GitHubError("Not found", status=404)),
              self.assertRaises(Invalid) as rejected, retry_github_reads()):
            repository.configure_destination(None, None)
        self.assertNotIsInstance(rejected.exception, MergePending)

    def test_auto_merge_original_recovers_after_a_lost_merge_response(self):
        self.check_auto_merge_original(change_destination=False)

    def test_auto_merge_original_retry_does_not_follow_a_changed_preference(self):
        self.check_auto_merge_original(change_destination=True)

    def test_auto_merge_original_defers_rate_limited_discovery_after_a_lost_merge_response(self):
        self.check_auto_merge_original(change_destination=False, rate_limit_discovery=True)

    def test_auto_merge_reconciles_a_landed_merge_when_a_secondary_remote_fails(self):
        self.check_auto_merge_secondary_remote_failure(merge_lands=True)

    def test_auto_merge_still_requires_confirmation_for_an_open_pr_when_a_secondary_remote_fails(self):
        self.check_auto_merge_secondary_remote_failure(merge_lands=False)

    def check_auto_merge_secondary_remote_failure(self, *, merge_lands):
        draft = self.cmd("draft", title="Merge into the verified origin", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        project = "github.com/team/project"
        secondary = "github.com/team/secondary"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", f"https://{project}.git")
        git(self.repo, "remote", "add", "secondary", f"https://{secondary}.git")
        details = dict(id=1, name="project", owner="team", base="stable", squash=True)
        pull = dict(number=8, state="open", base="stable", head=task["branch"], source_id=1, base_id=1,
                    draft=False, mergeable=True, commits=1, merged=False)
        writes = []
        retry_reads = []
        secondary_unavailable = False

        def github(repository, endpoint="", *args, project=None, timeout=None):
            requested = project or repository.project
            if requested == secondary:
                self.assertEqual(endpoint, "")
                if secondary_unavailable:
                    retry_reads.append("secondary")
                    raise GitHubError("The secondary remote is unavailable", status=404)
                return json.dumps(dict(id=2, name="secondary", owner="team", base="stable"))
            self.assertEqual(requested, "github.com/team/project")
            if not endpoint:
                return json.dumps(details)
            if endpoint == "/pulls" and "POST" in args:
                writes.append("create")
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                return "8"
            if endpoint == "/pulls/8":
                if secondary_unavailable:
                    retry_reads.append("pinned PR")
                return json.dumps(pull)
            if endpoint == "/pulls/8/merge":
                writes.append("merge")
                self.assertIn("merge_method=squash", args)
                if merge_lands:
                    git(self.repo, "merge", "--squash", pull["revision"])
                    git(self.repo, "commit", "-qm", "Squash from GitHub")
                    git(self.repo, "push", str(remote), "main:stable")
                    pull.update(merged=True, state="closed", merge_revision=git(remote, "rev-parse", "stable"))
                raise GitHubTimeout("Connection closed before the merge response")
            self.assertIn(endpoint, ("/pulls", "/pulls?state=open&per_page=100",
                                     "/rules/branches/stable?per_page=100"))
            self.assertFalse(secondary_unavailable, "The retry should read the pinned PR directly")
            return ""

        def deferred():
            return self.store.rows("SELECT * FROM jobs WHERE stage='auto_merge' AND status='queued' AND retry_at>0")

        now = time()
        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)) as transport,
              patch.object(Repository, "github", autospec=True, side_effect=github)):
            self.service.start()
            self.wait(deferred)
            first, = deferred()
            self.assertEqual(json.loads(first["auto_merge_destination"]),
                             dict(project=project, repository_id=1, base="stable", number=8, head=task["branch"],
                                  source_id=1, single_commit=True))
            self.assertEqual(writes, ["create", "merge"])
            transport.reset_mock()
            with self.service.changed:
                secondary_unavailable = True
                now = first["retry_at"]
                self.service.notify()
            self.wait_idle()
            transport.assert_not_called()

        self.assertEqual(writes, ["create", "merge"])
        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual(turn["attempts"], 2)
        if merge_lands:
            self.assertEqual((detail["state"], turn["status"], turn["outcome"]), ("merged", "done", "merged"))
            self.assertEqual(git(remote, "rev-parse", "stable"), pull["merge_revision"])
            self.assertIsNone(git(remote, "merge-base", "--is-ancestor", detail["revision"], "stable", absent_status=1))
        else:
            self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
            self.assertIn("Confirm the verified origin", turn["error"])
            self.assertEqual(git(remote, "rev-parse", "stable"), task["base"])
        self.assertEqual(retry_reads, ["secondary", "pinned PR"])

    def check_auto_merge_original(self, *, change_destination, rate_limit_discovery=False):
        draft = self.cmd("draft", title="Merge into the original", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        fork, original = "github.com/alice/project", "github.com/team/project"
        remotes = {fork: self.root / "fork.git", original: self.root / "original.git"}
        urls = {f"https://{project}.git": remote for project, remote in remotes.items()}
        for name, project in (("origin", fork), ("upstream", original)):
            remote = remotes[project]
            git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
            git(self.repo, "push", str(remote), "main:stable")
            git(self.repo, "remote", "add", name, f"https://{project}.git")
        details = {
            fork: dict(id=30, owner="alice", name="project", base="stable", source=dict(id=31, name="team/project")),
            original: dict(id=31, owner="team", name="project", base="stable"),
        }
        head = f"zavod-upstream/31/{task['branch']}"
        writes = []
        pull = {}
        discovery_limited = False
        retry_after = 120

        def transport(checkout, *args, environment=None, **options):
            return local_transport(checkout, args, urls[transport_endpoint(environment)], environment, **options)

        def github(repository, endpoint="", *args, project=None, timeout=None):
            nonlocal discovery_limited
            project = project or repository.project
            if not endpoint:
                if discovery_limited and project == original:
                    discovery_limited = False
                    raise GitHubError("Rate limit during original discovery", status=429,
                                      headers={"retry-after": str(retry_after)})
                return json.dumps({**details[project], "squash": True})
            if endpoint.startswith("/pulls?") or (endpoint == "/pulls" and "state=closed" in args):
                return ""
            self.assertEqual(project, original)
            if endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint == "/pulls" and "POST" in args:
                writes.append("create")
                self.assertIn(f"head=alice:{head}", args)
                revision = git(remotes[fork], "rev-parse", head)
                pull.update(number=8, state="open", base="stable", head=head, revision=revision,
                            source_id=30, base_id=31, draft=False, mergeable=True, commits=1, merged=False)
                return "8"
            if endpoint == "/pulls/8":
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            writes.append("merge")
            if change_destination:
                raise GitHubError("Waiting for checks", status=405)
            git(self.repo, "merge", "--squash", pull["revision"])
            git(self.repo, "commit", "-qm", "Squash from GitHub")
            git(self.repo, "push", str(remotes[original]), "main:stable")
            pull.update(merged=True, state="closed", merge_revision=git(self.repo, "rev-parse", "HEAD"))
            raise GitHubTimeout("Connection closed after the merge")

        def deferred():
            return self.store.rows("""SELECT retry_at, attempts, auto_merge_destination FROM jobs
                                      WHERE stage='auto_merge' AND status='queued' AND retry_at>0""")

        now = time()
        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=transport) as git_transport,
              patch.object(Repository, "github", autospec=True, side_effect=github)):
            self.cmd("set-pr-target", repo="source", project=original, source_project=fork)
            self.service.start()
            self.wait(deferred)
            self.assertEqual(writes, ["create", "merge"])
            if change_destination:
                self.cmd("set-pr-target", repo="source", project=fork, source_project=fork)
            if rate_limit_discovery:
                first, = deferred()
                self.assertEqual(json.loads(first["auto_merge_destination"]),
                                 dict(project=original, repository_id=31, publishing_id=30, base="stable",
                                      number=8, head=head, source_id=30, single_commit=True))
                git_transport.reset_mock()
                with self.service.changed:
                    discovery_limited = True
                    now = first["retry_at"]
                    self.service.notify()
                self.wait(lambda: any(job["retry_at"] > now for job in deferred())
                          or self.store.rows("SELECT 1 FROM jobs WHERE stage='auto_merge' AND status='failed'"))
                self.assertEqual(deferred(), [{**first, "retry_at": now + retry_after, "attempts": 2}])
                self.assertEqual(writes, ["create", "merge"])
                git_transport.assert_not_called()
            with self.service.changed:
                now = deferred()[0]["retry_at"]
                self.service.notify()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        self.assertEqual(writes, ["create", "merge"])
        self.assertEqual(git(remotes[fork], "rev-parse", head), detail["revision"])
        self.assertEqual(git(remotes[fork], "rev-parse", "stable"), task["base"])
        self.assertIsNone(git(remotes[fork], "rev-parse", "--verify", task["branch"], absent_status=128))
        self.assertIsNone(git(remotes[original], "rev-parse", "--verify", head, absent_status=128))
        if change_destination:
            self.assertEqual(detail["state"], "delivered")
            self.assertIn("repository ID changed", detail["turns"][-1]["error"])
            self.assertEqual(git(remotes[original], "rev-parse", "stable"), task["base"])
        else:
            self.assertEqual((detail["state"], detail["turns"][-1]["outcome"]), ("merged", "merged"))
            if rate_limit_discovery:
                self.assertEqual(detail["turns"][-1]["attempts"], 3)
            self.assertEqual(git(remotes[original], "rev-parse", "stable"), pull["merge_revision"])

    def test_created_pr_waits_for_github_auto_merge_and_reconciles_the_merge(self):
        self.check_created_pr_auto_merge(manual=False)

    def test_created_pr_enables_github_auto_merge_after_a_lost_creation_response(self):
        self.check_created_pr_auto_merge(manual=False, timeout_at="creation")

    def test_github_auto_merge_between_poll_reads_schedules_conflicts(self):
        self.check_created_pr_auto_merge(manual=False, merge_during_poll=True)

    def test_created_pr_retries_github_auto_merge_after_a_rules_timeout(self):
        self.check_created_pr_auto_merge(manual=False, timeout_at="rules")

    def test_created_pr_retries_rate_limited_auto_merge_on_the_same_head(self):
        self.check_created_pr_auto_merge(manual=False, rate_limit_status=403)

    def test_created_pr_retries_graphql_rate_limit_after_quota_reset(self):
        self.check_created_pr_auto_merge(manual=False, rate_limit_status=200)

    def test_manual_pr_defers_queued_auto_merge_until_retry_after(self):
        self.check_created_pr_auto_merge(manual=True, rate_limit_status=403)

    def test_manual_pr_defers_claimed_auto_merge_until_retry_after(self):
        self.check_created_pr_auto_merge(manual=True, rate_limit_status=403, claim_before_creation=True)

    def test_manual_pr_retries_auto_merge_after_rate_limited_rules_lookup(self):
        self.check_created_pr_auto_merge(manual=True, rate_limit_status=429, claim_before_creation=True)

    def test_manual_pr_preserves_rules_timeout_for_claimed_auto_merge(self):
        self.check_created_pr_auto_merge(manual=True, timeout_at="rules", claim_before_creation=True)

    def test_manual_pr_rejects_a_replaced_head_after_rate_limited_rules_lookup(self):
        self.check_created_pr_auto_merge(manual=True, rate_limit_status=429, replace_head=True)

    def test_manual_pr_recovers_auto_merge_after_lost_creation_response_on_reserved_ref(self):
        self.check_created_pr_auto_merge(manual=True, timeout_at="creation")

    def test_manual_pr_clears_creation_intent_after_rejection(self):
        self.check_created_pr_auto_merge(manual=True, reject_creation=True)

    def test_manual_pr_rejects_a_replaced_head_after_rate_limit(self):
        self.check_created_pr_auto_merge(manual=True, rate_limit_status=403, replace_head=True)

    def test_created_pr_does_not_repeat_an_unconfirmed_auto_merge_mutation(self):
        self.check_created_pr_auto_merge(manual=False, timeout_at="mutation")

    def test_manual_pr_does_not_repeat_an_unconfirmed_auto_merge_mutation(self):
        self.check_created_pr_auto_merge(manual=True, timeout_at="mutation")

    def test_manual_squash_keeps_target_validation_in_zavod(self):
        self.check_created_pr_auto_merge(manual=True, squash=True)

    def test_manual_pr_auto_merge_schedules_conflicts_after_overview_records_the_merge(self):
        self.check_created_pr_auto_merge(manual=True, refresh_overview=True)

    def test_manual_pr_keeps_the_publication_when_the_head_changes_during_enablement(self):
        self.check_created_pr_auto_merge(manual=True, replace_head=True)

    def test_auto_merge_does_not_retry_against_a_replaced_head(self):
        self.check_created_pr_auto_merge(manual=False, replace_head=True)

    def test_auto_merge_warns_and_rechecks_when_github_enables_it_on_a_changed_base(self):
        self.check_created_pr_auto_merge(manual=False, retarget=True)

    def check_created_pr_auto_merge(self, *, manual, replace_head=False, timeout_at=None, squash=False,
                                    merge_during_poll=False, refresh_overview=False, rate_limit_status=None,
                                    claim_before_creation=False, reject_creation=False, retarget=False):
        if merge_during_poll or refresh_overview:
            other = self.cmd("draft", title="cycle", experiments=False)
            self.cmd("submit", task=other["id"])
        draft = self.cmd("draft", title="cycle" if squash else "Publish feature", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        if manual and timeout_at == "creation":
            git(self.repo, "push", str(remote), f"main:refs/heads/{task['branch']}")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=8, node_id="PR_fixture", head=task["branch"], base="stable", base_revision=task["base"],
                    draft=False, state="open", mergeable=None, commits=1, source_id=1, base_id=1, merged=False)
        now = int(time())
        if rate_limit_status == 200:
            github_api = Repository(self.repo).github_api
        defer_listing = manual
        rules_limited = rate_limit_status == 429
        defer_rules = timeout_at == "rules" or rules_limited

        def land_pull():
            git(self.repo, "merge", "--no-ff", "-m", "GitHub auto-merge", pull["revision"])
            git(self.repo, "push", str(remote), "main:stable")
            pull.update(merged=True, state="closed", merge_revision=git(self.repo, "rev-parse", "HEAD"))

        def move_head():
            git(remote, "update-ref", f"refs/heads/{task['branch']}", task["base"], pull["revision"])
            pull["revision"] = task["base"]

        def github(endpoint="", *args, timeout=None):
            nonlocal defer_listing, defer_rules
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, allow_auto_merge=True, squash=True, merge=True))
            if endpoint.startswith("/pulls?"):
                if defer_listing:
                    defer_listing = False
                    raise GitHubTimeout("Let the manual creation run first")
                return json.dumps(pull) if "revision" in pull and not pull["merged"] else ""
            if "state=closed" in args:
                return ""
            if endpoint.startswith("/rules/"):
                if defer_rules:
                    defer_rules = False
                    if rules_limited:
                        raise GitHubError("Rules rate limit", status=429, headers={"retry-after": "120"})
                    raise GitHubTimeout("Rules temporarily unavailable")
                if merge_during_poll and pull.get("auto_merge"):
                    land_pull()
                return json.dumps(dict(type="pull_request", parameters=dict(allowed_merge_methods=["merge"])))
            if endpoint == "/pulls/8":
                if pull["merged"]:
                    self.assertIn("merged", args[args.index("--jq") + 1])
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            self.assertNotIn("revision", pull)
            pull["head"] = next(arg.removeprefix("head=") for arg in args if arg.startswith("head="))
            pull["revision"] = git(remote, "rev-parse", pull["head"])
            if reject_creation:
                self.assertIn("--include", args)
                raise GitHubError("PR already exists", status=422)
            if timeout_at == "creation":
                raise GitHubTimeout("Lost the creation response")
            return "8"

        def graphql(resource, *args):
            self.assertEqual(resource, "graphql")
            query = next(arg for arg in args if arg.startswith("query="))
            self.assertIn("enablePullRequestAutoMerge", query)
            self.assertIn("expectedHeadOid: $head", query)
            self.assertIn("id=PR_fixture", args)
            self.assertIn("method=MERGE", args)
            self.assertIn(f"head={pull['revision']}", args)
            if rate_limit_status in (200, 403) and mutation.call_count == 1:
                self.assertIn("--include", args)
                if rate_limit_status == 200:
                    response = subprocess.CompletedProcess(
                        [], 1, stdout=f"HTTP/2 200 OK\r\nX-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: {now + 120}\r\n\r\n"
                                      '{"data":null,"errors":[{"type":"RATE_LIMITED","message":"Rate limit"}]}',
                        stderr="gh: Rate limit")
                    with patch("zavod.repositories.subprocess.run", return_value=response):
                        return github_api(resource, *args)
                raise GitHubError("Rate limit", status=403, headers={"retry-after": "120"})
            if timeout_at == "mutation":
                raise GitHubTimeout("Lost the mutation response")
            if replace_head:
                move_head()
                raise GitHubError("Head no longer matches")
            if retarget:
                pull["base"] = "SENTINEL-other-base"
            pull.update(mergeable=True, auto_merge={"merge_method": "merge"})
            return json.dumps(dict(id=pull["node_id"], baseRefName=pull["base"], headRefOid=pull["revision"],
                                   autoMergeRequest=dict(mergeMethod="MERGE")))

        def retry():
            nonlocal now
            with self.service.changed:
                now = self.store.next_retry_at()
                self.service.notify()

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github) as provider,
              patch.object(Repository, "github_api", side_effect=graphql) as mutation):
            self.service.start()
            self.wait(self.store.next_retry_at)
            if merge_during_poll or refresh_overview:
                self.wait(lambda: self.store.task(other["id"])["state"] == "delivered")
            approved = self.store.task(task["id"])["revision"]
            if refresh_overview or claim_before_creation:
                # Claim before manual creation, then let the manual commands take the checkout lock first.
                self.wait(lambda: not self.service.active)
                with self.service.changed, self.store.db:
                    now = self.store.next_retry_at()
                    claimed = self.store.claim(1)
                    self.assertIsNone(claimed["auto_merge_destination"])
            if manual and (timeout_at == "creation" or reject_creation):
                with self.assertRaises(GitHubError if reject_creation else GitHubTimeout):
                    self.cmd("create-pr", repo="source", project="github.com/team/project", base="stable",
                             task=task["id"], revision=approved)
                mutation.assert_not_called()
                if reject_creation:
                    # The matching PR belongs to a competing creator.
                    retry()
                    self.wait(lambda: (self.store.next_retry_at() or 0) > now)
                    mutation.assert_not_called()
                    return
                self.assertNotEqual(pull["head"], task["branch"])
            elif manual:
                result = self.cmd("create-pr", repo="source", project="github.com/team/project", base="stable",
                                  task=task["id"], revision=approved)
                self.assertEqual(result["number"], 8)
                if replace_head or squash or rate_limit_status or timeout_at:
                    self.assertIn("warning", result)
                    self.assertNotIn("auto_merge", result)
                else:
                    self.assertTrue(result["auto_merge"])
            if claim_before_creation:
                reads = provider.call_count
                control = Control()
                with self.service.changed:
                    saved = self.store.job(claimed["id"])
                    config = self.store.config()
                    self.service.active[claimed["id"]] = (claimed, control)
                self.service.work(claimed, control, config)
                self.assertEqual(provider.call_count, reads)
                listed, = self.cmd("list")
                self.assertEqual(listed["deferred_auto_merge"],
                                 {"retry_at": saved["retry_at"], "reason": saved["error"]})
                if timeout_at == "rules":
                    self.assertIn("Rules temporarily unavailable", saved["error"])
            if rate_limit_status:
                self.assertEqual(self.store.next_retry_at(), now + 120)
                listed, = self.cmd("list")
                self.assertEqual(listed["deferred_auto_merge"]["retry_at"], now + 120)
                self.assertIn("rate limit", listed["deferred_auto_merge"]["reason"].lower())
                if rules_limited:
                    mutation.assert_not_called()
                else:
                    mutation.assert_called_once()
                    self.assertIn(f"head={approved}", mutation.call_args.args)
            if timeout_at in ("creation", "rules"):
                mutation.assert_not_called()
            retry_enablement = rate_limit_status and not replace_head
            if retry_enablement or timeout_at in ("creation", "rules"):
                self.assertEqual(pull["revision"], approved)
                retry()
                self.wait(lambda: (self.store.next_retry_at() or 0) > now)
            delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
            pin, = delivery["pull_pins"]
            self.assertEqual(pin["number"], 8)
            self.assertEqual(delivery["pr_commits"][pin["revision"]], approved)
            if squash:
                self.assertNotEqual(pin["revision"], approved)
                mutation.assert_not_called()
                return
            expected_mutations = 2 if retry_enablement else 1
            if rules_limited:
                expected_mutations -= 1
            self.assertEqual(mutation.call_count, expected_mutations)
            self.assertEqual(pin["revision"], approved)
            if expected_mutations:
                self.assertIn(f"head={approved}", mutation.call_args.args)
            if retarget:
                pending = self.cmd("show", task=task["id"])["turns"][-1]
                self.assertEqual(pending["status"], "queued")
                self.assertEqual(pin["base"], "stable")
                self.assertIn("PR #8", pending["error"])
                self.assertIn("Auto-merge may already be active", pending["error"])
                self.assertIn("Check the PR on GitHub before retrying", pending["error"])
                self.assertNotIn("SENTINEL", pending["error"])
            if manual and not refresh_overview and not rate_limit_status and not timeout_at:
                return
            if refresh_overview:
                land_pull()
                self.cmd("repository-status", repo="source")
                self.assertEqual(self.store.task(task["id"])["state"], "merged")
                self.service.auto_merge(claimed, Control())
            else:
                if rate_limit_status and replace_head:
                    move_head()
                retry()
                if replace_head or retarget:
                    self.wait_idle()
                    detail = self.cmd("show", task=task["id"])
                    self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "failed"))
                    if retarget:
                        self.assertEqual(provider.call_args.args[0], "/pulls/8")
                        self.assertIn("PR #8 changed", detail["turns"][-1]["error"])
                    delivery = self.store.delivered_task(task["id"], str(self.repo), approved)
                    self.assertEqual(delivery["pull_pins"], [pin])
                    self.assertFalse(any("PUT" in call.args for call in provider.call_args_list))
                    self.assertEqual(mutation.call_count, expected_mutations)
                    return
                self.wait(lambda: (self.store.next_retry_at() or 0) > now)
                self.assertEqual(self.store.task(task["id"])["state"], "delivered")
                if not merge_during_poll:
                    land_pull()
                retry()
            self.wait_idle()
            self.assertFalse(any("PUT" in call.args for call in provider.call_args_list))
            self.assertEqual(mutation.call_count, expected_mutations)
            landed = self.cmd("show", task=task["id"])
            self.assertEqual((landed["state"], landed["turns"][-1]["outcome"]), ("merged", "merged"))
            if merge_during_poll or refresh_overview:
                resolution, = [turn for turn in self.cmd("show", task=other["id"])["turns"] if turn["merge_target"]]
                self.assertEqual(resolution["merge_target"], pull["merge_revision"])

    def test_auto_merge_waits_for_required_checks_and_recovers_an_unconfirmed_squash(self):
        self.check_github_retry_and_recovery(lose_put_response=False)

    def test_auto_merge_uses_the_method_allowed_by_the_target_rules(self):
        self.check_github_retry_and_recovery(lose_put_response=False, method="merge", wait_for_checks=False)

    def test_auto_merge_retries_the_squashed_head_when_github_disallows_rebase(self):
        self.check_github_retry_and_recovery(lose_put_response=False, method="merge", check_rebase=True)

    def test_auto_merge_recovers_a_lost_github_put_response_without_another_write(self):
        self.check_github_retry_and_recovery(lose_put_response=True)

    def test_auto_merge_reconciles_a_pr_published_under_an_alternate_branch(self):
        self.check_github_retry_and_recovery(lose_put_response=True, competing_branch=True)

    def test_auto_merge_retries_a_transient_read_of_the_pinned_github_pr(self):
        self.check_github_retry_and_recovery(lose_put_response=True, fail_pinned_read=True)

    def test_auto_merge_recovers_push_timeout_and_rate_limited_pr_creation(self):
        draft = self.cmd("draft", title="cycle", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=8, head=task["branch"], base="stable", base_revision=task["base"], draft=False,
                    state="open", mergeable=True, commits=1, merged=False, source_id=1, base_id=1)
        requests = []
        transport_calls = []
        now = int(time())
        retry_after = 120

        def transport(checkout, *args, **kwargs):
            result = git_with_bare_remote(remote, checkout, *args, **kwargs)
            if "push" in args:
                transport_calls.append("push")
                if transport_calls.count("push") == 1:
                    self.assertEqual(args[-1], f"{git(remote, 'rev-parse', task['branch'])}:refs/heads/{task['branch']}")
                    raise GitRemoteTimeout("Connection closed after pushing the approved revision")
            elif "ls-remote" in args:
                transport_calls.append("read")
            return result

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=True, allow_auto_merge=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint.startswith("/pulls?"):
                requests.append("list")
                return json.dumps(pull) if "revision" in pull else ""
            if endpoint == "/pulls" and "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args:
                self.assertIn("--include", args)
                self.assertIn("base=stable", args)
                self.assertIn(f"head={task['branch']}", args)
                requests.append("post")
                if requests.count("post") == 1:
                    raise GitHubError("Rate limit", status=429, headers={"retry-after": str(retry_after)})
                self.assertNotIn("revision", pull)
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                raise GitHubTimeout("Connection closed after creating the pull request")
            if endpoint == "/pulls/8":
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            requests.append("put")
            git(self.repo, "push", str(remote), f"{pull['revision']}:stable")
            pull.update(merged=True, state="closed")
            return json.dumps(dict(merged=True, sha=pull["revision"]))

        def deferred():
            return self.store.rows("SELECT retry_at FROM jobs WHERE stage='auto_merge' AND status='queued' AND retry_at>0")

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=transport),
              patch.object(Repository, "github", side_effect=github)):
            self.service.start()
            self.wait(deferred)
            self.assertEqual(requests, ["list"])
            self.assertEqual(transport_calls, ["read", "push"])
            with self.service.changed:
                now = deferred()[0]["retry_at"]
                self.service.notify()
            self.wait(lambda: deferred() and deferred()[0]["retry_at"] > now)
            self.assertEqual(deferred(), [{"retry_at": now + retry_after}])
            self.assertEqual(requests, ["list", "list", "post"])
            with self.service.changed:
                now = deferred()[0]["retry_at"]
                self.service.notify()
            self.wait(lambda: "revision" in pull and deferred() and deferred()[0]["retry_at"] > now)
            self.assertEqual(requests, ["list", "list", "post", "list", "post"])
            with self.service.changed:
                now = deferred()[0]["retry_at"]
                self.service.notify()
            self.wait_idle()

        landed = self.cmd("show", task=task["id"])
        self.assertEqual((landed["state"], landed["turns"][-1]["outcome"]), ("merged", "merged"))
        self.assertEqual(requests, ["list", "list", "post", "list", "post", "list", "put"])
        self.assertEqual(transport_calls, ["read", "push", "read", "read"])
        head = self.assert_squashed_pr(remote, task["branch"], task["base"], landed["revision"])
        self.assertEqual(git(remote, "rev-parse", "stable"), head)

    def test_auto_merge_push_uses_the_verified_url_when_origin_changes(self):
        self.check_auto_merge_verified_push(reject=False)

    def test_auto_merge_pins_the_url_of_a_remote_with_an_equals_sign(self):
        self.check_auto_merge_verified_push(reject=False, remote_name="up=stream")

    def test_auto_merge_push_honors_a_hook_that_rejects_origin(self):
        self.check_auto_merge_verified_push(reject=True)

    def test_auto_merge_push_preserves_hook_arguments_on_legacy_git(self):
        with patch("zavod.repositories.git", side_effect=git_with_legacy_push_url) as transport:
            self.check_auto_merge_verified_push(reject=True)
            self.assertTrue(any("get-url" in call.args and "--all" in call.args for call in transport.call_args_list))
            self.assertTrue(any("config" in call.args and "--get-regexp" in call.args for call in transport.call_args_list))

    def test_legacy_verified_push_preserves_remote_proxy_settings(self):
        url = "https://github.com/team/project.git"
        git(self.repo, "remote", "add", "origin", url)
        git(self.repo, "config", "remote.origin.proxy", "")
        git(self.repo, "config", "remote.origin.proxyAuthMethod", "digest")
        repo = Repository(self.repo)
        observed = self.root / "transport parameters"
        helper = self.root / "git-remote-https"
        helper.write_text('#!/bin/sh\n'
                          '{ printf "%s\\n" "$2"; git config --get "remote.$1.proxy"; '
                          'git config --get "remote.$1.proxyAuthMethod"; } '
                          f'> {shlex.quote(str(observed))}\n'
                          'echo "Fixture transport stopped" >&2\nexit 1\n')
        helper.chmod(0o700)

        task = {"branch": "task", "revision": git(self.repo, "rev-parse", "HEAD")}
        with (patch.dict(os.environ, {"GIT_EXEC_PATH": str(self.root)}),
              patch("zavod.repositories.git", side_effect=git_with_legacy_push_url),
              self.assertRaisesRegex(Invalid, "Fixture transport stopped")):
            repo.push_revision(task["branch"], task["revision"], previous_revision="", published_tip=None, automatic=True)

        self.assertEqual(observed.read_text().splitlines(), [url, "", "digest"])

    def check_auto_merge_verified_push(self, *, reject, remote_name="origin"):
        task = self.submit("Publish the approved revision to the verified endpoint")
        self.service.start()
        self.wait_idle()
        task = self.store.task(task["id"])
        remotes = {f"team/{name}.git": self.root / f"{name}.git" for name in ("project", "replacement")}
        for remote in remotes.values():
            git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
            git(self.repo, "push", str(remote), "main:stable")
        origin = "git@github.com:team/project.git"
        replacement = "git@github.com:team/replacement.git"
        git(self.repo, "remote", "add", remote_name, "https://github.com/team/project.git")
        git(self.repo, "remote", "set-url", "--push", remote_name, "push-alias:project.git")
        git(self.repo, "config", "url.git@github.com:team/.insteadOf", "push-alias:")
        for rewrite in ("insteadOf", "pushInsteadOf"):
            git(self.repo, "config", f"url.{replacement}.{rewrite}", origin)
        self.assertEqual(git(self.repo, "remote", "get-url", "--push", remote_name), origin)
        if reject:
            observed = self.root / "pre-push-arguments"
            hooks = self.repo / "custom hooks"
            hooks.mkdir()
            hook = hooks / "pre-push"
            hook.write_text(f'#!/bin/sh\n{{ printf "%s\\n" "$@"; cat; }} > {shlex.quote(str(observed))}\n'
                            'if [ "$1" = origin ]; then\n  echo "origin is protected" >&2\n  exit 1\nfi\n')
            hook.chmod(0o700)
            git(self.repo, "config", "core.hooksPath", hooks.name)

        ssh = self.root / "ssh-fixture.py"
        routes = {route: str(remote) for route, remote in remotes.items()}
        ssh.write_text(
            "import os, shlex, sys\n"
            "command, path = shlex.split(sys.argv[-1])\n"
            "assert command == 'git-receive-pack' and sys.argv[-2] == 'git@github.com'\n"
            f"os.execlp('git', 'git', 'receive-pack', {routes!r}[path])\n"
        )
        repository = Repository(self.repo)
        destination = {"project": repository.project, "repository_id": 1, "base": "stable", "number": None}

        def verify_destination(endpoint, *args):
            self.assertEqual(endpoint, "")
            git(self.repo, "remote", "set-url", "--push", remote_name, replacement)
            return json.dumps(dict(base="stable", owner="team", id=1))

        with (patch.dict(os.environ, {"GIT_SSH_COMMAND": shlex.join([sys.executable, str(ssh)]),
                                      "GIT_SSH_VARIANT": "simple"}),
              patch.object(repository, "github", side_effect=verify_destination) as github):
            publish = partial(self.service.publish_remote, repository, task["id"], Control(), destination)
            if reject:
                with self.assertRaisesRegex(Invalid, "origin is protected"):
                    repository.push_revision(task["branch"], task["revision"], previous_revision="", published_tip=None,
                                             publish=publish, automatic=True)
            else:
                repository.push_revision(task["branch"], task["revision"], previous_revision="", published_tip=None,
                                             publish=publish, automatic=True)
            self.assertEqual(github.call_count, 1)

        self.assertEqual(git(self.repo, "remote", "get-url", "--push", remote_name), replacement)
        other = remotes["team/replacement.git"]
        self.assertEqual(git(other, "for-each-ref", "--format=%(refname)"), "refs/heads/stable")
        self.assertIsNone(git(other, "cat-file", "-e", task["revision"], absent_status=1))
        verified = remotes["team/project.git"]
        if reject:
            name, url, update = observed.read_text().splitlines()
            self.assertEqual((name, url), ("origin", origin))
            self.assertEqual(update.split()[1:], [task["revision"], f"refs/heads/{task['branch']}", "0" * 40])
            self.assertEqual(git(verified, "for-each-ref", "--format=%(refname)"), "refs/heads/stable")
            self.assertIsNone(git(verified, "cat-file", "-e", task["revision"], absent_status=1))
        else:
            self.assertEqual(git(verified, "rev-parse", task["branch"]), task["revision"])

    def test_auto_merge_does_not_publish_to_a_replacement_repository_after_restart(self):
        draft = self.cmd("draft", title="Publish to the original repository", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        original = self.root / "original.git"
        replacement = self.root / "replacement.git"
        for remote in (original, replacement):
            git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
            git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        now = int(time())

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, allow_auto_merge=True))
            if endpoint.startswith("/pulls?") or "state=closed" in args:
                return ""
            self.assertEqual(endpoint, "/pulls")
            self.assertIn("POST", args)
            raise GitHubError("Rate limit", status=429, headers={"retry-after": "120"})

        def deferred():
            return self.store.rows("SELECT * FROM jobs WHERE stage='auto_merge' AND status='queued' AND retry_at>0")

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, original)),
              patch.object(Repository, "github", side_effect=github)):
            self.service.start()
            self.wait(deferred)
            pending = deferred()[0]
            self.assertEqual(json.loads(pending["auto_merge_destination"]),
                             {"project": "github.com/team/project", "repository_id": 1, "base": "stable", "number": None})
            self.assertEqual(git(original, "rev-parse", task["branch"]), pending["revision"])

        self.close_store()
        self.open_store()
        now = pending["retry_at"]
        with (patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, replacement)) as transport,
              patch.object(Repository, "github", return_value=json.dumps(dict(base="stable", owner="team", id=2))) as provider):
            self.service.start()
            self.wait_idle()
            transport.assert_not_called()
            self.assertEqual([call.args[0] for call in provider.call_args_list], [""])

        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((detail["state"], turn["status"], turn["attempts"]), ("delivered", "failed", 2))
        self.assertIn("GitHub repository ID changed", turn["error"])
        self.assertEqual(git(replacement, "for-each-ref", "--format=%(refname)"), "refs/heads/stable")
        self.assertEqual(git(replacement, "rev-parse", "stable"), task["base"])

    def test_auto_merge_waits_for_throttled_confirmation_across_restart(self):
        self.check_throttled_merge_confirmation(retarget=False)

    def test_auto_merge_rejects_a_retargeted_pr_after_throttled_confirmation(self):
        self.check_throttled_merge_confirmation(retarget=True)

    def check_throttled_merge_confirmation(self, *, retarget):
        draft = self.cmd("draft", title="Confirm the approved PR", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        pull = dict(number=8, head=task["branch"], base="stable", draft=False, state="open", mergeable=True,
                    source_id=1, base_id=1, merged=False)
        writes = []
        confirmations = []
        now = 1000
        run = subprocess.run

        def run_gh(command, **options):
            if command[0] != "gh":
                return run(command, **options)
            endpoint = command[4]
            if endpoint == "repos/team/project":
                output = json.dumps(dict(id=1, owner="team", base="stable", squash=True))
            elif endpoint == "repos/team/project/pulls?state=open&per_page=100":
                self.assertFalse(pull["merged"], "Recovery should read the pinned PR directly")
                pull["revision"] = git(self.repo, "rev-parse", task["branch"])
                output = json.dumps(pull)
            elif endpoint == "repos/team/project/pulls/8/merge":
                writes.append(command)
                self.assertIn("PUT", command)
                self.assertIn(f"sha={pull['revision']}", command)
                if retarget:
                    # The PUT guards the approved SHA, but GitHub can merge it into a different base.
                    pull["base"] = "release"
                pull.update(merged=True, state="closed", merge_revision="2" * 40)
                output = json.dumps(dict(merged=True, sha=pull["merge_revision"]))
            elif endpoint == "repos/team/project/pulls/8":
                if pull["merged"]:
                    confirmations.append(now)
                    if len(confirmations) == 1:
                        limited = "HTTP/2 429 Too Many Requests\r\nRetry-After: 3600\r\n\r\n{}"
                        return subprocess.CompletedProcess(command, 1, stdout=limited, stderr="Rate limit")
                output = json.dumps(pull)
            else:
                self.assertIn(endpoint, ("repos/team/project/pulls",
                                         "repos/team/project/rules/branches/stable?per_page=100"))
                self.assertNotIn("POST", command)
                output = ""
            return subprocess.CompletedProcess(command, 0, stdout=output)

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.time", side_effect=lambda: now),
              patch.object(Repository, "branch_tip", return_value=nullcontext(task["base"])),
              patch("zavod.repositories.subprocess.run", side_effect=run_gh)):
            self.service.start()
            self.wait(self.store.next_retry_at)
            self.assertEqual(self.store.next_retry_at(), now + 3600)
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            self.close_store()
            self.open_store()
            pending = self.store.turns(task=task["id"])[-1]
            self.assertEqual(pending["revision"], pull["revision"])
            self.assertEqual(json.loads(pending["auto_merge_destination"]),
                             dict(project="github.com/team/project", repository_id=1, base="stable", number=8,
                                  head=task["branch"], source_id=1))
            now += 3599
            with self.store.db:
                self.assertIsNone(self.store.claim(1))
            now += 1
            self.service.start()
            self.wait_idle()

        detail = self.cmd("show", task=task["id"])
        turn = detail["turns"][-1]
        self.assertEqual((turn["id"], turn["attempts"]), (pending["id"], 2))
        self.assertEqual(confirmations, [1000, 4600])
        self.assertEqual(len(writes), 1)
        if retarget:
            self.assertEqual((detail["state"], turn["status"]), ("delivered", "failed"))
            self.assertIsNone(turn["result_revision"])
        else:
            self.assertEqual((detail["state"], turn["outcome"]), ("merged", "merged"))
            self.assertEqual(turn["result_revision"], pull["revision"])

    def test_auto_merge_reconciles_and_schedules_conflicts_after_overview_marks_it_merged(self):
        conflicting = self.submit("Other delivery")
        draft = self.cmd("draft", title="cycle", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=8, head=task["branch"], base="stable", base_revision=task["base"], draft=False,
                    state="open", mergeable=True, commits=1, source_id=1, base_id=1)
        merged_revision = None
        writes = []
        now = time()
        retry_at = int(now) + 3600

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None):
            nonlocal merged_revision
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint.startswith("/pulls?"):
                return ""
            if endpoint == "/pulls" and "state=closed" in args:
                if merged_revision and f"head=team:{task['branch']}" in args:
                    return json.dumps(dict(pull, merge_revision=merged_revision))
                return ""
            if endpoint == "/pulls" and "POST" in args:
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                return str(pull["number"])
            if endpoint == "/pulls/8":
                return json.dumps(dict(pull, merged=bool(merged_revision), merge_revision=merged_revision))
            self.assertEqual(endpoint, "/pulls/8/merge")
            writes.append(args)
            if len(writes) == 1:
                raise GitHubError("Rate limit", status=403, headers={
                    "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(retry_at)})
            self.assertIsNone(merged_revision)
            git(self.repo, "merge", "--squash", pull["revision"])
            git(self.repo, "commit", "-qm", "Squash from GitHub")
            merged_revision = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "push", str(remote), "main:stable")
            raise GitHubError("Connection closed without HTTP headers")

        def pending_merge():
            return self.store.rows("SELECT retry_at FROM jobs WHERE stage='auto_merge' AND status='queued' AND retry_at>0")

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=transport),
              patch.object(Repository, "github", side_effect=github)):
            self.service.start()
            self.wait(pending_merge)
            self.assertEqual(pending_merge(), [{"retry_at": retry_at}])
            self.assertEqual(len(writes), 1)
            with self.service.changed:
                now = retry_at
                self.service.notify()
            self.wait(lambda: merged_revision is not None and pending_merge())
            self.cmd("repository-status", repo="source")
            self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
            with self.service.changed:
                now = pending_merge()[0]["retry_at"]
                self.service.notify()
            self.wait_idle()

        landed = self.cmd("show", task=task["id"])
        self.assertEqual(landed["turns"][-1]["outcome"], "merged")
        self.assertEqual(writes, [writes[0]] * 2)
        resolution, review = self.cmd("show", task=conflicting["id"])["turns"][-2:]
        self.assertEqual((resolution["stage"], resolution["merge_target"]), ("implement", merged_revision))
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))

    def test_auto_merge_retries_github_reads_during_the_saved_conflict_scan(self):
        conflicting = self.submit("Other delivery")
        draft = self.cmd("draft", title="cycle", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        git(self.repo, "push", str(remote), f"{conflicting['base']}:refs/heads/{conflicting['branch']}")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        pull = dict(number=8, head=task["branch"], base="stable", base_revision=task["base"], draft=False,
                    state="open", mergeable=True, commits=1, source_id=1, base_id=1, merged=False, merge_revision=None)
        competing_pull = dict(number=9, head=conflicting["branch"], base="stable", draft=False, state="OPEN",
                              source=dict(nameWithOwner="team/project", databaseId=1), author=None,
                              revision=conflicting["base"])
        writes = []
        failed_reads = []
        now = time()
        rate_limit = int(now) + 3600

        def respond(query):
            head = conflicting["branch"] if pull["merged"] else task["branch"]
            self.assertEqual(query.count("headRefName:"), 1)
            self.assertIn(f'headRefName: "{head}"', query)
            self.assertNotIn("pullRequest(number:", query)
            if pull["merged"] and not failed_reads:
                failed_reads.append("listing")
                return subprocess.CompletedProcess([], 1, stdout="HTTP/2 503 Error\n\n{}", stderr="Unavailable")
            nodes = [competing_pull] if pull["merged"] else []
            return dict(databaseId=1, pr0=dict(nodes=nodes, pageInfo=dict(hasNextPage=False)))

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, node_id="R_project", squash=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint == "/pulls" and "state=closed" in args:
                if pull["merged"] and failed_reads == ["listing"]:
                    failed_reads.append("history")
                    raise GitHubError("Rate limit", status=429, headers={"x-ratelimit-remaining": "0",
                                                                        "x-ratelimit-reset": str(rate_limit)})
                return ""
            if endpoint == "/pulls" and "POST" in args:
                writes.append("create")
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                return str(pull["number"])
            if endpoint == "/pulls/8":
                return json.dumps(pull)
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"sha={pull['revision']}", args)
            writes.append("merge")
            git(self.repo, "merge", "--squash", pull["revision"])
            git(self.repo, "commit", "-qm", "Squash from GitHub")
            git(self.repo, "push", str(remote), "main:stable")
            pull.update(merged=True, state="closed", merge_revision=git(self.repo, "rev-parse", "HEAD"))
            return json.dumps(dict(merged=True, sha=pull["merge_revision"]))

        def merge_turn():
            return self.store.rows("SELECT status,retry_at,auto_merge_scan_revision FROM jobs WHERE stage='auto_merge'")[0]

        def network(checkout, *args, **kwargs):
            if args[0] == "ls-remote" and pull["merged"] and failed_reads == ["listing", "history"]:
                failed_reads.append("remote heads")
                raise GitRemoteTimeout("Timed out while checking the competing ref")
            return git_with_bare_remote(remote, checkout, *args, **kwargs)

        with (patch("zavod.service.time", side_effect=lambda: now),
              patch("zavod.store.time", side_effect=lambda: now),
              patch("zavod.repositories.network_git", side_effect=network),
              self.scoped_pull_queries(respond),
              patch.object(Repository, "github", side_effect=github)):
            self.service.start()
            for attempt, deadline in ((["listing"], now + 30), (["listing", "history"], rate_limit),
                                      (["listing", "history", "remote heads"], rate_limit + 30)):
                self.wait(lambda: failed_reads == attempt and merge_turn()["status"] != "running")
                self.assertEqual(merge_turn(), dict(status="queued", retry_at=deadline,
                                                   auto_merge_scan_revision=pull["merge_revision"]))
                self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")
                self.assertEqual(self.cmd("show", task=conflicting["id"])["state"], "delivered")
                self.assertEqual(writes, ["create", "merge"])
                with self.service.changed:
                    now = deadline
                    self.service.notify()
            self.wait_idle()

        self.assertEqual(self.cmd("show", task=task["id"])["turns"][-1]["outcome"], "merged")
        resolution, review = self.cmd("show", task=conflicting["id"])["turns"][-2:]
        self.assertEqual((resolution["stage"], resolution["merge_target"]), ("implement", pull["merge_revision"]))
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))
        self.assertEqual(writes, ["create", "merge"])

    def test_auto_merge_reports_a_required_github_queue_without_attempting_a_merge(self):
        draft = self.cmd("draft", title="Merge to a queued branch", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        path = str(self.repo)
        pull = dict(number=8, head=task["branch"], base="stable", state="open", draft=False,
                    source_id=1, base_id=1, merged=False, commits=1)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                return json.dumps(dict(type="merge_queue"))
            if endpoint == "/pulls" and "state=closed" in args:
                return ""
            if endpoint == "/pulls" and "POST" in args:
                pull["revision"] = git(remote, "rev-parse", task["branch"])
                return "8"
            self.assertIn(endpoint, ("/pulls?state=open&per_page=100", "/pulls/8"))
            if "revision" not in pull:
                return ""
            return json.dumps(dict(pull, revision=git(remote, "rev-parse", task["branch"])))

        with (patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github) as provider):
            self.service.start()
            self.wait_idle()
            result = self.cmd("show", task=task["id"])
            turn = result["turns"][-1]
            self.assertEqual((result["state"], turn["status"], turn["attempts"]), ("delivered", "failed", 1))
            self.assertIn("Add the pull request to the queue in GitHub", turn["error"])

            (self.repo / "feature").write_text("outside change\n")
            git(self.repo, "add", "feature")
            git(self.repo, "commit", "-qm", "Another PR lands outside Zavod")
            git(self.repo, "push", str(remote), "main:stable")
            # The PR disappears between the periodic scan and the new merge turn.
            with patch.object(Repository, "query_overview_pulls", side_effect=[[pull], []]):
                self.service.check_pulls(path)
                self.wait_idle()
            repaired = self.cmd("show", task=task["id"])
            repair, review, merge = repaired["turns"][-3:]
            self.assertEqual((repair["revision"], repair["merge_target"]),
                             (result["revision"], git(remote, "rev-parse", "stable")))
            self.assertEqual((review["outcome"], review["revision"]), ("approve", repaired["revision"]))
            self.assertEqual((merge["stage"], merge["status"]), ("auto_merge", "failed"))
            self.assertEqual(git(remote, "rev-parse", task["branch"]), result["revision"])
            pin, = self.store.delivered_task(task["id"], path, repaired["revision"])["pull_pins"]
            self.assertEqual(pin["revision"], result["revision"])
            self.assertEqual(sum("POST" in call.args for call in provider.call_args_list), 1)

            # The initial listing still matches, but the PR changes during the target fetch.
            def change_during_fetch(checkout, *args, **options):
                if "fetch" in args:
                    pull.update(change)
                return git_with_bare_remote(remote, checkout, *args, **options)

            for change in (dict(base="release"), dict(state="closed")):
                with (self.subTest(change=change), patch.dict(pull),
                      patch("zavod.repositories.network_git", side_effect=change_during_fetch)):
                    self.cmd("retry", job=merge["id"])
                    self.wait_idle()
                    self.assertEqual(self.store.job(merge["id"])["status"], "failed")
                    self.assertEqual(git(remote, "rev-parse", task["branch"]), result["revision"])
                    delivery = self.store.delivered_task(task["id"], path, repaired["revision"])
                    self.assertEqual(delivery["pull_pins"], [pin])

            # The next check publishes to the original PR without a manual retry.
            self.service.check_pulls(path)
            self.assertEqual(git(remote, "rev-parse", task["branch"]), repaired["revision"])
            pin, = self.store.delivered_task(task["id"], path, repaired["revision"])["pull_pins"]
            self.assertEqual((pin["number"], pin["revision"]), (8, repaired["revision"]))
            self.assertFalse(any("PUT" in call.args for call in provider.call_args_list))

        self.close_store()
        self.open_store()
        self.cmd("retry", job=turn["id"])
        eligible, = self.store.periodic_pull_tasks(path)
        self.assertEqual(eligible["revision"], repaired["revision"])
        self.cmd("retry", job=merge["id"])
        self.assertEqual(self.store.periodic_pull_tasks(path), [])
        with self.store.db:
            self.assertEqual(self.store.claim(1)["id"], turn["id"])
            self.assertEqual(self.store.claim(1)["id"], merge["id"])
            self.assertEqual(self.store.periodic_pull_tasks(path), [])

    def check_github_retry_and_recovery(self, *, lose_put_response, fail_pinned_read=False, method="squash",
                                       check_rebase=False, competing_branch=False, wait_for_checks=True):
        if check_rebase:
            (self.repo / "overlap").write_text("original\n")
            git(self.repo, "add", "overlap")
            git(self.repo, "commit", "-qm", "Add shared file")
        draft = self.cmd("draft", title="Publish and merge", branch="storage/disk/publish-and-merge")
        task = self.cmd("submit", task=draft["id"], auto_merge=True)
        github_base = "main"
        if check_rebase:
            github_base = "stable"
            git(self.repo, "switch", "-qc", github_base)
            (self.repo / "overlap").write_text("target change\n")
            git(self.repo, "commit", "-qam", "Edit shared file on target")
            git(self.repo, "switch", "main")
        other = self.make_repo("other")
        self.cmd("add-repo", path=str(other))
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), f"{github_base}:stable")
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        branch = task["branch"]
        competing = []
        if competing_branch:
            git(self.repo, "push", str(remote), f"{task['base']}:refs/heads/{branch}")
            competing.append(dict(number=7, head=branch, base="stable", revision=task["base"], source_id=1, base_id=1))
            branch += "-2"
        pull = dict(number=8, node_id="PR_fixture", head=branch, base="stable", draft=False,
                    base_revision=git(remote, "rev-parse", "stable"), state="open", mergeable=True, commits=1,
                    source_id=1, base_id=1)
        posts = []
        merges = []
        request_in_flight = threading.Event()
        release_request = threading.Event()
        checks_passed = threading.Event()
        if not wait_for_checks:
            checks_passed.set()
        merged_revision = None
        pending_confirmation = False
        read_failures = []
        invoke = self.runner.invoke

        def author_commits(path, temp, context, *args, **kwargs):
            if check_rebase and context["turn"]["stage"] == "implement":
                (path / "overlap").write_text("intermediate task change\n")
                git(path, "commit", "-qam", "Edit shared file on task")
                git(path, "revert", "--no-edit", "HEAD")
            return invoke(path, temp, context, *args, **kwargs)

        def graphql(resource, *args):
            self.assertEqual(resource, "graphql")
            self.assertIn("--include", args)
            self.assertIn(f"id={pull['node_id']}", args)
            self.assertTrue(any("canBeRebased" in arg for arg in args))
            approved = git(self.repo, "rev-parse", task["branch"])
            self.assertIsNone(git(self.repo, "merge-tree", "--write-tree", "stable", approved + "^^", absent_status=1))
            self.assertEqual(self.assert_squashed_pr(remote, branch, "stable", approved), pull["revision"])
            git(remote, "merge-tree", "--write-tree", "stable", pull["revision"])
            return json.dumps(dict(baseRefName="stable", headRefOid=pull["revision"], canBeRebased=False))

        transport = partial(git_with_bare_remote, remote)

        def github(endpoint="", *args, timeout=None):
            nonlocal merged_revision, pending_confirmation
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=not check_rebase, merge=True, rebase=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                self.assertIn("--paginate", args)
                self.assertIn("--include", args)
                if check_rebase:
                    return json.dumps(dict(type="pull_request", parameters=dict(allowed_merge_methods=["merge", "rebase"])))
                if method == "merge":
                    return "\n".join(json.dumps(dict(type="pull_request", parameters=dict(allowed_merge_methods=allowed)))
                                     for allowed in (["merge"], ["merge", "squash"]))
                return json.dumps(dict(type="required_linear_history"))
            if endpoint.startswith("/pulls?"):
                if merged_revision:
                    raise GitHubTimeout("Open PR listings are temporarily unavailable")
                return "\n".join(map(json.dumps, [*competing, *([pull] if posts else [])]))
            if endpoint == "/pulls" and "state=closed" in args:
                self.assertIsNone(merged_revision, "Recovery must confirm the pinned PR directly")
                return ""
            if endpoint == "/pulls" and "POST" in args:
                pull["revision"] = git(remote, "rev-parse", branch)
                self.assertIn(f"head={branch}", args)
                self.assertIn("base=stable", args)
                posts.append(args)
                return str(pull["number"])
            if endpoint == "/pulls/8":
                if pending_confirmation:
                    pending_confirmation = False
                    raise Invalid("Connection was lost before confirmation")
                if merged_revision and fail_pinned_read and not read_failures:
                    read_failures.append(endpoint)
                    raise GitHubError("Service unavailable", status=503)
                return json.dumps(dict(pull, merged=bool(merged_revision), merge_revision=merged_revision))
            self.assertEqual(endpoint, "/pulls/8/merge")
            self.assertIn(f"merge_method={method}", args)
            merges.append(args)
            self.assertIsNone(merged_revision)
            if not checks_passed.is_set():
                request_in_flight.set()
                self.assertTrue(release_request.wait(8))
                raise GitHubError("Required checks are pending", status=405)
            if check_rebase:
                git(self.repo, "switch", github_base)
            if method == "merge":
                git(self.repo, "merge", "--no-ff", "-m", "Merge from GitHub", pull["revision"])
            else:
                git(self.repo, "merge", "--squash", pull["revision"])
                git(self.repo, "commit", "-qm", "Squash from GitHub")
            merged_revision = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "push", str(remote), f"{github_base}:stable")
            if lose_put_response:
                raise GitHubError("Connection closed without HTTP headers")
            pending_confirmation = wait_for_checks
            return json.dumps(dict(merged=True, sha=merged_revision))

        with (patch("zavod.service.AUTO_MERGE_RETRY_INTERVAL", 0.3),
              patch.object(self.runner, "invoke", side_effect=author_commits),
              patch("zavod.repositories.network_git", side_effect=transport),
              patch.object(Repository, "github", side_effect=github),
              patch.object(Repository, "github_api", side_effect=graphql) as eligibility):
            self.service.start()
            if wait_for_checks:
                try:
                    self.assertTrue(request_in_flight.wait(8))
                    with self.assertRaisesRegex(Invalid, "GitHub write is in progress"):
                        self.cmd("delete", task=task["id"])
                    self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
                    after_creation = self.service.view({})["repository_versions"]
                    self.assertEqual(set(after_creation), {str(self.repo)})
                finally:
                    release_request.set()
                self.wait(lambda: self.store.rows("SELECT id FROM jobs WHERE stage='auto_merge' AND retry_at>0"))
                self.assertEqual(self.cmd("show", task=task["id"])["state"], "delivered")
                self.assertEqual(self.service.view({})["repository_versions"], after_creation)
                checks_passed.set()
            self.wait_idle()
            landed = self.cmd("show", task=task["id"])
            self.assertEqual(landed["state"], "merged")
            self.assertFalse(self.ws.task_worktree(task).exists())
            merge = landed["turns"][-1]
            self.assertEqual(merge["outcome"], "merged")
            self.assertEqual(len(posts), 1)
            if competing_branch:
                self.assertEqual(landed["branch"], task["branch"])
                self.assertEqual(git(remote, "rev-parse", task["branch"]), task["base"])
                self.assertEqual(git(remote, "rev-parse", branch), landed["revision"])
            self.assertEqual(eligibility.call_count, len(merges) if check_rebase else 0)
            after_merge = self.service.view({})["repository_versions"]
            self.assertEqual(set(after_merge), {str(self.repo)})
            if wait_for_checks:
                self.assertGreaterEqual(merge["attempts"], 3)
                self.assertGreater(after_merge[str(self.repo)], after_creation[str(self.repo)])
                expected_writes = merge["attempts"] - 1 - len(read_failures)
            else:
                self.assertEqual(merge["attempts"], 1)
                expected_writes = 1
            self.assertEqual(read_failures, ["/pulls/8"] if fail_pinned_read else [])
            self.assertEqual(git(self.repo, "rev-parse", task["branch"]), landed["revision"])
            if not check_rebase:
                self.assertEqual(pull["revision"], landed["revision"])
            self.assertEqual(merges, [("--method", "PUT", "--include", "-f", f"sha={pull['revision']}",
                                      "-f", f"merge_method={method}")] * expected_writes)
            if method == "merge":
                self.assertEqual(git(remote, "rev-parse", "stable^2"), pull["revision"])
            else:
                self.assertIsNone(git(remote, "merge-base", "--is-ancestor", landed["revision"], "stable", absent_status=1))

    def test_delete_before_remote_write_admission_prevents_github_merge(self):
        draft = self.cmd("draft", title="Delete before GitHub merge", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "remote", "add", "origin", "git@github.com:team/project.git")
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        ready = threading.Event()
        release = threading.Event()
        publish = self.service.publish_remote

        def wait_before_publish(*args):
            ready.set()
            self.assertTrue(release.wait(8))
            return publish(*args)

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1, squash=True))
            if endpoint == "/rules/branches/stable?per_page=100":
                return ""
            if endpoint == "/pulls" and "state=closed" in args:
                return ""
            pull = dict(number=8, head=task["branch"], base="stable", draft=False, state="open", mergeable=True,
                        source_id=1, base_id=1, revision=git(self.repo, "rev-parse", task["branch"]))
            self.assertIn(endpoint, ("/pulls?state=open&per_page=100", "/pulls/8"))
            return json.dumps(pull)

        with (patch.object(self.service, "publish_remote", side_effect=wait_before_publish),
              patch("zavod.repositories.network_git", side_effect=partial(git_with_bare_remote, remote)),
              patch.object(Repository, "github", side_effect=github) as provider):
            self.service.start()
            try:
                self.assertTrue(ready.wait(8))
                self.assertEqual(self.cmd("delete", task=task["id"]), {"id": task["id"]})
            finally:
                release.set()
            self.wait_idle()
            self.assertEqual(provider.call_args_list[-1].args[0], "/pulls/8")
            self.assertFalse(any("PUT" in call.args for call in provider.call_args_list))
            self.assertEqual(self.cmd("jobs"), [])

    def test_auto_merge_rechecks_the_pinned_github_target_before_writing(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        settings = {"base": "stable", "squash": True}
        pull = dict(state="open", draft=False, base="release", head="task-branch", source_id=1, base_id=1,
                    revision="1" * 40, mergeable=True)
        for observed in (dict(pull, commits=1), dict(pull, base="stable", commits=2),
                         dict(pull, base="stable", commits=1, state="closed", merged=False)):
            responses = [json.dumps(settings), "", json.dumps(observed)]
            with self.subTest(observed=observed), patch.object(repository, "github", side_effect=responses) as github:
                with self.assertRaises(Invalid) as rejected:
                    repository.merge_pull(8, "stable", pull["revision"], expected_branch=pull["head"],
                                          automatic=True, single_commit=True)
                self.assertNotIsInstance(rejected.exception, MergePending)
                self.assertEqual([call.args[0] for call in github.call_args_list],
                                 ["", "/rules/branches/stable?per_page=100", "/pulls/8"])

        moved = dict(pull, base="stable", base_revision="2" * 40, commits=1)
        with patch.object(repository, "github", side_effect=[json.dumps(settings), "", json.dumps(moved)]) as github:
            with self.assertRaises(MergePending):
                repository.merge_pull(8, "stable", pull["revision"], expected_branch=pull["head"],
                                      automatic=True, single_commit=True, verified_tip="3" * 40)
            self.assertFalse(any("PUT" in call.args for call in github.call_args_list))

        destination = {"project": repository.project, "repository_id": 1, "base": "stable", "number": 8}
        pinned = dict(pull, number=8, merged=False, base="stable")
        changed_target = {"base": "release", "owner": "team", "id": 1}
        with (patch.object(repository, "github", side_effect=[json.dumps(changed_target), json.dumps(pinned)]) as github,
              ExitStack() as fetch_refs):
            with self.assertRaisesRegex(Invalid, "default target branch changed"):
                task = {"branch": pull["head"], "revision": pull["revision"], "publication_branches": {"fork": None}}
                repository.auto_merge_status(task, destination, fetch_refs)
            self.assertEqual([call.args[0] for call in github.call_args_list], ["", "/pulls/8"])

    def test_auto_merge_checks_repository_identity_before_reconciling_a_pinned_pr(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        destination = {"project": repository.project, "repository_id": 1, "base": "stable", "number": 8}
        task = {"branch": "task-branch", "revision": "1" * 40, "publication_branches": {"fork": None}}
        replacement = {"base": "stable", "owner": "team", "id": 2}
        with patch.object(repository, "github", return_value=json.dumps(replacement)) as github:
            with ExitStack() as fetch_refs, self.assertRaisesRegex(Invalid, "GitHub repository ID changed"):
                repository.auto_merge_status(task, destination, fetch_refs)
            self.assertEqual([call.args[0] for call in github.call_args_list], [""])

        original = {**replacement, "id": 1}
        foreign_pull = dict(number=8, merged=True, base="stable", head=task["branch"], revision=task["revision"],
                            source_id=2, base_id=2)
        with patch.object(repository, "github", side_effect=[json.dumps(original), json.dumps(foreign_pull)]) as github:
            with ExitStack() as fetch_refs, self.assertRaisesRegex(Invalid, "different head or target"):
                repository.auto_merge_status(task, destination, fetch_refs)
            self.assertEqual([call.args[0] for call in github.call_args_list], ["", "/pulls/8"])

        legacy = {key: value for key, value in destination.items() if key != "repository_id"}
        with patch.object(repository, "github") as github:
            with ExitStack() as fetch_refs, self.assertRaisesRegex(Invalid, "queued without a GitHub repository ID"):
                repository.auto_merge_status(task, legacy, fetch_refs)
            github.assert_not_called()

    def test_auto_merge_defers_a_rate_limited_branch_rule_lookup(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        base = "release/stable"
        settings = {"base": base, "squash": True}
        error = GitHubError("Rate limit", status=429, headers={"retry-after": "120"})
        with (patch.object(repository, "github", side_effect=[json.dumps(settings), error]) as github,
              patch("zavod.repositories.time", return_value=1000)):
            with self.assertRaises(MergePending) as pending:
                repository.merge_pull(8, base, "1" * 40,
                                      expected_branch="task-branch", automatic=True)
            self.assertEqual(pending.exception.retry_at, 1120)
            self.assertEqual([call.args[0] for call in github.call_args_list],
                             ["", "/rules/branches/release%2Fstable?per_page=100"])

    def test_auto_merge_reports_when_branch_rules_exclude_all_enabled_methods(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        settings = {"base": "main", "squash": True, "rebase": False, "merge": True}
        rules = "\n".join(json.dumps(rule) for rule in (
            {"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "rebase"]}},
            {"type": "required_linear_history"},
        ))
        with patch.object(repository, "github", side_effect=[json.dumps(settings), rules]) as github:
            with self.assertRaisesRegex(Invalid, "No repository-enabled merge method"):
                repository.merge_pull(8, "main", "1" * 40,
                                      expected_branch="task-branch", automatic=True)
            self.assertEqual(github.call_count, 2)

    def test_validating_the_github_head_branch_does_not_change_manual_merge_mode(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/team/project.git")
        repository = Repository(self.repo)
        settings = {"base": "main", "squash": True, "merge": True}
        pull = dict(state="open", draft=False, base="main", head="task-branch", source_id=1, base_id=1,
                    revision="1" * 40, mergeable=True)
        for automatic, method, error in ((False, "merge", GitHubError), (True, "squash", MergePending)):
            rules = [""] if automatic else []
            responses = [json.dumps(settings), *rules, json.dumps(pull), GitHubError("Checks pending", status=405)]
            with self.subTest(automatic=automatic), patch.object(repository, "github", side_effect=responses) as github:
                with self.assertRaises(error):
                    repository.merge_pull(8, "main", pull["revision"],
                                          expected_branch=pull["head"], automatic=automatic)
                self.assertIn(f"merge_method={method}", github.call_args.args)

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
                self.assertEqual(status["pulls"], [])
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
        self.assertFalse(self.ws.task_worktree(task).exists())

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
                return json.dumps(dict(base="stable", owner="team", id=1, merge=True))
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
            self.assert_squashed_pr(remote, alias, target, resolved["revision"])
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
        tip = git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(git(self.repo, "merge-base", "--is-ancestor", revision, tip, absent_status=1))

        def github(endpoint="", *args, timeout=None):
            if not endpoint:
                return json.dumps(dict(base="stable", owner="new-team", id=1))
            if endpoint.startswith("/pulls?"):
                return ""
            self.assertIn("state=closed", args)
            self.assertIn("base=stable", args)
            self.assertIn(f"head=new-team:{task['branch']}", args)
            return json.dumps(dict(source_id=1, base_id=1, revision=revision))

        with patch.object(Repository, "branch_tip", return_value=nullcontext(tip)), \
                patch.object(Repository, "github", side_effect=github):
            status = self.cmd("repository-status", repo="source")
        self.assertEqual(status["project"], "github.com/old-team/project")
        self.assertEqual(git(self.repo, "remote", "get-url", "origin"), origin)
        self.assertEqual(status["branches"], [])
        self.assertEqual(self.cmd("show", task=task["id"])["state"], "merged")

    def test_fork_only_credentials_can_create_and_update_a_conflicted_pr_after_review(self):
        task = self.submit("Publish a conflicting change")
        self.service.start()
        self.wait_idle()
        approved = self.store.task(task["id"])["revision"]
        ref = f"refs/heads/{task['branch']}"
        remote = self.root / "remote.git"
        git(self.repo, "init", "--bare", "-q", "-b", "stable", str(remote))
        git(self.repo, "push", str(remote), "main:stable")
        origin_url = "https://github.com/team/old-project.git"
        git(self.repo, "remote", "add", "origin", origin_url)
        git(self.repo, "config", "remote.origin.mirror", "true")
        proxy = "https://proxy.example.com:8443"
        git(self.repo, "config", "remote.origin.proxy", proxy)
        hooks = self.repo / "custom hooks"
        hooks.mkdir()
        hook = hooks / "pre-push"
        hook.write_text('#!/bin/sh\n{ printf "%s\\n" "$@"; git config --get core.hooksPath; cat; } > push-log\n')
        hook.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", hooks.name)
        request = dict(repo="source", task=task["id"], revision=approved,
                       project="github.com/team/old-project", base="stable")
        pull = dict(number=8, head=task["branch"], base="stable", title=task["title"], source="team/project",
                    source_id=1, base_id=1)
        posts = []
        closed = None
        rewind_before_push = False
        repository_id = 1
        default_branch = "stable"

        def transport(checkout, *args, environment=None, **options):
            if "push" in args:
                overrides = args[:args.index("push")]
                self.assertEqual(network_git(checkout, *overrides, "config", "--get", f"remote.{args[-2]}.proxy",
                                             environment=environment), proxy)
                if rewind_before_push:
                    git(remote, "update-ref", ref, task["base"])
            self.assertEqual(transport_endpoint(environment), origin_url)
            return local_transport(checkout, args, remote, environment, **options)

        def check_hook(new_revision, old_revision):
            name, url, hooks_path, update = (self.repo / "push-log").read_text().splitlines()
            self.assertEqual((name, url, hooks_path), ("origin", str(remote), hooks.name))
            self.assertEqual(update.split()[1:], [new_revision, ref, old_revision])

        def github(endpoint="", *args, timeout=None, project=None):
            if project and project != request["project"]:
                raise Invalid("Original repository access denied")
            if not endpoint:
                return json.dumps(dict(id=repository_id, name="project", base=default_branch, owner="team",
                                       source=dict(id=2, name="upstream/project")))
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
            git(self.repo, "config", "push.recurseSubmodules", "only")
            with patch("zavod.repositories.git", side_effect=git_with_legacy_push_url):
                self.assertEqual(self.cmd("create-pr", **request), {"number": 8})
            git(self.repo, "config", "--unset", "push.recurseSubmodules")
            self.assertCountEqual(git(remote, "for-each-ref", "--format=%(refname)").splitlines(),
                                  ["refs/heads/stable", ref])
            check_hook(approved, "0" * len(approved))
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
            self.service.check_pulls(str(self.repo))
            self.assertEqual(git(remote, "rev-parse", ref), approved, "Manual repairs must wait for Update PR")
            pin, = self.store.delivered_task(task["id"], str(self.repo), resolved["revision"])["pull_pins"]
            self.assertEqual(pin["repository_id"], 1)
            origin_url = "git@github.com:team/renamed-project.git"
            git(self.repo, "remote", "set-url", "origin", origin_url)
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

            git(self.repo, "config", "push.recurseSubmodules", "only")
            self.assertEqual(self.cmd("update-pr", **update), {"number": 8})
            git(self.repo, "config", "--unset", "push.recurseSubmodules")
            check_hook(resolved["revision"], approved)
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
                self.assertEqual((project, endpoint, args), (original_project, "", ("--include", "--jq", ".id")))
                return json.dumps(legacy_repository_id)
            if not endpoint:
                return json.dumps(dict(base="stable", owner="team", id=1))
            if endpoint.startswith("/pulls?"):
                return "\n".join(map(json.dumps, open_pulls))
            if endpoint == "/pulls/7":
                self.assertIn("base_id:.base.repo.id", args[-1])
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
                    pin, = self.store.delivered_task(task["id"], str(self.repo), task["revision"])["pull_pins"]
                    legacy_pin = dict(project=original_project, base=pin["base"], number=pin["number"], revision=pin["revision"])
                    self.store.db.execute("UPDATE tasks SET conflict_pull=?,pull_pins=NULL WHERE id=?",
                                          (json.dumps(legacy_pin), task["id"]))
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
            published = self.assert_squashed_pr(remote, publication, git(remote, "rev-parse", "stable"), task["revision"])
            if publication != branch:
                self.assertEqual(git(remote, "rev-parse", ref), competing)
            saved_pin, = self.store.delivered_task(task["id"], str(self.repo), task["revision"])["pull_pins"]
            self.assertEqual((saved_pin["number"], saved_pin["revision"]), (9, published))
            self.assertEqual(status()["branches"], [])
            self.assertEqual(self.store.task(task["id"])["state"], "delivered")
            # A direct fast-forward may be visible before the provider updates its PR history.
            git(remote, "update-ref", "refs/heads/stable", published)
            self.assertEqual(status()["branches"], [])
            self.assertEqual(self.store.task(task["id"])["state"], "merged")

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
            CREATE TABLE issues(id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks,
                                opener TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open');
        """)
        revision = git(self.repo, "rev-parse", "HEAD")
        with db:
            db.execute("INSERT INTO settings VALUES(1,?,'legacy',3,1)", (str(self.repo),))
            db.execute("INSERT INTO tasks VALUES(9,'fix','','',0,4,'active','zavod/legacy/9',?,?)",
                       (revision, revision))
            db.execute("INSERT INTO jobs VALUES(11,9,'implement',?,'','',NULL,'done',NULL,1,'submit',?)",
                       (revision, revision))
            db.execute("INSERT INTO messages(task,job,speaker,body,revision) VALUES(9,11,'author',?,?)",
                       ("[submit] All tests passed.", revision))
            db.execute("INSERT INTO jobs VALUES(12,9,'code_review',?,'','',NULL,'running',NULL,1,NULL,NULL)",
                       (revision,))
            db.execute("INSERT INTO jobs VALUES(13,NULL,'help',NULL,'advice','',NULL,'queued',NULL,0,NULL,NULL)")
            db.execute("INSERT INTO jobs VALUES(14,9,'implement',?,'','',NULL,'waiting_input',NULL,1,'input',?)",
                       (revision, revision))
            db.execute("INSERT INTO messages(task,job,speaker,body,revision) VALUES(9,14,'author',?,?)",
                       ("[input] Which interface should we keep?", revision))
            db.execute("INSERT INTO issues VALUES(5,9,'reviewer','Check both interfaces','resolved')")
            db.execute("INSERT INTO messages(task,job,speaker,body) VALUES(9,12,'reviewer',?)",
                       ("Issue #5 resolved: Verified both interfaces.",))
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
            self.assertIs(store.config()["allow_local_builds"], True)
            self.assertEqual(store.config()["models"],
                             dict.fromkeys(("author", "reviewer", "sceptic", "experimenter", "helper", "prorab")))
            self.assertEqual(store.task(9)["repository"], str(self.repo))
            self.assertEqual(store.task(9)["branch"], "zavod/legacy/9")
            self.assertTrue(store.task(9)["experiments"])
            self.assertFalse(store.task(9)["auto_merge"])
            issue, = store.issues(9)
            self.assertEqual((issue["body"], issue["state"], issue["decision_message"]),
                             ("Check both interfaces", "resolved", None))
            self.assertIn("Issue #5 resolved: Verified both interfaces.", [entry["body"] for entry in store.chat(9)])
            self.assertTrue(all(entry["model_info"] is None for entry in store.chat(9)))
            self.assertTrue(all(turn["model_info"] is None for turn in store.turns()))
            for turn in (12, 13):
                self.assertEqual(store.job(turn)["repository"], str(self.repo))
            self.assertEqual((store.job(12)["revision"], store.job(12)["status"]), (revision, "queued"))
            self.assertIsNone(store.claim(1))
            detail = store.command("show", {"task": 9}, self.ws)
            self.assertIsNone(detail["author_report"])
            waiting = detail["turns"][-1]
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

    def test_stale_draft_delete_preserves_edits_submission_and_running_turns(self):
        for submit in (False, True):
            with self.subTest(submit=submit):
                task = self.cmd("draft", title="Review deletion")["id"]
                version = self.service.view({"task": task})["detail"]["draft_version"]
                if submit:
                    self.cmd("submit", task=task)
                else:
                    self.cmd("helper", task=task, message="Review the new criteria")
                    self.cmd("edit-draft", task=task, criteria="Keep this change", expected={"criteria": ""})
                with self.store.db:
                    job = self.store.claim(1)
                control = Control()
                self.service.active[job["id"]] = (job, control)
                before = self.service.view({"task": task})
                self.assertTrue(before["thread"])
                with self.assertRaisesRegex(Invalid, "review the current task"):
                    self.cmd("delete", task=task, expected_draft_version=version)
                self.assertFalse(control.stopped)
                self.assertEqual(self.service.view({"task": task}), before)

                guard = {} if submit else {"expected_draft_version": before["detail"]["draft_version"]}
                self.assertEqual(self.cmd("delete", task=task, **guard), {"id": task})
                self.assertTrue(control.stopped)
                del self.service.active[job["id"]]
                self.assertEqual(self.store.chat(task), [])

    def test_draft_delete_detects_reverted_helper_edit_across_restart(self):
        task = self.cmd("draft", title="Review helper change")["id"]
        version = self.cmd("show", task=task)["draft_version"]
        self.cmd("helper", task=task, message="Update criteria")
        with self.store.db:
            job = self.store.claim(1)
            self.store.finish(job, {"action": "edit_draft", "message": "Updated criteria",
                                    "draft_changes": {"criteria": "New"}}, None, draft_snapshot=self.store.task(task))
        helper_version = self.cmd("show", task=task)["draft_version"]
        self.assertNotEqual(helper_version, version)
        self.cmd("edit", task=task, criteria="")
        self.close_store()
        self.open_store()
        for stale in (version, helper_version):
            with self.assertRaises(Invalid):
                self.store.command("delete", {"task": task, "expected_draft_version": stale}, self.ws)
        self.assertEqual(self.cmd("delete", task=task), {"id": task})

    def test_draft_delete_accepts_unchanged_version_and_rejects_malformed_guards(self):
        task = self.cmd("draft", title="Unchanged")["id"]
        version = self.service.view({"task": task})["detail"]["draft_version"]
        self.cmd("edit", task=task, title="Unchanged", auto_merge=False)
        with self.assertRaises(DraftConflict):
            self.cmd("edit-draft", task=task, title="Other", expected={"title": "Older"})
        self.cmd("edit-draft", task=task, title="Unchanged", expected={"title": "Older"})
        self.cmd("draft", title="Unrelated")
        for invalid in (None, True, str(version)):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.cmd("delete", task=task, expected_draft_version=invalid)
        self.assertEqual(self.cmd("delete", task=task, expected_draft_version=version), {"id": task})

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
        for missing_id in (task_id, task_id + 100):
            with self.subTest(missing_id=missing_id):
                linked = self.service.view({"task": missing_id, "exact_task": True})
                self.assertEqual(linked["missing_task"], missing_id)
                self.assertEqual([row["id"] for row in linked["tasks"]], [keep["id"]])
                self.assertIsNone(linked["detail"])
                self.assertEqual(linked["thread"], [])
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
        self.assertNotEqual(author["revision"], revision)
        self.assertEqual(self.store.review_files(state), [dict(path="feature", kind="production")])
        self.assertEqual(self.store.review_files(dict(state, revision=author["revision"])), [])
        self.assertEqual(state["author_report"], {
            "turn": author["id"], "revision": revision, "checks": [
                {"check": "Inspect feature", "outcome": "passed", "detail": ""},
                {"check": "Focused tests", "outcome": "blocked", "detail": "Missing libc++"},
            ]})
        self.assertEqual(self.service.view({"task": task["id"]})["detail"]["author_report"], state["author_report"])
        self.assertEqual(git(self.repo, "rev-parse", state["branch"]), revision)
        self.assertFalse((self.repo / "feature").exists())

    def test_fully_blocked_report_is_informational(self):
        task = self.submit("blocked checks")
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered")
        self.assertEqual(detail["author_report"]["checks"], [
            {"check": "Focused tests", "outcome": "blocked", "detail": "Missing libc++"}])

    def test_rework_checkpoint_cannot_carry_forward_an_earlier_pass(self):
        task = self.submit("Rework")["id"]
        self.cmd("issue", task=task, message="Check a boundary")
        with self.store.db:
            author = self.store.claim(1)
            checks = [dict(check="Boundary", outcome="passed", detail="")]
            self.store.finish(author, dict(action="submit", message="Ready", author_checks=checks), "a" * 40)
            review = self.store.claim(1)
            self.assertEqual(self.store.context(review)["author_report"]["checks"], checks)
            self.store.finish(review, dict(action="approve", message="Reviewed"), review["revision"])
            rework = self.store.claim(1)
            self.store.finish(rework, dict(action="input", message="Which boundary?", input_options=["A", "B"]),
                              "b" * 40)
        detail = self.cmd("show", task=task)
        self.assertEqual(detail["revision"], "b" * 40)
        self.assertIsNone(detail["author_report"])
        self.cmd("reply", task=task, message="A")
        with self.store.db:
            resumed = self.store.claim(1)
            previous = self.store.context(resumed)["previous_author_report"]
            self.assertEqual(previous, {"turn": author["id"], "revision": "a" * 40, "checks": checks})

    def test_redesign_runs_in_the_same_worktree_without_user_input_or_experiment_slots(self):
        self.service.build_slots = 0
        task = self.submit("redesign")
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual(detail["state"], "delivered", detail["turns"])
        self.assertEqual((detail["review_budget"], detail["failed_code_reviews"], detail["redesign_count"]), (3, 0, 1))
        turns = detail["turns"]
        self.assertEqual([turn["stage"] for turn in turns], [
            "implement", "code_review", "sceptic", "implement", "code_review", "implement", "code_review",
            "design", "design_review", "implement", "code_review"])
        self.assertEqual(detail["approved_design_message"], turns[8]["request_message"])
        self.assertEqual({turn["revision"] for turn in turns[6:10]}, {turns[5]["result_revision"]})
        issue, = detail["issues"]
        decision, = [msg for msg in self.store.chat(task["id"]) if msg["id"] == issue["decision_message"]]
        self.assertEqual((issue["scope"], issue["state"], decision["job"]), ("code", "resolved", turns[-1]["id"]))
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), detail["revision"])

    def test_design_revision_cycle_and_both_experiment_paths(self):
        task = self.submit("cycle", design=True)
        self.service.start()
        self.wait_idle()
        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered")
        blocker, = state["issues"]
        self.assertEqual((blocker["opener"], blocker["state"], blocker["body"]),
                         ("reviewer", "resolved", "On empty input parse() now reads tokens[0] and raises "
                          "instead of returning []."))
        discussion = self.store.chat(task["id"])
        verdict, = [m["body"] for m in discussion if m["speaker"] == "sceptic" and m["body"].startswith("[assess]")]
        self.assertIn("Reject — Rename the parser module\nThe requested behavior is independent of this cleanup.", verdict)
        self.assertIn(f"Block as issue #{blocker['id']} — parse() now raises on empty input, which previously "
                      f"returned an empty list.\n{blocker['body']}", verdict)
        self.assertEqual([turn["stage"] for turn in state["turns"]],
                         ["design", "design_review", "implement", "code_review", "sceptic", "implement",
                          "code_review", "experiment", "code_review", "experiment"])
        experiments = [t for t in state["turns"] if t["stage"] == "experiment"]
        for turn in experiments:
            self.assertEqual((turn["outcome"], turn["revision"]), ("pass", state["revision"]))
        reviews = [t["revision"] for t in state["turns"] if t["stage"] == "code_review"]
        self.assertNotEqual(reviews[0], reviews[1])
        report = state["author_report"]
        self.assertEqual((report["turn"], report["revision"]), (state["turns"][5]["id"], reviews[1]))
        self.assertEqual(report["checks"][-1], {"check": "Focused tests", "outcome": "omitted",
                                                "detail": "libc++ still missing"})
        self.cmd("experiment", task=task["id"], scenario="Run on request", pass_condition="passes on request")
        self.wait_idle()
        manual = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((manual["stage"], manual["outcome"], manual["revision"]),
                         ("experiment", "pass", state["revision"]))
        tree = self.ws.state / "worktrees" / str(task["id"])
        self.assertFalse((tree / "experiment-artifact").exists())

    def test_skip_only_selected_followup_on_merged_task_across_restart(self):
        self.service.build_slots = 0
        task = self.submit("Keep historical experiments")["id"]
        old = "a" * 40
        current = "b" * 40
        with self.store.db:
            issue = self.store.new_issue(task, "user", "Check compatibility")
            self.store.close_issue(task, issue, "user", "resolved", "Verified")
            self.store.finish(self.store.claim(0), dict(action="submit", message="Ready"), old)
            self.store.finish(self.store.claim(0), dict(action="approve", message="Reviewed",
                              followup_scenario="Check old format", pass_condition="Readable"), old)
        selected = self.cmd("jobs")[-1]
        self.assertTrue(selected.pop("can_skip"))
        request = dict(task=task, job=selected["id"], revision=selected["revision"])
        self.cmd("experiment", task=task, scenario="Keep this old run", pass_condition="Works")
        with self.store.db:
            self.store.queue_conflict_resolution(self.store.task(task), "main", "c" * 40, None,
                                                 job_id=self.store.next_id("jobs"))
            self.store.finish(self.store.claim(0), dict(action="submit", message="Updated"), current)
            self.store.finish(self.store.claim(0), dict(action="approve", message="Reviewed"), current)
            self.assertTrue(self.store.mark_task_merged(task, current))
        self.cmd("experiment", task=task, scenario="Check new format", pass_condition="Readable")
        before = self.cmd("show", task=task)
        history = self.cmd("chat", task=task)
        backlog = self.service.view({"page": "build-hosts"})
        self.assertEqual((backlog["build_slots"], backlog["queued_experiments"]), (0, 3))
        self.assertIsNone(self.store.claim(0))

        skipped = self.cmd("skip-experiment", **request)
        self.assertEqual(skipped, dict(selected, status="done", outcome="skipped", result_revision=old))
        with self.assertRaises(Invalid):
            self.cmd("skip-experiment", **request)
        with self.assertRaises(Invalid):
            self.cmd("retry", job=selected["id"])
        expected = [skipped if turn["id"] == selected["id"] else turn for turn in before["turns"]]
        self.assertEqual(self.cmd("show", task=task), dict(before, turns=expected))
        message, = self.cmd("chat", task=task)[len(history):]
        self.assertEqual((message["speaker"], message["task"], message["job"], message["revision"]),
                         ("user", task, selected["id"], old))
        self.assertIn("Skipped", message["body"])
        self.assertNotEqual(self.service.version("build-hosts"), backlog["version"])
        self.assertEqual(self.service.view({"page": "build-hosts"})["queued_experiments"], 2)
        self.assertEqual(self.cmd("config")["queued_experiments"], 2)
        self.assertEqual(self.service.view({"page": "turns"})["counts"]["queued"], 2)
        self.assertEqual(self.cmd("list", include_merged=True)[0]["turn_summary"],
                         [dict(stage="experiment", status="queued", count=2)])

        self.close_store()
        self.open_store()
        self.assertEqual(self.cmd("chat", task=task), [*history, message])
        self.assertEqual(self.cmd("jobs"), expected)
        with self.store.db:
            for sibling in [turn for turn in expected if turn["status"] == "queued"]:
                claimed = self.store.claim(1)
                self.assertEqual(claimed["id"], sibling["id"])
                self.store.finish(claimed, dict(action="pass", message="Ran"), claimed["revision"])
            self.assertIsNone(self.store.claim(1))
        self.assertEqual(self.store.job(selected["id"]), skipped)

    def test_skip_loses_to_claim_even_after_interrupted_turn_is_requeued(self):
        task = self.submit("Claim first")
        with self.store.db:
            self.store.finish(self.store.claim(0), dict(action="submit", message="Ready"), task["revision"])
            self.store.finish(self.store.claim(0), dict(action="approve", message="Reviewed"), task["revision"])
        self.cmd("experiment", task=task["id"], scenario="Race", pass_condition="Works")
        turn = self.cmd("jobs")[-1]
        request = dict(task=turn["task"], job=turn["id"], revision=turn["revision"])
        self.assertTrue(turn["can_skip"])
        history = self.cmd("chat", task=task["id"])
        # Capacity returns between opening the confirmation and submitting it.
        with self.service.changed, self.store.db:
            claimed = self.store.claim(1)
        with self.assertRaises(Invalid):
            self.cmd("skip-experiment", **request)
        self.assertEqual(self.store.job(turn["id"]), claimed)
        self.close_store()
        self.open_store()
        with self.assertRaises(Invalid):
            self.cmd("skip-experiment", **request)
        self.assertEqual(self.cmd("jobs")[-1], dict(claimed, status="queued"))
        self.assertEqual(self.cmd("chat", task=task["id"]), history)

    def test_skip_rejects_wrong_identity_blocking_distributed_and_reserved_turns(self):
        task = self.submit("Reject invalid skips")
        task_id = task["id"]
        revision = task["revision"]
        other = self.cmd("draft", title="Other task")["id"]
        with self.store.db:
            eligible = self.store.enqueue(task_id, "experiment", revision, "Local", "Works")
            self.store.enqueue(task_id, "experiment", revision, "Blocking", "Works", "implement")
            self.store.enqueue(task_id, "experiment", revision, "SELECT 1", "Works",
                               cluster=dict(deployment="ydb", min_hosts=1, labels=[]))
            reserved = self.store.enqueue(task_id, "experiment", revision, "Reserved", "Works")
            self.store.db.execute("INSERT INTO clusters(id,name,slice,labels) VALUES(1,'fixture','pair','[]')")
            self.store.db.execute("INSERT INTO reservations(cluster,job,run,snapshot) VALUES(1,?,'run','{}')",
                                  (reserved,))
        before = self.service.view({"page": "turns", "task": task_id})
        history = self.cmd("chat", task=task_id)
        self.assertEqual([turn["id"] for turn in before["jobs"] if turn.get("can_skip")], [eligible])
        request = dict(task=task_id, job=eligible, revision=revision)
        invalid = [dict(job=turn["id"]) for turn in before["jobs"] if turn["id"] != eligible]
        invalid.extend([dict(task=other), dict(job=999), dict(job=True), dict(revision=revision[:12]),
                        dict(revision=None), dict(repo="unknown")])
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(Invalid):
                self.cmd("skip-experiment", **{**request, **changes})
        self.assertEqual(self.service.view({"page": "turns", "task": task_id}), before)
        self.assertEqual(self.cmd("chat", task=task_id), history)
        self.assertEqual(self.store.one("SELECT job FROM reservations")["job"], reserved)

    def test_human_design_review_waits_and_rejects_a_stale_approval(self):
        task = self.cmd("draft", title="Review the design with a human", human_design_review=True, experiments=False)
        task_id = task["id"]
        revision = self.cmd("submit", task=task_id)["revision"]
        self.service.start()
        self.wait_idle()
        turns = self.cmd("show", task=task_id)["turns"]
        self.assertEqual([(turn["stage"], turn["status"]) for turn in turns], [
            ("design", "done"), ("design_review", "done"), ("human_design_review", "waiting_input"),
        ])
        proposal = turns[-1]
        self.assertEqual(proposal["revision"], revision)
        self.assertIn("Proposed design", proposal["proposal"])
        self.assertEqual(proposal["request_message"], turns[1]["request_message"])

        self.close_store()
        self.open_store()
        self.cmd("reply", task=task_id, message="Thanks for the draft.")
        with self.assertRaises(Invalid):
            self.cmd("reply", task=task_id, job=proposal["id"], attempt=0, message="Approve")
        self.assertEqual(self.store.job(proposal["id"])["status"], "waiting_input")
        self.cmd("issue", task=task_id, message="Preserve the public interface.")
        with self.assertRaisesRegex(Invalid, "Open issues block"):
            self.cmd("review-design", task=task_id, job=proposal["id"], decision="approve")
        self.cmd("review-design", task=task_id, job=proposal["id"], decision="changes",
                 message="Explain how clients migrate.")
        self.assertEqual(self.store.job(proposal["id"])["outcome"], "changes")

        self.service.start()
        self.wait_idle()
        revised = self.cmd("show", task=task_id)["turns"][-1]
        self.assertEqual((revised["stage"], revised["status"], revised["revision"]),
                         ("human_design_review", "waiting_input", revision))
        self.assertNotEqual(proposal["request_message"], revised["request_message"])
        before = self.cmd("chat", task=task_id)
        with self.assertRaises(Invalid):
            self.cmd("review-design", task=task_id, job=proposal["id"], decision="approve")
        self.assertEqual(self.cmd("chat", task=task_id), before)
        self.assertEqual(self.store.job(revised["id"])["status"], "waiting_input")
        self.assertNotIn("implement", [turn["stage"] for turn in self.cmd("jobs")])

        recorded = self.cmd("review-design", task=task_id, job=revised["id"], decision="approve")
        self.assertEqual((recorded["outcome"], recorded["result_revision"]), ("approve", revision))
        self.wait_idle()
        detail = self.cmd("show", task=task_id)
        implementation, = [turn for turn in detail["turns"] if turn["stage"] == "implement"]
        self.assertEqual(implementation["revision"], revision)
        self.assertIn(f"message #{revised['request_message']}", implementation["request"])
        approval, = [msg for msg in self.cmd("chat", task=task_id) if msg["job"] == revised["id"] and msg["speaker"] == "user"]
        self.assertIn(f"message #{revised['request_message']}", approval["body"])
        self.assertEqual(approval["revision"], revision)
        self.assertEqual(detail["state"], "delivered")

    def test_human_design_review_keeps_proposal_through_experiment_and_sceptic(self):
        task = self.cmd("draft", title="Review after more evidence", human_design_review=True)
        self.cmd("submit", task=task["id"])
        with self.store.db:
            design = self.store.claim(1)
            revision = design["revision"]
            self.store.finish(design, dict(action="submit", message="Review this proposal"), revision)
            review = self.store.claim(1)
            self.store.finish(review, dict(action="experiment", message="Check a constraint", pass_condition="Passes"),
                              revision)
            experiment = self.store.claim(1)
            self.store.finish(experiment, dict(action="pass", message="Constraint checked"), revision)
            resumed = self.store.claim(1)
            self.assertEqual(resumed["request_message"], review["request_message"])
            self.store.finish(resumed, dict(action="changes", message="Consider this cleanup.",
                                            open_issues=["Rename the parser module"]), revision)
            sceptic = self.store.claim(1)
            self.store.finish(sceptic, dict(action="assess", message="Cleanup is unrelated",
                                           verdicts=[dict(decision="reject", issue=None, reason="No effect on the task")]), revision)
        gate = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((gate["stage"], gate["status"], gate["request_message"]),
                         ("human_design_review", "waiting_input", review["request_message"]))
        self.assertIn("Review this proposal", gate["proposal"])

    def test_submit_checks_the_human_review_setting_the_client_saw(self):
        draft = self.cmd("draft", title="Review the current draft", human_design_review=True)
        task_id = draft["id"]
        self.cmd("edit", task=task_id, human_design_review=False)
        with self.assertRaisesRegex(Invalid, "review setting has changed"):
            self.cmd("submit", task=task_id, human_design_review=True)
        self.assertEqual(self.cmd("jobs"), [])
        self.assertEqual(self.cmd("show", task=task_id)["state"], "draft")
        self.cmd("submit", task=task_id, human_design_review=False)
        turn, = self.cmd("jobs")
        self.assertEqual(turn["stage"], "implement")

    def test_filtered_findings_after_restart_route_using_current_open_issues(self):
        candidate = "Rename the parser module"
        for design, human_issue, next_stage in ((True, False, "implement"), (True, True, "design"),
                                               (False, False, None), (False, True, "implement")):
            with self.subTest(design=design, human_issue=human_issue):
                task = self.submit("Update parser", design=design)["id"]
                with self.store.db:
                    author = self.store.claim(1)
                    revision = author["revision"]
                    self.store.finish(author, dict(action="submit", message="Ready"), revision)
                    review = self.store.claim(1)
                    self.store.finish(review, dict(action="changes", message="Consider this rename.",
                                                   open_issues=[candidate]), revision)
                    interrupted = self.store.claim(1)
                self.assertEqual(interrupted["stage"], "sceptic")
                self.assertEqual(self.store.issues(task), [])
                self.close_store()
                self.open_store()
                with self.store.db:
                    sceptic = self.store.claim(1)
                self.assertEqual((sceptic["id"], sceptic["revision"]), (interrupted["id"], revision))
                result, revision = self.runner.run(self.store.context(sceptic), Control())
                if human_issue:
                    self.cmd("issue", task=task, message="Preserve the public interface")
                with self.store.db:
                    self.store.finish(sceptic, result, revision)
                detail = self.cmd("show", task=task)
                self.assertEqual([issue["opener"] for issue in detail["issues"]], ["user"] if human_issue else [])
                verdict, = [m for m in self.store.chat(task) if m["speaker"] == "sceptic"]
                self.assertIn(candidate, verdict["body"])
                self.assertIn(result["verdicts"][0]["reason"], verdict["body"])
                if next_stage:
                    turn = detail["turns"][-1]
                    self.assertEqual((turn["stage"], turn["revision"], turn["status"]), (next_stage, revision, "queued"))
                    if human_issue:
                        self.assertIn(f"#{detail['issues'][0]['id']}", turn["request"])
                else:
                    self.assertEqual((detail["state"], detail["revision"], len(detail["turns"])),
                                     ("delivered", revision, 3))
                self.cmd("delete", task=task)

    def test_local_build_setting_pauses_experiments_and_lets_active_work_finish(self):
        self.cmd("config", allow_local_builds=False)
        task = self.submit("cycle")["id"]
        experiment_started = threading.Event()
        release_experiment = threading.Event()
        run = self.runner.run

        def wait_during_experiment(context, control, record_model):
            if context["turn"]["stage"] == "implement":
                self.assertIs(context["allow_local_builds"], False)
                self.assertEqual(context["build_slots"], 0)
            if context["turn"]["resume_stage"] == "code_review":
                self.assertIs(context["allow_local_builds"], True)
                self.assertEqual(context["build_slots"], 1)
                experiment_started.set()
                self.assertTrue(release_experiment.wait(15))
            return run(context, control, record_model)

        def task_state():
            return self.cmd("show", task=task)

        def build_hosts():
            return self.service.view({"page": "build-hosts"})

        with patch.object(self.runner, "run", side_effect=wait_during_experiment):
            self.service.start()
            try:
                self.wait(lambda: task_state()["turns"][-1]["stage"] == "experiment")
                blocking = task_state()["turns"][-1]
                helper = self.cmd("helper", message="Work can continue while local builds are disabled")
                self.wait(lambda: self.store.job(helper["id"])["status"] == "done")
                self.assertEqual(self.store.job(blocking["id"])["attempts"], 0)
                paused = build_hosts()
                self.assertEqual((paused["build_slots"], paused["queued_experiments"]), (1, 1))
                self.assertEqual(self.cmd("config"), paused["config"])
                self.assertEqual(paused["config"]["queued_experiments"], 1)

                enabled = self.cmd("config", allow_local_builds=True)
                self.assertEqual((enabled["active_experiments"], enabled["queued_experiments"]), (0, 1))
                self.assertTrue(experiment_started.wait(15), task_state()["turns"])
                disabled = self.cmd("config", allow_local_builds=False)
                self.assertIs(disabled["allow_local_builds"], False)
                self.assertEqual((disabled["build_slots"], disabled["active_experiments"],
                                  disabled["queued_experiments"]), (1, 1, 0))
                self.assertEqual(build_hosts()["active_experiments"], 1)
            finally:
                release_experiment.set()
            self.wait(lambda: task_state()["state"] == "delivered")
            self.assertEqual(self.store.job(blocking["id"])["outcome"], "pass")
            followup = task_state()["turns"][-1]
            self.assertEqual((followup["stage"], followup["status"]), ("experiment", "queued"))

            self.cmd("config", allow_local_builds=True)
            self.wait_idle()
            self.assertEqual(self.store.job(followup["id"])["outcome"], "pass")
            self.assertEqual(self.cmd("config")["active_experiments"], 0)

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
                         ["design", "design_review", "implement", "code_review", "sceptic", "implement", "code_review"])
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
        self.assertIsNone(helper["model_info"])
        self.cmd("config", models={"author": "author-test", "reviewer": "review-test",
                                   "sceptic": "sceptic-test", "experimenter": "build-test", "helper": "--helper-test"},
                 reasoning_efforts={"reviewer": "high", "helper": "low"},
                 fast_modes={"author": True, "helper": False})

        log = self.root / "models.jsonl"
        with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LOG": str(log)}):
            self.service.start()
            self.wait_idle()
            self.cmd("config", models={"helper": " "}, reasoning_efforts={"helper": None}, fast_modes={"helper": None})
            default_helper = self.cmd("helper", repo="other", message="Use the default helper")
            self.wait_idle()

        state = self.cmd("show", task=task["id"])
        self.assertEqual(state["state"], "delivered", state["turns"])
        models_by_stage = {"design": "author-test", "implement": "author-test", "design_review": "review-test",
                           "code_review": "review-test", "sceptic": "sceptic-test", "experiment": "build-test"}
        self.assertEqual({turn["stage"] for turn in state["turns"]}, set(models_by_stage))
        expected = {}
        for turn in state["turns"]:
            model = models_by_stage[turn["stage"]]
            flags = [f"--model={model}"]
            info = {"model": model, "reasoning_effort": None, "fast_mode": None}
            if model == "author-test":
                flags.append('service_tier="fast"')
                info["fast_mode"] = True
            elif model == "review-test":
                flags.append('model_reasoning_effort="high"')
                info["reasoning_effort"] = "high"
            self.assertEqual(turn["model_info"], info)
            expected[turn["id"]] = flags
        expected[helper["id"]] = ["--model=--helper-test", 'model_reasoning_effort="low"', 'features.fast_mode=false']
        expected[default_helper["id"]] = []
        actual = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(actual), len(expected))
        self.assertEqual(dict(actual), expected)
        self.assertTrue(all(turn["status"] == "done" for turn in self.cmd("jobs")))
        helper_replies = [msg for msg in self.service.view({"page": "helper"})["helper"] if msg["speaker"] == "helper"]
        self.assertEqual([msg["model_info"] for msg in helper_replies], [
            {"model": "--helper-test", "reasoning_effort": "low", "fast_mode": False},
            {"model": None, "effective_model": "listed-fast", "reasoning_effort": None, "fast_mode": None,
             "effective_fast_mode": False},
        ])

    def test_discussion_keeps_each_attempts_model_settings_after_a_resume_and_restart(self):
        first = {"model": "first", "reasoning_effort": "high", "fast_mode": True}
        second = {"model": "second", "reasoning_effort": None, "fast_mode": False}
        self.cmd("config", models={"author": "first"}, reasoning_efforts={"author": "high"},
                 fast_modes={"author": True})
        task = self.submit("question")["id"]
        run = self.runner.run

        def reconfigure_while_running(context, control, record_model):
            self.cmd("config", models={"author": "second"}, reasoning_efforts={"author": None},
                     fast_modes={"author": False})
            return run(context, control, record_model)

        with patch.object(self.runner, "run", side_effect=reconfigure_while_running):
            self.service.start()
            self.wait_idle()
        turn, = self.cmd("show", task=task)["turns"]
        self.assertEqual((turn["status"], turn["model_info"]), ("waiting_input", first))
        self.cmd("reply", task=task, job=turn["id"], attempt=1, message="use blue")
        self.wait_idle()
        self.close_store()
        self.open_store()
        author = self.cmd("show", task=task)["turns"][0]
        self.assertEqual((author["id"], author["attempts"], author["model_info"]), (turn["id"], 2, second))
        history = self.service.view({"page": "tasks", "task": task})["thread"]
        self.assertEqual([msg["model_info"] for msg in history if msg["speaker"] == "author"], [first, second])
        self.assertTrue(all(msg["model_info"] is None for msg in history if msg["speaker"] in ("user", "scheduler")))

    def test_exec_reports_each_attempts_inherited_model_and_preserves_it_on_replies(self):
        (self.repo / ".fake-codex-model").write_text("checkout-first")
        git(self.repo, "add", ".fake-codex-model")
        git(self.repo, "commit", "-qm", "Configure the checkout model")
        task = self.submit("question")["id"]
        log = self.root / "launches.jsonl"
        invoke = self.runner.invoke

        def change_default_before_exec(path, temp, context, *args):
            running, = self.cmd("show", task=task)["turns"]
            self.assertEqual(running["status"], "running")
            self.assertNotIn("effective_model", running["model_info"])
            # The config can change before exec opens it. Attribute the actual launch.
            (path / ".fake-codex-model").write_text("checkout-second")
            return invoke(path, temp, context, *args)

        with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LOG": str(log)}):
            with patch.object(self.runner, "invoke", side_effect=change_default_before_exec):
                self.service.start()
                self.wait_idle()
            turn, = self.cmd("show", task=task)["turns"]
            self.assertEqual(turn["status"], "waiting_input")
            self.assertEqual(turn["model_info"]["effective_model"], "checkout-second")
            self.close_store()
            self.open_store()
            path = self.ws.state / "worktrees" / str(task)
            (path / ".fake-codex-model").write_text("checkout-third")
            self.cmd("reply", task=task, job=turn["id"], attempt=1, message="use blue")
            self.service.start()
            self.wait_idle()
        author = self.cmd("show", task=task)["turns"][0]
        self.assertEqual(author["attempts"], 2)
        history = self.service.view({"page": "tasks", "task": task})["thread"]
        model_info = [msg["model_info"] for msg in history if msg["speaker"] == "author"]
        self.assertEqual([info["effective_model"] for info in model_info], ["checkout-second", "checkout-third"])
        self.assertTrue(all(info["model"] is None for info in model_info))
        self.assertEqual(author["model_info"], model_info[-1])
        launches = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([flags for job, flags in launches if job == turn["id"]], [[], []])
        self.assertTrue(all("model_info" not in msg for msg in self.store.context(author)["thread"]))

    def test_inherited_helper_uses_exec_identity_and_runs_without_a_startup_report(self):
        log = self.root / "launches.jsonl"
        with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LOG": str(log), "CODEX_API_KEY": "test-key"}):
            self.assertEqual(self.cmd("model-catalog")["defaults"]["model"], "listed-fast")
            first = self.cmd("helper", message="Use the execution credential's model")
            self.service.start()
            self.wait_idle()
            with patch.dict(os.environ, {"ZAVOD_TEST_NO_MODEL_REPORT": "1"}):
                second = self.cmd("helper", message="Use Codex without model attribution")
                self.wait_idle()
        info = [msg["model_info"] for msg in self.cmd("chat") if msg["speaker"] == "helper"]
        self.assertEqual([item.get("effective_model") for item in info], ["api-default", None])
        self.assertTrue(all(item["model"] is None for item in info))
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()],
                         [[first["id"], []], [second["id"], []]])

    def test_role_settings_override_legacy_profile_and_keep_its_model(self):
        profile = {"model": "profile-model", "model_reasoning_effort": "medium", "service_tier": "flex",
                   "features": {"fast_mode": True}}
        config = {"model": "root-model", "model_reasoning_effort": "low", "service_tier": "fast",
                  "profile": "legacy.checkout", "profiles": {"legacy.checkout": profile}}
        config_path = self.repo / ".fake-codex-legacy-profile"
        config_path.write_text(json.dumps(config))
        self.cmd("config", reasoning_efforts={"helper": "high"}, fast_modes={"helper": True})
        first = self.cmd("helper", message="Apply the role's settings over the legacy profile")
        self.service.start()
        self.wait_idle()
        self.assertEqual(self.store.job(first["id"])["model_info"], {
            "model": None, "reasoning_effort": "high", "fast_mode": True,
            "effective_model": "profile-model", "effective_reasoning_effort": "high", "effective_fast_mode": True,
        })

        def verify_flex(stderr):
            settings = reported_model_settings(stderr)
            stderr.seek(0)
            self.assertIn(b"service_tier: Some(Flex),", stderr.read())
            return settings

        self.cmd("config", fast_modes={"helper": False})
        with patch("zavod.runner.reported_model_settings", side_effect=verify_flex):
            flex = self.cmd("helper", message="Keep the profile's flex tier when Fast mode is Off")
            self.wait_idle()
        self.assertIs(self.store.job(flex["id"])["model_info"]["effective_fast_mode"], False)

        profile["service_tier"] = "fast"
        config_path.write_text(json.dumps(config))
        second = self.cmd("helper", message="Disable the profile's fast tier on a fast/flex-only CLI")
        self.wait_idle()
        self.assertEqual(self.store.job(second["id"])["model_info"], {
            "model": None, "reasoning_effort": "high", "fast_mode": False,
            "effective_model": "profile-model", "effective_reasoning_effort": "high", "effective_fast_mode": False,
        })

        profile["features"]["fast_mode"] = False
        config_path.write_text(json.dumps(config))
        self.cmd("config", fast_modes={"helper": True})
        third = self.cmd("helper", message="Report the effective tier when the profile disables Fast mode")
        self.wait_idle()
        info = self.store.job(third["id"])["model_info"]
        self.assertIs(info["fast_mode"], True)
        self.assertIs(info["effective_fast_mode"], False)
        self.assertTrue(all(turn["status"] == "done" for turn in self.cmd("jobs")))

    def test_halt_reaps_a_stalled_profile_query_before_resuming_the_turn(self):
        self.cmd("config", reasoning_efforts={"helper": "high"})
        turn = self.cmd("helper", message="Apply the configured effort")
        started = self.root / "profile-probe"
        os.mkfifo(started)
        with (
            os.fdopen(os.open(started, os.O_RDWR), "rb", buffering=0) as reader,
            selectors.DefaultSelector() as selector,
            patch.dict(os.environ, {"ZAVOD_TEST_STALLED_CONFIG": str(started)}),
            patch("zavod.codex_rpc.QUERY_TIMEOUT", 60),
        ):
            selector.register(reader, selectors.EVENT_READ)
            self.service.start()
            self.assertTrue(selector.select(5), "Codex did not start the profile query")
            pid = int(reader.read(64))
            self.cmd("halt")
            self.wait(lambda: not self.service.active)
            self.assertEqual(self.store.job(turn["id"])["status"], "queued")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.cmd("resume")
        self.wait_idle()
        self.assertEqual((self.store.job(turn["id"])["status"], self.store.job(turn["id"])["attempts"]), ("done", 2))

    def server_update_fixture(self):
        source = self.make_repo("server")
        package = source / "zavod"
        package.mkdir()
        (package / "server.py").write_text("# original\n")
        shutil.copyfile(guard.__file__, package / "guard.py")
        git(source, "add", "zavod")
        git(source, "commit", "-qm", "original")
        remote = self.root / "upstream"
        git(source, "clone", "-q", str(source), str(remote))
        git(source, "remote", "add", "origin", "git@github.com:example/Zavod.git")
        (remote / "zavod/server.py").write_text("# updated\n")
        git(remote, "mv", "zavod/guard.py", "zavod/renamed_guard.py")
        git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "update")
        helper = patch.object(guard, "__file__", str(package / "guard.py"))
        helper.start()
        self.addCleanup(helper.stop)
        location = patch("zavod.server_info.__file__", str(package / "server_info.py"))
        location.start()
        self.addCleanup(location.stop)
        self.close_store()
        self.open_store()
        shutdowns = []
        server = SimpleNamespace(service=self.service, token="test", restart_requested=False,
                                 restart_lock=threading.Lock(), shutdown=lambda: shutdowns.append(True))
        config = self.post("view")["config"]
        self.assertEqual(config["server_update_project"], "github.com/example/Zavod")
        return source, remote, server, shutdowns, config["server_started_at"]

    def test_update_server_fast_forwards_only_its_own_main_before_restart(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        tip = git(remote, "rev-parse", "HEAD")
        managed_head = git(self.repo, "rev-parse", "HEAD")
        self.service.start()

        def fetch(checkout, *args, **options):
            self.assertEqual(checkout, source)
            self.assertEqual(transport_endpoint(options["environment"]), "git@github.com:example/Zavod.git")
            self.assertFalse(server.restart_requested)
            self.post("restart", 400, server=server)
            return git_with_bare_remote(remote, checkout, *args, **options)

        with patch("zavod.repositories.network_git", fetch):
            result = self.post("update-server", 202, server=server, server_started_at=started, repo=str(self.repo))
        self.assertEqual(result, {"restarting": True, "revision": tip})
        self.assertTrue(server.restart_requested)
        self.assertEqual(shutdowns, [True])
        self.assertEqual(git(source, "rev-parse", "main"), tip)
        self.assertEqual((source / "zavod/server.py").read_text(), "# updated\n")
        self.assertFalse((source / "zavod/guard.py").exists())
        self.assertEqual(git(source, "for-each-ref", VERIFIED_FETCH_REF_PREFIX), "")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), managed_head)
        self.service.close()
        self.close_store()
        self.open_store()
        self.assertEqual(self.cmd("config")["server_revision"], tip)

    def test_update_server_recovers_lost_commit_acknowledgement_after_guard_rename(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        tip = git(remote, "rev-parse", "HEAD")

        @contextmanager
        def lose_acknowledgement(*args):
            with prepare_ref_update(*args):
                yield
            raise Invalid("Lost commit acknowledgement")

        with (patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)),
              patch("zavod.repositories.prepare_ref_update", lose_acknowledgement)):
            result = self.post("update-server", 202, server=server, server_started_at=started)
        self.assertEqual(result, {"restarting": True, "revision": tip})
        self.assertEqual(shutdowns, [True])
        self.assertEqual(git(source, "rev-parse", "HEAD"), tip)
        self.assertEqual(git(source, "status", "--porcelain"), "")
        self.assertEqual(git(source, "for-each-ref", VERIFIED_FETCH_REF_PREFIX), "")

    def test_update_server_retries_after_an_edit_during_guard_replacement(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        task = self.submit("Unrelated local change")
        tip = git(remote, "rev-parse", "HEAD")
        entry = source / "zavod/server.py"
        update = partial(self.post, "update-server", server=server, server_started_at=started)

        def publish_then_edit(*args):
            repositories.publish_checkout(*args)
            entry.write_text("# local edit\n")

        with patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)):
            with patch("zavod.server_info.publish_checkout", publish_then_edit):
                update(400)
            self.assertEqual(shutdowns, [])
            self.assertEqual(git(source, "rev-parse", "HEAD"), tip)
            self.assertEqual(entry.read_text(), "# local edit\n")
            # The old process still schedules turns while the operator resolves the edit.
            self.service.start()
            self.wait_idle()
            detail = self.cmd("show", task=task["id"])
            self.assertEqual(detail["state"], "delivered", detail["turns"])
            self.assertEqual(git(self.repo, "show", detail["branch"] + ":feature"), "implemented")
            git(source, "restore", "zavod/server.py")
            self.assertEqual(update(202), {"restarting": True, "revision": tip})
        self.assertEqual(shutdowns, [True])

    def test_update_server_checks_for_edits_after_fetch_ref_cleanup(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        tip = git(remote, "rev-parse", "HEAD")
        entry = source / "zavod/server.py"
        hook = source / git(source, "rev-parse", "--git-path", "hooks/reference-transaction")
        hook.write_text(
            "#!/bin/sh\n"
            '[ "$1" = committed ] || exit 0\n'
            "while read -r old new ref; do\n"
            '  case "$new" in *[!0]*) continue;; esac\n'
            '  case "$ref" in refs/zavod/fetch/*) echo "# local edit" > zavod/server.py;; esac\n'
            "done\n")
        hook.chmod(0o700)
        update = partial(self.post, "update-server", server=server, server_started_at=started)
        with patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)):
            # The first attempt fast-forwards main. The retry starts at the same tip.
            for _ in range(2):
                update(400)
                self.assertEqual(git(source, "rev-parse", "HEAD"), tip)
                self.assertEqual(git(source, "for-each-ref", VERIFIED_FETCH_REF_PREFIX), "")
                self.assertEqual(entry.read_text(), "# local edit\n")
                self.assertFalse(server.restart_requested)
                self.assertFalse(self.service.closing)
                self.assertEqual(shutdowns, [])
                git(source, "restore", "zavod/server.py")
            hook.unlink()
            self.assertEqual(update(202), {"restarting": True, "revision": tip})
        self.assertEqual(shutdowns, [True])

    def test_update_server_rejects_hidden_edits_before_and_during_fetch(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        original = git(source, "rev-parse", "HEAD")
        # A fast-forward that leaves server.py alone need not conflict with its hidden edit.
        git(remote, "restore", "--source=HEAD^", "zavod/server.py")
        git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "keep entry")
        entry = source / "zavod/server.py"
        update = partial(self.post, "update-server", server=server, server_started_at=started)

        def fetch_then_edit(checkout, *args, **options):
            result = git_with_bare_remote(remote, checkout, *args, **options)
            git(source, "update-index", "--skip-worktree", "zavod/server.py")
            entry.write_text("# hidden edit\n")
            return result

        git(source, "update-index", "--assume-unchanged", "zavod/server.py")
        entry.write_text("# hidden edit\n")
        self.assertEqual(git(source, "status", "--porcelain"), "")
        with patch("zavod.repositories.network_git", wraps=partial(git_with_bare_remote, remote)) as fetch:
            update(400)
            fetch.assert_not_called()
        self.assertEqual(entry.read_text(), "# hidden edit\n")
        git(source, "update-index", "--no-assume-unchanged", "zavod/server.py")
        git(source, "restore", "zavod/server.py")

        def reject_during_fetch():
            with patch("zavod.repositories.network_git", fetch_then_edit):
                update(400)
            self.assertEqual(git(source, "rev-parse", "HEAD"), original)
            self.assertEqual(git(source, "status", "--porcelain"), "")
            self.assertEqual(entry.read_text(), "# hidden edit\n")
            self.assertFalse(server.restart_requested)
            self.assertFalse(self.service.closing)
            self.assertEqual(shutdowns, [])
            git(source, "update-index", "--no-skip-worktree", "zavod/server.py")
            git(source, "restore", "zavod/server.py")

        reject_during_fetch()
        git(remote, "reset", "--hard", original)
        reject_during_fetch()
        with patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)):
            self.assertEqual(update(202), {"restarting": True, "revision": original})
        self.assertEqual(shutdowns, [True])

    def test_update_server_retries_a_failed_fetch_and_restarts_when_current(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        git(remote, "reset", "--hard", "HEAD^")
        update = partial(self.post, "update-server", server=server, server_started_at=started)
        with (self.service.repository_locks[str(source)],
              patch("zavod.repositories.network_git", side_effect=AssertionError)):
            update(400)
        with patch("zavod.repositories.network_git", side_effect=GitRemoteTimeout("Timed out")):
            update(400)
        self.assertFalse(server.restart_requested)
        self.assertEqual(shutdowns, [])
        with patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)):
            self.assertEqual(update(202), {"restarting": True, "revision": git(source, "rev-parse", "HEAD")})
        self.assertEqual(shutdowns, [True])

    def test_update_server_rejects_stale_or_unsafe_updates_without_restarting(self):
        source, remote, server, shutdowns, started = self.server_update_fixture()
        original = git(source, "rev-parse", "main")
        entry = source / "zavod/server.py"
        update = partial(self.post, "update-server", 400, server=server, server_started_at=started)
        with patch("zavod.repositories.network_git", side_effect=AssertionError):
            self.post("update-server", 401, headers={"Authorization": ""}, server=server, server_started_at=started)
            update(server_started_at="previous process")
            git(source, "remote", "set-url", "origin", "https://github.com/other/Zavod.git")
            update()
            git(source, "remote", "set-url", "origin", "git@github.com:example/Zavod.git")
            entry.write_text("# local edit\n")
            update()
            self.assertEqual(entry.read_text(), "# local edit\n")
            git(source, "restore", "zavod/server.py")

        def switch_during_fetch(checkout, *args, **options):
            result = git_with_bare_remote(remote, checkout, *args, **options)
            git(source, "switch", "-qc", "other")
            return result

        with patch("zavod.repositories.network_git", switch_during_fetch):
            update()
        self.assertEqual(git(source, "branch", "--show-current"), "other")
        self.assertEqual(git(source, "rev-parse", "HEAD"), original)
        self.assertEqual(git(source, "rev-parse", "main"), original)
        git(source, "switch", "-q", "main")
        git(source, "commit", "--allow-empty", "-qm", "diverge")
        local = git(source, "rev-parse", "HEAD")
        with patch("zavod.repositories.network_git", partial(git_with_bare_remote, remote)):
            update()
        self.assertEqual(git(source, "rev-parse", "HEAD"), local)
        self.assertFalse(server.restart_requested)
        self.assertEqual(shutdowns, [])
        self.assertEqual(self.post("view")["config"]["server_started_at"], started)

    def test_server_reports_the_revision_of_its_checkout_at_startup(self):
        source = self.make_repo("server")
        (source / "zavod").mkdir()
        (source / "zavod" / "server.py").write_text("# server entry point\n")
        git(source, "add", "zavod/server.py")
        git(source, "commit", "-qm", "add server entry point")
        checkout = self.root / "server-worktree"
        git(source, "worktree", "add", "--detach", str(checkout))
        startup_head = git(checkout, "rev-parse", "HEAD")
        package = checkout / "zavod"
        (package / "server.py").write_text("# local changes\n")
        empty_objects = self.root / "empty-objects"
        empty_objects.mkdir()
        with patch("zavod.server_info.__file__", str(package / "server_info.py")):
            self.close_store()
            before = datetime.now(timezone.utc)
            with patch.dict(os.environ, {"GIT_OBJECT_DIRECTORY": str(empty_objects)}):
                self.open_store()
            self.service.start()
            snapshot = self.service.view({})
            config = snapshot["config"]
            started = datetime.fromisoformat(config["server_started_at"])
            self.assertEqual(started.tzinfo, timezone.utc)
            self.assertLessEqual(before, started)
            self.assertLessEqual(started, datetime.now(timezone.utc))
            self.assertEqual(config["server_revision"], startup_head)

            git(checkout, "commit", "--allow-empty", "-qm", "advance the server checkout")
            next_head = git(checkout, "rev-parse", "HEAD")
            self.assertNotEqual(next_head, startup_head)
            self.assertEqual(self.cmd("config"), config)
            self.assertEqual(self.service.view({}), snapshot)

            self.close_store()
            self.open_store()
            restarted = self.cmd("config")
            self.assertEqual(restarted["server_revision"], next_head)
            self.assertNotEqual(restarted["server_started_at"], config["server_started_at"])

    def test_unstamped_package_in_unrelated_checkout_has_no_revision(self):
        package = self.repo / "zavod"
        package.mkdir()
        (package / "server.py").write_text("# unpacked server entry point\n")
        # Even adding the file to the index cannot identify it with this commit.
        git(self.repo, "add", "zavod/server.py")
        with patch("zavod.server_info.__file__", str(package / "server_info.py")):
            self.close_store()
            self.open_store()
            self.service.start()
            self.assertIsNone(self.cmd("config")["server_revision"])
            self.assertIsNone(self.service.view({})["config"]["server_revision"])

    def test_server_starts_with_and_without_packaged_revision_metadata(self):
        # An unpacked copy inside a managed repository has no revision of its own.
        package = self.repo / "unpacked" / "zavod"
        package.mkdir(parents=True)
        stamp = package / "_build_revision"
        revision = git(self.repo, "rev-parse", "HEAD")
        with patch("zavod.server_info.__file__", str(package / "server_info.py")):
            for contents, expected in ((None, None), ("", None), ("invalid", None), (revision, revision)):
                with self.subTest(contents=contents):
                    if contents is not None:
                        stamp.write_text(contents + "\n")
                    self.close_store()
                    self.open_store()
                    self.service.start()
                    self.assertEqual(self.cmd("config")["server_revision"], expected)
                    self.assertIsNone(self.cmd("config")["server_update_project"])

    def test_model_settings_are_persistent_and_invalid_updates_are_atomic(self):
        self.cmd("config", models={"author": " provider/author:v2 ", "reviewer": "review-test"})
        configured = self.cmd("config")
        self.assertEqual(configured["models"], {"author": "provider/author:v2", "reviewer": "review-test",
                                                "sceptic": None, "experimenter": None, "helper": None, "prorab": None})
        for invalid in (None, [], {"implement": "wrong-key"}, {"helper": 3}, {"helper": "two words"},
                        {"reviewer": "bad\0id"}, {"reviewer": "bad\ud800id"},
                        {"author": "changed", "reviewer": True}):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.cmd("config", limit=2, models=invalid)
            self.assertEqual(self.cmd("config"), configured)

        self.close_store()
        self.open_store()
        restarted = self.cmd("config")
        self.assertEqual(restarted, {**configured, "server_started_at": restarted["server_started_at"]})
        models = self.cmd("config", models={"author": None, "helper": "helper-test"})["models"]
        self.assertEqual(models, {**configured["models"], "author": None, "helper": "helper-test"})

    def test_mixed_issue_decisions_share_the_exact_review_message_across_resume(self):
        task = self.submit("Review the interfaces")["id"]
        self.cmd("issue", task=task, message="Check the old interface")
        user_issue, = self.store.issues(task)
        with self.store.db:
            reviewer_issue = self.store.new_issue(task, "reviewer", "Check the proposed interface")
            author = self.store.claim(1)
            self.store.finish(author, {"action": "submit", "message": "Ready for review"}, author["revision"])
            review = self.store.claim(1)
            feedback = "Verified both interface contracts. Which interface should be the default?"
            self.store.finish(review, {"action": "input", "message": feedback, "input_options": ["Old", "New"],
                                       "resolve_issues": [user_issue["id"]], "dismiss_issues": [reviewer_issue]},
                              review["revision"])

        self.close_store()
        self.open_store()
        snapshot = self.service.view({"task": task})
        resolved, dismissed = snapshot["detail"]["issues"]
        self.assertEqual((resolved["id"], resolved["state"]), (user_issue["id"], "resolved"))
        self.assertEqual((dismissed["id"], dismissed["state"]), (reviewer_issue, "dismissed"))
        messages = {entry["id"]: entry for entry in snapshot["thread"]}
        shared = messages[resolved["decision_message"]]
        self.assertEqual(dismissed["decision_message"], shared["id"])
        self.assertEqual((shared["job"], shared["speaker"]), (review["id"], "reviewer"))
        self.assertIn(feedback, shared["body"])
        self.assertEqual(sum(entry["body"].count(feedback) for entry in messages.values()), 1)
        for issue in (resolved, dismissed):
            transition = f"Issue #{issue['id']} {issue['state']}"
            event, = (entry for entry in messages.values() if transition in entry["body"])
            self.assertEqual((event["speaker"], event["job"]), ("reviewer", review["id"]))
            self.assertIn(f"message #{shared['id']}", event["body"])

        self.cmd("reply", task=task, job=review["id"], attempt=review["attempts"], message="New")
        self.cmd("issue", task=task, message="Verify the new default")
        last_issue = self.store.issues(task)[-1]["id"]
        with self.store.db:
            resumed = self.store.claim(1)
            self.assertEqual(resumed["id"], review["id"])
            self.assertEqual(prompt(self.store.context(resumed)).count(feedback), 1)
            approval = "Verified the new default."
            self.store.finish(resumed, {"action": "approve", "message": approval, "resolve_issues": [last_issue]},
                              resumed["revision"])
        final = self.service.view({"task": task})
        self.assertEqual(final["detail"]["state"], "delivered")
        first, second, last = final["detail"]["issues"]
        self.assertEqual((first["decision_message"], second["decision_message"]), (shared["id"], shared["id"]))
        last_message, = (entry for entry in final["thread"] if entry["id"] == last["decision_message"])
        self.assertNotEqual(last_message["id"], shared["id"])
        self.assertEqual((last_message["body"], last_message["job"]), (f"[approve] {approval}", resumed["id"]))

    def test_experiment_context_refers_to_the_review_that_requested_it(self):
        task = self.submit("Verify the remaining boundary case")["id"]
        scenario = "Both fixes look correct. Exercise empty input before approval."
        with self.store.db:
            issues = [self.store.new_issue(task, "user", body) for body in ("Check encoding", "Check parsing")]
            author = self.store.claim(1)
            self.store.finish(author, {"action": "submit", "message": "Ready for review"}, author["revision"])
            review = self.store.claim(1)
            self.store.finish(review, {"action": "experiment", "message": scenario, "resolve_issues": issues,
                                       "pass_condition": "Empty input is accepted"}, review["revision"])
            experiment = self.store.claim(1)

        context = self.store.context(experiment)
        decision, = {issue["decision_message"] for issue in context["issues"]}
        self.assertEqual(context["turn"]["request_message"], decision)
        self.assertEqual(prompt(context).count(scenario), 1)
        self.assertEqual(self.cmd("jobs")[-1]["request"], scenario)
        self.cmd("delete", task=task)

    def test_human_issue_decisions_keep_each_reason_verbatim(self):
        task = self.cmd("draft", title="Operator decisions")["id"]
        self.cmd("issue", task=task, message="First finding")
        self.cmd("issue", task=task, message="Second finding")
        first, second = self.store.issues(task)
        with self.assertRaises(Invalid):
            self.cmd("resolve", task=task, issue=first["id"], reason=" \n ")
        decisions = [(first["id"], "resolve", "resolved", "  Rechecked both cases.\n  All passed.\n"),
                     (second["id"], "dismiss", "dismissed", "\nRequirement withdrawn: see #12.  ")]
        for issue, command, _, reason in decisions:
            self.cmd(command, task=task, issue=issue, reason=reason)
        snapshot = self.service.view({"task": task})
        messages = {entry["id"]: entry for entry in snapshot["thread"]}
        for issue, (issue_id, _, state, reason) in zip(snapshot["detail"]["issues"], decisions, strict=True):
            event = messages[issue["decision_message"]]
            self.assertEqual((issue["id"], issue["state"]), (issue_id, state))
            self.assertEqual((event["speaker"], event["job"]), ("user", None))
            self.assertEqual(event["body"], f"Issue #{issue_id} {state}: {reason}")
        self.assertEqual(self.cmd("delete", task=task), {"id": task})
        self.assertEqual(self.store.chat(task), [])

    def test_issue_dismissal_belongs_to_opener_and_approval_race(self):
        draft = self.cmd("draft", title="issue", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])["id"]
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
        self.assertEqual([turn["stage"] for turn in turns], ["implement", "code_review", "implement"])
        self.assertEqual((turns[-1]["stage"], turns[-1]["status"]), ("implement", "queued"))
        self.assertEqual(self.store.task(task)["state"], "active")

    def test_list_includes_saved_merge_modes_after_delivery(self):
        manual = self.submit("Manual")
        self.review_delivery(manual["id"], commits=0)
        automatic = self.submit("Automatic")
        self.cmd("enable-auto-merge", task=automatic["id"])
        with self.store.db:
            for action in ("submit", "approve"):
                turn = self.store.claim(1)
                self.store.finish(turn, {"action": action, "message": action}, turn["revision"])
            self.store.finish_auto_merge(self.store.claim(1), "skipped")
        self.cmd("add-repo", path=str(self.make_repo("other")))
        self.cmd("draft", repo="other", title="Separate draft")

        rows = self.cmd("list", repo="source")
        self.assertEqual([(row["id"], row["state"], row["auto_merge"]) for row in rows], [
            (manual["id"], "delivered", 0), (automatic["id"], "delivered", 1),
        ])
        with self.store.db:
            self.store.mark_task_merged(manual["id"], manual["revision"])
        self.assertEqual(self.cmd("list", repo="source"), [rows[1]])
        merged, delivered = self.cmd("list", repo="source", include_merged=True)
        self.assertEqual(merged, dict(rows[0], state="merged"))
        self.assertEqual(delivered, rows[1])

    def test_list_pairs_earliest_queued_merge_deadline_with_its_reason(self):
        task = self.submit("Publish")
        self.cmd("add-repo", path=str(self.make_repo("other")))
        self.cmd("draft", repo="other", title="Separate draft")

        def listed():
            row, = self.cmd("list", repo="source")
            return row.get("deferred_auto_merge")

        with patch("zavod.store.time", return_value=100) as clock, self.store.db:
            self.store.defer_publication(self.store.claim(1), 600, "Other work")
            self.store.enqueue(task["id"], "auto_merge", task["revision"])
            self.assertIsNone(listed())
            first = self.store.claim(1)
            self.store.defer_publication(first, 400, "Checkout busy")
            self.store.enqueue(task["id"], "auto_merge", task["revision"])
            second = self.store.claim(1)
            self.store.defer_publication(second, 200, "GitHub rate limit")
            self.assertEqual(listed(), {"retry_at": 200, "reason": "GitHub rate limit"})
            other, = self.cmd("list", repo="other")
            self.assertNotIn("deferred_auto_merge", other)

            clock.return_value = 201
            self.assertEqual(listed(), {"retry_at": 200, "reason": "GitHub rate limit"})
            retry = self.store.claim(1)
            self.assertEqual(retry["id"], second["id"])
            self.store.save_auto_merge_destination(retry, {}, retry_at=500, reason="Later rate limit")
            self.assertEqual(listed(), {"retry_at": 400, "reason": "Checkout busy"})
            self.store.defer_publication(retry, 300, "Shorter wait")
            clock.return_value = 400
            self.store.finish_auto_merge(self.store.claim(1), "skipped")
            self.assertEqual(listed(), {"retry_at": 500, "reason": "Later rate limit"})
            self.store.save_auto_merge_destination(retry, {}, retry_at=500, reason="Updated reason")
            self.assertEqual(listed(), {"retry_at": 500, "reason": "Updated reason"})

    def test_task_lists_summarize_all_outstanding_turns(self):
        task = self.submit("Review a change")["id"]
        with self.store.db:
            author = self.store.claim(1)
            self.store.finish(author, {"action": "submit", "message": "Ready"}, author["revision"])
            review = self.store.claim(1)
            self.store.finish(review, {"action": "input", "message": "Which format?", "input_options": ["A", "B"]},
                              review["revision"])
        failed = self.cmd("helper", task=task, message="Check a dependency")
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='failed' WHERE id=?", (failed["id"],))
        for message in ("Explain the change", "Inspect the result", "Summarize"):
            self.cmd("helper", task=task, message=message)
        with self.store.db:
            self.store.claim(1)
        self.cmd("helper", repo="source", message="General question")
        self.cmd("add-repo", path=str(self.make_repo("other")))
        draft = self.cmd("draft", repo="other", title="Separate draft")

        listed, other = self.service.view({"page": "tasks", "task": draft["id"]})["tasks"]
        inbox = {"page": "tasks", "prefer_attention": True}
        self.assertEqual(self.service.view(inbox)["detail"]["id"], task)
        self.assertEqual(self.service.view({**inbox, "repo": "other"})["detail"]["id"], draft["id"])
        self.assertEqual(self.service.view({**inbox, "exact_task": True, "task": draft["id"]})["detail"]["id"],
                         draft["id"])
        self.assertEqual(self.service.view({"page": "tasks"})["detail"]["id"], draft["id"])
        self.assertEqual((other["id"], other["turn_summary"]), (draft["id"], []))
        self.assertEqual(self.service.view({"page": "tasks", "repo": "source"})["tasks"], [listed])
        self.assertEqual((listed["id"], listed["state"], listed["waiting_input"]), (task, "active", 1))
        self.assertEqual(listed["turn_summary"], [
            {"stage": "code_review", "status": "waiting_input", "count": 1},
            {"stage": "help", "status": "failed", "count": 1},
            {"stage": "help", "status": "running", "count": 1},
            {"stage": "help", "status": "queued", "count": 2},
        ])
        self.cmd("reply", task=task, job=review["id"], attempt=review["attempts"], message="A")
        self.assertEqual(self.service.view(inbox)["detail"]["id"], task)
        self.cmd("retry", job=failed["id"])
        self.assertEqual(self.service.view(inbox)["detail"]["id"], draft["id"])
        retried, = self.cmd("list", repo="source")
        self.assertEqual(retried["waiting_input"], 0)
        self.assertEqual(retried["turn_summary"], [
            {"stage": "code_review", "status": "queued", "count": 1},
            {"stage": "help", "status": "queued", "count": 3},
            {"stage": "help", "status": "running", "count": 1},
        ])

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
        dashboard = self.service.view({"page": "dashboard"})
        self.assertTrue(dashboard["dashboard"]["runtime"]["scheduler_alive"])
        self.assertEqual(dashboard["dashboard"]["turns"], dict(waiting_input=1, failed=1))
        self.cmd("retry", job=failure["id"])
        self.cmd("reply", task=question, job=turn["id"], attempt=turn["attempts"], message="use blue")
        self.wait_idle()
        updated = self.service.view(dict(page="dashboard", after=dashboard["version"]))["dashboard"]
        self.assertEqual(updated["tasks"], {"delivered": 2})
        self.assertEqual(updated["stages"]["implement"], {"done": 2})
        for task in (question, failed):
            self.assertEqual(self.cmd("show", task=task)["state"], "delivered")
        self.assertIsNone(self.cmd("show", task=question)["turns"][0]["input_request"])
        reply, = [message for message in self.cmd("chat", task=question) if message["speaker"] == "user"]
        self.assertEqual((reply["job"], reply["body"]), (turn["id"], "use blue"))

    def test_batch_retry_only_requeues_selected_failures_in_the_repository(self):
        other_repo = self.make_repo("other")
        self.cmd("add-repo", path=str(other_repo))
        first = self.cmd("helper", message="First failure")["id"]
        second = self.cmd("helper", message="Second failure")["id"]
        unselected = self.cmd("helper", message="Unselected failure")["id"]
        outside = self.cmd("helper", repo=str(other_repo), message="Failure in another checkout")["id"]
        with patch.object(self.runner, "run", side_effect=RuntimeError("Worker failed")):
            self.service.start()
            self.wait_idle()
        self.cmd("halt")
        pending = self.cmd("helper", message="Still queued")["id"]
        missing = pending + 1
        before = {turn["id"]: turn for turn in self.cmd("jobs")}
        self.assertEqual(before[unselected]["status"], "failed")
        history = self.cmd("chat")
        request = [dict(id=second, attempt=1), dict(id=outside, attempt=1), dict(id=pending, attempt=None),
                   dict(id=missing, attempt=None), dict(id=second, attempt=1), dict(id=first, attempt=1)]
        rows = self.cmd("jobs", ids=[item["id"] for item in request], repo=str(self.repo))
        self.assertEqual(rows, [dict(id=first, status="failed", attempts=1), dict(id=second, status="failed", attempts=1),
                                dict(id=pending, status="queued", attempts=0)])
        self.assertEqual(self.cmd("jobs", ids=[]), [])
        # Exercise a projection that spans multiple batches, with hits on both sides.
        self.assertEqual(self.cmd("jobs", ids=[*range(-996, 0), *reversed(list(before)), first]),
                         [{key: turn[key] for key in ("id", "status", "attempts")} for turn in before.values()])

        result = self.cmd("retry", jobs=request, repo=str(self.repo))
        self.assertEqual(result["results"], [
            {"id": second, "outcome": "queued"}, {"id": outside, "outcome": "outside_repository"},
            {"id": pending, "outcome": "not_failed"}, {"id": missing, "outcome": "not_found"},
            {"id": first, "outcome": "queued"},
        ])
        expected = {**before, first: dict(before[first], status="queued", error=None),
                    second: dict(before[second], status="queued", error=None)}
        self.assertEqual({turn["id"]: turn for turn in self.cmd("jobs")}, expected)
        messages = self.cmd("chat")[len(history):]
        self.assertCountEqual([(message["job"], message["speaker"]) for message in messages],
                              [(first, "user"), (second, "user")])

    def test_batch_retry_cannot_repeat_an_execution_or_retry_a_newer_failure(self):
        failed = self.cmd("helper", message="Retry this failure")["id"]
        with patch.object(self.runner, "run", side_effect=RuntimeError("Worker failed")) as run:
            self.service.start()
            self.wait_idle()
            self.cmd("halt")
            pending = self.cmd("helper", message="Queued at selection")["id"]
            snapshot = self.cmd("jobs", ids=[failed, pending])
            self.assertEqual([(turn["status"], turn["attempts"]) for turn in snapshot],
                             [("failed", 1), ("queued", 0)])
            self.assertIs(self.cmd("config")["supports_retry_attempt"], True)
            selection = [dict(id=failed, attempt=1), dict(id=pending, attempt=None)]
            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(self.cmd, "retry", jobs=selection) for _ in range(2)]
                outcomes = [request.result(timeout=3)["results"] for request in requests]
            self.assertCountEqual([result[0] for result in outcomes],
                                  [dict(id=failed, outcome="queued"), dict(id=failed, outcome="not_failed")])
            self.assertTrue(all(result[1] == dict(id=pending, outcome="not_failed") for result in outcomes))
            eligible = self.cmd("helper", message="Another failure")["id"]
            self.cmd("resume")
            self.wait_idle()
            self.cmd("halt")
            history = self.cmd("chat")
            self.assertEqual(self.cmd("retry", jobs=[*selection, dict(id=eligible, attempt=1)])["results"],
                             [dict(id=failed, outcome="turn_changed"), dict(id=pending, outcome="turn_changed"),
                              dict(id=eligible, outcome="queued")])
            newer_failure = self.store.job(failed)
            with self.assertRaises(Invalid):
                self.cmd("retry", job=failed, attempt=1)
            self.assertEqual(self.store.job(failed), newer_failure)
        retry_message, = self.cmd("chat")[len(history):]
        self.assertEqual((retry_message["job"], retry_message["speaker"]), (eligible, "user"))
        self.assertEqual([(turn["id"], turn["attempts"], turn["status"]) for turn in self.cmd("jobs")],
                         [(failed, 2, "failed"), (pending, 1, "failed"), (eligible, 1, "queued")])
        self.assertEqual(run.call_count, 4)

        history = self.cmd("chat")
        queued = self.cmd("retry", job=failed, attempt=2)
        self.assertEqual(queued, dict(newer_failure, status="queued", error=None))
        retry_message, = self.cmd("chat")[len(history):]
        self.assertEqual((retry_message["job"], retry_message["speaker"]), (failed, "user"))

    def test_batch_retry_waits_for_failed_implementation_worker_to_release_its_control(self):
        task = self.submit("Implementation to retry")
        turn, = self.cmd("show", task=task["id"])["turns"]
        turn_id = turn["id"]
        self.cmd("config", limit=2)
        failure_committed = threading.Event()
        release_failed_worker = threading.Event()
        retry_started = threading.Event()
        release_retry = threading.Event()
        first_worker = None
        retry_control = None
        exit_condition = threading.Condition.__exit__

        def pause_after_failure(condition, *exc):
            handoff = (condition is self.service.changed and threading.current_thread() is first_worker
                       and not failure_committed.is_set() and self.store.job(turn_id)["status"] == "failed")
            result = exit_condition(condition, *exc)
            if handoff:
                # The failure transaction is committed and dispatch can take the lock.
                failure_committed.set()
                release_failed_worker.wait(15)
            return result

        def run(context, control, _record_model):
            nonlocal first_worker, retry_control
            job = context["turn"]
            if job["id"] == turn_id:
                if job["attempts"] == 1:
                    first_worker = threading.current_thread()
                    raise RuntimeError("Implementation failed")
                retry_control = control
                retry_started.set()
                release_retry.wait(15)
                control.check()
            return {"action": "input", "message": "Continue?", "input_options": ["Yes", "Later"]}, job["revision"]

        with (patch.object(threading.Condition, "__exit__", pause_after_failure),
              patch.object(self.runner, "run", side_effect=run)):
            self.service.start()
            try:
                self.assertTrue(failure_committed.wait(5))
                self.assertEqual(self.cmd("retry", jobs=[dict(id=turn_id, attempt=1)])["results"],
                                 [dict(id=turn_id, outcome="queued")])
                other = self.submit("Use the spare slot")
                other_turn, = self.cmd("show", task=other["id"])["turns"]
                self.wait(lambda: self.store.job(other_turn["id"])["status"] == "waiting_input")
                self.assertEqual(self.cmd("jobs", ids=[turn_id]), [dict(id=turn_id, status="queued", attempts=1)])
                self.assertFalse(retry_started.is_set())
                release_failed_worker.set()
                self.assertTrue(retry_started.wait(5))
                self.assertEqual(self.cmd("jobs", ids=[turn_id]), [dict(id=turn_id, status="running", attempts=2)])
                self.cmd("halt")
                self.assertTrue(retry_control.stopped)
            finally:
                release_failed_worker.set()
                release_retry.set()
                self.wait(lambda: not self.service.active)
        self.assertEqual(self.cmd("jobs", ids=[turn_id]), [dict(id=turn_id, status="queued", attempts=2)])

    def test_malformed_batch_retry_leaves_all_turns_and_messages_untouched(self):
        turn = self.cmd("helper", message="Failed selection")["id"]
        with patch.object(self.runner, "run", side_effect=RuntimeError("Worker failed")):
            self.service.start()
            self.wait_idle()
        self.cmd("halt")
        before = self.cmd("jobs")
        history = self.cmd("chat")
        selection = {"id": turn, "attempt": before[0]["attempts"]}
        for invalid in (None, {}, {"id": turn}, {"id": turn + 1, "attempt": True},
                        {"id": "invalid", "attempt": None}):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.cmd("retry", jobs=[selection, invalid])
            self.assertEqual(self.cmd("jobs"), before)
            self.assertEqual(self.cmd("chat"), history)

    def test_codex_failure_keeps_echoed_prompts_out_of_discussion_and_retries(self):
        criterion = "Preserve the unique task-context marker"
        diagnostic = "Model temporarily unavailable"
        config_location = "/test/codex/config.toml:23:7"
        parse_error = "invalid type: integer, expected a string"
        rules_path = "/test/codex/rules/default.rules"
        rules_error = "Permission denied (os error 13)"
        private_details = (diagnostic, "Error loading config.toml:", config_location, parse_error,
                           "private config source", "Error loading rules:", rules_path, rules_error)
        task = self.cmd("draft", title="echoing Codex", criteria=criterion)["id"]
        self.cmd("submit", task=task)
        prompts = self.root / "prompts"
        prompts.mkdir()
        with patch.dict(os.environ, {"ZAVOD_TEST_PROMPT_DIR": str(prompts)}):
            self.service.start()
            for attempt, exit_code in enumerate((23, 29, 1, 1), start=1):
                self.wait_idle()
                snapshot = self.service.view({"task": task})
                turn, = snapshot["detail"]["turns"]
                self.assertEqual((turn["status"], turn["attempts"]), ("failed", attempt))
                summary = f"Agent exited with code {exit_code}."
                self.assertTrue(turn["error"].startswith(summary), turn["error"])
                if attempt == 1:
                    self.assertIn(diagnostic, turn["error"])
                elif attempt == 2:
                    self.assertEqual(turn["error"], summary)
                elif attempt == 3:
                    self.assertIn(config_location, turn["error"])
                    self.assertIn(parse_error, turn["error"])
                    self.assertLessEqual(len(turn["error"].removeprefix(summary + " ")), 400)
                    self.assertNotIn("private config source", turn["error"])
                else:
                    self.assertIn(rules_path, turn["error"])
                    self.assertIn(rules_error, turn["error"])
                event = snapshot["thread"][-1]
                self.assertEqual((event["speaker"], event["job"]), ("scheduler", turn["id"]))
                self.assertIn("fail", event["body"].lower())
                self.assertIn(summary, event["body"])
                for detail in private_details:
                    self.assertNotIn(detail, event["body"])
                for text in (turn["error"], event["body"]):
                    self.assertEqual(len(text.splitlines()), 1)
                    self.assertNotIn(criterion, text)
                    self.assertNotIn("private command transcript", text)
                    self.assertNotIn("Use the supplied response schema", text)
                self.cmd("retry", job=turn["id"])
            self.wait_idle()

        self.assertEqual(self.cmd("show", task=task)["state"], "delivered")
        for name in ("implement-2", "implement-3", "implement-4", "implement-5", "code_review-1"):
            with self.subTest(invocation=name):
                request = (prompts / name).read_text()
                self.assertEqual(request.count(criterion), 1)
                self.assertNotIn("private command transcript", request)
                for detail in private_details:
                    self.assertNotIn(detail, request)

    def test_targeted_reply_keeps_the_inspected_turn_and_revision_when_another_question_arrives(self):
        self.assertIs(self.cmd("config")["supports_targeted_reply"], True)
        task = self.submit("Two questions")["id"]
        with self.store.db:
            author = self.store.claim(1)
            self.store.finish(author, dict(action="input", message="Format?", input_options=["CSV", "JSON"]),
                              author["revision"])
        selected, = self.cmd("show", task=task)["turns"]
        with self.store.db:
            self.store.enqueue(task, "code_review", "b" * 40)
            review = self.store.claim(1)
            self.store.finish(review, dict(action="input", message="Delimiter?", input_options=["Comma", "Tab"]),
                              review["revision"])
        self.cmd("reply", task=task, job=selected["id"], attempt=selected["attempts"], message="CSV")
        resumed, waiting = self.cmd("show", task=task)["turns"]
        self.assertEqual((resumed["id"], resumed["status"], resumed["input_request"]), (selected["id"], "queued", None))
        self.assertEqual((waiting["status"], waiting["input_request"]["question"]), ("waiting_input", "Delimiter?"))
        answer, = [message for message in self.cmd("chat", task=task) if message["speaker"] == "user"]
        self.assertEqual((answer["job"], answer["revision"], answer["body"]), (selected["id"], selected["revision"], "CSV"))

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

    def test_priority_changes_reorder_existing_turns_across_restart(self):
        demoted = self.submit("demoted", priority=5)["id"]
        first = self.submit("first")["id"]
        tied = self.submit("tied", priority=-1)["id"]
        promoted = self.submit("promoted", priority=-2)["id"]
        turns = self.cmd("jobs")
        version = self.service.version("tasks")
        self.cmd("priority", task=demoted, priority=-(2**63))
        self.assertNotEqual(self.service.version("tasks"), version)
        self.cmd("priority", task=tied, priority=0)
        self.cmd("priority", task=promoted, priority=2**63 - 1)
        self.close_store()
        self.open_store()
        self.assertEqual(self.cmd("jobs"), turns)
        self.assertEqual([task["priority"] for task in self.cmd("list")], [-(2**63), 0, 0, 2**63 - 1])
        with self.store.db:
            self.assertEqual([self.store.claim(0)["task"] for _ in turns], [promoted, first, tied, demoted])

    def test_priority_preserves_running_turn_and_waiting_question(self):
        task = self.cmd("draft", title="question", auto_merge=True)["id"]
        submitted = self.cmd("submit", task=task)
        started = threading.Event()
        release = threading.Event()

        def ask(context, control, record_model):
            started.set()
            self.assertTrue(release.wait(10))
            control.check()
            result = {"action": "input", "message": "Format?", "input_options": ["Text", "JSON"]}
            return result, context["turn"]["revision"]

        with patch.object(self.runner, "run", ask):
            self.service.start()
            try:
                self.assertTrue(started.wait(5))
                running = self.cmd("show", task=task)
                self.assertEqual(self.cmd("priority", task=task, priority=-3), dict(submitted, priority=-3))
                self.assertEqual(self.cmd("show", task=task), dict(running, priority=-3))
            finally:
                release.set()
            self.wait_idle()
        waiting = self.cmd("show", task=task)
        turn, = waiting["turns"]
        self.assertEqual((turn["status"], turn["attempts"], waiting["priority"]), ("waiting_input", 1, -3))
        thread = self.cmd("chat", task=task)
        self.cmd("priority", task=task, priority=4)
        self.assertEqual(self.cmd("show", task=task), dict(waiting, priority=4))
        self.assertEqual(self.cmd("chat", task=task), thread)

    def test_priority_rejects_invalid_values_missing_tasks_and_ineligible_states(self):
        task = self.cmd("draft", title="unchanged", priority=3)["id"]

        def reject(**data):
            before = self.cmd("show", task=task)
            with self.assertRaises(Invalid):
                self.cmd("priority", **data)
            self.assertEqual(self.cmd("show", task=task), before)

        reject(task=task, priority=1)
        submitted = self.cmd("submit", task=task)
        reject(task=task + 1, priority=1)
        reject(task=task)
        for value in (None, "", "2", True, 1.5, -(2**63) - 1, 2**63):
            with self.subTest(value=value):
                reject(task=task, priority=value)
        with self.assertRaises(Invalid):
            self.cmd("edit", task=task, priority=1)
        with self.store.db:
            for action in ("submit", "approve"):
                turn = self.store.claim(0)
                self.store.finish(turn, {"action": action, "message": action}, turn["revision"])
        reject(task=task, priority=1)
        with self.store.db:
            self.store.mark_merged(submitted["repository"], submitted["branch"], submitted["revision"])
        reject(task=task, priority=1)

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
    def blocked_commit_hooks(self, *, detached_helper=False, hook_name=None, reference_phase=None):
        ready = self.root / "hook-ready"
        release = self.root / "hook-release"
        os.mkfifo(ready)
        os.mkfifo(release)
        if reference_phase:
            hook_name = "reference-transaction"
        elif hook_name is None:
            hook_name = "post-commit" if detached_helper else "pre-commit"
        hook = self.repo / ".git" / "hooks" / hook_name
        git(self.repo, "config", "core.hooksPath", str(hook.parent))
        hook.write_text(f"""#!{sys.executable}
import os
import signal
import sys
if {hook_name == "reference-transaction"!r}:
    if sys.argv[1] != {reference_phase or "committed"!r}:
        sys.exit(0)
    if {reference_phase is None!r} and not any(
        ref == "refs/heads/main" and old != new for old, new, ref in map(str.split, sys.stdin)
    ):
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

    def test_delete_interrupts_auto_merge_before_publishing_local_branch(self):
        draft = self.cmd("draft", title="Delete during automatic merge", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        target = git(self.repo, "rev-parse", "HEAD")
        worktrees = git(self.repo, "worktree", "list", "--porcelain")
        with self.blocked_commit_hooks(hook_name="pre-merge-commit") as wait_for_hook:
            self.service.start()
            wait_for_hook()
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
            self.assertEqual(git(self.repo, "status", "--porcelain"), "")
            self.cmd("delete", task=task["id"])
            self.wait_idle()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        entries = git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(entries.count("worktree "), worktrees.count("worktree ") + 1)
        self.assertEqual(self.cmd("jobs"), [])

    def test_delete_finishes_while_local_post_merge_hook_is_blocked(self):
        draft = self.cmd("draft", title="Delete during final post-merge hook", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        deleted = []
        with self.blocked_commit_hooks(hook_name="post-merge") as wait_for_hook:
            self.service.start()
            wait_for_hook()
            approved = self.cmd("show", task=task["id"])["revision"]
            deleting = threading.Thread(target=lambda: deleted.append(self.cmd("delete", task=task["id"])))
            deleting.start()
            deleting.join(8)
            self.assertFalse(deleting.is_alive(), "Deletion waited on the post-merge hook")
            self.wait_idle()
        self.assertEqual(deleted, [{"id": task["id"]}])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), approved)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "feature").read_text(), "implemented\n")

    def test_delete_does_not_reclaim_an_interrupted_local_publication(self):
        (self.repo / "existing").write_text("keep this file\n")
        git(self.repo, "add", "existing")
        git(self.repo, "commit", "-qm", "Track a file on main")
        target = git(self.repo, "rev-parse", "refs/heads/main")
        index = git(self.repo, "ls-files", "--stage")
        draft = self.cmd("draft", title="Delete during publication", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        publishing = threading.Event()
        deleting_waits = threading.Event()
        observed_claims = []
        deleted = []
        original_wait_for = self.service.changed.wait_for
        original_claim = self.store.claim

        @contextmanager
        def pause_before_commit(checkout, ref, head, revision, message, check, lock_fd):
            with prepare_ref_update(checkout, ref, head, revision, message, check, lock_fd):
                yield
                publishing.set()
                self.assertTrue(deleting_waits.wait(8), "Delete did not start waiting for publication")
                check()

        def wait_for(predicate, timeout=None):
            if threading.current_thread() is not deleting:
                return original_wait_for(predicate, timeout)
            # Also leave a previously queued turn for the dispatcher to consider.
            self.cmd("helper", task=task["id"], message="Stay queued during deletion")
            deleting_waits.set()
            self.assertTrue(original_wait_for(predicate, timeout=8), "Publication did not roll back")
            self.assertTrue(original_wait_for(lambda: observed_claims, timeout=8), "Dispatcher did not attempt a claim")
            return True

        def observe_claim(*args, **kwargs):
            observe = deleting_waits.is_set() and not self.service.active and not observed_claims
            if observe:
                merge = next(job for job in self.cmd("jobs") if job["stage"] == "auto_merge")
            claimed = original_claim(*args, **kwargs)
            if observe:
                observed_claims.append((merge["status"], merge["attempts"], claimed))
                self.service.changed.notify_all()
            return claimed

        deleting = threading.Thread(target=lambda: deleted.append(self.cmd("delete", task=task["id"])))
        with (patch("zavod.repositories.prepare_ref_update", side_effect=pause_before_commit),
              patch.object(self.service.changed, "wait_for", side_effect=wait_for),
              patch.object(self.store, "claim", side_effect=observe_claim)):
            self.service.start()
            self.assertTrue(publishing.wait(8), "Publication did not reach the ref commit")
            self.assertTrue((self.repo / "feature").exists(), "Git did not update the worktree")
            self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), target)
            deleting.start()
            deleting.join(18)
            self.assertFalse(deleting.is_alive(), "Delete did not complete after rollback")
            self.wait_idle()

        self.assertEqual(observed_claims, [("running", 1, None)])
        self.assertEqual(deleted, [{"id": task["id"]}])
        self.assertEqual(self.cmd("jobs"), [])
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), target)
        self.assertEqual(git(self.repo, "ls-files", "--stage"), index)
        self.assertEqual((self.repo / "existing").read_text(), "keep this file\n")
        self.assertFalse((self.repo / "feature").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_restart_recovers_local_merge_after_interrupting_post_merge_hook(self):
        draft = self.cmd("draft", title="Restart during final post-merge hook", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        with self.blocked_commit_hooks(hook_name="post-merge") as wait_for_hook:
            self.service.start()
            wait_for_hook()
            self.stop_service_during_hook()
        self.close_store()
        self.open_store()
        self.service.start()
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["attempts"]), ("merged", 2))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), detail["revision"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "feature").read_text(), "implemented\n")

    def test_shutdown_interrupts_auto_merge_conflict_probe_before_publication(self):
        self.configure_blocking_merge_driver()
        draft = self.cmd("draft", title="Blocked merge driver", auto_merge=True)
        task = self.cmd("submit", task=draft["id"])
        git(self.repo, "switch", "-qc", "next-main")
        (self.repo / "feature").write_text("changed on main\n")
        git(self.repo, "commit", "-qam", "Advance target")
        target = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "main")

        with (self.advance_main_on_auto_merge(target),
              self.blocked_commit_hooks(hook_name="merge-driver") as wait_for_driver):
            self.service.start()
            wait_for_driver()
            self.stop_service_during_hook()
        self.close_store()
        self.open_store()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["status"]), ("delivered", "queued"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_shutdown_interrupts_delivery_rebase_and_rechecks_after_restart(self):
        self.configure_blocking_merge_driver()
        task = self.submit("Blocked delivery rebase")
        (self.repo / "feature").write_text("changed on main\n")
        git(self.repo, "commit", "-qam", "Advance main")

        with self.blocked_commit_hooks(hook_name="merge-driver") as wait_for_driver:
            self.service.start()
            wait_for_driver()
            self.stop_service_during_hook()
        self.close_store()
        self.open_store()
        detail = self.cmd("show", task=task["id"])
        author, review = detail["turns"]
        self.assertEqual((detail["state"], review["stage"], review["status"]), ("active", "code_review", "queued"))
        self.assertEqual(git(self.repo, "rev-parse", task["branch"]), author["result_revision"])

        git(self.repo, "config", "merge.blocking.driver", "true")
        self.service.start()
        self.wait_idle()
        delivered = self.cmd("show", task=task["id"])
        self.assertEqual((delivered["state"], delivered["revision"]), ("delivered", author["result_revision"]))
        self.assertEqual(delivered["turns"][-1]["attempts"], 2)

    def test_startup_removes_the_delivery_checkout_left_by_a_crash(self):
        task = self.submit("Recover an interrupted scratch replay")
        git(self.repo, "commit", "--allow-empty", "-qm", "Advance main independently")
        directory = repositories.publication_directory(self.repo, git) / repositories.DELIVERY_SCRATCH
        self.close_store()
        worker = """
from contextlib import contextmanager
import os
import sys
import threading
from unittest.mock import patch
from zavod import repositories
from zavod.runner import Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace

isolated = repositories.isolated_merge_checkout

@contextmanager
def interrupt(*args, **kwargs):
    with isolated(*args, **kwargs) as (scratch, scratch_git):
        def stop_at_replay(*args, **kwargs):
            if "rebase" in args:
                os.write(1, b'R')
                threading.Event().wait()
            return scratch_git(*args, **kwargs)
        yield scratch, stop_at_replay

workspace = Workspace(sys.argv[1])
service = Service(Store(workspace.state / 'state.db'), Runner(workspace, sys.argv[2]), workspace, 1)
with patch.object(repositories, 'isolated_merge_checkout', interrupt):
    service.start()
    service.scheduler.join()
"""
        with subprocess.Popen([sys.executable, "-c", worker, str(self.ws.state), FAKE],
                              stdout=subprocess.PIPE) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(15), "Delivery did not reach the crash point")
                    self.assertEqual(os.read(process.stdout.fileno(), 1), b"R")
            finally:
                process.kill()
                process.wait(timeout=15)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertTrue((directory / "checkout" / ".git").is_dir())
        self.open_store()
        self.cmd("halt")
        self.service.start()
        self.assertFalse(directory.exists())
        self.assertEqual(self.cmd("show", task=task["id"])["turns"][-1]["status"], "queued")
        self.cmd("resume")
        self.wait_idle()
        detail = self.cmd("show", task=task["id"])
        self.assertEqual((detail["state"], detail["turns"][-1]["attempts"]), ("delivered", 2))
        self.assertFalse(directory.exists())

    def test_shutdown_interrupts_conflict_scan_after_auto_merge(self):
        self.configure_blocking_merge_driver()
        conflicting = self.cmd("submit", task=self.cmd("draft", title="Other delivery")["id"])
        draft = self.cmd("draft", title="cycle", auto_merge=True, experiments=False)
        task = self.cmd("submit", task=draft["id"])

        with self.blocked_commit_hooks(hook_name="merge-driver") as wait_for_driver:
            self.service.start()
            wait_for_driver()
            self.stop_service_during_hook()
        self.close_store()
        self.open_store()
        detail = self.cmd("show", task=task["id"])
        merge = detail["turns"][-1]
        self.assertEqual((detail["state"], merge["stage"], merge["status"]), ("merged", "auto_merge", "queued"))
        self.assertEqual(self.cmd("show", task=conflicting["id"])["state"], "delivered")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), detail["revision"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

        git(self.repo, "config", "merge.blocking.driver", "false")
        with patch.object(Repository, "auto_merge_status", side_effect=AssertionError("Merge ran again")) as integration:
            self.service.start()
            self.wait_idle()
            integration.assert_not_called()

        finished = self.cmd("show", task=task["id"])["turns"][-1]
        self.assertEqual((finished["id"], finished["outcome"], finished["attempts"]), (merge["id"], "merged", 2))
        resolution, review = self.cmd("show", task=conflicting["id"])["turns"][-2:]
        self.assertEqual((resolution["stage"], resolution["merge_target"]), ("implement", detail["revision"]))
        self.assertEqual((review["stage"], review["outcome"]), ("code_review", "approve"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), detail["revision"])

    def configure_blocking_merge_driver(self):
        (self.repo / ".gitattributes").write_text("feature merge=blocking\n")
        (self.repo / "feature").write_text("original\n")
        git(self.repo, "add", ".gitattributes", "feature")
        git(self.repo, "commit", "-qm", "Configure external merge driver for feature")
        git(self.repo, "config", "merge.blocking.driver", shlex.quote(str(self.repo / ".git" / "hooks" / "merge-driver")))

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

        def delayed_helper(context, control, record_model):
            if context["turn"]["id"] == first["id"]:
                entered.set()
                release.wait()
                control.check()
            return run(context, control, record_model)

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

            def run(self, context, control, record_model):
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
