from collections import defaultdict
import hashlib
import json
import re
import sqlite3
import uuid
from pathlib import Path
from time import time

from . import builder, clusters, prorab
from .models import role_overrides
from .protocol import (AGENT_ROLES, MODEL_FIELDS, REVIEW_BUDGET, ROLES, Invalid, allows_repository, cluster_request,
                       draft_values, integer, nonempty)
from .ssh_hosts import host_key, host_values


GENERATED_TITLE_CHARS = 80
PUBLICATION_COLUMNS = {"fork": "publication_branch", "original": "upstream_publication_branch"}
DELIVERY_COLUMNS = """id,title,state,branch,revision,autonomous,conflict_pull,pull_pins,pr_commits,
                      publication_branch,upstream_publication_branch,legacy_publication_branch"""
UPDATE_COLUMNS = DELIVERY_COLUMNS + """, (SELECT group_concat(DISTINCT result_revision) FROM jobs
                                          WHERE task=tasks.id AND delivery_event='withdrawn') AS withdrawn_revisions"""
SKIPPABLE_EXPERIMENT = """j.stage='experiment' AND j.status='queued' AND j.attempts=0
                          AND j.task IS NOT NULL AND j.revision IS NOT NULL AND j.resume_stage IS NULL
                          AND j.cluster IS NULL AND NOT EXISTS (SELECT 1 FROM reservations WHERE job=j.id)"""


def load_delivery(task):
    if "withdrawn_revisions" in task:
        revisions = task["withdrawn_revisions"]
        task["withdrawn_revisions"] = revisions.split(",") if revisions else []
    if "retired_publications" in task:
        task["retired_publications"] = json.loads(task["retired_publications"] or "[]")
    task["conflict_pull"] = json.loads(task["conflict_pull"] or "null")
    task["pr_commits"] = json.loads(task["pr_commits"] or "{}")
    task["pull_pins"] = json.loads(task["pull_pins"] or "[]")
    task["publication_branches"] = {target: task.pop(column) for target, column in PUBLICATION_COLUMNS.items()}
    return task


def load_model_info(record):
    if record["model_info"] is not None:
        record["model_info"] = json.loads(record["model_info"])
    return record


def load_turn(record):
    # Task detail exposes just the matching report, not a copy of every prior check.
    record.pop("author_checks", None)
    record.pop("pending_review", None)
    for key in ("cluster", "assignment"):
        if value := record.pop(key, None):
            record[key] = json.loads(value)
    batch = record.pop("review_batch")
    if batch is not None:
        record["review_batch"] = json.loads(batch)
    return load_model_info(record)


class DraftConflict(Invalid):
    def __init__(self, conflicts):
        super().__init__("The draft changed while you were editing. Nothing was saved.")
        self.conflicts = conflicts


def draft_text_guard(text):
    return {"sha256": hashlib.sha256(text.encode()).hexdigest()}


def draft_matches(current, expected):
    if isinstance(expected, dict):
        return isinstance(current, str) and draft_text_guard(current) == expected
    return current == expected


def title_from_description(description):
    for line in description.splitlines():
        # Generated titles appear in terminal output and Git commit subjects.
        title = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", line).split())
        if title:
            break
    else:
        raise Invalid("Enter a title or a description.")
    if len(title) > GENERATED_TITLE_CHARS:
        boundary = title.rfind(" ", 0, GENERATED_TITLE_CHARS + 1)
        # Keep part of a long second word if the cutoff would leave only the first.
        if boundary == -1 or boundary == title.find(" "):
            boundary = GENERATED_TITLE_CHARS
        title = title[:boundary]
    return title


class Store:
    """One connection, serialized by the service condition. Each command/turn is atomic."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS repositories (
                path TEXT PRIMARY KEY NOT NULL, registered INTEGER NOT NULL DEFAULT 1,
                pr_upstream INTEGER, pr_fork TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
                instance TEXT NOT NULL, parallelism INTEGER NOT NULL, halted INTEGER NOT NULL,
                auto_resolve_conflicts INTEGER NOT NULL DEFAULT 1,
                allow_local_builds INTEGER NOT NULL DEFAULT 1,
                ydb_root TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS agent_settings (
                role TEXT PRIMARY KEY NOT NULL, model TEXT, reasoning_effort TEXT, fast_mode INTEGER
            );
            CREATE TABLE IF NOT EXISTS build_hosts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, hostname TEXT NOT NULL,
                ssh_user TEXT, port INTEGER
            );
            CREATE TABLE IF NOT EXISTS build_host_machines (
                host INTEGER NOT NULL REFERENCES build_hosts ON DELETE CASCADE,
                machine TEXT NOT NULL, PRIMARY KEY(host, machine)
            );
            CREATE TABLE IF NOT EXISTS observed_addresses (
                hostname TEXT NOT NULL, address TEXT NOT NULL, machine TEXT NOT NULL,
                PRIMARY KEY(hostname, address, machine)
            );
            CREATE TABLE IF NOT EXISTS id_sequences (
                name TEXT PRIMARY KEY, last_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
                criteria TEXT NOT NULL, design INTEGER NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'draft', branch TEXT, base TEXT, revision TEXT,
                conflict_pull TEXT, pull_pins TEXT, pr_commits TEXT, branch_reservation TEXT, publication_branch TEXT,
                upstream_publication_branch TEXT, legacy_publication_branch TEXT, retired_publications TEXT,
                repository TEXT NOT NULL REFERENCES repositories(path),
                experiments INTEGER NOT NULL DEFAULT 1,
                auto_merge INTEGER NOT NULL DEFAULT 0,
                human_design_review INTEGER NOT NULL DEFAULT 0,
                human_code_review INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS review_files (
                task INTEGER NOT NULL REFERENCES tasks ON DELETE CASCADE,
                base TEXT NOT NULL, revision TEXT NOT NULL, files TEXT NOT NULL,
                PRIMARY KEY(task, base, revision)
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks, stage TEXT NOT NULL,
                revision TEXT, request TEXT NOT NULL DEFAULT '', pass_condition TEXT NOT NULL DEFAULT '',
                resume_stage TEXT, status TEXT NOT NULL DEFAULT 'queued', error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, outcome TEXT, result_revision TEXT, author_checks TEXT,
                merge_target TEXT, auto_merge_destination TEXT, auto_merge_scan_revision TEXT,
                retry_at REAL NOT NULL DEFAULT 0, input_request TEXT, model_info TEXT, review_batch TEXT,
                request_message INTEGER REFERENCES messages(id) ON DELETE SET NULL,
                repository TEXT NOT NULL REFERENCES repositories(path)
            );
            CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, id);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks, job INTEGER REFERENCES jobs,
                speaker TEXT NOT NULL, body TEXT NOT NULL, revision TEXT, model_info TEXT,
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS task_messages ON messages(task,id);
            CREATE INDEX IF NOT EXISTS job_messages ON messages(job);
            CREATE TABLE IF NOT EXISTS issues (
                id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks,
                opener TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open',
                decision_message INTEGER REFERENCES messages(id)
            );
        """)
        self.db.executescript(clusters.SCHEMA + prorab.SCHEMA + builder.SCHEMA)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings(id,instance,parallelism,halted) VALUES(1,?,1,0)",
                            (uuid.uuid4().hex[:12],))
            clusters.initialize(self)
            for table in ("build_hosts", "clusters", "cluster_hosts"):
                columns = {row["name"] for row in self.rows(f"PRAGMA table_info({table})")}
                if table != "cluster_hosts" and "repositories" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN repositories TEXT NOT NULL DEFAULT '[]'")
                if "version" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            if self.rows("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_models'"):
                self.db.execute("INSERT INTO agent_settings(role,model) SELECT role,model FROM agent_models")
                self.db.execute("DROP TABLE agent_models")
            setting_columns = {row["name"] for row in self.rows("PRAGMA table_info(settings)")}
            if "ydb_root" not in setting_columns:
                self.db.execute("ALTER TABLE settings ADD COLUMN ydb_root TEXT NOT NULL DEFAULT ''")
            for name in ("auto_resolve_conflicts", "allow_local_builds"):
                if name not in setting_columns:
                    self.db.execute(f"ALTER TABLE settings ADD COLUMN {name} INTEGER NOT NULL DEFAULT 1")
            if "prorab_limit" not in setting_columns:
                self.db.execute("ALTER TABLE settings ADD COLUMN prorab_limit INTEGER NOT NULL DEFAULT 1")
                self.db.execute("ALTER TABLE settings ADD COLUMN prorab_cursor TEXT NOT NULL DEFAULT ''")
            repository_columns = {row["name"] for row in self.rows("PRAGMA table_info(repositories)")}
            if "registered" not in repository_columns:
                self.db.execute("ALTER TABLE repositories ADD COLUMN registered INTEGER NOT NULL DEFAULT 1")
            if "pr_upstream" not in repository_columns:
                self.db.execute("ALTER TABLE repositories ADD COLUMN pr_upstream INTEGER")
            if "pr_fork" not in repository_columns:
                self.db.execute("ALTER TABLE repositories ADD COLUMN pr_fork TEXT")
            if "decision_message" not in {row["name"] for row in self.rows("PRAGMA table_info(issues)")}:
                self.db.execute("ALTER TABLE issues ADD COLUMN decision_message INTEGER REFERENCES messages(id)")
            self.db.execute("""CREATE INDEX IF NOT EXISTS issue_decisions ON issues(decision_message)
                               WHERE decision_message IS NOT NULL""")
            task_columns = {row["name"] for row in self.rows("PRAGMA table_info(tasks)")}
            if "failed_code_reviews" not in task_columns:
                # Existing turns start with a fresh budget. Old review outcomes alone cannot
                # tell us whether the final handoff was rework, approval or reconciliation.
                self.db.execute("ALTER TABLE tasks ADD COLUMN failed_code_reviews INTEGER NOT NULL DEFAULT 0")
                self.db.execute("ALTER TABLE tasks ADD COLUMN redesign_count INTEGER NOT NULL DEFAULT 0")
                self.db.execute("""ALTER TABLE tasks ADD COLUMN approved_design_message INTEGER
                                   REFERENCES messages(id) ON DELETE SET NULL""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS approved_design_messages ON tasks(approved_design_message)
                               WHERE approved_design_message IS NOT NULL""")
            if "draft_version" not in task_columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN draft_version INTEGER NOT NULL DEFAULT 1")
            if "finding" not in task_columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN finding INTEGER REFERENCES findings")
                self.db.execute("ALTER TABLE tasks ADD COLUMN autonomous INTEGER NOT NULL DEFAULT 0")
            prorab.initialize_findings(self)
            if "experiments" not in task_columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN experiments INTEGER NOT NULL DEFAULT 1")
            if "auto_merge" not in task_columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN auto_merge INTEGER NOT NULL DEFAULT 0")
            for setting in ("human_design_review", "human_code_review"):
                if setting not in task_columns:
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {setting} INTEGER NOT NULL DEFAULT 0")
            job_columns = {row["name"] for row in self.rows("PRAGMA table_info(jobs)")}
            if "investigation" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN investigation INTEGER REFERENCES investigations")
                self.db.execute("ALTER TABLE jobs ADD COLUMN autonomous INTEGER NOT NULL DEFAULT 0")
                self.db.execute("ALTER TABLE jobs ADD COLUMN uncertain INTEGER NOT NULL DEFAULT 0")
            if "waiting_task" not in {row["name"] for row in self.rows("PRAGMA table_info(investigations)")}:
                self.db.execute("ALTER TABLE investigations ADD COLUMN waiting_task INTEGER")
                # Explicit planner waits are checkout-wide. Scheduling waits for the newest task it allocated.
                self.db.execute("""UPDATE investigations SET waiting_task=(
                                       SELECT max(task) FROM findings WHERE investigation=investigations.id)
                                   WHERE status='task' AND NOT EXISTS (
                                       SELECT 1 FROM jobs WHERE id=investigations.last_turn AND outcome='wait')""")
            for column in ("cluster", "assignment", "author_checks", "pending_review", "delivery_event"):
                if column not in job_columns:
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
            self.db.execute("""CREATE INDEX IF NOT EXISTS task_delivery_events ON jobs(task,id)
                               WHERE delivery_event IS NOT NULL""")
            if "review_batch" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN review_batch TEXT")
            if "scope" not in {row["name"] for row in self.rows("PRAGMA table_info(issues)")}:
                self.db.execute("ALTER TABLE issues ADD COLUMN scope TEXT NOT NULL DEFAULT 'code'")
                # Preserve a pending initial design gate. When a task has already submitted
                # code, keep legacy issues for verification against an implementation.
                for row in self.rows("""SELECT DISTINCT task FROM issues WHERE state='open'
                                        AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.task=issues.task
                                                        AND stage='implement' AND outcome='submit')"""):
                    if self.design_pending(row["task"]):
                        self.db.execute("UPDATE issues SET scope='design' WHERE task=? AND state='open'", (row["task"],))
            if "model_info" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN model_info TEXT")
            if "model_info" not in {row["name"] for row in self.rows("PRAGMA table_info(messages)")}:
                self.db.execute("ALTER TABLE messages ADD COLUMN model_info TEXT")
            if "merge_target" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN merge_target TEXT")
            self.db.execute("""CREATE INDEX IF NOT EXISTS completed_task_reconciliations ON jobs(task,id)
                               WHERE status='done' AND merge_target IS NOT NULL AND result_revision IS NOT NULL""")
            if "auto_merge_destination" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN auto_merge_destination TEXT")
            if "auto_merge_scan_revision" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN auto_merge_scan_revision TEXT")
            if "retry_at" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
            if "request_message" not in job_columns:
                self.db.execute("""ALTER TABLE jobs ADD COLUMN request_message INTEGER
                                   REFERENCES messages(id) ON DELETE SET NULL""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS job_requests ON jobs(request_message)
                               WHERE request_message IS NOT NULL""")
            if "input_request" not in job_columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN input_request TEXT")
                # Older turns kept the question only in their [input] thread message.
                for turn in self.rows("""SELECT j.id, (SELECT substr(body, 9) FROM messages
                                         WHERE job=j.id AND speaker IN ('author','reviewer')
                                           AND body LIKE '[input] %' ORDER BY id DESC LIMIT 1) AS question
                                         FROM jobs j WHERE j.status='waiting_input'"""):
                    if turn["question"]:
                        request = json.dumps({"question": turn["question"], "options": []})
                        self.db.execute("UPDATE jobs SET input_request=? WHERE id=?", (request, turn["id"]))
            for name in ("conflict_pull", "branch_reservation", "publication_branch", "pull_pins",
                         "upstream_publication_branch", "retired_publications", "pr_commits"):
                if name not in task_columns:
                    self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} TEXT")
            if "legacy_publication_branch" not in task_columns:
                # Preserve the old same-repository head before Fork can reserve a new name.
                self.db.execute("ALTER TABLE tasks ADD COLUMN legacy_publication_branch TEXT")
                self.db.execute("""UPDATE tasks SET legacy_publication_branch=coalesce(publication_branch, branch)
                                   WHERE state!='draft' AND branch IS NOT NULL""")
            for table in ("tasks", "jobs"):
                # Task branches, worktrees and turn handles outlive deleted rows.
                self.db.execute(f"""INSERT INTO id_sequences(name,last_id)
                                    VALUES(?,(SELECT coalesce(max(id),0) FROM {table}))
                                    ON CONFLICT(name) DO UPDATE SET last_id=max(last_id,excluded.last_id)""", (table,))
                if "repository" not in {row["name"] for row in self.rows(f"PRAGMA table_info({table})")}:
                    # Only the single-checkout schema needs its original path imported.
                    original = self.one("SELECT repository FROM settings WHERE id=1")["repository"]
                    self.register(original)
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN repository TEXT REFERENCES repositories(path)")
                    self.db.execute(f"UPDATE {table} SET repository=?", (original,))
            publication_version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if publication_version < 7:
                self.recover_retired_publications(publication_version)
                self.db.execute("PRAGMA user_version=7")
            self.db.execute("""CREATE INDEX IF NOT EXISTS reserved_task_branches
                               ON tasks(repository, branch, publication_branch)
                               WHERE state!='draft' AND branch IS NOT NULL""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS delivered_publication_branches
                               ON tasks(repository, coalesce(publication_branch, branch), revision)
                               WHERE state='delivered'""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS delivered_task_branches
                               ON tasks(repository, branch, revision) WHERE state='delivered'""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS delivered_upstream_branches
                               ON tasks(repository, coalesce(upstream_publication_branch, branch), revision)
                               WHERE state='delivered'""")
            # A stopped controller cannot know which services restarted or whether
            # a query committed. Never run remote cleanup or blindly replay it.
            self.db.execute("UPDATE reservations SET cleaning=1,manual_cleanup=1")
            for old in self.rows("""SELECT * FROM jobs WHERE stage='experiment' AND cluster IS NOT NULL
                                    AND status IN ('queued','running','failed')"""):
                job = load_turn(old)
                if job["cluster"].get("deployment") != "ydb":
                    self.finish(job, {"action": "inconclusive", "message":
                                "Generic deployments have been retired. Submit a new YDB experiment with YQL."},
                                job["revision"])
                elif job["status"] == "running":
                    self.interrupt_ydb(job)
            # Planning has no external writes. Reconsider the still-ready investigation.
            self.db.execute("UPDATE jobs SET status='done',outcome='interrupted' WHERE stage='prorab' AND status='running'")
            self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
            prorab.cancel_obsolete_experiments(self)
            builder.initialize(self)

    def interrupt_ydb(self, job):
        if job["autonomous"]:
            self.db.execute("UPDATE jobs SET uncertain=1 WHERE id=?", (job["id"],))
        self.finish(job, {"action": "inconclusive", "message":
                    "YDB run interrupted. Verify the installation and query outcome before scheduling another run."},
                    job["revision"])

    def recover_retired_publications(self, version):
        # Older stores logged each new reservation but kept only the current head in tasks.
        reservation = re.compile(r"Using (?P<prefix>zavod-upstream/(?P<destination>[0-9]+)/)?(?P<branch>[^/]+/[^/]+/[^/]+) "
                                 r"for publication because the previous name is unavailable\.")
        delivered = "Delivered reviewed revision on the local task branch."
        targets = [("direct", PUBLICATION_COLUMNS["fork"])]
        if version < 4:
            targets.insert(0, ("legacy", "legacy_publication_branch"))
        if version < 2:
            targets.extend(PUBLICATION_COLUMNS.items())
        tasks = self.rows("""SELECT tasks.id, branch, publication_branch, upstream_publication_branch,
                                    legacy_publication_branch, pull_pins, retired_publications, pr_upstream, pr_fork
                             FROM tasks JOIN repositories ON repository=path
                             WHERE branch IS NOT NULL
                               AND (publication_branch IS NOT NULL OR upstream_publication_branch IS NOT NULL)""")
        for task in tasks:
            host, _, source = (task["pr_fork"] or "").partition("/")
            fork = (host, int(source)) if host and source.isdecimal() else None
            pull_pins = json.loads(task["pull_pins"] or "[]")
            pins = {(pin["host"], pin["repository_id"]) for pin in pull_pins}
            messages = self.rows("""SELECT id, body, revision FROM messages
                                    WHERE task=? AND speaker='scheduler' AND revision IS NOT NULL
                                      AND (body=? OR (job IS NULL AND body GLOB 'Using *'))
                                    ORDER BY id""", task["id"], delivered)
            replacements = {message["id"]: match for message in messages
                            if (match := reservation.fullmatch(message["body"]))}
            originals = {int(match["destination"]) for match in replacements.values() if match["destination"]}
            originals.add(task["pr_upstream"])
            records = json.loads(task["retired_publications"] or "[]")
            recorded_heads = {(record["host"], record["repository_id"], record["source_id"], record["head"])
                              for record in records}
            recorded_names = {record["head"] for record in records}
            record_count = len(records)
            for target, column in targets:
                legacy = target == "legacy"
                direct = target == "direct"
                if direct and task["legacy_publication_branch"]:
                    continue
                if legacy:
                    # The legacy head was saved at fork migration, before any later Fork reservations.
                    terminal = next(((message_id, match) for message_id, match in replacements.items()
                                     if not match["prefix"] and match["branch"] == task[column]), None)
                else:
                    # The last reservation for this destination must agree with the saved head.
                    terminal = next(((message_id, match) for message_id, match in reversed(replacements.items())
                                     if bool(match["destination"]) == (target == "original")), None)
                if terminal is None or terminal[1]["branch"] != task[column]:
                    continue
                last_id, last = terminal
                legacy_original = legacy
                original_fork_id = None
                if legacy:
                    host = repository_id = source_id = None
                elif direct:
                    # A standalone checkout also wrote unprefixed reservations. After
                    # fork adoption, the pin still identifies its destination after an update.
                    destinations = {(host, repository_id) for host, repository_id in pins
                                    if (host, repository_id) != fork and task["pr_upstream"] in (None, repository_id)}
                    if len(destinations) > 1:
                        reserved_revision = next(message["revision"] for message in messages if message["id"] == last_id)
                        destinations.intersection_update((pin["host"], pin["repository_id"]) for pin in pull_pins
                                                         if pin["revision"] == reserved_revision)
                        if len(destinations) != 1:
                            continue
                    if len(destinations) == 1:
                        (host, repository_id), = destinations
                        if fork is None and task["pr_upstream"] is None and len(pins) == 1:
                            # The sole pin may be from an automatically selected Fork.
                            # Its verified Original can still have a PR on the displaced head.
                            original_fork_id = repository_id
                    else:
                        # The reservation committed before the push and PR creation.
                        # With no direct pin, the saved preference or the verified Original
                        # on refresh supplies the repository identity.
                        host = fork[0] if fork else None
                        repository_id = task["pr_upstream"]
                        legacy_original = repository_id is None
                    source_id = repository_id
                elif target == "original":
                    repository_id = int(last["destination"])
                    if fork:
                        host, source_id = fork
                    else:
                        hosts = {host for host, destination in pins if destination == repository_id}
                        if len(hosts) > 1 or (hosts and task["pr_upstream"] != repository_id):
                            continue
                        host = next(iter(hosts), None)
                        # The reservation identifies the Original. Overview checks the
                        # PR source against the fork it verifies for that Original.
                        source_id = None
                else:
                    # Checkouts can publish to their origin without setting a fork preference.
                    # A saved pin identifies that destination if it is unambiguous.
                    destinations = {pin for pin in pins if pin[1] not in originals}
                    if fork:
                        host, repository_id = fork
                    elif len(destinations) == 1:
                        (host, repository_id), = destinations
                    elif not destinations:
                        host = None
                        repository_id = None
                    else:
                        continue
                    source_id = repository_id
                if version >= 6 and original_fork_id is None:
                    continue
                prefix = last["prefix"] or ""
                # The first reservation displaces the default head. Later ones displace
                # the preceding reservation. Delivery messages identify approved revisions for each head.
                head = prefix + task["branch"]
                revisions = set()
                retired = set()
                for message in messages:
                    revision = message["revision"]
                    if message["body"] == delivered:
                        revisions.add(revision)
                        continue
                    replacement = replacements.get(message["id"])
                    if replacement and replacement["prefix"] == last["prefix"]:
                        retired.update((head, approved) for approved in revisions)
                        if message["id"] == last_id:
                            break
                        head = prefix + replacement["branch"]
                        revisions = {revision}
                scope = dict(host=host, source_id=source_id, repository_id=repository_id)
                if legacy_original:
                    scope["legacy_original"] = True
                original_scope = dict(host=host, source_id=None, repository_id=None,
                                      legacy_original=True, fork_id=original_fork_id)
                for head, revision in sorted(retired):
                    # Preserve existing scoped history when replaying an older backfill.
                    already_recorded = (head in recorded_names if not direct and (version == 1 or host is None)
                                        else (host, repository_id, source_id, head) in recorded_heads)
                    if version < 6 and (legacy_original or not already_recorded):
                        record = dict(scope, head=head, revision=revision)
                        if record not in records:
                            records.append(record)
                    if original_fork_id is not None:
                        record = dict(original_scope, head=head, revision=revision)
                        if record not in records:
                            records.append(record)

            if len(records) != record_count:
                self.db.execute("UPDATE tasks SET retired_publications=? WHERE id=?",
                                (json.dumps(records), task["id"]))

    def rows(self, sql, *args):
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise Invalid("No matching record")
        return dict(row)

    def config(self):
        config = self.one("""SELECT id,instance,parallelism,prorab_limit,halted,auto_resolve_conflicts,
                             allow_local_builds,ydb_root,
                             (SELECT path FROM repositories WHERE registered=1 ORDER BY rowid LIMIT 1) AS repository
                             FROM settings WHERE id=1""")
        settings = {row["role"]: row for row in self.rows("SELECT * FROM agent_settings")}
        for field, column in MODEL_FIELDS.items():
            config[field] = {role: settings.get(role, {}).get(column) for role in AGENT_ROLES}
        config["fast_modes"] = {role: bool(value) if value is not None else None
                                for role, value in config["fast_modes"].items()}
        config["auto_resolve_conflicts"] = bool(config["auto_resolve_conflicts"])
        config["allow_local_builds"] = bool(config["allow_local_builds"])
        return config

    def controller_directory(self, value, workspace):
        if not isinstance(value, str) or not value.isprintable():
            raise Invalid("Enter a YDB controller directory or leave it blank")
        value = value.strip()
        if not value:
            return ""
        path = Path(value)
        if not path.is_absolute():
            raise Invalid("Enter an absolute YDB controller directory on the server")
        try:
            path = path.resolve()
        except (OSError, RuntimeError) as error:
            raise Invalid(f"Cannot resolve the YDB controller directory: {error}") from None
        # The controller executes tools from this directory with the server's privileges.
        managed = [workspace.state / "worktrees", workspace.state / "scratch", *self.repositories()]
        if any(path.is_relative_to(directory) for directory in managed):
            raise Invalid("Choose a YDB controller directory outside repositories and agent worktrees")
        return str(path)

    def register(self, repository):
        self.db.execute("""INSERT INTO repositories(path) VALUES(?)
                           ON CONFLICT(path) DO UPDATE SET registered=1""", (repository,))
        return {"repository": repository}

    def repositories(self, *, include_unregistered=False):
        return [row["path"] for row in self.rows(
            "SELECT path FROM repositories WHERE registered=1 OR ? ORDER BY path", include_unregistered)]

    def pr_target(self, repository):
        row = self.one("SELECT pr_upstream,pr_fork FROM repositories WHERE path=?", repository)
        return row["pr_upstream"], row["pr_fork"]

    def set_pr_target(self, repository, upstream, fork):
        self.db.execute("UPDATE repositories SET pr_upstream=?,pr_fork=? WHERE path=?", (upstream, fork, repository))

    def resource_repositories(self, data, current):
        # Unregistering the last allowed checkout must never open a resource to everyone.
        previous = json.loads(current.get("repositories", "[]"))
        paths = data.get("repositories", previous)
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise Invalid("Expected a list of repository paths")
        if set(paths).difference(previous, self.repositories()):
            raise Invalid("Choose registered repository paths. Reopen the form.")
        return json.dumps(sorted(set(paths)))

    def build_hosts(self):
        hosts = self.rows("SELECT * FROM build_hosts ORDER BY id")
        for host in hosts:
            host["repositories"] = json.loads(host["repositories"])
        return hosts

    def allowed_build_hosts(self, repository, *, cluster_hosts=()):
        hosts = self.build_hosts()
        if not hosts:
            return None
        # A second login or known SSH alias must not bypass a machine's restriction.
        names = {host["id"]: host_key(host["hostname"]) for host in hosts}
        denied = {names[host["id"]] for host in hosts if not allows_repository(host, repository)}
        machines = {row["machine"] for row in self.rows("SELECT machine FROM cluster_members")}
        denied.update(row["address"] for row in self.rows("SELECT address FROM cluster_member_addresses"))
        # A builder may not have reported its machine yet. Keep reserved addresses
        # excluded even if the latest cluster probe failed or changed addresses.
        for node in self.reservation_nodes():
            denied.add(host_key(node["hostname"]))
            if address := node["identity"].get("address"):
                denied.add(host_key(address))
            machines.add(node["identity"]["machine"])
        # A policy can start at either the SSH alias or the IP. Follow all
        # known links, including multiple observations of the same name.
        builders = set(names.values())
        aliases = defaultdict(set)

        def link(name, machine):
            # A cluster connection can change targets. Its name must not
            # join unrelated machines unless a builder actually uses it.
            if name in builders:
                aliases[name].add(("machine", machine))
                aliases[("machine", machine)].add(name)

        for row in self.rows("SELECT host,machine FROM build_host_machines"):
            link(names[row["host"]], row["machine"])
        for row in self.rows("SELECT * FROM observed_addresses"):
            link(row["hostname"], row["machine"])
            link(row["address"], row["machine"])
        for host in cluster_hosts:
            if identity := host.get("identity"):
                address = host_key(identity["address"])
                link(address, identity["machine"])
                if host["cluster_id"]:
                    denied.add(address)
        denied.update(("machine", machine) for machine in machines)
        pending = list(denied)
        while pending:
            for alias in aliases[pending.pop()] - denied:
                denied.add(alias)
                pending.append(alias)
        if denied.isdisjoint(builders) and not any(host["repositories"] for host in hosts):
            return None
        return [host["hostname"] for host in hosts if names[host["id"]] not in denied]

    def cluster_hosts(self):
        return self.rows("""SELECT h.*, m.cluster AS cluster_id, m.machine AS expected_machine,
                            m.account AS expected_account FROM cluster_hosts h
                            LEFT JOIN cluster_members m ON m.host=h.id ORDER BY h.id""")

    def excluded_machines(self):
        machines = {row["machine"] for row in self.rows("SELECT machine FROM build_host_machines")}
        # A registered builder is never a deployment target, even before its
        # first successful probe. Cluster probes may already identify it.
        builders = {host_key(row["hostname"]) for row in self.rows("SELECT hostname FROM build_hosts")}
        if builders:
            machines.update(row["machine"] for row in self.rows("SELECT * FROM observed_addresses")
                            if row["hostname"] in builders or row["address"] in builders)
            machines.update(row["machine"] for row in self.rows("SELECT machine,address FROM cluster_member_addresses")
                            if row["address"] in builders)
        machines.update(node["identity"]["machine"] for node in self.reservation_nodes(recovery_only=True))
        return machines

    def reservation_nodes(self, *, recovery_only=False):
        # A legacy reservation must outlive removal of its old SSH connections.
        for row in self.rows("SELECT cluster,snapshot FROM reservations WHERE manual_cleanup=1 OR ?", not recovery_only):
            for node in json.loads(row["snapshot"])["nodes"]:
                yield {**node, "cluster_id": row["cluster"]}

    def forget_builder_machines(self, host):
        machines = self.rows("SELECT machine FROM build_host_machines WHERE host=?", host["id"])
        if not machines:
            return
        # A builder rename or removal must not release a known cluster alias.
        for row in machines:
            clusters.remember_addresses(self, row["machine"], host["hostname"])
        # Policies group logins by hostname. Keep the observations on one
        # remaining login until the last connection to that name goes away.
        hostname = host_key(host["hostname"])
        for other in self.rows("SELECT id,hostname FROM build_hosts WHERE id!=?", host["id"]):
            if host_key(other["hostname"]) == hostname:
                self.db.execute("UPDATE OR IGNORE build_host_machines SET host=? WHERE host=?",
                                (other["id"], host["id"]))
                break
        self.db.execute("DELETE FROM build_host_machines WHERE host=?", (host["id"],))

    def forget_unused_addresses(self):
        # Keep a verified association while either endpoint is still registered,
        # even if the SSH account that made the observation has been removed.
        registered = {host_key(row["hostname"]) for row in self.rows(
            "SELECT hostname FROM build_hosts UNION ALL SELECT hostname FROM cluster_hosts")}
        unused = [(row["hostname"], row["address"]) for row in self.rows(
            "SELECT DISTINCT hostname,address FROM observed_addresses")
            if row["hostname"] not in registered and row["address"] not in registered]
        self.db.executemany("DELETE FROM observed_addresses WHERE hostname=? AND address=?", unused)

    def configure_host(self, cmd, data):
        dedicated = cmd.endswith("-cluster-host")
        if dedicated and "repositories" in data:
            raise Invalid("Set allowed repositories on the cluster")
        table, other = ("cluster_hosts", "build_hosts") if dedicated else ("build_hosts", "cluster_hosts")
        current = {}
        if not cmd.startswith("add-"):
            host = integer(data.get("host"), "host")
            current = self.one(f"SELECT * FROM {table} WHERE id=?", host)
            if "version" in data and integer(data["version"], "version") != current["version"]:
                if dedicated:
                    raise Invalid("Cluster host changed. Close this dialog and reopen it to review the current connection.")
                raise Invalid("Build host changed. Reopen the form.")
            if not dedicated:
                builder.guard_host(self, host)
            if dedicated and self.rows("SELECT 1 FROM cluster_members WHERE host=?", host):
                raise Invalid("Remove this host from its cluster before changing the connection")
            if cmd.startswith("remove-"):
                if not dedicated:
                    self.forget_builder_machines(current)
                self.db.execute(f"DELETE FROM {table} WHERE id=?", (host,))
                self.forget_unused_addresses()
                return {"id": host}
        values = host_values({**current, **data})
        hostname = host_key(values[1])
        if any(host_key(row["hostname"]) == hostname for row in self.rows(f"SELECT hostname FROM {other}")):
            raise Invalid("Build hosts and dedicated cluster hosts must be separate machines")
        if current:
            renamed = host_key(current["hostname"]) != hostname
            if not dedicated and values[1:] != tuple(current[key] for key in ("hostname", "ssh_user", "port")):
                self.db.execute("DELETE FROM build_environments WHERE host=?", (host,))
            if not dedicated and renamed:
                self.forget_builder_machines(current)
            self.db.execute(f"UPDATE {table} SET name=?,hostname=?,ssh_user=?,port=?,version=version+1 WHERE id=?",
                            (*values, host))
            if renamed:
                self.forget_unused_addresses()
        else:
            host = self.db.execute(f"INSERT INTO {table}(name,hostname,ssh_user,port) VALUES(?,?,?,?)",
                                   values).lastrowid
        if not dedicated:
            paths = self.resource_repositories(data, current)
            self.db.execute("UPDATE build_hosts SET repositories=? WHERE id=?", (paths, host))
        saved = self.one(f"SELECT * FROM {table} WHERE id=?", host)
        if not dedicated:
            saved["repositories"] = json.loads(saved["repositories"])
        return saved

    def select_repository(self, selector):
        paths = self.repositories()
        if not paths:
            raise Invalid("Register a repository first")
        if selector is not None:
            selector = nonempty(selector, "repo")
            if selector in paths:
                return selector
            paths = [path for path in paths if Path(path).name == selector]
            if not paths:
                raise Invalid(f"Unknown repository: {selector}")
        if len(paths) != 1:
            raise Invalid("Choose a repository by its registered path or a unique checkout name")
        return paths[0]

    def task(self, task_id):
        return self.one("""SELECT id,title,description,criteria,design,priority,state,branch,base,revision,repository,
                                  experiments,auto_merge,human_design_review,human_code_review,finding,autonomous,
                                  failed_code_reviews,redesign_count,approved_design_message
                           FROM tasks WHERE id=?""", integer(task_id, "task"))

    def list_tasks(self, selector, include_merged):
        if type(include_merged) is not bool:
            raise Invalid("include_merged must be a boolean")
        conditions = []
        args = []
        if not include_merged:
            conditions.append("state!='merged'")
        if selector is not None:
            conditions.append("repository=?")
            args.append(self.select_repository(selector))
        scope = " WHERE " + " AND ".join(conditions) if conditions else ""
        tasks = self.rows(f"""SELECT id,title,state,priority,branch,revision,repository,auto_merge
                              FROM tasks{scope} ORDER BY id""", *args)
        if not tasks:
            return tasks
        groups = self.rows(f"""SELECT task,stage,status,count(*) AS count FROM jobs
                               WHERE status IN ('queued','running','waiting_input','failed')
                                 AND task IN (SELECT id FROM tasks{scope})
                               GROUP BY task,stage,status ORDER BY min(id)""", *args)
        by_task = {}
        for group in groups:
            task_id = group.pop("task")
            by_task.setdefault(task_id, []).append(group)
        for task in tasks:
            summary = by_task.get(task["id"], [])
            task["turn_summary"] = summary
            task["waiting_input"] = int(any(group["status"] == "waiting_input" for group in summary))
        # Keep the earliest positive deadline and its own diagnostic, even after it elapses.
        by_id = {task["id"]: task for task in tasks}
        for retry in self.rows(f"""SELECT task,retry_at,error AS reason FROM jobs
                                   WHERE stage='auto_merge' AND status='queued' AND retry_at>0
                                     AND task IN (SELECT id FROM tasks{scope})
                                   ORDER BY retry_at,id""", *args):
            task_id = retry.pop("task")
            by_id[task_id].setdefault("deferred_auto_merge", retry)
        return tasks

    def delivery_version(self, task_id):
        # Delivering the same commit again must invalidate the previous review.
        return self.one("""SELECT coalesce(max(id), 0) AS version FROM jobs
                           WHERE task=? AND delivery_event IS NOT NULL""", task_id)["version"]

    def withdrawn_publications(self, repository):
        tasks = self.rows(f"""SELECT {DELIVERY_COLUMNS}, retired_publications, withdrawals.revisions
                              FROM tasks JOIN (
                                  SELECT task, group_concat(DISTINCT result_revision) AS revisions FROM jobs
                                  WHERE repository=? AND delivery_event='withdrawn' GROUP BY task
                              ) withdrawals ON withdrawals.task=tasks.id WHERE repository=?""", repository, repository)
        for task in tasks:
            load_delivery(task)
            task["rework_revisions"] = task.pop("revisions").split(",")
        return tasks

    def delivered_tasks(self, repository, *, include_publications=False, include_retired=False, review_task=None):
        if include_publications or review_task is not None:
            # Only conflict jobs need the original message. Their revision can change on pause.
            scope = """state IN ('delivered','merged') OR rework.task IS NOT NULL
                       OR conflict_pull IS NOT NULL OR pull_pins IS NOT NULL"""
            history_scope = ""
            checkpoints = ""
            arguments = [repository, repository]
            if review_task is not None:
                # External PRs can stay at an earlier submission even before the first delivery.
                scope = "tasks.id=?"
                history_scope = "AND task=?"
                checkpoints = """UNION ALL
                                 SELECT task, result_revision FROM jobs
                                 WHERE repository=? AND task=? AND stage='implement' AND status='done' AND outcome='submit'"""
                arguments = [repository, review_task] * 3
            tasks = self.rows(f"""WITH approvals AS (
                                     SELECT task, CASE WHEN delivery_event='withdrawn' THEN result_revision
                                         ELSE (SELECT revision FROM messages WHERE job=jobs.id ORDER BY id LIMIT 1)
                                     END AS approved
                                     FROM jobs WHERE repository=? AND (merge_target IS NOT NULL OR delivery_event='withdrawn')
                                     {history_scope}
                                     {checkpoints}
                                 ), rework AS (
                                     SELECT task, group_concat(DISTINCT approved) AS revisions
                                     FROM approvals WHERE approved IS NOT NULL GROUP BY task
                                 )
                                 SELECT {UPDATE_COLUMNS}, retired_publications, coalesce(rework.revisions, '') AS rework_revisions
                                 FROM tasks LEFT JOIN rework ON rework.task=tasks.id
                                 WHERE repository=? AND ({scope}) ORDER BY id DESC""",
                              *arguments)
            for task in tasks:
                revisions = task["rework_revisions"]
                task["rework_revisions"] = revisions.split(",") if revisions else []
        else:
            columns = DELIVERY_COLUMNS + ", retired_publications" if include_retired else UPDATE_COLUMNS
            tasks = self.rows(f"""SELECT {columns} FROM tasks
                                 WHERE repository=? AND state='delivered' ORDER BY id DESC""", repository)
        return [load_delivery(task) for task in tasks]

    def periodic_pull_tasks(self, repository):
        # A deferred merge still owns its revision. A failed turn needs an explicit retry.
        merging = {(job["task"], job["revision"]) for job in self.rows(
            """SELECT task,revision FROM jobs WHERE repository=? AND stage='auto_merge'
               AND status IN ('queued','running')""", repository)}
        return [task for task in self.delivered_tasks(repository) if (task["id"], task["revision"]) not in merging]

    def delivered_task(self, task_id, repository, revision, *, allow_merged=False):
        task = self.one(f"""SELECT {UPDATE_COLUMNS}, description,repository,auto_merge
                            FROM tasks WHERE id=?""", integer(task_id, "task"))
        states = ("delivered", "merged") if allow_merged else ("delivered",)
        if task["repository"] != repository or task["state"] not in states or task["revision"] != revision:
            raise Invalid("Choose a delivered branch at its approved revision in this repository.")
        return load_delivery(task)

    def remember_pr_commit(self, task, revision):
        commits = {**task["pr_commits"], revision: task["revision"]}
        if not self.db.execute("UPDATE tasks SET pr_commits=? WHERE id=? AND revision=? AND state='delivered'",
                               (json.dumps(commits), task["id"], task["revision"])).rowcount:
            raise Invalid("The approved revision changed before publication.")

    def remember_pull(self, task, pull_pin, *, new_resolution=False):
        previous = task.get("pull_pins", [])
        pins = previous
        if new_resolution:
            # A new resolution supersedes any pending push, even for another PR target.
            pins = [{key: value for key, value in pin.items() if key != "auto_update"} for pin in pins]
        if pull_pin is not None:
            destination = (pull_pin["host"], pull_pin["repository_id"])
            pins = [pin for pin in pins if (pin["host"], pin["repository_id"]) != destination]
            pins.append(pull_pin)
        if pins == previous:
            return
        self.db.execute("UPDATE tasks SET pull_pins=? WHERE id=? AND revision=? AND state='delivered'",
                        (json.dumps(pins), task["id"], task["revision"]))

    def queue_conflict_resolution(self, task, base, target, pull_pin, *, job_id, automatic=False):
        task_id = task["id"]
        request = f"Resolve the merge conflicts with {base} at commit {target}."
        # Older deliveries may still rely on conflict_pull for another destination.
        self.remember_pull(task, pull_pin, new_resolution=True)
        self.db.execute("UPDATE tasks SET state='active' WHERE id=?", (task_id,))
        self.enqueue(task_id, "implement", task["revision"], request, merge_target=target, job_id=job_id)
        if automatic:
            self.message(task_id, "scheduler", f"Automatically scheduled conflict resolution against {base} at commit {target}.",
                         task["revision"], job_id)
        else:
            self.message(task_id, "user", request, task["revision"], job_id)
        return self.job(job_id)

    def mark_merged(self, repository, branch, revision):
        tasks = self.rows("""SELECT id,repository,branch,revision FROM tasks
                             WHERE repository=? AND branch=? AND revision=? AND state='delivered'""",
                          repository, branch, revision)
        merged = []
        for task in tasks:
            if self.mark_task_merged(task["id"], task["revision"]):
                merged.append(task)
        return merged

    def mark_task_merged(self, task_id, revision):
        merged = self.db.execute("UPDATE tasks SET state='merged' WHERE id=? AND revision=? AND state='delivered'",
                                 (task_id, revision)).rowcount == 1
        if merged:
            prorab.task_event(self, task_id, "merged", revision)
        return merged

    def reserved_branches(self, repository):
        branches = self.rows("""SELECT branch,publication_branch,upstream_publication_branch,legacy_publication_branch FROM tasks
                                WHERE repository=? AND state!='draft' AND branch IS NOT NULL""", repository)
        return {name for row in branches for name in row.values() if name is not None}

    def draft_for_submission(self, data):
        task = self.task(data.get("task"))
        repository = task["repository"]
        if data.get("repo") is not None and self.select_repository(data["repo"]) != repository:
            raise Invalid("This task belongs to a different repository")
        self.select_repository(repository)
        if task["state"] != "draft":
            raise Invalid("Task is already submitted")
        return task

    def branch_reservation(self, task_id):
        row = self.one("SELECT branch_reservation FROM tasks WHERE id=?", task_id)
        return json.loads(row["branch_reservation"] or "null")

    def save_branch_reservation(self, task_id, reservation):
        self.db.execute("UPDATE tasks SET branch_reservation=? WHERE id=?", (json.dumps(reservation), task_id))

    def queue_submission(self, task, priority, branch, revision, *, auto_merge):
        task_id = task["id"]
        self.db.execute("""UPDATE tasks SET state='active',priority=?,base=?,revision=?,branch=?,auto_merge=?,
                           branch_reservation=NULL WHERE id=?""", (priority, revision, revision, branch, auto_merge, task_id))
        if task["design"] or task["human_design_review"]:
            # The initial stage can change while a draft is being edited. Existing
            # draft issues must still block that first approval.
            self.db.execute("UPDATE issues SET scope='design' WHERE task=? AND state='open'", (task_id,))
            self.enqueue(task_id, "design", revision)
        else:
            self.enqueue(task_id, "implement", revision)
        return self.task(task_id)

    def set_publication_branch(self, task, branch, *, target, head, previous_publications=()):
        column = PUBLICATION_COLUMNS[target]
        task_id = task["id"]
        saved = self.one("SELECT retired_publications FROM tasks WHERE id=?", task_id)["retired_publications"]
        if previous_publications:
            retired = json.loads(saved or "[]")
            retired.extend(publication for publication in previous_publications if publication not in retired)
            saved = json.dumps(retired)
        self.db.execute(f"UPDATE tasks SET {column}=?,retired_publications=? WHERE id=?", (branch, saved, task_id))
        self.message(task["id"], "scheduler", f"Using {head} for publication because the previous name is unavailable.",
                     task["revision"])

    def update_draft(self, task, data):
        if task.get("finding") is not None:
            raise Invalid("Managed drafts cannot be edited")
        if task["state"] != "draft":
            raise Invalid("Only a draft can be edited")
        values = draft_values(data)
        if "title" in values and not values["title"].strip():
            values["title"] = title_from_description(values.get("description", task["description"]))
        if "expected" in data:
            expected = data["expected"]
            if not isinstance(expected, dict) or expected.keys() != values.keys():
                raise Invalid("Provide the original value of each edited draft field")
            expected = draft_values(expected, comparison=True)
            # Service.command holds the scheduler lock from the task read through commit.
            # Compare the effective values (including generated titles) before any write.
            conflicts = {key: task[key] for key, value in values.items()
                         if task[key] != value and not draft_matches(task[key], expected[key])}
            if conflicts:
                raise DraftConflict(conflicts)
        if any(task[key] != value for key, value in values.items()):
            assignments = ",".join(f"{key}=?" for key in values)
            self.db.execute(f"UPDATE tasks SET {assignments},draft_version=draft_version+1 WHERE id=?",
                            (*values.values(), task["id"]))

    def job(self, job_id):
        return load_turn(self.one("SELECT * FROM jobs WHERE id=?", job_id))

    def review_files(self, task):
        row = self.db.execute("SELECT files FROM review_files WHERE task=? AND base=? AND revision=?",
                              (task["id"], task["base"], task["revision"])).fetchone()
        return json.loads(row["files"]) if row else []

    def latest_author_report(self, task_id):
        # A submission can create a commit (including a merge) after the agent replies.
        row = self.db.execute("""SELECT id,result_revision,author_checks FROM jobs
                                 WHERE task=? AND stage='implement' AND status='done' AND outcome='submit'
                                 ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
        if not row or not row["author_checks"] or not row["result_revision"]:
            return None
        return {"turn": row["id"], "revision": row["result_revision"], "checks": json.loads(row["author_checks"])}

    def author_report(self, task_id, revision):
        report = self.latest_author_report(task_id)
        if report and report["revision"] == revision:
            return report
        return None

    def dashboard(self):
        # Retained history includes unregistered repositories and taskless turns.
        tasks = dict(self.db.execute("SELECT state,count(*) FROM tasks GROUP BY state"))
        turns = defaultdict(int)
        stages = defaultdict(dict)
        for stage, status, count in self.db.execute(
                "SELECT stage,status,count(*) FROM jobs GROUP BY stage,status"):
            stages[stage][status] = count
            turns[status] += count
        cleanup = self.one("SELECT count(*) AS total FROM reservations WHERE manual_cleanup=1")
        return {"tasks": tasks, "turns": dict(turns), "stages": dict(stages), "manual_cleanup": cleanup["total"]}

    def turns(self, *, task=None, repository=None, generated=False):
        scope = ""
        order = "j.id"
        if generated:
            scope = "AND (j.investigation IS NOT NULL OR j.task IN (SELECT id FROM tasks WHERE finding IS NOT NULL))"
            order = "(j.status='done'),j.id DESC LIMIT 100"
        turns = self.rows(f"""SELECT j.*, m.body AS proposal, ({SKIPPABLE_EXPERIMENT}) AS can_skip
                             FROM jobs j LEFT JOIN messages m
                               ON m.id=j.request_message AND j.stage='human_design_review' AND j.status='waiting_input'
                             WHERE (? IS NULL OR j.task=?) AND (? IS NULL OR j.repository=?) {scope} ORDER BY {order}""",
                          task, task, repository, repository)
        for turn in turns:
            load_turn(turn)
            if turn.pop("can_skip"):
                turn["can_skip"] = True
            if turn["proposal"] is None:
                del turn["proposal"]
            if turn["input_request"] is not None:
                turn["input_request"] = json.loads(turn["input_request"])
        return turns

    def skip_experiment(self, task_id, data):
        job_id = integer(data.get("job"), "job")
        revision = nonempty(data.get("revision"), "revision")
        # A follow-up stays pinned even if the task has since delivered a newer revision.
        updated = self.db.execute(f"""UPDATE jobs AS j SET status='done',outcome='skipped',result_revision=revision
                                      WHERE j.id=? AND j.task=? AND j.revision=? AND {SKIPPABLE_EXPERIMENT}""",
                                  (job_id, task_id, revision))
        if not updated.rowcount:
            raise Invalid("No matching unstarted local follow-up is queued. Refresh Turns and check the revision.")
        self.message(task_id, "user", f"Skipped local follow-up experiment turn #{job_id} without running it.",
                     revision, job_id)
        return self.job(job_id)

    def turn_attempts(self, ids, repository):
        ids = sorted(set(ids))
        turns = []
        # Leave room for the scope parameters under SQLite's older 999-variable default.
        batch_size = 997
        for offset in range(0, len(ids), batch_size):
            batch = ids[offset:offset + batch_size]
            placeholders = ",".join("?" for _ in batch)
            turns.extend(self.rows(f"""SELECT id, status, attempts FROM jobs
                                       WHERE id IN ({placeholders}) AND (? IS NULL OR repository=?)
                                       ORDER BY id""", *batch, repository, repository))
        return turns

    def retry_turn(self, job, attempt, repository=None):
        if job is None:
            return "not_found"
        if repository is not None and job["repository"] != repository:
            return "outside_repository"
        if job["investigation"] is not None or job["uncertain"]:
            return "managed_turn"
        if job["status"] != "failed":
            return "not_failed"
        # A retry keeps its turn ID. Only retry the failure observed at selection.
        # A null attempt means the client saw no failed turn with that ID.
        if job["attempts"] != attempt:
            return "turn_changed"
        self.db.execute("UPDATE jobs SET status='queued', error=NULL WHERE id=?", (job["id"],))
        self.message(job["task"], "user", f"Retry turn #{job['id']}.", job=job["id"])
        return "queued"

    def retry_selected(self, data):
        if "job" in data or not isinstance(data["jobs"], list) or not data["jobs"]:
            raise Invalid("Provide a nonempty selection of turns in jobs")
        repository = data.get("repo")
        if repository is not None:
            # Keep the exact filter path, even if the checkout was unregistered in the meantime.
            repository = nonempty(repository, "repo")
        attempts = {}
        for item in data["jobs"]:
            if not isinstance(item, dict) or "attempt" not in item:
                raise Invalid("Each selected turn needs an id and attempt")
            job_id = integer(item.get("id"), "job")
            attempt = item["attempt"]
            if attempt is not None:
                attempt = integer(attempt, "attempt")
            attempts.setdefault(job_id, attempt)
        results = []
        for job_id, attempt in attempts.items():
            job = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            results.append({"id": job_id, "outcome": self.retry_turn(job, attempt, repository)})
        return {"results": results}

    def issues(self, task_id):
        return self.rows("SELECT * FROM issues WHERE task=? ORDER BY id", task_id)

    def design_pending(self, task_id):
        for turn in self.rows("SELECT stage,resume_stage,review_batch FROM jobs WHERE task=? AND status!='done'", task_id):
            stage = turn["stage"]
            if stage == "sceptic":
                stage = json.loads(turn["review_batch"])["stage"]
            elif stage == "experiment":
                stage = turn["resume_stage"]
            if stage in ("design", "design_review", "human_design_review"):
                return True
        return False

    def chat(self, task_id, *, helper_turn=None, include_model_info=True):
        condition = "m.task IS ?"
        args = [task_id]
        if helper_turn is not None:
            # Share the helper's earlier conversation across requests, including draft consultations.
            condition += " OR (j.stage='help' AND j.id<=?)"
            args.append(helper_turn)
        columns = "m.*" if include_model_info else "m.id,m.task,m.job,m.speaker,m.body,m.revision,m.created"
        rows = self.rows(f"""SELECT {columns},j.repository FROM messages m LEFT JOIN jobs j ON m.job=j.id
                             WHERE {condition} ORDER BY m.id""", *args)
        return [load_model_info(row) for row in rows] if include_model_info else rows

    def message(self, task_id, speaker, body, revision=None, job=None):
        if task_id is None and job is not None:
            owner = self.one("SELECT investigation FROM jobs WHERE id=?", job)["investigation"]
            if owner is not None:
                return prorab.event(self, owner, speaker, body, revision, job)
        # A resumed job can run with new settings. Keep the selection that produced each agent message.
        agent_job = job if speaker in AGENT_ROLES else None
        return self.db.execute("""INSERT INTO messages(task,job,speaker,body,revision,model_info)
                                  VALUES(?,?,?,?,?,(SELECT model_info FROM jobs WHERE id=?))""",
                               (task_id, job, speaker, body, revision, agent_job)).lastrowid

    def next_id(self, name):
        self.db.execute("UPDATE id_sequences SET last_id=last_id+1 WHERE name=?", (name,))
        return self.one("SELECT last_id FROM id_sequences WHERE name=?", name)["last_id"]

    def enqueue(self, task_id, stage, revision=None, request="", condition="", resume=None, *,
                repository=None, merge_target=None, job_id=None, request_message=None, review_batch=None, cluster=None,
                investigation=None, manual=False):
        autonomous = investigation is not None
        if task_id is not None:
            task = self.task(task_id)
            autonomous = task["autonomous"] and stage != "help" and not manual
            if stage == "experiment" and autonomous:
                prorab.check_permissions(prorab.state(self, task["repository"])["policy"], stage, cluster)
            if stage == "experiment" and not task["experiments"]:
                raise Invalid("Experiments are disabled for this task")
            repository = task["repository"]
        if job_id is None:
            job_id = self.next_id("jobs")
        human_review = stage in ("human_design_review", "human_code_review")
        status = "waiting_input" if human_review else "queued"
        self.db.execute("""INSERT INTO jobs(id,task,stage,revision,request,pass_condition,resume_stage,repository,
                                            merge_target,request_message,review_batch,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (job_id, task_id, stage, revision, request, condition, resume, repository, merge_target,
                         request_message, json.dumps(review_batch) if review_batch is not None else None, status))
        if autonomous:
            self.db.execute("UPDATE jobs SET investigation=?,autonomous=1 WHERE id=?", (investigation, job_id))
        if cluster is not None:
            self.db.execute("UPDATE jobs SET cluster=? WHERE id=?", (json.dumps(cluster_request(cluster)), job_id))
            builder.request(self, repository, revision, job_id)
        if stage == "human_code_review":
            if not task["human_code_review"] or task["state"] == "delivered":
                # An unsolicited review is completed in this transaction without a scheduling pause.
                return job_id
            message = f"Waiting for human code review of revision {revision}."
        elif human_review:
            message = f"Waiting for human review of design proposal in message #{request_message}."
        else:
            message = f"Queued {stage} turn #{job_id}."
        self.message(task_id, "scheduler", message, revision, job_id)
        return job_id

    def new_issue(self, task, opener, body, job=None, *, speaker=None, revision=None, scope="code"):
        body = nonempty(body, "issue")
        issue = self.db.execute("INSERT INTO issues(task,opener,body,scope) VALUES(?,?,?,?)",
                                (task, opener, body, scope)).lastrowid
        self.message(task, speaker or opener, f"Opened issue #{issue}: {body}", revision, job)
        return issue

    def close_issue(self, task, issue, speaker, state, reason, job=None, *, decision_message=None, skip_closed=False,
                    scope=None):
        row = self.one("SELECT * FROM issues WHERE task=? AND id=?", task, integer(issue, "issue"))
        if scope is not None and row["scope"] != scope:
            raise Invalid(f"Issue #{issue} is outside this review's scope")
        if row["state"] != "open":
            if skip_closed:
                # Preserve a human decision made while publication was deferred.
                return
            raise Invalid(f"Issue #{issue} is already {row['state']}")
        if state == "dismissed" and row["opener"] != speaker:
            raise Invalid(f"Only the {row['opener']} who opened issue #{issue} can dismiss it")
        closure = self.message(task, speaker, f"Issue #{issue} {state}: {reason}", job=job)
        self.db.execute("UPDATE issues SET state=?,decision_message=? WHERE id=?",
                        (state, decision_message if decision_message is not None else closure, issue))

    def command_task(self, data):
        task = self.task(data.get("task"))
        if data.get("repo") is not None and self.select_repository(data["repo"]) != task["repository"]:
            raise Invalid("This task belongs to a different repository")
        return task

    def approve_design(self, task, revision, proposal):
        self.db.execute("UPDATE tasks SET failed_code_reviews=0,approved_design_message=? WHERE id=?", (proposal, task))
        self.enqueue(task, "implement", revision, f"Implement the approved design proposal in message #{proposal}.")

    def review_design(self, task, data):
        task_id = task["id"]
        turn = self.job(integer(data.get("job"), "job"))
        revision = turn["revision"]
        # A revised proposal gets a new human review turn even when its Git revision stays the same.
        if (turn["task"] != task_id or turn["stage"] != "human_design_review"
                or turn["status"] != "waiting_input" or task["state"] != "active" or task["revision"] != revision):
            raise Invalid("This design proposal is no longer awaiting review for this task.")
        decision = data.get("decision")
        proposal = f"design proposal in message #{turn['request_message']}"
        if decision == "approve":
            if self.open_blockers(task_id, design=True):
                raise Invalid("Open issues block design approval. Resolve them or request design changes.")
            message = f"Approved {proposal}."
        elif decision == "changes":
            feedback = nonempty(data.get("message"), "design feedback")
            message = f"Requested changes to {proposal}."
            issue = self.new_issue(task_id, "user", feedback, turn["id"], scope="design")
        else:
            raise Invalid("Choose approve or changes for the design decision.")
        self.message(task_id, "user", message, revision, turn["id"])
        self.db.execute("UPDATE jobs SET status='done',outcome=?,result_revision=? WHERE id=?",
                        (decision, revision, turn["id"]))
        if decision == "approve":
            self.approve_design(task_id, revision, turn["request_message"])
        else:
            self.enqueue(task_id, "design", revision, f"Address open issue #{issue} while revising the {proposal}.")
        return self.job(turn["id"])

    def draft_version(self, task_id):
        return self.one("SELECT draft_version FROM tasks WHERE id=?", task_id)["draft_version"]

    def task_for_deletion(self, data):
        task = self.command_task(data)
        if "expected_submitted" in data and (data["expected_submitted"] is not True or task["state"] == "draft"):
            raise Invalid("Expected a submitted task. Refresh and review the current task before deleting it.")
        if "expected_draft_version" in data:
            expected = integer(data["expected_draft_version"], "expected_draft_version")
            if task["state"] != "draft" or self.draft_version(task["id"]) != expected:
                raise Invalid("The draft changed or was submitted. Close this dialog, review the current task, "
                              "then choose Delete task again.")
        return task["id"]

    def delete_task(self, task_id):
        prorab.task_event(self, task_id, "deleted")
        self.db.execute("UPDATE findings SET status='deleted' WHERE task=?", (task_id,))
        # A cancelled deployment may still be executing when its job disappears. The reservation
        # is released only by confirmation of this exact run, even across a controller restart.
        self.db.execute("""UPDATE reservations SET uncertain_repository=(SELECT repository FROM tasks WHERE id=?)
                           WHERE job IN (SELECT id FROM jobs WHERE task=? AND autonomous=1)""", (task_id, task_id))
        self.db.execute("DELETE FROM issues WHERE task=?", (task_id,))
        self.db.execute("DELETE FROM messages WHERE task=?", (task_id,))
        self.db.execute("DELETE FROM jobs WHERE task=?", (task_id,))
        self.db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return {"id": task_id}

    def command(self, cmd, data, workspace):
        if cmd == "prorab":
            return prorab.command(self, data)
        if cmd == "repos":
            return self.repositories()
        if cmd == "add-repo":
            path = Path(nonempty(data.get("path"), "path")).expanduser()
            if not path.is_absolute():
                raise Invalid("Enter an absolute checkout path on the server")
            return self.register(workspace.repository_path(path))
        if cmd == "remove-repo":
            repository = self.select_repository(nonempty(data.get("repo"), "repo"))
            current = prorab.state(self, repository)
            if current["policy"]["enabled"]:
                prorab.configure(self, current, {"enabled": False})
            builder.permission(self, repository, False)
            self.db.execute("UPDATE repositories SET registered=0 WHERE path=?", (repository,))
            return {"repository": repository}
        if cmd == "config":
            if "ydb_root" in data:
                root = self.controller_directory(data["ydb_root"], workspace)
                # Manual readiness belongs to the directory whose bundle was verified.
                # Keep managed artifacts ready across controller directory changes.
                self.db.execute("""UPDATE build_requests SET status='pending',digest=NULL,attempt=NULL,manual_root=NULL
                    WHERE status='ready' AND artifact IS NULL AND job IN
                    (SELECT id FROM jobs WHERE status='queued') AND manual_root IS NOT ?""", (root,))
                self.db.execute("UPDATE settings SET ydb_root=?", (root,))
            if "prorab_limit" in data:
                limit = integer(data["prorab_limit"], "Prorab limit")
                if limit < 0:
                    raise Invalid("Prorab limit must be nonnegative")
                self.db.execute("UPDATE settings SET prorab_limit=?", (limit,))
            if "limit" in data:
                limit = integer(data["limit"], "limit")
                if limit < 1:
                    raise Invalid("limit must be positive")
                self.db.execute("UPDATE settings SET parallelism=?", (limit,))
            for role, column, value in role_overrides(data):
                self.db.execute(f"""INSERT INTO agent_settings(role,{column}) VALUES(?,?)
                                    ON CONFLICT(role) DO UPDATE SET {column}=excluded.{column}""", (role, value))
            for name in ("auto_resolve_conflicts", "allow_local_builds"):
                if name in data:
                    enabled = data[name]
                    if type(enabled) is not bool:
                        raise Invalid(f"{name} must be a boolean")
                    self.db.execute(f"UPDATE settings SET {name}=?", (enabled,))
            return self.config()
        if cmd in ("halt", "resume"):
            self.db.execute("UPDATE settings SET halted=?", (cmd == "halt",))
            return self.config()
        if cmd == "jobs":
            repository = self.select_repository(data["repo"]) if data.get("repo") is not None else None
            if "ids" in data:
                if not isinstance(data["ids"], list):
                    raise Invalid("ids must be a list of turn IDs")
                ids = [integer(job_id, "job") for job_id in data["ids"]]
                return self.turn_attempts(ids, repository)
            return self.turns(repository=repository)
        if cmd == "list":
            return self.list_tasks(data.get("repo"), data.get("include_merged", False))
        if cmd == "draft":
            repository = self.select_repository(data.get("repo"))
            values = {"description": "", "criteria": "", "design": False, **draft_values(data)}
            if not values.get("title", "").strip():
                values["title"] = title_from_description(values["description"])
            task = self.next_id("tasks")
            columns = ",".join(values)
            placeholders = ",".join("?" for _ in values)
            self.db.execute(f"INSERT INTO tasks(id,repository,{columns}) VALUES(?,?,{placeholders})",
                            (task, repository, *values.values()))
            return self.task(task)
        if cmd in ("helper", "chat") and data.get("task") is None:
            if cmd == "chat":
                return self.chat(None)
            return self.queue_helper(None, data)
        if cmd == "retry":
            if "jobs" in data:
                return self.retry_selected(data)
            job = self.job(integer(data.get("job"), "job"))
            attempt = integer(data.get("attempt", job["attempts"]), "attempt")
            outcome = self.retry_turn(job, attempt)
            if outcome == "turn_changed":
                raise Invalid("The selected turn has since run again")
            if outcome != "queued":
                raise Invalid("Only a failed turn can be retried")
            return self.job(job["id"])
        if cmd == "delete":
            return self.delete_task(self.task_for_deletion(data))
        task = self.command_task(data)
        task_id = task["id"]
        if cmd == "skip-experiment":
            return self.skip_experiment(task_id, data)
        if cmd == "show":
            if task["state"] == "draft":
                task["draft_version"] = self.draft_version(task_id)
            if task["state"] == "delivered" and not task["auto_merge"] and task["repository"] in self.repositories():
                task["delivery_version"] = self.delivery_version(task_id)
            return {**task, "review_budget": REVIEW_BUDGET, "author_report": self.author_report(task_id, task["revision"]),
                    "issues": self.issues(task_id), "turns": self.turns(task=task_id)}
        if cmd == "chat":
            return self.chat(task_id)
        # A server still running older code can serve new web assets. Its edit
        # command would silently ignore the comparison, so use a distinct route.
        if cmd in ("edit", "edit-draft"):
            if cmd == "edit-draft" and "expected" not in data:
                raise Invalid("Draft edits require original values")
            self.update_draft(task, data)
            return self.task(task_id)
        if cmd in ("helper", "experiment", "cluster-experiment"):
            self.select_repository(task["repository"])
        if cmd == "helper":
            if task["finding"] is not None and task["state"] == "draft":
                raise Invalid("Managed drafts cannot be edited")
            return self.queue_helper(task_id, data)
        elif cmd == "priority":
            if task["state"] != "active":
                raise Invalid("Only an active task can be reprioritized")
            priority = integer(data.get("priority"), "priority")
            self.db.execute("UPDATE tasks SET priority=? WHERE id=?", (priority, task_id))
        elif cmd == "enable-auto-merge":
            if task["state"] != "active":
                raise Invalid("Automatic merge can only be enabled on an active task")
            self.db.execute("UPDATE tasks SET auto_merge=1 WHERE id=?", (task_id,))
        elif cmd == "reply":
            body = nonempty(data.get("message"), "message")
            turn_id = None
            revision = task["revision"]
            if "job" in data or "attempt" in data:
                turn_id = integer(data.get("job"), "job")
                attempt = integer(data.get("attempt"), "attempt")
                turn = self.job(turn_id)
                # A resumed turn may ask again under the same ID. Only accept answers to this attempt.
                if (turn["task"] != task_id or turn["status"] != "waiting_input" or turn["attempts"] != attempt
                        or turn["stage"] in ("human_design_review", "human_code_review")):
                    raise Invalid("This turn is no longer waiting for an answer to that question.")
                revision = turn["revision"]
            elif "waiting" in data:
                # A chat editor can stay open across a new question or a second attempt of the same turn.
                waiting = self.rows("""SELECT id,attempts FROM jobs WHERE task=? AND status='waiting_input'
                                       AND stage NOT IN ('human_design_review','human_code_review') ORDER BY id""", task_id)
                if data["waiting"] != waiting:
                    raise Invalid("The waiting questions changed. Check who will receive your message before resending.")
            resumed = self.db.execute("""UPDATE jobs SET status='queued',input_request=NULL
                                         WHERE task=? AND status='waiting_input'
                                           AND stage NOT IN ('human_design_review','human_code_review')
                                           AND (? IS NULL OR id=?)""", (task_id, turn_id, turn_id))
            if resumed.rowcount:
                self.message(task_id, "user", body, revision, turn_id)
            else:
                self.queue_helper(task_id, data, revision=revision)
        elif cmd == "review-design":
            return self.review_design(task, data)
        elif cmd == "review-line":
            return self.review_line(task, data)
        elif cmd == "review-code":
            return self.review_code(task, data)
        elif cmd == "issue":
            self.open_user_issue(task, data.get("message"))
        elif cmd in ("dismiss", "resolve"):
            reason = data.get("reason")
            nonempty(reason, "reason")
            self.close_issue(task_id, data.get("issue"), "user",
                             "dismissed" if cmd == "dismiss" else "resolved", reason)
        elif cmd in ("experiment", "cluster-experiment"):
            if cmd == "experiment" and data.get("cluster") is not None:
                raise Invalid("Use cluster-experiment for distributed requests")
            if "revision" in data and data["revision"] != task["revision"]:
                raise Invalid("The delivered revision changed. Reopen the experiment form.")
            requirements = cluster_request(data.get("cluster")) if cmd == "cluster-experiment" else None
            if task["state"] not in ("delivered", "merged"):
                raise Invalid("Follow-up experiments need a delivered revision")
            self.enqueue(task_id, "experiment", task["revision"],
                         nonempty(data.get("scenario"), "scenario"),
                         nonempty(data.get("pass_condition"), "pass condition"), cluster=requirements, manual=True)
        else:
            raise Invalid("Unknown command")
        return self.task(task_id)

    def open_user_issue(self, task, body, *, revision=None):
        if task["state"] in ("delivered", "merged"):
            raise Invalid("Open a new task for findings after delivery")
        scope = "design" if revision is None and self.design_pending(task["id"]) else "code"
        return self.new_issue(task["id"], "user", body, revision=revision, scope=scope)

    def check_comparison(self, task, data):
        # Check both ends of the displayed comparison in the same transaction as the write.
        self.select_repository(task["repository"])
        if (task["state"] == "draft"
                or data.get("base") != task["base"] or data.get("revision") != task["revision"]):
            raise Invalid("The comparison changed. Review the current diff.")

    def line_comment(self, task, data):
        if not isinstance(data, dict) or task["base"] == task["revision"]:
            raise Invalid("Choose a line on the current diff.")
        side = data.get("side")
        line = integer(data.get("line"), "line")
        end = integer(data.get("end_line", line), "end_line")
        path = data.get("path")
        if not isinstance(path, str) or not path:
            raise Invalid("Choose a file in the diff.")
        if path != path.strip():
            path = json.dumps(path, ensure_ascii=False)
        if side not in ("base", "revision") or line < 1 or end < line:
            raise Invalid("Choose a line or increasing range on one side of the diff.")
        message = nonempty(data.get("message"), "message")
        location = f"{side} {task[side]}"
        if side == "base":
            location += f", removed in {task['revision']}"
        lines = str(line) if line == end else f"{line}-{end}"
        return f"{path}:{lines} ({location})\n{message}"

    def review_line(self, task, data):
        self.check_comparison(task, data)
        body = self.line_comment(task, data)
        if data.get("action") == "helper":
            return self.queue_helper(task["id"], {"message": body}, revision=task["revision"])
        if data.get("action") != "issue":
            raise Invalid("Choose whether to ask the helper or open an issue.")
        return {"issue": self.open_user_issue(task, body, revision=task["revision"])}

    def check_review_target(self, task, data):
        self.check_comparison(task, data)
        task_id = task["id"]
        revision = task["revision"]
        delivered = task["state"] == "delivered" and not task["auto_merge"]
        turn_id = None
        if delivered:
            version = integer(data.get("delivery_version"), "delivery_version")
            if "job" in data or version != self.delivery_version(task_id):
                raise Invalid("The delivery changed. Review the current delivery.")
        elif task["state"] != "active" or "delivery_version" in data:
            raise Invalid("This task is no longer available for that review.")
        elif task["human_code_review"]:
            turn_id = integer(data.get("job"), "job")
            turn = self.job(turn_id)
            if (turn["task"] != task_id or turn["stage"] != "human_code_review"
                    or turn["status"] != "waiting_input" or turn["revision"] != revision):
                raise Invalid("This code review is no longer pending.")
        elif data.get("job") is not None or task["base"] == revision:
            raise Invalid("Review the current task diff.")
        return delivered, turn_id

    def review_comment(self, task, comment):
        if isinstance(comment, dict) and comment.get("general") is True:
            if comment.keys() & {"path", "side", "line", "end_line"}:
                raise Invalid("A general comment cannot have a diff location.")
            body = nonempty(comment.get("message"), "message")
        else:
            body = self.line_comment(task, comment)
        if "source" in comment:
            source = comment["source"]
            if not isinstance(source, dict):
                raise Invalid("Expected a comment source.")
            label = nonempty(source.get("label"), "source label")
            url = nonempty(source.get("url"), "source URL")
            body += f"\n\nGitHub: {label} · {url}"
        return body

    def review_code(self, task, data):
        delivered, turn_id = self.check_review_target(task, data)
        task_id = task["id"]
        revision = task["revision"]
        decision = data.get("decision")
        comments = data.get("comments", [])
        summary = data.get("message", "")
        if decision not in ("approve", "changes") or not isinstance(comments, list) or not isinstance(summary, str):
            raise Invalid("Choose approve or changes and provide a list of comments and a text summary.")
        feedback = [self.review_comment(task, comment) for comment in comments]
        if summary.strip():
            feedback.insert(0, summary.strip())
        if decision == "changes" and not feedback:
            raise Invalid("Explain the requested changes in a comment or summary.")

        if turn_id is None:
            turn_id = self.enqueue(task_id, "human_code_review", revision)
        comparison = f"revision {revision} against base {task['base']}"
        issues = []
        if decision == "changes":
            issues = [self.new_issue(task_id, "user", body, turn_id, revision=revision) for body in feedback]
            numbers = ", ".join(f"#{issue}" for issue in issues)
            message = f"Requested changes to {comparison}. See issues {numbers}."
        else:
            message = "\n\n".join([f"Approved {comparison}.", *feedback])
        self.message(task_id, "user", message, revision, turn_id)
        event = None
        if delivered:
            event = "withdrawn" if issues else "approved"
            if issues:
                self.db.execute("UPDATE tasks SET state='active' WHERE id=?", (task_id,))
        self.db.execute("UPDATE jobs SET status='done',outcome=?,result_revision=?,delivery_event=? WHERE id=?",
                        (decision, revision, event, turn_id))
        # Optional active reviews use the existing issue handoff. Only a withdrawal
        # or a paused workflow needs a new turn here.
        if issues and (delivered or task["human_code_review"]):
            self.enqueue(task_id, "implement", revision, "Address the open issues from human code review.")
        elif not delivered and task["human_code_review"]:
            self.enqueue(task_id, "code_review", revision)
        return {"decision": decision, "revision": revision, "issues": issues}

    def queue_helper(self, task, data, *, revision=None):
        request = nonempty(data.get("message"), "message")
        repository = None
        if task is None:
            selector = data.get("repo")
            repository = self.select_repository(self.config()["repository"] if selector is None else selector)
        job = self.enqueue(task, "help", revision, request=request, repository=repository)
        self.message(task, "user", request, revision, job)
        return self.job(job)

    def candidates(self, build_slots, active_stages, deleting, active_ids, config, submitting, *,
                   planning=True, continuing=()):
        # Queued helpers in unregistered repositories yield their place to eligible requests.
        candidates = self.db.execute(f"""
            WITH deleting(task) AS (VALUES (NULL){", (?)" * len(deleting)}),
                 active(id) AS (VALUES (NULL){", (?)" * len(active_ids)})
            SELECT j.*,coalesce(t.priority,0) priority,t.auto_merge merge_requested FROM jobs j LEFT JOIN tasks t ON j.task=t.id
            JOIN repositories r ON r.path=j.repository
            WHERE j.status='queued' AND r.registered=1 AND j.retry_at<=?
              AND NOT EXISTS (SELECT 1 FROM deleting WHERE task=j.task)
              AND NOT EXISTS (SELECT 1 FROM active WHERE id=j.id)
              AND (j.stage!='help' OR (? AND NOT EXISTS (
                 SELECT 1 FROM jobs h JOIN repositories hr ON hr.path=h.repository
                 WHERE h.stage='help' AND h.status='queued' AND hr.registered=1 AND h.id<j.id
                   AND NOT EXISTS (SELECT 1 FROM deleting WHERE task=h.task))))
              AND (j.stage!='experiment' OR ? OR j.cluster IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM reservations WHERE job=j.id)
            ORDER BY (j.stage='experiment' AND j.resume_stage IS NULL), coalesce(t.priority,0) DESC, j.id
        """, (*deleting, *active_ids, time(), "help" not in active_stages,
              active_stages.count("experiment") < build_slots))
        return prorab.candidates(self, (dict(item) for item in candidates), active_ids, config, submitting,
                                 planning=planning, continuing=continuing)

    def claim(self, build_slots, active_stages=None, *, deleting=(), active_ids=(), config=None, cluster_hosts=None,
              submitting=()):
        if config is None:
            config = self.config()
        if active_stages is None:
            active_stages = [row["stage"] for row in self.rows(
                "SELECT stage FROM jobs WHERE status='running' AND cluster IS NULL")]
        cluster_hosts = cluster_hosts or {}
        if not config["halted"] and config["prorab_limit"]:
            prorab.flush_releases(self)
        candidates = self.candidates(build_slots, active_stages, deleting, active_ids, config, submitting)
        inventory = None
        for row in candidates:
            if row["cluster"] is None:
                break
            if config["halted"]:
                continue
            artifact = builder.source(self, row)
            if not artifact:
                continue
            if inventory is None:
                inventory = clusters.inventory(self, cluster_hosts)
            cluster, _ = clusters.match(json.loads(row["cluster"]), inventory, row["repository"])
            if cluster:
                clusters.reserve(self, row, cluster, cluster_hosts, artifact)
                break
        else:
            return None
        model_info = None
        if row["autonomous"]:
            self.db.execute("UPDATE settings SET prorab_cursor=?", (row["repository"],))
        if row["pending_review"]:
            # Verification resumes without launching another agent.
            model_info = row["model_info"]
        elif row["stage"] not in ("auto_merge", "prorab_submit", "update_pull"):
            role = ROLES[row["stage"]]
            model_info = json.dumps({name: config[field][role] for field, name in MODEL_FIELDS.items()})
        self.db.execute("""UPDATE jobs SET status='running',attempts=attempts+1,retry_at=0,error=NULL,
                           model_info=? WHERE id=?""", (model_info, row["id"]))
        job = self.job(row["id"])
        if row["pending_review"]:
            job["pending_review"] = json.loads(row["pending_review"])
        if job["autonomous"]:
            job["policy_version"] = prorab.state(self, job["repository"])["version"]
        if job["stage"] == "prorab":
            job["investigation_version"] = prorab.investigation(self, job["repository"], job["investigation"])["version"]
        return job

    def record_launch_settings(self, job, settings):
        info = {**job["model_info"], **settings}
        self.db.execute("""UPDATE jobs SET model_info=? WHERE id=? AND attempts=? AND status='running'""",
                        (json.dumps(info), job["id"], job["attempts"]))

    def next_retry_at(self, *, deleting=(), active_ids=(), after=0):
        return self.one(f"""WITH deleting(task) AS (VALUES (NULL){", (?)" * len(deleting)}),
                                 active(id) AS (VALUES (NULL){", (?)" * len(active_ids)})
                            SELECT min(j.retry_at) AS retry_at FROM jobs j JOIN repositories r ON r.path=j.repository
                            WHERE j.status='queued' AND r.registered=1 AND j.retry_at>?
                              AND NOT EXISTS (SELECT 1 FROM deleting WHERE task=j.task)
                              AND NOT EXISTS (SELECT 1 FROM active WHERE id=j.id)""", *deleting, *active_ids, after)["retry_at"]

    def context(self, job):
        if job.get("investigation") is not None:
            return prorab.context(self, job)
        task_id = job["task"]
        history = self.chat(task_id, helper_turn=job["id"] if job["stage"] == "help" else None,
                            include_model_info=False)
        if job["stage"] == "experiment" and job["request_message"] is not None:
            # A blocking experiment's scenario is already in its requesting turn's message.
            job = {**job, "request": f"Run the scenario in message #{job['request_message']}."}
        context = {"task": self.task(task_id) if task_id is not None else None, "turn": job,
                   "thread": history, "issues": self.issues(task_id)}
        if job["stage"] == "implement":
            context["previous_author_report"] = self.latest_author_report(task_id)
        elif job["stage"] == "code_review":
            context["author_report"] = self.author_report(task_id, job["revision"])
            task = context["task"]
            context["review_mode"] = "initial"
            if task["failed_code_reviews"]:
                # An experiment can resume a review at the same revision. Compare with
                # the previous decision, not an intermediate request for evidence.
                previous = self.db.execute("""SELECT revision FROM jobs WHERE task=? AND stage='code_review'
                                              AND status='done' AND outcome IN ('approve','changes')
                                              ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
                if previous:
                    context["review_mode"] = "focused"
                    context["previous_review_revision"] = previous["revision"]
            elif task["redesign_count"]:
                context["review_mode"] = "redesigned"
        elif job["stage"] == "sceptic":
            # Keep the candidates, prior decisions and user clarifications, without
            # priming this independent assessment with the reviewer's conclusions.
            batch = job["review_batch"]
            context["thread"] = [msg for msg in history
                                 if msg["job"] != batch["turn"] or msg["speaker"] != "reviewer"]
            if batch["stage"] == "code_review":
                context["author_report"] = self.author_report(task_id, job["revision"])
        return context

    def finish_auto_merge(self, job, outcome, message=None):
        updated = self.db.execute("""UPDATE jobs SET status='done',error=NULL,outcome=?,result_revision=?,
                                     auto_merge_scan_revision=NULL
                                     WHERE id=?""", (outcome, job["revision"], job["id"]))
        if updated.rowcount and message is not None:
            self.message(job["task"], "scheduler", message, job["revision"], job["id"])

    def record_auto_merge(self, job, merged_revision, message):
        updated = self.db.execute("UPDATE jobs SET auto_merge_scan_revision=? WHERE id=?", (merged_revision, job["id"]))
        if not updated.rowcount:
            return False
        merged = self.mark_task_merged(job["task"], job["revision"])
        self.message(job["task"], "scheduler", message, job["revision"], job["id"])
        return merged

    def save_auto_merge_destination(self, job, destination, *, retry_at=0, reason=None):
        # Manual PR creation can extend a queued or claimed turn's deadline.
        self.db.execute("""UPDATE jobs SET auto_merge_destination=:destination,retry_at=max(retry_at,:deadline),
                           error=CASE WHEN :deadline>0 AND :deadline>=retry_at THEN :reason ELSE error END
                           WHERE id=:id""",
                        dict(destination=json.dumps(destination), deadline=retry_at, reason=reason, id=job["id"]))

    def save_auto_merge_destinations(self, jobs, destination, *, retry_at=0, reason=None):
        for job in jobs:
            self.save_auto_merge_destination(job, destination, retry_at=retry_at, reason=reason)

    def pin_manual_auto_merge(self, task, destination):
        pinned = []
        jobs = self.rows("""SELECT id,auto_merge_destination FROM jobs
                            WHERE task=? AND repository=? AND revision=? AND stage='auto_merge'
                              AND status IN ('queued','running') AND auto_merge_scan_revision IS NULL""",
                         task["id"], task["repository"], task["revision"])
        for job in jobs:
            current = json.loads(job["auto_merge_destination"] or "null")
            if current is not None:
                host = (current["project"] or "").split("/", 1)[0]
                if (current["number"] is not None or host != destination["host"]
                        or current.get("repository_id") != destination["repository_id"]
                        or current["base"] != destination["base"]
                        or current.get("publishing_id", current["repository_id"]) != destination["source_id"]
                        or current.get("creating_head", destination["creating_head"]) != destination["creating_head"]):
                    continue
            self.save_auto_merge_destination(job, destination)
            pinned.append(job)
        return pinned

    def pin_auto_merge_destination(self, job, destination):
        self.save_auto_merge_destination(job, destination)
        if destination["project"] and destination["number"] is None:
            base = destination["base"]
            self.message(job["task"], "scheduler", f"Automatic merge targets {base}. GitHub enforces the approved head SHA. "
                         "Zavod checks the target before and after the request. The merge API cannot guard against "
                         "someone retargeting the PR during the request.",
                         job["revision"], job["id"])

    def defer_publication(self, job, retry_at, reason, pending_review=None):
        self.db.execute("""UPDATE jobs SET status='queued',retry_at=max(retry_at,:deadline),
                           error=CASE WHEN :deadline>=retry_at THEN :reason ELSE error END,pending_review=:review
                           WHERE id=:id AND status='running'""",
                        dict(deadline=retry_at, reason=reason, id=job["id"],
                             review=json.dumps(pending_review) if pending_review else None))

    def open_blockers(self, task, *, design=False):
        # A design can plan a fix, but only code review can verify it. Delivery
        # always checks every open issue, irrespective of how it was reported.
        return [row["id"] for row in self.rows("SELECT id,scope FROM issues WHERE task=? AND state='open' ORDER BY id", task)
                if not design or row["scope"] == "design"]

    def has_open_issues(self, task, *, after_review=None):
        closing = set()
        if after_review is not None:
            if after_review.get("open_issues") or any(
                verdict["decision"] == "block" for verdict in after_review.get("verdicts", ())
            ):
                return True
            closing.update(after_review.get("resolve_issues", ()))
            closing.update(after_review.get("dismiss_issues", ()))
        return any(issue not in closing for issue in self.open_blockers(task))

    def request_rework(self, task, revision, blockers, *, design):
        issues = ", ".join(f"#{issue}" for issue in blockers)
        if not design:
            # Charge only the final handoff, after any Sceptic assessment. Commit
            # the count and next assignment together so resuming can't charge twice.
            failures = self.task(task)["failed_code_reviews"] + 1
            self.db.execute("UPDATE tasks SET failed_code_reviews=? WHERE id=?", (failures, task))
            if failures == REVIEW_BUDGET:
                self.db.execute("UPDATE tasks SET redesign_count=redesign_count+1 WHERE id=?", (task,))
                reason = f"Reconsider the design after {failures} unsuccessful code reviews. Open code issues {issues}."
                self.message(task, "scheduler", reason, revision)
                self.enqueue(task, "design", revision, reason)
                return
        self.enqueue(task, "design" if design else "implement", revision, f"Address open issues {issues}.")

    def completed_reconciliations(self, task):
        return self.rows("""SELECT revision, merge_target, result_revision FROM jobs
                             WHERE task=? AND status='done' AND merge_target IS NOT NULL
                               AND result_revision IS NOT NULL ORDER BY id DESC""", task)

    def finish(self, job, result, revision, *, draft_snapshot=None, delivery_conflict_target=None,
               reconciliation_job_id=None):
        """Record the result and return the queued job ID for delivery reconciliation."""
        if job.get("investigation") is not None:
            return prorab.finish_experiment(self, job, result)
        task = job["task"]
        turn = job["id"]
        stage = job["stage"]
        action = result["action"]
        message = result["message"]
        role = ROLES[stage]
        if stage in ("design_review", "code_review", "sceptic") and not self.rows(
                "SELECT 1 FROM jobs WHERE id=? AND status='running' AND attempts=?", turn, job["attempts"]):
            raise Invalid("This review attempt is no longer running")
        if action == "edit_draft":
            if stage != "help" or not draft_snapshot or draft_snapshot["id"] != task or draft_snapshot["state"] != "draft":
                raise Invalid("Only a helper working on the specified draft can edit it")
            changes = {key: value for key, value in result["draft_changes"].items() if value is not None}
            current = self.task(task)
            # The human may submit or update the draft while the helper is running.
            if current["state"] != "draft" or any(current[key] != draft_snapshot[key] for key in changes):
                action = "reply"
                proposal = "\n".join(f"{key}: {value}" for key, value in changes.items())
                message = f"The draft changed during this turn. Proposed edits were not applied.\n{proposal}"
            else:
                self.update_draft(current, changes)
        thread_message = message
        if stage == "sceptic":
            batch = job["review_batch"]
            scope = batch["stage"].removesuffix("_review")
            for candidate, verdict in zip(batch["candidates"], result["verdicts"], strict=True):
                reason = verdict["reason"].strip()
                if verdict["decision"] == "block":
                    issue = self.new_issue(task, "reviewer", reason, turn, speaker=role, scope=scope)
                    decision = f"Block as issue #{issue}"
                elif verdict["decision"] == "duplicate":
                    decision = f"Duplicate of issue #{verdict['issue']}"
                else:
                    decision = verdict["decision"].capitalize()
                thread_message += f"\n\n{decision} — {candidate}\n{reason}"
            # A pre-upgrade approval deferred by checkout contention can still
            # carry "filter". Preserve it in Discussion without inventing a
            # classification in the new structured verdict history.
            if not any(verdict["decision"] == "filter" for verdict in result["verdicts"]):
                self.db.execute("UPDATE jobs SET review_batch=? WHERE id=?",
                                (json.dumps({**batch, "verdicts": result["verdicts"]}), turn))
        if action == "input":
            options = [option.strip() for option in result["input_options"]]
            request = json.dumps({"question": message, "options": options})
            thread_message += "\n\nSuggested answers\n" + "\n".join(f"- {option}" for option in options)
        message_id = self.message(task, role, f"[{action}] {thread_message}", revision, turn)
        checks = result.get("author_checks") if stage == "implement" and action == "submit" else None
        self.db.execute("""UPDATE jobs SET status='done',error=NULL,outcome=?,result_revision=?,author_checks=?,
                           pending_review=NULL WHERE id=?""",
                        (action, revision, json.dumps(checks) if checks else None, turn))
        if stage == "help":
            return
        if stage == "experiment":
            if job["resume_stage"]:
                proposal = None
                if job["resume_stage"] == "design_review" and job["request_message"] is not None:
                    # The experiment points to the requesting review's reply, which in turn points to the proposal.
                    proposal = self.one("""SELECT j.request_message FROM messages m JOIN jobs j ON j.id=m.job
                                           WHERE m.id=?""", job["request_message"])["request_message"]
                self.enqueue(task, job["resume_stage"], revision, request_message=proposal)
            return
        self.db.execute("UPDATE tasks SET revision=? WHERE id=?", (revision, task))
        if job["merge_target"] and action != "input":
            # Review the resolved task against the target it now includes.
            self.db.execute("UPDATE tasks SET base=? WHERE id=?", (job["merge_target"], task))
        if stage == "implement" and action == "submit":
            # Use the checkpoint and effective base, including any reconciliation above.
            self.db.execute("""INSERT OR REPLACE INTO review_files(task,base,revision,files)
                               SELECT id,base,revision,? FROM tasks WHERE id=?""",
                            (json.dumps(result.get("review_files", [])), task))
        for key, state in (("resolve_issues", "resolved"), ("dismiss_issues", "dismissed")):
            for issue in result.get(key, []):
                self.close_issue(task, issue, role, state, f"See review in message #{message_id} (turn #{turn}).",
                                 turn, decision_message=message_id, skip_closed="pending_review" in job,
                                 scope=stage.removesuffix("_review"))
        if action == "input":
            self.db.execute("UPDATE jobs SET status='waiting_input',revision=?,input_request=? WHERE id=?",
                            (revision, request, turn))
        elif action == "experiment":
            self.enqueue(task, "experiment", revision, message, result["pass_condition"], stage,
                         request_message=message_id, cluster=result.get("cluster"))
        elif action == "submit":
            if stage == "design":
                self.enqueue(task, "design_review", revision, request_message=message_id)
            elif self.task(task)["human_code_review"]:
                self.enqueue(task, "human_code_review", revision)
            else:
                self.enqueue(task, "code_review", revision)
        elif action == "propose_design":
            self.enqueue(task, "design_review", revision, request_message=message_id)
        elif action == "changes" and result["open_issues"]:
            self.enqueue(task, "sceptic", revision, f"Assess the proposed blockers from review #{turn}.",
                         request_message=job["request_message"],
                         review_batch={"stage": stage, "turn": turn, "candidates": result["open_issues"]})
        elif action in ("changes", "approve", "assess"):
            review_stage = job["review_batch"]["stage"] if stage == "sceptic" else stage
            # Recheck at handoff. A human can change the open issues during either read-only turn.
            design = review_stage == "design_review"
            blockers = self.open_blockers(task, design=design)
            if blockers:
                self.request_rework(task, revision, blockers, design=design)
                return
            if design:
                if self.task(task)["human_design_review"]:
                    self.enqueue(task, "human_design_review", revision, request_message=job["request_message"])
                else:
                    self.approve_design(task, revision, job["request_message"])
                return
            self.db.execute("UPDATE tasks SET failed_code_reviews=0 WHERE id=?", (task,))
            if delivery_conflict_target is not None:
                message = f"The delivery check requires reconciliation with local main at commit {delivery_conflict_target}."
                self.message(task, "scheduler", message, revision, turn)
                return self.enqueue(task, "implement", revision, f"{message} Integrate this commit and verify the result.",
                                    merge_target=delivery_conflict_target, job_id=reconciliation_job_id)
            else:
                self.db.execute("UPDATE tasks SET state='delivered' WHERE id=?", (task,))
                self.db.execute("UPDATE jobs SET delivery_event='delivered' WHERE id=?", (turn,))
                prorab.task_event(self, task, "delivered", revision, turn)
                self.message(task, "scheduler", "Delivered reviewed revision on the local task branch.", revision, turn)
                if self.task(task)["auto_merge"]:
                    self.enqueue(task, "auto_merge", revision)
                if result.get("followup_scenario"):
                    try:
                        self.enqueue(task, "experiment", revision, result["followup_scenario"], result["pass_condition"],
                                     cluster=result.get("cluster"))
                    except prorab.PermissionDenied as error:
                        # The optional experiment has its own authority check, independent of delivery.
                        self.message(task, "scheduler", f"Skipped follow-up experiment. {error}", revision, turn)
