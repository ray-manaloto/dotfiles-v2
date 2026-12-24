---
name: last30days-browser-fallback
description: Recover degraded last30days research sources through the owner's signed-in Chrome profile and record the visits in Stage 1.
metadata:
  upstream-kind: wrapper
  upstream: mvanhorn/last30days-skill
  upstream-justification: Browser fallback around the upstream last30days skill; the skill itself installs as a marketplace plugin.
  upstream-reviewed: 2026-12-08
---

# Browser fallback for last30days

Keep usable results from the upstream `last30days:last30days` skill. On a source
error, exhausted credits or throttling, search for the same topic and time window
in the owner's running Chrome. Open fresh research tabs for X/Twitter, Hacker News,
Reddit, Discord and the relevant GitHub repo's issues, PRs and discussions. Inspect
the matching pages. Use public channels or channels the owner designated for research.
Keep activity read-only and close only your research tabs.

Use the **paired Browse MCP first** in Claude Code, Codex, Antigravity, OpenCode, ZCode and Hermes.
Check the `status` tool, navigate in a new tab, and snapshot the page. Use Claude in Chrome
second where available, then the local CDP fallback. Respect site and harness access controls.
The table identifies native browser surfaces when selecting the connected owner profile.

| Harness | Route to the owner's Chrome |
| --- | --- |
| Claude Code | Browse MCP first (`mcp__browse__*`). If it cannot connect, use Claude in Chrome (`mcp__claude-in-chrome__*`) through the `chrome-browser` skill, with the owner profile selected in `/chrome`. [Claude Chrome integration](https://code.claude.com/docs/en/chrome) |
| Codex | Select `@Chrome` in the bundled Chrome / unified-computer-use integration. In `mcp__cua_repl.js`, select browser `chrome` for the connected profile. The in-app browser has separate session state. |
| Antigravity CLI | Invoke `/browser` with the Chrome DevTools backend connected to the running profile. The personal App's built-in browser has its own cookie store. [Chrome profiles](https://antigravity.google/docs/ide/separate-chrome-profile) |
| OpenCode | Use the `browse` MCP and its extension paired in the owner's Chrome. Check `browse status`, open a research tab, then navigate and snapshot. The upstream last30days skill's OpenCode Browse lane explains its X and Reddit inputs. [Browse](https://opencode.ai/product/browse) |
| ZCode | In the desktop app, Computer Use can drive the visible owner Chrome window. The Browser Use panel imports sign-in state into a separate browser. For the CLI use the CDP route below. [ZCode browser tools](https://zcode.z.ai/en/docs/browser-use) |
| Hermes | Use `/browser connect` with the owner's local Chrome CDP endpoint, then the harness browser tools. Hosted browsers and profile snapshots have separate state. [Hermes browser automation](https://hermes-agent.nousresearch.com/docs/user-guide/features/browser) |

**Generic CLI.** On the Chrome host, use the mise-pinned `agent-browser --cdp <port> tab new <url>`
and `agent-browser --cdp <port> snapshot` with the owner's local debugging port. For
Chrome's dynamically assigned port, use `--auto-connect` with remote debugging enabled
in `chrome://inspect/#remote-debugging`. Confirm the intended browser before visiting
signed-in pages. A fresh headless profile cannot supply the owner's logins.

**Browse setup.** Mise supplies `npm:@opencode/browse` from the upstream
`anomalyco/browse` project. The managed servers launch `mise x npm:@opencode/browse -- browse mcp`
so a legacy standalone binary on PATH cannot take precedence.
Mise sets `OPENCODE_BROWSER_AUTO_UPDATE=off`. On an existing standalone relay,
run `browse update --mode off` and verify the effective mode in `browse status --json`. Add the
vendor's extension to the intended Chrome profile and pair once with `browse pair`.
Use the owner's handoff for extension approval, login, 2FA or CAPTCHA, then resume
the same tab. Continue other sites while individual sources are unavailable.

**Receipt.** Mark the last30days note `Degraded: <source and error>`. Add a
`browser-<tool>` research entry recording the actual query, visits, results and
remaining blockers. Always include `browser-browse`. If the harness cannot load it, record why with
`not-applicable` and a `Load blocker: <reason>` note on the Browse entry, then add the route actually attempted. A failed connection records the attempted tool and error.
Use public links where available and describe private surfaces generically.
