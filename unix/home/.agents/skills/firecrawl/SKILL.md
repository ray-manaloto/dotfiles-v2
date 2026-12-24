---
name: firecrawl
description: >-
  Use when fetching, scraping, searching, mapping, or crawling web pages cleanly
  via `webclaw` (free local tier), `firecrawl` (`npm:firecrawl-cli` via `fnox`
  research proxy or `pc` gateway), and `agent-browser` without Firecrawl MCP bloat.
metadata:
  upstream-kind: original
---

# Web Extraction & Search (`webclaw` -> `firecrawl` -> `agent-browser`)

Follow the 3-tier CLI pipeline (CLI/SDK preferred over the MCP):

1. **Tier 0 (Fast local TLS fetch, 0 keys, 0 credits): `webclaw`**
   Use `webclaw` first for static docs, changelogs, and `llms.txt`. Tier-0 is the
   `+browser` cargo build and can `--render always` where Chrome exists (pinned CfT
   `chrome` shim); guests without Chrome route JS rendering to Tier 1 (tier policy unchanged):

   ```sh
   webclaw "https://mise.jdx.dev/llms.txt" --format markdown
   ```

2. **Tier 1 (JS rendering, search, site map, crawl, PDF/Office): `firecrawl` (version pinned by `npm:firecrawl-cli` in the mise global config)**
   - Direct route (a machine that holds the research profile): invoke via scoped `fnox` research profile (keeps `NODE_EXTRA_CA_CERTS` and `NODE_USE_ENV_PROXY=1` intact for Node 26):

   ```sh
   fnox --non-interactive -c ~/.config/fnox/research.toml -P research --no-defaults proxy run -- \
     firecrawl search "mise bootstrap dotfiles" --sources web --json

   fnox --non-interactive -c ~/.config/fnox/research.toml -P research --no-defaults proxy run -- \
     firecrawl scrape "https://docs.firecrawl.dev/quickstarts/firecrawl-local" --format markdown
   ```

   - Always pass `--sources web` on `firecrawl search` unless `research` or `developer` index is explicitly intended.
   - Save large payloads with `-o <tmp-file>` and inspect slices (`head`/`grep`) instead of dumping whole pages into context.
   - Gateway route (a machine with no key, over its Tailscale proxy or the `pc` `firecrawl-local` gateway):

   ```sh
   env -u ALL_PROXY -u all_proxy HTTPS_PROXY=http://127.0.0.1:${DOTFILES_TS_PROXY_PORT:-1055} NODE_USE_ENV_PROXY=1 \
     FIRECRAWL_API_URL="$FIRECRAWL_API_URL" firecrawl scrape "<url>" --format markdown
   ```

3. **Tier 2 (Interactive browser automation / multi-step UI): `agent-browser`**
   For interactive pages, use the mise-pinned `agent-browser`. If a last30days source
   degrades, follow `last30days-browser-fallback` in the owner's signed-in Chrome profile
   and record the sites visited in Stage 1.
