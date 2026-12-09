import type { Matcher } from "./matcher.ts";
import { searchRows } from "./matcher.ts";
import { buildSections, flattenSections, type SectionOptions } from "./sections.ts";
import type { RowComparator } from "./rankers.ts";
import type { Provider, Row, Section } from "./types.ts";

/**
 * Headless list reducer in the style of OpenCode's list-machine: pure
 * transitions plus effects (load / cancel.load / notify.filter / select),
 * epoch-guarded async loads, grouping, and keyboard highlight. The preview
 * row is derived from the highlight (see selectPreviewRow).
 */
export type PickerState<TData = unknown> = {
  readonly status: "ready" | "loading" | "failed" | "disposed";
  /** Settled attempt number (ready/failed) or in-flight attempt (loading). */
  readonly epoch: number;
  readonly attempt: number;
  readonly query: string;
  readonly sections: readonly Section<TData>[];
  /** Display-order rows; Suggested copies duplicate ids, so highlight is by index. */
  readonly flat: readonly Row<TData>[];
  readonly activeIndex: number | null;
};

export type PickerEvent<TData = unknown> =
  | { readonly type: "query.change"; readonly value: string }
  | { readonly type: "items.reload" }
  | {
      readonly type: "load.resolved";
      readonly attempt: number;
      readonly items: readonly Row<TData>[];
    }
  | { readonly type: "load.failed"; readonly attempt: number }
  | { readonly type: "load.timed-out"; readonly attempt: number }
  | { readonly type: "active.set"; readonly index: number | null }
  | { readonly type: "active.set-id"; readonly id: string | null }
  | { readonly type: "active.move"; readonly delta: number }
  | { readonly type: "active.first" }
  | { readonly type: "active.last" }
  | { readonly type: "active.page"; readonly delta: number }
  | { readonly type: "submit" }
  | { readonly type: "disposed" };

export type PickerEffect<TData = unknown> =
  | { readonly type: "load"; readonly attempt: number; readonly query: string }
  | { readonly type: "cancel.load" }
  | { readonly type: "notify.filter"; readonly value: string }
  | { readonly type: "select"; readonly row: Row<TData> };

export type PickerTransition<TData = unknown> = {
  readonly state: PickerState<TData>;
  readonly effects: readonly PickerEffect<TData>[];
  readonly handled: boolean;
};

export type PickerConfigFor<TData = unknown> = {
  readonly matcher: Matcher;
  readonly threshold: number;
  readonly fieldWeights: {
    readonly title: number;
    readonly category: number;
    readonly searchText: number;
  };
  /** Domain comparator applied to the filtered order before sectioning (stable). */
  readonly rank?: RowComparator<TData>;
  readonly favorites?: ReadonlySet<string>;
  readonly recents?: readonly string[];
  readonly sectionOrder?: readonly string[];
  readonly pageSize?: number;
};

export function createPickerState<TData = unknown>(query = ""): PickerState<TData> {
  return {
    status: "ready",
    epoch: 0,
    attempt: 0,
    query,
    sections: [],
    flat: [],
    activeIndex: null,
  };
}

function unchanged<TData>(
  state: PickerState<TData>,
  effects: readonly PickerEffect<TData>[] = [],
): PickerTransition<TData> {
  return { state, effects, handled: false };
}

function changed<TData>(
  state: PickerState<TData>,
  effects: readonly PickerEffect<TData>[] = [],
  handled = false,
): PickerTransition<TData> {
  return { state, effects, handled };
}

function startLoad<TData>(state: PickerState<TData>, query: string): PickerTransition<TData> {
  const attempt = (state.status === "loading" ? state.attempt : state.epoch) + 1;
  return changed({ ...state, status: "loading", attempt, query }, [
    { type: "load", attempt, query },
  ]);
}

/** Recomputes filtered/ranked/sectioned rows for a settled item set. */
function materialize<TData>(
  items: readonly Row<TData>[],
  state: PickerState<TData>,
  config: PickerConfigFor<TData>,
): Pick<PickerState<TData>, "sections" | "flat" | "activeIndex"> {
  let rows: readonly Row<TData>[];
  if (state.query.trim()) {
    // While searching, fuzzy score is primary and the domain ranker breaks
    // ties (before falling back to input order), so `rank` stays meaningful
    // for typed queries even when the provider returned unranked rows.
    const hits = searchRows(
      state.query,
      items,
      config.matcher,
      config.fieldWeights,
      config.threshold,
    );
    const rank = config.rank;
    rows = [...hits]
      .sort((a, b) => b.score01 - a.score01 || (rank ? rank(a.row, b.row) : 0) || a.index - b.index)
      .map((hit) => hit.row);
  } else {
    rows = config.rank ? [...items].sort(config.rank) : items;
  }
  const sectionOpts: SectionOptions = {
    ...(config.favorites ? { favorites: config.favorites } : {}),
    ...(config.recents ? { recents: config.recents } : {}),
    ...(config.sectionOrder ? { sectionOrder: config.sectionOrder } : {}),
  };
  const sections = buildSections(rows, state.query, sectionOpts);
  const flat = flattenSections(sections);
  return { sections, flat, activeIndex: flat.length ? 0 : null };
}

export function transitionPicker<TData>(
  state: PickerState<TData>,
  event: PickerEvent<TData>,
  config: PickerConfigFor<TData>,
): PickerTransition<TData> {
  if (state.status === "disposed") return unchanged(state);

  switch (event.type) {
    case "disposed":
      return changed(
        { ...state, status: "disposed" },
        state.status === "loading" ? [{ type: "cancel.load" }] : [],
      );
    case "query.change": {
      if (event.value === state.query) return unchanged(state);
      const next = startLoad(state, event.value);
      return { ...next, effects: [{ type: "notify.filter", value: event.value }, ...next.effects] };
    }
    case "items.reload":
      return startLoad(state, state.query);
    case "load.resolved":
    case "load.failed":
    case "load.timed-out": {
      const current = state.status === "loading" ? state.attempt : state.epoch;
      const late = state.status === "failed" && event.type === "load.resolved";
      if ((state.status !== "loading" && !late) || event.attempt !== current)
        return unchanged(state);
      if (event.type !== "load.resolved")
        return changed(
          { ...state, status: "failed", epoch: current, sections: [], flat: [], activeIndex: null },
          late ? [] : [{ type: "cancel.load" }],
        );
      const built = materialize(event.items, state, config);
      return changed(
        { ...state, status: "ready", epoch: current, ...built },
        late ? [] : [{ type: "cancel.load" }],
      );
    }
    case "active.set":
      return state.activeIndex === event.index
        ? unchanged(state)
        : changed({ ...state, activeIndex: event.index });
    case "active.set-id": {
      const found = event.id === null ? -1 : state.flat.findIndex((row) => row.id === event.id);
      const index = found < 0 ? null : found;
      return state.activeIndex === index
        ? unchanged(state)
        : changed({ ...state, activeIndex: index });
    }
    case "active.first":
      return changed({ ...state, activeIndex: state.flat.length ? 0 : null }, [], true);
    case "active.last":
      return changed(
        { ...state, activeIndex: state.flat.length ? state.flat.length - 1 : null },
        [],
        true,
      );
    case "active.move": {
      const moved = moveActive(state, event.delta);
      return moved === state ? changed(state, [], true) : changed(moved, [], true);
    }
    case "active.page": {
      const page = config.pageSize ?? 10;
      const moved = moveActive(state, event.delta * page);
      return moved === state ? changed(state, [], true) : changed(moved, [], true);
    }
    case "submit": {
      const row = selectActiveRow(state);
      return changed(state, row ? [{ type: "select", row }] : [], true);
    }
  }
}

function moveActive<TData>(state: PickerState<TData>, delta: number): PickerState<TData> {
  if (!state.flat.length) return state;
  const index = state.activeIndex ?? -1;
  const nextIndex =
    index < 0
      ? delta > 0
        ? 0
        : state.flat.length - 1
      : (((index + delta) % state.flat.length) + state.flat.length) % state.flat.length;
  if (nextIndex === state.activeIndex) return state;
  return { ...state, activeIndex: nextIndex };
}

/** The highlighted row (preview source); undefined when nothing is highlighted. */
export function selectActiveRow<TData>(state: PickerState<TData>): Row<TData> | undefined {
  if (state.activeIndex === null) return undefined;
  return state.flat[state.activeIndex];
}

/** Preview contract: preview follows the keyboard highlight. */
export function selectPreviewRow<TData>(state: PickerState<TData>): Row<TData> | undefined {
  return selectActiveRow(state);
}

export type PickerSession<TData = unknown> = {
  readonly state: PickerState<TData>;
  dispatch(event: PickerEvent<TData>): readonly PickerEffect<TData>[];
  /** Runs pending load effects against the provider; resolves when settled. */
  settle(): Promise<void>;
  dispose(): void;
};

/**
 * Minimal async driver: executes load effects with an abort timeout
 * (loadTimeoutMs) and epoch guards via the reducer. Renderers may instead
 * drive transitionPicker directly and interpret effects themselves.
 */
export function createPickerSession<TData>(
  provider: Provider<TData>,
  config: PickerConfigFor<TData>,
  opts: { readonly loadTimeoutMs?: number; readonly initialQuery?: string } = {},
): PickerSession<TData> {
  let state = createPickerState<TData>(opts.initialQuery ?? "");
  let pending: readonly PickerEffect<TData>[] = [];
  let controller: AbortController | undefined;
  let inflight: Promise<void> | undefined;
  const timeoutMs = opts.loadTimeoutMs ?? 15_000;

  const runEffects = (effects: readonly PickerEffect<TData>[]) => {
    for (const effect of effects) {
      if (effect.type === "load") {
        controller?.abort();
        controller = new AbortController();
        const { attempt, query } = effect;
        const signal = controller.signal;
        inflight = (async () => {
          let timer: ReturnType<typeof setTimeout> | undefined;
          try {
            const timedOut = new Promise<never>((_, reject) => {
              timer = setTimeout(() => reject(new Error("load timeout")), timeoutMs);
            });
            const items = await Promise.race([provider.items(query, signal), timedOut]);
            apply({ type: "load.resolved", attempt, items });
          } catch (error) {
            const isTimeout = error instanceof Error && error.message === "load timeout";
            if (!signal.aborted)
              apply({ type: isTimeout ? "load.timed-out" : "load.failed", attempt });
          } finally {
            if (timer) clearTimeout(timer);
          }
        })();
      } else if (effect.type === "cancel.load") {
        controller?.abort();
        controller = undefined;
      }
    }
  };

  const apply = (event: PickerEvent<TData>): readonly PickerEffect<TData>[] => {
    const transition = transitionPicker(state, event, config);
    state = transition.state;
    pending = transition.effects;
    runEffects(pending);
    return pending;
  };

  apply({ type: "items.reload" });

  return {
    get state() {
      return state;
    },
    dispatch: apply,
    async settle() {
      while (inflight) {
        const current = inflight;
        inflight = undefined;
        await current.catch(() => undefined);
        if (!inflight) break;
      }
    },
    dispose() {
      apply({ type: "disposed" });
    },
  };
}
