"""Packaged Linux helper sent with each SSH command. No installed Zavod dependency."""
from contextlib import contextmanager, suppress
import errno
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            f"Expected a private 0700 directory at {path}")


class LockBusy(Exception):
    pass


@contextmanager
def locked(path, *, wait=True, shared=False):
    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(descriptor, mode | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            if wait:
                raise
            raise LockBusy from error
        yield descriptor
    finally:
        os.close(descriptor)


def present(path):
    # Only ENOENT proves absence. A failed inspection must not release a
    # reservation, skip cleanup or authorize another compilation.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def owns_pool():
    try:
        private(pool)
        owner = pool / "owner"
        return stat.S_ISREG(owner.lstat().st_mode) and owner.read_text().strip() == instance
    except (FileNotFoundError, ValueError):
        return False


def lost_owner():
    # Interactive stale-lock cleanup can unlink owner while our unique slot
    # still prevents rmdir. An empty or foreign directory proves nothing.
    try:
        private(pool)
        return not present(pool / "owner") and stat.S_ISREG(member.lstat().st_mode)
    except (FileNotFoundError, ValueError):
        return False


def discard_staging():
    # Only this attempt uses this private sibling, including across SSH retries.
    if not present(staging):
        return
    private(staging)
    paths = list(staging.iterdir())
    for path in paths:
        require(path.name in ("owner", member.name) and stat.S_ISREG(path.lstat().st_mode),
                "Unexpected reservation contents")
    for path in paths:
        path.unlink()
    staging.rmdir()


def join_pool(descriptor):
    # Serialize Zavod slots with the workspace lock. Foreign owners, including
    # apparently stale interactive syncs, are never reclaimed here.
    discard_staging()
    if not owns_pool():
        if present(pool):
            return False
        processes = subprocess.check_output(["ps", "-u", str(os.geteuid()), "-o", "comm="], text=True)
        if set(processes.split()) & set("ya ymake ninja make clang clang++ gcc g++ cc1 cc1plus ld ld.lld".split()):
            return False
        # Publish owner and slot together. GNU mv -nT leaves the source in
        # place if an interactive mkdir wins, even before it writes its owner.
        # Keep the workspace lock in mv if the SSH helper is interrupted.
        staging.mkdir(mode=0o700)
        (staging / "owner").write_text(instance + "\n")
        (staging / member.name).touch()
        subprocess.run(["mv", "-nT", "--", staging, pool], check=True, pass_fds=(descriptor,))
        if present(staging):
            discard_staging()
            return False
        return True
    if not present(member) and sum(path.name.startswith("slot-") for path in pool.iterdir()) >= config["capacity"]:
        return False
    member.touch()
    pool.touch()
    return True


def leave_pool():
    discard_staging()
    if owns_pool() or lost_owner():
        if set(pool.iterdir()) <= {member, pool / "owner"}:
            # Withdraw the complete reservation before unlinking either file.
            pool.rename(staging)
            discard_staging()
        else:
            member.unlink(missing_ok=True)


def prepare_cache(descriptor):
    if not present(cache):
        # A failed init stays inside the attempt for normal cleanup. Keep the
        # workspace lock in Git if the helper dies while Git is still writing.
        temporary = Path(tempfile.mkdtemp(dir=work, prefix="git-init-"))
        try:
            subprocess.run(["git", "init", "-q", "--object-format=" + object_format, temporary],
                           env=environment, check=True, pass_fds=(descriptor,))
        except subprocess.CalledProcessError:
            # Git does not propagate errno. Check the workspace directly.
            space = os.statvfs(temporary)
            if not space.f_bavail or (space.f_files and not space.f_favail):
                raise OSError(errno.ENOSPC, "No space for Builder Git cache") from None
            raise
        private(temporary / ".git")
        temporary.rename(cache)
    private(cache)
    private(cache / ".git")


def discard_git_lock(git, name):
    # Only for known files-backend writers excluded by our inherited locks.
    # Never sweep the cache or follow a replaced refs directory.
    path = git
    try:
        for part in Path(name).parts[:-1]:
            path = path / part
            require(stat.S_ISDIR(path.lstat().st_mode), "Unsafe Git ref directory")
        path = git / name
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(), "Unexpected Git lock")
        path.unlink()
    except FileNotFoundError:
        pass


def discard_incoming(objects):
    # receive-pack quarantines incoming objects in the shared object store.
    # A killed receiver cannot run Git's exit cleanup. Other slots may still
    # be receiving, so defer cleanup until we can exclude every receiver.
    private(objects)
    with locked(objects, wait=False):
        discard_git_lock(objects.parent, "shallow.lock")
        for path in objects.parent.iterdir():
            if re.fullmatch(r"shallow_[A-Za-z0-9]{6}", path.name):
                discard_git_lock(objects.parent, path.name)
        for path in objects.iterdir():
            if re.fullmatch(r"(?:tmp_objdir-)?incoming-[A-Za-z0-9]{6}", path.name):
                private(path)
                require(shutil.rmtree.avoids_symlink_attacks, "Safe directory removal unavailable")
                shutil.rmtree(path)


def remove_ref(directory, descriptor):
    if not present(directory):
        return
    private(directory)
    git = directory / ".git"
    if not present(git):
        return
    private(git)
    if present(git / "objects"):
        discard_incoming(git / "objects")
    # Older helpers initialized in place. A partial init cannot contain
    # this attempt's ref and may not even be recognized as a Git repository.
    if directory == legacy_cache and not any(present(git / name)
                                             for name in ("refs/zavod", "packed-refs", "reftable")):
        return
    # The work lock excludes this token's receive-pack. Only deletions rewrite
    # packed refs in this private cache, serialized by the workspace lock.
    discard_git_lock(git, ref + ".lock")
    discard_git_lock(git, "packed-refs.lock")
    discard_git_lock(git, "packed-refs.new")
    # Do not ask Git to allocate deletion locks if setup exhausted the
    # workspace before the first ref could be written.
    if not any(present(git / name) for name in (ref, "packed-refs", "reftable")):
        return
    subprocess.run(["git", "--git-dir", git, "update-ref", "--no-deref", "-d", ref],
                   env=environment, check=True, pass_fds=(descriptor,))


def supervise(command, descriptor, *, receiver_lock=None):
    # Keep the attempt lock in the child too. A disconnected controller must
    # confirm this group has stopped before releasing a slot or deleting output.
    tail = bytearray()
    deadline = time.monotonic() + 6 * 3600
    receive = receiver_lock is not None
    inherited = (descriptor, receiver_lock) if receive else (descriptor,)
    with subprocess.Popen(command, env=environment, start_new_session=True, pass_fds=inherited,
                          stdin=None if receive else subprocess.DEVNULL,
                          stdout=None if receive else subprocess.PIPE,
                          stderr=None if receive else subprocess.STDOUT) as child:
        try:
            heartbeat = 0
            with selectors.DefaultSelector() as selector:
                if not receive:
                    selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    now = time.monotonic()
                    if now > deadline or present(work / "cancel"):
                        raise RuntimeError("Remote build cancelled or timed out")
                    if now >= heartbeat:
                        if not owns_pool() or not present(member):
                            raise RuntimeError("Lost interactive pool reservation")
                        pool.touch()
                        heartbeat = now + 30
                    if receive:
                        if child.poll() is not None:
                            break
                        time.sleep(0.25)
                    elif selector.select(1):
                        chunk = os.read(child.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        tail.extend(chunk)
                        del tail[:-8192]
                    elif child.poll() is not None:
                        break
                return child.wait(timeout=30), tail.decode(errors="replace")
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def stage_fence(fence):
    # Reserve the inode and data before claiming the pool. Cleanup can then
    # publish the exact claim by rename even if Git or YA exhausted the disk.
    temporary = fence.with_suffix(".tmp")
    claim = str(config["claim"])
    if present(temporary):
        require(stat.S_ISREG(temporary.lstat().st_mode), "Unsafe Builder fence")
        if temporary.read_text() == claim:
            return temporary
        temporary.unlink()
    with temporary.open("x") as stream:
        stream.write(claim)
        stream.flush()
        os.fsync(stream.fileno())
    return temporary


def discard_scratch():
    # The workspace and attempt locks exclude init and the recipe. A killed
    # recipe cannot run its EXIT trap, and Git needs free inodes to drop refs.
    require(shutil.rmtree.avoids_symlink_attacks, "Safe directory removal unavailable")
    for path in work.iterdir():
        if path.name.startswith(("git-init-", ".build-ydbd.")):
            private(path)
            shutil.rmtree(path)


def retire(fence):
    try:
        stage_fence(fence).replace(fence)
    except OSError as error:
        if error.errno != errno.ENOSPC or not present(work):
            raise
        # Older attempts may already have exhausted the last inode. Only
        # unpublished scratch directories can be dropped before fencing.
        private(work)
        with locked(work, wait=False):
            discard_scratch()
        stage_fence(fence).replace(fence)


def recorded_result():
    result = work / "result"
    if present(result):
        return json.loads(result.read_text())
    if present(work / "compilation-failed"):
        return dict(status="compilation", exit_code=42,
                    log="YA failed and the builder could not save its diagnostics")


def execute():
    require(machine_id() == config["machine"], "SSH machine identity changed")
    require(platform.system() == "Linux" and platform.machine() == "x86_64", "Requires Linux x86-64")
    try:
        require(os.path.realpath(base, strict=True) == str(base), "Workspace must not contain links")
        private(base)
        private(root, create=True)
    except OSError as error:
        # A bad path rejects this prepare before acquisition. Keep transient I/O errors retryable.
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EEXIST, errno.ELOOP,
                               errno.ENAMETOOLONG, errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        raise ValueError(f"Prepare the private workspace {base}: {error.strerror}") from error
    with locked(root) as descriptor:
        # A timed-out SSH prepare can still be in transit when cleanup wins.
        # Keep a monotonic fence per capacity slot, even if no files arrived.
        fence = root / ("retired-" + str(config["slot"]))
        retired = 0
        if present(fence):
            require(stat.S_ISREG(fence.lstat().st_mode), "Unsafe Builder fence")
            retired = int(fence.read_text())
        if action in ("cleanup", "suspend"):
            if retired < config["claim"]:
                retire(fence)
            if present(work):
                private(work)
                cancel = work / "cancel"
                if not present(cancel):
                    # The immutable fence also signals cancellation without
                    # allocating a second inode.
                    os.link(fence, cancel)
                with locked(work, wait=False):
                    if action == "suspend":
                        # The controller must commit a terminal failure before
                        # asking for destructive cleanup, even if this reply is lost.
                        answer = recorded_result()
                        if answer and answer["status"] == "compilation":
                            return answer
                    discard_scratch()
                    remove_ref(cache, descriptor)
                    if config["legacy"]:
                        remove_ref(legacy_cache, descriptor)
                    shutil.rmtree(work)
            leave_pool()
            return {"status": "clean"}
        require(config["claim"] > retired, "Attempt retired")
        if action == "status" and not present(work):
            return {"status": "missing"}
        if action == "prepare":
            if not all(shutil.which(tool) for tool in ("git", "bash", "mv", "stat", "sha256sum", "ps")):
                raise ValueError("Install Git, Bash, procps and GNU coreutils")
            if lost_owner():
                leave_pool()
            if owns_pool() and present(member):
                # Lost acknowledgement of an earlier acquisition. Preserve our slot.
                config["claiming"] = True
            elif shutil.disk_usage(root).free < config["min_bytes"]:
                return {"status": "space", "log": "Insufficient free workspace disk", "unclaimed": True}
            elif os.getloadavg()[0] > (os.cpu_count() or 1) * 0.75:
                return {"status": "busy", "unclaimed": True, "log": "High load"}
            stage_fence(fence)
            config["claiming"] = True
            if not join_pool(descriptor):
                return {"status": "busy", "unclaimed": True, "log": "Interactive reservation or active build"}
            private(work, create=True)
            private(root / "ya", create=True)
            prepare_cache(descriptor)
            return {"status": "prepared"}
        private(work)
        # Recheck after opening the per-attempt lock below, since cleanup
        # can win between the two acquisitions.
    with locked(work, wait=False) as descriptor:
        require(present(work) and not present(work / "cancel"), "Attempt retired")
        if action == "fetch":
            private(work / revision)
            binary = work / revision / "ydbd"
            require(stat.S_ISREG(binary.lstat().st_mode), "Invalid remote binary")
            with binary.open("rb") as stream:
                stream.seek(config["offset"])
                shutil.copyfileobj(stream, sys.stdout.buffer)
            return
        if answer := recorded_result():
            return leave_after_build(answer)
        if action == "status":
            return {"status": "missing"}
        require(owns_pool() and present(member), "Reservation no longer held")
        private(cache)
        private(cache / ".git")
        if action == "receive":
            discard_git_lock(cache / ".git", ref + ".lock")
            objects = cache / ".git/objects"
            private(objects)
            # A killed shallow update can leave a shared writer lock. Exclude
            # other receivers before reclaiming it on a transfer retry.
            recover = present(cache / ".git/shallow.lock")
            with locked(objects, shared=not recover) as receiver:
                if recover:
                    discard_git_lock(cache / ".git", "shallow.lock")
                code, _ = supervise(["git", "-C", cache, "-c", "receive.autogc=false",
                                     "-c", "receive.shallowUpdate=true", "receive-pack", "."],
                                    descriptor, receiver_lock=receiver)
            sys.exit(code)
        require(action == "compile", "Unknown operation")
        actual = subprocess.check_output(["git", "-C", cache, "rev-parse", "--verify", ref + "^{commit}"],
                                         env=environment, text=True).strip()
        require(actual == revision, "Transferred Git commit mismatch")
        # Advertise one reusable base for the next send-pack after temporary
        # refs are retired. Each live checkout still has its own private ref.
        with locked(root) as shared:
            discard_git_lock(cache / ".git", "refs/heads/cached.lock")
            subprocess.run(["git", "-C", cache, "update-ref", "--no-deref", "refs/heads/cached", revision],
                           env=environment, check=True, pass_fds=(descriptor, shared))
        recipe = work / "recipe"
        # The script publishes by rename. A disconnect after that rename
        # can leave complete output without the helper's result file.
        if present(work / revision):
            code, log = 0, "Recovered completed output"
        else:
            recipe.unlink(missing_ok=True)
            with recipe.open("x") as stream:
                stream.write(config["recipe"])
            code, log = supervise(["bash", recipe, cache, revision, work], descriptor)
        answer = dict(status="infrastructure", exit_code=code, log=log)
        if code == 42:
            answer["status"] = "compilation"
        if not code:
            bundle = work / revision
            private(bundle)
            for name in ("revision", "sha256", "ydbd"):
                require(stat.S_ISREG((bundle / name).lstat().st_mode), "Unsafe remote bundle")
            answer.update(status="built", size=(bundle / "ydbd").stat().st_size,
                          revision=(bundle / "revision").read_text().strip(),
                          digest=(bundle / "sha256").read_text().strip())
        if answer["status"] == "infrastructure":
            return answer
        # An output bundle can be rediscovered, but a failed YA run cannot.
        # Retry only the record for a lost reply. Even if both writes fail,
        # send the original exit code and diagnostics to the controller.
        for name in ("result.tmp", "result.retry"):
            temporary = work / name
            try:
                temporary.write_text(json.dumps(answer))
                temporary.rename(work / "result")
                break
            except OSError:
                if answer["status"] != "compilation":
                    raise
        else:
            # Reuse an existing inode if the workspace is full. A lost SSH
            # reply must not turn a known failure into another compilation.
            with suppress(OSError):
                recipe.rename(work / "compilation-failed")
        return leave_after_build(answer)


def leave_after_build(answer):
    try:
        with locked(root):
            leave_pool()
    except (OSError, ValueError):
        # The controller still tracks the claim until cleanup succeeds.
        if answer["status"] != "compilation":
            raise
    return answer


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    action = sys.argv[1]
    config = json.loads(sys.argv[2])
    instance = "zavod-" + config["instance"]
    revision = config["revision"]
    base = Path(config["workspace"])
    root = base / instance
    token = config["token"]
    work = root / ("attempt-" + token)
    object_format = "sha256" if len(revision) == 64 else "sha1"
    legacy_cache = root / ("git-" + config["repository"])
    cache = root / ("git-" + object_format + "-" + config["repository"])
    pool = Path("/tmp") / ("ssh_ya_pool_" + config["pool"] + ".lock")
    member = pool / ("slot-" + token)
    staging = pool.with_name(f".{instance}-{token}.pool")
    ref = "refs/zavod/" + token
    environment = dict(PATH=os.environ["PATH"], HOME=str(root), GIT_CONFIG_NOSYSTEM="1",
                       GIT_NO_REPLACE_OBJECTS="1", YA_CACHE_DIR=str(root / "ya"))
    try:
        answer = execute()
    except LockBusy:
        answer = {"status": "running"}
    except ValueError as error:
        answer = {"status": "configuration", "log": str(error),
                  "unclaimed": action == "prepare" and not config.get("claiming")}
    except OSError as error:
        if action == "prepare" and error.errno in (errno.ENOSPC, errno.EDQUOT):
            answer = {"status": "space", "log": str(error), "unclaimed": not config.get("claiming")}
        else:
            answer = {"status": "infrastructure", "log": str(error)}
    except (RuntimeError, subprocess.SubprocessError) as error:
        answer = {"status": "infrastructure", "log": str(error)}
    if action in ("receive", "fetch"):
        if answer:
            sys.exit(str(answer))
    else:
        print(json.dumps(answer))
