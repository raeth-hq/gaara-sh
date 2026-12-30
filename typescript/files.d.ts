export interface FileOptions {
  /** Run the sandbox helper as root. Defaults to the regular sandbox user. */
  root?: boolean;
}
export interface FileEntry {
  name: string;
  type: "file" | "dir" | "link" | "other";
  size: number;
  mode: number;
  modified: string;
  owner: string;
  group: string;
  target?: string;
}
export interface FileTransfer {
  path: string;
  bytes: number;
  sha256: string;
}
export interface PushOptions extends FileOptions {
  path?: string;
  dryRun?: boolean;
  includeSecrets?: boolean;
  overwrite?: boolean;
}
export interface PushResult {
  files: string[];
  bytes: number;
  skipped: { name: string; reason: string }[];
  secrets: string[];
}
export interface Files {
  read(path: string): Promise<string>;
  write(path: string, content: string | Uint8Array): Promise<{ written: true; path: string; bytes: number }>;
  readBytes(path: string, options?: FileOptions): Promise<Uint8Array>;
  list(path?: string, options?: FileOptions): Promise<FileEntry[]>;
  stat(path: string, options?: FileOptions): Promise<FileEntry>;
  exists(path: string, options?: FileOptions): Promise<boolean>;
  mkdir(path: string, options?: FileOptions & { parents?: boolean }): Promise<void>;
  remove(path: string, options?: FileOptions & { recursive?: boolean }): Promise<void>;
  move(src: string, dest: string, options?: FileOptions & { overwrite?: boolean }): Promise<void>;
  chmod(path: string, mode: number, options?: FileOptions): Promise<void>;
  upload(local: string | Uint8Array | AsyncIterable<Uint8Array | string>, path: string,
    options?: FileOptions & { overwrite?: boolean; mode?: number | null }): Promise<FileTransfer>;
  download(path: string, local: string, options?: FileOptions & { overwrite?: boolean }): Promise<FileTransfer>;
  push(folder: string, options?: PushOptions): Promise<PushResult>;
}
