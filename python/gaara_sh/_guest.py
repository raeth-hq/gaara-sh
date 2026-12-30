"""Runs in the sandbox via python3 -ISB -c. No user text is evaluated."""
import ctypes
import base64
import datetime
import errno
import grp
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager

PART = 4 * 1024**2
STARTED = time.monotonic()


def require(condition):
    if not condition:
        raise ValueError()


def path(value):
    require(value and ".." not in value.split("/") and "\0" not in value)
    # Strip trailing slashes before lstat/unlink, including on directory links.
    return os.path.normpath(("/" + value.lstrip("/")) if value.startswith("/") else value)


@contextmanager
def folder(name, made=None, device=None):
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
                # The first missing directory would inherit its parent's device.
                if device is not None and os.fstat(fd).st_dev != device:
                    raise OSError(errno.EXDEV, "Different file system")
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
        if device is not None and os.fstat(fd).st_dev != device:
            raise OSError(errno.EXDEV, "Different file system")
        yield fd
    finally:
        os.close(fd)


def parent(name, made=None, device=None):
    return folder(os.path.dirname(name) or ".", made, device)


def protect(name):
    actual = os.path.abspath(name)
    for root in ["/workspace", os.getcwd(), os.path.expanduser("~"), "/root", "/home/gaara"]:
        if root == actual or root.startswith(actual.rstrip("/") + "/"):
            raise PermissionError()


def move(src, dst, src_fd, dst_fd):
    # Atomic no-clobber, including when the source is a directory.
    libc = ctypes.CDLL(None, use_errno=True)
    a, b = os.fsencode(src), os.fsencode(dst)
    if sys.platform == "darwin":
        failed = libc.renameatx_np(src_fd, a, dst_fd, b, 4)
    else:
        failed = libc.renameat2(src_fd, a, dst_fd, b, 1)
    if failed:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def regular(name, parent_fd=None):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise IsADirectoryError()
    return os.fdopen(fd, "rb")


def entry(fd, name, details):
    info = os.lstat(name, dir_fd=fd)
    mode = info.st_mode
    kind = ("link" if stat.S_ISLNK(mode) else "directory" if stat.S_ISDIR(mode)
            else "file" if stat.S_ISREG(mode) else "other")
    result = dict(name=name, type=kind, size=info.st_size)
    if not details:
        return dict(result, mtime=int(info.st_mtime))
    if kind == "directory":
        result["type"] = "dir"
    modified = datetime.datetime.fromtimestamp(info.st_mtime, datetime.timezone.utc)
    result.update(mode=stat.S_IMODE(mode), modified=modified.isoformat().replace("+00:00", "Z"))
    try:
        result["owner"] = pwd.getpwuid(info.st_uid).pw_name
    except KeyError:
        result["owner"] = str(info.st_uid)
    try:
        result["group"] = grp.getgrgid(info.st_gid).gr_name
    except KeyError:
        result["group"] = str(info.st_gid)
    if kind == "link":
        result["target"] = os.readlink(name, dir_fd=fd)
    return result


def version(info):
    return ":".join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)))


def read_part(name, options):
    # Never put privileged data in the workspace. Bind all chunks to the
    # same inode and timestamps, and check the complete file independently.
    with parent(name) as fd, regular(os.path.basename(name), fd) as source:
        info = os.fstat(source.fileno())
        stamp = version(info)
        if info.st_size > options["limit"]:
            raise OSError(errno.EFBIG, "Too large")
        offset = options["offset"]
        if offset:
            require(stamp == options["version"])
        else:
            digest = hashlib.sha256()
            for data in iter(lambda: source.read(PART), b""):
                digest.update(data)
        source.seek(offset)
        data = source.read(512 * 1024)
        with parent(name) as current:
            require(version(os.fstat(source.fileno())) == stamp and
                    version(os.lstat(os.path.basename(name), dir_fd=current)) == stamp)
        result = dict(size=info.st_size, version=stamp, data=base64.b64encode(data).decode("ascii"))
        if not offset:
            result["digest"] = digest.hexdigest()
        return result


def download(name, stage):
    digest = hashlib.sha256()
    size = 0
    with parent(name) as fd, regular(os.path.basename(name), fd) as source:
        while True:
            part = source.read(PART)
            if not part:
                break
            with open(os.path.join(stage, str(size // PART)), "xb") as out:
                out.write(part)
            digest.update(part)
            size += len(part)
    return dict(size=size, digest=digest.hexdigest())


def parts(stage, size, digest):
    checksum = hashlib.sha256()
    for offset in range(0, size, PART):
        with folder(stage) as fd, regular(str(offset // PART), fd) as source:
            part = source.read(PART + 1)
        require(len(part) == min(size - offset, PART))
        checksum.update(part)
        yield part
    require(checksum.hexdigest() == digest)


class Bundle(io.RawIOBase):
    """Read the verified parts as one stream without another full copy on disk."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.rest = b""

    def readable(self):
        return True

    def readinto(self, buf):
        if not self.rest:
            self.rest = memoryview(next(self.chunks, b""))
        n = min(len(buf), len(self.rest))
        buf[:n] = self.rest[:n]
        self.rest = self.rest[n:]
        return n


def put(name, stage, options):
    sdk = options.get("sdk")
    with parent(name, [] if sdk else None) as fd:
        dest = os.path.basename(name)
        tmp = ".gaara-" + os.urandom(16).hex()
        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as out:
                out.writelines(parts(stage, options["size"], options["digest"]))
                try:
                    old = os.lstat(dest, dir_fd=fd)
                except FileNotFoundError:
                    old = None
                if old and options.get("force") is not True:
                    raise FileExistsError()
                if old and stat.S_ISDIR(old.st_mode):
                    raise IsADirectoryError()
                if old and not stat.S_ISREG(old.st_mode):
                    raise PermissionError()
                mode = options.get("mode")
                if sdk and old:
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


def unpack(source, stage):
    # A bounded JSON line describes one file, followed by exactly its bytes.
    files = {}
    while True:
        line = source.readline(65536)
        if not line:
            return files
        name, size, mode = json.loads(line)
        require(path(name) == name and not name.startswith("/") and name != "." and
                ".git" not in name.split("/") and name not in files and
                type(size) is int and 0 <= size <= 500000000)
        tmp = os.path.join(stage, "file-" + str(len(files)))
        with open(tmp, "xb") as out:
            while size:
                data = source.read(min(size, PART))
                require(data)
                out.write(data)
                size -= len(data)
            os.fchmod(out.fileno(), mode & 0o777)
        files[name] = tmp


def push(root, stage, options, source=None):
    chunks = parts(source or stage, options["size"], options["digest"])
    with io.BufferedReader(Bundle(chunks)) as bundle:
        files = unpack(bundle, stage)
    # Validate every component and conflict before changing any destination.
    conflicts = []
    existing = {}
    device = os.stat(stage).st_dev
    for name in files:
        dest = os.path.join(root, name)
        try:
            with parent(dest, device=device) as fd:
                info = os.lstat(os.path.basename(dest), dir_fd=fd)
                if info.st_dev != device:
                    raise OSError(errno.EXDEV, "Different file system")
        except OSError as error:
            if error.errno == errno.EXDEV:
                return {"refused": "device"}
            if error.errno != errno.ENOENT:
                raise
            continue
        if not stat.S_ISREG(info.st_mode):
            raise NotADirectoryError()
        conflicts.append(name)
        existing[name] = info
    if conflicts and options.get("force") is not True:
        return {"count": len(conflicts), "conflicts": conflicts[:5]}
    undo = []
    made = []
    # Reserve half the short exec budget for installation and possible rollback.
    if time.monotonic() - STARTED >= 15:
        return {"refused": "slow"}
    try:
        for name, tmp in files.items():
            dest = os.path.join(root, name)
            leaf = os.path.basename(dest)
            with parent(dest, made) as fd:
                old = None
                info = os.lstat(tmp)
                if name in existing:
                    require(os.path.samestat(existing[name], os.lstat(leaf, dir_fd=fd)))
                    old = tmp + ".old"
                    os.link(leaf, old, src_dir_fd=fd, follow_symlinks=False)
                    os.replace(tmp, leaf, dst_dir_fd=fd)
                else:
                    os.link(tmp, leaf, dst_dir_fd=fd)
                undo.append((dest, old, info))
    except BaseException:
        for dest, old, info in reversed(undo):
            leaf = os.path.basename(dest)
            with parent(dest) as fd:
                if os.path.samestat(os.lstat(leaf, dir_fd=fd), info):
                    if old:
                        os.replace(old, leaf, dst_dir_fd=fd)
                    else:
                        os.unlink(leaf, dir_fd=fd)
        for created in reversed(made):
            with parent(created) as fd:
                os.rmdir(os.path.basename(created), dir_fd=fd)
        raise
    return True


def main(op, args):
    name = path(args.get("path", "."))
    leaf = os.path.basename(name) or "."
    sdk = args.get("sdk")
    if sdk and args.get("root") and os.geteuid() != 0:
        return {"root_refused": True}
    if op == "list":
        with folder(name) as fd:
            return [entry(fd, item, sdk) for item in sorted(os.listdir(fd))]
    if op in ("stat", "exists"):
        try:
            with parent(name) as fd:
                if op == "stat":
                    return entry(fd, leaf, True)
                os.lstat(leaf, dir_fd=fd)
                return {"exists": True}
        except FileNotFoundError:
            if op == "exists":
                return {"exists": False}
            raise
    if op == "read":
        return read_part(name, args)
    if op == "mkdir":
        if args.get("parents"):
            with folder(name, []):
                pass
        else:
            with parent(name) as fd:
                os.mkdir(leaf, dir_fd=fd)
    elif op == "chmod":
        with parent(name) as fd:
            flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK
            handle = os.open(leaf, flags, dir_fd=fd)
            try:
                mode = os.fstat(handle).st_mode
                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                    raise PermissionError()
                if hasattr(os, "O_PATH"):
                    os.chmod("/proc/self/fd/" + str(handle), args["mode"])
                else:
                    os.fchmod(handle, args["mode"])
            finally:
                os.close(handle)
    elif op in ("remove", "move"):
        protect(name)
        with parent(name) as fd:
            if op == "move":
                dest = path(args["dest"])
                protect(dest)
                with parent(dest) as target:
                    new = os.path.basename(dest)
                    if args.get("overwrite"):
                        try:
                            if stat.S_ISLNK(os.lstat(new, dir_fd=target).st_mode):
                                raise PermissionError()
                        except FileNotFoundError:
                            pass
                        os.replace(leaf, new, src_dir_fd=fd, dst_dir_fd=target)
                    else:
                        move(leaf, new, fd, target)
            elif stat.S_ISDIR(os.lstat(leaf, dir_fd=fd).st_mode):
                if args.get("recursive") is not True:
                    if sdk:
                        os.rmdir(leaf, dir_fd=fd)
                        return True
                    raise IsADirectoryError()
                require(shutil.rmtree.avoids_symlink_attacks)
                # Only this single-use guest process changes working directory.
                os.fchdir(fd)
                shutil.rmtree(leaf)
            else:
                os.unlink(leaf, dir_fd=fd)
    else:
        stage = args["stage"]
        require(re.fullmatch(r"[.]gaara-[a-f0-9-]{36}", stage))
        # The raw route writes upload parts as the normal user. Do not grant
        # the privileged installer any extra cleanup rights in the workspace.
        if args.get("root") and op in ("prepare", "clean"):
            try:
                user = pwd.getpwnam("gaara")
            except KeyError:
                pass
            else:
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
        if op == "prepare":
            os.mkdir(stage, 0o700)
        else:
            if not stat.S_ISDIR(os.lstat(stage).st_mode):
                raise NotADirectoryError()
            if op == "get":
                return download(name, stage)
            if op in ("push", "put"):
                if sdk:
                    if op == "put":
                        put(name, stage, args)
                        return True
                    # For privileged installs use a private directory under the
                    # sticky system temporary folder, outside user control.
                    with tempfile.TemporaryDirectory(dir="/tmp" if args.get("root") else ".") as work:
                        return push(name, work, args, stage)
                # Take ownership before publishing. A lost exec reply may cause
                # the client to request cleanup while this process is running.
                with tempfile.TemporaryDirectory(dir=".") as work:
                    owned = os.path.join(work, "parts")
                    os.rename(stage, owned)
                    if op == "push":
                        return push(name, owned, args)
                    put(name, owned, args)
            elif op == "clean":
                shutil.rmtree(stage)
            else:
                raise ValueError()
    return True


if __name__ == "__main__":
    try:
        print(json.dumps({"result": main(sys.argv[1], json.loads(sys.argv[2]))}))
    except (ValueError, OSError, KeyError) as exc:
        code = getattr(exc, "errno", None)
        print(json.dumps({"error": "exists" if isinstance(exc, FileExistsError) else
                          "not_empty" if code == errno.ENOTEMPTY else
                          "too_large" if code == errno.EFBIG else
                          "no_space" if code in (errno.ENOSPC, errno.EDQUOT) else
                          "permission" if code == errno.ELOOP else
                          "missing" if isinstance(exc, FileNotFoundError) else
                          "directory" if isinstance(exc, IsADirectoryError) else
                          "parent" if isinstance(exc, NotADirectoryError) else
                          "permission" if isinstance(exc, PermissionError) else "invalid"}))
