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
  "path",
  "plan",
  "load",
  "mem_free",
  "style",
];

// C0 and C1 controls and DEL; built from an escaped string, like the width tables below.
const CONTROL = new RegExp("[\\u0000-\\u001f\\u007f-\\u009f]", "gu");

/** Parses one helper line; anything that is not the expected object is null. */
export function parseWhere(stdout: string): Where | null {
  try {
    const raw: unknown = JSON.parse(stdout.trim());
    if (raw === null || typeof raw !== "object") return null;
    const obj = raw as Record<string, unknown>;
    const out = {} as Where;
    // A control character (a newline in a directory name, an escape) would break the row
    // budget or the terminal: each becomes "?" before anything measures or draws it.
    for (const k of KEYS)
      out[k] = typeof obj[k] === "string" ? (obj[k] as string).replace(CONTROL, "?") : "";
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
  // The absolute checkout path (owner ask 2026-12-04); a helper without `path` gives the slug.
  const tree = w.path || w.worktree;
  if (tree) all.push({ key: "tree", text: icon(ICON.tree, tree), bg: COLOR.tree });
  if (w.plan && w.plan !== w.worktree)
    all.push({ key: "plan", text: icon(ICON.plan, w.plan), bg: COLOR.plan });
  const sys = [w.load && `load ${w.load}`, w.mem_free && `${w.mem_free}% free`]
    .filter(Boolean)
    .join(" · ");
  if (sys) all.push({ key: "sys", text: icon(ICON.sys, sys), bg: COLOR.sys });
  return all;
}

// Combining marks take no cell; East Asian wide and fullwidth characters and emoji take two.
// Built from escaped strings so the source holds no invisible or wide literal characters
// (a formatter rewrites regex-literal escapes into the characters themselves).
const ZERO_WIDTH = new RegExp("^[\\p{M}\\u200b-\\u200f\\u2060\\ufeff]$", "u");
const WIDE = new RegExp(
  "^[" +
    "\\u1100-\\u115f\\u231a\\u231b\\u23e9-\\u23ec\\u23f0\\u23f3\\u25fd\\u25fe\\u2614\\u2615" +
    "\\u2648-\\u2653\\u267f\\u2693\\u26a1\\u26aa\\u26ab\\u26bd\\u26be\\u26c4\\u26c5\\u26ce" +
    "\\u26d4\\u26ea\\u26f2\\u26f3\\u26f5\\u26fa\\u26fd\\u2705\\u270a\\u270b\\u2728\\u274c" +
    "\\u274e\\u2753-\\u2755\\u2757\\u2795-\\u2797\\u27b0\\u27bf\\u2b1b\\u2b1c\\u2b50\\u2b55" +
    "\\u2e80-\\u303e\\u3041-\\u33ff\\u3400-\\u4dbf\\u4e00-\\u9fff\\ua000-\\ua4cf\\uac00-\\ud7a3" +
    "\\uf900-\\ufaff\\ufe30-\\ufe4f\\uff00-\\uff60\\uffe0-\\uffe6" +
    "\\u{1f300}-\\u{1f64f}\\u{1f680}-\\u{1f6ff}\\u{1f900}-\\u{1f9ff}\\u{1fa70}-\\u{1faff}" +
    "\\u{20000}-\\u{3fffd}" +
    "]$",
  "u",
);
// A Nerd Font icon (private use area) and its space, kept in front of a clipped segment.
const ICON_PREFIX = new RegExp("^[\\ue000-\\uf8ff\\u{f0000}-\\u{ffffd}] ", "u");

/** Terminal cells a plain string takes (no escapes). */
export function cellWidth(s: string): number {
  let n = 0;
  for (const ch of s) n += ZERO_WIDTH.test(ch) ? 0 : WIDE.test(ch) ? 2 : 1;
  return n;
}

/** The last `cells` cells of `s`, led by an ellipsis when cut. */
export function clipStart(s: string, cells: number): string {
  if (cellWidth(s) <= cells) return s;
  if (cells <= 0) return "";
  const chars = [...s];
  let out = "";
  let used = 1; // the ellipsis
  for (let i = chars.length - 1; i >= 0; i--) {
    const w = cellWidth(chars[i] as string);
    if (used + w > cells) break;
    out = chars[i] + out;
    used += w;
  }
  // Marks whose base character was cut would attach to the ellipsis: drop them.
  const lead = [...out].findIndex((ch) => !ZERO_WIDTH.test(ch));
  return `…${lead < 0 ? "" : [...out].slice(lead).join("")}`;
}

/** Clips segment text to `cells`, keeping a leading icon when there is room for more. */
export function clipSegment(text: string, cells: number): string {
  const icon = ICON_PREFIX.exec(text)?.[0] ?? "";
  const room = cells - cellWidth(icon);
  return icon && room >= 2
    ? icon + clipStart(text.slice(icon.length), room)
    : clipStart(text, cells);
}

/** Packs segments into rows of at most `columns` cells, at most `maxRows` rows. */
export function packRows(segs: Segment[], columns: number, maxRows: number): Segment[][] {
  // Each segment takes its text, one space either side, and a separator cell.
  const cost = (s: Segment) => cellWidth(s.text) + 3;
  const rows: Segment[][] = [];
  let row: Segment[] = [];
  let used = 0;
  for (const seg of segs) {
    // A segment wider than a whole row keeps its tail (the useful end of a path).
    const s = cost(seg) > columns ? { ...seg, text: clipSegment(seg.text, columns - 3) } : seg;
    if (!s.text) continue;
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
  return cellWidth(s.replace(ESCAPES, ""));
}

/** Rows one line takes: a glyph that does not fit the cells left in a row starts the next. */
function lineRows(line: string, columns: number): number {
  let rows = 1;
  let used = 0;
  for (const ch of line.replace(ESCAPES, "")) {
    const w = cellWidth(ch);
    if (w === 0) continue;
    if (used + w > columns && used > 0) {
      rows += 1;
      used = 0;
    }
    used += w;
  }
  return rows;
}

/** Terminal rows `text` takes at `columns` cells, counting lines the terminal wraps. */
export function displayRows(text: string | null, columns: number): number {
  if (!text) return 0;
  const cols = Math.max(1, columns);
  return text.split("\n").reduce((n, line) => n + lineRows(line, cols), 0);
}

/** Re-flows each line wider than `columns` at statusline.sh's separators. */
export function wrapStatus(text: string, columns: number): string {
  const out: string[] = [];
  for (const line of text.split("\n")) {
    if (visibleWidth(line) <= columns) {
      out.push(line);
      continue;
    }
    const parts = line.split(SEP);
    let row = parts[0] ?? "";
    for (const part of parts.slice(1)) {
      if (visibleWidth(row) + visibleWidth(SEP) + visibleWidth(part) > columns) {
        out.push(row);
        row = part;
      } else {
        row = row + SEP + part;
      }
    }
    out.push(row);
  }
  return out.join("\n");
}

/**
 * The statusLine text to draw: re-flowed to `columns` when the wrap fits in `maxRows`,
 * otherwise unchanged (the engine does not cut output passed on unchanged).
 */
export function fitStatus(text: string | null, columns: number, maxRows: number): string | null {
  if (!text) return text;
  const wrapped = wrapStatus(text, columns);
  return displayRows(wrapped, columns) <= maxRows ? wrapped : text;
}

// After this many failed refreshes in a row the row is cleared rather than left stale.
const MAX_FAILURES = 3;
let failures = 0;

/** Runs the helper and stores its answer; repeated failures clear the row. */
async function refresh($: EngineInterface): Promise<void> {
  let w: Where | null = null;
  try {
    const r = await $.process.run(HELPER, { timeoutMs: 5000 });
    w = r.exitCode === 0 ? parseWhere(r.stdout) : null;
  } catch {
    w = null;
  }
  try {
    if (w) {
      failures = 0;
      const fresh = w;
      await update($, where, () => fresh);
    } else if (++failures === MAX_FAILURES) {
      // No helper, no row: the statusLine command still draws.
      await update($, where, () => null);
    }
  } catch {
    // State unavailable: keep drawing whatever is there.
  }
}

export const register: Register = (on) => {
  let timer: { cancel: () => void } | null = null;

  on("session.start", async ($, e, next) => {
    // Never hold up session start on the helper: the row appears when it answers.
    failures = 0;
    void refresh($);
    timer?.cancel();
    timer = null;
    // A headless run (`claude -p`) draws no status line: no timer there.
    if (e.isInteractive) {
      try {
        timer = $.clock.every(REFRESH_MS, () => {
          void refresh($);
        });
      } catch {
        timer = null;
      }
    }
    return next(e);
  });

  on("ui.render", { component: "StatusLine" }, async ($, e, next) => {
    // Two cells of slack: `columns` counts the setting's padding.
    const width = Math.max(1, e.props.columns - 2);
    const text = fitStatus(e.props.text, width, e.props.maxRows);
    const wrapped = { ...e, props: { ...e.props, text } };
    // A line fitStatus could not re-flow still wraps on screen: count the rows it really takes.
    const baseRows = displayRows(text, width);

    const w = await read($, where);
    if (!w) return next(wrapped);
    const rows = packRows(segmentsFor(w), width, e.props.maxRows - baseRows);
    if (rows.length === 0) return next(wrapped);

    const { Box, Text } = $.ui.resolve(e);
    const glyphs = w.style !== "flat";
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
