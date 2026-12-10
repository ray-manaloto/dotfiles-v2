import { DEFAULT_PICKER_CONFIG } from "./config.ts";
import type { Row, Section } from "./types.ts";

export type SectionOptions = {
  /** Favorite row ids (exact row id match). */
  readonly favorites?: ReadonlySet<string>;
  /** Recent row ids, most recent first. */
  readonly recents?: readonly string[];
  /** Section titles in display order; defaults to Suggested/Favorites/Recent/Free. */
  readonly sectionOrder?: readonly string[];
  /** Custom curated-section predicate for the Free bucket (models set data.free). */
  readonly isFree?: (row: Row<unknown>) => boolean;
};

function isFreeRow(row: Row<unknown>): boolean {
  const data = row.data as { readonly free?: boolean } | undefined;
  return data?.free === true;
}

/**
 * Groups rows into sections. Empty query: curated sections first in
 * `sectionOrder` (Suggested duplicates flagged rows, which also stay in their
 * home section — the command-palette behavior), then one section per category
 * in first-seen order. Non-empty query: flat, a single unnamed section,
 * matching DialogSelect's search behavior.
 */
export function buildSections<TData>(
  rows: readonly Row<TData>[],
  query: string,
  opts: SectionOptions = {},
): Section<TData>[] {
  if (query.trim()) return rows.length ? [{ id: "", title: "", rows: [...rows] }] : [];
  const order: readonly string[] = opts.sectionOrder ?? DEFAULT_PICKER_CONFIG.sectionOrder;
  const favorites = opts.favorites ?? new Set<string>();
  const recents = new Map((opts.recents ?? []).map((id, i) => [id, i] as const));
  const isFree = opts.isFree ?? ((row: Row<unknown>) => isFreeRow(row));

  const curated = new Map<string, Row<TData>[]>();
  const push = (title: string, row: Row<TData>) => {
    const list = curated.get(title) ?? [];
    list.push(row);
    curated.set(title, list);
  };
  const byId = new Map(rows.map((row) => [row.id, row] as const));

  for (const rawTitle of order) {
    const title: string = rawTitle;
    if (title === "Suggested") {
      for (const row of rows) {
        if (row.suggested) push(title, row);
      }
    } else if (title === "Favorites") {
      for (const row of rows) {
        if (favorites.has(row.id)) push(title, row);
      }
    } else if (title === "Recent") {
      for (const id of [...recents.entries()].sort((a, b) => a[1] - b[1]).map(([key]) => key)) {
        const row = byId.get(id);
        if (row) push(title, row);
      }
    } else if (title === "Free") {
      for (const row of rows) {
        if (isFree(row as Row<unknown>)) push(title, row);
      }
    }
  }

  const sections: Section<TData>[] = [];
  for (const title of order) {
    const list = curated.get(title);
    if (list?.length)
      sections.push({ id: title, title, rows: list, duplicated: title === "Suggested" });
  }

  const home = new Map<string, Row<TData>[]>();
  for (const row of rows) {
    const category = row.category ?? "";
    const list = home.get(category) ?? [];
    list.push(row);
    home.set(category, list);
  }
  for (const [category, list] of home) sections.push({ id: category, title: category, rows: list });
  return sections;
}

/** Flat row list in display order (duplicates included; renderers prefix suggested copies). */
export function flattenSections<TData>(sections: readonly Section<TData>[]): Row<TData>[] {
  return sections.flatMap((section) => section.rows);
}
