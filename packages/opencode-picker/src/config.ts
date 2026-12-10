import type { FieldWeights } from "./types.ts";

export type ModelWeights = {
  /** Free-tier models sort before paid ones inside the free/paid split. */
  readonly freeFirst: boolean;
  /** Primary key: cost-per-intelligence ascending (missing facts sort last). */
  readonly valueFirst: boolean;
};

export type PickerConfig = {
  /**
   * Minimum weighted fuzzy score kept while searching, on the dialog-select
   * weighted-sum scale (title 2x + category + searchText, each field 0..1).
   * 0.7 matches OpenCode's command palette filterThreshold.
   */
  readonly threshold: number;
  readonly fieldWeights: FieldWeights;
  /** Delay before a follow-up action after a dialog closes, so prompt focus is restored first. */
  readonly focusRestoreMs: number;
  /** Async provider load timeout, mirroring OpenCode list-machine (15 s). */
  readonly loadTimeoutMs: number;
  readonly recentsLimitPerProvider: number;
  /** Enabled provider ids, in display order. */
  readonly providers: readonly string[];
  readonly modelWeights: ModelWeights;
  /** Section titles in empty-query display order. */
  readonly sectionOrder: readonly string[];
};

export const DEFAULT_PICKER_CONFIG: PickerConfig = {
  threshold: 0.7,
  // Title weighted 2x over category/searchText, as in OpenCode dialog-select.
  fieldWeights: { title: 2, category: 1, searchText: 1 },
  focusRestoreMs: 10,
  loadTimeoutMs: 15_000,
  recentsLimitPerProvider: 25,
  providers: ["models", "sessions", "files"],
  modelWeights: { freeFirst: true, valueFirst: true },
  sectionOrder: ["Suggested", "Favorites", "Recent", "Free"],
};

/** Shallow-merges a partial config over defaults; rejects out-of-range numbers. */
export function mergePickerConfig(partial?: Partial<PickerConfig>): PickerConfig {
  if (!partial) return DEFAULT_PICKER_CONFIG;
  const merged: PickerConfig = {
    ...DEFAULT_PICKER_CONFIG,
    ...partial,
    fieldWeights: { ...DEFAULT_PICKER_CONFIG.fieldWeights, ...partial.fieldWeights },
    modelWeights: { ...DEFAULT_PICKER_CONFIG.modelWeights, ...partial.modelWeights },
  };
  if (!(merged.threshold >= 0))
    throw new TypeError(`threshold must be >= 0, got ${merged.threshold}`);
  for (const [name, weight] of Object.entries(merged.fieldWeights))
    if (!(weight >= 0)) throw new TypeError(`fieldWeights.${name} must be >= 0, got ${weight}`);
  if (!(merged.focusRestoreMs >= 0))
    throw new TypeError(`focusRestoreMs must be >= 0, got ${merged.focusRestoreMs}`);
  if (!(merged.loadTimeoutMs > 0))
    throw new TypeError(`loadTimeoutMs must be > 0, got ${merged.loadTimeoutMs}`);
  if (!(merged.recentsLimitPerProvider >= 0))
    throw new TypeError(
      `recentsLimitPerProvider must be >= 0, got ${merged.recentsLimitPerProvider}`,
    );
  return merged;
}
