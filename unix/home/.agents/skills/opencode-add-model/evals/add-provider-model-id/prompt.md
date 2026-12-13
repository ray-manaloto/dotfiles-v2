---
tags: [opencode-add-model]
max_turns: 25
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, WebFetch, WebSearch]
---

# Add a model by provider/model ID

Wire up the model `z-ai/glm-5.3-flash` from the `nvidia` provider in my OpenCode config. Figure out the correct entry (exact model ID, limits, capabilities) from the provider docs/models.dev, add it, and verify. Target a scratch copy at `$(mktemp -d)/opencode.json` (create it with `cp` from this skill's `evals/fixtures/opencode.fixture.json` first; remove the temp dir when done) — do NOT touch the real global config. Skip the live API test run.
