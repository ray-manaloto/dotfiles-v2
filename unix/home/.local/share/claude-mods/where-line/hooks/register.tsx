import { atom, read, update } from "claude-code";
import type { EngineInterface, Register } from "claude-code";

import type { Where } from "../types";

// Where this session runs, refreshed off the render path: `claude-where` (managed at
// ~/.local/bin/claude-where) runs at session start and every REFRESH_MS, and the row is
// drawn from the cached answer. The statusLine command's own output (statusline.sh,
// which also keeps the rate-limit cache for agent-tab-health) is drawn unchanged above
// the row. Without this mod, or on a Claude Code without the StatusLine render site,
// the plain statusline.sh line is all that shows.

const where = atom({ plugin: "where-line", key: "where" } as const, null);

const REFRESH_MS = 30_000;
const HELPER = ["sh", "-c", 'exec "$HOME/.local/bin/claude-where"'] as const;

const ARROW = "";
const ICON = {
  mac: "",
  linux: "",
  ctr: "",
  vm: "",
  net: "",
  tree: "",
  plan: "",
  sys: "",
} as const;

const COLOR = {
  host: "blue",
  vm: "magenta",
  ctr: "cyan",
  net: "green",
  tree: "yellow",
  plan: "#d97757",
  sys: "gray",
} as const;

export type Segment = { key: string; text: string; bg: string };

const KEYS: readonly (keyof Where)[] = [
  "role",
  "kind",
  "node",
  "ip",
  "tailnet",
  "worktree",
  "plan",
  "load",
  "mem_free",
  "style",
];

/** Parses one helper line; anything that is not the expected object is null. */
export function parseWhere(stdout: string): Where | null {
  try {
    const raw: unknown = JSON.parse(stdout.trim());
    if (raw === null || typeof raw !== "object") return null;
    const obj = raw as Record<string, unknown>;
    const out = {} as Where;
    for (const k of KEYS) out[k] = typeof obj[k] === "string" ? (obj[k] as string) : "";
    return out.role ? out : null;
  } catch {
    return null;
  }
}

/** Every segment the answer has, in display order. */
export function segmentsFor(w: Where): Segment[] {
  const glyphs = w.style !== "flat";
  const icon = (i: string, s: string) => (glyphs ? `${i} ${s}` : s);
  const kindIcon =
    w.kind === "ctr"
      ? ICON.ctr
      : w.kind === "vm"
        ? ICON.vm
        : w.role === "mac"
          ? ICON.mac
          : ICON.linux;
  const all: Segment[] = [
    {
      key: "role",
      text: icon(kindIcon, w.role),
      bg: COLOR[w.kind === "ctr" ? "ctr" : w.kind === "vm" ? "vm" : "host"],
    },
  ];
  const net = [w.node, w.ip, w.tailnet.split(".")[0]].filter(Boolean).join(" · ");
  if (net) all.push({ key: "net", text: icon(ICON.net, net), bg: COLOR.net });
  if (w.worktree) all.push({ key: "tree", text: icon(ICON.tree, w.worktree), bg: COLOR.tree });
  if (w.plan && w.plan !== w.worktree)
    all.push({ key: "plan", text: icon(ICON.plan, w.plan), bg: COLOR.plan });
  const sys = [w.load && `load ${w.load}`, w.mem_free && `${w.mem_free}% free`]
    .filter(Boolean)
    .join(" · ");
  if (sys) all.push({ key: "sys", text: icon(ICON.sys, sys), bg: COLOR.sys });
  return all;
}

/** Packs segments into rows of at most `columns` cells, at most `maxRows` rows. */
export function packRows(segs: Segment[], columns: number, maxRows: number): Segment[][] {
  // Each segment takes its text, one space either side, and a separator cell.
  const cost = (s: Segment) => [...s.text].length + 3;
  const rows: Segment[][] = [];
  let row: Segment[] = [];
  let used = 0;
  for (const s of segs) {
    if (row.length > 0 && used + cost(s) > columns) {
      rows.push(row);
      row = [];
      used = 0;
    }
    row.push(s);
    used += cost(s);
  }
  if (row.length > 0) rows.push(row);
  return rows.slice(0, Math.max(0, maxRows));
}

// statusline.sh joins its segments with a dim " │ " (C_DIM ... C_R).
const SEP = "\u001b[38;5;245m │ \u001b[0m";
const ESCAPES = /\u001b\[[0-9;?]*[A-Za-z]|\u001b\]8;[^\u0007\u001b]*(?:\u0007|\u001b\\)/g;

/** Terminal cells a line takes once its SGR and OSC 8 escapes are left out. */
export function visibleWidth(s: string): number {
  return [...s.replace(ESCAPES, "")].length;
}

/** Re-flows each line wider than `columns` at statusline.sh's separators. */
export function wrapStatus(text: string, columns: number): string {
  const out: string[] = [];
  for (const line of text.split("\n")) {
    if (visibleWidth(line) <= columns) {
      out.push(line);
      continue;
    }
    let row = "";
    for (const part of line.split(SEP)) {
      if (row && visibleWidth(row) + visibleWidth(SEP) + visibleWidth(part) > columns) {
        out.push(row);
        row = part;
      } else {
        row = row ? row + SEP + part : part;
      }
    }
    if (row) out.push(row);
  }
  return out.join("\n");
}

/** Runs the helper and stores its answer; a failure leaves the last answer in place. */
async function refresh($: EngineInterface): Promise<void> {
  try {
    const r = await $.process.run(HELPER, { timeoutMs: 5000 });
    const w = r.exitCode === 0 ? parseWhere(r.stdout) : null;
    if (w) await update($, where, () => w);
  } catch {
    // No helper, no row: the statusLine command still draws.
  }
}

export const register: Register = (on) => {
  let timer: { cancel: () => void } | null = null;

  on("session.start", async ($, e, next) => {
    // Never hold up session start on the helper: the row appears when it answers.
    void refresh($);
    timer?.cancel();
    timer = $.clock.every(REFRESH_MS, () => {
      void refresh($);
    });
    return next(e);
  });

  on("ui.render", { component: "StatusLine" }, async ($, e, next) => {
    // Two cells of slack: `columns` counts the setting's padding.
    const width = Math.max(1, e.props.columns - 2);
    const text = e.props.text ? wrapStatus(e.props.text, width) : e.props.text;
    const wrapped = { ...e, props: { ...e.props, text } };
    const baseRows = text ? text.split("\n").length : 0;

    const w = await read($, where);
    const rows = w ? packRows(segmentsFor(w), width, e.props.maxRows - baseRows) : [];
    if (rows.length === 0) return next(wrapped);

    const { Box, Text } = $.ui.resolve(e);
    const glyphs = w?.style !== "flat";
    const base = await next(wrapped);
    return (
      <Box flexDirection="column">
        {base}
        {rows.map((segs, r) => (
          <Box key={`row-${r}`}>
            {segs.flatMap((s, i) => {
              const nextBg = segs[i + 1]?.bg;
              return [
                <Text key={`${s.key}-t`} backgroundColor={s.bg} color="black">
                  {` ${s.text} `}
                </Text>,
                <Text key={`${s.key}-s`} color={s.bg} backgroundColor={nextBg}>
                  {glyphs ? ARROW : " "}
                </Text>,
              ];
            })}
          </Box>
        ))}
      </Box>
    );
  });
};
