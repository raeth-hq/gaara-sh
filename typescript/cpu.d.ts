import { GaaraError } from "./index.js";
import type { Readable } from "node:stream";
import type { Buffer } from "node:buffer";

export class GaaraSandboxError extends GaaraError {
  constructor(message: string, statusCode?: number, code?: string);
  readonly statusCode?: number;
}
export class GaaraNotFoundError extends GaaraSandboxError {}
export class GaaraAuthenticationError extends GaaraSandboxError {}
export class GaaraForbiddenError extends GaaraSandboxError {}
export class GaaraPlanRequiredError extends GaaraForbiddenError {}
export class GaaraRateLimitError extends GaaraSandboxError {}
export class GaaraConflictError extends GaaraSandboxError {}
export class GaaraBadRequestError extends GaaraSandboxError {}
export class GaaraValidationError extends GaaraBadRequestError {}
export class GaaraTimeoutError extends GaaraSandboxError {}
export class GaaraConnectionError extends GaaraSandboxError {}
export class GaaraInternalServerError extends GaaraSandboxError {}
export class GaaraServiceUnavailableError extends GaaraSandboxError {}
export class GaaraFileNotFoundError extends GaaraNotFoundError {}
export class GaaraFileAccessDeniedError extends GaaraForbiddenError {}
export class GaaraInvalidFilePathError extends GaaraBadRequestError {}
export class GaaraFileReadFailedError extends GaaraInternalServerError {}
export class GaaraProcessExecutionTimeoutError extends GaaraTimeoutError {}
export class GaaraProcessNotFoundError extends GaaraNotFoundError {}
export class GaaraGoneError extends GaaraSandboxError {}
export class GaaraSessionEndedError extends GaaraGoneError {}
export class GaaraCommandAlreadyCompletedError extends GaaraGoneError {}
type Fields = Record<string, string>;
type Language = "python" | "javascript" | "typescript";
export const CodeLanguage: { readonly PYTHON: "python"; readonly JAVASCRIPT: "javascript"; readonly TYPESCRIPT: "typescript" };
export const SandboxState: { readonly STARTED: "started"; readonly STOPPED: "stopped"; readonly STARTING: "starting";
  readonly STOPPING: "stopping"; readonly DELETED: "deleted"; readonly ERROR: "error" };
export type SandboxState = typeof SandboxState[keyof typeof SandboxState];
export class Config {
  constructor(options?: Config);
  apiKey?: string; target?: string; connectionPoolMaxsize?: number; requestTimeout?: number; otelEnabled?: boolean;
}
export class Resources {
  constructor(options?: Resources);
  cpu?: number; memory?: number; disk?: number;
  cpuPerNode?: number[]; memoryPerNode?: number[]; diskPerNode?: number[];
}
export type CreateSandboxResources = Resources;
export class Image {
  constructor(name: string);
  static base(name: string): Image;
  static debianSlim(version?: string): Image;
  static fromDockerfile(...args: unknown[]): never;
  pipInstall(...args: unknown[]): never;
  runCommands(...args: unknown[]): never;
}
export class CreateSandboxBaseParams {
  constructor(options?: CreateSandboxBaseParams);
  name?: string; language?: Language; resources?: Resources; user?: string; target?: string;
  envVars?: Fields; labels?: Fields; public?: boolean; ephemeral?: boolean; timeout?: number; signal?: AbortSignal;
  networkBlockAll?: boolean; networkAllowList?: string; domainAllowList?: string; volumes?: unknown[];
  autoStopInterval?: number; autoDeleteInterval?: number; autoArchiveInterval?: number; ttlMinutes?: number;
}
export class CreateSandboxFromSnapshotParams extends CreateSandboxBaseParams {
  constructor(options?: CreateSandboxFromSnapshotParams);
  snapshot?: string;
}
export class CreateSandboxFromImageParams extends CreateSandboxBaseParams {
  constructor(options?: CreateSandboxFromImageParams);
  image?: Image | string;
}
export class ListSandboxesQuery {
  constructor(options?: ListSandboxesQuery);
  id?: string; name?: string; labels?: Fields; states?: string[]; limit?: number; isPublic?: boolean;
  minCpu?: number; maxCpu?: number; minMemoryGiB?: number; maxMemoryGiB?: number; minDiskGiB?: number; maxDiskGiB?: number;
}
export interface Snapshot {
  readonly id: string; readonly name: string; readonly sourceId: string; readonly sourceName: string;
  readonly createdAt: string; readonly size: string; readonly diskGb: number; readonly bytesUsed: number;
  readonly internet?: boolean;
}
export interface PaginatedSnapshots { page: number; totalPages: number; items: Snapshot[]; total: number }
export interface ListSnapshotsQuery { page?: number; limit?: number; sourceSandboxId?: string }
export interface ForkSandboxParams { name?: string; signal?: AbortSignal }
export class SnapshotService {
  constructor(client: Client);
  get(name: string): Promise<Snapshot>;
  list(query?: ListSnapshotsQuery): Promise<PaginatedSnapshots>;
  list(page?: number, limit?: number): Promise<PaginatedSnapshots>;
  delete(snapshot: Snapshot | string): Promise<void>;
  create(...args: unknown[]): Promise<never>;
  activate(...args: unknown[]): Promise<never>;
}
export class Client {
  constructor(config?: Config);
  readonly v0: Client;
  readonly snapshot: SnapshotService;
  create(params?: CreateSandboxFromSnapshotParams | CreateSandboxFromImageParams,
    options?: { timeout?: number; signal?: AbortSignal; onSnapshotCreateLogs?: (chunk: string) => void }): Promise<Sandbox>;
  get(sandboxIdOrName: string): Promise<Sandbox>;
  list(query?: ListSandboxesQuery): AsyncIterableIterator<Sandbox>;
  start(sandbox: Sandbox, timeout?: number): Promise<void>;
  stop(sandbox: Sandbox): Promise<void>;
  delete(sandbox: Sandbox, timeout?: number, wait?: boolean): Promise<void>;
  [Symbol.asyncDispose](): Promise<void>;
}
export class Sandbox {
  private constructor();
  readonly id: string; readonly name: string; readonly state: string; readonly language?: Language;
  readonly cpu?: number; readonly memory?: number; readonly disk?: number;
  readonly public: boolean; readonly user: string; readonly labels: Fields; readonly env: never; readonly envVars: never;
  readonly networkBlockAll: boolean | undefined; readonly snapshot?: string;
  createSnapshot(name: string, timeout?: number, includeMemory?: boolean): Promise<void>;
  fork(params?: ForkSandboxParams, timeout?: number): Promise<Sandbox>;
  readonly autoStopInterval?: number; readonly autoDeleteInterval: number;
  readonly process: Process; readonly fs: FileSystem; readonly git: Git; readonly computerUse: ComputerUse;
  refreshData(): Promise<void>;
  start(timeout?: number): Promise<void>;
  stop(timeout?: number, force?: boolean): Promise<void>;
  delete(timeout?: number, wait?: boolean): Promise<void>;
  waitUntilStarted(timeout?: number): Promise<void>;
  waitUntilStopped(timeout?: number): Promise<void>;
  updateEnv(env: Fields, options?: { unset?: string[] }): Promise<void>;
  setLabels(labels: Fields): Promise<Fields>;
  setTtl(ttlMinutes: number): Promise<void>;
  setAutoDeleteInterval(interval: number): Promise<void>;
  setAutostopInterval(interval: number): Promise<void>;
  setAutoArchiveInterval(interval: number): Promise<void>;
  getWorkDir(): Promise<string>;
  getUserHomeDir(): Promise<string>;
  getUserRootDir(): Promise<string>;
  createSshAccess(...args: unknown[]): Promise<never>;
  getPreviewLink(...args: unknown[]): Promise<never>;
  resize(...args: unknown[]): Promise<never>;
}
export interface ExecuteResponse {
  exitCode: number; result: string; stderr: string; artifacts: { stdout: string; readonly charts: never };
}
export interface CodeRunParams { argv?: string[]; env?: Fields }
export interface SessionExecuteRequest { command: string; runAsync?: boolean; suppressInputEcho?: boolean }
export interface SessionCommandLogsResponse { stdout: string; stderr: string; output: string; exitCode?: number }
export interface SessionExecuteResponse extends Partial<SessionCommandLogsResponse> { cmdId: string }
export interface Command { id: string; command: string; exitCode?: number }
export interface Session { sessionId: string; commands: Command[] }
export interface PtySessionInfo { id: string; cwd: string; cols: number; rows: number; active: boolean; createdAt: Date; exitCode?: number }
export interface PtyConnectOptions { onData?: (data: Uint8Array) => void }
export interface PtyCreateOptions extends PtyConnectOptions { id?: string; cwd?: string; envs?: Fields; cols?: number; rows?: number }
export interface PtyHandle {
  readonly id: string; readonly isConnected: boolean; readonly exitCode?: number;
  sendInput(value: string | Uint8Array): Promise<void>;
  resize(cols: number, rows: number): Promise<void>;
  disconnect(): Promise<void>; kill(): Promise<void>;
  waitForConnection(): Promise<void>; wait(): Promise<{ exitCode: number }>;
}
export class Process {
  private constructor();
  executeCommand(command: string, cwd?: string, env?: Fields, timeout?: number): Promise<ExecuteResponse>;
  codeRun(code: string, params?: CodeRunParams, timeout?: number): Promise<ExecuteResponse>;
  createSession(id: string): Promise<void>;
  getSession(id: string): Promise<Session>;
  listSessions(): Promise<Session[]>;
  deleteSession(id: string): Promise<void>;
  executeSessionCommand(id: string, req: SessionExecuteRequest, timeout?: number): Promise<SessionExecuteResponse>;
  getSessionCommand(id: string, cmd: string): Promise<Command>;
  getSessionCommandLogs(id: string, cmd: string): Promise<SessionCommandLogsResponse>;
  getSessionCommandLogs(id: string, cmd: string, onStdout: (data: string) => void, onStderr: (data: string) => void): Promise<void>;
  sendSessionCommandInput(id: string, cmd: string, data: string): Promise<void>;
  createPty(options?: PtyCreateOptions): Promise<PtyHandle>;
  connectPty(id: string, options?: PtyConnectOptions): Promise<PtyHandle>;
  getPtySessionInfo(id: string): Promise<PtySessionInfo>;
  listPtySessions(): Promise<PtySessionInfo[]>;
  resizePtySession(id: string, cols: number, rows: number): Promise<PtySessionInfo>;
  killPtySession(id: string): Promise<void>;
}
export interface FileInfo {
  name: string; path: string; isDir: boolean; size: number; modTime: string; mode: number;
  permissions: string; owner: string; group: string;
}
export interface FileUpload { source: Uint8Array | string; destination: string }
export interface FileDownloadRequest { source: string; destination?: string }
export interface FileDownloadResponse { source: string; result?: string | Buffer; error?: string; errorDetails?: { code: string } }
export interface FilePermissionsParams { owner?: string; group?: string; mode?: string }
export interface UploadProgress { bytesSent: number }
export interface DownloadProgress { bytesReceived: number; totalBytes: number }
export interface UploadStreamOptions { timeout?: number; signal?: AbortSignal; onProgress?: (p: UploadProgress) => void }
export interface DownloadStreamOptions { timeout?: number; signal?: AbortSignal; onProgress?: (p: DownloadProgress) => void }
export interface Match { file: string; line: number; content: string }
export interface ReplaceResult { file: string; success: boolean; error?: string }
export interface SearchFilesResponse { files: string[] }
export class FileSystem {
  private constructor();
  uploadFile(source: string | Uint8Array, remotePath: string, timeout?: number): Promise<void>;
  downloadFile(path: string, timeout?: number): Promise<Buffer>;
  downloadFile(path: string, localPath: string, timeout?: number): Promise<void>;
  uploadFiles(files: FileUpload[], timeout?: number): Promise<void>;
  downloadFiles(files: FileDownloadRequest[], timeout?: number): Promise<FileDownloadResponse[]>;
  uploadFileStream(source: string | Uint8Array | AsyncIterable<Uint8Array | string>, path: string, options?: UploadStreamOptions): Promise<void>;
  downloadFileStream(path: string, options?: number | DownloadStreamOptions): Promise<Readable>;
  createFolder(path: string, mode: string): Promise<void>;
  deleteFile(path: string, recursive?: boolean): Promise<void>;
  moveFiles(source: string, destination: string): Promise<void>;
  setFilePermissions(path: string, permissions: FilePermissionsParams): Promise<void>;
  getFileDetails(path: string): Promise<FileInfo>;
  listFiles(path: string, options?: { depth?: number }): Promise<FileInfo[]>;
  searchFiles(path: string, pattern: string, timeout?: number): Promise<SearchFilesResponse>;
  findFiles(path: string, pattern: string, timeout?: number): Promise<Match[]>;
  replaceInFiles(files: string[], pattern: string, newValue: string, timeout?: number): Promise<ReplaceResult[]>;
}
export interface GitStatus {
  currentBranch: string; fileStatus: { name: string; staging: string; worktree: string; extra: string }[];
  ahead: number; behind: number; branchPublished: boolean;
}
export class Git {
  private constructor();
  clone(url: string, path: string, branch?: string, commitId?: string, username?: string, password?: string,
    insecureSkipTls?: boolean, depth?: number, timeout?: number): Promise<void>;
  push(path: string, username?: string, password?: string, branch?: string, remote?: string, setUpstream?: boolean, timeout?: number): Promise<void>;
  pull(path: string, username?: string, password?: string, branch?: string, remote?: string, timeout?: number): Promise<void>;
  init(path: string, bare?: boolean, initialBranch?: string, timeout?: number): Promise<void>;
  add(path: string, files: string[], timeout?: number): Promise<void>;
  commit(path: string, message: string, author: string, email: string, allowEmpty?: boolean, timeout?: number): Promise<{ sha: string }>;
  branches(path: string, timeout?: number): Promise<{ branches: string[] }>;
  createBranch(path: string, name: string, timeout?: number): Promise<void>;
  checkoutBranch(path: string, branch: string, timeout?: number): Promise<void>;
  deleteBranch(path: string, name: string, timeout?: number): Promise<void>;
  status(path: string, timeout?: number): Promise<GitStatus>;
  reset(path: string, mode?: string, target?: string, files?: string[], timeout?: number): Promise<void>;
  restore(path: string, files: string[], staged?: boolean, worktree?: boolean, source?: string, timeout?: number): Promise<void>;
  remoteAdd(path: string, name: string, url: string, fetch?: boolean, overwrite?: boolean, timeout?: number): Promise<void>;
  remoteGet(path: string, name: string, timeout?: number): Promise<string | undefined>;
  remotes(path: string, timeout?: number): Promise<{ remotes: { name: string; url?: string }[] }>;
  setConfig(key: string, value: string, scope?: string, path?: string, timeout?: number): Promise<void>;
  getConfig(key: string, scope?: string, path?: string, timeout?: number): Promise<string | undefined>;
  configureUser(name: string, email: string, scope?: string, path?: string, timeout?: number): Promise<void>;
  dangerouslyAuthenticate(...args: unknown[]): Promise<never>;
}
export interface ScreenshotOptions { format?: "png" | "jpeg"; scale?: number; quality?: number; showCursor?: boolean }
export interface ScreenshotResponse { width: number; height: number; format: string; screenshot: string; data: string }
interface Point { x: number; y: number }
interface Display extends Point { width: number; height: number }
export interface ComputerUse {
  start(): Promise<{ message: string }>; stop(): Promise<{ message: string }>; getStatus(): Promise<{ status: "active" }>;
  mouse: {
    move(x: number, y: number): Promise<Point>;
    click(x: number, y: number, button?: string, double?: boolean, clicks?: number, modifiers?: string[]): Promise<Point & { success: boolean }>;
    drag(startX: number, startY: number, endX: number, endY: number, button?: string, modifiers?: string[]): Promise<{ success: boolean }>;
    scroll(x: number, y: number, direction: "up" | "down" | "left" | "right", amount?: number, modifiers?: string[]): Promise<boolean>;
  };
  keyboard: { type(text: string, delay?: number): Promise<void>; press(key: string, modifiers?: string[]): Promise<void>; hotkey(keys: string): Promise<void> };
  screenshot: { takeFullScreen(showCursor?: boolean): Promise<ScreenshotResponse>; takeCompressed(options?: ScreenshotOptions): Promise<ScreenshotResponse> };
  display: {
    getWindows(): Promise<{ count: number; windows: { title: string; readonly id: never }[] }>;
    getInfo(): Promise<{ primaryDisplay: Display; displays: Display[]; displayCount: number }>;
  };
}
