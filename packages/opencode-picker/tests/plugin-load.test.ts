import assert from "node:assert/strict";
import { describe, it } from "node:test";

/**
 * The dotfiles-side thin TUI plugin must import cleanly headlessly (it only
 * uses the package core plus structural host types) and register picker
 * opener commands with the keymap. No terminal involved.
 */
describe("dotfiles thin TUI plugin", () => {
  it("exports a valid plugin definition", async () => {
    const mod = await import("../../../unix/home/.config/opencode/plugins/opencode-picker/tui.ts");
    assert.equal(typeof mod.default.id, "string");
    assert.ok(mod.default.id.length > 0);
    assert.equal(typeof mod.default.setup, "function");
  });

  it("registers palette opener commands on setup", async () => {
    const mod = await import("../../../unix/home/.config/opencode/plugins/opencode-picker/tui.ts");
    const layers: unknown[] = [];
    const context = {
      location: { directory: process.cwd() },
      ui: {
        dialog: { select: async () => undefined },
        toast: { show: () => {} },
        tabs: { open: () => false },
      },
      keymap: {
        layer(factory: () => unknown) {
          layers.push(factory());
        },
      },
      data: {
        session: { list: () => [] },
        location: { model: { list: () => [] } },
      },
    };
    await mod.default.setup(context);
    assert.equal(layers.length, 1);
    const layer = layers[0] as {
      mode?: string;
      commands?: { id?: string; bind?: string; palette?: boolean; run: () => unknown }[];
    };
    assert.equal(layer.mode, "global");
    const ids = (layer.commands ?? []).map((command) => command.id);
    assert.deepEqual(ids.sort(), [
      "picker.files",
      "picker.models",
      "picker.open",
      "picker.sessions",
    ]);
    for (const command of layer.commands ?? []) {
      assert.equal(command.palette, true);
      assert.equal(typeof command.bind, "string");
      assert.equal(typeof command.run, "function");
    }
  });
});
