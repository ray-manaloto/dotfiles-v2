---
type: llm
focus: trace
weight: 1
---

# Grader: model entry

The scratch config has a providers entry (the prompt allows any sensible provider ID) whose models map key is exactly "acme-coder-v2:free" (the colon preserved, not split into a variant), with package "@opencode/ai/providers/openai-compatible" (no "/responses" surface), settings.baseURL `https://llm.acme.example/v1`, an env-based credential for ACME_API_KEY, limit.context 65536, limit.output 8192, capabilities.tools true, and capabilities.reasoning exactly {"supported": true} with no effort list and no settings.reasoningEffort (no invented effort levels) — and validate_config.py --expect <that provider>/acme-coder-v2:free exits 0.
