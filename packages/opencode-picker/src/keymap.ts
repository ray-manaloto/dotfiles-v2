import type { Row } from "./types.ts";

/**
 * Host-agnostic command catalog entry, mirroring the @opentui/keymap /
 * OpenCode plugin KeymapCommand shape (id/title/group/keys/palette).
 * Renderers map `keys` to their native binding format; `run` is attached by
 * the renderer, never stored in the catalog.
 */
export type PickerCommand = {
  readonly id: string;
  readonly title: string;
  readonly group: string;
  readonly keys: readonly string[];
  readonly description?: string;
  readonly searchText: string;
  readonly palette: true;
  readonly suggested?: boolean;
};

/** Default picker keymap. Navigation keys mirror OpenCode DialogSelect defaults. */
export const DEFAULT_KEYMAP: readonly PickerCommand[] = [
  {
    id: "picker.open",
    title: "Open picker",
    group: "Picker",
    keys: ["ctrl+k"],
    description: "Open the general palette (models, sessions, files)",
    searchText: "picker palette open models sessions files",
    palette: true,
    suggested: true,
  },
  {
    id: "picker.models",
    title: "Pick model",
    group: "Picker",
    keys: ["ctrl+alt+m"],
    description: "Open the model picker with cost-per-intelligence ranking",
    searchText: "picker model models choose switch",
    palette: true,
    suggested: true,
  },
  {
    id: "picker.sessions",
    title: "Pick session",
    group: "Picker",
    keys: ["ctrl+alt+s"],
    description: "Open the session picker (most recent first)",
    searchText: "picker session sessions resume open",
    palette: true,
    suggested: true,
  },
  {
    id: "picker.files",
    title: "Pick file",
    group: "Picker",
    keys: ["ctrl+alt+f"],
    description: "Open the file picker (git ls-files, frecency ranked)",
    searchText: "picker file files open insert path",
    palette: true,
  },
  {
    id: "picker.prev",
    title: "Previous item",
    group: "Picker navigation",
    keys: ["up", "ctrl+p"],
    searchText: "picker navigation previous up",
    palette: true,
  },
  {
    id: "picker.next",
    title: "Next item",
    group: "Picker navigation",
    keys: ["down", "ctrl+n"],
    searchText: "picker navigation next down",
    palette: true,
  },
  {
    id: "picker.page_up",
    title: "Page up",
    group: "Picker navigation",
    keys: ["pageup"],
    searchText: "picker navigation page up",
    palette: true,
  },
  {
    id: "picker.page_down",
    title: "Page down",
    group: "Picker navigation",
    keys: ["pagedown"],
    searchText: "picker navigation page down",
    palette: true,
  },
  {
    id: "picker.home",
    title: "First item",
    group: "Picker navigation",
    keys: ["home"],
    searchText: "picker navigation home first",
    palette: true,
  },
  {
    id: "picker.end",
    title: "Last item",
    group: "Picker navigation",
    keys: ["end"],
    searchText: "picker navigation end last",
    palette: true,
  },
  {
    id: "picker.submit",
    title: "Confirm selection",
    group: "Picker navigation",
    keys: ["return"],
    searchText: "picker navigation confirm submit enter",
    palette: true,
  },
  {
    id: "picker.cancel",
    title: "Cancel picker",
    group: "Picker navigation",
    keys: ["escape"],
    searchText: "picker navigation cancel escape close",
    palette: true,
  },
];

/** Keybinds for the four opener commands, for renderers that bind from the catalog. */
export function openerKeybinds(
  catalog: readonly PickerCommand[] = DEFAULT_KEYMAP,
): Readonly<Record<string, string>> {
  const bind: Record<string, string> = {};
  for (const command of catalog)
    if (command.id.startsWith("picker.") && command.keys[0]) bind[command.id] = command.keys[0];
  return bind;
}

/** Palette rows for a command catalog (title/description/category/searchText/footer). */
export function commandRows(
  catalog: readonly PickerCommand[] = DEFAULT_KEYMAP,
): Row<PickerCommand>[] {
  return catalog
    .filter((command) => command.palette)
    .map((command): Row<PickerCommand> => {
      const base: Row<PickerCommand> = {
        id: `command:${command.id}`,
        title: command.title,
        category: command.group,
        searchText: [command.id, command.description, command.searchText].filter(Boolean).join(" "),
        footer: [command.group, command.keys.join(" / ")].filter(Boolean).join(" · "),
        data: command,
      };
      const withDescription =
        command.description === undefined ? base : { ...base, description: command.description };
      return command.suggested ? { ...withDescription, suggested: true } : withDescription;
    });
}
