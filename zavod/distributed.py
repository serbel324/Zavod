"""Bounded, sequential SSH operations for one durable reservation."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from time import monotonic, time

from .cluster_hosts import REMOTE_IDENTITY, REMOTE_STORE
from .protocol import Invalid
from .ssh_hosts import read_output, ssh_transport


REMOTE = (REMOTE_IDENTITY + REMOTE_STORE + Path(__file__).with_name("remote_bare_metal.py").read_text()
          + Path(__file__).with_name("remote_cluster.py").read_text()
          + "\nsys.exit(main(identity))")
RUN_TIMEOUT = 1800


def remote(control, snapshot, node, phase, timeout, *, run_remaining=RUN_TIMEOUT, stdin=subprocess.DEVNULL):
    # Never open an SSH session for a shared host or a pre-separation snapshot.
    if not snapshot.get("cluster_id") or node.get("cluster_id") != snapshot["cluster_id"]:
        raise Invalid("The host is not assigned to the reserved cluster")
    observed = node["identity"]
    bare = snapshot.get("deployment", "podman") == "bare-metal"
    if bare != (snapshot["image"] == ""):
        raise Invalid("Inconsistent reserved deployment")
    if not bare and not observed.get("store"):
        raise Invalid("Missing reserved Podman store identity")
    script = shlex.join(("exec", "python3", "-I", "-c", f"exec({REMOTE!r})", snapshot["run"], phase,
                         observed["machine"], observed["account"], observed["address"], snapshot["image"],
                         observed.get("store", ""), str(time()), str(timeout), str(run_remaining)))
    command = [*ssh_transport(node), script]
    env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
    try:
        with (
            control.command("probe", command, pass_fds=()) as (guard, fds, writer),
            subprocess.Popen(guard, pass_fds=fds, start_new_session=True, env=env, stdin=stdin,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process,
        ):
            try:
                output = read_output(process, timeout, 32 * 1024)
            finally:
                if process.returncode is None:
                    writer.close()
    except subprocess.TimeoutExpired:
        raise Invalid(f"{phase} timed out") from None
    control.check()
    if process.returncode == 255:
        raise Invalid("SSH connection failed")
    try:
        response = json.loads(output.splitlines()[-1])
        if process.returncode:
            raise Invalid(response["error"])
        if response["run"] != snapshot["run"] or response["phase"] != phase:
            raise Invalid("Unexpected remote acknowledgement")
        return response["output"]
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        raise Invalid("Missing remote acknowledgement") from None


def execute(job, snapshot, control):
    deadline = monotonic() + RUN_TIMEOUT
    nodes = snapshot["nodes"]
    evidence = {f"Host #{node['id']}": {} for node in nodes}
    topology = {"revision": job["revision"], "run": snapshot["run"], "scenario": job["request"],
                "pass_condition": job["pass_condition"], "addresses": [node["identity"]["address"] for node in nodes]}

    def invoke(index, phase, **options):
        record = evidence[f"Host #{nodes[index]['id']}"]
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise Invalid("Experiment deadline exceeded")
            output = remote(control, snapshot, nodes[index], phase, min(600, remaining),
                            run_remaining=remaining, **options)
            if phase == "scenario":
                record[phase] = {"ok": output["exit_code"] == 0, **output}
            else:
                record[phase] = {"ok": True, "output": output}
        except (Invalid, OSError) as error:
            record[phase] = {"ok": False, "error": str(error)}
            raise

    outcome = "inconclusive"
    try:
        with tempfile.TemporaryFile() as archive:
            result = control.run("git", ["git", "--no-replace-objects", "archive", "--format=tar", job["revision"]],
                                 cwd=job["repository"], pass_fds=(), timeout=120, stdout=archive,
                                 stderr=subprocess.DEVNULL)
            if result.returncode:
                raise Invalid("Cannot archive the pinned commit")
            for index in range(len(nodes)):
                archive.seek(0)
                invoke(index, "deploy", stdin=archive)
        for index in range(len(nodes)):
            with tempfile.TemporaryFile() as config:
                config.write(json.dumps({**topology, "index": index}).encode())
                config.seek(0)
                invoke(index, "prepare", stdin=config)
        for phase in ("start", "ready"):
            for index in range(len(nodes)):
                invoke(index, phase)
        invoke(0, "scenario")
        outcome = None
        if not evidence[f"Host #{nodes[0]['id']}"]["scenario"]["ok"]:
            outcome = "fail"
            evidence["failure"] = "The coordinator reported a failed assertion."
    except (Invalid, OSError, subprocess.TimeoutExpired) as error:
        evidence["failure"] = str(error)
    for index in range(len(nodes)):
        try:
            invoke(index, "logs")
        except (Invalid, OSError):
            pass
    return outcome, evidence
