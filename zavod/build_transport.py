"""Fixed SSH operations for pinned builds. Only the Git object protocol carries source."""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import stat
import subprocess
import sys
from time import monotonic

from . import repositories, ssh_hosts
from .protocol import Invalid


# A self-update can replace both files between operations of the same attempt.
HELPER = Path(__file__).with_name("build_remote.py").read_text(encoding="utf-8")
RECIPE = (Path(__file__).parents[1] / "scripts/build-ydbd.sh").read_text(encoding="utf-8")


class CommandFailed(OSError):
    def __init__(self, status, diagnostic):
        super().__init__(diagnostic or f"Exit {status}")
        self.status = status


def command(attempt, operation, **options):
    host = attempt["host"]
    config = {key: host[key] for key in ("machine", "workspace", "pool", "capacity", "min_bytes", "slot", "claim")}
    config.update(instance=attempt["instance"], token=host.get("remote_token", attempt["token"]),
                  legacy="remote_token" not in host, revision=attempt["revision"],
                  repository=hashlib.sha256(attempt["repository"].encode()).hexdigest(), **options)
    source = ssh_hosts.REMOTE_MACHINE + HELPER
    remote = shlex.join(("exec", "python3", "-I", "-c", f"exec({source!r})", operation, json.dumps(config)))
    return [*ssh_hosts.ssh_transport(host, log_level="ERROR"), remote]


def environment():
    return {key: os.environ[key] for key in ("HOME", "PATH", "USER", "SSH_AUTH_SOCK") if key in os.environ}


def run(control, args, timeout, *, env=None, kind="probe", pass_fds=()):
    with (
        control.command(kind, args, pass_fds=pass_fds) as (guard, fds, writer),
        subprocess.Popen(guard, pass_fds=fds, start_new_session=True, env=env or environment(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
    ):
        try:
            output, error = ssh_hosts.read_streams(process, timeout, 128 * 1024, operation="Builder")
        finally:
            if process.returncode is None:
                writer.close()
    control.check()
    if process.returncode:
        raise CommandFailed(process.returncode, error[-4096:])
    return output


def remote(control, attempt, operation):
    options = {"recipe": RECIPE} if operation == "compile" else {}
    output = run(control, command(attempt, operation, **options), 21700 if options else 60)
    try:
        answer = json.loads(output)
        if (isinstance(answer, dict) and isinstance(answer.get("status"), str)
                and isinstance(answer.get("log", ""), str)):
            return answer
    except ValueError:
        pass
    raise OSError("Invalid response from Builder SSH helper")


def source_checkout(control, attempt):
    revision = attempt["revision"]
    repo = attempt["repository"]
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", repo]
    env = dict(environment(), GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="ssh",
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    checkout = run(control, [*git, "rev-parse", "--show-toplevel", "--show-object-format"], 30, env=env)
    top, _, object_format = checkout.rpartition("\n")
    if str(Path(top).resolve()) != repo:
        raise Invalid("The registered checkout has moved")
    if {"sha1": 40, "sha256": 64}.get(object_format) != len(revision):
        raise Invalid(f"Pinned commit {revision} does not match the checkout's {object_format} object format")
    return git, env


def validate_source(control, attempt):
    revision = attempt["revision"]
    git, env = source_checkout(control, attempt)
    try:
        commit = run(control, [*git, "rev-parse", "--verify", "--quiet", revision + "^{commit}"], 30, env=env)
    except CommandFailed as error:
        if error.status != 1:
            raise
        raise Invalid(f"Unavailable pinned commit {revision}") from None
    if commit != revision:
        raise Invalid("Expected a pinned Git commit")
    return git, env


def recover_pin_lock(common, ref):
    # Only the exact private ref is ours.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    directory = os.open(common, flags)
    try:
        for component in Path(ref).parts[:-1]:
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        name = Path(ref).name + ".lock"
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise Invalid("Unexpected Builder source lock")
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass
    finally:
        os.close(directory)


def owns_lock(lock, stage):
    # The hard link proves ownership even if the server died immediately
    # after acquiring the shared lock. Never follow or remove another lock.
    try:
        owner = (stage / "HEAD").lstat()
        return stat.S_ISREG(owner.st_mode) and os.path.samestat(owner, lock.lstat())
    except FileNotFoundError:
        return False


def has_private_stage(stage):
    try:
        info = stage.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Invalid("Unexpected Builder source staging directory")
    return True


def clear_pin_deletion(common, stage):
    if not has_private_stage(stage):
        return
    if owns_lock(common / "packed-refs.lock", stage):
        (common / "packed-refs.lock").unlink()
    for name in ("packed-refs.new", "packed-refs.lock", "packed-refs", "refs", "logs", "objects", "config", "HEAD"):
        (stage / name).unlink(missing_ok=True)
    stage.rmdir()


def delete_file_pin(control, checkout, common, stage, ref, revision, descriptor):
    # Even a loose deletion takes packed-refs.lock. Let Git do the CAS,
    # reflog cleanup and packed rewrite, but give its anonymous lockfiles a
    # private home. The real packed file stays locked from snapshot to rename.
    git, env = checkout
    stage.mkdir(mode=0o700)
    try:
        (stage / "HEAD").write_text(revision + "\n")
        for name in ("objects", "refs", "logs"):
            (stage / name).symlink_to(common / name)
        if len(revision) == 64:
            (stage / "config").write_text("[core]\nrepositoryformatversion = 1\n[extensions]\nobjectformat = sha256\n")
        os.link(stage / "HEAD", common / "packed-refs.lock")
        recover_pin_lock(common, ref)
        packed = common / "packed-refs"
        snapshot = stage / "packed-refs"
        try:
            original = packed.lstat()
        except FileNotFoundError:
            original = None
        if original:
            if not stat.S_ISREG(original.st_mode):
                raise Invalid("Unexpected packed-refs file")
            os.link(packed, snapshot, follow_symlinks=False)
        run(control, [*git, *repositories.PRIVATE_REF_UPDATE, "--no-deref", "-d", ref, revision], 30,
            env=dict(env, GIT_DIR=str(stage)), kind="git", pass_fds=(descriptor,))
        if original and not os.path.samestat(original, snapshot.lstat()):
            if not owns_lock(common / "packed-refs.lock", stage) or not os.path.samestat(original, packed.lstat()):
                raise Invalid("Packed refs changed during Builder source cleanup")
            snapshot.chmod(stat.S_IMODE(original.st_mode))
            snapshot.replace(packed)
    finally:
        clear_pin_deletion(common, stage)


def table_names(directory):
    manifest = directory / "tables.list"
    if not stat.S_ISREG(manifest.lstat().st_mode):
        raise Invalid("Unexpected reftable manifest")
    names = manifest.read_bytes().splitlines()
    if any(not re.fullmatch(rb"[A-Za-z0-9_-]+\.(ref|log)", name) for name in names):
        raise Invalid("Unexpected reftable name")
    return {name.decode("ascii") for name in names}


def clear_table_update(tables, stage):
    if not has_private_stage(stage):
        return
    lock = tables / "tables.list.lock"
    owned = owns_lock(lock, stage)
    live = table_names(tables) if owned else set()
    # Git may compact the private stack. Before publication discard only
    # unpublished links, afterwards only the inputs superseded by compaction.
    for directory in (stage / "before", stage / "reftable"):
        if not os.path.lexists(directory):
            continue
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise Invalid("Unexpected reftable staging directory")
        for path in directory.iterdir():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise Invalid("Unexpected staged reftable")
            if owned and path.suffix in (".ref", ".log") and path.name not in live and owns_lock(lock, stage):
                target = tables / path.name
                if os.path.lexists(target) and os.path.samestat(info, target.lstat()):
                    target.unlink()
            path.unlink()
        directory.rmdir()
    if owns_lock(lock, stage):
        lock.unlink()
    for name in ("objects", "config", "HEAD"):
        (stage / name).unlink(missing_ok=True)
    if (stage / "refs").exists():
        (stage / "refs").rmdir()
    stage.rmdir()


def update_table_pin(control, checkout, common, stage, args, descriptor, revision):
    # Git's reftable update protocol locks tables.list and publishes a new
    # manifest over immutable tables. Keep Git's own locks in a private stack
    # so even SIGKILL leaves proof of ownership of the shared lock.
    git, env = checkout
    tables = common / "reftable"
    lock = tables / "tables.list.lock"
    manifest = tables / "tables.list"
    before = stage / "before"
    snapshot = stage / "reftable"
    stage.mkdir(mode=0o700)
    try:
        (stage / "HEAD").write_text("ref: refs/heads/.invalid\n")
        (stage / "objects").symlink_to(common / "objects")
        (stage / "refs").mkdir()
        config = "[core]\nrepositoryformatversion = 1\n[extensions]\nrefstorage = reftable\n"
        if len(revision) == 64:
            config += "objectformat = sha256\n"
        (stage / "config").write_text(config)
        before.mkdir()
        snapshot.mkdir()
        os.link(stage / "HEAD", lock)
        original = manifest.lstat()

        def check_snapshot():
            if not owns_lock(lock, stage) or not os.path.samestat(original, manifest.lstat()):
                raise Invalid("Reftable changed during Builder source update")

        names = table_names(tables)
        os.link(manifest, snapshot / "tables.list")
        for name in names:
            # A compactor can hold individual table locks while temporarily
            # releasing tables.list.lock. Let it finish before taking a copy.
            if os.path.lexists(tables / (name + ".lock")):
                raise OSError("Git reftable compaction in progress")
            if not stat.S_ISREG((tables / name).lstat().st_mode):
                raise Invalid("Unexpected Git reftable")
            os.link(tables / name, before / name)
            os.link(tables / name, snapshot / name)
        run(control, [*git, *repositories.PRIVATE_REF_UPDATE, "--no-deref", *args], 30,
            env=dict(env, GIT_DIR=str(stage)), kind="git", pass_fds=(descriptor,))
        check_snapshot()
        for name in table_names(snapshot) - names:
            (snapshot / name).chmod(stat.S_IMODE(original.st_mode))
            os.link(snapshot / name, tables / name)
        (snapshot / "tables.list").chmod(stat.S_IMODE(original.st_mode))
        check_snapshot()
        (snapshot / "tables.list").replace(manifest)
    finally:
        clear_table_update(tables, stage)


def recover_pin_staging(checkout, instance, run_git):
    # A suspended request can retain its pin indefinitely without another
    # update. Release abandoned shared locks without changing any live ref.
    publication = repositories.publication_directory(checkout, run_git)
    if not publication.is_absolute() or publication.is_symlink() or not re.fullmatch("[0-9a-f]{12}", instance):
        raise Invalid("Unexpected Builder source lock directory")
    deletion = publication / f"unpin-{instance}"
    update = publication / f"reftable-{instance}"
    if not (os.path.lexists(deletion) or os.path.lexists(update)):
        return
    with repositories.publication_lock(publication, None, name=f"builder-{instance}.lock"):
        clear_pin_deletion(publication.parent, deletion)
        if has_private_stage(update):
            tables = publication.parent / "reftable"
            if not stat.S_ISDIR(tables.lstat().st_mode):
                raise Invalid("Unexpected Git reftable directory")
            clear_table_update(tables, update)


def update_pin(control, attempt, checkout, *, release):
    git, env = checkout
    ref = f"refs/zavod/builds/{attempt['instance']}/{attempt['token']}"
    if not re.fullmatch(r"refs/zavod/builds/[0-9a-f]{12}/[0-9a-f]{32}", ref):
        raise Invalid("Invalid Builder source ref")
    layout = run(control, [*git, "rev-parse", "--show-ref-format", "--path-format=absolute", "--git-common-dir"],
                 30, env=env)
    backend, _, directory = layout.partition("\n")
    common = Path(directory)
    publication = common / "zavod-publication"
    if not common.is_absolute() or publication.is_symlink():
        raise Invalid("Unexpected Builder source lock directory")
    # The guard inherits this lock until it has reaped Git, even on server
    # death. Serialize recovery with both pin creation and retirement.
    with repositories.publication_lock(publication, control.check,
                                       name=f"builder-{attempt['instance']}.lock") as descriptor:
        # Git before reftable support echoes the unknown option verbatim.
        if backend in ("files", "--show-ref-format"):
            # A new attempt can arrive before the interrupted one is due
            # for retirement again. Both hold the same instance lock.
            stage = publication / f"unpin-{attempt['instance']}"
            clear_pin_deletion(common, stage)
        elif backend == "reftable":
            if not stat.S_ISDIR((common / "reftable").lstat().st_mode):
                raise Invalid("Unexpected Git reftable directory")
            stage = publication / f"reftable-{attempt['instance']}"
            clear_table_update(common / "reftable", stage)
        else:
            raise Invalid("Unsupported Git reference format")
        change_pin(control, checkout, common, ref, attempt, release, descriptor, stage, backend)


def change_pin(control, checkout, common, ref, attempt, release, descriptor, stage, backend):
    git, env = checkout
    revision = attempt["revision"]
    current = run(control, [*git, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref], 30, env=env)
    if current and current != f"{ref} {revision}":
        if release:
            return  # The ref was replaced. It no longer belongs to this attempt.
        raise Invalid("Builder source ref changed")
    if backend != "reftable":
        if release and current:
            return delete_file_pin(control, checkout, common, stage, ref, revision, descriptor)
        recover_pin_lock(common, ref)
    if release:
        if not current:
            return
        args = ["-d", ref, revision]
    else:
        if current:
            return
        args = [ref, revision, "0" * len(revision)]
    if backend == "reftable":
        return update_table_pin(control, checkout, common, stage, args, descriptor, revision)
    # Compare and swap in both directions. Use the Git guard so cancellation
    # gives update-ref a chance to roll back its lockfile.
    run(control, [*git, *repositories.PRIVATE_REF_UPDATE, "--no-deref", *args], 30, env=env,
        kind="git", pass_fds=(descriptor,))


def push(control, attempt):
    # Preparation can take time. Recheck the checkout at the point of transfer.
    git, env = validate_source(control, attempt)
    # Ignore Git's generated host and shell command entirely. The only possible
    # receiver is the checked helper on this attempt's saved SSH connection.
    receiver = command(attempt, "receive")
    wrapper = f"import os,sys; os.execvp(sys.argv[1],sys.argv[1:{len(receiver) + 1}])"
    env.update(GIT_SSH_VARIANT="simple",
               GIT_SSH_COMMAND=shlex.join([sys.executable, "-I", "-c", wrapper, *receiver]))
    ref = "refs/zavod/" + attempt["host"].get("remote_token", attempt["token"])
    run(control, [*git, "send-pack", "builder:cache", attempt["revision"] + ":" + ref], 7200, env=env)


def fetch(control, attempt, stream, offset, size):
    args = command(attempt, "fetch", offset=offset)
    deadline = monotonic() + 3600
    with (
        control.command("probe", args, pass_fds=()) as (guard, fds, writer),
        subprocess.Popen(guard, pass_fds=fds, start_new_session=True, env=environment(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process,
        selectors.DefaultSelector() as selector,
    ):
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            diagnostics = bytearray()
            while selector.get_map():
                remaining = deadline - monotonic()
                if remaining <= 0 or not (events := selector.select(remaining)):
                    raise TimeoutError("Binary download timed out")
                for key, _ in events:
                    chunk = os.read(key.fd, 1024 * 1024)
                    if not chunk:
                        selector.unregister(key.fd)
                    elif key.fileobj is process.stderr:
                        diagnostics.extend(chunk)
                        del diagnostics[:-4096]
                    else:
                        offset += len(chunk)
                        if offset > size:
                            raise Invalid("Remote binary exceeds its declared size")
                        stream.write(chunk)
            control.check()
            if process.wait(timeout=max(0, deadline - monotonic())) or offset != size:
                raise OSError(diagnostics.decode(errors="replace") or "Incomplete ydbd transfer")
        finally:
            if process.returncode is None:
                writer.close()
