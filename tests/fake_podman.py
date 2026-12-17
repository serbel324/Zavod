"""Filesystem-backed container double for isolated cluster tests."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys


def main():
    assert "ZAVOD_TOKEN" not in os.environ
    _, local, operation, *args = sys.argv
    assert local == "--remote=false"
    root = Path(os.environ["FIXTURE_NODE"])
    store = root / "alternate" if (root / "alternate").exists() else root
    container = store / "container"
    owner = container / "owner"
    if operation == "info":
        assert args == ["--format", "json"]
        print(json.dumps({"host": {}, "store": {"graphRoot": str(store), "runRoot": str(root),
                                                "graphDriverName": "fixture"}}))
    elif operation == "image":
        return int(args == ["exists", "missing"])
    elif operation == "run":
        assert "--pull=never" in args
        container.mkdir()
        owner.write_text(args[args.index("--label") + 1].split("=")[1])
        cidfile = Path(args[args.index("--cidfile") + 1])
        # Podman can report success after creating the file but failing to write the ID.
        cidfile.write_text("" if (root / "quota-full").exists() else "immutable-id")
        (container / "cidfile").write_text(str(cidfile))
        (container / "lifetime").write_text(next(arg.split("=")[1] for arg in args if arg.startswith("--timeout=")))
    elif operation == "ps":
        assert "--external" in args and "--no-trunc" in args
        if (root / "storage-error").exists():
            return 125
        if container.exists() or (store / "hidden").exists():
            print("immutable-id")
            # The target can fall outside the retained output tail.
            for index in range(70):
                print(f"{index:064x}")
    elif operation == "container" and args[0] == "exists":
        if (root / "storage-error").exists():
            return 1
        if "--external" in args and (store / "hidden").exists():
            assert args[-1] == "immutable-id"
            return 0
        return int(not container.exists())
    elif operation == "container" and args[0] == "inspect":
        print("immutable-id", owner.read_text())
    elif operation in ("kill", "rm"):
        assert args[-1] == "immutable-id"
        if operation == "rm" and (root / "interrupt-before-rm").exists():
            return 125
        if (container / "worker").exists():
            os.kill(int((container / "worker").read_text()), signal.SIGKILL)
            (container / "worker").unlink()
            (root / "stopped").write_text(operation)
        if operation == "rm":
            # Older Podman leaves --cidfile behind. Removal can also be
            # interrupted after the container disappears from the store.
            cidfile = Path((container / "cidfile").read_text())
            shutil.rmtree(container)
            if (root / "interrupt-rm").exists():
                return 125
            if not (root / "keep-cidfile").exists():
                cidfile.unlink()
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
        elif command[-1] == "scenario" and (root / "silent").exists():
            # Like an in-container process, this worker survives client death.
            worker = subprocess.Popen([sys.executable, "-c", "import signal; signal.alarm(20); signal.pause()"],
                                      start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (container / "worker").write_text(str(worker.pid))
            with (root / "silent").open("w") as ready:
                ready.write("running")
            return worker.wait()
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
