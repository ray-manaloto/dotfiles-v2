"""Launch an Always Free A1 guest and join the offload tailnet."""

import ipaddress
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from tailnet_join import join_guest


def oracle(startup):
    args = [
        "oci",
        "compute",
        "instance",
        "launch",
        "--compartment-id",
        os.environ["OFFLOAD_OCI_COMPARTMENT"],
        "--subnet-id",
        os.environ["OFFLOAD_OCI_SUBNET"],
        "--image-id",
        os.environ["OFFLOAD_OCI_IMAGE"],
        "--availability-domain",
        os.environ["OFFLOAD_OCI_AD"],
        "--display-name",
        "offload-a1",
        "--assign-public-ip",
        "false",
        "--shape",
        "VM.Standard.A1.Flex",
        "--shape-config",
        '{"ocpus":2,"memoryInGBs":12}',
        "--boot-volume-size-in-gbs",
        "50",
        "--user-data-file",
        str(startup),
        "--ssh-authorized-keys-file",
        os.environ["OFFLOAD_OCI_SSH_PUBLIC_KEY"],
        "--no-retry",
        "--query",
        "data.id",
        "--raw-output",
    ]
    for attempt in range(5):
        run = subprocess.run(args, capture_output=True, text=True, check=False)
        if run.returncode == 0:
            sys.stdout.write(run.stdout)
            return run.stdout.strip()
        if "out of host capacity" not in run.stderr.lower():
            raise RuntimeError(
                "OCI launch failed; inspect OCI work requests before retrying"
            )
        if attempt < 4:
            time.sleep(60)
    raise RuntimeError("OCI reported out of host capacity on all five attempts")


def private_address(instance):
    query = [
        "oci",
        "compute",
        "instance",
        "list-vnics",
        "--instance-id",
        instance,
        "--query",
        'data[?"is-primary"]."private-ip"',
    ]
    for _ in range(30):
        addresses = json.loads(subprocess.check_output(query, text=True, timeout=30))
        if addresses:
            return ipaddress.ip_address(addresses[0])
        time.sleep(10)
    raise TimeoutError(f"Primary VNIC unavailable; inspect OCI instance {instance}")


def main():
    api_key = os.environ.pop("TAILSCALE_API_KEY")
    startup = Path(__file__).with_name("guest-bootstrap.sh")
    instance = oracle(startup)
    address = private_address(instance)
    remote = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-J",
        os.environ["OFFLOAD_OCI_BASTION"],
        f"ubuntu@{address}",
    ]
    join_guest(remote, "offload-a1", api_key)


if __name__ == "__main__":
    main()
