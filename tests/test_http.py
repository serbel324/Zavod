import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from zavod.workspace import git


ROOT = Path(__file__).resolve().parents[1]


class HttpClientTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / "state"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "commit", "--allow-empty", "-qm", "base")
        self.env = {**os.environ, "ZAVOD_TOKEN_FILE": str(self.state / "token")}
        self.env.pop("ZAVOD_TOKEN", None)
        self.pipe = self.root / "ready"
        os.mkfifo(self.pipe)
        self.env["ZAVOD_TEST_PIPE"] = str(self.pipe)
        self.server = None
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.server = subprocess.Popen(
            [sys.executable, "-m", "zavod.server", "--state", str(self.state),
             "--port", "0", "--codex", str(ROOT / "tests" / "fake_codex.py"), "--build-slots", "1"],
            cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.url = self.startup_url()
        self.env["ZAVOD_URL"] = self.url

    def startup_url(self):
        with selectors.DefaultSelector() as selector:
            selector.register(self.server.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(10), "Server startup timed out")
        line = self.server.stdout.readline()
        if not line.startswith("Serving "):
            self.fail(line + self.server.stderr.read())
        return line.split()[1]

    def restart_from_client(self):
        self.assertEqual(self.cli("restart"), {"restarting": True})
        self.assertEqual(self.startup_url(), self.url)

    def stop(self):
        if self.server:
            self.server.terminate()
            self.server.communicate(timeout=10)
            self.server = None

    def cli(self, *args):
        process = subprocess.run([sys.executable, "-m", "zavod", "--json", *args], cwd=ROOT,
                                 env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def api(self, command, **data):
        token = (self.state / "token").read_text().strip()
        request = Request(self.url + "/api/" + command, json.dumps(data).encode(), {"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=25) as response:
            return json.load(response)

    def view(self, **data):
        return self.api("view", **data)

    def test_ydb_controller_directory_is_live_and_persists_across_restart(self):
        self.cli("add-repo", str(self.repo))
        before = self.view(page="clusters")
        self.assertEqual(before["config"]["ydb_root"], "")
        controller = str(self.root / "YDB tools")
        saved = self.api("config", ydb_root=f" {controller} ")
        self.assertEqual(saved["ydb_root"], controller)
        self.assertEqual(self.view(page="clusters", after=before["version"])["config"], saved)
        self.restart_from_client()
        self.assertEqual(self.view(page="clusters")["config"]["ydb_root"], controller)
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        for invalid in (False, None, 1, [], "relative", "/tmp/bad\0path", str(alias / "bin"),
                        str(self.state / "worktrees/7"), str(self.state / "scratch")):
            with self.subTest(root=invalid), self.assertRaises(HTTPError) as rejected:
                self.api("config", ydb_root=invalid)
            self.assertEqual(rejected.exception.code, 400)
            rejected.exception.close()
        self.assertEqual(self.api("config", limit=2)["ydb_root"], controller)
        self.assertEqual(self.api("config", ydb_root="")["ydb_root"], "")
        self.restart_from_client()
        self.assertEqual(self.view(page="clusters")["config"]["ydb_root"], "")

    def test_prepared_slice_script_checks_hosts_and_refuses_to_replace_reviewed_files(self):
        source = self.root / "source.json"
        description = {"hosts": [{"host": "node1"}, {"host": "node2"}], "static_erasure": "none",
                       "domains": [{"domain_name": "Root"}]}
        source.write_text(json.dumps(description))
        script = Path(__file__).resolve().parents[1] / "scripts/prepare-ydb-slice.py"

        def prepare(*hosts):
            return subprocess.run([sys.executable, script, "pair", source, *hosts], capture_output=True,
                                  env=self.env, timeout=10)

        self.assertNotEqual(prepare("node1", "node2").returncode, 0)
        self.api("config", ydb_root=str(self.root))
        path = self.root / "slices/pair.json"
        self.assertNotEqual(prepare("node1", "builder").returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(prepare("node1", "node2").returncode, 0)
        source.write_text(json.dumps({**description, "grpc": {"port": 2136}}))
        self.assertNotEqual(prepare("node1", "node2").returncode, 0)
        self.assertEqual(json.loads(path.read_text()), description)
        self.assertFalse(path.stat().st_mode & 0o077)

    def test_deploy_script_queues_only_the_requested_slice_and_revision(self):
        self.cli("add-repo", str(self.repo))
        task = self.cli("draft", "YDB smoke test")
        self.cli("submit", str(task["id"]))
        snapshot = self.view(task=task["id"])
        while snapshot["detail"]["state"] != "delivered":
            self.assertFalse(any(t["status"] == "failed" for t in snapshot["detail"]["turns"]))
            snapshot = self.view(task=task["id"], after=snapshot["version"])
        revision = snapshot["detail"]["revision"]
        for expected in ("stale", revision):
            process = subprocess.run([ROOT / "scripts/deploy-ydb.sh", str(task["id"]), expected, "pair"],
                                     env=self.env, cwd=self.root, capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode == 0, expected == revision, process.stderr)
        turn, = [turn for turn in self.cli("jobs") if turn["stage"] == "experiment"]
        self.assertEqual(turn["status"], "queued")
        self.assertEqual(turn["revision"], revision)
        self.assertEqual(turn["cluster"], {"deployment": "ydb", "slice": "pair", "min_hosts": 1, "labels": []})
        self.assertEqual(turn["request"], "SELECT 1 AS ready;")

    def test_browser_merges_delivery_while_another_branch_is_checked_out(self):
        self.cli("add-repo", str(self.repo))
        task = self.cli("draft", "Merge from the browser")
        git(self.repo, "checkout", "-qb", "personal")
        (self.repo / "notes").write_text("unfinished")
        self.cli("submit", str(task["id"]))
        snapshot = self.view(page="repositories")
        while snapshot["detail"]["state"] != "delivered":
            self.assertFalse(any(t["status"] == "failed" for t in snapshot["detail"]["turns"]))
            snapshot = self.view(page="repositories", after=snapshot["version"])
        status = self.api("repository-status", repo=str(self.repo))
        self.assertEqual(status["connection"], "local")
        self.assertEqual(status["checkout_branch"], "personal")
        self.assertTrue(status["dirty"])
        branch, = status["branches"]
        result = self.api("merge-branch", repo=str(self.repo), task=branch["id"], revision=branch["revision"],
                          base=status["base"], project=status["project"])
        self.assertEqual(git(self.repo, "rev-parse", "main"), result["revision"])
        self.assertEqual(result["revision"], branch["revision"])
        self.assertEqual(git(self.repo, "branch", "--show-current"), "personal")
        self.assertEqual((self.repo / "notes").read_text(), "unfinished")
        self.assertEqual(self.view(task=task["id"])["tasks"], [])
        self.assertEqual(self.cli("list"), [])
        merged, = self.cli("list", "--include-merged", "--repo", "repo")
        self.assertEqual((merged["id"], merged["state"]), (task["id"], "merged"))
        snapshot = self.view(task=task["id"], include_merged=True)
        self.assertEqual(snapshot["tasks"], [merged])
        self.assertEqual(snapshot["detail"]["revision"], branch["revision"])
        self.assertTrue(snapshot["thread"])
        self.restart_from_client()
        self.assertEqual(self.cli("show", str(task["id"]))["state"], "merged")
        self.assertIsNone(self.view()["detail"])
        self.assertEqual(self.api("repository-status", repo=str(self.repo))["branches"], [])

    def test_client_repository_list_survives_restart(self):
        self.assertEqual(self.view()["repositories"], [])
        self.cli("add-repo", str(self.repo))
        first = self.cli("draft", "first")
        second = self.root / "other"
        git(self.repo, "clone", "--quiet", str(self.repo), str(second))
        self.cli("add-repo", str(second))
        self.assertCountEqual(self.cli("repos"), [str(second), str(self.repo)])
        task = self.cli("draft", "second", "--repo", "other", "--priority", "8", "--no-experiments")
        self.assertFalse(task["experiments"])
        self.assertTrue(self.cli("edit", str(task["id"]), "--experiments")["experiments"])
        self.cli("edit", str(task["id"]), "--no-experiments")
        self.cli("halt")
        submitted = self.cli("submit", str(task["id"]))
        self.assertEqual(submitted["priority"], 8)
        self.restart_from_client()
        self.assertEqual(self.cli("list", "--repo", "repo")[0]["id"], first["id"])
        self.assertEqual(self.cli("jobs", "--repo", "other")[0]["repository"], str(second))
        self.assertFalse(self.cli("show", str(task["id"]))["experiments"])
        scoped = self.view(repo="repo", task=task["id"])
        self.assertEqual(scoped["counts"]["queued"], 0)
        self.assertEqual(scoped["detail"]["id"], first["id"])
        self.cli("remove-repo", "repo")
        self.cli("remove-repo", "other")
        self.stop()
        self.start()
        self.assertEqual(self.cli("repos"), [])
        self.assertIsNone(self.cli("config")["repository"])
        stale = self.view(repo=str(second), task=task["id"])
        self.assertIsNone(stale["repo"])
        self.assertEqual(stale["detail"]["id"], task["id"])
        self.assertEqual(stale["detail"]["turns"][0]["status"], "queued")
        self.assertTrue((self.repo / ".git").exists())
        self.assertEqual(self.cli("delete", str(task["id"])), {"id": task["id"]})
        self.assertEqual(self.view(task=task["id"])["detail"]["id"], first["id"])
        self.cli("delete", str(first["id"]))
        self.assertIsNone(self.view()["detail"])

    def test_browser_api_cli_and_restart_during_active_author(self):
        for path, mime in (("/", "text/html"), ("/?task=1&tab=discussion", "text/html"),
                           ("/highlight.min.js", "text/javascript"),
                           ("/app.css", "text/css"), ("/app.js", "text/javascript"),
                           ("/mark.svg", "image/svg+xml"), ("/fonts/barlow-condensed-800.woff2", "font/woff2")):
            with urlopen(self.url + path) as response:
                self.assertEqual(response.headers.get_content_type(), mime)
        for command in ("view", "list", "delete", "restart", "repository-status", "merge-branch", "create-pr", "merge-pr",
                        "resolve-conflicts", "update-pr", "provider-quotas", "model-catalog", "add-build-host",
                        "edit-build-host", "remove-build-host", "check-build-host"):
            with self.assertRaises(HTTPError) as rejected:
                urlopen(Request(self.url + "/api/" + command, data=b"{}"))
            self.assertEqual(rejected.exception.code, 401)
            rejected.exception.close()
        self.check_active_author_recovery(crash=True)

    def test_browser_reads_provider_quotas_without_a_repository(self):
        provider, = self.api("provider-quotas")["providers"]
        self.assertEqual(provider["name"], "Codex")
        self.assertEqual([window["used_percent"] for window in provider["buckets"][0]["windows"]], [24, 68])
        self.assertEqual(self.view()["repositories"], [])

    def test_cli_and_browser_share_role_model_settings(self):
        before = self.view()
        self.assertEqual(self.api("model-catalog")["models"][0]["id"], "listed-fast")
        self.assertEqual(before["config"]["models"],
                         dict.fromkeys(("author", "reviewer", "sceptic", "experimenter", "helper", "prorab")))
        configured = self.cli("config", "--limit", "2", "--author-model", "author-test",
                              "--reviewer-model", "review-test", "--experimenter-model", "build-test",
                              "--sceptic-model", "sceptic-test", "--helper-model", "helper-test",
                              "--author-reasoning-effort", "high", "--author-fast-mode", "on")
        self.assertEqual(configured["reasoning_efforts"]["author"], "high")
        self.assertIs(configured["fast_modes"]["author"], True)
        self.assertEqual(configured["models"], {"author": "author-test", "reviewer": "review-test", "sceptic": "sceptic-test",
                                                "experimenter": "build-test", "helper": "helper-test", "prorab": None})
        self.assertEqual(self.view(after=before["version"])["config"], configured)
        self.restart_from_client()
        restarted = self.view()["config"]
        self.assertNotEqual(restarted["server_started_at"], configured["server_started_at"])
        self.assertEqual(restarted, {**configured, "server_started_at": restarted["server_started_at"]})
        browser = self.api("config", models={"author": "new-author"})
        self.assertEqual(browser["models"], {**configured["models"], "author": "new-author"})
        self.cli("config", "--reviewer-model", "", "--author-fast-mode", "default")
        self.assertEqual(self.view()["config"]["models"], {**browser["models"], "reviewer": None})
        self.assertIsNone(self.view()["config"]["fast_modes"]["author"])

    def test_automatic_conflict_setting_defaults_on_and_persists_across_restart(self):
        before = self.view()
        self.assertIs(before["config"]["auto_resolve_conflicts"], True)
        configured = self.cli("config", "--no-auto-resolve-conflicts")
        self.assertIs(configured["auto_resolve_conflicts"], False)
        self.assertEqual(self.view(after=before["version"])["config"], configured)
        self.restart_from_client()
        restarted = self.view()["config"]
        self.assertEqual(restarted, {**configured, "server_started_at": restarted["server_started_at"]})
        with self.assertRaises(HTTPError) as rejected:
            self.api("config", limit=2, auto_resolve_conflicts="true")
        self.assertEqual(rejected.exception.code, 400)
        rejected.exception.close()
        self.assertEqual(self.view()["config"], restarted)
        self.assertIs(self.api("config", auto_resolve_conflicts=True)["auto_resolve_conflicts"], True)
        self.assertIs(self.cli("config")["auto_resolve_conflicts"], True)

    def test_client_restart_during_active_author(self):
        self.check_active_author_recovery(crash=False)

    def check_active_author_recovery(self, *, crash):
        self.cli("halt")
        self.cli("add-repo", str(self.repo))
        self.cli("config", "--limit", "2")
        task = self.cli("draft", "pause", "--criteria", "Preserve partial edits")
        self.cli("submit", str(task["id"]))
        baseline = self.view()
        self.assertEqual(baseline["counts"]["queued"], 1)
        self.assertEqual(baseline["config"]["parallelism"], 2)

        ready = threading.Event()
        def started():
            with self.pipe.open() as stream:
                if stream.readline().strip() == "started":
                    ready.set()
        threading.Thread(target=started, daemon=True).start()
        self.cli("resume")
        self.assertTrue(ready.wait(8))
        if crash:
            self.server.kill()
            self.server.communicate(timeout=8)
            self.server = None
            self.start()
        else:
            self.restart_from_client()
        snapshot = self.view(after=baseline["version"])
        self.assertNotEqual(snapshot["version"].split("-")[0], baseline["version"].split("-")[0])
        self.assertEqual(snapshot["build_slots"], 1)
        deadline = time.monotonic() + 15
        while snapshot["detail"]["state"] != "delivered":
            self.assertLess(time.monotonic(), deadline, snapshot)
            self.assertFalse(any(t["status"] == "failed" for t in snapshot["detail"]["turns"]), snapshot)
            snapshot = self.view(after=snapshot["version"])
        self.assertEqual(snapshot["detail"]["turns"][0]["attempts"], 2)
        self.assertEqual(git(self.repo, "show", snapshot["detail"]["branch"] + ":partial"), "saved")
        self.assertEqual(self.cli("show", str(task["id"]))["revision"], snapshot["detail"]["revision"])
