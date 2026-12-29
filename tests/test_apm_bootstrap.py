"""bootstrap:apm --check: how it calls `apm audit` and what it makes of the answer. The apm here is a stand-in."""

from __future__ import annotations

import json
import os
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
FAKE_APM = """#!/usr/bin/env bash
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


def _check(
    home: Path, report: str = json.dumps(GOOD)
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "PATH": f"{home}/bin:{os.environ['PATH']}",
        "usage_check": "true",
        "FAKE_REPORT": report,
    }
    return subprocess.run(
        ["bash", str(MISE / "tasks/bootstrap/apm")],
        env=env,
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
