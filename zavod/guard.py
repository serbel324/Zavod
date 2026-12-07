"""Stop a POSIX agent process group when the server closes its control pipe."""
import os
import signal
import subprocess
import sys
import threading


def main():
    with open(sys.argv[1], "rb") as prompt:
        child = subprocess.Popen(sys.argv[2:], stdin=prompt, start_new_session=True)
    # Main owns process reaping. The monitor also runs after an ungraceful server exit.
    exited = threading.Event()

    def monitor():
        os.read(0, 1)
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
        # A shell command can outlive the CLI at the head of the process group.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        exited.set()


if __name__ == "__main__":
    sys.exit(main())
