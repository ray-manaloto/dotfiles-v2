"""Join a bootstrapped guest using a short-lived tagged key."""

import json
import subprocess
import time
import urllib.request


def mint_join_key(api_key):
    capability = {
        "reusable": False,
        "ephemeral": True,
        "preauthorized": True,
        "tags": ["tag:offload"],
    }
    payload = {
        "capabilities": {"devices": {"create": capability}},
        "expirySeconds": 300,
        "description": "offload launch",
    }
    request = urllib.request.Request(
        "https://api.tailscale.com/api/v2/tailnet/-/keys",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)["key"]


def join_guest(remote, hostname, api_key):
    for _ in range(40):
        if (
            subprocess.run(
                [*remote, "test -f /run/offload-ready"],
                stdin=subprocess.DEVNULL,
                timeout=45,
                check=False,
            ).returncode
            == 0
        ):
            break
        time.sleep(10)
    else:
        raise TimeoutError(
            f"{hostname} bootstrap incomplete; inspect instance before retrying"
        )
    command = f"sudo tailscale up --hostname={hostname} --auth-key=file:/dev/stdin --advertise-tags=tag:offload --ssh"
    subprocess.run(
        [*remote, command],
        input=mint_join_key(api_key),
        text=True,
        timeout=90,
        check=True,
    )
