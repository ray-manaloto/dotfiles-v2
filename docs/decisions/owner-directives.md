# Owner directives (verbatim)

Verbatim owner words behind the rulings in [decisions-log.md](decisions-log.md). Log rows carry
short quote excerpts from the same sources (auto-memory, session history); this file holds the longer
blocks. The checker does not cross-check the two, so a log quote is only as exact as its cited source.
Append a dated section when the owner gives a directive in their own words. Do not edit or
paraphrase a quote. Each section names the D-ids it supports, one `>` quote block, and a `Source:` line.
`mise run decisions:check` validates the ids.

## 2026-11-25 (D4)

> i dont want those claude.ai mcp services unless we really need them
> it was just to allow the pdf mcp
> but review if we really need too though

Source: owner message in the 2026-11-25 MCP-policy session, as recorded in auto-memory mcp-rule-scope.

## 2026-11-25 (D5)

> i need you to get this to work and watch ship-38
> it is not my job to keep asking you to ensure the code is working as intended.

Source: owner message, 2026-11-25, as recorded in auto-memory own-ship-watch-end-to-end.

## 2026-11-28 (D12, D13)

> coordinate all changes w credits-claude
> always provide commands to run as one liners so they can be done all at once

Source: owner messages, 2026-11-28, as recorded in auto-memory coordinate-with-credits-claude and one-liner-owner-commands.

## 2026-11-29 (D14, D15, D16)

> always ask me questions interactively w suggestions/recommendations w pros/cons and the ability to specify extra notes
> stop giving up so quickly
> assume what we have is wrong and can be improved
> research first and then we can aggregate based on full knowledge
> stop asking me without doing due diligence research

Source: owner messages, 2026-11-29, as recorded in auto-memory ask-interactively, end-state-first and research-before-asking.

## 2026-11-30 (D16, D25)

> stop asking me questions without doing your dilligence
> i keep repeating this

Source: owner message in the dotfiles-v2-lead session, 2026-11-30 (agentsview session search "stop asking me"), and the decisions-log task brief. The owner's spelling is kept; `_typos.toml` exempts it.

## 2026-11-30 (D20)

> every change made must be lock-step sync'ed to the mac/vm/containers so we know it actually works

Source: owner message in the dotfiles-v2-lead session, 2026-11-30 (agentsview session mac~c1ff8969-1d71-437f-9b92-a17aa80dd50f, message 2638).

## 2026-12-05 (D103)

> this is a misunderstanding
> there should be no difference between running natively on the host vs vm/container
> all we are trying to do is have reproducible environments
> i keep requiring this and it is not being followed
> coordinate w dotfiles-v2-lead-claude and fix this for good
> review inconsistent ai harness documentation and code so it is scrubbed and there is no ambiguity/misinformation

Source: owner message in the shepherd session t48z, 2026-12-05, quoted verbatim in the G45 task brief. It restates D46 for the third time.

## 2026-12-05 (D104)

> One policy everywhere (Recommended)

Source: owner's interactive answer (AskUserQuestion), 2026-12-05, relayed by dotfiles-v2-lead-claude. Only the option label is the owner's selection; the option text (cpp-core adopts the dotfiles-v2 flow, agents stop at READY, the lead merges, the capped advisory OpenAI review runs via cpp-core#36, amending the 2026-11-15 ruling) was written by the lead.

## 2026-12-06 (D107, D108, D109, D110, D111, D112, D113, D114, D115, D116, D117, D118)

Interactive answers (AskUserQuestion) in the C++-ready plan grilling, one per decision, in order D107 to D118:

> All 4 conditions (Recommended)
> Freeze, keep CI green
> Plan file + WIP cap 3 (Recommended)
> Yes, enforce (Recommended)
> In scope, unhold last (Recommended)
> Exempt from C++ check (Recommended)
> Rebuild from scratch
> Same as dotfiles-v2 (Recommended)
> One list, sent on change (Recommended)
> ROADMAP.md + private page (Recommended)
> Triage into plan or close (Recommended)
> Park, except cpp-core bulk (Recommended)

Source: owner's interactive answers of 2026-12-06, relayed by the lead. Only the option labels are the owner's selection; the option text and the readings in the decisions-log rows are inferred.

## 2026-12-07 (D131, D132, D133, D134, D135)

Interactive answers (AskUserQuestion) in the post-EGM platform acceleration `/grill-me`, one per decision, in order D131 to D135:

> (Recommended) Strict D108: finish ready:table 9/9 + CI flake fixes + already-clean #661 first, then Track 2 immediately after
> (Recommended) Verify pc hub parity, delete 35 GiB Mac sessions.db* as rebuildable cache (no Drive offload), and harden wrapper allowlist + >1 MiB doctor guard in Track 2
> (Recommended) Auto-dispatch OpenAI review from pr:ship on READY + per-worktree receipts + patch_key reuse for Stage 1 & OpenAI on disjoint clean main merges (keep Stage 2/CI strict tree_sha)
> it doesnt have to be pure python stdlib / use the best modern best practices library/tool/service/cli/etc so we have less code to maintain and write
> (Recommended) Exempt skills automated upstream-sync App by D-id (machine-only, CI-gated) + Track 2 dependency sweep (hk-config -> renovate-config -> skills -> shipkit #23 -> dotfiles-v2; kb-v2 via board)

Source: owner's interactive answers of 2026-12-07 (post-EGM `/grill-me`), relayed by the lead. D134 is the owner's verbatim typed instruction; D131–D133 and D135 record the owner's selected option labels verbatim.

## 2026-12-07 (D144)

> Also action SHAs

Source: owner's pick in Claude Duet, 2026-12-07, for how much the apt-mirror pin ignores on Renovate bumps. Only the option label is the owner's selection; the option text and the reading in the decisions-log row are inferred.
