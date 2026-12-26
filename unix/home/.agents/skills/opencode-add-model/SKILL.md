---
name: opencode-add-model
description: Add any new model or endpoint from a provider/integration into the OpenCode V2 config correctly on the first try — research the real model ID, base URL, auth env var, token limits, and capabilities; write a schema-valid `providers` entry into opencode.json; then verify (JSON parse, schema validation against opencode.ai/config.json, and a live `opencode run` test when the credential path allows). Use this skill whenever the user wants to install, add, wire up, register, or configure a model/endpoint in OpenCode — e.g. pastes a marketplace URL like https://build.nvidia.com/<publisher>/<model>, says "add model X from provider Y", "install this free endpoint", gives a bare provider/model ID, or an OpenAI-compatible endpoint URL — even if they never say "opencode" or "config" explicitly.
metadata:
  upstream-kind: original
---

# Add a model to the OpenCode config

Goal: turn any provider/integration model reference into a working, schema-valid entry in an
OpenCode V2 `opencode.json`, verified end to end. Do the research here instead of guessing field
names — OpenCode V2 rejects unknown fields (`additionalProperties: false`) and model IDs are
case-sensitive, so the details matter. Read `references/v2-provider-config.md` before editing.

## 0. Inputs and target

- Accepted input forms: a marketplace/product URL (e.g. `https://build.nvidia.com/<publisher>/<model>`),
  a bare `provider/model` ID, a models.dev catalog entry, or a generic OpenAI-compatible endpoint
  (`baseURL` + model name + env var).
- Target config: default `~/.config/opencode/opencode.json` (global). If the user names another
  file or says "in this project", use that path.
- **Managed repos (e.g. dotfiles-v2)**: the live config is either a `merge = true` file rendered
  from the managed mise config directory (`assets/opencode/common.json`, deployed by
  `mise dot apply`) or a symlink into a checkout. Check `mise dot status --json` or
  `readlink -f ~/.config/opencode/opencode.json` first:
  - Edit the managed source (`assets/opencode/common.json` under the mise config directory)
    **in the current checkout/worktree**, never only the live `~/.config/opencode/opencode.json`
    and never in a different (main) checkout. A worktree must not write to the main checkout.
  - After merging/landing, deploy with `mise -C ~ dot apply`.
  - Do the same-PR mirror work described in the managed-repo checklist below (docs, config test,
    fnox secret/proxy rule) instead of only editing `opencode.json`.
- Preserve all unrelated settings and the `$schema` line. If the user says "just show me" /
  "dry run", print the snippet and stop before editing.

## 1. Research (fetch, don't guess)

Fetch in parallel and record which route gave each fact:

- The model's source page / API reference (for `build.nvidia.com`, also `<url>/apireference.md`):
  exact case-sensitive model ID, `baseURL`, auth env var, context length, max output tokens, tool
  support, reasoning support/effort levels, input modalities.
- The provider's catalog API or gateway `llms.txt` when it publishes one. Not every provider is on
  models.dev or has an NVIDIA-style API reference; a gateway's `llms.txt`/platform docs are the
  fallback for base URL, `<slug>:free`-style suffixes and endpoint surface (`/v1/chat/completions`
  vs `/v1/responses`).
- models.dev (site search, not the multi-MB `api.json`): is `provider/model` already in the
  catalog? If yes and the provider is already connected, you may not need a custom `models` entry
  at all — report the selector and required env var.
- OpenCode V2 docs as needed: `https://opencode.ai/docs/models/`, `/docs/providers/`,
  `/docs/config/`, `/docs/migrate-v1/`, and the schema `https://opencode.ai/config.json`.

## 2. Map to the V2 shape

Write under `providers.<providerID>` (plural — the singular `provider` key is deprecated V1).

- `package`: pick the runtime **surface** from the API the endpoint actually serves, e.g.
  `@opencode/ai/providers/openai-compatible` (chat completions),
  `@opencode/ai/providers/openai-compatible/responses` (when the gateway serves `/v1/responses`),
  or a native `@opencode/ai/providers/{openai,anthropic,google,...}` package. Never put a bare
  `@ai-sdk/*` in `providers` — in V2 AI SDK packages need the `aisdk:` prefix; bare `@ai-sdk/*`
  only works as V1 `npm:` under the deprecated `provider` key. Match the surface to evidence, not
  habit.
- Credentials: `env: ["ENV_VAR_NAME"]` on the provider and/or
  `settings.apiKey: "{env:ENV_VAR_NAME}"`. Never write a literal secret into the file. An unset
  env var substitutes as an empty string; see §3 for how the value is actually delivered.
- `settings.baseURL`: the endpoint from the API reference (include `/v1` for OpenAI-compatible
  APIs). `settings` is package-specific; only fields the selected package supports take effect.
- Model entry: use the exact provider-side model ID (case-sensitive) as the map key. **Colons are
  part of an ID** (`gpt-6.3-astra:free`, `gemma3:4b`); only `#` separates a variant
  (`provider/model#high`), and a model ID may not contain `#`. Only use an alias key + `modelID`
  when you deliberately want a friendlier selector.
- Valid model fields: `modelID`, `name`, `family`, `type`, `releaseDate`, `package`, `settings`,
  `headers`, `body`, `capabilities`, `compatibility`, `variants`, `cost`, `limit`, `disabled`.
- `capabilities`: `{ tools, input: ["text","image","pdf",...], output: [...], freeform,
  reasoning: { supported, toggle, effort: [...], budget: {min,max} } }`.
  - `reasoning: { supported: true }` **without** `effort` is valid: it adds no variant. Do not copy
    another provider's `effort` levels or `settings.reasoningEffort` unless the endpoint documents
    them. `effort` levels become `#variant`s; `toggle` adds a `none` variant.
- `limit: { context, input, output }`: clamp `limit.output` to the endpoint's `max_tokens` cap.
- Never write `id`, `contextWindow`, or `maxTokens` at model level: the schema rejects them (or the
  runtime drops them with a warning). Mapping: `id` → `modelID`, `contextWindow` → `limit.context`,
  `maxTokens` → `limit.output`.
- Keep each provider/model entry entirely in V2 shape; don't mix V1 fields (`npm`, `options`,
  `modalities`, model-level `reasoning`) into a `providers` entry.
- `compatibility` is usually unnecessary: `max_tokens`/`max_completion_tokens` and
  `reasoning`/`reasoning_content`/`reasoning_text` are auto-detected for the common
  DeepSeek/Moonshot/Together/Z.AI/Cerebras shapes.

## 3. Credentials: env-injected vs proxy-only

`opencode.json` always declares `env` + `apiKey: "{env:VAR}"` for a custom provider — that is
OpenCode's provider contract, **not** a promise that fnox (or any secret manager) exports `VAR`.
There are two delivery patterns:

- **Env-injected**: the secret manager exports the variable to child processes (in dotfiles-v2,
  fnox `env = "exec"`).
- **Proxy-only**: the secret stays `env = false`; a fnox `[proxy]` rule injects the authorization
  header for the API domain at request time. The variable is never in the environment, and the
  provider is still available because availability is config-defined.

Rules:

- Never flip a proxy-only secret to `env = "exec"` (or vice versa) without the owner's explicit
  decision. In dotfiles-v2 model keys default to proxy-only like `NVIDIA_API_KEY`.
- In dotfiles-v2, check the `[proxy]` rules for the API domain before adding one; **never add a
  duplicate rule** (search the whole `rules = [...]` list), then run `fnox doctor`.
- Never echo a secret value; verify with value-free commands (`fnox list --sources`,
  `fnox env --describe`, `fnox doctor`).

## 4. Edit the config

- Read the target file. Find or create the `providers` object; merge into that provider's `models`
  map (add the key, or update it in place if it exists). If the provider block already exists in V2
  form, keep its `package`/`settings`/`env` and only touch what changed. If the provider only exists
  under deprecated singular `provider`, still write the new entry under `providers` (the two
  top-level keys may coexist).
- Use exact-match edits; preserve formatting and every unrelated key.

## 5. Verify, in order

1. `python3 <skill-dir>/scripts/validate_config.py <config> --expect <provider>/<model>` — parses
   the file (JSONC comments and trailing commas included), schema-validates it against
   `https://opencode.ai/config.json`, and checks the entry exists. Prints an install hint if
   `jsonschema`/`referencing` is missing. (Plain `python3 -m json.tool` fails on JSONC.)
2. Selectability: with the target config visible to the project,
   `opencode --standalone models | grep <provider>/` must list the model. Do this **before** a
   request test: a request can fail for reasons unrelated to config.
3. Live request test through the **credential path**, not shell-env presence:
   - There is no `--config` flag; the supported override is a project-level `opencode.json` in the
     working directory (it merges over global). When the target config is not the live config,
     copy just the provider block into a scratch directory's `opencode.json` and run there.
   - Make the smoke test **tool-free**: run it in an empty scratch directory whose project
     config also denies tools
     (`"permissions": [{ "action": "tool.use", "resource": "*", "effect": "deny" }]`) and do not
     pass `--auto`, so a misconfigured endpoint cannot read or modify files.
   - Env-injected: `opencode --standalone run --archived --model <provider>/<model>
     "Reply with exactly the word: OK"`.
   - Proxy-only: run the same command inside the secret manager's proxy, e.g.
     `fnox --non-interactive proxy run -- opencode --standalone run --archived --model ...`.
   - Do **not** gate the test on `[ -n "$VAR" ]`: a proxy-only key is never in the shell env by
     design. HTTP 429 (free tier) is a documented skip: report "live unverified", never a pass.
     Never print the key in failures.
4. After saving, `tail` `~/.local/share/opencode/log/opencode.log` for new config warnings
   (unsupported/dropped fields). Config auto-reloads on save; when you edited a managed source
   behind a symlink, a running session may need `/reload` (or `opencode reload`). Never tell the
   user to restart OpenCode.

## 6. Report

Tell the user: the selector `provider/model` (plus `#variant`s), the limits you set, which file was
written, each verification result (validated / listed / live OK / live unverified-skip with the
reason), the credential delivery pattern (env-injected or proxy-only), and which env var name
OpenCode references. If the model was already in the catalog, say no entry was needed.

## Managed-repo checklist (conditional)

Run this when the config is mise-managed in a dotfiles-style repo (e.g. dotfiles-v2):

- [ ] Edit the managed source in the current worktree; never the live symlink target in another
      checkout.
- [ ] Mirror the precedent provider in the same PR: a docs paragraph (`docs/harness-config.md`),
      a config test (`tests/test_opencode_config.py`, with the `altitude-ok:` comment the repo
      requires for static artifact checks), and the fnox secret/proxy rule.
- [ ] Add or extend the model-availability doctor check that asserts the config declares the
      model and probes `opencode --standalone models` (advisory outside CI/repo scope, like `experiential-model-available`).
- [ ] New skills: register the skill in the `agents-skills` dotfile group (explicit entry; the
      group excludes `*`) and declare `metadata.upstream-kind` frontmatter; then run
      `mise run skills:audit` and the skill doctor check.
- [ ] Run the repo's doctor/hk checks and ship through its PR workflow (Stage 1/Stage 2 reviews,
      receipts, `pr:ship`); never push a managed-config change directly.

## Common misinterpretations (do not repeat)

- `env: ["X"]` in `opencode.json` ≠ fnox exports `X`. Proxy-only is intentional; don't "fix" it.
- Don't split `gpt-6.3-astra:free` on `:`; the whole string is the model ID.
- `reasoning: { supported: true }` alone is valid; don't invent effort levels or
  `reasoningEffort` settings.
- Choose the `/responses` surface only when the gateway serves `/v1/responses`.
- Edit the managed source in the current worktree; the live path may point at another checkout.
- A 429 is a skip, not a pass: record the live test as unverified.

## Test cases

`evals/` contains runnable cases (scratch config target, so they never touch the real global
config). To run one manually: copy `evals/fixtures/opencode.fixture.json` (credential-free) into a
private temp dir (`mktemp -d`), then follow this SKILL.md against `evals/<case>/prompt.md` and
remove the temp dir when done.
