import { execFile } from "node:child_process";
import { dirname } from "node:path";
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
        maxBuffer: 64 * 1024 * 1024,
        ...(opts?.signal ? { signal: opts.signal } : {}),
      },
      (error, stdout) => {
        if (error) reject(error);
        else resolve(stdout);
      },
    );
  });

/**
 * Parses `git ls-files -z` output (NUL-separated, never quoted). Falls back to
 * newline splitting with basic de-quoting for captured plain `ls-files` text;
 * full C-unescaping of quoted paths is intentionally not attempted — `-z`
 * output needs none.
 */
export function parseLsFilesOutput(text: string): string[] {
  if (text.includes("\0")) return text.split("\0").filter(Boolean);
  const paths: string[] = [];
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    paths.push(line.startsWith('"') && line.endsWith('"') ? line.slice(1, -1) : line);
  }
  return paths;
}

export type FileRowData = { readonly path: string };

function fileRow(path: string): Row<FileRowData> {
  const dir = dirname(path);
  return {
    id: `file:${path}`,
    title: path,
    category: dir === "." ? "" : dir,
    searchText: path,
    data: { path },
  };
}

/**
 * Files provider via `git ls-files -z` in `cwd`. Tolerant: a non-git
 * directory (runner failure) yields a disabled error row instead of throwing.
 */
export function createFilesProvider(opts: {
  readonly runner?: CommandRunner;
  readonly cwd?: string;
  readonly binary?: string;
}): Provider<FileRowData> {
  const runner = opts.runner ?? defaultRunner;
  const binary = opts.binary ?? "git";
  return {
    id: "files",
    title: "Files",
    async items(_query, signal) {
      try {
        const text = await runner(binary, ["ls-files", "-z"], {
          ...(opts.cwd ? { cwd: opts.cwd } : {}),
          ...(signal ? { signal } : {}),
        });
        return parseLsFilesOutput(text).map(fileRow);
      } catch (error) {
        if (signal?.aborted) throw error;
        return [providerErrorRow<FileRowData>("Files", error)];
      }
    },
  };
}
