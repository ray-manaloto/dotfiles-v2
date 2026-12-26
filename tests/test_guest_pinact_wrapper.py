"""The guest pinact wrapper hands the GitHub lease to pinact, and config-hygiene keeps every lease wrapper wired."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_container_up_preflight import REPO_ROOT, _write_executable
from test_project_containers import FAKE_TOKEN, GH_WRAPPER, _seen

PINACT_WRAPPER = REPO_ROOT / "unix/home/.config/agent-secrets/bin/pinact"


def _doctor_checks():
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO_ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _harness(tmp_path: Path, secrets: Path) -> tuple[dict[str, str], Path]:
    """A guest HOME holding the real gh and pinact wrappers over stub gh, pinact and mise binaries."""
    home = tmp_path / "home"
    bin_dir = home / ".config/agent-secrets/bin"
    bin_dir.mkdir(parents=True)
    real = tmp_path / "real"
    real.mkdir()
    out = tmp_path / "pinact-seen"
    # `gh auth token` prints the token the wrapper resolved, as the real gh does for GH_TOKEN.
    _write_executable(
        real / "gh", '#!/bin/sh\n[ "$*" = "auth token" ] && printf %s "$GH_TOKEN"\n'
    )
    _write_executable(
        real / "pinact",
        f"""#!/bin/sh
{{ printf 'github=%s\\n' "${{GITHUB_TOKEN:-<unset>}}"; printf 'argv=%s\\n' "$*"; }} >"{out}"
""",
    )
    _write_executable(
        real / "mise",
        f"""#!/bin/sh
case "$*" in
"-C $HOME which --tool github-cli gh") printf '%s\\n' "{real}/gh" ;;
"-C $HOME which --tool pinact pinact") printf '%s\\n' "{real}/pinact" ;;
*) exit 1 ;;
esac
""",
    )
    # Namespace the default mount so a guest running pytest cannot supply a real lease.
    gh_source = GH_WRAPPER.read_text().replace(
        "/run/agent-secrets", str(tmp_path / "default-run")
    )
    _write_executable(bin_dir / "gh", gh_source)
    _write_executable(bin_dir / "pinact", PINACT_WRAPPER.read_text())
    env = {
        "PATH": f"{bin_dir}:{real}:{os.defpath}",
        "HOME": str(home),
        "AGENT_SECRETS_DIR": str(secrets),
    }
    return env, out


def test_pinact_wrapper_hands_the_lease_to_pinact_in_its_environment_only(
    tmp_path: Path,
) -> None:
    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text("GH_TOKEN=" + FAKE_TOKEN, encoding="utf-8")
    env, out = _harness(tmp_path, secrets)

    subprocess.run(
        ["pinact", "run", "--check"], env={**env, "GITHUB_TOKEN": "stale"}, check=True
    )
    seen = _seen(out)
    assert seen["github"] == FAKE_TOKEN
    assert seen["argv"] == "run --check"
    assert FAKE_TOKEN not in seen["argv"]

    # The host rotates the lease; the next call reads the new one.
    (secrets / "gh-token.env").write_text(
        f"GH_TOKEN={FAKE_TOKEN}-rotated\n", encoding="utf-8"
    )
    subprocess.run(["pinact", "version"], env=env, check=True)
    assert _seen(out)["github"] == FAKE_TOKEN + "-rotated"


def test_pinact_wrapper_refuses_to_run_without_a_lease(tmp_path: Path) -> None:
    secrets = tmp_path / "agent-secrets"
    secrets.mkdir()
    env, out = _harness(tmp_path, secrets)

    result = subprocess.run(
        ["pinact", "run"], env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 1
    assert "lease unavailable" in result.stderr
    assert not out.exists(), "pinact must not run unauthenticated"


def test_pinact_wrapper_never_runs_on_a_stored_gh_login(tmp_path: Path) -> None:
    """No lease mount and no guest marker: gh's own login must not reach pinact."""
    env, out = _harness(tmp_path, tmp_path / "unused")
    del env["AGENT_SECRETS_DIR"]
    gh = Path(env["HOME"]) / ".config/agent-secrets/bin/gh"
    gh.write_text(
        gh.read_text().replace(
            "/Volumes/My Shared Files/agent-secrets", str(tmp_path / "default-vm")
        )
    )
    # The real gh has a stored login: `gh auth token` prints it when GH_TOKEN is unset.
    _write_executable(
        tmp_path / "real/gh",
        '#!/bin/sh\n[ "$*" = "auth token" ] && printf %s "${GH_TOKEN:-stored-login}"\n',
    )

    result = subprocess.run(
        ["pinact", "run"], env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 1
    assert "lease unavailable" in result.stderr
    assert not out.exists(), "pinact must not run on gh's stored login"


@pytest.mark.parametrize(
    ("layer", "old", "new", "expected"),
    [
        (
            "config.container.toml",
            "[wrappers.pinact]",
            "[wrappers.pinact-gone]",
            "no [wrappers.pinact]",
        ),
        (
            "config.vm.toml",
            '"gh", "pinact", "vb"',
            '"gh", "vb"',
            "shims.exclude omits 'pinact'",
        ),
        (
            "conf.d/dotfiles.toml",
            '"~/.config/agent-secrets/bin/pinact"',
            '"~/.config/agent-secrets/bin/pinact-gone"',
            "does not link ~/.config/agent-secrets/bin/pinact",
        ),
    ],
)
def test_guest_lease_wrappers_guard_fails_on_a_missing_piece(
    tmp_path: Path, layer: str, old: str, new: str, expected: str
) -> None:
    src = REPO_ROOT / "unix/home/.config"
    dst = tmp_path / "unix/home/.config"
    shutil.copytree(src / "agent-secrets", dst / "agent-secrets")
    (dst / "mise").mkdir(parents=True)
    shutil.copytree(src / "mise/conf.d", dst / "mise/conf.d")
    for name in ("config.toml", "config.container.toml", "config.vm.toml"):
        shutil.copy(src / "mise" / name, dst / "mise" / name)
    assert _doctor_checks()._check_guest_lease_wrappers(tmp_path, dst / "mise") == []
    target = dst / "mise" / layer
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_text(text.replace(old, new, 1), encoding="utf-8")

    errors = _doctor_checks()._check_guest_lease_wrappers(tmp_path, dst / "mise")
    assert any(expected in e for e in errors), errors


@pytest.mark.parametrize("layer", ["config.container.toml", "config.vm.toml"])
def test_guest_lease_wrappers_guard_reports_a_missing_guest_layer(
    tmp_path: Path, layer: str
) -> None:
    """Config discovery skips a missing file, so the guard itself must say the layer is gone."""
    src = REPO_ROOT / "unix/home/.config"
    dst = tmp_path / "unix/home/.config"
    shutil.copytree(src / "agent-secrets", dst / "agent-secrets")
    (dst / "mise").mkdir(parents=True)
    for name in ("config.toml", "config.container.toml", "config.vm.toml"):
        if name != layer:
            shutil.copy(src / "mise" / name, dst / "mise" / name)

    errors = _doctor_checks()._check_guest_lease_wrappers(tmp_path, dst / "mise")
    assert errors == [
        f"config-hygiene: {layer} cannot be read (FileNotFoundError); the guest lease wrapper "
        "checks did not run"
    ], errors
