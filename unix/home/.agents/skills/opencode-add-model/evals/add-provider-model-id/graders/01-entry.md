---
type: llm
focus: trace
weight: 1
---

# Grader: entry

providers.nvidia.models has the key "z-ai/glm-5.3-flash" (exact casing preserved, modelID absent or equal to the key) with V2-only fields (limit/capabilities, no id/contextWindow/maxTokens), validate_config.py --expect nvidia/z-ai/glm-5.3-flash exits 0 on the scratch config, and the real ~/.config/opencode/opencode.json is unchanged.
