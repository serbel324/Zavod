"""Identity and runtime checks exclusively for dedicated cluster hosts."""
from ipaddress import ip_address
import json

from . import ssh_hosts


# Reused by every lifecycle operation. A changed SSH alias, account or
# private state directory must fail closed before any YDB operation.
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
    # Never bootstrap a machine during discovery. Only check for an existing slice.
    script = (ssh_hosts.PROBE_SCRIPT
              + '; binary=/Berkanavt/kikimr/bin/kikimr; test "$(id -u)" != 0 '
                '&& command -v rsync >/dev/null && command -v sudo >/dev/null '
                '&& test -f "$binary" && test ! -L "$binary" && test -r "$binary" && test -x "$binary" '
                '&& echo zavod-ydb-ready; exit 0')
    return ssh_hosts.monitor_command(host, script, REMOTE_OBSERVATION,
                                     host["expected_machine"] or "", host["expected_account"] or "")


def probe_host(host):
    if host.get("blocked"):
        return {"status": "host unavailable"}
    if host["cluster_id"] and not (host["expected_machine"] and host["expected_account"]):
        return {"status": "probe_failed", "error": "Missing cluster member identity"}
    return ssh_hosts.run_probe(ssh_command(host), read_identity)


def read_identity(result, lines, metrics):
    for line in lines:
        if line.startswith("zavod-identity "):
            try:
                observation = json.loads(line.split(" ", 1)[1])
                if all(isinstance(observation[key], str) and observation[key] for key in ("machine", "account", "address")):
                    ip_address(observation["address"])
                    result["identity"] = observation
            except (ValueError, KeyError, TypeError):
                pass
    result["ydb_ready"] = "zavod-ydb-ready" in metrics
