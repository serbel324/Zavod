from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from time import time
import unittest
from unittest.mock import patch

from zavod import build_hosts, cluster_hosts, clusters, ssh_hosts, ydb_deploy
from zavod.protocol import Invalid, validate_result
from zavod.runner import Control, Runner, prompt
from zavod.service import Service
from zavod.store import Store
from zavod.workspace import Workspace


REQUEST = {"min_hosts": 2, "labels": ["linux"], "deployment": "ydb"}


class ClusterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.fixtures = ExitStack()
        self.addCleanup(self.fixtures.close)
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
        return {"status": "connected", "ydb_ready": True, "checked_at": int(time()),
                "identity": {"machine": hashlib.sha256(f"{index:032x}".encode()).hexdigest(),
                             "account": hashlib.sha256(f"{os.geteuid()}:{index:032x}".encode()).hexdigest(),
                             "address": f"10.0.0.{index}"}}

    def refresh(self):
        for check in self.service.cluster_hosts.hosts.values():
            check.sample = self.probe(check.config)

    def form(self, *ids, name="Pair"):
        hosts = self.service.cluster_snapshot()
        return dict(name=name, slice=name.replace(" ", "-"), deployment="ydb", labels=["linux"],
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
        self.service.command("cluster-experiment", dict(task=task, scenario="SELECT 42 AS answer;", pass_condition="pinned",
                                                       cluster=requirements, **kwargs))
        return self.store.turns(task=task)[-1]["id"]

    def claim(self, slots=0):
        with self.store.db:
            return self.store.claim(slots, cluster_hosts=self.service.cluster_snapshot())

    def wait(self, predicate):
        with self.service.changed:
            self.assertTrue(self.service.changed.wait_for(predicate, timeout=20),
                            (self.store.turns(), self.store.rows("SELECT * FROM reservations")))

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

    def test_upgrade_keeps_builders_and_quarantines_legacy_membership_and_cleanup(self):
        self.create(1, 2)
        self.create(3, 4, name="Idle")
        job = self.request(self.task())
        run = self.claim()["assignment"]["run"]
        # Reconstruct the old foreign key and reservation layout.
        legacy = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET cluster=?", (json.dumps(dict(min_hosts=2, labels=[])),))
        del legacy["cluster_id"]
        for node in legacy["nodes"]:
            del node["cluster_id"]
        with self.store.db:
            self.store.db.execute("UPDATE reservations SET snapshot=?", (json.dumps(legacy),))
        self.store.db.executescript("""
            DROP INDEX ydb_slices;
            ALTER TABLE clusters RENAME COLUMN slice TO image;
            UPDATE clusters SET image='legacy-image';
            DROP TABLE build_host_machines;
            DROP TABLE build_hosts;
            ALTER TABLE cluster_hosts RENAME TO build_hosts;
            ALTER TABLE reservations DROP COLUMN manual_cleanup;
        """)
        self.close()
        self.open()
        self.assertEqual(self.store.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertEqual(len(self.service.view({"page": "build-hosts"})["build_hosts"]), 4)
        view = self.service.view({"page": "clusters"})
        self.assertEqual(view["cluster_hosts"], [])
        active, idle = view["clusters"]
        self.assertEqual(active["manual_cleanup"], {"run": run, "hosts": ["node1", "node2"]})
        self.assertEqual((idle["hosts"], idle["version"], idle["status"]), ([], 3, "needs YDB configuration"))
        self.assertIsNone(self.claim(8))
        with (patch.object(build_hosts, "probe_host", return_value={"status": "ssh_failed"}),
              patch.object(cluster_hosts, "probe_host") as cluster_probe,
              patch.object(ydb_deploy, "execute") as remote):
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
        self.assertIsNone(self.claim())
        new_job = self.request(self.task("another"))
        self.assertEqual(self.claim()["id"], new_job)
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        self.assertEqual([node["hostname"] for node in snapshot["nodes"]], ["new1", "new2"])

    def test_inventory_identity_overlap_and_stale_edits(self):
        with self.assertRaises(Invalid):
            self.create()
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
        result = dict(action="experiment", message="probe", pass_condition="pinned", input_options=[], cluster=REQUEST,
                      author_checks=[])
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

    def test_ydb_only_and_smallest_healthy_slice(self):
        for overrides in ({"deployment": None}, {"deployment": "bare-metal"}, {"image": "example"},
                          {"slice": ""}, {"slice": "../shared"}, {"slice": "/tmp/slice"}):
            with self.subTest(overrides=overrides), self.assertRaises(Invalid):
                self.service.command("add-cluster", {**self.form(1), **overrides})
        self.create(1, 2)
        self.create(3, name="Single")
        with self.assertRaises(Invalid):
            self.service.command("add-cluster", {**self.form(4, name="Other"), "slice": "Single"})
        self.request(self.task(), {**REQUEST, "min_hosts": 1})
        self.service.cluster_hosts.hosts[1].sample["ydb_ready"] = False
        self.service.cluster_hosts.hosts[3].sample["checked_at"] = 0
        self.assertIsNone(self.claim(8))
        self.refresh()
        self.assertEqual(self.claim()["assignment"]["name"], "Single")

    def test_new_build_alias_interrupts_deployment_and_holds_reservation(self):
        self.create(1, 2)
        job = self.request(self.task())
        started = threading.Event()
        machine = self.probe({"id": 1})["identity"]["machine"]

        def update(job, snapshot, control):
            started.set()
            control.run("probe", [sys.executable, "-c", "import signal; signal.pause()"], timeout=10, pass_fds=())
            self.fail("Unverified YDB update continued")

        with (patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(build_hosts, "probe_host", return_value={"status": "connected", "machine": machine}),
              patch.object(ydb_deploy, "execute", update)):
            self.service.start()
            self.assertTrue(started.wait(10))
            self.service.command("add-build-host", dict(name="Shared", hostname="builder-alias"))
            self.wait(lambda: self.store.one("SELECT manual_cleanup FROM reservations")["manual_cleanup"])
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertEqual(self.service.view({"page": "clusters"})["clusters"][0]["status"], "manual recovery required")

    def test_restart_and_task_deletion_require_recovery_before_reuse(self):
        cluster = self.create(1, 2)
        task = self.task()
        self.request(task)
        old = self.claim()
        self.close()
        self.open()
        self.refresh()
        self.assertEqual(self.store.job(old["id"])["outcome"], "inconclusive")
        self.assertIsNone(self.claim())
        self.service.command("delete", {"task": task})
        next_job = self.request(self.task("other"))
        self.assertIsNone(self.claim())
        for command, data in (("remove-cluster", cluster), ("confirm-cluster-cleanup", {**cluster, "run": "stale"})):
            with self.assertRaises(Invalid):
                self.service.command(command, data)
        self.service.command("confirm-cluster-cleanup", {**cluster, "run": old["assignment"]["run"]})
        self.refresh()
        self.assertEqual(self.claim()["id"], next_job)

    def test_deleted_autonomous_run_blocks_another_cluster_until_exact_recovery(self):
        task = self.store.task(self.task())
        repo = task["repository"]
        revision = task["revision"]
        self.service.command("prorab", dict(repo=repo, action="config", settings=dict(
            enabled=True, instructions="Measure latency", code=True, cluster_experiments=True, max_experiments=2, cooldown=0)))
        request = dict(action="experiment", message="SELECT 42 AS answer;", pass_condition="42",
                       argument="", memory=None, cluster=REQUEST, finding=None)
        with patch.object(self.runner, "run", return_value=(request, revision)):
            self.service.plan(self.claim(), Control(), None)
        queued = self.store.one("SELECT id FROM jobs WHERE stage='experiment'")["id"]
        # A generated task's review follow-up has priority over the queued investigation.
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET autonomous=1 WHERE id=?", (task["id"],))
            followup = self.store.enqueue(task["id"], "experiment", revision, request["message"],
                                          request["pass_condition"], cluster=REQUEST)
        first = self.create(1, 2)
        self.create(3, 4, name="Spare")
        interrupted = self.claim()
        self.assertEqual(interrupted["id"], followup)
        self.assertEqual(interrupted["assignment"]["name"], "Pair")
        # Restart with an in-flight reservation from before the recovery marker migration.
        with self.store.db:
            self.store.db.execute("ALTER TABLE reservations DROP COLUMN uncertain_repository")
        self.close()
        self.open()
        self.assertTrue(self.store.job(followup)["uncertain"])
        self.service.command("delete", {"task": task["id"]})
        self.close()
        self.open()
        self.refresh()
        self.assertEqual(self.service.view({"page": "clusters"})["clusters"][1]["status"], "available")
        with self.assertRaises(Invalid):
            self.service.command("confirm-cluster-cleanup", {**first, "run": "stale"})
        self.assertIsNone(self.claim())
        self.assertEqual(self.store.job(queued)["attempts"], 0)
        snapshot = self.service.command("prorab", dict(repo=repo))
        waiting = next(turn for turn in snapshot["turns"] if turn["id"] == queued)
        self.assertIn("Reconcile", waiting["waiting"])
        self.service.command("prorab", dict(repo=repo, action="open", message="Repeat the measurement"))
        planner = self.claim()
        control = Control()
        self.service.active[planner["id"]] = (planner, control)
        with patch.object(self.runner, "run", return_value=(request, revision)):
            self.service.work(planner, control, self.store.config())
        self.assertEqual(self.store.job(planner["id"])["status"], "failed")
        self.assertEqual(self.store.rows("SELECT id FROM jobs WHERE stage='experiment'"), [{"id": queued}])
        self.service.command("confirm-cluster-cleanup", {**first, "run": interrupted["assignment"]["run"]})
        allowed = self.claim()
        self.assertEqual((allowed["id"], allowed["revision"], allowed["request"]), (queued, revision, request["message"]))

    def test_old_dedicated_cluster_does_not_authorize_ydb_or_reinterpret_old_scenario(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        self.store.db.executescript("""
            DROP INDEX ydb_slices;
            ALTER TABLE clusters RENAME COLUMN slice TO image;
            UPDATE clusters SET image='';
            UPDATE jobs SET cluster='{"deployment":"bare-metal","min_hosts":2,"labels":[]}',
                            resume_stage='implement',request='run old script';
        """)
        self.close()
        self.open()
        self.refresh()
        view = self.service.view({"page": "clusters"})["clusters"][0]
        self.assertIsNone(view["deployment"])
        self.assertIsNone(view["slice"])
        self.assertEqual(view["hosts"], [1, 2])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertEqual(self.claim()["stage"], "implement")
        self.request(task)
        self.assertIsNone(self.claim(8))

    def stage(self, revision, *, dynamic=True):
        self.fixtures.enter_context(patch.dict(os.environ, ZAVOD_YDB_ROOT=str(self.root), ZAVOD_TOKEN="private"))
        self.bundle = self.root / "revisions" / revision
        self.bundle.mkdir(parents=True)
        (self.bundle / "revision").write_text(revision)
        (self.bundle / "ydbd").write_bytes(b"pinned binary")
        (self.bundle / "sha256").write_text(hashlib.sha256(b"pinned binary").hexdigest())
        (self.bundle / "libiconv.so").touch()
        (self.root / "slices").mkdir()
        domain = {"domain_name": "Root"}
        if dynamic:
            domain.update(dynamic_slots=2, databases=[{"name": "testdb"}])
        self.description = {"hosts": [{"host": "node2"}, {"host": "node1"}], "static_erasure": "none",
                            "domains": [domain], "grpc": {"port": 2136}}
        self.slice_path = self.root / "slices/Pair.json"
        self.slice_path.write_text(json.dumps(self.description))
        self.calls = self.root / "calls"
        (self.root / "bin").mkdir()
        for tool in ("ydbd_slice", "ydb"):
            path = self.root / "bin" / tool
            path.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_ydb.py").read_text())
            path.chmod(0o700)

    def staged_job(self, *, dynamic=True):
        self.create(1, 2)
        self.request(self.task())
        job = self.claim()
        self.stage(job["revision"], dynamic=dynamic)
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        return job, snapshot

    def test_rejects_mismatched_slice_build_and_reservation_before_invoking_any_tool(self):
        job, snapshot = self.staged_job()
        for hosts in (["node1"], ["node1", "node2", "shared"], ["node1", "node1"], ["node1", "builder"]):
            self.slice_path.write_text(json.dumps({**self.description, "hosts": [{"host": name} for name in hosts]}))
            self.assertFalse(ydb_deploy.execute(job, snapshot, Control())["ok"])
        self.slice_path.write_text(json.dumps(self.description))
        for override in ({"slice": "../../bad"}, {"deployment": "podman"}, {"revision": "0"*40}, {"cluster_id": 0},
                         {"nodes": [{**snapshot["nodes"][0], "cluster_id": 99}, snapshot["nodes"][1]]}):
            self.assertFalse(ydb_deploy.execute(job, {**snapshot, **override}, Control())["ok"])
        for name in ("sha256", "revision", "ydbd"):
            path = self.bundle / name
            original = path.read_bytes()
            path.write_bytes(b"unexpected")
            evidence = ydb_deploy.execute(job, snapshot, Control())
            self.assertFalse(evidence["ok"])
            self.assertNotIn("recovery_required", evidence)
            path.write_bytes(original)
        self.assertFalse(self.calls.exists())

    def test_static_update_and_query_text_are_separate_from_commands(self):
        job, snapshot = self.staged_job(dynamic=False)
        job["request"] = 'SELECT "$(exit 1)";\n-- --help'
        evidence = ydb_deploy.execute(job, snapshot, Control())
        self.assertTrue(evidence["ok"])
        self.assertEqual(evidence["database"], "/Root")
        records = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(records[0], ["update", "kikimr=bin"])
        self.assertEqual(records[1:], [[f"grpc://10.0.0.{host}:2136", "/Root", sql]
                                       for host, sql in [(1, "SELECT 1;"), (2, "SELECT 1;"), (1, job["request"])]])

    def test_incompatible_slice_settings_are_rejected_before_deployment(self):
        job, snapshot = self.staged_job()
        for override in ({"config": self.description}, {"process_profiles": [{"id": "test"}]},
                         {"domains": [{"domain_name": "Root", "databases": [{"name": "tenant"}]}]},
                         {"domains": [{"domain_name": "Root", "bind_slots_to_numa_nodes": True}]},
                         {"domains": [{"domain_name": "Root"}, {"domain_name": "other"}]},
                         {"grpc": {"port": 0}}, {"grpc": {"port": 2135, "ssl_port": 2135}},
                         {"hosts": [{"host": "node1"}, {"host": "node2", "storage": False}]}):
            with self.subTest(settings=override):
                self.slice_path.write_text(json.dumps({**self.description, **override}))
                evidence = ydb_deploy.execute(job, snapshot, Control())
                self.assertFalse(evidence["ok"])
                self.assertNotIn("recovery_required", evidence)
        self.assertFalse(self.calls.exists())

    def test_partial_transfer_failure_or_unready_server_never_runs_query(self):
        job, snapshot = self.staged_job()
        for mode in ("partial", "failed", "error", "unready"):
            with self.subTest(mode=mode), patch.object(ydb_deploy, "READY_TIMEOUT", 0.3):
                (self.root / "mode").write_text(mode)
                self.calls.write_text("")
                evidence = ydb_deploy.execute(job, snapshot, Control())
                self.assertFalse(evidence["ok"])
                self.assertTrue(evidence["recovery_required"])
                self.assertNotIn("query", evidence)
                self.assertNotIn("answer", self.calls.read_text())

    def test_failed_query_and_incomplete_output_are_inconclusive(self):
        job, snapshot = self.staged_job()
        for mode in ("bad-query", "excess", "timeout"):
            with self.subTest(mode=mode), patch.object(ydb_deploy, "QUERY_TIMEOUT", 1):
                (self.root / "mode").write_text(mode)
                evidence = ydb_deploy.execute(job, snapshot, Control())
                self.assertFalse(evidence["ok"])
                self.assertTrue(evidence["recovery_required"])
                if mode == "bad-query":
                    self.assertEqual(evidence["query"]["exit_code"], 1)

    def test_incomplete_update_holds_cluster_without_evaluation_or_automatic_cleanup(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        self.stage(self.store.task(task)["revision"])
        (self.root / "mode").write_text("partial")
        with patch.object(cluster_hosts, "probe_host", self.probe), patch.object(self.runner, "run") as evaluate:
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT * FROM reservations WHERE manual_cleanup=1"))
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            evaluate.assert_not_called()
            self.assertEqual(len(self.calls.read_text().splitlines()), 1)
            self.close()
        self.open()

    def test_prorab_collects_pinned_distributed_evidence_before_a_task_exists(self):
        self.create(1, 2)
        task = self.task()
        repo = self.store.task(task)["repository"]
        revision = self.store.task(task)["revision"]
        self.service.command("delete", {"task": task})
        self.stage(revision)
        self.service.command("prorab", dict(repo=repo, action="config", settings=dict(
            enabled=True, instructions="Measure query latency", code=True, cluster_experiments=True, cooldown=0)))
        self.service.command("prorab", dict(repo=repo, action="open", message="Measure query latency"))
        planner = self.claim()
        request = dict(action="experiment", message="SELECT 42 AS answer;", pass_condition="42",
                       argument="", memory=None, cluster=REQUEST, finding=None)
        with patch.object(self.runner, "run", return_value=(request, revision)):
            self.service.plan(planner, Control(), None)
        job = self.claim()
        self.assertIsNone(job["task"])
        self.assertEqual(job["investigation"], planner["investigation"])
        self.assertEqual(job["assignment"]["revision"], revision)
        self.assertIsNone(self.claim())
        control = Control()
        self.service.active[job["id"]] = (job, control)
        self.service.work(job, control, self.store.config())
        self.assertEqual(self.store.job(job["id"])["outcome"], "pass")
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))
        self.assertFalse(self.store.chat(None))
        resumed = self.store.context(self.claim())
        self.assertEqual(resumed["investigation"]["id"], planner["investigation"])
        self.assertTrue(any("sha256" in entry["body"] for entry in resumed["thread"]))
        self.assertTrue(any(entry["speaker"] == "experimenter" for entry in resumed["thread"]))
        self.assertFalse(self.store.list_tasks(None, True))

    def test_pinned_dynamic_update_barriers_evaluation_and_release(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        revision = self.store.task(task)["revision"]
        self.stage(revision)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "--allow-empty", "-qm", "advance"], cwd=self.root / "alpha", check=True)
        self.service.command("config", {"allow_local_builds": False})
        with (patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(self.runner, "run", wraps=self.runner.run) as evaluate):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] in ("failed", "done"))
            turn = self.store.job(job)
            self.assertEqual(turn["outcome"], "pass", (turn, self.store.chat(task)))
            self.assertEqual(turn["result_revision"], revision)
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            context = evaluate.call_args.args[0]
            self.assertNotIn("ssh_user", prompt(context))
            evidence = context["distributed_evidence"]
            self.assertEqual(evidence["query"]["output"], "42")
            self.assertEqual(set(evidence["ready"]), {"Host #1", "Host #2"})
            self.assertEqual(evidence["database"], "/Root/testdb")
            self.assertEqual(json.loads(self.calls.read_text().splitlines()[0]), ["update", "kikimr=bin", "dynamic_slots"])
            self.assertIn("sha256", self.store.chat(task)[-2]["body"])

    def test_named_slice_does_not_fall_back_to_smaller_or_healthy_peer(self):
        self.create(1, name="Single")
        self.create(2, 3, name="Pair")
        self.request(self.task(), {**REQUEST, "slice": "Pair", "min_hosts": 1})
        self.service.cluster_hosts.hosts[2].sample["ydb_ready"] = False
        self.assertIsNone(self.claim(8))
        self.refresh()
        self.assertEqual(self.claim()["assignment"]["slice"], "Pair")

    def test_prepared_slice_script_checks_hosts_and_refuses_to_replace_reviewed_files(self):
        source = self.root / "source.json"
        description = {"hosts": [{"host": "node1"}, {"host": "node2"}], "static_erasure": "none",
                       "domains": [{"domain_name": "Root"}]}
        source.write_text(json.dumps(description))
        script = Path(__file__).resolve().parents[1] / "scripts/prepare-ydb-slice.py"

        def prepare(*hosts):
            return subprocess.run([sys.executable, script, "pair", source, *hosts], capture_output=True,
                                  env=dict(os.environ, ZAVOD_YDB_ROOT=str(self.root)), timeout=10)

        path = self.root / "slices/pair.json"
        self.assertNotEqual(prepare("node1", "builder").returncode, 0)
        self.assertFalse(path.exists())
        self.assertEqual(prepare("node1", "node2").returncode, 0)
        source.write_text(json.dumps({**description, "grpc": {"port": 2136}}))
        self.assertNotEqual(prepare("node1", "node2").returncode, 0)
        self.assertEqual(json.loads(path.read_text()), description)
        self.assertFalse(path.stat().st_mode & 0o077)

    def test_staged_transport_has_no_fallback_to_unguarded_ssh(self):
        job, snapshot = self.staged_job()
        work = self.root / "staging"
        work.mkdir()
        update, env, *_ = ydb_deploy.prepare(work, job, snapshot, Control())
        self.assertEqual(Path(update[0]).name, "ydbd_slice")
        self.assertEqual(env["PATH"], str(work))
        self.assertNotIn("ZAVOD_TOKEN", env)
        # Discard the original transport before exercising the isolated entry point.
        env["ZAVOD_REAL_SSH"] = "/usr/bin/false"
        result = subprocess.run(["ssh", "unexpected"], cwd=work, env=env, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((work / "failed").exists(), result.stderr)
        bad = self.root / "bad:path"
        bad.mkdir()
        with self.assertRaises(Invalid):
            ydb_deploy.prepare(bad, job, snapshot, Control())

    def test_failed_preflight_releases_slice_without_evaluation(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        with (patch.dict(os.environ, ZAVOD_YDB_ROOT=""), patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(self.runner, "run") as evaluate):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            evaluate.assert_not_called()
