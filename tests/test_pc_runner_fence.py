"""Exercise the launcher network preflight with local command stubs."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHER = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets/pc/gha-slot"
)
FORWARD_RULES = [
    "-A DOCKER-USER -d 10.0.0.0/8 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
    "-A DOCKER-USER -d 172.16.0.0/12 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
    "-A DOCKER-USER -d 192.168.0.0/16 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
    "-A DOCKER-USER -d 100.64.0.0/10 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
    "-A DOCKER-USER -d 169.254.0.0/16 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
    "-A DOCKER-USER -d 224.0.0.0/4 -i br-gha -m conntrack --ctstate NEW -j ufw-docker-logging-deny",
]


def _netguard() -> str:
    source = LAUNCHER.read_text()
    start = source.index("netguard() {")
    end = source.index("\n}\n\ncheck_service_fence()", start) + 2
    return source[start:end]


def _network(
    *,
    bridge: str = "br-gha",
    ipv6: bool = False,
    internal: bool = False,
    subnet: str = "172.30.0.0/24",
) -> dict[str, object]:
    return {
        "Name": "gha-jobs",
        "Driver": "bridge",
        "Internal": internal,
        "EnableIPv6": ipv6,
        "Options": {"com.docker.network.bridge.name": bridge},
        "IPAM": {"Config": [{"Subnet": subnet, "Gateway": "172.30.0.1"}]},
    }


def _run_netguard(
    tmp_path: Path,
    *,
    rules: list[str] | None = None,
    network: dict[str, object] | None = None,
    host_input: bool = True,
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    if bash is None or jq is None:
        pytest.skip(
            "Bash and jq are required to exercise the launcher network preflight"
        )
    docker_rules = rules if rules is not None else FORWARD_RULES
    inspect_json = [network if network is not None else _network()]
    allowed_destinations = " ".join(
        rule.split("-d ", 1)[1].split(" ", 1)[0]
        for rule in docker_rules
        if "-d " in rule
    )
    script = f"""\
set -euo pipefail
NET=gha-jobs NET_SUBNET=172.30.0.0/24
ALLOWED_DESTINATIONS={json.dumps(f" {allowed_destinations} ")}
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
docker() {{
  [[ "$1" == network && "$2" == inspect && "$3" == gha-jobs ]] || return 2
  cat <<'JSON'
{json.dumps(inspect_json)}
JSON
}}
iptables() {{
  case "$*" in
    '-t mangle -C FORWARD -i br-gha -o tailscale0 -j DROP') return 0 ;;
    '-C DOCKER-USER '*)
      [[ "$ALLOWED_DESTINATIONS" == *" ${{10}} "* ]] ;;
    '-S DOCKER-USER')
      cat <<'RULES'
{chr(10).join([*docker_rules, "-A DOCKER-USER -j RETURN"])}
RULES
      ;;
    '-C ufw-before-input -i br-gha -m conntrack --ctstate NEW -j DROP') return {0 if host_input else 1} ;;
    *) return 2 ;;
  esac
}}
{_netguard()}
netguard
"""
    return subprocess.run(
        [bash, "-c", script],
        env={**os.environ, "PATH": f"{Path(jq).parent}:{os.environ.get('PATH', '')}"},
        check=False,
        text=True,
        capture_output=True,
        cwd=tmp_path,
    )


def test_netguard_accepts_exact_network_and_six_forward_rules(tmp_path: Path) -> None:
    result = _run_netguard(tmp_path)

    assert result.returncode == 0, result.stderr


def test_netguard_rejects_a_duplicate_that_hides_a_missing_destination(
    tmp_path: Path,
) -> None:
    rules = [*FORWARD_RULES[:-1], FORWARD_RULES[0]]
    result = _run_netguard(tmp_path, rules=rules)

    assert result.returncode != 0
    assert "missing from DOCKER-USER" in result.stderr


def test_netguard_rejects_rules_after_the_terminal_return(tmp_path: Path) -> None:
    rules = [*FORWARD_RULES, "-A DOCKER-USER -j RETURN"]
    rules.insert(0, "-A DOCKER-USER -j RETURN")
    result = _run_netguard(tmp_path, rules=rules)

    assert result.returncode != 0
    assert "not effective before DOCKER-USER returns" in result.stderr


@pytest.mark.parametrize(
    ("network", "diagnostic"),
    [
        (_network(bridge="docker0"), "unexpected bridge"),
        (_network(ipv6=True), "unexpected bridge"),
        (_network(internal=True), "unexpected bridge"),
        (_network(subnet="172.31.0.0/24"), "unexpected bridge"),
    ],
)
def test_netguard_rejects_unsafe_bridge_settings(
    tmp_path: Path, network: dict[str, object], diagnostic: str
) -> None:
    result = _run_netguard(tmp_path, network=network)

    assert result.returncode != 0
    assert diagnostic in result.stderr


def test_netguard_requires_the_exact_host_input_drop(tmp_path: Path) -> None:
    result = _run_netguard(tmp_path, host_input=False)

    assert result.returncode != 0
    assert "host-input drop is missing" in result.stderr


def test_launcher_help_describes_toolchains_qualification_order() -> None:
    source = LAUNCHER.read_text()

    assert "gha-slot compiler-once" not in source.split("set -euo pipefail", 1)[0]
    assert (
        "warms legacy slots; toolchains must be warmed and qualified separately"
        in source
    )
    assert "mise run pc:qualify-once toolchains" in source
