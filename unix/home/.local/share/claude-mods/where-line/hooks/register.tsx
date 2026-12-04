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

/** The segments, in priority order, cut from the right to fit `columns`. */
export function segmentsFor(w: Where, columns: number): Segment[] {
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

  // Each segment takes its text, one space either side, and a separator cell.
  const cost = (s: Segment) => [...s.text].length + 3;
  const kept: Segment[] = [];
  let used = 0;
  for (const s of all) {
    if (used + cost(s) > columns) break;
    kept.push(s);
    used += cost(s);
  }
  return kept;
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
    const w = await read($, where);
    const baseRows = e.props.text ? e.props.text.split("\n").length : 0;
    if (!w || baseRows + 1 > e.props.maxRows) return next(e);

    const segs = segmentsFor(w, e.props.columns);
    if (segs.length === 0) return next(e);

    const { Box, Text } = $.ui.resolve(e);
    const glyphs = w.style !== "flat";
    const base = await next(e);
    return (
      <Box flexDirection="column">
        {base}
        <Box>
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
      </Box>
    );
  });
};
