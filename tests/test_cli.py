from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from io import BytesIO, StringIO, TextIOWrapper
import json
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from zavod.__main__ import main


LEGACY_CONFIG = {"parallelism": 1, "halted": 0}
REPLY_CONFIG = {**LEGACY_CONFIG, "supports_targeted_reply": True}
RETRY_CONFIG = {**LEGACY_CONFIG, "supports_retry_attempt": True}


def interrupted_response(error):
    response = BytesIO()
    response.read = Mock(side_effect=error)
    return response


class CliTest(unittest.TestCase):
    def run_cli(self, *args, responses, commands=None):
        replies = [result if isinstance(result, (Exception, BytesIO)) else BytesIO(json.dumps(result).encode())
                   for result in responses]
        return self.run_http(*args, responses=replies, commands=commands)

    def run_http(self, *args, responses, commands=None, env=None, expected_url=""):
        stdout, stderr = BytesIO(), StringIO()
        with (patch.dict("os.environ", env or {"ZAVOD_TOKEN": "test-token"}),
              patch("zavod.__main__.urllib.request.urlopen", side_effect=responses) as urlopen,
              TextIOWrapper(stdout, encoding="utf-8", write_through=True) as output,
              redirect_stdout(output), redirect_stderr(stderr)):
            code = main(args)
            text = stdout.getvalue().decode()
        if commands is not None:
            requests = [call.args[0] for call in urlopen.call_args_list]
            self.assertEqual([request.full_url if expected_url else request.selector for request in requests],
                             [f"{expected_url}/api/{name}" for name in commands])
            for request in requests:
                self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        bodies = [json.loads(call.args[0].data) for call in urlopen.call_args_list]
        return code, text, stderr.getvalue(), bodies

    def cli_help(self, *args):
        output = StringIO()
        with (patch("zavod.__main__.read_token") as read_token,
              patch("zavod.__main__.urllib.request.urlopen") as urlopen,
              redirect_stdout(output), self.assertRaises(SystemExit) as exited):
            main([*args, "--help"])
        self.assertEqual(exited.exception.code, 0)
        read_token.assert_not_called()
        urlopen.assert_not_called()
        return " ".join(output.getvalue().split())

    def test_help_identifies_retry_build_as_standalone(self):
        self.assertIn("retry-build Retry a request as a standalone build", self.cli_help())

    def test_retry_build_help_distinguishes_build_requests_from_experiments(self):
        text = self.cli_help("retry-build")
        self.assertIn("new standalone build request for the same repository and revision", text)
        self.assertIn("original experiment remains unchanged and does not restart", text)
        self.assertIn("Use `builds` to inspect build requests", text)
        self.assertIn("`experiment` command schedules a new run", text)
        self.assertIn("check `show TASK_ID` instead of scheduling another run", text)

    def test_build_commands_preserve_revision_and_request_ids(self):
        revision = "a" * 40
        for arguments, expected in [
            (["build", "/my repo", revision], {"repo": "/my repo", "revision": revision}),
            (["builds", "4"], {"build": 4}),
            (["build-environment", "3", "--version", "5", "--no-enabled"],
             {"host": 3, "version": 5, "enabled": False}),
            (["cancel-build", "7"], {"request": 7}),
            (["retry-build", "8"], {"request": 8}),
            (["trust-builds", "/my repo", "--no-enabled"], {"repo": "/my repo", "enabled": False}),
        ]:
            with self.subTest(arguments=arguments):
                code, output, error, bodies = self.run_cli("--json", *arguments, responses=[expected],
                                                           commands=[arguments[0]])
                self.assertEqual((code, json.loads(output), error, bodies), (0, expected, "", [expected]))

    @patch.dict("os.environ", clear=True)
    def test_unconfirmed_build_requests_direct_to_builds_without_replaying(self):
        revision = "a" * 40
        url = "https://example.test:9876/team's"
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "server's token"
            token_file.write_text("test-token\n")
            env = {"ZAVOD_URL": "https://other.test", "ZAVOD_TOKEN_FILE": str(Path(directory) / "missing")}
            options = ["--url", url, "--token-file", str(token_file)]
            for arguments, body in (
                (["build", "/my repo", revision], {"repo": "/my repo", "revision": revision}),
                (["retry-build", "8"], {"request": 8}),
            ):
                for mode in ([], ["--json"]):
                    for response in (
                        ConnectionResetError(), URLError(TimeoutError()),
                        interrupted_response(IncompleteRead(b'{"request":')),
                        BytesIO(b'{"request":'), BytesIO(b'\xff'), BytesIO(b'null'),
                        HTTPError(url, 502, "Bad Gateway", {}, BytesIO(b"Bad Gateway")),
                        HTTPError(url, 503, "Service Unavailable", {},
                                  BytesIO(b'{"error":"Server is shutting down"}')),
                        HTTPError(url, 504, "Gateway Timeout", {},
                                  BytesIO(b'{"error":"Upstream timeout for Bearer test-token"}')),
                    ):
                        with self.subTest(arguments=arguments, mode=mode, response=response):
                            code, stdout, stderr, bodies = self.run_http(
                                *mode, *options, *arguments, responses=[response], commands=[arguments[0]],
                                env=env, expected_url=url)
                            self.assertEqual((code, stdout, bodies), (1, "", [body]))
                            self.assertIn("build request may already exist", stderr)
                            self.assertIn("before retrying", stderr)
                            self.assertNotIn("test-token", stderr)
                            recovery = shlex.split(stderr.splitlines()[-1])
                            self.assertEqual(recovery, ["python3", "-m", "zavod", *options, "builds"])
                            code, _, error, bodies = self.run_http(
                                *recovery[3:], responses=[BytesIO(b'{"builds":[]}')], commands=["builds"],
                                env=env, expected_url=url)
                            self.assertEqual((code, error, bodies), (0, "", [{}]))

    def test_build_submission_preserves_success_rejection_and_local_errors(self):
        result = {"build": 4, "request": 9, "revision": "a" * 40, "profile": "ydbd-release", "version": 1}
        for arguments in (["build", "/my repo", result["revision"]], ["retry-build", "8"]):
            for mode in ([], ["--json"]):
                with self.subTest(arguments=arguments, mode=mode):
                    code, stdout, stderr, _ = self.run_cli(
                        *mode, *arguments, responses=[result], commands=[arguments[0]])
                    self.assertEqual((code, stderr), (0, ""))
                    self.assertEqual(stdout, json.dumps(result, indent=None if mode else 2) + "\n")

                    error = HTTPError("http://localhost", 400, "Bad Request", {},
                                      BytesIO(b'{"error":"Enable Builder trust for this checkout first"}'))
                    code, stdout, stderr, _ = self.run_http(
                        *mode, *arguments, responses=[error], commands=[arguments[0]])
                    self.assertEqual((code, stdout, stderr),
                                     (1, "", "zavod: Enable Builder trust for this checkout first\n"))

                    code, stdout, stderr, _ = self.run_http(
                        *mode, "--url", "http:///host", *arguments, responses=[], commands=[])
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("Invalid server URL", stderr)
                    self.assertNotIn("retrying", stderr)

    @patch.dict("os.environ", clear=True)
    def test_draft_lost_confirmation_guides_recovery_without_replaying(self):
        for options in ([], ["--json"]):
            for response, repo, listing in [
                (TimeoutError(), [], "list"),
                (URLError(TimeoutError()), ["--repo", "api"], "list --repo api"),
                (interrupted_response(TimeoutError()), [], "list"),
                (interrupted_response(IncompleteRead(b'{"id":')), ["--repo", "/my repo"], "list --repo '/my repo'"),
            ]:
                with self.subTest(options=options, response=response):
                    code, stdout, stderr, _ = self.run_http(
                        *options, "draft", "Fix", *repo, responses=[response], commands=["draft"])
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("Draft creation is unconfirmed", stderr)
                    self.assertIn("draft may already exist", stderr)
                    self.assertIn("before retrying", stderr.lower())
                    self.assertIn(f"`python3 -m zavod {listing}`", stderr)
                    self.assertIn("python3 -m zavod show TASK_ID", stderr)

    @patch.dict("os.environ", clear=True)
    def test_draft_recovery_commands_reuse_connection_and_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "server's token"
            token_file.write_text("test-token\n")
            repo = "/team's repo"
            url = "https://example.test:9876/team's"
            default = "http://127.0.0.1:8765"
            for mode in ([], ["--json"]):
                for server, use_file in ((url, False), (None, True), (url, True), (default, True)):
                    with self.subTest(mode=mode, server=server, use_file=use_file):
                        env = {"ZAVOD_TOKEN": "test-token"}
                        options = []
                        if server:
                            env["ZAVOD_URL"] = "https://other.test"
                            options.extend(["--url", server + "/"])
                        if use_file:
                            env.update(ZAVOD_TOKEN="", ZAVOD_TOKEN_FILE=str(Path(directory) / "missing"))
                            options.extend(["--token-file", str(token_file)])
                        code, stdout, stderr, bodies = self.run_http(
                            *mode, *options, "draft", "Fix", "--repo", repo, responses=[TimeoutError()],
                            commands=["draft"], env=env, expected_url=server or default)
                        self.assertEqual((code, stdout, bodies), (1, "", [{"title": "Fix", "repo": repo}]))
                        self.assertIn("draft may already exist", stderr)
                        self.assertNotIn("test-token", stderr)
                        listing, show = (shlex.split(command) for command in stderr.split("`")[1::2])
                        self.assertEqual(show[-1], "TASK_ID")
                        show[-1] = "8"
                        for args, command, response, body in (
                            (listing, "list", b"[]", {"repo": repo, "include_merged": False}),
                            (show, "show", b'{"id": 8}', {"task": 8}),
                        ):
                            self.assertEqual(args[:3], ["python3", "-m", "zavod"])
                            code, _, error, bodies = self.run_http(
                                *args[3:], responses=[BytesIO(response)], commands=[command],
                                env=env, expected_url=server or default)
                            self.assertEqual((code, error, bodies), (0, "", [body]))

    def test_draft_success_and_rejection_preserve_output(self):
        task = {"id": 8, "title": "Fix", "state": "draft"}
        for options in ([], ["--json"]):
            with self.subTest(options=options):
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "draft", "Fix", responses=[task], commands=["draft"])
                self.assertEqual((code, stderr, bodies), (0, "", [{"title": "Fix"}]))
                self.assertEqual(stdout, json.dumps(task, indent=None if options else 2) + "\n")

                error = HTTPError("http://localhost/api/draft", 400, "Bad Request", {},
                                  BytesIO(b'{"error": "Register a repository first"}'))
                code, stdout, stderr, _ = self.run_http(
                    *options, "draft", "Fix", responses=[error], commands=["draft"])
                self.assertEqual((code, stdout, stderr), (1, "", "zavod: Register a repository first\n"))

    def test_interrupted_rejection_still_reports_http_status(self):
        error = HTTPError("http://localhost/api/draft", 400, "Bad Request", {},
                          interrupted_response(IncompleteRead(b'{"error":')))
        code, stdout, stderr, _ = self.run_http("draft", "Fix", responses=[error], commands=["draft"])
        self.assertEqual((code, stdout, stderr), (1, "", "zavod: HTTP Error 400: Bad Request\n"))

    def test_show_preserves_author_report_and_older_task_detail(self):
        task = {"id": 8, "revision": "a" * 40, "turns": []}
        report = {"turn": 7, "revision": task["revision"], "checks": [
            {"check": "Focused tests", "outcome": "blocked", "detail": "Missing libc++"}]}
        for detail in (task, dict(task, author_report=report)):
            code, stdout, stderr, _ = self.run_cli("show", "8", responses=[detail], commands=["show"])
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual(json.loads(stdout), detail)

    def test_reply_sends_only_the_supplied_target_and_preserves_output(self):
        task = {"id": 8, "state": "active"}
        reply = {"task": 8, "message": "Use CSV"}
        for output in ([], ["--json"]):
            with self.subTest(output=output):
                code, stdout, stderr, bodies = self.run_cli(
                    *output, "reply", "8", "Use CSV", responses=[task], commands=["reply"])
                self.assertEqual((code, stderr, bodies), (0, "", [reply]))
                self.assertEqual(json.loads(stdout), task)

                code, stdout, stderr, bodies = self.run_cli(
                    *output, "reply", "8", "Use CSV", "--job", "17", "--attempt", "3",
                    responses=[REPLY_CONFIG, task], commands=["config", "reply"])
                self.assertEqual((code, stderr, bodies), (0, "", [{}, dict(reply, job=17, attempt=3)]))
                self.assertEqual(json.loads(stdout), task)

    def test_targeted_reply_requires_explicit_server_support_before_mutation(self):
        for output in ([], ["--json"]):
            for config in (LEGACY_CONFIG, RETRY_CONFIG, {"supports_targeted_reply": False},
                           {"supports_targeted_reply": "true"}, {"supports_targeted_reply": 1}, None):
                with self.subTest(output=output, config=config):
                    code, stdout, stderr, bodies = self.run_cli(
                        *output, "reply", "8", "Use CSV", "--job", "17", "--attempt", "3",
                        responses=[config], commands=["config"])
                    self.assertEqual((code, stdout, bodies), (1, "", [{}]))
                    self.assertIn("Upgrade or restart", stderr)
                    self.assertIn("--job", stderr)
                    self.assertIn("--attempt", stderr)

    def test_reply_rejects_incomplete_or_malformed_targets_before_sending(self):
        for options in (["--job", "17"], ["--attempt", "3"], ["--job", "17", "--job", "18", "--attempt", "3"],
                        ["--job", "17", "--attempt", "2", "--attempt", "3"]):
            with self.subTest(options=options):
                code, _, stderr, _ = self.run_cli("reply", "8", "Use CSV", *options, responses=[], commands=[])
                self.assertEqual(code, 1)
                self.assertIn("--job and --attempt", stderr)
        for invalid in ("0", "-1", "abc", "1.5", str(2**63)):
            for job, attempt in ((invalid, "3"), ("17", invalid)):
                with self.subTest(job=job, attempt=attempt):
                    code, _, _, _ = self.run_cli("reply", "8", "Use CSV", "--job", job, "--attempt", attempt,
                                                 responses=[], commands=[])
                    self.assertEqual(code, 1)

    def test_distributed_experiment_uses_distinct_command_for_legacy_servers(self):
        query = 'SELECT "literal $value";\nSELECT 2;'
        for scenario, options, endpoint, extra in [
            ("run", [], "experiment", {}),
            (query, ["--deployment", "ydb", "--slice", "pair", "--revision", "a" * 40], "cluster-experiment",
             {"revision": "a" * 40, "cluster": {"slice": "pair", "min_hosts": 1, "labels": [], "deployment": "ydb"}}),
            (query, ["--deployment", "ydb", "--min-hosts", "3", "--label", "ssd", "--label", "test"],
             "cluster-experiment", {"cluster": {"min_hosts": 3, "labels": ["ssd", "test"], "deployment": "ydb"}}),
        ]:
            result = {"id": 8, "state": "delivered", "title": "Проверка", "revision": "a" * 40}
            for mode in ([], ["--json"]):
                with self.subTest(endpoint=endpoint, mode=mode, options=options):
                    code, stdout, stderr, bodies = self.run_cli(
                        *mode, "experiment", "8", scenario, "--pass-condition", "passes",
                        *options, responses=[result], commands=[endpoint])
                    self.assertEqual((code, stderr), (0, ""))
                    self.assertEqual(stdout, json.dumps(result, indent=None if mode else 2, ensure_ascii=False) + "\n")
                    self.assertEqual(bodies, [{"task": 8, "scenario": scenario, "pass_condition": "passes", **extra}])

    def test_experiment_accepts_merged_and_minimal_task_responses(self):
        for result in ({"id": 8, "state": "merged", "experiments": 1}, {"id": 8}):
            with self.subTest(result=result):
                code, stdout, stderr, _ = self.run_cli(
                    "experiment", "8", "run", "--pass-condition", "passes", responses=[result], commands=["experiment"])
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(json.loads(stdout), result)

    def test_uncertain_experiment_submission_directs_user_to_turns_without_retrying(self):
        for mode in ([], ["--json"]):
            for endpoint, options in (("experiment", []), ("cluster-experiment", ["--deployment", "ydb"])):
                for response, detail in (
                    (TimeoutError("timed out"), "timed out"),
                    (ConnectionResetError(), "ConnectionResetError"),
                    (URLError("connection lost"), "connection lost"),
                    (HTTPError("https://example.test:9876", 502, "Bad Gateway", {},
                               BytesIO(b"<html>Bad Gateway</html>")), "502: Bad Gateway"),
                    (HTTPError("https://example.test:9876", 504, "Gateway Timeout", {},
                               BytesIO(b"<html>Gateway Timeout</html>")), "504: Gateway Timeout"),
                    (HTTPError("https://example.test:9876", 504, "Gateway Timeout", {},
                               BytesIO(b'{"error":"Upstream timed out"}')), "Upstream timed out"),
                    (HTTPError("https://example.test:9876", 502, "Bad Gateway", {},
                               interrupted_response(OverflowError())), "HTTP Error 502: Bad Gateway"),
                    (interrupted_response(IncompleteRead(b'{"id":', 2)), "IncompleteRead"),
                    (interrupted_response(OverflowError("response length too large")), "response length too large"),
                    (BytesIO(b'{"id":'), "Expecting value"),
                    (BytesIO(b'{"id":NaN,"id":8}'), "NaN"),
                    (BytesIO(b'{"id":8,"priority":NaN}'), "Invalid JSON"),
                    (BytesIO(b'{"id":8,"priority":Infinity}'), "Invalid JSON"),
                    (BytesIO(b'{"id":8,"priority":-Infinity}'), "Invalid JSON"),
                    (BytesIO(b'\xff'), "decode"),
                    (BytesIO(b'{"id":8,"title":"\xed\xa0\x80"}'), "utf-8"),
                    (BytesIO(b'{"id":8,"title":"\\ud800"}'), "surrogates"),
                    (BytesIO(b'null'), "object"),
                    ({"id": 9, "state": "delivered"}, "task #9"),
                    ({"id": 8, "revision": "b" * 40}, "revision"),
                    ({"id": 8, "state": "draft"}, "state 'draft'"),
                    ({"id": 8, "experiments": 0}, "experiments=0"),
                    ({}, "task ID"),
                    ({"id": 8.0}, "task ID"),
                ):
                    with self.subTest(mode=mode, endpoint=endpoint, detail=detail):
                        code, stdout, stderr, bodies = self.run_cli(
                            *mode, "--url", "https://example.test:9876/", "experiment", "8", "SELECT 1;",
                            "--pass-condition", "one row", "--revision", "a" * 40, *options,
                            responses=[response], commands=[endpoint])
                        self.assertEqual(bodies[0]["revision"], "a" * 40)
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertIn(detail, stderr)
                        self.assertIn("task #8", stderr)
                        self.assertIn("may already have scheduled", stderr)
                        self.assertIn("experiment turns before submitting again", stderr)
                        self.assertIn("python3 -m zavod --url https://example.test:9876 show 8", stderr)
                        self.assertEqual("Repeating the YDB query can change persistent data again" in stderr,
                                         endpoint == "cluster-experiment")

    def test_experiment_recovery_reuses_custom_token_file(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "server's token"
            token_file.write_text("test-token\n")
            env = {"ZAVOD_TOKEN": "", "ZAVOD_TOKEN_FILE": str(Path(directory) / "missing")}
            url = "https://example.test:9876"
            for mode in ([], ["--json"]):
                for endpoint, options in (("experiment", []), ("cluster-experiment", ["--deployment", "ydb"])):
                    with self.subTest(mode=mode, endpoint=endpoint):
                        code, stdout, stderr, _ = self.run_http(
                            *mode, "--url", url, "--token-file", str(token_file), "experiment", "8", "SELECT 1;",
                            "--pass-condition", "one row", "--revision", "a" * 40, *options,
                            responses=[TimeoutError()], commands=[endpoint], env=env)
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertNotIn("test-token", stderr)
                        command = next(line for line in stderr.splitlines() if line.startswith("python3 -m zavod "))
                        args = shlex.split(command)[3:]
                        self.assertEqual(args, ["--url", url, "--token-file", str(token_file), "show", "8"])
                        task = {"id": 8, "revision": "b" * 40,
                                "turns": [{"stage": "experiment", "revision": "a" * 40}]}
                        code, stdout, stderr, bodies = self.run_http(
                            *args, responses=[BytesIO(json.dumps(task).encode())], commands=["show"], env=env)
                        self.assertEqual((code, stderr, bodies), (0, "", [{"task": 8}]))
                        self.assertEqual(json.loads(stdout), task)

    def test_invalid_experiment_url_fails_before_submission(self):
        for mode in ([], ["--json"]):
            for options in ([], ["--deployment", "ydb"]):
                for url in ("http:///host", "https://:8765", "ftp://example.test", "http://example.test:99999"):
                    with self.subTest(mode=mode, options=options, url=url):
                        code, stdout, stderr, _ = self.run_cli(
                            *mode, "--url", url, "experiment", "8", "SELECT 1;", "--pass-condition", "one row",
                            *options, responses=[], commands=[])
                        self.assertEqual((code, stdout), (1, ""))
                        self.assertTrue(stderr.startswith("zavod: "))
                        self.assertNotIn("scheduled", stderr)
                        self.assertNotIn("show", stderr)
                        self.assertNotIn("Repeating", stderr)

    def test_experiment_rejection_preserves_server_message(self):
        for mode in ([], ["--json"]):
            for endpoint, options in (("experiment", []), ("cluster-experiment", ["--deployment", "ydb"])):
                with self.subTest(mode=mode, endpoint=endpoint):
                    error = HTTPError("http://localhost", 400, "Bad Request", {},
                                      BytesIO(b'{"error":"The delivered revision changed."}'))
                    code, stdout, stderr, _ = self.run_cli(
                        *mode, "experiment", "8", "SELECT 1;", "--pass-condition", "one row",
                        *options, responses=[error], commands=[endpoint])
                    self.assertEqual((code, stdout, stderr), (1, "", "zavod: The delivered revision changed.\n"))

    def test_truncated_rejection_still_reports_http_status(self):
        for failure in (IncompleteRead(b'{"error":', 20), OverflowError()):
            with self.subTest(failure=failure):
                error = HTTPError("http://localhost", 400, "Bad Request", {}, interrupted_response(failure))
                code, stdout, stderr, _ = self.run_cli(
                    "experiment", "8", "run", "--pass-condition", "passes", responses=[error], commands=["experiment"])
                self.assertEqual((code, stdout, stderr), (1, "", f"zavod: {error}\n"))

    def test_cluster_recovery_lists_only_snapshot_details_even_after_task_deletion(self):
        recovery = {"id": 7, "name": "Pair", "status": "manual recovery required", "job": 42,
                    "manual_cleanup": {"run": "0123456789abcdef0123456789abcdef", "hosts": ["node2", "node1"]}}
        legacy = {"id": 9, "name": "Old", "status": "manual cleanup required", "job": None,
                  "manual_cleanup": {"run": "old-run", "hosts": ["former"]}}
        view = {"tasks": [], "jobs": [], "cluster_hosts": [{"id": 1, "hostname": "current"}], "clusters": [
            {"id": 1, "name": "Idle", "status": "available"},
            {**recovery, "hosts": [1], "deployment": "ydb"},
            {"id": 8, "name": "Active", "status": "reserved", "job": 43},
            {**legacy, "hosts": [], "deployment": None},
            {"id": 10, "name": "Busy", "status": "cleaning", "job": 44},
        ]}
        code, stdout, stderr, bodies = self.run_cli("cluster-recovery", responses=[view], commands=["view"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"page": "clusters"}]))
        self.assertEqual(stdout.splitlines(), [
            "Cluster #7  Pair  manual recovery required  Turn #42",
            "  Run 0123456789abcdef0123456789abcdef  Hosts: node2, node1",
            "Cluster #9  Old  manual cleanup required",
            "  Run old-run  Hosts: former",
        ])
        code, stdout, stderr, bodies = self.run_cli("--json", "cluster-recovery", responses=[view], commands=["view"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"page": "clusters"}]))
        self.assertEqual(json.loads(stdout), [recovery, legacy])

    def test_cluster_recovery_empty_inventory_and_no_matches(self):
        idle = {"id": 1, "name": "Idle", "status": "available", "manual_cleanup": None}
        for clusters in ([], [idle]):
            for options in ([], ["--json"]):
                with self.subTest(clusters=clusters, options=options):
                    code, stdout, stderr, bodies = self.run_cli(
                        *options, "cluster-recovery", responses=[{"clusters": clusters}], commands=["view"])
                    self.assertEqual((code, stderr, bodies), (0, "", [{"page": "clusters"}]))
                    self.assertEqual(stdout, "[]\n" if options else "No clusters await manual recovery or cleanup.\n")

    def test_cluster_recovery_rejects_unavailable_or_incomplete_inventory_before_output(self):
        cluster = {"id": 1, "name": "Lab", "status": "manual recovery required"}
        valid = {**cluster, "manual_cleanup": {"run": "abc", "hosts": ["node"]}}
        invalid = [None, {}, cluster, {**cluster, "status": "manual cleanup required"},
                   {**valid, "job": "42"}, {**valid, "id": True}, {**valid, "name": ""}, {**valid, "status": None}]
        for cleanup in (True, {}, {"hosts": ["node"]}, {"run": "abc"}, {"run": "abc", "hosts": []},
                        {"run": "abc", "hosts": "node"}, {"run": "abc", "hosts": ["node", 2]}):
            invalid.append({**cluster, "manual_cleanup": cleanup})
        views = [None, {"tasks": []}, {"clusters": {}}, *({"clusters": [valid, row]} for row in invalid)]
        for view in views:
            for options in ([], ["--json"]):
                with self.subTest(view=view, options=options):
                    code, stdout, stderr, bodies = self.run_cli(
                        *options, "cluster-recovery", responses=[view], commands=["view"])
                    self.assertEqual((code, stdout, bodies), (1, "", [{"page": "clusters"}]))
                    self.assertTrue(stderr.startswith("zavod: "))

    def test_skip_experiment_requires_the_selected_turns_revision(self):
        revision = "a" * 40
        args = ("skip-experiment", "8", "17")
        result = dict(task=8, id=17, status="done", outcome="skipped", result_revision=revision, attempts=0)
        code, stdout, stderr, bodies = self.run_cli(*args, "--revision", revision, responses=[result],
                                                   commands=["skip-experiment"])
        self.assertEqual((code, stderr, bodies), (0, "", [dict(task=8, job=17, revision=revision)]))
        self.assertEqual(json.loads(stdout), result)
        with self.assertRaises(SystemExit) as rejected:
            self.run_cli(*args, responses=[])
        self.assertEqual(rejected.exception.code, 2)

    def test_cluster_options_require_explicit_ydb_and_positive_host_count(self):
        args = ("experiment", "8", "SELECT 1;", "--pass-condition", "one row")
        for options in (("--label", "ssd"), ("--min-hosts", "3"), ("--deployment", "ydb", "--min-hosts", "0")):
            for mode in ([], ["--json"]):
                with self.subTest(options=options, mode=mode):
                    code, stdout, stderr, _ = self.run_cli(*mode, *args, *options, responses=[], commands=[])
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("at least one host" if "--deployment" in options else "require --deployment", stderr)
                    self.assertNotIn("show", stderr)
                    self.assertNotIn("scheduled", stderr)
        for mode in ("podman", "bare-metal"):
            with self.subTest(mode=mode), self.assertRaises(SystemExit) as rejected:
                self.run_cli(*args, "--deployment", mode, responses=[])
            self.assertEqual(rejected.exception.code, 2)

    def test_priority_sends_signed_value_and_prints_updated_task(self):
        for options, value in (([], "+7"), (["--json"], "-3")):
            with self.subTest(value=value):
                task = {"id": 8, "state": "active", "priority": int(value)}
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "priority", "8", value, responses=[task], commands=["priority"])
                self.assertEqual((code, stderr, bodies), (0, "", [{"task": 8, "priority": int(value)}]))
                self.assertEqual(json.loads(stdout), task)
        with self.assertRaises(SystemExit) as rejected:
            self.run_cli("priority", "8", "1.5", responses=[])
        self.assertEqual(rejected.exception.code, 2)

    def test_list_labels_only_deliveries_with_known_merge_modes(self):
        legacy = {"id": 3, "state": "delivered", "priority": 0, "title": "Ship", "repository": "/api",
                  "turn_summary": []}
        manual = dict(legacy, id=1, auto_merge=0)
        automatic = dict(legacy, id=2, auto_merge=1,
                         turn_summary=[{"stage": "auto_merge", "status": "failed", "count": 1}])
        tasks = [manual, automatic, legacy, dict(manual, id=4, state="merged")]
        code, stdout, stderr, bodies = self.run_cli("list", "--include-merged", responses=[tasks], commands=["list"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"include_merged": True}]))
        self.assertEqual(stdout.splitlines(), [
            "#1  delivered   priority 0  Ship  (/api)  manual merge",
            "#2  delivered   priority 0  Ship  (/api)  auto-merge enabled",
            "#3  delivered   priority 0  Ship  (/api)",
            "#4  merged      priority 0  Ship  (/api)",
        ])
        code, stdout, stderr, _ = self.run_cli(
            "--json", "list", "--include-merged", responses=[tasks], commands=["list"])
        self.assertEqual((code, json.loads(stdout), stderr), (0, tasks, ""))
        code, stdout, stderr, _ = self.run_cli("list", "--needs-attention", responses=[tasks], commands=["list"])
        self.assertEqual((code, stdout, stderr), (
            0, "#2  delivered   priority 0  Ship  (/api)  auto-merge enabled  auto_merge failed ×1\n", ""))

    def test_list_needs_attention_shows_all_blockers_in_server_order(self):
        tasks = [
            {"id": 8, "state": "delivered", "priority": 0, "title": "Ship", "repository": "/api",
             "turn_summary": [{"stage": "auto_merge", "status": "failed", "count": 1}]},
            {"id": 9, "state": "active", "priority": 2, "title": "Busy", "repository": "/api",
             "turn_summary": [{"stage": "implement", "status": "running", "count": 1},
                              {"stage": "help", "status": "queued", "count": 2}]},
            {"id": 10, "state": "active", "priority": 1, "title": "Decide", "repository": "/web",
             "turn_summary": [{"stage": "human_design_review", "status": "waiting_input", "count": 1}]},
            {"id": 11, "state": "active", "priority": 3, "title": "Review", "repository": "/api",
             "turn_summary": [{"stage": "code_review", "status": "waiting_input", "count": 1},
                              {"stage": "help", "status": "running", "count": 1},
                              {"stage": "help", "status": "failed", "count": 2}]},
        ]
        code, stdout, stderr, bodies = self.run_cli("list", "--needs-attention", responses=[tasks], commands=["list"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"include_merged": False}]))
        self.assertEqual(stdout.splitlines(), [
            "#8  delivered   priority 0  Ship  (/api)  auto_merge failed ×1",
            "#10  active      priority 1  Decide  (/web)  human_design_review waiting_input ×1",
            "#11  active      priority 3  Review  (/api)  code_review waiting_input ×1, help failed ×2",
        ])

    def test_list_needs_attention_preserves_matching_json_rows_and_scope(self):
        merged = {"id": 6, "state": "merged", "repository": "/api", "revision": "abc",
                  "turn_summary": [{"stage": "help", "status": "failed", "count": 2},
                                   {"stage": "help", "status": "queued", "count": 1}]}
        draft = {"id": 7, "state": "draft", "repository": "/api", "turn_summary": []}
        active = {"id": 8, "state": "active", "repository": "/api", "waiting_input": 1,
                  "turn_summary": [{"stage": "implement", "status": "waiting_input", "count": 1}]}
        code, stdout, stderr, bodies = self.run_cli(
            "--json", "list", "--needs-attention", "--repo", "api", "--include-merged",
            responses=[[merged, draft, active]], commands=["list"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"repo": "api", "include_merged": True}]))
        self.assertEqual(json.loads(stdout), [merged, active])

    def test_list_needs_attention_empty_and_no_matches(self):
        queued = {"turn_summary": [{"stage": "implement", "status": "queued", "count": 1}]}
        for tasks in ([], [{"turn_summary": []}], [queued]):
            with self.subTest(tasks=tasks):
                code, stdout, stderr, _ = self.run_cli("list", "--needs-attention", responses=[tasks])
                self.assertEqual((code, stdout, stderr), (0, "No tasks need attention.\n", ""))
                code, stdout, stderr, _ = self.run_cli("--json", "list", "--needs-attention", responses=[tasks])
                self.assertEqual((code, json.loads(stdout), stderr), (0, [], ""))

    def test_list_needs_attention_rejects_missing_or_incomplete_summaries_before_output(self):
        failed = {"id": 1, "turn_summary": [{"stage": "help", "status": "failed", "count": 1}]}
        incomplete = {"turn_summary": [{"stage": "help", "status": None, "count": 1}]}
        for tasks in ([{"waiting_input": 0}], [failed, {"turn_summary": None}], [incomplete]):
            for options in ([], ["--json"]):
                with self.subTest(tasks=tasks, options=options):
                    code, stdout, stderr, _ = self.run_cli(
                        *options, "list", "--needs-attention", responses=[tasks], commands=["list"])
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertIn("turn_summary", stderr)

    def test_unfiltered_list_preserves_output_with_and_without_summaries(self):
        legacy = {"id": 1, "state": "active", "priority": 1, "title": "Fix", "repository": "/api"}
        current = {**legacy, "turn_summary": [{"stage": "help", "status": "failed", "count": 1}]}
        queued = {**legacy, "turn_summary": [{"stage": "auto_merge", "status": "queued", "count": 1}]}
        for task in (legacy, current, queued):
            with self.subTest(task=task):
                code, stdout, stderr, bodies = self.run_cli("list", responses=[[task]], commands=["list"])
                self.assertEqual((code, stderr, bodies), (0, "", [{"include_merged": False}]))
                self.assertEqual(stdout, "#1  active      priority 1  Fix  (/api)\n")
                code, stdout, stderr, _ = self.run_cli("--json", "list", responses=[[task]])
                self.assertEqual((code, json.loads(stdout), stderr), (0, [task], ""))

    def test_list_shows_deferred_auto_merge_deadlines_without_changing_json_or_attention(self):
        queued = {"stage": "auto_merge", "status": "queued", "count": 1}
        retry = {"retry_at": 1800003600, "reason": "GitHub\r\nrate\tlimit\x00\x1b\x9b\u202e  reached"}
        task = {"id": 1, "state": "delivered", "priority": 1, "title": "Ship", "repository": "/api",
                "turn_summary": [queued], "deferred_auto_merge": retry}
        blocked = dict(task, id=2, deferred_auto_merge={"retry_at": 1800000000, "reason": None},
                       turn_summary=[queued, {"stage": "help", "status": "failed", "count": 1}])
        tasks = [dict(task, auto_merge=1), blocked]
        with patch("zavod.__main__.time", return_value=1800000000):
            code, stdout, stderr, bodies = self.run_cli("list", "--repo", "api", responses=[tasks], commands=["list"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"repo": "api", "include_merged": False}]))
        self.assertEqual(stdout.splitlines(), [
            "#1  delivered   priority 1  Ship  (/api)  auto-merge enabled, deferred, earliest retry "
            "2027-01-15 09:00:00 UTC (upcoming)  GitHub rate limit reached",
            "#2  delivered   priority 1  Ship  (/api)  auto-merge deferred, earliest retry "
            "2027-01-15 08:00:00 UTC (elapsed)",
        ])
        code, stdout, stderr, _ = self.run_cli("--json", "list", responses=[tasks], commands=["list"])
        self.assertEqual((code, json.loads(stdout), stderr), (0, tasks, ""))
        code, stdout, stderr, _ = self.run_cli("list", "--needs-attention", responses=[tasks], commands=["list"])
        self.assertEqual((code, stdout, stderr), (0, "#2  delivered   priority 1  Ship  (/api)  help failed ×1\n", ""))

    def test_list_limits_long_merge_diagnostics(self):
        task = {"id": 1, "state": "delivered", "priority": 1, "title": "Ship", "repository": "/api",
                "deferred_auto_merge": {"retry_at": 1, "reason": "x" * 1000}}
        code, stdout, stderr, _ = self.run_cli("list", responses=[[task]], commands=["list"])
        self.assertEqual((code, stderr), (0, ""))
        self.assertTrue(stdout.endswith("(elapsed)  " + "x" * 119 + "…\n"))

    def test_cleanup_worktree_reports_the_result_for_one_task(self):
        for outcome in ("removed", "absent", "kept"):
            result = {"task": 8, "outcome": outcome}
            if outcome == "kept":
                result["reason"] = "The worktree contains extra files."
            code, stdout, stderr, bodies = self.run_cli("cleanup-worktree", "8", responses=[result],
                                                       commands=["cleanup-worktree"])
            self.assertEqual((code, stderr, bodies), (int(outcome == "kept"), "", [{"task": 8}]))
            self.assertEqual(json.loads(stdout), result)

    def test_retry_one_turn_preserves_existing_request_and_response(self):
        queued = {"id": 8, "status": "queued", "attempts": 2}
        for options in ([], ["--json"]):
            with self.subTest(options=options):
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "retry", "8", responses=[queued], commands=["retry"])
                self.assertEqual((code, stderr, bodies), (0, "", [{"job": 8}]))
                self.assertEqual(json.loads(stdout), queued)

                code, stdout, stderr, bodies = self.run_cli(
                    *options, "retry", "8", "--attempt", "2", responses=[RETRY_CONFIG, queued],
                    commands=["config", "retry"])
                self.assertEqual((code, stderr, bodies), (0, "", [{}, {"job": 8, "attempt": 2}]))
                self.assertEqual(json.loads(stdout), queued)

    def test_retry_attempt_requires_explicit_server_support_before_mutation(self):
        for options in ([], ["--json"]):
            for config in (LEGACY_CONFIG, {"supports_retry_attempt": False}, {"supports_retry_attempt": "true"}):
                with self.subTest(options=options, config=config):
                    code, stdout, stderr, bodies = self.run_cli(
                        *options, "retry", "8", "--attempt", "1", responses=[config], commands=["config"])
                    self.assertEqual((code, stdout, bodies), (1, "", [{}]))
                    self.assertIn("Upgrade or restart", stderr)
                    self.assertIn("--attempt", stderr)

    def test_retry_stale_attempt_reports_error_without_fallback(self):
        message = "The selected turn has since run again"
        for options in ([], ["--json"]):
            with self.subTest(options=options):
                error = HTTPError("/api/retry", 400, "Bad Request", {}, StringIO(json.dumps({"error": message})))
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "retry", "8", "--attempt", "1", responses=[RETRY_CONFIG, error],
                    commands=["config", "retry"])
                self.assertEqual((code, stdout, bodies), (1, "", [{}, {"job": 8, "attempt": 1}]))
                self.assertIn(message, stderr)

    def test_retry_rejects_invalid_attempts_and_multiple_ids_before_requests(self):
        for args in (("8", "--attempt", "0"), ("8", "--attempt", "-1"), ("8", "--attempt", str(2**63)),
                     ("8", "9", "--attempt", "2"), ("8", "8", "--attempt", "2")):
            with self.subTest(args=args):
                code, stdout, stderr, _ = self.run_cli("retry", *args, responses=[], commands=[])
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("--attempt", stderr)
        with self.assertRaises(SystemExit) as rejected:
            self.run_cli("retry", "8", "--attempt", "1.5", responses=[])
        self.assertEqual(rejected.exception.code, 2)

    def test_cli_enables_human_design_review_and_targets_a_pending_turn(self):
        code, _, stderr, bodies = self.run_cli("draft", "Update the parser", "--human-design-review",
                                              responses=[{"human_design_review": 1}], commands=["draft"])
        self.assertEqual((code, stderr, bodies),
                         (0, "", [{"title": "Update the parser", "human_design_review": True}]))
        code, _, stderr, bodies = self.run_cli("review-design", "5", "12", "changes", "--message", "Cover old inputs",
                                              responses=[{}], commands=["review-design"])
        self.assertEqual((code, stderr, bodies),
                         (0, "", [{"task": 5, "job": 12, "decision": "changes", "message": "Cover old inputs"}]))

    def test_cli_enables_and_submits_human_code_review(self):
        code, _, stderr, bodies = self.run_cli("edit", "5", "--human-code-review",
                                              responses=[{"human_code_review": 1}], commands=["edit"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"task": 5, "human_code_review": True}]))
        comment = dict(path="file", side="base", line=3, end_line=6, message="Keep this")
        code, _, stderr, bodies = self.run_cli("review-code", "5", "changes", "--job", "12", "--base", "a",
                                              "--revision", "b", "--comment", json.dumps(comment),
                                              responses=[{}], commands=["review-code"])
        self.assertEqual((code, stderr, bodies), (0, "", [dict(task=5, job=12, base="a", revision="b",
                                                              decision="changes", comments=[comment])]))

    def test_cli_reviews_the_displayed_delivery(self):
        for decision, version in (("approve", 0), ("changes", 37)):
            code, _, error, bodies = self.run_cli(
                "review-code", "5", decision, "--delivery-version", str(version), "--base", "a", "--revision", "b",
                "--message", "Feedback", responses=[{}], commands=["review-code"])
            self.assertEqual((code, error, bodies), (0, "", [dict(task=5, delivery_version=version, base="a",
                                                                  revision="b", decision=decision, message="Feedback")]))

    def test_retry_selected_turns_returns_each_result_in_both_output_modes(self):
        turns = [{"id": 5, "attempts": 2, "status": "failed"},
                 {"id": 3, "attempts": 1, "status": "running"},
                 {"id": 1, "attempts": 3, "status": "failed"}]
        results = {"results": [{"id": 1, "outcome": "queued"}, {"id": 4, "outcome": "not_found"},
                               {"id": 3, "outcome": "not_failed"}, {"id": 5, "outcome": "turn_changed"}]}
        for options in ([], ["--json"]):
            with self.subTest(options=options):
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "retry", "1", "4", "1", "3", "5", responses=[turns, results], commands=["jobs", "retry"])
                self.assertEqual((code, stderr), (1, ""))
                self.assertEqual(bodies, [
                    {"ids": [1, 4, 3, 5]},
                    {"jobs": [{"id": 1, "attempt": 3}, {"id": 4, "attempt": None},
                              {"id": 3, "attempt": None}, {"id": 5, "attempt": 2}]},
                ])
                if options:
                    self.assertEqual(json.loads(stdout), results)
                else:
                    self.assertEqual(stdout.splitlines(),
                                     ["#1  queued", "#4  not found", "#3  not failed", "#5  turn changed"])

    def test_retry_selected_turns_succeeds_when_all_are_queued(self):
        turns = [{"id": job_id, "status": "failed", "attempts": 1} for job_id in (2, 8)]
        results = {"results": [{"id": job_id, "outcome": "queued"} for job_id in (2, 8)]}
        code, stdout, stderr, _ = self.run_cli("--json", "retry", "2", "8", responses=[turns, results])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout), results)

    def test_legacy_config_read_and_limit_update(self):
        code, stdout, stderr, bodies = self.run_cli("config", responses=[LEGACY_CONFIG])
        self.assertEqual((code, stderr, bodies), (0, "", [{}]))
        self.assertEqual(stdout.splitlines(), [
            "Parallel agent limit 1, scheduling enabled",
            "This server does not report its start time or revision.",
        ])

        updated = {**LEGACY_CONFIG, "parallelism": 2}
        code, stdout, stderr, bodies = self.run_cli("--json", "config", "--limit", "2", responses=[updated])
        self.assertEqual((code, stderr, bodies), (0, "", [{"limit": 2}]))
        self.assertEqual(json.loads(stdout), updated)

    def test_config_reports_the_running_server(self):
        started = "2026-03-10T09:30:45.123456+00:00"
        for revision in ("1234567890abcdef1234567890abcdef12345678", None):
            with self.subTest(revision=revision):
                config = {**LEGACY_CONFIG, "server_started_at": started, "server_revision": revision}
                code, stdout, stderr, bodies = self.run_cli("config", responses=[config])
                self.assertEqual((code, stderr, bodies), (0, "", [{}]))
                self.assertIn(f"Server started: {started}", stdout.splitlines())
                self.assertIn(f"Server revision: {revision or 'Unavailable'}", stdout.splitlines())

                code, stdout, stderr, bodies = self.run_cli("--json", "config", responses=[config])
                self.assertEqual((code, stderr, bodies), (0, "", [{}]))
                self.assertEqual(json.loads(stdout), config)

    def test_config_reports_experiment_capacity_and_backlog(self):
        for slots, active in ((0, 0), (2, 1)):
            for allowed in (True, False):
                with self.subTest(slots=slots, allowed=allowed):
                    config = {**LEGACY_CONFIG, "allow_local_builds": allowed, "build_slots": slots,
                              "active_experiments": active, "queued_experiments": 6}
                    code, stdout, stderr, bodies = self.run_cli("config", responses=[config], commands=["config"])
                    self.assertEqual((code, stderr, bodies), (0, "", [{}]))
                    self.assertIn(f"Experiments · {active} active · 6 queued · {slots} configured build slots",
                                  stdout.splitlines())
                    self.assertEqual("--build-slots" in stdout, slots == 0)
                    self.assertEqual("config --allow-local-builds" in stdout, not allowed)

                    code, stdout, stderr, bodies = self.run_cli("--json", "config", responses=[config],
                                                                commands=["config"])
                    self.assertEqual((code, stderr, bodies), (0, "", [{}]))
                    self.assertEqual(json.loads(stdout), config)

    def test_cli_reports_unsupported_model_writes_in_both_output_modes(self):
        for options, model in (([], "test-model"), (["--json"], "test-model"), (["--json"], "")):
            with self.subTest(options=options, model=model):
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "config", "--author-model", model, responses=[LEGACY_CONFIG])
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("Restart the Zavod server", stderr)
                self.assertEqual(bodies, [{"models": {"author": model}}])

    def test_legacy_server_keeps_limit_when_combined_model_write_fails(self):
        code, stdout, stderr, bodies = self.run_cli(
            "config", "--limit", "2", "--author-model", "test-model", responses=[LEGACY_CONFIG])
        self.assertEqual((code, stdout, bodies), (1, "", [{}]))
        self.assertIn("Restart the Zavod server", stderr)

    def test_current_server_accepts_combined_update(self):
        before = {**LEGACY_CONFIG, "models": dict.fromkeys(("author", "reviewer", "experimenter", "helper"))}
        models = {**before["models"], "author": "test-model"}
        after = {**before, "parallelism": 2, "models": models}
        code, stdout, stderr, bodies = self.run_cli(
            "--json", "config", "--limit", "2", "--author-model", "test-model", responses=[before, after])
        self.assertEqual((code, stderr, bodies), (0, "", [{}, {"limit": 2, "models": {"author": "test-model"}}]))
        self.assertEqual(json.loads(stdout), after)

    def test_role_options_are_partial_and_fast_mode_can_be_reset(self):
        config = {**LEGACY_CONFIG, "models": {"author": "sample"}, "reasoning_efforts": {"author": "high"},
                  "fast_modes": {"author": False}}
        code, stdout, stderr, bodies = self.run_cli(
            "config", "--author-reasoning-effort", "high", "--author-fast-mode", "off", responses=[config, config])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(bodies, [{}, {"reasoning_efforts": {"author": "high"}, "fast_modes": {"author": False}}])
        self.assertIn("Author model: sample · Reasoning high · Fast mode off", stdout)
        for flag, value in (("on", True), ("default", None)):
            changed = {**config, "fast_modes": {"author": value}}
            code, _, stderr, bodies = self.run_cli(
                "config", "--author-fast-mode", flag, responses=[changed])
            self.assertEqual((code, stderr, bodies), (0, "", [{"fast_modes": {"author": value}}]))

    def test_old_server_keeps_model_if_it_cannot_apply_reasoning_level(self):
        config = {**LEGACY_CONFIG, "models": {"author": "old"}}
        code, _, stderr, bodies = self.run_cli("config", "--author-model", "new", "--author-reasoning-effort",
                                              "high", responses=[config])
        self.assertEqual((code, bodies), (1, [{}]))
        self.assertIn("Restart the Zavod server", stderr)

    def test_model_catalog_displays_selectable_options(self):
        catalog = {"models": [{"id": "sample", "name": "Sample Model",
                               "reasoning_efforts": ["low", "high"], "supports_fast_mode": True}]}
        code, stdout, stderr, bodies = self.run_cli("model-catalog", responses=[catalog])
        self.assertEqual((code, stderr, bodies), (0, "", [{}]))
        self.assertIn("sample (Sample Model) · Reasoning low, high · Fast mode supported", stdout)

    def test_chat_shows_the_model_on_the_agent_message(self):
        created = "2026-12-10 10:00:00"
        helper = {"id": 8, "created": created, "speaker": "helper", "revision": None, "body": "Ready."}
        user = {"id": 9, "created": created, "speaker": "user", "revision": None, "body": "Thanks."}
        for info, expected in (
            ({"model": "sample", "reasoning_effort": "low", "fast_mode": False},
             "sample · Reasoning low · Fast mode off requested"),
            ({"model": None, "reasoning_effort": None, "fast_mode": None},
             "Codex default · Reasoning Codex default · Fast mode default"),
            ({"model": None, "effective_model": "sample", "reasoning_effort": None,
              "effective_reasoning_effort": "Deep", "fast_mode": None, "effective_fast_mode": True},
             "Codex default (sample) · Reasoning Codex default (Deep) · Fast mode Codex default (on)"),
            ({"model": "sample", "effective_model": "sample", "reasoning_effort": "low",
              "effective_reasoning_effort": "high", "fast_mode": True, "effective_fast_mode": False},
             "sample · Reasoning high (low requested) · Fast mode off (on requested)"),
            ({"model": "requested", "effective_model": "sample", "reasoning_effort": "low", "fast_mode": None},
             "sample (requested requested) · Reasoning low · Fast mode default"),
        ):
            with self.subTest(info=info):
                code, stdout, stderr, bodies = self.run_cli("chat", responses=[[{**helper, "model_info": info}, user]])
                self.assertEqual((code, stderr, bodies), (0, "", [{}]))
                self.assertIn(f"helper  Model {expected}\nReady.", stdout)
                self.assertIn("user\nThanks.", stdout)

    def test_cli_sends_and_displays_automatic_conflict_resolution_setting(self):
        for enabled, flag in ((True, "--auto-resolve-conflicts"), (False, "--no-auto-resolve-conflicts")):
            with self.subTest(enabled=enabled):
                settings = {"auto_resolve_conflicts": enabled}
                code, stdout, stderr, bodies = self.run_cli("config", flag, responses=[{**LEGACY_CONFIG, **settings}])
                self.assertEqual((code, stderr, bodies), (0, "", [settings]))
                self.assertIn(f"Automatic conflict resolution after merges {'enabled' if enabled else 'disabled'}", stdout)

    def test_cli_sends_and_displays_local_build_setting(self):
        for enabled, flag, status in (
            (True, "--allow-local-builds", "Local builds and tests allowed."),
            (False, "--no-allow-local-builds", "Local experiment scheduling paused. "
             "New author and helper turns are instructed to skip local builds and tests. "
             "Active turns can finish. Git hooks can still run local checks."),
        ):
            with self.subTest(enabled=enabled):
                settings = {"allow_local_builds": enabled}
                code, stdout, stderr, bodies = self.run_cli("config", flag, responses=[{**LEGACY_CONFIG, **settings}])
                self.assertEqual((code, stderr, bodies), (0, "", [settings]))
                self.assertIn(status, stdout.splitlines())
                self.assertNotIn("Experiments ·", stdout)
                self.assertNotIn("--build-slots", stdout)
                self.assertNotIn("--allow-local-builds", stdout)

    def test_task_experiment_flags_require_server_acknowledgment(self):
        legacy = {"id": 1, "title": "Task"}
        for args, body in ((["draft", "Task"], {"title": "Task"}), (["edit", "1"], {"task": 1})):
            with self.subTest(command=args[0]):
                code, stdout, stderr, bodies = self.run_cli("--json", *args, responses=[legacy])
                self.assertEqual((code, stderr, bodies), (0, "", [body]))
                self.assertEqual(json.loads(stdout), legacy)

            for flag, enabled in (("--no-experiments", False), ("--experiments", True)):
                requested = [{**body, "experiments": enabled}]
                with self.subTest(command=args[0], flag=flag, server="legacy"):
                    code, stdout, stderr, bodies = self.run_cli(*args, flag, responses=[legacy])
                    self.assertEqual((code, stdout, bodies), (1, "", requested))
                    self.assertIn("Upgrade or restart the Zavod server", stderr)

                with self.subTest(command=args[0], flag=flag, server="different setting"):
                    result = {**legacy, "experiments": int(not enabled)}
                    code, stdout, stderr, bodies = self.run_cli("--json", *args, flag, responses=[result])
                    self.assertEqual((code, stdout, bodies), (1, "", requested))
                    self.assertIn("different experiment setting", stderr)

                with self.subTest(command=args[0], flag=flag, server="matching setting"):
                    result = {**legacy, "experiments": int(enabled)}
                    code, stdout, stderr, bodies = self.run_cli("--json", *args, flag, responses=[result])
                    self.assertEqual((code, stderr, bodies), (0, "", requested))
                    self.assertEqual(json.loads(stdout), result)

    def test_auto_merge_flags_set_or_override_the_draft_option(self):
        for args, body in ((["draft", "Task"], {"title": "Task"}), (["edit", "1"], {"task": 1}),
                           (["submit", "1"], {"task": 1})):
            for enabled, flag in ((True, "--auto-merge"), (False, "--no-auto-merge")):
                with self.subTest(command=args[0], flag=flag):
                    responses = [{"auto_merge": int(enabled)}]
                    expected = [{**body, "auto_merge": enabled}]
                    if args[0] == "submit":
                        responses.insert(0, {"auto_merge": 0})
                        expected.insert(0, body)
                    code, _, stderr, bodies = self.run_cli(*args, flag, responses=responses)
                    self.assertEqual((code, stderr, bodies), (0, "", expected))

    def test_enable_auto_merge_targets_an_existing_task(self):
        task = {"id": 8, "state": "active", "auto_merge": 1}
        code, stdout, stderr, bodies = self.run_cli(
            "enable-auto-merge", "8", responses=[task], commands=["enable-auto-merge"])
        self.assertEqual((code, stderr, bodies), (0, "", [{"task": 8}]))
        self.assertEqual(json.loads(stdout), task)

    def test_submit_with_auto_merge_checks_server_support_before_queueing(self):
        code, stdout, stderr, bodies = self.run_cli("submit", "1", "--auto-merge", responses=[{"id": 1}])
        self.assertEqual((code, stdout, bodies), (1, "", [{"task": 1}]))
        self.assertIn("Upgrade or restart the Zavod server", stderr)

    def test_branch_name_can_be_set_on_draft_and_cleared_on_edit(self):
        branch = "storage/disk/improve-trim-admission"
        created = {"id": 1, "title": "TRIM", "branch": branch}
        code, stdout, stderr, bodies = self.run_cli(
            "--json", "draft", "TRIM", "--branch", branch, responses=[created])
        self.assertEqual((code, stderr, bodies), (0, "", [{"title": "TRIM", "branch": branch}]))
        self.assertEqual(json.loads(stdout), created)

        cleared = {**created, "branch": None}
        code, stdout, stderr, bodies = self.run_cli("--json", "edit", "1", "--branch", "", responses=[cleared])
        self.assertEqual((code, stderr, bodies), (0, "", [{"task": 1, "branch": ""}]))
        self.assertEqual(json.loads(stdout), cleared)

    def test_title_can_be_omitted_on_draft_and_cleared_on_edit(self):
        created = {"id": 1, "title": "Handle empty input"}
        description = "Handle empty input\nReturn an empty result."
        code, stdout, stderr, bodies = self.run_cli(
            "--json", "draft", "--description", description, responses=[created])
        self.assertEqual((code, stderr, bodies), (0, "", [{"description": description}]))
        self.assertEqual(json.loads(stdout), created)

        code, stdout, stderr, bodies = self.run_cli(
            "--json", "edit", "1", "--title", "", responses=[created])
        self.assertEqual((code, stderr, bodies), (0, "", [{"task": 1, "title": ""}]))
        self.assertEqual(json.loads(stdout), created)
