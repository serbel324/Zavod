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

    def verify_dependencies(self):
        root = self.store.config()["ydb_root"]
        for row in self.store.rows("""SELECT r.id,b.revision FROM build_requests r JOIN builds b ON r.build=b.id
                                      WHERE r.status='pending'"""):
            bundle = (Path(root) if root else self.root) / "revisions" / row["revision"]
            if not bundle.exists():
                bundle.mkdir(parents=True)
                (bundle / "revision").write_text(row["revision"])
                (bundle / "ydbd").write_bytes(b"pinned binary")
                (bundle / "sha256").write_text(hashlib.sha256(b"pinned binary").hexdigest())
            digest = ydb_deploy.verify_binary(bundle, row["revision"], Control())
            self.store.db.execute("""UPDATE build_requests SET status='ready',digest=?,manual_root=? WHERE id=?""",
                                  (digest, root, row["id"]))

    def claim(self, slots=0):
        with self.store.db:
            self.verify_dependencies()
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

    def test_ssh_warnings_do_not_interfere_with_cluster_observations(self):
        host = self.service.cluster_hosts.hosts[1].config
        self.assertIn("LogLevel=ERROR", cluster_hosts.ssh_command(host))
        identity = self.probe(host)["identity"]
        warning = """** WARNING: connection is not using a post-quantum key exchange algorithm.
** This session may be vulnerable to "store now, decrypt later" attacks.
** The server may need to be upgraded. See https://openssh.com/pq.html"""
        code = f"""
import sys
print({warning!r}, file=sys.stderr)
print("zavod-identity " + {json.dumps(identity)!r})
print({ssh_hosts.PROBE_MARKER!r}, flush=True)
print({warning!r}, file=sys.stderr)
print("up 2 days\\n1024 20%\\nzavod-ydb-ready")
"""
        with patch.object(cluster_hosts, "ssh_command", return_value=[sys.executable, "-c", code]):
            self.assertEqual(cluster_hosts.probe_host(host), {
                "status": "connected", "identity": identity, "ydb_ready": True, "uptime": "up 2 days",
                "disk_available_kib": 1024, "disk_used_percent": 20,
            })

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

    def test_stale_cluster_host_edit_and_removal_leave_the_new_connection_and_probe_intact(self):
        first = self.service.view({"page": "clusters"})["cluster_hosts"][0]
        second = self.service.view({"page": "clusters"})["cluster_hosts"][0]
        saved = self.service.command("edit-cluster-host", dict(host=first["id"], version=first["version"],
                                                               hostname="new-node", ssh_user="operator", port=2222))
        self.assertEqual(saved, dict(id=1, name="Node 1", hostname="new-node", ssh_user="operator", port=2222,
                                     version=first["version"] + 1))
        self.assertEqual(self.service.cluster_snapshot()[1]["status"], "pending")
        self.refresh()
        check = self.service.cluster_hosts.hosts[1]
        before = self.service.view({"page": "clusters"})
        self.assertEqual(before["cluster_hosts"][0]["version"], saved["version"])
        for command, changes in (("edit-cluster-host", {"hostname": "stale"}), ("remove-cluster-host", {})):
            for version in (second["version"], None, str(saved["version"]), True):
                with self.subTest(command=command, version=version), self.assertRaises(Invalid):
                    self.service.command(command, dict(host=second["id"], version=version, **changes))
                self.assertEqual(self.store.one("SELECT * FROM cluster_hosts WHERE id=1"), saved)
                self.assertIs(self.service.cluster_hosts.hosts[1], check)
                after = self.service.view({"page": "clusters"})
                self.assertEqual(after["version"], before["version"])
                self.assertEqual(after["cluster_hosts"], before["cluster_hosts"])

        self.service.command("remove-cluster-host", dict(host=1, version=saved["version"]))
        self.assertNotIn(1, self.service.cluster_snapshot())
        self.assertFalse(self.store.rows("SELECT 1 FROM cluster_hosts WHERE id=1"))

    def test_cluster_host_version_upgrade_preserves_connections_and_membership(self):
        self.create(1, 2)
        self.service.command("edit-cluster-host", dict(host=3, ssh_user="alice", port=2222))
        self.store.db.execute("ALTER TABLE cluster_hosts DROP COLUMN version")
        self.close()
        self.open()
        hosts = self.service.view({"page": "clusters"})["cluster_hosts"]
        self.assertEqual([host["version"] for host in hosts], [1] * 4)
        self.assertEqual(self.store.one("SELECT * FROM cluster_hosts WHERE id=3"),
                         dict(id=3, name="Node 3", hostname="node3", ssh_user="alice", port=2222, version=1))
        for command in ("edit-cluster-host", "remove-cluster-host"):
            with self.assertRaises(Invalid):
                self.service.command(command, dict(host=1, version=hosts[0]["version"]))

        # A legacy edit must also invalidate any versioned forms already open.
        saved = self.service.command("edit-cluster-host", dict(host=3, name="Updated"))
        self.assertEqual(saved["version"], 2)
        self.close()
        self.open()
        self.assertEqual(self.service.view({"page": "clusters"})["cluster_hosts"][2]["version"], 2)
        with self.assertRaises(Invalid):
            self.service.command("remove-cluster-host", dict(host=3, version=hosts[2]["version"]))
        self.service.command("remove-cluster-host", dict(host=3))
        self.assertNotIn(3, self.service.cluster_snapshot())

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
        self.service.command("resume", {})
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

    def test_builder_address_blocks_dispatch_without_a_builder_fingerprint(self):
        with self.store.db:
            self.store.register("/ydb")
        self.create(1, 2)
        job = self.request(self.task("/zavod", "a" * 40), {**REQUEST, "slice": "Pair"})
        builder = self.service.command("add-build-host", dict(name="Builder", hostname="::ffff:10.0.0.1",
                                                              repositories=["/ydb"]))
        self.assertIsNone(self.claim())
        with self.service.changed:
            self.service.notify_build_hosts(builder["id"], {"status": "ssh_failed"})
        self.assertIsNone(self.claim())
        self.close()
        self.open()
        self.refresh()
        self.assertIsNone(self.claim())
        self.assertNotIn("assignment", self.store.job(job))
        self.service.command("edit-build-host", dict(host=builder["id"], hostname="other"))
        self.refresh()
        self.assertEqual(self.claim()["id"], job)

    def test_cluster_probe_detects_an_already_registered_builder_address(self):
        self.create(1, 2)
        self.service.command("add-build-host", dict(name="Builder", hostname="10.0.1.1"))
        self.request(self.task("/zavod", "a" * 40))
        changed = self.probe({"id": 1})
        changed["identity"]["address"] = "10.0.1.1"
        with self.service.changed:
            self.service.cluster_hosts.hosts[1].sample = changed
            self.service.notify_cluster_hosts(1, changed)
        self.assertIsNone(self.claim())

    def test_unassigned_connection_links_builder_policies_to_addresses_in_both_directions(self):
        with self.store.db:
            self.store.register("/ydb")
        builder = self.service.command("add-build-host", dict(name="Builder", hostname="builder",
                                                              repositories=["/ydb"]))
        observation = self.probe({"id": 1})
        with self.service.changed:
            self.service.notify_build_hosts(builder["id"], observation["identity"])
        address = self.service.command("add-build-host", dict(name="Address", hostname="::ffff:10.0.0.1"))
        self.service.command("add-build-host", dict(name="Shared", hostname="shared"))

        def check_policy():
            hosts = self.service.cluster_snapshot()
            self.assertEqual(self.store.allowed_build_hosts("/zavod", cluster_hosts=hosts.values()), ["shared"])
            self.assertEqual(self.store.allowed_build_hosts("/ydb", cluster_hosts=hosts.values()),
                             ["builder", "::ffff:10.0.0.1", "shared"])

        self.assertEqual(self.service.cluster_snapshot()[1]["status"], "host unavailable")
        check_policy()
        self.service.command("edit-build-host", dict(host=builder["id"], repositories=[]))
        self.service.command("edit-build-host", dict(host=address["id"], repositories=["/ydb"]))
        check_policy()
        with self.service.changed:
            self.service.notify_cluster_hosts(1, observation)
        self.service.cluster_hosts.hosts[1].sample = {"status": "ssh_failed"}
        check_policy()
        self.close()
        self.open()
        check_policy()
        self.service.command("remove-cluster-host", {"host": 1})
        check_policy()
        # Once both endpoints are gone, a new registration starts without the old association.
        self.service.command("edit-build-host", dict(host=address["id"], hostname="other"))
        self.service.command("edit-build-host", dict(host=address["id"], hostname="10.0.0.1"))
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["builder", "shared"])
        self.service.command("edit-build-host", dict(host=address["id"], repositories=[]))
        self.assertIsNone(self.store.allowed_build_hosts("/zavod"))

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
            del node["identity"]["address"]
        with self.store.db:
            self.store.db.execute("UPDATE reservations SET snapshot=?", (json.dumps(legacy),))
        self.store.db.executescript("""
            DROP INDEX ydb_slices;
            ALTER TABLE clusters RENAME COLUMN slice TO image;
            UPDATE clusters SET image='legacy-image';
            DROP TABLE cluster_member_addresses;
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
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["node3", "node4"])
        self.assertEqual((idle["hosts"], idle["version"], idle["status"]), ([], 3, "needs YDB configuration"))
        self.assertIsNone(self.claim(8))
        # The replacement has no machine identity until its first successful probe.
        self.service.command("remove-build-host", {"host": 1})
        self.service.command("add-build-host", dict(name="Replacement", hostname="NODE1.", ssh_user="other"))
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["node3", "node4"])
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
        self.service.command("remove-build-host", {"host": 2})
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["node3", "node4"])
        for index in (1, 2):
            self.service.command("add-cluster-host", dict(name=f"New {index}", hostname=f"new{index}"))
        self.refresh()
        with self.assertRaises(Invalid):
            self.create(1, 2, name="Other")
        # Only the legacy reservation still owns this machine.
        alternate = self.service.cluster_hosts.hosts[1].sample
        alternate["identity"].update(account="other", address="10.0.1.1")
        with self.service.changed:
            self.service.notify_cluster_hosts(1, alternate)
        builder = self.service.command("add-build-host", dict(name="Alternate", hostname="10.0.1.1"))
        self.close()
        self.open()
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["node3", "node4"])
        self.service.command("confirm-cluster-cleanup", {"cluster": active["id"], "run": run})
        self.assertEqual(self.store.rows("SELECT * FROM reservations"), [])
        with self.service.changed:
            self.service.notify_cluster_hosts(1, alternate)
        self.assertIsNone(self.store.allowed_build_hosts("/zavod"))
        self.assertIsNone(self.claim(8))
        self.refresh()
        # Recovery ended, but the alternate address is still registered for builds.
        edit = {**self.form(1, 2), "cluster": active["id"], "version": active["version"]}
        with self.assertRaises(Invalid):
            self.service.command("edit-cluster", edit)
        self.service.command("remove-build-host", {"host": builder["id"]})
        self.service.command("edit-cluster", edit)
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
        self.service.command("add-build-host", dict(name="Alternate", hostname="10.0.0.3"))
        hosts = self.service.cluster_snapshot()
        self.assertEqual(self.store.allowed_build_hosts("/zavod", cluster_hosts=hosts.values()), [])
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

    def test_queued_requests_use_current_repository_access_before_reserving(self):
        first = self.task("/one/project", "a" * 40)
        second = self.task("/other/project", "b" * 40)
        pair = self.create(1, 2)
        blocked = self.request(first, {**REQUEST, "slice": "Pair"})
        fallback = self.request(first)
        allowed = self.request(second)
        edit = {**pair, **self.form(1, 2)}
        with self.assertRaises(Invalid):
            self.service.command("edit-cluster", {**edit, "repositories": ["project"]})
        self.service.command("edit-cluster", {**edit, "repositories": ["/other/project"]})
        self.close()
        self.open()
        self.refresh()
        self.create(3, 4, name="Shared")
        with self.store.db:
            self.verify_dependencies()
        self.assertIn("repository", self.service.command("jobs", {})[0]["waiting"])
        job = self.claim()
        self.assertEqual((job["id"], job["assignment"]["name"]), (fallback, "Shared"))
        job = self.claim()
        self.assertEqual((job["id"], job["assignment"]["name"]), (allowed, "Pair"))
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations WHERE job=?", allowed)["snapshot"])
        self.assertEqual((snapshot["repository"], snapshot["revision"]), ("/other/project", "b" * 40))
        self.assertIsNone(self.claim(8))
        self.assertNotIn("assignment", self.store.job(blocked))

    def test_agent_resources_are_scoped_to_the_turn_repository(self):
        with self.store.db:
            self.store.register("/ydb")
            self.store.register("/zavod")
        self.service.command("add-build-host", dict(name="YDB", hostname="builder", repositories=["/ydb"]))
        self.service.command("add-cluster", {**self.form(1, 2), "repositories": ["/ydb"]})
        self.refresh()
        self.service.command("add-build-host", dict(name="Node IP", hostname="10.0.0.2", repositories=["/zavod"]))
        alias = self.service.command("add-build-host", dict(name="Alias", hostname="alias", repositories=["/zavod"]))
        with self.service.changed:
            self.service.notify_build_hosts(alias["id"], self.probe({"id": 1})["identity"])
        for repository, builders, names in (("/ydb", ["builder"], ["Pair"]), ("/zavod", [], [])):
            self.service.command("helper", dict(repo=repository, message="Which resources can I use?"))
            job = self.claim()
            control = Control()
            self.service.active[job["id"]] = (job, control)
            with patch.object(self.runner, "run", return_value=({"action": "reply", "message": "ok"}, None)) as run:
                self.service.work(job, control, self.store.config())
            context = run.call_args.args[0]
            self.assertEqual(context["build_hosts"], builders)
            self.assertEqual([cluster["name"] for cluster in context["clusters"]], names)
            self.assertIn("Only use build hosts listed in build_hosts", prompt(context))
            self.assertNotIn("ssh_user", prompt(context))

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
                      author_checks=[], review_files=[])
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

    def test_reserved_addresses_are_excluded_before_builder_probes_and_during_recovery(self):
        cluster = self.create(1, 2)
        self.request(self.task("/ydb", "a" * 40))
        run = self.claim()["assignment"]["run"]
        with self.store.db:
            self.store.register("/zavod")
        # A later observation cannot release the address pinned by this run.
        self.service.cluster_hosts.hosts[1].sample["identity"]["address"] = "10.0.1.1"
        for hostname in ("10.0.0.1", "::ffff:10.0.0.2", "shared"):
            self.service.command("add-build-host", dict(name=hostname, hostname=hostname, repositories=["/zavod"]))
        with self.subTest(state="reserved"):
            hosts = self.service.cluster_snapshot()
            self.assertEqual(self.store.allowed_build_hosts("/zavod", cluster_hosts=hosts.values()), ["shared"])
        # Upgrade from a database where only the reservation recorded these addresses.
        with self.store.db:
            self.store.db.execute("DROP TABLE cluster_member_addresses")
        self.close()
        self.open()
        with self.subTest(state="manual recovery"):
            self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["shared"])
        self.service.command("confirm-cluster-cleanup", {**cluster, "run": run})
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["shared"])
        self.service.command("remove-cluster", cluster)
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["10.0.0.1", "::ffff:10.0.0.2", "shared"])

    def test_alternate_addresses_observed_before_and_after_dedication_follow_the_machine(self):
        machine = self.probe({"id": 1})["identity"]["machine"]
        self.service.cluster_hosts.hosts[3].sample["identity"]["machine"] = machine
        cluster = self.create(1, 2)
        builder = self.service.command("add-build-host", dict(name="Alias", hostname="builder-alias"))
        alternate = self.probe({"id": 4})
        alternate["identity"]["machine"] = machine
        with self.service.changed:
            self.service.notify_build_hosts(builder["id"], {"machine": machine})
            self.service.notify_cluster_hosts(4, alternate)
            self.service.notify_cluster_hosts(4, {"status": "ssh_failed"})
        self.service.command("remove-build-host", {"host": builder["id"]})
        self.service.command("remove-cluster-host", {"host": 3})
        self.close()
        self.open()
        for hostname in ("10.0.0.3", "::ffff:10.0.0.4", "NODE3.", "builder-alias", "shared"):
            self.service.command("add-build-host", dict(name=hostname, hostname=hostname))
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["shared"])
        self.refresh()
        self.service.command("edit-cluster", {**cluster, **self.form(2)})
        with self.service.changed:
            self.service.notify_cluster_hosts(4, alternate)
        self.assertIsNone(self.store.allowed_build_hosts("/zavod"))

    def test_display_name_edit_keeps_an_in_flight_cluster_probe(self):
        task = self.task("ydb")
        repository = self.store.task(task)["repository"]
        self.service.command("add-cluster", {**self.form(1, 2), "repositories": [repository]})
        alias = self.service.command("add-cluster-host", dict(name="Alias", hostname="alternate"))
        observation = self.probe(alias)
        observation["identity"]["machine"] = self.probe({"id": 1})["identity"]["machine"]
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def probe(config):
            if config["id"] != alias["id"]:
                return self.probe(config)
            if started.is_set():
                return {"status": "ssh_failed"}
            started.set()
            release.wait(5)
            return observation

        def sample():
            return self.service.cluster_snapshot()[alias["id"]]

        self.service.command("halt", {})
        with patch.object(cluster_hosts, "probe_host", probe):
            self.service.start()
            self.assertTrue(started.wait(5))
            saved = self.service.command("edit-cluster-host", dict(host=alias["id"], name="Renamed"))
            release.set()
            changed = self.service.cluster_hosts_changed
            with changed:
                self.assertTrue(changed.wait_for(lambda: sample()["status"] != "pending", 5))
                self.assertEqual(sample()["name"], "Renamed")
                self.assertEqual(sample()["version"], saved["version"])
                self.assertEqual(sample()["status"], "connected")
                self.assertEqual(sample()["identity"], observation["identity"])
                self.service.command("check-cluster-host", {"host": alias["id"]})
                self.assertTrue(changed.wait_for(lambda: sample()["status"] == "ssh_failed", 5))
            self.close()

        self.open()
        self.refresh()
        job = self.request(task)
        self.assertIsNone(self.claim())
        self.service.command("resume", {})
        with self.store.db:
            self.store.register("/zavod")
        address = observation["identity"]["address"]
        builder = self.service.command("add-build-host", dict(name="Builder", hostname=address, repositories=["/zavod"]))
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), [])
        self.assertIsNone(self.claim())
        self.service.command("remove-build-host", {"host": builder["id"]})
        self.refresh()
        self.assertEqual(self.claim()["id"], job)

    def test_dedication_keeps_alternate_addresses_after_a_failed_probe(self):
        task = self.task("/ydb", "a" * 40)
        with self.store.db:
            self.store.register("/zavod")
        alternate = self.probe({"id": 3})
        alternate["identity"]["machine"] = self.probe({"id": 1})["identity"]["machine"]
        with self.service.changed:
            for sample in (alternate, {"status": "ssh_failed"}):
                self.service.cluster_hosts.hosts[3].sample = sample
                self.service.notify_cluster_hosts(3, sample)

        self.service.command("add-cluster", {**self.form(1, 2), "repositories": ["/ydb"]})
        self.service.command("remove-cluster-host", {"host": 3})
        self.refresh()
        job = self.request(task)
        for hostname in ("10.0.0.3", "NODE3."):
            builder = self.service.command("add-build-host", dict(name="Alias", hostname=hostname,
                                                                  repositories=["/zavod"]))
            with self.subTest(hostname=hostname):
                self.assertEqual(self.store.allowed_build_hosts("/zavod"), [])
                self.assertIsNone(self.claim())
            self.service.command("remove-build-host", {"host": builder["id"]})
            self.refresh()
        self.assertEqual(self.claim()["id"], job)

    def test_member_addresses_survive_failed_probes_and_restart_until_removed(self):
        cluster = self.create(1, 2)
        first_node = ("10.0.0.1", "10.0.1.1")
        for hostname in (*first_node, "10.0.0.2", "10.0.0.3"):
            self.service.command("add-build-host", dict(name=hostname, hostname=hostname))
        changed = self.probe({"id": 1})
        changed["identity"]["address"] = "10.0.1.1"
        with self.service.changed:
            self.service.notify_cluster_hosts(1, changed)
            self.service.notify_cluster_hosts(1, {"status": "ssh_failed"})
            self.service.notify_cluster_hosts(1, self.probe({"id": 3}))
        self.close()
        self.open()
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["10.0.0.3"])
        # Clear the conflicts on node 1 so it can be selected again during the edit.
        for builder in self.store.build_hosts():
            if builder["hostname"] in first_node:
                self.service.command("remove-build-host", {"host": builder["id"]})
        self.refresh()
        pending = self.probe({"id": 2})
        self.service.command("edit-cluster", {**cluster, **self.form(1, 4)})
        for hostname in first_node:
            self.service.command("add-build-host", dict(name=hostname, hostname=hostname))
        # A check started before the edit cannot restore the removed member's address.
        with self.service.changed:
            self.service.notify_cluster_hosts(2, pending)
        self.assertEqual(self.store.allowed_build_hosts("/zavod"), ["10.0.0.2", "10.0.0.3"])

    def test_new_build_alias_interrupts_deployment_and_holds_reservation(self):
        machine = self.probe({"id": 1})["identity"]["machine"]
        self.check_builder_interruption("builder-alias", {"status": "connected", "machine": machine})

    def test_new_builder_address_interrupts_deployment_without_a_fingerprint(self):
        self.check_builder_interruption("10.0.0.1", {"status": "ssh_failed"})

    def check_builder_interruption(self, hostname, probe):
        repository = self.store.task(self.task("ydb"))["repository"]
        self.create(1, 2)
        job = self.request(self.task())
        self.stage(self.store.job(job)["revision"])
        started = threading.Event()

        def update(job, snapshot, control, ydb_root):
            started.set()
            control.run("probe", [sys.executable, "-c", "import signal; signal.pause()"], timeout=10, pass_fds=())
            self.fail("Unverified YDB update continued")

        with (patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(build_hosts, "probe_host", return_value=probe),
              patch.object(ydb_deploy, "execute", update)):
            self.service.start()
            self.assertTrue(started.wait(10))
            with self.service.changed:
                run = self.store.job(job)["assignment"]["run"]
            self.service.command("add-build-host", dict(name="Shared", hostname=hostname, repositories=[repository]))
            self.wait(lambda: self.store.one("SELECT manual_cleanup FROM reservations")["manual_cleanup"])
            self.assertEqual(self.store.one("SELECT run FROM reservations")["run"], run)
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertEqual(self.service.view({"page": "clusters"})["clusters"][0]["status"], "manual recovery required")
            self.assertEqual(self.store.allowed_build_hosts(repository), [])

    def test_restart_and_task_deletion_require_recovery_before_reuse(self):
        cluster = self.create(1, 2)
        task = self.task()
        self.request(task)
        old = self.claim()
        self.close()
        self.open()
        self.refresh()
        self.assertEqual(self.store.job(old["id"])["outcome"], "inconclusive")
        dashboard = self.service.view({"page": "dashboard"})["dashboard"]
        self.assertEqual(dashboard["stages"]["experiment"], {"done": 1})
        self.assertEqual(dashboard["manual_cleanup"], 1)
        self.assertIsNone(self.claim())
        self.service.command("delete", {"task": task})
        self.assertEqual(self.store.dashboard()["manual_cleanup"], 1)
        next_job = self.request(self.task("other"))
        self.assertIsNone(self.claim())
        for command, data in (("remove-cluster", cluster), ("confirm-cluster-cleanup", {**cluster, "run": "stale"})):
            with self.assertRaises(Invalid):
                self.service.command(command, data)
        self.service.command("confirm-cluster-cleanup", {**cluster, "run": old["assignment"]["run"]})
        self.assertEqual(self.store.dashboard()["manual_cleanup"], 0)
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
        self.service.command("config", {"ydb_root": str(self.root)})
        self.fixtures.enter_context(patch.dict(os.environ, ZAVOD_TOKEN="private"))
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
        for tool in ("ydbd_slice", "ydb", "ssh", "rsync"):
            path = self.root / "bin" / tool
            path.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("fake_ydb.py").read_text())
            path.chmod(0o700)
        self.fixtures.enter_context(patch.dict(os.environ, PATH=f"{self.root}/bin:{os.environ['PATH']}"))

    def staged_job(self, *, dynamic=True):
        self.create(1, 2)
        identifier = self.request(self.task())
        self.stage(self.store.job(identifier)["revision"], dynamic=dynamic)
        with self.store.db:
            self.assertIsNone(self.store.claim(0, cluster_hosts=self.service.cluster_snapshot()))
        job = self.claim()
        snapshot = json.loads(self.store.one("SELECT snapshot FROM reservations")["snapshot"])
        return job, snapshot

    def test_controller_setting_is_pinned_at_dispatch_and_clearing_it_affects_the_next_run(self):
        self.create(1, 2)
        task = self.task()
        self.stage(self.store.task(task)["revision"])
        self.request(task)
        settings = self.store.config()
        job = self.claim()
        self.service.command("config", {"ydb_root": ""})

        control = Control()
        self.service.active[job["id"]] = (job, control)
        self.service.work(job, control, settings)
        self.assertEqual(self.store.job(job["id"])["outcome"], "pass")
        previous = self.calls.read_text()
        self.assertTrue(previous)

        self.request(task)
        job = self.claim()
        control = Control()
        self.service.active[job["id"]] = (job, control)
        with patch.dict(os.environ, ZAVOD_YDB_ROOT=str(self.root)):
            self.service.work(job, control, self.store.config())
        self.assertEqual(self.store.job(job["id"])["outcome"], "inconclusive")
        self.assertEqual(self.calls.read_text(), previous)
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))

    def test_manual_dependency_is_reverified_after_controller_directory_changes(self):
        self.create(1, 2)
        task = self.task()
        job_id = self.request(task)
        self.stage(self.store.job(job_id)["revision"])
        with self.store.db:
            self.verify_dependencies()
        previous = self.store.one("SELECT status,digest,manual_root FROM build_requests WHERE job=?", job_id)
        self.assertEqual(previous["manual_root"], str(self.root))

        next_root = self.root / "next-controller"
        next_root.mkdir()
        self.service.command("config", {"ydb_root": str(next_root)})
        dependency = self.store.one("SELECT status,digest,manual_root FROM build_requests WHERE job=?", job_id)
        self.assertEqual(dependency, dict(status="pending", digest=None, manual_root=None))
        with self.store.db:
            self.assertIsNone(self.store.claim(0, cluster_hosts=self.service.cluster_snapshot()))
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))

        # A delayed writer or an older controller can leave a stale ready row.
        with self.store.db:
            self.store.db.execute("""UPDATE build_requests SET status='ready',digest=?,manual_root=? WHERE job=?""",
                                  (previous["digest"], previous["manual_root"], job_id))
            self.assertIsNone(self.store.claim(0, cluster_hosts=self.service.cluster_snapshot()))
            self.store.db.execute("UPDATE build_requests SET status='pending' WHERE job=?", (job_id,))
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))

        with self.store.db:
            self.verify_dependencies()
            claimed = self.store.claim(0, cluster_hosts=self.service.cluster_snapshot())
        self.assertEqual(claimed["id"], job_id)
        current = self.store.one("SELECT status,digest,manual_root FROM build_requests WHERE job=?", job_id)
        self.assertEqual(current["manual_root"], str(next_root))
        self.assertEqual(current["digest"], previous["digest"])

    def test_rejects_mismatched_slice_build_and_reservation_before_invoking_any_tool(self):
        job, snapshot = self.staged_job()
        for hosts in (["node1"], ["node1", "node2", "shared"], ["node1", "node1"], ["node1", "builder"]):
            self.slice_path.write_text(json.dumps({**self.description, "hosts": [{"host": name} for name in hosts]}))
            self.assertFalse(ydb_deploy.execute(job, snapshot, Control(), self.root)["ok"])
        self.slice_path.write_text(json.dumps(self.description))
        for override in ({"slice": "../../bad"}, {"deployment": "podman"}, {"revision": "0"*40}, {"cluster_id": 0},
                         {"repository": "/other"},
                         {"nodes": [{**snapshot["nodes"][0], "cluster_id": 99}, snapshot["nodes"][1]]}):
            self.assertFalse(ydb_deploy.execute(job, {**snapshot, **override}, Control(), self.root)["ok"])
        for name in ("sha256", "revision", "ydbd"):
            path = self.bundle / name
            original = path.read_bytes()
            path.write_bytes(b"unexpected")
            evidence = ydb_deploy.execute(job, snapshot, Control(), self.root)
            self.assertFalse(evidence["ok"])
            self.assertNotIn("recovery_required", evidence)
            path.write_bytes(original)
        self.assertFalse(self.calls.exists())

    def test_static_update_and_query_text_are_separate_from_commands(self):
        job, snapshot = self.staged_job(dynamic=False)
        job["request"] = 'SELECT "$(exit 1)";\n-- --help'
        evidence = ydb_deploy.execute(job, snapshot, Control(), self.root)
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
                evidence = ydb_deploy.execute(job, snapshot, Control(), self.root)
                self.assertFalse(evidence["ok"])
                self.assertNotIn("recovery_required", evidence)
        self.assertFalse(self.calls.exists())

    def test_partial_transfer_failure_or_unready_server_never_runs_query(self):
        job, snapshot = self.staged_job()
        for mode in ("partial", "failed", "error", "unready"):
            with self.subTest(mode=mode), patch.object(ydb_deploy, "READY_TIMEOUT", 0.3):
                (self.root / "mode").write_text(mode)
                self.calls.write_text("")
                evidence = ydb_deploy.execute(job, snapshot, Control(), self.root)
                self.assertFalse(evidence["ok"])
                self.assertTrue(evidence["recovery_required"])
                self.assertNotIn("query", evidence)
                self.assertNotIn("answer", self.calls.read_text())

    def test_failed_query_and_incomplete_output_are_inconclusive(self):
        job, snapshot = self.staged_job()
        for mode in ("bad-query", "excess", "timeout"):
            with self.subTest(mode=mode), patch.object(ydb_deploy, "QUERY_TIMEOUT", 1):
                (self.root / "mode").write_text(mode)
                evidence = ydb_deploy.execute(job, snapshot, Control(), self.root)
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
        with self.store.db:
            self.store.register("/other")
        self.service.command("add-build-host", dict(name="Other", hostname="builder", repositories=["/other"]))
        self.service.command("add-cluster", {**self.form(3, 4, name="Other"), "repositories": ["/other"]})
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
        with patch.object(self.runner, "run", return_value=(request, revision)) as run:
            self.service.plan(planner, Control(), None)
        context = run.call_args.args[0]
        self.assertEqual(context["build_hosts"], [])
        self.assertEqual([cluster["name"] for cluster in context["clusters"]], ["Pair"])
        job = self.claim()
        self.assertEqual(job["assignment"]["name"], "Pair")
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

    def test_staged_transport_has_no_fallback_to_unguarded_ssh(self):
        job, snapshot = self.staged_job()
        work = self.root / "staging"
        work.mkdir()
        update, env, *_ = ydb_deploy.prepare(work, job, snapshot, Control(), self.root)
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
            ydb_deploy.prepare(bad, job, snapshot, Control(), self.root)

    def test_failed_preflight_releases_slice_without_evaluation(self):
        self.create(1, 2)
        task = self.task()
        job = self.request(task)
        with (patch.object(cluster_hosts, "probe_host", self.probe),
              patch.object(self.runner, "run") as evaluate):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            evaluate.assert_not_called()
