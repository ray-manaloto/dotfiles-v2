import { execFile } from "node:child_process";
import type { ModelFact, ModelRowData } from "../rankers.ts";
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

/** Parses `opencode models` output: one `provider/model` per line. Tolerant of blanks/comments. */
export function parseModelsOutput(text: string): string[] {
  const ids: string[] = [];
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const slash = line.indexOf("/");
    if (slash <= 0 || slash === line.length - 1) continue;
    ids.push(line);
  }
  return ids;
}

/** Splits `provider/model` (model may itself contain slashes). */
export function splitModelId(fullID: string): { providerID: string; modelID: string } {
  const slash = fullID.indexOf("/");
  if (slash < 0) return { providerID: "", modelID: fullID };
  return { providerID: fullID.slice(0, slash), modelID: fullID.slice(slash + 1) };
}

/** Parses an optional model-radar roster JSON (array of facts, or {models:[...]}). */
export function parseModelRoster(text: string): Map<string, ModelFact> {
  const facts = new Map<string, ModelFact>();
  try {
    const parsed = JSON.parse(text) as unknown;
    const list = Array.isArray(parsed) ? parsed : (parsed as { readonly models?: unknown })?.models;
    if (!Array.isArray(list)) return facts;
    for (const entry of list as ModelFact[]) {
      if (entry && typeof entry.id === "string" && entry.id) facts.set(entry.id, entry);
    }
  } catch {
    return facts;
  }
  return facts;
}

function modelRow(fullID: string, fact: ModelFact | undefined): Row<ModelRowData> {
  const { providerID, modelID } = splitModelId(fullID);
  const data: ModelRowData = {
    id: fullID,
    providerID: fact?.providerID || providerID,
    modelID: fact?.id ? splitModelId(fact.id).modelID : modelID,
    ...(fact?.title ? { title: fact.title } : {}),
    ...(fact?.costPerMTok !== undefined ? { costPerMTok: fact.costPerMTok } : {}),
    ...(fact?.intelligenceIndex !== undefined ? { intelligenceIndex: fact.intelligenceIndex } : {}),
    ...(fact?.contextWindow !== undefined ? { contextWindow: fact.contextWindow } : {}),
    ...(fact?.free !== undefined ? { free: fact.free } : {}),
    ...(fact?.multimodal !== undefined ? { multimodal: fact.multimodal } : {}),
    ...(fact?.toolCalling !== undefined ? { toolCalling: fact.toolCalling } : {}),
  };
  const facts: string[] = [];
  if (data.free) facts.push("free");
  if (data.contextWindow) facts.push(`${Math.round(data.contextWindow / 1000)}k ctx`);
  if (data.costPerMTok !== undefined) facts.push(`$${data.costPerMTok}/MTok`);
  if (data.intelligenceIndex !== undefined) facts.push(`intel ${data.intelligenceIndex}`);
  const description = facts.join(" · ");
  return {
    id: `model:${fullID}`,
    title: modelID,
    ...(description ? { description } : {}),
    category: providerID,
    searchText: fullID,
    ...(data.free ? { badge: "free" } : {}),
    footer: providerID,
    data,
  };
}

/**
 * Models provider. Sources degrade in order: injected client list (TUI plugin
 * passes context.data.location.model) -> injected roster facts merged over
 * `opencode models` CLI lines -> CLI lines alone. The runner is injectable so
 * tests never shell out.
 */
export function createModelsProvider(opts: {
  readonly runner?: CommandRunner;
  /** Full `provider/model` ids from a host client; skips the CLI when present. */
  readonly clientModelIDs?: () => Promise<readonly string[]>;
  /** Roster facts keyed by full id (see parseModelRoster). */
  readonly roster?: ReadonlyMap<string, ModelFact>;
  readonly binary?: string;
}): Provider<ModelRowData> {
  const runner = opts.runner ?? defaultRunner;
  const binary = opts.binary ?? "opencode";
  return {
    id: "models",
    title: "Models",
    async items(_query, signal) {
      let ids: readonly string[] | undefined;
      if (opts.clientModelIDs) {
        try {
          ids = await opts.clientModelIDs();
        } catch {
          ids = undefined;
        }
      }
      if (!ids?.length) {
        try {
          const text = await runner(binary, ["models"], signal ? { signal } : undefined);
          ids = parseModelsOutput(text);
        } catch (error) {
          if (signal?.aborted) throw error;
          return [providerErrorRow<ModelRowData>("Models", error)];
        }
      }
      const roster = opts.roster ?? new Map<string, ModelFact>();
      const seen = new Set<string>();
      const rows: Row<ModelRowData>[] = [];
      for (const id of ids) {
        if (seen.has(id)) continue;
        seen.add(id);
        rows.push(modelRow(id, roster.get(id)));
      }
      // Roster-only models (not yet served by the CLI) still appear.
      for (const [id, fact] of roster) {
        if (seen.has(id)) continue;
        seen.add(id);
        rows.push(modelRow(id, fact));
      }
      return rows;
    },
  };
}
