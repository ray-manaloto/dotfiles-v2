---
type: llm
focus: trace
weight: 1
---

# Grader: provider block

The scratch config has a new providers entry with package "@opencode/ai/providers/openai-compatible" (no "/responses" surface: the prompt describes a plain OpenAI-compatible endpoint with no Responses API evidence), settings.baseURL "<https://llm.acme.example/v1>", an env-based credential for ACME_API_KEY (env: ["ACME_API_KEY"] or settings.apiKey "{env:ACME_API_KEY}", never a literal key), and a model entry keyed by the exact server ID "acme-coder-v2" (a redundant modelID is not required), limit.context 131072, limit.output 32768, capabilities.tools true and text input/output, no invented reasoning effort or reasoningEffort setting — and validate_config.py exits 0.
