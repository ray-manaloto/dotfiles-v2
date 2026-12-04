"""Keep hook triggers aligned with the mise readers and scanners they protect."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _step(name: str) -> str:
    source = (ROOT / "hk.pkl").read_text(encoding="utf-8")
    match = re.search(
        rf'(?ms)^  \["{re.escape(name)}"\] = new Step \{{(.*?)(?=^  \["|\Z)',
        source,
    )
    assert match is not None, f"missing hk step {name}"
    return match.group(1)


def test_config_checks_trigger_for_fragments_and_shared_reader() -> None:
    fragments = (
        '"unix/home/.config/mise/conf.d/*.toml"',
        '"unix/home/.config/mise/conf.d/*/mise.toml"',
    )
    reader = '"unix/home/.config/mise/lib/mise_config_files.py"'

    for step_name in ("container-apt-pins", "mise-lock-integrity", "config-hygiene"):
        step = _step(step_name)
        for pattern in fragments:
            assert pattern in step, f"{step_name} does not trigger for {pattern}"
        assert reader in step, (
            f"{step_name} does not trigger for the shared config reader"
        )


def test_isolated_import_lint_triggers_for_every_mise_scanner_path() -> None:
    assert '"mise/**"' in _step("isolated-import-lint")
