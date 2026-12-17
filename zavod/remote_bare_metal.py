"""Bare-metal lifecycle helpers sent with remote_cluster.py over verified SSH."""
import fcntl
import os
from pathlib import Path
import select
import shutil
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep


# A transient user service owns each phase, including descendants which start
# new sessions. Never inherit SSH or user-manager credentials in the workload.
WORKER = """
import fcntl
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).parent
phase = sys.argv[1]
env = dict(PATH=os.defpath, HOME=str(root), TMPDIR=str(root / "tmp"), ZAVOD_CONFIG=str(root / "zavod.json"))
# Even a delayed systemd launch after a lost response must respect cleanup.
with root.with_suffix(".lock").open("rb") as lock:
    fcntl.flock(lock, fcntl.LOCK_SH)
    if lock.read():
        sys.exit(1)
    # Keep a liveness witness independent of the user manager's unit list.
    owner = root.with_suffix(".owner").open("rb")
    fcntl.flock(owner, fcntl.LOCK_SH)
    child = subprocess.Popen(["/bin/sh", ".zavod/experiment", phase], cwd=root / "source", env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    (root / (phase + ".started")).touch()

tail = b""
while True:
    chunk = os.read(child.stdout.fileno(), 65536)
    if not chunk:
        break
    tail = (tail + chunk)[-4096:]
    tmp = root / (phase + ".tmp")
    tmp.write_bytes(tail)
    tmp.replace(root / (phase + ".log"))
result = root / (phase + ".result")
result.write_text(str(child.wait()))
result.replace(root / (phase + ".exit"))
"""


def receive(remaining):
    # A stalled upload must not hold the launch/cleanup fence.
    stream = tempfile.TemporaryFile()
    while select.select([sys.stdin], [], [], remaining())[0]:
        chunk = os.read(sys.stdin.fileno(), 65536)
        if not chunk:
            stream.seek(0)
            return stream
        stream.write(chunk)
    raise TimeoutError("Upload timed out")


def restore_directory_access(path, parent_fd=None):
    info = os.stat(path, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o700 == 0o700:
        return
    mode = stat.S_IMODE(info.st_mode) | 0o700
    if not hasattr(os, "O_PATH"):
        os.chmod(path, mode, dir_fd=parent_fd, follow_symlinks=False)
        return
    # Linux O_PATH pins even a mode-000 directory without read access.
    # Use its procfs handle because fchmod rejects O_PATH descriptors.
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError("Directory changed during cleanup")
        os.chmod(f"/proc/self/fd/{fd}", mode)
    finally:
        os.close(fd)


def remove_workspace(root):
    try:
        shutil.rmtree(root)
    except PermissionError:
        # Repair each directory before fwalk needs to open it for reading.
        restore_directory_access(root)
        for _, children, _, fd in os.fwalk(root, topdown=True, follow_symlinks=False):
            for child in children:
                restore_directory_access(child, fd)
        shutil.rmtree(root)


def bare_metal(directory, name, phase, lock, upload, remaining, run_deadline):
    root = directory / name
    owner = directory / (name + ".owner")
    os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
    os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.geteuid()}"

    def command(*args, stdin=subprocess.DEVNULL):
        timeout = remaining() if args[0] == "tar" else min(10, remaining())
        result = subprocess.run(args, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout, pass_fds=() if lock.closed else (lock.fileno(),))
        if result.returncode:
            raise RuntimeError(f"{args[0]} exited {result.returncode}")
        return result.stdout.decode()

    def workspace_id(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Invalid run directory")
        return f"{name}-{info.st_dev}-{info.st_ino}"

    def sync_directory():
        directory_fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def staging_path(receipt):
        return directory / f"{name}.init-{os.fstat(receipt.fileno()).st_ino}"

    if phase == "deploy":
        # Persist the exclusive receipt first so even an interrupted write
        # identifies the empty staging directory. Publish only after fsync.
        with owner.open("x") as receipt:
            sync_directory()
            staging = staging_path(receipt)
            staging.mkdir(mode=0o700)
            receipt.write(workspace_id(staging))
            receipt.flush()
            os.fsync(receipt.fileno())
            if os.path.lexists(root):
                raise ValueError("Run directory already exists")
            staging.rename(root)
            sync_directory()
        (root / "source").mkdir()
        (root / "tmp").mkdir()
        (root / "worker.py").write_text(WORKER)
        return command("tar", "-xf", "-", "-C", str(root / "source"), stdin=upload)

    try:
        token = owner.read_text()
    except FileNotFoundError:
        if phase != "cleanup":
            raise
        # A missing receipt alone cannot establish that no workload exists.
        token = None

    def verified_workspace():
        try:
            current = workspace_id(root)
        except FileNotFoundError:
            if phase == "cleanup":
                return False
            raise
        if current != token:
            raise ValueError("Run directory ownership mismatch")
        return True

    def unit(step):
        return f"{name}-{step}.service"

    def status(step):
        output = command("systemctl", "--user", "show", "-p", "LoadState,ActiveState,Description,Transient", unit(step))
        fields = dict(line.split("=", 1) for line in output.splitlines())
        if fields.get("LoadState") == "not-found" and fields.get("ActiveState") == "inactive":
            return "inactive"
        if (not token or fields.get("LoadState") != "loaded" or fields.get("Transient") != "yes"
                or fields.get("Description") != token):
            raise ValueError("Service ownership mismatch")
        return fields.get("ActiveState")

    verified_workspace()
    if phase == "cleanup":
        for step in ("scenario", "ready", "start", "prepare"):
            if status(step) != "inactive":
                command("systemctl", "--user", "stop", unit(step))
                if status(step) != "inactive":
                    raise RuntimeError("Service cleanup incomplete")
        if token is not None:
            with owner.open("rb") as receipt:
                try:
                    fcntl.flock(receipt, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Bare-metal worker still running") from None
                if verified_workspace():
                    remove_workspace(root)
                else:
                    # An unpublished directory never contains workload data.
                    try:
                        staging_path(receipt).rmdir()
                    except FileNotFoundError:
                        pass
            owner.unlink()
        return ""

    def output(step):
        try:
            return (root / (step + ".log")).read_bytes().decode(errors="replace").strip()
        except FileNotFoundError:
            return ""

    if phase == "logs":
        return output("start")

    def check_service():
        if status("start") != "active" or (root / "start.exit").exists():
            raise RuntimeError("Bare-metal service exited")

    if phase == "prepare":
        with (root / "zavod.json").open("xb") as config:
            shutil.copyfileobj(upload, config)
    elif phase != "start":
        check_service()
    # The foreground service outlives startup. All other phases have the
    # shorter operation deadline even if the SSH client disappears.
    lifetime = run_deadline - monotonic() if phase == "start" else remaining()
    if lifetime < 0.001:
        raise TimeoutError("Experiment deadline exceeded")
    command("systemd-run", "--user", "--quiet", "--collect", "--unit=" + unit(phase),
            "--description=" + token, "--property=Type=exec", "--property=ExitType=cgroup",
            "--property=KillMode=control-group", "--property=KillSignal=SIGKILL",
            f"--property=RuntimeMaxSec={int(lifetime * 1000)}ms", sys.executable, "-I", str(root / "worker.py"), phase)
    lock.close()
    # Wait outside the fence so cancellation can stop a silent phase.
    result = root / (phase + (".started" if phase == "start" else ".exit"))
    while not result.exists():
        if status(phase) != "active" and not result.exists():
            raise RuntimeError(f"{phase} stopped without a result")
        sleep(min(0.2, remaining()))
    if phase != "prepare":
        check_service()
    if phase == "start":
        return ""
    code = int(result.read_text())
    text = output(phase)
    if phase == "scenario" and code in (0, 1):
        return {"exit_code": code, "output": text}
    if code:
        raise RuntimeError(f"{phase} exited {code}: {text}")
    return text
