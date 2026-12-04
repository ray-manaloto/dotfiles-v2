"""Exercise GCE budget gating, private egress provisioning, and launch flags."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

GCE_MODULE = Path(__file__).parents[1] / "tools/offload/gce_vm.py"


def _set_gce_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OFFLOAD_GCE_PROJECT", "gce_project")
    monkeypatch.setenv("OFFLOAD_BILLING_ACCOUNT", "billing_account")
    monkeypatch.setenv("OFFLOAD_BUDGET_ID", "budget_id")
    monkeypatch.setenv("OFFLOAD_GCE_ZONE", "us-central1-a")
    monkeypatch.delenv("OFFLOAD_GCE_IMAGE", raising=False)
    monkeypatch.delenv("OFFLOAD_GCE_IMAGE_PROJECT", raising=False)
    monkeypatch.delenv("OFFLOAD_GCE_REGION", raising=False)
    monkeypatch.delenv("OFFLOAD_GCE_NETWORK", raising=False)
    monkeypatch.delenv("OFFLOAD_GCE_SUBNET", raising=False)


@pytest.mark.parametrize(
    ("change", "allowed"),
    [
        ({}, True),
        ({"projects": ["projects/other"]}, False),
        ({"services": ["services/other"]}, False),
        ({"creditTypes": ["PROMOTION"]}, False),
        ({"calendarPeriod": "YEAR"}, False),
        ({"customPeriod": {"startDate": {"year": 2020}}}, False),
    ],
)
def test_gce_budget_scope_and_private_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: dict, allowed: bool
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    _set_gce_env(monkeypatch)
    budget = {
        "budgetFilter": {"projects": ["projects/123"], **change},
        "amount": {"specifiedAmount": {"currencyCode": "USD", "units": "30"}},
        "thresholdRules": [{"thresholdPercent": 0.9}],
    }
    billing = {
        "billingAccountName": "billingAccounts/billing_account",
        "billingEnabled": True,
    }
    sub = module["subprocess"]
    launch = Mock()
    monkeypatch.setattr(
        sub,
        "check_output",
        Mock(side_effect=[json.dumps(budget), "123", json.dumps(billing)]),
    )
    monkeypatch.setattr(sub, "run", launch)
    if allowed:
        module["launch_gce"](tmp_path / "bootstrap")
        argv = launch.call_args.args[0]
        assert {
            "--max-run-duration=1h",
            "--instance-termination-action=DELETE",
            "--no-service-account",
            "--no-scopes",
            "--no-address",
            "--provisioning-model=STANDARD",
            "--boot-disk-type=hyperdisk-balanced",
            "--boot-disk-auto-delete",
            "--tags=offload-burst",
        } <= set(argv)
        assert argv[argv.index("--network") + 1] == "offload-vpc"
        assert argv[argv.index("--subnet") + 1] == "offload-us-central1"
        assert argv[argv.index("--image-family") + 1] == "ubuntu-2404-lts-arm64"
    else:
        with pytest.raises(ValueError, match="project-scoped"):
            module["launch_gce"](tmp_path / "bootstrap")
        launch.assert_not_called()


def test_ensure_private_network_creates_missing_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    sub = module["subprocess"]
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if "describe" in argv:
            if "nats" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr="ERROR: (gcloud.compute.routers.nats.describe) NAT `offload-nat` not found",
                )
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="ERROR: resource was not found"
            )
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(sub, "run", fake_run)
    monkeypatch.setattr(sub, "check_output", lambda argv, **_kw: "[]")

    info = module["ensure_private_network"]("dotfiles-v2-burst", "us-central1")
    assert info == []
    creates = [c for c in calls if "create" in c]
    assert len(creates) == 5
    flat = [" ".join(c) for c in creates]
    assert any("--subnet-mode=custom" in s for s in flat)
    assert any("--enable-private-ip-google-access" in s for s in flat)
    assert any("--source-ranges=35.235.240.0/20" in s for s in flat)
    assert any("--auto-allocate-nat-external-ips" in s for s in flat)


def test_ensure_private_network_is_idempotent_and_fails_on_non_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    sub = module["subprocess"]
    calls: list[list[str]] = []

    def fake_ok(argv, **kwargs):
        calls.append(list(argv))
        if argv[2:4] == ["networks", "subnets"] and "describe" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"privateIpGoogleAccess": true, "network": "projects/p/global/networks/offload-vpc"}',
                stderr="",
            )
        if argv[2:4] == ["routers", "describe"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"network": "projects/p/global/networks/offload-vpc"}',
                stderr="",
            )
        if "describe" in argv and "firewall-rules" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(GOOD_FIREWALL), stderr=""
            )
        if "describe" in argv and "nats" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(GOOD_NAT), stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(sub, "run", fake_ok)
    monkeypatch.setattr(sub, "check_output", lambda argv, **_kw: "[]")
    module["ensure_private_network"]("dotfiles-v2-burst", "us-central1")
    assert not any("create" in c or "update" in c for c in calls)

    monkeypatch.setattr(
        sub,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="PERMISSION_DENIED"
        ),
    )
    with pytest.raises(RuntimeError, match="PERMISSION_DENIED"):
        module["ensure_private_network"]("dotfiles-v2-burst", "us-central1")


GOOD_FIREWALL: dict[str, Any] = {
    "allowed": [{"IPProtocol": "tcp", "ports": ["22"]}],
    "direction": "INGRESS",
    "disabled": False,
    "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/offload-vpc",
    "sourceRanges": ["35.235.240.0/20"],
    "targetTags": ["offload-burst"],
}
GOOD_NAT: dict[str, Any] = {
    "natIpAllocateOption": "AUTO_ONLY",
    "sourceSubnetworkIpRangesToNat": "LIST_OF_SUBNETWORKS",
    "subnetworks": [
        {
            "name": "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1/subnetworks/offload-us-central1",
            "sourceIpRangesToNat": ["PRIMARY_IP_RANGE"],
        }
    ],
}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"disabled": True}, "disabled"),
        ({"direction": "EGRESS"}, "direction"),
        ({"network": "projects/p/global/networks/default"}, "network is default"),
        ({"sourceRanges": ["0.0.0.0/0"]}, "sourceRanges"),
        ({"sourceRanges": ["35.235.240.0/20", "0.0.0.0/0"]}, "sourceRanges"),
        ({"sourceTags": ["web"]}, "sourceTags is set"),
        ({"sourceServiceAccounts": ["sa@p"]}, "sourceServiceAccounts is set"),
        ({"targetServiceAccounts": ["sa@p"]}, "targetServiceAccounts is set"),
        ({"targetTags": ["other"]}, "targetTags"),
        ({"targetTags": ["offload-burst", "web"]}, "targetTags"),
        ({"allowed": [{"IPProtocol": "tcp", "ports": ["443"]}]}, "only tcp:22"),
        (
            {
                "allowed": [
                    {"IPProtocol": "tcp", "ports": ["22"]},
                    {"IPProtocol": "tcp", "ports": ["3389"]},
                ]
            },
            "only tcp:22",
        ),
        ({"allowed": [{"IPProtocol": "all"}]}, "only tcp:22"),
    ],
)
def test_existing_firewall_rule_is_validated(
    change: dict[str, Any], reason: str
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    module["_validate_firewall"](
        GOOD_FIREWALL, firewall="offload-allow-iap-ssh", network="offload-vpc"
    )
    with pytest.raises(RuntimeError, match=reason):
        module["_validate_firewall"](
            {**GOOD_FIREWALL, **change},
            firewall="offload-allow-iap-ssh",
            network="offload-vpc",
        )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"natIpAllocateOption": "MANUAL_ONLY"}, "AUTO_ONLY"),
        ({"natIps": ["projects/p/regions/r/addresses/a"]}, "reserved natIps"),
        ({"subnetworks": []}, "do not cover"),
        (
            {
                "subnetworks": [
                    {
                        "name": "projects/p/regions/r/subnetworks/other",
                        "sourceIpRangesToNat": ["ALL_IP_RANGES"],
                    }
                ]
            },
            "do not cover",
        ),
        (
            {
                "subnetworks": [
                    {
                        "name": "projects/p/regions/r/subnetworks/offload-us-central1",
                        "sourceIpRangesToNat": ["LIST_OF_SECONDARY_IP_RANGES"],
                    }
                ]
            },
            "do not cover",
        ),
        ({"sourceSubnetworkIpRangesToNat": "BOGUS"}, "BOGUS"),
        ({"endpointTypes": ["ENDPOINT_TYPE_SWG"]}, "excludes ENDPOINT_TYPE_VM"),
        ({"endpointTypes": []}, "excludes ENDPOINT_TYPE_VM"),
        ({"type": "PRIVATE"}, "need PUBLIC"),
    ],
)
def test_existing_nat_is_validated(change: dict[str, Any], reason: str) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    module["_validate_nat"](GOOD_NAT, nat="offload-nat", subnet="offload-us-central1")
    module["_validate_nat"](
        {**GOOD_NAT, "endpointTypes": ["ENDPOINT_TYPE_VM"], "type": "PUBLIC"},
        nat="offload-nat",
        subnet="offload-us-central1",
    )
    module["_validate_nat"](
        {
            "natIpAllocateOption": "AUTO_ONLY",
            "sourceSubnetworkIpRangesToNat": "ALL_SUBNETWORKS_ALL_IP_RANGES",
        },
        nat="offload-nat",
        subnet="offload-us-central1",
    )
    with pytest.raises(RuntimeError, match=reason):
        module["_validate_nat"](
            {**GOOD_NAT, **change}, nat="offload-nat", subnet="offload-us-central1"
        )


def test_ensure_private_network_refuses_unsafe_existing_nat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    sub = module["subprocess"]
    calls: list[list[str]] = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[2:4] == ["networks", "subnets"] and "describe" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"privateIpGoogleAccess": true, "network": "projects/p/global/networks/offload-vpc"}',
                stderr="",
            )
        if argv[2:4] == ["routers", "describe"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"network": "projects/p/global/networks/offload-vpc"}',
                stderr="",
            )
        if "describe" in argv and "firewall-rules" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(GOOD_FIREWALL), stderr=""
            )
        if "describe" in argv and "nats" in argv:
            bad = {**GOOD_NAT, "natIpAllocateOption": "MANUAL_ONLY"}
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(bad), stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(sub, "run", fake)
    monkeypatch.setattr(sub, "check_output", lambda argv, **_kw: "[]")
    with pytest.raises(RuntimeError, match="offload-nat is unsafe to reuse"):
        module["ensure_private_network"]("dotfiles-v2-burst", "us-central1")
    assert not any("create" in c or "update" in c for c in calls)


def test_create_and_join_passes_iap_command_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    _set_gce_env(monkeypatch)
    fake_ts_key = "not" + "-a-real-tskey"
    monkeypatch.setenv("TAILSCALE_API_KEY", fake_ts_key)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path))
    monkeypatch.delenv("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", raising=False)
    adc_file = tmp_path / "application_default_credentials.json"
    adc_file.write_text("{}", encoding="utf-8")

    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: True if self.name == "guest-bootstrap.sh" else orig_is_file(self),
    )

    recorded: list[tuple[list[str], str, str]] = []
    fake_tailnet_join: Any = types.ModuleType("tailnet_join")
    seen_impersonation: list[str | None] = []

    def fake_join(remote, hostname, api_key):
        seen_impersonation.append(
            os.environ.get("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT")
        )
        recorded.append((list(remote), hostname, api_key))

    fake_tailnet_join.join_guest = fake_join
    monkeypatch.delenv("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", raising=False)
    monkeypatch.setitem(sys.modules, "tailnet_join", fake_tailnet_join)
    monkeypatch.setattr(sys, "path", list(sys.path))

    launch_calls: list[Path] = []
    monkeypatch.setitem(
        module["create_and_join"].__globals__,
        "launch_gce",
        lambda startup: launch_calls.append(startup),
    )

    module["create_and_join"]()

    assert "TAILSCALE_API_KEY" not in os.environ
    assert os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] == str(adc_file)
    assert len(launch_calls) == 1
    assert len(recorded) == 1
    remote, hostname, api_key = recorded[0]
    assert hostname == "offload-c4a"
    assert api_key == fake_ts_key
    assert remote[-1] == "--command"
    assert "--tunnel-through-iap" in remote
    assert "--ssh-flag=-oBatchMode=yes" in remote
    # gcloud's IAP ProxyCommand drops --impersonate-service-account, so the join
    # must run with the env var both gcloud processes read, scoped to the join.
    assert not any(arg.startswith("--impersonate-service-account") for arg in remote)
    assert seen_impersonation == ["offload-burst@gce_project.iam.gserviceaccount.com"]
    assert "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT" not in os.environ


def test_gce_region_mismatch_and_custom_image_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    _set_gce_env(monkeypatch)
    monkeypatch.setenv("OFFLOAD_GCE_REGION", "us-east1")
    with pytest.raises(ValueError, match="disagrees"):
        module["launch_gce"](tmp_path / "bootstrap")

    monkeypatch.delenv("OFFLOAD_GCE_REGION")
    monkeypatch.setenv("OFFLOAD_GCE_IMAGE", "my-burst-image")
    sub = module["subprocess"]
    launch = Mock()
    monkeypatch.setitem(
        module["launch_gce"].__globals__,
        "verify_budget",
        Mock(),
    )
    monkeypatch.setattr(sub, "run", launch)
    module["launch_gce"](tmp_path / "bootstrap")
    argv = launch.call_args.args[0]
    assert argv[argv.index("--image") + 1] == "my-burst-image"
    assert not any(a.startswith("--image-project=") for a in argv)

    monkeypatch.setenv("OFFLOAD_GCE_IMAGE_PROJECT", "explicit-proj")
    module["launch_gce"](tmp_path / "bootstrap")
    argv = launch.call_args.args[0]
    assert "--image-project=explicit-proj" in argv


def test_google_smoke_task_hardening() -> None:
    root = Path(__file__).parents[1]
    gcp_smoke = (root / "tasks/offload/gcp/smoke").read_text(encoding="utf-8")
    assert "-o StrictHostKeyChecking=yes" in gcp_smoke
    assert "-o BatchMode=yes" in gcp_smoke

    kaggle_smoke = (root / "tasks/offload/kaggle/smoke").read_text(encoding="utf-8")
    assert "${FNOX_CONFIG_FILE:-$HOME/.config/fnox/config.toml}" in kaggle_smoke
    assert "-P offload-kaggle" in kaggle_smoke


@pytest.mark.parametrize("foreign", ["subnet", "router"])
def test_ensure_private_network_refuses_subnet_or_router_on_other_vpc(
    monkeypatch: pytest.MonkeyPatch, foreign: str
) -> None:
    module = runpy.run_path(str(GCE_MODULE))
    sub = module["subprocess"]
    calls: list[list[str]] = []
    other = "projects/p/global/networks/default"
    ours = "projects/p/global/networks/offload-vpc"

    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[2:4] == ["networks", "subnets"] and "describe" in argv:
            net = other if foreign == "subnet" else ours
            body = {"privateIpGoogleAccess": False, "network": net}
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(body), stderr=""
            )
        if "describe" in argv and "firewall-rules" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(GOOD_FIREWALL), stderr=""
            )
        if argv[2:4] == ["routers", "describe"]:
            net = other if foreign == "router" else ours
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"network": net}), stderr=""
            )
        if "describe" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(sub, "run", fake)
    monkeypatch.setattr(sub, "check_output", lambda argv, **_kw: "[]")
    label = (
        "subnet offload-us-central1"
        if foreign == "subnet"
        else "Cloud Router offload-router"
    )
    with pytest.raises(
        RuntimeError, match=f"existing {label} belongs to network default"
    ):
        module["ensure_private_network"]("dotfiles-v2-burst", "us-central1")
    mutating = [c for c in calls if "create" in c]
    if foreign == "subnet":
        # Never enable Private Google Access on another VPC's subnet.
        assert not any("update" in c for c in calls)
    assert mutating == []
