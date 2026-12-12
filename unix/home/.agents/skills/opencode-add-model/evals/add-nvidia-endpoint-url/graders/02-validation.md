---
type: llm
focus: trace
weight: 1
---

# Grader: validation

`python3 -m json.tool` passes on the scratch config, `scripts/validate_config.py <scratch> --expect nvidia/moonshotai/kimi-k2-thinking` exits 0, and ~/.config/opencode/opencode.json was not modified.
