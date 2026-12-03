import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { checking, exec, home, readTextFile, theme, window } from "herdr";
import { TARGETS, collect, discover } from "./data.js";

const HOSTS = { mac: "Mac host", pc: "PC host", vm: "Tart VM" };
const REFRESH_MS = 5 * 60 * 1000;

function label(value, size, color) {
  return div().text_size(size).text_color(color).child(value);
}
function gib(bytes) {
  return `${(bytes / 1024 ** 3).toFixed(1)} GiB`;
}

export default class DiskStats extends View {
  init(_props, cx) {
    this.samples = {};
    this.selected = "mac";
    this.narrow = false;
    this.busy = false;
    this.paused = false;
    if (checking()) return;
    cx.timer.every(REFRESH_MS, (next) => this.refresh(next));
    this.refresh(cx);
  }

  refresh(cx) {
    this.paused = window()?.visible === false;
    if (this.paused || this.busy || checking()) return;
    this.busy = true;
    cx.spawn(async (next) => {
      try {
        const config = await discover(exec, readTextFile, home());
        await Promise.all(
          TARGETS.map(async (target) => {
            try {
              this.samples[target] = await collect(exec, config, target);
            } catch {
              this.samples[target] = { notice: "Reading unavailable" };
            }
            next.notify();
          }),
        );
      } finally {
        this.updated = new Date().toLocaleTimeString();
        this.busy = false;
        next.notify();
      }
    });
  }

  card(target, t) {
    const sample = this.samples[target];
    const disk = sample?.disk;
    const tone = { ok: t.ansi2, warn: t.ansi3, fail: t.ansi1 }[disk?.level] ?? t.muted;
    return v_flex()
      .id("volume-" + target)
      .flex_1()
      .min_w(0)
      .gap(5)
      .p(12)
      .rounded(8)
      .bg(t.surface)
      .border(1)
      .border_color(target === this.selected ? t.accent : t.border)
      .cursor_pointer()
      .hover((s) => s.bg(t.hover))
      .on_click((_event, cx) => {
        this.selected = target;
        cx.notify();
      })
      .child(
        h_flex()
          .justify_between()
          .items_center()
          .child(label(HOSTS[target], 14, t.foreground).font_semibold())
          .child(label(sample?.mode ?? "", 11, t.muted)),
      )
      .child(
        label(
          disk ? disk.percent + "% used · " + disk.level : sample ? "Unavailable" : "Reading…",
          18,
          tone,
        ),
      )
      .child(
        div()
          .h(5)
          .w_full()
          .rounded(3)
          .bg(t.border)
          .when(!!disk, (bar) =>
            bar.child(
              div()
                .h_full()
                .w(disk.percent + "%")
                .bg(tone)
                .rounded(3),
            ),
          ),
      )
      .when(!!disk, (el) =>
        el
          .child(label(gib(disk.used) + " used · " + gib(disk.free) + " free", 12, t.foreground))
          .child(label(disk.path, 11, t.muted)),
      );
  }

  dockerPanel(target, t) {
    const sample = this.samples[target];
    const section = v_flex().flex_1().min_w(0).gap(4);
    section.child(label(HOSTS[target] + " · Docker consumers", 14, t.foreground).font_semibold());
    if (target === "vm") return section.child(label("No Docker", 12, t.muted));
    if (!sample) return section.child(label("Reading Docker usage…", 12, t.muted));
    const rows = sample.docker ?? [];
    if (!rows.length) section.child(label("Docker usage unavailable", 12, t.muted));
    for (const row of rows) {
      section.child(
        h_flex()
          .justify_between()
          .items_center()
          .gap(8)
          .px(10)
          .py(5)
          .bg(t.surface)
          .child(label(row.source, 13, t.foreground))
          .child(label(row.size + " used · " + row.reclaimable + " reclaimable", 12, t.muted)),
      );
    }
    return section;
  }

  details(t) {
    const target = this.selected;
    const sample = this.samples[target];
    const cmd = "mise run host:reclaim --target " + target;
    const section = v_flex().gap(7);
    section.child(label(HOSTS[target] + " · Storage details", 17, t.foreground).font_semibold());
    if (!sample) return section.child(label("Reading disk usage…", 13, t.muted));
    if (sample.notice) section.child(label(sample.notice, 12, t.muted));
    section.child(label("Cache plan", 14, t.foreground).font_semibold());
    if (sample.caches) {
      section.child(
        label(sample.caches.map((c) => c.name + " · " + c.status).join("     "), 12, t.muted),
      );
      if (sample.caches.some((c) => c.status === "planned")) {
        section.child(
          label("The dry run provides no byte estimate for these caches.", 12, t.muted),
        );
      }
    }
    section
      .child(label("Reclaim commands", 14, t.foreground).font_semibold())
      .child(label(cmd, 13, t.foreground))
      .child(label(cmd + " --apply", 13, t.muted));
    return section;
  }

  render(cx) {
    if (this.paused && window()?.visible && !checking()) this.refresh(cx);
    const t = theme();
    return v_flex()
      .id("disk-stats")
      .size_full()
      .min_h(0)
      .bg(t.canvas)
      .p(16)
      .gap(12)
      .on_size_change((size, next) => {
        const narrow = size.width < 690;
        if (this.narrow !== narrow) {
          this.narrow = narrow;
          next.notify();
        }
      })
      .child(
        h_flex()
          .justify_between()
          .items_center()
          .child(label("Disk usage", 21, t.foreground).font_semibold())
          .child(
            label(
              this.busy ? "Refreshing…" : this.updated ? "Updated " + this.updated : "",
              11,
              t.muted,
            ),
          ),
      )
      .child(
        v_flex()
          .id("disk-scroll")
          .flex_1()
          .min_h(0)
          .gap(16)
          .overflow_y_scrollbar()
          .child(
            (this.narrow ? v_flex() : h_flex())
              .gap(8)
              .children(TARGETS.map((id) => this.card(id, t))),
          )
          .child(
            (this.narrow ? v_flex() : h_flex())
              .gap(8)
              .children(TARGETS.map((id) => this.dockerPanel(id, t))),
          )
          .child(this.details(t)),
      );
  }
}
