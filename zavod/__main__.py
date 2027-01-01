"""Command-line client for the Zavod agent harness."""
import argparse
import http.client
import json
import os
from pathlib import Path
import shlex
import sys
from time import gmtime, strftime, time
import urllib.error
import urllib.request
import urllib.parse
import webbrowser

from .protocol import AGENT_ROLES, DEPLOYMENTS, MODEL_FIELDS, cluster_request, integer, nonempty


DEFAULT_URL = "http://127.0.0.1:8765"
MERGE_REASON_LIMIT = 120


def default_url():
    return os.environ.get("ZAVOD_URL", DEFAULT_URL)


def read_token(token_file=None):
    token = os.environ.get("ZAVOD_TOKEN")
    if token:
        return token
    path = token_file or Path(os.environ.get("ZAVOD_TOKEN_FILE", "~/.local/state/zavod/token")).expanduser()
    return path.read_text().strip()


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--url", default=default_url())
    cli.add_argument("--token-file", type=Path)
    cli.add_argument("--json", action="store_true", help="Machine-readable output")
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name, help_text, task=False):
        sub = commands.add_parser(name, help=help_text)
        if task:
            sub.add_argument("task", type=int)
        return sub

    command("ui", "Open the authenticated web client in your browser")
    command("repos", "List registered checkout paths")
    command("add-repo", "Register a checkout on the server").add_argument("path")
    repo_help = "Registered path on the server or unique checkout name"
    command("remove-repo", "Unregister a checkout and pause its queued work").add_argument("repo", help=repo_help)
    for name in ("draft", "edit"):
        sub = command(name, "Create a draft" if name == "draft" else "Update a draft", name == "edit")
        if name == "draft":
            sub.add_argument("title", nargs="?", help="Derived from the description if omitted or blank")
            sub.add_argument("--repo", help=repo_help)
        else:
            sub.add_argument("--title", help="Set a title or pass an empty string to derive it from the description")
        sub.add_argument("--description")
        sub.add_argument("--criteria", help="Acceptance criteria")
        sub.add_argument("--priority", type=int, help="Higher priorities run first (default 0)")
        sub.add_argument("--revision", help="Base branch, tag or commit (blank uses main at submission)")
        sub.add_argument("--branch", help="Task branch as area/component/feature (blank generates a name)")
        sub.add_argument("--design", action=argparse.BooleanOptionalAction, default=None,
                         help="Require a design review before implementation")
        sub.add_argument("--human-design-review", action=argparse.BooleanOptionalAction, default=None,
                         help="Require a human to approve the design after automated review")
        sub.add_argument("--human-code-review", action=argparse.BooleanOptionalAction, default=None,
                         help="Pause for human approval before each automated code review")
        sub.add_argument("--experiments", action=argparse.BooleanOptionalAction, default=None,
                         help="Allow scheduled experiments for this task (enabled by default)")
        sub.add_argument("--auto-merge", action=argparse.BooleanOptionalAction, default=None,
                         help="Merge the reviewed task automatically after code approval")
    submit = command("submit", "Submit a draft for scheduling", True)
    submit.add_argument("--priority", type=int, help="Override the saved draft priority")
    submit.add_argument("--revision", help="Override the saved base revision")
    submit.add_argument("--auto-merge", action=argparse.BooleanOptionalAction, default=None,
                        help="Override the draft's automatic merge setting")
    command("enable-auto-merge", "Merge an active task automatically after code approval", True)
    priority = command("priority", "Change an active task's priority without interrupting running turns")
    priority.add_argument("task", metavar="TASK_ID", type=int, help="ID of an active task")
    priority.add_argument("priority", metavar="VALUE", type=int,
                          help="Signed 64-bit integer. Higher values run first. Running turns continue.")
    listing = command("list", "List tasks")
    listing.add_argument("--repo", help=repo_help)
    listing.add_argument("--include-merged", action="store_true", help="Include tasks already merged")
    listing.add_argument("--needs-attention", action="store_true",
                         help="Show only tasks with failed turns or turns waiting for input")
    command("show", "Show a task, its issues and turns", True)
    command("cleanup-worktree", "Retry safe worktree removal for a merged task, keeping its branch", True)
    command("delete", "Delete a task and its history, interrupting its turns", True)
    command("jobs", "List turns and outcomes").add_argument("--repo", help=repo_help)
    command("chat", "Read the task thread or the global helper chat").add_argument("task", type=int, nargs="?")
    helper = command("helper", "Ask the instance helper for assistance")
    helper.add_argument("message")
    helper.add_argument("--task", type=int, help="Include this task in the conversation")
    helper.add_argument("--repo", help=repo_help)
    reply = command("reply", "Answer waiting agents or ask the helper", True)
    reply.description = ("Use --job and --attempt together to answer one pending question. "
                         "Omit both to answer all waiting agents or ask the helper if none are waiting.")
    reply.add_argument("message")
    reply.add_argument("--job", metavar="TURN_ID", action="append",
                       help="The waiting_input turn's id in the turns list from show TASK")
    reply.add_argument("--attempt", action="append", help="The same turn's attempts value from show TASK")
    review = command("review-design", "Decide a pending human design review", True)
    review.add_argument("job", metavar="TURN_ID", type=int)
    review.add_argument("decision", choices=("approve", "changes"))
    review.add_argument("--message", help="Feedback required when requesting changes")
    review = command("review-code", "Submit a human review of a task comparison", True)
    review.add_argument("decision", choices=("approve", "changes"))
    target = review.add_mutually_exclusive_group()
    target.add_argument("--job", type=int, help="Required for a pending human code review")
    target.add_argument("--delivery-version", type=int, help="Required for a manual delivery, from show TASK")
    review.add_argument("--base", required=True, help="Full base commit ID")
    review.add_argument("--revision", required=True, help="Full reviewed commit ID")
    review.add_argument("--message", help="Review summary")
    review.add_argument("--comment", dest="comments", action="append", type=json.loads,
                        help="Repeatable JSON object with path, side, line, optional end_line and message")
    command("issue", "Open a blocking issue as the human", True).add_argument("message")
    for name in ("resolve", "dismiss"):
        sub = command(name, f"Record a human decision to {name} an issue", True)
        sub.add_argument("issue", type=int)
        sub.add_argument("reason")
    experiment = command("experiment", "Test a delivered revision locally or on a dedicated YDB cluster", True)
    experiment.add_argument("scenario", help="Local test instructions or literal YQL for --deployment ydb")
    experiment.add_argument("--pass-condition", required=True)
    experiment.add_argument("--revision", help="Require this full delivered commit ID when scheduling")
    experiment.add_argument("--deployment", choices=DEPLOYMENTS,
                            help="Update the installed YDB binary for this revision and run YQL. Data persists.")
    experiment.add_argument("--slice", help="Require a specific YDB slice name")
    experiment.add_argument("--min-hosts", type=int, help="Minimum YDB cluster size (default 1)")
    experiment.add_argument("--label", action="append", help="Required YDB cluster capability (repeatable)")
    build = command("build", "Request a managed ydbd-release artifact")
    build.add_argument("repo", help=repo_help)
    build.add_argument("revision", help="Full commit ID in the controller checkout")
    command("builds", "Inspect builds, dependencies, logs and cache usage").add_argument("build", type=int, nargs="?")
    retry_build = command("retry-build", "Retry a request as a standalone build")
    retry_build.description = (
        "Create a new standalone build request for the same repository and revision. "
        "The original experiment remains unchanged and does not restart when the build succeeds. "
        "Use `builds` to inspect build requests. The `experiment` command schedules a new run. "
        "If an experiment's status is uncertain, check `show TASK_ID` instead of scheduling another run.")
    retry_build.add_argument("request", metavar="REQUEST_ID", type=int, help="ID of a failed or cancelled build request")
    command("cancel-build", "Cancel one build request").add_argument("request", type=int)
    command("build-hosts", "Inspect Builder connections, observation keys and execution settings")
    environment = command("build-environment", "Enable or disable a verified Build Host for ydbd-release")
    environment.add_argument("host", type=int)
    environment.add_argument("--version", type=int, required=True)
    environment.add_argument("--enabled", action=argparse.BooleanOptionalAction, required=True)
    environment.add_argument("--key", help="Observed builder_key from build-hosts")
    environment.add_argument("--workspace", help="Absolute private directory on the Build Host")
    environment.add_argument("--pool", help="User name in the shared ssh_ya_pool reservation")
    environment.add_argument("--capacity", type=int)
    environment.add_argument("--min-bytes", type=int)
    trust = command("trust-builds", "Allow trusted revisions to execute on enabled Build Hosts")
    trust.add_argument("repo", help=repo_help)
    trust.add_argument("--enabled", action=argparse.BooleanOptionalAction, required=True)
    command("cluster-recovery", "List cluster runs awaiting manual recovery or cleanup")
    skip = command("skip-experiment", "Skip a queued local follow-up that has never started", True)
    skip.add_argument("job", metavar="TURN_ID", type=int)
    skip.add_argument("--revision", required=True, help="Full commit ID pinned to this turn, as shown by jobs")
    command("model-catalog", "List Codex models, reasoning levels and fast mode support")
    config = command("config", "Identify the running server and view or update its shared settings")
    config.add_argument("--limit", type=int)
    config.add_argument("--prorab-limit", type=int, help="Global autonomous worker limit (zero pauses new starts)")
    prorab = command("prorab", "Inspect or direct a checkout's background investigations")
    prorab.add_argument("action", nargs="?", default="show",
                         choices=("show", "config", "enable", "disable", "pause", "resume", "run", "message", "open",
                                  "advance", "memory", "investigate", "reject", "edit", "approve", "schedule"))
    prorab.add_argument("--repo", required=True, help=repo_help)
    prorab.add_argument("--version", type=int, help="Expected finding, memory or settings version from show")
    prorab.add_argument("--investigation", type=int)
    prorab.add_argument("--finding", type=int)
    prorab.add_argument("--search", help="Filter event history")
    prorab.add_argument("--before", type=int, help="Older events than this ID")
    prorab.add_argument("--message", help="Direction, investigation subject or feedback")
    prorab.add_argument("--memory", help="Replace shared Markdown at --version")
    settings = prorab.add_argument_group("config")
    settings.add_argument("--instructions")
    settings.add_argument("--sources", nargs="*", help="GitHub owner/repo names. Pass an empty list to clear.")
    for key in ("enabled", "paused", "code", "external", "local-experiments", "cluster-experiments", "submit", "auto-merge"):
        settings.add_argument("--" + key, action=argparse.BooleanOptionalAction, default=None)
    for key in ("cooldown", "exploration-cooldown", "max-tasks", "max-findings", "max-experiments"):
        settings.add_argument("--" + key, type=int)
    settings.add_argument("--release-size", type=int, help="Compatible autonomous findings per task (default 1)")
    settings.add_argument("--release-wait", type=int, help="Maximum seconds to collect a release (default 3600)")
    prorab.add_argument("--changes", type=json.loads, help="Finding edits as a JSON object for edit, approve or schedule")
    config.add_argument("--auto-resolve-conflicts", action=argparse.BooleanOptionalAction, default=None,
                        help="Automatically resolve conflicts after merges, check open PRs and push reviewed fixes")
    config.add_argument("--allow-local-builds", action=argparse.BooleanOptionalAction, default=None,
                        help="Control local experiment scheduling and build instructions for new author and helper turns")
    for role in AGENT_ROLES:
        config.add_argument(f"--{role}-model", metavar="MODEL",
                            help=f"Codex model for the {role} (empty uses the Codex default)")
        config.add_argument(f"--{role}-reasoning-effort", metavar="LEVEL",
                            help=f"Reasoning level for the {role} (empty uses the Codex default)")
        config.add_argument(f"--{role}-fast-mode", choices=("on", "off", "default"),
                            help=f"Fast mode for the {role} (default inherits the Codex setting)")
    command("halt", "Halt scheduling and interrupt active agent turns")
    command("resume", "Resume scheduling")
    command("restart", "Restart the server on the same port")
    retry = command("retry", "Retry selected failed turns")
    retry.add_argument("jobs", metavar="TURN_ID", type=int, nargs="+", help="One or more turn IDs")
    retry.add_argument("--attempt", metavar="N", type=int,
                       help="For a single turn, retry only if the failed attempt is still N (see jobs)")
    return cli


def reported_setting(requested, effective):
    if requested is None:
        return f"Codex default ({effective})" if effective is not None else "Codex default"
    if effective is not None and effective != requested:
        return f"{effective} ({requested} requested)"
    return requested


def model_details(info, *, attempt=False):
    model = reported_setting(info["model"], info.get("effective_model"))
    effort = reported_setting(info["reasoning_effort"], info.get("effective_reasoning_effort"))
    speeds = {True: "on", False: "off", None: None}
    requested = speeds[info["fast_mode"]]
    effective = speeds[info.get("effective_fast_mode")]
    if requested is None and effective is None:
        speed = "default"
    elif attempt and effective is None:
        speed = f"{requested} requested"
    else:
        speed = reported_setting(requested, effective)
    return f"{model} · Reasoning {effort} · Fast mode {speed}"


def attention_groups(task):
    summary = task.get("turn_summary")
    if not isinstance(summary, list):
        raise ValueError("Missing turn_summary. Upgrade or restart the Zavod server to use --needs-attention.")
    groups = []
    for group in summary:
        if (not isinstance(group, dict) or not isinstance(group.get("stage"), str)
                or not isinstance(group.get("status"), str)
                or type(group.get("count")) is not int or group["count"] < 1):
            raise ValueError("Incomplete turn_summary from the Zavod server.")
        if group["status"] in ("failed", "waiting_input"):
            groups.append(group)
    return groups


def merge_deferral(task, now):
    retry = task.get("deferred_auto_merge")
    if not isinstance(retry, dict):
        return ""
    deadline = retry.get("retry_at")
    if type(deadline) not in (int, float) or deadline <= 0:
        return ""
    try:
        stamp = strftime("%Y-%m-%d %H:%M:%S UTC", gmtime(deadline))
    except (OverflowError, OSError, ValueError):
        return ""
    timing = "elapsed" if deadline <= now else "upcoming"
    note = f"deferred, earliest retry {stamp} ({timing})"
    reason = retry.get("reason")
    if isinstance(reason, str):
        # Diagnostics can include subprocess output, terminal controls and multiple lines.
        printable = "".join(char if char.isprintable() else " " for char in reason)
        reason = " ".join(printable.split())
        if len(reason) > MERGE_REASON_LIMIT:
            reason = reason[:MERGE_REASON_LIMIT - 1] + "…"
        if reason:
            note += f"  {reason}"
    return note


def cluster_recovery(view):
    if not isinstance(view, dict) or not isinstance(view.get("clusters"), list):
        raise ValueError("Cluster inventory unavailable. Upgrade or restart the Zavod server.")
    reservations = []
    for cluster in view["clusters"]:
        if not isinstance(cluster, dict):
            raise ValueError("Incomplete cluster inventory from the Zavod server.")
        cluster_id = integer(cluster.get("id"), "Cluster ID")
        nonempty(cluster.get("name"), "Cluster name")
        status = nonempty(cluster.get("status"), "Cluster status")
        cleanup = cluster.get("manual_cleanup")
        if cleanup is None and status not in ("manual recovery required", "manual cleanup required"):
            continue
        if not isinstance(cleanup, dict):
            raise ValueError(f"Missing manual_cleanup details for cluster #{cluster_id}.")
        nonempty(cleanup.get("run"), "Recovery run ID")
        hosts = cleanup.get("hosts")
        if not isinstance(hosts, list) or not hosts:
            raise ValueError(f"Missing snapshot hosts for cluster #{cluster_id}.")
        for host in hosts:
            nonempty(host, "Snapshot hostname")
        job = cluster.get("job")
        if job is not None:
            integer(job, "Turn ID")
        reservations.append({"id": cluster_id, "name": cluster["name"], "status": status,
                             "job": job, "manual_cleanup": cleanup})
    return reservations


def display(command, result, *, needs_attention=False):
    if command == "chat":
        for row in result:
            revision = f" @{row['revision'][:12]}" if row['revision'] else ""
            header = f"Message #{row['id']}  {row['created']}  {row['speaker']}{revision}"
            info = row.get("model_info")
            if info:
                header += "  Model " + model_details(info, attempt=True)
            print(f"{header}\n{row['body']}\n")
    elif command == "delete":
        print(f"Deleted task #{result['id']}.")
    elif command == "restart":
        print("Server is restarting.")
    elif command == "retry" and "results" in result:
        for row in result["results"]:
            print(f"#{row['id']}  {row['outcome'].replace('_', ' ')}")
    elif command == "repos":
        for path in result:
            print(path)
    elif command == "cluster-recovery":
        if not result:
            print("No clusters await manual recovery or cleanup.")
        for cluster in result:
            turn = f"  Turn #{cluster['job']}" if cluster["job"] is not None else ""
            cleanup = cluster["manual_cleanup"]
            print(f"Cluster #{cluster['id']}  {cluster['name']}  {cluster['status']}{turn}")
            print(f"  Run {cleanup['run']}  Hosts: {', '.join(cleanup['hosts'])}")
    elif command == "list":
        if needs_attention and not result:
            print("No tasks need attention.")
        now = time()
        for row in result:
            line = f"#{row['id']}  {row['state']:10}  priority {row['priority']}  {row['title']}  ({row['repository']})"
            auto_merge = row.get("auto_merge") if row["state"] == "delivered" else None
            if auto_merge == 0:
                line += "  manual merge"
            elif auto_merge == 1:
                line += "  auto-merge enabled"
            if needs_attention:
                line += "  " + ", ".join(f"{group['stage']} {group['status']} ×{group['count']}"
                                         for group in attention_groups(row))
            elif deferral := merge_deferral(row, now):
                line += (", " if auto_merge == 1 else "  auto-merge ") + deferral
            print(line)
    elif command == "model-catalog":
        if not result["models"]:
            print("No model list available from Codex.")
        for model in result["models"]:
            title = model["id"]
            if model["name"] != title:
                title += f" ({model['name']})"
            levels = ", ".join(model["reasoning_efforts"]) or "default"
            fast = "supported" if model["supports_fast_mode"] else "unavailable"
            print(f"{title} · Reasoning {levels} · Fast mode {fast}")
    elif command in ("config", "halt", "resume"):
        print(f"Parallel agent limit {result['parallelism']}, "
              f"scheduling {'halted' if result['halted'] else 'enabled'}")
        if command == "config":
            if "prorab_limit" in result:
                print(f"Prorab limit {result['prorab_limit']}")
            if "server_started_at" in result:
                print(f"Server started: {result['server_started_at']}")
                print(f"Server revision: {result.get('server_revision') or 'Unavailable'}")
            else:
                print("This server does not report its start time or revision.")
            if "auto_resolve_conflicts" in result:
                print(f"Automatic conflict resolution after merges {'enabled' if result['auto_resolve_conflicts'] else 'disabled'}")
            if "allow_local_builds" in result:
                if result["allow_local_builds"]:
                    print("Local builds and tests allowed.")
                else:
                    print("Local experiment scheduling paused. "
                          "New author and helper turns are instructed to skip local builds and tests. "
                          "Active turns can finish. Git hooks can still run local checks.")
            if {"build_slots", "active_experiments", "queued_experiments"} <= result.keys():
                slots = result["build_slots"]
                print(f"Experiments · {result['active_experiments']} active · {result['queued_experiments']} queued · "
                      f"{slots} configured build slot{'s' if slots != 1 else ''}")
                if slots == 0:
                    print("Start the server with --build-slots N (N > 0) to configure experiment slots.")
                if result.get("allow_local_builds") is False:
                    print("Run python3 -m zavod config --allow-local-builds to allow local builds and tests.")
            for role, model in result.get("models", {}).items():
                details = model or "Codex default"
                if MODEL_FIELDS.keys() <= result.keys():
                    details = model_details({name: result[field][role] for field, name in MODEL_FIELDS.items()})
                print(f"{role.capitalize()} model: {details}")
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))


def submission_response(response, kind):
    def reject_constant(value):
        # A later duplicate key could hide this value before validation.
        raise ValueError(f"Invalid numeric constant {value}")

    try:
        result = json.loads(response.read().decode("utf-8"), parse_constant=reject_constant)
        # Reject overflowing floats and escaped lone surrogates before either output mode prints.
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as error:
        raise http.client.HTTPException(f"Invalid JSON in {kind} response: {error}") from error
    if not isinstance(result, dict):
        raise http.client.HTTPException(f"Expected a JSON object in the {kind} response")
    return result


def experiment_response(response, task, revision):
    result = submission_response(response, "experiment")
    if type(result.get("id")) is not int:
        raise http.client.HTTPException("Missing or invalid task ID in experiment response")
    if result["id"] != task:
        raise http.client.HTTPException(f"Received experiment response for task #{result['id']}")
    if revision is not None and "revision" in result and result["revision"] != revision:
        raise http.client.HTTPException(
            f"Experiment response reported revision {result['revision']!r}, expected {revision!r}")
    if "state" in result and result["state"] not in ("delivered", "merged"):
        raise http.client.HTTPException(
            f"Experiment response reported task state {result['state']!r}, expected 'delivered' or 'merged'")
    if "experiments" in result and result["experiments"] != 1:
        raise http.client.HTTPException(
            f"Experiment response reported experiments={result['experiments']!r}, expected experiments to be enabled")
    return result


def http_error_detail(error):
    try:
        return json.load(error)["error"]
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError, OSError, http.client.HTTPException):
        return str(error)
    finally:
        error.close()


def recovery_prefix(url, token_file):
    prefix = "python3 -m zavod"
    if url is not None:
        prefix += f" --url {shlex.quote(url)}"
    if token_file is not None:
        separator = "=" if str(token_file).startswith("-") else " "
        prefix += f" --token-file{separator}{shlex.quote(str(token_file))}"
    return prefix


def request_json(url, command, token, body, *, token_file=None):
    experiment = command in ("experiment", "cluster-experiment")
    build = command in ("build", "retry-build")
    if experiment or build:
        server = urllib.parse.urlsplit(url)
        if server.scheme not in ("http", "https") or not server.hostname or server.port == 0:
            raise ValueError("Invalid server URL: expected an HTTP or HTTPS URL with a host and valid port")
    request = urllib.request.Request(f"{url}/api/{command}", json.dumps(body).encode(),
                                     {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if experiment:
                return experiment_response(response, body["task"], body.get("revision"))
            if build:
                return submission_response(response, "build")
            return json.load(response)
    except (OSError, OverflowError, http.client.HTTPException) as error:
        if command == "draft":
            cause = error.reason if isinstance(error, urllib.error.URLError) else error
            if not isinstance(cause, (TimeoutError, http.client.IncompleteRead)):
                raise
            reason = "the request timed out" if isinstance(cause, TimeoutError) else "the response was interrupted"
            # Even the built-in URL can be an explicit override of ZAVOD_URL.
            include_url = url != DEFAULT_URL or "ZAVOD_URL" in os.environ
            prefix = recovery_prefix(url if include_url else None, token_file)
            listing = f"{prefix} list"
            if repo := body.get("repo"):
                separator = "=" if repo.startswith("-") else " "
                listing += f" --repo{separator}{shlex.quote(repo)}"
            raise ValueError(f"Draft creation is unconfirmed because {reason}. The draft may already exist. "
                             f"Before retrying, check the same server with `{listing}` and inspect any match with "
                             f"`{prefix} show TASK_ID`.") from error
        if not (experiment or build) or isinstance(error, http.client.InvalidURL):
            raise
        detail = str(error) or type(error).__name__
        if isinstance(error, urllib.error.HTTPError):
            # A gateway can lose the response after commit. Shutdown can also interrupt
            # the wait for source retention after Zavod records a build request.
            if error.code not in (502, 504) and not (build and error.code == 503):
                raise
            reason = http_error_detail(error)
            if reason != detail:
                detail += f" ({reason})"
        prefix = recovery_prefix(url, token_file)
        if build:
            if token:
                detail = detail.replace(token, "[redacted]")
            raise ValueError(f"Could not confirm build submission: {detail}\n"
                             "The build request may already exist. Check builds before retrying.\n"
                             f"{prefix} builds") from error
        task = body["task"]
        message = (f"Could not confirm experiment submission for task #{task}: {detail}\n"
                   "The server may already have scheduled the run. "
                   "Check the experiment turns before submitting again.\n"
                   f"{prefix} show {task}")
        if command == "cluster-experiment":
            message += "\nRepeating the YDB query can change persistent data again."
        raise ValueError(message) from error


def require_config_fields(config, fields):
    for field, description in fields.items():
        if field not in config:
            raise ValueError(f"Restart the Zavod server to enable {description}.")


def main(argv=None):
    args = vars(parser().parse_args(argv))
    url = args.pop("url").rstrip("/")
    token_file = args.pop("token_file")
    command = args.pop("command")
    raw = args.pop("json")
    needs_attention = args.pop("needs_attention", False)
    try:
        token = read_token(token_file)
        if command == "ui":
            if not webbrowser.open(f"{url}/#" + urllib.parse.urlencode({"token": token})):
                raise ValueError(f"Open {url}/ in your browser and enter the server token")
            return 0
        body = {key: value for key, value in args.items() if value is not None}
        if command == "reply" and ("job" in body or "attempt" in body):
            for key in ("job", "attempt"):
                values = body.get(key, [])
                if len(values) != 1:
                    raise ValueError("Supply --job and --attempt together, each exactly once")
                value = int(values[0]) if values[0].isdecimal() else 0
                if value < 1:
                    raise ValueError(f"--{key} must be a positive integer")
                body[key] = integer(value, f"--{key}")
            # Older servers ignore both identifiers and resume every waiting turn.
            config = request_json(url, "config", token, {})
            if not isinstance(config, dict) or config.get("supports_targeted_reply") is not True:
                raise ValueError("Upgrade or restart the Zavod server to use reply --job and --attempt.")
        if command == "prorab":
            settings = {key: body.pop(key) for key in list(body) if key not in
                        ("action", "repo", "version", "investigation", "finding", "search", "before", "message", "memory", "changes")}
            if settings:
                if body["action"] != "config":
                    raise ValueError("Use prorab config to change settings")
                body["settings"] = settings
        if command == "experiment" and {"min_hosts", "label", "deployment", "slice"} & body.keys():
            if "deployment" not in body:
                raise ValueError("--slice, --min-hosts and --label require --deployment ydb and a YQL scenario")
            # An older server must reject this request instead of silently running it locally.
            command = "cluster-experiment"
            cluster = {"deployment": body.pop("deployment"), "min_hosts": body.pop("min_hosts", 1),
                       "labels": body.pop("label", [])}
            if "slice" in body:
                cluster["slice"] = body.pop("slice")
            body["cluster"] = cluster_request(cluster)
        if command == "retry":
            jobs = body.pop("jobs")
            if "attempt" in body:
                if len(jobs) != 1:
                    raise ValueError("--attempt requires exactly one turn ID")
                if integer(body["attempt"], "--attempt") < 1:
                    raise ValueError("--attempt must be a positive integer")
                # Older servers silently ignore attempt and retry the latest failure.
                config = request_json(url, "config", token, {})
                if not isinstance(config, dict) or config.get("supports_retry_attempt") is not True:
                    raise ValueError("Upgrade or restart the Zavod server to use retry --attempt.")
            if len(jobs) == 1:
                body["job"] = jobs[0]
            else:
                ids = list(dict.fromkeys(jobs))
                turns = request_json(url, "jobs", token, {"ids": ids})
                attempts = {turn["id"]: turn["attempts"] for turn in turns if turn["status"] == "failed"}
                body = {"jobs": [{"id": job_id, "attempt": attempts.get(job_id)} for job_id in ids]}
        config_fields = {}
        if command == "config":
            for field, option in MODEL_FIELDS.items():
                edits = {}
                for role in AGENT_ROLES:
                    key = f"{role}_{option}"
                    if key in body:
                        value = body.pop(key)
                        if field == "fast_modes":
                            value = {"on": True, "off": False, "default": None}[value]
                        edits[role] = value
                if edits:
                    body[field] = edits
                    config_fields[field] = "agent model settings"
            if "prorab_limit" in body:
                config_fields["prorab_limit"] = "Prorab concurrency"
            if "auto_resolve_conflicts" in body:
                config_fields["auto_resolve_conflicts"] = "automatic conflict resolution settings"
            if "allow_local_builds" in body:
                config_fields["allow_local_builds"] = "local build settings"
            if config_fields and len(body) > 1:
                # Older servers ignore unknown settings and would apply only part of the update.
                require_config_fields(request_json(url, command, token, {}), config_fields)
        if command == "submit" and "auto_merge" in body:
            # Check support before an older server can submit the task without the requested setting.
            if "auto_merge" not in request_json(url, "show", token, {"task": body["task"]}):
                raise ValueError("Upgrade or restart the Zavod server to enable automatic merge.")
        if command == "build-hosts":
            result = request_json(url, "view", token, {"page": "build-hosts"})["build_hosts"]
        elif command == "cluster-recovery":
            result = cluster_recovery(request_json(url, "view", token, {"page": "clusters"}))
        else:
            result = request_json(url, command, token, body, token_file=token_file)
        if needs_attention:
            result = [row for row in result if attention_groups(row)]
        require_config_fields(result, config_fields)
        if command in ("draft", "edit", "submit") and "auto_merge" in body:
            if result.get("auto_merge") != body["auto_merge"]:
                raise ValueError("The server did not apply the requested automatic merge setting.")
        if command in ("draft", "edit"):
            for setting in ("human_design_review", "human_code_review"):
                if setting in body and result.get(setting) != body[setting]:
                    raise ValueError(f"The server did not save the requested {setting.replace('_', ' ')} setting.")
        if command in ("draft", "edit") and "experiments" in body:
            if "experiments" not in result:
                raise ValueError("Upgrade or restart the Zavod server to enable task experiment settings.")
            if result["experiments"] != body["experiments"]:
                raise ValueError("The server returned a different experiment setting than requested.")
        if command in ("draft", "edit") and "branch" in body:
            if "branch" not in result or result["branch"] != (body["branch"].strip() or None):
                raise ValueError("The server did not save the requested branch name.")
    except urllib.error.HTTPError as error:
        print(f"zavod: {http_error_detail(error)}", file=sys.stderr)
        return 1
    except (OSError, ValueError, http.client.HTTPException) as error:
        print(f"zavod: {error}", file=sys.stderr)
        return 1
    if raw:
        print(json.dumps(result, ensure_ascii=False))
    else:
        display(command, result, needs_attention=needs_attention)
    if command == "retry" and "results" in result:
        return int(any(row["outcome"] != "queued" for row in result["results"]))
    if command == "cleanup-worktree":
        return int(result["outcome"] == "kept")
    return 0


if __name__ == "__main__":
    sys.exit(main())
