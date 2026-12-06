"""Stdlib-only pc-hub release staging and B1 <-> B2 telemetry mode switching (dotfiles-v2 #285 lifecycle).

The hub tasks ship this file's source to pc (base64) and run it with `python3 -I -B -c`, like `remote.py`.
Everything that touches the host goes through an injectable `Runner`, so the command order, the rollback
and the failure handling are unit-tested without Docker or a pc.

Layout under the hub state directory:
  releases/<id>/        immutable staged release (exact manifest, validated before it can be used)
  stack -> releases/<id>  the Compose project directory every `docker compose` call uses
  caddy/Caddyfile       the ACTIVE front-door Caddyfile (a copy of the release's B1 or B2 variant)
  deploy.lock           advisory lock held by every staging, switching and activation step

Caddy runs with `admin off`, so a route change is an explicit file swap plus a targeted `docker restart`
of the Caddy container only; shared services (Board, AgentsView, QMD, Beszel, SearXNG, Scrutiny) are never
recreated by a mode switch, and no mode switch runs `docker compose up --remove-orphans`.
"""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, NoReturn

PROJECT = "pc-hub"
CADDY_CONTAINER = "pc-hub-caddy"
TELEMETRY_CONTAINERS = (
    "pc-hub-telemetry-gate",
    "pc-hub-otelcol",
    "pc-hub-lgtm",
    "pc-hub-telemetry-guard",
)
# Compose files or env that would override the reviewed release; none may exist in a release.
FORBIDDEN_RELEASE_NAMES = frozenset(
    {
        ".env",
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yaml",
        "docker-compose.override.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "compose.yml",
    }
)
GRAFANA_DENIED_BODY = "Tailscale-User-Login header required"


class LifecycleError(Exception):
    """A staging or switching step failed; the message is safe to print (never holds a secret)."""


class ActivationRefused(LifecycleError):
    """B2 activation is unsafe to start; do not run the automatic B1 rollback path."""


def _refuse_b2_activation(reason: str) -> NoReturn:
    recovery = (
        "Quiesce telemetry producers, run `mise run hub:telemetry --mode b1` to drain and stop "
        "the legacy collector, verify `mise run hub:doctor --expect b1`, then retry "
        "`mise run hub:telemetry --mode b2`."
    )
    raise ActivationRefused(
        f"{reason}; no activation or rollback was attempted. {recovery}"
    )


class Result:
    """Exit code plus captured stdout of one command."""

    def __init__(self, rc: int, out: str = "") -> None:
        self.rc = rc
        self.out = out


Runner = Callable[..., Result]


def subprocess_runner(
    argv: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 300,
    stdin: str | None = None,
) -> Result:
    merged = {**os.environ, **(env or {})}
    try:
        res = subprocess.run(
            list(argv),
            env=merged,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Result(124, "timeout")
    except OSError as exc:
        return Result(127, str(exc))
    return Result(res.returncode, res.stdout + res.stderr)


@contextmanager
def deploy_lock(state_dir: Path, *, wait_s: float = 600) -> Generator[None]:
    """Exclusive advisory lock (flock) so two deploys never interleave; compatible with flock(1)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "deploy.lock", os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise LifecycleError("another hub deploy holds the lock") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def validate_inherited_deploy_lock(state_dir: Path, raw_fd: str) -> int:
    """Verify that a caller-provided fd names the hub deploy lock and is held exclusively."""
    try:
        fd = int(raw_fd)
        if fd < 3:
            raise ValueError
        path = state_dir / "deploy.lock"
        path_stat = path.stat(follow_symlinks=False)
        fd_stat = os.fstat(fd)
        if path.is_symlink() or not stat.S_ISREG(path_stat.st_mode):
            raise LifecycleError("inherited deploy lock is not a regular state file")
        if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            raise LifecycleError(
                "inherited deploy lock descriptor does not match state"
            )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ValueError) as exc:
        raise LifecycleError(
            "inherited deploy lock descriptor is unavailable or not held"
        ) from exc
    return fd


# --- manifest -----------------------------------------------------------------------------------------


def build_manifest(base: Path, entries: Sequence[str]) -> list[dict[str, Any]]:
    """Exact release manifest: every file (dirs expanded) with byte size, mode and sha256."""
    files: list[str] = []
    for rel in entries:
        path = base / rel
        if path.is_dir():
            files.extend(
                p.relative_to(base).as_posix()
                for p in sorted(path.rglob("*"))
                if p.is_file()
            )
        elif path.is_file():
            files.append(rel)
        else:
            raise LifecycleError(f"manifest entry {rel} does not exist")
    manifest = []
    for rel in sorted(set(files)):
        data = (base / rel).read_bytes()
        manifest.append(
            {
                "path": rel,
                "bytes": len(data),
                "mode": "0644",  # normalized at stage time: a release is read-only config
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return manifest


def release_id(manifest: Sequence[dict[str, Any]]) -> str:
    blob = json.dumps(list(manifest), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def verify_tree(root: Path, manifest: Sequence[dict[str, Any]]) -> list[str]:
    """Compare a staged tree to the manifest: nothing missing, nothing extra, no overrides, no links."""
    errors: list[str] = []
    want = {m["path"]: m for m in manifest}
    seen: set[str] = set()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            errors.append(f"{rel}: symlink in a release")
            continue
        if path.is_dir():
            continue
        seen.add(rel)
        if path.name in FORBIDDEN_RELEASE_NAMES or path.name.startswith("._"):
            errors.append(f"{rel}: override or stray file in a release")
        if rel not in want:
            errors.append(f"{rel}: not in the manifest (extra file)")
            continue
        data = path.read_bytes()
        if len(data) != want[rel]["bytes"]:
            errors.append(
                f"{rel}: {len(data)} bytes, manifest says {want[rel]['bytes']}"
            )
        elif hashlib.sha256(data).hexdigest() != want[rel]["sha256"]:
            errors.append(f"{rel}: content differs from the manifest")
        mode = f"{path.stat().st_mode & 0o777:04o}"
        if mode != want[rel]["mode"]:
            errors.append(f"{rel}: mode {mode}, manifest says {want[rel]['mode']}")
    errors.extend(
        f"{rel}: missing from the staged tree" for rel in sorted(set(want) - seen)
    )
    return errors


def normalize_modes(root: Path, manifest: Sequence[dict[str, Any]]) -> None:
    for m in manifest:
        path = root / m["path"]
        if path.is_symlink():
            continue  # verify_tree rejects links; never chmod a foreign target
        if path.is_file():
            path.chmod(int(m["mode"], 8))
    for d in [p for p in root.rglob("*") if p.is_dir() and not p.is_symlink()] + [root]:
        d.chmod(0o755)


# --- effective compose values (never printed) -------------------------------------------------------------


def check_effective_compose(
    cfg: dict[str, Any],
    expected: dict[str, Any],
    *,
    credential_dir: Path | None = None,
) -> list[str]:
    """Compare `docker compose config --format json` against expected structural values.

    `expected` maps service -> {image, platform, ports, networks, read_only_mounts, credential_mounts}.
    Credential mounts map container target to filename under `credential_dir`; only mismatching field
    names are reported, never expanded environment values.
    """
    errors: list[str] = []
    services = cfg.get("services") or {}
    for name, want in expected.items():
        svc = services.get(name)
        if not isinstance(svc, dict):
            errors.append(f"service {name} missing from the effective config")
            continue
        if svc.get("image") != want["image"]:
            errors.append(
                f"service {name}: effective image differs from the pinned reference"
            )
        if svc.get("platform") != want["platform"]:
            errors.append(f"service {name}: effective platform differs")
        ports = {
            f"{p.get('host_ip', '')}:{p.get('published', '')}:{p.get('target', '')}"
            for p in (svc.get("ports") or [])
            if isinstance(p, dict)
        }
        if ports != set(want["ports"]):
            errors.append(f"service {name}: effective published ports differ")
        nets = set(
            (svc.get("networks") or {})
            if isinstance(svc.get("networks"), dict)
            else svc.get("networks") or []
        )
        if want.get("network_mode"):
            if svc.get("network_mode") != want["network_mode"]:
                errors.append(f"service {name}: effective network_mode differs")
        elif nets != set(want["networks"]):
            errors.append(f"service {name}: effective networks differ")
        for key in (
            "privileged",
            "pid",
            "ipc",
            "cap_add",
            "devices",
            "volumes_from",
            "extra_hosts",
        ):
            if svc.get(key):
                errors.append(
                    f"service {name}: effective config sets forbidden `{key}`"
                )
        for vol in svc.get("volumes") or []:
            tgt = vol.get("target") if isinstance(vol, dict) else None
            if tgt in want.get("read_only_mounts", ()) and not vol.get("read_only"):
                errors.append(f"service {name}: mount {tgt} is writable")
        credential_want = want.get("credential_mounts")
        if credential_want is not None:
            if credential_dir is None:
                errors.append(f"service {name}: credential mount root is unavailable")
                continue
            all_targets = {
                target
                for service_want in expected.values()
                for target in service_want.get("credential_mounts", {})
            }
            all_files = {
                filename
                for service_want in expected.values()
                for filename in service_want.get("credential_mounts", {}).values()
            }
            credential_expected = {
                (
                    os.path.normpath(str(credential_dir / filename)),
                    target,
                )
                for target, filename in credential_want.items()
            }
            credential_actual: list[tuple[str, str]] = []
            malformed = False
            for vol in svc.get("volumes") or []:
                if not isinstance(vol, dict):
                    continue
                source = str(vol.get("source") or "")
                target = str(vol.get("target") or "")
                if target not in all_targets and Path(source).name not in all_files:
                    continue
                credential_actual.append((os.path.normpath(source), target))
                malformed |= (
                    vol.get("type") != "bind" or vol.get("read_only") is not True
                )
            if malformed or sorted(credential_actual) != sorted(credential_expected):
                errors.append(
                    f"service {name}: credential mounts differ from the reviewed file bindings"
                )
    return errors


# --- compose command helpers ------------------------------------------------------------------------------


class Ctx:
    def __init__(
        self,
        state_dir: Path,
        runner: Runner,
        sleep: Callable[[float], None] = time.sleep,
        settle_s: float = 60,
    ) -> None:
        self.state_dir = state_dir
        self.runner = runner
        self.sleep = sleep
        self.settle_s = settle_s
        self.steps: list[str] = []

    @property
    def stack(self) -> Path:
        return self.state_dir / "stack"

    @property
    def active_caddyfile(self) -> Path:
        return self.state_dir / "caddy" / "Caddyfile"

    def compose(self, *args: str, profile: bool = True) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            # Resolved release directory, not the `stack` symlink: bind-mount sources then change with the
            # release, so compose recreates services whose mounted files differ.
            str(self.stack.resolve() / "compose.yaml"),
            "--env-file",
            str(self.state_dir / ".env"),
            *args,
        ]

    def env(self, profile: bool = True) -> dict[str, str]:
        return {"COMPOSE_PROFILES": "telemetry" if profile else ""}

    def run(self, argv: Sequence[str], *, profile: bool = True, **kw: Any) -> Result:
        self.steps.append(" ".join(argv[:6]))
        return self.runner(list(argv), env=self.env(profile), **kw)


def wait_until(
    ctx: Ctx, probe: Callable[[], bool], what: str, tries: int = 30, delay: float = 2
) -> None:
    for _ in range(tries):
        if probe():
            return
        ctx.sleep(delay)
    raise LifecycleError(f"timed out waiting for {what}")


def container_running(ctx: Ctx, name: str) -> bool:
    res = ctx.runner(
        ["docker", "inspect", "-f", "{{.State.Running}} {{.State.Restarting}}", name],
        env={},
    )
    return res.rc == 0 and res.out.strip() == "true false"


def lgtm_healthy(ctx: Ctx) -> bool:
    res = ctx.runner(
        [
            "docker",
            "exec",
            "pc-hub-lgtm",
            "curl",
            "-fsS",
            "-m",
            "3",
            "http://127.0.0.1:3000/grafana/api/health",
        ],
        env={},
    )
    return res.rc == 0


def _http_otlp_status(url: str, token: bytes) -> int | None:
    """Probe an OTLP receiver without proxying or exposing the bearer value in argv/logs."""
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
        ) -> None:
            return None

    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token.decode("ascii", "strict"),
        }
        req = urllib.request.Request(
            url, data=b'{"resourceLogs":[]}', headers=headers, method="POST"
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect
        )
        with opener.open(req, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None


def lgtm_otlp_auth_ready(ctx: Ctx) -> bool:
    """Require the running LGTM listener to reject producer auth and accept the dedicated hop key."""
    secret_dir = ctx.state_dir / "telemetry-secrets"
    try:
        producer = (secret_dir / "otel_ingest_token").read_bytes()
        hop = (secret_dir / "otel_hop_token").read_bytes()
    except OSError:
        return False
    if (
        not producer
        or not hop
        or producer == hop
        or not (producer.isascii() and hop.isascii())
    ):
        return False
    inspected = ctx.runner(
        [
            "docker",
            "inspect",
            "-f",
            '{{(index .NetworkSettings.Networks "pc-hub_telemetry").IPAddress}}',
            "pc-hub-lgtm",
        ],
        env={},
    )
    if inspected.rc != 0:
        return False
    try:
        address = ipaddress.ip_address(inspected.out.strip())
        if address != ipaddress.ip_address("172.29.77.10"):
            return False
    except ValueError:
        return False
    url = f"http://{address}:4318/v1/logs"
    return (
        _http_otlp_status(url, producer) == 401 and _http_otlp_status(url, hop) == 200
    )


def probe_front_door(ctx: Ctx, path: str, front_port: int) -> tuple[str, str]:
    """GET http://127.0.0.1:<port><path> with no Tailscale identity; returns (status, body prefix)."""
    res = ctx.runner(
        [
            "curl",
            "-sS",
            "-m",
            "5",
            "-o",
            "-",
            "-w",
            "\n%{http_code}",
            f"http://127.0.0.1:{front_port}{path}",
        ],
        env={},
    )
    if res.rc != 0:
        return ("000", "")
    body, _, code = res.out.rpartition("\n")
    return (code.strip(), body[:200])


def routes_are(ctx: Ctx, mode: str, front_port: int) -> bool:
    """Verify the ACTIVE routes, not the file we wrote: /grafana without identity is 401 only in B2."""
    code, body = probe_front_door(ctx, "/grafana", front_port)
    b2 = code == "401" and GRAFANA_DENIED_BODY in body
    health, _ = probe_front_door(ctx, "/healthz", front_port)
    if health != "200":
        return False
    if mode == "b2":
        return b2
    # A failed curl is represented as 000. Do not let it prove the B1 route merely because it
    # is not the B2 denial response.
    return code != "000" and not b2


def swap_caddyfile(ctx: Ctx, variant: str) -> None:
    src = ctx.stack / ("Caddyfile" if variant == "b2" else "Caddyfile.b1")
    if not src.is_file():
        raise LifecycleError(f"release has no {src.name}")
    dst = ctx.active_caddyfile
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name("Caddyfile.new")
    shutil.copyfile(src, tmp)
    tmp.chmod(0o644)
    os.replace(tmp, dst)


def switch_caddy(ctx: Ctx, variant: str, front_port: int) -> None:
    swap_caddyfile(ctx, variant)
    res = ctx.run(["docker", "restart", CADDY_CONTAINER])
    if res.rc != 0:
        raise LifecycleError(f"docker restart {CADDY_CONTAINER} failed (exit {res.rc})")
    wait_until(
        ctx,
        lambda: routes_are(ctx, variant, front_port),
        f"Caddy {variant.upper()} routes",
        tries=15,
        delay=2,
    )


# --- B1 -> B2 and back --------------------------------------------------------------------------------------


def require_safe_collector_activation(ctx: Ctx) -> None:
    """Refuse to disturb an already-running collector unless it has the reviewed hop bind."""
    res = ctx.runner(
        [
            "docker",
            "inspect",
            "-f",
            '{{printf `{"running":%t,"restarting":%t,"mounts":` .State.Running .State.Restarting}}{{json .Mounts}}}',
            "pc-hub-otelcol",
        ],
        env={},
    )
    if res.rc != 0:
        diagnostic = res.out.lower()
        if "no such object" in diagnostic or "no such container" in diagnostic:
            return
        _refuse_b2_activation(
            "cannot establish the running collector's credential mount state"
        )
    try:
        fact = json.loads(res.out)
    except ValueError:
        _refuse_b2_activation(
            "cannot parse the running collector's credential mount state"
        )
    running = fact.get("running") if isinstance(fact, dict) else None
    restarting = fact.get("restarting") if isinstance(fact, dict) else None
    if not isinstance(running, bool) or not isinstance(restarting, bool):
        _refuse_b2_activation("cannot establish whether the collector is running")
    if not running:
        if restarting:
            _refuse_b2_activation(
                "collector is restarting and its queue state is uncertain"
            )
        return
    expected_source = os.path.normpath(
        str(ctx.state_dir / "telemetry-secrets" / "otel_hop_token")
    )
    expected_target = "/run/secrets/otel_hop_token"
    mounts = fact.get("mounts") if isinstance(fact, dict) else None
    valid_hop_bind = isinstance(mounts, list) and any(
        isinstance(mount, dict)
        and mount.get("Type") == "bind"
        and os.path.normpath(str(mount.get("Source") or "")) == expected_source
        and mount.get("Destination") == expected_target
        and mount.get("RW") is False
        for mount in mounts
    )
    if not valid_hop_bind:
        _refuse_b2_activation(
            "running pc-hub-otelcol lacks the expected read-only hop credential bind; "
            "B2 activation could strand queued telemetry"
        )


def activate_b2(ctx: Ctx, front_port: int = 8880) -> None:
    """lgtm healthy, then otelcol ready, then Caddy to B2; any failure restores B1 (see rollback_b1)."""
    try:
        require_safe_collector_activation(ctx)
    except ActivationRefused as exc:
        ctx.steps.append(f"REFUSED: {exc}")
        raise
    try:
        _activate_b2_steps(ctx, front_port)
    except (LifecycleError, OSError) as exc:
        ctx.steps.append(f"FAILED: {exc}")
        try:
            rollback_b1(ctx, front_port)
        except (LifecycleError, OSError) as rb:
            raise LifecycleError(f"{exc}; B1 restore also failed: {rb}") from exc
        raise LifecycleError(f"{exc}; B1 restored") from exc


def _activate_b2_steps(ctx: Ctx, front_port: int) -> None:
    res = ctx.run(ctx.compose("up", "-d", "lgtm"))
    if res.rc != 0:
        raise LifecycleError(f"compose up lgtm failed (exit {res.rc})")
    wait_until(ctx, lambda: lgtm_healthy(ctx), "lgtm health")
    res = ctx.run(ctx.compose("up", "-d", "otelcol"))
    if res.rc != 0:
        raise LifecycleError(f"compose up otelcol failed (exit {res.rc})")
    res = ctx.run(ctx.compose("up", "-d", "telemetry-gate"))
    if res.rc != 0:
        raise LifecycleError(f"compose up telemetry-gate failed (exit {res.rc})")
    wait_until(ctx, lambda: container_running(ctx, "pc-hub-otelcol"), "otelcol running")
    wait_until(ctx, lambda: otelcol_ready(ctx), "otelcol ingest ready")
    guard = ctx.run(ctx.compose("run", "--rm", "telemetry-guard"))
    if guard.rc != 0:
        raise LifecycleError(f"telemetry credential guard failed (exit {guard.rc})")
    marker = ctx.state_dir / "telemetry-secrets" / ".rotated"
    if marker.exists():
        # Restart lgtm otelcol after publication and before proving the loaded hop credential.
        restarted = ctx.run(ctx.compose("restart", "lgtm", "otelcol"))
        if restarted.rc != 0:
            raise LifecycleError(
                f"restarting telemetry services after credential rotation failed (exit {restarted.rc})"
            )
        wait_until(
            ctx, lambda: lgtm_healthy(ctx), "lgtm health after credential rotation"
        )
        wait_until(
            ctx, lambda: otelcol_ready(ctx), "otelcol ingest after credential rotation"
        )
    wait_until(ctx, lambda: lgtm_otlp_auth_ready(ctx), "LGTM OTLP hop authentication")
    switch_caddy(ctx, "b2", front_port)
    if marker.exists():
        marker.unlink()


def otelcol_ready(ctx: Ctx) -> bool:
    """The gate forwards loopback :14318 to the collector, which answers an unauthenticated POST with 401."""
    res = ctx.runner(
        [
            "curl",
            "-sS",
            "-m",
            "5",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "-X",
            "POST",
            "-H",
            "Content-Type: application/json",
            "-d",
            "{}",
            "http://127.0.0.1:14318/v1/logs",
        ],
        env={},
    )
    return res.rc == 0 and res.out.strip() == "401"


def rollback_b1(ctx: Ctx, front_port: int = 8880) -> None:
    """Caddy to B1 first, then drain the collector while lgtm is healthy, stop otelcol then lgtm; data stays.

    Every step runs even when an earlier one fails (in the same order); the end state is verified and any
    leftover container or failed step is reported, so a half-switched stack is never reported as B1.
    """
    errors: list[str] = []

    def attempt(what: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except (LifecycleError, OSError) as exc:
            errors.append(f"{what}: {exc}")

    attempt("caddy to B1", lambda: switch_caddy(ctx, "b1", front_port))
    gate_stop = ctx.run(["docker", "stop", "-t", "10", "pc-hub-telemetry-gate"])
    if (
        gate_stop.rc != 0
        and _container_presence(ctx, "pc-hub-telemetry-gate") is not False
    ):
        errors.append(f"stopping telemetry-gate failed (exit {gate_stop.rc})")
    if container_running(ctx, "pc-hub-otelcol"):
        if container_running(ctx, "pc-hub-lgtm") and not lgtm_healthy(ctx):
            ctx.steps.append(
                "lgtm unhealthy before the drain; the collector may drop buffered data"
            )
        res = ctx.run(["docker", "stop", "-t", "90", "pc-hub-otelcol"])
        if res.rc != 0:
            errors.append(f"draining otelcol failed (exit {res.rc})")
    res = ctx.run(["docker", "stop", "-t", "120", "pc-hub-lgtm"])
    if res.rc != 0 and _container_presence(ctx, "pc-hub-lgtm") is not False:
        errors.append(f"stopping lgtm failed (exit {res.rc})")
    # B1 means the telemetry containers are absent (state under lgtm_data and the secrets stay).
    for name in TELEMETRY_CONTAINERS:
        removed = ctx.run(["docker", "rm", "-f", name])
        if removed.rc != 0 and _container_presence(ctx, name) is not False:
            errors.append(f"removing {name} failed (exit {removed.rc})")
    for name in TELEMETRY_CONTAINERS:
        presence = _container_presence(ctx, name)
        if presence is True:
            errors.append(f"{name} still present")
        elif presence is None:
            errors.append(f"{name} state is unknown after rollback")
    if errors:
        raise LifecycleError("; ".join(errors))


def container_exists(ctx: Ctx, name: str) -> bool:
    return _container_presence(ctx, name) is True


def _container_presence(ctx: Ctx, name: str) -> bool | None:
    res = ctx.runner(["docker", "inspect", "-f", "{{.Id}}", name], env={})
    if res.rc == 0:
        return True
    diagnostic = res.out.lower()
    if "no such object" in diagnostic or "no such container" in diagnostic:
        return False
    return None


# --- staging ------------------------------------------------------------------------------------------------


def pinned_validations(
    root: Path,
    env_file: Path,
    images: dict[str, str],
    runner: Runner,
    *,
    present: Callable[[str], bool],
) -> list[str]:
    """Candidate validation with the pinned binaries; every failure is a reason to keep the old stack."""
    errors: list[str] = []
    compose = [
        "docker",
        "compose",
        "-f",
        str(root / "compose.yaml"),
        "--env-file",
        str(env_file),
        "--project-directory",
        str(root),
        "config",
        "--quiet",
    ]
    for profile in ("", "telemetry"):
        res = runner(compose, env={"COMPOSE_PROFILES": profile})
        if res.rc != 0:
            errors.append(
                f"docker compose config --quiet failed for profile '{profile or 'default'}'"
            )
    for variant in ("Caddyfile", "Caddyfile.b1"):
        res = runner(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{root / variant}:/etc/caddy/Caddyfile:ro",
                "-e",
                "PC_HUB_CADDY_PORT=8880",
                images["caddy"],
                "caddy",
                "validate",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            env={},
        )
        if res.rc != 0:
            errors.append(f"caddy validate failed for {variant}")
    pulled = (
        present(images["otelcol"])
        or runner(["docker", "pull", images["otelcol"]], env={}).rc == 0
    )
    if not pulled:
        errors.append("otelcol image is absent and cannot be pulled; cannot validate")
    else:
        res = runner(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{root / 'otelcol' / 'config.yaml'}:/etc/otelcol/config.yaml:ro",
                images["otelcol"],
                "validate",
                "--config=/etc/otelcol/config.yaml",
            ],
            env={},
        )
        if res.rc != 0:
            errors.append("otelcol validate failed")
    return errors


def stage_release(
    state_dir: Path,
    incoming: Path,
    manifest: Sequence[dict[str, Any]],
    runner: Runner,
    images: dict[str, str],
    *,
    expected_effective: dict[str, Any] | None = None,
    env_file: Path | None = None,
) -> str:
    """Verify, validate and publish `incoming` as releases/<id>; does NOT switch `stack`."""
    rid = release_id(manifest)
    releases = state_dir / "releases"
    final = releases / rid
    with deploy_lock(state_dir):
        normalize_modes(incoming, manifest)
        problems = verify_tree(incoming, manifest)
        env_file = env_file or state_dir / ".env"
        problems += pinned_validations(
            incoming,
            env_file,
            images,
            runner,
            present=lambda ref: (
                runner(["docker", "image", "inspect", ref], env={}).rc == 0
            ),
        )
        if expected_effective is not None:
            res = runner(
                [
                    "docker",
                    "compose",
                    "-f",
                    str(incoming / "compose.yaml"),
                    "--env-file",
                    str(env_file),
                    "--project-directory",
                    str(incoming),
                    "config",
                    "--format",
                    "json",
                ],
                env={"COMPOSE_PROFILES": "telemetry"},
            )
            if res.rc != 0:
                problems.append("docker compose config --format json failed")
            else:
                try:
                    problems += check_effective_compose(
                        json.loads(res.out),
                        expected_effective,
                        credential_dir=state_dir / "telemetry-secrets",
                    )
                except ValueError:
                    problems.append("effective compose config is not JSON")
        if problems:
            shutil.rmtree(incoming, ignore_errors=True)
            raise LifecycleError("candidate release rejected: " + "; ".join(problems))
        releases.mkdir(parents=True, exist_ok=True)
        if final.exists() and verify_tree(final, manifest):
            stack = state_dir / "stack"
            if stack.is_symlink() and os.readlink(stack) == f"releases/{rid}":
                shutil.rmtree(incoming, ignore_errors=True)
                raise LifecycleError(
                    "the active release is modified on disk; refusing to replace it in place"
                )
            shutil.rmtree(final)  # a partial or modified earlier copy is never trusted
        if final.exists():
            shutil.rmtree(incoming, ignore_errors=True)
        else:
            try:
                os.replace(incoming, final)
            except OSError as exc:
                shutil.rmtree(incoming, ignore_errors=True)
                raise LifecycleError(f"publishing the release failed: {exc}") from exc
    return rid


def _switch_stack_locked(state_dir: Path, rid: str) -> str | None:
    """Atomically switch stack while the caller holds deploy.lock; return the old target."""
    releases = state_dir / "releases"
    stack = state_dir / "stack"
    if not RELEASE_NAME.fullmatch(rid):
        raise LifecycleError("release name is not a plain release id")
    if not (releases / rid / "compose.yaml").is_file():
        raise LifecycleError("release is not staged (no compose.yaml)")
    if stack.exists() and not stack.is_symlink():
        # A directory cannot be renamed over by a link, so there is a short window (under the deploy
        # lock) without `stack`; the new link is prepared first so only two renames remain inside it.
        legacy = releases / f"legacy-{int(time.time())}"
        releases.mkdir(parents=True, exist_ok=True)
        link = state_dir / ".stack.legacy"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(os.path.relpath(legacy, state_dir), link)
        os.replace(stack, legacy)
        os.replace(link, stack)
    old = os.readlink(stack) if stack.is_symlink() else None
    tmp = state_dir / ".stack.new"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(os.path.join("releases", rid), tmp)
    os.replace(tmp, stack)
    return old


def switch_stack(state_dir: Path, rid: str) -> str | None:
    """Atomically point `stack` at releases/<rid>; migrate a legacy plain directory first. Returns old target."""
    with deploy_lock(state_dir):
        return _switch_stack_locked(state_dir, rid)


HUB_UP_SERVICES = (
    "caddy",
    "beszel",
    "docker-socket-proxy",
    "beszel-agent",
    "valkey",
    "searxng",
)


def _atomic_replace(path: Path, content: bytes, mode: int, prefix: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _activate_env_candidate(
    state_dir: Path, candidate: Path
) -> tuple[bytes | None, int | None]:
    """Publish a unique candidate, carrying forward only the latest telemetry metadata values."""
    if candidate.parent != state_dir or not candidate.name.startswith(
        ".env.candidate."
    ):
        raise LifecycleError(
            "env candidate must be a unique file inside the hub state directory"
        )
    try:
        candidate_stat = candidate.lstat()
    except OSError as exc:
        raise LifecycleError("env candidate is unavailable") from exc
    if not stat.S_ISREG(candidate_stat.st_mode):
        raise LifecycleError("env candidate must be a regular file")
    try:
        candidate_bytes = candidate.read_bytes()
    except OSError as exc:
        raise LifecycleError("env candidate is unreadable") from exc

    telemetry_keys = (b"PC_HUB_SECRETS_DIR", b"PC_HUB_UID", b"PC_HUB_GID")
    telemetry_key_set = set(telemetry_keys)
    candidate_lines = candidate_bytes.splitlines()
    candidate_metadata = {
        line.partition(b"=")[0]
        for line in candidate_lines
        if line.partition(b"=")[0] in telemetry_key_set
    }
    if candidate_metadata != telemetry_key_set:
        raise LifecycleError("env candidate is missing telemetry metadata defaults")
    live_env = state_dir / ".env"
    try:
        live_stat = live_env.stat()
        previous = live_env.read_bytes()
        previous_mode = stat.S_IMODE(live_stat.st_mode)
    except FileNotFoundError:
        previous, previous_mode = None, None
    except OSError as exc:
        raise LifecycleError("live env file is unreadable") from exc

    # The candidate owns the rendered hub values. Preserve only these three telemetry-owned values from
    # the latest live file at lock acquisition; old or unknown keys are intentionally scrubbed.
    live_telemetry: dict[bytes, bytes] = {}
    if previous is not None:
        for line in previous.splitlines():
            key = line.partition(b"=")[0]
            if key in telemetry_key_set:
                live_telemetry[key] = line
    defaults = {
        line.partition(b"=")[0]: line
        for line in candidate_lines
        if line.partition(b"=")[0] in telemetry_key_set
    }
    rendered = [
        line
        for line in candidate_lines
        if line.partition(b"=")[0] not in telemetry_key_set
    ]
    merged = (
        b"\n".join(
            rendered
            + [live_telemetry.get(key, defaults[key]) for key in telemetry_keys]
        )
        + b"\n"
    )
    try:
        _atomic_replace(live_env, merged, 0o600, ".env.activate.")
    except OSError as exc:
        raise LifecycleError("could not publish env candidate") from exc
    with suppress(OSError):
        candidate.unlink(missing_ok=True)
    return previous, previous_mode


def _restore_env(
    state_dir: Path, previous: bytes | None, previous_mode: int | None
) -> None:
    live_env = state_dir / ".env"
    if previous is None:
        live_env.unlink(missing_ok=True)
        return
    _atomic_replace(
        live_env,
        previous,
        previous_mode if previous_mode is not None else 0o600,
        ".env.rollback.",
    )


def activate_release(
    ctx: Ctx, rid: str, env_candidate: Path, front_port: int = 8880
) -> tuple[str | None, str]:
    """Switch shared services with current mode and env atomically under one deploy lock."""
    state_dir = ctx.state_dir
    with deploy_lock(state_dir):
        mode = current_mode(state_dir)
        active_caddy_before = (
            ctx.active_caddyfile.read_bytes()
            if ctx.active_caddyfile.is_file()
            else None
        )
        previous_release = _switch_stack_locked(state_dir, rid)
        previous_env: bytes | None = None
        previous_env_mode: int | None = None
        env_published = False
        try:
            ensure_active_caddyfile(ctx)
            previous_env, previous_env_mode = _activate_env_candidate(
                state_dir, env_candidate
            )
            env_published = True
            compose = [
                "docker",
                "compose",
                "-f",
                str(state_dir / "releases" / rid / "compose.yaml"),
                "--env-file",
                str(state_dir / ".env"),
                "up",
                "-d",
                *HUB_UP_SERVICES,
            ]
            up = ctx.runner(compose, env={})
            if up.rc != 0:
                raise LifecycleError(f"docker compose up failed (exit {up.rc})")
            refresh_caddy(ctx, mode, front_port)
        except (LifecycleError, OSError) as exc:
            rollback_notes = []
            if env_published:
                try:
                    _restore_env(state_dir, previous_env, previous_env_mode)
                except OSError:
                    rollback_notes.append("live env restore failed")
            active_caddy_after = (
                ctx.active_caddyfile.read_bytes()
                if ctx.active_caddyfile.is_file()
                else None
            )
            caddy_changed = active_caddy_after != active_caddy_before
            try:
                if active_caddy_before is None:
                    ctx.active_caddyfile.unlink(missing_ok=True)
                else:
                    ctx.active_caddyfile.parent.mkdir(parents=True, exist_ok=True)
                    ctx.active_caddyfile.write_bytes(active_caddy_before)
            except OSError:
                rollback_notes.append("previous Caddyfile restore failed")
            if previous_release is not None:
                previous_id = previous_release.removeprefix("releases/")
                try:
                    _switch_stack_locked(state_dir, previous_id)
                    rollback = ctx.runner(
                        [
                            "docker",
                            "compose",
                            "-f",
                            str(state_dir / "releases" / previous_id / "compose.yaml"),
                            "--env-file",
                            str(state_dir / ".env"),
                            "up",
                            "-d",
                            *HUB_UP_SERVICES,
                        ],
                        env={},
                    )
                    if rollback.rc != 0:
                        rollback_notes.append("previous release re-apply failed")
                except (LifecycleError, OSError) as restore_error:
                    rollback_notes.append(
                        f"previous release restore failed ({type(restore_error).__name__})"
                    )
            else:
                stack = state_dir / "stack"
                if stack.is_symlink() and os.readlink(stack) == f"releases/{rid}":
                    stack.unlink()
            if caddy_changed:
                restart = ctx.runner(["docker", "restart", CADDY_CONTAINER], env={})
                if restart.rc != 0:
                    rollback_notes.append("Caddy restart after restore failed")
            detail = str(exc)
            if rollback_notes:
                detail += "; " + "; ".join(rollback_notes)
            raise LifecycleError(detail) from exc
    return previous_release, mode


RELEASE_NAME = re.compile(r"[0-9a-f]{16}|legacy-[0-9]+")
B2_ROUTE_MARKER = "# Telemetry B2 OTLP/HTTP ingest"


def current_mode(state_dir: Path) -> str:
    """b2 when the ACTIVE front-door Caddyfile carries the telemetry routes, else b1 (also on a fresh host)."""
    active = state_dir / "caddy" / "Caddyfile"
    try:
        return "b2" if B2_ROUTE_MARKER in active.read_text() else "b1"
    except OSError:
        return "b1"


def ensure_active_caddyfile(ctx: Ctx) -> None:
    """Compose bind-mounts the active file; a missing one would be created as a directory, so seed B1."""
    if not ctx.active_caddyfile.is_file():
        swap_caddyfile(ctx, "b1")


def refresh_caddy(ctx: Ctx, mode: str, front_port: int) -> bool:
    """Re-copy the release's variant for the CURRENT mode; restart Caddy only when its bytes changed."""
    src = ctx.stack / ("Caddyfile" if mode == "b2" else "Caddyfile.b1")
    if (
        ctx.active_caddyfile.is_file()
        and ctx.active_caddyfile.read_bytes() == src.read_bytes()
    ):
        return False
    previous = (
        ctx.active_caddyfile.read_bytes() if ctx.active_caddyfile.is_file() else None
    )
    try:
        switch_caddy(ctx, mode, front_port)
    except (LifecycleError, OSError) as exc:
        if previous is not None:
            ctx.active_caddyfile.write_bytes(previous)
            ctx.run(["docker", "restart", CADDY_CONTAINER])
        raise LifecycleError(f"{exc}; previous Caddyfile restored") from exc
    return True


def _emit(line: str) -> None:
    sys.stdout.write(line + "\n")


def main(argv: list[str]) -> int:
    """CLI used over ssh: `lifecycle.py <cmd> <state_dir> [args]`; prints one JSON object."""
    commands = {
        "stage",
        "switch",
        "mode",
        "refresh-caddy",
        "activate-release",
        "activate-b2",
        "activate-b2-locked",
        "preflight-activate-b2-locked",
        "rollback-b1",
    }
    if len(argv) < 2 or argv[0] not in commands:
        sys.stderr.write(
            f"usage: lifecycle.py {{{'|'.join(sorted(commands))}}} STATE_DIR [ARGS]\n"
        )
        return 2
    cmd, state_dir = argv[0], Path(argv[1])
    ctx = Ctx(state_dir=state_dir, runner=subprocess_runner)

    def _terminated(signum: int, _frame: Any) -> None:
        raise LifecycleError(f"interrupted by signal {signum}")

    # A dropped ssh session must unwind through the B1-restore path, not leave a half-switched stack.
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _terminated)
    try:
        if cmd == "mode":
            _emit(json.dumps({"ok": True, "mode": current_mode(state_dir)}))
        elif cmd == "refresh-caddy":
            with deploy_lock(state_dir):
                changed = refresh_caddy(ctx, argv[2], int(argv[3]))
            _emit(json.dumps({"ok": True, "changed": changed}))
        elif cmd == "stage":
            manifest = json.loads(sys.stdin.read())
            images = json.loads(argv[3])
            rid = stage_release(
                state_dir,
                Path(argv[2]),
                manifest["files"],
                subprocess_runner,
                images,
                expected_effective=manifest.get("effective"),
                env_file=Path(argv[4]) if len(argv) > 4 else None,
            )
            _emit(json.dumps({"ok": True, "release": rid}))
        elif cmd == "switch":
            previous = switch_stack(state_dir, argv[2])
            with deploy_lock(state_dir):
                ensure_active_caddyfile(ctx)
            _emit(json.dumps({"ok": True, "previous": previous}))
        elif cmd == "activate-release":
            if len(argv) != 5:
                raise LifecycleError(
                    "activate-release requires STATE_DIR RELEASE_ID ENV_CANDIDATE FRONT_PORT"
                )
            previous, mode = activate_release(ctx, argv[2], Path(argv[3]), int(argv[4]))
            _emit(json.dumps({"ok": True, "previous": previous, "mode": mode}))
        elif cmd == "preflight-activate-b2-locked":
            if len(argv) != 3:
                raise LifecycleError(
                    "preflight-activate-b2-locked requires STATE_DIR FD"
                )
            validate_inherited_deploy_lock(state_dir, argv[2])
            require_safe_collector_activation(ctx)
            _emit(json.dumps({"ok": True}))
        elif cmd == "activate-b2-locked":
            if len(argv) != 4:
                raise LifecycleError("activate-b2-locked requires STATE_DIR FD PORT")
            validate_inherited_deploy_lock(state_dir, argv[2])
            activate_b2(ctx, int(argv[3]))
            _emit(json.dumps({"ok": True, "steps": ctx.steps}))
        else:
            front_port = int(argv[2]) if len(argv) > 2 else 8880
            with deploy_lock(state_dir):
                (activate_b2 if cmd == "activate-b2" else rollback_b1)(ctx, front_port)
            _emit(json.dumps({"ok": True, "steps": ctx.steps}))
    except (LifecycleError, OSError, ValueError, KeyError, IndexError) as exc:
        detail = str(exc) if isinstance(exc, LifecycleError) else type(exc).__name__
        _emit(json.dumps({"ok": False, "error": detail, "steps": ctx.steps}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
