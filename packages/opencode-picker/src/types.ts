/** One selectable palette row. `data` carries the domain payload (model fact, session id, file path). */
export type Row<TData = unknown> = {
  readonly id: string;
  readonly title: string;
  readonly subtitle?: string;
  readonly description?: string;
  readonly category?: string;
  readonly searchText?: string;
  readonly badge?: string;
  readonly footer?: string;
  readonly disabled?: boolean;
  /** Promoted into the empty-query "Suggested" section (OpenCode command-palette precedent). */
  readonly suggested?: boolean;
  readonly data: TData;
};

/** Async item source. Implementations must tolerate an empty query (the curated view). */
export type Provider<TData = unknown> = {
  readonly id: string;
  readonly title: string;
  items(query: string, signal?: AbortSignal): Promise<readonly Row<TData>[]>;
};

/** Process runner injected into CLI-backed providers; tests pass fakes. */
export type CommandRunner = (
  file: string,
  args: readonly string[],
  opts?: { readonly cwd?: string; readonly timeoutMs?: number; readonly signal?: AbortSignal },
) => Promise<string>;

/**
 * Disabled row a provider returns when its source fails, so one broken source
 * degrades to a visible error instead of blanking the whole palette.
 */
export function providerErrorRow<TData>(providerTitle: string, error: unknown): Row<TData> {
  const message = error instanceof Error ? error.message : String(error);
  return {
    id: `error:${providerTitle.toLowerCase()}`,
    title: `${providerTitle} unavailable`,
    description: message,
    badge: "error",
    disabled: true,
    data: { error: true, message } as unknown as TData,
  };
}

/** True for rows produced by providerErrorRow. */
export function isProviderErrorRow(row: Row<unknown>): boolean {
  return row.id.startsWith("error:");
}

export type Section<TData = unknown> = {
  readonly id: string;
  readonly title: string;
  readonly rows: readonly Row<TData>[];
  /** True for rows duplicated into this section (empty-query Suggested copies). */
  readonly duplicated?: boolean;
};

export type FieldWeights = {
  readonly title: number;
  readonly category: number;
  readonly searchText: number;
};
