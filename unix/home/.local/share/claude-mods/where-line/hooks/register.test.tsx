import { expect, test } from "claude-code/testing";

import { packRows, parseWhere, segmentsFor, visibleWidth, wrapStatus } from "./register";

// Fake values only: this repository is public.
const WHERE = {
  role: "ctr-mac",
  kind: "ctr",
  node: "dotfiles-v2-mac",
  ip: "100.64.0.10",
  tailnet: "tailnet-example.ts.net",
  worktree: "dotfiles-v2-demo",
  plan: "2026-01-01-demo",
  load: "1.50",
  mem_free: "80",
  style: "powerline",
};

const RUN = {
  exitCode: 0,
  stdout: "",
  stderr: "",
  isStdoutTruncated: false,
  isStderrTruncated: false,
};

const statusLine = (text: string | null, maxRows: number, columns: number) =>
  ({
    plugin: "where-line",
    surface: "terminal",
    component: "StatusLine",
    props: { text, isManaged: false, isWorking: false, maxRows, columns },
  }) as const;

test("parseWhere keeps the known string fields and refuses junk", () => {
  expect(parseWhere(JSON.stringify(WHERE))?.role).toBe("ctr-mac");
  expect(parseWhere("not json")).toBe(null);
  expect(parseWhere('{"role": ""}')).toBe(null);
  expect(parseWhere('{"role": "mac", "ip": 7}')?.ip).toBe("");
});

test("segments pack onto rows that fit the columns, up to the rows left", () => {
  const segs = segmentsFor(WHERE);
  expect(segs.map((s) => s.key)).toEqual(["role", "net", "tree", "plan", "sys"]);
  expect(segmentsFor({ ...WHERE, style: "flat" })[0]?.text).toBe("ctr-mac");
  expect(packRows(segs, 500, 5).map((r) => r.length)).toEqual([5]);
  const narrow = packRows(segs, 60, 5);
  expect(narrow.flat().map((s) => s.key)).toEqual(["role", "net", "tree", "plan", "sys"]);
  expect(narrow.length).toBeGreaterThan(1);
  expect(packRows(segs, 60, 1).length).toBe(1);
  expect(packRows(segs, 60, 0)).toEqual([]);
});

test("a statusline wider than the columns wraps at its separators", () => {
  const sep = "\u001b[38;5;245m │ \u001b[0m";
  const line = ["\u001b[38;5;39mrepo\u001b[0m", "Opus 5.5 · medium", "wk 46%", "$0.42"].join(sep);
  expect(visibleWidth(line)).toBe(4 + 3 + 17 + 3 + 6 + 3 + 5);
  expect(wrapStatus(line, 200)).toBe(line);
  const rows = wrapStatus(line, 26).split("\n");
  expect(rows.length).toBeGreaterThan(1);
  for (const r of rows) expect(visibleWidth(r)).toBeLessThanOrEqual(26);
  expect(rows.join(sep)).toBe(line);
});

test("the row is drawn under the statusLine output once the helper answered", async ($, on) => {
  on("process.run", () => ({
    value: { ...RUN, exitCode: 0, stdout: `${JSON.stringify(WHERE)}\n` },
  }));
  on("session.start", (_, e) => ({ cwd: e.cwd }));
  on("ui.render", ($, e) => {
    const { Text } = $.ui.resolve(e);
    return <Text>claude row</Text>;
  });

  await $.session.start({ cwd: "/", surface: "terminal", isInteractive: true });

  const ui = await $.ui.mount(statusLine("claude row", 5, 200));
  expect((await ui.find({ type: "Text", text: /claude row/ }))?.text).toBe("claude row");
  expect((await ui.find({ type: "Text", text: /ctr-mac/ }))?.text).toContain("ctr-mac");
  await ui.unmount();

  // No spare row: only the statusLine output.
  const tight = await $.ui.mount(statusLine("claude row", 1, 200));
  expect((await tight.find({ type: "Text", text: /ctr-mac/ })) ?? null).toBe(null);
  await tight.unmount();
});

test("a failing helper leaves only the statusLine output", async ($, on) => {
  on("process.run", () => ({ value: { ...RUN, exitCode: 1, stderr: "boom" } }));
  on("session.start", (_, e) => ({ cwd: e.cwd }));
  on("ui.render", ($, e) => {
    const { Text } = $.ui.resolve(e);
    return <Text>claude row</Text>;
  });

  await $.session.start({ cwd: "/", surface: "terminal", isInteractive: true });
  const ui = await $.ui.mount(statusLine("claude row", 5, 200));
  expect((await ui.find({ type: "Text", text: /ctr-mac/ })) ?? null).toBe(null);
  await ui.unmount();
});
