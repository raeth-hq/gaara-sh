// Shared with cli/push.mjs. Freeze and inspect the exact bytes that will leave this computer.
export async function pushFolder(files, folder, { path = ".", dryRun = false, includeSecrets = false, force = false } = {}, report, error) {
  const fs = await import("node:fs");
  const { join, resolve, relative, sep, isAbsolute, dirname } = await import("node:path");
  const { tmpdir } = await import("node:os");
  const { execFileSync } = await import("node:child_process");
  const dest = files.path(path);
  if (![force, includeSecrets, dryRun].every(v => typeof v === "boolean") ||
      typeof folder !== "string" || !folder || folder.includes("\0") || !folder.isWellFormed()) {
    throw error("invalid_request", "Supply a folder and boolean options.");
  }
  const root = fs.realpathSync(folder);
  if (!fs.statSync(root).isDirectory()) throw error("invalid_request", "Choose a local folder.");
  if (root.split(sep).some(s => s.toLowerCase() === ".git")) throw error("invalid_request", "Choose a folder outside .git.");
  const skip = [], names = [], secrets = [];
  const omit = (name, reason) => skip.push({ name, reason });
  function candidates() {
    let parent = root;
    for (;;) {
      if (fs.lstatSync(join(parent, ".git"), { throwIfNoEntry: false })) {
        try {
          const args = ["-c", "core.fsmonitor=false", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."];
          const out = execFileSync("git", args, { cwd: root, maxBuffer: 64 * 1024 ** 2, stdio: ["ignore", "pipe", "ignore"] });
          return [...new Set(new TextDecoder("utf-8", { fatal: true }).decode(out).split("\0").filter(Boolean))];
        } catch { throw error("invalid_request", "Could not check which files Git ignores. Nothing was sent."); }
      }
      if (dirname(parent) === parent) break;
      parent = dirname(parent);
    }
    const found = [];
    function walk(dir) {
      for (const item of fs.readdirSync(join(root, dir), { withFileTypes: true })) {
        if (item.name.toLowerCase() === ".git") continue;
        const name = dir ? dir + "/" + item.name : item.name;
        if (item.isDirectory()) walk(name);
        else found.push(name);
      }
    }
    walk("");
    return found;
  }
  const paths = new Set(candidates().filter(s => !s.toLowerCase().split("/").includes(".git")).sort());
  const sensitive = /^(?:\.env(?:[.-].*)?|\.ssh|\.aws|\.gnupg|\.gaara|\.netrc|\.npmrc|\.pypirc|\.git-credentials|(?:credentials|secrets?)(?:\.(?:json|ya?ml|toml|ini|txt|cfg|conf|properties|env))?|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?|.*\.(?:env|key|pem|p12|pfx|ppk|jks))$/i;
  const marker = /-----BEGIN [ A-Z0-9-]*PRIVATE KEY-----|PuTTY-User-Key-File-|(?<![\w-])(?:gaara_[0-9a-f]{48}|AKIA[A-Z0-9]{16}|gh[pousr]_\w{20,}|sk-[\w-]{20,})/;
  const tmp = fs.mkdtempSync(join(tmpdir(), "gaara-push-"));
  const bundle = join(tmp, "bundle");
  let total = 0;
  const tooLarge = () => error("too_large", "The folder exceeds 500 MB. Choose a smaller folder.");
  try {
    const out = fs.openSync(bundle, "wx+", 0o600);
    try {
      // Hold only the open descriptor. A killed client leaves no copy of the data.
      fs.unlinkSync(bundle);
      let position = 0;
      function append(data) {
        if (fs.writeSync(out, data, 0, data.length, position) !== data.length) throw error("incomplete", "Could not prepare the folder.");
        position += data.length;
      }
      for (const name of paths) {
        const source = resolve(root, name);
        if (relative(root, source).split(sep).join("/") !== name) throw error("invalid_request", "Invalid file name.");
        const entry = fs.lstatSync(source, { throwIfNoEntry: false });
        if (!entry) continue; // Deleted in the working tree.
        let real;
        try { real = fs.realpathSync(source); }
        catch { omit(name, "broken link"); continue; }
        const target = relative(root, real).split(sep).join("/");
        if (target === ".." || target.startsWith("../") || isAbsolute(target) || !paths.has(target)) {
          omit(name, "link outside the selected files");
          continue;
        }
        if (!fs.lstatSync(real).isFile()) { omit(name, "not a regular file"); continue; }
        let secret = [name, target].some(s => s.split("/").some(x => sensitive.test(x)));
        if (secret && !includeSecrets) { omit(name, "possible secret"); continue; }
        const fd = fs.openSync(real, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
        try {
          const info = fs.fstatSync(fd);
          if (!info.isFile() || fs.realpathSync(real) !== real) throw error("invalid_request", "A file changed while preparing the folder.");
          if (info.size > 500000000) throw tooLarge();
          const start = position;
          append(Buffer.from(JSON.stringify([name, info.size, info.mode & 0o777]) + "\n"));
          let tail = "";
          for (let left = info.size; left > 0;) {
            const part = Buffer.alloc(Math.min(512 * 1024, left));
            const n = fs.readSync(fd, part);
            if (n !== part.length) throw error("incomplete", "A file changed while preparing the folder.");
            const text = tail + part.toString("latin1");
            secret ||= marker.test(text);
            if (secret && !includeSecrets) break;
            tail = text.slice(-128);
            append(part);
            left -= n;
          }
          if (secret && !includeSecrets) {
            omit(name, "possible secret");
            position = start;
            fs.ftruncateSync(out, start);
            continue;
          }
          if (secret) secrets.push(name);
          total += info.size;
          if (total > 500000000) throw tooLarge();
          names.push(name);
        } finally { fs.closeSync(fd); }
      }
      const summary = { files: names, bytes: total, skipped: skip, secrets, dry_run: dryRun };
      report?.(summary);
      if (!dryRun && names.length) await files.upload(out, dest, force, "push");
      return summary;
    } finally { fs.closeSync(out); }
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
}
