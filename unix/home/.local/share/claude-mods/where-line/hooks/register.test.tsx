import { expect, test } from "claude-code/testing";

import {
  cellWidth,
  clipStart,
  displayRows,
  fitStatus,
  packRows,
  parseWhere,
  segmentsFor,
  visibleWidth,
  wrapStatus,
} from "./register";

test("clipping keeps a segment's icon, drops orphaned marks, and counts more emoji as wide", () => {
  const icon = "";
  const seg = { key: "tree", text: `${icon} /${"deep/".repeat(20)}end`, bg: "blue" };
  const text = packRows([seg], 20, 1)[0]?.[0]?.text ?? "";
  expect(text.startsWith(`${icon} …`)).toBe(true);
  expect(text.endsWith("end")).toBe(true);
  expect(cellWidth(text) + 3).toBeLessThanOrEqual(20);
  expect(clipStart("xé", 1)).toBe("…");
  expect(cellWidth("\u{1f680}✅")).toBe(4);
});

// Fake values only: this repository is public.
const WHERE = {
  role: "ctr-mac",
  kind: "ctr",
  node: "dotfiles-v2-mac",
  ip: "100.64.0.10",
  tailnet: "tailnet-example.ts.net",
  worktree: "dotfiles-v2-demo",
  path: "/srv/example/dotfiles-v2-demo",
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
  // The folder segment shows the absolute checkout path, else the worktree slug.
  const flat = { ...WHERE, style: "flat" };
  expect(segmentsFor(flat).find((s) => s.key === "tree")?.text).toBe(
    "/srv/example/dotfiles-v2-demo",
  );
  expect(segmentsFor({ ...flat, path: "" }).find((s) => s.key === "tree")?.text).toBe(
    "dotfiles-v2-demo",
  );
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
  expect((await ui.find({ type: "Text", text: /claude row/ }))?.text).toBe("claude row");
  expect((await ui.find({ type: "Text", text: /ctr-mac/ })) ?? null).toBe(null);
  await ui.unmount();
});

const SEP = "\u001b[38;5;245m │ \u001b[0m";
const WIDE = ["repo ⎇ wt/branch", "Opus 5.5 · medium · think", "wk 46%", "$0.42 +10/-2"].join(SEP);

test("the hook hands the engine the wrapped statusLine, within maxRows", async ($, on) => {
  const seen: (string | null)[] = [];
  on("process.run", () => ({
    value: { ...RUN, exitCode: 0, stdout: `${JSON.stringify(WHERE)}\n` },
  }));
  on("session.start", (_, e) => ({ cwd: e.cwd }));
  on("ui.render", ($, e) => {
    const text = (e as unknown as { props: { text: string | null } }).props.text;
    seen.push(text);
    const { Text } = $.ui.resolve(e);
    return <Text>{`engine ${text === null ? "null" : text.split("\n").length}`}</Text>;
  });
  await $.session.start({ cwd: "/", surface: "terminal", isInteractive: true });

  // Wide line, room to spare: wrapped rows, every row within the width, where rows below.
  const ui = await $.ui.mount(statusLine(WIDE, 5, 34));
  const wrapped = seen.at(-1) ?? "";
  expect(wrapped.split("\n").length).toBeGreaterThan(1);
  for (const r of wrapped.split("\n")) expect(visibleWidth(r)).toBeLessThanOrEqual(32);
  expect(wrapped.split("\n").join(SEP)).toBe(WIDE);
  expect((await ui.find({ type: "Text", text: /ctr-mac/ }))?.text).toContain("ctr-mac");
  await ui.unmount();

  // The wrap would not fit in one row: the engine gets the line unchanged, and no where row.
  const tight = await $.ui.mount(statusLine(WIDE, 1, 34));
  expect(seen.at(-1)).toBe(WIDE);
  expect((await tight.find({ type: "Text", text: /ctr-mac/ })) ?? null).toBe(null);
  await tight.unmount();

  // No command output yet: null passes through and the where rows still draw.
  const empty = await $.ui.mount(statusLine(null, 5, 200));
  expect(seen.at(-1)).toBe(null);
  expect((await empty.find({ type: "Text", text: /ctr-mac/ }))?.text).toContain("ctr-mac");
  await empty.unmount();
});

test("fitStatus keeps a line without separators and a leading empty segment", () => {
  expect(fitStatus("no separators here at all", 5, 5)).toBe("no separators here at all");
  expect(fitStatus(`${SEP}abc${SEP}def`, 7, 5)?.split("\n").join(SEP)).toBe(`${SEP}abc${SEP}def`);
  expect(fitStatus(null, 10, 5)).toBe(null);
  expect(fitStatus(WIDE, 34, 0)).toBe(WIDE);
});

test("width counts terminal cells: wide characters take two, combining marks none", () => {
  expect(cellWidth("abc")).toBe(3);
  expect(cellWidth("日本")).toBe(4);
  expect(cellWidth("é")).toBe(1);
  expect(visibleWidth("\u001b[38;5;245m日\u001b[0m")).toBe(2);
});

test("a segment wider than the row keeps the tail of its text and fits", () => {
  const long = { key: "tree", text: `/${"deep/".repeat(40)}checkout`, bg: "blue" };
  const rows = packRows([long], 30, 5);
  expect(rows.length).toBe(1);
  const text = rows[0]?.[0]?.text ?? "";
  expect(text.startsWith("…")).toBe(true);
  expect(text.endsWith("checkout")).toBe(true);
  expect(cellWidth(text) + 3).toBeLessThanOrEqual(30);
  expect(clipStart("日本語", 4)).toBe("…語");
  expect(packRows([long], 3, 5)).toEqual([]);
});

test("rows are budgeted by what the terminal shows, wrapped lines included", () => {
  expect(displayRows(null, 10)).toBe(0);
  expect(displayRows("short\n", 10)).toBe(2);
  expect(displayRows("x".repeat(25), 10)).toBe(3);
  // A separator-free line too wide for one row is left as is and counts its wrapped rows.
  expect(fitStatus("x".repeat(25), 10, 2)).toBe("x".repeat(25));
});

test("wrap counting moves a wide glyph that does not fit the row's last cell", () => {
  // Five two-cell glyphs at three columns: one per row, so five rows, not ceil(10 / 3).
  expect(displayRows("\u65e5".repeat(5), 3)).toBe(5);
  expect(displayRows("a\u65e5\u65e5", 3)).toBe(2);
  expect(displayRows("x".repeat(6), 3)).toBe(2);
});

test("control characters from the helper never reach the row", () => {
  const w = parseWhere(JSON.stringify({ role: "mac", path: "/tmp/a\nb\tc\u001b[31md" }));
  expect(w?.path).toBe("/tmp/a?b?c?[31md");
  const rows = packRows(segmentsFor(w as NonNullable<typeof w>), 80, 5);
  for (const r of rows)
    for (const s of r) expect(/[\u0000-\u001f\u007f-\u009f]/.test(s.text)).toBe(false);
});
