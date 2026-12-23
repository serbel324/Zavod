import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from zavod.build_hosts import probe_host, ssh_command
from zavod.protocol import Invalid
from zavod.runner import Runner
from zavod.service import Service
from zavod.ssh_hosts import PROBE_MARKER
from zavod.store import Store
from zavod.workspace import Workspace


SSH_HOST = {"hostname": "build-alias", "ssh_user": None, "port": None}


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

    def test_build_probe_never_uses_deployment_settings_or_creates_cluster_state(self):
        command = ssh_command(SSH_HOST)
        for settings in ({"deployment": "ydb", "cluster_id": 1, "slice": "pair"}, {"cluster_image": "localhost/demo"}):
            self.assertEqual(ssh_command({**SSH_HOST, **settings}), command)
        for operation in ("ydbd_slice", "/Berkanavt", "sudo", "rsync", "obliterate", "podman", "systemd-run",
                          "account-id", "mkfs", "ZAVOD_CLUSTER_HOST_LOCK_DIR"):
            self.assertNotIn(operation, command[-1])
        with tempfile.TemporaryDirectory() as directory:
            with (patch.dict(os.environ, ZAVOD_BUILD_HOST_LOCK_DIR=directory, SSH_CONNECTION="client 1 10.0.0.1 22"),
                  patch("zavod.ssh_hosts.ssh_transport", return_value=["/bin/sh", "-c"])):
                sample = probe_host(SSH_HOST)
            self.assertEqual(sample["status"], "connected")
            self.assertNotIn("identity", sample)
            self.assertEqual(list(Path(directory).iterdir()), [Path(directory) / "probe.lock"])

    def test_handles_connection_failure_missing_metrics_response_and_timeout(self):
        self.assertEqual(self.run_probe("print('Permission denied'); raise SystemExit(255)"),
                         {"status": "ssh_failed", "error": "Permission denied"})
        self.assertEqual(self.run_probe("print('Forced command')"),
                         {"status": "probe_failed", "error": "Forced command"})
        with patch("zavod.ssh_hosts.CHECK_TIMEOUT", 0.1):
            timeout = self.run_probe("import time; time.sleep(3600)")
        self.assertEqual(timeout["status"], "ssh_failed")
        self.assertIn("timed out", timeout["error"])
        self.assertEqual(self.run_probe("print('x' * 9000)")["status"], "probe_failed")

    def test_metrics_failure_preserves_the_build_machine_for_alias_detection(self):
        machine = "a" * 64
        result = self.run_probe(f"print('zavod-machine {machine}'); print('metrics failed'); raise SystemExit(1)")
        self.assertEqual(result, {"status": "probe_failed", "machine": machine, "error": "metrics failed"})

    def test_stderr_is_bounded_and_cannot_supply_a_probe_response(self):
        response = f"zavod-machine {'a' * 64}\n{PROBE_MARKER}"
        self.assertEqual(self.run_probe(f"import sys; print({response!r}, file=sys.stderr)"),
                         {"status": "probe_failed", "error": "Host did not return the monitoring response"})
        self.assertEqual(self.run_probe("import sys; print('Permission denied', file=sys.stderr); sys.exit(255)"),
                         {"status": "ssh_failed", "error": "Permission denied"})
        self.assertEqual(self.run_probe("import sys; print('x' * 9000, file=sys.stderr)")["error"],
                         "SSH check produced too much output")

    def test_uses_noninteractive_verified_ssh_and_optional_overrides(self):
        defaults = ssh_command(SSH_HOST)
        self.assertIn("BatchMode=yes", defaults)
        self.assertIn("StrictHostKeyChecking=yes", defaults)
        self.assertNotIn("-p", defaults)
        self.assertNotIn("-l", defaults)
        command = ssh_command({**SSH_HOST, "hostname": "::1", "ssh_user": "builder", "port": 2222})
        self.assertEqual(command[-7:-1], ["-l", "builder", "-p", "2222", "--", "::1"])
        self.assertEqual(command[-1], defaults[-1])

    @unittest.skipUnless(shutil.which("tcsh"), "Requires tcsh")
    def test_reads_metrics_with_a_tcsh_login_shell(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, ZAVOD_BUILD_HOST_LOCK_DIR=directory):
            command = ["tcsh", "-fc", ssh_command(SSH_HOST)[-1]]
            with patch("zavod.build_hosts.ssh_command", return_value=command):
                result = probe_host(SSH_HOST)
        self.assertEqual(result["status"], "connected", result)
        self.assertTrue(result["uptime"], result)
        self.assertIsInstance(result["disk_available_kib"], int)
        self.assertIsInstance(result["disk_used_percent"], int)

    def test_uses_a_stable_private_lock_with_an_unusable_shared_tmp_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir(mode=0o700)
            shared_tmp = Path(directory) / "tmp"
            shared_tmp.mkdir()
            shared_tmp.chmod(0o1777)
            legacy_lock = shared_tmp / f"zavod-build-host-{os.geteuid()}.lock"
            legacy_lock.symlink_to(shared_tmp / "missing")
            env = {**os.environ, "HOME": str(home), "TMPDIR": str(shared_tmp), "ZAVOD_BUILD_HOST_LOCK_DIR": ""}
            command = ["/bin/sh", "-c", ssh_command(SSH_HOST)[-1]]
            lock_dir = home / ".zavod-build-hosts"
            inodes = []
            for _ in range(2):
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(PROBE_MARKER, result.stdout.splitlines())
                self.assertEqual(stat.S_IMODE(lock_dir.stat().st_mode), 0o700)
                lock_stat = (lock_dir / "probe.lock").stat()
                self.assertEqual(lock_stat.st_uid, os.geteuid())
                inodes.append(lock_stat.st_ino)
            self.assertEqual(inodes[0], inodes[1])
            self.assertEqual(legacy_lock.readlink(), shared_tmp / "missing")

    def test_rejects_nonprivate_or_symlink_lock_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            public = Path(directory) / "public"
            public.mkdir()
            public.chmod(0o755)
            symlink = Path(directory) / "symlink"
            symlink.symlink_to(directory, target_is_directory=True)
            command = ["/bin/sh", "-c", ssh_command(SSH_HOST)[-1]]
            for lock_dir in (str(public), f"{symlink}/"):
                with self.subTest(lock_dir=lock_dir):
                    env = {**os.environ, "ZAVOD_BUILD_HOST_LOCK_DIR": lock_dir}
                    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn(PROBE_MARKER, result.stdout)
            self.assertFalse((public / "probe.lock").exists())
            self.assertFalse((Path(directory) / "probe.lock").exists())

    def test_remote_probe_timeout_kills_stalled_metrics(self):
        with tempfile.TemporaryDirectory() as directory, patch("zavod.ssh_hosts.REMOTE_CHECK_TIMEOUT", 1):
            result = subprocess.run(
                ["/bin/sh", "-c", ssh_command(SSH_HOST)[-1]], capture_output=True, text=True, timeout=5,
                env=self.stalled_metrics_env(Path(directory)),
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("Remote monitoring check timed out", result.stderr)
            self.assertEqual((Path(directory) / "starts").read_text().count("\n"), 1)

    def test_repeated_checks_cannot_start_metrics_while_an_orphan_is_stalled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            os.mkfifo(path / "ready")
            env = self.stalled_metrics_env(path, ready=True)
            command = ["/bin/sh", "-c", ssh_command(SSH_HOST)[-1]]
            with (
                os.fdopen(os.open(path / "ready", os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as reader,
                (path / "ready").open("wb") as setup_writer,
                subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as first,
            ):
                stalled_pid = None
                try:
                    self.assertTrue(select.select([reader], [], [], 5)[0], "Stalled df did not start")
                    stalled_pid = int(reader.readline())
                    setup_writer.close()
                    first.kill()
                    first.wait(timeout=5)
                    for _ in range(3):
                        repeated = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
                        self.assertEqual(repeated.returncode, 1)
                        self.assertIn("A previous monitoring check is still running", repeated.stderr)
                    self.assertEqual((path / "starts").read_text().splitlines(), [str(stalled_pid)])
                finally:
                    if stalled_pid is not None:
                        os.kill(stalled_pid, signal.SIGKILL)
                first.communicate(timeout=5)

    def stalled_metrics_env(self, path, *, ready=False):
        ready_path = str(path / "ready") if ready else os.devnull
        code = f"""
import os
from pathlib import Path
import signal

signal.alarm(12)
with Path({str(path / "starts")!r}).open("a") as started:
    print(os.getpid(), file=started)
with Path({ready_path!r}).open("w") as lifetime:
    print(os.getpid(), file=lifetime, flush=True)
    signal.pause()
"""
        df = path / "df"
        df.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(code)}\n")
        df.chmod(0o700)
        return {**os.environ, "PATH": f"{path}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(path / "missing-home"), "ZAVOD_BUILD_HOST_LOCK_DIR": str(path)}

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
from zavod import build_hosts, ssh_hosts
ssh_hosts.CHECK_TIMEOUT = 30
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

    def open_service(self, build_slots=0):
        self.store = Store(self.workspace.state / "state.db")
        self.service = Service(self.store, Runner(self.workspace, "unused"), self.workspace, build_slots)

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

    def test_local_build_setting_persists_without_changing_configured_capacity(self):
        self.assertIs(self.snapshot()["config"]["allow_local_builds"], True)
        configured = self.command("config", allow_local_builds=False)
        self.assertIs(configured["allow_local_builds"], False)
        self.assertEqual(configured["build_slots"], 0)
        self.close_service()
        self.open_service(build_slots=2)

        paused = self.snapshot()
        self.assertEqual(paused["config"], {**configured, "build_slots": 2,
                                            "server_started_at": paused["config"]["server_started_at"]})
        self.assertEqual(paused["build_slots"], 2)
        turns = self.service.view({"page": "turns"})
        self.assertIs(turns["config"]["allow_local_builds"], False)
        for invalid in ("false", 0, None):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.command("config", limit=2, allow_local_builds=invalid)
            self.assertEqual(self.snapshot(), paused)

        resumed = self.command("config", allow_local_builds=True)
        enabled = self.service.view({"page": "build-hosts", "after": paused["version"]})
        self.assertEqual(resumed, enabled["config"])
        self.assertIs(enabled["config"]["allow_local_builds"], True)
        self.assertEqual(enabled["build_slots"], 2)
        refreshed_turns = self.service.view({"page": "turns", "after": turns["version"]})
        self.assertIs(refreshed_turns["config"]["allow_local_builds"], True)

    def test_persists_connections_and_rejects_invalid_or_stale_edits(self):
        host = self.command("add-build-host", name="Builder", hostname="build-alias")
        for changes in ({"hostname": "-F"}, {"hostname": "user@host"}, {"hostname": "host;exit"},
                        {"ssh_user": "a b"}, {"port": 65536}, {"port": True}, {"name": "\n"}):
            with self.subTest(changes=changes), self.assertRaises(Invalid):
                self.command("edit-build-host", host=host["id"], **changes)
        saved = self.command("edit-build-host", host=host["id"], hostname="2001:db8::1",
                             port=2222, ssh_user="builder")
        self.assertEqual(saved, {**host, "hostname": "2001:db8::1", "port": 2222, "ssh_user": "builder",
                                 "version": host["version"] + 1})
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

    def test_build_host_repositories_persist_and_stale_forms_cannot_clear_them(self):
        with self.store.db:
            self.store.register("/one/project")
            self.store.register("/other/project")
        host = self.command("add-build-host", name="Builder", hostname="builder")
        self.assertEqual(host["repositories"], [])
        edit = dict(host=host["id"], version=host["version"])
        for invalid in ("project", ["/unknown"], [None], ["project"], None):
            with self.subTest(invalid=invalid), self.assertRaises(Invalid):
                self.command("edit-build-host", **edit, repositories=invalid)
        saved = self.command("edit-build-host", **edit, repositories=["/one/project"])
        with self.assertRaises(Invalid):
            self.command("edit-build-host", **edit, repositories=[])
        self.command("remove-repo", repo="/one/project")
        self.command("edit-build-host", host=host["id"], name="Renamed")
        self.close_service()
        self.open_service()
        builder = self.snapshot()["build_hosts"][0]
        self.assertEqual(builder["repositories"], ["/one/project"])
        self.assertGreater(builder["version"], saved["version"])
        cleared = self.command("edit-build-host", host=host["id"], version=builder["version"], repositories=[])
        self.assertEqual(cleared["repositories"], [])

    def test_build_policy_covers_other_logins_and_observed_aliases(self):
        with self.store.db:
            for path in ("/ydb", "/fork", "/zavod"):
                self.store.register(path)
        self.command("add-build-host", name="Shared", hostname="shared")
        self.assertIsNone(self.store.allowed_build_hosts("/zavod"))
        builder = self.command("add-build-host", name="Builder", hostname="builder", repositories=["/ydb", "/fork"])
        self.command("add-build-host", name="Other login", hostname="BUILDER.", ssh_user="other")
        alias = self.command("add-build-host", name="Alias", hostname="alias")
        with self.service.changed:
            for host in (builder, alias):
                self.service.notify_build_hosts(host["id"], {"machine": "same"})
        self.close_service()
        self.open_service()
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["shared"])
        for path in ("/ydb", "/fork"):
            self.assertEqual(self.store.allowed_build_hosts(path), ["shared", "builder", "BUILDER.", "alias"])

    def test_builder_aliases_survive_removing_or_renaming_the_probed_login(self):
        with self.store.db:
            self.store.register("/ydb")
            self.store.register("/zavod")
        builder = self.command("add-build-host", name="Builder", hostname="builder", repositories=["/ydb"])
        removed = self.command("add-build-host", name="First", hostname="alias", ssh_user="first")
        renamed = self.command("add-build-host", name="Second", hostname="other", ssh_user="first")
        pending = [self.command("add-build-host", name=name, hostname=name, ssh_user="second")
                   for name in ("ALIAS.", "OTHER.")]
        with self.service.changed:
            for host in (builder, removed, renamed):
                self.service.notify_build_hosts(host["id"], {"machine": "same"})
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), [])

        self.command("remove-build-host", host=removed["id"])
        self.command("edit-build-host", host=renamed["id"], hostname="new")
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["new"])
        with self.service.changed:
            for host in pending:
                self.service.notify_build_hosts(host["id"], {"status": "ssh_failed"})
        self.close_service()
        self.open_service()
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["new"])
        self.assertEqual(self.store.allowed_build_hosts("/ydb"), ["builder", "new", "ALIAS.", "OTHER."])

        for host in pending:
            self.command("remove-build-host", host=host["id"])
        self.command("add-build-host", name="Replacement", hostname="alias")
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["new", "alias"])

    def test_config_reports_capacity_without_reading_or_refreshing_hosts(self):
        self.command("add-build-host", name="Builder", hostname="build-alias")
        before = self.snapshot()
        with patch.object(self.service, "build_hosts") as monitor:
            config = self.command("config")
        self.assertEqual(monitor.mock_calls, [])
        self.assertNotIn("build_hosts", config)
        self.assertEqual(config, before["config"])
        self.assertEqual(self.snapshot(), before)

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

    def test_build_hosts_snapshot_skips_task_queries(self):
        with patch.object(self.store, "command", wraps=self.store.command) as command:
            snapshot = self.snapshot()
        command.assert_not_called()
        self.assertEqual(snapshot["tasks"], [])
        self.assertIsNone(snapshot["detail"])

    def test_policy_edit_keeps_the_first_probe_and_applies_its_machine_to_the_new_policy(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def probe(config):
            if config["hostname"] == "builder":
                if started.is_set():
                    return {"status": "ssh_failed"}
                started.set()
                release.wait(5)
            return {"status": "connected", "machine": "same"}

        with patch("zavod.build_hosts.probe_host", side_effect=probe):
            self.service.start()
            with self.service.changed, self.store.db:
                self.store.register("/ydb")
            self.command("add-build-host", name="Alias", hostname="alias")
            self.wait(lambda: self.snapshot()["build_hosts"][0]["status"] == "connected")
            builder = self.command("add-build-host", name="Builder", hostname="builder")
            self.assertTrue(started.wait(5))
            saved = self.command("edit-build-host", host=builder["id"], version=builder["version"],
                                 repositories=["/ydb"])
            release.set()
            self.wait(lambda: self.snapshot()["build_hosts"][1]["status"] != "pending")
            self.assertEqual(self.store.allowed_build_hosts("/zavod"), [])
            self.assertEqual(self.store.allowed_build_hosts("/ydb"), ["alias", "builder"])
            sample = self.snapshot()["build_hosts"][1]
            self.assertEqual(sample["status"], "connected")
            self.assertEqual(sample["version"], saved["version"])
            self.assertEqual(sample["repositories"], ["/ydb"])
            self.command("edit-build-host", host=builder["id"], name="Renamed")
            self.assertEqual(self.snapshot()["build_hosts"][1]["status"], "connected")
            self.command("check-build-host", host=builder["id"])
            self.wait(lambda: self.snapshot()["build_hosts"][1]["status"] == "ssh_failed")
            self.assertEqual(self.store.allowed_build_hosts("/zavod"), [])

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
