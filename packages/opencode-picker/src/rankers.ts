import type { ModelWeights } from "./config.ts";
import type { Row } from "./types.ts";

/** Comparator over rows; applied after fuzzy filtering as the tiebreak/domain order. */
export type RowComparator<TData> = (a: Row<TData>, b: Row<TData>) => number;

/** Stable-sorts a copy of `rows` with `cmp` (Array.prototype.sort is stable since ES2019). */
export function applyRank<TData>(
  rows: readonly Row<TData>[],
  cmp: RowComparator<TData>,
): Row<TData>[] {
  return [...rows].sort(cmp);
}

/** Optional domain facts for a model; every field may be missing (CLI-only catalogs). */
export type ModelFact = {
  readonly id: string;
  readonly providerID: string;
  readonly title?: string;
  /** USD per million tokens (effective/blended when known). */
  readonly costPerMTok?: number;
  /** Intelligence index (e.g. Artificial Analysis), higher is better. */
  readonly intelligenceIndex?: number;
  readonly contextWindow?: number;
  readonly free?: boolean;
  readonly multimodal?: boolean;
  readonly toolCalling?: boolean;
};

export type ModelRowData = ModelFact & { readonly modelID: string };

function factOf(row: Row<unknown>): ModelFact | undefined {
  const data = row.data as ModelRowData | undefined;
  return data?.providerID !== undefined ? data : undefined;
}

/** Cost per intelligence point; Infinity when either input is missing (sorts last). Heuristic, not a usage model. */
export function costPerIntelligence(fact: ModelFact): number {
  const { costPerMTok, intelligenceIndex } = fact;
  if (costPerMTok === undefined || intelligenceIndex === undefined || intelligenceIndex <= 0)
    return Infinity;
  return costPerMTok / intelligenceIndex;
}

/**
 * Model domain ranker: free tier first (when enabled), then cost-per-intelligence
 * ascending (valueFirst), then intelligence desc, then context window desc,
 * then title. Lexicographic: predictable and explainable in the preview.
 */
export function modelComparator(weights: ModelWeights): RowComparator<unknown> {
  return (a, b) => {
    const fa = factOf(a);
    const fb = factOf(b);
    if (weights.freeFirst) {
      const free = Number(fb?.free === true) - Number(fa?.free === true);
      if (free !== 0) return free;
    }
    if (weights.valueFirst) {
      const va = fa ? costPerIntelligence(fa) : Infinity;
      const vb = fb ? costPerIntelligence(fb) : Infinity;
      if (va !== vb) return va - vb;
    }
    const intel = descCmp(fa?.intelligenceIndex, fb?.intelligenceIndex);
    if (intel !== 0) return intel;
    const ctx = descCmp(fa?.contextWindow, fb?.contextWindow);
    if (ctx !== 0) return ctx;
    return a.title.localeCompare(b.title);
  };
}

export type SessionRowData = {
  readonly sessionID: string;
  readonly title?: string;
  readonly updatedMs?: number;
  readonly createdMs?: number;
};

/**
 * Descending comparison tolerant of missing values: subtraction of two
 * -Infinity sentinels is NaN, which silently disables every later
 * tie-breaker, so compare explicitly instead. Returns 0 when both missing.
 */
function descCmp(a: number | undefined, b: number | undefined): number {
  const x = a ?? -Infinity;
  const y = b ?? -Infinity;
  return x === y ? 0 : x > y ? -1 : 1;
}

/** Session ranker: most recently updated first, then newest created, then title. */
export function sessionComparator(): RowComparator<unknown> {
  return (a, b) => {
    const da = a.data as SessionRowData | undefined;
    const db = b.data as SessionRowData | undefined;
    const upd = descCmp(da?.updatedMs, db?.updatedMs);
    if (upd !== 0) return upd;
    const cre = descCmp(da?.createdMs, db?.createdMs);
    if (cre !== 0) return cre;
    return a.title.localeCompare(b.title);
  };
}

export type FileHistoryEntry = {
  readonly path: string;
  readonly opens: number;
  readonly lastOpenedMs?: number;
};

const DAY_MS = 86_400_000;

/** Frecency score: opens weighted by recency decay 1 / (1 + days since last open). */
export function fileFrecency(entry: FileHistoryEntry, nowMs: number): number {
  const days =
    entry.lastOpenedMs === undefined
      ? Infinity
      : Math.max(0, (nowMs - entry.lastOpenedMs) / DAY_MS);
  return entry.opens / (1 + days);
}

/**
 * File ranker: history frecency first; rows without history keep input order
 * (the provider's git ls-files order), shallower paths win exact ties.
 */
export function fileComparator(
  history: ReadonlyMap<string, FileHistoryEntry>,
  nowMs: number,
): RowComparator<unknown> {
  return (a, b) => {
    const ea = history.get(a.id);
    const eb = history.get(b.id);
    const scoreA = ea ? fileFrecency(ea, nowMs) : 0;
    const scoreB = eb ? fileFrecency(eb, nowMs) : 0;
    if (scoreA !== scoreB) return scoreB - scoreA;
    return depth(a.id) - depth(b.id);
  };
}

function depth(path: string): number {
  return path.split("/").filter(Boolean).length;
}

export type UsageHistoryEntry = {
  readonly id: string;
  readonly count: number;
  readonly lastUsedMs?: number;
};

/** Command ranker: usage count desc, then most recent, then title (recency/frequency). */
export function commandComparator(
  history: ReadonlyMap<string, UsageHistoryEntry>,
): RowComparator<unknown> {
  return (a, b) => {
    const ea = history.get(a.id);
    const eb = history.get(b.id);
    const count = (eb?.count ?? 0) - (ea?.count ?? 0);
    if (count !== 0) return count;
    const recent = descCmp(ea?.lastUsedMs, eb?.lastUsedMs);
    if (recent !== 0) return recent;
    return a.title.localeCompare(b.title);
  };
}
