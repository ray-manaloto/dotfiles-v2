"""Post-build cleanup for one Docker engine: cap the BuildKit cache, then drop the image the build replaced.

Owner ruling 2026-12-20 (#869, ruling 4 step 1): after every image build in the lock-step sync (`ctr-mac`,
`ctr-pc`) and in `container:up --project` on pc, cap the build cache and remove the superseded image, so the
bytes go before the nightly snapshot can pin them.

* mac (Docker Desktop): `buildx prune --max-used-space 20gb`, as since the lock-step was introduced.
* pc: the cap is the fleet registry's `retention.build_cache_max_used_gb` (one source, #854), and the prune is
  skipped while any record is in use: pc has no `docker-build` lock, so another project's build may be running.
* Both keep `exec.cachemount` records (apt, mise downloads, uv, cargo), as in `host:reclaim`: the next image
  build reuses them (D171, #1212), and each engine's declared BuildKit GC bounds them.
* The replaced image goes only when it is dangling and no container (running or stopped) uses it; a deferred
  swap keeps the old guest on it.

Never `system prune`, `image prune -a` or `volume prune` (cleanup-automation never-list). Used as a library by
lockstep_sync.py and as a CLI by tasks/container/up; `--dry-run` prints the plan and changes nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

MAC_CAP_GB = 20
KEEP_CACHEMOUNTS = "type!=exec.cachemount"
DU_TIMEOUT_S = 120
REGISTRY = Path("unix/home/.config/mise/assets/fleet-registry.json")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")

Run = Callable[[str, list[str]], int]
Probe = Callable[[list[str]], "str | None"]
Log = Callable[[str], object]


def registry_cap_gb(root: Path) -> int:
    """The fleet registry's BuildKit cap; raises ValueError when it cannot be read."""
    try:
        data = json.loads((root / REGISTRY).read_text(encoding="utf-8"))
        cap = data["retention"]["build_cache_max_used_gb"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"cannot read build_cache_max_used_gb from {REGISTRY}: {exc}"
        ) from exc
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise ValueError(
            f"{REGISTRY}: build_cache_max_used_gb is not a positive integer"
        )
    return cap


def in_use_records(du_json: str | None) -> int | None:
    """Records a build holds right now, from `buildx du --format json` lines (`Reclaimable` false);
    None when the listing is missing or unparsable."""
    if du_json is None:
        return None
    count = 0
    for line in du_json.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            return None
        if not isinstance(record, dict) or not isinstance(
            record.get("Reclaimable"), bool
        ):
            return None
        count += not record["Reclaimable"]
    return count


def prune_argv(engine: Sequence[str], cap_gb: int, keep_cachemounts: bool) -> list[str]:
    argv = [*engine, "buildx", "prune", "--force"]
    if keep_cachemounts:
        argv += ["--filter", KEEP_CACHEMOUNTS]
    return [*argv, "--max-used-space", f"{cap_gb}gb"]


def clean_after_build(
    engine: Sequence[str],
    *,
    cap_gb: int,
    keep_cachemounts: bool,
    skip_when_in_use: bool,
    previous: str | None,
    keep_previous: bool,
    run: Run,
    probe: Probe,
    log: Log,
    fail: Callable[[str], int],
) -> int:
    """Cap the cache, then remove `previous` when nothing uses it. Returns the first failing step's rc, else 0.

    `run(label, argv)` runs and records a step, `fail(label)` records a step that could not run and returns
    its rc, and `probe(argv)` returns stdout or None. A prune skipped for an
    in-use record (or an unreadable listing) is not a failure: the next build or the hourly reclaim retries.
    """
    if skip_when_in_use:
        busy = in_use_records(probe([*engine, "buildx", "du", "--format", "json"]))
        if busy is None:
            log("build cleanup: prune skipped: `buildx du` gave no readable listing\n")
            code = 0
        elif busy:
            log(
                f"build cleanup: prune skipped: {busy} build-cache record(s) in use by a running build\n"
            )
            code = 0
        else:
            code = run(
                "prune build cache", prune_argv(engine, cap_gb, keep_cachemounts)
            )
    else:
        code = run("prune build cache", prune_argv(engine, cap_gb, keep_cachemounts))
    if code or keep_previous or not previous or not IMAGE_ID.fullmatch(previous):
        return code
    dangling = probe(
        [*engine, "image", "ls", "--filter", "dangling=true", "--no-trunc", "--quiet"]
    )
    users = probe(
        [*engine, "ps", "--all", "--quiet", "--filter", f"ancestor={previous}"]
    )
    if dangling is None or users is None:
        log(
            "build cleanup: cannot list dangling images or their containers after the build\n"
        )
        return fail("inspect superseded image")
    if previous not in dangling.splitlines():
        return 0
    if users.strip():
        log(
            f"build cleanup: superseded image {previous[:19]} kept: a container still uses it\n"
        )
        return 0
    return run("remove superseded image", [*engine, "image", "rm", previous])


def _probe(argv: list[str]) -> str | None:
    try:
        return subprocess.check_output(
            argv,
            text=True,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=DU_TIMEOUT_S,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", choices=("pc", "mac"), required=True)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[2]
    )
    parser.add_argument("--previous", default="", help="image ID the build replaced")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; change nothing"
    )
    parser.add_argument("engine", nargs="+", help="docker argv prefix, after --")
    args = parser.parse_args(argv)
    try:
        cap = registry_cap_gb(args.root) if args.host == "pc" else MAC_CAP_GB
    except ValueError as exc:
        sys.stderr.write(f"build cleanup: {exc}\n")
        return 1

    def log(text: str) -> None:
        sys.stdout.write(text)

    def run(label: str, step: list[str]) -> int:
        sys.stdout.write(
            f"build cleanup: {'would run' if args.dry_run else 'run'} {label}: {' '.join(step)}\n"
        )
        if args.dry_run:
            return 0
        return subprocess.run(step, stdin=subprocess.DEVNULL, check=False).returncode

    def fail(label: str) -> int:
        sys.stderr.write(f"build cleanup: {label} failed\n")
        return 1

    return clean_after_build(
        args.engine,
        cap_gb=cap,
        keep_cachemounts=True,
        skip_when_in_use=args.host == "pc",
        previous=args.previous or None,
        keep_previous=False,
        run=run,
        probe=_probe,
        log=log,
        fail=fail,
    )


if __name__ == "__main__":
    raise SystemExit(main())
