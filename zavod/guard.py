"""Stop a turn's POSIX command group when the server closes its control pipe."""
import os
import select
import signal
import subprocess
import sys
import threading


def main():
    control_fd = int(sys.argv[1])
    is_git = sys.argv[2] == "git"
    # Keep cancellation available until all writers of Git's captured output finish.
    # A hook can retain a pipe even after Git itself exits.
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
        stdout, stderr = child.communicate()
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
    if is_git:
        sys.stdout.buffer.write(stdout)
        sys.stderr.buffer.write(stderr)
    return child.returncode


if __name__ == "__main__":
    sys.exit(main())
