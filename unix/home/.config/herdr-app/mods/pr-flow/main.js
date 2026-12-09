import { View, div } from "gpui-kit";
import { Scrollbar, h_flex, v_flex, v_virtual_list } from "gpui-base";
import { checking, exec, home, nextCommand, run, theme, window } from "herdr";
import {
  agentStateWord,
  buildSnapshotScript,
  loadViewState,
  parsePlans,
  parseSections,
  parseWorktrees,
  phaseGroupFor,
  phaseGroupForWorktree,
  prForTicket,
  saveViewState,
  sectionPrState,
  worktreeForPlan,
} from "./snapshot.js";

// The two checkouts this dashboard watches. Every data source below is a
// file or command that already exists on disk: no agent is asked anything.
// Paths are home()-relative (never a literal home path) so the managed copy
// in dotfiles-v2 renders unchanged on any machine with this layout.
const repos = () => [
  { id: "OPENCODE", name: "opencode", path: `${home()}/dev/github/ray-manaloto/opencode` },
  { id: "DOTFILES", name: "dotfiles-v2", path: `${home()}/dev/github/ray-manaloto/dotfiles-v2` },
];
const REFRESH_MS = 5000;
const RATE_WINDOW_MS = 60000;
const MAX_SAMPLES = 90;

const PHASES = [
  { id: "active", label: "Active", tone: "ansi3" },
  { id: "idle", label: "Idle", tone: "ansi2" },
  { id: "open", label: "Open", tone: "accent" },
  { id: "done", label: "Done", tone: "muted" },
];

const TABS = [
  { id: "board", label: "Board" },
  { id: "phase", label: "Phase" },
  { id: "detail", label: "Detail" },
  { id: "metrics", label: "Metrics" },
  { id: "activity", label: "Activity" },
];

const VIEW_TAB_IDS = TABS.map((tab) => tab.id);

const SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];

const SECTIONS = [
  "AGENTS",
  "WT_OPENCODE",
  "WT_DOTFILES",
  "PR_OPENCODE",
  "PR_DOTFILES",
  "LOG",
  "PLAN_OPENCODE",
  "PLAN_DOTFILES",
];

// Fixed row height for the Phase virtual list (rows are uniform by design).
const PHASE_ROW_H = 58;

// localStorage itself can be unavailable; the helpers in snapshot.js treat a
// missing or throwing store as "no saved view", never as an error.
function viewStorage() {
  try {
    return localStorage;
  } catch {
    return null;
  }
}

// One shell invocation per refresh gathers everything. Plan files are emitted
// last with every content line prefixed "| " (see snapshot.js); parsePlans
// strips that prefix again, so arbitrary plan text can never forge a section
// header (##LOG etc.) or an "@@ <path>" plan marker at any position. The
// script is built in init (after the checking() guard) because repos() calls
// home(), which is only safe once the view is live.

const BLOCKS = "▁▂▃▄▅▆▇█";

function label(value, size, color) {
  return div().text_size(size).text_color(color).child(value);
}

function mono(value, size, color) {
  return div().text_size(size).text_color(color).font_family("monospace").child(value);
}

function fmtAge(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s >= 3600)
    return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`;
  if (s >= 60) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  return `${s}s`;
}

function sparkline(values) {
  if (!values.length) return "";
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map(
      (v) =>
        BLOCKS[Math.min(BLOCKS.length - 1, Math.round(((v - min) / span) * (BLOCKS.length - 1)))],
    )
    .join("");
}

export default class PrFlow extends View {
  init(_props, cx) {
    this.snap = null;
    this.updated = null;
    this.lastSuccessAt = null;
    this.error = null;
    this.busy = false;
    // B1: restore the saved view (tab, selected ticket, pause, filter). A
    // stale selected id is cleared by the first successful refresh.
    const persisted = loadViewState(viewStorage(), VIEW_TAB_IDS);
    this.userPaused = persisted?.userPaused === true;
    this.hidden = false;
    this.narrow = false;
    this.tab = persisted?.tab ?? "board";
    this.selected = persisted?.selected ?? null;
    this.activeOnly = persisted?.activeOnly === true;
    this.history = [];
    // Last available PR list per repo: a gh failure keeps it (and marks the
    // repo stale in snap.prStaleRepos) instead of showing "no PR" for all.
    this.prsByRepo = {};
    this.actionMsg = null;
    this.actionMsgAt = 0;
    // Focusable handshake (AGENTS.md:1128-1131, gpui-kit.d.ts:22898-22901):
    // with "focusable": true in mod.json, pane.go sends this copy "focus"
    // via nextCommand(); handle.focus() then moves the keyboard onto the
    // root element, which tracks this handle and receives on_key_down.
    this.handle = cx.focus_handle();
    if (checking()) return;
    this.repos = repos();
    this.snapshotSh = buildSnapshotScript(this.repos);
    cx.timer.every(REFRESH_MS, (next) => this.refresh(next));
    cx.timer.every(1000, (next) => {
      if (this.actionMsg && Date.now() - this.actionMsgAt > 10000) {
        this.actionMsg = null;
        next.notify();
      }
    });
    // B10: palette/key commands for this mod ("pr-flow.<command>" in
    // mod.json) are delivered to nextCommand() on shown copies only.
    cx.spawn(async (next) => {
      for (;;) {
        const c = await nextCommand();
        try {
          this.handleCommand(c, next);
        } catch (error) {
          console.log(`pr-flow: ${c} failed: ${error}`);
        }
        next.notify();
      }
    });
    this.refresh(cx);
  }

  refresh(cx) {
    this.hidden = window()?.visible === false;
    if (this.hidden || this.userPaused || this.busy || checking()) return;
    this.busy = true;
    cx.spawn(async (next) => {
      try {
        const proc = await exec("sh", ["-c", this.snapshotSh], { timeout: 20000 });
        const sec = parseSections(proc.stdout, SECTIONS);
        let agents = [];
        try {
          agents = sec.AGENTS ? JSON.parse(sec.AGENTS) : [];
        } catch {
          agents = [];
        }
        const worktrees = this.repos.flatMap((repo) => parseWorktrees(sec["WT_" + repo.id], repo));
        const plans = this.repos.flatMap((repo) => parsePlans(sec["PLAN_" + repo.id], repo));
        const prsByRepo = {};
        const prStaleRepos = [];
        for (const repo of this.repos) {
          const state = sectionPrState(sec["PR_" + repo.id]);
          if (state.available) this.prsByRepo[repo.id] = state.prs;
          else prStaleRepos.push(repo.name);
          prsByRepo[repo.id] = this.prsByRepo[repo.id] ?? [];
        }
        const agentFor = (path) =>
          agents.find(
            (agent) => agent.cwd && (agent.cwd === path || agent.cwd.startsWith(path + "/")),
          ) ?? null;
        const tickets = [];
        for (const plan of plans) {
          const match = worktreeForPlan(plan, worktrees);
          tickets.push({
            id: "plan:" + plan.file,
            kind: "plan",
            title: plan.id,
            planId: plan.id,
            slug: plan.slug,
            repo: plan.repo,
            repoName: plan.repoName,
            path: match?.path ?? plan.planDir.replace(/\/\.planning$/, ""),
            branch: match?.branch ?? null,
            agent: match ? agentFor(match.path) : null,
            pr: prForTicket(
              { branch: match?.branch ?? null, planId: plan.id, slug: plan.slug },
              prsByRepo[plan.repo],
            ),
            group: phaseGroupFor(plan),
            currentPhase: plan.currentPhase,
            done: plan.done,
            total: plan.total,
            na: plan.na,
            phases: plan.phases,
          });
        }
        const claimed = new Set(tickets.map((ticket) => ticket.path));
        for (const worktree of worktrees) {
          if (claimed.has(worktree.path)) continue;
          const agent = agentFor(worktree.path);
          tickets.push({
            id: "wt:" + worktree.path,
            kind: "worktree",
            title: worktree.branch,
            planId: null,
            slug: String(worktree.branch).replace(/^wt\//, ""),
            repo: worktree.repo,
            repoName: worktree.repoName,
            path: worktree.path,
            branch: worktree.branch,
            agent,
            pr: prForTicket({ branch: worktree.branch }, prsByRepo[worktree.repo]),
            group: phaseGroupForWorktree(worktree, agent),
            currentPhase: agent ? `agent ${agentStateWord(agent)}` : "no agent attached",
            done: 0,
            total: 0,
            na: 0,
            phases: [],
          });
        }
        const order = Object.fromEntries(PHASES.map((phase, index) => [phase.id, index]));
        tickets.sort(
          (a, b) => (order[a.group] ?? 9) - (order[b.group] ?? 9) || a.title.localeCompare(b.title),
        );
        this.snap = {
          agents,
          worktrees,
          plans,
          tickets,
          prStaleRepos,
          log: (sec.LOG ?? "").trimEnd().split("\n").filter(Boolean),
        };
        const totalDone = tickets.reduce((sum, ticket) => sum + ticket.done, 0);
        this.history.push({ t: Date.now(), done: totalDone });
        if (this.history.length > MAX_SAMPLES) this.history.shift();
        if (this.selected && !tickets.some((ticket) => ticket.id === this.selected)) {
          this.selected = null;
          this.persistView();
        }
        this.lastSuccessAt = Date.now();
        this.updated = new Date().toLocaleTimeString();
        this.error = null;
      } catch (error) {
        // Keep the last good snapshot, but never present it as fresh.
        this.error = String(error).split("\n")[0].slice(0, 160);
      } finally {
        this.busy = false;
        next.notify();
      }
    });
  }

  persistView() {
    saveViewState(
      viewStorage(),
      {
        tab: this.tab,
        selected: this.selected,
        userPaused: this.userPaused,
        activeOnly: this.activeOnly,
      },
      VIEW_TAB_IDS,
    );
  }

  togglePause(cx) {
    this.userPaused = !this.userPaused;
    this.persistView();
    if (!this.userPaused) this.refresh(cx);
    cx.notify();
  }

  toggleActiveOnly(cx) {
    this.activeOnly = !this.activeOnly;
    this.tab = "board";
    this.persistView();
    cx.notify();
  }

  // B10 mod commands, delivered by nextCommand() stripped of the "pr-flow."
  // prefix; accept the dotted form too so the handler is safe either way.
  handleCommand(raw, cx) {
    const c = String(raw ?? "")
      .trim()
      .toLowerCase()
      .replace(/^pr-flow[.:]/, "");
    switch (c) {
      case "focus":
        this.handle?.focus();
        return;
      case "refresh":
        if (this.userPaused) {
          this.actionMsg = "paused: resume first";
          this.actionMsgAt = Date.now();
          return;
        }
        this.refresh(cx);
        return;
      case "pause":
        this.togglePause(cx);
        return;
      case "active_only":
      case "active-only":
      case "activeonly":
        this.toggleActiveOnly(cx);
        return;
      case "metrics":
        this.tab = "metrics";
        this.persistView();
        return;
      case "phase":
        this.tab = "phase";
        this.persistView();
        return;
      default:
        return;
    }
  }

  visibleTickets() {
    const tickets = this.snap?.tickets ?? [];
    return this.activeOnly ? tickets.filter((ticket) => ticket.group === "active") : tickets;
  }

  // Keys while this copy holds the keyboard (see handleCommand "focus"):
  // j/k move the selection, Enter opens the detail tab, 1-5 switch tabs,
  // r refreshes, p pauses, Esc leaves to the pane on the left via pane.go
  // ("left" verified in `herdr-app commands` for pane.go's direction arg).
  handleKey(event, cx) {
    const key = event?.key ?? "";
    if (key === "escape") {
      cx.stop_propagation();
      run("pane.go", { direction: "left" });
      return;
    }
    if (key === "j" || key === "k") {
      const tickets = this.visibleTickets();
      if (!tickets.length) return;
      const at = tickets.findIndex((ticket) => ticket.id === this.selected);
      const next =
        at === -1
          ? key === "j"
            ? 0
            : tickets.length - 1
          : (at + (key === "j" ? 1 : -1) + tickets.length) % tickets.length;
      this.selected = tickets[next].id;
      this.persistView();
      cx.stop_propagation();
      cx.notify();
      return;
    }
    if (key === "enter") {
      if (!this.selectedTicket()) return;
      this.tab = "detail";
      this.persistView();
      cx.stop_propagation();
      cx.notify();
      return;
    }
    if (["1", "2", "3", "4", "5"].includes(key)) {
      this.tab = VIEW_TAB_IDS[Number(key) - 1];
      this.persistView();
      cx.stop_propagation();
      cx.notify();
      return;
    }
    if (key === "r") {
      if (this.userPaused) {
        this.actionMsg = "paused: resume first";
        this.actionMsgAt = Date.now();
      } else {
        this.refresh(cx);
      }
      cx.stop_propagation();
      cx.notify();
      return;
    }
    if (key === "p") {
      this.togglePause(cx);
      cx.stop_propagation();
    }
  }

  ratePerMinute() {
    const recent = this.history.filter((sample) => Date.now() - sample.t <= RATE_WINDOW_MS);
    if (recent.length < 2) return null;
    const first = recent[0];
    const last = recent[recent.length - 1];
    const minutes = (last.t - first.t) / 60000;
    if (minutes < 0.2) return null;
    return (last.done - first.done) / minutes;
  }

  selectedTicket() {
    return this.snap?.tickets.find((ticket) => ticket.id === this.selected) ?? null;
  }

  groupTone(group, t) {
    const phase = PHASES.find((entry) => entry.id === group);
    return phase ? (t[phase.tone] ?? t.foreground) : t.muted;
  }

  pill(id, text, active, onClick, t) {
    return (
      div()
        .id(id)
        .px(8)
        .py(3)
        .rounded(6)
        .text_size(11)
        .bg(active ? (t.selected ?? t.accent) : t.surface)
        .text_color(active ? t.foreground : t.muted)
        .border_1()
        .border_color(active ? t.accent : t.border)
        .cursor_pointer()
        .when(!active, (el) => el.hover((s) => s.bg(t.hover ?? t.surface)))
        // Always the callback's own cx, never the render cx.
        .on_click((_event, cx) => onClick(cx))
        .child(text)
    );
  }

  bar(fraction, tone, t, height = 5) {
    const pct = Math.min(
      100,
      Math.max(0, Math.round((Number.isFinite(fraction) ? fraction : 0) * 100)),
    );
    return div()
      .h(height)
      .w_full()
      .rounded(3)
      .bg(t.border)
      .overflow_hidden()
      .child(
        div().h_full().w(`${pct}%`).rounded(3).bg(tone).transition("width", { duration: 250 }),
      );
  }

  card(title, t, children) {
    return v_flex()
      .flex_1()
      .min_w(0)
      .min_h(0)
      .gap(5)
      .p(10)
      .rounded(8)
      .bg(t.surface)
      .border_1()
      .border_color(t.border)
      .child(label(title, 10, t.muted))
      .children(children);
  }

  header(t) {
    const tickets = this.snap?.tickets ?? [];
    const agents = this.snap?.agents ?? [];
    const working = agents.filter((agent) => agent.state === "working").length;
    const age = this.lastSuccessAt ? Date.now() - this.lastSuccessAt : null;
    const stale = age === null || age > 2 * REFRESH_MS;
    return h_flex()
      .justify_between()
      .items_center()
      .gap(8)
      .child(
        h_flex()
          .items_center()
          .min_w(0)
          .gap(8)
          .child(label("PR / issue flow", 20, t.foreground).font_semibold().flex_shrink_0())
          .when(this.busy, (el) =>
            el.child(
              div().flex_shrink_0().text_size(11).text_color(t.muted).frames(SPINNER_FRAMES, 90),
            ),
          )
          .child(label(`${tickets.length} tickets`, 11, t.muted))
          .child(label(`${working} agents working`, 11, working ? (t.ansi2 ?? t.done) : t.muted))
          .child(
            label(
              stale ? (age === null ? "STALE" : `STALE ${fmtAge(age)}`) : `live · ${fmtAge(age)}`,
              10,
              stale ? (t.ansi3 ?? t.working) : t.muted,
            ),
          ),
      )
      .child(
        h_flex()
          .items_center()
          .flex_shrink_0()
          .gap(6)
          .children(
            TABS.map((tab) =>
              this.pill(
                "tab-" + tab.id,
                tab.label,
                this.tab === tab.id,
                (cx) => {
                  this.tab = tab.id;
                  this.persistView();
                  cx.notify();
                },
                t,
              ),
            ),
          )
          .child(
            this.pill(
              "active-only",
              "Active only",
              this.activeOnly,
              (cx) => this.toggleActiveOnly(cx),
              t,
            ),
          )
          .child(
            this.pill(
              this.userPaused ? "resume" : "pause",
              this.userPaused ? "Resume" : "Pause",
              this.userPaused,
              (cx) => this.togglePause(cx),
              t,
            ),
          )
          .child(
            this.pill(
              "refresh",
              this.busy ? "Refreshing…" : "Refresh",
              false,
              (cx) => {
                if (this.userPaused) {
                  this.actionMsg = "paused: resume first";
                  this.actionMsgAt = Date.now();
                  cx.notify();
                  return;
                }
                this.refresh(cx);
              },
              t,
            ),
          ),
      );
  }

  errorBanner(t) {
    return h_flex()
      .items_center()
      .gap(6)
      .px(10)
      .py(4)
      .rounded(6)
      .bg(t.surface)
      .border_1()
      .border_color(t.ansi1 ?? t.blocked)
      .child(label("snapshot failed", 10, t.ansi1 ?? t.blocked).font_semibold())
      .child(label(this.error ?? "", 10, t.muted).truncate())
      .child(label(this.updated ? `last good ${this.updated}` : "", 10, t.dim));
  }

  ticketCard(ticket, t) {
    const selected = ticket.id === this.selected;
    const pct = ticket.total ? ticket.done / ticket.total : 0;
    const tone = this.groupTone(ticket.group, t);
    const phase = PHASES.find((entry) => entry.id === ticket.group);
    return v_flex()
      .id("ticket-" + ticket.id)
      .w_full()
      .min_w(0)
      .gap(3)
      .p(8)
      .rounded(6)
      .bg(selected ? (t.selected ?? t.surface) : t.surface)
      .border_1()
      .border_color(selected ? t.accent : t.border)
      .cursor_pointer()
      .hover((s) => s.bg(t.hover ?? t.surface))
      .on_click((_e, cx) => {
        this.selected = ticket.id;
        this.tab = "detail";
        this.persistView();
        cx.notify();
      })
      .child(
        h_flex()
          .justify_between()
          .items_center()
          .gap(6)
          .child(label(ticket.title, 11, t.foreground).font_semibold().truncate())
          .child(
            h_flex()
              .items_center()
              .gap(4)
              .flex_shrink_0()
              .child(label((phase?.label ?? ticket.group).toUpperCase(), 9, tone))
              // B2: separate click target inside the card; stop_propagation
              // keeps it from also selecting the card (gpui-kit.d.ts:316).
              .child(
                div()
                  .id("open-" + ticket.id)
                  .px(6)
                  .py(2)
                  .rounded(4)
                  .bg(t.border)
                  .text_size(9)
                  .text_color(t.muted)
                  .cursor_pointer()
                  .hover((s) => s.bg(t.hover ?? t.surface))
                  .tooltip(`Open terminal in ${ticket.path}`)
                  .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
                  .on_click((_e, cx) => {
                    cx.stop_propagation();
                    if (ticket.path) run("terminal.open", { folder: ticket.path, place: "right" });
                  })
                  .child("open"),
              ),
          ),
      )
      .child(
        h_flex()
          .items_center()
          .gap(6)
          .child(label(ticket.repoName, 9, t.dim))
          .child(label(ticket.branch ?? "plan only", 9, t.muted).truncate())
          .when(ticket.agent, (el) =>
            el.child(
              label(
                `agent ${agentStateWord(ticket.agent)}`,
                9,
                ticket.agent.state === "working" ? (t.ansi2 ?? t.done) : t.muted,
              ),
            ),
          ),
      )
      .when(ticket.total > 0, (el) =>
        el.child(this.bar(pct, tone, t)).child(
          h_flex()
            .justify_between()
            .child(label(ticket.currentPhase, 9, t.muted).truncate().tooltip(ticket.currentPhase))
            .child(label(`${ticket.done}/${ticket.total}`, 9, t.muted)),
        ),
      )
      .when(ticket.total === 0, (el) =>
        el.child(label(ticket.currentPhase, 9, t.muted).truncate().tooltip(ticket.currentPhase)),
      )
      .child(label(ticket.path, 9, t.dim).truncate().tooltip(ticket.path));
  }

  // Glyph + word for PR state (never color alone).
  prLabel(ticket, t) {
    if (!ticket.pr) return ["no PR", t.dim];
    const state = ticket.pr.isDraft ? "DRAFT" : ticket.pr.state;
    const glyph = state === "OPEN" ? "●" : state === "MERGED" ? "◆" : state === "DRAFT" ? "◐" : "○";
    const tone =
      state === "OPEN"
        ? (t.accent ?? t.foreground)
        : state === "MERGED"
          ? (t.ansi2 ?? t.done)
          : state === "DRAFT"
            ? (t.ansi3 ?? t.working)
            : t.muted;
    return [`${glyph} #${ticket.pr.number} ${state}`, tone];
  }

  groupGlyph(group) {
    if (group === "active") return "●";
    if (group === "done") return "✓";
    if (group === "idle") return "◐";
    return "○";
  }

  // One uniform-height Phase row. Rows inside v_virtual_list carry NO event
  // handlers (the virtual-list renderer forbids them); selection happens via
  // the list's on_item_click, and the terminal drill-down lives in Detail.
  phaseRow(ticket, t) {
    const selected = ticket.id === this.selected;
    const pct = ticket.total ? ticket.done / ticket.total : 0;
    const tone = this.groupTone(ticket.group, t);
    const [prText, prTone] = this.prLabel(ticket, t);
    const slug = ticket.slug || ticket.title;
    const planText = ticket.planId ?? ticket.branch ?? "worktree only";
    const agentText = ticket.agent
      ? `agent ${agentStateWord(ticket.agent)} · ${ticket.agent.where ?? ticket.agent.address ?? ""}`
      : "no agent";
    return v_flex()
      .h(PHASE_ROW_H)
      .w_full()
      .min_w(0)
      .gap(2)
      .px(8)
      .py(5)
      .rounded(6)
      .bg(selected ? (t.selected ?? t.surface) : t.surface)
      .border_1()
      .border_color(selected ? t.accent : t.border)
      .child(
        h_flex()
          .justify_between()
          .items_center()
          .gap(6)
          .child(label(slug, 11, t.foreground).font_semibold().truncate().tooltip(slug))
          .child(
            label(prText, 10, prTone)
              .flex_shrink_0()
              .tooltip(ticket.pr?.title ?? "no PR for this ticket"),
          ),
      )
      .child(
        h_flex()
          .items_center()
          .gap(6)
          .child(
            mono(planText, 9, t.dim)
              .truncate()
              .tooltip(ticket.planId ?? ticket.path),
          )
          .child(label(agentText, 9, t.muted).truncate()),
      )
      .child(
        h_flex()
          .items_center()
          .gap(6)
          .child(
            label(`${this.groupGlyph(ticket.group)} ${ticket.currentPhase}`, 9, t.muted)
              .truncate()
              .tooltip(ticket.currentPhase)
              .flex_1(),
          )
          .child(
            div()
              .w(90)
              .flex_none()
              .child(this.bar(pct, tone, t, 4)),
          )
          .child(
            label(
              ticket.total ? `${ticket.done}/${ticket.total}` : "–",
              9,
              t.muted,
            ).flex_shrink_0(),
          ),
      );
  }

  phaseView(t) {
    const tickets = this.visibleTickets();
    if (!tickets.length) {
      return this.card("PHASE", t, [
        label(this.snap ? "no tickets match the current filter" : "no snapshot yet", 11, t.muted),
      ]);
    }
    return v_flex()
      .flex_1()
      .min_h(0)
      .gap(6)
      .child(
        h_flex()
          .items_center()
          .gap(8)
          .child(label("PHASE BY TICKET", 10, t.muted).font_semibold())
          .child(label(String(tickets.length), 10, t.dim))
          .child(label("click a row for detail", 10, t.dim).truncate()),
      )
      .child(
        div()
          .flex_1()
          .min_h(0)
          .relative()
          .child(
            v_virtual_list(
              "pr-flow-phase",
              tickets.length,
              PHASE_ROW_H,
              (index) => tickets[index].id,
              (range) =>
                tickets.slice(range.start, range.end).map((ticket) => this.phaseRow(ticket, t)),
            )
              .size_full()
              .on_item_click((key, cx) => {
                this.selected = key;
                this.tab = "detail";
                this.persistView();
                cx.notify();
              }),
          )
          .child(Scrollbar.vertical("pr-flow-phase").absolute().inset_0()),
      );
  }

  boardView(t) {
    const tickets = this.snap?.tickets ?? [];
    if (!tickets.length)
      return this.card("BOARD", t, [
        label("no tickets found: no worktrees or recent plans", 11, t.muted),
      ]);
    // B10: the "active only" filter state; the Board honors it.
    const visible = this.activeOnly
      ? tickets.filter((ticket) => ticket.group === "active")
      : tickets;
    const columns = this.narrow ? 1 : 3;
    const grouped = PHASES.map((phase) => ({
      phase,
      tickets: visible.filter((ticket) => ticket.group === phase.id),
    })).filter((column) => column.tickets.length);
    return v_flex()
      .flex_1()
      .min_h(0)
      .gap(8)
      .when(this.activeOnly && visible.length === 0, (el) =>
        el.child(label("no active tickets", 11, t.muted)),
      )
      .children(
        grouped.map((column) =>
          v_flex()
            .min_w(0)
            .gap(4)
            .child(
              h_flex()
                .items_center()
                .gap(6)
                .child(
                  label(column.phase.label.toUpperCase(), 10, this.groupTone(column.phase.id, t))
                    .font_semibold()
                    .when(column.phase.id === "active", (el) =>
                      el.loop("opacity", { from: 1, to: 0.45, period: 1200 }),
                    ),
                )
                .child(label(String(column.tickets.length), 10, t.dim)),
            )
            .children(
              column.tickets
                .slice(0, columns === 1 ? 20 : 8)
                .map((ticket) => this.ticketCard(ticket, t)),
            ),
        ),
      );
  }

  detailView(t) {
    const ticket = this.selectedTicket();
    if (!ticket) {
      return v_flex()
        .flex_1()
        .gap(6)
        .child(label("Select a ticket on the Board tab.", 12, t.muted));
    }
    const tone = this.groupTone(ticket.group, t);
    return v_flex()
      .flex_1()
      .min_h(0)
      .gap(6)
      .child(
        h_flex()
          .items_center()
          .gap(8)
          .child(label(ticket.title, 16, t.foreground).font_semibold())
          .child(
            label(
              `${this.groupGlyph(ticket.group)} ${PHASES.find((p) => p.id === ticket.group)?.label ?? ticket.group}`,
              11,
              tone,
            ),
          )
          .child(label(ticket.repoName, 10, t.dim)),
      )
      .child(mono(ticket.path, 10, t.dim).truncate().tooltip(ticket.path))
      .child(
        h_flex()
          .items_center()
          .gap(8)
          .when(ticket.planId, (el) =>
            el.child(mono(ticket.planId, 10, t.dim).tooltip(ticket.planId)),
          )
          .when(ticket.branch, (el) => el.child(mono(ticket.branch, 10, t.muted)))
          .when(ticket.agent, (el) =>
            el.child(
              label(
                `agent ${agentStateWord(ticket.agent)} · ${ticket.agent.where ?? ticket.agent.address ?? ""}`,
                10,
                t.muted,
              ),
            ),
          )
          .when(ticket.pr, (el) => {
            const [prText, prTone] = this.prLabel(ticket, t);
            return el.child(label(prText, 10, prTone).tooltip(ticket.pr.title || prText));
          })
          .child(
            div()
              .id("detail-open")
              .px(8)
              .py(3)
              .rounded(4)
              .bg(t.border)
              .text_size(10)
              .text_color(t.muted)
              .cursor_pointer()
              .hover((s) => s.bg(t.hover ?? t.surface))
              .tooltip(`Open terminal in ${ticket.path}`)
              .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
              .on_click((_e, cx) => {
                cx.stop_propagation();
                if (ticket.path) run("terminal.open", { folder: ticket.path, place: "right" });
              })
              .child("open terminal"),
          ),
      )
      .child(this.bar(ticket.total ? ticket.done / ticket.total : 0, tone, t, 6))
      .child(
        v_flex()
          .id("detail-scroll")
          .flex_1()
          .min_h(0)
          .gap(2)
          .overflow_y_scrollbar()
          .when(ticket.phases.length === 0, (el) =>
            el.child(
              label("No plan file linked: this worktree has no .planning checklist.", 11, t.muted),
            ),
          )
          .children(
            ticket.phases.flatMap((phase) => [
              h_flex()
                .items_center()
                .gap(6)
                .pt(4)
                .child(
                  label(
                    phase.number != null ? `Phase ${phase.number}: ${phase.name}` : phase.name,
                    11,
                    phase.status === "complete"
                      ? (t.ansi2 ?? t.done)
                      : phase.status === "in_progress"
                        ? (t.ansi3 ?? t.working)
                        : t.foreground,
                  ).font_semibold(),
                )
                .child(label(phase.status, 9, t.dim)),
              ...phase.items.map((item) =>
                h_flex()
                  .items_center()
                  .gap(6)
                  .pl(10)
                  .child(
                    label(item.done ? "✓" : "○", 10, item.done ? (t.ansi2 ?? t.done) : t.muted),
                  )
                  .child(label(item.text, 10, item.done ? t.muted : t.foreground).truncate()),
              ),
            ]),
          ),
      );
  }

  metricsView(t) {
    const tickets = this.snap?.tickets ?? [];
    const agents = this.snap?.agents ?? [];
    const counts = PHASES.map((phase) => ({
      phase,
      count: tickets.filter((ticket) => ticket.group === phase.id).length,
    }));
    const max = Math.max(1, ...counts.map((entry) => entry.count));
    const rate = this.ratePerMinute();
    const series = this.history.map((sample) => sample.done);
    const doneTotal = tickets.reduce((sum, ticket) => sum + ticket.done, 0);
    const itemTotal = tickets.reduce((sum, ticket) => sum + ticket.total, 0);
    return (this.narrow ? v_flex() : h_flex())
      .gap(8)
      .flex_1()
      .min_h(0)
      .child(
        this.card("PHASES", t, [
          ...counts.map((entry) =>
            h_flex()
              .items_center()
              .gap(6)
              .child(label(entry.phase.label, 10, t.muted).w(56))
              .child(
                div()
                  .h(4)
                  .w(Math.max(2, Math.round((entry.count / max) * 80)))
                  .rounded(2)
                  .bg(this.groupTone(entry.phase.id, t))
                  .transition("width", { duration: 250 }),
              )
              .child(label(String(entry.count), 10, t.muted)),
          ),
          label(`checklist ${doneTotal}/${itemTotal} items`, 10, t.dim),
          label(rate == null ? "rate: –" : `rate: ${rate.toFixed(1)} items/min`, 10, t.dim),
          mono(sparkline(series) || "…", 15, t.ansi2 ?? t.done),
        ]),
      )
      .child(
        this.card("AGENTS", t, [
          ...(agents.length
            ? agents.slice(0, 10).map((agent) =>
                h_flex()
                  .items_center()
                  .gap(6)
                  .child(label(agent.where ?? agent.address ?? "?", 10, t.foreground).truncate())
                  .child(
                    label(
                      agent.state ?? "live",
                      9,
                      agent.state === "working" ? (t.ansi2 ?? t.done) : t.muted,
                    ),
                  ),
              )
            : [label("no agent terminals reported", 10, t.muted)]),
        ]),
      );
  }

  activityView(t) {
    const lines = this.snap?.log ?? [];
    return this.card("RECENT COMMITS (main)", t, [
      v_flex()
        .id("activity-scroll")
        .flex_1()
        .min_h(0)
        .gap(1)
        .overflow_y_scrollbar()
        .children(
          (lines.length ? lines : ["no log available"]).map((line) =>
            mono(line, 10, line.startsWith("fatal") ? (t.ansi1 ?? t.blocked) : t.foreground),
          ),
        ),
    ]).flex_1();
  }

  ticker(t) {
    const tickets = this.snap?.tickets ?? [];
    const agents = this.snap?.agents ?? [];
    // Glyph + word for every state (never color alone): the glyph carries
    // the state color, the word stays readable in muted.
    const item = (glyph, text, color) =>
      h_flex()
        .items_center()
        .gap(5)
        .child(label(glyph, 10, color))
        .child(label(text, 10, t.muted));
    return h_flex()
      .items_center()
      .gap(14)
      .px(10)
      .py(5)
      .rounded(6)
      .bg(t.surface)
      .border_1()
      .border_color(t.border)
      .child(item("●", `${tickets.length} tickets`, t.accent))
      .child(
        item(
          "●",
          `${tickets.filter((ticket) => ticket.group === "active").length} active`,
          t.ansi3 ?? t.working,
        ),
      )
      .child(
        item(
          "✓",
          `${tickets.filter((ticket) => ticket.group === "done").length} done`,
          t.ansi2 ?? t.done,
        ),
      )
      .child(
        item(
          "◐",
          `${agents.filter((agent) => agent.state === "working").length} agents working`,
          t.muted,
        ),
      )
      .child(item("○", `${this.snap?.worktrees.length ?? 0} worktrees`, t.dim))
      .when(this.snap?.prStaleRepos?.length, (el) =>
        el.child(
          item(
            "!",
            `PR state stale (${this.snap.prStaleRepos.join(", ")}: gh unavailable)`,
            t.ansi3 ?? t.working,
          ),
        ),
      )
      .child(
        item("●", this.actionMsg ?? "read-only dashboard", this.actionMsg ? t.foreground : t.dim),
      );
  }

  render(cx) {
    if (this.hidden && window()?.visible && !checking()) this.refresh(cx);
    const t = theme();
    const body =
      this.tab === "detail"
        ? this.detailView(t)
        : this.tab === "phase"
          ? this.phaseView(t)
          : this.tab === "metrics"
            ? this.metricsView(t)
            : this.tab === "activity"
              ? this.activityView(t)
              : this.boardView(t);
    return v_flex()
      .id("pr-flow")
      .track_focus(this.handle)
      .on_key_down((event, cx) => this.handleKey(event, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas)
      .p(16)
      .gap(10)
      .on_size_change((size, next) => {
        const narrow = size.width < 720;
        if (this.narrow !== narrow) {
          this.narrow = narrow;
          next.notify();
        }
      })
      .child(this.header(t))
      .when(this.error, (el) => el.child(this.errorBanner(t)))
      .child(body)
      .child(this.ticker(t));
  }
}
