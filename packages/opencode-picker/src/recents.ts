import { dirname, join } from "node:path";

/** Filesystem surface the recents store needs; tests inject in-memory or tmp-dir adapters. */
export type RecentsFs = {
  readFile(path: string): Promise<string | null>;
  writeFile(path: string, data: string): Promise<void>;
  rename(from: string, to: string): Promise<void>;
  makeDirs(path: string): Promise<void>;
};

export type RecentEntry = { readonly id: string; readonly atMs: number; readonly count: number };

export type RecentsFile = {
  readonly version: 1;
  readonly providers: Readonly<Record<string, readonly RecentEntry[]>>;
};

/** XDG state path: $XDG_STATE_HOME/opencode-picker/recents.json, else ~/.local/state/... */
export function resolveRecentsPath(
  env: Readonly<Record<string, string | undefined>>,
  homeDir: string,
): string {
  const base = env.XDG_STATE_HOME?.trim() ? env.XDG_STATE_HOME : join(homeDir, ".local", "state");
  return join(base, "opencode-picker", "recents.json");
}

export type RecentsStore = {
  load(): Promise<RecentsFile>;
  /** Most-recent-first ids for a provider (empty when none recorded). */
  list(providerId: string): Promise<readonly string[]>;
  /** Usage counts keyed by row id, for rankers. */
  frequencies(
    providerId: string,
  ): Promise<ReadonlyMap<string, { count: number; lastUsedMs: number }>>;
  record(providerId: string, id: string): Promise<void>;
};

function emptyFile(): RecentsFile {
  return { version: 1, providers: {} };
}

function parseRecents(text: string | null): RecentsFile {
  if (!text) return emptyFile();
  try {
    const parsed = JSON.parse(text) as RecentsFile;
    if (parsed.version !== 1 || typeof parsed.providers !== "object" || parsed.providers === null)
      return emptyFile();
    return parsed;
  } catch {
    return emptyFile();
  }
}

/**
 * JSON recents store with atomic writes: serialize to a unique sibling temp
 * file, then rename over the target, so a crash mid-write never leaves a
 * truncated store. Missing or corrupt files load as empty.
 */
export function createRecentsStore(opts: {
  readonly path: string;
  readonly fs: RecentsFs;
  readonly limitPerProvider?: number;
  readonly now?: () => number;
}): RecentsStore {
  const limit = opts.limitPerProvider ?? 25;
  const now = opts.now ?? Date.now;
  let cache: RecentsFile | undefined;
  let counter = 0;
  // Serializes record()'s read-modify-write: without it, two concurrent
  // records load the same base and the second save drops the first entry.
  let tail: Promise<void> = Promise.resolve();
  const withLock = <T>(run: () => Promise<T>): Promise<T> => {
    const result = tail.then(run);
    tail = result.then(
      () => undefined,
      () => undefined,
    );
    return result;
  };

  const load = async (): Promise<RecentsFile> => {
    if (cache) return cache;
    cache = parseRecents(await opts.fs.readFile(opts.path).catch(() => null));
    return cache;
  };

  const save = async (file: RecentsFile): Promise<void> => {
    await opts.fs.makeDirs(dirname(opts.path));
    counter += 1;
    const tmp = `${opts.path}.tmp-${process.pid}-${counter}`;
    await opts.fs.writeFile(tmp, `${JSON.stringify(file, null, 2)}\n`);
    await opts.fs.rename(tmp, opts.path);
    // Cache only after the write lands: a failed write must not leave the
    // store claiming state it never persisted.
    cache = file;
  };

  return {
    load,
    async list(providerId) {
      const file = await load();
      return (file.providers[providerId] ?? []).map((entry) => entry.id);
    },
    async frequencies(providerId) {
      const file = await load();
      return new Map(
        (file.providers[providerId] ?? []).map(
          (entry) => [entry.id, { count: entry.count, lastUsedMs: entry.atMs }] as const,
        ),
      );
    },
    record(providerId, id) {
      return withLock(async () => {
        const file = await load();
        const existing = file.providers[providerId] ?? [];
        const previous = existing.find((entry) => entry.id === id);
        const entry: RecentEntry = { id, atMs: now(), count: (previous?.count ?? 0) + 1 };
        const next = [entry, ...existing.filter((item) => item.id !== id)].slice(0, limit);
        await save({ version: 1, providers: { ...file.providers, [providerId]: next } });
      });
    },
  };
}

/** Real-filesystem adapter (node:fs/promises), loaded lazily to keep the core import-light. */
export async function nodeRecentsFs(): Promise<RecentsFs> {
  const fs = await import("node:fs/promises");
  return {
    async readFile(path) {
      try {
        return await fs.readFile(path, "utf8");
      } catch {
        return null;
      }
    },
    async writeFile(path, data) {
      await fs.writeFile(path, data, { mode: 0o600 });
    },
    async rename(from, to) {
      await fs.rename(from, to);
    },
    async makeDirs(path) {
      await fs.mkdir(path, { recursive: true });
    },
  };
}
