---
type: Owner Ruling
title: "Session cap and lane fences (2026-11-13)"
description: "At most chief + 3 leads; dotfiles only does user/global tool setup, free-models only adds research sources; cpp-core outside the cap on free tokens; prefer staying on task over parallel work."
tags: [ruling, lanes, wip-limit]
status: active
supersedes: one-lane-at-a-time.md (in spirit; that one was never enforced)
---

> **Replaced in dotfiles-v2:** the cap, by D152 (admission follows measured load, not a count).

Owner, 2026-11-13, chief-of-staff tab, answering "How many agent tabs may run at once?":
"option 2 / but we need to just give dotfiles work that is needed to get tools onto user/global or any work needed for user/global setup and free-models to add sources to research / - but if we can do this option 1 or be smarter to not go off on tangents, that is my preference".

- **Cap:** chief-of-staff + at most 3 leads: the glaze FIX lead (once brainstorm 1 creates it), dotfiles-lead and free-models-lead. cpp-core / 1 runs outside the cap on free NVIDIA tokens and gets no Claude tokens (rulings/cpp-direction-2026-11-13.md).

- **dotfiles-lead fence:** only work needed to get tools onto user/global, or other user/global setup. No refactors, no new features, no process tooling.

- **free-models-lead fence:** finish the in-flight PR, then idle. No research task is assigned until the brainstorm ends (owner correction 2026-11-13).

- **Preference:** behave like "chief + 2". A lead with no fenced work goes idle instead of finding work. A new idea goes to wiki/decisions-queue.md, not into a new tab.

- No child tabs or worker tabs unless the owner says so. Subagents inside a lead's own session are fine.

- **2026-11-13 update (owner: "we need dotfiles to continue its work to get the mac stable"):** dotfiles-lead resumes active work on Mac stability, inside the user/global setup fence. Merges still need "merge #N".

- **Mac-stability list, capped (dotfiles-lead survey 2026-11-13):** the core is green (mise doctor, bootstrap status, toolchain:verify, herdr:doctor, //python:test, monit). The work is these 6 items only, in this order:
  1. #653 merge;
  2. the orphan LaunchAgent dev.mise.dotfiles-dag-project (745 failed runs);
  3. the failing codex-hook-monitor;
  4. openwiki ingestion 429;
  5. brew icu4c@77 and 26 outdated formulae;
  6. 28 stale worktrees.

  Anything new goes to decisions-queue.md, not into the lane. The lane is done when the 6 are closed.

- **2026-11-13 owner pick for dotfiles-lead:** start item "agent instructions conflict and duplicate" (read-only audit, then one PR), and add agnix as a mise tool plus an hk custom step. Research mise projects using agnix, or a better alternative; the owner gets recommendations with pros/cons before building.
