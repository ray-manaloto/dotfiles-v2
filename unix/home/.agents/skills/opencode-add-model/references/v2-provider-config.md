# OpenCode V2 provider/model config cheat sheet

Source of truth: <https://opencode.ai/docs/> (V2), schema at <https://opencode.ai/config.json>.
Distilled here so you don't re-read the docs every time; re-verify against the live docs when a
fact is load-bearing.

## Selector syntax

- `provider/model` with optional `#variant`. The provider ends at the first `/`; the model part may
  contain more `/`. IDs are **case-sensitive**.
- A model ID may contain `:` (e.g. `gpt-6.3-astra:free`, `gemma3:4b`) but **not `#`**; `#` always
  starts a variant (`provider/model#high`).
- Root/agent/command `model` fields accept `"provider/model#variant"` or
  `{ "providerID": ..., "model": ... }`. The root default does not retain a variant.

## Config locations and precedence

Lowest to highest: global `~/.config/opencode/opencode.json(c)`, project `opencode.json(c)` (from
the filesystem root down to the cwd, direct files first then `.opencode/` files), system
`/etc/opencode` (macOS `/Library/Application Support/opencode`), managed preferences/policies.
There is no `--config` flag: to test a non-live config, put it in a scratch project directory and
run there.

## V1 → V2 field mapping (the traps)

| V1 (deprecated singular `provider`) | V2 (use `providers`) |
| --- | --- |
| `provider` (top-level key) | `providers` |
| `npm: "@ai-sdk/openai-compatible"` | `package: "aisdk:@ai-sdk/openai-compatible"` or native `"@opencode/ai/providers/openai-compatible"` — never a bare `@ai-sdk/*` in `providers` |
| `options.baseURL` | `settings.baseURL` |
| `options.apiKey` | `settings.apiKey: "{env:VAR}"` and/or provider-level `env: ["VAR"]` |
| model `id` | `modelID` (only needed when the map key is an alias) |
| `contextWindow` / `maxTokens` | **not valid at all** → `limit: { context, output }` |
| `tool_call` / `modalities` | `capabilities: { tools, input, output }` |
| model-level `reasoning` | `capabilities.reasoning: { supported, effort, ... }` |
| `variants` object `{ "high": {...} }` | `variants` array `[ { "id": "high", "settings": {...} } ]` |

Schema has `additionalProperties: false` on provider and model entries: unknown fields are schema
errors and are dropped with a runtime warning. Don't mix V1 and V2 fields inside one provider or
model entry.

## Valid shapes

Provider: `name`, `env: string[]`, `package`, `canonical`, `compatibility`, `settings`, `headers`,
`body`, `models`.

Model: `modelID`, `name`, `family`, `type`, `releaseDate`, `package`, `settings`, `headers`,
`body`, `capabilities`, `compatibility`, `variants`, `cost`, `limit`, `disabled`.

`capabilities`: `{ tools: bool, input: [...], output: [...], freeform: [...],
reasoning: { supported, toggle, effort: [...], budget: {min,max} } }`.

Reasoning semantics: `supported: false`, or `true` without controls, adds no variants; `toggle`
adds a `none` variant; `effort` levels become `#variant`s (`default` keeps the provider default and
adds no variant); `budget` is ignored when `effort` is set.

Native packages include `@opencode/ai/providers/openai-compatible` (chat),
`@opencode/ai/providers/openai-compatible/responses` (Responses API), `/openai`, `/openai/responses`,
`/anthropic`, `/google`, `/openrouter`, `/xai`, `/azure`, `/amazon-bedrock`, etc. (see
/docs/providers/#packages). Pick the surface the endpoint actually serves.

Env substitution in any string: `{env:VAR_NAME}` (unset → empty string), `{file:path}`.

## Compatibility auto-detection (usually set nothing)

- `max_tokens` vs `max_completion_tokens`: auto-detected for DeepSeek, **Moonshot**, Together AI,
  Z.AI, Cerebras model IDs (`compatibility.maxTokensField` overrides).
- Reasoning field: `reasoning`, `reasoning_content`, `reasoning_text` recognized on OpenAI Chat
  (`compatibility.reasoningField` overrides).

## Limits reality checks

- Always read the endpoint's own API reference for the `max_tokens` **maximum** and clamp
  `limit.output` to it (e.g. some NIM endpoints cap at 65536 with default 16384).
- Context length comes from the model card / API reference (e.g. 1,048,576 for Kimi K3.1 Pro;
  256K for Kimi K2 Thinking).
- For a model not in the catalog, OpenCode falls back to 200k context / 32k output and text+image
  input; set accurate values when known.

## Known endpoints

| Provider | baseURL | Auth env var | Source page pattern |
| --- | --- | --- | --- |
| NVIDIA NIM (build.nvidia.com) | `https://integrate.api.nvidia.com/v1` | `NVIDIA_API_KEY` (dotfiles-v2: proxy-only) | `https://build.nvidia.com/<publisher>/<model>` + `/apireference.md` (exact `"model"` string, server url, max_tokens cap, reasoning_effort enum) |
| Experiential Labs | `https://api.experientiallabs.ai/v1` | `EXPERIENTIAL_API_KEY` (dotfiles-v2: proxy-only, `[proxy]` rule) | public catalog API + platform `llms.txt`; `gpt-6.3-astra:free` is the free-tier suffix of the slug; Responses surface |
| Meta Model API | `https://api.meta.ai/v1` | `MUSE_API_KEY` (dotfiles-v2: env-injected) | provider docs; Responses surface; declares effort variants |
| OpenRouter | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | native provider, models referenced by full ID `openrouter/<org>/<model>` |

## Credential delivery (dotfiles-v2)

`opencode.json` always declares `env` + `apiKey: "{env:VAR}"`; that is OpenCode's provider contract,
not an fnox export promise. Env-injected secrets use fnox `env = "exec"`; proxy-only secrets stay
`env = false` with a `[proxy]` rule (`{ secret, domain, header }`) that injects the header at request
time. Never flip between the two without the owner's decision, and never duplicate a proxy rule.

## Verification commands

```sh
# validator parses JSONC (comments + trailing commas) too — use it instead of json.tool:
SKILL=~/.agents/skills/opencode-add-model
python3 "$SKILL/scripts/validate_config.py" ~/.config/opencode/opencode.json --expect nvidia/moonshotai/kimi-k3.1-pro
# selectability first (from a dir where the provider config is visible):
opencode --standalone models | grep '<provider>/'
# live test, env-injected (only when the secret manager exports the key into this shell;
# dotfiles-v2 example: meta/MUSE_API_KEY):
opencode --standalone run --archived --auto --model meta/muse-spark-1.3 "Reply with exactly the word: OK"
# live test, proxy-only (never gate on shell env; dotfiles-v2 examples: nvidia, experiential):
fnox --non-interactive proxy run -- opencode --standalone run --archived --auto --model experiential/gpt-6.3-astra:free "Reply with exactly the word: OK"
# config auto-reloads on save; watch for warnings:
tail -n 200 ~/.local/share/opencode/log/opencode.log | grep -i -E "warn|unsupported|deprecated"
```

A 429 from a free tier is a skip: report "live unverified", never a pass.

The validator never touches the network: the OpenCode and models.dev schemas are vendored under
`references/schemas/`; `--refresh-schema` is the explicit opt-in that re-fetches and rewrites them.
