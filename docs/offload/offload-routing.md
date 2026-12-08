# Compute offload routing

`mise run compute:offload` moves a secret-scanned job to the first available free
compute target. It reuses the shipped offload smokes' patterns
([Colab](colab.md), [GCP](gcp.md), [Kaggle](kaggle.md), [Modal](modal.md),
[Oracle](oracle.md), [AMD](amd.md), [Codex Cloud](codex-cloud.md)) and implements its
own parameterized Colab/Kaggle lifecycles generalized from
`tools/offload/{colab,kaggle}_smoke.py`; GCP, Modal, Oracle, AMD and Codex Cloud
execution stay in those smoke tasks.

```sh
# Dry-run (default): evaluate the ladder, print target + would-be output path.
mise run compute:offload --kind tests --payload-cmd 'python3 -m pytest tests/ -q'

# Execute on the first available target; captured output lands in --out.
mise run compute:offload --kind batch --payload-file job.py --out job.log --yes

# Per-service access rows (also the warn-only doctor check `offload-access`).
mise run doctor:explain offload-access
```

Payloads are refused before any probe when they contain a private-key header, a
token/API-key shape, a JWT or bearer token, a literal secret assignment, an
environment dump or a credential-variable reference, a base64 decode, or a
private home path; the refusal names the category only. A `--payload-file`
ending in `.py` runs with the target's `python3` (on `pc`, the mise-managed
Python); other payloads run through `bash`. `--yes` is required for
remote execution and `--timeout-seconds` bounds every job (1–3600). This router
never starts paid resources: the GCP burst VM, Modal, Oracle and AMD paths stay
behind their existing `offload:*` smoke tasks, and paid API work stays under
`mise run api:run` and the caps in `unix/home/.config/mise/assets/api/caps.toml`
(the `google` pool cap is $10/mo and owner-only to change).

## Target ladder

| Service | Gate | Best work | Command |
|---|---|---|---|
| `pc` (owner workstation, SSH) | SSH probe `ssh pc true` | CPU tests/builds, GPU smoke, anything needing the repo on disk | `mise run compute:offload --kind <tests\|build\|batch> … --yes` |
| GitHub Actions runners | `COMPUTE_OFFLOAD_GHA_WORKFLOW` names a workflow in `gh-dispatch-allowlist.json` | Fixed-input CI/review dispatches only; there is no arbitrary-payload workflow slot `[U]` | `~/.local/bin/dotfiles-sanctioned gh:dispatch` (fixed inputs) |
| Colab | `colab` CLI + local ADC; sessions probe, balance via `colab usage` | Isolated Python experiments, accelerator trials | Same `compute:offload` command — reached only when every earlier rung is unavailable (there is no `--target` flag); force Colab with `offload:colab:smoke` |
| Kaggle | `kaggle` CLI + credentials (`KAGGLE_API_TOKEN` via the `offload-kaggle` fnox profile, or `~/.kaggle/kaggle.json`) + `KAGGLE_USERNAME` (the profile supplies only the token); GPU/internet kernels also need one-time phone verification | Private offline CPU kernels, benchmark repeats | Same `compute:offload` command — reached only when every earlier rung is unavailable (there is no `--target` flag); force Kaggle with `offload:kaggle:smoke` |
| GCP `c4a` burst VM | Owner-claimed developer credits, billing account, budget alert; 1h lifetime | Short arm64 CPU builds/tests | `mise run offload:gcp:create`, then `offload:gcp:smoke` |
| Modal / Oracle / AMD | fnox profiles exist; workspace/compartment/credit/Droplet IDs unconfirmed `[U]` | Short GPU/CPU experiments per service smoke | `mise run offload:modal:smoke`, `offload:oracle:smoke`, `offload:amd:smoke` |

## Available now vs after human steps

Available now, no human gate:

- **`pc`**: verified live 2026-12-08 through `compute:offload` — 24 cores, `x86_64`,
  `nvidia-smi` sees a GTX 1660 SUPER (6 GB), and the probe arithmetic returned 55.
- **Colab sessions + balance**: `colab --auth adc sessions` lists sessions and
  `colab --auth adc usage` reports the compute-unit balance (both verified live
  2026-12-08); the doctor row includes the balance read at probe time.
- **Doctor rows**: `offload-access` reports every rung without hanging (6s probe
  timeouts, `[U]` when a probe cannot verify) and always exits 0. It currently uses
  the warn-only prose convention in its `mise.toml` description; when the doctor
  severity ledger lands it should gain a ledger entry there instead.

Needs an owner step first:

- **Colab balance confidence**: nothing to install; check headroom with
  `colab --auth adc usage` before long accelerator runs (spend is bounded by the
  AI Ultra allotment).
- **Kaggle login + phone verification**: authenticate through the `offload-kaggle`
  fnox profile (`kaggle-cli` skill) and set `KAGGLE_USERNAME` alongside it (the
  profile supplies only the token); phone verification at kaggle.com/settings is
  required before GPU or internet-enabled kernels. CPU private kernels run without it.
- **GCP credits**: claim at `me.developers.google.com/benefits`; verify the credit is
  unexpired and covers `c4a` before `offload:gcp:create` (see [gcp.md](gcp.md)).
- **Modal / Oracle / AMD activation**: confirm workspace credits, compartment/quota
  and Droplet/team IDs, then run the matching smoke once.
- **Gemini API work** is not compute offload: it runs under `api:run --pool google`
  within the $10/mo cap (see [../api-credits.md](../api-credits.md)).

## Notes

- There is no `--target` selection flag: the first available rung wins in ladder
  order. To force a specific service, run its smoke task (`offload:colab:smoke`,
  `offload:kaggle:smoke`).
- GHA public runners are free for this public repository, but `gh:dispatch` accepts
  only fixed allowlist inputs on `main`; routing arbitrary payloads through GHA
  needs a dedicated workflow with a payload slot, which does not exist yet `[U]`.
- Every rung executor stops or deletes what it started: Colab sessions require the
  explicit stop confirmation, and on unconfirmed teardown — including SIGTERM,
  which is converted so the stop is still attempted — the session directory is
  preserved with recovery commands; Kaggle kernels are deleted best-effort with
  the manual recovery command printed on failure (the shipped smoke hardening).
- Routing tests use a fake runner and never touch the network:
  `tests/test_compute_offload.py`.
