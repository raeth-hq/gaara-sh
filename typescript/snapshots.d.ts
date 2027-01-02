export interface ForkOptions {
  /** With false, the gaara command inside the copy isn't signed in. */
  gaaraSignIn?: boolean;
  /** Works as in create(). It is not inherited. */
  autoStop?: number | null;
  signal?: AbortSignal;
  name?: string;
  /** Omit to inherit internet access from the source. Unknown settings default to off. */
  internet?: boolean;
  /** Seconds from first start until deletion, from 30 to 86400. */
  timeout?: number;
  /** Idle seconds until deletion, from 60 to 86400. */
  idleTimeout?: number;
}

export interface SnapshotUsage {
  count: number;
  maxSnapshots: number;
  usedBytes: number;
  maxBytes: number;
}

export class Snapshot {
  private constructor();
  readonly id: string;
  readonly name: string;
  readonly sourceId: string;
  readonly sourceName: string;
  readonly createdAt: string;
  readonly size: string;
  readonly diskGb: number;
  readonly bytesUsed: number;
  readonly internet?: boolean;
  delete(): Promise<void>;
}

export interface Snapshots {
  list(): Promise<Snapshot[]>;
  get(idOrName: string): Promise<Snapshot>;
  delete(idOrName: string): Promise<void>;
  usage(): Promise<SnapshotUsage>;
}
