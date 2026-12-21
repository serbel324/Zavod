"""Local stand-in for both YDB controller tools. Never connect to a host."""
import json
import os
from pathlib import Path
import shutil
import signal
import sys


root = Path(__file__).parents[1]
mode = (root / "mode").read_text() if (root / "mode").exists() else ""
directory = Path.cwd()
args = sys.argv[1:]
assert "ZAVOD_TOKEN" not in os.environ


def record(*fields):
    with (root / "calls").open("a") as stream:
        print(json.dumps(fields), file=stream)


if Path(__file__).name == "ydbd_slice":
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
    if mode == "failed":
        (directory / "failed").touch()
    for node in json.loads((directory / "nodes.json").read_text()):
        (directory / f"copied-{node['id']}").touch()
        if mode == "partial":
            break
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
