import type { FieldWeights, Row } from "./types.ts";

/**
 * Fuzzy matcher adapter. `score01` is normalized to [0, 1] (1 = perfect);
 * null means no match. Implement integer positions for highlight rendering.
 */
export type Matcher = {
  readonly name: string;
  score(
    query: string,
    text: string,
  ): { readonly score01: number; readonly positions: readonly number[] } | null;
};

type FuzzysortModule = {
  single(needle: string, target: string): unknown;
  prepare(target: string): string;
};

type FuzzysortResult = {
  readonly score?: number;
  readonly _score?: number;
  readonly indexes?: readonly number[];
  readonly _indexes?: readonly number[];
};

/** Bounded so a long-lived TUI preparing ever-changing titles cannot grow it without limit. */
const PREPARED_CACHE_LIMIT = 4096;
const preparedCache = new Map<string, string>();

function normalizeFuzzysortScore(raw: number, queryLength: number): number {
  // fuzzysort single() raw scores are <= 0 for partial matches and 0 for exact
  // matches in some versions, while go() normalizes. Map raw to [0, 1] with a
  // length-scaled curve so threshold01 (0.7 default) behaves like the palette.
  if (raw >= 1) return 1;
  if (raw >= 0) return raw;
  const scaled = 1 + raw / Math.max(1, queryLength * 4);
  return Math.min(1, Math.max(0, scaled));
}

/** Default matcher backed by fuzzysort 4.0.2 (MIT), lazily imported. */
export async function createFuzzysortMatcher(
  load: () => Promise<FuzzysortModule> = async () =>
    (await import("fuzzysort")) as unknown as FuzzysortModule,
): Promise<Matcher> {
  const fuzzysort = await load();
  return {
    name: "fuzzysort",
    score(query, text) {
      if (!query) return { score01: 1, positions: [] };
      let prepared = preparedCache.get(text);
      if (prepared === undefined) {
        prepared = fuzzysort.prepare(text);
        if (preparedCache.size >= PREPARED_CACHE_LIMIT) preparedCache.clear();
        preparedCache.set(text, prepared);
      }
      const result = fuzzysort.single(query, prepared) as FuzzysortResult | null;
      if (!result) return null;
      const raw = result.score ?? result._score ?? 0;
      const positions = result.indexes ?? result._indexes ?? [];
      return { score01: normalizeFuzzysortScore(raw, query.length), positions: [...positions] };
    },
  };
}

/**
 * Degraded fallback when fuzzysort is unavailable (e.g. a plugin host that does
 * not install local dependencies). Greedy subsequence match with consecutive
 * and word-boundary bonuses; scores are not identical to fuzzysort's.
 */
export function createSubsequenceMatcher(): Matcher {
  return {
    name: "subsequence-fallback",
    score(query, text) {
      const needle = query.toLowerCase();
      const haystack = text.toLowerCase();
      if (!needle) return { score01: 1, positions: [] };
      const positions: number[] = [];
      let bonus = 0;
      let prev = -2;
      let from = 0;
      for (const ch of needle) {
        const at = haystack.indexOf(ch, from);
        if (at < 0) return null;
        positions.push(at);
        if (at === prev + 1) bonus += 0.15;
        if (at === 0 || /[^a-z0-9]/i.test(haystack[at - 1] ?? "")) bonus += 0.1;
        prev = at;
        from = at + 1;
      }
      const coverage = positions.length / Math.max(1, haystack.length);
      const score01 = Math.min(1, coverage + bonus);
      return { score01: Math.max(0, Math.min(1, score01)), positions };
    },
  };
}

let defaultMatcherPromise: Promise<Matcher> | undefined;

/** fuzzysort when importable, else the subsequence fallback. Result is cached. */
export function getDefaultMatcher(): Promise<Matcher> {
  defaultMatcherPromise ??= createFuzzysortMatcher().catch(() => createSubsequenceMatcher());
  return defaultMatcherPromise;
}

export type ScoredRow<TData> = {
  readonly row: Row<TData>;
  readonly score01: number;
  /** Highlight positions per field name (title/category/searchText when present). */
  readonly positions: Readonly<Record<string, readonly number[]>>;
  readonly index: number;
};

/**
 * Weighted multi-field search mirroring OpenCode dialog-select:
 * score = sum(weight_f * score_f) with title weighted 2x, fields absent on a
 * row contribute 0. Rows below `threshold` (default 0.7, on the weighted-sum
 * scale) are dropped. Result sorts by score desc, ties broken by original
 * index (stable), so a domain ranker applied beforehand survives fuzzy ties.
 */
export function searchRows<TData>(
  query: string,
  rows: readonly Row<TData>[],
  matcher: Matcher,
  weights: FieldWeights,
  threshold: number,
): ScoredRow<TData>[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return rows.map((row, index) => ({ row, score01: 1, positions: {}, index }));
  const scored: ScoredRow<TData>[] = [];
  rows.forEach((row, index) => {
    if (row.disabled) return;
    const fields: [keyof FieldWeights, string | undefined][] = [
      ["title", row.title],
      ["category", row.category],
      ["searchText", row.searchText],
    ];
    let weighted = 0;
    let anyMatch = false;
    const positions: Record<string, readonly number[]> = {};
    for (const [field, text] of fields) {
      if (text === undefined || weights[field] === 0) continue;
      const hit = matcher.score(needle, text);
      if (!hit) continue;
      anyMatch = true;
      weighted += weights[field] * hit.score01;
      positions[field] = hit.positions;
    }
    if (!anyMatch) return;
    if (weighted < threshold) return;
    scored.push({ row, score01: weighted, positions, index });
  });
  scored.sort((a, b) => b.score01 - a.score01 || a.index - b.index);
  return scored;
}
