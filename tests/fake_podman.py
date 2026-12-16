"""Filesystem-backed container double for isolated cluster tests."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    assert "ZAVOD_TOKEN" not in os.environ
    _, local, operation, *args = sys.argv
    assert local == "--remote=false"
    root = Path(os.environ["FIXTURE_NODE"])
    container = root / "container"
    owner = container / "owner"
    if operation == "run":
        assert "--pull=never" in args
        container.mkdir()
        owner.write_text(args[args.index("--label") + 1].split("=")[1])
    elif operation == "container" and args[0] == "exists":
        return int(not container.exists())
    elif operation == "container" and args[0] == "inspect":
        print("immutable-id", owner.read_text())
    elif operation == "rm":
        assert args[-1] == "immutable-id"
        shutil.rmtree(container)
    elif operation == "logs":
        print("service log", root.name)
    elif operation == "exec":
        command = args[args.index("immutable-id") + 1:]
        work = container / "zavod"
        if command == ["mkdir", "/tmp/zavod"]:
            work.mkdir()
        elif command == ["sh", "-c", "cat > /tmp/zavod.json"]:
            (container / "config").write_bytes(sys.stdin.buffer.read())
        elif command[0] == "tar":
            return subprocess.call(command, cwd=work)
        else:
            if command[:2] == ["sh", "-c"] and command[2].startswith("touch /tmp/zavod-start "):
                command = ["sh", ".zavod/experiment", "start"]
            config = json.loads((container / "config").read_text())
            assert config["addresses"] == ["10.0.0.1", "10.0.0.2"]
            assert config["scenario"] == "read peer" and config["pass_condition"] == "pinned"
            env = dict(os.environ, NODE=str(config["index"]), BUS=str(root.parent), REVISION=config["revision"])
            return subprocess.call(command, cwd=work, env=env)
    else:
        raise AssertionError(operation)


if __name__ == "__main__":
    sys.exit(main())
