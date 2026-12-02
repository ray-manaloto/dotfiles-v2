"""Run an owner-selected local image as a disposable trial and emit the exit receipt."""

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import uuid


def _normalize_source(value: object) -> str:
    if not isinstance(value, str):
        return ""
    s = value.strip()
    if s.startswith("https://github.com/"):
        s = s.removeprefix("https://github.com/")
    return s.removesuffix(".git").strip("/")


def trial(args):
    docker = shutil.which("docker")
    if not docker:
        raise ValueError(
            "Docker is unavailable; run the trial on a Docker-capable host"
        )
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", args.image)
        or not 1 <= args.seconds <= 600
        or not args.argv
    ):
        raise ValueError(
            "supply an immutable local image ID, deadline of 1..600 seconds and command argv"
        )
    metadata = json.loads(
        subprocess.check_output([docker, "image", "inspect", args.image], timeout=10)
    )[0]
    config = metadata.get("Config") or {}
    labels = config.get("Labels") or {}
    if (
        metadata.get("Id") != args.image
        or _normalize_source(labels.get("org.opencontainers.image.source"))
        != _normalize_source(args.repo)
        or (labels.get("org.opencontainers.image.revision") or "").strip().lower()
        != args.commit.strip().lower()
    ):
        raise ValueError(
            "local image must match the verified candidate source and revision labels"
        )
    if config.get("Volumes"):
        raise ValueError("trial images must not declare volumes")
    name = "research-trial-" + uuid.uuid4().hex
    base = [
        docker,
        "create",
        "--name",
        name,
        "--pull=never",
        "--no-healthcheck",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=256m",
        "--memory-swap=256m",
        "--cpus=1",
        "--user=65534:65534",
        "--log-driver=none",
        "--ulimit",
        "nofile=256:256",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
        "-e",
        "container=docker",
        "-e",
        "HOME=/tmp",
        "--workdir=/tmp",
        "--entrypoint",
        args.argv[0],
        args.image,
        *args.argv[1:],
    ]
    # No bind mounts, sockets, inherited credentials, network, or agent-selected shell commands.
    container_id = name
    try:
        created = subprocess.check_output(base, timeout=15, text=True).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", created):
            raise ValueError("engine did not return a container ID")
        container_id = created
        deadline = time.monotonic() + args.seconds
        subprocess.run(
            [docker, "start", container_id],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=min(10, args.seconds),
        )
        try:
            code = int(
                subprocess.check_output(
                    [docker, "wait", container_id],
                    timeout=max(0, deadline - time.monotonic()),
                ).strip()
            )
            timed_out = False
        except subprocess.TimeoutExpired:
            code = 124
            timed_out = True
    finally:
        # rm --force stops every process in this unique container. Never return a success receipt
        # if the engine cannot confirm disposal, including on a timeout or a failed start.
        # container_id is the generated name until create returns, so a timed-out create is reconciled.
        removed = subprocess.run(
            [docker, "rm", "--force", "--volumes", container_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        if removed.returncode:
            # Gone only when the engine says so: a daemon error or timeout is not disposal.
            inspected = subprocess.run(
                [docker, "container", "inspect", container_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            gone = "no such container" in (
                removed.stderr + inspected.stderr
            ).lower() and bool(inspected.returncode)
            if not gone:
                raise OSError(
                    "engine could not confirm disposal of the trial container"
                )
    return {
        "format": "research-trial-v1",
        "id": args.id,
        "repo": args.repo,
        "commit": args.commit,
        "image": args.image,
        "argv": args.argv,
        "exitCode": code,
        "timedOut": timed_out,
        "cleaned": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("id", "repo", "commit", "image"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("argv", nargs="+")
    try:
        receipt = trial(parser.parse_args())
        print(json.dumps(receipt))  # noqa: T201
        sys.exit(receipt["exitCode"] if 0 <= receipt["exitCode"] <= 255 else 1)
    except (OSError, ValueError, subprocess.SubprocessError, IndexError) as exc:
        sys.exit(f"isolated trial unavailable: {exc}")
