"""Managed ydbd generations. SQLite owns names, references and admission reservations."""
from contextlib import contextmanager
import os
import re
import shutil
import stat
import threading
from time import time

from .protocol import Invalid


class NoSpace(Invalid):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts(
    token TEXT PRIMARY KEY, build INTEGER NOT NULL REFERENCES builds, attempt INTEGER NOT NULL UNIQUE,
    state TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL,
    published REAL, used REAL, reason TEXT, evicted REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS artifact_build ON artifacts(build,state);
CREATE TABLE IF NOT EXISTS build_readers(run TEXT PRIMARY KEY, token TEXT NOT NULL);
CREATE VIEW IF NOT EXISTS pinned_artifacts AS
    SELECT a.token FROM artifacts a WHERE EXISTS (
        SELECT 1 FROM build_requests r WHERE r.build=a.build AND r.status IN ('pending','ready')
        AND ((r.artifact IS NULL AND a.state='ready' AND r.status='pending') OR r.artifact=a.token))
    OR EXISTS (SELECT 1 FROM build_readers WHERE token=a.token)
    OR EXISTS (SELECT 1 FROM build_attempts t WHERE t.reader=a.token AND t.finished IS NULL);
"""


def present(path):
    # lexists also returns False for I/O errors. Only confirmed absence
    # allows selecting another bundle or starting a new transfer.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def private(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Invalid(f"Expected a private Builder directory at {path}")


def sync(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Cache:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.budget = int(os.environ.get("ZAVOD_CACHE_BYTES", 50 * 1024**3))
        self.retention = int(os.environ.get("ZAVOD_CACHE_IDLE_SECONDS", 7 * 86400))
        if min(self.budget, self.retention) < 0:
            raise Invalid("Cache limits must be nonnegative")
        # Only admission and reclamation serialize here. Never wait for this
        # lock from the scheduler, or hold the service condition for disk I/O.
        self.admission = threading.Lock()

    @property
    def root(self):
        return self.service.workspace.state / "builder-cache"

    @contextmanager
    def transaction(self):
        with self.service.changed, self.store.db:
            yield self.store.db

    def path(self, token, suffix=""):
        if not re.fullmatch("[0-9a-f]{32}", token):
            raise Invalid("Invalid artifact identity")
        return self.root / (token + suffix)

    def usage(self):
        totals = self.store.one("""SELECT coalesce(sum(size),0) bytes,
            coalesce(sum(size) FILTER (WHERE state='publishing'),0) reserved,
            coalesce(sum(size) FILTER (WHERE token IN pinned_artifacts),0) pinned
            FROM artifacts WHERE state!='evicted'""")
        return dict(totals, budget=self.budget, idle_seconds=self.retention)

    def remove(self, token):
        # A deleting row is a durable tombstone. Only unlink the known
        # regular files through pinned directories, even after a crash.
        private(self.root)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(self.root, flags)
        try:
            for suffix in ("", ".part"):
                name = self.path(token, suffix).name
                try:
                    directory = os.open(name, flags, dir_fd=root)
                except FileNotFoundError:
                    continue
                try:
                    info = os.fstat(directory)
                    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                        raise Invalid(f"Unsafe permissions on {name}")
                    files = set(os.listdir(directory))
                    if files - {"revision", "sha256", "ydbd"} or any(
                            not stat.S_ISREG(os.stat(file, dir_fd=directory, follow_symlinks=False).st_mode)
                            for file in files):
                        raise Invalid(f"Unexpected files in {name}")
                    for file in files:
                        os.unlink(file, dir_fd=directory)
                    os.rmdir(name, dir_fd=root)
                finally:
                    os.close(directory)
            os.fsync(root)
        finally:
            os.close(root)

    def available(self):
        # The filesystem already charges downloaded bytes. Reserve only the
        # remaining suffix of each concurrent transfer against free space.
        with self.transaction():
            transfers = self.store.rows("SELECT token,size FROM artifacts WHERE state='publishing'")
        outstanding = 0
        for row in transfers:
            remaining = row["size"]
            for suffix in ("", ".part"):
                directory = self.path(row["token"], suffix)
                try:
                    private(directory)
                    info = (directory / "ydbd").lstat()
                    if stat.S_ISREG(info.st_mode):
                        remaining = max(0, remaining - info.st_size)
                        break
                except FileNotFoundError:
                    continue
            outstanding += remaining
        return shutil.disk_usage(self.root).free - outstanding

    def reclaim(self, incoming=0, limit=32):
        """Mark under the scheduler lock, unlink outside it. Charge failures until removed."""
        attempted = set()
        removed = 0
        for _ in range(limit):
            free = self.available() if incoming else 0
            with self.transaction() as db:
                usage = self.usage()
                pressure = usage["bytes"] + incoming > self.budget or incoming > free
                cutoff = time() - self.retention
                victims = self.store.rows("""SELECT token,state,used FROM artifacts
                    WHERE state='deleting' OR
                    (state IN ('ready','corrupt') AND token NOT IN pinned_artifacts AND
                     (state='corrupt' OR used<=? OR ?))
                    ORDER BY error IS NOT NULL,state='deleting' DESC,state='corrupt' DESC,used,attempt LIMIT ?""",
                    cutoff, pressure, limit)
                victim = next((row for row in victims if row["token"] not in attempted), None)
                if victim is None:
                    return
                token = victim["token"]
                attempted.add(token)
                if victim["state"] != "deleting":
                    reason = "expired" if victim["used"] <= cutoff else "quota"
                    db.execute("""UPDATE artifacts SET state='deleting',reason=coalesce(reason,?)
                                  WHERE token=?""", (reason, token))
                    db.execute("""UPDATE builds SET state='evicted' WHERE state='ready'
                                  AND id=(SELECT build FROM artifacts WHERE token=?)
                                  AND NOT EXISTS (SELECT 1 FROM artifacts WHERE build=builds.id AND state='ready')""",
                               (token,))
            try:
                self.remove(token)
            except (OSError, Invalid) as error:
                with self.transaction() as db:
                    db.execute("UPDATE artifacts SET error=? WHERE token=?", (str(error), token))
            else:
                with self.transaction() as db:
                    db.execute("UPDATE artifacts SET state='evicted',evicted=?,error=NULL WHERE token=?", (time(), token))
                    self.service.notify()
                    removed += 1
        return removed

    def maintain(self):
        with self.admission:
            self.root.mkdir(mode=0o700, exist_ok=True)
            private(self.root)
            self.reclaim()

    def reserve(self, attempt, size, digest, check):
        with self.admission:
            self.root.mkdir(mode=0o700, exist_ok=True)
            private(self.root)
            token = attempt["token"]
            with self.transaction():
                check()
                existing = self.store.rows("SELECT * FROM artifacts WHERE token=?", token)
            if existing:
                row = existing[0]
                if (row["size"], row["digest"], row["state"]) != (size, digest, "publishing"):
                    raise Invalid("Changed transfer manifest")
                return
            if size > self.budget:
                raise NoSpace(f"Artifact requires {size} bytes, cache budget is {self.budget}")
            while self.reclaim(size):
                # A large incoming binary may need more than one bounded batch.
                with self.transaction():
                    check()
                    within_budget = self.usage()["bytes"] + size <= self.budget
                if within_budget and self.available() >= size:
                    break
            free = self.available()
            with self.transaction() as db:
                check()
                usage = self.usage()
                available = min(self.budget - usage["bytes"], free)
                if available < size:
                    raise NoSpace(f"Artifact requires {size} bytes, {max(0, available)} safely available")
                db.execute("""INSERT INTO artifacts(token,build,attempt,state,size,digest)
                              VALUES(?,?,?,'publishing',?,?)""",
                           (token, attempt["build"], attempt["id"], size, digest))

    def publish(self, attempt, manifest, check, fetch, verify):
        size, digest = manifest["size"], manifest["digest"]
        token = attempt["token"]
        self.reserve(attempt, size, digest, check)
        part = self.path(token, ".part")
        final = self.path(token)
        if present(final):
            private(final)
            verify(final)
            return
        part.mkdir(mode=0o700, exist_ok=True)
        private(part)
        if set(os.listdir(part)) - {"revision", "sha256", "ydbd"}:
            raise Invalid("Unexpected files in partial artifact")
        for name, value in (("revision", attempt["revision"]), ("sha256", digest)):
            path = part / name
            if present(path):
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise Invalid("Unsafe manifest")
                path.unlink()
            with path.open("x") as stream:
                stream.write(value + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(part / "ydbd", flags, 0o700), "ab") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > size:
                raise Invalid("Invalid partial binary")
            if info.st_size < size:
                fetch(stream, info.st_size)
            stream.flush()
            os.fsync(stream.fileno())
            if os.fstat(stream.fileno()).st_size != size:
                raise Invalid("Unexpected artifact size")
        verify(part)
        sync(part)
        part.rename(final)
        sync(self.root)
