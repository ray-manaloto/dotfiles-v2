---
tags: [opencode-add-model]
max_turns: 25
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, WebFetch, WebSearch]
---

# Add a model by provider/model ID

Wire up the model `z-ai/glm-5.3-flash` from the `nvidia` provider in my OpenCode config. Figure out the correct entry (exact model ID, limits, capabilities) from the provider docs/models.dev, add it, and verify. Target the scratch copy at /private/var/folders/z4/0p475gq56vvczc3y4qlt60f80000gn/T/opencode/eval-opencode.json (create it with `cp ~/.config/opencode/opencode.json ...` first) — do NOT touch the real global config. Skip the live API test run.
