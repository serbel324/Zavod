"""Metrics-only SSH probes for shared build and test servers."""
import re

from .ssh_hosts import PROBE_SCRIPT, REMOTE_MACHINE, monitor_command, run_probe


# Builders only report a machine fingerprint to detect aliases.
BUILD_OBSERVATION = REMOTE_MACHINE + """
import os
import sys

try:
    print("zavod-machine " + machine_id(), flush=True)
except (OSError, ValueError):
    pass  # Metrics also work on builders without a Linux machine ID.

lock_dir = os.environ.get("ZAVOD_BUILD_HOST_LOCK_DIR")
if not lock_dir:
    lock_dir = os.path.expanduser("~/.zavod-build-hosts")
    home_stat = os.stat(os.path.dirname(lock_dir))
    if home_stat.st_uid != os.geteuid() or home_stat.st_mode & 0o022:
        sys.exit("Set ZAVOD_BUILD_HOST_LOCK_DIR to a private directory on a local filesystem")
    try:
        os.mkdir(lock_dir, 0o700)
    except FileExistsError:
        pass
observe = None
"""


def ssh_command(host):
    return monitor_command(host, PROBE_SCRIPT, BUILD_OBSERVATION)


def probe_host(host):
    return run_probe(ssh_command(host), read_machine)


def read_machine(result, lines, metrics):
    for line in lines:
        if match := re.fullmatch(r"zavod-machine ([0-9a-f]{64})", line):
            result["machine"] = match[1]
