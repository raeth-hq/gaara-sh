import type { CommandResult } from "./index.js";

export interface CommandOptions {
  /** Override variables for this command only. */
  env?: Record<string, string>;
  root?: boolean;
  timeout?: number;
}

export type StartOptions = CommandOptions & { keepBackground?: boolean } & (
  { stdin?: boolean; pty?: never } | { stdin?: false; pty: { cols: number; rows: number } }
);

export interface CommandChunk {
  stdout: Uint8Array;
  stderr: Uint8Array;
  skipped: number;
  state: "running" | "finished";
}

export interface CommandStatus {
  readonly command_id: string;
  readonly user: "gaara" | "root";
  readonly exit_code: number;
  readonly timed_out: boolean;
  readonly end_reason: "exited" | "stopped" | "time_limit" | "vm_deleted" | "vm_paused_no_credit";
  readonly skipped: number;
}

export interface CommandSummary {
  command_id: string;
  state: "running" | "finished";
  started_at: string;
  user: "gaara" | "root";
}

export interface AttachedCommand extends AsyncIterable<CommandChunk> {
  readonly id: string;
  readonly user: "gaara" | "root" | undefined;
  /** Wait 0 to 20 whole seconds for output (default 20). Zero polls immediately, even if both streams are empty.
   * If the command was cut off and its result is unknown, this throws outcome_unknown after the last output. */
  read(options?: { wait?: number }): Promise<CommandChunk | null>;
  wait(): Promise<CommandStatus>;
  stop(): Promise<void>;
  write(value: string | Uint8Array): Promise<void>;
  closeInput(): Promise<void>;
  resize(cols: number, rows: number): Promise<void>;
}

export interface CommandHandle extends AttachedCommand {
  readonly user: "gaara" | "root";
}

export interface Commands {
  list(): Promise<CommandSummary[]>;
  attach(id: string): AttachedCommand;
  run(command: string | readonly string[], options?: number | CommandOptions): Promise<CommandResult>;
  /** Input opens on the first write, closeInput or resize. A sandbox without Python 3 may report not_supported then. */
  start(command: string | readonly string[], options?: StartOptions): Promise<CommandHandle>;
}
