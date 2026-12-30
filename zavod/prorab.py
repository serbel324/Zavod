"""Checkout-scoped planning. Call mutations inside the Store transaction."""
import json
import os
import re
import subprocess
from time import time

from .protocol import Invalid, draft_values, integer, nonempty, validate_result
from .repositories import Repository
from .ssh_hosts import read_output


PERMISSIONS = ("code", "external", "local_experiments", "cluster_experiments", "submit", "auto_merge")
LIMITS = dict(cooldown=30, exploration_cooldown=900, max_tasks=1, max_findings=5, max_experiments=1,
              release_size=1, release_wait=3600)
DEFAULTS = dict(enabled=False, paused=False, instructions="", sources=[], **dict.fromkeys(PERMISSIONS, False), **LIMITS)
WORKFLOW = dict(priority=0, design=False, human_design_review=False, human_code_review=False,
                experiments=False, auto_merge=False)
PROPOSAL = ("title", "description", "criteria", "impact", "evidence")
SOURCE = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
SCHEMA = """
CREATE TABLE IF NOT EXISTS prorab (
    repository TEXT PRIMARY KEY REFERENCES repositories(path), policy TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 0, memory TEXT NOT NULL DEFAULT '', memory_version INTEGER NOT NULL DEFAULT 0,
    head TEXT, available REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS investigations (
    id INTEGER PRIMARY KEY, repository TEXT NOT NULL REFERENCES prorab(repository), subject TEXT NOT NULL,
    exploration INTEGER NOT NULL DEFAULT 0, revision TEXT, status TEXT NOT NULL DEFAULT 'ready',
    next_action TEXT NOT NULL DEFAULT '', due REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0, last_turn INTEGER NOT NULL DEFAULT 0, waiting_task INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS exploration ON investigations(repository) WHERE exploration=1;
CREATE TABLE IF NOT EXISTS prorab_events (
    id INTEGER PRIMARY KEY, investigation INTEGER NOT NULL REFERENCES investigations, job INTEGER,
    revision TEXT, speaker TEXT NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS investigation_events ON prorab_events(investigation,id);
"""


def initialize_findings(store):
    columns = {row["name"] for row in store.rows("PRAGMA table_info(findings)")}
    if "release_due" in columns:
        return
    if columns:
        # SQLite cannot drop the UNIQUE constraint on task in place. Keep the
        # reverse foreign keys valid throughout the transactional rebuild.
        links = store.rows("SELECT id,finding FROM tasks WHERE finding IS NOT NULL")
        store.db.execute("UPDATE tasks SET finding=NULL WHERE finding IS NOT NULL")
    store.db.execute("""CREATE TABLE new_findings (
        id INTEGER PRIMARY KEY, investigation INTEGER NOT NULL REFERENCES investigations, revision TEXT NOT NULL,
        proposal TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
        task INTEGER, autonomous INTEGER NOT NULL DEFAULT 0, release_due REAL
    )""")
    if columns:
        store.db.execute("""INSERT INTO new_findings(id,investigation,revision,proposal,version,status,task,autonomous)
                            SELECT id,investigation,revision,proposal,version,status,task,autonomous FROM findings""")
        store.db.execute("DROP TABLE findings")
    store.db.execute("ALTER TABLE new_findings RENAME TO findings")
    store.db.execute("CREATE INDEX finding_tasks ON findings(task)")
    store.db.execute("CREATE INDEX pending_releases ON findings(release_due) WHERE status='batching'")
    if columns:
        store.db.executemany("UPDATE tasks SET finding=:finding WHERE id=:id", links)


def state(store, repo):
    rows = store.rows("SELECT * FROM prorab WHERE repository=?", repo)
    row = rows[0] if rows else dict(repository=repo, version=0, memory="", memory_version=0, head=None, available=0)
    row["policy"] = DEFAULTS | json.loads(row.get("policy", "{}"))
    return row


def enabled(store):
    paths = []
    for row in store.rows("SELECT repository,policy FROM prorab JOIN repositories ON path=repository WHERE registered"):
        policy = json.loads(row["policy"])
        if policy.get("enabled") and not policy.get("paused"):
            paths.append(row["repository"])
    return paths


def event(store, investigation, speaker, body, revision=None, job=None):
    return store.db.execute("""INSERT INTO prorab_events(investigation,speaker,body,revision,job)
                               VALUES(?,?,?,?,?)""", (investigation, speaker, body, revision, job)).lastrowid


def investigation(store, repo, identifier=None):
    if identifier is None:
        return store.one("SELECT * FROM investigations WHERE repository=? AND exploration=1", repo)
    return store.one("SELECT * FROM investigations WHERE repository=? AND id=?", repo, integer(identifier, "investigation"))


def begin(store, repo, subject, revision=None):
    return store.db.execute("INSERT INTO investigations(repository,subject,revision) VALUES(?,?,?)",
                            (repo, nonempty(subject, "subject"), revision)).lastrowid


def transition(store, identifier, status, reason, due=0, failures=0, *, waiting_task=None):
    store.db.execute("""UPDATE investigations SET status=?,next_action=?,due=?,failures=?,waiting_task=?,version=version+1
                        WHERE id=?""", (status, reason, due, failures, waiting_task, identifier))


def wake(store, repo, reason, trigger, owner=None, task=None):
    # Event notifications never shorten an explicit sleep or supersede an outstanding decision.
    store.db.execute("""UPDATE investigations SET status='ready',next_action=?,due=0,failures=0,
                        waiting_task=NULL,version=version+1 WHERE repository=? AND (
                            (status=? AND (waiting_task IS NULL OR waiting_task=?))
                            OR (exploration AND status='idle') OR (id=? AND status='done'))""",
                     (reason, repo, trigger, task, owner))


def observe_head(store, repo, revision):
    current = state(store, repo)
    if current["head"] == revision or not current["policy"]["enabled"]:
        return False
    store.db.execute("UPDATE prorab SET head=? WHERE repository=?", (revision, repo))
    if current["head"]:
        # A timer-started idle turn may already have pinned the previous head. Its
        # decision becomes stale on wake, so release that pin here, leaving ready inspection chains intact.
        store.db.execute("UPDATE investigations SET revision=NULL WHERE repository=? AND exploration AND status='idle'",
                         (repo,))
        wake(store, repo, "New commit on main", "commit")
        event(store, investigation(store, repo)["id"], "scheduler", "New commit on main", revision)
    return True


def last_task_event(store, repo):
    return store.one("""SELECT coalesce(max(e.id),0) id FROM prorab_events e JOIN investigations i ON i.id=e.investigation
                        WHERE i.repository=? AND e.speaker='task'""", repo)["id"]


def task_event(store, task, outcome, revision=None, job=None):
    rows = store.rows("""SELECT DISTINCT i.repository,i.id FROM findings f JOIN investigations i ON i.id=f.investigation
                         WHERE f.task=?""", task)
    for owner in rows:
        message = f"Task #{task} {outcome}"
        event(store, owner["id"], "scheduler" if outcome == "submitted" else "task", message, revision, job)
        if outcome != "submitted":
            wake(store, owner["repository"], message, "task", owner["id"], task)


def usage(store, repo):
    return store.one("""SELECT
        (SELECT count(*) FROM tasks WHERE repository=? AND finding IS NOT NULL AND state NOT IN ('merged','delivered')) tasks,
        (SELECT count(*) FROM findings f JOIN investigations i ON f.investigation=i.id
         WHERE i.repository=? AND f.status IN ('pending','researching','approved','batching')) findings,
        (SELECT count(*) FROM jobs WHERE repository=? AND investigation IS NOT NULL AND stage='experiment'
         AND status IN ('queued','running')) experiments""", repo, repo, repo)


def check_limit(store, current, kind):
    if usage(store, current["repository"])[kind] >= current["policy"]["max_" + kind]:
        raise Invalid(f"Outstanding {kind} limit reached")


def uncertain_ydb(store, repo):
    return bool(store.rows("""SELECT 1 FROM jobs WHERE repository=? AND uncertain=1
                              UNION ALL SELECT 1 FROM reservations WHERE uncertain_repository=? LIMIT 1""", repo, repo))


def policy_update(current, data):
    if not isinstance(data, dict) or data.keys() - DEFAULTS.keys():
        raise Invalid("Unknown Prorab setting")
    policy = current["policy"] | data
    for name, value in policy.items():
        if type(value) is not type(DEFAULTS[name]):
            raise Invalid(f"Invalid {name}")
        if name in LIMITS and integer(value, name) < 0:
            raise Invalid(f"{name} must be nonnegative")
    if not policy["release_size"]:
        raise Invalid("Release size must be positive")
    for source in policy["sources"]:
        if not isinstance(source, str) or not SOURCE.fullmatch(source) or source.split("/")[1] in (".", ".."):
            raise Invalid("Use GitHub issue sources in owner/repository form")
    if policy["enabled"]:
        nonempty(policy["instructions"], "Standing instructions")
    return policy


def configure(store, current, patch):
    policy = policy_update(current, patch)
    repo = current["repository"]
    store.db.execute("UPDATE prorab SET policy=?,version=version+1 WHERE repository=?", (json.dumps(policy), repo))
    if policy["instructions"] != current["policy"]["instructions"]:
        store.db.execute("""UPDATE investigations SET status='ready',due=0,waiting_task=NULL,next_action='Instructions changed',
                            version=version+1 WHERE repository=? AND status IN ('idle','commit','task','human')""", (repo,))
    if policy["enabled"] and not current["policy"]["enabled"]:
        wake(store, repo, "Enabled", "idle")
    event(store, investigation(store, repo)["id"], "user", "Updated settings " + json.dumps(patch, ensure_ascii=False))


def write_memory(store, repo, version, text):
    if not isinstance(text, str) or len(text.encode()) > 32768:
        raise Invalid("Working memory must fit in 32 KiB of UTF-8")
    return store.db.execute("""UPDATE prorab SET memory=?,memory_version=memory_version+1
                               WHERE repository=? AND memory_version=?""", (text, repo, integer(version, "version"))).rowcount


def proposal(values):
    if not isinstance(values, dict) or set(values) - {*PROPOSAL, *WORKFLOW}:
        raise Invalid("Invalid finding fields")
    return {**WORKFLOW, **draft_values(values), **{key: nonempty(values.get(key), key) for key in PROPOSAL}}


class PermissionDenied(Invalid):
    pass


def check_permissions(policy, stage, cluster=None):
    if not policy["enabled"] or policy["paused"]:
        raise PermissionDenied("Prorab disabled or paused")
    if stage == "experiment":
        permission = "cluster_experiments" if cluster else "local_experiments"
        if not policy["code"] or not policy[permission]:
            raise PermissionDenied(f"Requires code and {permission} permission")
    if stage in ("auto_merge", "update_pull") and not policy["auto_merge"]:
        raise PermissionDenied("Automatic merge permission required")
    if stage == "prorab_submit" and not policy["submit"]:
        raise PermissionDenied("Autonomous submission permission required")


def check_release_permissions(policy, values):
    check_permissions(policy, "prorab_submit")
    if values["auto_merge"]:
        check_permissions(policy, "auto_merge")


def check_submission(store, task, job):
    if task["finding"] is None:
        return
    if not job or job["task"] != task["id"] or job["stage"] != "prorab_submit":
        raise Invalid("Managed draft. Use its finding to schedule it.")
    store.one("SELECT id FROM findings WHERE id=? AND task=? AND status='scheduled'", task["finding"], task["id"])
    if task["autonomous"]:
        current = state(store, task["repository"])
        if current["version"] != job["policy_version"]:
            raise Invalid("Prorab settings changed during submission")
        check_release_permissions(current["policy"], task)


def release_values(batch):
    first = batch[0]["proposal"]
    if len(batch) == 1:
        return first
    descriptions = []
    criteria = []
    for finding in batch:
        values = finding["proposal"]
        heading = f"Finding #{finding['id']} · {values['title']}"
        descriptions.append(f"{heading}\n{values['description']}\nImpact: {values['impact']}\nEvidence: {values['evidence']}")
        criteria.append(f"{heading}\n{values['criteria']}")
    return dict(first, title=f"Prorab release #{batch[0]['id']} ({len(batch)} findings)",
                description="\n\n".join(descriptions), criteria="\n\n".join(criteria),
                priority=max(item["proposal"]["priority"] for item in batch))


def schedule(store, current, batch, autonomous):
    check_limit(store, current, "tasks")
    values = release_values(batch)
    if autonomous:
        check_release_permissions(current["policy"], values)
    first = batch[0]
    data = {**values, "repo": current["repository"], "revision": first["revision"]}
    task = store.command("draft", data, None)["id"]
    # tasks.finding remains the managed-draft anchor. Each member keeps its own proposal.
    store.db.execute("UPDATE tasks SET finding=?,autonomous=? WHERE id=?", (first["id"], autonomous, task))
    job = store.enqueue(task, "prorab_submit", first["revision"])
    for finding in batch:
        store.db.execute("""UPDATE findings SET task=?,autonomous=?,status='scheduled',version=version+1,
                            proposal=?,release_due=NULL WHERE id=?""",
                         (task, autonomous, json.dumps(finding["proposal"]), finding["id"]))
        event(store, finding["investigation"], "scheduler", f"Finding #{finding['id']} scheduled as task #{task}",
              finding["revision"], job)
        transition(store, finding["investigation"], "task", f"Waiting for task #{task}", waiting_task=task)


def release_groups(rows, repository=None):
    # Both scheduling and display rebuild groups in ascending finding ID order
    # so a withdrawal can shift the boundaries of subsequent batches.
    groups = {}
    for finding in rows:
        workflow = tuple(finding["proposal"][key] for key in WORKFLOW if key != "priority")
        key = (repository or finding["repository"], finding["revision"], workflow)
        groups.setdefault(key, []).append(finding)
    return groups.values()


def release_batches(members, size):
    for offset in range(0, len(members), size):
        batch = members[offset:offset + size]
        yield batch, min(item["release_due"] for item in batch)


def flush_releases(store, repository=None):
    rows = store.rows("""SELECT f.*,i.repository FROM findings f JOIN investigations i ON i.id=f.investigation
                         JOIN repositories r ON r.path=i.repository WHERE f.status='batching' AND r.registered
                         AND (? IS NULL OR i.repository=?) ORDER BY f.id""", repository, repository)
    for finding in rows:
        finding["proposal"] = json.loads(finding["proposal"])
    for members in release_groups(rows):
        repo = members[0]["repository"]
        current = state(store, repo)
        policy = current["policy"]
        try:
            check_release_permissions(policy, members[0]["proposal"])
        except PermissionDenied:
            continue
        size = policy["release_size"]
        for batch, due in release_batches(members, size):
            if len(batch) < size and due > time():
                break
            if usage(store, repo)["tasks"] >= policy["max_tasks"]:
                break
            schedule(store, current, batch, True)


def submit_finding(store, current, finding):
    policy = current["policy"]
    if policy["release_size"] == 1:
        schedule(store, current, [finding], True)
        return
    check_release_permissions(policy, finding["proposal"])
    store.db.execute("""UPDATE findings SET status='batching',autonomous=1,release_due=? WHERE id=?""",
                     (time() + policy["release_wait"], finding["id"]))
    transition(store, finding["investigation"], "finding", f"Waiting to release finding #{finding['id']}")
    flush_releases(store, current["repository"])


def decide(store, current, data):
    repo = current["repository"]
    item = store.one("""SELECT f.* FROM findings f JOIN investigations i ON i.id=f.investigation
                        WHERE i.repository=? AND f.id=?""", repo, integer(data.get("finding"), "finding"))
    action = data["action"]
    version = integer(data.get("version"), "version")
    if item["task"] is not None and action == "schedule" and not item["autonomous"] and version + 1 == item["version"]:
        # A lost response can be replayed, but a conflicting edit never silently succeeds.
        saved = WORKFLOW | json.loads(item["proposal"])
        changes = data.get("changes", {})
        if isinstance(changes, dict) and proposal(saved | changes) == saved:
            return
    can_reject = action == "reject" and item["status"] == "researching"
    if item["version"] != version or (item["status"] not in ("pending", "approved", "batching") and not can_reject):
        raise Invalid("Finding changed. Refresh and review it again.")
    owner = item["investigation"]
    values = json.loads(item["proposal"])
    changes = data.get("changes", {})
    if not isinstance(changes, dict):
        raise Invalid("Expected finding edits")
    values = proposal(values | changes)
    message = data.get("message", "")
    if action in ("reject", "investigate"):
        nonempty(message, "feedback")
        if changes:
            raise Invalid("Edit the finding separately before giving feedback")
    if action == "schedule":
        item["proposal"] = values
        schedule(store, current, [item], False)
    else:
        status = {"approve": "approved", "edit": "pending", "reject": "rejected", "investigate": "researching"}[action]
        store.db.execute("""UPDATE findings SET status=?,proposal=?,version=version+1,autonomous=0,release_due=NULL
                            WHERE id=?""",
                         (status, json.dumps(values), item["id"]))
        if action in ("reject", "investigate"):
            transition(store, owner, "done" if action == "reject" else "ready", message)
            if can_reject:
                cancel_obsolete_experiments(store)
            exploration = investigation(store, repo)
            if exploration["status"] == "idle":
                # Empty exploration turns also increment failures. Feedback can end
                # that wait or a normal cooldown, but must preserve retries after errors.
                if not exploration["failures"] or store.job(exploration["last_turn"])["outcome"] == "done":
                    transition(store, exploration["id"], "ready", "Finding feedback")
        else:
            transition(store, owner, "finding", f"Finding #{item['id']} {status}")
    event(store, owner, "user", f"{action} finding #{item['id']} {message}\n" + json.dumps(values, ensure_ascii=False),
          item["revision"])


def command(store, data):
    repo = store.select_repository(nonempty(data.get("repo"), "repo"))
    action = nonempty(data.get("action", "show"), "action")
    current = state(store, repo)
    if action == "show":
        return snapshot(store, repo, data)
    store.db.execute("INSERT OR IGNORE INTO prorab(repository) VALUES(?)", (repo,))
    store.db.execute("INSERT OR IGNORE INTO investigations(repository,subject,exploration) VALUES(?,'Exploration',1)", (repo,))
    if action in ("config", "enable", "disable", "pause", "resume"):
        if "version" in data and integer(data["version"], "version") != current["version"]:
            raise Invalid("Settings changed. Refresh before saving.")
        patch = {"enable": dict(enabled=True, paused=False), "disable": dict(enabled=False),
                 "pause": dict(paused=True), "resume": dict(paused=False)}.get(action, data.get("settings", {}))
        configure(store, current, patch)
    elif action == "memory":
        if not write_memory(store, repo, data.get("version"), data.get("memory")):
            raise Invalid("Memory changed. Keep your edits and reconcile with the current version.")
        event(store, investigation(store, repo)["id"], "user", "Updated working memory")
    elif action == "open":
        owner = begin(store, repo, data.get("message"))
        event(store, owner, "user", data["message"])
    elif action in ("run", "message", "advance"):
        item = investigation(store, repo, data.get("investigation"))
        owner = item["id"]
        reason = "Run now"
        if action == "message":
            reason = nonempty(data.get("message"), "message")
            if "finding" in data and not store.rows(
                    "SELECT 1 FROM findings WHERE investigation=? AND id=? AND version=? AND status='batching'",
                    owner, integer(data["finding"], "finding"), integer(data.get("version"), "version")):
                raise Invalid("The release changed. Refresh before discussing the finding.")
            if item["exploration"]:
                # Direction arriving after another investigation's launch belongs to its next turn.
                store.db.execute("UPDATE investigations SET version=version+1 WHERE repository=? AND NOT exploration",
                                 (repo,))
        elif action == "advance":
            if item["status"] in ("experiment", "finding", "discussion"):
                raise Invalid("Finish the pending decision first")
            store.db.execute("UPDATE investigations SET revision=NULL WHERE id=?", (owner,))
            reason = "Use current main"
        if item["status"] in ("finding", "discussion") and action == "message":
            # A human discussion takes the finding out of automatic delivery.
            store.db.execute("""UPDATE findings SET status='pending',autonomous=0,release_due=NULL,version=version+1
                                WHERE investigation=? AND status='batching'""", (owner,))
            transition(store, owner, "discussion", reason)
        elif item["status"] not in ("experiment", "finding", "discussion") and (action != "run" or item["status"] != "human"):
            transition(store, owner, "ready", reason)
        event(store, owner, "user", reason)
    elif action in ("approve", "edit", "schedule", "reject", "investigate"):
        decide(store, current, data)
    else:
        raise Invalid("Unknown Prorab command")
    return snapshot(store, repo)


def history(store, repo, data):
    query = data.get("search", "")
    if not isinstance(query, str):
        raise Invalid("Expected search text")
    owner = data.get("investigation")
    if owner is not None:
        investigation(store, repo, owner)
    return store.rows("""SELECT e.* FROM prorab_events e JOIN investigations i ON i.id=e.investigation
                         WHERE i.repository=? AND (? IS NULL OR i.id=?) AND instr(lower(body),lower(?))
                         AND e.id<? ORDER BY e.id DESC LIMIT 100""",
                      repo, owner, owner, query, integer(data.get("before", 2**63-1), "before"))


def findings(store, repo, release_size):
    rows = store.rows("""SELECT f.*,t.state AS task_state FROM findings f JOIN investigations i ON i.id=f.investigation
                         LEFT JOIN tasks t ON t.id=f.task WHERE i.repository=? ORDER BY f.id DESC""", repo)
    for row in rows:
        row["proposal"] = WORKFLOW | json.loads(row["proposal"])
    pending = (row for row in reversed(rows) if row["status"] == "batching")
    for members in release_groups(pending, repo):
        for batch, due in release_batches(members, release_size):
            for finding in batch:
                finding["batch_due"] = due
    return rows


def snapshot(store, repo, data=None):
    current = state(store, repo)
    items = store.rows("SELECT * FROM investigations WHERE repository=? ORDER BY id", repo)
    for item in items:
        if item["status"] in ("ready", "sleep", "idle", "discussion"):
            item["next_wake"] = max(current["available"], item["due"])
    turns = store.turns(repository=repo, generated=True)
    return dict(**current, usage=usage(store, repo), investigations=items,
                findings=findings(store, repo, current["policy"]["release_size"]),
                events=history(store, repo, data or {}), turns=turns)


def context(store, job):
    repo = job["repository"]
    item = investigation(store, repo, job["investigation"])
    current = state(store, repo)
    base = dict(turn=job, task=None, issues=[], thread=[])
    if job["stage"] != "prorab":
        return base
    events = store.rows("""SELECT e.* FROM prorab_events e JOIN investigations i ON i.id=e.investigation
                           WHERE i.repository=? AND (i.id=? OR (i.exploration AND e.speaker='user'))
                           ORDER BY e.id DESC LIMIT 40""", repo, item["id"])
    budget = 64000
    for entry in events:
        entry["body"] = entry["body"][:min(24000, budget)]
        budget -= len(entry["body"])
        base["thread"].insert(0, entry)
        if not budget:
            break
    tasks = store.rows("""SELECT id,substr(title,1,240) title,state,revision FROM tasks
                          WHERE repository=? ORDER BY id DESC LIMIT 40""", repo)
    prior = store.rows("""SELECT f.id,f.status,f.task,f.proposal FROM findings f
                          JOIN investigations i ON i.id=f.investigation WHERE i.repository=? ORDER BY f.id DESC LIMIT 50""", repo)
    for finding in prior:
        finding["title"] = json.loads(finding.pop("proposal"))["title"][:240]
    others = store.rows("""SELECT id,substr(subject,1,240) subject,status FROM investigations WHERE repository=? AND status!='done'
                           ORDER BY id DESC LIMIT 40""", repo)
    if item["status"] == "discussion":
        pending = store.one("""SELECT proposal FROM findings WHERE investigation=? AND status IN ('approved','pending')""",
                            item["id"])
        base["discussion"] = WORKFLOW | json.loads(pending["proposal"])
    return dict(**base, investigation=item, policy=current["policy"], memory=current["memory"],
                main=current["head"], task_event=last_task_event(store, repo),
                memory_version=current["memory_version"], policy_version=current["version"], tasks=tasks,
                findings=prior, investigations=others, usage=usage(store, repo), now=int(time()))


def allowed(store, job, context):
    current = state(store, job["repository"])
    item = investigation(store, job["repository"], job["investigation"])
    return (job["repository"] in store.repositories() and current["policy"]["enabled"]
            and not current["policy"]["paused"] and current["version"] == context["policy_version"]
            and item["version"] == context["investigation"]["version"])


def read_evidence(job, result, policy, control):
    """Only the controller can read the pinned tree and named issue sources."""
    argument = result["argument"]
    path = job["repository"]
    revision = job["revision"]
    if result["action"] == "issues":
        source, _, suffix = argument.partition(" ")
        if not policy["external"] or source not in policy["sources"]:
            raise Invalid("Issue source not permitted")
        if suffix and not re.fullmatch(r"[1-9][0-9]*(?:/comments)?", suffix):
            raise Invalid("Expected an issue number or number/comments")
        endpoint = "/issues" + ("/" + suffix if suffix else "") + "?per_page=20"
        return Repository(path).github(endpoint, "--include", project="github.com/" + source, timeout=10)[:24000]
    if not policy["code"]:
        raise Invalid("Code inspection not permitted")
    method, _, value = argument.partition(" ")
    if len(value) > 1024 or "\x00" in value or "\n" in value:
        raise Invalid("Invalid search text or path")
    if method == "tree":
        args = ["ls-tree", revision, "--"]
        if value:
            args.append(value.rstrip("/") + "/")
    elif method == "file" and value:
        args = ["cat-file", "blob", revision + ":" + value]
    elif method == "search" and value:
        args = ["grep", "--no-textconv", "-I", "-n", "-F", "-e", value, revision, "--"]
    else:
        raise Invalid("Use tree, file PATH or search TEXT")
    if method != "search" and value and any(part in ("", ".", "..") for part in value.split("/")):
        raise Invalid("Use a literal repository-relative path")
    # No implicit network access from partial clones. Bound both elapsed time and bytes read.
    command = ["git", "-C", path, "--no-replace-objects", "--literal-pathspecs", *args]
    with (
        control.command("probe", command, pass_fds=()) as (guard, fds, cancel),
        subprocess.Popen(guard, pass_fds=fds, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
                         stdin=subprocess.DEVNULL, start_new_session=True) as process,
    ):
        try:
            output = read_output(process, 10, 1024 * 1024, operation="Git inspection")
        finally:
            if process.returncode is None:
                cancel.close()
        if process.returncode and not (method == "search" and process.returncode == 1):
            raise Invalid(output[:1000] or "Git inspection failed")
        if len(output) > 24000:
            return output[:24000] + "\n[truncated]"
        return output or "No matches"


def backoff(store, item, reason, minimum=30):
    failures = min(item["failures"] + 1, 10)
    delay = max(minimum, min(86400, max(minimum, 1) * 2**(failures - 1)))
    transition(store, item["id"], "idle", reason, time() + delay, failures)


def event_arrived(store, current, context, action, argument):
    # Match the events that would have woken the new state had they arrived just after handoff.
    item = context["investigation"]
    if action == "wait":
        if argument == "commit":
            return current["head"] != context["main"]
        if argument == "task":
            return last_task_event(store, current["repository"]) != context["task_event"]
    if action != "done":
        return False
    if not item["exploration"]:
        return bool(store.rows("""SELECT 1 FROM prorab_events WHERE investigation=? AND speaker='task'
                                  AND id>? LIMIT 1""", item["id"], context["task_event"]))
    return current["head"] != context["main"] or last_task_event(store, current["repository"]) != context["task_event"]


def finish_plan(store, job, context, result, evidence=None, unavailable=False):
    validate_result("prorab", result, clusters=True)
    item = context["investigation"]
    owner = item["id"]
    repo = job["repository"]
    current = state(store, repo)
    policy = current["policy"]
    action = result["action"]
    message = result["message"]
    argument = result["argument"]
    revision = job["revision"]
    store.db.execute("UPDATE prorab SET available=? WHERE repository=?", (time() + policy["cooldown"], repo))
    if not allowed(store, job, context):
        action = "stale"
        message = "Settings or discussion changed. Discarded planner decision."
        if evidence is not None:
            event(store, owner, "evidence", f"{argument}\n{evidence}", revision, job["id"])
    elif result["memory"] is not None and not write_memory(store, repo, context["memory_version"], result["memory"]):
        event(store, owner, "scheduler", "Memory changed. Unapplied replacement:\n" + result["memory"], revision, job["id"])
    if action != "stale" and item["status"] == "discussion":
        # Discussing a pending proposal grants no new authority, even in autonomous mode.
        action = "reply"
        transition(store, owner, "finding", "Waiting for a finding decision")
    if event_arrived(store, current, context, action, argument):
        if item["exploration"] and (action == "done" or argument == "commit"):
            store.db.execute("UPDATE investigations SET revision=NULL WHERE id=?", (owner,))
        message = f"New evidence arrived during planning. Reconsider the proposed [{action}] decision.\n{message}"
        action = "continue"
    if action in ("experiment", "propose", "submit") and item["exploration"]:
        # Waiting for the new subject must leave discovery available to other subjects.
        owner = begin(store, repo, (result["finding"] or {}).get("title", message[:120]), revision)
        transition(store, item["id"], "idle", "Exploration cooldown", time() + policy["exploration_cooldown"])
    if action == "experiment":
        check_permissions(policy, "experiment", result["cluster"])
        check_limit(store, current, "experiments")
        if result["cluster"] and uncertain_ydb(store, repo):
            raise Invalid("Reconcile the uncertain YDB run before requesting another")
        turn = store.enqueue(None, "experiment", revision, message, result["pass_condition"], repository=repo,
                             investigation=owner, cluster=result["cluster"])
        transition(store, owner, "experiment", f"Waiting for experiment #{turn}")
        message += f"\nPass condition: {result['pass_condition']}"
    elif action in ("propose", "submit"):
        values = proposal(result["finding"])
        existing = store.rows("SELECT * FROM findings WHERE investigation=? AND status='researching'", owner)
        if existing:
            finding = existing[0]
            store.db.execute("""UPDATE findings SET proposal=?,version=version+1,status='pending',revision=? WHERE id=?""",
                             (json.dumps(values), revision, finding["id"]))
            finding["revision"] = revision
            # A request for additional evidence never authorizes autonomous submission.
            action = "propose"
        else:
            check_limit(store, current, "findings")
            identifier = store.db.execute("INSERT INTO findings(investigation,revision,proposal) VALUES(?,?,?)",
                                          (owner, revision, json.dumps(values))).lastrowid
            finding = store.one("SELECT * FROM findings WHERE id=?", identifier)
        message += f"\nFinding #{finding['id']}\n" + json.dumps(values, ensure_ascii=False)
        if action == "submit":
            finding["proposal"] = values
            submit_finding(store, current, finding)
        else:
            transition(store, owner, "finding", f"Waiting for finding #{finding['id']} decision")
    elif action == "open":
        new = begin(store, repo, argument, revision)
        event(store, new, "prorab", message, revision, job["id"])
        transition(store, owner, "idle", "Exploration cooldown", time() + policy["exploration_cooldown"])
    elif action == "wait":
        if argument in ("commit", "task"):
            transition(store, owner, argument, message)
        elif argument.isdecimal() and len(argument) <= 11 and int(argument) > time():
            transition(store, owner, "sleep", message, int(argument))
        else:
            raise Invalid("Wait for commit, task or a future Unix timestamp")
    elif action == "ask":
        transition(store, owner, "human", message)
    elif action == "done":
        if item["exploration"]:
            backoff(store, item, message, policy["exploration_cooldown"])
        else:
            pending = store.db.execute("""UPDATE findings SET status='pending',version=version+1
                                          WHERE investigation=? AND status='researching'""", (owner,))
            transition(store, owner, "finding" if pending.rowcount else "done", message)
    elif action not in ("stale", "reply"):
        if action == "history":
            matches = store.rows("""SELECT id,substr(title,1,240) title,state,revision FROM tasks WHERE repository=?
                                    AND instr(lower(title || ' ' || description || ' ' || criteria),lower(?))
                                    ORDER BY id DESC LIMIT 20""", repo, argument)
            evidence = json.dumps(dict(tasks=matches, events=history(store, repo, {"search": argument})[:10]),
                                  ensure_ascii=False)[:24000]
        if evidence is not None:
            event(store, owner, "evidence", f"{argument}\n{evidence}", revision, job["id"])
        if unavailable:
            backoff(store, item, "Source unavailable. Retrying later.")
        else:
            transition(store, owner, "ready", message)
    if item["exploration"] and action in ("open", "wait", "done", "experiment", "propose", "submit"):
        # A chain of inspection turns shares a pin. Only a new exploration takes a new snapshot.
        store.db.execute("UPDATE investigations SET revision=NULL WHERE id=?", (item["id"],))
    event(store, owner, "prorab", f"[{action}] {message}", revision, job["id"])
    store.db.execute("UPDATE jobs SET status='done',outcome=?,result_revision=? WHERE id=?",
                     (action, revision, job["id"]))


def cancel_obsolete_experiments(store):
    # A rejected investigation can still have a local run requeued by halt or restart.
    store.db.execute("""UPDATE jobs SET status='done',outcome='cancelled'
                        WHERE stage='experiment' AND status='queued' AND investigation IS NOT NULL
                        AND (investigation IN (SELECT id FROM investigations WHERE status!='experiment')
                             OR id < (SELECT max(j.id) FROM jobs j WHERE j.investigation=jobs.investigation
                                      AND j.stage='experiment'))""")


def finish_experiment(store, job, result):
    store.db.execute("UPDATE jobs SET status='done',outcome=?,result_revision=revision WHERE id=?",
                     (result["action"], job["id"]))
    owner = job["investigation"]
    event(store, owner, "experimenter", f"[{result['action']}] {result['message']}", job["revision"], job["id"])
    # Retain late evidence without reopening a rejected finding or ending a newer wait.
    if store.rows("""SELECT 1 FROM investigations WHERE id=? AND status='experiment'
                     AND ?=(SELECT max(id) FROM jobs WHERE investigation=? AND stage='experiment')""",
                  owner, job["id"], owner):
        transition(store, owner, "ready", f"Evidence from experiment #{job['id']}")


def fail(store, job, reason):
    item = investigation(store, job["repository"], job["investigation"])
    if job["stage"] == "experiment":
        finish_experiment(store, job, dict(action="inconclusive", message=reason))
    elif item["version"] == job.get("investigation_version"):
        if item["status"] == "discussion":
            transition(store, item["id"], "finding", reason)
        else:
            backoff(store, item, reason)
        policy = state(store, job["repository"])["policy"]
        store.db.execute("UPDATE prorab SET available=? WHERE repository=?", (time() + policy["cooldown"], job["repository"]))


def due_plans(store):
    paths = set(enabled(store))
    if not paths:
        return []
    plans = store.rows("""SELECT i.*,max(i.due,p.available) AS wake FROM investigations i
        JOIN prorab p ON p.repository=i.repository
        WHERE i.status IN ('ready','idle','sleep','discussion') ORDER BY i.last_turn,i.id""")
    return [item for item in plans if item["repository"] in paths]


def next_wake(store, after=None):
    if after is None:
        after = time()
    deadlines = [item["wake"] for item in due_plans(store) if item["wake"] > after]
    releases = store.rows("""SELECT i.repository,min(f.release_due) due FROM findings f
                             JOIN investigations i ON i.id=f.investigation
                             WHERE f.status='batching' AND f.release_due>? GROUP BY i.repository""", after)
    if releases:
        paths = set(enabled(store))
        deadlines.extend(row["due"] for row in releases if row["repository"] in paths)
    return min(deadlines, default=None)


def candidates(store, queued, active_ids, config, submitting, *, planning=True, continuing=()):
    # A worker may have committed its result but still own its slots during cleanup.
    live = store.rows(f"""SELECT repository,stage,autonomous FROM jobs
                          WHERE status='running' OR id IN (NULL{',?' * len(active_ids)})""", *active_ids)
    live_count = sum(job["autonomous"] for job in live)
    if isinstance(active_ids, dict):
        # Deleted tasks can have workers still performing cleanup.
        live_count = max(live_count, sum(job.get("autonomous", 0) for job, _ in active_ids.values()))
    enabled = not config["halted"] and config["prorab_limit"] > 0
    capacity = enabled and live_count < config["prorab_limit"]
    planners = {job["repository"] for job in live if job["stage"] == "prorab"}
    busy = set(submitting) | {job["repository"] for job in live if job["stage"] == "prorab_submit"}
    cursor = store.one("SELECT prorab_cursor FROM settings")["prorab_cursor"]
    policies = {}
    ranked = []
    for job in queued:
        repo = job["repository"]
        if job["stage"] == "prorab_submit" and (repo in busy or config["halted"]):
            continue
        if not job["autonomous"]:
            yield job
            continue
        # A planner taking the last agent slot cannot revoke an existing
        # Builder dependency. Pauses and permission checks still apply.
        if not enabled or (not capacity and job["id"] not in continuing):
            continue
        if job["stage"] == "update_pull" and not config["auto_resolve_conflicts"]:
            continue
        if repo not in policies:
            policies[repo] = state(store, repo)["policy"]
        try:
            check_permissions(policies[repo], job["stage"], job["cluster"])
            if job["stage"] == "prorab_submit" and job["merge_requested"]:
                check_permissions(policies[repo], "auto_merge")
        except Invalid:
            continue
        if job["cluster"] and uncertain_ydb(store, repo):
            continue
        followup = job["stage"] == "experiment" and not job["resume_stage"]
        rank = (2 if job["investigation"] else 1, followup, -job["priority"], repo <= cursor, repo)
        ranked.append((rank, job))
    for item in due_plans(store) if planning and capacity else ():
        repo = item["repository"]
        if repo in planners or item["wake"] > time():
            continue
        rank = (3 if item["exploration"] else 2, True, 0, repo <= cursor, repo)
        ranked.append((rank, item))
    for _, row in sorted(ranked, key=lambda pair: pair[0]):
        if "stage" in row:
            yield row
        else:
            identifier = store.enqueue(None, "prorab", row["revision"], repository=row["repository"],
                                       investigation=row["id"])
            store.db.execute("UPDATE investigations SET last_turn=? WHERE id=?", (identifier, row["id"]))
            yield store.one("SELECT * FROM jobs WHERE id=?", identifier)
