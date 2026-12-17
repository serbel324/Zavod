"""Sent over verified SSH with REMOTE_IDENTITY and the deployment helpers."""
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
from time import monotonic, time


def operate(identity):
    run, phase, machine, account, address, image, store, sent, timeout, run_remaining = sys.argv[1:]
    # Charge SSH setup against both budgets, then use a monotonic clock. A
    # slow host clock must never extend the durations supplied by the server.
    origin = monotonic() - max(0, time() - float(sent))
    run_deadline = origin + float(run_remaining)
    deadline = min(origin + float(timeout), run_deadline)

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError(f"{phase} timed out")
        return seconds

    def verify_store():
        try:
            current = store_identity(remaining())
        except (KeyError, TypeError, ValueError, subprocess.SubprocessError):
            raise ValueError("Cannot verify Podman store") from None
        if current != store:
            raise ValueError("Podman store changed")

    directory = Path(os.environ.get("ZAVOD_CLUSTER_HOST_LOCK_DIR") or "~/.zavod-cluster-hosts").expanduser()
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

    upload = receive(remaining) if not image and phase in ("deploy", "prepare") else None
    # A disconnected session can still be launching a workload. Serialize even
    # across SSH connections, and leave the closed marker for late arrivals.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    name = "zavod-" + run
    cidfile = directory / (name + ".cid")
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    lock = os.fdopen(os.open(directory / (name + ".lock"), flags, 0o600), "r+")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lock.seek(0)
    state = lock.read()
    if phase == "cleanup":
        if not state:
            state = "closed"
            lock.write(state)
            lock.flush()
            os.fsync(lock.fileno())
            directory_fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    elif state:
        raise ValueError("Run closed")

    if not image:
        return bare_metal(directory, name, phase, lock, upload, remaining, run_deadline)

    # Only creation can bring a workload back after cleanup. All other
    # operations target a verified immutable ID and may race forced removal.
    if phase not in ("deploy", "cleanup"):
        lock.close()
    verify_store()

    def podman(*args, stdin=None, allowed=(0,), absent_id=None):
        # Drain the entire pipe while retaining only a bounded tail. Keep the
        # lock in the client too if this SSH session dies during a mutation.
        remaining()
        fds = () if lock.closed else (lock.fileno(),)
        with subprocess.Popen(["podman", "--remote=false", *args], pass_fds=fds, start_new_session=True,
                              stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if args[0] in ("exec", "logs") else subprocess.DEVNULL) as command:
            tail = b""
            found = False
            try:
                while select.select([command.stdout], [], [], remaining())[0]:
                    chunk = os.read(command.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    tail += chunk
                    if absent_id and absent_id.encode() in tail:
                        found = True
                    tail = tail[-4096:]
                command.wait(timeout=remaining())
            except (TimeoutError, subprocess.TimeoutExpired):
                try:
                    os.killpg(command.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if args[0] == "exec":
                    # Losing the exec client need not stop processes inside the
                    # container. Reconciliation still has to verify removal.
                    subprocess.run(["podman", "--remote=false", "kill", container], timeout=10,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise TimeoutError(f"{phase} timed out") from None
        output = tail.decode(errors="replace").strip()
        if command.returncode not in allowed:
            raise RuntimeError(f"podman {args[0]} exited {command.returncode}: {output}")
        if found:
            raise ValueError("Recorded container still present in Podman storage")
        return command.returncode, output

    def removal_record(container):
        return "closed\n" + json.dumps([run, store, container])

    def verify_cidfile(container):
        if not cidfile.exists():
            return
        recorded = cidfile.read_bytes()
        expected = container.encode()
        if recorded.strip() == expected:
            return
        # Podman may create the labelled container but leave an empty or
        # short initial write. Only finish that prefix under the cleanup
        # lock, before any removal target has been recorded.
        if phase != "cleanup" or state != "closed" or not expected.startswith(recorded):
            raise ValueError("Container ownership mismatch")
        fd = os.open(cidfile, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r+b") as receipt:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise ValueError("Invalid container ID file")
            if receipt.read() != recorded:
                raise ValueError("Container ownership mismatch")
            receipt.write(expected[len(recorded):])
            receipt.flush()
            os.fsync(fd)

    def confirm_removal(container):
        # A hidden libpod database can make both the name and ID disappear.
        # Include the underlying container store in the immutable ID lookup.
        podman("container", "exists", "--external", container, allowed=(1,))
        verify_store()
        # Podman may leave --cidfile behind even after successful removal.
        if cidfile.exists():
            if cidfile.read_text().strip() != container:
                raise ValueError("Container ownership mismatch")
            cidfile.unlink()
        return ""

    if phase == "deploy":
        lifetime = int(run_deadline - monotonic())
        if lifetime < 1:
            raise TimeoutError("Experiment deadline exceeded")
        podman("run", "-d", "--pull=never", "--network=host", "--http-proxy=false", "--image-volume=ignore",
               f"--timeout={lifetime}", "--log-driver=k8s-file", "--log-opt=max-size=1mb",
               "--name", name, "--cidfile", str(cidfile), "--label", "zavod.run=" + run,
               "--entrypoint", "/bin/sh", image, "-c",
               "while [ ! -f /tmp/zavod-start ]; do sleep 1; done; "
               "cd /tmp/zavod && touch /tmp/zavod-started && exec sh .zavod/experiment start")
        lock.close()
    elif phase == "cleanup" and podman("container", "exists", name, allowed=(0, 1))[0] == 1:
        if state == "closed" and not cidfile.exists():
            verify_store()
            return ""
        # The durable record only identifies the intended removal target.
        # Podman may have removed the cidfile before we lost the response.
        if not state.startswith("closed\n"):
            raise ValueError("Recorded container missing from Podman store")
        recorded_run, recorded_store, container = json.loads(state.split("\n", 1)[1])
        if (recorded_run, recorded_store) != (run, store):
            raise ValueError("Container ownership mismatch")
        # Some Podman versions report an external lookup error as absence.
        # Require a successful storage enumeration on this uncertain path.
        podman("ps", "--external", "--all", "--quiet", "--no-trunc", absent_id=container)
        return confirm_removal(container)

    _, record = podman("container", "inspect", "--format", '{{.ID}} {{index .Config.Labels "zavod.run"}}', name)
    container, owner = record.split()
    if owner != run:
        raise ValueError("Container ownership mismatch")
    verify_cidfile(container)
    # Use the immutable ID for mutations, even if the name is reassigned.
    if phase == "cleanup":
        # Persist the verified target before rm can lose its acknowledgement.
        # Finish a torn append only for a matching target, keeping the same
        # locked inode and the closed fence intact.
        target = removal_record(container)
        if not target.startswith(state):
            raise ValueError("Container ownership mismatch")
        lock.write(target[len(state):])
        lock.flush()
        os.fsync(lock.fileno())
        podman("rm", "--force", "--volumes", container)
        return confirm_removal(container)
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
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    print(json.dumps({"run": sys.argv[1], "phase": sys.argv[2], "output": output}))
    return 0
