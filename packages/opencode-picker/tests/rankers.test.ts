import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  applyRank,
  commandComparator,
  costPerIntelligence,
  fileComparator,
  fileFrecency,
  modelComparator,
  sessionComparator,
  type ModelFact,
  type ModelRowData,
} from "../src/rankers.ts";
import type { Row } from "../src/types.ts";

const weights = { freeFirst: true, valueFirst: true };

function modelRow(id: string, fact: Partial<ModelFact>): Row<ModelRowData> {
  const [providerID, modelID] = [id.split("/")[0]!, id.split("/").slice(1).join("/")];
  return {
    id: `model:${id}`,
    title: modelID,
    category: providerID,
    data: { id, providerID, modelID, ...fact },
  };
}

describe("costPerIntelligence", () => {
  it("divides cost by intelligence and sorts missing facts last", () => {
    assert.equal(
      costPerIntelligence({ id: "a/b", providerID: "a", costPerMTok: 10, intelligenceIndex: 50 }),
      0.2,
    );
    assert.equal(costPerIntelligence({ id: "a/b", providerID: "a" }), Infinity);
    assert.equal(
      costPerIntelligence({ id: "a/b", providerID: "a", costPerMTok: 1, intelligenceIndex: 0 }),
      Infinity,
    );
  });
});

describe("modelComparator", () => {
  it("puts free tier first, then cost-per-intelligence ascending", () => {
    const paidCheap = modelRow("p/cheap", { costPerMTok: 0.1, intelligenceIndex: 10 });
    const paidValue = modelRow("p/value", { costPerMTok: 1, intelligenceIndex: 100 });
    const freeWeak = modelRow("p/free", { free: true, costPerMTok: 0, intelligenceIndex: 1 });
    const ranked = applyRank([paidCheap, paidValue, freeWeak], modelComparator(weights));
    assert.deepEqual(
      ranked.map((row) => row.id),
      ["model:p/free", "model:p/value", "model:p/cheap"],
    );
  });

  it("breaks value ties by intelligence, then context, and puts fact-less models last", () => {
    const small = modelRow("p/small", {
      costPerMTok: 2,
      intelligenceIndex: 50,
      contextWindow: 32_000,
    });
    const large = modelRow("p/large", {
      costPerMTok: 2,
      intelligenceIndex: 50,
      contextWindow: 200_000,
    });
    const unknown = modelRow("p/unknown", {});
    const ranked = applyRank([unknown, small, large], modelComparator(weights));
    assert.deepEqual(
      ranked.map((row) => row.id),
      ["model:p/large", "model:p/small", "model:p/unknown"],
    );
  });
});

describe("missing-value tie-breakers (graphify P2 regressions)", () => {
  it("sessions without updatedMs fall back to createdMs, then title (no NaN)", () => {
    const rows: Row<unknown>[] = [
      { id: "b", title: "Beta", data: { sessionID: "b", createdMs: 100 } },
      { id: "a", title: "Alpha", data: { sessionID: "a", createdMs: 100 } },
      { id: "c", title: "Gamma", data: { sessionID: "c", createdMs: 300 } },
      { id: "d", title: "Delta", data: { sessionID: "d" } },
    ];
    assert.deepEqual(
      applyRank(rows, sessionComparator()).map((row) => row.id),
      ["c", "a", "b", "d"],
    );
  });

  it("fact-less models fall back to title order (no NaN)", () => {
    const rows = [modelRow("p/zeta", {}), modelRow("p/alpha", {})];
    assert.deepEqual(
      applyRank(rows, modelComparator(weights)).map((row) => row.id),
      ["model:p/alpha", "model:p/zeta"],
    );
  });
});

describe("sessionComparator", () => {
  it("orders by most recently updated first", () => {
    const rows: Row<unknown>[] = [
      { id: "old", title: "Old", data: { sessionID: "old", updatedMs: 100, createdMs: 50 } },
      { id: "new", title: "New", data: { sessionID: "new", updatedMs: 300, createdMs: 50 } },
      { id: "mid", title: "Mid", data: { sessionID: "mid", updatedMs: 200, createdMs: 50 } },
    ];
    assert.deepEqual(
      applyRank(rows, sessionComparator()).map((row) => row.id),
      ["new", "mid", "old"],
    );
  });
});

describe("fileComparator / fileFrecency", () => {
  const day = 86_400_000;
  const now = 100 * day;

  it("decays frecency with age", () => {
    const fresh = fileFrecency({ path: "a.ts", opens: 10, lastOpenedMs: now - day }, now);
    const stale = fileFrecency({ path: "b.ts", opens: 10, lastOpenedMs: now - 30 * day }, now);
    assert.ok(fresh > stale);
  });

  it("matches history keyed by full row id (plugin boundary ids carry the file: prefix)", () => {
    // Regression (SubQ finding 1): recents store full row ids (`file:<path>`);
    // history keyed by those ids must hit rows whose id is the same string.
    const history = new Map([["file:src/a.ts", { path: "src/a.ts", opens: 5, lastOpenedMs: now }]]);
    const rows: Row<unknown>[] = [
      { id: "file:top.ts", title: "top.ts", data: null },
      { id: "file:src/a.ts", title: "src/a.ts", data: null },
    ];
    assert.deepEqual(
      applyRank(rows, fileComparator(history, now)).map((row) => row.id),
      ["file:src/a.ts", "file:top.ts"],
    );
  });

  it("ranks history above no-history, shallower paths win ties", () => {
    const history = new Map([["src/a.ts", { path: "src/a.ts", opens: 3, lastOpenedMs: now }]]);
    const rows: Row<unknown>[] = [
      { id: "deep/nested/file.ts", title: "deep/nested/file.ts", data: null },
      { id: "top.ts", title: "top.ts", data: null },
      { id: "src/a.ts", title: "src/a.ts", data: null },
    ];
    assert.deepEqual(
      applyRank(rows, fileComparator(history, now)).map((row) => row.id),
      ["src/a.ts", "top.ts", "deep/nested/file.ts"],
    );
  });
});

describe("commandComparator", () => {
  it("orders by usage count, then recency", () => {
    const history = new Map([
      ["a", { id: "a", count: 2, lastUsedMs: 100 }],
      ["b", { id: "b", count: 5, lastUsedMs: 50 }],
    ]);
    const rows: Row<unknown>[] = [
      { id: "a", title: "A", data: null },
      { id: "b", title: "B", data: null },
      { id: "c", title: "C", data: null },
    ];
    assert.deepEqual(
      applyRank(rows, commandComparator(history)).map((row) => row.id),
      ["b", "a", "c"],
    );
  });
});

describe("applyRank", () => {
  it("is stable for equal keys", () => {
    const rows: Row<unknown>[] = [
      { id: "1", title: "same", data: null },
      { id: "2", title: "same", data: null },
      { id: "3", title: "same", data: null },
    ];
    assert.deepEqual(
      applyRank(rows, () => 0).map((row) => row.id),
      ["1", "2", "3"],
    );
  });
});
