"""Local stand-in for YDB controller tools and their transports. Never connect to a host."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys


root = Path(__file__).parents[1]
mode = (root / "mode").read_text() if (root / "mode").exists() else ""
directory = Path.cwd()
args = sys.argv[1:]
assert "ZAVOD_TOKEN" not in os.environ


def record(*fields):
    with (root / "calls").open("a") as stream:
        print(json.dumps(fields), file=stream)


tool = Path(__file__).name
target = "/Berkanavt/kikimr/bin/kikimr"
options = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-A", "-l", "zavod"]
if tool == "ssh":
    # Only the generated adapter may confirm a transfer. Check the command
    # that would reach the reserved host without executing it.
    host, remote = args[-2:]
    node, = (node for node in json.loads((directory / "nodes.json").read_text()) if node["hostname"] == host)
    identity = node["identity"]
    digest = hashlib.sha256((directory / "ydbd").read_bytes()).hexdigest()
    assert shlex.split(remote)[-5:] == [identity["machine"], identity["account"], identity["address"],
                                       f"sudo rsync --server --ignore-times . {target}", digest]
elif tool == "rsync":
    assert args[-2:] == [str(directory / "ydbd"), "node2:" + target]
    assert "--rsh=./ssh -l zavod" in args
    os.execv("./ssh", ["./ssh", "-l", "zavod", "node2", "sudo rsync", "--server", ".", target])
elif tool == "ydbd_slice":
    assert args[:5] == ["--temp-dir", str(directory), "--yav-version", "", "update"]
    assert args[-4:] == ["--binary", str(directory / "ydbd"), "--ssh-user", "zavod"]
    assert Path(shutil.which("ssh")) == directory / "ssh"
    assert os.path.isabs(os.environ["ZAVOD_REAL_SSH"])
    assert (directory / "ydbd").read_bytes() == b"pinned binary"
    assert not (directory / "libiconv.so").exists()
    assert json.loads(Path(args[5]).read_text()) == json.loads((root / "slices/Pair.json").read_text())
    record("update", *args[6:-4])
    if mode == "error":
        sys.exit(1)
    subprocess.run(["ssh", *options, "node1", "sudo rsync", "--server", ".", target], check=True)
    if mode != "partial":
        subprocess.run(["ssh", *options, "node2", "sudo", "--preserve-env=SSH_AUTH_SOCK", "rsync",
                        "-avqW", "--del", "--no-o", "--no-g", "--rsh='ssh " + " ".join(options) + "'",
                        "node1:" + target, target], check=True)
    if mode == "failed":
        # A slice operation can ignore an SSH failure even after both copies.
        subprocess.run(["ssh", *options, "unreserved", "sudo service kikimr start"])
else:
    assert args[0::2][:3] == ["-e", "-d", "sql"]
    assert args[5] == "--file" and len(args) == 7
    assert Path.home() == directory
    query = Path(args[6])
    record(args[1], args[3], query.read_text())
    if query.name == "ready.sql":
        print(1)
        sys.exit(int(mode == "unready"))
    if mode == "excess":
        print("x" * 32768)
    if mode == "timeout":
        signal.pause()
    print(42)
    sys.exit(int(mode == "bad-query"))
