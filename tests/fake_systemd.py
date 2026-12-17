"""Isolated user-manager double. Launch real workers in disposable process groups."""
import os
from pathlib import Path
import signal
import subprocess
import sys
from time import monotonic, sleep


def supervise(unit, lifetime, command):
    child = subprocess.Popen(command, start_new_session=True)
    (unit / "running").touch()
    deadline = monotonic() + lifetime
    try:
        while child.poll() is None and not (unit / "stop").exists() and monotonic() < deadline:
            sleep(0.02)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        (unit / "inactive").touch()
        expired = unit.parent / "expired"
        if expired.exists() and monotonic() >= deadline:
            expired.write_text(unit.name)


def main():
    root = Path(os.environ["FIXTURE_NODE"])
    tool = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if args[0] == "supervise":
        supervise(Path(args[1]), float(args[2]), args[3:])
        return
    if (root / "offline").exists():
        sys.exit(1)
    if tool == "loginctl":
        print("yes")
        return
    assert "--user" in args
    if tool == "systemd-run":
        assert "--property=ExitType=cgroup" in args
        if args[-1] == "/bin/true":
            return
        assert "--property=KillMode=control-group" in args and "--property=KillSignal=SIGKILL" in args
        unit = root / next(arg.split("=")[1] for arg in args if arg.startswith("--unit="))
        unit.mkdir()
        (unit / "description").write_text(next(arg.split("=")[1] for arg in args if arg.startswith("--description=")))
        lifetime = next(arg.split("=")[-1] for arg in args if arg.startswith("--property=RuntimeMaxSec="))
        seconds = int(lifetime[:-2]) / 1000
        assert 0 < seconds <= 1800
        (unit / "lifetime").write_text(str(seconds))
        # Keep test failures bounded even if the server never cleans up.
        subprocess.Popen([sys.executable, __file__, "supervise", str(unit), str(min(seconds, 30)), *args[-4:]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        while not (unit / "running").exists():
            sleep(0.01)
    elif args[-1] == "Version":
        print("Version=252")
    else:
        unit = root / args[-1]
        if "stop" in args:
            (unit / "stop").touch()
            while not (unit / "inactive").exists():
                sleep(0.01)
        elif not unit.exists() or (unit / "inactive").exists() or (unit / "hidden").exists():
            print("LoadState=not-found\nActiveState=inactive")
        else:
            print("LoadState=loaded\nTransient=yes\nActiveState=active")
            print("Description=" + (unit / "description").read_text())


if __name__ == "__main__":
    main()
