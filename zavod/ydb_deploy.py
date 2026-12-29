"""Update an installed YDB slice with a pinned binary, then run one YQL experiment."""
from contextlib import nullcontext
import hashlib
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep

from .protocol import Invalid, integer, validate_slice_name
from .ssh_hosts import read_output


UPDATE_TIMEOUT = 1200
READY_TIMEOUT = 120
QUERY_TIMEOUT = 300

# The adapter runs in new interpreters, possibly after a server update.
# Keep its complete local import tree from this process's startup.
SSH_PACKAGE = tuple((name, Path(__file__).with_name(name).read_bytes()) for name in (
    "__init__.py", "slice_ssh.py", "cluster_hosts.py", "ssh_hosts.py", "protocol.py", "guard.py",
))


def slice_settings(description, hosts):
    """The same single-file v1 description is used to provision and update a slice."""
    if not isinstance(description, dict) or "config" in description or not description.get("static_erasure"):
        raise Invalid("Expected a single-file ydbd_slice description with static_erasure")
    entries = description.get("hosts")
    if not isinstance(entries, list) or not entries:
        raise Invalid("Expected a nonempty list of YDB hosts")
    names = []
    for entry in entries:
        if not isinstance(entry, dict) or ("name" in entry) == ("host" in entry):
            raise Invalid("Each YDB host needs exactly one hostname")
        name = entry.get("host", entry.get("name"))
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}", name):
            raise Invalid("Expected a YDB hostname or SSH alias")
        if entry.get("storage", True) is not True:
            raise Invalid("Every selected host must run a YDB storage service")
        if description.get("process_profiles") or "storage_profile" in entry or "dynamic_profiles" in entry:
            raise Invalid("Process profiles are unsupported for scheduled updates")
        names.append(name)
    if len(set(names)) != len(names) or sorted(names) != sorted(hosts):
        raise Invalid("The YDB slice must list every dedicated cluster host exactly once and no other hosts")
    domains = description.get("domains")
    if not isinstance(domains, list) or len(domains) != 1 or not isinstance(domains[0], dict):
        raise Invalid("Expected one YDB domain")
    domain = domains[0]
    databases = domain.get("databases", [])
    if not isinstance(databases, list) or len(databases) > 1 or domain.get("bind_slots_to_numa_nodes"):
        raise Invalid("Use at most one experiment database without NUMA pinning")
    slots = integer(domain.get("dynamic_slots", 0), "dynamic slot count")
    if slots < 0 or (databases and (not slots or not isinstance(databases[0], dict))):
        raise Invalid("A tenant database requires dynamic slots")
    parts = [domain.get("domain_name")]
    if databases:
        parts.append(databases[0].get("name"))
    if any(not isinstance(part, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in parts):
        raise Invalid("Invalid YDB domain or database name")
    grpc = description.get("grpc") or {}
    grpc_config = description.get("grpc_config") or {}
    if not isinstance(grpc, dict) or not isinstance(grpc_config, dict):
        raise Invalid("Invalid YDB gRPC settings")
    port = integer(grpc.get("port", 2135), "gRPC port")
    if grpc.get("ssl_port") == port or grpc_config.get("port", port) != port:
        raise Invalid("Expected one unambiguous plaintext YDB gRPC port")
    if not 1 <= port <= 65535:
        raise Invalid("Invalid YDB gRPC port")
    components = ["kikimr=bin"]
    if slots:
        components.append("dynamic_slots")
    return "/" + "/".join(parts), port, components


def check_managed(bundle):
    if stat.S_ISLNK(bundle.parent.lstat().st_mode) or stat.S_ISLNK(bundle.lstat().st_mode):
        raise Invalid("Managed build directory changed")
    for name in ("revision", "sha256"):
        if not stat.S_ISREG((bundle / name).lstat().st_mode):
            raise Invalid(f"Expected a regular {name} file")


def verify_binary(bundle, revision, control, expected=None, destination=None):
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
        raise Invalid("Expected a full pinned Git revision")
    try:
        directory = stat.S_ISDIR(bundle.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        directory = False
    if not directory:
        raise Invalid(f"Stage the ydbd build for {revision} in {bundle} before scheduling this experiment")
    if not stat.S_ISREG((bundle / "ydbd").lstat().st_mode):
        raise Invalid("Expected a regular ydbd file")
    if (bundle / "revision").read_text().strip() != revision:
        raise Invalid("The staged ydbd build does not match the pinned revision")
    source = bundle / "ydbd"
    if not source.stat().st_size:
        raise Invalid("Expected a regular, nonempty ydbd binary")
    digest = hashlib.sha256()
    with source.open("rb") as original, (destination.open("xb") if destination else nullcontext()) as staged:
        while chunk := original.read(1024 * 1024):
            control.check()
            digest.update(chunk)
            if staged:
                staged.write(chunk)
    value = digest.hexdigest()
    if value != (bundle / "sha256").read_text().strip() or (expected and value != expected):
        raise Invalid("The staged ydbd checksum does not match the build manifest or selected artifact")
    return value


def stage_binary(directory, root, revision, control, *, bundle=None, expected=None):
    # Keep one immutable copy during fan-out. Never expose sibling libraries to ydbd_slice.
    binary = directory / "ydbd"
    digest = verify_binary(bundle or root / "revisions" / revision, revision, control, expected, binary)
    binary.chmod(0o755)
    (directory / "sha256").write_text(digest)
    return digest


def prepare(directory, job, snapshot, control, ydb_root):
    nodes = snapshot["nodes"]
    if (snapshot.get("deployment") != "ydb" or job["cluster"].get("deployment") != "ydb"
            or snapshot.get("repository") != job["repository"]
            or snapshot["revision"] != job["revision"] or snapshot["run"] != job["assignment"]["run"]
            or snapshot["slice"] != job["assignment"]["slice"]
            or job["cluster"].get("slice", snapshot["slice"]) != snapshot["slice"]
            or not snapshot.get("cluster_id") or snapshot["hosts"] != len(nodes)
            or any(node.get("cluster_id") != snapshot["cluster_id"] for node in nodes)):
        raise Invalid("Expected a dedicated YDB reservation for this revision")
    slice_name = validate_slice_name(snapshot["slice"])
    root = Path(ydb_root)
    if not root.is_absolute():
        raise Invalid("Set the YDB controller directory in Clusters → Controller settings")
    for tool in ("ydbd_slice", "ydb"):
        if not shutil.which(str(root / "bin" / tool)):
            raise Invalid(f"Install {tool} in {root / 'bin'}")
    ssh = shutil.which("ssh")
    rsync = shutil.which("rsync")
    if not ssh or not rsync:
        raise Invalid("Install SSH and rsync on the Zavod controller")
    try:
        description = json.loads((root / "slices" / (slice_name + ".json")).read_text())
    except json.JSONDecodeError as error:
        raise Invalid(f"Invalid YDB slice description ({error})") from None
    database, port, components = slice_settings(description, [node["hostname"] for node in nodes])
    if snapshot.get("artifact"):
        bundle = snapshot.get("bundle")
        if not bundle or bundle.name != snapshot["artifact"]:
            raise Invalid("Managed build directory changed")
        check_managed(bundle)
    digest = stage_binary(directory, root, job["revision"], control,
                          bundle=snapshot.get("bundle"), expected=snapshot.get("digest"))
    (directory / "nodes.json").write_text(json.dumps(nodes))
    config = directory / "slice.yaml"
    config.write_text(json.dumps(description, allow_nan=False))
    # ydbd_slice calls ssh directly and via rsync. Both must use the same
    # reservation checks, even when a host alias changes during a run.
    package = directory / "zavod"
    package.mkdir(mode=0o700)
    for name, content in SSH_PACKAGE:
        (package / name).write_bytes(content)
    wrapper = directory / "ssh"
    wrapper.write_text(f"""#!{sys.executable} -I
from pathlib import Path
import sys
directory = Path(__file__).resolve().parent
sys.path.insert(0, str(directory))
from zavod.slice_ssh import main
sys.exit(main(directory))
""")
    wrapper.chmod(0o700)
    env = {key: os.environ[key] for key in ("HOME", "USER", "SSH_AUTH_SOCK") if key in os.environ}
    env.setdefault("USER", "zavod")
    # No real SSH fallback, including on a noexec temporary filesystem.
    (directory / "rsync").symlink_to(os.path.abspath(rsync))
    env.update(PATH=str(directory), ZAVOD_REAL_SSH=os.path.abspath(ssh))
    if os.pathsep in str(directory) or shutil.which("ssh", path=env["PATH"]) != str(wrapper):
        raise Invalid("The temporary directory cannot run the YDB SSH adapter")
    update = [str(root / "bin/ydbd_slice"), "--temp-dir", str(directory), "--yav-version", "",
              "update", str(config), *components, "--binary", str(directory / "ydbd"), "--ssh-user", "zavod"]
    return update, env, root / "bin/ydb", database, port, digest


def run(control, directory, args, env, timeout, limit):
    with (
        control.command("probe", args, pass_fds=()) as (guard, fds, writer),
        subprocess.Popen(guard, pass_fds=fds, start_new_session=True, env=env, cwd=directory,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process,
    ):
        try:
            output = read_output(process, timeout, limit, operation=Path(args[0]).name)
        except subprocess.TimeoutExpired:
            raise Invalid(f"{Path(args[0]).name} timed out") from None
        finally:
            if process.returncode is None:
                writer.close()
    control.check()
    return {"exit_code": process.returncode, "output": output[-16384:]}


def sql(control, directory, client, node, database, port, query, timeout):
    address = ip_address(node["identity"]["address"])
    host = f"[{address}]" if address.version == 6 else str(address)
    # Never use the operator's active YDB profile or pass the query to a shell.
    args = [str(client), "-e", f"grpc://{host}:{port}", "-d", database, "sql", "--file", str(query)]
    return run(control, directory, args, {"HOME": str(directory), "PATH": os.defpath}, timeout, 16384)


def execute(job, snapshot, control, ydb_root):
    evidence = {"revision": job["revision"], "run": snapshot["run"], "ok": False}
    recovery = False
    try:
        with tempfile.TemporaryDirectory(prefix="zavod-ydb-") as tmp:
            directory = Path(tmp).resolve()
            update, env, client, database, port, digest = prepare(directory, job, snapshot, control, ydb_root)
            evidence.update(database=database, sha256=digest)
            recovery = True
            result = run(control, directory, update, env, UPDATE_TIMEOUT, 1024 * 1024)
            nodes = snapshot["nodes"]
            if (result["exit_code"] or (directory / "failed").exists()
                    or not all((directory / f"copied-{node['id']}").is_file() for node in nodes)):
                evidence["update"] = result
                raise Invalid("ydbd_slice update did not complete on every reserved host")
            evidence["update"] = {"exit_code": 0}
            ready = {}
            evidence["ready"] = ready
            check = directory / "ready.sql"
            check.write_text("SELECT 1;")
            deadline = monotonic() + READY_TIMEOUT
            for node in nodes:
                while True:
                    control.check()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise Invalid(f"YDB readiness timed out on host #{node['id']}")
                    probe = sql(control, directory, client, node, database, port, check, remaining)
                    ready[f"Host #{node['id']}"] = probe
                    if not probe["exit_code"]:
                        break
                    sleep(min(1, remaining))
            query = directory / "experiment.sql"
            query.write_text(job["request"])
            result = sql(control, directory, client, nodes[0], database, port, query, QUERY_TIMEOUT)
            evidence["query"] = result
            if result["exit_code"]:
                raise Invalid("YDB CLI could not confirm completion of the experiment query")
            recovery = False
            evidence["ok"] = True
    except (OSError, Invalid) as error:
        evidence["failure"] = str(error)
    except (ValueError, KeyError, TypeError) as error:
        evidence["failure"] = f"Invalid YDB configuration ({error})"
    if recovery:
        evidence["recovery_required"] = True
    return evidence
