---
type: llm
focus: trace
weight: 1
---

# Grader: entry

providers.nvidia.models has the key "z-ai/glm-5.3-flash" (exact casing preserved) with V2-only fields (limit/capabilities, no id/contextWindow/maxTokens), and validate_config.py --expect nvidia/z-ai/glm-5.3-flash exits 0 on the scratch config.
