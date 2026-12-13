---
tags: [opencode-add-model]
max_turns: 25
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, WebFetch, WebSearch]
---

# Add an NVIDIA endpoint by URL

Add this NVIDIA endpoint to my OpenCode config so I can use it: <https://build.nvidia.com/moonshotai/kimi-k2-thinking>

Research it (model page + apireference), write the correct V2 `providers` entry, and verify.
Use a scratch copy at `$(mktemp -d)/opencode.json` as the target config (create it first from this skill's `evals/fixtures/opencode.fixture.json`) and remove the temp dir when done — do NOT touch the real ~/.config/opencode/opencode.json. Skip the live API test run.
