import os
from pathlib import Path
import select
import shutil
import subprocess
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

    @unittest.skipUnless(shutil.which("tcsh"), "Requires tcsh")
    def test_reads_metrics_with_a_tcsh_login_shell(self):
        config = {"hostname": "build-alias", "ssh_user": None, "port": None}
        command = ["tcsh", "-fc", ssh_command(config)[-1]]
        with patch("zavod.build_hosts.ssh_command", return_value=command):
            result = probe_host(config)
        self.assertEqual(result["status"], "connected", result)
        self.assertTrue(result["uptime"], result)
        self.assertIsInstance(result["disk_available_kib"], int)
        self.assertIsInstance(result["disk_used_percent"], int)

    def test_stalled_probe_exits_when_its_owner_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            os.mkfifo(ready)
            stalled_ssh = f"""
import signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(12)
with open({str(ready)!r}, "wb") as lifetime:
    lifetime.write(b"R")
    lifetime.flush()
    while True:
        signal.pause()
"""
            owner = f"""
from zavod import build_hosts
build_hosts.CHECK_TIMEOUT = 30
build_hosts.ssh_command = lambda host: [{sys.executable!r}, "-c", {stalled_ssh!r}]
build_hosts.probe_host({{}})
"""
            # The stalled command holds the FIFO open for its lifetime without writing to SSH stdout.
            with (
                os.fdopen(os.open(ready, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as reader,
                ready.open("wb") as setup_writer,
                subprocess.Popen([sys.executable, "-c", owner]) as process,
            ):
                try:
                    self.assertTrue(select.select([reader], [], [], 5)[0], "Stalled probe did not start")
                    self.assertEqual(reader.read(1), b"R")
                finally:
                    process.kill()
                    process.wait(timeout=5)
                setup_writer.close()
                self.assertTrue(select.select([reader], [], [], 5)[0], "Stalled probe survived its owner")
                self.assertEqual(reader.read(1), b"")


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
        with self.service.build_hosts_changed:
            self.assertTrue(self.service.build_hosts_changed.wait_for(predicate, timeout=5), self.snapshot())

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

    def test_probe_updates_do_not_invalidate_the_turns_view(self):
        release = threading.Event()

        def probe(config):
            release.wait(5)
            return {"status": "connected"}

        turns = self.service.view({"page": "turns"})
        self.command("add-build-host", name="Builder", hostname="build-alias")
        pending = self.snapshot()
        with patch("zavod.build_hosts.probe_host", side_effect=probe):
            self.service.start()
            try:
                self.wait(lambda: self.snapshot()["build_hosts"][0]["checking"])
                checking = self.snapshot()
                self.assertNotEqual(checking["version"], pending["version"])
                self.assertEqual(self.service.view({"page": "turns"}), turns)
            finally:
                release.set()
            self.wait(lambda: self.snapshot()["build_hosts"][0]["status"] == "connected")
        connected = self.snapshot()
        self.assertNotEqual(connected["version"], checking["version"])
        self.assertEqual(self.service.view({"page": "turns"}), turns)

        self.command("config", limit=2)
        self.assertNotEqual(self.snapshot()["version"], connected["version"])
        self.assertNotEqual(self.service.view({"page": "turns"})["version"], turns["version"])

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
