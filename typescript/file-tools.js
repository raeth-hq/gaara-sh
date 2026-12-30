// Shared with the standalone client by cli/embed-files.mjs.
export function fileTools({ exec, raw, error, sdk }) {
  // BEGIN guest
  const script = "\"\"\"Runs in the sandbox via python3 -ISB -c. No user text is evaluated.\"\"\"\nimport ctypes\nimport base64\nimport datetime\nimport errno\nimport grp\nimport hashlib\nimport io\nimport json\nimport os\nimport pwd\nimport re\nimport shutil\nimport stat\nimport sys\nimport tempfile\nimport time\nfrom contextlib import contextmanager\n\nPART = 4 * 1024**2\nSTARTED = time.monotonic()\n\n\ndef require(condition):\n    if not condition:\n        raise ValueError()\n\n\ndef path(value):\n    require(value and \"..\" not in value.split(\"/\") and \"\\0\" not in value)\n    # Strip trailing slashes before lstat/unlink, including on directory links.\n    return os.path.normpath((\"/\" + value.lstrip(\"/\")) if value.startswith(\"/\") else value)\n\n\n@contextmanager\ndef folder(name, made=None, device=None):\n    # Never traverse a directory link, even if a checked component changes.\n    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY\n    current = \"/\" if name.startswith(\"/\") else \".\"\n    fd = os.open(current, flags)\n    try:\n        for part in path(name).split(\"/\"):\n            if part in (\"\", \".\"):\n                continue\n            current = os.path.join(current, part)\n            try:\n                child = os.open(part, flags, dir_fd=fd)\n            except FileNotFoundError:\n                # The first missing directory would inherit its parent's device.\n                if device is not None and os.fstat(fd).st_dev != device:\n                    raise OSError(errno.EXDEV, \"Different file system\")\n                if made is None:\n                    raise\n                os.mkdir(part, dir_fd=fd)\n                made.append(current)\n                child = os.open(part, flags, dir_fd=fd)\n            except OSError as error:\n                if error.errno == errno.ELOOP:\n                    raise NotADirectoryError() from None\n                raise\n            os.close(fd)\n            fd = child\n        if device is not None and os.fstat(fd).st_dev != device:\n            raise OSError(errno.EXDEV, \"Different file system\")\n        yield fd\n    finally:\n        os.close(fd)\n\n\ndef parent(name, made=None, device=None):\n    return folder(os.path.dirname(name) or \".\", made, device)\n\n\ndef protect(name):\n    actual = os.path.abspath(name)\n    for root in [\"/workspace\", os.getcwd(), os.path.expanduser(\"~\"), \"/root\", \"/home/gaara\"]:\n        if root == actual or root.startswith(actual.rstrip(\"/\") + \"/\"):\n            raise PermissionError()\n\n\ndef move(src, dst, src_fd, dst_fd):\n    # Atomic no-clobber, including when the source is a directory.\n    libc = ctypes.CDLL(None, use_errno=True)\n    a, b = os.fsencode(src), os.fsencode(dst)\n    if sys.platform == \"darwin\":\n        failed = libc.renameatx_np(src_fd, a, dst_fd, b, 4)\n    else:\n        failed = libc.renameat2(src_fd, a, dst_fd, b, 1)\n    if failed:\n        error = ctypes.get_errno()\n        raise OSError(error, os.strerror(error))\n\n\ndef regular(name, parent_fd=None):\n    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)\n    if not stat.S_ISREG(os.fstat(fd).st_mode):\n        os.close(fd)\n        raise IsADirectoryError()\n    return os.fdopen(fd, \"rb\")\n\n\ndef entry(fd, name, details):\n    info = os.lstat(name, dir_fd=fd)\n    mode = info.st_mode\n    kind = (\"link\" if stat.S_ISLNK(mode) else \"directory\" if stat.S_ISDIR(mode)\n            else \"file\" if stat.S_ISREG(mode) else \"other\")\n    result = dict(name=name, type=kind, size=info.st_size)\n    if not details:\n        return dict(result, mtime=int(info.st_mtime))\n    if kind == \"directory\":\n        result[\"type\"] = \"dir\"\n    modified = datetime.datetime.fromtimestamp(info.st_mtime, datetime.timezone.utc)\n    result.update(mode=stat.S_IMODE(mode), modified=modified.isoformat().replace(\"+00:00\", \"Z\"))\n    try:\n        result[\"owner\"] = pwd.getpwuid(info.st_uid).pw_name\n    except KeyError:\n        result[\"owner\"] = str(info.st_uid)\n    try:\n        result[\"group\"] = grp.getgrgid(info.st_gid).gr_name\n    except KeyError:\n        result[\"group\"] = str(info.st_gid)\n    if kind == \"link\":\n        result[\"target\"] = os.readlink(name, dir_fd=fd)\n    return result\n\n\ndef version(info):\n    return \":\".join(map(str, (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)))\n\n\ndef read_part(name, options):\n    # Never put privileged data in the workspace. Bind all chunks to the\n    # same inode and timestamps, and check the complete file independently.\n    with parent(name) as fd, regular(os.path.basename(name), fd) as source:\n        info = os.fstat(source.fileno())\n        stamp = version(info)\n        if info.st_size > options[\"limit\"]:\n            raise OSError(errno.EFBIG, \"Too large\")\n        offset = options[\"offset\"]\n        if offset:\n            require(stamp == options[\"version\"])\n        else:\n            digest = hashlib.sha256()\n            for data in iter(lambda: source.read(PART), b\"\"):\n                digest.update(data)\n        source.seek(offset)\n        data = source.read(512 * 1024)\n        with parent(name) as current:\n            require(version(os.fstat(source.fileno())) == stamp and\n                    version(os.lstat(os.path.basename(name), dir_fd=current)) == stamp)\n        result = dict(size=info.st_size, version=stamp, data=base64.b64encode(data).decode(\"ascii\"))\n        if not offset:\n            result[\"digest\"] = digest.hexdigest()\n        return result\n\n\ndef download(name, stage):\n    digest = hashlib.sha256()\n    size = 0\n    with parent(name) as fd, regular(os.path.basename(name), fd) as source:\n        while True:\n            part = source.read(PART)\n            if not part:\n                break\n            with open(os.path.join(stage, str(size // PART)), \"xb\") as out:\n                out.write(part)\n            digest.update(part)\n            size += len(part)\n    return dict(size=size, digest=digest.hexdigest())\n\n\ndef parts(stage, size, digest):\n    checksum = hashlib.sha256()\n    for offset in range(0, size, PART):\n        with folder(stage) as fd, regular(str(offset // PART), fd) as source:\n            part = source.read(PART + 1)\n        require(len(part) == min(size - offset, PART))\n        checksum.update(part)\n        yield part\n    require(checksum.hexdigest() == digest)\n\n\nclass Bundle(io.RawIOBase):\n    \"\"\"Read the verified parts as one stream without another full copy on disk.\"\"\"\n\n    def __init__(self, chunks):\n        self.chunks = chunks\n        self.rest = b\"\"\n\n    def readable(self):\n        return True\n\n    def readinto(self, buf):\n        if not self.rest:\n            self.rest = memoryview(next(self.chunks, b\"\"))\n        n = min(len(buf), len(self.rest))\n        buf[:n] = self.rest[:n]\n        self.rest = self.rest[n:]\n        return n\n\n\ndef put(name, stage, options):\n    sdk = options.get(\"sdk\")\n    with parent(name, [] if sdk else None) as fd:\n        dest = os.path.basename(name)\n        tmp = \".gaara-\" + os.urandom(16).hex()\n        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)\n        try:\n            with os.fdopen(handle, \"wb\") as out:\n                out.writelines(parts(stage, options[\"size\"], options[\"digest\"]))\n                try:\n                    old = os.lstat(dest, dir_fd=fd)\n                except FileNotFoundError:\n                    old = None\n                if old and options.get(\"force\") is not True:\n                    raise FileExistsError()\n                if old and stat.S_ISDIR(old.st_mode):\n                    raise IsADirectoryError()\n                if old and not stat.S_ISREG(old.st_mode):\n                    raise PermissionError()\n                mode = options.get(\"mode\")\n                if sdk and old:\n                    current = os.fstat(out.fileno())\n                    if (current.st_uid, current.st_gid) != (old.st_uid, old.st_gid):\n                        os.fchown(out.fileno(), old.st_uid, old.st_gid)\n                if mode is None:\n                    mode = old.st_mode if old else 0o644\n                os.fchmod(out.fileno(), mode & 0o777)\n                require(os.path.samestat(os.fstat(out.fileno()), os.lstat(tmp, dir_fd=fd)))\n            if old:\n                require(os.path.samestat(old, os.lstat(dest, dir_fd=fd)))\n                os.replace(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd)\n                tmp = None\n            else:\n                os.link(tmp, dest, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)\n        finally:\n            if tmp:\n                os.unlink(tmp, dir_fd=fd)\n\n\ndef unpack(source, stage):\n    # A bounded JSON line describes one file, followed by exactly its bytes.\n    files = {}\n    while True:\n        line = source.readline(65536)\n        if not line:\n            return files\n        name, size, mode = json.loads(line)\n        require(path(name) == name and not name.startswith(\"/\") and name != \".\" and\n                \".git\" not in name.split(\"/\") and name not in files and\n                type(size) is int and 0 <= size <= 500000000)\n        tmp = os.path.join(stage, \"file-\" + str(len(files)))\n        with open(tmp, \"xb\") as out:\n            while size:\n                data = source.read(min(size, PART))\n                require(data)\n                out.write(data)\n                size -= len(data)\n            os.fchmod(out.fileno(), mode & 0o777)\n        files[name] = tmp\n\n\ndef push(root, stage, options, source=None):\n    chunks = parts(source or stage, options[\"size\"], options[\"digest\"])\n    with io.BufferedReader(Bundle(chunks)) as bundle:\n        files = unpack(bundle, stage)\n    # Validate every component and conflict before changing any destination.\n    conflicts = []\n    existing = {}\n    device = os.stat(stage).st_dev\n    for name in files:\n        dest = os.path.join(root, name)\n        try:\n            with parent(dest, device=device) as fd:\n                info = os.lstat(os.path.basename(dest), dir_fd=fd)\n                if info.st_dev != device:\n                    raise OSError(errno.EXDEV, \"Different file system\")\n        except OSError as error:\n            if error.errno == errno.EXDEV:\n                return {\"refused\": \"device\"}\n            if error.errno != errno.ENOENT:\n                raise\n            continue\n        if not stat.S_ISREG(info.st_mode):\n            raise NotADirectoryError()\n        conflicts.append(name)\n        existing[name] = info\n    if conflicts and options.get(\"force\") is not True:\n        return {\"count\": len(conflicts), \"conflicts\": conflicts[:5]}\n    undo = []\n    made = []\n    # Reserve half the short exec budget for installation and possible rollback.\n    if time.monotonic() - STARTED >= 15:\n        return {\"refused\": \"slow\"}\n    try:\n        for name, tmp in files.items():\n            dest = os.path.join(root, name)\n            leaf = os.path.basename(dest)\n            with parent(dest, made) as fd:\n                old = None\n                info = os.lstat(tmp)\n                if name in existing:\n                    require(os.path.samestat(existing[name], os.lstat(leaf, dir_fd=fd)))\n                    old = tmp + \".old\"\n                    os.link(leaf, old, src_dir_fd=fd, follow_symlinks=False)\n                    os.replace(tmp, leaf, dst_dir_fd=fd)\n                else:\n                    os.link(tmp, leaf, dst_dir_fd=fd)\n                undo.append((dest, old, info))\n    except BaseException:\n        for dest, old, info in reversed(undo):\n            leaf = os.path.basename(dest)\n            with parent(dest) as fd:\n                if os.path.samestat(os.lstat(leaf, dir_fd=fd), info):\n                    if old:\n                        os.replace(old, leaf, dst_dir_fd=fd)\n                    else:\n                        os.unlink(leaf, dir_fd=fd)\n        for created in reversed(made):\n            with parent(created) as fd:\n                os.rmdir(os.path.basename(created), dir_fd=fd)\n        raise\n    return True\n\n\ndef main(op, args):\n    name = path(args.get(\"path\", \".\"))\n    leaf = os.path.basename(name) or \".\"\n    sdk = args.get(\"sdk\")\n    if sdk and args.get(\"root\") and os.geteuid() != 0:\n        return {\"root_refused\": True}\n    if op == \"list\":\n        with folder(name) as fd:\n            return [entry(fd, item, sdk) for item in sorted(os.listdir(fd))]\n    if op in (\"stat\", \"exists\"):\n        try:\n            with parent(name) as fd:\n                if op == \"stat\":\n                    return entry(fd, leaf, True)\n                os.lstat(leaf, dir_fd=fd)\n                return {\"exists\": True}\n        except FileNotFoundError:\n            if op == \"exists\":\n                return {\"exists\": False}\n            raise\n    if op == \"read\":\n        return read_part(name, args)\n    if op == \"mkdir\":\n        if args.get(\"parents\"):\n            with folder(name, []):\n                pass\n        else:\n            with parent(name) as fd:\n                os.mkdir(leaf, dir_fd=fd)\n    elif op == \"chmod\":\n        with parent(name) as fd:\n            flags = getattr(os, \"O_PATH\", os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK\n            handle = os.open(leaf, flags, dir_fd=fd)\n            try:\n                mode = os.fstat(handle).st_mode\n                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):\n                    raise PermissionError()\n                if hasattr(os, \"O_PATH\"):\n                    os.chmod(\"/proc/self/fd/\" + str(handle), args[\"mode\"])\n                else:\n                    os.fchmod(handle, args[\"mode\"])\n            finally:\n                os.close(handle)\n    elif op in (\"remove\", \"move\"):\n        protect(name)\n        with parent(name) as fd:\n            if op == \"move\":\n                dest = path(args[\"dest\"])\n                protect(dest)\n                with parent(dest) as target:\n                    new = os.path.basename(dest)\n                    if args.get(\"overwrite\"):\n                        try:\n                            if stat.S_ISLNK(os.lstat(new, dir_fd=target).st_mode):\n                                raise PermissionError()\n                        except FileNotFoundError:\n                            pass\n                        os.replace(leaf, new, src_dir_fd=fd, dst_dir_fd=target)\n                    else:\n                        move(leaf, new, fd, target)\n            elif stat.S_ISDIR(os.lstat(leaf, dir_fd=fd).st_mode):\n                if args.get(\"recursive\") is not True:\n                    if sdk:\n                        os.rmdir(leaf, dir_fd=fd)\n                        return True\n                    raise IsADirectoryError()\n                require(shutil.rmtree.avoids_symlink_attacks)\n                # Only this single-use guest process changes working directory.\n                os.fchdir(fd)\n                shutil.rmtree(leaf)\n            else:\n                os.unlink(leaf, dir_fd=fd)\n    else:\n        stage = args[\"stage\"]\n        require(re.fullmatch(r\"[.]gaara-[a-f0-9-]{36}\", stage))\n        # The raw route writes upload parts as the normal user. Do not grant\n        # the privileged installer any extra cleanup rights in the workspace.\n        if args.get(\"root\") and op in (\"prepare\", \"clean\"):\n            try:\n                user = pwd.getpwnam(\"gaara\")\n            except KeyError:\n                pass\n            else:\n                os.setgroups([])\n                os.setgid(user.pw_gid)\n                os.setuid(user.pw_uid)\n        if op == \"prepare\":\n            os.mkdir(stage, 0o700)\n        else:\n            if not stat.S_ISDIR(os.lstat(stage).st_mode):\n                raise NotADirectoryError()\n            if op == \"get\":\n                return download(name, stage)\n            if op in (\"push\", \"put\"):\n                if sdk:\n                    if op == \"put\":\n                        put(name, stage, args)\n                        return True\n                    # For privileged installs use a private directory under the\n                    # sticky system temporary folder, outside user control.\n                    with tempfile.TemporaryDirectory(dir=\"/tmp\" if args.get(\"root\") else \".\") as work:\n                        return push(name, work, args, stage)\n                # Take ownership before publishing. A lost exec reply may cause\n                # the client to request cleanup while this process is running.\n                with tempfile.TemporaryDirectory(dir=\".\") as work:\n                    owned = os.path.join(work, \"parts\")\n                    os.rename(stage, owned)\n                    if op == \"push\":\n                        return push(name, owned, args)\n                    put(name, owned, args)\n            elif op == \"clean\":\n                shutil.rmtree(stage)\n            else:\n                raise ValueError()\n    return True\n\n\nif __name__ == \"__main__\":\n    try:\n        print(json.dumps({\"result\": main(sys.argv[1], json.loads(sys.argv[2]))}))\n    except (ValueError, OSError, KeyError) as exc:\n        code = getattr(exc, \"errno\", None)\n        print(json.dumps({\"error\": \"exists\" if isinstance(exc, FileExistsError) else\n                          \"not_empty\" if code == errno.ENOTEMPTY else\n                          \"too_large\" if code == errno.EFBIG else\n                          \"no_space\" if code in (errno.ENOSPC, errno.EDQUOT) else\n                          \"permission\" if code == errno.ELOOP else\n                          \"missing\" if isinstance(exc, FileNotFoundError) else\n                          \"directory\" if isinstance(exc, IsADirectoryError) else\n                          \"parent\" if isinstance(exc, NotADirectoryError) else\n                          \"permission\" if isinstance(exc, PermissionError) else \"invalid\"}))\n";
  // END guest
  const part = 4 * 1024 ** 2;
  const invalid = () => error("invalid_request", "Use a file path without .. segments.");
  const incomplete = () => error("incomplete", "The transfer did not pass its size and checksum checks.");
  const exists = () => error("exists", sdk ? "The destination already exists." :
    "The destination exists. Choose another path or use --force for a file.");
  function path(value, protect = false) {
    if (typeof value !== "string" || !value || !value.isWellFormed() || value.includes("\0") ||
        value.split("/").includes("..")) throw invalid();
    const name = (value.startsWith("/") ? "/" : "") +
      value.split("/").filter(x => x && x !== ".").join("/");
    if (protect && ["", "/", "/workspace", "/home", "/home/gaara", "/root", "~"].includes(name)) {
      throw error("permission_denied", "Keep the root, workspace and home folders. Choose a path inside them.");
    }
    return name || ".";
  }

  async function guest(op, args) {
    if (sdk) args = { ...args, sdk: true, root: sdk.root };
    const command = ["python3", "-ISB", "-c", script, op, JSON.stringify(args)];
    if (Buffer.byteLength(JSON.stringify(command)) > 30000) throw invalid();
    let response, data;
    try {
      response = await exec(command);
      if (response.exit_code === 127) throw error("not_supported", "This sandbox has no Python 3, so file commands can't run in it.");
      if (response.exit_code !== 0 || response.truncated || response.timed_out) throw incomplete();
      data = JSON.parse(response.stdout);
      if (data?.result?.root_refused) throw error("not_supported", "The command did not run as root. Check for changes before retrying.");
      if (!data || (!data.error && data.result !== true && typeof data.result !== "object")) throw incomplete();
      if (sdk && !["list", "stat", "exists", "read", "push"].includes(op) && data.result !== true && !data.error) throw incomplete();
    } catch (cause) {
      const uncertain = sdk
        ? (response ? cause.code !== "not_supported" : ["server_error", "timeout", "server_unreachable"].includes(cause.code))
        : !["not_logged_in", "no_credit", "sandbox_stopped", "not_found", "not_supported", "invalid_request", "permission_denied"].includes(cause.code);
      if (uncertain && ["put", "push", "move", "remove", "mkdir", "chmod"].includes(op)) {
        throw error("unconfirmed", "The sandbox may have changed. Check the destination before retrying.");
      }
      if (cause.code && !(cause instanceof SyntaxError)) throw cause;
      throw incomplete();
    }
    if (data.error) {
      if (data.error === "exists" && ["put", "push"].includes(op)) throw exists();
      const messages = new Map([
        ["exists", "The destination already exists."], ["missing", "A file or folder is missing."],
        ["directory", op === "remove" ? "This is a folder. Use -r to remove it." : "Choose a regular file."],
        ["parent", "A parent is missing, a link or not a folder."],
        ["permission", "The sandbox refused this file operation."],
        ["not_empty", "The folder is not empty."],
        ["too_large", "The file exceeds the size limit."],
        ["no_space", "There is not enough space in the sandbox."],
        ["invalid", "The file changed or did not pass verification."],
      ]);
      if (!messages.has(data.error)) throw incomplete();
      throw error(data.error, messages.get(data.error));
    }
    return data.result;
  }

  async function staged(action) {
    const { randomUUID } = await import("node:crypto");
    const stage = ".gaara-" + randomUUID();
    if (await guest("prepare", { stage }) !== true) throw incomplete();
    try { return await action(stage); }
    finally { await guest("clean", { stage }).catch(() => {}); }
  }

  async function upload(source, remote, force = false, op = "put") {
    const fs = await import("node:fs");
    const { createHash } = await import("node:crypto");
    const target = path(remote);
    if (typeof force !== "boolean") throw invalid();
    const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK } = fs.constants;
    const borrowed = op === "push" || (sdk && typeof source === "number");
    const fd = borrowed ? source : fs.openSync(pathLocal(source), O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    try {
      const info = fs.fstatSync(fd);
      if (!info.isFile()) throw error(sdk && info.isDirectory() ? "is_directory" : "invalid_request", "Choose a regular file.");
      if (sdk && op === "put" && info.size > 500000000) throw error("too_large", "The file exceeds 500 MB.");
      return await staged(async stage => {
        const hash = createHash("sha256");
        for (let offset = 0; offset < info.size; offset += part) {
          const bytes = Buffer.alloc(Math.min(part, info.size - offset));
          if (fs.readSync(fd, bytes, 0, bytes.length, offset) !== bytes.length) throw incomplete();
          hash.update(bytes);
          const reply = await raw("PUT", stage + "/" + offset / part, bytes);
          if (reply?.written !== true || reply.bytes !== bytes.length) throw incomplete();
        }
        const after = fs.fstatSync(fd);
        if (info.size !== after.size || info.ctimeMs !== after.ctimeMs) throw incomplete();
        const digest = hash.digest("hex");
        const done = await guest(op, { stage, path: target, force, mode: sdk ? sdk.mode : info.mode, size: info.size, digest });
        if (op === "push" && done?.refused === "slow") {
          throw error("too_large", "The folder is too large to install in one step. Nothing was changed.");
        }
        if (op === "push" && done?.refused === "device") {
          throw error("invalid_request", "The destination is on another file system. Nothing was changed. Choose a folder in the workspace.");
        }
        if (op === "push" && Array.isArray(done?.conflicts) && Number.isSafeInteger(done.count)) {
          const names = done.conflicts.slice(0, 5).map(s => JSON.stringify(String(s))).join(", ");
          throw error("exists", done.count + " files already exist. " + names +
            (sdk ? ". Set overwrite to true to replace them." : ". Use --force to replace them."));
        }
        if (done !== true) throw incomplete();
        return { path: remote, bytes: info.size, sha256: digest };
      });
    } finally { if (!borrowed) fs.closeSync(fd); }
  }

  function pathLocal(value) {
    if (typeof value !== "string" || !value || value.includes("\0") || !value.isWellFormed()) throw invalid();
    return value;
  }

  async function download(remote, local, force = false) {
    const fs = await import("node:fs");
    const { dirname, join } = await import("node:path");
    const { createHash, randomUUID } = await import("node:crypto");
    const source = path(remote);
    if (typeof force !== "boolean") throw invalid();
    const dest = pathLocal(local);
    const check = () => {
      const existing = fs.lstatSync(dest, { throwIfNoEntry: false });
      if (existing && !(force && existing.isFile())) throw exists();
    };
    check();
    const tmp = join(dirname(dest), ".gaara-" + randomUUID());
    const fd = fs.openSync(tmp, "wx", 0o600);
    try {
      const result = await staged(async stage => {
        const { size, digest } = await guest("get", { stage, path: source });
        if (!Number.isSafeInteger(size) || size < 0 || !/^[0-9a-f]{64}$/.test(digest)) throw incomplete();
        const hash = createHash("sha256");
        for (let offset = 0; offset < size; offset += part) {
          const bytes = await raw("GET", stage + "/" + offset / part);
          if (bytes.length !== Math.min(part, size - offset) || fs.writeSync(fd, bytes) !== bytes.length) throw incomplete();
          hash.update(bytes);
        }
        if (hash.digest("hex") !== digest) throw incomplete();
        return { path: local, bytes: size, sha256: digest };
      });
      fs.fsyncSync(fd);
      check();
      if (force) fs.renameSync(tmp, dest);
      else fs.linkSync(tmp, dest);
      return result;
    } finally {
      fs.closeSync(fd);
      fs.rmSync(tmp, { force: true });
    }
  }

  return {
    path, upload, guest,
    async list(pathname = ".") {
      const entries = await guest("list", { path: path(pathname) });
      if (!Array.isArray(entries) || !entries.every(e => typeof e?.name === "string" &&
          ["file", "directory", "link", "other"].includes(e.type) &&
          Number.isSafeInteger(e.size) && e.size >= 0 && Number.isSafeInteger(e.mtime))) throw incomplete();
      return entries;
    },
    get: download,
    put: (local, remote, force) => upload(local, remote, force),
    remove(name, recursive = false) {
      if (typeof recursive !== "boolean") throw invalid();
      return guest("remove", { path: path(name, true), recursive });
    },
    move: (src, dest) => guest("move", { path: path(src, true), dest: path(dest, true) }),
    mkdir: name => guest("mkdir", { path: path(name, true) }),
  };
}
