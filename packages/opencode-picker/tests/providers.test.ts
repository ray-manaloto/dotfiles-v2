import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  createFilesProvider,
  createModelsProvider,
  createSessionsProvider,
  parseLsFilesOutput,
  parseModelRoster,
  parseModelsOutput,
  parseSessionsOutput,
  splitModelId,
} from "../src/providers/index.ts";
import type { CommandRunner } from "../src/types.ts";

const runnerReturning = (text: string) => (async () => text) as unknown as CommandRunner;

describe("parseModelsOutput", () => {
  it("keeps provider/model lines, drops blanks, comments, and malformed lines", () => {
    const text =
      "opencode/deepseek-v4.1-flash-free\nanthropic/claude-opus-4-8\n\n# comment\nbadline\n/x\nx/\n";
    assert.deepEqual(parseModelsOutput(text), [
      "opencode/deepseek-v4.1-flash-free",
      "anthropic/claude-opus-4-8",
    ]);
  });
});

describe("splitModelId", () => {
  it("splits on the first slash only", () => {
    assert.deepEqual(splitModelId("openai/gpt-5/chat"), {
      providerID: "openai",
      modelID: "gpt-5/chat",
    });
    assert.deepEqual(splitModelId("bare"), { providerID: "", modelID: "bare" });
  });
});

describe("parseModelRoster", () => {
  it("parses {models:[...]} and bare arrays, tolerates garbage", () => {
    const roster = parseModelRoster(
      JSON.stringify({ models: [{ id: "a/b", providerID: "a", free: true }] }),
    );
    assert.equal(roster.get("a/b")?.free, true);
    assert.equal(parseModelRoster("not json").size, 0);
    assert.equal(parseModelRoster("{}").size, 0);
  });
});

describe("createModelsProvider", () => {
  it("merges roster facts over CLI lines and appends roster-only models", async () => {
    const provider = createModelsProvider({
      runner: runnerReturning("opencode/deepseek-v4.1-flash-free\nanthropic/claude-opus-4-8\n"),
      roster: parseModelRoster(
        JSON.stringify([
          {
            id: "opencode/deepseek-v4.1-flash-free",
            providerID: "opencode",
            free: true,
            contextWindow: 200_000,
          },
          { id: "future/model-x", providerID: "future", free: false },
        ]),
      ),
    });
    const rows = await provider.items("");
    assert.equal(rows.length, 3);
    assert.equal(rows[0]?.data.free, true);
    assert.equal(rows[0]?.badge, "free");
    assert.match(rows[0]?.description ?? "", /200k ctx/);
    assert.equal(rows[2]?.id, "model:future/model-x");
  });

  it("prefers injected client ids and skips the CLI", async () => {
    let ran = false;
    const provider = createModelsProvider({
      runner: (async () => {
        ran = true;
        return "";
      }) as unknown as CommandRunner,
      clientModelIDs: async () => ["p/m1", "p/m1", "p/m2"],
    });
    const rows = await provider.items("");
    assert.equal(ran, false);
    assert.deepEqual(
      rows.map((row) => row.id),
      ["model:p/m1", "model:p/m2"],
    );
  });
});

describe("parseSessionsOutput", () => {
  it("parses {data:[...]} and bare arrays, tolerates garbage", () => {
    assert.equal(
      parseSessionsOutput(JSON.stringify({ data: [{ id: "ses_1" }, { nope: 1 }] })).length,
      1,
    );
    assert.equal(parseSessionsOutput(JSON.stringify([{ id: "ses_2" }])).length, 1);
    assert.deepEqual(parseSessionsOutput("not json"), []);
  });
});

describe("createSessionsProvider", () => {
  it("describes rows with directory basename and relative age", async () => {
    const provider = createSessionsProvider({
      runner: runnerReturning(
        JSON.stringify({
          data: [
            {
              id: "ses_1",
              title: "Build picker",
              time: { created: 1000, updated: 2000 },
              location: { directory: "/work/dotfiles-v2" },
            },
          ],
        }),
      ),
      now: () => 2000 + 3_600_000,
    });
    const [row] = await provider.items("");
    assert.equal(row?.title, "Build picker");
    assert.equal(row?.description, "dotfiles-v2 · 1h ago");
    assert.equal(row?.data.sessionID, "ses_1");
  });

  it("falls back to the session id when untitled", async () => {
    const provider = createSessionsProvider({
      runner: runnerReturning(JSON.stringify({ data: [{ id: "ses_no_title" }] })),
    });
    const [row] = await provider.items("");
    assert.equal(row?.title, "ses_no_title");
  });
});

describe("files provider", () => {
  it("parses git ls-files output including quoted paths", () => {
    assert.deepEqual(parseLsFilesOutput('a.ts\n"b c.ts"\n\nsrc/x.ts\n'), [
      "a.ts",
      "b c.ts",
      "src/x.ts",
    ]);
  });

  it("parses -z output (NUL-separated, unicode and spaces unquoted)", () => {
    assert.deepEqual(parseLsFilesOutput("a.ts\0ünïcode b.ts\0src/x.ts\0"), [
      "a.ts",
      "ünïcode b.ts",
      "src/x.ts",
    ]);
  });
});

describe("provider failure isolation", () => {
  const failing = (async () => {
    throw new Error("binary missing");
  }) as unknown as CommandRunner;

  it("models: CLI failure yields a disabled error row, not a rejection", async () => {
    const rows = await createModelsProvider({ runner: failing }).items("");
    assert.equal(rows.length, 1);
    assert.equal(rows[0]?.disabled, true);
    assert.match(rows[0]?.id ?? "", /^error:/);
    assert.match(rows[0]?.description ?? "", /binary missing/);
  });

  it("sessions: CLI failure yields a disabled error row, not a rejection", async () => {
    const rows = await createSessionsProvider({ runner: failing }).items("");
    assert.equal(rows.length, 1);
    assert.equal(rows[0]?.disabled, true);
    assert.match(rows[0]?.title ?? "", /Sessions unavailable/);
  });

  it("files: runner failure yields a disabled error row, not a rejection", async () => {
    const rows = await createFilesProvider({ runner: failing }).items("");
    assert.equal(rows.length, 1);
    assert.equal(rows[0]?.disabled, true);
  });

  it("forwards the AbortSignal to the runner", async () => {
    let seenSignal: AbortSignal | undefined;
    const runner = (async (
      _file: string,
      _args: readonly string[],
      opts?: { signal?: AbortSignal },
    ) => {
      seenSignal = opts?.signal;
      return "p/m1\n";
    }) as unknown as CommandRunner;
    const controller = new AbortController();
    await createModelsProvider({ runner }).items("", controller.signal);
    assert.equal(seenSignal, controller.signal);
  });
});
