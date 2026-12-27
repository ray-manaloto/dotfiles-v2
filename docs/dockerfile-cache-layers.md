# Dockerfile cache-layer evaluation

Adoption item 6 from the mise features research asked whether splitting the full
`COPY unix/home/.config/mise/ /tmp/phase1b/` in `docker/ubuntu/Dockerfile` would stop
a task-only edit from reinstalling every locked tool. **Decision: no change.** The
measured ceiling is about 70 s of a 680 s rebuild, and the layer key would have to
track inputs the install reads indirectly.

## Local image export

`container:up` and `cpp:cert --build` load the image into the selected Docker
engine with `--output=type=docker,compression=zstd`. This is the explicit form
of `--load` with zstd for new layers. Existing gzip layers can be reused.
The [pc comparison](https://github.com/ray-manaloto/dotfiles-v2/issues/1538)
measured 26.6 s for default zstd versus 102.7 s for gzip on a 686 MB change.

Local builds skip the SBOM scan (D143), so `sbom_present: false` is expected
in their inventory. Older records can still show `true`.
Keep `--provenance=mode=max` because lock-step reads the invocation in
`buildx.build.provenance` to check the image against the requested inputs.

## Historical measurements

Mac (`desktop-linux`, arm64), a throwaway `docker-container` buildx builder, scratch
tags, and the then-current `docker buildx build` flags of `tasks/container/up`
(`--progress=plain --load --sbom=true --provenance=mode=max`, apt cache arg included).
Host load at build start was 19 to 30 under a gate slot. Bytes are the builder container's network RX.

| Case | Wall | Layers rebuilt | Downloaded |
|---|---|---|---|
| Cold (fresh builder, `--no-cache`) | 1225 s | all: clangd extract 225 s, apt 32 s + 6 s, tools + bootstrap RUN 537 s, SBOM/provenance 61 s, image export 306 s | 4.40 GB |
| Warm (identical rebuild) | 111 s | none (all `CACHED`, SBOM included); only the image export | 7.5 KB |
| Task-only edit (comment appended to `tasks/herdr/tidy`) | 682 s | the `/tmp/phase1b` COPY and the one RUN (357 s), SBOM/provenance 37 s, export 236 s | 1.83 GB |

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
- The `cargo-registry`, `cargo-git` and `cargo-target` cache mounts keep Cargo's registry,
  git checkouts and compiled target across Phase 1b rebuilds
  (`CARGO_TARGET_DIR=/home/dev/.cargo/target` on the install run), so a re-run of the
  install layer reuses Cargo's registry, git checkouts and compiled target instead of
  re-fetching and recompiling. No `cargo:` tool is configured since webclaw moved to a
  prebuilt `http:` artifact; the mounts stay for the next Rust build and cost nothing when
  unused. They are mounted as subdirectories, never over `CARGO_HOME` itself,
  because rustup keeps its `cargo`/`rustc` proxies in `.cargo/bin`. Like every
  `type=cache` mount they are not image inputs (`tasks/py/image_inputs.py`), and
  `docker buildx prune --filter type!=exec.cachemount` keeps them.

Revisit if the bootstrap installers move to their own cached layer or the install exceeds
a few minutes. A split would then need a guard comparing the files the
install reads (config, `mise*.lock`, `locks/`, hook tasks and their sources) with the COPY
list.

## Update 2026-12-04 (G6): phase 1b copies only what the install reads

The decision above optimised wall time of a rebuild. G6 is a different cost: lock-step
`ctr-mac` rebuilt the image on every merge because `image_inputs` treated the whole mise
directory as a build input, and every Mac rebuild is multi-GB of disk churn (the 2026-12-02
disk incident). Phase 1b now copies an explicit list (config layers, `mise*.lock`, `locks/`,
`lib/retry-on-download-mismatch.sh`, `lib/reviewer_plugins.py`, `assets/reviewer-plugins.json`,
`tasks/bootstrap/`, and the `host:harden-bins` postinstall task), so a merge that touches none
of them is a lock-step skip. `tests/test_dockerfile_phase1b_inputs.py` is the guard the earlier
note asked for: it checks the list against the `config.toml` postinstall hooks, the `bootstrap` depends,
their `#MISE depends`, and the `lib/` and `assets/` files the bootstrap tasks and `reviewer_plugins.py` name. A hook added in another config layer is not covered.

Measured on the Mac (`desktop-linux`, arm64, 79% used, 395 GiB free, same flags as
`tasks/container/up`): build A with the narrowed COPY list took 595 s and added about 38 GiB
of cache. Build B, after editing `tasks/herdr/tidy` and `lib/dotfiles_py/__init__.py`
(non-inputs), ran in 4 s with every layer `CACHED`, including the phase 1b RUN. Over the last 40
first-parent merges the old inputs would have rebuilt on 33; the narrowed inputs on 15
(`config.toml`, `mise.lock` and `config.container.toml` still change often and stay inputs).

## Runtime settings and Phase 1b

Phase 1b runs `mise install --locked` and the task `mise run bootstrap`. Keep
tool pins, install settings, locks, postinstall hooks and that task in the named
build inputs. Guest startup and sync use the full checkout for `mise bootstrap`.
Put shared dotfiles, groups, bootstrap hooks and directories in
`unix/home/.config/mise/conf.d/dotfiles.toml`. Its model variables read
`data/models.json`. Neither file belongs in the Phase 1b COPY list that CI and
lock-step sync use to decide when to rebuild. In a fragment, anchor asset sources
at `{{ mise_config_dir }}/assets/` because relative paths start at the fragment.
