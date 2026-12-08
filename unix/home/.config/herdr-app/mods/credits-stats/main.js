import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { checking, exec, home, readTextFile, theme } from "herdr";

// AI-credits board (docs/credits-statusline.md): displays the collector's
// 0600 cache written every 10 minutes by pitchfork (`mise run
// credits:collect`). Read-only: this mod never probes CLIs or the network.
// Rows mirror the statusline renderer: `~` marks a stale (carried-forward)
// value, `!` a failed probe whose error text prints under the row.
const TICK_MS = 10000;

// Epoch ms for an ISO string or a YYYYmmddTHHMMSS.NNNNNNNNN±HHMM stamp
// (the cache's `generated_at`); null when neither parses.
function parseStampMs(value) {
  if (typeof value !== "string") return null;
  const direct = Date.parse(value);
  if (!Number.isNaN(direct)) return direct;
  const m = value.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})\.\d{9}(Z|[+-]\d{4})$/);
  if (!m) return null;
  const [, y, mo, d, h, mi, s, zone] = m;
  const base = Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(h), Number(mi), Number(s));
  if (zone === "Z") return base;
  const sign = zone.startsWith("-") ? -1 : 1;
  const offsetMin = sign * (Number(zone.slice(1, 3)) * 60 + Number(zone.slice(3, 5)));
  return base - offsetMin * 60000;
}

function ago(value) {
  const then = parseStampMs(value);
  if (then === null) return "?";
  const m = Math.floor((Date.now() - then) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}m ago`;
}

function fmtUsd(v) {
  const num = Number(v);
  if (!Number.isFinite(num)) return `$${v}`;
  const [intPart, fracPart] = num
    .toFixed(2)
    .replace(/\.?0+$/, "")
    .split(".");
  const grouped = Number(intPart).toLocaleString("en-US");
  return fracPart === undefined ? `$${grouped}` : `$${grouped}.${fracPart}`;
}

function fmtValue(s) {
  if (s.value == null) return "!";
  const cap = typeof s.cap === "number" && s.cap > 0 ? s.cap : null;
  if (s.unit === "USD") return cap === null ? fmtUsd(s.value) : `${fmtUsd(s.value)}/${fmtUsd(cap)}`;
  if (s.unit === "%") return `${s.value}%`;
  if (s.unit === "CCU") return `${Number(s.value).toLocaleString("en-US")}CCU`;
  const text = `${s.value} ${s.unit}`.trim();
  return cap === null ? text : `${text}/${cap}`;
}

export default class CreditsStats extends View {
  init(_props, cx) {
    this.cache = null;
    if (checking()) return;

    cx.spawn(async (spawnCx) => {
      // Honour XDG_STATE_HOME the same way the collector does.
      try {
        const res = await exec(
          "/bin/sh",
          ["-c", 'printf %s "${XDG_STATE_HOME:-$HOME/.local/state}"'],
          { timeout: 2000 },
        );
        if (res.code === 0 && res.stdout) {
          this.dir = `${res.stdout.trim()}/dotfiles-v2/credits`;
        }
      } catch {
        // Keep the default state dir.
      }
      await this.reload();
      spawnCx.notify();
    });
    cx.timer.every(TICK_MS, async (timerCx) => {
      await this.reload();
      timerCx.notify();
    });
  }

  async reload() {
    const dir = this.dir ?? `${home()}/.local/state/dotfiles-v2/credits`;
    const raw = await readTextFile(`${dir}/cache.json`).catch(() => null);
    if (!raw) return;
    try {
      const parsed = JSON.parse(raw);
      if (parsed && parsed.schema === "credits-cache/v1") this.cache = parsed;
    } catch {
      // Keep the last good snapshot on a partial write.
    }
  }

  sourceRow(s, t) {
    const label = `${s.stale ? "~" : ""}${s.label ?? s.id ?? "?"}`;
    return v_flex()
      .id(`credits-row-${s.id}`)
      .gap(2)
      .p(10)
      .rounded(8)
      .bg(t.surface)
      .border(1)
      .border_color(t.border)
      .child(
        h_flex()
          .justify_between()
          .gap(8)
          .child(div().text_size(12).font_semibold().text_color(t.foreground).child(label))
          .child(
            div()
              .text_size(12)
              .text_color(s.value == null ? (t.ansi1 ?? t.blocked) : t.foreground)
              .child(fmtValue(s)),
          ),
      )
      .child(
        div()
          .text_size(11)
          .text_color(t.muted)
          .child(
            s.error
              ? `error: ${s.error}`
              : `read ${ago(s.read_at)}${s.stale ? " · carried forward" : ""}`,
          ),
      );
  }

  render(_cx) {
    const t = theme();
    const sources = this.cache?.sources ?? [];
    return v_flex()
      .id("credits-stats-root")
      .size_full()
      .gap(10)
      .p(12)
      .bg(t.canvas ?? t.surface)
      .child(div().text_size(13).font_semibold().text_color(t.foreground).child("AI Credits"))
      .child(
        div()
          .text_size(11)
          .text_color(t.muted)
          .child(
            this.cache
              ? `cache generated ${ago(this.cache.generated_at)} · mise run credits:collect refreshes every 10m`
              : "no credits cache yet · run mise run credits:collect",
          ),
      )
      .children(
        sources.length
          ? sources.map((s) => this.sourceRow(s, t))
          : [div().text_size(11).text_color(t.dim).child("No credit sources in cache yet")],
      );
  }
}
