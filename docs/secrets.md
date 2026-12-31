# Guest secrets: hosts mint, guests get leases

`agents:secrets-write` on pc or the Mac host mints a one-hour GitHub App lease for each
registered repository. Each container or Tart VM mounts its own folder read-only. The lead's
`pr:finish` uses this lease through the same `gh` wrapper as `pr:ship`. The signing key and
Doppler access stay with the writer. The lease lives outside the image and checkout.

`gh-pr-finish-auth` in `mise doctor project` checks that the lease covers just the registered
repository and that `ray-manaloto-agents[bot]` can read its pull requests. It names the
credential source. The ready table requires this check to pass. GitHub evaluates merge
permission and branch rules when the lead requests a merge.

## Host side <!-- env-policy: ok credential-delivery docs split by where the secret lives -->

- **Source of values:** Doppler project `agent-containers`, config `prd`. It holds only what guests
  may receive: `AGENTS_APP_CLIENT_ID`, `AGENTS_APP_PRIVATE_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`,
  `AGY_OAUTH_TOKEN_JSON` and `PRIVATE_PATTERNS_TXT` (the leak-gate list of owner-private names, one regex per line). Each host reads it with its own read-only service token
  (`mac-host-agents`, `pc-host-agents`) kept in `~/.config/fnox/doppler-agents.env` (0600), so one
  host can be revoked alone.
- **fnox profile:** `unix/home/.config/fnox/agents.toml`, profile `agents`, always used with
  `--no-defaults`. Its `github-app` leases (App `ray-manaloto-agents`) mint 1-hour installation
  tokens limited to one repository each. Add a `[leases.gh-<repo>]` table when a new repository
  gets guests. Every lease requests the same permissions (`contents`, `pull_requests`, `workflows` and `issues` write,
  `actions`, `checks` and `statuses` read). GitHub mints exactly the requested set, so a grant the App and installation add stays
  unused until every table requests it. The `guest-lease-permissions` check keeps the tables identical
  (`mise doctor project`) and compares them with the installation and the App (`mise run doctor:online`). A strict, rule-less `[proxy]` keeps the file inert under `fnox proxy run`.
- **Writer:** `mise run agents:secrets-write` fills every registered folder under
  `~/.local/state/agent-secrets/<guest>/` with `gh-token`, `gh-token.env`, `claude-oauth-token`, `agy-oauth-token`,
  `git-identity`, `private-patterns` and `private-paths` (0600, atomic). `private-paths` holds the host account's
  home, `/Users/<user>/` and `/home/<user>/`: a guest's own home is the public image account, so its `privacy:scan`
  refuses these host paths instead and exits 2 when no file is delivered (#1115). After each mint it records the requested permissions in
  `gh-token.permissions.json` (not secret; fnox does not return the token's own permissions object).
  `doctor:online` compares that file with the declared set, then reads issues, Actions runs, check runs and commit statuses with the guest's own token. Every registered guest (including `proj-*` project containers, D324) gets `agy-oauth-token`; a missing `AGY_OAUTH_TOKEN_JSON` is logged and fails the guest's run while keeping any existing file. The writer skips a guest when `private-paths` and `agy-oauth-token` are present and both GitHub files match and are under 30 minutes old.
  `--out <dir>` writes elsewhere for side-by-side checks.
- **GitHub lease migration:** The writer publishes the same repository lease in the legacy raw
  `gh-token` and the keyed `gh-token.env`. Each file is replaced by rename with mode 0600.
  If a refresh stops between renames, the next run detects the mismatch even when both files
  are fresh. To refresh just GitHub credentials for one guest, run
  `mise run agents:secrets-write --only <guest> --github-only`. New guest readers use
  `gh-token.env`. During migration the guest gh wrapper falls back to a valid raw
  lease if the keyed file is absent or malformed and warns once per guest user.
  Remove this fallback together with the raw writer. During owner-coordinated activation, deploy the writer on the owning host first.
  Run the GitHub-only refresh for each registration and verify that `gh-token.env` is readable
  and nonempty through the existing guest mount before syncing that guest to the keyed reader.
  If publication or verification fails, keep that guest on its current revision.
  The raw writer can retire in a later change once `mise run doctor:guest-gh-lease-readers` reports
  zero raw-only consumers and accounts for every registered guest.
- **Schedule:** pc runs the `dev.mise.agents-secrets-timer.timer` systemd timer, which starts `dev.mise.agents-secrets.service` (`config.pc.toml`); the Mac host runs
  the `dev.mise.agents-secrets` LaunchAgent (`config.macos.toml`), both every 10 minutes. `pc:sync` also invokes `agents:secrets-write` right after bootstrap (bounded with `timeout -k 10 60`), and `container:up` / `container:sync` ensure the seed is present (bounded with SSH and command timeouts) and apply `env.sh` after bootstrap so guests need no interactive login shell. Apply with
  `pc:sync` and `host:services`.
- **Registration:** `container:up` and `vm:up` call `mise run agents:register <guest> <owner/repo>`,
  which prints the folder to mount. `--unregister` requires the expected repository and removes its registration and issued credential files.

## Guest side <!-- env-policy: ok credential-delivery docs split by where the secret lives -->

`/etc/profile.d/agent-secrets.sh` (containers) and `~/.config/agent-secrets/env.sh` read
`/run/agent-secrets` or, in the VM, `/Volumes/My Shared Files/agent-secrets`:

- `CLAUDE_CODE_OAUTH_TOKEN` is exported from `claude-oauth-token`.
- `gh-token.env` is never exported: it expires within the hour, and an exported copy would go stale in a
  long-running agent. The guest `gh` is a wrapper, `~/.config/agent-secrets/bin/gh`, put first on `PATH`
  (the image `PATH`, `/etc/profile.d/dotfiles-v2-env.sh`, and `env.sh` in the VM). It reads the file at
  each call and hands the token to the real gh in its environment only, never in argv. git reaches it
  through the managed `credential.https://github.com.helper = !"$HOME/.config/agent-secrets/bin/gh" auth git-credential`
  (by path, never a bare `gh`, which a mise task resolves to mise's own command-wrapper first). A configured
  guest requires its lease. To intentionally use a different token for one invocation, set both
  `DOTFILES_GH_TOKEN_OVERRIDE=1` and `GH_TOKEN` for that command. The guest Claude launcher requires
  the current mounted Claude login. Other commands can run while that login is unavailable.
  Per-project guests: [project-containers.md](project-containers.md).
- `pinact` (hk's pinact step) is the second lease reader. It reads `GITHUB_TOKEN` only, and without one it
  shares the 60 unauthenticated GitHub calls an hour of the whole pc address. `~/.config/agent-secrets/bin/pinact`
  asks the gh wrapper for its token (`gh auth token`), sets `GITHUB_TOKEN` in the real pinact's environment only,
  and refuses to run when that prints nothing. It asks with `DOTFILES_GH_REQUIRE_LEASE=1`, so the gh wrapper
  never answers with the real gh's stored login: pinact runs on the lease (or an explicit
  `DOTFILES_GH_TOKEN_OVERRIDE`) or not at all. The gh wrapper itself also refuses without a lease in any
  configured guest (`MISE_ENV` naming `container` or `vm`, or `container=docker`). `dotfiles-sanctioned` refuses
  every task that uses the lease in a guest whose lease folder is not mounted or whose gh wrapper is missing or not
  executable, before it fetches anything (#990). `release:tag` is exempt: it mints its own token. Container and VM configs declare
  `[wrappers.pinact]` and exclude its shim, and the `config-hygiene` check fails when any wrapper in
  `unix/home/.config/agent-secrets/bin` (except `claude`) lacks its `[dotfiles]` link, wrapper or shim exclusion.
- `private-patterns` is linked from `~/.config/agents/private-patterns.txt`, the path leak gates read (for
  example knowledge-base-v2 `prototype/ship.py`). `container:sync` and `container:up` run
  `tasks/lib/link-private-patterns.sh` in the guest, so no login shell is needed: it creates a missing link,
  leaves a correct one alone, replaces a stale or dangling one, and keeps a regular file. `env.sh` also creates
  the link at login when the path is free. The user-level doctor check `agent-private-patterns` reports a link
  that is missing, points elsewhere, is not mode 600 or is empty, without reading the patterns.
- `agy-oauth-token` is a seed delivered to every registered guest (including `proj-*` project containers and the VM, D324). `env.sh` serializes installation with a per-guest lock (`.agy-seed.lock`), stages the seed through a per-shell `mktemp` file, hashes the staged copy so token and `.agy-seed.sha256` always match, backs up any pre-existing unseeded `antigravity-oauth-token` (no `.agy-seed.sha256`) to `antigravity-oauth-token.pre-seed` (0600), and renames the seed to `~/.gemini/antigravity-cli/antigravity-oauth-token`
  (0600 in a 0700 folder) only when the guest has none or the seed changed, so agy keeps refreshing
  its own copy. Every guest exports `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` (closing headless Linux keyring fallback `#2802` and preventing macOS VM Keychain migration), and only during a seed install (never on steady-state shells) `env.sh` moves any leftover `antigravity-oauth-token-unified-session` and `antigravity-oauth-token-unified` files aside to `*.pre-seed` (never deleting them) so `agy 1.6.4`'s slotted token storage reads the seeded file. The `agy-login` row in `native-health` runs `agy login --status` on the Mac, containers and the VM (omitting the bare `pc` runtime host, D39/D120).
- `env.sh` also marks agy's onboarding cache (`~/.gemini/antigravity-cli/cache/onboarding.json`) complete,
  so a guest agy shows neither the theme picker nor the pre-ticked "Terms of Service & Data Use"
  screen (#1070). agy 1.6.1 has no setting or flag for either. It sets only the two flags, keeping every other
  key, through `/usr/bin/python3`, and falls back to a fixed three-key file when that is missing; each shell
  renames its own temp file into place. The data-sharing answer is saved with the Google
  account rather than in the guest (`/config` shows it as `Enable Telemetry`), so a guest keeps the account's
  choice instead of offering the ticked box again. Nothing in the guest sets or reads that value; it was off
  when this was checked on 2026-12-20. The user-level doctor check `agy-guest-onboarding` fails
  wherever an agent-secrets folder is mounted and the cache does not mark onboarding complete.

Lead-launched interactive agy tabs use the owner's seeded consumer OAuth login (D18).
Headless `agy -p` and `agy acp` mapper or judge loops remain prohibited.

## Owner gh login scopes

Every machine that keeps a stored owner `gh` login (the OS keyring login from `gh auth login`) holds the
scopes declared in `unix/home/.config/mise/assets/gh-scopes.json`: that file is the source of truth, and
the doctor checks `gh-scopes` and `gh-email-readable` (both run `mise run gh:login-check`) read it. The
required scopes are `repo`, `workflow` and `user:email`, plus one of `read:org`, `write:org` or `admin:org`.
Scopes needed on one machine only (`write:packages` for `tasks/deps/apt-mirror`) stay out of the list.
`gh-email-readable` is the capability probe: `gh api user/emails` returns a verified primary address; it
prints `verified=true` or `verified=false`, never the address. For an App lease, `gh-email-readable`
checks the bot's noreply identity and `gh-scopes` checks the requested contents and pull request
write permissions. Git transport uses the configured HTTPS helper for the lease. A GitHub Actions
workflow token has no stored user login to assess.

Granting an OAuth scope cannot be automated: GitHub needs one owner consent click (device flow). A failing
check prints the exact command built from the list, for example
`gh auth refresh -h github.com -s repo,workflow,user:email,read:org`; run it and approve. To change what
every machine requires, edit the JSON list in a PR; `maintenance:daily` runs the same task, so a narrowed
or expired login fails that day's run on every machine that keeps one, instead of during a merge.

## Owner-only steps

Creating host tokens or writing `agent-containers/prd` needs the owner's Doppler login
(`secret:set --owner`, scope `~/.local/state/doppler-owner`), which the `custom.doppler_owner` dcg
pack blocks for agents. The guard is best-effort command-line screening, not a sandbox: it blocks the
script path spelled with a glob, quote, variable, `//`, `/./` or `/../`, a `cd` into `tasks/secret`, a bare
`./set` or `bash set`, and any `usage_owner` in a command line (`read`, `export`, `${..:=}`, ...). dcg treats the arguments
of commands such as `printf`, `echo`, `git grep` and `git commit -m` as data, so `printf -v usage_owner`
alone is not caught (it does nothing unless the script then runs). Other spellings, such as a
command substitution holding the directory or an interpreter other than a shell, are not covered.
The rules are deliberately broad: a bare `./set` or `bash set` is blocked in any project, and so is
any command line (`sed`, `awk`, `grep`, ...) that contains the word `usage_owner`;
write that word into commit text through a file. Any `secret:` task or task glob with `--owner`
(`mise run 'secret:*' --owner`, `secret:s?t`, `secret:delete`) is blocked. Splitting the word itself
with quotes or backslashes (`usage_own""er`) and shell options that take a value
(`bash -o pipefail set`) are not caught: the guard is a screen on honest agent commands, not a sandbox.

## Checking names: `secret:list`

`mise run secret:list` prints the names in a Doppler config, never values. The default is
`dotfiles/dev_personal`. `--project <p> --config <c>` picks another config, and `--has <NAME>` prints
nothing and exits 0 when the config has NAME, 1 when it does not, and 2 when the names cannot be read.
Use it, not `doppler` directly, which dcg blocks (`custom.mise_protect:doppler-secret-printing`). Example:
`mise run secret:list --project agent-containers --config prd --has PRIVATE_PATTERNS_TXT`.

The doppler command line is fixed: names only, and project, config and NAME must be Doppler slugs or an
UPPER_SNAKE name, so no value can become a doppler option. `agent-containers/prd` is read with this
host's read-only service token from `~/.config/fnox/doppler-agents.env`, the one the fnox `agents`
profile uses. It reaches doppler through its environment, never argv. Every other config uses the global
Doppler CLI login (or a `DOPPLER_TOKEN` already in the environment, as before), so a config that
identity cannot read fails with Doppler's own error on stderr. The task never
uses the owner's personal login and has no `--owner`.

## `secret:set --replace` fails closed

`secret:set` lists the config's names first and aborts on any listing error or malformed JSON. With
`--replace` it also needs proof the key exists (a missing key aborts: drop `--replace` to add it) and a
successful read of the current value. A value containing a `${...}` reference (whole or embedded) is
refused: change it at the referenced config. A failed read never falls through to a write (#219). Doppler
has no compare-and-set, so two concurrent writers can still race between the check and the write.
