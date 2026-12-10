"""The managed OpenCode config declares web search and the Meta provider without carrying key material."""

from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/opencode/opencode.json"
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


def test_meta_provider_is_openai_compatible_with_an_env_key_reference() -> None:
    meta = _config()["providers"]["meta"]
    assert meta["npm"] == "@ai-sdk/openai"
    assert meta["options"]["baseURL"] == "https://api.meta.ai/v1"
    assert meta["options"]["apiKey"] == "{env:MUSE_API_KEY}", (
        "the key is referenced from the environment, never committed"
    )
    assert set(meta["models"]) == {"muse-spark-1.3", "muse-wonder-1.0"}
