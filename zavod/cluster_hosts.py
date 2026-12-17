"""Identity and runtime checks exclusively for dedicated cluster hosts."""
from ipaddress import ip_address
import json
import re
import shlex

from . import ssh_hosts


# Reused by every lifecycle operation. A changed SSH alias, account or
# private state directory must fail closed even during cleanup.
REMOTE_IDENTITY = ssh_hosts.REMOTE_MACHINE + """
import json
import os
import uuid

def identity(directory, initialize=False):
    machine = machine_id()
    account = Path(directory) / "account-id"
    if initialize and not account.exists():
        with account.open("x") as stream:
            stream.write(uuid.uuid4().hex)
    token = account.read_text()
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Invalid account identity")
    return dict(machine=machine, account=hashlib.sha256(f"{os.geteuid()}:{token}".encode()).hexdigest(),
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

REMOTE_OBSERVATION = REMOTE_IDENTITY + """
import sys

# An operator provisions this directory only on dedicated machines. Never
# create it through a potentially mistaken SSH alias.
lock_dir = os.environ.get("ZAVOD_CLUSTER_HOST_LOCK_DIR") or os.path.expanduser("~/.zavod-cluster-hosts")
machine, account = sys.argv[3:]
if machine and machine_id() != machine:
    sys.exit("Cluster host identity changed")

def observe(directory):
    observation = identity(directory, initialize=not machine)
    if machine and (observation["machine"], observation["account"]) != (machine, account):
        sys.exit("Cluster host identity changed")
    print("zavod-identity " + json.dumps(observation), flush=True)
"""


def ssh_command(host):
    script = ssh_hosts.PROBE_SCRIPT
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
    return ssh_hosts.monitor_command(host, script, REMOTE_OBSERVATION,
                                     host["expected_machine"] or "", host["expected_account"] or "")


def probe_host(host):
    if host.get("blocked"):
        return {"status": "host unavailable"}
    if host["cluster_image"] is not None and not (host["cluster_id"] and host["expected_machine"]
                                                  and host["expected_account"]):
        return {"status": "probe_failed", "error": "Missing cluster member identity"}
    return ssh_hosts.run_probe(ssh_command(host), lambda *args: read_identity(host, *args))


def read_identity(host, result, lines, metrics):
    for line in lines:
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
