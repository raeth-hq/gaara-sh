export function formatPrice(hourlyMicros: number): string;
import type { Commands } from "./commands.js";
export type { Commands, CommandOptions, StartOptions, CommandSummary, AttachedCommand, CommandHandle, CommandChunk, CommandStatus } from "./commands.js";
import type { Files } from "./files.js";
import type { Snapshot, Snapshots, ForkOptions } from "./snapshots.js";
export { Snapshot } from "./snapshots.js";
export type { Snapshots, SnapshotUsage, ForkOptions } from "./snapshots.js";
export type { Files, FileEntry, FileOptions, FileTransfer, PushResult, PushOptions } from "./files.js";

export type { Desktop, Picture, PictureOptions, DesktopResult } from "./desktop.js";
export interface GaaraOptions {
  apiKey?: string;
  url?: string;
  /** The name of an environment in the workspace of the API key. Defaults to GAARA_ENVIRONMENT. Without both, new sandboxes go to the default environment. */
  environment?: string;
}

export class GaaraError extends Error {
  constructor(code: string, message: string, retry_after?: number | null, limit?: number | null, retry_after_ms?: number | null);
  readonly code: string;
  readonly retry_after_ms: number | null;
  readonly reason: string | null;
  readonly window: string | null;
  readonly retry_after: number | null;
  readonly limit: number | string | null;
  readonly max?: number;
  readonly needed_micros?: number | null;
  readonly credit_micros?: number | null;
  readonly sandbox_id: string | null;
  /** Set when the error is about a command that ran, may have run or may still be running. */
  readonly command_id: string | null;
}

export type PauseMode = "standby" | "always-on";
export interface PauseOptions {
  mode?: PauseMode | "always";
  idleMinutes?: number;
}

export interface CreateOptions extends PauseOptions {
  signal?: AbortSignal;
  size?: string;
  fromSnapshot?: string;
  /** Set variables before the sandbox starts. Only their names are returned. */
  env?: Record<string, string>;
  /** Don't put secrets in labels. */
  labels?: Record<string, string>;
  /** Seconds from first start until deletion, from 30 to 86400. */
  timeout?: number;
  /** Idle seconds until deletion, from 60 to 86400. */
  idleTimeout?: number;
  internet?: boolean;
  /** With false, the gaara command inside the new sandbox isn't signed in. */
  gaaraSignIn?: boolean;
  /** Seconds until the sandbox stops, at least 60. It keeps its files. null turns this off. Omit to let Gaara choose. */
  autoStop?: number | null;
}

export interface SandboxInfo {
  gaara_sign_in?: boolean;
  from_snapshot_id?: string;
  forked_from?: string;
  env_names?: string[];
  labels?: Record<string, string>;
  expires_at?: string | null;
  idle_timeout?: number | null;
  idle_expires_at?: string | null;
  end_reason?: string | null;
  internet?: boolean;
  charged_since?: number | string | null;
  queue_position?: number | null;
  stop_reason?: string | null;
  auto_stop?: number | null;
  run_until?: string | null;
  pause_reason?: string | null;
  stops_at?: string | null;
  stops_in?: number | null;
  stopped_at?: string | null;
  ends_at?: string | null;
  ends_in?: number | null;
  can_restart?: boolean;
  user?: "gaara" | "root";
  id: string;
  name: string;
  state: string;
  size?: string;
  vcpu?: number;
  memory_mb?: number;
  disk_gb?: number;
  cost_micros?: number;
  hourly_micros?: number;
  add_micros?: number;
  created_at?: number;
  active_ms?: number;
  mode?: PauseMode;
  idle_minutes?: number;
  pause_modes?: PauseMode[];
}

export interface CommandResult {
  user?: "gaara" | "root";
  command_id: string;
  exit_code: number;
  stdout: string;
  stderr: string;
  timed_out: boolean;
  truncated: boolean;
  duration_ms?: number;
  wake_ms?: number | null;
}

export class Sandbox {
  private constructor();
  readonly info: SandboxInfo;
  readonly id: string;
  readonly name: string;
  readonly state: string;
  readonly size?: string;
  readonly chargedSince?: number | string | null;
  readonly queuePosition?: number | null;
  readonly stopReason?: string | null;
  readonly canRestart?: boolean;
  /** Seconds that each start gives, or null if the sandbox doesn't stop by itself. */
  readonly autoStop?: number | null;
  readonly runUntil?: string | null;
  readonly pauseReason?: string | null;
  readonly stopsAt?: string | null;
  /** Seconds left when this information was read. Read again with client.get(). */
  readonly stopsIn?: number | null;
  readonly stoppedAt?: string | null;
  /** From then on the sandbox can't run, and it is deleted with its files. Nothing moves this time. */
  readonly endsAt?: string | null;
  readonly endsIn?: number | null;
  readonly mode?: PauseMode;
  readonly idleMinutes?: number;
  readonly expiresAt?: string | null;
  readonly idleTimeout?: number | null;
  readonly idleExpiresAt?: string | null;
  readonly endReason?: string | null;
  readonly internet?: boolean;
  readonly labels: Record<string, string>;
  /** Return variable names only, without waking the sandbox. */
  envNames(): Promise<string[]>;
  /** Wakes a paused sandbox. Changes apply to future programs. Returns variable names only. */
  setEnv(options: { set?: Record<string, string>; unset?: readonly string[] }): Promise<string[]>;
  /** Replace all labels. Don't put secrets in labels. */
  setLabels(labels: Record<string, string>): Promise<SandboxInfo>;
  setLifetime(options: { timeout?: number | null; idleTimeout?: number | null }): Promise<SandboxInfo>;
  setMode(mode: PauseMode | "always", idleMinutes?: number): Promise<SandboxInfo>;
  readonly commands: Commands;
  readonly files: Files;
  readonly desktop: import("./desktop.js").Desktop;
  run: Commands["run"];
  pause(): Promise<SandboxInfo>;
  /** Save a paused sandbox to disk. Await pause() first. */
  save(): Promise<SandboxInfo>;
  /** Currently free. Files and environment variables are copied as they are, including passwords
   * and keys. Copies start signed out of known logins.
   * The snapshot stores the internet setting. If unknown, internet access is off.
   * Labels and time limits are not inherited. */
  snapshot(name?: string): Promise<Snapshot>;
  /** A fork costs the usual sandbox rate. Files and environment variables are copied as they are,
   * including passwords and keys. It starts signed out of known logins.
   * Omit internet to inherit the source setting. If unknown, internet access is off.
   * Labels and time limits are not inherited. */
  fork(options?: ForkOptions): Promise<Sandbox>;
  wake(): Promise<SandboxInfo>;
  /** Adds seconds to the time until this sandbox stops, at least 60. A stopped one starts again with this time and
   * costs money. extended_by is the seconds that were really added: fewer at the end of the sandbox,
   * and 0 if it doesn't stop by itself. */
  extend(seconds: number): Promise<SandboxInfo & { extended_by?: number; cut_to_end?: boolean; started?: boolean; repeated?: boolean; message?: string }>;
  /** Starts a stopped sandbox with its own autoStop. It costs money while it runs. */
  start(): Promise<SandboxInfo>;
  /** Deletes the sandbox and its files for good. If its server doesn't answer right now, the result has
   * deletion: "waiting". The sandbox is off your list, and its files are deleted when the server is back. */
  delete(): Promise<{ ok: boolean; deletion?: string; message?: string }>;
}

export class Gaara {
  constructor(options?: GaaraOptions);
  readonly snapshots: Snapshots;
  /** With fromSnapshot, files and environment variables are copied as they are, including passwords
   * and keys. The copy starts signed out of known logins.
   * Omit internet to use the snapshot's saved setting. If unknown, internet access is off.
   * Labels and time limits are not inherited. The new sandbox costs the usual rate. */
  create(options: CreateOptions & { name?: string }): Promise<Sandbox>;
  create(name: string | undefined, options: CreateOptions): Promise<Sandbox>;
  create(name?: string, size?: string, options?: Omit<CreateOptions, "size">): Promise<Sandbox>;
  config(): Promise<{ features?: string[]; engine?: boolean; pause_modes?: PauseMode[]; [key: string]: unknown }>;
  supports(word: string): Promise<boolean>;
  /** Match all labels. A null value checks for the key alone. Don't put secrets in labels. */
  list(options?: { labels?: Record<string, string | null> }): Promise<Sandbox[]>;
  get(nameOrId: string): Promise<Sandbox>;
}
