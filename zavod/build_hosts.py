"""SSH health checks for saved build hosts."""
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
import json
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
PROBE_MARKER = "zavod-build-host-v1"
# The SSH login directory is the default working directory. POSIX df uses a
# single data row with available KiB and capacity immediately before the mount.
PROBE_SCRIPT = (
    "export LC_ALL=C; "
    rf"""printf '{PROBE_MARKER}\n%s\n' "$(uptime 2>/dev/null)"; """
    "df -Pk . 2>/dev/null | awk 'NR == 2 && match($0, /[[:space:]]-?[0-9]+[[:space:]]+[0-9]+%[[:space:]]/) "
    "{ print substr($0, RSTART, RLENGTH) }'"
)

# Shared by the monitoring probe and every lifecycle operation. A changed
# SSH alias, account or private state directory must fail closed on recovery.
REMOTE_IDENTITY = """
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

def identity(directory, initialize=False):
    machine = Path("/etc/machine-id").read_text().strip().lower()
    if not re.fullmatch("[0-9a-f]{32}", machine) or int(machine, 16) == 0:
        raise ValueError("Missing machine identity")
    account = Path(directory) / "account-id"
    if initialize and not account.exists():
        with account.open("x") as stream:
            stream.write(uuid.uuid4().hex)
    token = account.read_text()
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Invalid account identity")
    return dict(machine=hashlib.sha256(machine.encode()).hexdigest(),
                account=hashlib.sha256(f"{os.geteuid()}:{token}".encode()).hexdigest(),
                address=os.environ["SSH_CONNECTION"].split()[2])
"""

REMOTE_STORE = """
import hashlib
import json
from pathlib import Path
import subprocess

def store_identity(timeout):
    output = subprocess.check_output(["podman", "--remote=false", "info", "--format", "json"],
                                     stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    info = json.loads(output)
    store = info["store"]
    graph = Path(store["graphRoot"])
    runtime = Path(store["runRoot"])
    driver = store["graphDriverName"]
    if not graph.is_absolute() or not runtime.is_absolute() or not driver:
        raise ValueError("Invalid Podman store")
    # Detect a new filesystem mounted at the same path. The runtime directory
    # itself can be recreated on reboot, so only bind its location.
    stat = graph.stat()
    values = [str(graph.resolve()), stat.st_dev, stat.st_ino, str(runtime.resolve()), driver,
              store.get("transientStore"), info["host"].get("databaseBackend")]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()
"""

REMOTE_GUARD = REMOTE_IDENTITY + """
import fcntl
import os
import signal
import stat
import subprocess
import sys

timeout, script = sys.argv[1:]
uid = os.geteuid()
configured_dir = os.environ.get("ZAVOD_BUILD_HOST_LOCK_DIR")
lock_dir = configured_dir or os.path.expanduser("~/.zavod-build-hosts")
if not os.path.isabs(lock_dir):
    sys.exit("Build host monitoring requires an absolute lock directory")
if not configured_dir:
    home_stat = os.stat(os.path.dirname(lock_dir))
    if home_stat.st_uid != uid or home_stat.st_mode & 0o022:
        sys.exit("Set ZAVOD_BUILD_HOST_LOCK_DIR to a private directory on a local filesystem")
    try:
        os.mkdir(lock_dir, 0o700)
    except FileExistsError:
        pass

# Keep one inode across SSH sessions, including after a session with a stalled
# probe ends. The directory must be private and persist on a local filesystem.
lock_dir = lock_dir.rstrip("/") or "/"
try:
    directory = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
except OSError as error:
    sys.exit("Cannot open build host monitoring directory " + lock_dir + ": " + error.strerror)
try:
    directory_stat = os.fstat(directory)
    if directory_stat.st_uid != uid or directory_stat.st_mode & 0o077:
        sys.exit("Build host monitoring requires an account-private directory: " + lock_dir)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    lock_fd = os.open("probe.lock", flags, 0o600, dir_fd=directory)
finally:
    os.close(directory)
with os.fdopen(lock_fd, "rb") as lock:
    lock_stat = os.fstat(lock.fileno())
    if lock_stat.st_uid != uid or not stat.S_ISREG(lock_stat.st_mode):
        sys.exit("Invalid build host monitoring lock in " + lock_dir)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("A previous monitoring check is still running on this SSH account")

    try:
        observation = identity(lock_dir, initialize=True)
    except (OSError, ValueError, KeyError, IndexError):
        pass  # Ordinary monitoring also supports hosts without a Linux machine ID.
    else:
        print("zavod-identity " + json.dumps(observation), flush=True)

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


def ssh_transport(host):
    command = ["ssh", "-T", "-a", "-x", "-S", "none",
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "ConnectTimeout=5", "-o", "ClearAllForwardings=yes", "-o", "Tunnel=no",
               "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none"]
    if host["ssh_user"] is not None:
        command.extend(("-l", host["ssh_user"]))
    if host["port"] is not None:
        command.extend(("-p", str(host["port"])))
    return [*command, "--", host["hostname"]]


def ssh_command(host):
    script = PROBE_SCRIPT
    if image := host.get("cluster_image"):
        store = REMOTE_STORE + '\nprint("zavod-store", store_identity(None))'
        script += ("; test \"$(id -u)\" != 0 && python3 -I -c " + shlex.quote(f"exec({store!r})")
                   + " 2>/dev/null && podman --remote=false image exists " + shlex.quote(image)
                   + " && echo zavod-image-ready; exit 0")
    elif host.get("cluster_image") == "":
        # A lingering user manager keeps services alive between SSH sessions.
        script += ('; unset DBUS_SESSION_BUS_ADDRESS; export XDG_RUNTIME_DIR=/run/user/$(id -u); '
                   'test "$(id -u)" != 0 && command -v tar >/dev/null '
                   '&& test "$(loginctl show-user "$(id -u)" -p Linger --value)" = yes '
                   '&& systemctl --user show -p Version >/dev/null '
                   '&& systemd-run --user --quiet --collect --wait --property=ExitType=cgroup /bin/true '
                   '&& echo zavod-bare-metal-ready; exit 0')
    # SSH passes the command through the login shell. The Python source stays
    # on one line for csh, and the metrics script still runs under /bin/sh.
    remote = shlex.join(("exec", "python3", "-I", "-c", f"exec({REMOTE_GUARD!r})",
                         str(REMOTE_CHECK_TIMEOUT), script))
    return [*ssh_transport(host), remote]


def read_output(process, timeout, limit):
    output = bytearray()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0 and selector.select(remaining):
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                process.wait(timeout=max(0, deadline - time.monotonic()))
                return output.decode(errors="replace").strip()
            output.extend(chunk)
            if len(output) > limit:
                raise Invalid("SSH check produced too much output")
    raise subprocess.TimeoutExpired(process.args, timeout)


def probe_host(host):
    env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
    try:
        with (
            guarded_command("probe", ssh_command(host)) as (command, guard_fds, writer),
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             pass_fds=guard_fds, start_new_session=True, env=env) as process,
        ):
            try:
                output = read_output(process, CHECK_TIMEOUT, OUTPUT_LIMIT)
            finally:
                if process.returncode is None:
                    writer.close()
    except subprocess.TimeoutExpired:
        return {"status": "ssh_failed", "error": f"SSH check timed out after {CHECK_TIMEOUT} seconds"}
    except (OSError, Invalid) as error:
        return {"status": "probe_failed", "error": str(error)}
    if process.returncode == 255:
        return {"status": "ssh_failed", "error": output[-1000:] or "SSH connection failed"}
    lines = output.splitlines()
    if process.returncode or PROBE_MARKER not in lines:
        return {"status": "probe_failed", "error": output[-1000:] or "Host did not return the monitoring response"}

    metrics = lines[lines.index(PROBE_MARKER) + 1:]
    result = {"status": "connected", "uptime": metrics[0].strip()[:250] if metrics else ""}
    if len(metrics) > 1 and (disk := re.fullmatch(r"\s*(-?\d{1,20})\s+(\d{1,10})%\s*", metrics[1], re.ASCII)):
        result.update(disk_available_kib=int(disk[1]), disk_used_percent=int(disk[2]))
    for line in lines[:lines.index(PROBE_MARKER)]:
        if line.startswith("zavod-identity "):
            try:
                observation = json.loads(line.split(" ", 1)[1])
                if all(isinstance(observation[key], str) and observation[key] for key in ("machine", "account", "address")):
                    ip_address(observation["address"])
                    result["identity"] = observation
            except (ValueError, KeyError, TypeError):
                pass
    if host.get("cluster_image"):
        for line in metrics:
            if "identity" in result and (match := re.fullmatch(r"zavod-store ([0-9a-f]{64})", line)):
                result["identity"]["store"] = match[1]
        result["image_ready"] = "zavod-image-ready" in metrics and "store" in result.get("identity", {})
    elif host.get("cluster_image") == "":
        result["bare_metal_ready"] = "zavod-bare-metal-ready" in metrics
    return result


@dataclass
class HostCheck:
    config: dict
    due: float = 0
    sample: dict | None = None


class BuildHostMonitor:
    """Keep the latest sample per connection. Call state methods under the service condition."""

    def __init__(self, changed, notify, is_closing, hosts):
        self.changed = changed
        self.notify = notify
        self.is_closing = is_closing
        self.running = {}
        self.hosts = {}
        self.configure(hosts)
        self.workers = [threading.Thread(target=self.run, name=f"build-host-check-{index}")
                        for index in range(CHECK_WORKERS)]

    def start(self):
        for worker in self.workers:
            worker.start()

    def join(self):
        for worker in self.workers:
            worker.join()

    def configure(self, hosts):
        checks = {}
        for config in hosts:
            host = config["id"]
            previous = self.hosts.get(host)
            checks[host] = previous if previous and previous.config == config else HostCheck(config)
        self.hosts = checks

    def snapshot(self):
        return [{**check.config, **(check.sample or {"status": "pending"}),
                 "checking": self.running.get(host) is check} for host, check in self.hosts.items()]

    def refresh(self, host):
        check = self.hosts.get(host)
        if check is None:
            raise Invalid("No matching build host")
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
                host = check.config["id"]
                self.running[host] = check
                self.notify()
            sample = probe_host(check.config)
            with self.changed:
                del self.running[host]
                # If the connection changed while SSH ran, the new entry has its own check due.
                if self.hosts.get(host) is check:
                    check.sample = {**sample, "checked_at": int(time.time())}
                    check.due = time.monotonic() + CHECK_INTERVAL
                self.notify()
