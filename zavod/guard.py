"""Stop a turn's POSIX command group when the server closes its control pipe."""
import os
import signal
import subprocess
import sys
import threading


def main():
    control_fd = int(sys.argv[1])
    child = subprocess.Popen(sys.argv[2:], start_new_session=True)
    # Main owns process reaping. The monitor also runs after an ungraceful server exit.
    exited = threading.Event()

    def monitor():
        os.read(control_fd, 1)
        try:
            os.killpg(child.pid, signal.SIGTERM)
            if not exited.wait(2):
                os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    threading.Thread(target=monitor, daemon=True).start()
    try:
        return child.wait()
    finally:
        # A hook or shell command can outlive the leader of the process group.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        exited.set()


if __name__ == "__main__":
    sys.exit(main())
