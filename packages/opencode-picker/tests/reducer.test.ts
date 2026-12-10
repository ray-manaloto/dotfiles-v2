import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { createSubsequenceMatcher } from "../src/matcher.ts";
import {
  createPickerSession,
  createPickerState,
  selectActiveRow,
  selectPreviewRow,
  transitionPicker,
  type PickerConfigFor,
} from "../src/reducer.ts";
import type { Provider, Row } from "../src/types.ts";

const config: PickerConfigFor<unknown> = {
  matcher: createSubsequenceMatcher(),
  threshold: 0,
  fieldWeights: { title: 2, category: 1, searchText: 1 },
};

const items: Row<unknown>[] = [
  { id: "model:a/free", title: "free-model", category: "a", suggested: true, data: { free: true } },
  { id: "model:b/paid", title: "paid-model", category: "b", data: {} },
  { id: "file:src/x.ts", title: "src/x.ts", category: "src", data: {} },
];

function loadedState(query = "") {
  const start = transitionPicker(createPickerState(), { type: "items.reload" }, config);
  assert.equal(start.state.status, "loading");
  const attempt = start.state.attempt;
  const done = transitionPicker(start.state, { type: "load.resolved", attempt, items }, config);
  return { state: done.state, attempt };
}

describe("transitionPicker", () => {
  it("loads, then sections an empty query as Suggested/Favorites/Recent/Free/provider", () => {
    const { state } = loadedState();
    assert.equal(state.status, "ready");
    assert.deepEqual(
      state.sections.map((section) => section.title),
      ["Suggested", "Free", "a", "b", "src"],
    );
    assert.equal(state.flat[0]?.id, "model:a/free");
  });

  it("places favorites and recents in their curated sections", () => {
    const start = transitionPicker(createPickerState(), { type: "items.reload" }, config);
    const withMeta: PickerConfigFor<unknown> = {
      ...config,
      favorites: new Set(["file:src/x.ts"]),
      recents: ["model:b/paid"],
    };
    const done = transitionPicker(
      start.state,
      { type: "load.resolved", attempt: start.state.attempt, items },
      withMeta,
    );
    assert.deepEqual(done.state.sections.map((section) => section.title).slice(0, 4), [
      "Suggested",
      "Favorites",
      "Recent",
      "Free",
    ]);
  });

  it("flattens to a single section while searching", () => {
    const { state, attempt } = loadedState();
    const searching = transitionPicker(state, { type: "query.change", value: "paid" }, config);
    assert.equal(searching.state.status, "loading");
    const done = transitionPicker(
      searching.state,
      { type: "load.resolved", attempt: searching.state.attempt, items },
      config,
    );
    assert.equal(done.state.sections.length, 1);
    assert.deepEqual(
      done.state.flat.map((row) => row.id),
      ["model:b/paid"],
    );
    assert.equal(attempt >= 0, true);
  });

  it("ignores stale load results (epoch guard)", () => {
    const { state } = loadedState();
    const searching = transitionPicker(state, { type: "query.change", value: "free" }, config);
    const stale = transitionPicker(
      searching.state,
      { type: "load.resolved", attempt: searching.state.attempt - 1, items: [] },
      config,
    );
    assert.equal(stale.state, searching.state);
  });

  it("reports failed loads and still accepts a late resolution", () => {
    const start = transitionPicker(createPickerState(), { type: "items.reload" }, config);
    const failed = transitionPicker(
      start.state,
      { type: "load.failed", attempt: start.state.attempt },
      config,
    );
    assert.equal(failed.state.status, "failed");
    const late = transitionPicker(
      failed.state,
      { type: "load.resolved", attempt: start.state.attempt, items },
      config,
    );
    assert.equal(late.state.status, "ready");
    assert.equal(late.state.flat.length > 0, true);
  });

  it("moves the highlight with wrap-around, home/end, and paging", () => {
    const { state } = loadedState();
    const down = transitionPicker(state, { type: "active.move", delta: 1 }, config);
    assert.equal(selectActiveRow(down.state)?.id, state.flat[1]?.id);
    const wrapped = transitionPicker(down.state, { type: "active.move", delta: -2 }, config);
    assert.equal(selectActiveRow(wrapped.state)?.id, state.flat[state.flat.length - 1]?.id);
    const home = transitionPicker(wrapped.state, { type: "active.first" }, config);
    assert.equal(selectActiveRow(home.state)?.id, state.flat[0]?.id);
    const page = transitionPicker(
      home.state,
      { type: "active.page", delta: 1 },
      { ...config, pageSize: 2 },
    );
    assert.equal(selectPreviewRow(page.state)?.id, state.flat[2]?.id);
  });

  it("breaks typed-query fuzzy ties with the domain ranker (score primary, rank secondary)", () => {
    // Two rows with identical titles score identically; provider order puts
    // the low-value one first, the ranker (free first) must win the tie.
    const tied: Row<unknown>[] = [
      { id: "model:p/paid", title: "alpha", category: "p", data: { free: false } },
      { id: "model:p/free", title: "alpha", category: "p", data: { free: true } },
    ];
    const ranked: PickerConfigFor<unknown> = {
      ...config,
      rank: (a, b) =>
        Number((b.data as { free?: boolean }).free === true) -
        Number((a.data as { free?: boolean }).free === true),
    };
    const start = transitionPicker(createPickerState("alpha"), { type: "items.reload" }, ranked);
    const done = transitionPicker(
      start.state,
      { type: "load.resolved", attempt: start.state.attempt, items: tied },
      ranked,
    );
    assert.deepEqual(
      done.state.flat.map((row) => row.id),
      ["model:p/free", "model:p/paid"],
    );
  });

  it("wraps backward paging past the start to a valid row (graphify P2 regression)", () => {
    const { state } = loadedState();
    const atOne = transitionPicker(state, { type: "active.set", index: 1 }, config);
    const paged = transitionPicker(
      atOne.state,
      { type: "active.page", delta: -1 },
      { ...config, pageSize: 10 },
    );
    const row = selectActiveRow(paged.state);
    assert.ok(row !== undefined, "highlight must stay in range after backward paging");
    // ((1 - 10) mod 5) normalized into [0, 5) is 1.
    assert.equal(paged.state.activeIndex, 1);
    const submitted = transitionPicker(paged.state, { type: "submit" }, config);
    assert.equal(submitted.effects.length, 1);
  });

  it("emits a select effect on submit", () => {
    const { state } = loadedState();
    const submitted = transitionPicker(state, { type: "submit" }, config);
    assert.equal(submitted.handled, true);
    assert.deepEqual(submitted.effects, [{ type: "select", row: state.flat[0] }]);
  });

  it("ignores every event once disposed", () => {
    const { state } = loadedState();
    const disposed = transitionPicker(state, { type: "disposed" }, config);
    assert.equal(disposed.state.status, "disposed");
    const after = transitionPicker(disposed.state, { type: "query.change", value: "x" }, config);
    assert.equal(after.state, disposed.state);
  });
});

describe("createPickerSession", () => {
  const provider: Provider<unknown> = {
    id: "fake",
    title: "Fake",
    async items() {
      return items;
    },
  };

  it("settles the initial load headlessly", async () => {
    const session = createPickerSession(provider, config);
    await session.settle();
    assert.equal(session.state.status, "ready");
    // 3 items + Suggested and Free duplicates of the free model.
    assert.equal(session.state.flat.length, 5);
    session.dispose();
    assert.equal(session.state.status, "disposed");
  });

  it("marks a rejecting provider failed (no unhandled rejection)", async () => {
    const broken: Provider<unknown> = {
      id: "broken",
      title: "Broken",
      items: async () => {
        throw new Error("source down");
      },
    };
    const session = createPickerSession(broken, config);
    await session.settle();
    assert.equal(session.state.status, "failed");
    session.dispose();
  });

  it("marks a slow provider failed after the load timeout", async () => {
    const slow: Provider<unknown> = {
      id: "slow",
      title: "Slow",
      items: () => new Promise(() => {}),
    };
    const session = createPickerSession(slow, config, { loadTimeoutMs: 20 });
    await session.settle();
    assert.equal(session.state.status, "failed");
    session.dispose();
  });
});
