"""Exercise the managed AgentsView client with no daemon, network or real config."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

MISE = Path(__file__).resolve().parents[1] / "unix/home/.config/mise"
WRAPPER = MISE / "assets/agentsview/agentsview-wrapper.sh"
HUB = "https://hub.example.org"
OTHER = "https://other.example.org"


@pytest.fixture
def client(tmp_path: Path) -> dict[str, str]:
    cfg = tmp_path / ".config"
    (cfg / "mise/lib").mkdir(parents=True)
    (cfg / "mise/lib/agentsview-bin.sh").symlink_to(MISE / "lib/agentsview-bin.sh")
    (cfg / "agentsview").mkdir()
    (cfg / "agentsview/env.sh").write_text(
        f'export AGENTSVIEW_SERVER="{HUB}"\n'
        'export AGENTSVIEW_SERVER_TOKEN_FILE="$HOME/key"\n'
        f'export AGENTSVIEW_SKILLS_SERVER="{HUB}"\n'
        'export AGENTSVIEW_SKILLS_SERVER_TOKEN_FILE="$HOME/key"\n'
        "export AGENTSVIEW_NO_DAEMON=1\n",
        encoding="utf-8",
    )
    (tmp_path / "key").touch(mode=0o600)
    mise = tmp_path / "mise"
    mise.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '*"which --tool github:kenn-io/agentsview agentsview") echo "$HOME/real" ;;\n'
        '*"current github:kenn-io/agentsview") echo "1.2.3" ;;\n'
        "*) exit 1 ;;\nesac\n",
        encoding="utf-8",
    )
    mise.chmod(0o755)
    binary = tmp_path / "real"
    binary.write_text(
        "#!/bin/sh\nset -e\n"
        'test "$AGENTSVIEW_NO_DAEMON" = 1\n'
        'test "$AGENTSVIEW_REMOTE_URL" = "$EXPECTED_URL"\n'
        'test "$AGENTSVIEW_REMOTE_TOKEN_FILE" = "$EXPECTED_KEY"\n'
        'test "$HTTPS_PROXY" = "$EXPECTED_PROXY"\n'
        'printf "%s\\n" "$@"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin"}


def invoke(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(WRAPPER), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize(
    "args",
    [
        ["session", "list"],
        ["session", "--json", "health"],
        ["session", "--format", "json", "list"],
        ["recall", "--json", "query", "task"],
        ["insight", "--format=json", "list"],
        ["usage", "daily"],
        ["stats"],
        ["session", "search", "two words", "--local"],
        ["session", "get", "id", "--server", OTHER],
        ["recall", "query", "task", "--pg"],
        ["mcp", "--local"],
        ["report", "stats"],
        ["project", "resolve"],
    ],
)
def test_native_reads_keep_the_callers_arguments(
    client: dict[str, str], args: list[str]
) -> None:
    client.update(EXPECTED_URL=HUB, EXPECTED_KEY=client["HOME"] + "/key")
    proc = invoke(client, *args)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == args


@pytest.mark.parametrize(
    "overrides",
    [
        {"AGENTSVIEW_SERVER": OTHER},
        {"AGENTSVIEW_SERVER": OTHER, "AGENTSVIEW_REMOTE_TOKEN_FILE": "saved-key"},
        {"AGENTSVIEW_REMOTE_URL": OTHER},
    ],
)
def test_overriding_the_url_does_not_forward_the_hub_key(
    client: dict[str, str], overrides: dict[str, str]
) -> None:
    # Only --server bypasses a saved [remote].token_file on a keyless override.
    client.update(overrides)
    proc = invoke(client, "session", "list")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["session", "--server", OTHER, "list"]
    local = invoke(client, "session", "list", "--local")
    assert local.returncode == 0, local.stderr
    assert local.stdout.splitlines() == ["session", "list", "--local"]


def test_keyless_default_preserves_mcp_target(client: dict[str, str]) -> None:
    client.update(AGENTSVIEW_SERVER=OTHER, AGENTSVIEW_MEMORY_SERVER=HUB)
    proc = invoke(client, "mcp")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["mcp"]


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("AGENTSVIEW_SERVER", "AGENTSVIEW_SERVER_TOKEN_FILE"),
        ("AGENTSVIEW_REMOTE_URL", "AGENTSVIEW_REMOTE_TOKEN_FILE"),
    ],
)
def test_override_keeps_its_own_key(client: dict[str, str], url: str, key: str) -> None:
    client["AGENTSVIEW_REMOTE_TOKEN_FILE"] = "saved-key"
    client.update(
        {url: OTHER, key: "other-key"}, EXPECTED_URL=OTHER, EXPECTED_KEY="other-key"
    )
    proc = invoke(client, "session", "list")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["session", "list"]


@pytest.mark.parametrize(
    "args",
    [
        ["why", "abc1234"],
        ["friction", "groups"],
        ["session", "watch", "id"],
        ["session", "prune", "--dry-run"],
        ["session", "--json", "prune", "--dry-run"],
        ["recall", "import", "accepted.jsonl"],
        ["skills", "install", "--harness", "agents"],
    ],
)
def test_commands_without_saved_remote_keep_explicit_routing(
    client: dict[str, str], args: list[str]
) -> None:
    # Local-only commands must still refuse an implicit hub target, especially prune.
    proc = invoke(client, *args)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        args[0],
        "--server",
        HUB,
        "--server-token-file",
        client["HOME"] + "/key",
        *args[1:],
    ]


@pytest.mark.parametrize(
    "args",
    [
        ["friction", "groups", "--server=" + OTHER],
        ["skills", "install", "--help"],
        ["skills", "install", "--server", ""],
        ["friction", "groups", "--server", OTHER],
        ["mcp", "calls"],
        ["mcp", "status"],
        ["project", "identities"],
        ["report", "usage", "statusline"],
        ["source", "sync", "--host", "mac"],
        ["daemon", "status"],
    ],
)
def test_passthrough(client: dict[str, str], args: list[str]) -> None:
    client["AGENTSVIEW_SERVER"] = OTHER
    proc = invoke(client, *args)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == args


def test_missing_pin_never_selects_a_newer_cached_install(
    client: dict[str, str],
) -> None:
    home = Path(client["HOME"])
    cached = home / ".local/share/mise/installs/github-kenn-io-agentsview/4.5.6"
    cached.mkdir(parents=True)
    (home / "real").rename(cached / "agentsview")
    assert invoke(client, "version").returncode == 127


@pytest.mark.parametrize(
    ("server", "group", "verb"),
    [
        ("AGENTSVIEW_SERVER", "session", "list"),
        ("AGENTSVIEW_SKILLS_SERVER", "skills", "install"),
    ],
)
def test_changed_server_drops_the_login_shell_key(
    client: dict[str, str], server: str, group: str, verb: str
) -> None:
    # Shell startup sources env.sh before the caller changes just the URL.
    client.update({server: OTHER, server + "_TOKEN_FILE": client["HOME"] + "/key"})
    proc = invoke(client, group, verb)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [group, "--server", OTHER, verb]


def test_native_tailnet_target_bypasses_the_local_proxy(client: dict[str, str]) -> None:
    remote = "https://fixture.example.ts.net/api"
    client.update(
        AGENTSVIEW_REMOTE_URL=remote,
        DOTFILES_TS_PROXY_PORT="0",
        HTTPS_PROXY="http://127.0.0.1:1",
    )
    proc = invoke(client, "session", "list")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["session", "--server", remote, "list"]
