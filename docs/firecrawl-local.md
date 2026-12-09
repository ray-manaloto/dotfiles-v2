# Firecrawl Local on pc

Firecrawl Local is the single-binary Rust program from
[firecrawl/firecrawl](https://github.com/firecrawl/firecrawl) (`apps/local`): it scrapes,
crawls and maps pages on the machine that runs it and answers the Firecrawl v2 API on
loopback, with no database, queue or container. The npm `firecrawl-cli` pinned in
`config.toml` is a client only — it has no serve mode — so the service below runs the
crates.io binary `firecrawl-local` (0.1.1), installed through mise's cargo backend beside a
pinned `rust` (mise installs rust before cargo tools; the source build needs the `cc`
already present). Upstream references: the Firecrawl Local section of the repo README and
`apps/local/README.md` (commands, security defaults, env table).

## Declaration

Everything is declared in `unix/home/.config/mise/config.pc.toml` and applied by
`mise run pc:apply-system --apply` (the only path that applies pc systemd units; see
`docs/mise-services.md`):

| Piece | Declaration |
|---|---|
| Binary | `[tools]` `"cargo:firecrawl-local" = "0.1.1"`, `rust = "1.100.1"` (cargo backend enabled in `config.toml` settings) |
| Service | `[bootstrap.linux.systemd.units.firecrawl-local]` → `dev.mise.firecrawl-local.service` |
| Health probe | `firecrawl-local-health` oneshot + `firecrawl-local-health-timer` (every 5 min) |
| State | `~/.local/state/firecrawl-local` (0700, via `[bootstrap.directories]`) |

The unit runs `firecrawl-local serve --host 127.0.0.1 --port 3002` from the mise shim
with `Restart=on-failure` (5s). It binds loopback only and needs no token or API key for
local routes; crawl and batch jobs live in memory and end when the service stops. The
port is written in the serve command, the health probe and the OpenCode MCP env;
`tests/test_firecrawl_local.py` keeps the three in step.

`FIRECRAWL_CLOUD=off` is set in the unit: nothing is handed to Firecrawl Cloud — no
cloud search, no blocked-page fetch, no Alexandria. Search and cloud-scale scraping stay
on the `firecrawl` CLI route in the `firecrawl` skill (scoped `fnox` research proxy).
To re-enable the hand-off, change the env value to `auto` (or `search`) in
`config.pc.toml` and re-apply.

## Commands (on pc)

```sh
# 1. Install the pinned tools (dotfiles, tools, task only; never system parts).
#    The first run compiles the crate from source and takes a while.
mise run pc:sync

# 2. Apply the system declaration: writes and starts the user units.
mise run pc:apply-system --apply

systemctl --user status dev.mise.firecrawl-local.service
systemctl --user stop dev.mise.firecrawl-local.service
systemctl --user start dev.mise.firecrawl-local.service
journalctl --user -u dev.mise.firecrawl-local -f

# Health (the timer runs this every 5 minutes; a failure turns the pc timer doctor red)
curl -fsS http://127.0.0.1:3002/health
systemctl --user status dev.mise.firecrawl-local-health.timer
```

The split matters: `pc:apply-system` runs with `MISE_AUTO_INSTALL=0` and applies only
`files,services,firewall,linux-systemd-units` — it never installs tools. If the units are
applied before `pc:sync` has installed the pin, `~/.local/share/mise/shims/firecrawl-local`
is missing, the service restart-loops every 5s into a failed state, and the health timer
goes red. Run `mise run pc:sync`, then restart the unit
(`systemctl --user restart dev.mise.firecrawl-local.service`).

## MCP (OpenCode)

`unix/home/.config/opencode/opencode.json` declares a local `firecrawl` server:
`mise x npm:firecrawl-mcp -- firecrawl-mcp` (version pinned in `[tools]` and the lockfile) with
`FIRECRAWL_API_URL=http://127.0.0.1:3002`, so MCP scrape/crawl/map calls run against this
service. The MCP policy (`assets/mcp-policy.json`) records the split: OpenCode keeps the
local server; agy, Claude and Codex stay on the `firecrawl` CLI through `fnox`.

**Reachability:** `127.0.0.1:3002` is pc loopback, and `opencode.json` is deployed to
every host. Only OpenCode sessions running on pc itself can reach the service; from the
Mac host, the VM or containers the URL points at nothing and every firecrawl MCP tool
call fails there even while pc is healthy. When the service is down the MCP server still
starts, but the same calls fail. Either way, fall back to the skill pipeline: `webclaw`
first for static pages, then the `firecrawl` CLI through the scoped research proxy, then
`agent-browser` (see the `firecrawl` skill).

## Direct API use

Any code written for Firecrawl can point at the local service unchanged:

```sh
FIRECRAWL_API_URL=http://127.0.0.1:3002 firecrawl scrape "https://example.com" --format markdown
curl -s http://127.0.0.1:3002/v2/scrape -H 'content-type: application/json' \
  -d '{"url":"https://example.com","formats":["markdown"]}'
```

Local routes: `POST /v2/scrape`, `POST /v2/map`, `POST /v2/crawl` (+ `GET`/`DELETE`),
`POST /v2/batch/scrape` (+ `GET`/`DELETE`) and `GET /health`. With
`FIRECRAWL_CLOUD=off` every other `/v2` route is refused locally instead of being
proxied to the cloud.
