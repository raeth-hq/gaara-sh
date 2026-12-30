"""Checked file operations over the sandbox command and raw upload routes."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Optional, Union, cast
from urllib.parse import quote

from . import _copy
from .client import GaaraError, _invalid, _unexpected

_PART = 4 * 1024**2
_BLOCK = 512 * 1024
_MAX = 500_000_000
_ERRORS = {
    "exists": ("already_exists", "The destination already exists."),
    "missing": ("not_found", "A file or folder is missing."),
    "directory": ("is_directory", "Choose a regular file."),
    "parent": ("not_directory", "A parent is missing, a link or not a folder."),
    "not_empty": ("not_empty", "The folder is not empty."),
    "permission": ("permission_denied", "The sandbox refused this file operation."),
    "too_large": ("too_large", "The file exceeds the size limit."),
    "no_space": ("invalid_request", "There is not enough space in the sandbox."),
    "invalid": ("invalid_request", "The file changed or did not pass verification."),
}
_Local = Union[str, os.PathLike]


@lru_cache(maxsize=1)
def _script():
    return Path(__file__).with_name("_guest.py").read_text(encoding="utf-8")


def _flags(*args):
    if any(type(x) is not bool for x in args):
        raise _invalid("Use True or False for file options.")


def _mode(mode):
    if type(mode) is not int or not 0 <= mode <= 0o777:
        raise _invalid("Supply a permission mode from 0 to 0o777.")


def _path(value, protect=False):
    if not isinstance(value, str) or not value or "\0" in value or ".." in value.split("/"):
        raise _invalid("Use a file path without .. segments.")
    try:
        value.encode()
    except UnicodeError:
        raise _invalid("Supply a valid UTF-8 path.") from None
    name = ("/" if value.startswith("/") else "") + "/".join(x for x in value.split("/") if x not in ("", "."))
    if protect and name in ("", "/", "/workspace", "/home", "/home/gaara", "/root", "~"):
        raise GaaraError("permission_denied", "Choose a path inside the workspace or home folder.")
    return name or "."


def _local(value):
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str) or not value or "\0" in value:
        raise _invalid("Choose a local file path.")
    return value


def _changed():
    return _invalid("The file changed or did not pass verification.")


def _too_large():
    return GaaraError("too_large", "The file exceeds 500 MB.")


@contextmanager
def _local_errors():
    try:
        yield
    except OSError as exc:
        code = {errno.EEXIST: "already_exists", errno.ENOENT: "not_found", errno.ENOTDIR: "not_directory",
                errno.EISDIR: "is_directory", errno.EACCES: "permission_denied", errno.EPERM: "permission_denied",
                errno.ELOOP: "permission_denied"}.get(exc.errno, "invalid_request")
        message = ("There is not enough space on this computer." if exc.errno in (errno.ENOSPC, errno.EDQUOT)
                   else "Check the local path and its permissions.")
        raise GaaraError(code, message) from None


class _MissingPath(GaaraError):
    """The guest could not find the path in an existing sandbox."""


class FileEntry(dict[str, Any]):
    """File metadata supports both attribute and dictionary access."""

    name: str
    type: str
    size: int
    mode: int
    modified: str
    owner: str
    group: str

    @property
    def target(self) -> Optional[str]:
        return self.get("target")

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _entry(data):
    if (not isinstance(data, dict) or not isinstance(data.get("name"), str)
            or data.get("type") not in ("file", "dir", "link", "other")
            or type(data.get("size")) is not int or data["size"] < 0 or type(data.get("mode")) is not int
            or not all(isinstance(data.get(k), str) for k in ("modified", "owner", "group"))
            or data["type"] == "link" and not isinstance(data.get("target"), str)):
        raise _unexpected()
    return FileEntry(data)


class FileOperations:
    def __init__(self, invoke, commands, parallel=lambda: False):
        self._parallel = parallel
        self._turns = _copy.Turns()
        self._invoke = invoke
        self._commands = commands

    def _guest(self, op, root, script=None, commands=None, **args):
        _flags(root)
        command = ["python3", "-ISB", "-c", script or _script(), op,
                   json.dumps(dict(args, sdk=True, root=root), ensure_ascii=False)]
        changing = op in ("put", "push", "move", "remove", "mkdir", "chmod")
        try:
            data = (commands or self._commands).run(command, 30, root=root)
            if data["exit_code"] == 127:
                raise GaaraError("not_supported", "This sandbox has no Python 3, so file commands can't run in it.")
            if data["exit_code"] or data.get("truncated") or data.get("timed_out"):
                raise _unexpected()
            result = json.loads(data["stdout"])
            if not isinstance(result, dict) or not ("result" in result or "error" in result):
                raise _unexpected()
        except (GaaraError, ValueError) as exc:
            code, command = getattr(exc, "code", "server_error"), getattr(exc, "command_id", None)
            if command or changing and code in ("server_error", "server_unreachable", "timeout"):
                # The command's own sentence is for commands that people write themselves.
                error = GaaraError(code if command else "server_unreachable",
                                   "The sandbox may have changed. Check the destination before retrying." if changing
                                   else "The answer from the sandbox didn't arrive. Try again in a moment.")
                error.command_id = command
                raise error from None
            if isinstance(exc, GaaraError):
                raise
            raise _unexpected() from None
        if result.get("error") == "missing":
            raise _MissingPath(*_ERRORS["missing"])
        if "error" in result:
            raise GaaraError(*_ERRORS.get(result["error"], _ERRORS["invalid"]))
        value = result["result"]
        if isinstance(value, dict) and value.get("root_refused"):
            raise GaaraError("not_supported", "The command did not run as root. Check for changes before retrying.")
        if isinstance(value, dict) and "rest" in value:
            value["rest"] = data["stderr"]  # The second half of a wide reply.
        if script is None and op not in ("list", "stat", "exists", "push") and value is not True:
            raise _unexpected()
        return value

    def list(self, path: str = ".", root: bool = False) -> list[FileEntry]:
        rows = self._guest("list", root, path=_path(path))
        if not isinstance(rows, list):
            raise _unexpected()
        return [_entry(row) for row in rows]

    def stat(self, path: str, root: bool = False) -> FileEntry:
        return _entry(self._guest("stat", root, path=_path(path)))

    def exists(self, path: str, root: bool = False) -> bool:
        result = self._guest("exists", root, path=_path(path))
        if not isinstance(result, dict) or type(result.get("exists")) is not bool:
            raise _unexpected()
        return result["exists"]

    def mkdir(self, path: str, parents: bool = False, root: bool = False) -> None:
        _flags(parents)
        self._guest("mkdir", root, path=_path(path), parents=parents)

    def remove(self, path: str, recursive: bool = False, root: bool = False) -> None:
        _flags(recursive)
        self._guest("remove", root, path=_path(path, True), recursive=recursive)

    def move(self, src: str, dest: str, overwrite: bool = False, root: bool = False) -> None:
        _flags(overwrite)
        self._guest("move", root, path=_path(src, True), dest=_path(dest, True), overwrite=overwrite)

    def chmod(self, path: str, mode: int, root: bool = False) -> None:
        _mode(mode)
        self._guest("chmod", root, path=_path(path), mode=mode)

    def read_bytes(self, path: str, root: bool = False) -> bytes:
        with BytesIO() as result:
            _copy.receive(self, _path(path), root, 100_000_000, result.write)
            return result.getvalue()

    def download(self, path: str, local: _Local, overwrite: bool = False, root: bool = False) -> dict[str, Any]:
        _flags(overwrite, root)
        dest = _local(local)

        def check():
            try:
                info = os.lstat(dest)
            except FileNotFoundError:
                return
            if stat.S_ISDIR(info.st_mode):
                raise GaaraError("is_directory", "Choose a file as the destination.")
            if not overwrite or not stat.S_ISREG(info.st_mode):
                raise GaaraError("already_exists", "The destination exists.")

        with _local_errors():
            check()
            fd, temp = tempfile.mkstemp(dir=os.path.dirname(dest) or ".")
            try:
                with os.fdopen(fd, "wb") as out:
                    result = _copy.receive(self, _path(path), root, 2**53 - 1, out.write)
                    out.flush()
                    os.fsync(fd)
                check()
                if overwrite:
                    os.replace(temp, dest)
                else:
                    os.link(temp, dest)
                return dict(result, path=dest)
            finally:
                Path(temp).unlink(missing_ok=True)

    def _send(self, source, path, overwrite, root):
        stage = ".gaara-" + str(uuid.uuid4())
        digest = hashlib.sha256()
        size = 0
        self._guest("prepare", root, stage=stage)
        try:
            for index, data in enumerate(iter(lambda: source.read(_PART), b"")):
                size += len(data)
                digest.update(data)
                dest = quote(stage + "/" + str(index), safe="")
                reply = self._invoke("PUT", "/files/raw?path=" + dest, data, binary=True)
                if reply.get("written") is not True or reply.get("bytes") != len(data):
                    raise _changed()
            result = self._guest("push", root, path=_path(path), stage=stage, size=size,
                                 digest=digest.hexdigest(), force=overwrite)
            if result is not True:
                if isinstance(result, dict) and result.get("count"):
                    raise GaaraError("already_exists", "Files already exist. Choose another folder or use overwrite=True.")
                if isinstance(result, dict) and result.get("refused") == "slow":
                    raise GaaraError("too_large", "The folder is too large to install in one step. Nothing was changed.")
                if isinstance(result, dict) and result.get("refused") == "device":
                    raise _invalid("The destination is on another file system. Nothing was changed.")
                raise _unexpected()
        finally:
            try:
                self._guest("clean", root, stage=stage)
            except GaaraError:
                pass

    def upload(self, local: Union[_Local, BinaryIO], path: str, overwrite: bool = False,
               mode: Optional[int] = None, root: bool = False) -> dict[str, Any]:
        _flags(overwrite, root)
        _path(path, True)
        if mode is not None:
            _mode(mode)
        with _local_errors():
            if not hasattr(local, "read"):
                with _regular(_local(local)) as source:
                    before = os.fstat(source.fileno())

                    def unchanged():
                        after = os.fstat(source.fileno())
                        if any(getattr(before, k) != getattr(after, k) for k in ("st_size", "st_mtime_ns", "st_ctime_ns")):
                            raise _changed()
                    result = _copy.send(self, source, before.st_size, unchanged, _path(path), overwrite, mode, root)
                    return dict(path=path, **result)
            # Freeze the stream once. Its size decides how it travels.
            with tempfile.TemporaryFile() as snapshot:
                total = 0
                while True:
                    chunk = cast(BinaryIO, local).read(_PART)
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise _invalid("Supply a binary file.")
                    if not chunk:
                        break
                    total += memoryview(chunk).nbytes
                    snapshot.write(chunk)
                snapshot.seek(0)
                result = _copy.send(self, snapshot, total, lambda: None, _path(path), overwrite, mode, root)
                return dict(path=path, **result)

    def push(self, folder: _Local, path: str = ".", dry_run: bool = False, include_secrets: bool = False,
             overwrite: bool = False, root: bool = False) -> dict[str, Any]:
        _flags(dry_run, include_secrets, overwrite, root)
        _path(path)
        with _local_errors(), tempfile.TemporaryFile() as bundle:
            report = _bundle(_local(folder), bundle, include_secrets)
            if report["files"] and not dry_run:
                bundle.seek(0)
                self._send(bundle, path, overwrite, root)
            return report


def _regular(name):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(name, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise GaaraError("is_directory", "Choose a regular file.")
    return os.fdopen(fd, "rb")


_SENSITIVE = re.compile(
    r"\.env(?:[.-].*)?|\.ssh|\.aws|\.gnupg|\.gaara|\.netrc|\.npmrc|\.pypirc|\.git-credentials|"
    r"(?:credentials|secrets?)(?:\.(?:json|ya?ml|toml|ini|txt|cfg|conf|properties|env))?|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?|.*\.(?:env|key|pem|p12|pfx|ppk|jks)", re.I)
_MARKER = re.compile(
    rb"-----BEGIN [ A-Z0-9-]*PRIVATE KEY-----|PuTTY-User-Key-File-|"
    rb"(?<![\w-])(?:gaara_[0-9a-f]{48}|AKIA[A-Z0-9]{16}|gh[pousr]_\w{20,}|sk-[\w-]{20,})")


def _candidates(root):
    for parent in (root, *root.parents):
        if os.path.lexists(parent / ".git"):
            try:
                paths = subprocess.check_output(
                    ["git", "-c", "core.fsmonitor=false", "ls-files", "--cached", "--others",
                     "--exclude-standard", "-z", "--", "."], cwd=root, stderr=subprocess.DEVNULL)
                return {p for p in paths.decode().split("\0") if p and ".git" not in p.lower().split("/")}
            except (UnicodeError, OSError, subprocess.CalledProcessError):
                raise _invalid("Could not check which files Git ignores. Nothing was sent.") from None

    def walk(folder):
        for item in folder.iterdir():
            if item.name.lower() == ".git":
                continue
            if not item.is_symlink() and item.is_dir():
                yield from walk(item)
            else:
                yield item.relative_to(root).as_posix()
    return set(walk(root))


def _bundle(folder, bundle, include_secrets):
    root = Path(folder).resolve(strict=True)
    if not root.is_dir() or any(part.lower() == ".git" for part in root.parts):
        raise _invalid("Choose a local folder outside .git.")
    paths = _candidates(root)
    files, skipped, secrets = [], [], []
    total = 0
    for name in sorted(paths):
        source = root / name
        if not os.path.lexists(source):
            continue
        try:
            real = source.resolve(strict=True)
        except (OSError, RuntimeError):
            skipped.append(dict(name=name, reason="broken link"))
            continue
        if not real.is_relative_to(root) or real.relative_to(root).as_posix() not in paths:
            skipped.append(dict(name=name, reason="link outside the selected files"))
            continue
        if not real.is_file():
            skipped.append(dict(name=name, reason="not a regular file"))
            continue
        secret = any(_SENSITIVE.fullmatch(part) for p in (source, real) for part in p.relative_to(root).parts)
        if secret and not include_secrets:
            skipped.append(dict(name=name, reason="possible secret"))
            continue
        with _regular(real) as src:
            info = os.fstat(src.fileno())
            if real.resolve(strict=True) != real:
                raise _changed()
            if info.st_size > _MAX:
                raise _too_large()
            start = bundle.tell()
            bundle.write((json.dumps([name, info.st_size, info.st_mode & 0o777]) + "\n").encode())
            left, tail = info.st_size, b""
            while left:
                chunk = src.read(min(left, _BLOCK))
                if not chunk:
                    raise _changed()
                data = tail + chunk
                secret = secret or bool(_MARKER.search(data))
                if secret and not include_secrets:
                    break
                tail = data[-128:]
                bundle.write(chunk)
                left -= len(chunk)
            if secret and not include_secrets:
                skipped.append(dict(name=name, reason="possible secret"))
                bundle.seek(start)
                bundle.truncate()
                continue
            if secret:
                secrets.append(name)
            total += info.st_size
            if total > _MAX:
                raise _too_large()
            files.append(name)
    return dict(files=files, bytes=total, skipped=skipped, secrets=secrets)
