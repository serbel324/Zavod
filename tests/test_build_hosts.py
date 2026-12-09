from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from zavod.build_hosts import PROBE_MARKER, probe_host, ssh_command
from zavod.protocol import Invalid
from zavod.runner import Runner
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace


class SshProbeTest(unittest.TestCase):
    def run_probe(self, code):
        with patch("zavod.build_hosts.ssh_command", return_value=[sys.executable, "-c", code]):
            return probe_host({})

    def test_reads_metrics_after_login_banner(self):
        report = f"Welcome to the builder\n{PROBE_MARKER}\nup 2 days, load averages: 0.1 0.2 0.3\n1024000 12%"
        self.assertEqual(self.run_probe(f"print({report!r})"),
                         {"status": "connected", "uptime": "up 2 days, load averages: 0.1 0.2 0.3",
                          "disk_available_kib": 1024000, "disk_used_percent": 12})
        self.assertEqual(self.run_probe(f"print({PROBE_MARKER!r})"), {"status": "connected", "uptime": ""})

    def test_handles_connection_failure_missing_metrics_response_and_timeout(self):
        self.assertEqual(self.run_probe("print('Permission denied'); raise SystemExit(255)"),
                         {"status": "ssh_failed", "error": "Permission denied"})
        self.assertEqual(self.run_probe("print('Forced command')"),
                         {"status": "probe_failed", "error": "Forced command"})
        with patch("zavod.build_hosts.CHECK_TIMEOUT", 0.1):
            timeout = self.run_probe("import time; time.sleep(3600)")
        self.assertEqual(timeout["status"], "ssh_failed")
        self.assertIn("timed out", timeout["error"])
        self.assertEqual(self.run_probe("print('x' * 9000)")["status"], "probe_failed")

    def test_uses_noninteractive_verified_ssh_and_optional_overrides(self):
        config = {"hostname": "build-alias", "ssh_user": None, "port": None}
        defaults = ssh_command(config)
        self.assertIn("BatchMode=yes", defaults)
        self.assertIn("StrictHostKeyChecking=yes", defaults)
        self.assertNotIn("-p", defaults)
        self.assertNotIn("-l", defaults)
        command = ssh_command({**config, "hostname": "::1", "ssh_user": "builder", "port": 2222})
        self.assertEqual(command[-7:-1], ["-l", "builder", "-p", "2222", "--", "::1"])
        self.assertEqual(command[-1], defaults[-1])


class BuildHostsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name))
        self.open_service()
        self.addCleanup(self.close_service)

    def open_service(self):
        self.store = Store(self.workspace.state / "state.db")
        self.service = Service(self.store, Runner(self.workspace, "unused"), self.workspace, 0)

    def close_service(self):
        if self.service.scheduler.is_alive():
            self.service.close()
        self.store.db.close()

    def command(self, command, **data):
        return self.service.command(command, data)

    def snapshot(self):
        return self.service.view({"page": "build-hosts"})

    def wait(self, predicate):
        with self.service.changed:
            self.assertTrue(self.service.changed.wait_for(predicate, timeout=5), self.snapshot())

    def test_persists_connections_and_rejects_invalid_or_stale_edits(self):
        host = self.command("add-build-host", name="Builder", hostname="build-alias")
        for changes in ({"hostname": "-F"}, {"hostname": "user@host"}, {"hostname": "host;exit"},
                        {"ssh_user": "a b"}, {"port": 65536}, {"port": True}, {"name": "\n"}):
            with self.subTest(changes=changes), self.assertRaises(Invalid):
                self.command("edit-build-host", host=host["id"], **changes)
        saved = self.command("edit-build-host", host=host["id"], hostname="2001:db8::1",
                             port=2222, ssh_user="builder")
        self.assertEqual(saved, {**host, "hostname": "2001:db8::1", "port": 2222, "ssh_user": "builder"})
        self.close_service()
        self.open_service()
        snapshot = self.snapshot()
        self.assertEqual(snapshot["build_hosts"], [{**saved, "status": "pending", "checking": False}])
        self.assertEqual((snapshot["build_slots"], snapshot["active_experiments"], snapshot["queued_experiments"]),
                         (0, 0, 0))
        self.command("remove-build-host", host=host["id"])
        with self.assertRaises(Invalid):
            self.command("check-build-host", host=host["id"])
        replacement = self.command("add-build-host", name="Other builder", hostname="other")
        self.assertNotEqual(replacement["id"], host["id"])

    def test_checks_hosts_independently_and_discards_the_sample_for_an_edited_connection(self):
        release_old = threading.Event()
        release_new = threading.Event()
        self.addCleanup(release_old.set)
        self.addCleanup(release_new.set)
        calls = []

        def probe(config):
            hostname = config["hostname"]
            calls.append(hostname)
            if hostname == "old":
                release_old.wait(5)
            if hostname == "new":
                release_new.wait(5)
            return {"status": "connected", "uptime": hostname}

        with patch("zavod.build_hosts.probe_host", side_effect=probe):
            self.service.start()
            first = self.command("add-build-host", name="First", hostname="old")
            self.command("add-build-host", name="Second", hostname="other")
            self.wait(lambda: self.snapshot()["build_hosts"][0]["checking"] and
                      self.snapshot()["build_hosts"][1]["status"] == "connected")
            separate = self.snapshot()["build_hosts"][1]
            self.assertEqual(separate["uptime"], "other")
            self.command("check-build-host", host=separate["id"])
            self.wait(lambda: calls.count("other") == 2 and not self.snapshot()["build_hosts"][1]["checking"])

            self.command("edit-build-host", host=first["id"], hostname="new")
            release_old.set()
            self.wait(lambda: self.snapshot()["build_hosts"][0]["checking"])
            self.assertEqual(self.snapshot()["build_hosts"][0]["status"], "pending")
            release_new.set()
            self.wait(lambda: self.snapshot()["build_hosts"][0].get("uptime") == "new")
            self.assertGreater(self.snapshot()["build_hosts"][0]["checked_at"], 0)
