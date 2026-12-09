import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";
import {
  createRecentsStore,
  nodeRecentsFs,
  resolveRecentsPath,
  type RecentsFs,
} from "../src/recents.ts";

function memoryFs(
  seed: Record<string, string> = {},
): RecentsFs & { files: Map<string, string>; ops: string[] } {
  const files = new Map(Object.entries(seed));
  const ops: string[] = [];
  return {
    files,
    ops,
    async readFile(path) {
      ops.push(`read:${path}`);
      return files.get(path) ?? null;
    },
    async writeFile(path, data) {
      ops.push(`write:${path}`);
      files.set(path, data);
    },
    async rename(from, to) {
      ops.push(`rename:${from}->${to}`);
      const data = files.get(from);
      assert.ok(data !== undefined, `rename source ${from} must exist`);
      files.delete(from);
      files.set(to, data);
    },
    async makeDirs(path) {
      ops.push(`mkdir:${path}`);
    },
  };
}

describe("createRecentsStore", () => {
  it("records most-recent-first, bumps counts, and caps per provider", async () => {
    const fs = memoryFs();
    let now = 1000;
    const store = createRecentsStore({
      path: "/state/recents.json",
      fs,
      limitPerProvider: 2,
      now: () => now,
    });
    await store.record("models", "a");
    now = 2000;
    await store.record("models", "b");
    now = 3000;
    await store.record("models", "a");
    assert.deepEqual(await store.list("models"), ["a", "b"]);
    const frequencies = await store.frequencies("models");
    assert.deepEqual(frequencies.get("a"), { count: 2, lastUsedMs: 3000 });
    now = 4000;
    await store.record("models", "c");
    assert.deepEqual(await store.list("models"), ["c", "a"]);
  });

  it("serializes concurrent records so neither update is lost", async () => {
    const fs = memoryFs();
    const store = createRecentsStore({ path: "/state/recents.json", fs });
    // Without the read-modify-write lock both records load the same base and
    // the second save drops the first entry (both ids must survive).
    await Promise.all([
      store.record("models", "a"),
      store.record("models", "b"),
      store.record("models", "c"),
    ]);
    const ids = await store.list("models");
    assert.deepEqual([...ids].sort(), ["a", "b", "c"]);
    const persisted = JSON.parse(fs.files.get("/state/recents.json")!);
    assert.equal(persisted.providers.models.length, 3);
  });

  it("writes atomically: sibling temp file, then rename over the target", async () => {
    const fs = memoryFs();
    const store = createRecentsStore({ path: "/state/recents.json", fs });
    await store.record("files", "file:src/a.ts");
    const writeOp = fs.ops.find((op) => op.startsWith("write:/state/recents.json.tmp-"));
    assert.ok(writeOp, `expected a temp write, ops=${fs.ops.join(",")}`);
    const renameOp = fs.ops.find((op) => op.startsWith("rename:/state/recents.json.tmp-"));
    assert.ok(renameOp?.endsWith("->/state/recents.json"));
    assert.ok(fs.ops.indexOf(writeOp) < fs.ops.indexOf(renameOp!));
    assert.equal(fs.files.has("/state/recents.json"), true);
    const parsed = JSON.parse(fs.files.get("/state/recents.json")!);
    assert.equal(parsed.version, 1);
  });

  it("does not poison the cache when a write fails", async () => {
    const fs = memoryFs();
    const store = createRecentsStore({ path: "/state/recents.json", fs });
    await store.record("models", "a");
    const realWrite = fs.writeFile.bind(fs);
    fs.writeFile = async () => {
      throw new Error("disk full");
    };
    await assert.rejects(() => store.record("models", "b"), /disk full/);
    fs.writeFile = realWrite;
    // Cache still holds only the persisted entry, not the failed write.
    assert.deepEqual(await store.list("models"), ["a"]);
    const persisted = JSON.parse(fs.files.get("/state/recents.json")!);
    assert.equal(persisted.providers.models.length, 1);
  });

  it("loads missing or corrupt files as empty", async () => {
    const missing = createRecentsStore({ path: "/nope.json", fs: memoryFs() });
    assert.deepEqual(await missing.list("models"), []);
    const corrupt = createRecentsStore({
      path: "/bad.json",
      fs: memoryFs({ "/bad.json": "{not json" }),
    });
    assert.deepEqual(await corrupt.list("models"), []);
  });
});

describe("nodeRecentsFs (real filesystem)", () => {
  it("round-trips through a tmp dir and leaves no temp files behind", async () => {
    const dir = await mkdtemp(join(tmpdir(), "picker-recents-"));
    try {
      const path = join(dir, "opencode-picker", "recents.json");
      const store = createRecentsStore({ path, fs: await nodeRecentsFs() });
      await store.record("sessions", "session:ses_1");
      const parsed = JSON.parse(await readFile(path, "utf8"));
      assert.equal(parsed.providers.sessions[0].id, "session:ses_1");
      const leftovers = (await readdir(join(dir, "opencode-picker"))).filter((name) =>
        name.includes(".tmp-"),
      );
      assert.deepEqual(leftovers, []);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe("resolveRecentsPath", () => {
  it("honors XDG_STATE_HOME and falls back to ~/.local/state", () => {
    assert.equal(
      resolveRecentsPath({ XDG_STATE_HOME: "/xdg" }, "/home/u"),
      "/xdg/opencode-picker/recents.json",
    );
    assert.equal(
      resolveRecentsPath({}, "/home/u"),
      "/home/u/.local/state/opencode-picker/recents.json",
    );
    assert.equal(
      resolveRecentsPath({ XDG_STATE_HOME: "  " }, "/home/u"),
      "/home/u/.local/state/opencode-picker/recents.json",
    );
  });
});
