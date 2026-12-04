import { expect, test } from "claude-code/testing";

import { parseWhere, segmentsFor } from "./register";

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

test("segments are cut from the right to fit the columns", () => {
  expect(segmentsFor(WHERE, 500).map((s) => s.key)).toEqual(["role", "net", "tree", "plan", "sys"]);
  expect(segmentsFor(WHERE, 14).map((s) => s.key)).toEqual(["role"]);
  expect(segmentsFor({ ...WHERE, style: "flat" }, 500)[0]?.text).toBe("ctr-mac");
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
