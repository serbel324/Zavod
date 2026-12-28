"""Persistent YDB build dependencies and asynchronous scheduler workers."""
from collections import defaultdict
import errno
import hashlib
import json
import logging
from pathlib import Path
import re
import subprocess
import threading
from time import time
import uuid

from . import build_cache, build_transport, ssh_hosts, ydb_deploy
from .protocol import Invalid, integer, nonempty
from .runner import Control, Interrupted


PROFILE = "ydbd-release"
VERSION = "linux-x86_64-release-ya1-v1"
WORKERS = 4
# Missing files, unsafe structure and invalid contents establish a bad
# bundle. Other filesystem errors must go through infrastructure backoff.
INVALID_BUNDLE = (FileNotFoundError, NotADirectoryError, IsADirectoryError, Invalid, UnicodeError)
SCHEMA = """
CREATE TABLE IF NOT EXISTS build_permissions(
    repository TEXT PRIMARY KEY REFERENCES repositories(path), enabled INTEGER NOT NULL, version INTEGER NOT NULL
);
CREATE VIEW IF NOT EXISTS trusted_builds AS SELECT repository FROM build_permissions WHERE enabled=1;
CREATE TABLE IF NOT EXISTS build_environments(
    host INTEGER PRIMARY KEY REFERENCES build_hosts ON DELETE CASCADE,
    machine TEXT UNIQUE NOT NULL, workspace TEXT NOT NULL, pool TEXT NOT NULL,
    capacity INTEGER NOT NULL, min_bytes INTEGER NOT NULL, version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS builds(
    id INTEGER PRIMARY KEY, repository TEXT NOT NULL, revision TEXT NOT NULL,
    profile TEXT NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
    current INTEGER, UNIQUE(repository,revision,profile,version)
);
CREATE TABLE IF NOT EXISTS build_attempts(
    id INTEGER PRIMARY KEY, build INTEGER NOT NULL REFERENCES builds, token TEXT UNIQUE NOT NULL,
    phase TEXT NOT NULL, started REAL NOT NULL, finished REAL, host INTEGER, connection TEXT,
    outcome TEXT, log TEXT DEFAULT '', exit_code INTEGER, retry REAL DEFAULT 0, failures INTEGER DEFAULT 0,
    last_host INTEGER, busy INTEGER DEFAULT 0, reader TEXT, cleanup INTEGER DEFAULT 0, cleanup_error TEXT, cleanup_due REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS active_builds ON build_attempts(build) WHERE finished IS NULL;
CREATE INDEX IF NOT EXISTS cleanup_builds ON build_attempts(cleanup_due) WHERE cleanup=1;
CREATE TABLE IF NOT EXISTS build_pins(
    attempt INTEGER PRIMARY KEY REFERENCES build_attempts, retry REAL NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS build_tried_hosts(
    attempt INTEGER REFERENCES build_attempts, host INTEGER, version INTEGER,
    PRIMARY KEY(attempt,host)
);
CREATE TABLE IF NOT EXISTS build_requests(
    id INTEGER PRIMARY KEY, build INTEGER NOT NULL REFERENCES builds, job INTEGER UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending', attempt INTEGER, artifact TEXT, digest TEXT, created REAL NOT NULL,
    manual_failures INTEGER NOT NULL DEFAULT 0, manual_retry REAL NOT NULL DEFAULT 0, manual_error TEXT,
    manual_root TEXT
);
CREATE INDEX IF NOT EXISTS build_demand ON build_requests(build,status);
CREATE TRIGGER IF NOT EXISTS retire_build AFTER DELETE ON jobs BEGIN
    UPDATE build_requests SET status='cancelled' WHERE job=old.id AND status IN ('pending','ready');
END;
CREATE TRIGGER IF NOT EXISTS finish_build AFTER UPDATE OF status ON jobs
WHEN new.status IN ('done','failed') BEGIN
    UPDATE build_requests SET status='done' WHERE job=new.id AND status IN ('pending','ready');
END;
CREATE TRIGGER IF NOT EXISTS retry_build AFTER UPDATE OF status ON jobs
WHEN old.status='failed' AND new.status='queued' BEGIN
    UPDATE build_requests SET status='pending',artifact=NULL,digest=NULL,attempt=NULL WHERE job=new.id;
END;
""" + build_cache.SCHEMA


def request(store, repo, revision, job=None):
    key = (repo, revision, PROFILE, VERSION)
    store.db.execute("INSERT OR IGNORE INTO builds(repository,revision,profile,version) VALUES(?,?,?,?)", key)
    build = store.one("SELECT id FROM builds WHERE repository=? AND revision=? AND profile=? AND version=?", *key)["id"]
    identifier = store.db.execute("INSERT INTO build_requests(build,job,created) VALUES(?,?,?)",
                                  (build, job, time())).lastrowid
    return {"build": build, "request": identifier, "revision": revision, "profile": PROFILE, "version": VERSION}


def initialize(store):
    for table, additions in (
        ("build_pins", {"confirmed": "INTEGER NOT NULL DEFAULT 0"}),
        ("build_requests", {"manual_failures": "INTEGER NOT NULL DEFAULT 0",
                            "manual_retry": "REAL NOT NULL DEFAULT 0", "manual_error": "TEXT",
                            "manual_root": "TEXT"}),
    ):
        columns = {row["name"] for row in store.rows(f"PRAGMA table_info({table})")}
        for name, declaration in additions.items():
            if name not in columns:
                store.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        if table == "build_pins" and "confirmed" not in columns:
            # Older workers pinned before selecting a host. An unfinished
            # attempt with a host could never have been selected for unpinning.
            store.db.execute("""UPDATE build_pins SET confirmed=1 WHERE attempt IN (
                SELECT id FROM build_attempts WHERE finished IS NULL AND host IS NOT NULL)""")
    store.db.execute("""CREATE TRIGGER IF NOT EXISTS retry_manual_build AFTER UPDATE OF status ON jobs
        WHEN old.status='failed' AND new.status='queued' BEGIN
            UPDATE build_requests SET manual_failures=0,manual_retry=0,manual_error=NULL WHERE job=new.id;
        END""")
    store.db.execute("DELETE FROM build_readers")
    store.db.execute("INSERT OR IGNORE INTO id_sequences VALUES('builder_claims',0)")
    for job in store.rows("""SELECT * FROM jobs WHERE cluster IS NOT NULL AND status IN ('queued','failed')
                             AND id NOT IN (SELECT job FROM build_requests WHERE job IS NOT NULL)"""):
        request(store, job["repository"], job["revision"], job["id"])
        if job["status"] == "failed":
            store.db.execute("UPDATE build_requests SET status='done' WHERE job=?", (job["id"],))
    store.db.execute("""UPDATE build_requests SET status='pending',attempt=NULL,digest=NULL
                        WHERE status='ready' AND job IS NOT NULL""")
    store.db.execute("UPDATE build_attempts SET reader=NULL WHERE finished IS NULL")
    # Selection reserves local capacity only. The worker must commit 'acquiring'
    # before sending prepare. Older first selections still said 'checking'.
    store.db.execute("""UPDATE build_attempts SET cleanup=0
                        WHERE cleanup=1 AND phase IN ('selected','checking')""")
    # Older controllers could commit a slot release before clearing the connection.
    store.db.execute("""UPDATE build_attempts SET host=NULL,connection=NULL
                        WHERE finished IS NULL AND cleanup=0 AND connection IS NOT NULL""")


def permission(store, repo, enabled, version=None):
    if version is not None:
        previous = store.rows("SELECT version FROM build_permissions WHERE repository=?", repo)
        current = previous[0]["version"] if previous else 0
        if current != integer(version, "version"):
            raise Invalid("Repository registration or trust changed. Review the current checkout.")
    store.db.execute("""INSERT INTO build_permissions VALUES(?,?,1)
                        ON CONFLICT(repository) DO UPDATE SET enabled=excluded.enabled,version=version+1""",
                     (repo, enabled))
    if enabled:
        return
    store.db.execute("""UPDATE build_requests SET status='pending',artifact=NULL,digest=NULL,attempt=NULL
        WHERE artifact IS NOT NULL AND status='ready' AND job IN
        (SELECT id FROM jobs WHERE status='queued' AND repository=?)""", (repo,))
    store.db.execute("""UPDATE build_requests SET status='cancelled' WHERE job IS NULL AND status='pending'
        AND build IN (SELECT id FROM builds WHERE repository=?)""", (repo,))


def trusted(store, repo):
    return bool(store.rows("SELECT 1 FROM trusted_builds WHERE repository=?", repo))


def inspect_manual(control, revision, ydb_root):
    root = Path(ydb_root)
    bundle = root / "revisions" / revision
    if not root.is_absolute() or not build_cache.present(bundle):
        return None
    try:
        return ydb_deploy.verify_binary(bundle, revision, control), None
    except INVALID_BUNDLE as error:
        return None, str(error)


def source(store, job):
    rows = store.rows("""SELECT r.build,r.digest,r.artifact FROM build_requests r JOIN builds b ON r.build=b.id
                         WHERE r.job=? AND b.repository=? AND b.revision=? AND r.status='ready'
                         AND b.profile=? AND b.version=? AND ((r.artifact IS NULL AND
                         r.manual_root=(SELECT ydb_root FROM settings WHERE id=1)) OR
                         (EXISTS (SELECT 1 FROM trusted_builds WHERE repository=b.repository)
                         AND EXISTS (SELECT 1 FROM artifacts WHERE token=r.artifact AND state='ready'
                                     AND digest=r.digest AND build=b.id)))""",
                      job["id"], job["repository"], job["revision"], PROFILE, VERSION)
    return rows[0] if rows else None


def environment_key(host):
    data = [host[key] for key in ("id", "hostname", "ssh_user", "port", "version", "machine")]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def observed(host):
    return (host["status"] == "connected" and re.fullmatch("[a-f0-9]{64}", host.get("machine") or "")
            and time() - host.get("checked_at", 0) <= ssh_hosts.CHECK_INTERVAL + ssh_hosts.CHECK_TIMEOUT)


def guard_host(store, host):
    if store.rows("SELECT 1 FROM build_attempts WHERE host=? AND cleanup=1", host):
        raise Invalid("Wait for Builder to confirm remote cleanup before changing this host")


def configure(store, data, hosts):
    host = integer(data.get("host"), "host")
    guard_host(store, host)
    current = next((item for item in hosts if item["id"] == host), None)
    if not current or current["version"] != integer(data.get("version"), "version"):
        raise Invalid("Build host changed. Reopen the form.")
    store.db.execute("DELETE FROM build_environments WHERE host=?", (host,))
    if type(data.get("enabled")) is not bool:
        raise Invalid("Explicitly enable or disable this build environment")
    if data["enabled"]:
        if not observed(current) or data.get("key") != environment_key(current):
            raise Invalid("Check the SSH machine identity and reopen the form")
        workspace = nonempty(data.get("workspace"), "workspace")
        pool = nonempty(data.get("pool"), "pool")
        capacity = integer(data.get("capacity", 1), "capacity")
        minimum = integer(data.get("min_bytes", 50 * 1024**3), "minimum free bytes")
        if not Path(workspace).is_absolute() or ".." in Path(workspace).parts or "\0" in workspace:
            raise Invalid("Enter an absolute private workspace")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", pool) or not 1 <= capacity <= WORKERS or minimum < 1:
            raise Invalid(f"Enter the interactive pool user, 1–{WORKERS} slots and positive minimum free bytes")
        if store.rows("SELECT 1 FROM build_environments WHERE machine=?", current["machine"]):
            raise Invalid("This machine already has a Builder connection")
        store.db.execute("INSERT INTO build_environments VALUES(?,?,?,?,?,?,?)",
                         (host, current["machine"], workspace, pool, capacity, minimum, VERSION))
    store.db.execute("UPDATE build_hosts SET version=version+1 WHERE id=?", (host,))
    return {"host": host}


class Failure(Exception):
    def __init__(self, outcome, message, code=None):
        super().__init__(message)
        self.outcome = outcome
        self.code = code


class Builder:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.cache = build_cache.Cache(service)
        self.active = {}
        self.pinning = None
        self.pinned = set()
        self.due = 0

    def snapshot(self, build=None):
        records = self.store.rows("SELECT * FROM builds WHERE ? IS NULL OR id=? ORDER BY id DESC", build, build)
        for record in records:
            identifier = record["id"]
            record["requests"] = self.store.rows("""SELECT r.*,j.status AS turn_status FROM build_requests r
                LEFT JOIN jobs j ON j.id=r.job WHERE r.build=? ORDER BY r.id DESC""", identifier)
            record["attempts"] = self.store.rows("""SELECT id,phase,started,finished,host,connection,log,outcome,exit_code,
                retry,failures,cleanup,cleanup_error FROM build_attempts WHERE build=? ORDER BY id DESC""", identifier)
            for attempt in record["attempts"]:
                attempt["hostname"] = json.loads(attempt.pop("connection") or "{}").get("hostname")
                attempt["duration"] = int((attempt["finished"] or time()) - attempt["started"])
            record["artifacts"] = self.store.rows("SELECT * FROM artifacts WHERE build=? ORDER BY attempt DESC", identifier)
        return dict(builds=records, cache=self.cache.usage(), profile=PROFILE, version=VERSION,
                    trusted=[row["repository"] for row in self.store.rows("SELECT * FROM trusted_builds")],
                    permissions={row["repository"]: row["version"] for row in self.store.rows(
                        "SELECT * FROM build_permissions")})

    def command(self, name, data):
        store = self.store
        if name == "builds":
            return self.snapshot(integer(data["build"], "build") if "build" in data else None)
        if name == "build-environment":
            return configure(store, data, self.service.build_hosts.snapshot())
        if name in ("build", "trust-builds"):
            repo = store.select_repository(nonempty(data.get("repo"), "repo"))
            if name == "trust-builds":
                if type(data.get("enabled")) is not bool:
                    raise Invalid("Specify whether to trust this repository")
                permission(store, repo, data["enabled"], data.get("version"))
                return {"repository": repo, "enabled": data["enabled"]}
            revision = nonempty(data.get("revision"), "revision")
            if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
                raise Invalid("Enter a full lowercase commit ID")
            if not trusted(store, repo):
                raise Invalid("Enable Builder trust for this checkout first")
            return request(store, repo, revision)
        identifier = integer(data.get("request"), "request")
        row = store.one("""SELECT r.*,b.repository,b.revision,b.profile,b.version FROM build_requests r
                           JOIN builds b ON b.id=r.build WHERE r.id=?""", identifier)
        if name == "retry-build":
            if (row["profile"], row["version"]) != (PROFILE, VERSION):
                raise Invalid("Build profile changed. Submit a new request.")
            if row["status"] not in ("failed", "cancelled") or not trusted(store, row["repository"]):
                raise Invalid("Retry a failed or cancelled build in a trusted repository")
            # A retry builds the same binary. Never replay an experiment.
            return request(store, row["repository"], row["revision"])
        if row["status"] not in ("pending", "ready"):
            raise Invalid("This request is no longer waiting")
        if row["job"] and store.job(row["job"])["status"] != "queued":
            raise Invalid("The experiment has already started")
        self.finish(row, "cancelled", "Build request cancelled before deployment.")
        return {"request": identifier, "status": "cancelled"}

    def finish(self, row, status, message):
        self.store.db.execute("UPDATE build_requests SET status=? WHERE id=?", (status, row["id"]))
        if row["job"]:
            job = self.store.job(row["job"])
            self.store.finish(job, dict(action="inconclusive", message=message), job["revision"])

    def demand(self, *, include_failures=False, pinning=False):
        service = self.service
        result = defaultdict(list)
        config = self.store.config()
        if service.closing or (config["halted"] and not pinning):
            return result
        rows = self.store.rows("""SELECT r.*,b.repository,b.revision,b.current,b.version,b.profile,
            CASE WHEN t.finished IS NULL AND t.id=b.current THEN t.id END AS ongoing,
            CASE WHEN t.outcome='compilation' THEN t.id END AS failed
            FROM build_requests r JOIN builds b ON b.id=r.build JOIN repositories p ON p.path=b.repository
            LEFT JOIN build_attempts t ON t.id=r.attempt
            WHERE r.status='pending' AND p.registered=1 AND (? OR t.outcome IS NOT 'compilation')
            AND (? OR r.job IS NULL)
            ORDER BY r.id""", include_failures, not config["halted"])
        if not rows:
            return result
        queued = {row["job"]: row for row in rows if row["job"]}
        if queued:
            continuing = {job for job, row in queued.items() if row["ongoing"]}
            for job in self.store.candidates(0, [], service.deleting, service.active, config,
                                             service.submissions, planning=False, continuing=continuing):
                if row := queued.get(job["id"]):
                    result[row["build"]].append(row)
        for row in rows:
            if not row["job"]:
                result[row["build"]].append(row)
        return result

    def hosts(self, repo):
        allowed = self.store.allowed_build_hosts(repo, cluster_hosts=self.service.cluster_snapshot().values())
        configs = {row["host"]: row for row in self.store.rows(
            "SELECT host,machine,workspace,pool,capacity,min_bytes FROM build_environments WHERE version=?", VERSION)}
        result = []
        for host in self.service.build_hosts.snapshot():
            config = configs.get(host["id"])
            if config and (allowed is None or host["hostname"] in allowed):
                changed = host.get("machine") != config["machine"]
                result.append({**host, **config, "observed": observed(host) and not changed, "changed": changed})
        return result

    def permitted(self, repo, identifier):
        return trusted(self.store, repo) and any(host["id"] == identifier for host in self.hosts(repo))

    def launch(self, key, function, *args):
        """Return a startup error to the scheduler if the worker couldn't start."""
        control = Control()
        self.active[key] = control

        def worker():
            try:
                function(control, *args)
            except Exception:
                logging.exception("Builder worker %s failed", key)
            finally:
                with self.service.changed:
                    del self.active[key]
                    if key == self.pinning:
                        self.pinning = None
                    self.service.notify()

        try:
            threading.Thread(target=worker, name=f"builder-{key}").start()
        except (RuntimeError, OSError) as error:
            # No worker will run its finally block. The caller still owns
            # the scheduler condition and can persist the appropriate retry.
            del self.active[key]
            logging.warning("Could not start Builder worker %s: %s", key, error)
            self.service.notify()
            return error

    def cancel(self, *, keep_pinning=False):
        for key, control in self.active.items():
            if not keep_pinning or key != self.pinning:
                control.cancel()

    def source_retained(self, build):
        return bool(self.store.rows("""SELECT 1 FROM build_pins p JOIN build_attempts t ON t.id=p.attempt
                                      WHERE t.build=? AND p.confirmed=1 LIMIT 1""", build))

    def tick(self):
        """Called under the scheduler condition, independently of Codex and local slots."""
        store = self.store
        now = time()
        demand = self.demand(include_failures=True)
        halted = store.config()["halted"]
        held = self.demand(pinning=True) if halted else {}
        unfinished = {row["build"]: row for row in store.rows("SELECT * FROM build_attempts WHERE finished IS NULL")}
        for build, attempt in unfinished.items():
            if attempt["phase"] == "suspending":
                continue
            if build in held and not attempt["host"] and (build not in self.active or build == self.pinning):
                continue
            repo = store.one("SELECT repository FROM builds WHERE id=?", build)["repository"]
            if build not in demand or (attempt["host"] and not self.permitted(repo, attempt["host"])):
                if build in self.active:
                    self.active[build].cancel()
                elif self.interrupt(attempt):
                    self.service.notify()
        if now >= self.due and "cache" not in self.active:
            self.due = now + 60
            if store.rows("SELECT 1 FROM artifacts WHERE state!='evicted' LIMIT 1"):
                self.launch("cache", lambda control: self.cache.maintain())
        if "cleanup" not in self.active:
            cleanup = store.rows("""SELECT * FROM build_attempts
                                    WHERE (finished IS NOT NULL OR phase='suspending') AND cleanup=1
                                    AND cleanup_due<=? ORDER BY cleanup_due,id LIMIT 1""", now)
            if cleanup and (error := self.launch("cleanup", self.cleanup, self.restore(cleanup[0]))):
                store.db.execute("UPDATE build_attempts SET cleanup_error=?,cleanup_due=? WHERE id=?",
                                 (str(error)[-8192:], now + 10, cleanup[0]["id"]))
        if "unpin" not in self.active:
            # A suspended build may need a new attempt on resume. A ready
            # experiment still checks out the source after running its query.
            pins = store.rows("""SELECT t.* FROM build_pins p JOIN build_attempts t ON t.id=p.attempt
                                 WHERE t.finished IS NOT NULL AND p.retry<=? AND NOT EXISTS (
                                     SELECT 1 FROM build_requests r WHERE r.build=t.build
                                     AND r.status IN ('pending','ready'))
                                 ORDER BY p.retry,p.attempt LIMIT 1""", now)
            if pins:
                # Exclude this ref from admission before its removal leaves the scheduler lock.
                store.db.execute("UPDATE build_pins SET confirmed=0 WHERE attempt=?", (pins[0]["id"],))
                if self.launch("unpin", self.unpin, self.restore(pins[0])) is not None:
                    store.db.execute("UPDATE build_pins SET retry=? WHERE attempt=?", (now + 10, pins[0]["id"]))
        for build, rows in (held if halted else demand).items():
            if build in self.active:
                continue
            rows = [row for row in rows if row["manual_retry"] <= now]
            if not rows or (halted and self.source_retained(build)):
                continue
            attempt = store.rows("SELECT * FROM build_attempts WHERE build=? AND finished IS NULL", build)
            if halted and attempt and attempt[0]["host"]:
                continue
            if attempt and (attempt[0]["phase"] == "suspending" or attempt[0]["retry"] > now):
                continue
            workers = sum(isinstance(key, int) and key != self.pinning for key in self.active)
            failed = next((row["failed"] for row in rows if row["failed"]), None)
            if failed:
                # Resolve consumers of an earlier compilation before assigning
                # new work. A request submitted later has no such dependency.
                prior = store.one("SELECT * FROM build_attempts WHERE id=?", failed)
                if prior["retry"] <= now and workers < WORKERS:
                    prior = self.restore(prior)
                    requests = {row["id"]: row["job"] for row in rows if row["failed"] == failed}
                    if error := self.launch(build, self.report_failure, prior, requests):
                        for row in rows:
                            if row["id"] in requests:
                                self.finish_compilation_failure(row, prior, lookup_error=str(error))
                continue
            # Reserve one independent lane for short controller Git operations.
            # Recheck persisted intent after restart before admitting any work.
            pin = not attempt or attempt[0]["id"] not in self.pinned
            if pin:
                if self.pinning is not None:
                    continue
                self.pinning = build
            elif halted or workers >= WORKERS:
                continue
            if not attempt:
                identifier = store.db.execute("""INSERT INTO build_attempts(build,token,phase,started)
                    VALUES(?,?,'checking',?)""", (build, uuid.uuid4().hex, now)).lastrowid
                store.db.execute("UPDATE builds SET current=?,state='checking' WHERE id=?", (identifier, build))
                attempt = store.rows("SELECT * FROM build_attempts WHERE id=?", identifier)
            current = self.restore(attempt[0])
            store.db.executemany("UPDATE build_requests SET attempt=? WHERE id=?",
                                 [(current["id"], row["id"]) for row in rows])
            if error := self.launch(build, self.work, current, pin):
                # Keep the pinning context through the demand check, including
                # standalone submissions accepted while scheduling is halted.
                self.retry_or_fail(Control(), current, error)
                if pin:
                    self.pinning = None
            self.service.notify()
        if (demand or held or unfinished or store.rows("SELECT 1 FROM build_attempts WHERE cleanup=1 LIMIT 1")
                or store.rows("SELECT 1 FROM build_pins LIMIT 1")):
            return 2
        return max(1, self.due - now)

    def restore(self, attempt):
        build = self.store.one("SELECT repository,revision,profile,version FROM builds WHERE id=?", attempt["build"])
        return dict(attempt, **build, instance=self.service.instance, host=json.loads(attempt["connection"] or "null"))

    def pin(self, control, attempt):
        if (attempt["profile"], attempt["version"]) != (PROFILE, VERSION):
            raise Failure("configuration", "Unsupported build profile version")
        if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", attempt["revision"] or ""):
            raise Failure("configuration", "Expected a full pinned Git commit")
        checkout = build_transport.validate_source(control, attempt)
        # Record intent before writing Git. A restart can repeat either operation,
        # including release after a cancellation that never acquired a host.
        with self.cache.transaction() as db:
            self.check(control, attempt)
            db.execute("INSERT OR IGNORE INTO build_pins(attempt) VALUES(?)", (attempt["id"],))
        build_transport.update_pin(control, attempt, checkout, release=False)
        with self.cache.transaction() as db:
            self.check(control, attempt)
            db.execute("UPDATE build_pins SET confirmed=1 WHERE attempt=?", (attempt["id"],))
            self.pinned.add(attempt["id"])

    def unpin(self, control, attempt):
        try:
            checkout = build_transport.source_checkout(control, attempt)
            build_transport.update_pin(control, attempt, checkout, release=True)
        except Interrupted:
            return  # The persisted pin remains due on restart.
        except (OSError, Invalid, subprocess.SubprocessError) as error:
            logging.warning("Could not release Builder source for attempt %s: %s", attempt["id"], error)
            with self.cache.transaction() as db:
                db.execute("UPDATE build_pins SET retry=? WHERE attempt=?", (time() + 10, attempt["id"]))
        else:
            with self.cache.transaction() as db:
                db.execute("DELETE FROM build_pins WHERE attempt=?", (attempt["id"],))

    def interrupt(self, attempt):
        # A cancelled SSH command may already have recorded YA's exit status.
        # Fence it and reconcile before allowing a pending request to restart.
        updated = self.store.db.execute("""UPDATE build_attempts SET phase='suspending',retry=0
            WHERE id=? AND finished IS NULL AND cleanup=1 AND phase IN ('compiling','retrying','reconciling')
            AND EXISTS (SELECT 1 FROM build_requests WHERE build=? AND status='pending')""",
            (attempt["id"], attempt["build"]))
        if updated.rowcount:
            self.store.db.execute("UPDATE builds SET state='suspending' WHERE id=?", (attempt["build"],))
            return True
        return self.retire(attempt, "cancelled", "Build interrupted")

    def cleanup(self, control, attempt):
        error = None
        suspending = attempt["phase"] == "suspending" and attempt["finished"] is None
        try:
            answer = build_transport.remote(control, attempt, "suspend" if suspending else "cleanup")
            if suspending and answer["status"] == "compilation":
                with self.cache.transaction():
                    self.retire(attempt, "compilation", answer["log"], answer["exit_code"])
                return
            if answer["status"] != "clean":
                error = answer.get("log") or answer["status"]
        except (OSError, Invalid, subprocess.SubprocessError, Interrupted) as failure:
            error = str(failure) or "Cleanup interrupted"
        with self.cache.transaction() as db:
            if suspending and not error:
                self.retire(attempt, "cancelled", "Build interrupted")
            db.execute("UPDATE build_attempts SET cleanup=?,cleanup_error=?,cleanup_due=? WHERE id=?",
                       (int(bool(error)), error, time() + 10, attempt["id"]))

    def check(self, control, attempt):
        control.check()
        if not self.store.rows("""SELECT 1 FROM builds b JOIN build_attempts t ON t.id=b.current
                                  WHERE b.id=? AND b.current=? AND t.finished IS NULL""",
                               attempt["build"], attempt["id"]):
            raise Interrupted()
        rows = self.demand(pinning=self.pinning == attempt["build"]).get(attempt["build"])
        if not rows:
            raise Interrupted()
        if attempt["host"] and not self.permitted(attempt["repository"], attempt["host"]["id"]):
            raise Interrupted()
        return rows

    def phase(self, control, attempt, phase, **values):
        with self.cache.transaction() as db:
            self.check(control, attempt)
            fields = "".join(f",{name}=?" for name in values)
            db.execute(f"UPDATE build_attempts SET phase=?{fields} WHERE id=?", (phase, *values.values(), attempt["id"]))
            db.execute("UPDATE builds SET state=? WHERE id=?", (phase, attempt["build"]))
            self.service.notify()

    def retire(self, attempt, outcome, log, code=None):
        db = self.store.db
        updated = db.execute("""UPDATE build_attempts SET finished=?,outcome=?,log=?,exit_code=?,reader=NULL,retry=0,
            cleanup=CASE WHEN phase='selected' OR ? THEN 0 ELSE cleanup END
            WHERE id=? AND finished IS NULL AND id=(SELECT current FROM builds WHERE id=?)""",
            (time(), outcome, log[-8192:], code, attempt.get("unclaimed", False), attempt["id"], attempt["build"]))
        if not updated.rowcount:
            return False
        self.pinned.discard(attempt["id"])
        db.execute("DELETE FROM build_tried_hosts WHERE attempt=?", (attempt["id"],))
        state = "failed" if outcome not in ("ready", "cancelled") else outcome
        db.execute("UPDATE builds SET state=? WHERE id=?", (state, attempt["build"]))
        db.execute("UPDATE artifacts SET state='deleting',reason=? WHERE attempt=? AND state='publishing'",
                   (outcome, attempt["id"]))
        self.due = 0
        return True

    def report_failure(self, control, attempt, requests):
        # A suspended consumer, or one joining during compilation, may have
        # its own manual bundle. Keep the failed attempt linked until we know.
        manual = None
        lookup_error = None
        ydb_root = None
        try:
            if any(requests.values()):
                with self.service.changed:
                    ydb_root = self.store.config()["ydb_root"]
                manual = inspect_manual(control, attempt["revision"], ydb_root)
        except Interrupted:
            return
        except OSError as error:
            lookup_error = str(error)
        with self.cache.transaction():
            if control.stopped:
                return
            rows = self.demand(include_failures=True).get(attempt["build"], ())
            manual_current = True
            if any(requests.values()):
                manual_current = self.store.config()["ydb_root"] == ydb_root
            for row in rows:
                if row["id"] not in requests or row["failed"] != attempt["id"]:
                    continue
                if row["job"] and not manual_current:
                    continue
                self.finish_compilation_failure(row, attempt, manual, ydb_root, lookup_error)

    def finish_compilation_failure(self, row, attempt, manual=None, ydb_root=None, lookup_error=None):
        if row["job"] and lookup_error is not None:
            self.record_manual_error(row, lookup_error[-8192:])
        elif row["job"] and manual:
            self.finish_manual(row, None, manual, ydb_root)
        else:
            host = (attempt["host"] or {}).get("hostname", "controller")
            message = f"Build #{attempt['build']} on {host} (compilation) failed before deployment. {attempt['log']}"
            self.finish(row, "failed", message)

    def record_manual_error(self, row, diagnostic):
        failures = row["manual_failures"] + 1
        exhausted = failures >= 3
        retry = 0 if exhausted else time() + 5 * 2**(failures - 1)
        self.store.db.execute("""UPDATE build_requests SET manual_failures=?,manual_retry=?,manual_error=?
                              WHERE id=?""", (failures, retry, diagnostic, row["id"]))
        if exhausted:
            self.finish(row, "failed", f"Manual ydbd inspection (infrastructure) failed before deployment. {diagnostic}")
        return exhausted

    def fail(self, control, attempt, error):
        with self.cache.transaction() as db:
            rows = self.check(control, attempt)
            if self.retire(attempt, error.outcome, str(error), error.code):
                host = (attempt["host"] or {}).get("hostname", "controller")
                message = f"Build #{attempt['build']} on {host} ({error.outcome}) failed before deployment. {error}"
                for row in rows:
                    late = row["job"] and "checked" in attempt and row["id"] not in attempt["checked"]
                    if not late or error.outcome == "compilation":
                        db.execute("UPDATE build_requests SET attempt=? WHERE id=?", (attempt["id"], row["id"]))
                    if not late:
                        self.finish(row, "failed", message)

    def retry_or_fail(self, control, attempt, error):
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            self.fail(control, attempt, Failure("space", str(error)))
        elif attempt["failures"] >= 2:
            self.fail(control, attempt, Failure("infrastructure", str(error)))
        else:
            self.phase(control, attempt, "retrying", failures=attempt["failures"] + 1,
                       retry=time() + 5 * 2**attempt["failures"], log=str(error)[-8192:])

    def work(self, control, attempt, pin):
        try:
            try:
                if pin:
                    self.pin(control, attempt)
                else:
                    self.resolve(control, attempt)
            except Failure as error:
                self.fail(control, attempt, error)
            except Invalid as error:
                self.fail(control, attempt, Failure("integrity", str(error)))
            except (OSError, subprocess.SubprocessError) as error:
                self.retry_or_fail(control, attempt, error)
        except Interrupted:
            with self.cache.transaction():
                if self.service.closing:
                    # Reattach to the exact remote attempt and partial transfer on restart.
                    return
                self.interrupt(attempt)

    def ready(self, control, attempt, digest, token, log="", code=None):
        with self.cache.transaction() as db:
            rows = self.check(control, attempt)
            now = time()
            if not trusted(self.store, attempt["repository"]):
                raise Interrupted()
            # A late arrival or a failed manual inspection still needs to
            # resolve manual precedence before it can consume a managed hit.
            rows = [row for row in rows if not row["job"] or row["id"] in attempt.get("checked", ())]
            if attempt.get("checked_root") != self.store.config()["ydb_root"]:
                rows = [row for row in rows if not row["job"]]
            # Startup rechecks already pinned requests. Only a new consumer
            # or a publication renews idle time, never that verification alone.
            reuse = any(row["artifact"] != token for row in rows)
            updated = db.execute("""UPDATE artifacts SET state='ready',published=coalesce(published,?),
                used=CASE WHEN used IS NULL OR ? THEN ? ELSE used END
                WHERE token=? AND build=? AND (state='ready' OR (state='publishing' AND attempt=?))""",
                (now, reuse, now, token, attempt["build"], attempt["id"]))
            if not updated.rowcount:
                raise Interrupted()
            self.retire(attempt, "ready", log, code)
            for row in rows:
                db.execute("""UPDATE build_requests SET status=?,artifact=?,digest=?,attempt=? WHERE id=?""",
                           ("ready" if row["job"] else "done", token, digest, attempt["id"], row["id"]))

    def finish_manual(self, row, identifier, manual, ydb_root):
        digest, error = manual
        db = self.store.db
        if error is None:
            db.execute("""UPDATE build_requests SET status='ready',artifact=NULL,digest=?,attempt=?,manual_root=?
                          WHERE id=?""", (digest, identifier, ydb_root, row["id"]))
        else:
            db.execute("UPDATE build_requests SET attempt=? WHERE id=?", (identifier, row["id"]))
            self.finish(row, "failed", f"Manual ydbd verification failed before deployment. {error}")

    def resolve_manual(self, control, attempt, manual, ydb_root):
        with self.cache.transaction():
            # Let the next tick inspect the new directory on this same attempt.
            # Interrupting it would discard any resumable managed transfer.
            if self.store.config()["ydb_root"] != ydb_root:
                return False
            if manual is None:
                return True
            rows = self.check(control, attempt)
            # A standalone consumer may already own remote output or a partial
            # transfer. Only retire its attempt when no managed demand remains.
            standalone = any(not row["job"] for row in rows)
            identifier = None if standalone else attempt["id"]
            if not standalone:
                _, error = manual
                self.retire(attempt, "ready" if error is None else "manual", error or "")
            for row in rows:
                if not row["job"] or row["id"] not in attempt["checked"]:
                    continue
                self.finish_manual(row, identifier, manual, ydb_root)
            self.service.notify()
            return standalone

    def resolve(self, control, attempt):
        revision = attempt["revision"]
        repo = attempt["repository"]
        with self.cache.transaction():
            rows = self.check(control, attempt)
            enabled = trusted(self.store, repo)
            ydb_root = self.store.config()["ydb_root"]
        now = time()
        experiments = {row["id"] for row in rows if row["job"] and row["manual_retry"] <= now}
        attempt["checked"] = set()
        if experiments:
            try:
                manual = inspect_manual(control, revision, ydb_root)
            except OSError as error:
                # Check for standalone demand again after disk I/O. It can
                # join while this worker inspects the experiment's bundle.
                diagnostic = str(error)[-8192:]
                with self.cache.transaction() as db:
                    if self.store.config()["ydb_root"] != ydb_root:
                        return
                    rows = self.check(control, attempt)
                    failed = set()
                    for row in rows:
                        if row["id"] in experiments and self.record_manual_error(row, diagnostic):
                            failed.add(row["id"])
                    if all(row["job"] for row in rows):
                        if all(row["id"] in failed for row in rows):
                            self.retire(attempt, "infrastructure", diagnostic)
                        else:
                            db.execute("UPDATE build_attempts SET phase='retrying',log=? WHERE id=?",
                                       (diagnostic, attempt["id"]))
                            db.execute("UPDATE builds SET state='retrying' WHERE id=?", (attempt["build"],))
                        return
            else:
                attempt["checked"] = experiments
                attempt["checked_root"] = ydb_root
                if not self.resolve_manual(control, attempt, manual, ydb_root):
                    return
        elif all(row["job"] for row in rows):
            return  # Manual backoff belongs to each experiment, not the shared attempt.
        if not enabled:
            raise Failure("configuration", f"Stage the ydbd build for {revision} in "
                          f"the configured YDB controller directory under revisions/{revision} or enable trusted builds.")
        with self.cache.transaction() as db:
            self.check(control, attempt)
            hits = self.store.rows("SELECT * FROM artifacts WHERE build=? AND state='ready'", attempt["build"])
            if hits:
                token = hits[0]["token"]
                db.execute("UPDATE build_attempts SET reader=? WHERE id=?", (token, attempt["id"]))
        if hits:
            try:
                build_cache.private(self.cache.root)
                directory = self.cache.path(token)
                build_cache.private(directory)
                ydb_deploy.check_managed(directory)
                digest = ydb_deploy.verify_binary(directory, revision, control, hits[0]["digest"])
            except INVALID_BUNDLE:
                with self.cache.transaction() as db:
                    self.check(control, attempt)
                    db.execute("UPDATE artifacts SET state='corrupt',reason='integrity' WHERE token=?", (token,))
                    db.execute("""UPDATE build_requests SET status='pending',artifact=NULL,digest=NULL
                                  WHERE artifact=? AND status IN ('pending','ready') AND job IN
                                  (SELECT id FROM jobs WHERE status='queued')""", (token,))
                    db.execute("UPDATE build_attempts SET reader=NULL WHERE id=?", (attempt["id"],))
            else:
                self.ready(control, attempt, digest, token, "Verified cache hit")
                return
        with self.cache.transaction():
            publication = self.store.rows("SELECT * FROM artifacts WHERE attempt=? AND state='publishing'", attempt["id"])
        if publication and build_cache.present(self.cache.path(attempt["token"])):
            manifest = publication[0]
        else:
            manifest = self.build(control, attempt)
            if not manifest:
                return
            if (manifest.get("revision") != revision or type(manifest.get("size")) is not int
                    or manifest["size"] <= 0 or not isinstance(manifest.get("digest"), str)
                    or not re.fullmatch("[0-9a-f]{64}", manifest["digest"])):
                raise Failure("integrity", "Invalid remote build manifest")
        self.phase(control, attempt, "fetching", retry=0, log=manifest.get("log", "")[-8192:])

        def verify(path):
            self.phase(control, attempt, "verifying")
            ydb_deploy.check_managed(path)
            ydb_deploy.verify_binary(path, revision, control, manifest["digest"])
            self.phase(control, attempt, "publishing")

        def fetch(stream, offset):
            build_transport.fetch(control, attempt, stream, offset, manifest["size"])

        try:
            self.cache.publish(attempt, manifest, lambda: self.check(control, attempt), fetch, verify)
        except build_cache.NoSpace as error:
            raise Failure("space", str(error)) from None
        self.ready(control, attempt, manifest["digest"], attempt["token"], manifest.get("log", ""), 0)

    def available_hosts(self, hosts, attempt):
        counts = {row["host"]: row["count"] for row in self.store.rows(
            "SELECT host,count(*) count FROM build_attempts WHERE cleanup=1 AND id!=? GROUP BY host", attempt["id"])}
        healthy = [host for host in hosts if host["observed"]]
        options = [host for host in healthy if counts.get(host["id"], 0) < host["capacity"]]
        return options, len(options) < len(healthy)

    def untried(self, options, attempt):
        tried = {(row["host"], row["version"]) for row in self.store.rows(
            "SELECT host,version FROM build_tried_hosts WHERE attempt=?", attempt["id"])}
        return [host for host in options if (host["id"], host["version"]) not in tried]

    def acquire(self, control, attempt):
        with self.cache.transaction() as db:
            self.check(control, attempt)
            hosts = self.hosts(attempt["repository"])
            if not hosts:
                raise Failure("configuration", "No enabled compatible Build Host allows this repository")
            options, occupied_host = self.available_hosts(hosts, attempt)
            if not options:
                candidates = [host for host in hosts if not (host["status"] == "connected" and host["changed"])]
                if not candidates:
                    raise Failure("configuration", "Build Host identity changed. Check the configured connection.")
                if all(host["status"] in ("ssh_failed", "probe_failed") for host in candidates):
                    # Backoff is shorter than the regular monitoring interval.
                    for host in candidates:
                        self.service.build_hosts.refresh(host["id"])
                    self.service.build_hosts_changed.notify_all()
                    raise OSError("Build host monitoring failed")
                return False
            # Hashing and manual checks run concurrently. A faster cache miss
            # must not take the last slot from a higher ranked eligible job.
            for build, rows in self.demand().items():
                if build == attempt["build"]:
                    break
                earlier = self.store.rows("""SELECT phase,retry FROM build_attempts
                    WHERE build=? AND finished IS NULL AND host IS NULL""", build)
                if earlier and earlier[0]["retry"] <= time():
                    eligible = {item["id"] for item in self.hosts(rows[0]["repository"])}
                    options = [host for host in options if host["id"] not in eligible]
                    if not options:
                        return False
            # Samples arrive independently of host ID order. Start a new pass
            # only after trying all the currently available connections.
            remaining = self.untried(options, attempt)
            if not remaining:
                db.execute("DELETE FROM build_tried_hosts WHERE attempt=?", (attempt["id"],))
            host = min(remaining or options, key=lambda item: item["id"])
            occupied = {json.loads(row["connection"])["slot"] for row in self.store.rows(
                "SELECT connection FROM build_attempts WHERE host=? AND cleanup=1", host["id"])}
            host["slot"] = next(slot for slot in range(host["capacity"]) if slot not in occupied)
            host["claim"] = self.store.next_id("builder_claims")
            # Rotation can return this attempt to the same machine. A delayed
            # cleanup must address only the old claim's work, ref and pool slot.
            host["remote_token"] = uuid.uuid4().hex
            attempt["host"] = host
            # A skipped slot may become free while prepare is in flight. Keep
            # that contention through the end of this pass, including restart.
            attempt["busy"] = attempt["busy"] or occupied_host
            db.execute("UPDATE build_attempts SET phase='selected',host=?,connection=?,cleanup=1,busy=? WHERE id=?",
                       (host["id"], json.dumps(host), attempt["busy"], attempt["id"]))
            return True

    def release_host(self, control, attempt, answer):
        host = attempt["host"]
        if attempt["connection"] or not answer.get("unclaimed"):
            # A previous prepare may still be in flight, or this one ran out
            # of space after acquisition. Persist the decision before fencing
            # the claim so a lost cleanup reply only repeats cleanup.
            if "release" not in host:
                host["release"] = answer
                self.phase(control, attempt, "reconciling", connection=json.dumps(host))
            result = build_transport.remote(control, attempt, "cleanup")
            if result["status"] == "running":
                self.phase(control, attempt, "reconciling", retry=time() + 5)
                return
            if result["status"] != "clean":
                raise OSError(result.get("log") or result["status"])
        attempt["unclaimed"] = True
        with self.cache.transaction() as db:
            self.check(control, attempt)
            db.execute("INSERT OR REPLACE INTO build_tried_hosts VALUES(?,?,?)",
                       (attempt["id"], host["id"], host["version"]))
            hosts = self.hosts(attempt["repository"])
            options, occupied_host = self.available_hosts(hosts, attempt)
            alternative = bool(self.untried(options, attempt))
            pending = any(item["status"] == "pending" for item in hosts)
            busy = answer["status"] == "busy" or attempt["busy"] or occupied_host or pending
            if not busy and not alternative:
                raise Failure(answer["status"], answer.get("log", "Build failed"), answer.get("exit_code"))
            if not alternative:
                db.execute("DELETE FROM build_tried_hosts WHERE attempt=?", (attempt["id"],))
            self.phase(control, attempt, "waiting", retry=time() + (0 if alternative else 10),
                       cleanup=0, host=None, connection=None, last_host=host["id"],
                       busy=busy and alternative, log=f"Host #{host['id']} " + answer["log"])

    def build(self, control, attempt):
        if attempt["host"]:
            if "release" in attempt["host"]:
                return self.release_host(control, attempt, attempt["host"]["release"])
            answer = build_transport.remote(control, attempt, "status")
        else:
            answer = {"status": "missing"}
        if answer["status"] == "missing":
            if not attempt["host"] and not self.acquire(control, attempt):
                self.phase(control, attempt, "waiting", retry=time() + 5, log="Waiting for healthy Builder capacity")
                return
            self.phase(control, attempt, "acquiring", retry=0)
            answer = build_transport.remote(control, attempt, "prepare")
            if answer.get("unclaimed") or answer["status"] == "space":
                return self.release_host(control, attempt, answer)
            if answer["status"] == "busy":
                self.phase(control, attempt, "waiting", retry=time() + 10, log=answer["log"])
                return
            if answer["status"] == "prepared":
                self.phase(control, attempt, "transferring")
                build_transport.push(control, attempt)
                self.phase(control, attempt, "compiling")
                answer = build_transport.remote(control, attempt, "compile")
        status = answer["status"]
        if status == "running":
            self.phase(control, attempt, "reconciling", retry=time() + 5)
            return
        if status == "built":
            return answer
        if status == "infrastructure":
            raise OSError(answer.get("log", "Remote infrastructure error"))
        raise Failure(status, answer.get("log", "Build failed"), answer.get("exit_code"))
