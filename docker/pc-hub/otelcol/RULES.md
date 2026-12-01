# pc Hub collector secret-masking rules

The collector in `config.yaml` masks any string that matches one of the regexes below with
`[REDACTED-SECRET]`. Each regex is copied verbatim from
[gitleaks](https://github.com/gitleaks/gitleaks) v8.30.1, commit `83d9cd684c87d95d656c1458ef04895a7f1cbd8e`, file
`config/gitleaks.toml` (MIT license; see `NOTICE`). Nothing is fetched at runtime.

## Selected rules

Chosen for high confidence and for the credentials this owner actually holds (cloud, GitHub, AI
providers, package registries, chat webhooks, private keys).

| gitleaks rule id | Description |
|---|---|
| `private-key` | Identified a Private Key, which may compromise cryptographic security and sensitive data encryption. |
| `aws-access-token` | Identified a pattern that may indicate AWS credentials, risking unauthorized cloud resource access and data breaches on AWS platforms. |
| `github-pat` | Uncovered a GitHub Personal Access Token, potentially leading to unauthorized repository access and sensitive content exposure. |
| `github-fine-grained-pat` | Found a GitHub Fine-Grained Personal Access Token, risking unauthorized repository access and code manipulation. |
| `github-oauth` | Discovered a GitHub OAuth Access Token, posing a risk of compromised GitHub account integrations and data leaks. |
| `github-app-token` | Identified a GitHub App Token, which may compromise GitHub application integrations and source code security. |
| `github-refresh-token` | Detected a GitHub Refresh Token, which could allow prolonged unauthorized access to GitHub services. |
| `gitlab-pat` | Identified a GitLab Personal Access Token, risking unauthorized access to GitLab repositories and codebase exposure. |
| `slack-bot-token` | Identified a Slack Bot token, which may compromise bot integrations and communication channel security. |
| `slack-user-token` | Found a Slack User token, posing a risk of unauthorized user impersonation and data access within Slack workspaces. |
| `slack-app-token` | Detected a Slack App-level token, risking unauthorized access to Slack applications and workspace data. |
| `slack-webhook-url` | Discovered a Slack Webhook, which could lead to unauthorized message posting and data leakage in Slack channels. |
| `openai-api-key` | Found an OpenAI API Key, posing a risk of unauthorized access to AI services and data manipulation. |
| `anthropic-api-key` | Identified an Anthropic API Key, which may compromise AI assistant integrations and expose sensitive data to unauthorized access. |
| `anthropic-admin-api-key` | Detected an Anthropic Admin API Key, risking unauthorized access to administrative functions and sensitive AI model configurations. |
| `stripe-access-token` | Found a Stripe Access Token, posing a risk to payment processing services and sensitive financial data. |
| `gcp-api-key` | Uncovered a GCP API key, which could lead to unauthorized access to Google Cloud services and data breaches. |
| `npm-access-token` | Uncovered an npm access token, potentially compromising package management and code repository access. |
| `pypi-upload-token` | Discovered a PyPI upload token, potentially compromising Python package distribution and repository integrity. |
| `huggingface-access-token` | Discovered a Hugging Face Access token, which could lead to unauthorized access to AI models and sensitive data. |
| `doppler-api-token` | Discovered a Doppler API token, posing a risk to environment and secrets management security. |
| `sendgrid-api-token` | Detected a SendGrid API token, posing a risk of unauthorized email service operations and data exposure. |
| `digitalocean-pat` | Discovered a DigitalOcean Personal Access Token, posing a threat to cloud infrastructure security and data privacy. |
| `jwt` | Uncovered a JSON Web Token, which may lead to unauthorized access to web applications and sensitive user data. |

## Where masking applies

`config.yaml` is generated from `gitleaks-subset.json` by `pc_hub.config.render_otelcol_config()`.
Two stages use the same regexes:

1. `redaction/secrets` masks top-level attribute values and string log bodies.

2. `transform/secrets` (OTTL, `error_mode: propagate`) masks every other free-text field. It uses
   one explicit OTTL `context:` per OTLP level (resource, scope, span, span event, log, metric,
   data point, exemplar). Statements without a context all run in the lowest context any of them
   names, so a span with no events used to skip every span statement; explicit contexts remove that.

`filter/unmaskable` then rejects what cannot be masked (see "Rejected, not masked").

### Coverage matrix (otelcol-contrib v0.166.0)

Every row is proven per record by `tests/fixtures/otel/replay.py` (one OTLP request per case, a unique
scope name per case, JSON and protobuf ingress; the stored record must equal the expected record field
by field, so the masked value and every retained control are asserted, not only the absence of a
secret). Case ids below are the `mask_cases.py` ids with the signal letter `t`, `l` or `m`.

| OTLP field | Signals | How it is masked | Replay case |
| --- | --- | --- | --- |
| resource attribute values | t l m | redaction; map values after flatten | `res-attr-value`, `res-attr-nested` |
| resource attribute keys | t l m | `replace_all_patterns` key mode | `res-attr-key` |
| resource schema URL | t l m | `replace_pattern` | `res-schema-url` |
| scope name | t l m | `replace_pattern` | `scope-name` |
| scope version | t l m | `replace_pattern` | `scope-version` |
| scope schema URL | t l m | `replace_pattern` | `scope-schema-url` |
| scope attribute values and keys | t l m | as resource attributes | `scope-attr-value`, `scope-attr-key` |
| span, log, data-point attribute values | t l m | redaction; nested maps and lists flattened (list `k` becomes `k`, `k.0`, `k.1`), every element masked | `leaf-attr-value`, `leaf-attr-nested`, `leaf-attr-list` |
| span, log, data-point attribute keys | t l m | key mode, including the reserved `redaction.masked.keys` key | `leaf-attr-key`, `leaf-attr-reserved-key` |
| attribute value ending a token at `,` or `)` | t l m | collector suffix compatibility (npm, jwt) | `leaf-attr-jwt-comma` |
| span name | t | `replace_pattern` | `t-name` |
| span trace state | t | `replace_pattern` | `t-trace-state` |
| span status message | t | `replace_pattern` | `t-status-message` |
| span event name | t | `replace_pattern` | `t-event-name` |
| span event attributes (values, keys, nested) | t | as attributes | `t-event-attr-value`, `t-event-attr-key`, `t-event-attr-nested` |
| log body, string | l | redaction (including multi-line PEM) | `l-body-string`, `l-body-pem` |
| log body, map (values and keys) | l | flatten, then value and key masking | `l-body-map`, `l-body-map-key` |
| log body, list | l | wrapped into `{items: [...]}`, then flattened as a map | `l-body-list` |
| log body, bytes | l | decoded as UTF-8 (invalid bytes become U+FFFD), then masked as a string | `l-body-bytes`, `l-body-bytes-binary` |
| log body, absent | l | left alone by the bytes elimination (no body is stored as no body) | `l-body-absent` |
| log severity text | l | `replace_pattern` | `l-severity-text` |
| log event name | l | `replace_pattern` | `l-event-name` |
| metric name | m | `replace_pattern` | `m-name` |
| metric description | m | `replace_pattern` | `m-description` |
| metric unit | m | `replace_pattern` | `m-unit` |
| metric metadata (values and keys) | m | map masking | `m-metadata-value`, `m-metadata-key` |
| exemplar filtered attributes (values, keys, nested) | m | explicit `exemplar` context, map masking | `m-exemplar-value`, `m-exemplar-key`, `m-exemplar-nested` |

The exemplar drop that earlier versions applied is gone: the OTTL `exemplar` context reads and
rewrites `exemplar.filtered_attributes`, so exemplars are kept and masked.

### Rejected, not masked

| Field | Why it cannot be masked | Policy |
| --- | --- | --- |
| span links (link attributes, link trace state) | the OTTL span context exposes only the link count; link content is unreadable and the slice cannot be reset (setting an empty slice fails at runtime) | `filter/unmaskable` drops the span (`Len(span.links) > 0`); the replay counts it (`span-links`) and requires a sibling span of the same request to be stored |
| masked-key collisions (see below) | storing the item would silently lose one of the two values | filtered out (exemplars keep only the flag); counted as `key-collision` |

A request that carries a dropped item still answers 200; the replay tells a drop from a failed OTLP
request by asserting every request's status and that the sibling record of the same request arrived.

### `bytesValue`: log body covered, attribute keys still open

Tracked as dotfiles-v2 #313 (linked from #285); upstream request:
open-telemetry/opentelemetry-collector-contrib#53778 (scan `bytesValue` as decoded text in the
`redaction` processor).

- **Log body: covered.** OTTL has no `IsBytes`, so `transform/secrets` detects bytes by elimination
  (a non-nil body that is not a string, int, double, bool, map or list), decodes it with
  `Decode(log.body, "utf-8")`, and masks the resulting string with the same regex as every other text
  field. The record is stored, never dropped (D3, D8). The replay covers a bytes body holding a
  synthetic token (`l-body-bytes`) and a non-UTF-8 binary body (`l-body-bytes-binary`), in both the
  JSON and protobuf variants. The decode runs inside `transform/secrets` rather than before
  `redaction/secrets` because `redaction/secrets` skips bytes and the transform already carries the
  masking regex; no extra processor or pipeline reorder is needed.
- **Accepted shape change:** a bytes body is stored as a string (like flatten, a documented shape
  change). Bytes that are not valid UTF-8 decode lossily: each invalid byte becomes U+FFFD, so
  binary payloads lose their exact bytes but cannot carry a readable secret.
- **Attribute keys and nested body members: still open.** OTTL cannot iterate a map by value type, so a `bytesValue` under an
  unexpected attribute key, or nested inside a map or list log body (resource, scope, span, event, log, metric, data point, exemplar) is stored
  unmasked. No instrumentation we deploy emits bytes attributes (Claude Code, Codex and agy telemetry
  are strings and numbers). Remediation: wave 2+ qualification inventories each producer's attribute
  keys and adds a decode-then-mask statement per key seen with bytes, or #53778 lands upstream.

### Key collisions

Flattening nested maps can make two keys equal (`a.b` next to `a: {b: ...}`), and masking a key can
make two keys equal (two keys that each contain a different secret both become `...[REDACTED-SECRET]`).

- Flatten uses `resolveConflicts=true`: both values survive, the nested one under a numeric suffix
  (`a.b` and `a.b.0`). Nothing is overwritten before backend projection.
- Key masking would overwrite one of the two. The transform records the map length before key
  masking and, if it shrank, sets `pc_hub.mask_collision: true` on that map. `filter/unmaskable` then
  drops the span, log record, metric or data point (the span event only, for event attributes). A
  merged exemplar is replaced with `{pc_hub.mask_collision: true}` because exemplars cannot be
  filtered singly. Collisions are rejected and counted, never silently merged.

### D3 reconciliation

Decision D3 is: store new fields; mask only secret-shaped values. Every row above masks only values
that match a reviewed gitleaks regex; all other values are stored unchanged (the replay asserts the
retained controls). The deliberate exceptions to "store everything" are:

1. Attribute keys are masked when the key itself is secret-shaped (a key is a value an application
   chose).
2. Span links are dropped (not maskable); this is a counted loss, not a mask.
3. Masked-key collisions are dropped or flagged (above): keeping the item would lose data silently.
4. Shape changes that are not masks: nested maps and lists are flattened to dotted keys, a list log
   body is stored as `{items...}`, and a merged exemplar is replaced by the collision flag. Values are
   preserved (never overwritten), but the attribute shape differs from the sender's. A `bytesValue` log body is stored as a string (decoded as
   UTF-8; invalid bytes become U+FFFD, so binary payloads are lossy).
5. A bytes log body is decoded to text (invalid UTF-8 becomes U+FFFD) and then masked, a shape change
   rather than a drop. `bytesValue` under attribute keys or nested in a map or list body is the one gap that stores a possible secret
   unmasked (#313, open-telemetry/opentelemetry-collector-contrib#53778).

The collision flag `pc_hub.mask_collision` is reserved: a sender that sets an attribute with that name
gets its own item dropped and counted. That is a self-inflicted drop only; it cannot affect other
senders' data beyond the resource or scope the sender itself supplied.

The replay also asserts the pass-through side of D3: a short lookalike (`gh` plus `p_short`) and
ordinary values are stored unchanged.

## What does not carry over from gitleaks

- **Detection behaviour:** `secretGroup`, `keywords`, `entropy`, path conditions and allowlists are
  scanner features. The collector masks the **whole** regex match, including any delimiter
  characters the gitleaks pattern consumes around the secret.
- **Over-masking:** without entropy gates some rules (for example `aws-access-token`) can mask
  high-entropy strings that only resemble secrets. That is acceptable: the direction is safe.

## Updating

1. Bump the commit in `gitleaks-subset.json`, and copy the changed regexes from the pinned
   `gitleaks.toml`.
2. Regenerate `config.yaml` with `render_otelcol_config()`, then run `hk fix -S ryl-format`.
   `tests/test_pc_hub.py` fails on drift.
3. Review the diff, then update `OTELCOL_CONFIG_SHA256` in `lib/pc_hub/config.py`.
4. Run the replay.

Review upstream changes at each collector or gitleaks bump, and monthly.
