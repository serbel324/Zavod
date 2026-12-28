"""Use the real Git transport, recipe and scheduler against an isolated SSH stand-in."""
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import threading
from time import time
import unittest
from unittest.mock import patch

import test_clusters
from zavod import builder, build_hosts, build_transport, cluster_hosts, prorab, repositories, ssh_hosts
from zavod.protocol import Invalid
from zavod.runner import Control, Interrupted


class BuilderTest(unittest.TestCase):
    open = test_clusters.ClusterTest.open
    close = test_clusters.ClusterTest.close
    probe = test_clusters.ClusterTest.probe
    refresh = test_clusters.ClusterTest.refresh
    form = test_clusters.ClusterTest.form
    create = test_clusters.ClusterTest.create
    task = test_clusters.ClusterTest.task
    request = test_clusters.ClusterTest.request
    stage = test_clusters.ClusterTest.stage
    wait = test_clusters.ClusterTest.wait

    def setUp(self):
        test_clusters.ClusterTest.setUp(self)
        self.create(1, 2)
        self.task_id = self.task()
        self.repo = self.root / "alpha"
        self.remote = self.root / "private"
        self.remote.mkdir(mode=0o700)
        self.pool = self.root / "ssh_ya_pool_developer.lock"
        self.machine = "c" * 64
        self.sample = {"status": "connected", "machine": self.machine, "checked_at": time()}
        self.fixtures.enter_context(patch.object(cluster_hosts, "probe_host", self.probe))
        self.fixtures.enter_context(patch.object(build_hosts, "probe_host", return_value=self.sample))
        helper = self.root / "helper.py"
        source = build_transport.HELPER.read_text()
        for original, replacement in (
            ('platform.system()', '"Linux"'),
            ('platform.machine()', '"x86_64"'), ('os.getloadavg()[0]', '0'),
            ('Path("/tmp")', f'Path({str(self.root)!r})'),
            ('processes = subprocess.check_output(["ps", "-u", str(os.geteuid()), "-o", "comm="], text=True)',
             'processes = ""'),
        ):
            self.assertEqual(source.count(original), 1, original)
            source = source.replace(original, replacement)
        helper.write_text(source)
        machine = f"def machine_id(): return {self.machine!r}\n"
        self.fixtures.enter_context(patch.object(ssh_hosts, "REMOTE_MACHINE", machine))
        self.fixtures.enter_context(patch.object(build_transport, "HELPER", helper))
        self.fixtures.enter_context(patch.object(ssh_hosts, "ssh_transport", return_value=["/bin/sh", "-c"]))
        if sys.platform == "darwin":
            for name in ("mv", "stat", "sha256sum"):
                tool = shutil.which("g" + name)
                if not tool:
                    self.skipTest("Requires GNU coreutils")
                (self.root / name).symlink_to(tool)
        self.fixtures.enter_context(patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"))
        self.revision = self.commit()
        self.stage(self.revision)
        shutil.rmtree(self.bundle)
        self.cmd("add-build-host", name="Linux", hostname="simulated")
        self.service.build_hosts.hosts[1].sample = self.sample
        self.configure_workspace(self.remote)
        self.cmd("trust-builds", repo=str(self.repo), enabled=True)
        self.cache = self.service.builder.cache

    def configure_workspace(self, workspace):
        host = self.service.view({"page": "build-hosts"})["build_hosts"][0]
        self.cmd("build-environment", enabled=True, host=1, key=host["builder_key"], version=host["version"],
                 workspace=str(workspace), pool="developer", min_bytes=1)

    def cmd(self, command, **data):
        return self.service.command(command, data)

    def commit(self, extra=""):
        tool = self.repo / "ya"
        tool.write_text("""#!/bin/sh
set -eu
test "$*" = "make -r ydb/apps/ydbd"
test -z "${ZAVOD_TOKEN:-}${SSH_AUTH_SOCK:-}"
test "$(git rev-parse --abbrev-ref HEAD)" = HEAD
test ! -e dirty
echo built >> "$YA_CACHE_DIR/count"
mkdir -p ydb/apps/ydbd
printf 'pinned binary' > ydb/apps/ydbd/ydbd
chmod 700 ydb/apps/ydbd/ydbd
""" + extra)
        tool.chmod(0o700)
        subprocess.run(["git", "add", "ya"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "-qm", "unpublished"], cwd=self.repo, check=True)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET revision=? WHERE id=?", (revision, self.task_id))
        return revision

    def standalone(self, revision=None):
        return self.cmd("build", repo=str(self.repo), revision=revision or self.revision)

    def attempt(self):
        return self.store.one("SELECT * FROM build_attempts ORDER BY id DESC LIMIT 1")

    def finished(self, status="ready"):
        self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts") and
                  self.attempt()["finished"] and not self.attempt()["cleanup"] and
                  not self.store.rows("""SELECT 1 FROM build_pins p JOIN build_attempts t ON t.id=p.attempt
                      WHERE t.build=? AND NOT EXISTS (SELECT 1 FROM build_requests r
                          WHERE r.build=t.build AND r.status IN ('pending','ready'))""", self.attempt()["build"]))
        self.assertEqual(self.attempt()["outcome"], status, self.attempt())

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def prune_tip(self):
        self.git("switch", "-q", "--detach", "HEAD^")
        self.git("branch", "-f", "main", "HEAD")
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "--prune=now", "--quiet")
        return self.git("for-each-ref", "--contains", self.revision, "--format=%(refname)")

    def test_controller_pin_precedes_compilation_capacity(self):
        occupied = [self.standalone(self.commit(f"# worker {index}\n")) for index in range(builder.WORKERS)]
        self.revision = self.commit("# waiting\n")
        waiting = self.standalone()
        release = threading.Event()
        resolve = self.service.builder.resolve

        def block(control, attempt):
            if attempt["revision"] != self.revision:
                release.wait(15)
                control.check()
            return resolve(control, attempt)

        with patch.object(self.service.builder, "resolve", block):
            self.service.start()
            try:
                self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE build=?", waiting["build"])
                          and self.attempt()["id"] in self.service.builder.pinned)
                self.assertEqual(set(self.service.builder.active).intersection(row["build"] for row in occupied),
                                 {row["build"] for row in occupied})
                self.assertEqual(self.prune_tip(), f"refs/zavod/builds/{self.service.instance}/{self.attempt()['token']}")
                for row in occupied:
                    self.cmd("cancel-build", request=row["request"])
            finally:
                release.set()
            self.finished()
            self.wait(lambda: not self.store.rows("SELECT 1 FROM build_pins"))
        self.assertEqual(self.git("for-each-ref", "refs/zavod/builds"), "")

    def test_controller_pin_survives_prune_during_wait_and_restart(self):
        clock = time()
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        first = self.standalone()
        second = self.standalone()
        with patch.object(builder, "time", return_value=clock):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='waiting'"))
            self.cmd("cancel-build", request=first["request"])
            attempt = self.attempt()
            ref = f"refs/zavod/builds/{self.service.instance}/{attempt['token']}"
            self.close()

        self.assertEqual(self.prune_tip(), ref)
        (self.pool / "owner").unlink()
        self.pool.rmdir()
        self.open()
        with patch.object(builder, "time", return_value=clock + 10):
            self.service.start()
            self.finished()
        self.assertEqual(self.attempt()["id"], attempt["id"])
        self.assertEqual(self.store.one("SELECT status FROM build_requests WHERE id=?", second["request"])["status"],
                         "done")
        self.assertEqual(self.git("for-each-ref", ref), "")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.revision)

    def test_build_accepted_during_halt_retains_source_before_acknowledgement(self):
        self.check_halted_submission(retry=False)

    def test_build_retried_during_halt_retains_source_before_acknowledgement(self):
        self.check_halted_submission(retry=True)

    def test_build_accepted_with_busy_pinner_retains_source_before_acknowledgement(self):
        self.check_busy_pinner_submission(retry=False)

    def test_build_retried_with_busy_pinner_retains_source_before_acknowledgement(self):
        self.check_busy_pinner_submission(retry=True)

    def check_busy_pinner_submission(self, *, retry):
        occupied = self.standalone(self.commit("# occupied pinner\n"))
        self.revision = self.commit("# queued pin\n")
        original = self.standalone() if retry else None
        if original:
            self.cmd("cancel-build", request=original["request"])
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        entered = threading.Event()
        release = threading.Event()
        completed = threading.Event()
        results = []
        errors = []
        pin = self.service.builder.pin

        def block(control, attempt):
            if attempt["build"] == occupied["build"]:
                entered.set()
                release.wait(15)
                control.check()
            return pin(control, attempt)

        def submit():
            try:
                results.append(self.cmd("retry-build", request=original["request"]) if retry else self.standalone())
            except Exception as error:
                errors.append(error)
            finally:
                completed.set()

        with patch.object(self.service.builder, "pin", block):
            self.service.start()
            self.assertTrue(entered.wait(5))
            worker = threading.Thread(target=submit)
            worker.start()
            try:
                self.wait(lambda: self.store.rows("""SELECT 1 FROM build_requests r JOIN builds b ON b.id=r.build
                    WHERE b.revision=? AND r.status='pending'""", self.revision))
                self.assertFalse(completed.is_set())
                self.cmd("cancel-build", request=occupied["request"])
            finally:
                release.set()
                worker.join(15)
            self.assertFalse(worker.is_alive())
            self.assertFalse(errors, errors)
            request = results[0]
            attempt = self.store.one("SELECT * FROM build_attempts WHERE build=? AND finished IS NULL", request["build"])
            ref = f"refs/zavod/builds/{self.service.instance}/{attempt['token']}"
            self.assertEqual(self.prune_tip(), ref)
            (self.pool / "owner").unlink()
            self.pool.rmdir()
            with self.service.changed:
                self.service.notify()
            self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", request["request"])["status"] == "done")
            self.assertEqual((self.cache.path(self.store.one("SELECT artifact FROM build_requests WHERE id=?",
                                                          request["request"])["artifact"]) / "revision").read_text().strip(),
                             self.revision)

    def check_halted_submission(self, *, retry):
        original = self.standalone() if retry else None
        if original:
            self.cmd("cancel-build", request=original["request"])
        self.cmd("halt")
        with patch.object(build_transport, "remote") as remote:
            self.service.start()
            request = self.cmd("retry-build", request=original["request"]) if retry else self.standalone()
            ref = f"refs/zavod/builds/{self.service.instance}/{self.attempt()['token']}"
            self.assertEqual(self.prune_tip(), ref)
            self.assertFalse(self.store.rows("SELECT 1 FROM build_attempts WHERE host IS NOT NULL"))
            self.close()
            remote.assert_not_called()
        self.open()
        self.service.start()
        self.assertTrue(self.cmd("config")["halted"])
        self.assertEqual(self.git("rev-parse", ref), request["revision"])
        self.cmd("resume")
        self.finished()
        result = self.store.one("SELECT status,artifact FROM build_requests WHERE id=?", request["request"])
        self.assertEqual(result["status"], "done")
        self.assertEqual((self.cache.path(result["artifact"]) / "revision").read_text().strip(), self.revision)
        self.assertEqual(self.git("for-each-ref", ref), "")

    def test_interrupted_controller_unpin_rechecks_ownership_after_restart(self):
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        request = self.standalone()
        unpin = self.service.builder.unpin
        entered = threading.Event()

        def interrupted(control, attempt):
            entered.set()
            with self.service.changed:
                self.service.changed.wait_for(lambda: self.service.closing, timeout=5)
            unpin(control, attempt)

        with patch.object(self.service.builder, "unpin", interrupted):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='waiting'"))
            ref = f"refs/zavod/builds/{self.service.instance}/{self.attempt()['token']}"
            self.cmd("cancel-build", request=request["request"])
            self.assertTrue(entered.wait(5))
            self.close()
        subprocess.run(["git", "update-ref", ref, "HEAD^", self.revision], cwd=self.repo, check=True)
        self.open()
        self.service.start()
        self.finished("cancelled")
        self.assertEqual(subprocess.check_output(["git", "rev-parse", ref], cwd=self.repo),
                         subprocess.check_output(["git", "rev-parse", "HEAD^"], cwd=self.repo))

    def test_controller_unpin_recovers_killed_loose_deletion(self):
        self.check_killed_deletion(packed=False)

    def test_controller_unpin_recovers_killed_packed_deletion(self):
        self.check_killed_deletion(packed=True)

    def check_killed_deletion(self, *, packed):
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        request = self.standalone()
        self.service.start()
        self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='waiting'"))
        attempt = self.service.builder.restore(self.attempt())
        self.close()
        self.open()
        self.cmd("cancel-build", request=request["request"])
        self.close()
        ref = f"refs/zavod/builds/{attempt['instance']}/{attempt['token']}"
        common = self.repo / ".git"
        if packed:
            self.git("pack-refs", "--all")
        lock = common / (ref + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        foreign = lock.with_name("another.lock")
        foreign.write_text("operator")
        shared = common / "packed-refs.lock"
        stage = common / "zavod-publication" / f"unpin-{attempt['instance']}"
        control = Control()
        checkout = build_transport.source_checkout(control, attempt)
        run = build_transport.run

        def interrupt_writer(control, args, timeout, **options):
            if options.get("kind") != "git":
                return run(control, args, timeout, **options)
            # Prepare the actual deletion interactively so SIGKILL lands
            # after both files-backend locks are held, before commit.
            self.assertEqual(args[-3:], ["-d", ref, self.revision])
            with subprocess.Popen([*args[:-3], "--stdin"], env=options["env"], text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=options["pass_fds"]) as writer:
                try:
                    writer.stdin.write(f"start\ndelete {ref} {self.revision}\nprepare\n")
                    writer.stdin.flush()
                    self.assertEqual(writer.stdout.readline(), "start: ok\n")
                    self.assertEqual(writer.stdout.readline(), "prepare: ok\n")
                    self.assertTrue(shared.samefile(stage / "HEAD"))
                    self.assertTrue((stage / "packed-refs.lock").exists())
                    with patch.object(repositories, "sleep", side_effect=Interrupted), self.assertRaises(Interrupted):
                        build_transport.update_pin(control, attempt, checkout, release=True)
                    self.assertTrue(lock.exists())
                finally:
                    writer.kill()
            raise Interrupted()

        # Simulate loss of the server too, so no finally-block cleanup runs.
        with (patch.object(build_transport, "run", interrupt_writer),
              patch.object(build_transport, "clear_pin_deletion"), self.assertRaises(Interrupted)):
            build_transport.update_pin(control, attempt, checkout, release=True)
        self.assertTrue(lock.exists())
        self.assertTrue(shared.exists())
        self.assertEqual(self.git("rev-parse", ref), self.revision)
        self.open()
        self.service.start()
        self.finished("cancelled")
        self.assertFalse(lock.exists())
        self.assertFalse(shared.exists())
        self.assertFalse(stage.exists())
        self.assertEqual(self.git("for-each-ref", ref), "")
        self.assertEqual(self.git("rev-parse", "main"), self.revision)
        self.assertEqual(foreign.read_text(), "operator")

    def test_controller_unpin_preserves_competing_packed_writer(self):
        attempt = dict(repository=str(self.repo), revision=self.revision, instance=self.service.instance, token="a" * 32)
        ref = f"refs/zavod/builds/{attempt['instance']}/{attempt['token']}"
        control = Control()
        checkout = build_transport.source_checkout(control, attempt)
        build_transport.update_pin(control, attempt, checkout, release=False)
        self.git("pack-refs", "--all")
        shared = self.repo / ".git/packed-refs.lock"
        shared.write_text("operator")
        with self.assertRaises(FileExistsError):
            build_transport.update_pin(control, attempt, checkout, release=True)
        self.assertEqual(shared.read_text(), "operator")
        self.assertEqual(self.git("rev-parse", ref), self.revision)
        shared.unlink()
        run = build_transport.run

        def replace_before_publication(*args, **options):
            output = run(*args, **options)
            if options.get("kind") == "git":
                # An operator clears the lock and repacks a replacement ref
                # after Git finishes writing Builder's private snapshot.
                shared.unlink()
                self.git("update-ref", ref, "HEAD^", self.revision)
                self.git("pack-refs", "--all")
                shared.write_text("replacement")
            return output

        with patch.object(build_transport, "run", replace_before_publication), self.assertRaises(Invalid):
            build_transport.update_pin(control, attempt, checkout, release=True)
        self.assertEqual(shared.read_text(), "replacement")
        shared.unlink()
        build_transport.update_pin(control, attempt, checkout, release=True)
        self.assertEqual(self.git("rev-parse", ref), self.git("rev-parse", "HEAD^"))

    def test_controller_reftable_recovers_killed_pin_and_unpin(self):
        repository = self.root / "tables"
        if self.git("rev-parse", "--show-ref-format") == "--show-ref-format":
            self.skipTest("Git lacks reftable support")
        self.git("clone", "-q", "--ref-format=reftable", str(self.repo), str(repository))
        attempt = dict(repository=str(repository), revision=self.revision, instance=self.service.instance,
                       token="e" * 32)
        ref = f"refs/zavod/builds/{attempt['instance']}/{attempt['token']}"
        control = Control()
        checkout = build_transport.source_checkout(control, attempt)
        common = repository / ".git"
        stage = common / "zavod-publication" / f"reftable-{attempt['instance']}"
        shared = common / "reftable/tables.list.lock"
        run = build_transport.run

        def interrupt_writer(control, args, timeout, **options):
            if options.get("kind") != "git":
                return run(control, args, timeout, **options)
            operation = "delete" if release else "create"
            with subprocess.Popen([*args[:-3], "--stdin"], env=options["env"], text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=options["pass_fds"]) as writer:
                try:
                    writer.stdin.write(f"start\n{operation} {ref} {self.revision}\nprepare\n")
                    writer.stdin.flush()
                    self.assertEqual(writer.stdout.readline(), "start: ok\n")
                    self.assertEqual(writer.stdout.readline(), "prepare: ok\n")
                    self.assertTrue(shared.samefile(stage / "HEAD"))
                    self.assertTrue((stage / "reftable/tables.list.lock").exists())
                finally:
                    writer.kill()
            raise Interrupted()

        for release in (False, True):
            with (patch.object(build_transport, "run", interrupt_writer),
                  patch.object(build_transport, "clear_table_update"), self.assertRaises(Interrupted)):
                build_transport.update_pin(control, attempt, checkout, release=release)
            self.assertTrue(shared.exists())
            build_transport.update_pin(control, attempt, checkout, release=release)
            self.assertFalse(shared.exists())
            self.assertFalse(stage.exists())
            self.assertEqual(self.git("-C", str(repository), "for-each-ref", "--format=%(objectname)", ref),
                             "" if release else self.revision)
            self.git("-C", str(repository), "update-ref", "refs/heads/another", "HEAD^")
        self.git("-C", str(repository), "fsck", "--full")

        def replace_before_publication(*args, **options):
            result = run(*args, **options)
            if options.get("kind") == "git":
                shared.unlink()
                self.git("-C", str(repository), "update-ref", ref, "HEAD^")
                shared.write_text("operator")
            return result

        with patch.object(build_transport, "run", replace_before_publication), self.assertRaises(Invalid):
            build_transport.update_pin(control, attempt, checkout, release=False)
        self.assertEqual(shared.read_text(), "operator")
        self.assertEqual(self.git("-C", str(repository), "rev-parse", ref), self.git("rev-parse", "HEAD^"))

    def test_halted_restart_releases_unpublished_reftable_lock(self):
        self.check_suspended_pin(unregister=False)

    def test_unregistered_restart_releases_reftable_lock_and_retains_published_pin(self):
        self.check_suspended_pin(unregister=True)

    def check_suspended_pin(self, *, unregister):
        if self.git("rev-parse", "--show-ref-format") == "--show-ref-format":
            self.skipTest("Git lacks reftable support")
        repository = self.root / "tables"
        self.git("clone", "-q", "--ref-format=reftable", str(self.repo), str(repository))
        job = self.request(self.task(str(repository), self.revision))
        stage = repository / ".git/zavod-publication" / f"reftable-{self.service.instance}"
        shared = repository / ".git/reftable/tables.list.lock"
        entered = threading.Event()
        run = build_transport.run

        def stop_writer():
            entered.set()
            with self.service.changed:
                self.service.changed.wait_for(lambda: self.service.closing, timeout=10)
            raise Interrupted()

        def before_publication(control, args, timeout, **options):
            if not unregister and options.get("kind") == "git":
                stop_writer()
            return run(control, args, timeout, **options)

        def after_publication(tables, directory):
            if unregister and shared.exists():
                stop_writer()

        # Lose the controller without executing the writer's finally cleanup.
        with (patch.object(build_transport, "run", before_publication),
              patch.object(build_transport, "clear_table_update", after_publication)):
            self.service.start()
            self.assertTrue(entered.wait(5))
            self.assertTrue(shared.samefile(stage / "HEAD"))
            if unregister:
                self.cmd("remove-repo", repo=str(repository))
            else:
                self.cmd("halt")
            ref = f"refs/zavod/builds/{self.service.instance}/{self.attempt()['token']}"
            self.close()
        self.assertTrue(shared.exists())
        self.open()
        self.service.start()
        self.finished("cancelled")
        self.assertFalse(shared.exists())
        self.assertFalse(stage.exists())
        self.assertEqual(self.store.job(job)["status"], "queued")
        self.assertEqual(self.store.one("SELECT status FROM build_requests WHERE job=?", job)["status"], "pending")
        self.assertEqual(self.git("-C", str(repository), "for-each-ref", "--format=%(objectname)", ref),
                         self.revision if unregister else "")
        self.git("-C", str(repository), "update-ref", "refs/heads/another", "HEAD^")
        self.git("-C", str(repository), "fsck", "--full")

    def test_controller_only_commit_shared_cancelled_and_reused(self):
        job = self.request(self.task_id)
        second = self.request(self.task_id)
        other = self.standalone()
        self.commit("exit 1\n")
        (self.repo / "dirty").touch()
        started = threading.Event()
        release = threading.Event()
        push = build_transport.push

        def pause(control, attempt):
            started.set()
            release.wait(10)
            push(control, attempt)

        with patch.object(build_transport, "push", pause):
            # Fill the sole Codex slot. This service also has no local build slots.
            self.service.active[9999] = ({"stage": "help", "task": None}, Control())
            self.service.start()
            try:
                self.assertTrue(started.wait(5), self.cmd("builds"))
                self.assertFalse(self.store.rows("SELECT * FROM reservations"))
                request = self.store.one("SELECT id FROM build_requests WHERE job=?", second)
                self.cmd("cancel-build", request=request["id"])
                self.assertEqual(self.store.job(second)["outcome"], "inconclusive")
                self.assertEqual(self.cmd("jobs")[0]["build"], other["build"])
                release.set()
                self.finished()
                self.assertEqual(self.store.job(job)["status"], "queued")
                self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            finally:
                release.set()
                with self.service.changed:
                    del self.service.active[9999]
                    self.service.notify()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.store.job(job)["outcome"], "pass", self.store.chat(self.task_id))
        self.assertEqual(self.store.job(job)["assignment"]["revision"], self.revision)
        self.assertEqual(self.store.job(job)["assignment"]["digest"], hashlib.sha256(b"pinned binary").hexdigest())
        self.assertEqual(len(self.calls.read_text().splitlines()), 4)
        hit = self.standalone()
        self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", hit["request"])["status"] == "done")
        self.assertIn("cache hit", self.attempt()["log"])
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")
        self.assertFalse(self.pool.exists())
        self.assertFalse(list(self.remote.glob("*/attempt-*")))
        git = next(self.remote.glob("*/git-*"))
        self.assertFalse(subprocess.check_output(["git", "for-each-ref", "refs/zavod/"], cwd=git))

    def shallow_child(self):
        origin = self.repo.rename(self.root / "origin")
        subprocess.run(["git", "clone", "-q", "--no-local", "--depth=1", origin, self.repo], check=True)
        self.git("remote", "remove", "origin")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
        boundary = self.revision
        self.revision = self.commit("# unpublished child\n")
        return boundary

    def test_shallow_controller_builds_unpublished_child_after_head_advances(self):
        boundary = self.shallow_child()
        job = self.request(self.task_id)
        self.commit("exit 1\n")
        (self.repo / "dirty").touch()
        self.service.start()
        self.wait(lambda: self.store.job(job)["status"] == "done" or
                  self.store.rows("SELECT 1 FROM build_attempts WHERE failures>0"))
        self.assertEqual(self.attempt()["failures"], 0, self.attempt())
        self.finished()
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertEqual(self.store.job(job)["assignment"]["revision"], self.revision)
        cache = next(self.remote.glob("*/git-*"))
        self.assertEqual((cache / ".git/shallow").read_text().strip(), boundary)
        self.assertEqual(self.git("-C", str(cache), "rev-parse", "refs/heads/cached"), self.revision)
        self.assertEqual(self.git("-C", str(cache), "for-each-ref", "refs/zavod"), "")

    def test_compile_error_is_terminal_and_inconclusive(self):
        self.commit("echo actionable >&2\nexit 9\n")
        job = self.request(self.task_id)
        self.service.start()
        self.finished("compilation")
        self.assertIn("actionable", self.attempt()["log"])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.attempt()["failures"], 0)

    def test_failed_result_writes_do_not_retry_compilation(self):
        self.check_result_failure(lose_reply=False)

    def test_transient_result_error_and_lost_reply_recover_compilation_failure(self):
        self.check_result_failure(lose_reply=True)

    def test_halt_preserves_lost_compilation_result_across_restart(self):
        self.check_suspended_failure(halt=True)

    def test_prorab_permission_pause_preserves_lost_compilation_result(self):
        self.check_suspended_failure(halt=False)

    def check_suspended_failure(self, *, halt):
        self.revision = self.commit("echo actionable >&2\nexit 9\n")
        job = self.request(self.task_id) if halt else self.prorab_experiment()
        clock = [time()]
        remote = build_transport.remote
        recovered = []

        def lose_reply(control, attempt, operation):
            answer = remote(control, attempt, operation)
            if operation == "compile":
                raise OSError("Lost compilation response")
            if operation == "suspend":
                recovered.append(answer["status"])
                if len(recovered) == 1:
                    raise OSError("Lost suspension response")
            return answer

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(prorab, "due_plans", return_value=[]),
              patch.object(build_transport, "remote", lose_reply)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            first = self.attempt()["id"]
            if halt:
                self.cmd("halt")
            else:
                self.cmd("prorab", repo=str(self.repo), action="config", settings=dict(cluster_experiments=False))
            self.wait(lambda: self.attempt()["cleanup_error"])
            self.assertTrue(list(self.remote.glob("*/attempt-*/result")))
            if halt:
                self.close()
                self.open()
                self.service.start()
            with self.service.changed:
                clock[0] += 10
                self.service.notify()
            self.finished("compilation")
            self.assertEqual(self.store.job(job)["status"], "queued")
            self.assertFalse(list(self.remote.glob("*/attempt-*")))
            if halt:
                self.cmd("resume")
            else:
                self.cmd("prorab", repo=str(self.repo), action="config", settings=dict(cluster_experiments=True))
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertEqual(self.attempt()["id"], first)
        self.assertEqual(self.attempt()["exit_code"], 42)
        self.assertIn("actionable", self.attempt()["log"])
        self.assertEqual(recovered, ["compilation", "compilation"])
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")
        self.assertFalse(self.calls.exists())

    def check_result_failure(self, *, lose_reply):
        revision = self.commit("echo actionable >&2\nexit 9\n")
        job = self.request(self.task_id)
        paths = ("/result.tmp",) if lose_reply else ("/result.tmp", "/result.retry")
        fault = f"""
import sys

def fail_record(event, args):
    if event == "open" and str(args[0]).endswith({paths!r}):
        Path({str(self.root / "fault")!r}).touch()
        raise OSError(errno.EIO, "Result write failed")

sys.addaudithook(fail_record)
"""
        clock = [time()]
        remote = build_transport.remote
        recovered = []

        def record(control, attempt, operation):
            answer = remote(control, attempt, operation)
            if operation == "compile":
                if lose_reply:
                    raise OSError("Lost compilation response")
                recovered.append(remote(control, attempt, "status")["status"])
            return answer

        with (patch.object(ssh_hosts, "REMOTE_MACHINE", ssh_hosts.REMOTE_MACHINE + fault),
              patch.object(build_transport, "remote", record),
              patch.object(builder, "time", side_effect=lambda: clock[0])):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE finished IS NOT NULL OR failures>0"))
            self.assertEqual(self.attempt()["failures"], int(lose_reply), self.attempt())
            if lose_reply:
                with self.service.changed:
                    clock[0] += 5
                    self.service.notify()
            self.finished("compilation")
        self.assertEqual(recovered, [] if lose_reply else ["compilation"])
        self.assertTrue((self.root / "fault").exists())
        self.assertEqual(self.attempt()["exit_code"], 42)
        self.assertIn("actionable", self.attempt()["log"])
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertEqual(self.store.job(job)["revision"], revision)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.pool.exists())

    def test_unavailable_revision_cannot_choose_remote_git_format(self):
        wrong_width = "f" * (64 if len(self.revision) == 40 else 40)
        invalid = [self.standalone(revision) for revision in (wrong_width, "0" * len(self.revision))]
        with patch.object(build_transport, "remote") as remote:
            self.service.start()
            self.wait(lambda: all(self.store.one("SELECT status FROM build_requests WHERE id=?",
                                                 row["request"])["status"] == "failed" for row in invalid))
            remote.assert_not_called()
        self.assertEqual([row["outcome"] for row in self.store.rows("SELECT outcome FROM build_attempts")],
                         ["integrity", "integrity"])

        # A cache left by an older controller in the wrong format must not
        # interfere with a valid commit or be overwritten by the new build.
        legacy = self.remote / ("zavod-" + self.service.instance) / (
            "git-" + hashlib.sha256(str(self.repo).encode()).hexdigest())
        legacy.parent.mkdir(mode=0o700)
        legacy.mkdir(mode=0o700)
        incompatible = "sha256" if len(self.revision) == 40 else "sha1"
        subprocess.run(["git", "init", "-q", "--object-format=" + incompatible], cwd=legacy, check=True)
        (legacy / ".git").chmod(0o700)
        valid = self.standalone()
        self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", valid["request"])["status"] == "done")
        self.finished()
        self.assertEqual(subprocess.check_output(["git", "rev-parse", "--show-object-format"],
                                                 cwd=legacy, text=True).strip(), incompatible)

    def test_git_verification_launch_failure_retries_before_pinning(self):
        self.check_git_verification_retry(before_transfer=False)

    def test_git_verification_launch_failure_retries_before_transfer(self):
        self.check_git_verification_retry(before_transfer=True)

    def check_git_verification_retry(self, *, before_transfer):
        job = self.request(self.task_id)
        self.commit("exit 1\n")
        clock = [time()]
        popen = subprocess.Popen
        verifications = []

        def launch(args, *positional, **options):
            if args[-1] == self.revision + "^{commit}":
                verifications.append(args)
                if not before_transfer and len(verifications) == 1:
                    raise OSError(errno.EAGAIN, "Cannot start verification")
                if before_transfer and len(verifications) == 2:
                    # The guard starts, but its Git child cannot be launched.
                    git = args.index("git")
                    args = [*args[:git], str(self.root / "missing-git"), *args[git + 1:]]
            return popen(args, *positional, **options)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(subprocess, "Popen", launch)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying' OR finished IS NOT NULL"))
            attempt = self.attempt()
            self.assertEqual((attempt["phase"], attempt["failures"], attempt["retry"]),
                             ("retrying", 1, clock[0] + 5), attempt)
            self.assertEqual(bool(attempt["host"]), before_transfer)
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.finished()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.attempt()["id"], attempt["id"])
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertEqual(self.store.job(job)["assignment"]["revision"], self.revision)
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")

    def stage_manual(self):
        self.bundle.mkdir()
        (self.bundle / "revision").write_text(self.revision)
        (self.bundle / "ydbd").write_bytes(b"pinned binary")
        digest = hashlib.sha256(b"pinned binary").hexdigest()
        (self.bundle / "sha256").write_text(digest)
        return digest

    def test_late_experiment_resolves_manual_bundle_after_standalone_failure(self):
        self.late_experiment(self.stage_manual())

    def test_late_experiment_without_manual_bundle_shares_compile_failure(self):
        self.late_experiment(None)

    def test_late_manual_lookup_error_does_not_inherit_standalone_failure(self):
        digest = self.stage_manual()
        clock = [time()]
        lstat = Path.lstat
        failed = []

        def unavailable(path):
            if path == self.bundle and not failed:
                failed.append(path)
                raise OSError(errno.EIO, "Inspection failed")
            return lstat(path)

        with (patch.object(Path, "lstat", unavailable),
              patch.object(builder, "time", side_effect=lambda: clock[0])):
            self.late_experiment(digest, clock)
        self.assertEqual(failed, [self.bundle])

    def test_new_request_does_not_inherit_earlier_missing_bundle_observation(self):
        self.standalone()
        jobs = []
        exists = builder.build_cache.present

        def compile_failure(control, attempt):
            jobs.append(self.request(self.task_id))
            raise builder.Failure("compilation", "YA failed")

        def stage_after_observation(path):
            result = exists(path)
            if path == self.bundle and not result and len(jobs) == 1:
                self.stage_manual()
                jobs.append(self.request(self.task_id))
            return result

        with (patch.object(self.service.builder, "build", compile_failure),
              patch.object(builder.build_cache, "present", stage_after_observation)):
            self.service.start()
            self.wait(lambda: len(jobs) == 2 and all(self.store.job(job)["status"] == "done" for job in jobs))
        self.assertEqual([self.store.job(job)["outcome"] for job in jobs], ["inconclusive", "pass"])

    def late_experiment(self, manual_digest, clock=None):
        standalone = self.standalone()
        entered = threading.Event()
        release = threading.Event()
        remote = build_transport.remote

        def fail_compile(control, attempt, operation):
            if operation == "compile":
                entered.set()
                release.wait(10)
                return dict(status="compilation", log="YA failed", exit_code=42)
            return remote(control, attempt, operation)

        with patch.object(build_transport, "remote", fail_compile):
            self.service.start()
            try:
                self.assertTrue(entered.wait(5))
                job = self.request(self.task_id)
                self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            finally:
                release.set()
            if clock:
                self.advance_manual_retry(job, clock, 1, 5)
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.wait(lambda: not self.store.rows("SELECT 1 FROM build_attempts WHERE cleanup=1"))
        failed = self.store.one("""SELECT t.outcome FROM build_requests r JOIN build_attempts t ON t.id=r.attempt
                                   WHERE r.id=? AND r.status='failed'""", standalone["request"])
        self.assertEqual(failed["outcome"], "compilation")
        if manual_digest:
            self.assertEqual(self.store.job(job)["outcome"], "pass")
            self.assertEqual(self.store.job(job)["assignment"]["digest"], manual_digest)
        else:
            self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
            self.assertEqual(len(self.store.rows("SELECT * FROM build_attempts")), 1)
            self.assertFalse(self.calls.exists())

    def test_invalid_workspace_releases_slot_for_correction_and_retry(self):
        obstacle = self.root / "file"
        obstacle.write_text("operator data")
        self.configure_workspace(obstacle / "builder")
        request = self.standalone()
        job = self.request(self.task_id)
        self.service.start()
        self.finished("configuration")
        self.assertEqual(self.attempt()["failures"], 0)
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.pool.exists())
        self.assertEqual(obstacle.read_text(), "operator data")

        self.configure_workspace(self.remote)
        retry = self.cmd("retry-build", request=request["request"])
        self.wait(lambda: self.store.rows("SELECT 1 FROM build_requests WHERE id=? AND status='done'", retry["request"]))
        self.finished()
        self.assertFalse(self.calls.exists())

    def test_restart_after_host_selection_retries_unsent_prepare(self):
        obstacle = self.root / "file"
        obstacle.touch()
        self.configure_workspace(obstacle / "builder")
        self.standalone()
        selected = threading.Event()
        acquire = self.service.builder.acquire

        def pause(control, attempt):
            acquired = acquire(control, attempt)
            if acquired:
                selected.set()
                with self.service.changed:
                    self.service.changed.wait_for(lambda: self.service.closing, timeout=10)
            return acquired

        with patch.object(self.service.builder, "acquire", pause), patch.object(build_transport, "remote") as remote:
            self.service.start()
            self.assertTrue(selected.wait(5))
            before = self.attempt()
            self.assertEqual(before["cleanup"], 1)
            self.close()
            remote.assert_not_called()
        self.open()
        self.assertIsNone(self.attempt()["connection"])
        self.assertEqual(self.attempt()["cleanup"], 0)
        with patch.object(build_transport, "remote", wraps=build_transport.remote) as remote:
            self.service.start()
            self.finished("configuration")
            self.assertEqual([call.args[2] for call in remote.call_args_list], ["prepare"])
        self.assertEqual(self.attempt()["id"], before["id"])
        self.configure_workspace(self.remote)

    def test_halt_after_host_selection_releases_unsent_slot(self):
        obstacle = self.root / "file"
        obstacle.touch()
        self.configure_workspace(obstacle / "builder")
        self.standalone()
        acquire = self.service.builder.acquire

        def halt(control, attempt):
            acquired = acquire(control, attempt)
            if acquired:
                self.cmd("halt")
            return acquired

        with patch.object(self.service.builder, "acquire", halt), patch.object(build_transport, "remote") as remote:
            self.service.start()
            self.finished("cancelled")
            remote.assert_not_called()
        self.configure_workspace(self.remote)
        self.cmd("resume")
        self.wait(lambda: self.store.rows("SELECT 1 FROM build_requests WHERE status='done'"))
        self.finished()

    def test_invalid_workspace_after_lost_prepare_retains_slot_until_cleanup(self):
        workspace = self.remote / "builder"
        workspace.mkdir(mode=0o700)
        self.configure_workspace(workspace)
        self.standalone()
        clock = [time()]
        saved = self.root / "saved"
        remote = build_transport.remote

        def lose_reply(control, attempt, operation):
            answer = remote(control, attempt, operation)
            if operation == "prepare" and answer["status"] == "prepared":
                self.remote.rename(saved)
                self.remote.touch()
                raise OSError("Lost prepare response")
            return answer

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", lose_reply)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE failures=1"))
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.wait(lambda: self.attempt()["cleanup_error"])
            self.assertEqual(self.attempt()["cleanup"], 1)
            self.assertTrue(self.pool.exists())
            with self.assertRaises(Invalid):
                self.configure_workspace(saved)
            self.remote.unlink()
            saved.rename(self.remote)
            with self.service.changed:
                clock[0] += 10
                self.service.notify()
            self.finished("configuration")
        self.assertFalse(self.pool.exists())

    def test_unclaimed_slot_release_and_restart_reacquire_tracked_connection(self):
        self.standalone()
        clock = time()
        claims = []
        phase = self.service.builder.phase
        before_wait = []

        def observe(control, attempt, name, **values):
            if name == "waiting":
                with self.service.changed:
                    before_wait.append(self.attempt())
            phase(control, attempt, name, **values)

        def prepare(control, attempt, operation):
            with self.service.changed:
                claims.append((operation, attempt["host"]["claim"], self.attempt()["cleanup"]))
            return dict(status="busy" if len(claims) == 1 else "space", log="unclaimed", unclaimed=True)

        with (patch.object(builder, "time", return_value=clock), patch.object(build_transport, "remote", prepare),
              patch.object(self.service.builder, "phase", observe)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='waiting'"))
            self.assertEqual(before_wait[0]["cleanup"], 1)
            self.assertIsNone(self.attempt()["connection"])
            self.assertIsNone(self.attempt()["host"])
            self.assertEqual(self.attempt()["cleanup"], 0)
            # Also recover a snapshot left by the former two-transaction release.
            with self.service.changed, self.store.db:
                self.store.db.execute("UPDATE build_attempts SET host=1,connection=?", (before_wait[0]["connection"],))
            self.close()
        self.open()
        with patch.object(builder, "time", return_value=clock + 10), patch.object(build_transport, "remote", prepare):
            self.service.start()
            self.finished("space")
        self.assertEqual(claims, [("prepare", 1, 1), ("prepare", 2, 1)])

    def test_pool_interruption_before_publication_and_after_retirement(self):
        host = dict(self.service.builder.hosts(str(self.repo))[0], slot=0, claim=1)
        attempt = dict(host=host, instance=self.service.instance, token="a" * 32,
                       revision=self.revision, repository=str(self.repo))
        helper = build_transport.HELPER
        original = helper.read_text()

        def interrupt(operation, statement):
            self.assertEqual(original.count(statement), 1)
            helper.write_text(original.replace(statement, statement + "; os._exit(9)"))
            try:
                with self.assertRaises(OSError):
                    build_transport.remote(Control(), attempt, operation)
            finally:
                helper.write_text(original)

        interrupt("prepare", "staging.mkdir(mode=0o700)")
        self.assertFalse(self.pool.exists())
        self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "prepared")
        self.assertEqual((self.pool / "owner").read_text().strip(), "zavod-" + self.service.instance)
        interrupt("cleanup", "pool.rename(staging)")
        self.assertFalse(self.pool.exists())
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        self.assertEqual(build_transport.remote(Control(), attempt, "cleanup")["status"], "clean")
        self.assertFalse(list(self.root.glob(".*.pool")))
        self.assertEqual((self.pool / "owner").read_text(), "interactive")
        (self.pool / "owner").unlink()
        host["claim"] += 1
        self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "busy")
        self.pool.rmdir()
        self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "prepared")
        # A stale-lock collector can unlink owner but cannot rmdir over our slot.
        (self.pool / "owner").unlink()
        self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "prepared")
        (self.pool / "owner").unlink()
        self.assertEqual(build_transport.remote(Control(), attempt, "cleanup")["status"], "clean")
        self.assertFalse(self.pool.exists())

    def test_cleanup_retries_inspection_failures_before_releasing_capacity(self):
        clock = [time()]
        self.standalone()
        fault = """
from pathlib import Path
import sys
if sys.argv[1] == "cleanup":
    inspect = Path.lstat
    read = Path.read_text
    def inspect_work(path):
        if path == work and not (root / "checked").exists():
            (root / "checked").touch()
            raise OSError(errno.EIO, "Cannot inspect work")
        return inspect(path)
    def read_owner(path):
        if path == pool / "owner" and not (root / "read").exists():
            (root / "read").touch()
            raise OSError(errno.EIO, "Cannot read owner")
        return read(path)
    Path.lstat = inspect_work
    Path.read_text = read_owner
"""
        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(ssh_hosts, "REMOTE_MACHINE", ssh_hosts.REMOTE_MACHINE + fault),
              patch.object(build_transport, "push", side_effect=Invalid("Rejected source"))):
            self.service.start()
            for message, exists in (("Cannot inspect work", True), ("Cannot read owner", False)):
                self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE cleanup_error LIKE ?",
                                                  "%" + message + "%"))
                self.assertEqual(self.attempt()["cleanup"], 1)
                self.assertEqual(bool(list(self.remote.glob("*/attempt-*"))), exists)
                self.assertTrue(list(self.pool.glob("slot-*")))
                with self.assertRaises(Invalid):
                    self.configure_workspace(self.remote)
                with self.service.changed:
                    clock[0] += 10
                    self.service.notify()
            self.finished("integrity")
        self.assertFalse(self.pool.exists())
        self.configure_workspace(self.remote)

    def test_interrupted_git_init_is_private_and_does_not_block_cleanup(self):
        host = dict(self.service.builder.hosts(str(self.repo))[0], slot=0, claim=1)
        attempt = dict(host=host, instance=self.service.instance, token="a" * 32,
                       revision=self.revision, repository=str(self.repo))
        fake = self.root / "git"
        fake.write_text('#!/bin/sh\ntest "$1" = init && mkdir "$4/.git"\nexit 9\n')
        fake.chmod(0o700)
        try:
            self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "infrastructure")
        finally:
            fake.unlink()
        root = self.remote / ("zavod-" + self.service.instance)
        self.assertTrue(list(root.glob("attempt-*/git-init-*/.git")))
        self.assertFalse(list(root.glob("git-*")))
        self.assertTrue(self.pool.exists())
        # Simulate the same interruption from an older, in-place init.
        legacy = root / ("git-" + hashlib.sha256(str(self.repo).encode()).hexdigest())
        legacy.mkdir(mode=0o700)
        (legacy / ".git").mkdir(mode=0o700)
        self.assertEqual(build_transport.remote(Control(), attempt, "cleanup")["status"], "clean")
        self.assertFalse(self.pool.exists())
        self.assertFalse(list(root.glob("attempt-*")))
        host["claim"] += 1
        attempt["token"] = "b" * 32
        self.assertEqual(build_transport.remote(Control(), attempt, "prepare")["status"], "prepared")
        self.assertEqual(build_transport.remote(Control(), attempt, "cleanup")["status"], "clean")
        self.assertFalse(self.pool.exists())

    def test_retirement_needs_no_free_workspace_inodes(self):
        root = self.remote / ("zavod-" + self.service.instance)
        root.mkdir(mode=0o700)
        host = dict(self.service.builder.hosts(str(self.repo))[0], slot=0, claim=1, remote_token="a" * 32)
        attempt = dict(host=host, instance=self.service.instance, token="a" * 32,
                       revision=self.revision, repository=str(self.repo))
        helper = build_transport.HELPER
        original = helper.read_text()
        # Restrict only workspace allocations. The simulated interactive pool
        # lives on an independent filesystem and has plenty of free inodes.
        helper.write_text(f"""
import os
import sys

def limit_inodes(event, args):
    if event != "os.mkdir" and not (event == "open" and args[2] & os.O_CREAT):
        return
    workspace = Path({str(root)!r})
    path = Path(args[0])
    limit = 3 + int((workspace / "retired-0").exists())
    if workspace in path.parents and not path.exists() and len(list(workspace.rglob("*"))) >= limit:
        raise OSError(28, "No free inodes")

sys.addaudithook(limit_inodes)
""" + original)
        control = Control()
        try:
            answer = build_transport.remote(control, attempt, "prepare")
            self.assertEqual(answer["status"], "space")
            self.assertFalse(answer["unclaimed"])
            self.assertIn("No free inodes", answer["log"])
            self.assertTrue(self.pool.exists())
            self.assertEqual(len(list(root.rglob("*"))), 3)
            self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")
            self.assertFalse(self.pool.exists())
            self.assertFalse(list(root.glob("attempt-*")))
            self.assertEqual((root / "retired-0").read_text(), "1")
            self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "configuration")

            # Recover a workspace exhausted before preallocation was introduced.
            host.update(claim=2, remote_token="b" * 32)
            self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "space")
            (root / "retired-0.tmp").unlink()
            work = root / ("attempt-" + host["remote_token"])
            (work / "git-init-abandoned").mkdir(mode=0o700)
            self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")
            self.assertFalse(work.exists())
            self.assertFalse(self.pool.exists())
            self.assertEqual((root / "retired-0").read_text(), "2")
        finally:
            helper.write_text(original)
        host.update(claim=3, remote_token="c" * 32)
        self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "prepared")
        self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")

    def test_cancelled_recipe_frees_scratch_before_git_deletion_locks(self):
        marker = self.root / "ready"
        os.mkfifo(marker)
        revision = self.commit(f"""
touch "$TMPDIR/full"
ln -s "$YA_CACHE_DIR" "$TMPDIR/shared"
printf ready > "{marker}"
exec sleep 20
""")
        token = "a" * 32
        host = dict(self.service.builder.hosts(str(self.repo))[0], slot=0, claim=1, remote_token=token)
        attempt = dict(host=host, instance=self.service.instance, token=token,
                       revision=revision, repository=str(self.repo))
        control = Control()
        self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "prepared")
        build_transport.push(control, attempt)
        cache = next(self.remote.glob("*/git-*"))
        work = cache.parent / ("attempt-" + token)
        ref = "refs/zavod/" + token
        command = build_transport.command(attempt, "compile", recipe=build_transport.RECIPE.read_text())
        pipe = os.open(marker, os.O_RDWR | os.O_NONBLOCK)
        try:
            with subprocess.Popen(command, env=build_transport.environment(), stdout=subprocess.PIPE) as recipe:
                self.assertTrue(select.select([pipe], [], [], 10)[0])
                self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "running")
                recipe.communicate(timeout=10)
        finally:
            os.close(pipe)
        self.assertTrue(list(work.glob(".build-ydbd.*/tmp/full")))
        self.assertTrue(self.pool.exists())
        self.assertEqual(self.git("-C", str(cache), "rev-parse", ref), revision)

        # Model Git's ENOSPC until the killed recipe's temporary files are
        # gone. Interrupt the first subsequent deletion to exercise retry.
        fake = self.root / "git"
        fake.write_text(f"""#!/bin/sh
for file in "{work}"/.build-ydbd.*/tmp/full; do
    if test -e "$file"; then echo 'No space left on device' >&2; exit 1; fi
done
touch "{self.root}/deleting"
exit 9
""")
        fake.chmod(0o700)
        try:
            self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "infrastructure")
            self.assertTrue((self.root / "deleting").exists())
            self.assertTrue(self.pool.exists())
            self.assertTrue((work / "cancel").exists())
        finally:
            fake.unlink()
        self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")
        self.assertEqual(self.git("-C", str(cache), "for-each-ref", ref), "")
        self.assertEqual((cache.parent / "ya/count").read_text(), "built\n")
        self.assertFalse(work.exists())
        self.assertFalse(self.pool.exists())
        self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "configuration")

    def test_cleanup_waits_for_shared_receiver_then_reclaims_killed_quarantine(self):
        host = dict(self.service.builder.hosts(str(self.repo))[0], capacity=2, slot=0, claim=1,
                    remote_token="a" * 32)
        first = dict(host=host, instance=self.service.instance, token="a" * 32,
                     revision=self.revision, repository=str(self.repo))
        second = dict(first, host=dict(host, slot=1, claim=2, remote_token="b" * 32))
        control = Control()
        for attempt in (first, second):
            self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "prepared")
        git = next(self.remote.glob("*/git-*")) / ".git"
        objects = git / "objects"
        foreign = objects / "tmp_objdir-incoming-operator"
        foreign.mkdir(mode=0o700)
        marker = self.root / "ready"
        os.mkfifo(marker)
        hook = git / "hooks/pre-receive"
        hook.write_text(f'#!/bin/sh\nprintf %s "$GIT_QUARANTINE_PATH" > "{marker}"\nexec sleep 20\n')
        hook.chmod(0o700)
        errors = []

        def push():
            try:
                build_transport.push(Control(), first)
            except OSError as error:
                errors.append(error)

        pipe = os.open(marker, os.O_RDWR | os.O_NONBLOCK)
        receiver = threading.Thread(target=push)
        receiver.start()
        try:
            self.assertTrue(select.select([pipe], [], [], 10)[0])
            incoming = Path(os.fsdecode(os.read(pipe, 4096)))
            self.assertEqual(incoming.parent, objects)
            self.assertTrue(incoming.exists())
            self.assertEqual(build_transport.remote(control, second, "cleanup")["status"], "running")
            self.assertTrue(incoming.exists())
            self.assertEqual(build_transport.remote(control, first, "cleanup")["status"], "running")
        finally:
            os.close(pipe)
            receiver.join(25)
        self.assertFalse(receiver.is_alive())
        self.assertTrue(errors)
        self.assertTrue(incoming.exists())
        (incoming / "outside").symlink_to(foreign)
        for attempt in (first, second):
            self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")
        self.assertFalse(incoming.exists())
        self.assertTrue(foreign.exists())
        self.assertFalse(self.pool.exists())

    def test_git_writer_interruption_recovers_only_idle_builder_locks(self):
        token = "a" * 32
        host = dict(self.service.builder.hosts(str(self.repo))[0], slot=0, claim=1, remote_token=token)
        attempt = dict(host=host, instance=self.service.instance, token=token,
                       revision=self.revision, repository=str(self.repo))
        control = Control()
        self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "prepared")
        cache = next(self.remote.glob("*/git-*"))
        git = cache / ".git"
        ref = "refs/zavod/" + token
        lock = git / (ref + ".lock")
        lock.parent.mkdir(mode=0o700)
        lock.touch()
        other = lock.with_name("b" * 32 + ".lock")
        other.touch()
        shallow = git / "shallow.lock"
        shallow.touch()
        build_transport.push(control, attempt)
        self.assertFalse(shallow.exists())
        cached = git / "refs/heads/cached.lock"
        cached.touch()
        self.assertEqual(build_transport.remote(control, attempt, "compile")["status"], "built")
        self.assertFalse(cached.exists())
        subprocess.run(["git", "pack-refs", "--all"], cwd=cache, check=True)
        locks = [lock, git / "packed-refs.lock", git / "packed-refs.new", shallow, git / "shallow_a1b2c3"]
        for path in locks:
            path.touch()
        work = cache.parent / ("attempt-" + token)
        descriptor = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "running")
            self.assertTrue(all(path.exists() for path in locks))
        finally:
            os.close(descriptor)
        self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")
        self.assertFalse(any(path.exists() for path in locks))
        self.assertTrue(other.exists())
        self.assertFalse(subprocess.check_output(["git", "for-each-ref", ref], cwd=cache))
        self.assertFalse(work.exists())
        host.update(claim=2, remote_token="c" * 32)
        self.assertEqual(build_transport.remote(control, attempt, "prepare")["status"], "prepared")
        self.assertEqual(build_transport.remote(control, attempt, "cleanup")["status"], "clean")

    def test_foreign_stale_pool_waits_then_cancel(self):
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        os.utime(self.pool, (1, 1))
        row = self.standalone()
        self.service.start()
        self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='waiting'"))
        self.cmd("cancel-build", request=row["request"])
        self.finished("cancelled")
        self.assertFalse(subprocess.check_output(["git", "for-each-ref", "refs/zavod/builds"], cwd=self.repo))
        self.assertEqual((self.pool / "owner").read_text(), "interactive")
        self.assertFalse(list(self.remote.glob("*/attempt-*")))

    def test_partial_transfer_resumes_after_restart_and_late_result_is_fenced(self):
        self.check_partial_transfer()

    def test_controller_change_during_manual_verification_preserves_partial_transfer(self):
        self.check_partial_transfer(stale_lookup="invalid")

    def test_controller_change_during_manual_miss_preserves_partial_transfer(self):
        self.check_partial_transfer(stale_lookup="missing")

    def test_controller_change_during_manual_read_error_preserves_partial_transfer(self):
        self.check_partial_transfer(stale_lookup="error")

    def check_partial_transfer(self, stale_lookup=None):
        row = self.standalone()
        offsets = []
        fetch = build_transport.fetch
        now = time()

        def interrupted(control, attempt, stream, offset, size):
            offsets.append(offset)
            stream.write(b"pinned")
            raise OSError("Connection lost")

        with patch.object(builder, "time", return_value=now), patch.object(build_transport, "fetch", interrupted):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            self.assertEqual(self.attempt()["retry"], now + 5)
            self.assertEqual(self.cmd("builds")["cache"]["reserved"], 13)
            first = self.service.builder.restore(self.attempt())
            self.close()
        self.open()

        self.stage_manual()
        previous = self.root / "previous-controller"
        if stale_lookup:
            previous.mkdir()
            if stale_lookup == "invalid":
                (previous / "revisions" / self.revision).mkdir(parents=True)
            self.cmd("config", ydb_root=str(previous))
        job = self.request(self.task_id)
        inspect = builder.inspect_manual
        inspections = []

        def inspect_and_switch(control, revision, ydb_root):
            inspections.append(ydb_root)
            if ydb_root == str(previous):
                self.cmd("config", ydb_root=str(self.root))
                if stale_lookup == "error":
                    raise OSError(errno.EIO, "Cannot read old controller directory")
            return inspect(control, revision, ydb_root)

        def resume(control, attempt, stream, offset, size):
            offsets.append(offset)
            fetch(control, attempt, stream, offset, size)

        with (patch.object(builder, "time", return_value=now + 5), patch.object(build_transport, "fetch", resume),
              patch.object(builder, "inspect_manual", inspect_and_switch)):
            self.service.start()
            self.finished()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        if stale_lookup:
            self.assertEqual(inspections, [str(previous), str(self.root)])
            self.assertEqual(self.store.one("SELECT manual_root,manual_failures FROM build_requests WHERE job=?", job),
                             dict(manual_root=str(self.root), manual_failures=0))
        self.assertEqual(self.store.one("SELECT status,attempt,artifact FROM build_requests WHERE id=?", row["request"]),
                         dict(status="done", attempt=first["id"], artifact=first["token"]))
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertIsNone(self.store.job(job)["assignment"]["artifact"])
        self.assertEqual(offsets, [0, 6])
        self.assertEqual(self.attempt()["id"], first["id"])
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")
        with self.assertRaises(Interrupted):
            self.service.builder.ready(Control(), first, "0" * 64, first["token"])
        self.assertEqual(self.cmd("builds", build=row["build"])["builds"][0]["artifacts"][0]["digest"],
                         hashlib.sha256(b"pinned binary").hexdigest())

    def test_invalid_manual_bundle_does_not_discard_lost_compilation_result(self):
        self.revision = self.commit("exit 9\n")
        self.bundle = self.bundle.parent / self.revision
        row = self.standalone()
        remote = build_transport.remote
        clock = [time()]

        def lose_reply(control, attempt, operation):
            answer = remote(control, attempt, operation)
            if operation == "compile":
                raise OSError("Lost compilation response")
            return answer

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", lose_reply)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            first = self.attempt()["id"]
            self.stage_manual()
            (self.bundle / "sha256").write_text("0" * 64)
            job = self.request(self.task_id)
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.finished("compilation")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.store.one("SELECT status,attempt FROM build_requests WHERE id=?", row["request"]),
                         dict(status="failed", attempt=first))
        self.assertEqual(self.attempt()["id"], first)
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\n")

    def test_corrupt_download_is_not_deployed_and_explicit_retry_only_builds(self):
        job = self.request(self.task_id)

        def corrupt(control, attempt, stream, offset, size):
            stream.write(b"x" * size)

        with patch.object(build_transport, "fetch", corrupt):
            self.service.start()
            self.finished("integrity")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        request = self.store.one("SELECT id FROM build_requests WHERE job=?", job)
        retry = self.cmd("retry-build", request=request["id"])
        self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", retry["request"])["status"] == "done")
        self.finished()
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.store.job(job)["attempts"], 0)

    def test_restrictions_follow_alias_and_registration_revokes_trust(self):
        other = self.task("denied")
        self.cmd("add-build-host", name="Alias", hostname="alias",
                 repositories=[self.store.task(other)["repository"]])
        with self.service.changed:
            for host in (1, 2):
                self.service.notify_build_hosts(host, self.sample)
        self.standalone()
        with patch.object(build_transport, "remote") as remote:
            self.service.start()
            self.finished("configuration")
            remote.assert_not_called()
        version = self.cmd("builds")["permissions"][str(self.repo)]
        self.cmd("remove-repo", repo=str(self.repo))
        with self.service.changed, self.store.db:
            self.store.register(str(self.repo))
        with self.assertRaises(Invalid):
            self.cmd("trust-builds", repo=str(self.repo), enabled=True, version=version)
        with self.assertRaises(Invalid):
            self.standalone()

    def test_restart_replaces_corrupt_queued_pin_with_one_generation_budget(self):
        job = self.request(self.task_id, {**test_clusters.REQUEST, "labels": ["unavailable"]})
        self.service.start()
        self.finished()
        old = self.attempt()["token"]
        self.assertEqual(self.cache.usage()["pinned"], 13)
        self.close()
        (self.cache.path(old) / "ydbd").write_bytes(b"bad")
        self.open()
        self.cache = self.service.builder.cache
        self.cache.budget = 13
        self.assertEqual(self.cache.usage()["pinned"], 13)
        self.service.start()
        self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE job=?", job)["status"] != "pending")
        self.finished()
        self.assertEqual(self.store.one("SELECT state,reason FROM artifacts WHERE token=?", old),
                         dict(state="evicted", reason="integrity"))
        self.assertFalse(self.cache.path(old).exists())
        self.assertEqual(self.cache.usage()["pinned"], 13)
        self.assertEqual(self.store.one("SELECT artifact FROM build_requests WHERE job=?", job)["artifact"],
                         self.attempt()["token"])
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\nbuilt\n")

    def test_pinned_then_expired_idle_artifact_rebuilds(self):
        clock = [time()]
        self.cache.retention = 60
        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch("zavod.build_cache.time", side_effect=lambda: clock[0])):
            self.standalone()
            self.service.start()
            self.finished()
            published = clock[0]
            clock[0] += 5
            self.assertEqual(self.cmd("builds")["builds"][0]["artifacts"][0]["used"], published)
            job = self.request(self.task_id, {**test_clusters.REQUEST, "labels": ["unavailable"]})
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_requests WHERE status='ready'"))
            self.assertEqual(self.cmd("builds")["builds"][0]["artifacts"][0]["used"], clock[0])
            self.assertEqual(self.cmd("builds")["cache"]["pinned"], 13)
            clock[0] += 59
            self.cache.maintain()
            self.assertEqual(self.cmd("builds")["cache"]["bytes"], 13)
            clock[0] += 1
            self.cache.maintain()
            self.assertEqual(self.cmd("builds")["cache"]["bytes"], 13)
            self.cmd("cancel-build", request=self.store.one("SELECT id FROM build_requests WHERE job=?", job)["id"])
            with self.service.changed:
                self.service.builder.due = clock[0]
                self.service.notify()
            self.wait(lambda: self.cache.usage()["bytes"] == 0)
            self.assertEqual(self.cmd("builds")["builds"][0]["artifacts"][0]["reason"], "expired")
            new = self.standalone()
            self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", new["request"])["status"] == "done")
            self.finished()
            self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\nbuilt\n")

    def test_deletion_leaves_other_consumers_and_reader_protected(self):
        self.standalone()
        self.service.start()
        self.finished()
        with self.service.changed:
            first = self.request(self.task_id)
            second = self.task(str(self.repo), self.revision)
            self.request(second)
            self.cmd("delete", task=self.task_id)
            self.assertEqual(self.store.one("SELECT status FROM build_requests WHERE job=?", first)["status"], "cancelled")
            self.assertEqual(self.cache.usage()["pinned"], 13)
            self.cmd("delete", task=second)
            self.assertEqual(self.cache.usage()["pinned"], 0)

    def test_space_pressure_lru_and_interrupted_cleanup_refuse_unowned_paths(self):
        self.cache.budget = 26
        self.cache.root.mkdir(mode=0o700)
        for index in range(1, 3):
            token = f"{index:032x}"
            with self.store.db:
                row = self.standalone(str(index) * 40)
                self.store.db.execute("UPDATE build_requests SET status='done' WHERE id=?", (row["request"],))
                self.store.db.execute("""INSERT INTO artifacts(token,build,attempt,state,size,digest,published,used)
                    VALUES(?,?,?,'ready',13,'digest',?,?)""", (token, row["build"], index, time(), time() - index))
            directory = self.cache.path(token)
            directory.mkdir(mode=0o700)
            (directory / "ydbd").write_bytes(b"pinned binary")
        newer = f"{1:032x}"
        older = f"{2:032x}"
        incoming = dict(token="a" * 32, id=3, build=row["build"])
        self.cache.reserve(incoming, 13, "digest", lambda: None)
        self.assertFalse(self.cache.path(older).exists())
        self.assertEqual(self.store.one("SELECT reason FROM artifacts WHERE token=?", older)["reason"], "quota")
        with self.store.db:
            self.store.db.execute("INSERT INTO build_readers VALUES('run',?)", (newer,))
        with self.assertRaises(builder.build_cache.NoSpace):
            self.cache.reserve(dict(incoming, token="b" * 32, id=4), 1, "digest", lambda: None)
        with self.store.db:
            self.store.db.execute("DELETE FROM build_readers")
            self.store.db.execute("UPDATE artifacts SET state='deleting' WHERE token=?", (newer,))
        path = self.cache.path(newer)
        binary = path / "ydbd"
        binary.unlink()
        sentinel = self.root / "operator"
        sentinel.write_text("keep")
        binary.symlink_to(sentinel)
        self.cache.maintain()
        self.assertTrue(binary.is_symlink())
        self.assertTrue(self.store.one("SELECT error FROM artifacts WHERE token=?", newer)["error"])
        binary.unlink()
        path.rmdir()
        path.symlink_to(self.root)
        self.cache.maintain()
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertTrue(path.is_symlink())
        path.unlink()
        self.cache.maintain()
        self.assertEqual(self.store.one("SELECT state FROM artifacts WHERE token=?", newer)["state"], "evicted")
        self.assertEqual(self.cache.usage()["reserved"], 13)
        with self.assertRaises(Invalid):
            self.cache.remove("../operator")

    def test_restart_after_publication_rename_adopts_verified_generation(self):
        now = time()
        request = self.standalone()
        with (patch.object(builder, "time", return_value=now),
              patch.object(self.service.builder, "ready", side_effect=OSError("interrupted after rename"))):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            generation = self.attempt()["token"]
            self.assertTrue(self.cache.path(generation).is_dir())
            self.assertEqual(self.cache.usage()["reserved"], 13)
            self.close()
        self.open()
        with (patch.object(builder, "time", return_value=now + 5),
              patch.object(build_transport, "fetch") as download, patch.object(build_transport, "push") as push):
            self.service.start()
            self.finished()
            request = self.store.one("SELECT * FROM build_requests WHERE id=?", request["request"])
            self.assertEqual((request["status"], request["artifact"]), ("done", generation))
            download.assert_not_called()
            push.assert_not_called()

    def exhaust_retries(self, clock):
        self.service.start()
        for failures, delay in enumerate((5, 10), start=1):
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE failures=?", failures))
            with self.service.changed:
                clock[0] += delay
                self.assertEqual(self.attempt()["retry"], clock[0])
                self.service.notify()
        self.finished("infrastructure")

    def test_failed_transport_has_bounded_backoff(self):
        clock = [time()]
        self.standalone()
        calls = []

        def unavailable(control, attempt, operation):
            calls.append(operation)
            if operation == "cleanup":
                return {"status": "clean"}
            raise OSError("Temporary infrastructure failure")

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", unavailable)):
            self.exhaust_retries(clock)
            self.assertEqual(calls, ["prepare", "status", "status", "cleanup"])

    def test_halted_pin_worker_launch_failure_retries_without_stranding_scheduler(self):
        self.cmd("halt")
        request = self.standalone()
        clock = [time()]
        start = threading.Thread.start
        launches = []

        def fail_once(thread):
            if thread.name == f"builder-{request['build']}":
                launches.append(clock[0])
                if len(launches) == 1:
                    raise RuntimeError("can't start new thread")
            return start(thread)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(threading.Thread, "start", fail_once)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            with self.service.changed:
                attempt = self.attempt()
                self.assertEqual((attempt["failures"], attempt["retry"]), (1, clock[0] + 5))
                self.assertNotIn(request["build"], self.service.builder.active)
                self.assertIsNone(self.service.builder.pinning)
                clock[0] += 5
                self.service.notify()
            self.wait(lambda: self.service.builder.source_retained(request["build"]))
            self.assertEqual(launches, [clock[0] - 5, clock[0]])
            self.assertFalse(self.pool.exists())
            self.cmd("resume")
            self.finished()
        self.assertEqual(self.attempt()["id"], attempt["id"])
        self.assertTrue(self.service.scheduler.is_alive())

    def test_resolution_worker_launch_failure_exhausts_retries_and_releases_pin(self):
        job = self.request(self.task_id)
        build = self.store.one("SELECT build FROM build_requests WHERE job=?", job)["build"]
        clock = [time()]
        start = threading.Thread.start
        launches = []

        def fail_resolution(thread):
            if thread.name == f"builder-{build}" and self.service.builder.pinning is None:
                launches.append(clock[0])
                raise RuntimeError("can't start new thread")
            return start(thread)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(threading.Thread, "start", fail_resolution)):
            self.exhaust_retries(clock)
        self.assertEqual(launches, [clock[0] - 15, clock[0] - 10, clock[0]])
        self.assertIn("can't start new thread", self.attempt()["log"])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.store.rows("SELECT 1 FROM reservations"))
        self.assertTrue(self.service.scheduler.is_alive())

    def test_failed_cleanup_and_unpin_launch_keep_obligations_until_retry(self):
        self.standalone()
        clock = [time()]
        start = threading.Thread.start
        failed = set()

        def fail_once(thread):
            if thread.name in {"builder-cleanup", "builder-unpin"} and thread.name not in failed:
                failed.add(thread.name)
                raise OSError(errno.EAGAIN, "Cannot start cleanup worker")
            return start(thread)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(threading.Thread, "start", fail_once)):
            self.service.start()
            self.wait(lambda: len(failed) == 2)
            with self.service.changed:
                self.assertEqual(self.attempt()["cleanup_due"], clock[0] + 10)
                self.assertEqual(self.store.one("SELECT retry FROM build_pins")["retry"], clock[0] + 10)
                self.assertTrue(list(self.remote.glob("*/attempt-*")))
                self.assertNotIn("cleanup", self.service.builder.active)
                self.assertNotIn("unpin", self.service.builder.active)
                clock[0] += 10
                self.service.notify()
            self.finished()
        self.assertFalse(self.pool.exists())
        self.assertFalse(list(self.remote.glob("*/attempt-*")))
        self.assertEqual(self.git("for-each-ref", "refs/zavod/builds"), "")

    def test_remote_git_init_launch_failure_has_bounded_backoff(self):
        self.check_remote_launch_failure(["git", "init"])

    def test_remote_recipe_launch_failure_has_bounded_backoff(self):
        self.check_remote_launch_failure(["bash"])

    def check_remote_launch_failure(self, command):
        job = self.request(self.task_id)
        clock = [time()]
        fault = f"""
import sys

def fail_launch(event, args):
    if event == "subprocess.Popen" and args[1][:{len(command)}] == {command!r}:
        raise OSError(errno.EAGAIN, "Cannot start remote process")

sys.addaudithook(fail_launch)
"""
        with (patch.object(ssh_hosts, "REMOTE_MACHINE", ssh_hosts.REMOTE_MACHINE + fault),
              patch.object(builder, "time", side_effect=lambda: clock[0])):
            self.exhaust_retries(clock)
        self.assertIn("Cannot start remote process", self.attempt()["log"])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.pool.exists())
        self.assertFalse(list(self.remote.glob("*/attempt-*")))

    def test_halt_during_transfer_releases_slot_and_resumes_with_new_attempt(self):
        self.standalone()
        entered = threading.Event()
        release = threading.Event()

        def blocked(control, attempt):
            entered.set()
            release.wait(5)
            control.check()

        with patch.object(build_transport, "push", blocked):
            self.service.start()
            self.assertTrue(entered.wait(5))
            try:
                with self.assertRaises(Invalid):
                    self.cmd("remove-build-host", host=1)
                self.cmd("halt")
            finally:
                release.set()
            self.finished("cancelled")
            prior = self.service.builder.restore(self.attempt())
            self.assertEqual(self.prune_tip(), f"refs/zavod/builds/{self.service.instance}/{prior['token']}")
            self.assertEqual(build_transport.remote(Control(), prior, "prepare")["status"], "configuration")
            self.assertFalse(self.pool.exists())
            self.assertFalse(list(self.remote.glob("*/attempt-*")))
        old = self.attempt()["id"]
        self.cmd("resume")
        self.wait(lambda: self.attempt()["id"] != old)
        self.finished()
        self.assertEqual(self.git("for-each-ref", "refs/zavod/builds"), "")

    def prorab_experiment(self):
        self.cmd("prorab", repo=str(self.repo), action="config", settings=dict(
            enabled=True, instructions="Measure query latency", code=True, cluster_experiments=True))
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET autonomous=1 WHERE id=?", (self.task_id,))
            return self.store.enqueue(self.task_id, "experiment", self.revision, "SELECT 1", "one",
                                      "implement", cluster=test_clusters.REQUEST)

    def test_taskless_experiment_keeps_source_through_evaluation(self):
        self.taskless_evaluation(hit=False)

    def test_taskless_cache_hit_keeps_source_through_evaluation(self):
        self.taskless_evaluation(hit=True)

    def test_shallow_taskless_evaluation_fetches_commit_reachable_only_by_builder_pin(self):
        self.shallow_child()
        self.taskless_evaluation(hit=False)

    def taskless_evaluation(self, hit):
        repo = str(self.repo)
        self.cmd("delete", task=self.task_id)
        self.cmd("prorab", repo=repo, action="config", settings=dict(
            enabled=True, instructions="Measure query latency", code=True, cluster_experiments=True))
        with patch.object(prorab, "due_plans", return_value=[]):
            if hit:
                self.standalone()
            self.service.start()
            if hit:
                self.finished()
            with self.service.changed, self.store.db:
                self.service.active[9999] = ({"stage": "help", "task": None}, Control())
                owner = prorab.begin(self.store, repo, "Measure latency", self.revision)
                job = self.store.enqueue(None, "experiment", self.revision, "SELECT 42 AS answer;", "42",
                                         repository=repo, investigation=owner, cluster=test_clusters.REQUEST)
                prorab.transition(self.store, owner, "experiment", "Waiting for experiment")
                self.service.notify()
            try:
                self.wait(lambda: self.store.rows("SELECT 1 FROM build_requests WHERE job=? AND status='ready'", job))
                self.finished()
                self.assertEqual("cache hit" in self.attempt()["log"], hit)
                self.assertFalse(self.store.rows("SELECT 1 FROM reservations"))
                self.assertEqual(self.prune_tip(), f"refs/zavod/builds/{self.service.instance}/{self.attempt()['token']}")
            finally:
                with self.service.changed:
                    del self.service.active[9999]
                    self.service.notify()
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.wait(lambda: not self.store.rows("SELECT 1 FROM build_pins"))
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertFalse(self.store.job(job)["uncertain"])
        self.assertFalse(self.store.rows("SELECT 1 FROM reservations"))
        self.assertEqual(self.git("for-each-ref", "refs/zavod/builds"), "")

    def test_planner_taking_last_prorab_slot_preserves_authorized_build(self):
        job = self.prorab_experiment()
        planning = threading.Event()
        release = threading.Event()

        def planner(*args):
            planning.set()
            release.wait(20)
            raise Interrupted()

        with patch.object(self.service, "plan", planner):
            self.service.start()
            try:
                self.assertTrue(planning.wait(5))
                self.finished()
                self.assertEqual(self.store.job(job)["status"], "queued")
                self.assertEqual(self.store.one("SELECT status FROM build_requests WHERE job=?", job)["status"], "ready")
                with self.service.changed, self.store.db:
                    self.assertIsNone(self.store.claim(0, cluster_hosts=self.service.cluster_snapshot()))
                self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            finally:
                self.cmd("halt")
                release.set()

    def test_prorab_permission_and_priority_before_remote_work(self):
        repo = str(self.repo)
        job = self.prorab_experiment()
        self.cmd("prorab", repo=repo, action="config", settings=dict(cluster_experiments=False))
        self.assertFalse(self.service.builder.demand())
        self.cmd("prorab", repo=repo, action="config", settings=dict(cluster_experiments=True))
        self.assertEqual(next(iter(self.service.builder.demand().values()))[0]["job"], job)
        with self.store.db:
            first = self.task(repo, "1" * 40)
            second = self.task(repo, "2" * 40)
            self.store.db.execute("UPDATE tasks SET priority=5 WHERE id=?", (second,))
            low = self.request(first)
            high = self.request(second)
        self.assertEqual([rows[0]["job"] for rows in self.service.builder.demand().values()], [high, low, job])
        self.cmd("halt")
        self.assertFalse(self.service.builder.demand())

    def test_manual_lookup_error_cannot_bypass_invalid_bundle_for_managed_hit(self):
        self.standalone()
        self.service.start()
        self.finished()
        token = self.attempt()["token"]
        self.stage_manual()
        (self.bundle / "sha256").write_text("0" * 64)
        clock = [time()]
        lstat = Path.lstat
        errors = []

        def unavailable(path):
            if path == self.bundle and not errors:
                errors.append(path)
                raise OSError(errno.EIO, "Cannot inspect manual bundle")
            return lstat(path)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(Path, "lstat", unavailable)):
            job = self.request(self.task_id)
            self.wait(lambda: self.attempt()["phase"] == "retrying")
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.finished("manual")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.store.one("SELECT token,state FROM artifacts"), dict(token=token, state="ready"))

    def test_transient_manual_read_retries_before_deployment(self):
        self.check_verification_retry(managed=False)

    def test_transient_managed_read_keeps_generation_pinned_without_rebuilding(self):
        self.check_verification_retry(managed=True)

    def check_verification_retry(self, *, managed):
        clock = [time()]
        token = None
        if managed:
            self.standalone()
            self.service.start()
            self.finished()
            token = self.attempt()["token"]
            bundle = self.cache.path(token)
            self.cmd("remove-build-host", host=1)
        else:
            self.stage_manual()
            bundle = self.bundle
            self.service.start()
        original = Path.open
        errors = []

        def unavailable(path, *args, **kwargs):
            if path == bundle / "ydbd" and not errors:
                errors.append(path)
                raise OSError(errno.EIO, "Cannot read ydbd")
            return original(path, *args, **kwargs)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(Path, "open", unavailable),
              patch.object(build_transport, "remote") as remote):
            job = self.request(self.task_id)
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            if managed:
                self.cache.retention = 0
                self.cache.maintain()
                self.assertEqual(self.cache.usage()["pinned"], 13)
                self.assertEqual(self.store.one("SELECT state,reason FROM artifacts"), dict(state="ready", reason=None))
                self.cache.retention = 60
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.wait(lambda: self.store.job(job)["status"] == "done")
            remote.assert_not_called()
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertEqual(self.store.job(job)["assignment"]["artifact"], token)
        if managed:
            self.assertEqual(self.attempt()["failures"], 1)
        else:
            result = self.store.one("SELECT manual_failures FROM build_requests WHERE job=?", job)
            self.assertEqual(result["manual_failures"], 1)

    def test_persistent_manual_read_failure_exhausts_infrastructure_retries(self):
        self.stage_manual()
        clock = [time()]
        job = self.request(self.task_id)
        original = Path.read_text

        def unavailable(path, *args, **kwargs):
            if path == self.bundle / "revision":
                raise OSError(errno.EIO, "Cannot read revision")
            return original(path, *args, **kwargs)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(Path, "read_text", unavailable)):
            self.service.start()
            for failures, delay in enumerate((5, 10), start=1):
                self.advance_manual_retry(job, clock, failures, delay)
            self.finished("infrastructure")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())

    def test_manual_read_failure_does_not_block_standalone_cache_hit(self):
        self.check_standalone_with_manual_error(join_during_read=False)

    def test_standalone_joining_during_failed_manual_read_uses_cache_hit(self):
        self.check_standalone_with_manual_error(join_during_read=True)

    def check_standalone_with_manual_error(self, *, join_during_read):
        self.standalone()
        self.service.start()
        self.finished()
        token = self.attempt()["token"]
        self.stage_manual()
        self.cmd("remove-build-host", host=1)
        clock = [time()]
        standalone = []
        original = Path.read_text

        def unavailable(path, *args, **kwargs):
            if path == self.bundle / "revision":
                if join_during_read and not standalone:
                    standalone.append(self.standalone())
                raise OSError(errno.EIO, "Cannot read manual revision")
            return original(path, *args, **kwargs)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(Path, "read_text", unavailable),
              patch.object(build_transport, "remote") as remote):
            with self.service.changed:
                job = self.request(self.task_id)
                if not join_during_read:
                    standalone.append(self.standalone())
            self.wait(lambda: standalone and self.store.one("SELECT status FROM build_requests WHERE id=?",
                                                           standalone[0]["request"])["status"] == "done")
            result = self.store.one("SELECT status,artifact FROM build_requests WHERE id=?", standalone[0]["request"])
            self.assertEqual(result, dict(status="done", artifact=token))
            self.assertFalse(self.store.rows("SELECT * FROM reservations"))
            for failures, delay in enumerate((5, 10), start=1):
                self.advance_manual_retry(job, clock, failures, delay)
            self.finished("infrastructure")
            remote.assert_not_called()
        self.assertIn("Cannot read manual revision", self.attempt()["log"])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.store.one("SELECT token,state FROM artifacts"), dict(token=token, state="ready"))

    def advance_manual_retry(self, job, clock, failures, delay):
        self.wait(lambda: self.store.one("SELECT manual_failures FROM build_requests WHERE job=?",
                                         job)["manual_failures"] == failures)
        with self.service.changed:
            clock[0] += delay
            self.assertEqual(self.store.one("SELECT manual_retry FROM build_requests WHERE job=?",
                                             job)["manual_retry"], clock[0])
            self.service.notify()

    def test_standalone_cache_hits_do_not_reset_manual_backoff_across_restart(self):
        self.standalone()
        self.service.start()
        self.finished()
        token = self.attempt()["token"]
        self.stage_manual()
        self.cmd("remove-build-host", host=1)
        clock = [time()]
        inspections = []
        original = Path.read_text

        def unavailable(path, *args, **kwargs):
            if path == self.bundle / "revision":
                inspections.append(clock[0])
                raise OSError(errno.EIO, "Cannot read manual revision")
            return original(path, *args, **kwargs)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(Path, "read_text", unavailable),
              patch.object(build_transport, "remote") as remote):
            job = self.request(self.task_id)
            for failures, delay in enumerate((5, 10), start=1):
                self.wait(lambda: len(inspections) == failures and self.store.rows(
                    "SELECT 1 FROM build_requests WHERE job=? AND manual_failures=?", job, failures))
                if failures == 2:
                    self.close()
                    self.open()
                    self.service.start()
                request = self.standalone()
                self.finished()
                result = self.store.one("SELECT status,artifact FROM build_requests WHERE id=?", request["request"])
                self.assertEqual(result, dict(status="done", artifact=token))
                self.assertEqual(len(inspections), failures)
                self.advance_manual_retry(job, clock, failures, delay)
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.finished("infrastructure")
            remote.assert_not_called()
        self.assertEqual(inspections, [clock[0] - 15, clock[0] - 10, clock[0]])
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        result = self.store.one("SELECT status,manual_failures,manual_error FROM build_requests WHERE job=?", job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["manual_failures"], 3)
        self.assertIn("Cannot read manual revision", result["manual_error"])
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.store.one("SELECT token,state FROM artifacts"), dict(token=token, state="ready"))

    def test_invalid_manual_bundle_cannot_be_replaced_by_automatic_execution(self):
        self.bundle.mkdir()
        (self.bundle / "revision").write_text(self.revision)
        (self.bundle / "sha256").write_text("0" * 64)
        (self.bundle / "ydbd").write_bytes(b"manual")
        job = self.request(self.task_id)
        with patch.object(build_transport, "remote") as remote:
            self.service.start()
            self.finished("manual")
            remote.assert_not_called()
        self.assertEqual((self.bundle / "ydbd").read_bytes(), b"manual")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())

    def test_manual_verification_from_old_controller_directory_cannot_publish_readiness(self):
        self.stage_manual()
        self.cmd("trust-builds", repo=str(self.repo), enabled=False)
        job = self.request(self.task_id)
        entered = threading.Event()
        release = threading.Event()
        inspect = builder.inspect_manual

        def delayed(control, revision, ydb_root):
            result = inspect(control, revision, ydb_root)
            if ydb_root == str(self.root):
                entered.set()
                release.wait(15)
            return result

        with patch.object(builder, "inspect_manual", delayed):
            self.service.start()
            try:
                self.assertTrue(entered.wait(15))
                other = self.root / "other-controller"
                other.mkdir()
                self.cmd("config", ydb_root=str(other))
            finally:
                release.set()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))
        self.assertFalse(self.store.rows("SELECT 1 FROM build_requests WHERE job=? AND status='ready'", job))

    def test_changed_binary_and_manifest_after_claim_never_reach_slice(self):
        job = self.request(self.task_id)
        original = self.service.run_ydb_experiment

        def replace_before_stage(turn, context, control, record_settings, ydb_root):
            token = turn["assignment"]["artifact"]
            bundle = self.cache.path(token)
            (bundle / "ydbd").write_bytes(b"replacement")
            (bundle / "sha256").write_text(hashlib.sha256(b"replacement").hexdigest())
            return original(turn, context, control, record_settings, ydb_root)

        with patch.object(self.service, "run_ydb_experiment", replace_before_stage):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.store.job(job)["outcome"], "inconclusive")
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.store.rows("SELECT * FROM reservations"))
        fresh = self.standalone()
        self.wait(lambda: self.store.one("SELECT status FROM build_requests WHERE id=?", fresh["request"])["status"] == "done")
        self.finished()
        self.assertEqual(next(self.remote.glob("*/ya/count")).read_text(), "built\nbuilt\n")

    def add_spare(self):
        other = self.cmd("add-build-host", name="Spare", hostname="spare")
        sample = dict(self.sample, machine="d" * 64)
        self.service.build_hosts.hosts[other["id"]].sample = sample
        host = self.service.view({"page": "build-hosts"})["build_hosts"][-1]
        self.cmd("build-environment", enabled=True, host=host["id"], key=host["builder_key"],
                 version=host["version"], workspace=str(self.remote), pool="developer", min_bytes=1)
        return sample

    def test_identity_change_and_failed_probe_exhaust_infrastructure_retries(self):
        self.add_spare()
        clock = [time()]
        samples = {1: dict(self.sample, machine="f" * 64), 2: dict(status="ssh_failed")}
        for identifier, sample in samples.items():
            self.service.build_hosts.hosts[identifier].sample = sample
        self.standalone()
        with (patch.object(build_hosts, "probe_host", side_effect=lambda host: samples[host["id"]]),
              patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote") as remote):
            self.exhaust_retries(clock)
            remote.assert_not_called()

    def test_no_inode_for_instance_directory_uses_spare_without_cleanup(self):
        self.check_workspace_failover(after_claim=False)

    def test_no_inode_for_attempt_directory_fences_claim_before_using_spare(self):
        self.check_workspace_failover(after_claim=True)

    def check_workspace_failover(self, *, after_claim):
        full = self.root / "full"
        full.mkdir(mode=0o700)
        self.configure_workspace(full)
        spare = self.add_spare()
        job = self.request(self.task_id)
        instance = full / ("zavod-" + self.service.instance)
        blocked = instance
        if after_claim:
            instance.mkdir(mode=0o700)
            blocked = instance / "attempt-"
        machines = f"""
import sys

def machine_id():
    return {self.machine!r} if base == Path({str(full)!r}) else {spare["machine"]!r}

def no_inodes(event, args):
    if event == "os.mkdir" and args[0].startswith({str(blocked)!r}):
        raise OSError(errno.ENOSPC, "No free inodes")

sys.addaudithook(no_inodes)
"""
        calls = []
        remote = build_transport.remote

        def record(control, attempt, operation):
            answer = remote(control, attempt, operation)
            calls.append((attempt["host"]["id"], operation, answer["status"]))
            return answer

        with (patch.object(ssh_hosts, "REMOTE_MACHINE", machines),
              patch.object(build_hosts, "probe_host", side_effect=lambda host: self.sample if host["id"] == 1 else spare),
              patch.object(build_transport, "remote", record)):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done" or
                      self.store.rows("SELECT 1 FROM build_attempts WHERE failures>0"))
            self.assertEqual(self.attempt()["failures"], 0, self.attempt())
            self.finished()
        expected = [(1, "prepare", "space")]
        if after_claim:
            expected.append((1, "cleanup", "clean"))
            self.assertEqual((instance / "retired-0").read_text(), "1")
        else:
            self.assertFalse(list(full.iterdir()))
        self.assertEqual(calls, expected + [(2, "prepare", "prepared"), (2, "compile", "built"),
                                            (2, "cleanup", "clean")])
        self.assertEqual(self.attempt()["host"], 2)
        self.assertEqual(self.store.job(job)["outcome"], "pass")
        self.assertEqual(self.store.job(job)["assignment"]["revision"], self.revision)
        self.assertFalse(self.pool.exists())
        self.configure_workspace(self.remote)

    def test_choose_another_host_when_workspace_is_full(self):
        sample = self.add_spare()
        self.standalone()
        calls = []

        def simulate(control, attempt, operation):
            calls.append((attempt["host"]["hostname"], operation))
            if operation == "cleanup":
                return dict(status="clean")
            if attempt["host"]["id"] == 1:
                return dict(status="space", log="full", unclaimed=True)
            return dict(status="prepared")

        def observe(host):
            return self.sample if host["id"] == 1 else sample

        with (patch.object(build_hosts, "probe_host", observe), patch.object(build_transport, "remote", simulate),
              patch.object(build_transport, "push", side_effect=Invalid("unavailable commit"))):
            self.service.start()
            self.finished("integrity")
        self.assertEqual(calls, [("simulated", "prepare"), ("spare", "prepare"), ("spare", "cleanup")])

    def test_workspace_full_tries_newly_observed_lower_host(self):
        spare = self.add_spare()
        self.service.build_hosts.hosts[1].sample = None
        job = self.request(self.task_id)
        observe_first = threading.Event()
        remote = build_transport.remote
        calls = []

        def observe(host):
            if host["id"] == 2:
                return spare
            observe_first.wait(10)
            return self.sample

        def simulate(control, attempt, operation):
            if operation == "prepare":
                calls.append(attempt["host"]["id"])
                if attempt["host"]["id"] == 2:
                    observe_first.set()
                    self.wait(lambda: self.service.build_hosts.hosts[1].sample)
                    return dict(status="space", log="full", unclaimed=True)
            return remote(control, attempt, operation)

        with patch.object(build_hosts, "probe_host", observe), patch.object(build_transport, "remote", simulate):
            self.service.start()
            self.wait(lambda: self.store.job(job)["status"] == "done")
            self.finished()
        self.assertEqual(calls, [2, 1])
        self.assertEqual(self.store.job(job)["outcome"], "pass")

    def test_all_full_hosts_are_tried_once(self):
        spare = self.add_spare()
        self.standalone()
        calls = []

        def full(control, attempt, operation):
            calls.append((attempt["host"]["id"], operation))
            return dict(status="space", log="full", unclaimed=True)

        with (patch.object(build_hosts, "probe_host", side_effect=lambda host: self.sample if host["id"] == 1 else spare),
              patch.object(build_transport, "remote", full)):
            self.service.start()
            self.finished("space")
        self.assertEqual(calls, [(1, "prepare"), (2, "prepare")])

    def test_full_workspace_waits_for_an_occupied_eligible_host(self):
        spare = self.add_spare()
        clock = [time()]
        self.standalone()
        second = self.commit("# second revision\n")
        entered = threading.Event()
        release = threading.Event()
        remote = build_transport.remote

        def simulate(control, attempt, operation):
            if attempt["host"]["id"] == 2:
                return dict(status="space", log="full", unclaimed=True)
            if operation == "compile" and attempt["revision"] == self.revision:
                entered.set()
                release.wait(15)
            return remote(control, attempt, operation)

        with (patch.object(build_hosts, "probe_host", side_effect=lambda host: self.sample if host["id"] == 1 else spare),
              patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", simulate)):
            self.service.start()
            try:
                self.assertTrue(entered.wait(5))
                job = self.request(self.task_id)
                self.wait(lambda: self.attempt()["phase"] == "waiting" or self.attempt()["finished"])
                self.assertEqual(self.attempt()["phase"], "waiting")
                self.assertEqual(self.attempt()["last_host"], 2)
                self.assertEqual(self.store.job(job)["status"], "queued")
                self.assertFalse(self.store.rows("SELECT 1 FROM reservations"))
            finally:
                release.set()
            self.wait(lambda: not self.store.rows("SELECT 1 FROM build_attempts WHERE cleanup=1"))
            with self.service.changed:
                clock[0] += 10
                self.service.notify()
            self.finished()
            self.wait(lambda: self.store.job(job)["status"] == "done")
        self.assertEqual(self.attempt()["host"], 1)
        self.assertEqual(self.store.job(job)["assignment"]["revision"], second)
        self.assertEqual(self.store.job(job)["outcome"], "pass")

    def test_restored_busy_claim_is_fenced_before_using_spare_even_if_cleanup_reply_is_lost(self):
        sample = self.add_spare()
        self.pool.mkdir(mode=0o700)
        owner = self.pool / "owner"
        owner.write_text("interactive")
        self.standalone()
        clock = [time()]
        calls = []
        remote = build_transport.remote

        def simulate(control, attempt, operation):
            host = attempt["host"]["id"]
            calls.append((host, operation))
            if host == 2:
                return {"status": {"prepare": "prepared", "compile": "compilation", "cleanup": "clean"}[operation]}
            result = remote(control, attempt, operation)
            if len(calls) == 1 or (operation == "cleanup" and calls.count((1, "cleanup")) == 1):
                raise OSError("Lost reply")
            return result

        with (patch.object(build_hosts, "probe_host", side_effect=lambda host: self.sample if host["id"] == 1 else sample),
              patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", simulate), patch.object(build_transport, "push")):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE failures=1"))
            original = self.service.builder.restore(self.attempt())
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE failures=2"))
            self.assertEqual(self.attempt()["cleanup"], 1)
            self.assertEqual(owner.read_text(), "interactive")
            self.close()
            self.open()
            for identifier, observation in ((1, self.sample), (2, sample)):
                self.service.build_hosts.hosts[identifier].sample = observation
            clock[0] += 10
            self.service.start()
            self.finished("compilation")
        self.assertEqual(calls, [(1, "prepare"), (1, "status"), (1, "prepare"), (1, "cleanup"),
                                 (1, "cleanup"), (2, "prepare"), (2, "compile"), (2, "cleanup")])
        self.assertEqual(self.attempt()["host"], 2)
        self.assertEqual(owner.read_text(), "interactive")
        owner.unlink()
        self.pool.rmdir()
        self.assertEqual(remote(Control(), original, "prepare")["status"], "configuration")
        self.assertFalse(self.pool.exists())

    def test_delayed_cleanup_cannot_remove_a_reacquired_claim(self):
        self.pool.mkdir(mode=0o700)
        (self.pool / "owner").write_text("interactive")
        self.standalone()
        clock = [time()]
        remote = build_transport.remote
        previous = []

        def delayed(control, attempt, operation):
            if operation == "prepare" and not previous:
                previous.append(attempt)
                raise OSError("Uncertain prepare")
            if operation == "compile":
                # The earlier cleanup is delivered again after the new Git push.
                remote(control, previous[0], "cleanup")
            return remote(control, attempt, operation)

        with (patch.object(builder, "time", side_effect=lambda: clock[0]),
              patch.object(build_transport, "remote", delayed)):
            self.service.start()
            self.wait(lambda: self.store.rows("SELECT 1 FROM build_attempts WHERE phase='retrying'"))
            with self.service.changed:
                clock[0] += 5
                self.service.notify()
            self.wait(lambda: self.attempt()["phase"] == "waiting")
            (self.pool / "owner").unlink()
            self.pool.rmdir()
            with self.service.changed:
                clock[0] += 10
                self.service.notify()
            self.finished()
        self.assertEqual(self.attempt()["id"], previous[0]["id"])
        self.assertFalse(self.pool.exists())

    def test_space_is_reserved_once_for_concurrent_transfers(self):
        self.cache.budget = 13
        row = self.standalone()
        barrier = threading.Barrier(2)
        results = []

        def admit(index):
            barrier.wait(timeout=5)
            try:
                self.cache.reserve(dict(token=f"{index:032x}", build=row["build"], id=index),
                                   13, "digest", lambda: None)
                results.append("reserved")
            except builder.build_cache.NoSpace:
                results.append("full")

        workers = [threading.Thread(target=admit, args=(index,)) for index in (1, 2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
        self.assertCountEqual(results, ["reserved", "full"])
        self.assertEqual(self.cmd("builds")["cache"]["reserved"], 13)
