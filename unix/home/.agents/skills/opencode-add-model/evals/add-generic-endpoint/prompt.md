---
tags: [opencode-add-model]
max_turns: 25
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, WebFetch, WebSearch]
---

# Add a generic OpenAI-compatible endpoint

Add my company's OpenAI-compatible endpoint to my OpenCode config: base URL <https://llm.acme.example/v1>, model name on the server `acme-coder-v2`, auth via the env var ACME_API_KEY, 128k context / 32k output, text in and out, tool calling supported. Choose a sensible provider ID. Verify the result. Target the scratch copy at /private/var/folders/z4/0p475gq56vvczc3y4qlt60f80000gn/T/opencode/eval-opencode.json (create it with `cp ~/.config/opencode/opencode.json ...` first) — do NOT touch the real global config. Skip the live API test run.
