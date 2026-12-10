import { View } from "gpui-kit";
import {
  checking,
  focused,
  home,
  layoutOptions,
  nextCommand,
  theme,
  watchFolder,
  props,
  shared,
  setShared,
} from "herdr";
import {
  activeAccountId,
  claudeConfigDirs,
  marksActiveAccount,
  providersFor,
} from "./providers/index.js";
import {
  KEY_PREFS,
  KEY_REFRESH,
  KEY_STATE,
  nowS,
  refreshCooling,
  states,
  viewActions,
} from "./actions.js";
import { runProviderHelper, readTerminalSession } from "./io/helpers.js";
import {
  PANEL,
  barModel,
  cardModel,
  resolveDensity,
  sessionNumbersWidth,
  wanted,
} from "./lib/view.js";
import { effectivePrefs, inPanel } from "./lib/prefs.js";
import { sessionOnBar, sessionView } from "./lib/session.js";
import { NEVER_FETCHED, crashedState, fetchedState } from "./lib/fetch-state.js";
import { statusBar } from "./ui/bar.js";
import { limitsPanel } from "./ui/panel.js";
import { settingsPanel } from "./ui/settings.js";

const FETCH_EVERY_S = 5 * 60;
const NOT_INSTALLED_FETCH_EVERY_S = 60 * 60;
const TICK_MS = 60 * 1000;
const BAR_PADDING_W = 24;
// The one quota cache file this mod reads back (agy's statusline writes it):
// a change there is an event-driven refresh cue. Everything else is fetched
// by spawning a CLI, so the 5-minute timer stays the cadence for those.
const WATCH_DIR = () => `${home()}/.cache/herdr-usage-limits`;
const WATCH_MIN_GAP_S = 10;
const MAX_SAMPLES_PER_WINDOW = 20;

const sessionWanted = (prefs) => inPanel(prefs, "session") || prefs.sessionOnBar.length > 0;

function panelIsEmpty(view, panel, session, prefs) {
  const sessionPending = inPanel(prefs, "session") && (view.sessionChoices || view.sessionManual);
  return panel.empty && !session && !sessionPending;
}

export default class UsageLimits extends View {
  init(_props, cx) {
    Object.assign(this, {
      width: 0,
      panel: PANEL.LIMITS,
      leftAtMs: null,
      hovered: null,
      providers: providersFor(props()),
      activeAccount: null,
      terminal: null,
      session: null,
      sessionReadAtMs: 0,
      sessionBusy: false,
      sessionChoices: null,
      sessionChoosing: false,
      sessionManual: false,
      sessionRevision: 0,
      lastFetchAtS: {},
      fetching: {},
      unwanted: {},
      samples: {},
      watch: null,
      closed: false,
    });
    this.act = viewActions(this);
    this.sessionWas = sessionWanted(this.prefs());
    this.seenRefresh = shared(KEY_REFRESH) ?? 0;
    // `herdr-app check` runs init() for real (gpui-kit.d.ts:22384-22386), so
    // bail before the first tick: tick would exec the provider helpers.
    if (checking()) return;
    this.tick(cx, true);
    cx.timer.every(TICK_MS, (next) => this.tick(next, false));
    this.startWatch(cx, WATCH_DIR());
    this.listenCommands(cx);
  }

  prefs() {
    return effectivePrefs(shared(KEY_PREFS), props(), layoutOptions());
  }

  samplesFor(providerId, windowId) {
    return this.samples?.[`${providerId}:${windowId}`] ?? null;
  }

  recordSamples(p, next) {
    const report = next?.report;
    if (report?.status !== "ok" || !report.windows?.length) return;
    const at = report.observedAt ?? nowS();
    for (const w of report.windows) {
      const key = `${p.id}:${w.id}`;
      const resetsAt = w.resetsAt ?? null;
      const kept = (this.samples[key] ?? []).filter((s) => s.resetsAt === resetsAt);
      const prev = kept[kept.length - 1];
      if (prev?.at === at) {
        if (prev.percent !== w.percent)
          kept[kept.length - 1] = { at, percent: w.percent, resetsAt };
      } else {
        kept.push({ at, percent: w.percent, resetsAt });
      }
      this.samples[key] = kept.slice(-MAX_SAMPLES_PER_WINDOW);
    }
  }

  // Palette commands (mod.json): delivered to shown copies only, via the
  // spawn callback cx -- never a cx captured from render.
  listenCommands(cx) {
    cx.spawn(async (cmdCx) => {
      for (;;) {
        const c = await nextCommand();
        try {
          this.paletteCommand(c, cmdCx);
        } catch {
          // Keep listening: one bad command must not kill the loop.
        }
        cmdCx.notify();
      }
    });
  }

  paletteCommand(c, cx) {
    if (c === "refresh") this.act.refresh(cx);
    else if (c === "settings") {
      this.panel = PANEL.SETTINGS;
      // Clears the hover-leave timestamp, so the next hover enter keeps the
      // settings panel instead of resetting to limits (see panelOnEnter).
      this.leftAtMs = null;
    } else if (c === "toggle_bars") this.act.toggleBars();
    else if (c === "credits") this.act.toggleCredits();
  }

  startWatch(cx, dir) {
    cx.spawn(async (spawnCx) => {
      for (;;) {
        if (this.closed) return;
        const w = watchFolder(dir);
        this.watch = w;
        let paths = [];
        try {
          paths = await w;
        } catch {
          this.watch = null;
          return;
        }
        this.watch = null;
        if (this.closed) return;
        if (!paths.length) return;
        const prefs = this.prefs();
        const st = states();
        for (const p of this.providers) {
          if (p.id !== "agy" || !wanted(prefs, p, st, this.providers)) continue;
          if (nowS() - (this.lastFetchAtS[p.id] ?? 0) < WATCH_MIN_GAP_S) continue;
          this.fetch(p, spawnCx);
        }
        spawnCx.notify();
      }
    });
  }

  async close() {
    this.closed = true;
    try {
      this.watch?.cancel();
    } catch {
      // Ignore already settled watches on close.
    }
    this.watch = null;
  }

  tick(cx, force) {
    const st = states();
    const prefs = this.prefs();
    for (const p of this.providers) {
      if (!wanted(prefs, p, st, this.providers)) continue;
      // Per-provider cadence (credits: 60 s, so burn-down samples stay
      // inside lib/format.js's freshness ceiling); default 5 min.
      const every =
        st[p.id]?.installed === false
          ? NOT_INSTALLED_FETCH_EVERY_S
          : (p.fetchEveryS ?? FETCH_EVERY_S);
      if (force || nowS() - (this.lastFetchAtS[p.id] ?? 0) >= every) this.fetch(p, cx);
    }
    this.readSession(cx);
    cx.notify();
  }

  fetch(p, cx) {
    if (this.fetching[p.id]) return;
    this.fetching[p.id] = true;
    this.lastFetchAtS[p.id] = nowS();
    cx.spawn(async (later) => {
      const prev = states()[p.id] ?? NEVER_FETCHED;
      const next = await runProviderHelper(p)
        .then((r) => fetchedState(prev, p, r, nowS()))
        .catch((e) => crashedState(prev, p, e, nowS()));
      this.fetching[p.id] = false;
      this.recordSamples(p, next);
      setShared(KEY_STATE, { ...states(), [p.id]: next });
      later.notify();
    });
  }

  forgetSession() {
    this.session = null;
    this.sessionChoices = null;
    this.activeAccount = null;
  }

  readSession(cx) {
    const numbers = sessionWanted(this.prefs());
    if (!numbers && !marksActiveAccount(this.providers)) return this.forgetSession();
    if (this.sessionBusy) return undefined;
    const { terminal, sessionRevision } = this;
    this.sessionReadAtMs = Date.now();
    if (!terminal) return this.forgetSession();
    this.sessionBusy = true;
    cx.spawn(async (later) => {
      const read = await readTerminalSession(terminal, {
        claudeDirs: claudeConfigDirs(this.providers),
        numbers,
      });
      this.sessionBusy = false;
      if (terminal !== this.terminal || sessionRevision !== this.sessionRevision)
        return this.readSession(later);
      const keep = sessionWanted(this.prefs());
      this.session = keep ? read.session : null;
      this.sessionChoices = keep ? read.choices : null;
      this.sessionManual = read.manual;
      this.activeAccount = activeAccountId(this.providers, read.account);
      return later.notify();
    });
    return undefined;
  }

  followFocus(cx, prefs) {
    const focus = focused();
    const terminal = focus?.terminal ?? focus?.agent ?? null;
    const wantedNow = sessionWanted(prefs);
    if (terminal !== this.terminal) {
      Object.assign(this, {
        terminal,
        session: null,
        sessionChoices: null,
        sessionChoosing: false,
        sessionManual: false,
        activeAccount: null,
      });
      this.readSession(cx);
    } else if (wantedNow && !this.sessionWas) {
      this.readSession(cx);
    }
    this.sessionWas = wantedNow;
  }

  fetchNewlyWanted(cx, prefs) {
    const st = states();
    const want = this.providers.filter((p) => wanted(prefs, p, st, this.providers));
    for (const p of want) if (this.unwanted[p.id]) this.fetch(p, cx);
    this.unwanted = Object.fromEntries(
      this.providers.filter((p) => !want.includes(p)).map((p) => [p.id, true]),
    );
    const asked = shared(KEY_REFRESH) ?? 0;
    if (asked === this.seenRefresh) return;
    this.seenRefresh = asked;
    for (const p of want) this.fetch(p, cx);
  }

  drawPanel(t, prefs) {
    const st = states();
    const panel = cardModel(
      st,
      nowS(),
      this.providers,
      prefs,
      this.activeAccount,
      (pid, wid) => this.samplesFor(pid, wid),
      this.fetching,
    );
    const session = inPanel(prefs, "session")
      ? sessionView(this.session?.data, this.session?.title)
      : null;
    const empty = panelIsEmpty(this, panel, session, prefs);
    if (empty) this.panel = PANEL.SETTINGS;
    const draw = {
      t,
      act: this.act,
      prefs,
      providers: this.providers,
      hovered: this.hovered,
      cooling: refreshCooling(),
      choosing: this.sessionChoosing,
      choices: this.sessionChoices,
      manual: this.sessionManual,
    };
    return this.panel === PANEL.SETTINGS
      ? settingsPanel(!empty, st, draw)
      : limitsPanel(panel, session, draw);
  }

  render(cx) {
    const prefs = this.prefs();
    this.followFocus(cx, prefs);
    this.fetchNewlyWanted(cx, prefs);
    const t = theme();
    const model = barModel(
      states(),
      prefs,
      nowS(),
      this.providers,
      this.activeAccount,
      (pid, wid) => this.samplesFor(pid, wid),
      this.fetching,
    );
    const numbers = sessionOnBar(this.session?.data, prefs);
    const room = this.width ? this.width - BAR_PADDING_W - sessionNumbersWidth(numbers) : Infinity;
    return statusBar(
      {
        model,
        numbers,
        density: resolveDensity(model, room, prefs),
        border: props()?.border,
        panel: this.drawPanel(t, prefs),
        onResize: this.act.resize,
        onHover: this.act.hover,
      },
      t,
    );
  }
}
