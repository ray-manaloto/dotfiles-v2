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


def _launcher_function(start_marker: str, end_marker: str) -> str:
    source = LAUNCHER.read_text()
    start = source.index(start_marker)
    end = source.index(end_marker, start) + 2
    return source[start:end]


def _service_fence() -> str:
    function = _launcher_function("check_service_fence() {", "\n}\n\nensure_volumes()")
    for executable in ("/usr/bin/systemctl", "/usr/bin/iptables", "/usr/bin/ip6tables"):
        if executable not in function:
            pytest.fail(
                f"launcher fence path changed; refusing unmocked execution: {executable}"
            )
    return (
        function.replace("/usr/bin/systemctl", "systemctl")
        .replace("/usr/bin/iptables", "iptables")
        .replace("/usr/bin/ip6tables", "ip6tables")
    )


def _once() -> str:
    return _launcher_function("once() {", "\n}\n\ntest_run()")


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


def _run_registration(
    tmp_path: Path, failure: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    if bash is None or jq is None:
        pytest.skip("Bash and jq are required to exercise launcher registration")
    hook = tmp_path / "toolchains-admit.sh"
    hook.write_text("fixture")
    events = tmp_path / "events.txt"
    script = f"""\
set -euo pipefail
FAILURE={json.dumps(failure)}
EVENTS={json.dumps(str(events))}
OWNER=ray-manaloto REPO=toolchains SCOPE=org RUNNERS=/orgs/ray-manaloto/actions/runners
SLOT=toolchains GROUP_ID=42 LABELS=self-hosted,linux,x64,toolchains-build-v1
TOOLCHAINS_HOOK={json.dumps(str(hook))}
TOKEN=fixture IMAGE=fixture SEED=true MAXMIN=25
exec 7<>/dev/null
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
record() {{ printf '%s\\n' "$*" >> "$EVENTS"; }}
SERVICE_CALLS=0 IPV4_INPUT_CALLS=0 IPV4_TAILNET_CALLS=0 IPV6_INPUT_CALLS=0
check_result() {{
  local check=$1 count
  case "$check" in
    service) SERVICE_CALLS=$((SERVICE_CALLS + 1)); count=$SERVICE_CALLS ;;
    ipv4-input) IPV4_INPUT_CALLS=$((IPV4_INPUT_CALLS + 1)); count=$IPV4_INPUT_CALLS ;;
    ipv4-tailnet) IPV4_TAILNET_CALLS=$((IPV4_TAILNET_CALLS + 1)); count=$IPV4_TAILNET_CALLS ;;
    ipv6-input) IPV6_INPUT_CALLS=$((IPV6_INPUT_CALLS + 1)); count=$IPV6_INPUT_CALLS ;;
    *) return 2 ;;
  esac
  record "$check-$count"
  [[ "$FAILURE" != "$check-$count" ]]
}}
systemctl() {{
  [[ "$*" == 'is-active --quiet gha-fence.service' ]] || return 2
  check_result service
}}
iptables() {{
  case "$*" in
    '-t mangle -C INPUT -i br-gha -m conntrack --ctstate NEW -j DROP')
      check_result ipv4-input ;;
    '-t mangle -C FORWARD -i br-gha -o tailscale0 -j DROP')
      check_result ipv4-tailnet ;;
    *) return 2 ;;
  esac
}}
ip6tables() {{
  [[ "$#" -eq 15 && "$1" == -t && "$2" == mangle && "$3" == -C &&
     "$4" == INPUT && "$5" == -i && "$6" == br-gha && "$7" == '!' &&
     "$8" == -p && "$9" == ipv6-icmp && "${{10}}" == -m &&
     "${{11}}" == conntrack && "${{12}}" == --ctstate && "${{13}}" == NEW &&
     "${{14}}" == -j && "${{15}}" == DROP ]] || return 2
  check_result ipv6-input
}}
load_slot() {{ SLOT=$1; }}
slot_runtime_lock() {{ :; }}
qualification_lock() {{ :; }}
require_toolchains_service_disabled() {{ :; }}
check_toolchains_memory_budget() {{ :; }}
maybe_wipe() {{ :; }}
ensure_volumes() {{ :; }}
check_toolchains_group() {{ :; }}
app_token() {{ printf fixture-token; }}
cfg() {{ printf 'https://api.example.test'; }}
stat() {{ printf '0:555'; }}
flock() {{ :; }}
mapfile() {{ args=(run -d --name runner); }}
job_args() {{ printf '%s\\n' run -d --name "$1"; }}
docker() {{ case "$1" in run) printf 'cid-123\\n' ;; rm) : ;; *) return 2 ;; esac; }}
wait_for_runner() {{ :; }}
curl() {{ printf 204; }}
api() {{
  if [[ "$1" == POST ]]; then
    record POST
    printf '%s\\n' '{{"runner":{{"id":321}},"encoded_jit_config":"opaque"}}'
  else
    return 2
  fi
}}
{_service_fence()}
{_once()}
once toolchains manual
"""
    result = subprocess.run(
        [bash, "-c", script],
        env={**os.environ, "PATH": f"{Path(jq).parent}:{os.environ.get('PATH', '')}"},
        check=False,
        text=True,
        capture_output=True,
        cwd=tmp_path,
    )
    return result, events


@pytest.mark.parametrize(
    ("failure", "expected_checks"),
    [
        ("service-1", ["service-1"]),
        ("ipv4-input-1", ["service-1", "ipv4-input-1"]),
        (
            "ipv4-tailnet-1",
            ["service-1", "ipv4-input-1", "ipv4-tailnet-1"],
        ),
        (
            "ipv6-input-1",
            ["service-1", "ipv4-input-1", "ipv4-tailnet-1", "ipv6-input-1"],
        ),
        (
            "service-2",
            [
                "service-1",
                "ipv4-input-1",
                "ipv4-tailnet-1",
                "ipv6-input-1",
                "service-2",
            ],
        ),
        (
            "ipv4-input-2",
            [
                "service-1",
                "ipv4-input-1",
                "ipv4-tailnet-1",
                "ipv6-input-1",
                "service-2",
                "ipv4-input-2",
            ],
        ),
        (
            "ipv4-tailnet-2",
            [
                "service-1",
                "ipv4-input-1",
                "ipv4-tailnet-1",
                "ipv6-input-1",
                "service-2",
                "ipv4-input-2",
                "ipv4-tailnet-2",
            ],
        ),
        (
            "ipv6-input-2",
            [
                "service-1",
                "ipv4-input-1",
                "ipv4-tailnet-1",
                "ipv6-input-1",
                "service-2",
                "ipv4-input-2",
                "ipv4-tailnet-2",
                "ipv6-input-2",
            ],
        ),
    ],
)
def test_once_fence_prerequisite_failures_prevent_jit_post(
    tmp_path: Path, failure: str, expected_checks: list[str]
) -> None:
    result, events = _run_registration(tmp_path, failure)

    assert result.returncode != 0
    calls = events.read_text().splitlines()
    assert "POST" not in calls
    assert calls == expected_checks


def test_once_checks_all_service_fences_before_jit_post(tmp_path: Path) -> None:
    result, events = _run_registration(tmp_path, "none")

    assert result.returncode == 0, result.stderr
    calls = events.read_text().splitlines()
    prerequisites = [
        "service",
        "ipv4-input",
        "ipv4-tailnet",
        "ipv6-input",
    ]
    assert calls[:4] == [f"{check}-1" for check in prerequisites]
    assert calls[4:8] == [f"{check}-2" for check in prerequisites]
    assert calls[8] == "POST"
