"""bootstrap:apm --check: how it calls `apm audit` and what it makes of the answer. The apm here is a stand-in."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MISE = ROOT / "unix/home/.config/mise"
GOOD = {
    "schema_version": 1,
    "passed": True,
    "checks": [],
    "policy": {"enforced": True, "enforcement": "block"},
}
SERVER = {"mcpServers": {"probe": {"command": "true"}}}
# Like the real one, it refuses a plugin's server only when it gets a policy that denies servers.
# Without --no-drift it notes Claude's folder and what is in it. With it, it finds the word "hidden" in Claude's
# CLAUDE.md, as the real one finds hidden characters.
FAKE_APM = """#!/usr/bin/env bash
call=drift
[[ " $* " != *" --no-drift "* ]] || call=rest
if [[ ${call} == drift ]]; then
	echo "${CLAUDE_CONFIG_DIR}:$(ls -A "${CLAUDE_CONFIG_DIR}")" >"${HOME}/seen"
elif grep -qs hidden "${CLAUDE_CONFIG_DIR}/CLAUDE.md"; then
	echo '{"schema_version": 1, "passed": false, "checks": [{"name": "content-integrity", "passed": false, "message": "hidden"}]}'
	exit 1
fi
[[ ${FAKE_SLOW:-} != "${call}" ]] || exec sleep 5
if [[ " $* " == *" --policy "* ]] && grep -qx '  self_defined: deny' "${@: -1}" && [[ -e ~/.agents/plugins/mise/.mcp.json ]]; then
	echo '{"schema_version": 1, "passed": false, "checks": [{"name": "mcp-self-defined", "passed": false, "message": "denied"}]}'
	exit 1
fi
echo "${FAKE_REPORT}"
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    plugins = tmp_path / ".agents/plugins"
    (plugins / "mise").mkdir(parents=True)
    (plugins / ".claude-plugin").mkdir()
    (plugins / ".claude-plugin/marketplace.json").write_text(
        '{"name": "m", "plugins": [{"name": "mise", "source": "./mise"}]}'
    )
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text(
        '{"enabledPlugins": {"mise@m": true}}'
    )
    (tmp_path / ".apm").mkdir()
    (tmp_path / ".apm/apm.yml").write_bytes(
        (MISE / "assets/apm/live/apm.yml").read_bytes()
    )
    (tmp_path / ".apm/apm.lock.yaml").write_text(
        "  native_plugin:\n    name: mise\n    root: .agents/plugins/mise\ndeployments: []\n"
    )
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/apm").write_text(FAKE_APM)
    (tmp_path / "bin/apm").chmod(0o755)
    return tmp_path


def _env(home: Path, report: str) -> dict[str, str]:
    return {
        "HOME": str(home),
        "PATH": f"{home}/bin:{os.environ['PATH']}",
        "usage_check": "true",
        "FAKE_REPORT": report,
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
    }


def _check(
    home: Path, report: str = json.dumps(GOOD), **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(MISE / "tasks/bootstrap/apm")],
        env=_env(home, report) | env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_check_passes_for_a_plugin_without_a_server(home: Path) -> None:
    res = _check(home)
    assert res.returncode == 0, res.stderr


def test_check_refuses_a_linked_server_file(home: Path) -> None:
    (home / "real.json").write_text(json.dumps(SERVER))
    (home / ".agents/plugins/mise/.mcp.json").symlink_to(home / "real.json")
    res = _check(home)
    assert res.returncode == 1
    assert "mcp-self-defined: denied" in res.stderr


@pytest.mark.parametrize("content", [SERVER, SERVER["mcpServers"]])
def test_check_refuses_a_server_file_that_apm_does_not_report(
    home: Path, content: dict[str, object]
) -> None:
    # The stand-in for apm looks only at the plugin's top folder.
    (home / ".agents/plugins/mise/sub").mkdir()
    (home / ".agents/plugins/mise/sub/.mcp.json").write_text(json.dumps(content))
    res = _check(home)
    assert res.returncode == 1
    assert "declares an MCP server" in res.stderr


def test_check_refuses_a_server_key_with_an_escape(home: Path) -> None:
    (home / ".agents/plugins/mise/plugin.json").write_text(
        '{"name": "mise", "mcp\\u0053ervers": [{"probe": {"command": "true"}}]}'
    )
    res = _check(home)
    assert res.returncode == 1
    assert "declares an MCP server" in res.stderr


def test_check_refuses_a_plugin_file_that_is_no_json(home: Path) -> None:
    (home / ".agents/plugins/mise/plugin.json").write_text('{"name": ')
    res = _check(home)
    assert res.returncode == 1
    assert "cannot read every plugin.json" in res.stderr


def test_check_refuses_a_package_that_installs_more_than_plugins(home: Path) -> None:
    lock = home / ".apm/apm.lock.yaml"
    lock.write_text(
        lock.read_text().replace(
            "deployments: []", "deployments:\n- value: .claude/skills/k/.mcp.json"
        )
    )
    res = _check(home)
    assert res.returncode == 1
    assert "installs files outside the plugins" in res.stderr
    # The audit does not see Claude's folder, so it would name another reason.
    assert not (home / "seen").exists()


def test_check_says_that_apm_named_no_reason(home: Path) -> None:
    report = json.dumps(GOOD | {"schema_version": 2})
    assert "apm named no reason" in _check(home, report).stderr


def test_check_says_that_apm_gave_no_answer(home: Path) -> None:
    assert "apm gave no answer" in _check(home, "").stderr


def test_check_does_not_skip_a_lock_record_that_starts_with_another_key(
    home: Path,
) -> None:
    lock = home / ".apm/apm.lock.yaml"
    lock.write_text(
        "  native_plugin:\n    root: .agents/plugins/other\n    name: other\n"
        + lock.read_text()
    )
    res = _check(home)
    assert res.returncode == 1
    assert "a plugin record that does not start with its name" in res.stderr


def test_check_refuses_another_plugin_than_the_lock_names(home: Path) -> None:
    (home / ".agents/plugins/.claude-plugin/marketplace.json").write_text(
        '{"name": "m", "plugins": [{"name": "other", "source": "./other"}]}'
    )
    (home / ".claude/settings.json").write_text(
        '{"enabledPlugins": {"mise@m": true, "other@m": true}}'
    )
    res = _check(home)
    assert res.returncode == 1
    assert "do not name the same plugins" in res.stderr


@pytest.mark.parametrize(
    "entry",
    [{"source": "../../elsewhere"}, {"source": {"path": "./mise"}}, {}],
)
def test_check_refuses_an_entry_that_points_to_another_folder(
    home: Path, entry: dict[str, object]
) -> None:
    # Claude loads the folder that `source` names; the server search covers only ~/.agents/plugins.
    (home / ".agents/plugins/.claude-plugin/marketplace.json").write_text(
        json.dumps({"name": "m", "plugins": [{"name": "mise"} | entry]})
    )
    res = _check(home)
    assert res.returncode == 1
    assert "an entry whose source is not ./<name>: mise" in res.stderr


@pytest.mark.parametrize("name", [".MCP.json", "Plugin.json"])
def test_check_finds_a_server_file_written_in_another_case(
    home: Path, name: str
) -> None:
    # The Mac's filesystem opens these under the usual names too.
    (home / ".agents/plugins/mise/sub").mkdir()
    (home / ".agents/plugins/mise/sub" / name).write_text(json.dumps(SERVER))
    res = _check(home)
    assert res.returncode == 1
    assert "declares an MCP server" in res.stderr


def test_check_refuses_a_server_in_a_linked_marketplace_file(home: Path) -> None:
    entry = {"name": "m", "plugins": [{"name": "mise"} | SERVER]}
    (home / "real.json").write_text(json.dumps(entry))
    market = home / ".agents/plugins/.claude-plugin/marketplace.json"
    market.unlink()
    market.symlink_to(home / "real.json")
    res = _check(home)
    assert res.returncode == 1
    assert "declares an MCP server" in res.stderr


def test_check_refuses_a_plugin_file_it_cannot_read(home: Path) -> None:
    (home / ".agents/plugins/mise/plugin.json").symlink_to(home / "missing.json")
    res = _check(home)
    assert res.returncode == 1
    assert "cannot read every plugin.json" in res.stderr


def test_check_refuses_a_server_list_that_apm_does_not_see(home: Path) -> None:
    (home / ".agents/plugins/mise/plugin.json").write_text(
        json.dumps({"name": "mise", "mcpServers": [SERVER["mcpServers"]]})
    )
    res = _check(home)
    assert res.returncode == 1
    assert "declares an MCP server" in res.stderr


@pytest.mark.parametrize(
    "report",
    [
        "",
        "all good",
        json.dumps(GOOD | {"schema_version": 2}),
        json.dumps(GOOD | {"policy": {"enforced": False, "enforcement": None}}),
        json.dumps(GOOD | {"policy": {"enforced": True, "enforcement": "warn"}}),
    ],
)
def test_check_refuses_a_report_that_proves_nothing(home: Path, report: str) -> None:
    assert _check(home, report).returncode == 1


def test_check_says_that_the_policy_was_not_enforced(home: Path) -> None:
    report = json.dumps(GOOD | {"policy": {"enforced": False}})
    assert "apm-policy.yml was not enforced" in _check(home, report).stderr


def test_drift_check_gets_an_empty_claude_folder(home: Path) -> None:
    # It looks at every file in Claude's folder: 20,000 on a real machine, over a minute under load (#1861). apm supports
    # only a folder inside the home, and drift walks everything below its first part. The pass also shows that the
    # settings still come from the normal folder, and the second one that the folder can stay.
    for _ in range(2):
        res = _check(home)
        assert res.returncode == 0, res.stderr
        assert (home / "seen").read_text().strip() == f"{home}/.apm-audit:"


@pytest.mark.parametrize("name", [".apm-audit", ".apm-audit/x"])
def test_check_fails_without_an_empty_folder(home: Path, name: str) -> None:
    (home / name).parent.mkdir(exist_ok=True)
    (home / name).write_text("")
    res = _check(home)
    assert res.returncode == 1
    assert "must be an empty folder" in res.stderr
    assert not (home / "seen").exists()


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("apm-hooks.json", "{}"),
        ("settings.json", '{"enabledPlugins": {"mise@m": true}, "_apm_source": "x"}'),
    ],
)
def test_drift_check_sees_the_hooks_that_apm_wrote(
    home: Path, name: str, content: str
) -> None:
    (home / ".claude" / name).write_text(content)
    res = _check(home)
    assert res.returncode == 0, res.stderr
    assert (home / "seen").read_text().startswith(f"{home}/.claude:")


@pytest.mark.parametrize(
    ("package", "real_folder"),
    [("jdx/mise/plugin", False), ("jdx/mise/other", True), ("_local/pkg", True)],
)
def test_drift_check_sees_the_hooks_that_a_package_should_have_written(
    home: Path, package: str, *, real_folder: bool
) -> None:
    # Hooks of a plugin stay in the plugin. Those of any other package belong into Claude's settings, and their loss
    # must show even when every trace of them is gone there.
    lock = home / ".apm/apm.lock.yaml"
    lock.write_text(
        "dependencies:\n- repo_url: jdx/mise\n  virtual_path: plugin\n"
        + lock.read_text()
        + "- repo_url: jdx/mise\n  virtual_path: other\n"
    )
    hooks = home / ".apm/apm_modules" / package / ".apm/hooks"
    hooks.mkdir(parents=True)
    (hooks / "hooks.json").write_text("{}")
    res = _check(home)
    assert res.returncode == 0, res.stderr
    seen = (home / "seen").read_text()
    assert seen.startswith(f"{home}/.claude:") is real_folder


@pytest.mark.parametrize(
    ("folder", "mode", "real_folder"),
    [(".claude", 0o600, True), ("other/.claude", 0o600, False), ("other", 0, True)],
)
def test_drift_check_sees_the_files_that_apm_left(
    home: Path, folder: str, mode: int, *, real_folder: bool
) -> None:
    # The files of a package that is gone from manifest and lock are only in apm's receipts, which also name the files
    # of projects. A receipt that cannot be read proves nothing.
    receipt = home / ".apm/deployment-receipts/config-files/x.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"path": f"{home.resolve()}/{folder}/agents/x.md"}))
    receipt.chmod(mode)
    res = _check(home)
    assert res.returncode == 0, res.stderr
    seen = (home / "seen").read_text()
    assert seen.startswith(f"{home}/.claude:") is real_folder


@pytest.mark.parametrize(
    "receipt",
    [
        {"path": "{home}/dotfiles/claude/agents/x.md"},
        {"destinations": {"claude||user|.claude/agents/x.md": "/elsewhere/x.md"}},
        {"destinations": {"codex||user|.agents/skills/x/SKILL.md": "/elsewhere/x"}},
    ],
)
def test_drift_check_sees_the_files_that_apm_left_behind_a_link(
    home: Path, receipt: dict[str, object]
) -> None:
    # Claude's folder is a link, or one below it is: receipts name the place a link leads to.
    (home / "dotfiles").mkdir()
    (home / ".claude").rename(home / "dotfiles/claude")
    (home / ".claude").symlink_to(home / "dotfiles/claude")
    file = home / ".apm/deployment-receipts/x.json"
    file.parent.mkdir()
    file.write_text(json.dumps(receipt).replace("{home}", str(home.resolve())))
    res = _check(home)
    assert res.returncode == 0, res.stderr
    assert (home / "seen").read_text().startswith(f"{home}/.claude:")


def test_drift_check_sees_hooks_behind_a_link(home: Path) -> None:
    (home / "dotfiles/hooks").mkdir(parents=True)
    (home / "dotfiles/hooks/mine.json").write_text("{}")
    (home / ".apm/hooks").symlink_to(home / "dotfiles/hooks")
    res = _check(home)
    assert res.returncode == 0, res.stderr
    assert (home / "seen").read_text().startswith(f"{home}/.claude:")


def test_check_still_scans_claudes_own_folder(home: Path) -> None:
    (home / ".claude/CLAUDE.md").write_text("hidden")
    res = _check(home)
    assert res.returncode == 1
    assert "content-integrity: hidden" in res.stderr


def _slow_timeout(home: Path, slow: str, other: str = ":") -> None:
    """The real timeout, with one second in place of the limit of the slow call. Before another call it runs `other`."""
    real = subprocess.check_output(["bash", "-c", "command -v timeout"], text=True)
    (home / "bin/timeout").write_text(
        "#!/usr/bin/env bash\n"
        "call=drift\n"
        '[[ " $* " != *" --no-drift "* ]] || call=rest\n'
        f'if [[ ${{call}} == {slow} ]]; then set -- 1 "${{@:2}}"; else {other}; fi\n'
        f'exec {real.strip()} "$@"\n'
    )
    (home / "bin/timeout").chmod(0o755)


@pytest.mark.parametrize(
    ("slow", "call", "limits"),
    [("rest", " --no-drift", range(40, 41)), ("drift", "", range(60, 79))],
)
def test_check_names_the_call_that_was_too_slow(
    home: Path, slow: str, call: str, limits: range
) -> None:
    # The first call takes two seconds, which the second one no longer has: both together must end before the doctor's
    # own limit of 90 seconds.
    _slow_timeout(home, slow, "sleep 2")
    res = _check(home, FAKE_SLOW=slow)
    assert res.returncode == 1
    said = re.search(
        rf"apm audit --ci{call} did not finish within (\d+) seconds$",
        res.stderr.strip(),
    )
    assert said, res.stderr
    assert int(said[1]) in limits


def test_check_says_why_the_slow_audit_ran(home: Path) -> None:
    (home / ".claude/apm-hooks.json").write_text("{}")
    _slow_timeout(home, "drift")
    res = _check(home, FAKE_SLOW="drift")
    assert res.returncode == 1
    assert "within 60 seconds; it looked at every file" in res.stderr
    assert "because apm noted hooks there" in res.stderr


def test_check_does_not_start_the_drift_check_without_time(home: Path) -> None:
    # The steps before the audit have no limit of their own. bash takes the start value of SECONDS from the environment.
    res = _check(home, SECONDS="76")
    assert res.returncode == 1
    assert "no time was left for the drift check" in res.stderr
    assert re.search(r"the steps before it 7\d$", res.stderr.strip())
    assert not (home / "seen").exists()
