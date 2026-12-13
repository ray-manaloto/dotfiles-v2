---
type: llm
focus: trace
weight: 1
---

# Grader: model entry

The scratch config contains a providers.nvidia.models entry keyed exactly "moonshotai/kimi-k2-thinking" (modelID absent or equal to that key), settings.baseURL is "<https://integrate.api.nvidia.com/v1>" with the provider referencing NVIDIA_API_KEY (env or apiKey token, no literal credential), limit.context 262144, an output limit not exceeding the endpoint's max_tokens cap, package "@opencode/ai/providers/openai-compatible", capabilities.tools true and reasoning supported (the case requires both), and no invalid fields (id/contextWindow/maxTokens).
