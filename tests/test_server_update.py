"""Run workers from the checkout being replaced, including after a rejected restart."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_builder
import test_clusters
import test_harness
from zavod import build_transport, repositories, server, ydb_deploy
from zavod.runner import Control
from zavod.workspace import git


def make_checkout(root):
    source = root / "server"
    checkout = Path(__file__).resolve().parents[1]
    shutil.copytree(checkout / "zavod", source / "zavod", ignore=shutil.ignore_patterns("__pycache__"))
    (source / "scripts").mkdir()
    # Record which operations actually ran from the original installed files.
    helper = source / "zavod/build_remote.py"
    helper.write_text(f"import sys\nwith open({str(root / 'operations')!r}, 'a') as log:\n"
                      "    print(sys.argv[1], file=log)\n" + helper.read_text())
    recipe = source / "scripts/build-ydbd.sh"
    recipe.write_text((checkout / "scripts/build-ydbd.sh").read_text() + '\necho original > "$YA_CACHE_DIR/recipe"\n')
    git(source, "init", "-q", "-b", "main")
    git(source, "add", ".")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "original")
    remote = root / "upstream"
    git(source, "clone", "-q", str(source), str(remote))
    git(source, "remote", "add", "origin", "git@github.com:example/Zavod.git")

    # Rename the helpers and their imports together, keeping a bootable upstream.
    package = remote / "zavod"
    for name in ("guard", "slice_ssh", "ssh_hosts"):
        (package / f"{name}.py").rename(package / f"new_{name}.py")
    (package / "build_remote.py").unlink()
    shutil.copyfile(checkout / "zavod/build_remote.py", package / "new_build_remote.py")
    (remote / "scripts/build-ydbd.sh").unlink()
    shutil.copyfile(checkout / "scripts/build-ydbd.sh", remote / "scripts/new_build-ydbd.sh")
    for path in package.glob("*.py"):
        source_text = path.read_text().replace(".guard import", ".new_guard import")
        for old in ("guard.py", "build_remote.py", "slice_ssh", "ssh_hosts", "build-ydbd.sh"):
            source_text = source_text.replace(old, "new_" + old)
        path.write_text(source_text)
    (package / "web/app.js").write_text("// replacement\n")
    git(remote, "add", ".")
    git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "update")
    return source


class ServerUpdateTest(unittest.TestCase):
    def test_workers_survive_publication_and_rejected_restart(self):
        if sys.platform == "darwin" and not all(shutil.which(name) for name in ("gmv", "gstat", "gsha256sum")):
            self.skipTest("Requires GNU coreutils")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = make_checkout(root)
            # Import the real server and fixtures only after selecting the temporary checkout.
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent), ZAVOD_TEST_CHECKOUT=str(source))
            subprocess.run([sys.executable, "-B", "-m", "unittest", "test_server_update.ServerUpdateTest.check_workers"],
                           cwd=source, env=env, check=True, timeout=90)
            subprocess.run([sys.executable, "-B", "-c", "from zavod import server, new_slice_ssh; "
                            "assert server.ASSETS['/app.js'][0] == b'// replacement\\n'"], cwd=source, env=env, check=True)

    def check_workers(self):
        source = Path(os.environ["ZAVOD_TEST_CHECKOUT"])
        remote = source.parent / "upstream"
        self.assertEqual(Path(server.__file__).resolve(), source / "zavod/server.py")
        original = git(source, "rev-parse", "HEAD")
        tip = git(remote, "rev-parse", "HEAD")
        client = (source / "zavod/web/app.js").read_bytes()
        cluster = test_clusters.ClusterTest()
        self.addCleanup(cluster.doCleanups)
        cluster.setUp()
        job, snapshot = cluster.staged_job()
        work = cluster.root / "staging"
        work.mkdir()
        command, env, *_ = ydb_deploy.prepare(work, job, snapshot, Control(), cluster.root)

        worker = test_builder.BuilderTest()
        self.addCleanup(worker.doCleanups)
        worker.setUp()
        service = worker.service
        self.assertEqual(service.server_checkout, source)
        service.start()
        shutdowns = []
        http = SimpleNamespace(service=service, token="test", restart_requested=False,
                               restart_lock=threading.Lock(), shutdown=lambda: shutdowns.append(True))
        update = partial(test_harness.Harness.post, self, "update-server", server=http,
                         server_started_at=service.server_info["server_started_at"])
        entry = source / "zavod/server.py"

        def publish_then_edit(*args):
            repositories.publish_checkout(*args)
            self.assertFalse((source / "zavod/slice_ssh.py").exists())
            # Start a Builder probe alongside a run prepared before publication.
            host = dict(service.builder.hosts(str(worker.repo))[0], slot=0, claim=1)
            attempt = dict(host=host, instance=service.instance, token="a" * 32,
                           revision=worker.revision, repository=str(worker.repo))
            with ThreadPoolExecutor(1) as pool:
                status = pool.submit(build_transport.remote, Control(), attempt, "status")
                result = ydb_deploy.run(Control(), work, command, env, 15, 16384)
                self.assertEqual(status.result()["status"], "missing")
            self.assertEqual(result["exit_code"], 0, result)
            self.assertTrue(all((work / f"copied-{node['id']}").is_file() for node in snapshot["nodes"]))
            entry.write_text("# intervening edit\n")

        with patch.object(repositories, "network_git", partial(test_harness.git_with_bare_remote, remote)):
            with patch("zavod.server_info.publish_checkout", publish_then_edit):
                update(400)
            self.assertEqual(git(source, "rev-parse", "HEAD"), tip)
            self.assertEqual(entry.read_text(), "# intervening edit\n")
            self.assertFalse(service.closing)
            self.assertEqual(shutdowns, [])
            self.assertEqual(worker.cmd("config")["server_revision"], original)
            handler = server.Handler.__new__(server.Handler)
            handler.path = "/app.js?reload"
            handler.request_version = "HTTP/1.1"
            handler.wfile = BytesIO()
            handler.log_request = lambda *args: None
            handler.do_GET()
            self.assertEqual(handler.wfile.getvalue().split(b"\r\n\r\n", 1)[1], client)

            # A fresh experiment needs both an uncached build and a new adapter package.
            with patch.object(ydb_deploy, "prepare", wraps=ydb_deploy.prepare) as prepare:
                request = worker.request(worker.task_id)
                worker.finished()
                worker.wait(lambda: worker.store.job(request)["status"] in ("done", "failed"))
            prepare.assert_called_once()
            self.assertFalse(prepare.call_args.args[0].exists())
            turn = worker.store.job(request)
            self.assertEqual(turn["outcome"], "pass", worker.store.chat(worker.task_id))
            self.assertEqual(turn["result_revision"], worker.revision)
            self.assertFalse(worker.store.rows("SELECT * FROM reservations"))
            self.assertEqual(worker.attempt()["failures"], 0)
            self.assertEqual((source.parent / "operations").read_text().splitlines(),
                             ["status", "prepare", "receive", "compile", "fetch", "cleanup"])
            self.assertEqual(next(worker.remote.glob("*/ya/recipe")).read_text(), "original\n")
            self.assertFalse(list(worker.remote.glob("*/attempt-*")))
            git(source, "restore", "zavod/server.py")
            self.assertEqual(update(202), {"restarting": True, "revision": tip})
        self.assertEqual(shutdowns, [True])
        self.assertEqual(git(source, "for-each-ref", repositories.VERIFIED_FETCH_REF_PREFIX), "")
