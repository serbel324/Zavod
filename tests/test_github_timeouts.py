from contextlib import nullcontext
from functools import partial
import subprocess
import traceback
import unittest
from unittest.mock import Mock, patch

from zavod.protocol import Invalid
from zavod.repositories import (DestinationUnavailable, GitHubTimeout, GitRemoteTimeout, MergePending, Repository,
                                network_git, retry_github_reads)


def timeout_gh(command, *, timeout, **options):
    raise subprocess.TimeoutExpired(command, timeout, output="SENTINEL-header\n\nSENTINEL-body", stderr="SENTINEL-error")


class GitHubTimeoutTests(unittest.TestCase):
    def setUp(self):
        url = "https://user:SENTINEL-token@github.com/team/SENTINEL-project.git"
        self.repository = Repository(".", run_git=Mock(side_effect=["origin", url]))
        self.repository.source_details = dict(id=1, node_id="SENTINEL-repository")

    def check_timeout(self, request, operation, seconds, *, write=False, pending=False):
        with (patch("zavod.repositories.subprocess.run", side_effect=timeout_gh) as run,
              self.assertLogs("zavod.repositories", level="WARNING") as logs,
              self.assertRaises(MergePending if pending else GitHubTimeout) as raised):
            request()
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"], seconds)
        error = raised.exception
        if pending:
            self.assertIsNone(error.retry_at)
            self.assertIsInstance(error.__cause__, GitHubTimeout)
        self.assertIn(f"{operation} timed out after {seconds} seconds", str(error))
        self.assertEqual("may have succeeded" in str(error), write)
        self.assertEqual("Check the PR on GitHub before retrying" in str(error), write)
        event, = logs.records
        self.assertEqual(event.getMessage(), f"GitHub timeout operation={operation} timeout_seconds={seconds}")
        self.assertNotIn("SENTINEL", "".join(traceback.format_exception(error)) + logs.output[0])

    def test_reads_report_the_budget_passed_to_gh(self):
        repo = self.repository
        with patch("zavod.repositories.monotonic", return_value=100):
            self.check_timeout(partial(repo.query_overview_pulls, ["SENTINEL-head"], [8], 107.25),
                               "open task PR lookup", 7.25)
        self.check_timeout(repo.open_pulls, "open PR listing", 60)
        self.check_timeout(partial(repo.merged_pulls, "main", "team", "SENTINEL-head", timeout=4.5),
                           "PR history lookup", 4.5)
        self.check_timeout(partial(repo.can_rebase_pull, "SENTINEL-node", "main", "sha"), "PR rebase check", 60)
        self.check_timeout(partial(repo.github_api, "SENTINEL-resource", "-H", "SENTINEL-header"), "API request", 60)

    def test_discovery_keeps_the_timeout_and_retry_classification(self):
        repo = self.repository
        projects = {"origin": (repo.remote_url, repo.project), "other": ("SENTINEL-url", "github.com/team/other")}
        other = subprocess.CompletedProcess([], 0, stdout='{"id":2}')
        with (patch.object(repo, "hosted_remotes", return_value=projects),
              patch("zavod.repositories.monotonic", return_value=100),
              patch("zavod.repositories.subprocess.run", side_effect=[subprocess.TimeoutExpired("SENTINEL", 30), other]),
              self.assertLogs("zavod.repositories", level="WARNING"),
              self.assertRaises(MergePending) as raised, retry_github_reads()):
            repo.configure_destination(None, "github.com/1")
        unavailable = raised.exception.__cause__
        self.assertIsInstance(unavailable, DestinationUnavailable)
        failure, = unavailable.read_errors
        self.assertIsInstance(failure, GitHubTimeout)
        for message in (str(unavailable), str(raised.exception)):
            self.assertIn("repository metadata lookup timed out after 30 seconds", message)
            self.assertNotIn("Restore", message)
            self.assertNotIn("SENTINEL", message)
        with self.assertRaises(DestinationUnavailable), retry_github_reads():
            raise DestinationUnavailable("Missing remote", [Invalid("timed out")])

    def test_partial_discovery_does_not_report_a_removed_original(self):
        repo = self.repository
        projects = {"origin": (repo.remote_url, repo.project), "upstream": ("SENTINEL-url", "github.com/team/other")}
        fork = subprocess.CompletedProcess([], 0, stdout='{"id":1,"base":"main","source":{"id":2,"name":"team/other"}}')
        for upstream, field, project in ((2, "destination_error", None), (None, "discovery_warning", repo.project)):
            responses = [fork, subprocess.TimeoutExpired("SENTINEL", 48)]
            with (self.subTest(upstream=upstream), patch.dict(repo.verified_details),
                  patch.object(repo, "hosted_remotes", return_value=projects),
                  patch("zavod.repositories.git", return_value=""),
                  patch("zavod.repositories.monotonic", side_effect=[100, 100, 112, 115]),
                  patch("zavod.repositories.subprocess.run", side_effect=responses),
                  self.assertLogs("zavod.repositories", level="WARNING")):
                status, _ = repo.status([], upstream_id=upstream, fork_identity="github.com/1")
                self.assertEqual(status["project"], project)
                self.assertIn("repository metadata lookup timed out after 48 seconds", status[field])
                self.assertNotIn("Restore", status[field])

    def test_writes_warn_before_retry_and_keep_automatic_merges_pending(self):
        repo = self.repository
        task = dict(branch="SENTINEL-head", publication_branches={"fork": None},
                    title="SENTINEL-title", description="SENTINEL-description")
        pin = dict(number=8, base="main", revision="SENTINEL-sha", repository_id=1)
        prepared = (dict(node_id="SENTINEL-node"), "merge", [])
        with (patch.object(repo, "push_url"), patch.object(repo, "remote_heads", return_value={}),
              patch.object(repo, "push_revision"), patch.object(repo, "prepare_pull_merge", return_value=prepared)):
            for automatic in (False, True):
                create = partial(repo.create_pr, task, "main", pin["revision"], None, None, automatic=automatic)
                merge = partial(repo.merge_pull, 8, "main", pin["revision"], automatic=automatic)
                self.check_timeout(create, "PR creation", 60, write=True, pending=automatic)
                self.check_timeout(merge, "PR merge", 60, write=True, pending=automatic)
            enable = partial(repo.enable_pull_auto_merge, pin, task["branch"], publish=nullcontext)
            self.check_timeout(enable, "PR auto-merge request", 60, write=True, pending=True)

    def test_merge_confirmation_timeout_keeps_the_reported_result(self):
        repo = self.repository
        merged = subprocess.CompletedProcess([], 0, stdout='{"merged":true,"sha":"landed"}')
        responses = [merged, subprocess.TimeoutExpired("SENTINEL", 60)]
        with (patch.object(repo, "prepare_pull_merge", return_value=({}, "merge", [])),
              patch("zavod.repositories.subprocess.run", side_effect=responses) as run,
              self.assertLogs("zavod.repositories", level="WARNING"),
              self.assertRaises(MergePending) as raised):
            repo.merge_pull(8, "main", "approved", automatic=True)
        self.assertEqual(run.call_count, 2)
        self.assertIn("sha=approved", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[1].args[0][4], "repos/team/SENTINEL-project/pulls/8")
        self.assertIn("reported merging PR #8", str(raised.exception))
        self.assertIn("PR lookup timed out after 60 seconds", str(raised.exception))
        self.assertNotIn("may have succeeded", str(raised.exception))

    def test_git_transport_timeout_stays_distinct(self):
        with (patch("zavod.repositories.subprocess.run", side_effect=timeout_gh),
              self.assertNoLogs("zavod.repositories"), self.assertRaises(MergePending) as raised, retry_github_reads()):
            network_git(".", "ls-remote", "origin")
        self.assertIsInstance(raised.exception.__cause__, GitRemoteTimeout)
