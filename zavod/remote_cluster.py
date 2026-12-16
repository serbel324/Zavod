"""Sent over verified SSH with REMOTE_IDENTITY. Never run repository code on the login host."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def operate(identity):
    run, phase, machine, account, address, image = sys.argv[1:]
    directory = Path(os.environ.get("ZAVOD_BUILD_HOST_LOCK_DIR") or "~/.zavod-build-hosts").expanduser()
    if not directory.is_absolute() or directory.is_symlink() or os.geteuid() == 0:
        raise ValueError("Invalid execution account")
    info = directory.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Invalid execution directory")
    observation = identity(directory)
    if (observation["machine"], observation["account"]) != (machine, account):
        raise ValueError("SSH identity changed")

    if phase != "cleanup" and address != observation["address"]:
        raise ValueError("Host address changed")

    # A disconnected session can still be launching Podman. Serialize even
    # across SSH connections, and leave the closed marker for late arrivals.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    name = "zavod-" + run
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    lock = os.fdopen(os.open(directory / (name + ".lock"), flags, 0o600), "r+")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lock.seek(0)
    if phase == "cleanup":
        if not lock.read():
            lock.write("closed")
            lock.flush()
            os.fsync(lock.fileno())
            directory_fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    elif lock.read():
        raise ValueError("Run closed")

    def podman(*args, stdin=None, allowed=(0,)):
        # Drain the entire pipe while retaining only a bounded tail. Keep the
        # lock in the client too if this SSH session dies during a mutation.
        with subprocess.Popen(["podman", "--remote=false", *args], pass_fds=(lock.fileno(),),
                              stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if args[0] in ("exec", "logs") else subprocess.DEVNULL) as command:
            tail = b""
            while chunk := command.stdout.read(8192):
                tail = (tail + chunk)[-4096:]
        output = tail.decode(errors="replace").strip()
        if command.returncode not in allowed:
            raise RuntimeError(f"podman {args[0]} exited {command.returncode}: {output}")
        return command.returncode, output

    if phase == "deploy":
        podman("run", "-d", "--pull=never", "--network=host", "--http-proxy=false", "--image-volume=ignore",
               "--timeout=1800", "--log-driver=k8s-file", "--log-opt=max-size=1mb",
               "--name", name, "--label", "zavod.run=" + run,
               "--entrypoint", "/bin/sh", image, "-c",
               "while [ ! -f /tmp/zavod-start ]; do sleep 1; done; "
               "cd /tmp/zavod && touch /tmp/zavod-started && exec sh .zavod/experiment start")
    elif phase == "cleanup" and podman("container", "exists", name, allowed=(0, 1))[0] == 1:
        return ""

    _, record = podman("container", "inspect", "--format", '{{.ID}} {{index .Config.Labels "zavod.run"}}', name)
    container, owner = record.split()
    if owner != run:
        raise ValueError("Container ownership mismatch")
    # Use the immutable ID for mutations, even if the name is reassigned.
    if phase == "cleanup":
        podman("rm", "--force", "--volumes", container)
        podman("container", "exists", container, allowed=(1,))
        return ""
    if phase == "logs":
        return podman("logs", "--tail", "50", container)[1]

    def execute(*args, stdin=None):
        return podman("exec", "-i", "--workdir", "/tmp/zavod", container, *args, stdin=stdin)[1]

    if phase == "deploy":
        podman("exec", container, "mkdir", "/tmp/zavod")
        return execute("tar", "-xf", "-", stdin=sys.stdin.buffer)
    if phase == "prepare":
        execute("sh", "-c", "cat > /tmp/zavod.json", stdin=sys.stdin.buffer)
    if phase == "start":
        return execute("sh", "-c", "touch /tmp/zavod-start && "
                       "while [ ! -f /tmp/zavod-started ]; do sleep 1; done")
    if phase == "scenario":
        code, output = podman("exec", "--workdir", "/tmp/zavod", container,
                              "sh", ".zavod/experiment", phase, allowed=(0, 1))
        return {"exit_code": code, "output": output}
    return execute("sh", ".zavod/experiment", phase)


def main(identity):
    try:
        output = operate(identity)
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    print(json.dumps({"run": sys.argv[1], "phase": sys.argv[2], "output": output}))
    return 0
