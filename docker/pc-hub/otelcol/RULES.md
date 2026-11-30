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

2. `transform/secrets` (OTTL, `error_mode: propagate`) covers what the redaction processor skips:
   - nested map and list attribute values (flattened first, so the stored shape becomes dotted keys);
   - attribute keys;
   - map and list log bodies (a list body is wrapped into a map first);
   - span names, span status messages and span event names;
   - metric names and descriptions.

   It applies to resource, scope, span, span-event, log and data-point attributes.

The offline replay (`tests/fixtures/otel/replay.py`) seeds a unique synthetic secret on each of
these surfaces. It checks that the sink holds the marker and no raw secret.

### Rejected, not masked (otelcol-contrib v0.166.0)

OTTL can read `span.links` and `datapoint.exemplars` but cannot rewrite them; setting an empty
slice fails at runtime. So `filter/unmaskable` drops the whole record instead:

- spans that carry links;
- data points that carry exemplars.

The replay confirms both carriers are absent at the sink. A producer that relies on links or
exemplars loses those records until a maskable path exists.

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
