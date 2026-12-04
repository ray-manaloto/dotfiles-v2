"""Manage GCE C4A burst private networking, budget checks, and Tailscale join."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_NETWORK = "offload-vpc"
DEFAULT_SUBNET = "offload-us-central1"
DEFAULT_SUBNET_RANGE = "10.128.0.0/20"
DEFAULT_FIREWALL = "offload-allow-iap-ssh"
DEFAULT_ROUTER = "offload-router"
DEFAULT_NAT = "offload-nat"
DEFAULT_IMAGE_FAMILY = "ubuntu-2404-lts-arm64"
DEFAULT_IMAGE_PROJECT = "ubuntu-os-cloud"
IAP_SOURCE_RANGE = "35.235.240.0/20"
NETWORK_TAG = "offload-burst"
IMPERSONATE_ENV = "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"


def _get_json(args: list[str]) -> Any:
    return json.loads(subprocess.check_output(args, text=True))


def _describe_json(args: list[str], *, label: str) -> Any | None:
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return json.loads(proc.stdout) if proc.stdout.strip() else {}
    err = proc.stderr or proc.stdout or ""
    if (
        "was not found" in err
        or "NOT_FOUND" in err
        or re.search(r"\bNAT\b[^\n]*\bnot found\b", err)
    ):
        return None
    raise RuntimeError(f"{label} describe failed: {err.strip()}")


def _resource_name(url: Any) -> str:
    return str(url or "").rstrip("/").rsplit("/", 1)[-1]


def _validate_firewall(info: dict[str, Any], *, firewall: str, network: str) -> None:
    """Fail closed when a same-named firewall rule cannot carry IAP SSH to the burst VM."""
    problems: list[str] = []
    if info.get("disabled"):
        problems.append("rule is disabled")
    if info.get("direction", "INGRESS") != "INGRESS":
        problems.append(f"direction is {info.get('direction')}")
    if _resource_name(info.get("network")) != network:
        problems.append(f"network is {_resource_name(info.get('network')) or 'unset'}")
    # The rule must equal the IAP-only rule this task creates: no extra sources,
    # selectors, targets or traffic.
    if (info.get("sourceRanges") or []) != [IAP_SOURCE_RANGE]:
        problems.append(
            f"sourceRanges is {info.get('sourceRanges')} (need [{IAP_SOURCE_RANGE}])"
        )
    for selector in (
        "sourceTags",
        "sourceServiceAccounts",
        "targetServiceAccounts",
        "denied",
    ):
        if info.get(selector):
            problems.append(f"{selector} is set")
    if (info.get("targetTags") or []) != [NETWORK_TAG]:
        problems.append(
            f"targetTags is {info.get('targetTags')} (need [{NETWORK_TAG}])"
        )
    if (info.get("allowed") or []) != [{"IPProtocol": "tcp", "ports": ["22"]}]:
        problems.append(f"allowed is {info.get('allowed')} (need only tcp:22)")
    if problems:
        raise RuntimeError(
            f"existing firewall rule {firewall} is not the IAP-only SSH rule: "
            + "; ".join(problems)
            + "; fix or delete it, then rerun"
        )


def _validate_nat(info: dict[str, Any], *, nat: str, subnet: str) -> None:
    """Fail closed when a same-named NAT can bill idle IPs or skips the burst subnet."""
    problems: list[str] = []
    if info.get("natIpAllocateOption") != "AUTO_ONLY":
        problems.append(
            f"natIpAllocateOption is {info.get('natIpAllocateOption')} (need AUTO_ONLY)"
        )
    if info.get("natIps"):
        problems.append("reserved natIps are attached")
    # An omitted endpointTypes defaults to VM endpoints; an explicit list must include it.
    if "endpointTypes" in info and "ENDPOINT_TYPE_VM" not in (
        info.get("endpointTypes") or []
    ):
        problems.append(
            f"endpointTypes {info.get('endpointTypes')} excludes ENDPOINT_TYPE_VM"
        )
    if info.get("type", "PUBLIC") != "PUBLIC":
        problems.append(f"type is {info.get('type')} (need PUBLIC)")
    mode = info.get("sourceSubnetworkIpRangesToNat")
    if mode == "LIST_OF_SUBNETWORKS":
        covered = any(
            _resource_name(entry.get("name")) == subnet
            and {"ALL_IP_RANGES", "PRIMARY_IP_RANGE"}
            & set(entry.get("sourceIpRangesToNat") or [])
            for entry in info.get("subnetworks") or []
        )
        if not covered:
            problems.append(f"subnetworks do not cover the primary range of {subnet}")
    elif mode not in {
        "ALL_SUBNETWORKS_ALL_IP_RANGES",
        "ALL_SUBNETWORKS_ALL_PRIMARY_IP_RANGES",
    }:
        problems.append(f"sourceSubnetworkIpRangesToNat is {mode}")
    if problems:
        raise RuntimeError(
            f"existing Cloud NAT {nat} is unsafe to reuse: "
            + "; ".join(problems)
            + "; fix or delete it, then rerun"
        )


def _service_account(project: str) -> str:
    return f"offload-burst@{project}.iam.gserviceaccount.com"


def _region_from_env() -> str:
    region = os.environ.get("OFFLOAD_GCE_REGION", "").strip()
    zone = os.environ.get("OFFLOAD_GCE_ZONE", "").strip()
    if region and zone and region != zone.rsplit("-", 1)[0]:
        raise ValueError(
            f"OFFLOAD_GCE_REGION={region!r} disagrees with OFFLOAD_GCE_ZONE={zone!r}"
        )
    if region:
        return region
    if zone:
        return zone.rsplit("-", 1)[0]
    return "us-central1"


def verify_budget(project: str, account: str, budget_id: str) -> None:
    """Require active billing and a project-scoped USD 30/mo budget with alerts."""
    budget = _get_json(
        [
            "gcloud",
            "billing",
            "budgets",
            "describe",
            budget_id,
            "--billing-account",
            account,
            "--format=json",
        ]
    )
    number = subprocess.check_output(
        ["gcloud", "projects", "describe", project, "--format=value(projectNumber)"],
        text=True,
    ).strip()
    billing = _get_json(
        ["gcloud", "billing", "projects", "describe", project, "--format=json"]
    )
    amount = budget["amount"]["specifiedAmount"]
    filters = budget["budgetFilter"]
    if (
        billing.get("billingAccountName") != "billingAccounts/" + account
        or not billing.get("billingEnabled")
        or filters.get("projects") != ["projects/" + number]
        or filters.get("calendarPeriod", "MONTH") != "MONTH"
        or any(
            filters.get(k)
            for k in (
                "customPeriod",
                "services",
                "labels",
                "subaccounts",
                "creditTypes",
                "resourceAncestors",
            )
        )
        or amount.get("currencyCode") != "USD"
        or int(amount["units"]) != 30
        or int(amount.get("nanos", 0)) != 0
        or not any(
            0 < float(r["thresholdPercent"]) <= 1
            for r in budget.get("thresholdRules", [])
        )
        or budget.get("notificationsRule", {}).get("disableDefaultIamRecipients", False)
    ):
        raise ValueError(
            "expected active billing and a project-scoped USD 30 budget with alerts"
        )


def ensure_private_network(
    project: str,
    region: str,
    *,
    network: str = DEFAULT_NETWORK,
    subnet: str = DEFAULT_SUBNET,
    subnet_range: str = DEFAULT_SUBNET_RANGE,
    firewall: str = DEFAULT_FIREWALL,
    router: str = DEFAULT_ROUTER,
    nat: str = DEFAULT_NAT,
) -> Any:
    """Idempotently provision private VPC, PGA subnet, IAP SSH rule, and zero-idle Cloud NAT."""
    if (
        _describe_json(
            [
                "gcloud",
                "compute",
                "networks",
                "describe",
                network,
                "--project",
                project,
                "--format=json",
            ],
            label="network",
        )
        is None
    ):
        subprocess.run(
            [
                "gcloud",
                "compute",
                "networks",
                "create",
                network,
                "--project",
                project,
                "--subnet-mode=custom",
                "--bgp-routing-mode=regional",
                "--quiet",
            ],
            check=True,
        )

    subnet_info = _describe_json(
        [
            "gcloud",
            "compute",
            "networks",
            "subnets",
            "describe",
            subnet,
            "--project",
            project,
            "--region",
            region,
            "--format=json",
        ],
        label="subnet",
    )
    if subnet_info is None:
        subprocess.run(
            [
                "gcloud",
                "compute",
                "networks",
                "subnets",
                "create",
                subnet,
                "--project",
                project,
                "--network",
                network,
                "--region",
                region,
                "--range",
                subnet_range,
                "--enable-private-ip-google-access",
                "--quiet",
            ],
            check=True,
        )
    elif _resource_name(subnet_info.get("network")) != network:
        raise RuntimeError(
            f"existing subnet {subnet} belongs to network "
            f"{_resource_name(subnet_info.get('network')) or 'unset'}, not {network}; "
            "choose another OFFLOAD_GCE_SUBNET or fix it, then rerun"
        )
    elif not subnet_info.get("privateIpGoogleAccess"):
        subprocess.run(
            [
                "gcloud",
                "compute",
                "networks",
                "subnets",
                "update",
                subnet,
                "--project",
                project,
                "--region",
                region,
                "--enable-private-ip-google-access",
                "--quiet",
            ],
            check=True,
        )

    firewall_info = _describe_json(
        [
            "gcloud",
            "compute",
            "firewall-rules",
            "describe",
            firewall,
            "--project",
            project,
            "--format=json",
        ],
        label="firewall",
    )
    if firewall_info is not None:
        _validate_firewall(firewall_info, firewall=firewall, network=network)
    else:
        subprocess.run(
            [
                "gcloud",
                "compute",
                "firewall-rules",
                "create",
                firewall,
                "--project",
                project,
                "--network",
                network,
                "--direction=INGRESS",
                "--action=ALLOW",
                "--rules=tcp:22",
                f"--source-ranges={IAP_SOURCE_RANGE}",
                f"--target-tags={NETWORK_TAG}",
                "--quiet",
            ],
            check=True,
        )

    router_info = _describe_json(
        [
            "gcloud",
            "compute",
            "routers",
            "describe",
            router,
            "--project",
            project,
            "--region",
            region,
            "--format=json",
        ],
        label="router",
    )
    if router_info is not None:
        if _resource_name(router_info.get("network")) != network:
            raise RuntimeError(
                f"existing Cloud Router {router} belongs to network "
                f"{_resource_name(router_info.get('network')) or 'unset'}, not {network}; "
                "choose another OFFLOAD_GCE_ROUTER or fix it, then rerun"
            )
    else:
        subprocess.run(
            [
                "gcloud",
                "compute",
                "routers",
                "create",
                router,
                "--project",
                project,
                "--network",
                network,
                "--region",
                region,
                "--quiet",
            ],
            check=True,
        )

    nat_info = _describe_json(
        [
            "gcloud",
            "compute",
            "routers",
            "nats",
            "describe",
            nat,
            "--router",
            router,
            "--project",
            project,
            "--region",
            region,
            "--format=json",
        ],
        label="nat",
    )
    if nat_info is not None:
        _validate_nat(nat_info, nat=nat, subnet=subnet)
    else:
        subprocess.run(
            [
                "gcloud",
                "compute",
                "routers",
                "nats",
                "create",
                nat,
                "--router",
                router,
                "--project",
                project,
                "--region",
                region,
                "--auto-allocate-nat-external-ips",
                f"--nat-custom-subnet-ip-ranges={subnet}",
                "--quiet",
            ],
            check=True,
        )

    return _get_json(
        [
            "gcloud",
            "compute",
            "routers",
            "get-nat-ip-info",
            router,
            "--project",
            project,
            "--region",
            region,
            "--format=json",
        ]
    )


def launch_gce(startup: Path) -> None:
    """Verify the USD 30 project budget and launch one private 1h self-deleting C4A VM."""
    project = os.environ["OFFLOAD_GCE_PROJECT"]
    account = os.environ["OFFLOAD_BILLING_ACCOUNT"]
    budget_id = os.environ["OFFLOAD_BUDGET_ID"]
    zone = os.environ["OFFLOAD_GCE_ZONE"]
    explicit_region = os.environ.get("OFFLOAD_GCE_REGION", "").strip()
    if explicit_region and explicit_region != zone.rsplit("-", 1)[0]:
        raise ValueError(
            f"OFFLOAD_GCE_REGION={explicit_region!r} disagrees with OFFLOAD_GCE_ZONE={zone!r}"
        )
    network = os.environ.get("OFFLOAD_GCE_NETWORK", DEFAULT_NETWORK)
    subnet = os.environ.get("OFFLOAD_GCE_SUBNET", DEFAULT_SUBNET)
    image = os.environ.get("OFFLOAD_GCE_IMAGE", "").strip()
    image_project = os.environ.get("OFFLOAD_GCE_IMAGE_PROJECT", "").strip()
    if image:
        image_args = ["--image", image]
        if image_project:
            image_args.append(f"--image-project={image_project}")
    else:
        image_args = [
            "--image-family",
            DEFAULT_IMAGE_FAMILY,
            f"--image-project={image_project or DEFAULT_IMAGE_PROJECT}",
        ]

    verify_budget(project, account, budget_id)

    args = [
        "gcloud",
        "compute",
        "instances",
        "create",
        "offload-c4a",
        "--project",
        project,
        "--zone",
        zone,
        f"--impersonate-service-account={_service_account(project)}",
        "--machine-type=c4a-standard-1",
        "--provisioning-model=STANDARD",
        "--max-run-duration=1h",
        "--instance-termination-action=DELETE",
        "--no-service-account",
        "--no-scopes",
        "--no-address",
        "--network",
        network,
        "--subnet",
        subnet,
        f"--tags={NETWORK_TAG}",
        *image_args,
        "--boot-disk-type=hyperdisk-balanced",
        "--boot-disk-auto-delete",
        "--metadata-from-file",
        f"startup-script={startup}",
        "--quiet",
    ]
    subprocess.run(args, check=True)


def create_and_join() -> None:
    """Create the private C4A VM and join it to the offload tailnet over IAP SSH."""
    startup = Path(__file__).with_name("guest-bootstrap.sh")
    if not startup.is_file():
        raise FileNotFoundError(
            f"Missing shared guest bootstrap script: {startup}; merge upstream offload PR first"
        )
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from tailnet_join import join_guest

    api_key = os.environ.pop("TAILSCALE_API_KEY")
    project = os.environ["OFFLOAD_GCE_PROJECT"]
    zone = os.environ["OFFLOAD_GCE_ZONE"]
    if "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in os.environ:
        adc_file = (
            Path(os.environ.get("CLOUDSDK_CONFIG", Path.home() / ".config/gcloud"))
            / "application_default_credentials.json"
        )
        if adc_file.is_file():
            os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = str(adc_file)
    launch_gce(startup)
    remote = [
        "gcloud",
        "compute",
        "ssh",
        "offload-c4a",
        "--project",
        project,
        "--zone",
        zone,
        "--tunnel-through-iap",
        "--quiet",
        "--ssh-flag=-oBatchMode=yes",
        "--command",
    ]
    # `compute ssh --tunnel-through-iap` opens the tunnel in an inner
    # `gcloud compute start-iap-tunnel` ProxyCommand that does not receive the outer
    # --impersonate-service-account flag. The identity task grants IAP access to the
    # service account only, so pass impersonation through the environment, which both
    # gcloud processes read, and scope it to the SSH join.
    previous = os.environ.get(IMPERSONATE_ENV)
    os.environ[IMPERSONATE_ENV] = _service_account(project)
    try:
        join_guest(remote, "offload-c4a", api_key)
    finally:
        if previous is None:
            os.environ.pop(IMPERSONATE_ENV, None)
        else:
            os.environ[IMPERSONATE_ENV] = previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("network")
    sub.add_parser("create")
    args = parser.parse_args(argv)

    if args.command == "network":
        info = ensure_private_network(
            os.environ["OFFLOAD_GCE_PROJECT"],
            _region_from_env(),
            network=os.environ.get("OFFLOAD_GCE_NETWORK", DEFAULT_NETWORK),
            subnet=os.environ.get("OFFLOAD_GCE_SUBNET", DEFAULT_SUBNET),
            subnet_range=os.environ.get(
                "OFFLOAD_GCE_SUBNET_RANGE", DEFAULT_SUBNET_RANGE
            ),
            firewall=os.environ.get("OFFLOAD_GCE_FIREWALL", DEFAULT_FIREWALL),
            router=os.environ.get("OFFLOAD_GCE_ROUTER", DEFAULT_ROUTER),
            nat=os.environ.get("OFFLOAD_GCE_NAT", DEFAULT_NAT),
        )
        sys.stdout.write(json.dumps(info) + "\n")
    else:
        create_and_join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
