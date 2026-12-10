import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { describe, it } from "node:test";

/**
 * The dotfiles-side thin TUI plugin must import cleanly headlessly (it only
 * uses the package core plus structural host types) and register picker
 * opener commands with the keymap. No terminal involved.
 *
 * This test lives outside the package boundary by necessity; when the
 * package is extracted standalone (no sibling dotfiles checkout) it skips
 * instead of failing.
 */
const PLUGIN_PATH = new URL(
  "../../../unix/home/.config/opencode/plugins/opencode-picker/tui.ts",
  import.meta.url,
);
const pluginPresent = existsSync(PLUGIN_PATH.pathname);

type FakeCommand = {
  id?: string;
  bind?: string;
  palette?: boolean;
  run: () => unknown;
};
type FakeDialogOptions = {
  title: string;
  options: readonly { title: string; value: string }[];
  search?: (query: string, options: readonly { title: string; value: string }[]) => unknown;
};

function fakeContext(captured: {
  dialog?: FakeDialogOptions;
  commands?: FakeCommand[];
  toasts: string[];
}) {
  return {
    location: { directory: process.cwd() },
    ui: {
      dialog: {
        select: async (options: FakeDialogOptions) => {
          captured.dialog = options;
          return undefined;
        },
      },
      toast: {
        show: (options: { message: string }) => {
          captured.toasts.push(options.message);
        },
      },
      tabs: { open: () => true },
    },
    keymap: {
      layer(factory: () => { commands?: FakeCommand[] }) {
        captured.commands = factory().commands ?? [];
      },
    },
    data: {
      session: { list: () => [] },
      location: {
        model: {
          list: () => [
            {
              id: "opencode/deepseek-v4.1-flash-free",
              providerID: "opencode",
              modelID: "deepseek",
            },
            { id: "anthropic/claude-opus-4-8", providerID: "anthropic", modelID: "claude" },
          ],
        },
      },
    },
  };
}

describe("dotfiles thin TUI plugin", { skip: !pluginPresent }, () => {
  it("exports a valid plugin definition", async () => {
    const mod = await import(PLUGIN_PATH.href);
    assert.equal(typeof mod.default.id, "string");
    assert.ok(mod.default.id.length > 0);
    assert.equal(typeof mod.default.setup, "function");
  });

  it("registers palette opener commands on setup", async () => {
    const mod = await import(PLUGIN_PATH.href);
    const captured: { commands?: FakeCommand[]; dialog?: FakeDialogOptions; toasts: string[] } = {
      toasts: [],
    };
    await mod.default.setup(fakeContext(captured));
    const commands = captured.commands ?? [];
    assert.deepEqual(commands.map((command) => command.id).sort(), [
      "picker.files",
      "picker.models",
      "picker.open",
      "picker.sessions",
    ]);
    for (const command of commands) {
      assert.equal(command.palette, true);
      assert.equal(typeof command.bind, "string");
      assert.equal(typeof command.run, "function");
    }
  });

  it("returns the section-built options untouched for an empty search query", async () => {
    const mod = await import(PLUGIN_PATH.href);
    const captured: { commands?: FakeCommand[]; dialog?: FakeDialogOptions; toasts: string[] } = {
      toasts: [],
    };
    await mod.default.setup(fakeContext(captured));
    const models = (captured.commands ?? []).find((command) => command.id === "picker.models");
    assert.ok(models);
    await models.run();
    assert.ok(captured.dialog, "dialog.select should have been called");
    assert.ok(captured.dialog.search, "a search callback is expected");
    const result = captured.dialog.search("", captured.dialog.options);
    assert.equal(result, captured.dialog.options);
  });
});
