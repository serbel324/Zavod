import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from zavod import slice_ssh, ssh_hosts


OPTIONS = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-A", "-l", "zavod"]
TARGET = "/Berkanavt/kikimr/bin/kikimr"
PEER = ["sudo", "--preserve-env=SSH_AUTH_SOCK", "rsync", "-avqW", "--del", "--no-o", "--no-g",
        "--rsh='ssh " + " ".join(OPTIONS) + "'", "node1:" + TARGET, TARGET]
START = "sudo service kikimr start"
STOP = "sudo service kikimr stop"
STOP_SLOT = ('sudo sh -c "if [ -x /sbin/stop ];     then stop kikimr-multi slot=31003; '
             '    else systemctl stop kikimr-multi@31003; fi"')


class SliceSSHTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.nodes = []
        for index in (1, 2):
            name = f"node{index}"
            directory = self.root / name
            directory.mkdir(mode=0o700)
            (directory / "machine-id").write_text(f"{index:032x}")
            (directory / "account-id").write_text(f"{index:032x}")
            identity = dict(machine=hashlib.sha256(f"{index:032x}".encode()).hexdigest(),
                            account=hashlib.sha256(f"{os.geteuid()}:{index:032x}".encode()).hexdigest(),
                            address=f"10.0.0.{index}")
            self.nodes.append(dict(id=index, cluster_id=42, hostname=name, ssh_user=f"user{index}",
                                   port=2200 + index, identity=identity))
        (self.root / "nodes.json").write_text(json.dumps(self.nodes))
        self.failed = self.root / "failed"
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", ZAVOD_REAL_SSH=str(self.root / "transport"))
        self.executable("ssh", f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(slice_ssh.__file__).resolve().parents[1])!r})
from zavod import slice_ssh
slice_ssh.REMOTE = slice_ssh.REMOTE.replace('Path("/etc/machine-id")', '(directory / "machine-id")')
slice_ssh.REMOTE = slice_ssh.REMOTE.replace('Path("{TARGET}")', '(directory / "received")')
if {os.geteuid() == 0}:
    slice_ssh.REMOTE = slice_ssh.REMOTE.replace('or os.geteuid() == 0', '')
sys.exit(slice_ssh.main(Path(__file__).parent))
""")
        # Execute the actual guard locally. Nothing reaches a host or sudo.
        self.executable("transport", """
import json, os, sys
from pathlib import Path
host = sys.argv[-2]
directory = Path(__file__).parent / host
(directory / "transport").write_text(json.dumps(sys.argv[1:-1]))
os.environ.update(ZAVOD_CLUSTER_HOST_LOCK_DIR=str(directory), SSH_CONNECTION="client 1 10.0.0." + host[-1] + " 22")
os.execl("/bin/sh", "sh", "-c", sys.argv[-1])
""")
        self.executable("sudo", """
import os, sys
from pathlib import Path
directory = Path(os.environ["ZAVOD_CLUSTER_HOST_LOCK_DIR"])
(directory / "command").write_text(" ".join(sys.argv[1:]))
if sys.argv[1] == "rsync":
    os.execvp("rsync", [*sys.argv[1:-1], str(directory / "received")])
sys.exit(int(os.environ.get("TEST_SERVICE_EXIT", "0")))
""")

    def executable(self, name, script):
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n" + script)
        path.chmod(0o700)

    def invoke(self, *args, success=True):
        result = subprocess.run(["ssh", *OPTIONS, *args], env=self.env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertEqual(self.failed.exists(), not success)

    def test_replaces_transport_and_checks_identity_before_stop(self):
        self.invoke("--", "node2", STOP)
        directory = self.root / "node2"
        self.assertEqual(json.loads((directory / "transport").read_text()), ssh_hosts.ssh_transport(self.nodes[1])[1:])
        self.assertEqual((directory / "command").read_text(), "service kikimr stop")
        (directory / "command").unlink()
        (directory / "machine-id").write_text("f" * 32)
        self.invoke("node2", STOP, success=False)
        self.assertFalse((directory / "command").exists())
        self.invoke("node1", START, success=False)
        self.assertFalse((self.root / "node1/transport").exists())

    def test_failed_stop_blocks_update_unless_slot_is_confirmed_inactive(self):
        self.executable("systemctl", """
import os, sys
if sys.argv[1:] != ["show", "--property=ActiveState", "--value", "kikimr-multi@31003.service"]:
    sys.exit(1)
print(os.environ["TEST_ACTIVE_STATE"])
sys.exit(int(os.environ["TEST_SHOW_EXIT"]))
""")
        self.env.update(TEST_SERVICE_EXIT="1", TEST_ACTIVE_STATE="inactive", TEST_SHOW_EXIT="0")
        self.invoke("node1", STOP_SLOT)
        self.invoke("node1", STOP, success=False)
        self.failed.unlink()
        for state, status in (("active", "0"), ("deactivating", "0"), ("inactive", "1")):
            with self.subTest(state=state, status=status):
                self.env.update(TEST_ACTIVE_STATE=state, TEST_SHOW_EXIT=status)
                self.invoke("node1", STOP_SLOT, success=False)
                self.invoke("node2", START, success=False)
                self.assertFalse((self.root / "node2/transport").exists())
                self.failed.unlink()

    def test_account_permissions_address_and_service_failures(self):
        directory = self.root / "node1"
        directory.chmod(0o750)
        self.invoke("node1", START, success=False)
        self.failed.unlink()
        directory.chmod(0o700)
        (directory / "account-id").write_text("a" * 32)
        self.invoke("node1", START, success=False)
        self.failed.unlink()
        (directory / "account-id").write_text(f"{1:032x}")
        self.nodes[0]["identity"]["address"] = "10.1.1.2"
        (self.root / "nodes.json").write_text(json.dumps(self.nodes))
        self.invoke("node1", START, success=False)
        self.assertFalse((directory / "command").exists())
        self.failed.unlink()
        self.env["TEST_SERVICE_EXIT"] = "1"
        self.invoke("node2", START, success=False)
        self.assertTrue((self.root / "node2/command").exists())

    def test_rejects_other_destinations_transports_and_actions_before_ssh(self):
        for args in (["builder", START], ["node", START], ["-A", "node1", START],
                     ["node1", f"sudo {TARGET} admin bs disk obliterate /dev/example"],
                     ["node2", *PEER[:-1], "/lib/example"], ["node2", *PEER[:-2], "builder:" + TARGET, TARGET],
                     ["node1", "sudo rsync", "--server", "--sender", ".", TARGET],
                     ["node1", "sudo", "rsync", "--server", ".", "/etc/config"]):
            with self.subTest(args=args):
                self.invoke(*args, success=False)
                self.failed.unlink()
        self.nodes[1]["cluster_id"] = 43
        (self.root / "nodes.json").write_text(json.dumps(self.nodes))
        self.invoke("node1", START, success=False)
        self.assertFalse(any(self.root.glob("node*/transport")))

    def test_dynamic_slot_commands(self):
        commands = [
            STOP_SLOT,
            """sudo sh -c 'mkdir -p /Berkanavt/kikimr_31003/logs; sudo chown syslog /Berkanavt/kikimr_31003/logs; """
            """touch /Berkanavt/kikimr_31003/env.txt; /bin/echo -e "tenant=/Root/testdb\\ngrpc=31001\\n"""
            """kafka_port=31005\\nmbus=31000\\nic=31003\\nmon=31002" > /Berkanavt/kikimr_31003/slot_cfg;'""",
            'sudo sh -c "if [ -x /sbin/start ];     then start kikimr-multi slot=31003 tenant=/Root/testdb '
            'mbus=31000 grpc=31001 mon=31002 ic=31003 kafka_port=31005;     else systemctl start kikimr-multi@31003; fi"',
        ]
        for command in commands:
            with self.subTest(command=command):
                self.invoke("node1", command)

    def test_rsync_receiver_restricts_command_and_destination(self):
        options = ["sudo rsync", "--server", "-vWtrpDe.iLsfxCIvu", "--delete-during"]
        command = slice_ssh.receiver_command([*options, ".", TARGET])
        self.assertEqual(command, f"sudo rsync --server --ignore-times -vWtrpDe.iLsfxCIvu --delete-during . {TARGET}")
        for extra in ("--sender", "--files-from=/tmp/files", "&&", "-p;sh", "/tmp/other"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                slice_ssh.receiver_command([*options, extra, ".", TARGET])

    @unittest.skipUnless(shutil.which("rsync"), "requires rsync")
    def test_binary_transfers_to_hub_and_peer_use_local_file_and_verified_ssh(self):
        binary = self.root / "ydbd"
        binary.write_bytes(b"test ydbd\0")
        binary.chmod(0o755)
        digest = self.root / "sha256"
        digest.write_text(hashlib.sha256(binary.read_bytes()).hexdigest())
        for node in self.nodes:
            # A different installed binary with matching size and mtime
            # would normally be skipped by rsync.
            previous = self.root / node["hostname"] / "received"
            previous.write_bytes(b"x" * binary.stat().st_size)
            shutil.copystat(binary, previous)
        result = subprocess.run(["rsync", "-avqLW", "--del", "--no-o", "--no-g",
                                 "--rsh=ssh " + " ".join(OPTIONS), "--rsync-path=sudo rsync", "--progress",
                                 str(binary), "node1:" + TARGET], env=self.env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "copied-1").exists())
        self.assertEqual((self.root / "node1/received").read_bytes(), binary.read_bytes())
        (self.root / "node1/received").write_text("changed on the hub")
        self.invoke("node2", *PEER)
        self.assertTrue((self.root / "copied-2").exists())
        self.assertEqual((self.root / "node2/received").read_bytes(), binary.read_bytes())
        self.assertEqual(json.loads((self.root / "node2/transport").read_text()), ssh_hosts.ssh_transport(self.nodes[1])[1:])
        (self.root / "copied-2").unlink()
        digest.write_text("0" * 64)
        self.invoke("node2", *PEER, success=False)
        self.assertFalse((self.root / "copied-2").exists())
