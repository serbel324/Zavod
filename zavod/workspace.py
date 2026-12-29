from collections import Counter
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import asdict, dataclass, replace
import json
import os
import re
import shlex
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath
from unicodedata import normalize
from uuid import uuid4

from .protocol import BRANCH_FEATURE_BYTES, BRANCH_SEGMENT_BYTES, Invalid


MERGE_SETUP_LOCKS = ("index.lock", "ORIG_HEAD.lock", "AUTO_MERGE.lock")
BRANCH_REF_PREFIX = "refs/heads/"
GENERATED_FEATURE_CHARS = 40
FEATURE_FILLER_WORDS = frozenset(("a", "an", "and", "for", "from", "in", "of", "on", "the", "to", "with"))


def git(cwd, *args, run=subprocess.run, pass_fds=(), absent_status=None, ok_status=(0,), preserve_output=False,
        input_text=None, env=None):
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    stdin_options = {"stdin": subprocess.DEVNULL}
    if input_text is not None:
        stdin_options = {"input": os.fsencode(input_text) if preserve_output else input_text}
    result = run(["git", "-C", str(cwd), *args], capture_output=True, text=not preserve_output, pass_fds=pass_fds,
                 env={name: value for name, value in environment.items() if value is not None}, **stdin_options)
    if result.returncode == absent_status:
        return None
    if result.returncode not in ok_status:
        raise Invalid(os.fsdecode(result.stderr).strip() or f"git {args[0]} failed ({result.returncode})")
    if preserve_output:
        return os.fsdecode(result.stdout)
    return result.stdout.strip()


def branch_slug(value):
    return re.sub(r"[\W_]+", "-", normalize("NFKC", value).casefold()).strip("-")


def task_feature(title):
    slug = branch_slug(title)
    feature = "-".join(word for word in slug.split("-") if word not in FEATURE_FILLER_WORDS) or slug or "task"
    if len(feature) <= GENERATED_FEATURE_CHARS:
        return feature
    boundary = feature.rfind("-", 0, GENERATED_FEATURE_CHARS + 1)
    if boundary == -1:
        boundary = GENERATED_FEATURE_CHARS
    return feature[:boundary]


def branch_key(segment):
    return normalize("NFC", segment).casefold()


def available_segment(preferred, paths, *, leaf=False):
    # A Git ref cannot be both a branch and a directory. On case-insensitive
    # filesystems, the spelling of an existing directory also affects new refs.
    used = {branch_key(part) for part, *rest in paths if leaf or not rest or part != branch_key(part)}
    candidate = preferred
    preferred_bytes = preferred.encode()
    limit = BRANCH_FEATURE_BYTES if leaf else BRANCH_SEGMENT_BYTES
    suffix = 2
    while len(candidate.encode()) > limit or branch_key(candidate) in used:
        ending = f"-{suffix}"
        # Drop a partial UTF-8 character at the cut.
        prefix = preferred_bytes[:limit - len(ending)].decode(errors="ignore")
        candidate = prefix + ending
        suffix += 1
    return candidate


def branch_paths_conflict(requested, existing):
    for wanted, present in zip(requested, existing):
        if branch_key(wanted) != branch_key(present):
            return False
        if wanted != present:
            return True
    return True  # The paths are identical or one is a prefix of the other.


def generated_task_branch(repository, title, used, *, ambiguous=()):
    paths = [branch.split("/") for branch in used]
    preferred_area = branch_slug(Path(repository).name)[:60].rstrip("-") or "repo"
    area = available_segment(preferred_area, paths)
    within_area = [rest for part, *rest in paths if part == area and rest]
    component = available_segment("tasks", within_area)
    within_component = [rest for part, *rest in within_area if part == component and rest]
    parent = f"{area}/{component}"
    parent_key = branch_key(parent)
    for name in ambiguous:
        directory, _, feature = name.rpartition("/")
        if directory == parent_key:
            within_component.append([feature])
    feature = available_segment(task_feature(title), within_component, leaf=True)
    return f"{parent}/{feature}"


def alternate_task_branch(repository, title, branch, used):
    parts = branch.split("/")
    if len(parts) == 3:
        area, component, feature = parts
        prefix = f"{area}/{component}/"
        parent_conflicts = any(branch_paths_conflict([area, component], name.split("/"))
                               for name in used if not name.startswith(prefix))
        if not parent_conflicts:
            leaves = [name.removeprefix(prefix).split("/") for name in used if name.startswith(prefix)]
            return prefix + available_segment(feature, leaves, leaf=True)
    return generated_task_branch(repository, title, used)


def registered_worktree(registration):
    # Git can store the backlink relative to the worktree's admin directory.
    target = os.fsdecode((registration / "gitdir").read_bytes().removesuffix(b"\n"))
    gitfile = registration / target
    if gitfile.name != ".git":
        raise Invalid(f"Invalid worktree registration at {registration}.")
    return gitfile.parent.resolve()


@contextmanager
def pinned_directory(path, *, dir_fd=None):
    # Keep the inode alive even if Git removes the directory and reuses its name.
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        yield directory
    finally:
        os.close(directory)


def apfs_identity(directory):
    if sys.platform != "darwin":
        return None

    # Darwin sys/attr.h and getattrlist(2). The packed result begins with
    # its byte length and the five ATTR_CMN_RETURNED_ATTRS bitmaps.
    returned_attrs = 0x80000000
    volume_info = 0x80000000
    mount_flags = 0x00004000
    volume_uuid = 0x00040000
    fs_type_name = 0x00100000
    creation_time = 0x00000200
    local = 0x00001000  # MNT_LOCAL
    header = struct.Struct("=6I")
    fgetattrlist = ctypes.CDLL(None).fgetattrlist
    fgetattrlist.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint]
    fgetattrlist.restype = ctypes.c_int

    def attributes(common=0, volume=0):
        common |= returned_attrs
        # ATTR_VOL_INFO selects a volume query but has no output field.
        request = struct.pack("=HH5I", 5, 0, common, volume | volume_info if volume else 0, 0, 0, 0)
        buffer = ctypes.create_string_buffer(128)
        if fgetattrlist(directory, request, buffer, len(buffer), 0):
            return None
        size, *returned = header.unpack_from(buffer)
        if not header.size <= size <= len(buffer) or returned != [common, volume, 0, 0, 0]:
            return None
        return buffer[header.size:size]

    volume = attributes(volume=mount_flags | volume_uuid | fs_type_name)
    fixed = struct.Struct("=I16siI")
    if not volume or len(volume) < fixed.size:
        return None
    flags, uuid, offset, length = fixed.unpack_from(volume)
    # attrreference_t offsets are relative to the reference itself.
    start = struct.calcsize("=I16s") + offset
    if (not flags & local or not any(uuid) or start < fixed.size or start + length > len(volume)
            or volume[start:start + length] != b"apfs\0"):
        return None
    created = attributes(common=creation_time)
    if not created or len(created) != 16:
        return None
    seconds, nanos = struct.unpack("=qq", created)
    if seconds <= 0 or not 0 <= nanos < 1_000_000_000:
        return None
    return uuid.hex(), seconds * 1_000_000_000 + nanos


def ownership_error(checkout, reason):
    return Invalid(
        f"Cannot verify the original Zavod worktree at {checkout}. {reason} "
        "Inspect git worktree list --porcelain and git status --ignored. "
        "Back up commits and all edits, including untracked and ignored files. "
        "Restore the original volume or, after verifying the checkout, move it aside with git worktree move "
        "and run git switch --detach there to release the branch before retrying."
    )


def release_worktree_lock(path, stream):
    # Publication consumes the file. A later lock may already be
    # present, including in a replacement registration.
    if path.exists() and os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
        path.unlink()


@contextmanager
def worktree_lock_file(path, contents):
    with path.open("xb") as stream:
        try:
            stream.write(contents)
            stream.flush()
            yield stream
        finally:
            release_worktree_lock(path, stream)


@contextmanager
def worktree_ownership_lock(registration, reason, *, missing_message=None):
    path = registration / "locked"
    try:
        lock = path.open("rb")
    except FileNotFoundError as error:
        raise Invalid(missing_message or f"Missing worktree creation lock at {registration}.") from error
    with lock:
        if (lock.read().removesuffix(b"\n") != reason.encode()
                or not os.path.samestat(path.lstat(), os.fstat(lock.fileno()))):
            raise Invalid(f"The worktree lock at {registration} does not match. Inspect it before retrying.")
        try:
            yield lock
        finally:
            release_worktree_lock(path, lock)


@dataclass(frozen=True)
class WorktreeOwner:
    registration: str
    device: int
    inode: int
    token: str
    volume_uuid: str | None = None
    created_ns: int | None = None

    def with_directory_identity(self, checkout_fd):
        identity = apfs_identity(checkout_fd)
        if identity is None:
            return self
        volume_uuid, created_ns = identity
        return replace(self, volume_uuid=volume_uuid, created_ns=created_ns)

    def retired_registration(self):
        return Path(self.registration).parent.parent / f"zavod-removed-{self.token}"

    def matches(self, registration):
        marker = registration / "zavod-owner"
        return (str(registration) == self.registration and not marker.is_symlink()
                and marker.is_file() and marker.read_text() == self.token)

    def check_registration(self, checkout, registration, lock=None):
        try:
            if not self.matches(registration) or registered_worktree(registration) != checkout:
                raise Invalid("The Git registration, token or backlink does not match.")
            locked = registration / "locked"
            if lock is not None:
                if not os.path.samestat(locked.lstat(), os.fstat(lock.fileno())):
                    raise Invalid("The worktree lock was replaced.")
            elif locked.exists():
                raise Invalid("The worktree is locked.")
        except (OSError, ValueError) as error:
            raise ownership_error(checkout, str(error)) from error

    def check_directory(self, checkout, checkout_fd=None):
        context = pinned_directory(checkout) if checkout_fd is None else nullcontext(checkout_fd)
        try:
            with context as directory:
                info = os.fstat(directory)
                if info.st_ino != self.inode:
                    raise Invalid("The directory inode changed.")
                if self.volume_uuid is None:
                    if info.st_dev != self.device:
                        raise Invalid("The device changed without a recorded persistent identity.")
                elif apfs_identity(directory) != (self.volume_uuid, self.created_ns):
                    raise Invalid("The APFS volume UUID or directory creation time changed or is unavailable.")
                # Only persisted evidence can span mounts. Live names must
                # still refer to the exact directory held open by the caller.
                if not os.path.samestat(info, checkout.lstat()):
                    raise Invalid("The directory was replaced during verification.")
        except (OSError, Invalid) as error:
            raise ownership_error(checkout, str(error)) from error

    def check_checkout(self, checkout, registration, lock=None, *, checkout_fd=None):
        self.check_registration(checkout, registration, lock)
        self.check_directory(checkout, checkout_fd)

    @contextmanager
    def lock_checkout(self, checkout, checkout_fd=None):
        # Git's worktree lock excludes move, remove and prune. Claim it on
        # the recorded registration, then recheck both ends under the lock.
        registration = Path(self.registration)
        self.check_checkout(checkout, registration, checkout_fd=checkout_fd)
        with worktree_lock_file(registration / "locked", b"Zavod merged worktree cleanup\n") as lock:
            self.check_checkout(checkout, registration, lock, checkout_fd=checkout_fd)
            if (registration / "modules").exists():
                raise Invalid(f"The worktree at {checkout} has submodule data.")
            yield lock

    def move_checkout(self, source, destination):
        # Both names are siblings, so even a relative .git link stays valid.
        # Publish the backlink only after capturing the expected directory.
        registration = Path(self.registration)
        with pinned_directory(source) as checkout_fd, self.lock_checkout(source, checkout_fd) as lock:
            backlink = registration / "gitdir"
            target = destination / ".git"
            if not os.path.isabs(backlink.read_bytes()):
                target = os.path.relpath(target, registration)
            pending = registration / "gitdir.lock"
            with worktree_lock_file(pending, os.fsencode(target) + b"\n"):
                if destination.exists() or destination.is_symlink():
                    raise Invalid(f"The worktree destination {destination} is occupied.")
                source.rename(destination)
                try:
                    self.check_directory(destination, checkout_fd)
                    self.check_registration(source, registration, lock)
                    pending.replace(backlink)
                except Exception:
                    destination.rename(source)
                    raise


def local_branches(repository, run_git=git):
    refs = run_git(repository, "for-each-ref", "--format=%(refname)", BRANCH_REF_PREFIX, preserve_output=True)
    return {ref.removeprefix(BRANCH_REF_PREFIX) for ref in refs.split("\n") if ref}


class Workspace:
    def __init__(self, state):
        self.state = Path(state).expanduser().resolve()

    def repository_path(self, path, run_git=git):
        repo = Path(run_git(Path(path).expanduser(), "rev-parse", "--show-toplevel")).resolve()
        if self.state.is_relative_to(repo):
            raise Invalid("Choose a state directory outside the managed checkout")
        if any(repo.is_relative_to(self.state / name) for name in ("worktrees", "scratch")):
            raise Invalid("Register the source checkout outside Zavod's managed worktrees and scratch space")
        return str(repo)

    def checkout(self, repository, run_git=git):
        if self.repository_path(repository, run_git) != repository:
            raise Invalid(f"The registered checkout has moved: {repository}")
        return Path(repository)

    def resolve_revision(self, checkout, revision, run_git):
        ref = revision or "refs/heads/main"
        try:
            return run_git(checkout, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        except Invalid as error:
            if revision is None:
                raise Invalid(f"The local main branch in {checkout} has no commit. "
                              "Create main with a commit, or set an existing revision in Edit draft.") from error
            raise Invalid(f"Could not resolve {revision!r} to a commit in {checkout}. "
                          "Check the branch, tag, or commit in Edit draft.") from error

    def task_branch(self, repository, title, requested, reserved, recovered, run_git):
        refs = set(run_git(repository, "for-each-ref", "--format=%(refname)", preserve_output=True).split("\n")) - {""}
        branches = {ref.removeprefix(BRANCH_REF_PREFIX) for ref in refs if ref.startswith(BRANCH_REF_PREFIX)}
        # An unborn worktree HEAD claims a branch even though the ref does not exist yet.
        worktrees = run_git(repository, "worktree", "list", "--porcelain", "-z",
                            absent_status=129, preserve_output=True)
        separator = "\0"
        if worktrees is None:
            # Git before 2.36 rejects -z with the usage exit status.
            worktrees = run_git(repository, "worktree", "list", "--porcelain", preserve_output=True)
            separator = "\n"
        worktree_prefix = "branch " + BRANCH_REF_PREFIX
        checked_out = {field.removeprefix(worktree_prefix)
                       for field in worktrees.split(separator) if field.startswith(worktree_prefix)}
        # Older Git looks up the short name before attaching a worktree. Loose
        # refs can match case-equivalent spellings on case-insensitive filesystems.
        ambiguous = {branch_key(ref) for ref in refs}
        ambiguous.update(branch_key(ref.removeprefix("refs/")) for ref in refs)
        ambiguous.update(branch_key(ref.removeprefix("refs/tags/"))
                         for ref in refs if ref.startswith("refs/tags/"))
        occupied = (branches - {recovered}) | checked_out | reserved

        def taken(name):
            parts = name.split("/")
            return any(branch_paths_conflict(parts, other.split("/")) for other in occupied)

        if requested:
            run_git(repository, "check-ref-format", "--branch", requested)
            if branch_key(requested) in ambiguous:
                raise Invalid(f"Branch name {requested!r} is ambiguous with an existing Git ref. Choose another name.")
            if taken(requested):
                raise Invalid(f"Branch name {requested!r} overlaps an existing Git branch or task. Choose another name.")
            return requested
        if recovered and branch_key(recovered) not in ambiguous and not taken(recovered):
            return recovered
        return generated_task_branch(repository, title, branches | checked_out | reserved, ambiguous=ambiguous)

    def owns_task_branch(self, repository, branch, revision, marker, run_git):
        ref = BRANCH_REF_PREFIX + branch
        refs = run_git(repository, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref,
                       preserve_output=True)
        if f"{ref}\0{revision}\0" not in refs.split("\n"):
            return False
        entry = run_git(repository, "reflog", "show", "-1", "--no-show-signature", "--format=%H%x00%gs",
                        ref, "--", preserve_output=True)
        return entry == f"{revision}\0{marker}\n"

    def create_task_branch(self, repository, branch, revision, marker, run_git):
        # The zero old OID prevents replacing a competing ref. The reflog records
        # ownership even if the server stops before it commits the queued turn.
        run_git(repository, "update-ref", "--no-deref", "--create-reflog", "-m", marker,
                BRANCH_REF_PREFIX + branch, revision, "0" * len(revision))

    def task_worktree(self, task):
        return self.state / "worktrees" / str(task["id"])

    def worktree_record(self, task):
        return self.state / "worktree-owners" / str(task["id"])

    def reserve_worktree(self, task):
        # Only a missing record permits legacy adoption. Keep a previous
        # owner's identity until a recreated checkout is verified.
        record = self.worktree_record(task)
        record.parent.mkdir(exist_ok=True)
        record.touch()

    def read_worktree_owner(self, task, *, allow_pending=False, head=None, required_revision=None):
        try:
            record = self.worktree_record(task).read_bytes()
        except FileNotFoundError:
            return None
        if not record:
            if allow_pending:
                return None
            repo = shlex.quote(task["repository"])
            path = shlex.quote(str(self.task_worktree(task)))
            restore = ""
            if head and required_revision and head != required_revision:
                command = shlex.join(["git", "-C", task["repository"], "update-ref", "--no-deref",
                                      BRANCH_REF_PREFIX + task["branch"], required_revision, head])
                restore = (
                    f"This turn requires the task branch at the assigned revision {required_revision}. "
                    f"Verify that the backup contains {head} and no worktree uses the branch. "
                    "Only then run this command to restore the branch. "
                    "If it fails, stop and inspect the branch again.\n"
                    f"{command}\n"
                )
            raise Invalid(
                f"Zavod could not verify ownership of {path} on task branch {task['branch']!r}. "
                "The ownership record is empty. Worktree creation may have been interrupted. "
                "Inspect the lock, commits and edits on the server.\n"
                f"git -C {repo} worktree list --porcelain\n"
                f"git -C {path} log --oneline\n"
                f"git -C {path} status --ignored\n"
                "Back up commits on a separate branch and copy local edits, untracked and ignored files to safety. "
                "If locked, use git worktree unlock only after confirming the 'Zavod creating worktree' lock is stale. "
                "From the source repository, use git worktree move to save the checkout elsewhere. "
                "Run git switch --detach in the moved checkout to release the branch. "
                f"{restore}Retry the turn. Do not delete the task branch."
            )
        try:
            fields = json.loads(record)
            owner = WorktreeOwner(**fields)
            if (not isinstance(owner.registration, str) or not isinstance(owner.token, str)
                    or type(owner.device) is not int or type(owner.inode) is not int):
                raise ValueError
            if "volume_uuid" in fields or "created_ns" in fields:
                if (not isinstance(owner.volume_uuid, str) or not re.fullmatch("[0-9a-f]{32}", owner.volume_uuid)
                        or owner.volume_uuid == "0" * 32 or type(owner.created_ns) is not int or owner.created_ns <= 0):
                    raise ValueError
            return owner
        except (TypeError, ValueError) as error:
            raise ownership_error(self.task_worktree(task), "Invalid Zavod worktree ownership record.") from error

    def publish_worktree_owner(self, task, owner, path, registration, checkout_fd, registration_fd, lock,
                               *, previous=None):
        record = self.worktree_record(task)
        record.parent.mkdir(exist_ok=True)
        temporary = record.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({key: value for key, value in asdict(owner).items() if value is not None}))
            owner.check_directory(path, checkout_fd)
            owner.check_registration(path, registration, lock)
            if not os.path.samestat(os.fstat(registration_fd), registration.lstat()):
                raise ownership_error(path, "The Git registration was replaced.")
            if previous is not None and self.read_worktree_owner(task) != previous:
                raise ownership_error(path, "The ownership record changed during upgrade.")
            temporary.replace(record)
        finally:
            temporary.unlink(missing_ok=True)

    def record_worktree(self, task, path, registration, checkout_fd, registration_fd, *, creation_lock=None):
        info = os.fstat(checkout_fd)
        owner = WorktreeOwner(str(registration), info.st_dev, info.st_ino, uuid4().hex)

        def check_identity():
            owner.check_directory(path, checkout_fd)
            if (not os.path.samestat(os.fstat(registration_fd), registration.lstat())
                    or registered_worktree(registration) != path):
                raise Invalid(f"The original Git registration at {path} was replaced.")

        check_identity()
        lock_context = (nullcontext(creation_lock) if creation_lock is not None else
                        worktree_lock_file(registration / "locked", b"Zavod recording worktree ownership\n"))
        with lock_context as lock:
            check_identity()
            if not os.path.samestat((registration / "locked").lstat(), os.fstat(lock.fileno())):
                raise Invalid(f"The worktree lock at {path} was replaced.")
            owner = owner.with_directory_identity(checkout_fd)
            # Never follow a reused registration name when publishing the token.
            marker_fd = os.open("zavod-owner", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=registration_fd)
            with os.fdopen(marker_fd, "w") as marker:
                marker.write(owner.token)
            self.publish_worktree_owner(task, owner, path, registration, checkout_fd, registration_fd, lock)
        return owner

    def has_legacy_checkpoint(self, task, path, registration, run_git):
        # Before ownership records, checkpoint() left matching entries in
        # the private HEAD and shared branch reflogs. A new checkout at the
        # approved commit only has a checkout/reset entry in its HEAD log.
        log = ("--git-dir", str(registration), "reflog", "show", "--no-show-signature", "--format=%H%x00%gs")
        head = run_git(path, *log, "HEAD", "--", preserve_output=True).splitlines()
        branch = run_git(path, *log, "-1", BRANCH_REF_PREFIX + task["branch"], "--", preserve_output=True)
        checkpoint = f"{task['revision']}\0commit: Task {task['id']}: {task['title']}"
        return (bool(head) and head[0] == checkpoint and branch == checkpoint + "\n"
                and head[-1].partition("\0")[0] == task["base"])

    def confirm_legacy_worktree(self, task, path, registration, checkout_fd, registration_fd, head, run_git):
        # Bind the operator's confirmation to this checkout and its current HEAD.
        common = Path(run_git(task["repository"], "rev-parse", "--path-format=absolute", "--git-common-dir"))
        if (registration.parent != common / "worktrees" or registered_worktree(registration) != path
                or (path / ".git").is_symlink() or (registration / "zavod-owner").exists()):
            raise Invalid(f"Cannot confirm the legacy worktree at {path}.")
        checkout = os.fstat(checkout_fd)
        admin = os.fstat(registration_fd)
        link = os.lstat(".git", dir_fd=checkout_fd)
        reason = (f"Zavod adopt task {task['id']} {head} {checkout.st_dev}-{checkout.st_ino}-"
                  f"{admin.st_dev}-{admin.st_ino}-{link.st_ctime_ns}")
        command = shlex.join(["git", "-C", task["repository"], "worktree", "lock", "--reason", reason, str(path)])
        message = (f"Inspect {path} and its edits. Only if this is task #{task['id']}'s original checkout, "
                   "confirm Zavod may manage it and remove it after merge. Run this on the server, then retry the turn:\n"
                   f"{command}")
        with worktree_ownership_lock(registration, reason, missing_message=message) as lock:
            if (Path(run_git(path, "rev-parse", "--absolute-git-dir")) != registration
                    or run_git(path, "symbolic-ref", "HEAD") != BRANCH_REF_PREFIX + task["branch"]
                    or run_git(path, "rev-parse", "HEAD") != head):
                raise Invalid("The worktree changed during confirmation.")
            return self.record_worktree(task, path, registration, checkout_fd, registration_fd, creation_lock=lock)

    def worktree_owner(self, task, path, run_git, *, turn_head=None):
        registration = Path(run_git(path, "rev-parse", "--absolute-git-dir"))
        owner = self.read_worktree_owner(task)
        if owner is None:
            with pinned_directory(path) as checkout_fd, pinned_directory(registration) as registration_fd:
                # Resolution can change the stored base, and an interrupted
                # checkpoint can leave HEAD ahead of the stored revision.
                active_turn = turn_head is not None and task["state"] == "active"
                before_first_checkpoint = active_turn and task["revision"] == task["base"]
                if not before_first_checkpoint and self.has_legacy_checkpoint(task, path, registration, run_git):
                    owner = self.record_worktree(task, path, registration, checkout_fd, registration_fd)
                elif active_turn:
                    owner = self.confirm_legacy_worktree(task, path, registration, checkout_fd, registration_fd,
                                                         turn_head, run_git)
                else:
                    raise Invalid(f"Cannot verify the original Zavod worktree registration at {path}.")
        elif owner.volume_uuid is None:
            owner = self.upgrade_worktree_owner(task, owner, path, registration, run_git)
        owner.check_checkout(path, registration)
        return owner

    def upgrade_worktree_owner(self, task, owner, path, registration, run_git):
        with pinned_directory(path) as checkout_fd, pinned_directory(registration) as registration_fd:
            # A newly observed UUID cannot prove a legacy device mismatch.
            owner.check_checkout(path, registration, checkout_fd=checkout_fd)
            upgraded = owner.with_directory_identity(checkout_fd)
            if upgraded.volume_uuid is None:
                return owner
            with worktree_lock_file(registration / "locked", b"Zavod upgrading worktree ownership\n") as lock:
                if Path(run_git(path, "rev-parse", "--absolute-git-dir")) != registration:
                    raise ownership_error(path, "The Git registration changed during upgrade.")
                owner.check_checkout(path, registration, lock, checkout_fd=checkout_fd)
                self.publish_worktree_owner(task, upgraded, path, registration, checkout_fd, registration_fd,
                                            lock, previous=owner)
            return upgraded

    def check_worktree_absent(self, task, repo, path, run_git):
        # A failed move back can leave the directory, and a failed final
        # deregistration can leave just the backlink to the isolated path.
        def isolated(candidate):
            return candidate.parent == path.parent and re.fullmatch(rf"\.{task['id']}-[0-9a-f]{{32}}", candidate.name)

        owner = self.read_worktree_owner(task, allow_pending=True)
        if owner and owner.retired_registration().exists():
            raise Invalid(f"Worktree metadata remains at {owner.retired_registration()}. Inspect it before retrying.")
        common = Path(run_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        registrations = common / "worktrees"
        if registrations.exists():
            for registration in registrations.iterdir():
                if not registration.is_dir():
                    continue
                candidate = registered_worktree(registration)
                if candidate == path or isolated(candidate) or (owner and owner.matches(registration)):
                    if (registration / "locked").exists():
                        raise Invalid(f"The worktree registered at {candidate} is locked.")
                    raise Invalid(f"Git still has a worktree registration for {candidate}. Inspect it before retrying.")
        if path.parent.exists():
            for candidate in path.parent.iterdir():
                if isolated(candidate):
                    raise Invalid(f"An isolated checkout remains at {candidate}. Inspect it before retrying cleanup.")

    def prepare(self, task, job, run_git):
        path = self.task_worktree(task)
        path.parent.mkdir(exist_ok=True)
        branch = task["branch"]
        repo = Path(task["repository"])
        creating = not path.exists()
        if creating:
            self.reserve_worktree(task)
            existing = run_git(repo, "branch", "--list", branch)
            # Git must lock the new registration before returning. A replacement
            # can reuse both the checkout path and registration name before we pin them.
            reason = f"Zavod creating worktree {uuid4().hex}"
            target = (str(path), branch) if existing else ("-b", branch, str(path), task["base"])
            run_git(repo, "worktree", "add", "--lock", "--reason", reason, *target)
            registration = Path(run_git(path, "rev-parse", "--absolute-git-dir"))
            with (pinned_directory(path) as checkout_fd, pinned_directory(registration) as registration_fd,
                  worktree_ownership_lock(registration, reason) as lock):
                self.validate_worktree(repo, path, run_git)
                self.record_worktree(task, path, registration, checkout_fd, registration_fd, creation_lock=lock)
        else:
            self.validate_worktree(repo, path, run_git)
        self.check(path, task, job, run_git)
        if job["merge_target"]:
            self.prepare_merge(path, job["merge_target"], run_git)
        return path

    def validate_worktree(self, repo, path, run_git):
        if Path(run_git(path, "rev-parse", "--show-toplevel")).resolve() != path:
            raise Invalid("Unexpected task worktree location")
        source_git = repo / run_git(repo, "rev-parse", "--git-common-dir")
        worktree_git = path / run_git(path, "rev-parse", "--git-common-dir")
        if source_git.resolve() != worktree_git.resolve():
            raise Invalid("The task worktree belongs to another repository")

    def prepare_merge(self, path, target, run_git):
        git_dir = Path(run_git(path, "rev-parse", "--absolute-git-dir"))
        journal = git_dir / "zavod-merge-setup"
        head = run_git(path, "rev-parse", "HEAD")
        pending = run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1)
        if pending and pending != target:
            raise Invalid("The task worktree already has a different merge in progress")
        if any((git_dir / name).exists() for name in
               ("CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply", "rebase-merge")):
            raise Invalid("Finish the Git operation in the task worktree before resolving conflicts")
        if journal.exists():
            saved = json.loads(journal.read_text())
            if (saved["head"], saved["target"]) != (head, target):
                raise Invalid("Interrupted merge setup belongs to a different task revision or target")
            self.restore_before_merge(path, git_dir, head, set(saved["untracked"]), run_git)
            journal.unlink()
        elif pending:
            return  # Keep the author's partial resolution across retries and input requests.
        if run_git(path, "merge-base", "--is-ancestor", target, head, absent_status=1) is not None:
            return  # The merge was committed before this turn was interrupted.
        if any((git_dir / name).exists() for name in MERGE_SETUP_LOCKS):
            raise Invalid("Finish the Git operation in the task worktree before resolving conflicts")
        if run_git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                   "--ignore-submodules=none"):
            raise Invalid("Commit or stash existing edits in the task worktree before resolving conflicts")
        # Git can write files before recording MERGE_HEAD. Only setup in this clean private
        # worktree can be rolled back, and the record is removed before invoking the author.
        untracked = untracked_paths(path, run_git)
        if untracked:
            check_merge_overwrites(path, head, target, untracked, run_git)
        temporary = journal.with_suffix(".tmp")
        temporary.write_text(json.dumps({"head": head, "target": target, "untracked": sorted(untracked)}))
        temporary.replace(journal)
        try:
            run_git(path, "-c", "submodule.recurse=false", "merge", "--no-commit", "--no-ff", "--no-autostash",
                    "--no-overwrite-ignore", "--no-squash", "--no-rerere-autoupdate",
                    "--allow-unrelated-histories", "--", target, absent_status=1)
            if run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1) != target:
                raise Invalid("Git could not start the requested merge in the task worktree")
        except Invalid:
            # A stopped turn cannot run the recovery Git commands and keeps the journal for retry.
            self.restore_before_merge(path, git_dir, head, untracked, run_git)
            journal.unlink()
            raise
        journal.unlink()

    def restore_before_merge(self, path, git_dir, head, untracked, run_git):
        # The turn lock outlives the stopped Git process. A forced stop can leave Git's lock files.
        for name in MERGE_SETUP_LOCKS:
            (git_dir / name).unlink(missing_ok=True)
        run_git(path, "merge", "--quit")
        run_git(path, "read-tree", "--reset", "-u", "--no-recurse-submodules", head)
        # If Git stopped before writing the index, incoming files can still be untracked.
        for name in untracked_paths(path, run_git) - untracked:
            if not name.endswith("/"):  # Git reports embedded repositories as directories.
                (path / name).unlink(missing_ok=True)

    def check(self, path, task, job, run_git):
        if run_git(path, "symbolic-ref", "HEAD") != BRANCH_REF_PREFIX + task["branch"]:
            raise Invalid("The task worktree is on a different branch")
        head = run_git(path, "rev-parse", "HEAD")
        managed = path == self.task_worktree(task)
        if job["stage"] == "implement":
            # A stopped author may already have made a commit in its private branch.
            run_git(path, "merge-base", "--is-ancestor", job["revision"], head)
        else:
            if managed:
                # Report interrupted creation before local edits mask it. Legacy adoption
                # must still wait until the revision and cleanliness checks pass.
                self.read_worktree_owner(task, head=head, required_revision=job["revision"])
            if head != job["revision"] or run_git(path, "status", "--porcelain"):
                raise Invalid("Review requires the clean worktree at the assigned revision")
        # Verify legacy evidence before a new checkpoint can manufacture it,
        # and recheck the managed checkout when the author returns.
        if managed:
            self.worktree_owner(task, path, run_git, turn_head=head)
        return head

    def checkpoint(self, path, task, job, run_git, *, resolved_conflicts=()):
        head = self.check(path, task, job, run_git)
        target = job["merge_target"]
        pending = None
        if target:
            pending = run_git(path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", absent_status=1)
            if pending and pending != target:
                raise Invalid("The merge in progress targets a different commit")
            if pending:
                self.check_merge_resolution(path, head, target, run_git, resolved_conflicts)
            elif run_git(path, "merge-base", "--is-ancestor", target, head, absent_status=1) is None:
                raise Invalid("Merge the requested target before submitting conflict resolution")
        run_git(path, "add", "--all")
        if pending or run_git(path, "diff", "--cached", "--name-only"):
            run_git(path, "commit", "-m", f"Task {task['id']}: {task['title']}")
            head = run_git(path, "rev-parse", "HEAD")
        if run_git(path, "status", "--porcelain"):
            raise Invalid("The task worktree still contains uncommitted changes")
        return head

    def check_merge_resolution(self, path, head, target, run_git, resolved_conflicts):
        unmerged = conflict_paths(path, "--unmerged", run_git)
        conflicted = sorted(unmerged | conflict_paths(path, "--resolve-undo", run_git))
        # A bare separator is also valid text. Compare labeled markers from merge and
        # checkout -m against both parents so examples already on either side can be kept.
        marker = re.compile(
            r"^([+-])("
            rf"(?:<+ HEAD|>+ {target}|\|+ (?:[0-9a-f]{{4,64}}|empty tree|merged common ancestors))"
            r"(?::[^\r\n]*)?|<+ ours|\|+ base|>+ theirs)\r?$", re.MULTILINE
        )
        for name in conflicted:
            added = added_markers(path, head, name, marker, run_git)
            if added and added & added_markers(path, target, name, marker, run_git):
                raise Invalid(f"Remove leftover conflict markers from {name!r} before submitting")
        # Git can leave a provisional version in the worktree without adding any markers.
        missing = unmerged.difference(resolved_conflicts)
        if missing:
            paths = ", ".join(repr(name) for name in sorted(missing))
            raise Invalid(f"Record an explicit resolution in resolved_conflicts for each unmerged path: {paths}")


def conflict_paths(path, option, run_git):
    entries = run_git(path, "ls-files", option, "-z", preserve_output=True)
    return {entry.split("\t", 1)[1] for entry in entries.split("\0") if entry}


def untracked_paths(path, run_git):
    # Include ignored paths so recovery can tell pre-existing files from merge output.
    return set(run_git(path, "ls-files", "--others", "-z", preserve_output=True).split("\0")) - {""}


def parent_paths(names):
    return {parent.as_posix() for name in names for parent in PurePosixPath(name).parents} - {"."}


def check_merge_overwrites(path, head, target, untracked, run_git):
    # Git's ort strategy can overwrite ignored files even with --no-overwrite-ignore.
    preview = run_git(path, "merge-tree", "--write-tree", "--no-messages", "--allow-unrelated-histories",
                      head, target, ok_status=(0, 1))
    tree = preview.split("\n", 1)[0]
    check_tree_overwrites(path, head, tree, untracked, run_git)


def check_tree_overwrites(path, head, tree, untracked, run_git):
    paths = run_git(path, "diff", "--name-only", "--diff-filter=A", "--no-renames", "--ignore-submodules=none",
                    "-z", head, tree, "--", preserve_output=True)
    added = set(paths.split("\0")) - {""}
    existing = {name.rstrip("/") for name in untracked}
    if run_git(path, "config", "--type=bool", "--get", "core.ignoreCase", absent_status=1) == "true":
        added = {name.casefold() for name in added}
        existing = {name.casefold() for name in existing}
    collisions = (existing & (added | parent_paths(added))) | (added & parent_paths(existing))
    if collisions:
        names = ", ".join(repr(name) for name in sorted(collisions))
        raise Invalid(f"Move or stash local files in the way of the requested merge: {names}")


def added_markers(path, revision, name, marker, run_git):
    # The merge driver can write text markers even when attributes disable text diffs.
    diff = run_git(path, "--no-optional-locks", "--literal-pathspecs", "diff",
                   "--text", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--unified=0",
                   "--output-indicator-new=+", "--output-indicator-old=-", revision, "--", name,
                   preserve_output=True)
    counts = Counter()
    for sign, line in marker.findall(diff):
        counts[line] += 1 if sign == "+" else -1
    return +counts
