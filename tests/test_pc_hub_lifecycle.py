"""Telemetry lifecycle fixtures (pc-hub-telemetry-lifecycle): staged activation, B1/B2 switch, doctor modes.

Every behavioural fixture here was written red-first: the assertions fail on main (`dedeb2f`) for the
named reason before the lifecycle slice fixes it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from pc_hub.config import (
    LIVE_TELEMETRY_CONTAINERS,
    OCCUPIED_PC_PORTS,
    TELEMETRY_CREDENTIAL_MOUNTS,
    validate_pc_hub_repo,
)

DOCKER_FIXTURES = os.environ.get("PC_HUB_DOCKER_FIXTURES") == "1"
needs_docker = pytest.mark.skipif(
    not (DOCKER_FIXTURES and shutil.which("docker")),
    reason="set PC_HUB_DOCKER_FIXTURES=1 with a reachable Docker daemon (entrypoint needs bash 4+)",
)
BASH5_IMAGE = "bash:5.2"

REPO_ROOT = Path(__file__).resolve().parents[1]
HUB_TASKS_DIR = REPO_ROOT / "tasks" / "hub"
PC_HUB_DIR = REPO_ROOT / "docker" / "pc-hub"
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

SERVE_FRONT_DOOR = json.dumps(
    {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {
            "pc.example.ts.net:443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8880"}}
            }
        },
    }
)


def test_telemetry_guard_requires_four_distinct_named_credentials(
    tmp_path: Path,
) -> None:
    guard = PC_HUB_DIR / "lgtm" / "guard.sh"
    values = {
        "otel_ingest_token": "fixture" + "-producer-" + "a1" * 20,
        "otel_hop_token": "fixture" + "-hop-" + "b2" * 20,
        "grafana_admin_password": "fixture" + "-admin-" + "c3" * 12,
        "grafana_viewer_password": "fixture" + "-viewer-" + "d4" * 12,
    }

    def write_files(contents: dict[str, str]) -> list[Path]:
        paths = []
        for name, value in contents.items():
            path = tmp_path / name
            path.write_text(value, encoding="utf-8")
            paths.append(path)
        return paths

    paths = write_files(values)
    good = subprocess.run(
        ["/bin/sh", str(guard), *(str(path) for path in paths)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert good.returncode == 0, good.stderr

    same_token = dict(values, otel_hop_token=values["otel_ingest_token"])
    duplicate = subprocess.run(
        ["/bin/sh", str(guard), *(str(path) for path in write_files(same_token))],
        capture_output=True,
        text=True,
        check=False,
    )
    assert duplicate.returncode == 64
    assert "reuses another secret's value" in duplicate.stderr

    missing_hop = dict(values)
    missing_hop.pop("otel_hop_token")
    missing_paths = write_files(missing_hop)
    missing_paths.append(tmp_path / "absent" / "otel_hop_token")
    missing = subprocess.run(
        ["/bin/sh", str(guard), *(str(path) for path in missing_paths)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 64
    assert "otel_hop_token is missing or unreadable" in missing.stderr
    for result in (good, duplicate, missing):
        assert not any(
            value in result.stdout + result.stderr for value in values.values()
        )

    wrong_count = subprocess.run(
        ["/bin/sh", str(guard), *(str(path) for path in paths[:-1])],
        capture_output=True,
        text=True,
        check=False,
    )
    assert wrong_count.returncode == 64
    assert "expected exactly four secret files" in wrong_count.stderr


def _stub(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _seed_repo(root: Path) -> None:
    """Copy the files `validate_pc_hub_repo` reads (mirrors tests/test_pc_hub.py::_seed_minimal_hub_repo)."""
    for rel in (
        "docker/pc-hub/compose.yaml",
        "docker/pc-hub/Caddyfile",
        "docker/pc-hub/searxng/settings.yml",
        "docker/pc-hub/otelcol/config.yaml",
        "docker/pc-hub/lgtm/loki-config.yaml",
        "docker/pc-hub/lgtm/tempo-config.yaml",
        "docker/pc-hub/lgtm/grafana-dashboards.yaml",
        "docker/pc-hub/lgtm/pyroscope-config.yaml",
        "docker/pc-hub/lgtm/otelcol-config.yaml",
        "docker/pc-hub/lgtm/entrypoint.sh",
        "docker/pc-hub/lgtm/guard.sh",
        "docker/pc-hub/telemetry-gate.Caddyfile",
        "docker/mac-agent/compose.yaml",
        "unix/home/.config/mise/config.toml",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, root / rel)
    for extra in ("docker/pc-hub/Caddyfile.b1",):
        src = REPO_ROOT / extra
        if src.exists():
            shutil.copy2(src, root / extra)
    shutil.copytree(
        PC_HUB_DIR / "lgtm" / "dashboards", root / "docker/pc-hub/lgtm/dashboards"
    )


# --- blocker 3: structural validation of the lgtm overrides --------------------------------------


def test_loki_port_change_is_caught_by_the_offline_validator(tmp_path: Path) -> None:
    """EGM cited a Loki port edit passing at 52aec08; #323's LGTM_FILE_SHA256 already closes it."""
    _seed_repo(tmp_path)
    loki = tmp_path / "docker/pc-hub/lgtm/loki-config.yaml"
    loki.write_text(
        loki.read_text(encoding="utf-8").replace(
            "http_listen_port: 3100", "http_listen_port: 3101"
        ),
        encoding="utf-8",
    )
    outcome = validate_pc_hub_repo(tmp_path)
    assert outcome.ok is False
    assert any("loki-config.yaml" in v for v in outcome.violations)


@pytest.mark.parametrize(
    ("mutation", "needle"),
    [
        ("provider_flag", "grafana-dashboards.yaml"),
        ("stray_yaml", "dashboards"),
        ("stray_provider", "dashboards"),
        ("invalid_json", "dashboards"),
    ],
)
def test_grafana_provisioning_inputs_are_structurally_validated(
    tmp_path: Path, mutation: str, needle: str
) -> None:
    """Red on main: the provider file and the dashboards dir had no fingerprint or structure check."""
    _seed_repo(tmp_path)
    lgtm = tmp_path / "docker/pc-hub/lgtm"
    if mutation == "provider_flag":
        prov = lgtm / "grafana-dashboards.yaml"
        prov.write_text(
            prov.read_text(encoding="utf-8").replace(
                "foldersFromFilesStructure: false", "foldersFromFilesStructure: true"
            ),
            encoding="utf-8",
        )
    elif mutation == "stray_yaml":
        (lgtm / "dashboards" / "extra.yaml").write_text("a: 1\n", encoding="utf-8")
    elif mutation == "stray_provider":
        (lgtm / "dashboards" / "provider.yml").write_text(
            "apiVersion: 1\nproviders: []\n", encoding="utf-8"
        )
    else:
        (lgtm / "dashboards" / "ai-harness-usage.json").write_text(
            "{not json", encoding="utf-8"
        )
    outcome = validate_pc_hub_repo(tmp_path)
    assert outcome.ok is False, "mutated Grafana provisioning input passed validation"
    assert any(needle in v for v in outcome.violations), outcome.violations


# --- blocker 5: Scrutiny's tailnet port --------------------------------------------------------


def test_scrutiny_port_is_reserved_and_tied_to_disk_health_conf() -> None:
    conf = (REPO_ROOT / "unix/home/.config/mise/assets/pc/disk-health.conf").read_text(
        encoding="utf-8"
    )
    match = re.search(r"^SCRUTINY_PORT=(\d+)$", conf, re.MULTILINE)
    assert match is not None
    assert int(match.group(1)) in OCCUPIED_PC_PORTS


# --- follow-up F3: legacy-secret cleanup fails closed ---------------------------------------------


def _remote_secrets_script() -> str:
    text = (HUB_TASKS_DIR / "up").read_text(encoding="utf-8")
    match = re.search(r"<<'REMOTE_SECRETS'\n(.*?)\nREMOTE_SECRETS\n", text, re.DOTALL)
    assert match is not None
    return match.group(1)


def test_legacy_secret_cleanup_fails_closed_on_a_grep_read_error(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    (home / ".config/board").mkdir(parents=True)
    (home / ".config/agentsview").mkdir(parents=True)
    state.mkdir()
    secrets = state / "hub-secrets.env"
    beszel_token = "fixture" + "-beszel-token"
    searxng_secret = "fixture" + "-searxng-secret"
    legacy_ingest = "fixture" + "-legacy-ingest"
    secrets.write_text(
        f"BESZEL_TOKEN={beszel_token}\n"
        f"SEARXNG_SECRET={searxng_secret}\n"
        f"PC_HUB_OTEL_INGEST_TOKEN={legacy_ingest}\n",
        encoding="utf-8",
    )
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # `grep -vE` (the cleanup) hits a read error (exit 2); every other grep is the real one.
    _stub(
        stubs / "grep",
        'for a in "$@"; do if [ "$a" = "-vE" ]; then exit 2; fi; done\nexec /usr/bin/grep "$@"\n',
    )
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", _remote_secrets_script()],
        env={
            "PATH": f"{stubs}:{SAFE_PATH}",
            "STATE_DIR": str(state),
            "REMOTE_HOME": str(home),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    content = secrets.read_text(encoding="utf-8")
    assert f"BESZEL_TOKEN={beszel_token}" in content, (
        "a grep read error truncated hub-secrets.env"
    )
    assert f"SEARXNG_SECRET={searxng_secret}" in content
    assert res.returncode != 0


def test_legacy_secret_cleanup_still_drops_legacy_lines(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    (home / ".config/board").mkdir(parents=True)
    (home / ".config/agentsview").mkdir(parents=True)
    state.mkdir()
    secrets = state / "hub-secrets.env"
    # Only legacy lines: `grep -v` selects nothing (exit 1), which is a legitimate empty result.
    secrets.write_text(
        "PC_HUB_OTEL_INGEST_TOKEN=" + "fixture" + "-legacy-ingest\n"
        "PC_HUB_GRAFANA_ADMIN_PASSWORD=" + "fixture" + "-legacy-password\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", _remote_secrets_script()],
        env={"PATH": SAFE_PATH, "STATE_DIR": str(state), "REMOTE_HOME": str(home)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    content = secrets.read_text(encoding="utf-8")
    assert "legacy-minted" not in content
    assert re.search(r"^BESZEL_TOKEN=[0-9a-f]{48}$", content, re.MULTILINE)


# --- follow-up F2: the viewer account is pinned to Viewer or the container fails -------------------


CURL_STUB = r"""
log="${CURL_LOG:?}"
if [[ -n ${GRAFANA_API_USER:-} || -n ${GRAFANA_API_PASS:-} ]]; then
	printf '499'
	exit 0
fi
cfg="" ; out="" ; url=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
	case "${args[i]}" in
	-K) cfg="${args[i + 1]}" ;;
	-o) out="${args[i + 1]}" ;;
	http*) url="${args[i]}" ;;
	esac
done
method=GET
user=""
if [[ -n ${cfg} ]]; then
	content="$(cat "${cfg}")"
	user="$(printf '%s\n' "${content}" | sed -n 's/^user = "\([^:]*\):.*"$/\1/p')"
	method="$(printf '%s\n' "${content}" | sed -n 's/^request = "\(.*\)"$/\1/p')"
	url="$(printf '%s\n' "${content}" | sed -n 's/^url = "\(.*\)"$/\1/p')"
fi
path="${url#http://127.0.0.1:3000/grafana}"
printf '%s %s\n' "${method}" "${path}" >>"${log}"
code=200
case "${method} ${path}" in
	"GET /api/user")
		if [[ ${user} != pc-hub-viewer ]]; then code=400; else code="${VIEWER_AUTH_CODE:-200}"; fi
		;;
	"PUT /api/admin/users/7/password") code="${PASS_ROTATE_CODE:-200}" ;;
	"PATCH /api/org/users/7") code="${PATCH_ROLE_CODE:-200}" ;;
	"PUT /api/admin/users/7/permissions") code="${PERM_CODE:-200}" ;;
	"GET /api/health") code="${HEALTH_CODE:-200}" ;;
esac
[[ -z ${out} ]] || printf '{"id":7,"isGrafanaAdmin":true}' >"${out}"
printf '%s' "${code}"
"""


def _run_entrypoint(
    tmp_path: Path, main_body: str = "exec sleep 6\n", **extra_env: str
) -> tuple[int, float, list[str]]:
    root = tmp_path / "otel-lgtm"
    root.mkdir()
    _stub(root / "entrypoint.sh", main_body)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "grafana_admin_password").write_text(
        "fixture" + "-grafana-admin-" + "A" * 32, encoding="utf-8"
    )
    (secrets / "grafana_viewer_password").write_text(
        "fixture" + "-grafana-viewer-" + "B" * 32, encoding="utf-8"
    )
    script = (PC_HUB_DIR / "lgtm" / "entrypoint.sh").read_text(encoding="utf-8")
    script = script.replace("/otel-lgtm", str(root))
    wrapper = tmp_path / "entrypoint.sh"
    wrapper.write_text(script, encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stub(stubs / "curl", CURL_STUB)
    log = tmp_path / "curl.log"
    env = {
        "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin",
        "PC_HUB_SECRETS_MOUNT": str(secrets),
        "CURL_LOG": str(log),
        **extra_env,
    }
    # The entrypoint needs bash 4+ (`${value,,}`); macOS ships 3.2, so run it in the pinned bash image.
    cmd = ["docker", "run", "--rm", "-v", f"{tmp_path}:{tmp_path}"]
    for key, value in env.items():
        cmd += ["-e", f"{key}={value}"]
    cmd += [BASH5_IMAGE, "bash", str(wrapper)]
    start = time.monotonic()
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    return (
        res.returncode,
        time.monotonic() - start,
        log.read_text(encoding="utf-8").splitlines() if log.exists() else [],
    )


@needs_docker
def test_viewer_role_pin_failure_stops_the_container(tmp_path: Path) -> None:
    # 4xx avoids the 15s 5xx retry backoff outlasting main_body="exec sleep 6", isolating provision_viewer's exit 64.
    rc, elapsed, calls = _run_entrypoint(tmp_path, PATCH_ROLE_CODE="400")
    assert "PATCH /api/org/users/7" in calls
    assert rc == 64 and elapsed < 5.5, (
        "a failed Viewer role pin left the container running with an unpinned account"
    )


@needs_docker
def test_viewer_server_admin_flag_is_cleared_or_the_container_stops(
    tmp_path: Path,
) -> None:
    rc, elapsed, calls = _run_entrypoint(tmp_path, PERM_CODE="403")
    assert "PUT /api/admin/users/7/permissions" in calls
    assert rc != 0 and elapsed < 5.5


@needs_docker
def test_image_entrypoint_exit_stops_the_wrapper_before_provisioning_gives_up(
    tmp_path: Path,
) -> None:
    rc, elapsed, _calls = _run_entrypoint(
        tmp_path, main_body="sleep 1\nexit 3\n", HEALTH_CODE="503"
    )
    assert rc == 3 and elapsed < 20, (
        "the wrapper kept waiting for viewer provisioning after the image entrypoint exited"
    )


@needs_docker
def test_image_entrypoint_clean_exit_is_still_a_failure_when_not_stopping(
    tmp_path: Path,
) -> None:
    rc, elapsed, _calls = _run_entrypoint(
        tmp_path, main_body="sleep 1\nexit 0\n", HEALTH_CODE="503"
    )
    assert rc == 1 and elapsed < 20


@needs_docker
def test_image_entrypoint_clean_exit_after_provisioning_still_fails(
    tmp_path: Path,
) -> None:
    rc, _elapsed, calls = _run_entrypoint(tmp_path, main_body="sleep 4\nexit 0\n")
    assert "PUT /api/admin/users/7/permissions" in calls
    assert rc == 1


@needs_docker
def test_viewer_account_pinned_when_every_call_succeeds(tmp_path: Path) -> None:
    rc, elapsed, calls = _run_entrypoint(tmp_path)
    assert "PATCH /api/org/users/7" in calls
    assert "PUT /api/admin/users/7/permissions" in calls
    # The stub entrypoint ends cleanly on its own, which the wrapper reports as an unexpected exit; the point
    # here is that a fully pinned account never stops the container early.
    assert rc == 1 and elapsed >= 5.5


@needs_docker
def test_viewer_password_skips_rotation_when_current_password_works(
    tmp_path: Path,
) -> None:
    rc, elapsed, calls = _run_entrypoint(
        tmp_path, VIEWER_AUTH_CODE="200", PASS_ROTATE_CODE="400"
    )
    assert "GET /api/user" in calls
    assert "PUT /api/admin/users/7/password" not in calls
    assert "PATCH /api/org/users/7" in calls
    assert "PUT /api/admin/users/7/permissions" in calls
    assert rc == 1 and elapsed >= 5.5


@needs_docker
def test_viewer_password_rotates_when_current_password_is_rejected(
    tmp_path: Path,
) -> None:
    rc, elapsed, calls = _run_entrypoint(
        tmp_path, VIEWER_AUTH_CODE="401", PASS_ROTATE_CODE="200"
    )
    assert "GET /api/user" in calls
    assert "PUT /api/admin/users/7/password" in calls
    assert "PATCH /api/org/users/7" in calls
    assert "PUT /api/admin/users/7/permissions" in calls
    assert rc == 1 and elapsed >= 5.5


@needs_docker
def test_viewer_password_check_failure_stops_the_container(tmp_path: Path) -> None:
    rc, elapsed, calls = _run_entrypoint(tmp_path, VIEWER_AUTH_CODE="403")
    assert "GET /api/user" in calls
    assert "PUT /api/admin/users/7/password" not in calls
    assert rc == 64 and elapsed < 5.5


# --- blocker 5: hub:doctor --expect ----------------------------------------------------------------


def _doctor_env(
    tmp_path: Path, live: dict[str, object], expect: str | None
) -> dict[str, str]:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    live_file = tmp_path / "live.json"
    live_file.write_text(json.dumps(live), encoding="utf-8")
    # The stub ssh swallows the heredoc script and answers with the canned probe JSON.
    _stub(stubs / "ssh", f'cat >/dev/null\ncat "{live_file}"\n')
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("usage_") and k != "container"
    }
    env["PATH"] = f"{stubs}:{Path(sys.executable).parent}:{SAFE_PATH}"
    env["usage_json"] = "true"
    if expect is not None:
        env["usage_expect"] = expect
    return env


def _live_without_telemetry() -> dict[str, object]:
    """A healthy B1 probe as main's doctor understood it: every check ok, nothing telemetry-shaped present."""
    return {
        "ok": True,
        "errors": [],
        "tailscale": {
            "serve_rc": 0,
            "serve_json": SERVE_FRONT_DOOR,
            "funnel_rc": 0,
            "funnel_json": "{}",
        },
    }


def test_doctor_expect_b2_fails_when_the_telemetry_profile_is_missing(
    tmp_path: Path,
) -> None:
    """Red on main: offline passes, the probe is healthy, no telemetry container exists, exit 0."""
    res = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "doctor")],
        env=_doctor_env(tmp_path, _live_without_telemetry(), "b2"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, res.stdout + res.stderr
    assert (
        "telemetry facts missing" in res.stdout + res.stderr
        or "absent" in res.stdout + res.stderr
    )


def test_doctor_rejects_offline_combined_with_expect(tmp_path: Path) -> None:
    env = _doctor_env(tmp_path, _live_without_telemetry(), "b2")
    env["usage_offline"] = "true"
    res = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "doctor")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2, res.stdout + res.stderr


def test_live_doctor_rejects_equal_or_missing_hop_credential_without_echoing_values(
    tmp_path: Path,
) -> None:
    doctor = (HUB_TASKS_DIR / "doctor").read_text(encoding="utf-8")
    remote = doctor.split("python3 - <<'PY'\n", 1)[1].split("\nPY\nREMOTE_DOC", 1)[0]
    home = tmp_path / "home"
    secret_dir = home / ".local/state/pc-hub/telemetry-secrets"
    secret_dir.mkdir(parents=True)
    producer = "fixture" + "-producer-" + "e5" * 20
    hop = "fixture" + "-hop-" + "f6" * 20
    admin_password = "fixture" + "-admin"
    viewer_password = "fixture" + "-viewer"
    stale_hop = "stale" + "-hop"
    producer_path = secret_dir / "otel_ingest_token"
    hop_path = secret_dir / "otel_hop_token"
    producer_path.write_text(producer, encoding="utf-8")
    hop_path.write_text(hop, encoding="utf-8")

    paths = {
        "otel_ingest_token": producer_path,
        "otel_hop_token": hop_path,
        "grafana_admin_password": secret_dir / "grafana_admin_password",
        "grafana_viewer_password": secret_dir / "grafana_viewer_password",
    }
    paths["grafana_admin_password"].write_text(admin_password, encoding="utf-8")
    paths["grafana_viewer_password"].write_text(viewer_password, encoding="utf-8")
    for path in paths.values():
        path.chmod(0o400)
    mounts = {}
    mounted_values = {}
    for container, target_map in TELEMETRY_CREDENTIAL_MOUNTS.items():
        mounts[container] = []
        for target, filename in target_map.items():
            mounts[container].append(
                {
                    "Destination": target,
                    "Source": str(paths[filename]),
                    "Type": "bind",
                    "RW": False,
                }
            )
            mounted_values[f"{container}:{target}"] = paths[filename].read_text(
                encoding="utf-8"
            )

    fixture_credentials = (producer, hop, admin_password, viewer_password, stale_hop)

    def assert_no_fixture_credentials(result: subprocess.CompletedProcess[str]) -> None:
        output = result.stdout + result.stderr
        assert all(value not in output for value in fixture_credentials)

    mount_data = tmp_path / "mounts.json"
    mount_data.write_text(json.dumps(mounts), encoding="utf-8")
    mounted_data = tmp_path / "mounted-values.json"
    mounted_data.write_text(json.dumps(mounted_values), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env python3
import io
import json
import os
import sys
import tarfile

args = sys.argv[1:]
allowed = json.loads(os.environ["PC_HUB_TELEMETRY_ALLOWED"])
mounts = json.load(open(os.environ["DOCKER_MOUNTS_FIXTURE"], encoding="utf-8"))
mounted = json.load(open(os.environ["DOCKER_MOUNTED_VALUES_FIXTURE"], encoding="utf-8"))
if args[0] == "ps":
    for name, image in allowed.items():
        print(f"{name}\\t{image}")
elif args[0] == "port":
    print("4318/tcp -> 127.0.0.1:14318")
elif args[0] == "inspect":
    print(json.dumps([{"Mounts": mounts.get(args[-1], []), "NetworkSettings": {"Networks": {"pc-hub_telemetry": {"IPAddress": "172.29.77.10"}}}}]))
elif args[0] == "cp":
    container, target = args[1].split(":", 1)
    mode = os.environ.get("DOCKER_CP_MODE", "ok")
    if mode == "failed":
        sys.exit(1)
    content = mounted.get(container + ":" + target, "").encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:") as tar:
        entry = tarfile.TarInfo(os.path.basename(target))
        entry.size = len(content)
        tar.addfile(entry, io.BytesIO(content))
    result = archive.getvalue()
    if mode == "truncated":
        result = result[:-10]
    elif mode == "malformed":
        result = b"not a tar"
    sys.stdout.buffer.write(result)
elif args[0] in ("image", "network"):
    print("[]")
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    tailscale = bin_dir / "tailscale"
    tailscale.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        'serve) printf \'%s\\n\' \'{"TCP":{"443":{"HTTPS":true}},"Web":{"pc.example.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8880"}}}}}\' ;;\n'
        "funnel) printf '%s\\n' '{}' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    tailscale.chmod(0o755)
    ss = bin_dir / "ss"
    ss.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    ss.chmod(0o755)

    def run_remote(
        *,
        mounts_override: Mapping[str, object] | None = None,
        mounted_override: dict[str, str] | None = None,
        cp_mode: str = "ok",
    ) -> subprocess.CompletedProcess[str]:
        if mounts_override is not None:
            mount_data.write_text(json.dumps(mounts_override), encoding="utf-8")
        if mounted_override is not None:
            mounted_data.write_text(json.dumps(mounted_override), encoding="utf-8")
        harness = """import os, urllib.error, urllib.request
class _Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *args): return False
def _urlopen(req, timeout=3):
    if isinstance(req, str): req = urllib.request.Request(req)
    url = req.full_url
    auth = req.get_header("Authorization")
    if ":4318/v1/logs" in url:
        assert url == "http://172.29.77.10:4318/v1/logs"
        assert req.get_method() == "POST" and req.data == b'{"resourceLogs":[]}'
        status = 401 if auth == "Bearer " + __import__("os").environ["EXPECTED_PRODUCER"] else 200 if auth == "Bearer " + __import__("os").environ["EXPECTED_HOP"] else 401
    elif "agent-connect" in url:
        status = 200
    elif "/otel/v1/logs" in url or "/grafana/" in url or "/beszel/" in url:
        status = 401
    else:
        status = 404
    if status >= 400:
        raise urllib.error.HTTPError(url, status, "fixture", {}, None)
    return _Response()
class _Opener:
    def open(self, req, timeout=3): return _urlopen(req, timeout)
def _build_opener(*handlers):
    return _Opener()
urllib.request.urlopen = _urlopen
urllib.request.build_opener = _build_opener
exec(REMOTE_SOURCE, globals())
"""
        harness = harness.replace("REMOTE_SOURCE", repr(remote))
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", harness],
            env={
                "HOME": str(home),
                "PATH": f"{bin_dir}:{Path(sys.executable).parent}:{SAFE_PATH}",
                "DOCKER_MOUNTS_FIXTURE": str(mount_data),
                "DOCKER_MOUNTED_VALUES_FIXTURE": str(mounted_data),
                "DOCKER_CP_MODE": cp_mode,
                "PC_HUB_TELEMETRY_ALLOWED": json.dumps(LIVE_TELEMETRY_CONTAINERS),
                "PC_HUB_TELEMETRY_CREDENTIAL_MOUNTS": json.dumps(
                    TELEMETRY_CREDENTIAL_MOUNTS
                ),
                "EXPECTED_PRODUCER": producer,
                "EXPECTED_HOP": mounted_values[
                    "pc-hub-lgtm:/run/pc-hub-secrets/otel_hop_token"
                ],
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert_no_fixture_credentials(result)
        return result

    result = run_remote()
    assert result.returncode == 0, result.stderr
    green = json.loads(result.stdout)
    assert green["ok"] is True, green

    # LGTM must carry the real Grafana credential binds as well as the hop token.
    missing_grafana_bind = {**mounts}
    missing_grafana_bind["pc-hub-lgtm"] = [
        mount
        for mount in missing_grafana_bind["pc-hub-lgtm"]
        if mount["Destination"] != "/run/pc-hub-secrets/grafana_viewer_password"
    ]
    missing_grafana = run_remote(mounts_override=missing_grafana_bind)
    assert "pc-hub-lgtm credential mount set is unexpected" in missing_grafana.stdout
    mount_data.write_text(json.dumps(mounts), encoding="utf-8")

    # Every host credential source must remain owner-readable only.
    paths["grafana_admin_password"].chmod(0o600)
    widened_mode = run_remote()
    assert "Grafana admin credential file mode must be 0400" in widened_mode.stdout
    paths["grafana_admin_password"].chmod(0o400)

    # Equal producer and hop credentials are rejected even when the HTTP fixture accepts that hop value.
    hop_path.chmod(0o600)
    hop_path.write_text(producer, encoding="utf-8")
    hop_path.chmod(0o400)
    mounted_values["pc-hub-lgtm:/run/pc-hub-secrets/otel_hop_token"] = producer
    mounted_data.write_text(json.dumps(mounted_values), encoding="utf-8")
    result = run_remote()
    assert result.returncode == 0, result.stderr
    assert (
        "LGTM hop credential must differ from the producer credential" in result.stdout
    )

    # A stale collector inode and a collector missing the hop bind both fail closed without exposing values.
    stale = dict(mounted_values, **{})
    stale["pc-hub-otelcol:/run/secrets/otel_hop_token"] = stale_hop
    stale_result = run_remote(mounted_override=stale)
    assert (
        "front collector hop mounted credential differs from its source file"
        in stale_result.stdout
    )

    hop_path.chmod(0o600)
    hop_path.write_text(hop, encoding="utf-8")
    hop_path.chmod(0o400)
    for key in (
        "pc-hub-telemetry-guard:/run/pc-hub-secrets/otel_hop_token",
        "pc-hub-otelcol:/run/secrets/otel_hop_token",
        "pc-hub-lgtm:/run/pc-hub-secrets/otel_hop_token",
    ):
        mounted_values[key] = hop
    mounted_data.write_text(json.dumps(mounted_values), encoding="utf-8")

    for mode in ("failed", "truncated", "malformed"):
        invalid_archive = run_remote(cp_mode=mode)
        assert invalid_archive.returncode == 0, invalid_archive.stderr
        expected_error = (
            "mounted credential is missing or unreadable"
            if mode == "failed"
            else "mounted credential archive is invalid"
        )
        assert expected_error in invalid_archive.stdout
        assert producer not in invalid_archive.stdout + invalid_archive.stderr

    no_front_hop = dict(mounts)
    no_front_hop["pc-hub-otelcol"] = [
        mount
        for mount in no_front_hop["pc-hub-otelcol"]
        if mount["Destination"] != "/run/secrets/otel_hop_token"
    ]
    missing_front = run_remote(mounts_override=no_front_hop)
    assert (
        "front collector hop credential mount is missing or unreadable"
        in missing_front.stdout
    )

    hop_path.unlink()
    missing = run_remote(
        mounts_override={
            **mounts,
            "pc-hub-lgtm": [],
        }
    )
    assert missing.returncode == 0, missing.stderr
    assert "LGTM hop credential file is missing or unreadable" in missing.stdout


# --- blocker 5: hub:status uses the parsed Serve allowlist -----------------------------------------


def test_status_tailscale_row_uses_the_parsed_serve_allowlist(tmp_path: Path) -> None:
    """Red on main: a Serve proxy to :18880 contains the substring `8880`, so the row reported OK."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # ssh runs the remote command locally with stubbed pc tools on PATH.
    _stub(
        stubs / "ssh", 'while [ "$#" -gt 1 ]; do shift; done\nexec /bin/bash -c "$1"\n'
    )
    wrong_serve = json.dumps(
        {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {
                "pc.example.ts.net:443": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:18880"}}
                }
            },
        }
    )
    _stub(
        stubs / "tailscale",
        'if [ "$1" = status ]; then echo \'{"Self":{"DNSName":"pc.example.ts.net."}}\'; exit 0; fi\n'
        f"if [ \"$1 $2\" = 'serve status' ]; then echo '{wrong_serve}'; exit 0; fi\n"
        "echo '{}'\n",
    )
    _stub(stubs / "docker", "exit 1\n")
    _stub(stubs / "systemctl", "exit 3\n")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("usage_") and k != "container"
    }
    env["PATH"] = f"{stubs}:{Path(sys.executable).parent}:{SAFE_PATH}"
    env["usage_json"] = "true"
    res = subprocess.run(
        ["bash", str(HUB_TASKS_DIR / "status")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    doc = json.loads(res.stdout)
    row = next(s for s in doc["services"] if s["service"] == "tailscale-serve")
    assert row["state"] == "FAIL", row


def test_legacy_secret_cleanup_never_truncates_when_new_file_cannot_be_written(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    (home / ".config/board").mkdir(parents=True)
    (home / ".config/agentsview").mkdir(parents=True)
    state.mkdir()
    secrets = state / "hub-secrets.env"
    beszel_token = "fixture" + "-beszel-token"
    secrets.write_text(f"BESZEL_TOKEN={beszel_token}\n", encoding="utf-8")
    # A directory squatting on the .new path makes the redirect fail (bash exits 1, like grep's "no match").
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stub(
        stubs / "rm",
        'case "$*" in *hub-secrets.env.new*) exit 0;; esac\nexec /bin/rm "$@"\n',
    )
    (state / "hub-secrets.env.new").mkdir()
    res = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", _remote_secrets_script()],
        env={
            "PATH": f"{stubs}:{SAFE_PATH}",
            "STATE_DIR": str(state),
            "REMOTE_HOME": str(home),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert f"BESZEL_TOKEN={beszel_token}" in secrets.read_text(encoding="utf-8")
    assert res.returncode != 0


def test_hub_up_never_names_telemetry_services_in_either_mode() -> None:
    """B2 hub:up must not create, recreate or stop telemetry: only explicit shared services, no profile."""
    task_text = (HUB_TASKS_DIR / "up").read_text(encoding="utf-8")
    lifecycle_text = (
        REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/lifecycle.py"
    ).read_text(encoding="utf-8")
    assert '"activate-release"' in lifecycle_text
    assert "remote_lifecycle activate-release " in task_text
    assert task_text.index("REMOTE_BINS") < task_text.index(
        "remote_lifecycle activate-release "
    )
    assert ".env.candidate.${run_id}" in task_text
    assert "mv -f '${env_candidate}' '${state_dir}/.env'" not in task_text
    services_start = lifecycle_text.index("HUB_UP_SERVICES = (")
    services_end = lifecycle_text.index("\n)", services_start)
    service_block = lifecycle_text[services_start:services_end]
    for service in (
        "caddy",
        "beszel",
        "docker-socket-proxy",
        "beszel-agent",
        "valkey",
        "searxng",
    ):
        assert f'"{service}"' in service_block
    for service in ("otelcol", "lgtm", "telemetry-gate", "telemetry-guard"):
        assert f'"{service}"' not in service_block
    assert "core_services" not in task_text
    # Drift stays visible without acting on it.
    assert "WARNING: running telemetry services differ" in task_text
    activation_start = lifecycle_text.index("def activate_release(")
    activation_end = lifecycle_text.index("\n\nRELEASE_NAME", activation_start)
    activation = lifecycle_text[activation_start:activation_end]
    assert "--remove-orphans" not in activation and "COMPOSE_PROFILES" not in activation
    assert "refresh_caddy(ctx, mode, front_port)" in activation
    assert (
        "with deploy_lock(state_dir):\n        mode = current_mode(state_dir)"
        in activation
    )
    # The names must be exactly the compose services that carry no profile.
    compose = (REPO_ROOT / "docker/pc-hub/compose.yaml").read_text(encoding="utf-8")
    import yaml

    services = yaml.safe_load(compose)["services"]
    unprofiled = {n for n, d in services.items() if not d.get("profiles")}
    assert unprofiled == {
        "caddy",
        "beszel",
        "docker-socket-proxy",
        "beszel-agent",
        "valkey",
        "searxng",
    }


def test_hub_up_compose_targets_the_release_dir_and_drift_hash_is_one_flag_value() -> (
    None
):
    """The `stack` symlink hides release changes from compose; `--hash` takes one comma-separated value."""
    up = (HUB_TASKS_DIR / "up").read_text(encoding="utf-8")
    assert "remote_lifecycle activate-release " in up
    assert up.index("REMOTE_BINS") < up.index("remote_lifecycle activate-release ")
    assert "${stack_dir}/compose.yaml" not in up
    lifecycle = (
        REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/lifecycle.py"
    ).read_text(encoding="utf-8")
    assert 'str(state_dir / "releases" / rid / "compose.yaml")' in lifecycle
    assert '"--env-file"' in lifecycle
    assert '"up",\n                "-d",\n                *HUB_UP_SERVICES' in lifecycle
    assert "--hash='otelcol,lgtm,telemetry-gate'" in up
    assert "--hash otelcol" not in up
    tele = (HUB_TASKS_DIR / "telemetry").read_text(encoding="utf-8")
    for ln in tele.splitlines():
        if "docker compose" in ln:
            assert "-f '${stack_dir}/compose.yaml'" not in ln
