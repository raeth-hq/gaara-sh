"""Copies one file in checked pieces. Runs in the sandbox via python3 -ISB -c."""
import base64
import errno
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import sys
import time
from contextlib import contextmanager

PIECE = 8 * 1024**2
WINDOW = 8 * PIECE
BLOCK = 512 * 1024
HALF = 720 * 1024
IDLE = 1800
FULL = (errno.ENOSPC, errno.EDQUOT)


def require(condition):
    if not condition:
        raise ValueError()


def path(value):
    require(value and ".." not in value.split("/") and "\0" not in value)
    return os.path.normpath(("/" + value.lstrip("/")) if value.startswith("/") else value)


@contextmanager
def folder(name, made=None):
    # Never traverse a directory link, even if a checked component changes.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    current = "/" if name.startswith("/") else "."
    fd = os.open(current, flags)
    try:
        for part in path(name).split("/"):
            if part in ("", "."):
                continue
            current = os.path.join(current, part)
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if made is None:
                    raise
                os.mkdir(part, dir_fd=fd)
                made.append(current)
                child = os.open(part, flags, dir_fd=fd)
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise NotADirectoryError() from None
                raise
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def parent(name, made=None):
    return folder(os.path.dirname(name) or ".", made)


def regular(name, parent_fd):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise IsADirectoryError()
    return os.fdopen(fd, "rb", 0)


def version(info):
    return ":".join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)))


@contextmanager
def lowered(options):
    # The raw route reads and writes pieces as the normal user. Privileged
    # copies get no extra rights over the workspace for their stage folder.
    user = None
    if options.get("root"):
        try:
            user = pwd.getpwnam("gaara")
        except KeyError:
            pass
    if user is None:
        yield
        return
    groups = os.getgroups()
    os.setgroups([])
    os.setegid(user.pw_gid)
    os.seteuid(user.pw_uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(groups)


def space(fd):
    info = os.fstatvfs(fd)
    if not info.f_blocks:
        return 2**53 - 1  # This file system doesn't tell.
    free = info.f_bfree if os.geteuid() == 0 else info.f_bavail
    return min(free * info.f_frsize, 2**53 - 1)


def tidy(made):
    for name in reversed(made):
        try:
            with parent(name) as fd:
                os.rmdir(os.path.basename(name), dir_fd=fd)
        except OSError:
            pass


def discard(stage):
    # A command that lost its client may still add pieces for a moment.
    for _ in range(40):
        try:
            if not stat.S_ISDIR(os.lstat(stage).st_mode):
                return
            shutil.rmtree(stage)
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)


def cut(source, stage, options, size):
    """Copy the next window into pieces, as far as there is room. Return its bytes."""
    offset, done = options["offset"], 0
    require(offset % PIECE == 0)
    with folder(stage) as fd:
        for index in range(*options.get("drop", (0, 0))):
            try:
                os.unlink(str(index), dir_fd=fd)
            except FileNotFoundError:
                pass
        end = min(options["window"], size - offset)
        # Leave as much room as this takes. The window before is still there.
        room = space(fd) // 2
        if end > room:
            end = room // PIECE * PIECE
        source.seek(offset)
        while done < end:
            start, left = done, min(PIECE, end - done)
            leaf = str((offset + start) // PIECE)
            try:
                handle = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
                with os.fdopen(handle, "wb") as out:
                    while left:
                        data = source.read(min(BLOCK, left))
                        require(data)
                        out.write(data)
                        left -= len(data)
                        done += len(data)
            except OSError as error:
                if error.errno not in FULL:
                    raise
                try:
                    os.unlink(leaf, dir_fd=fd)
                except FileNotFoundError:
                    pass
                return start
    return done


def read(name, options):
    if not (options.get("root") and options.get("stage")):
        return part(name, options)
    # Never put privileged data in the workspace. A file that the normal user
    # can read is no secret there, so that user opens it and writes the pieces.
    # Decide again for every window.
    try:
        with lowered(options):
            return part(name, options)
    except PermissionError:
        return dict(part(name, dict(options, stage=None)), cut=0)


def part(name, options):
    # Bind all parts to the same inode and timestamps, and check the
    # complete file independently.
    stage, offset = options.get("stage"), options["offset"]
    with parent(name) as fd, regular(os.path.basename(name), fd) as source:
        info = os.fstat(source.fileno())
        size, stamp = info.st_size, version(info)
        if size > options["limit"]:
            raise OSError(errno.EFBIG, "Too large")
        require(not offset or stamp == options["version"])
        result = dict(size=size, version=stamp)
        if stage and offset:
            result["cut"] = cut(source, stage, options, size)
        elif stage and size > 3 * BLOCK:
            result["cut"] = 0
            try:
                os.mkdir(stage, 0o700)
                result["cut"] = cut(source, stage, options, size)
            except OSError:
                pass  # A full or read-only workspace. The client reads in blocks.
            finally:
                if not result["cut"]:
                    shutil.rmtree(stage, ignore_errors=True)
        if not result.get("cut"):
            source.seek(offset)
            wide = options.get("wide")
            result["data"] = base64.b64encode(source.read(HALF if wide else BLOCK)).decode("ascii")
            if wide:
                result["rest"] = base64.b64encode(source.read(HALF)).decode("ascii")
        if not offset and size <= WINDOW:
            source.seek(0)
            digest = hashlib.sha256()
            for data in iter(lambda: source.read(BLOCK), b""):
                digest.update(data)
            result["digest"] = digest.hexdigest()
        try:
            with parent(name) as current:
                require(version(os.fstat(source.fileno())) == stamp and
                        version(os.lstat(os.path.basename(name), dir_fd=current)) == stamp)
        except BaseException:
            if stage and not offset:
                shutil.rmtree(stage, ignore_errors=True)
            raise
        return result


def existing(dest, fd, options):
    try:
        old = os.lstat(dest, dir_fd=fd)
    except FileNotFoundError:
        return None
    if options.get("force") is not True:
        raise FileExistsError()
    if stat.S_ISDIR(old.st_mode):
        raise IsADirectoryError()
    if not stat.S_ISREG(old.st_mode):
        raise PermissionError()
    return old


def prepare(name, stage, options):
    above = name
    while True:
        try:
            with parent(above) as fd:
                if above == name:
                    existing(os.path.basename(name), fd, options)
                room, device = space(fd), os.fstat(fd).st_dev
            break
        except FileNotFoundError:
            above = os.path.dirname(above)
    with lowered(options):
        os.mkdir(stage, 0o700)
        with folder(stage) as fd:
            return dict(room=room, free=space(fd), same=device == os.fstat(fd).st_dev)


def pieces(stage, offset, sums):
    for index, (size, digest) in enumerate(sums, offset // PIECE):
        with folder(stage) as fd, regular(str(index), fd) as source:
            data = b""
            while len(data) <= size:
                more = source.read(size + 1 - len(data))
                if not more:
                    break
                data = data + more if data else more
        require(len(data) == size and hashlib.sha256(data).hexdigest() == digest)
        yield data


def append(name, stage, options):
    """Add one window to the hidden file next to the destination, then drop its pieces."""
    offset, sums, tmp, made = options["offset"], options["sums"], options["hidden"], []
    require(offset % PIECE == 0)
    try:
        with folder(stage) as staged, parent(name, None if offset else made) as fd:
            flags = os.O_WRONLY | os.O_NOFOLLOW | (0 if offset else os.O_CREAT | os.O_EXCL)
            handle = os.open(tmp, flags, 0o600, dir_fd=fd)
            try:
                # The cleanup removes the stage first. A late command fails to
                # read its pieces then, and removes the file it just made.
                with os.fdopen(handle, "wb", 0) as out:
                    info = os.fstat(out.fileno())
                    require(info.st_size == offset and (not offset or version(info) == options["version"]))
                    out.seek(offset)
                    for data in pieces(stage, offset, sums):
                        data = memoryview(data)
                        while data:
                            data = data[out.write(data):]
                stamp = version(os.lstat(tmp, dir_fd=fd))
                with lowered(options):
                    for index in range(len(sums)):
                        os.unlink(str(offset // PIECE + index), dir_fd=staged)
            except BaseException:
                os.unlink(tmp, dir_fd=fd)
                raise
        return dict(version=stamp, made=made)
    except BaseException:
        tidy(made)
        raise


def put(name, stage, options):
    # A longer file is complete in its hidden file. A short one is still in pieces.
    ready, made = options.get("hidden"), []
    tmp = ready or ".gaara-" + os.urandom(16).hex()
    try:
        with parent(name, None if ready else made) as fd:
            dest = os.path.basename(name)
            flags = os.O_RDONLY if ready else os.O_WRONLY | os.O_CREAT | os.O_EXCL
            handle = os.open(tmp, flags | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(handle, "rb" if ready else "wb") as out:
                    require(not ready or version(os.fstat(out.fileno())) == options["version"])
                    if not options.get("checked"):
                        checksum = hashlib.sha256()
                        for data in iter(lambda: out.read(BLOCK), b"") if ready else pieces(stage, 0, options["sums"]):
                            checksum.update(data)
                            if not ready:
                                out.write(data)
                        require(checksum.hexdigest() == options["digest"])
                    old = existing(dest, fd, options)
                    mode = options.get("mode")
                    if old:
                        current = os.fstat(out.fileno())
                        if (current.st_uid, current.st_gid) != (old.st_uid, old.st_gid):
                            os.fchown(out.fileno(), old.st_uid, old.st_gid)
                    if mode is None:
                        mode = old.st_mode if old else 0o644
                    os.fchmod(out.fileno(), mode & 0o777)
                    require(os.path.samestat(os.fstat(out.fileno()), os.lstat(tmp, dir_fd=fd)))
                if old:
                    require(os.path.samestat(old, os.lstat(dest, dir_fd=fd)))
                    os.replace(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd)
                    tmp = None
                else:
                    os.link(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            finally:
                if tmp:
                    os.unlink(tmp, dir_fd=fd)
    except BaseException:
        tidy(made)
        raise
    return True


def clean(name, stage, options):
    # Remove the stage first, see append.
    with lowered(options):
        discard(stage)
    if options.get("hidden"):
        try:
            with parent(name) as fd:
                os.unlink(options["hidden"], dir_fd=fd)
        except (FileNotFoundError, NotADirectoryError):
            pass
    tidy(options.get("made") or [])
    if options.get("late"):
        # An interrupted request can still arrive.
        time.sleep(0.3)
        with lowered(options):
            discard(stage)
    return True


def check(name, options):
    """Hash the whole file while its pieces travel. Then stay until the stage is
    gone, and remove what is left if the client went away for good."""
    stage, hidden, size = options.get("stage"), options.get("hidden"), options["size"]
    seen, since = None, time.monotonic()

    def waiting(delay):
        nonlocal seen, since
        time.sleep(delay)
        now = os.lstat(stage).st_mtime_ns
        if now != seen:
            seen, since = now, time.monotonic()
        return time.monotonic() - since < IDLE

    def find():
        while True:
            try:
                with parent(name) as fd:
                    return regular(hidden or os.path.basename(name), fd)
            except FileNotFoundError:
                # The first append creates the hidden file.
                if not hidden:
                    raise
            if not waiting(0.05):
                return None

    try:
        source = find()
        if source is None:
            clean(name, stage, options)
            return None
        with source:
            require(hidden or version(os.fstat(source.fileno())) == options["version"])
            digest = hashlib.sha256()
            while size:
                data = source.read(min(2 * BLOCK, size))
                size -= len(data)
                digest.update(data)
                if not data:
                    require(hidden)
                    if not waiting(0.05):
                        clean(name, stage, options)
                        return None
            require(hidden or version(os.fstat(source.fileno())) == options["version"])
        print(json.dumps({"result": digest.hexdigest()}), flush=True)
        while stage and waiting(0.5):
            pass
        if stage:
            clean(name, stage, options)
    except FileNotFoundError:
        if not stage or os.path.lexists(stage):
            raise
    return None


def main(op, options):
    if options.get("root") and os.geteuid() != 0:
        return {"root_refused": True}
    name, stage = path(options["path"]), options.get("stage")
    for private in (stage, options.get("hidden")):
        require(private is None or re.fullmatch(r"[.]gaara-[a-f0-9-]{36}", private))
    if op == "read":
        return read(name, options)
    if op == "check":
        return check(name, options)
    if op == "prepare":
        return prepare(name, stage, options)
    if op == "clean":
        return clean(name, stage, options)
    if not stat.S_ISDIR(os.lstat(stage).st_mode):
        raise NotADirectoryError()
    return {"append": append, "put": put}[op](name, stage, options)


if __name__ == "__main__":
    try:
        answer = main(sys.argv[1], json.loads(sys.argv[2]))
        if isinstance(answer, dict) and "rest" in answer:
            # Each stream of a reply carries up to 1 MiB.
            sys.stderr.write(answer["rest"])
            sys.stderr.flush()
            answer["rest"] = True
        if answer is not None:
            print(json.dumps({"result": answer}))
    except (ValueError, OSError, KeyError) as exc:
        code = getattr(exc, "errno", None)
        print(json.dumps({"error": "exists" if isinstance(exc, FileExistsError) else
                          "too_large" if code == errno.EFBIG else
                          "no_space" if code in FULL else
                          "permission" if code == errno.ELOOP else
                          "missing" if isinstance(exc, FileNotFoundError) else
                          "directory" if isinstance(exc, IsADirectoryError) else
                          "parent" if isinstance(exc, NotADirectoryError) else
                          "permission" if isinstance(exc, PermissionError) else "invalid"}))
