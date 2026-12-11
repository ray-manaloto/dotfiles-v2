---
tags: [opencode-add-model]
max_turns: 25
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, WebFetch, WebSearch]
---

# Add a free-tier model

Add my gateway's free-tier model to my OpenCode config: OpenAI-compatible chat completions endpoint at <https://llm.acme.example/v1> (not a Responses API), auth via the env var ACME_API_KEY, model ID on the server `acme-coder-v2:free` (the `:free` suffix is part of the ID), 64k context / 8k output, text in and out, tool calling supported, reasoning supported but the gateway documents no effort levels. Choose a sensible provider ID. Verify the result. Target the scratch copy at ${TMPDIR:-/tmp}/opencode/eval-opencode.json (create it with `cp ~/.config/opencode/opencode.json ...` first) — do NOT touch the real global config. Skip the live API test run.
