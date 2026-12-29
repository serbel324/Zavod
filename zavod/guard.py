"""Stop a POSIX command group when the server closes its control pipe."""
from contextlib import contextmanager
import os
from pathlib import Path
import select
import selectors
import signal
import subprocess
import sys
import threading


@contextmanager
def guarded_command(kind, args, *, pass_fds=()):
    # Only the server holds the write end. Cancellation and server death both
    # signal EOF, including when either races with starting the guard.
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        # Isolate -c so the command's working directory cannot supply guard imports.
        command = [sys.executable, "-I", "-c", _GUARD_SOURCE, str(reader.fileno()), kind, *args]
        yield command, (*pass_fds, reader.fileno()), writer


def forward_git_output(child, control_fd):
    # A hook in another session can retain a pipe after both Git and its group
    # exit. Control EOF must end the drain even if that pipe never becomes ready.
    with selectors.DefaultSelector() as selector:
        selector.register(control_fd, selectors.EVENT_READ)
        selector.register(child.stdout, selectors.EVENT_READ, sys.stdout.buffer)
        selector.register(child.stderr, selectors.EVENT_READ, sys.stderr.buffer)
        while len(selector.get_map()) > 1:
            for key, _ in selector.select():
                if key.fd == control_fd:
                    return
                chunk = os.read(key.fd, 64 * 1024)
                if chunk:
                    key.data.write(chunk)
                    # Interactive Git commands acknowledge input before reading the next command.
                    key.data.flush()
                else:
                    selector.unregister(key.fd)


def main():
    control_fd = int(sys.argv[1])
    kind = sys.argv[2]
    is_git = kind == "git"
    stream = subprocess.PIPE if is_git else None
    try:
        child = subprocess.Popen(sys.argv[3:], start_new_session=True, stdout=stream, stderr=stream)
    except OSError as error:
        print(error, file=sys.stderr)
        return 127  # Keep a launch failure distinct from the child's exit status 1.
    # Main owns process reaping. The monitor also runs after an ungraceful server exit.
    exited = threading.Event()

    def monitor():
        os.read(control_fd, 1)
        if exited.is_set():
            return
        try:
            if kind == "probe":
                # The probe's deadline also bounds cleanup of SSH proxies.
                os.killpg(child.pid, signal.SIGKILL)
                return
            os.killpg(child.pid, signal.SIGTERM)
            if not exited.wait(2):
                os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    threading.Thread(target=monitor, daemon=True).start()
    try:
        # Closing these pipes can abandon a detached writer. The Popen context
        # still waits for the direct child before the guard releases the turn lock.
        with child:
            if is_git:
                forward_git_output(child, control_fd)
    finally:
        # Agents own their descendants. Git hooks may launch independent notifications
        # on ordinary completion. EOF here also catches cancellation racing with exit.
        control = select.poll()
        control.register(control_fd, select.POLLIN)
        if not is_git or control.poll(0):
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        exited.set()
    return child.returncode


if __name__ == "__main__":
    sys.exit(main())
else:
    # A self-update can replace this file while any worker is launching a command.
    # Keep every launch on the running server's version until restart.
    _GUARD_SOURCE = Path(__file__).read_text(encoding="utf-8")
