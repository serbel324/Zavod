"""Stop a turn's POSIX command group when the server closes its control pipe."""
import os
import select
import selectors
import signal
import subprocess
import sys
import threading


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
                else:
                    selector.unregister(key.fd)


def main():
    control_fd = int(sys.argv[1])
    is_git = sys.argv[2] == "git"
    stream = subprocess.PIPE if is_git else None
    child = subprocess.Popen(sys.argv[3:], start_new_session=True, stdout=stream, stderr=stream)
    # Main owns process reaping. The monitor also runs after an ungraceful server exit.
    exited = threading.Event()

    def monitor():
        os.read(control_fd, 1)
        if exited.is_set():
            return
        try:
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
