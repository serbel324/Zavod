"""Shared SSH transport, metrics and scheduling for independent host monitors."""
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
import os
import re
import selectors
import shlex
import subprocess
import threading
import time

from .guard import guarded_command
from .protocol import Invalid, integer, nonempty


CHECK_INTERVAL = 60
CHECK_TIMEOUT = 8
REMOTE_CHECK_TIMEOUT = 6
CHECK_WORKERS = 4
OUTPUT_LIMIT = 8192
PROBE_MARKER = "zavod-host-v1"
# The SSH login directory is the default working directory. POSIX df uses a
# single data row with available KiB and capacity immediately before the mount.
PROBE_SCRIPT = (
    "export LC_ALL=C; "
    rf"""printf '{PROBE_MARKER}\n%s\n' "$(uptime 2>/dev/null)"; """
    "df -Pk . 2>/dev/null | awk 'NR == 2 && match($0, /[[:space:]]-?[0-9]+[[:space:]]+[0-9]+%[[:space:]]/) "
    "{ print substr($0, RSTART, RLENGTH) }'"
)

REMOTE_MACHINE = """
import hashlib
from pathlib import Path
import re

def machine_id():
    machine = Path("/etc/machine-id").read_text().strip().lower()
    if not re.fullmatch("[0-9a-f]{32}", machine) or int(machine, 16) == 0:
        raise ValueError("Missing machine identity")
    return hashlib.sha256(machine.encode()).hexdigest()
"""

REMOTE_GUARD = """
import fcntl
import os
import signal
import stat
import subprocess
import sys

timeout, script = sys.argv[1:3]
uid = os.geteuid()
if not os.path.isabs(lock_dir):
    sys.exit("Host monitoring requires an absolute lock directory")

# Keep one inode across SSH sessions, including after a session with a stalled
# probe ends. The directory must be private and persist on a local filesystem.
lock_dir = lock_dir.rstrip("/") or "/"
try:
    directory = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
except OSError as error:
    sys.exit("Cannot open host monitoring directory " + lock_dir + ": " + error.strerror)
try:
    directory_stat = os.fstat(directory)
    if directory_stat.st_uid != uid or directory_stat.st_mode & 0o077:
        sys.exit("Host monitoring requires an account-private directory: " + lock_dir)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    lock_fd = os.open("probe.lock", flags, 0o600, dir_fd=directory)
finally:
    os.close(directory)
with os.fdopen(lock_fd, "rb") as lock:
    lock_stat = os.fstat(lock.fileno())
    if lock_stat.st_uid != uid or not stat.S_ISREG(lock_stat.st_mode):
        sys.exit("Invalid host monitoring lock in " + lock_dir)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("A previous monitoring check is still running on this SSH account")

    if observe:
        observe(lock_dir)

    # Keep the lock in the metrics processes. A process blocked in kernel I/O
    # can keep running after SIGKILL and must exclude subsequent checks.
    with subprocess.Popen(["/bin/sh", "-c", script], pass_fds=(lock.fileno(),),
                          start_new_session=True) as probe:
        try:
            sys.exit(probe.wait(timeout=float(timeout)))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(probe.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            sys.exit("Remote monitoring check timed out after " + timeout + " seconds")
"""


def host_values(data):
    name = nonempty(data.get("name"), "Name")
    if len(name) > 100 or not name.isprintable():
        raise Invalid("Enter a printable name of up to 100 characters")
    hostname = nonempty(data.get("hostname"), "SSH host")
    # OpenSSH may expand the destination in local proxy commands from the server's SSH config.
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}", hostname):
        try:
            if "%" in hostname:
                raise ValueError
            IPv6Address(hostname)
        except ValueError:
            raise Invalid("Enter a hostname, IP address, or SSH config alias") from None
    user = data.get("ssh_user")
    if user is not None:
        if not isinstance(user, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", user):
            raise Invalid("Enter a valid SSH user or leave it blank to use the SSH default")
    port = data.get("port")
    if port is not None and not 1 <= integer(port, "SSH port") <= 65535:
        raise Invalid("SSH port must be between 1 and 65535")
    return name, hostname, user, port


def host_key(hostname):
    # SSH users and ports do not make a machine safe to share.
    hostname = hostname.lower().rstrip(".")
    try:
        address = ip_address(hostname)
    except ValueError:
        return hostname
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(address)


def ssh_transport(host, *, log_level=None):
    command = ["ssh", "-T", "-a", "-x", "-S", "none",
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "ConnectTimeout=5", "-o", "ClearAllForwardings=yes", "-o", "Tunnel=no",
               "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none"]
    if log_level:
        command.extend(("-o", f"LogLevel={log_level}"))
    if host["ssh_user"] is not None:
        command.extend(("-l", host["ssh_user"]))
    if host["port"] is not None:
        command.extend(("-p", str(host["port"])))
    return [*command, "--", host["hostname"]]


def monitor_command(host, script, observation, *args):
    # SSH passes the command through the login shell. The Python source stays
    # on one line for csh, and the metrics script still runs under /bin/sh.
    remote = shlex.join(("exec", "python3", "-I", "-c", f"exec({observation + REMOTE_GUARD!r})",
                         str(REMOTE_CHECK_TIMEOUT), script, *args))
    # Keep client warnings from obscuring the remote error on a failed check.
    return [*ssh_transport(host, log_level="ERROR"), remote]


def read_output(process, timeout, limit, *, operation="SSH check"):
    output, _ = read_streams(process, timeout, limit, operation=operation)
    return output


def read_streams(process, timeout, limit, *, operation="SSH check"):
    output = bytearray()
    diagnostics = bytearray()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, output)
        if process.stderr is not None:
            selector.register(process.stderr, selectors.EVENT_READ, diagnostics)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (events := selector.select(remaining)):
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in events:
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                key.data.extend(chunk)
                if len(output) + len(diagnostics) > limit:
                    raise Invalid(f"{operation} produced too much output")
    process.wait(timeout=max(0, deadline - time.monotonic()))
    return output.decode(errors="replace").strip(), diagnostics.decode(errors="replace").strip()


def run_probe(ssh, read_observation):
    env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
    try:
        with (
            guarded_command("probe", ssh) as (command, guard_fds, writer),
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             pass_fds=guard_fds, start_new_session=True, env=env) as process,
        ):
            try:
                output, diagnostics = read_streams(process, CHECK_TIMEOUT, OUTPUT_LIMIT)
            finally:
                if process.returncode is None:
                    writer.close()
    except subprocess.TimeoutExpired:
        return {"status": "ssh_failed", "error": f"SSH check timed out after {CHECK_TIMEOUT} seconds"}
    except (OSError, Invalid) as error:
        return {"status": "probe_failed", "error": str(error)}
    lines = output.splitlines()
    # A failed metrics check can still reveal a conflicting SSH alias.
    marker = lines.index(PROBE_MARKER) if PROBE_MARKER in lines else len(lines)
    metrics = lines[marker + 1:]
    result = {}
    read_observation(result, lines[:marker], metrics)
    if process.returncode or marker == len(lines):
        # SSH warnings are not a monitoring response or a reason for a missing one.
        if process.returncode:
            lines.extend(diagnostics.splitlines())
        error = "\n".join(line for line in lines if not line.startswith(("zavod-machine ", "zavod-identity ")))
        if process.returncode == 255:
            return {**result, "status": "ssh_failed", "error": error[-1000:] or "SSH connection failed"}
        return {**result, "status": "probe_failed", "error": error[-1000:] or "Host did not return the monitoring response"}

    result.update(status="connected", uptime=metrics[0].strip()[:250] if metrics else "")
    if len(metrics) > 1 and (disk := re.fullmatch(r"\s*(-?\d{1,20})\s+(\d{1,10})%\s*", metrics[1], re.ASCII)):
        result.update(disk_available_kib=int(disk[1]), disk_used_percent=int(disk[2]))
    return result


@dataclass
class HostCheck:
    config: dict
    due: float = 0
    sample: dict | None = None


class HostMonitor:
    """Keep the latest sample per connection. Call state methods under the service condition."""

    def __init__(self, changed, notify, is_closing, hosts, kind, probes):
        self.kind = kind
        self.probes = probes
        self.changed = changed
        self.notify = notify
        self.is_closing = is_closing
        self.running = {}
        self.hosts = {}
        self.configure(hosts)
        self.workers = [threading.Thread(target=self.run, name=f"{kind}-host-check-{index}")
                        for index in range(CHECK_WORKERS)]

    def start(self):
        for worker in self.workers:
            worker.start()

    def join(self):
        for worker in self.workers:
            worker.join()

    def probe_settings(self, config):
        if self.kind == "build":
            return config["hostname"], config["ssh_user"], config["port"]
        # Display metadata can change without affecting SSH, membership or identity checks.
        return {key: value for key, value in config.items() if key not in ("name", "version")}

    def configure(self, hosts):
        checks = {}
        for config in hosts:
            host = config["id"]
            previous = self.hosts.get(host)
            if previous and self.probe_settings(previous.config) == self.probe_settings(config):
                # Keep the running check and cached sample, but publish the latest metadata.
                previous.config = config
                checks[host] = previous
            else:
                checks[host] = HostCheck(config)
        self.hosts = checks

    def snapshot(self):
        return [{**check.config, **(check.sample or {"status": "pending"}),
                 "checking": self.running.get(host) is check} for host, check in self.hosts.items()]

    def refresh(self, host):
        check = self.hosts.get(host)
        if check is None:
            raise Invalid(f"No matching {self.kind} host")
        if self.running.get(host) is not check:
            check.due = 0

    def next_check(self):
        while not self.is_closing():
            check = min((check for host, check in self.hosts.items() if host not in self.running),
                        key=lambda candidate: candidate.due, default=None)
            if check is None:
                self.changed.wait()
                continue
            delay = check.due - time.monotonic()
            if delay <= 0:
                return check
            self.changed.wait(delay)
        return None

    def run(self):
        while True:
            with self.changed:
                check = self.next_check()
                if check is None:
                    return
                config = check.config
                host = config["id"]
                self.running[host] = check
                self.notify()
            sample = self.probes.probe_host(config)
            with self.changed:
                del self.running[host]
                # If the connection changed while SSH ran, the new entry has its own check due.
                if self.hosts.get(host) is check:
                    check.sample = {**sample, "checked_at": int(time.time())}
                    check.due = time.monotonic() + CHECK_INTERVAL
                    self.notify(host, sample)
                else:
                    self.notify()
