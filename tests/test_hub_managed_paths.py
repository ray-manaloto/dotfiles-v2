"""hub-managed-paths: a tasks/hub script must not write a [dotfiles]-managed ~/.local/bin path."""

from __future__ import annotations

from pathlib import Path

from tasks_py_loader import load_module

CONFIG = '[dotfiles]\n"~/.local/bin/vb" = { source = "x", main_checkout = true }\n'


def _repo(tmp_path: Path, script: str | None, config: str = CONFIG) -> Path:
    cfg = tmp_path / "unix/home/.config/mise"
    cfg.mkdir(parents=True)
    (cfg / "config.toml").write_text("[tools]\n", encoding="utf-8")
    (cfg / "conf.d").mkdir()
    (cfg / "conf.d/dotfiles.toml").write_text(config, encoding="utf-8")
    hub = tmp_path / "tasks/hub"
    hub.mkdir(parents=True)
    if script is not None:
        (hub / "up").write_text(script, encoding="utf-8")
    return tmp_path


def _check(repo: Path) -> list[str]:
    return load_module("doctor_checks").check_hub_managed_paths(repo)


def test_reads_and_unmanaged_paths_pass(tmp_path: Path) -> None:
    script = (
        'vb_bin="${HOME}/.local/bin/vb"\n'
        '[[ -x "${vb_bin}" ]] && "${vb_bin}" version >/dev/null 2>&1\n'
        'ln -sfn "${x}" "${HOME}/.local/bin/qmd"\n'
    )
    assert _check(_repo(tmp_path, script)) == []


def test_literal_and_aliased_writes_fail(tmp_path: Path) -> None:
    script = (
        'vb_bin="${HOME}/.local/bin/vb"\n'
        'ln -sfn "${a}" "${HOME}/.local/bin/vb"\n'
        'cat "${a}" > "${vb_bin}"\n'
        'curl -o "${vb_bin}" https://example.invalid/vb\n'
        'curl --output "${vb_bin}" https://example.invalid/vb\n'
        '# ln -sfn "${a}" "${HOME}/.local/bin/vb"\n'
    )
    errors = _check(_repo(tmp_path, script))
    assert [e.split(" writes")[0].rsplit(":", 1)[1] for e in errors] == [
        "2",
        "3",
        "4",
        "5",
    ]


def test_degraded_input_fails_closed(tmp_path: Path) -> None:
    assert _check(_repo(tmp_path / "a", None, config="[dotfiles]\n"))
    assert _check(_repo(tmp_path / "b", None, config="not = [valid"))
