---
type: Ruling
title: "Harness secrets: built-ins only, no custom launcher"
description: "mise [wrappers] call fnox exec --replace directly; Claude's MCP keys go through headersHelper; the fnox daemon covers warm starts; a cold start during an Doppler outage is accepted."
tags: [ruling, secrets, fnox, mise, doppler]
status: active
---

**Owner, 2026-11-11 ~15:30, after /simplify on feat/secrets-wrappers.**

- The design follows research/REVIEW-secrets-wrappers-simplify.md:
  - no Python agent-launch;
  - mise `[wrappers]` → `fnox exec -P agent-X --replace --`;
  - an apify headersHelper for Claude;
  - no `--no-defaults` or duplicate token;
  - flat profiles;
  - `hc_args` back in codex-hc;
  - the fnox daemon on.
- **A cold start during a Doppler outage is accepted.** It may wait ~74 s, then start without keys. There is no custom timeout wrapper and no `fnox sync`.
- Prefer existing mise/fnox/Claude features over new launcher code. Add code only where a built-in is verified missing.

## Update: owner, 2026-11-11 ~16:05, after due diligence (research/RESEARCH-agent-secrets-due-diligence.md)

- **Claude:** Apify uses a `headersHelper` that runs `fnox get`, with an explicit PATH and an `mcp-apify` profile. There is no claude wrapper. The provider token is kept out of the child's environment.
- **Codex and OpenCode:** pilot `fnox proxy run` first. The harness gets placeholders, and the proxy injects the real keys only into matching HTTPS requests to the context7 and exa hosts.
  - The mise `[wrappers]` command becomes `fnox proxy run -P agent-X -- X`, or the equivalent; verify the flags in `fnox proxy --help`.
  - **Pilot acceptance:**
    1. Codex reaches context7 and exa through the proxy, and the env shows only placeholders.
    2. herdr argv launches work (codex-hc).
    3. A cold start with Doppler down still starts.
  - **Fallback if the pilot fails:** `fnox exec --replace` wrappers with narrow profiles. Codex `inherit = "core"` stays.
- **Pin fnox to 1.47.0.** 1.48.0 crashes on macOS below 26 (fnox #1156).
- **Later, not now:** a separate read-only, agent-only Doppler config, as Doppler advises.

## Update: owner, 2026-11-11 ~16:20, after the proxy pilot

- **Codex proof:** run the prepared no-model check now (`pilot/codex_mcp_check.py`: app-server startup connects context7 and exa through the proxy). The full Codex session runs after the quota resets on Nov 13.
- **OpenCode also goes through the proxy.** Its context7 entry changes to `Authorization: Bearer {env:CONTEXT7_API_KEY}`. That also fixes the `${...}` syntax OpenCode doesn't understand. OpenCode's profile carries every proxy rule's secret.
- **Known limit, accepted:** the proxy is not a sandbox. An agent running as the owner could still run `fnox get`.

## Update: 2026-11-11 ~17:00, the OpenCode service

- **Owner principle:** mise and jdx (fnox) solutions come first.
- **All three options use the fnox proxy.** The only question was which OpenCode process runs inside it.
- **Chosen: (a).** The mise wrapper runs `fnox proxy run -P agent-opencode -- opencode --standalone`, so OpenCode's MCP connections live in the proxied process.
  - It adds no OpenCode service management and keeps one route for Codex and OpenCode.
  - The owner may override this choice.
