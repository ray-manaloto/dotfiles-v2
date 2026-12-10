import { execFile } from "node:child_process";
import { basename } from "node:path";
import type { SessionRowData } from "../rankers.ts";
import type { CommandRunner, Provider, Row } from "../types.ts";
import { providerErrorRow } from "../types.ts";

const defaultRunner: CommandRunner = (file, args, opts) =>
  new Promise((resolve, reject) => {
    execFile(
      file,
      [...args],
      {
        cwd: opts?.cwd,
        timeout: opts?.timeoutMs ?? 30_000,
        maxBuffer: 16 * 1024 * 1024,
        ...(opts?.signal ? { signal: opts.signal } : {}),
      },
      (error, stdout) => {
        if (error) reject(error);
        else resolve(stdout);
      },
    );
  });

/** Session payload shape returned by `opencode api get /api/session` (all fields optional/tolerant). */
export type SessionPayload = {
  readonly id: string;
  readonly title?: string;
  readonly time?: { readonly created?: number; readonly updated?: number };
  readonly location?: { readonly directory?: string };
};

export function parseSessionsOutput(text: string): SessionPayload[] {
  try {
    const parsed = JSON.parse(text) as unknown;
    const list = Array.isArray(parsed) ? parsed : (parsed as { readonly data?: unknown })?.data;
    if (!Array.isArray(list)) return [];
    return list.filter(
      (entry): entry is SessionPayload =>
        typeof entry === "object" &&
        entry !== null &&
        typeof (entry as { id?: unknown }).id === "string",
    );
  } catch {
    return [];
  }
}

function sessionRow(session: SessionPayload, nowMs: number): Row<SessionRowData> {
  const updatedMs = session.time?.updated;
  const directory = session.location?.directory;
  const age = updatedMs === undefined ? "" : relativeAge(updatedMs, nowMs);
  const description = [directory ? basename(directory) : undefined, age]
    .filter(Boolean)
    .join(" · ");
  const data: SessionRowData = {
    sessionID: session.id,
    ...(session.title ? { title: session.title } : {}),
    ...(updatedMs !== undefined ? { updatedMs } : {}),
    ...(session.time?.created !== undefined ? { createdMs: session.time.created } : {}),
  };
  return {
    id: `session:${session.id}`,
    title: session.title?.trim() ? session.title : session.id,
    ...(description ? { description } : {}),
    category: "Session",
    searchText: [session.id, session.title, directory].filter(Boolean).join(" "),
    data,
  };
}

function relativeAge(updatedMs: number, nowMs: number): string {
  const seconds = Math.max(0, Math.floor((nowMs - updatedMs) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/**
 * Sessions provider via `opencode api get /api/session`. A TUI plugin may
 * instead inject `clientSessions` from its data cache and skip the CLI.
 */
export function createSessionsProvider(opts: {
  readonly runner?: CommandRunner;
  readonly clientSessions?: () => Promise<readonly SessionPayload[]>;
  readonly binary?: string;
  readonly now?: () => number;
}): Provider<SessionRowData> {
  const runner = opts.runner ?? defaultRunner;
  const binary = opts.binary ?? "opencode";
  const now = opts.now ?? Date.now;
  return {
    id: "sessions",
    title: "Sessions",
    async items(_query, signal) {
      let sessions: readonly SessionPayload[] | undefined;
      if (opts.clientSessions) {
        try {
          sessions = await opts.clientSessions();
        } catch {
          sessions = undefined;
        }
      }
      if (!sessions?.length) {
        try {
          const text = await runner(
            binary,
            ["api", "get", "/api/session"],
            signal ? { signal } : undefined,
          );
          sessions = parseSessionsOutput(text);
        } catch (error) {
          if (signal?.aborted) throw error;
          return [providerErrorRow<SessionRowData>("Sessions", error)];
        }
      }
      const nowMs = now();
      return sessions.map((session) => sessionRow(session, nowMs));
    },
  };
}
