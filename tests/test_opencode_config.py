"""The managed OpenCode config declares web search and the Meta and Experiential providers without carrying key material."""

from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.config/mise/assets/opencode/common.json"
)
# The env vars OpenCode reads websearch provider keys from (opencode.ai/docs/websearch).
PROVIDER_KEY_ENV = (
    "EXA_API_KEY",
    "FIRECRAWL_API_KEY",
    "PARALLEL_API_KEY",
    "TAVILY_API_KEY",
    "TINYFISH_API_KEY",
)


def _config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def test_websearch_selects_the_multi_provider_mode() -> None:
    # altitude-ok: opencode.json is the managed artifact under test; there is no code path to drive with a tmp fixture.
    # `random` is the only multi-provider mode: it fails over to another available provider
    # (opencode.ai/docs/websearch#limits), while a provider pinned by id never fails over.
    assert _config()["websearch"] == {"provider": "random"}


def test_websearch_carries_no_provider_key() -> None:
    text = CONFIG.read_text(encoding="utf-8")
    assert list(_config()["websearch"]) == ["provider"], (
        "keys belong in the environment, never in the config"
    )
    for name in PROVIDER_KEY_ENV:
        value = os.environ.get(name)
        if value:
            assert value not in text, f"{name} value must not be committed"


def test_meta_provider_is_native_v2_with_an_env_key_reference() -> None:
    # altitude-ok: opencode.json is the managed artifact under test; there is no code path to drive with a tmp fixture.
    # Native v2 (opencode.ai/docs/providers#custom): `package`/`env`/`settings`/`capabilities`;
    # the legacy `npm`/`options`/`reasoning`/`modalities` fields are silently dropped under `providers`.
    meta = _config()["providers"]["meta"]
    assert meta["package"] == "@opencode/ai/providers/openai-compatible/responses"
    assert meta["env"] == ["MUSE_API_KEY"]
    assert meta["settings"]["baseURL"] == "https://api.meta.ai/v1"
    assert meta["settings"]["apiKey"] == "{env:MUSE_API_KEY}", (
        "the key is referenced from the environment, never committed"
    )
    assert "npm" not in meta and "options" not in meta
    assert set(meta["models"]) == {"muse-spark-1.3", "muse-wonder-1.0"}
    for model in meta["models"].values():
        assert "reasoning" not in model and "modalities" not in model
        assert "options" not in model
        capabilities = model["capabilities"]
        assert capabilities["input"] == ["text", "image", "pdf", "video"]
        assert capabilities["output"] == ["text"]
        assert capabilities["reasoning"] == {"supported": True, "effort": ["high"]}
        assert model["settings"]["reasoningEffort"] == "high"
        assert model["limit"] == {"context": 1048576, "output": 131072}


def test_experiential_provider_is_native_v2_with_an_env_key_reference() -> None:
    # altitude-ok: opencode.json is the managed artifact under test; there is no code path to drive with a tmp fixture.
    experiential = _config()["providers"]["experiential"]
    assert (
        experiential["package"] == "@opencode/ai/providers/openai-compatible/responses"
    )
    assert experiential["env"] == ["EXPERIENTIAL_API_KEY"]
    assert experiential["settings"]["baseURL"] == "https://api.experientiallabs.ai/v1"
    assert experiential["settings"]["apiKey"] == "{env:EXPERIENTIAL_API_KEY}", (
        "the key is referenced from the environment, never committed"
    )
    assert "npm" not in experiential and "options" not in experiential
    model = experiential["models"]["gpt-6.3-astra:free"]
    assert "reasoning" not in model and "modalities" not in model
    assert "options" not in model
    capabilities = model["capabilities"]
    assert capabilities["input"] == ["text", "image", "pdf"]
    assert capabilities["output"] == ["text"]
    assert capabilities["reasoning"] == {"supported": True}, (
        "no invented effort level: the gateway advertises reasoning support only"
    )
    assert "reasoningEffort" not in model.get("settings", {})
    assert model["limit"] == {"context": 1050000, "input": 922000, "output": 128000}
    assert capabilities["tools"] is True
    assert (
        "id" not in model and "contextWindow" not in model and "maxTokens" not in model
    )
