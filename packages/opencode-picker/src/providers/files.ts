import { execFile } from "node:child_process";
import { dirname } from "node:path";
import type { CommandRunner, Provider, Row } from "../types.ts";

const defaultRunner: CommandRunner = (file, args, opts) =>
  new Promise((resolve, reject) => {
    execFile(
      file,
      [...args],
      { cwd: opts?.cwd, timeout: opts?.timeoutMs ?? 30_000, maxBuffer: 64 * 1024 * 1024 },
      (error, stdout) => {
        if (error) reject(error);
        else resolve(stdout);
      },
    );
  });

/** Parses `git ls-files` output (one path per line; quoted paths unquoted). */
export function parseLsFilesOutput(text: string): string[] {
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
 * Files provider via `git ls-files` in `cwd`. Tolerant: a non-git directory
 * (runner failure) yields an empty list instead of throwing.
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
    async items() {
      try {
        const text = await runner(binary, ["ls-files"], opts.cwd ? { cwd: opts.cwd } : undefined);
        return parseLsFilesOutput(text).map(fileRow);
      } catch {
        return [];
      }
    },
  };
}
