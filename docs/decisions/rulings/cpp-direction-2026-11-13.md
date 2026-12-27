---
type: Owner Ruling
title: "C++ direction before the egm brainstorms (2026-11-13)"
description: "Two-level egm brainstorm; cpp-core runs on free tokens only; modules with CMake 4.5; no template generator yet; glaze FIX becomes its own repo; research Apple Silicon profilers."
tags: [ruling, cpp, egm, direction]
status: active
---

Owner, 2026-11-13, in the chief-of-staff tab, after reading research/BRAINSTORM-INPUT-2026-11-13.md:

- **Questions:** always ask interactively, with suggestions or recommendations and pros/cons (see also rulings/questions-interactive-recommendation-first.md).
- **Two levels of /egm:egm-brainstorm:**
  1. Clarify every project's purpose, consolidate all C++ project decisions, and focus on the glaze FIX Orchestra branch.
  2. A second brainstorm on what to implement for the glaze FIX Orchestra work.
- **cpp-core** keeps working on its own on free NVIDIA tokens. Spend no Claude tokens on it now. When the free tokens run out, salvage it into a real C++ project through /egm-brainstorm.
- **macOS Apple Silicon:** identify the modern equivalents of Valgrind and all other profiling tools we can use. Valgrind has no osx-arm64 build, so it is Linux-only.
- **C++ modules: yes**, especially with CMake 4.5, which improves module support and adds other modern features the owner hasn't fully reviewed. Research into the OpenWiki personal KB is wanted, but **not assigned yet** (owner 2026-11-13: "dont give free-model-lead any instructions yet, we're still discussing"). The task sent to free-models-lead was withdrawn.
- **ut + 100% coverage is mandatory for all C++ work** (rulings/cpp-core-coverage-100.md, scope widened).
- **Project template:** a mise "cookiecutter" that generates a monorepo for chosen languages, tightly coupled with dotfiles, is wanted but is **its own project later**. For now projects are maintained by hand while keeping universal standards.
- **glaze FIX becomes its own repo**, not just a glaze fork, because the FIX Orchestra code generation adds more than a fork can hold. Once it works, decide whether a glaze fork is achievable or it stays a full project.
- **Rule clash, settled 2026-11-13:** during an egm brainstorm's open-question phase, EGM's rule wins: open plain-text questions, no option menus. The recommend-first rule applies everywhere else, including the decisions after the Goldfish review.
- **Reversed 2026-11-13 (owner: "as i said always ask me questions interactively"):** brainstorm questions too go through the interactive question tool, with options, a recommendation first and pros/cons. Its "Other" choice stays open for free-text answers.
