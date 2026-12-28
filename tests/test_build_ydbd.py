import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from zavod.runner import Control
from zavod.ydb_deploy import stage_binary


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build-ydbd.sh"
FAKE_YA = """#!/bin/sh
set -eu
test "$#" = 3 && test "$*" = "make -r ydb/apps/ydbd" || exit 1
test -z "${ZAVOD_TOKEN:-}${SSH_AUTH_SOCK:-}${YA_TOKEN:-}"
test -z "$(git status --porcelain)"
test "$(git rev-parse --abbrev-ref HEAD)" = HEAD
mkdir -p ydb/apps/ydbd
cp version "$TMPDIR/binary"
chmod 700 "$TMPDIR/binary"
ln -s "$TMPDIR/binary" ydb/apps/ydbd/ydbd
"""


class BuildYdbdTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.checkout = self.root / "YDB checkout"
        self.output = self.root / "private output" / "revisions"
        self.checkout.mkdir()
        self.env = {"PATH": f"{self.root}:{os.environ['PATH']}", "HOME": str(self.root)}
        if sys.platform == "darwin":
            # Exercise the Linux script with GNU coreutils on macOS too.
            for name in ("mv", "stat", "sha256sum"):
                tool = shutil.which("g" + name)
                if not tool:
                    self.skipTest("Requires GNU coreutils")
                (self.root / name).symlink_to(tool)
        self.git("init", "--quiet", "-b", "main")
        (self.checkout / "version").write_text("pinned\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                        *args], cwd=self.checkout, env=self.env, text=True).strip()

    def commit(self, script=FAKE_YA):
        tool = self.checkout / "ya"
        tool.write_text(script)
        tool.chmod(0o700)
        self.git("add", "ya", "version")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD")

    def build(self, revision):
        env = dict(self.env, ZAVOD_TOKEN="private", SSH_AUTH_SOCK="private", YA_TOKEN="private",
                   GIT_DIR=str(self.checkout / ".git"), GIT_WORK_TREE=str(self.checkout))
        return subprocess.run([SCRIPT, self.checkout, revision, self.output], env=env,
                              text=True, capture_output=True, timeout=15)

    def test_builds_pinned_commit_in_isolation_and_publishes_standalone_binary(self):
        revision = self.commit()
        (self.checkout / "version").write_text("later\n")
        tip = self.commit()
        (self.checkout / "version").write_text("dirty\n")
        (self.checkout / "untracked").touch()
        before = self.git("status", "--porcelain")
        result = self.build(revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual((self.checkout / "version").read_text(), "dirty\n")
        bundle = self.output / revision
        self.assertEqual(list(self.output.iterdir()), [bundle])
        self.assertEqual({entry.name for entry in bundle.iterdir()}, {"ydbd", "revision", "sha256"})
        binary = bundle / "ydbd"
        self.assertFalse(binary.is_symlink())
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertEqual(binary.read_bytes(), b"pinned\n")
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.assertEqual((bundle / "sha256").read_text(), digest + "\n")
        self.assertEqual((bundle / "revision").read_text(), revision + "\n")
        stage = self.root / "stage"
        stage.mkdir()
        self.assertEqual(stage_binary(stage, self.output.parent, revision, Control()), digest)
        self.assertEqual((stage / "ydbd").read_bytes(), binary.read_bytes())
        self.assertNotEqual(self.build(revision).returncode, 0)
        self.assertEqual(binary.read_bytes(), b"pinned\n")

    def test_shallow_checkout_uses_attempt_ref_after_cached_branch_moves(self):
        self.commit()
        (self.checkout / "version").write_text("boundary\n")
        self.commit()
        cache = self.root / "cache"
        self.git("clone", "-q", "--no-local", "--depth=1", str(self.checkout), str(cache))
        self.checkout = cache
        (cache / "version").write_text("pinned\n")
        revision = self.commit()
        self.git("update-ref", "refs/zavod/attempt", revision)
        self.git("reset", "--hard", "HEAD^")
        result = self.build(revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.output / revision / "ydbd").read_text(), "pinned\n")

    def test_refuses_shared_output_without_changing_permissions(self):
        self.output.mkdir(parents=True)
        self.output.chmod(0o755)
        self.assertNotEqual(self.build(self.commit()).returncode, 0)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o755)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_rejects_unpinned_or_unavailable_revision(self):
        revision = self.commit()
        for invalid in ("HEAD", revision[:12], "0" * 40, self.git("rev-parse", "HEAD^{tree}")):
            with self.subTest(invalid=invalid):
                self.assertNotEqual(self.build(invalid).returncode, 0)
                self.assertFalse(self.output.exists() and any(self.output.iterdir()))

    def test_failed_or_incomplete_build_leaves_no_bundle(self):
        for script in (FAKE_YA + "exit 1\n", "#!/bin/sh\nexit 0\n", FAKE_YA + 'chmod 600 "$TMPDIR/binary"\n'):
            with self.subTest(script=script):
                self.assertNotEqual(self.build(self.commit(script)).returncode, 0)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_concurrent_publication_cannot_be_overwritten(self):
        revision = self.commit(FAKE_YA + f"""
destination={shlex.quote(str(self.output))}/$(git rev-parse HEAD)
mkdir "$destination"
echo other > "$destination/ydbd"
""")
        self.assertNotEqual(self.build(revision).returncode, 0)
        bundle = self.output / revision
        self.assertEqual(list(bundle.iterdir()), [bundle / "ydbd"])
        self.assertEqual((bundle / "ydbd").read_text(), "other\n")
