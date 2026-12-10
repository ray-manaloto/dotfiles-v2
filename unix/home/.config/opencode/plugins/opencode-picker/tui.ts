// Thin OpenCode TUI plugin: registration, keybinds, and dialog rendering only.
// All picker logic lives in the standalone @ray-manaloto/opencode-picker package,
// extracted to ray-manaloto/opencode-utils (packages/opencode-picker). Deployed
// here via dotfiles symlinks, so the relative import resolves through the
// symlink realpath into the sibling opencode-utils checkout.
// Once the package is published, replace this path import with the bare specifier.
import { homedir } from "node:os";
import { join } from "node:path";
import {
  DEFAULT_KEYMAP,
  applyRank,
  createFilesProvider,
  createModelsProvider,
  createPickerSession,
  createRecentsStore,
  createSessionsProvider,
  fileComparator,
  getDefaultMatcher,
  isProviderErrorRow,
  mergePickerConfig,
  modelComparator,
  nodeRecentsFs,
  providerErrorRow,
  resolveRecentsPath,
  searchRows,
  sessionComparator,
  type PickerConfig,
  type Provider,
  type Row,
  type RowComparator,
} from "../../../../../../../opencode-utils/packages/opencode-picker/src/index.ts";

type DialogOption = {
  readonly title: string;
  readonly value: string;
  readonly description?: string;
  readonly footer?: string;
  readonly category?: string;
  readonly disabled?: boolean;
};

/**
 * Structural subset of the OpenCode TUI plugin Context this renderer uses.
 * Hand-rolled on purpose: the plugin must load without the host package
 * installed, so types stay local. Verified against `@opencode/plugin/tui`
 * context.ts at sst/opencode 53c2055 (dialog.select options, keymap command
 * fields, tabs.open boolean); re-check fields when the host API moves.
 */
type PluginContext = {
  readonly location?: { readonly directory?: string };
  readonly ui: {
    readonly dialog: {
      select(options: {
        readonly title: string;
        readonly placeholder?: string;
        readonly options: readonly DialogOption[];
        readonly search?: (
          query: string,
          options: readonly DialogOption[],
        ) => readonly DialogOption[];
      }): Promise<string | undefined>;
    };
    readonly toast: {
      show(options: {
        readonly title?: string;
        readonly message: string;
        readonly variant?: string;
      }): void;
    };
    readonly tabs: {
      open(sessionID: string): boolean;
    };
  };
  readonly keymap: {
    layer(
      factory: () => {
        readonly mode?: string;
        readonly commands?: readonly {
          readonly id?: string;
          readonly title?: string;
          readonly description?: string;
          readonly group?: string;
          readonly bind?: false | string;
          readonly palette?: true;
          readonly suggested?: boolean;
          readonly run: () => void | Promise<void>;
        }[];
      },
    ): void;
  };
  readonly data: {
    readonly session: {
      list(): readonly {
        readonly id: string;
        readonly title?: string;
        readonly time?: { readonly created?: number; readonly updated?: number };
        readonly location?: { readonly directory?: string };
      }[];
    };
    readonly location: {
      readonly model: {
        list(location?: { readonly directory?: string }): readonly {
          readonly id?: string;
          readonly providerID?: string;
          readonly modelID?: string;
        }[];
      };
    };
  };
};

const CONFIG_PATH = join(homedir(), ".config", "opencode", "opencode-picker.json");
const KIND_BY_PREFIX: Record<string, string> = {
  "model:": "models",
  "session:": "sessions",
  "file:": "files",
};

async function loadConfig(): Promise<PickerConfig> {
  try {
    const { readFile } = await import("node:fs/promises");
    const text = await readFile(CONFIG_PATH, "utf8");
    return mergePickerConfig(JSON.parse(text) as Partial<PickerConfig>);
  } catch {
    return mergePickerConfig();
  }
}

/** Waits out the dialog focus-restore before a follow-up action dispatches. */
function afterFocusRestore(ms: number, run: () => void): void {
  setTimeout(run, ms);
}

function toOption(row: Row<unknown>, suggestedCopy: boolean): DialogOption {
  return {
    title: row.title,
    value: suggestedCopy ? `suggested:${row.id}` : row.id,
    ...(row.description ? { description: row.description } : {}),
    ...(row.footer ? { footer: row.footer } : {}),
    ...(row.category ? { category: row.category } : {}),
    ...(row.disabled ? { disabled: true } : {}),
  };
}

async function setup(context: PluginContext) {
  const config = await loadConfig();
  const matcher = await getDefaultMatcher();
  const recents = createRecentsStore({
    path: resolveRecentsPath(process.env, homedir()),
    fs: await nodeRecentsFs(),
    limitPerProvider: config.recentsLimitPerProvider,
  });
  const cwd = context.location?.directory ?? process.cwd();

  const byKind: Record<string, Provider<unknown>> = {
    models: createModelsProvider({
      clientModelIDs: async () =>
        context.data.location.model
          .list(context.location?.directory ? { directory: context.location.directory } : undefined)
          .map(
            (model) =>
              model.id ??
              (model.providerID && model.modelID ? `${model.providerID}/${model.modelID}` : ""),
          )
          .filter(Boolean),
    }) as Provider<unknown>,
    sessions: createSessionsProvider({
      clientSessions: async () =>
        context.data.session.list().map((session) => ({
          id: session.id,
          ...(session.title ? { title: session.title } : {}),
          ...(session.time ? { time: session.time } : {}),
          ...(session.location ? { location: session.location } : {}),
        })),
    }) as Provider<unknown>,
    files: createFilesProvider({ cwd }) as Provider<unknown>,
  };

  const general: Provider<unknown> = {
    id: "general",
    title: "Picker",
    async items(query, signal) {
      const parts: Row<unknown>[] = [];
      for (const kind of config.providers) {
        const provider = byKind[kind];
        if (!provider) continue;
        try {
          parts.push(...(await provider.items(query, signal)));
        } catch (error) {
          // Per-provider isolation: one dead source must not blank the palette.
          if (signal?.aborted) throw error;
          parts.push(providerErrorRow(kind, error));
        }
      }
      return parts;
    },
  };

  async function rankFor(kind: string): Promise<RowComparator<unknown> | undefined> {
    if (kind === "models") return modelComparator(config.modelWeights);
    if (kind === "sessions") return sessionComparator();
    if (kind === "files") {
      // Recents ids are already full row ids (`file:<path>`); key the history
      // by them verbatim so fileComparator lookups by row.id hit.
      const history = new Map(
        [...(await recents.frequencies("files")).entries()].map(([id, entry]) => [
          id,
          { path: id.replace(/^file:/, ""), opens: entry.count, lastOpenedMs: entry.lastUsedMs },
        ]),
      );
      return fileComparator(history, Date.now());
    }
    return undefined;
  }

  async function openPicker(kind: string): Promise<void> {
    const provider = kind === "general" ? general : byKind[kind];
    if (!provider) return;
    const recentIds =
      kind === "general"
        ? [...(await Promise.all(config.providers.map((k) => recents.list(k))))].flat()
        : await recents.list(kind);
    const rank = await rankFor(kind);
    const session = createPickerSession(
      provider,
      {
        matcher,
        threshold: config.threshold,
        fieldWeights: config.fieldWeights,
        ...(rank ? { rank } : {}),
        recents: recentIds,
        sectionOrder: [...config.sectionOrder],
      },
      { loadTimeoutMs: config.loadTimeoutMs },
    );
    await session.settle();
    const uniqueRows = [...new Map(session.state.flat.map((row) => [row.id, row])).values()];
    // Fail closed: a failed load or all-error rows toast instead of opening
    // an empty dialog that reads as "no matches".
    const errorRows = uniqueRows.filter((row) => isProviderErrorRow(row));
    if (
      session.state.status === "failed" ||
      (uniqueRows.length > 0 && errorRows.length === uniqueRows.length)
    ) {
      session.dispose();
      const detail =
        session.state.status === "failed"
          ? `${provider.title} failed to load`
          : errorRows.map((row) => row.description ?? row.title).join("; ");
      context.ui.toast.show({ title: "Picker", message: detail, variant: "error" });
      return;
    }
    if (uniqueRows.length === 0) {
      session.dispose();
      context.ui.toast.show({
        title: "Picker",
        message: `No ${provider.title.toLowerCase()} available`,
        variant: "warning",
      });
      return;
    }
    // Pre-rank so searchRows' input-index tiebreak is the domain order.
    const rankedRows = rank ? applyRank(uniqueRows, rank) : uniqueRows;
    const options: DialogOption[] = [];
    for (const section of session.state.sections)
      for (const row of section.rows) options.push(toOption(row, section.title === "Suggested"));

    const value = await context.ui.dialog.select({
      title: provider.title,
      placeholder: `Search ${provider.title.toLowerCase()}`,
      options,
      // DialogSelect also routes the empty query through search; return the
      // section-built options untouched then (Suggested copies included).
      // Non-empty: flat fuzzy order, title weighted 2x, rank breaks ties via
      // the pre-ranked input order.
      search: (query, opts) =>
        query.trim()
          ? searchRows(query, rankedRows, matcher, config.fieldWeights, config.threshold).map(
              (hit) => toOption(hit.row, false),
            )
          : opts,
    });
    session.dispose();
    if (value === undefined) return;
    const rowId = value.startsWith("suggested:") ? value.slice("suggested:".length) : value;
    const rowKind =
      kind === "general"
        ? (Object.entries(KIND_BY_PREFIX).find(([prefix]) => rowId.startsWith(prefix))?.[1] ?? kind)
        : kind;
    await recents.record(rowKind, rowId);
    const row = uniqueRows.find((candidate) => candidate.id === rowId);
    afterFocusRestore(config.focusRestoreMs, () => act(rowKind, rowId, row));
  }

  function act(kind: string, rowId: string, row: Row<unknown> | undefined): void {
    if (kind === "sessions") {
      const data = row?.data as { readonly sessionID?: string } | undefined;
      const sessionID = data?.sessionID ?? rowId.replace(/^session:/, "");
      if (context.ui.tabs.open(sessionID)) return;
    }
    const clean = rowId.replace(/^(model|session|file):/, "");
    const message =
      kind === "models"
        ? `Selected ${clean} — switch with /model or opencode -m ${clean}`
        : (row?.title ?? clean);
    context.ui.toast.show({ title: "Picker", message, variant: "info" });
  }

  context.keymap.layer(() => ({
    mode: "global",
    commands: DEFAULT_KEYMAP.filter((command) =>
      ["picker.open", "picker.models", "picker.sessions", "picker.files"].includes(command.id),
    ).map((command) => ({
      id: command.id,
      title: command.title,
      ...(command.description ? { description: command.description } : {}),
      group: command.group,
      ...(command.keys[0] ? { bind: command.keys[0] } : {}),
      palette: true as const,
      ...(command.suggested ? { suggested: true } : {}),
      run: () =>
        openPicker(command.id === "picker.open" ? "general" : command.id.replace("picker.", "")),
    })),
  }));
}

export default {
  id: "dotfiles.opencode-picker",
  setup,
};
