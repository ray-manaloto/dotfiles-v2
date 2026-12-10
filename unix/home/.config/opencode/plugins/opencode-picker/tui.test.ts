import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { describe, it } from "node:test";

/**
 * The thin TUI plugin must import cleanly headlessly (it only uses the picker
 * package core plus structural host types) and register the picker opener
 * commands with the keymap. No terminal involved.
 *
 * The picker library lives in the sibling ray-manaloto/opencode-utils checkout
 * until @ray-manaloto/opencode-picker is published; without that checkout the
 * suites skip instead of failing (guests and CI).
 */
const PACKAGE_PATH = new URL(
  "../../../../../../../opencode-utils/packages/opencode-picker/src/index.ts",
  import.meta.url,
);
const packagePresent = existsSync(PACKAGE_PATH.pathname);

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

describe("dotfiles thin TUI plugin", { skip: !packagePresent }, () => {
  it("exports a valid plugin definition", async () => {
    const mod = await import("./tui.ts");
    assert.equal(typeof mod.default.id, "string");
    assert.ok(mod.default.id.length > 0);
    assert.equal(typeof mod.default.setup, "function");
  });

  it("registers palette opener commands on setup", async () => {
    const mod = await import("./tui.ts");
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
    const mod = await import("./tui.ts");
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
