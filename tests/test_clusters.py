from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
from time import time
import unittest
from unittest.mock import patch

from zavod import build_hosts, cluster_hosts, clusters, distributed, ssh_hosts
from zavod.protocol import Invalid, validate_result
from zavod.runner import Control, Runner, prompt
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace


REQUEST = {"min_hosts": 2, "labels": ["linux"]}
BARE = {**REQUEST, "deployment": "bare-metal"}


class ClusterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.fixtures = ExitStack()
        self.addCleanup(self.fixtures.close)
        self.stores = {}
        self.workspace = Workspace(self.root)
        self.open()
        self.addCleanup(self.close)
        for index in range(1, 5):
            self.service.command("add-cluster-host", {"name": f"Node {index}", "hostname": f"node{index}"})
        self.refresh()

    def open(self):
        self.store = Store(self.root / "state.db")
        self.runner = Runner(self.workspace, str(Path(__file__).with_name("fake_codex.py").resolve()))
        self.service = Service(self.store, self.runner, self.workspace, 0)

    def close(self):
        if self.service.scheduler.is_alive():
            self.service.close()
        self.store.db.close()

    def probe(self, host):
        index = host["id"]
        return {"status": "connected", "image_ready": True, "checked_at": int(time()),
                "identity": {"store": self.stores.get(index, "fixture"),
                             "machine": hashlib.sha256(f"{index:032x}".encode()).hexdigest(),
                             "account": hashlib.sha256(f"{os.geteuid()}:{index:032x}".encode()).hexdigest(),
                             "address": f"10.0.0.{index}"}}

    def refresh(self):
        for check in self.service.cluster_hosts.hosts.values():
            check.sample = self.probe(check.config)

    def form(self, *ids, name="Pair"):
        hosts = self.service.cluster_snapshot()
        return dict(name=name, image="localhost/service:v1", labels=["linux"],
                    members=[{"host": index, "key": clusters.member_key(hosts[index])} for index in ids])

    def create(self, *ids, name="Pair"):
        saved = self.service.command("add-cluster", self.form(*ids, name=name))
        self.refresh()
        return {"cluster": saved["id"], "version": saved["version"]}

    def task(self, repository="alpha", revision=None):
        if revision is None:
            repo = self.root / repository
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            "commit", "--allow-empty", "-qm", "base"], cwd=repo, check=True)
            revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            repository = str(repo)
        with self.store.db:
            self.store.register(repository)
            task = self.store.next_id("tasks")
            self.store.db.execute("""INSERT INTO tasks(id,title,description,criteria,design,state,repository,revision)
                                     VALUES(?,'test','','',0,'delivered',?,?)""", (task, repository, revision))
            return task

    def request(self, task, requirements=REQUEST, **kwargs):
        self.service.command("cluster-experiment", dict(task=task, scenario="read peer", pass_condition="pinned",
                                                       cluster=requirements, **kwargs))
        return self.store.turns(task=task)[-1]["id"]

    def claim(self, slots=0):
        with self.store.db:
            return self.store.claim(slots, cluster_hosts=self.service.cluster_snapshot())

    def wait(self, predicate):
        with self.service.changed:
            self.assertTrue(self.service.changed.wait_for(predicate, timeout=20),
                            (self.store.turns(), self.store.rows("SELECT * FROM reservations")))

    def fixture_hosts(self, *, bare=False):
        names = ("systemd-run", "systemctl", "loginctl") if bare else ("podman",)
        source = "fake_systemd.py" if bare else "fake_podman.py"
        for name in names:
            tool = self.root / name
            tool.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name(source).read_text())
            tool.chmod(0o700)
        for index in (1, 2):
            node = self.root / f"node{index}"
            node.mkdir(mode=0o700)
            for name in ("machine-id", "account-id"):
                (node / name).write_text(f"{index:032x}")

        def transport(host):
            node = self.root / host["hostname"]
            return ["env", f"PATH={self.root}:{os.environ['PATH']}", f"FIXTURE_NODE={node}",
                    f"ZAVOD_CLUSTER_HOST_LOCK_DIR={node}", f"SSH_CONNECTION=client 1 10.0.0.{host['id']} 22",
                    "/bin/sh", "-c"]

        machine = '(Path(os.environ["FIXTURE_NODE"]) / "machine-id")'
        code = distributed.REMOTE.replace('Path("/etc/machine-id")', machine)
        code = code.replace("or os.geteuid() == 0", "")
        guard = cluster_hosts.REMOTE_OBSERVATION.replace('Path("/etc/machine-id")', machine)
        if os.geteuid() == 0:
            (self.root / "id").write_text("#!/bin/sh\necho 1000\n")
            (self.root / "id").chmod(0o700)
        for setting in (patch.object(cluster_hosts, "REMOTE_OBSERVATION", guard),
                        patch.object(ssh_hosts, "ssh_transport", transport),
                        patch.object(distributed, "ssh_transport", transport),
                        patch.object(distributed, "REMOTE", code),
                        patch.dict(os.environ, ZAVOD_TOKEN="must-not-leak")):
            self.fixtures.enter_context(setting)
        if bare:
            return
        for index in (1, 2):
            host = self.service.cluster_snapshot()[index]
            sample = self.image_probe(host, "localhost/test:1")
            self.assertTrue(sample["image_ready"], sample)
            self.stores[index] = sample["identity"]["store"]
        self.refresh()

    def image_probe(self, host, image):
        return cluster_hosts.probe_host({**host, "cluster_image": image, "cluster_id": 1,
                                         "expected_machine": host["identity"]["machine"],
                                         "expected_account": host["identity"]["account"]})

    def bare_cluster(self):
        self.fixture_hosts(bare=True)
        form = self.form(1, 2)
        del form["image"]
        with self.assertRaises(Invalid):
            self.service.command("add-cluster", form)
        self.service.command("add-cluster", {**form, "deployment": "bare-metal"})
        self.refresh_bare()

    def refresh_bare(self):
        for index in (1, 2):
            check = self.service.cluster_hosts.hosts[index]
            check.sample = {**cluster_hosts.probe_host(check.config), "checked_at": int(time())}
            self.assertNotIn("store", check.sample["identity"])

    def bare_task(self):
        task = self.task()
        repo = self.root / "alpha"
        (repo / ".zavod").mkdir()
        (repo / "value").write_text("pinned")
        (repo / ".zavod/experiment").write_text(f"""set -eu
test -z "${{SSH_CONNECTION:-}}${{SSH_AUTH_SOCK:-}}${{ZAVOD_TOKEN:-}}${{FIXTURE_NODE:-}}"
bus='{self.root}'
node=$('{sys.executable}' -c 'import json,sys; print(json.load(open(sys.argv[1]))["index"])' "$ZAVOD_CONFIG")
case "$1" in
  prepare) test "$(cat value)" = pinned
           mkfifo hold up
           if test "$node" = 1; then mkfifo "$bus/reply"; fi
           touch "$bus/prepared-$node" ;;
  start) test -f "$bus/prepared-1"
         echo "service $node"
         echo "$node" > up
         if test "$node" = 1; then cat value > "$bus/reply"; fi
         cat hold ;;
  ready) test "$(cat up)" = "$node"
         touch "$bus/ready-$node" ;;
  scenario) test "$node" = 0
            test -f "$bus/ready-0"
            test -f "$bus/ready-1"
            if test -p "$bus/node1/silent"; then printf running > "$bus/node1/silent"; cat hold; fi
            echo "peer replied $(cat "$bus/reply")" ;;
esac
""")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "-qm", "service"], cwd=repo, check=True)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET revision=? WHERE id=?", (revision, task))
        return task, revision

    def test_bare_metal_requires_explicit_matching_and_healthy_manager(self):
        self.bare_cluster()
        task = self.task()
        self.request(task)
        self.assertIsNone(self.claim(8))
        self.assertIn("podman", self.service.command("jobs", {})[0]["waiting"])
        self.request(self.task("beta"), BARE)
        offline = self.root / "node2/offline"
        offline.touch()
        self.refresh_bare()
        self.assertIsNone(self.claim(8))
        self.assertEqual(self.service.view({"page": "clusters"})["clusters"][0]["status"],
                         "bare-metal runtime unavailable")
        offline.unlink()
        self.refresh_bare()
        self.assertEqual(self.claim()["assignment"]["deployment"], "bare-metal")

    def test_queued_agent_request_keeps_deployment_when_cluster_is_edited(self):
        cluster = self.create(1, 2)
        task = self.task()
        revision = self.store.task(task)["revision"]
        result = dict(action="experiment", message="probe", pass_condition="pinned", input_options=[], cluster=BARE)
        validate_result("implement", result, clusters=True)
        with self.store.db:
            self.store.enqueue(task, "implement", revision)
            self.store.finish(self.claim(), result, revision)
        self.assertIsNone(self.claim(8))
        form = {**cluster, **self.form(1, 2), "deployment": "bare-metal", "image": ""}
        self.service.command("edit-cluster", form)
        self.assertIsNone(self.claim(8))  # Previous image checks cannot authorize host execution.
        self.fixture_hosts(bare=True)
        self.refresh_bare()
        job = self.claim()
        self.assertEqual(job["cluster"], BARE)
        self.assertEqual(job["assignment"]["deployment"], "bare-metal")
        self.assertEqual(job["assignment"]["revision"], revision)

    def test_bare_metal_pinned_deployment_without_podman(self):
        self.bare_cluster()
        task, revision = self.bare_task()
        job = self.request(task, BARE, revision=revision)
        repo = self.root / "alpha"
        (repo / "value").write_text("later")
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "-qam", "advance"], cwd=repo, check=True)
        with patch.object(self.runner, "run", wraps=self.runner.run) as evaluate:
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] in ("failed", "done")
                      and not self.store.rows("SELECT * FROM reservations"))
            turn = self.store.job(job)
            self.assertEqual(turn["outcome"], "pass", (turn, self.store.chat(task)))
            self.assertEqual(turn["result_revision"], revision)
            context = evaluate.call_args.args[0]
            self.assertEqual(context["clusters"][0]["deployment"], "bare-metal")
            evidence = context["distributed_evidence"]
            self.assertEqual(evidence["Host #1"]["scenario"]["output"], "peer replied pinned")
            self.assertEqual(evidence["Host #2"]["logs"]["output"], "service 1")
            for index in (1, 2):
                root = self.root / f"node{index}"
                name = "zavod-" + turn["assignment"]["run"]
                self.assertFalse((root / name).exists())
                self.assertTrue((root / (name + "-start.service") / "inactive").exists())

    def start_bare_node(self):
        self.bare_cluster()
        task, revision = self.bare_task()
        self.request(task, BARE)
        job = self.claim()
        self.request(self.task("beta"), BARE)
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        node = snapshot["nodes"][0]
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", revision], cwd=job["repository"], stdout=archive, check=True)
            archive.seek(0)
            distributed.remote(Control(), snapshot, node, "deploy", 5, stdin=archive)
        with tempfile.TemporaryFile() as config:
            config.write(b'{"index": 0}')
            config.seek(0)
            distributed.remote(Control(), snapshot, node, "prepare", 5, stdin=config)
        (self.root / "prepared-1").touch()
        distributed.remote(Control(), snapshot, node, "start", 5)
        (self.root / "ready-0").touch()
        (self.root / "ready-1").touch()
        return snapshot

    def assert_bare_reassigned(self, snapshot):
        self.wait(lambda: not self.store.rows("SELECT * FROM reservations"))
        with self.service.changed:
            self.refresh_bare()
            self.assertNotEqual(self.claim()["assignment"]["run"], snapshot["run"])
        with self.assertRaisesRegex(Invalid, "closed"):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "deploy", 5)

    def test_bare_metal_interrupted_workspace_initialization(self):
        self.bare_cluster()
        self.request(self.task(), BARE)
        self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        self.request(self.task("beta"), BARE)
        node = self.root / "node1"
        name = "zavod-" + snapshot["run"]
        # Lose the remote process after mkdir, before it can record the inode.
        interrupt = """
from pathlib import Path
import os
mkdir = Path.mkdir
def interrupted(path, *args, **kwargs):
    mkdir(path, *args, **kwargs)
    if path.parent == Path(os.environ["FIXTURE_NODE"]):
        os._exit(1)
Path.mkdir = interrupted
"""
        with patch.object(distributed, "REMOTE", interrupt + distributed.REMOTE), self.assertRaisesRegex(
                Invalid, "Missing remote acknowledgement"):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "deploy", 5)
        staging, = (path for path in node.glob(name + "*") if path.is_dir())
        # A foreign directory at the published path must still block cleanup.
        foreign = node / name
        foreign.mkdir(mode=0o700)
        (foreign / "keep").touch()
        self.recover()
        self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
        with self.service.changed:
            self.refresh_bare()
            self.assertIsNone(self.claim())
        self.assertTrue(staging.is_dir())
        foreign = foreign.rename(node / "foreign")
        self.recover()
        self.assert_bare_reassigned(snapshot)
        self.assertEqual(list(node.glob(name + "*")), [node / (name + ".lock")])
        self.assertTrue((foreign / "keep").exists())

    @unittest.skipIf(os.geteuid() == 0, "Root can bypass directory permissions")
    def test_bare_metal_cleanup_restricted_tree_leaves_external_target_untouched(self):
        snapshot = self.start_bare_node()
        root = self.root / "node1" / ("zavod-" + snapshot["run"])
        external = self.root / "external"
        external.mkdir()
        (external / "keep").write_text("outside")
        cache = root / "source/cache"
        module = cache / "module"
        module.mkdir(parents=True)
        (module / "file").write_text("build output")
        (module / "link").symlink_to(external, target_is_directory=True)
        for directory in (external, cache):
            directory.chmod(0o555)
        module.chmod(0)
        try:
            with self.assertRaises(PermissionError):
                os.listdir(module)
            self.recover()
            self.assert_bare_reassigned(snapshot)
            self.assertFalse(root.exists())
            self.assertEqual(external.stat().st_mode & 0o777, 0o555)
            self.assertEqual((external / "keep").read_text(), "outside")
        finally:
            external.chmod(0o700)

    def test_bare_metal_disconnected_scenario_expires_without_cleanup(self):
        snapshot = self.start_bare_node()
        node = snapshot["nodes"][0]
        root = self.root / "node1"
        name = "zavod-" + snapshot["run"]
        os.mkfifo(root / "expired")
        try:
            with os.fdopen(os.open(root / "expired", os.O_RDONLY | os.O_NONBLOCK), "rb") as expired:
                session = self.disconnected_scenario(snapshot, timeout=60, run_remaining=2)
                self.assertTrue(select.select([expired], [], [], 6)[0])
                self.assertEqual(expired.read().decode(), name + "-scenario.service")
                self.assertNotEqual(session.wait(timeout=5), 0)
                self.assertFalse((root / (name + "-scenario.service") / "stop").exists())
        finally:
            distributed.remote(Control(), snapshot, node, "cleanup", 5)

    def test_bare_metal_disconnect_restart_and_verified_cleanup(self):
        snapshot = self.start_bare_node()
        node = snapshot["nodes"][0]
        session = self.disconnected_scenario(snapshot, timeout=15, run_remaining=60)
        root = self.root / "node1"
        name = "zavod-" + snapshot["run"]
        scenario = root / (name + "-scenario.service")
        self.assertLessEqual(float((scenario / "lifetime").read_text()), 15)
        start = root / (name + "-start.service")
        token = (start / "description").read_text()
        owner = root / (name + ".owner")
        hidden = owner.rename(root / "hidden")
        with self.assertRaisesRegex(Invalid, "ownership"):
            distributed.remote(Control(), snapshot, node, "cleanup", 5)
        self.assertFalse((scenario / "stop").exists())
        hidden.rename(owner)
        (start / "hidden").touch()
        with self.assertRaisesRegex(Invalid, "worker still running"):
            distributed.remote(Control(), snapshot, node, "cleanup", 5)
        (start / "hidden").unlink()
        (start / "description").write_text("foreign")
        self.recover()
        self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
        self.assertNotEqual(session.wait(timeout=5), 0)
        self.assertTrue((scenario / "inactive").exists())
        self.assertFalse((start / "stop").exists())
        self.assertTrue((root / name).exists())
        with self.service.changed:
            self.refresh_bare()
            self.assertIsNone(self.claim())
        (start / "description").write_text(token)
        self.recover()
        self.assert_bare_reassigned(snapshot)
        self.assertTrue((start / "inactive").exists())
        self.assertFalse((root / name).exists())

    def test_probe_verifies_stable_machine_account_and_image(self):
        self.fixture_hosts()
        host = self.service.cluster_snapshot()[1]
        other = self.image_probe(host, "missing")
        self.assertFalse(other["image_ready"])
        self.assertEqual(host["identity"], other["identity"])

    def test_cluster_probes_require_an_explicit_private_directory(self):
        private = self.root / ".zavod-cluster-hosts"
        builder = self.root / ".zavod-build-hosts"
        builder.mkdir(mode=0o700)
        observation = cluster_hosts.REMOTE_OBSERVATION.replace('Path("/etc/machine-id")',
                                                                '(Path(os.environ["HOME"]) / "machine-id")')
        (self.root / "machine-id").write_text("1" * 32)
        host = self.service.cluster_hosts.hosts[1].config
        with (patch.dict(os.environ, HOME=str(self.root), ZAVOD_BUILD_HOST_LOCK_DIR=str(builder),
                         ZAVOD_CLUSTER_HOST_LOCK_DIR="", SSH_CONNECTION="client 1 10.1.1.1 22"),
              patch.object(ssh_hosts, "ssh_transport", return_value=["/bin/sh", "-c"]),
              patch.object(cluster_hosts, "REMOTE_OBSERVATION", observation)):
            self.assertEqual(cluster_hosts.probe_host(host)["status"], "probe_failed")
            self.assertFalse(private.exists())
            self.assertEqual(list(builder.iterdir()), [])
            private.mkdir(mode=0o700)
            self.assertEqual(cluster_hosts.probe_host(host)["status"], "connected")
            self.assertTrue((private / "account-id").is_file())
            self.assertEqual(list(builder.iterdir()), [])

    def test_redirected_probe_stops_before_touching_the_runtime(self):
        self.fixture_hosts()
        self.create(1, 2)
        node = self.root / "node1"
        host = self.service.cluster_hosts.hosts[1].config
        sentinel = self.root / "runtime-called"
        for name in ("podman", "loginctl"):
            tool = self.root / name
            tool.write_text(f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n")
            tool.chmod(0o700)
        for filename in ("machine-id", "account-id"):
            (node / filename).write_text("f" * 32)
            for image in ("localhost/test", ""):
                with self.subTest(filename=filename, image=image):
                    result = cluster_hosts.probe_host({**host, "cluster_image": image})
                    self.assertEqual(result["status"], "probe_failed", result)
                    self.assertFalse(sentinel.exists())
            (node / filename).write_text(f"{1:032x}")

    def deploy_fixture_node(self):
        self.fixture_hosts()
        self.create(1, 2)
        self.request(self.task())
        job = self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", job["revision"]], cwd=job["repository"], stdout=archive, check=True)
            archive.seek(0)
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "deploy", 5, run_remaining=90, stdin=archive)
        lifetime = int((self.root / "node1/container/lifetime").read_text())
        self.assertTrue(0 < lifetime <= 90)
        return snapshot

    def recover(self):
        self.close()
        self.open()
        self.service.command("halt", {})
        self.service.start()

    def assert_reassigned(self, snapshot):
        self.wait(lambda: not self.store.rows("SELECT * FROM reservations"))
        with self.service.changed:
            self.assertFalse((self.root / "node1/container").exists())
            self.refresh()
            assignment = self.claim()["assignment"]
            self.assertNotEqual(assignment["run"], snapshot["run"])
            self.assertEqual(assignment["revision"], snapshot["revision"])
        with self.assertRaisesRegex(Invalid, "closed"):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "deploy", 5)

    def test_store_change_blocks_recovery_until_original_store_is_restored(self):
        snapshot = self.deploy_fixture_node()
        alternate = self.root / "node1/alternate"
        alternate.mkdir()
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
            with self.service.changed:
                row = self.store.one("SELECT run,error FROM reservations")
                self.assertEqual(row["run"], snapshot["run"])
                self.assertIn("Podman store changed", row["error"])
                self.assertEqual((self.root / "node1/container/owner").read_text(), snapshot["run"])
                self.refresh()
                self.assertIsNone(self.claim())
            alternate.rmdir()
            # Even with matching info, a missing lookup cannot override the
            # container ID written by the original Podman invocation.
            container = self.root / "node1/container"
            hidden = container.rename(self.root / "node1/hidden")
            with self.assertRaisesRegex(Invalid, "Recorded container missing"):
                distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
            hidden.rename(container)
            self.recover()
            self.assert_reassigned(snapshot)

    def test_restart_recovers_empty_initial_cidfile_only_for_owned_container(self):
        self.fixture_hosts()
        self.create(1, 2)
        self.request(self.task())
        job = self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        root = self.root / "node1"
        quota = root / "quota-full"
        quota.touch()
        outcome, evidence = distributed.execute(job, snapshot, Control())
        self.assertEqual(outcome, "inconclusive")
        self.assertFalse(evidence["Host #1"]["deploy"]["ok"])
        cidfile = root / f"zavod-{snapshot['run']}.cid"
        self.assertEqual(cidfile.read_bytes(), b"")
        quota.unlink()

        owner = root / "container/owner"
        self.assertEqual(owner.read_text(), snapshot["run"])
        owner.write_text("foreign")
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        self.assertEqual(cidfile.read_bytes(), b"")
        self.assertEqual(owner.read_text(), "foreign")
        owner.write_text(snapshot["run"])
        cidfile.write_text("different-id")
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        self.assertEqual(cidfile.read_text(), "different-id")
        self.assertTrue(owner.exists())
        cidfile.write_bytes(b"")
        (root / "keep-cidfile").touch()
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.assert_reassigned(snapshot)
            self.assertFalse(cidfile.exists())

    def test_short_initial_cidfile_is_completed_before_removal(self):
        snapshot = self.deploy_fixture_node()
        root = self.root / "node1"
        cidfile = root / f"zavod-{snapshot['run']}.cid"
        recorded = cidfile.read_bytes()
        cidfile.write_bytes(recorded[:3])
        interrupt = root / "interrupt-before-rm"
        interrupt.touch()
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        self.assertEqual(cidfile.read_bytes(), recorded)
        interrupt.unlink()
        # An established removal target rules out an interrupted initial write.
        cidfile.write_bytes(b"")
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        self.assertTrue((root / "container").exists())
        cidfile.write_bytes(recorded)
        distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)

    def test_cleanup_retries_after_peer_failure_when_podman_leaves_cidfile(self):
        snapshot = self.deploy_fixture_node()
        (self.root / "node1/keep-cidfile").touch()
        alternate = self.root / "node2/alternate"
        alternate.mkdir()
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
            with self.service.changed:
                self.assertFalse((self.root / "node1/container").exists())
                self.assertFalse((self.root / f"node1/zavod-{snapshot['run']}.cid").exists())
                self.refresh()
                self.assertIsNone(self.claim())
            alternate.rmdir()
            self.recover()
            self.assert_reassigned(snapshot)

    def test_interrupted_removal_keeps_cluster_reserved_while_container_is_hidden(self):
        snapshot = self.deploy_fixture_node()
        self.request(self.task("beta"))
        root = self.root / "node1"
        cidfile = root / f"zavod-{snapshot['run']}.cid"
        recorded = cidfile.read_text()
        interrupt = root / "interrupt-before-rm"
        interrupt.touch()
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        interrupt.unlink()

        # Only the Podman database disappears. The underlying storage and
        # the store fingerprint are unchanged when reconciliation restarts.
        container = root / "container"
        hidden = container.rename(root / "hidden")
        storage_error = root / "storage-error"
        storage_error.touch()
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "cleanup", 5)
        self.assertEqual(cidfile.read_text(), recorded)
        storage_error.unlink()
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.wait(lambda: not self.store.rows("SELECT 1 FROM reservations WHERE error IS NULL"))
            with self.service.changed:
                self.assertEqual(self.store.rows("SELECT run FROM reservations"), [{"run": snapshot["run"]}])
                self.assertEqual(cidfile.read_text(), recorded)
                self.assertEqual((hidden / "owner").read_text(), snapshot["run"])
                self.refresh()
                self.assertIsNone(self.claim())
            hidden.rename(container)
            self.recover()
            self.assert_reassigned(snapshot)
            self.assertFalse(cidfile.exists())

    def test_interrupted_removal_reconciles_only_the_verified_container_id(self):
        snapshot = self.deploy_fixture_node()
        node = snapshot["nodes"][0]
        (self.root / "node1/interrupt-rm").touch()
        cidfile = self.root / f"node1/zavod-{snapshot['run']}.cid"
        recorded = cidfile.read_text()
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, node, "cleanup", 5)
        self.assertFalse((self.root / "node1/container").exists())
        self.assertEqual(cidfile.read_text(), recorded)
        cidfile.write_text("different-id")
        with self.assertRaises(Invalid):
            distributed.remote(Control(), snapshot, node, "cleanup", 5)
        self.assertEqual(cidfile.read_text(), "different-id")
        cidfile.write_text(recorded)
        distributed.remote(Control(), snapshot, node, "cleanup", 5)
        self.assertFalse(cidfile.exists())
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.assert_reassigned(snapshot)

    def disconnected_scenario(self, snapshot, timeout, run_remaining):
        root = self.root / "node1"
        os.mkfifo(root / "silent")
        control = Control()
        guard = control.command
        session = None

        def disconnect(kind, command, *, pass_fds):
            nonlocal session
            # The remote session has its own process group and output pipe.
            # Only the local SSH client reports the connection loss.
            env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
            session = subprocess.Popen(command, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.fixtures.enter_context(session)
            with os.fdopen(os.open(root / "silent", os.O_RDONLY | os.O_NONBLOCK), "rb") as ready:
                self.assertTrue(select.select([ready], [], [], 5)[0])
                self.assertEqual(ready.read(), b"running")
            return guard(kind, [sys.executable, "-c", "raise SystemExit(255)"], pass_fds=pass_fds)

        with patch.object(control, "command", disconnect), self.assertRaisesRegex(Invalid, "SSH connection failed"):
            distributed.remote(control, snapshot, snapshot["nodes"][0], "scenario", timeout, run_remaining=run_remaining)
        self.assertIsNone(session.poll())
        return session

    def test_disconnected_scenario_obeys_remote_deadlines(self):
        snapshot = self.deploy_fixture_node()
        # A late SSH session must not start work when the shorter run budget
        # has already elapsed, even if its own operation still has time.
        with patch.object(distributed, "time", return_value=time() - 10), self.assertRaisesRegex(Invalid, "timed out"):
            distributed.remote(Control(), snapshot, snapshot["nodes"][0], "logs", 60, run_remaining=5)
        session = self.disconnected_scenario(snapshot, timeout=2, run_remaining=60)
        output, error = session.communicate(timeout=6)
        self.assertIn("timed out", json.loads(output)["error"], error)
        self.assertEqual((self.root / "node1/stopped").read_text(), "kill")
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.assert_reassigned(snapshot)

    def test_cleanup_can_remove_running_scenario_after_disconnect(self):
        snapshot = self.deploy_fixture_node()
        session = self.disconnected_scenario(snapshot, timeout=60, run_remaining=60)
        with patch("zavod.cluster_hosts.probe_host", self.probe):
            self.recover()
            self.assert_reassigned(snapshot)
        self.assertEqual((self.root / "node1/stopped").read_text(), "rm")
        self.assertNotEqual(session.wait(timeout=5), 0)

    def test_build_and_cluster_connections_have_independent_ids_checks_and_reservations(self):
        builder = self.service.command("add-build-host", dict(name="Builder", hostname="shared"))
        self.assertEqual(builder["id"], 1)
        self.service.build_hosts.hosts[1].sample = {"status": "connected", "machine": "builder"}
        self.request(self.task())
        builds = self.service.view({"page": "build-hosts"})
        self.assertNotIn("clusters", builds)
        self.assertNotIn("cluster_hosts", builds)
        self.assertEqual(builds["queued_experiments"], 0)
        self.assertEqual(builds["build_hosts"], [{**builder, "status": "connected", "checking": False}])
        view = self.service.view({"page": "clusters"})
        self.assertNotIn("build_hosts", view)
        self.assertEqual(view["queued_distributed"], 1)
        self.assertEqual([host["hostname"] for host in view["cluster_hosts"]], [f"node{n}" for n in range(1, 5)])
        self.assertTrue(all(host["member_key"] and "identity" not in host for host in view["cluster_hosts"]))
        stale = self.form(1, 2)
        stale["members"][0]["key"] = clusters.member_key({**builder, "identity": self.probe(builder)["identity"]})
        with self.assertRaises(Invalid):
            self.service.command("add-cluster", stale)
        self.assertIsNone(self.claim(8))
        self.create(1, 2)
        self.service.command("edit-build-host", {"host": 1, "hostname": "another-builder"})
        self.service.command("remove-build-host", {"host": 1})
        self.service.command("check-cluster-host", {"host": 1})
        with self.assertRaises(Invalid):
            self.service.command("check-build-host", {"host": 1})
        self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        self.assertEqual([node["hostname"] for node in snapshot["nodes"]], ["node1", "node2"])
        with patch.object(distributed, "ssh_transport") as transport:
            for node in (builder, {**snapshot["nodes"][0], "cluster_id": 99}):
                for phase in ("deploy", "cleanup"):
                    with self.assertRaises(Invalid):
                        distributed.remote(Control(), snapshot, node, phase, 5)
            transport.assert_not_called()
        with self.assertRaises(Invalid):
            self.service.command("confirm-cluster-cleanup", {"cluster": 1, "run": snapshot["run"]})

    def test_different_ssh_users_ports_and_hostname_spellings_do_not_split_a_machine(self):
        self.service.command("add-build-host", dict(name="Shared", hostname="builder", ssh_user="build"))
        for command, hostname in (("add-cluster-host", "BUILDER."), ("add-build-host", "Node1"),
                                  ("edit-cluster-host", "builder"), ("edit-build-host", "node2.")):
            with self.subTest(command=command), self.assertRaises(Invalid):
                self.service.command(command, dict(host=1, name="Other", hostname=hostname, ssh_user="other", port=2222))
        self.service.command("edit-build-host", dict(host=1, hostname="2001:db8::1"))
        with self.assertRaises(Invalid):
            self.service.command("edit-cluster-host", dict(host=1, hostname="2001:0db8:0::1"))

    def test_builder_alias_blocks_membership_and_dispatch_even_after_restart(self):
        saved = self.form(1, 2)
        machine = self.probe({"id": 1})["identity"]["machine"]
        self.service.command("add-build-host", dict(name="Shared", hostname="build-alias"))
        self.service.command("halt", {})
        with (patch.object(build_hosts, "probe_host", return_value={"status": "connected", "machine": machine}),
              patch.object(cluster_hosts, "probe_host", self.probe)):
            self.service.start()
            with self.service.build_hosts_changed:
                self.assertTrue(self.service.build_hosts_changed.wait_for(lambda: machine in self.service.excluded_machines, 5))
            self.close()
        self.open()
        self.refresh()
        host = self.service.view({"page": "clusters"})["cluster_hosts"][0]
        self.assertNotIn("member_key", host)
        with self.assertRaises(Invalid):
            self.service.command("add-cluster", saved)
        self.service.command("remove-build-host", {"host": 1})
        self.create(1, 2)
        self.request(self.task())
        builder = self.service.command("add-build-host", dict(name="Alias", hostname="other-alias"))
        with self.service.changed:
            self.service.notify_build_hosts(builder["id"], {"status": "connected", "machine": machine})
        self.assertIsNone(self.claim(8))
        with patch.object(ssh_hosts, "ssh_transport") as transport:
            cluster_hosts.probe_host(self.service.cluster_hosts.hosts[1].config)
            transport.assert_not_called()
        self.service.command("remove-build-host", {"host": builder["id"]})
        self.assertIsNone(self.claim(8))
        self.refresh()
        self.assertEqual(self.claim()["assignment"]["name"], "Pair")

    def test_new_build_alias_stops_a_run_and_blocks_cleanup_on_the_shared_machine(self):
        self.create(1, 2)
        job = self.request(self.task())
        started = threading.Event()
        cleaned = []
        machine = self.probe({"id": 1})["identity"]["machine"]

        def remote(control, snapshot, node, phase, timeout, **options):
            if phase == "deploy":
                started.set()
                control.run("probe", [sys.executable, "-c", "import signal; signal.pause()"],
                            timeout=10, pass_fds=())
            if phase == "cleanup":
                cleaned.append(node["id"])
            return ""

        with (patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(build_hosts, "probe_host", return_value={"status": "connected", "machine": machine}),
              patch.object(distributed, "remote", remote)):
            self.service.start()
            self.assertTrue(started.wait(10))
            self.service.command("add-build-host", dict(name="Shared", hostname="builder-alias"))
            self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
            self.assertEqual(self.store.job(job)["status"], "queued")
            self.assertEqual(cleaned, [2])

    def test_upgrade_keeps_builders_and_quarantines_legacy_membership_and_cleanup(self):
        self.create(1, 2)
        self.create(3, 4, name="Idle")
        job = self.request(self.task())
        run = self.claim()["assignment"]["run"]
        # Reconstruct the old foreign key and reservation layout.
        legacy = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        del legacy["cluster_id"]
        for node in legacy["nodes"]:
            del node["cluster_id"]
        with self.store.db:
            self.store.db.execute("UPDATE reservations SET snapshot=?", (json.dumps(legacy),))
        self.store.db.executescript("""
            DROP TABLE build_host_machines;
            DROP TABLE build_hosts;
            ALTER TABLE cluster_hosts RENAME TO build_hosts;
            ALTER TABLE reservations DROP COLUMN manual_cleanup;
        """)
        self.close()
        self.open()
        self.assertEqual(self.store.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.store.job(job)["status"], "queued")
        self.assertEqual(len(self.service.view({"page": "build-hosts"})["build_hosts"]), 4)
        view = self.service.view({"page": "clusters"})
        self.assertEqual(view["cluster_hosts"], [])
        active, idle = view["clusters"]
        self.assertEqual(active["manual_cleanup"], {"run": run, "hosts": ["node1", "node2"]})
        self.assertEqual((idle["hosts"], idle["version"], idle["status"]), ([], 2, "needs dedicated hosts"))
        self.assertIsNone(self.claim(8))
        with (patch.object(build_hosts, "probe_host", return_value={"status": "ssh_failed"}),
              patch.object(cluster_hosts, "probe_host") as cluster_probe,
              patch.object(distributed, "remote") as remote):
            self.service.start()
            with self.service.build_hosts_changed:
                self.assertTrue(self.service.build_hosts_changed.wait_for(
                    lambda: all(host["status"] == "ssh_failed" for host in self.service.build_hosts.snapshot()), 5))
            self.close()
            cluster_probe.assert_not_called()
            remote.assert_not_called()
        self.open()
        for command, data in (("remove-cluster", {"version": active["version"]}),
                              ("confirm-cluster-cleanup", {"run": "stale"})):
            with self.assertRaises(Invalid):
                self.service.command(command, {"cluster": active["id"], **data})
        # Removing the old connections cannot release a still-running machine
        # under another name or through a different cluster.
        for index in (1, 2):
            self.service.command("remove-build-host", {"host": index})
            self.service.command("add-cluster-host", dict(name=f"New {index}", hostname=f"new{index}"))
        self.refresh()
        with self.assertRaises(Invalid):
            self.create(1, 2, name="Other")
        self.service.command("confirm-cluster-cleanup", {"cluster": active["id"], "run": run})
        self.assertEqual(self.store.rows("SELECT * FROM reservations"), [])
        self.assertIsNone(self.claim(8))
        self.service.command("edit-cluster", {**self.form(1, 2), "cluster": active["id"], "version": active["version"]})
        self.refresh()
        self.assertEqual(self.claim()["id"], job)
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        self.assertEqual([node["hostname"] for node in snapshot["nodes"]], ["new1", "new2"])

    def test_inventory_identity_overlap_and_stale_edits(self):
        with self.assertRaises(Invalid):
            self.create(1)
        self.service.cluster_hosts.hosts[2].sample["identity"]["machine"] = self.probe({"id": 1})["identity"]["machine"]
        with self.assertRaises(Invalid):
            self.create(1, 2)
        self.refresh()
        original = self.create(1, 2)
        with self.assertRaises(Invalid):
            self.create(2, 3, name="Overlap")
        # A second SSH account on the same machine is still part of the first cluster.
        self.service.cluster_hosts.hosts[3].sample["identity"]["machine"] = self.probe({"id": 1})["identity"]["machine"]
        with self.assertRaises(Invalid):
            self.create(3, 4, name="Other account")
        self.refresh()
        with self.assertRaises(Invalid):
            self.service.command("remove-cluster-host", {"host": 1})
        edit = {**original, **self.form(1, 3, name="Replacement")}
        self.service.command("edit-cluster-host", {"host": 3, "hostname": "changed"})
        with self.assertRaises(Invalid):
            self.service.command("edit-cluster", edit)
        self.refresh()
        saved = self.service.command("edit-cluster", {**original, **self.form(1, 3, name="Updated")})
        with self.assertRaises(Invalid):
            self.service.command("remove-cluster", original)
        self.close()
        self.open()
        inventory = self.service.view({"page": "clusters"})["clusters"]
        self.assertEqual([(item["name"], item["hosts"]) for item in inventory], [("Updated", [1, 3])])
        self.service.command("remove-cluster", {**original, "version": saved["version"]})
        self.assertEqual(self.service.view({"page": "clusters"})["clusters"], [])

    def test_contention_across_repositories_and_independent_local_slots(self):
        original = self.create(1, 2)
        first = self.task()
        second = self.task("beta")
        job = self.request(first)
        self.request(second)
        self.service.cluster_hosts.hosts[2].sample["status"] = "ssh_failed"
        self.assertIsNone(self.claim(8))
        self.assertIn("unavailable", self.service.command("jobs", {})[0]["waiting"])
        self.refresh()
        self.assertEqual(self.claim()["id"], job)
        self.assertIsNone(self.claim(8))
        self.assertIn("reserved", self.service.command("show", {"task": second})["turns"][0]["waiting"])
        for command, data in [("remove-cluster", original), ("edit-cluster", {**original, **self.form(3, 4)}),
                              ("edit-cluster-host", {"host": 1, "hostname": "other"})]:
            with self.assertRaises(Invalid):
                self.service.command(command, data)
        self.service.command("experiment", dict(task=second, scenario="local", pass_condition="passes"))
        self.assertIsNone(self.claim())
        self.assertNotIn("cluster", self.claim(1))
        self.create(3, 4, name="Second")
        self.assertEqual(self.claim()["assignment"]["name"], "Second")

    def test_agent_requests_followups_and_permissions(self):
        task = self.task()
        revision = self.store.task(task)["revision"]
        with self.assertRaises(Invalid):
            self.request(task, revision="stale")
        for value in (None, {}, {"min_hosts": 1, "labels": []}, {"min_hosts": 2, "labels": "wrong"}):
            with self.assertRaises(Invalid):
                self.request(task, value)
        result = dict(action="experiment", message="probe", pass_condition="pinned", input_options=[], cluster=REQUEST)
        validate_result("implement", result, clusters=True)
        with self.assertRaises(Invalid):
            validate_result("implement", result, experiments=False, clusters=True)
        with self.store.db:
            self.store.enqueue(task, "implement", revision)
            self.store.finish(self.claim(), result, revision)
        self.assertIsNone(self.claim(2))
        self.create(1, 2)
        experiment = self.claim()
        self.assertEqual(experiment["cluster"], REQUEST)
        self.assertEqual(experiment["revision"], revision)
        with self.store.db:
            self.store.finish(experiment, {"action": "fail", "message": "mismatch"}, revision)
            self.assertEqual(self.claim()["stage"], "implement")
            self.store.enqueue(task, "code_review", revision)
            self.store.finish(self.claim(), dict(result, action="approve", followup_scenario="peer"), revision)
        self.assertEqual(self.store.turns(task=task)[-1]["cluster"], REQUEST)
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET experiments=0 WHERE id=?", (task,))
        with self.assertRaises(Invalid):
            self.request(task)

    def test_recovery_after_task_deletion_keeps_unreachable_cluster_reserved(self):
        self.create(1, 2)
        task = self.task()
        self.request(task)
        old = self.claim()
        self.close()
        self.open()
        self.refresh()
        self.assertEqual(self.store.job(old["id"])["status"], "queued")
        self.service.command("delete", {"task": task})
        self.request(self.task("beta"))
        self.assertIsNone(self.claim())
        calls = []

        def cleanup(control, snapshot, node, phase, timeout):
            calls.append((snapshot["run"], node["id"], phase))
            if node["id"] == 2:
                raise Invalid("unreachable")

        with patch("zavod.cluster_hosts.probe_host", self.probe), patch.object(distributed, "remote", cleanup):
            self.service.command("halt", {})
            self.service.start()
            self.wait(lambda: self.store.one("SELECT error FROM reservations")["error"])
            self.assertEqual(calls, [(old["assignment"]["run"], host, "cleanup") for host in (1, 2)])
            with self.service.changed:
                self.assertIsNone(self.claim())
        self.close()
        self.open()
        with patch("zavod.cluster_hosts.probe_host", self.probe), patch.object(distributed, "remote", return_value=""):
            self.service.start()
            self.wait(lambda: not self.store.rows("SELECT * FROM reservations"))
            with self.service.changed:
                self.refresh()
                self.assertNotEqual(self.claim()["assignment"]["run"], old["assignment"]["run"])

    def test_halt_during_second_start_cleans_both_and_fences_retry(self):
        self.create(1, 2)
        job = self.request(self.task())
        started = threading.Event()
        cleaned = []

        def remote(control, snapshot, node, phase, timeout, **options):
            if phase == "start" and node["id"] == 2:
                started.set()
                control.run("probe", [sys.executable, "-c", "import signal; signal.pause()"],
                            timeout=10, pass_fds=())
            if phase == "cleanup":
                cleaned.append(node["id"])
            return ""

        with (patch("zavod.cluster_hosts.probe_host", self.probe), patch.object(distributed, "remote", remote)):
            self.service.start()
            self.assertTrue(started.wait(10))
            self.service.command("halt", {})
            self.wait(lambda: not self.store.rows("SELECT * FROM reservations"))
            self.assertEqual(cleaned, [1, 2])
            self.assertEqual(self.store.job(job)["status"], "queued")

    def test_partial_deployment_and_timeout_cannot_pass(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        cleaned = []

        def remote(control, snapshot, node, phase, timeout, **options):
            if phase == "deploy" and node["id"] == 2:
                raise Invalid("deployment timed out")
            if phase == "cleanup":
                cleaned.append(node["id"])
            return ""

        with (patch("zavod.cluster_hosts.probe_host", self.probe), patch.object(distributed, "remote", remote)):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done" and not self.store.rows("SELECT * FROM reservations"))
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertEqual(cleaned, [1, 2])
            self.assertIn("deployment timed out", self.store.chat(task)[-1]["body"])

    def test_scenario_contradiction_and_transport_limits(self):
        self.create(1, 2)
        self.request(self.task())
        job = self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])

        def remote(control, snapshot, node, phase, timeout, **options):
            if phase == "scenario":
                return {"exit_code": 1, "output": "peer returned stale data"}
            return ""

        with patch.object(distributed, "remote", remote):
            outcome, evidence = distributed.execute(job, snapshot, Control())
        self.assertEqual(outcome, "fail")
        self.assertEqual(evidence["Host #1"]["scenario"]["exit_code"], 1)
        for script, timeout, reason in [
            ("import signal; signal.pause()", 0.1, "timed out"),
            ("print('x' * 65536)", 5, "too much output"),
            ("print('{}')", 5, "acknowledgement"),
        ]:
            with (patch.object(distributed, "ssh_transport", return_value=[sys.executable, "-c", script]),
                  self.assertRaisesRegex(Invalid, reason)):
                distributed.remote(Control(), snapshot, snapshot["nodes"][0], "ready", timeout)

    def test_pinned_archive_phase_barriers_evaluation_and_remote_fencing(self):
        repo = self.root / "source"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                            *args], cwd=repo, text=True).strip()

        git("init", "--quiet")
        (repo / ".zavod").mkdir()
        (repo / ".zavod/experiment").write_text("""set -eu
case "$1" in
  prepare) test "$(cat value)" = pinned && touch "$BUS/prepared-$NODE" ;;
  start) test -f "$BUS/prepared-1" && cat value > "$BUS/service-$NODE" ;;
  ready) test -f "$BUS/service-0" && test -f "$BUS/service-1" && echo "ready $NODE" ;;
  scenario) test "$NODE" = 0 && echo "$REVISION peer replied $(cat "$BUS/service-1")" ;;
  *) exit 2 ;;
esac
""")
        (repo / "value").write_text("pinned")
        git("add", ".")
        git("commit", "-qm", "pinned")
        revision = git("rev-parse", "HEAD")
        task = self.task(str(repo), revision)
        job = self.request(task, revision=revision)
        (repo / "value").write_text("newer")
        git("commit", "-qam", "advance branch while queued")
        self.service.command("config", {"allow_local_builds": False})
        self.create(1, 2)
        self.fixture_hosts()
        with (patch("zavod.cluster_hosts.probe_host", self.probe),
              patch.object(self.runner, "run", wraps=self.runner.run) as evaluate):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] in ("failed", "done")
                      and not self.store.rows("SELECT * FROM reservations"))
            turn = self.store.job(job)
            self.assertEqual(turn["outcome"], "pass", (turn, self.store.chat(task)))
            self.assertEqual(turn["result_revision"], revision)
            context = evaluate.call_args.args[0]
            self.assertEqual(context["clusters"][0]["hosts"], 2)
            self.assertNotIn("ssh_user", prompt(context))
            evidence = context["distributed_evidence"]
            self.assertEqual(evidence["Host #1"]["scenario"]["output"], f"{revision} peer replied pinned")
            self.assertEqual(evidence["Host #2"]["ready"]["output"], "ready 1")
            self.assertIn("service log node2", self.store.chat(task)[-2]["body"])
            for index in (1, 2):
                self.assertFalse((self.root / f"node{index}/container").exists())
            node = self.service.cluster_snapshot()[1]
            snapshot = {**turn["assignment"], "cluster_id": node["cluster_id"], "image": "fixture"}
            with self.assertRaisesRegex(Invalid, "closed"):
                distributed.remote(Control(), snapshot, node, "deploy", 5)
            (self.root / "node1/machine-id").write_text("f" * 32)
            with self.assertRaisesRegex(Invalid, "identity"):
                distributed.remote(Control(), snapshot, node, "cleanup", 5)
            (self.root / "node1/machine-id").write_text(f"{1:032x}")
            foreign = self.root / "node1/container"
            foreign.mkdir()
            (foreign / "owner").write_text("other-run")
            with self.assertRaisesRegex(Invalid, "ownership"):
                distributed.remote(Control(), snapshot, node, "cleanup", 5)
            self.assertTrue(foreign.exists())
