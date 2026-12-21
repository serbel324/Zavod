"""Transport adapter for the trusted ydbd_slice binary update command."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from . import cluster_hosts, ssh_hosts


BINARY = "/Berkanavt/kikimr/bin/kikimr"
# Match and discard ydbd_slice's options. Never pass them to OpenSSH.
SLICE_OPTIONS = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-A", "-l", "zavod"]

# Check and execute in one SSH session, with stdin still connected to rsync.
REMOTE = cluster_hosts.REMOTE_IDENTITY + f"""
import stat
import subprocess
import sys

machine, account, address, command, expected = sys.argv[1:]
directory = Path(os.environ.get("ZAVOD_CLUSTER_HOST_LOCK_DIR") or "~/.zavod-cluster-hosts").expanduser()
if not directory.is_absolute() or os.geteuid() == 0:
    sys.exit("Invalid cluster account")
info = directory.lstat()
if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
    sys.exit("Invalid cluster host directory")
observed = identity(directory)
if (observed["machine"], observed["account"], observed["address"]) != (machine, account, address):
    sys.exit("Reserved cluster host identity changed")
if not expected:
    os.execl("/bin/sh", "sh", "-c", command)

binary = Path("{BINARY}")
if not stat.S_ISREG(binary.lstat().st_mode):
    sys.exit("Expected an installed YDB binary")
result = subprocess.run(["/bin/sh", "-c", command])
if result.returncode:
    sys.exit(result.returncode)
digest = hashlib.sha256()
with binary.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
if digest.hexdigest() != expected or not os.access(binary, os.X_OK):
    sys.exit("Installed YDB binary verification failed")
"""


def destination(directory, arguments):
    if arguments[:len(SLICE_OPTIONS)] == SLICE_OPTIONS:
        arguments = arguments[len(SLICE_OPTIONS):]
    elif arguments[:2] == ["-l", "zavod"]:  # Local rsync for a peer.
        arguments = arguments[2:]
    else:
        raise ValueError("Unexpected ydbd_slice SSH options")
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    hostname, *command = arguments
    nodes = json.loads((directory / "nodes.json").read_text())
    members = {node["hostname"]: node for node in nodes}
    if (hostname not in members or len(members) != len(nodes) or ":" in hostname
            or not members[hostname].get("cluster_id")
            or any(node["cluster_id"] != members[hostname]["cluster_id"] for node in nodes)):
        raise ValueError("Expected a dedicated host in this reservation")
    return members[hostname], min(members), command


def service_command(command):
    if command in ("sudo mkdir -p /Berkanavt/kikimr/bin", "sudo service kikimr start", "sudo service kikimr stop"):
        return command
    # Slot assignments come from the operator's private slice description.
    if re.fullmatch(r'sudo sh -c "if \[ -x /sbin/start \]; +then start kikimr-multi slot=[0-9]+ '
                    r'tenant=/[\w.-]+/[\w.-]+(?: [a-z_]+=[0-9]+)+; +else systemctl start kikimr-multi@[0-9]+; fi"',
                    command):
        return command
    if re.fullmatch(r"""sudo sh -c 'mkdir -p /Berkanavt/kikimr_[0-9]+/logs; sudo chown syslog /Berkanavt/kikimr_[0-9]+/logs; """
                    r"""touch /Berkanavt/kikimr_[0-9]+/env.txt; /bin/echo -e "tenant=/[\w.-]+/[\w.-]+(?:\\n[a-z_]+=[0-9]+)+" """
                    r"""> /Berkanavt/kikimr_[0-9]+/slot_cfg;'""", command):
        return command
    # Slice stops every slot, even unused ones. A failed stop is safe only
    # when the same service manager confirms this slot is inactive.
    stop = re.fullmatch(r'sudo sh -c "if \[ -x /sbin/stop \]; +then stop kikimr-multi slot=([0-9]+); '
                        r' +else systemctl stop kikimr-multi@\1; fi"', command)
    if stop:
        unit = f"kikimr-multi@{stop[1]}.service"
        return (command + " || { test ! -x /sbin/stop && "
                f"state=$(systemctl show --property=ActiveState --value {unit}) "
                '&& test "$state" = inactive; }')
    raise ValueError("Unexpected ydbd_slice service command")


def receiver_command(arguments):
    # GNU rsync passes "sudo rsync" as one argument. Openrsync splits it.
    if arguments[:1] == ["sudo rsync"]:
        arguments = ["sudo", "rsync", *arguments[1:]]
    if (arguments[:3] != ["sudo", "rsync", "--server"] or arguments[-2:] != [".", BINARY]
            or not all(re.fullmatch(r"-[a-zA-Z.]+|--(?:delete(?:-before|-during)?|dirs|log-format=X)", option)
                       for option in arguments[3:-2])):
        raise ValueError("Expected a binary transfer to the YDB service path")
    # The receiver decides whether size and mtime alone can skip a file.
    # Distinct builds can have identical metadata.
    return shlex.join([*arguments[:3], "--ignore-times", *arguments[3:]])


def run(directory):
    node, hub, arguments = destination(directory, sys.argv[1:])
    host = node["hostname"]
    if arguments[:2] == ["sudo", "--preserve-env=SSH_AUTH_SOCK"]:
        # Upstream asks each peer to pull from the hub with a forwarded
        # agent. Push the exact same staged file over our own verified SSH.
        expected = ["sudo", "--preserve-env=SSH_AUTH_SOCK", "rsync", "-avqW", "--del", "--no-o", "--no-g",
                    "--rsh='ssh " + " ".join(SLICE_OPTIONS) + "'", f"{hub}:{BINARY}", BINARY]
        if host == hub or arguments != expected:
            raise ValueError("Unexpected ydbd_slice peer transfer")
        command = ["rsync", "-avqLW", "--no-o", "--no-g", "--rsh=./ssh -l zavod", "--rsync-path=sudo rsync",
                   str(directory / "ydbd"), f"{host}:{BINARY}"]
        upload = False  # The nested SSH call records the transfer.
    else:
        upload = len(arguments) != 1
        expected = ""
        if upload:
            script = receiver_command(arguments)
            expected = (directory / "sha256").read_text().strip()
            if not re.fullmatch("[0-9a-f]{64}", expected):
                raise ValueError("Invalid YDB binary digest")
        else:
            script = service_command(arguments[0])
        observed = node["identity"]
        remote = shlex.join(("exec", "python3", "-I", "-c", f"exec({REMOTE!r})",
                             observed["machine"], observed["account"], observed["address"], script, expected))
        ssh = os.environ["ZAVOD_REAL_SSH"]
        if not os.path.isabs(ssh):
            raise ValueError("Expected an absolute path to OpenSSH")
        command = [ssh, *ssh_hosts.ssh_transport(node)[1:], remote]
    result = subprocess.run(command, cwd=directory)
    if result.returncode:
        raise ValueError(f"YDB operation on {host} exited {result.returncode}")
    if upload:
        (directory / f"copied-{node['id']}").touch()


def main(directory: Path):
    # Some slice operations ignore their child's exit status. Preserve
    # failures across all invocations, including retries, for the caller.
    failed = directory / "failed"
    if failed.exists():
        return 1
    try:
        run(directory)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        failed.touch()
        print(error, file=sys.stderr)
        return 1
