import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  createFuzzysortMatcher,
  createSubsequenceMatcher,
  getDefaultMatcher,
  searchRows,
} from "../src/matcher.ts";
import { DEFAULT_PICKER_CONFIG, mergePickerConfig } from "../src/config.ts";
import type { Row } from "../src/types.ts";

describe("fuzzysort matcher", () => {
  it("scores an exact match as 1 with all positions", async () => {
    const matcher = await createFuzzysortMatcher();
    const hit = matcher.score("twitch", "twitch");
    assert.equal(hit?.score01, 1);
    assert.deepEqual(hit?.positions, [0, 1, 2, 3, 4, 5]);
  });

  it("scores a partial match in (0, 1] with positions", async () => {
    const matcher = await createFuzzysortMatcher();
    const hit = matcher.score("gpt", "openai/gpt-5");
    assert.ok(hit !== null);
    assert.ok(hit.score01 > 0.7 && hit.score01 <= 1, `score=${hit.score01}`);
    assert.deepEqual(hit.positions, [7, 8, 9]);
  });

  it("returns null when the needle is not a subsequence", async () => {
    const matcher = await createFuzzysortMatcher();
    assert.equal(matcher.score("xyz", "twitch"), null);
  });
});

describe("subsequence fallback matcher", () => {
  it("matches subsequences and rejects non-subsequences", () => {
    const matcher = createSubsequenceMatcher();
    const hit = matcher.score("tw", "twitch");
    assert.ok(hit !== null);
    assert.deepEqual(hit.positions, [0, 1]);
    assert.equal(matcher.score("wz", "twitch"), null);
  });
});

describe("getDefaultMatcher", () => {
  it("resolves to the fuzzysort backend when installed", async () => {
    const matcher = await getDefaultMatcher();
    assert.equal(matcher.name, "fuzzysort");
  });
});

describe("searchRows", () => {
  const rows: Row<unknown>[] = [
    { id: "1", title: "twitch", category: "stream", data: null },
    { id: "2", title: "twitter", category: "social", data: null },
    { id: "3", title: "cat", data: null },
  ];

  it("weights the title field 2x and drops sub-threshold rows (0.7 scale)", async () => {
    const matcher = await createFuzzysortMatcher();
    const hits = searchRows("tw", rows, matcher, DEFAULT_PICKER_CONFIG.fieldWeights, 0.7);
    assert.deepEqual(
      hits.map((hit) => hit.row.id),
      ["1", "2"],
    );
    assert.ok(hits[0]!.score01 > hits[1]!.score01);
  });

  it("returns every row untouched for an empty query", async () => {
    const matcher = await createFuzzysortMatcher();
    const hits = searchRows("", rows, matcher, DEFAULT_PICKER_CONFIG.fieldWeights, 0.7);
    assert.deepEqual(
      hits.map((hit) => hit.row.id),
      ["1", "2", "3"],
    );
  });

  it("is stable: equal scores keep input order", async () => {
    const matcher = createSubsequenceMatcher();
    const tied: Row<unknown>[] = [
      { id: "a", title: "alpha", data: null },
      { id: "b", title: "alpha", data: null },
    ];
    const hits = searchRows("alpha", tied, matcher, { title: 1, category: 0, searchText: 0 }, 0);
    assert.deepEqual(
      hits.map((hit) => hit.row.id),
      ["a", "b"],
    );
  });

  it("excludes disabled rows", async () => {
    const matcher = await createFuzzysortMatcher();
    const withDisabled: Row<unknown>[] = [{ id: "x", title: "twitch", disabled: true, data: null }];
    assert.deepEqual(
      searchRows("tw", withDisabled, matcher, DEFAULT_PICKER_CONFIG.fieldWeights, 0),
      [],
    );
  });
});

describe("mergePickerConfig", () => {
  it("applies defaults and rejects out-of-range values", () => {
    assert.equal(mergePickerConfig().threshold, 0.7);
    assert.equal(mergePickerConfig({ threshold: 0.5 }).threshold, 0.5);
    assert.throws(() => mergePickerConfig({ threshold: -1 }), TypeError);
    assert.throws(
      () => mergePickerConfig({ fieldWeights: { title: -2, category: 1, searchText: 1 } }),
      TypeError,
    );
    assert.throws(() => mergePickerConfig({ loadTimeoutMs: 0 }), TypeError);
  });
});
