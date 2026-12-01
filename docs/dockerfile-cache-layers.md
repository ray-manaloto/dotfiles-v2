# Dockerfile cache-layer evaluation

Adoption item 6 from the mise features research asked whether splitting the full
`COPY unix/home/.config/mise/ /tmp/phase1b/` in `docker/ubuntu/Dockerfile` would stop
a task-only edit from reinstalling every locked tool. **Decision: no change.** The
measured ceiling is about 70 s of a 680 s rebuild, and the layer key would have to
track inputs the install reads indirectly.

## Measurements

Mac (`desktop-linux`, arm64), a throwaway `docker-container` buildx builder, scratch
tags, and the exact `docker buildx build` flags of `tasks/container/up`
(`--progress=plain --load --sbom=true --provenance=mode=max`, apt cache arg included).
Host load at build start was 19 to 30 under a gate slot. Bytes are the builder container's network RX.

| Case | Wall | Layers rebuilt | Downloaded |
|---|---|---|---|
| Cold (fresh builder, `--no-cache`) | 1225 s | all: clangd extract 225 s, apt 32 s + 6 s, tools + bootstrap RUN 537 s, SBOM/provenance 61 s, image export 306 s | 4.40 GB |
| Warm (identical rebuild) | 111 s | none (all `CACHED`, SBOM included); only the image export | 7.5 KB |
| Task-only edit (comment appended to `tasks/roll/snapshot`) | 682 s | the `/tmp/phase1b` COPY and the one RUN (357 s), SBOM/provenance 37 s, export 236 s | 1.83 GB |

Inside the 357 s RUN of the task-only edit, `mise install --locked` took 71 s (74 tools; it
re-downloaded archives at network speed, so it is download-bound). The remaining 284 s is `mise run bootstrap`, which downloads
the native `claude`, `codex`, `agy`, `opencode` and reviewer-plugin installers.

## Why a split does not pay

- The best case saves the 71 s install, 10% of the 682 s rebuild. The task-only edit
  would still rebuild the bootstrap RUN (284 s), the SBOM scan and the export, because
  `mise run bootstrap` needs the full `tasks/` and `lib/` tree.
- `mise install` is not independent of tasks. The global `[hooks].postinstall` runs
  `bootstrap:skills` and `host:harden-bins` during install, so those task files, and
  anything they source, belong in the layer key. A COPY list that misses one silently
  reuses stale hardened tools.
- The `mise-downloads` cache mount did not absorb the tool downloads in the task-edit
  run. How the 1.83 GB splits between tool archives and the bootstrap installers was not
  measured, so an install-only saving could be larger on a slow link, but still bounded by
  the install time above.

Revisit if the bootstrap installers move to their own cached layer or the install exceeds
a few minutes. A split would then need a guard comparing the files the
install reads (config, `mise*.lock`, `locks/`, hook tasks and their sources) with the COPY
list.
