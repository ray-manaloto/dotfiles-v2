"""Fleet registry, drift (fleet:status) and reclaim (host:reclaim) with a fake command runner."""

from __future__ import annotations

import contextlib
import json
import os
from collections import namedtuple
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dotfiles_py.generated.fleet_registry_schema import (
    FleetHost,
    FleetKind,
    FleetLifecycle,
)
from dotfiles_py.generated.fleet_status_schema import FleetDiskLevel, FleetDrift
from dotfiles_py.generated.host_reclaim_schema import (
    HostReclaimResponse,
    ReclaimSource,
    ReclaimStatus,
)
from fleet import cli, core, reclaim

NOW = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
OLD = "2026-10-01 10:00:00 -0600 CST"
NEW = "2026-11-30 10:00:00 -0600 CST"
Usage = namedtuple("Usage", "total used free")


def jl(*rows: dict) -> str:
    return "\n".join(json.dumps(r) for r in rows) + "\n"


class FakeRunner:
    """Maps a command-line substring to (rc, stdout, stderr); records every call."""

    def __init__(self, table: dict[str, tuple[int, str, str]]) -> None:
        self.table = table
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        del timeout
        self.calls.append(list(argv))
        line = " ".join(argv)
        for key in sorted(self.table, key=len, reverse=True):
            if key in line:
                return self.table[key]
        return 127, "", f"unexpected command: {line}"


@pytest.fixture
def registry():
    return core.load_registry()


def mac_docker_table(**extra: tuple[int, str, str]) -> dict[str, tuple[int, str, str]]:
    table = {
        "version --format json": (0, "{}", ""),
        "context inspect desktop-linux": (
            0,
            f"unix://{Path.home()}/.docker/run/docker.sock\n",
            "",
        ),
        "buildx inspect desktop-linux": (
            0,
            "Name: desktop-linux\nDriver: docker\n",
            "",
        ),
        "ps -a --format json": (
            0,
            jl(
                {
                    "Names": "dotfiles-v2",
                    "State": "running",
                    "Image": "dotfiles-v2:dev",
                    "CreatedAt": OLD,
                },
                {
                    "Names": "old-probe",
                    "ID": "c-old",
                    "State": "exited",
                    "Image": "abc123",
                    "CreatedAt": OLD,
                },
                {
                    "Names": "fresh-probe",
                    "ID": "c-fresh",
                    "State": "exited",
                    "Image": "abc123",
                    "CreatedAt": OLD,
                },
                {
                    "Names": "rogue",
                    "State": "running",
                    "Image": "rogue:1",
                    "CreatedAt": OLD,
                },
            ),
            "",
        ),
        "volume ls --filter dangling=true --format json": (
            0,
            jl({"Name": "stray-vol"}, {"Name": "dotfiles-v2-build"}),
            "",
        ),
        "volume ls --format json": (
            0,
            jl({"Name": "dotfiles-v2-claude"}, {"Name": "stray-vol"}),
            "",
        ),
        "image ls --format json": (
            0,
            jl(
                {
                    "Repository": "dotfiles-v2",
                    "Tag": "dev",
                    "ID": "d1",
                    "CreatedAt": OLD,
                },
                {"Repository": "alpine", "Tag": "3.20", "ID": "a1", "CreatedAt": OLD},
                {
                    "Repository": "henrygd/beszel",
                    "Tag": "<none>",
                    "ID": "b1",
                    "CreatedAt": OLD,
                },
                {"Repository": "fresh", "Tag": "1", "ID": "f1", "CreatedAt": NEW},
                {"Repository": "ubuntu", "Tag": "26.10", "ID": "u1", "CreatedAt": OLD},
                {
                    "Repository": "<none>",
                    "Tag": "<none>",
                    "ID": "dang1",
                    "CreatedAt": OLD,
                },
                {"Repository": "used", "Tag": "1", "ID": "abc123", "CreatedAt": OLD},
            ),
            "",
        ),
        "system df --format json": (
            0,
            jl({"Type": "Images", "Size": "26GB", "Reclaimable": "13GB (50%)"}),
            "",
        ),
        "tart list --source local --format json": (
            0,
            json.dumps([{"Name": "owner-guest", "State": "stopped"}]),
            "",
        ),
    }
    table["image ls --no-trunc --format json"] = table["image ls --format json"]
    # Image use comes from `docker inspect` IDs, never the `ps` Image column ("rogue:1" is not an ID).
    table["ps -a -q --no-trunc"] = (0, "c1\nc2\nc3\nc4\n", "")
    table["inspect --type container --format {{.Image}}"] = (
        0,
        "d1\nabc123\nabc123\nr1\n",
        "",
    )
    # Exit time, not creation time, starts the container retention clock.
    table["inspect --type container --format {{.Id}} {{.State.FinishedAt}}"] = (
        0,
        "c-old-full 2026-10-01T16:00:00.123456789Z\n"
        "c-fresh-full 2026-11-30T16:00:00Z\n",
        "",
    )
    table.update(extra)
    return table


# ------------------------------------------------------------------ registry


def protected_vm(registry, name: str = "owner-guest"):
    """The registry plus one protected Tart VM, the way an owner VM outside dotfiles-v2 is declared."""
    vm = registry.workloads[0].model_copy(
        update={
            "host": FleetHost.MAC,
            "kind": FleetKind.TART_VM,
            "name": name,
            "lifecycle": FleetLifecycle.PROTECTED,
            "source": None,
        }
    )
    return registry.model_copy(update={"workloads": [*registry.workloads, vm]})


def test_shipped_registry_validates_with_thresholds(registry) -> None:
    # The cs-guest VM was deleted (owner, 2026-12-02), so no protected workload ships today.
    assert not any(w.name == "cs-guest" for w in registry.workloads)
    r = registry.retention
    assert (r.disk_warn_percent, r.disk_fail_percent) == (85, 95)


def test_protected_vm_shields_and_counts_as_present(registry) -> None:
    reg = protected_vm(registry)
    found = core.declared(reg, FleetHost.MAC, FleetKind.TART_VM, "owner-guest")
    assert found is not None and found.lifecycle is FleetLifecycle.PROTECTED
    assert core.shields(found)


def test_registry_rejects_warn_not_below_fail(tmp_path: Path) -> None:
    raw = json.loads(core.DEFAULT_REGISTRY.read_text())
    raw["retention"]["disk_warn_percent"] = 95
    bad = tmp_path / "r.json"
    bad.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="below disk_fail_percent"):
        core.load_registry(bad)


def test_registry_rejects_unknown_field(tmp_path: Path) -> None:
    raw = json.loads(core.DEFAULT_REGISTRY.read_text())
    raw["workloads"][0]["owner"] = "x"
    bad = tmp_path / "r.json"
    bad.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=r"fleet_registry\.schema\.json"):
        core.load_registry(bad)


@pytest.mark.parametrize(
    ("host", "kind", "name", "hit"),
    [
        (FleetHost.PC, FleetKind.CONTAINER, "pc-x86-glaze-20261201150104", True),
        (FleetHost.PC, FleetKind.CONTAINER, "shipkit", True),
        (FleetHost.MAC, FleetKind.IMAGE, "dotfiles-v2:dev", True),
        (FleetHost.MAC, FleetKind.IMAGE, "dotfiles-v2-other:dev", False),
        (FleetHost.MAC, FleetKind.CONTAINER, "pc-hub-caddy", False),
        (FleetHost.PC, FleetKind.IMAGE, "henrygd/beszel-agent", True),
    ],
)
def test_declared_globs_and_image_repos(registry, host, kind, name, hit) -> None:
    assert (core.declared(registry, host, kind, name) is not None) is hit


# ------------------------------------------------------------------ drift


def test_observe_reports_undeclared_stopped_and_missing(registry, monkeypatch) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    obs = core.observe(
        protected_vm(registry), target, FakeRunner(mac_docker_table()), with_docker=True
    )
    by = {(o.kind, o.name): o.drift for o in obs}
    assert by[(FleetKind.CONTAINER, "dotfiles-v2")] is FleetDrift.OK
    assert by[(FleetKind.CONTAINER, "rogue")] is FleetDrift.UNDECLARED
    assert by[(FleetKind.CONTAINER, "old-probe")] is FleetDrift.STOPPED_UNDECLARED
    assert by[(FleetKind.TART_VM, "owner-guest")] is FleetDrift.OK
    # Declared persistent but absent: the VM and the socket proxy.
    assert by[(FleetKind.TART_VM, "dotfiles-v2-macos")] is FleetDrift.MISSING
    assert (
        by[(FleetKind.CONTAINER, "mac-hub-docker-socket-proxy")] is FleetDrift.MISSING
    )
    # Ephemeral declarations never count as missing.
    assert (FleetKind.IMAGE, "moby/buildkit") not in by
    # Dangling images are reclaim's job, not drift.
    assert not any(name.startswith("<none>") for _, name in by)


def test_observe_without_docker_skips_docker_missing_rows(registry) -> None:
    target = core.Target(FleetHost.PC, [], local=True)
    obs = core.observe(registry, target, FakeRunner({}), with_docker=False)
    assert obs == []


# ------------------------------------------------------------------ disk


@pytest.mark.parametrize(
    ("used", "level"), [(84, "ok"), (85, "warn"), (94, "warn"), (95, "fail")]
)
def test_disk_levels(registry, used, level) -> None:
    assert core.disk_level(used, registry.retention) is FleetDiskLevel(level)


def test_read_disk_local_and_remote(registry) -> None:
    local = core.Target(FleetHost.MAC, [], local=True)
    reading = core.read_disk(
        local, FakeRunner({}), registry.retention, usage=lambda _p: Usage(100, 96, 4)
    )
    assert (reading.used_percent, reading.level) == (96, FleetDiskLevel.FAIL)
    remote = core.resolve_target(FleetHost.PC, FleetHost.MAC)
    df = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 1000 520 480 52% /\n"
    runner = FakeRunner({"df -Pk /": (0, df, "")})
    reading = core.read_disk(remote, runner, registry.retention)
    assert reading.used_percent == 52 and reading.free_bytes == 480 * 1024
    assert runner.calls[0][:5] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
    ]
    assert runner.calls[0][-1] == "df -Pk /"
    with pytest.raises(RuntimeError, match="df on pc failed"):
        core.read_disk(
            remote, FakeRunner({"df": (255, "", "ssh: no route")}), registry.retention
        )


def test_resolve_target_rules() -> None:
    assert core.resolve_target(FleetHost.MAC, FleetHost.MAC).local
    vm = core.resolve_target(FleetHost.VM, FleetHost.MAC)
    assert vm.argv(["df", "-Pk", "/System/Volumes/Data"])[:3] == [
        "tart",
        "exec",
        core.VM_NAME,
    ]
    with pytest.raises(ValueError, match="not reachable"):
        core.resolve_target(FleetHost.VM, FleetHost.PC)
    with pytest.raises(ValueError, match="not reachable"):
        core.resolve_target(FleetHost.MAC, None)


def test_detect_local_host(tmp_path: Path) -> None:
    vm = FakeRunner({"kern.hv_vmm_present": (0, "1\n", "")})
    mac = FakeRunner({"kern.hv_vmm_present": (0, "0\n", "")})
    marker = tmp_path / ".config" / "dotfiles-v2" / "vm-env.sh"
    marker.parent.mkdir(parents=True)
    marker.write_text("", encoding="utf-8")
    assert core.detect_local_host(vm, "darwin", home=tmp_path) is FleetHost.VM
    assert core.detect_local_host(mac, "darwin") is FleetHost.MAC
    assert core.detect_local_host(mac, "win32") is None
    # A failed probe never guesses the Mac role (which would enable tart prune planning).
    broken = FakeRunner({"kern.hv_vmm_present": (1, "", "sysctl: unknown oid")})
    with pytest.raises(core.HostProbeError):
        core.detect_local_host(broken, "darwin")


def test_render_status_disk_fail_and_drift_warn_only(registry) -> None:
    runner = FakeRunner(mac_docker_table())
    resp = cli.collect_status(
        registry,
        [FleetHost.MAC],
        FleetHost.MAC,
        runner,
        usage=lambda _p: Usage(100, 96, 4),
    )
    lines, rc = cli.render_status(resp, "disk")
    assert rc == 1
    assert lines[0].startswith("FAIL  disk-pressure mac:")
    assert (
        "Images 13GB (50%)" in lines[0]
        and "mise run host:reclaim --target mac" in lines[0]
    )
    lines, rc = cli.render_status(resp, "drift")
    assert rc == 0 and any("rogue" in ln for ln in lines)
    assert all(ln.startswith("WARN  fleet-drift") for ln in lines)


def test_status_unreachable_fails_closed_but_drift_stays_warn(registry) -> None:
    runner = FakeRunner({"df -Pk /": (255, "", "ssh: connect timed out")})
    resp = cli.collect_status(registry, [FleetHost.PC], FleetHost.MAC, runner)
    assert resp.targets[0].reachable is False
    assert cli.render_status(resp, None)[1] == 1
    assert cli.render_status(resp, "disk")[1] == 1
    assert cli.render_status(resp, "drift")[1] == 0


# ------------------------------------------------------------------ reclaim


def plan_for(
    registry, monkeypatch, *, include_volumes: bool = False, tools: bool = True
):
    target = core.Target(FleetHost.MAC, [], local=True)
    runner = FakeRunner(mac_docker_table())
    monkeypatch.setattr(
        reclaim.shutil, "which", lambda t: f"/bin/{t}" if tools else None
    )
    return reclaim.plan(registry, target, runner, NOW, include_volumes=include_volumes)


def by_source(actions, source):
    return [a for a in actions if a.source is source]


def test_plan_selects_only_undeclared_aged_objects(registry, monkeypatch) -> None:
    actions = plan_for(registry, monkeypatch)
    (containers,) = by_source(actions, ReclaimSource.DOCKER_CONTAINERS)
    assert containers.items == ["old-probe"]
    assert containers.argv[-2:] == ["rm", "c-old-full"]
    (unused,) = by_source(actions, ReclaimSource.DOCKER_IMAGES_UNUSED)
    # alpine: undeclared and old. beszel: digest-only, so by ID. ubuntu: declared ephemeral, which
    # does not shield an unused old tag. dotfiles-v2 is declared persistent, `fresh` is young, and
    # `used` (ID abc123) backs a stopped container.
    assert unused.items == ["alpine:3.20", "henrygd/beszel", "ubuntu:26.10"]
    assert unused.argv[-4:] == ["rmi", "a1", "b1", "u1"]
    (dangling,) = by_source(actions, ReclaimSource.DOCKER_IMAGES_DANGLING)
    assert dangling.status is ReclaimStatus.PLANNED and dangling.items == ["dang1"]


@pytest.mark.parametrize("host", [FleetHost.PC, FleetHost.MAC])
def test_reclaim_keeps_dated_rollback_containers_and_their_storage(
    registry, monkeypatch, host
) -> None:
    monkeypatch.setattr(core, "utcnow", lambda: NOW)
    held = "before-20261101-proj-example"
    names = [held, "old-probe", "before-something", "before-2026110x-other"]
    table = mac_docker_table()
    table["context inspect default"] = (0, core.PC_DOCKER_ENDPOINT, "")
    table["buildx inspect default"] = (0, "Driver: docker\n", "")
    table["ps -a --format json"] = (
        0,
        jl(
            *(
                {"Names": n, "ID": f"c{i}", "State": "exited"}
                for i, n in enumerate(names)
            )
        ),
        "",
    )
    table["inspect --type container --format {{.Id}} {{.State.FinishedAt}}"] = (
        0,
        "".join(f"c{i}-full 2026-11-01T22:00:00Z\n" for i in range(len(names))),
        "",
    )
    # Only the set-aside container references abc123 and its volume.
    table["ps -a -q --no-trunc"] = (0, "c0-full\nc1-full\nc2-full\nc3-full\n", "")
    table["inspect --type container --format {{.Image}}"] = (
        0,
        "abc123\nd1\nd1\nd1\n",
        "",
    )
    table["volume ls --format json"] = (
        0,
        jl({"Name": "held-data"}, {"Name": "stray-vol"}),
        "",
    )
    runner = FakeRunner(table)
    response = cli.collect_reclaim(
        registry,
        [host],
        host,
        runner,
        apply=False,
        include_volumes=True,
        usage=lambda _p: Usage(100, 50, 50),
    )
    lines, rc = cli.render_reclaim(response)
    assert rc == 0, lines
    actions = response.reports[0].actions
    containers = by_source(actions, ReclaimSource.DOCKER_CONTAINERS)
    (remove,) = [a for a in containers if a.status is ReclaimStatus.PLANNED]
    assert remove.items == sorted(names[1:])
    assert any(
        held in line and "set aside" in line and "SKIPPED" in line for line in lines
    )
    assert all("abc123" not in a.argv for a in actions)
    (volumes,) = by_source(actions, ReclaimSource.DOCKER_VOLUMES)
    assert volumes.items == ["stray-vol"] and volumes.status is ReclaimStatus.PLANNED
    applied = FakeRunner({" rm ": (0, "", "")})
    reclaim.apply_actions(containers, applied, NOW)
    assert [call[call.index("rm") + 1 :] for call in applied.calls] == [
        ["c2-full", "c3-full", "c1-full"]
    ]


def test_build_cache_keeps_cache_mounts_and_is_bounded(registry, monkeypatch) -> None:
    cache = by_source(plan_for(registry, monkeypatch), ReclaimSource.DOCKER_BUILD_CACHE)
    assert len(cache) == 2
    for action in cache:
        assert "type!=exec.cachemount" in action.argv
    assert "until=168h" in cache[0].argv
    assert cache[1].argv[-2:] == ["--max-used-space", "80gb"]


def test_volumes_report_only_unless_included(registry, monkeypatch) -> None:
    (vol,) = by_source(plan_for(registry, monkeypatch), ReclaimSource.DOCKER_VOLUMES)
    assert vol.status is ReclaimStatus.SKIPPED and vol.items == ["stray-vol"]
    (vol,) = by_source(
        plan_for(registry, monkeypatch, include_volumes=True),
        ReclaimSource.DOCKER_VOLUMES,
    )
    assert vol.status is ReclaimStatus.PLANNED and vol.argv[-1] == "stray-vol"


def test_plan_never_prunes_vms_mise_installs_or_forces_uv(
    registry, monkeypatch
) -> None:
    actions = plan_for(registry, monkeypatch)
    flat = [" ".join(a.argv) for a in actions]
    assert not any("mise prune" in f for f in flat)
    assert not any(
        "--entries vms" in f or "--privileged" in f or ("--force" in f and "uv" in f)
        for f in flat
    )
    (tart,) = by_source(actions, ReclaimSource.TART_CACHES)
    assert tart.argv == ["tart", "prune", "--entries", "caches", "--older-than", "14"]
    (uv,) = by_source(actions, ReclaimSource.UV_CACHE)
    assert uv.argv == ["env", "UV_LOCK_TIMEOUT=300", "uv", "cache", "prune"]
    (mc,) = by_source(actions, ReclaimSource.MISE_CACHE)
    assert mc.argv == ["mise", "cache", "prune", "-v"]


def test_plan_skips_missing_tools(registry, monkeypatch) -> None:
    actions = plan_for(registry, monkeypatch, tools=False)
    for source in (
        ReclaimSource.TART_CACHES,
        ReclaimSource.MISE_CACHE,
        ReclaimSource.UV_CACHE,
        ReclaimSource.NPM_CACHE,
    ):
        (a,) = by_source(actions, source)
        assert a.status is ReclaimStatus.SKIPPED and a.argv == []


def test_plan_refuses_remote_target(registry) -> None:
    with pytest.raises(ValueError):
        reclaim.plan(
            registry,
            core.resolve_target(FleetHost.PC, FleetHost.MAC),
            FakeRunner({}),
            NOW,
        )


def test_apply_records_failures_and_uv_lock_skip(registry, monkeypatch) -> None:
    actions = plan_for(registry, monkeypatch)
    # The apply-time recheck sees every queued image unchanged since planning.
    unchanged = "".join(
        f"{i} {json.dumps([ref])}\n"
        for a in actions
        if a.source is ReclaimSource.DOCKER_IMAGES_UNUSED and "rmi" in a.argv
        for i, ref in zip(a.argv[a.argv.index("rmi") + 1 :], a.items, strict=True)
    )
    runner = FakeRunner(
        {
            "image inspect": (0, unchanged, ""),
            "rmi": (1, "", "Error: conflict: unable to remove repository reference"),
            "uv cache prune": (2, "", "error: Timeout (60s) when waiting for lock"),
            "": (0, "", ""),
        }
    )
    done = reclaim.apply_actions(actions, runner)
    status = {
        a.source: a.status
        for a in done
        if a.source is not ReclaimSource.DOCKER_BUILD_CACHE
    }
    assert status[ReclaimSource.DOCKER_IMAGES_UNUSED] is ReclaimStatus.FAILED
    assert status[ReclaimSource.UV_CACHE] is ReclaimStatus.SKIPPED
    assert status[ReclaimSource.DOCKER_CONTAINERS] is ReclaimStatus.APPLIED
    assert status[ReclaimSource.DOCKER_VOLUMES] is ReclaimStatus.SKIPPED
    assert not any("volume" in c and "rm" in c for c in runner.calls)


def test_remote_leaf_parses_report_and_fails_closed() -> None:
    target = core.resolve_target(FleetHost.PC, FleetHost.MAC)
    payload = {
        "reports": [{"target": "pc", "apply": False, "actions": []}],
        "errors": [],
        "returns": [{"code": "RET_DRY_RUN"}],
        "timestamp": "20261201T160000.000000000-0600",
        "timestamp_unix_ns": 1,
    }
    runner = FakeRunner(
        {"host:reclaim": (0, "noise\n" + json.dumps(payload) + "\n", "")}
    )
    reports, errors = cli.run_remote_leaf(
        target, runner, apply=False, include_volumes=False
    )
    assert [r.target for r in reports] == [FleetHost.PC] and errors == []
    assert (
        runner.calls[0][-1]
        == "/usr/local/bin/mise run host:reclaim --target pc --expect-local --json"
    )
    reports, errors = cli.run_remote_leaf(
        target,
        FakeRunner({"host:reclaim": (1, "", "mise: unknown task")}),
        apply=True,
        include_volumes=False,
    )
    assert reports == [] and (errors[0].message or "").endswith("mise: unknown task")


def test_collect_reclaim_all_runs_targets_and_aggregates(registry) -> None:
    table = mac_docker_table(
        **{"host:reclaim": (255, "", "ssh: timeout"), "": (0, "", "")}
    )
    resp = cli.collect_reclaim(
        registry,
        list(cli.ALL_HOSTS),
        FleetHost.MAC,
        FakeRunner(table),
        apply=False,
        include_volumes=False,
        usage=lambda _p: Usage(100, 50, 50),
    )
    HostReclaimResponse.model_validate(resp.model_dump(mode="json"))
    assert [r.target for r in resp.reports] == [FleetHost.MAC]
    assert {(e.detail or {}).get("target") for e in resp.errors} == {"pc", "vm"}
    assert cli.render_reclaim(resp)[1] == 1


def test_scheduled_refuses_volumes_and_remote_targets() -> None:
    assert cli.reclaim_main(["--scheduled", "--include-volumes"]) == 2
    assert cli.reclaim_main(["--scheduled", "--target", "all"]) == 2


# ------------------------------------------------------------------ round-1 review fixes


def test_scheduled_reclaims_caches_only(registry, monkeypatch) -> None:
    """Owner decision 2026-12-01: nightly runs never rm/rmi; they report undeclared objects."""
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(
        registry, target, FakeRunner(mac_docker_table()), NOW, scheduled=True
    )
    for source in (
        ReclaimSource.DOCKER_CONTAINERS,
        ReclaimSource.DOCKER_IMAGES_UNUSED,
        ReclaimSource.DOCKER_IMAGES_DANGLING,
    ):
        (a,) = by_source(actions, source)
        assert a.status is ReclaimStatus.SKIPPED and a.items, source
        assert "report only on scheduled runs" in (a.note or "")
    planned = {a.source for a in actions if a.status is ReclaimStatus.PLANNED}
    assert planned == {
        ReclaimSource.DOCKER_BUILD_CACHE,
        ReclaimSource.TART_CACHES,
        ReclaimSource.MISE_CACHE,
        ReclaimSource.UV_CACHE,
        ReclaimSource.NPM_CACHE,
    }
    runner = FakeRunner({"": (0, "", "")})
    reclaim.apply_actions(actions, runner)
    assert not any("rm" in c or "rmi" in c for c in runner.calls)
    tart_calls = [c for c in runner.calls if c[0] == "tart"]
    assert tart_calls == [
        ["tart", "prune", "--entries", "caches", "--older-than", "14"]
    ]


def test_docker_down_fails_closed_where_docker_is_declared(
    registry, monkeypatch
) -> None:
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    down = FakeRunner(
        {"version --format json": (1, "", "Cannot connect to the Docker daemon")}
    )
    mac = core.Target(FleetHost.MAC, [], local=True)
    with pytest.raises(RuntimeError, match="docker is not reachable on mac"):
        reclaim.plan(registry, mac, down, NOW)
    # The VM declares no Docker workloads: no Docker there is normal.
    vm = core.Target(FleetHost.VM, [], local=True)
    (skip,) = by_source(
        reclaim.plan(registry, vm, down, NOW), ReclaimSource.DOCKER_CONTAINERS
    )
    assert skip.status is ReclaimStatus.SKIPPED
    # fleet:status records the outage, so the drift check cannot report a clean host.
    table = {
        "version --format json": (1, "", "daemon down"),
        "df -Pk /": (0, "x\n/dev/x 10 5 5 50% /\n", ""),
    }
    resp = cli.collect_status(
        registry, [FleetHost.PC], FleetHost.MAC, FakeRunner(table)
    )
    assert any(
        "docker is not reachable on pc" in (e.message or "") for e in resp.errors
    )
    assert cli.render_status(resp, None)[1] == 1


def test_target_crash_becomes_error_not_traceback(registry) -> None:
    def boom(argv, timeout):
        raise KeyError("surprise")

    resp = cli.collect_status(registry, [FleetHost.PC], FleetHost.MAC, boom)
    assert resp.errors and resp.targets[0].reachable is False
    resp = cli.collect_reclaim(
        registry,
        [FleetHost.PC],
        FleetHost.MAC,
        boom,
        apply=False,
        include_volumes=False,
    )
    assert resp.errors and resp.reports == []


def test_bad_tart_json_is_a_runtime_error(registry, monkeypatch) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    with pytest.raises(RuntimeError, match="tart list: bad JSON"):
        core.tart_vms(target, FakeRunner({"tart list": (0, "{not json", "")}))


def test_link_aliases_and_registry_ports(registry) -> None:
    assert core.container_names({"Names": "dotfiles-v2,web/dotfiles-v2"}) == [
        "dotfiles-v2"
    ]
    workload = registry.workloads[0].model_copy(
        update={"kind": FleetKind.IMAGE, "name": "localhost"}
    )
    # `localhost:5000/foo` has no tag, so it must not match a `localhost` declaration.
    assert not core.matches(workload, "localhost:5000/foo")
    assert core.matches(workload, "localhost:1.0")


def test_disk_percent_matches_df_use(registry) -> None:
    local = core.Target(FleetHost.MAC, [], local=True)
    # 5% reserved: total 100, used 50, available 45 -> df shows ceil(50/95) = 53%.
    reading = core.read_disk(
        local, FakeRunner({}), registry.retention, usage=lambda _p: Usage(100, 50, 45)
    )
    assert reading.used_percent == 53


# ------------------------------------------------------------------ EGM review fixes


def _remote_payload(target: str, apply: bool) -> str:
    return json.dumps(
        {
            "reports": [{"target": target, "apply": apply, "actions": []}],
            "errors": [],
            "returns": [{"code": "RET_OK" if apply else "RET_DRY_RUN"}],
            "timestamp": "20261201T160000.000000000-0600",
            "timestamp_unix_ns": 1,
        }
    )


def test_scheduled_never_removes_images(registry, monkeypatch) -> None:
    """Owner decision 'caches only': no image removal of any kind on a scheduled run."""
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(
        registry, target, FakeRunner(mac_docker_table()), NOW, scheduled=True
    )
    (dangling,) = by_source(actions, ReclaimSource.DOCKER_IMAGES_DANGLING)
    assert dangling.status is ReclaimStatus.SKIPPED and dangling.items == ["dang1"]
    assert "report only on scheduled runs" in (dangling.note or "")
    runner = FakeRunner({"": (0, "", "")})
    reclaim.apply_actions(actions, runner)
    assert not any("image" in c and "prune" in c for c in runner.calls)
    assert not any("rmi" in c for c in runner.calls)


def test_dangling_images_removed_by_bounded_id_list(registry, monkeypatch) -> None:
    (dangling,) = by_source(
        plan_for(registry, monkeypatch), ReclaimSource.DOCKER_IMAGES_DANGLING
    )
    # A daemon-wide `image prune` is unbounded; interactive removal names each ID.
    assert "prune" not in dangling.argv
    assert dangling.argv[-2:] == ["rmi", "dang1"]


def test_protection_wins_over_registry_order(registry) -> None:
    first = registry.workloads[0].model_copy(
        update={
            "host": FleetHost.MAC,
            "kind": FleetKind.CONTAINER,
            "name": "keep-*",
            "lifecycle": FleetLifecycle.EPHEMERAL,
        }
    )
    keep = first.model_copy(
        update={"name": "keep-me", "lifecycle": FleetLifecycle.PROTECTED}
    )
    reg = registry.model_copy(update={"workloads": [first, keep]})
    found = core.declared(reg, FleetHost.MAC, FleetKind.CONTAINER, "keep-me")
    assert found is not None and core.shields(found)


def test_remote_leaf_rejects_nonzero_or_mismatched_reports() -> None:
    target = core.resolve_target(FleetHost.PC, FleetHost.MAC)
    for rc, body, apply in (
        (0, _remote_payload("vm", False), False),  # report for the wrong target
        (0, _remote_payload("pc", False), True),  # dry-run report for an apply
    ):
        reports, errors = cli.run_remote_leaf(
            target,
            FakeRunner({"host:reclaim": (rc, body + "\n", "")}),
            apply=apply,
            include_volumes=False,
        )
        assert reports == [] and errors, (rc, body, apply)
        assert errors[0].detail and errors[0].detail.get("target") == "pc"


def test_registry_override_is_refused_for_remote_targets(tmp_path: Path) -> None:
    reg = tmp_path / "reg.json"
    reg.write_text(core.DEFAULT_REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    assert cli.reclaim_main(["--target", "pc", "--registry", str(reg)]) == 2
    assert cli.reclaim_main(["--target", "all", "--registry", str(reg)]) == 2


def test_docker_endpoint_and_builder_are_pinned(registry, monkeypatch) -> None:
    pc = core.Target(FleetHost.PC, [], local=True)
    assert pc.docker()[-3:] == ["docker", "--context", "default"]
    assert pc.docker()[:3] == ["env", "-u", "DOCKER_HOST"]
    for host, builder in ((FleetHost.MAC, "desktop-linux"), (FleetHost.PC, "default")):
        assert core.Target(host, [], local=True).builder() == builder
    for action in by_source(
        plan_for(registry, monkeypatch), ReclaimSource.DOCKER_BUILD_CACHE
    ):
        i = action.argv.index("--builder")
        assert action.argv[i + 1] == "desktop-linux"


def test_detect_local_host_requires_provisioned_markers(tmp_path: Path) -> None:
    vm_sysctl = FakeRunner({"kern.hv_vmm_present": (0, "1\n", "")})
    # A macOS guest without the provisioned vm-env.sh (any other guest) is never the managed VM.
    assert core.detect_local_host(vm_sysctl, "darwin", home=tmp_path) is None
    assert (
        core.detect_local_host(FakeRunner({}), "linux", home=tmp_path, root=tmp_path)
        is None
    )
    marker_dir = tmp_path / ".config" / "dotfiles-v2"
    marker_dir.mkdir(parents=True)
    (marker_dir / "vm-env.sh").write_text("export MISE_ENV=vm\n", encoding="utf-8")
    assert core.detect_local_host(vm_sysctl, "darwin", home=tmp_path) is FleetHost.VM
    (marker_dir / "pc-env.sh").write_text(
        "export MISE_ENV=linux,pc\n", encoding="utf-8"
    )
    assert (
        core.detect_local_host(FakeRunner({}), "linux", home=tmp_path, root=tmp_path)
        is FleetHost.PC
    )


def test_disk_check_skips_the_workload_inventory(registry) -> None:
    runner = FakeRunner(mac_docker_table())
    resp = cli.collect_status(
        registry,
        [FleetHost.MAC],
        FleetHost.MAC,
        runner,
        usage=lambda _p: Usage(100, 50, 50),
        check="disk",
    )
    assert resp.targets[0].disk is not None
    # Disk is OK: no listing, inventory or `system df` call can push the doctor past its timeout.
    assert not any("ps" in c or "system" in c or "tart" in c for c in runner.calls)


def test_reclaim_hint_ranks_the_largest_first(registry) -> None:
    table = mac_docker_table(
        **{
            "system df --format json": (
                0,
                jl(
                    {"Type": "Images", "Size": "26GB", "Reclaimable": "13.6GB (50%)"},
                    {
                        "Type": "Local Volumes",
                        "Size": "2GB",
                        "Reclaimable": "116.7MB (4%)",
                    },
                    {"Type": "Build Cache", "Size": "52GB", "Reclaimable": "25.96GB"},
                    {"Type": "Containers", "Size": "6GB", "Reclaimable": "0B (0%)"},
                ),
                "",
            )
        }
    )
    resp = cli.collect_status(
        registry,
        [FleetHost.MAC],
        FleetHost.MAC,
        FakeRunner(table),
        usage=lambda _p: Usage(100, 96, 4),
        check="disk",
    )
    line = cli.render_status(resp, "disk")[0][0]
    assert (
        line.index("Build Cache") < line.index("Images") < line.index("Local Volumes")
    )
    assert "Containers" not in line


def test_stopped_containers_age_from_exit_and_go_by_id(registry, monkeypatch) -> None:
    (containers,) = by_source(
        plan_for(registry, monkeypatch), ReclaimSource.DOCKER_CONTAINERS
    )
    # old-probe exited long ago; fresh-probe was created long ago but stopped yesterday.
    assert containers.items == ["old-probe"]
    assert containers.argv[-2:] == ["rm", "c-old-full"]


def test_pc_hub_members_are_declared_exactly(registry) -> None:
    names = {
        w.name
        for w in registry.workloads
        if w.host is FleetHost.PC and w.name.startswith("pc-hub")
    }
    assert "pc-hub-*" not in names and "pc-hub_*" not in names
    assert {"pc-hub-caddy", "pc-hub-beszel", "pc-hub_valkey_data"} <= names


def test_scheduled_build_cache_keeps_the_age_bound_only(registry, monkeypatch) -> None:
    """Owner decision 2026-12-01: the size cap never runs on a schedule (it can take recent layers)."""
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(
        registry, target, FakeRunner(mac_docker_table()), NOW, scheduled=True
    )
    age, cap = by_source(actions, ReclaimSource.DOCKER_BUILD_CACHE)
    assert age.status is ReclaimStatus.PLANNED and "until=168h" in age.argv
    assert cap.status is ReclaimStatus.SKIPPED and "--max-used-space" in cap.argv
    runner = FakeRunner({"": (0, "", "")})
    reclaim.apply_actions(actions, runner)
    assert not any("--max-used-space" in c for c in runner.calls)


def _scheduled_cache_plan(
    registry,
    monkeypatch,
    *,
    disk_percent: int = 85,
    du: tuple[int, str, str] = (0, "Total: 100GB\n", ""),
    enforce_cap: bool = True,
):
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    runner = FakeRunner(mac_docker_table(**{"buildx du": du}))
    disk = core.read_disk(
        target,
        FakeRunner({}),
        registry.retention,
        usage=lambda _p: Usage(100, disk_percent, 100 - disk_percent),
    )
    actions = reclaim.plan(
        registry,
        target,
        runner,
        NOW,
        scheduled=True,
        disk=disk,
        enforce_cap=enforce_cap,
    )
    cap = by_source(actions, ReclaimSource.DOCKER_BUILD_CACHE)[1]
    return cap, actions, runner


def test_cap_enforced_on_schedule_only_at_warn_with_cache_over_cap(
    registry, monkeypatch
) -> None:
    cap, _, _ = _scheduled_cache_plan(registry, monkeypatch)
    assert cap.status is ReclaimStatus.PLANNED
    assert cap.argv[-2:] == ["--max-used-space", "80gb"]
    assert "over the 80 GiB cap" in (cap.note or "")


def test_cap_waits_below_warn_under_cap_and_when_du_is_unknown(
    registry, monkeypatch
) -> None:
    cap, _, _ = _scheduled_cache_plan(registry, monkeypatch, disk_percent=84)
    assert cap.status is ReclaimStatus.SKIPPED
    assert "waits for disk >= 85%" in (cap.note or "")
    cap, _, _ = _scheduled_cache_plan(
        registry, monkeypatch, du=(0, "Total: 50GB\n", "")
    )
    assert cap.status is ReclaimStatus.SKIPPED
    assert "under the 80 GiB cap" in (cap.note or "")
    cap, _, _ = _scheduled_cache_plan(registry, monkeypatch, du=(1, "", "boom"))
    assert cap.status is ReclaimStatus.SKIPPED
    assert "cache size unknown" in (cap.note or "")


def test_cap_flag_off_on_schedule_is_the_2026_12_01_contract(
    registry, monkeypatch
) -> None:
    cap, _, _ = _scheduled_cache_plan(registry, monkeypatch, enforce_cap=False)
    assert cap.status is ReclaimStatus.SKIPPED
    assert "--enforce-cap" in (cap.note or "")


def test_cap_apply_skips_when_the_build_lock_is_busy(registry, monkeypatch) -> None:
    _, actions, _ = _scheduled_cache_plan(registry, monkeypatch)
    runner = FakeRunner({"": (0, "", "")})
    done = reclaim.apply_actions(
        actions, runner, build_lock=lambda: (None, "docker-build lock is busy (test)")
    )
    cap = next(a for a in done if "--max-used-space" in a.argv)
    assert cap.status is ReclaimStatus.SKIPPED and "lock is busy" in (cap.note or "")
    assert not any("--max-used-space" in c for c in runner.calls)


def test_cap_apply_runs_under_the_build_lock(registry, monkeypatch, tmp_path) -> None:
    _, actions, _ = _scheduled_cache_plan(registry, monkeypatch)
    fd = os.open(tmp_path / "docker-build.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        runner = FakeRunner({"": (0, "", "")})
        done = reclaim.apply_actions(actions, runner, build_lock=lambda: (fd, ""))
        cap = next(a for a in done if "--max-used-space" in a.argv)
        assert cap.status is ReclaimStatus.APPLIED
        assert any("--max-used-space" in c for c in runner.calls)
        with pytest.raises(OSError):
            os.fstat(fd)  # the lock fd is closed once the action ends
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _cap(registry, host: FleetHost, runner):
    return reclaim._cap_action(
        registry,
        core.Target(host, [], local=True),
        runner,
        scheduled=False,
        disk=None,
        enforce_cap=False,
    )


def test_cap_lock_requirement_follows_the_build_host(registry, monkeypatch) -> None:
    """Only the Mac/VM build sites hold the docker-build lock; pc builds share none."""
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    runner = FakeRunner(mac_docker_table())
    for host, needs_lock in (
        (FleetHost.PC, False),
        (FleetHost.MAC, True),
        (FleetHost.VM, True),
    ):
        cap = _cap(registry, host, runner)
        assert bool(cap.lock) is needs_lock, host


def test_pc_interactive_cap_runs_without_the_mac_build_lock(registry) -> None:
    """No pc build site holds the Mac's docker-build lock, so a busy lock must not skip pc's cap."""
    runner = FakeRunner({"": (0, "", "")})
    cap = _cap(registry, FleetHost.PC, runner)
    (done,) = reclaim.apply_actions(
        [cap], runner, build_lock=lambda: (None, "docker-build lock is busy (test)")
    )
    assert done.status is ReclaimStatus.APPLIED
    assert any("--max-used-space" in c for c in runner.calls)


def test_mac_cap_still_skips_while_a_build_holds_the_lock(registry) -> None:
    runner = FakeRunner({"": (0, "", "")})
    cap = _cap(registry, FleetHost.MAC, runner)
    (done,) = reclaim.apply_actions(
        [cap], runner, build_lock=lambda: (None, "docker-build lock is busy (test)")
    )
    assert done.status is ReclaimStatus.SKIPPED
    assert "lock is busy" in (done.note or "")
    assert runner.calls == []


def test_cap_decision_skips_when_disk_fell_below_warn_after_the_prune(
    registry,
) -> None:
    """The decision is re-runnable: the age prune can free enough disk that the cap is moot."""
    r = registry.retention
    reading = core._reading
    hot = reading("/x", 1000, 850, 150, r)  # 85% used
    cool = reading("/x", 1000, 800, 200, r)  # 80% used
    over_cap = (r.build_cache_max_used_gb + 10) * 1024**3
    assert reclaim.cap_skip_reason(r, hot, over_cap) is None
    reason = reclaim.cap_skip_reason(r, cool, over_cap)
    assert reason and f"waits for disk >= {r.disk_warn_percent}%" in reason
    assert "under the 80 GiB cap" in (
        reclaim.cap_skip_reason(r, hot, r.build_cache_max_used_gb * 1024**3) or ""
    )
    assert "disk use unknown" in (reclaim.cap_skip_reason(r, None, over_cap) or "")
    assert "cache size unknown" in (reclaim.cap_skip_reason(r, hot, None) or "")


def test_cap_decision_probes_the_cache_only_when_disk_warrants(registry) -> None:
    """A low disk reading rejects before `docker buildx du`, whose 120s probe runs under the lock."""
    r = registry.retention
    target = core.Target(FleetHost.MAC, [], local=True)
    runner = FakeRunner({"buildx du": (0, "Total: 50GB\n", "")})
    cool = core._reading("/x", 1000, 800, 200, r)
    reason, cache = reclaim.cap_decision(target, runner, r, cool)
    assert reason and "waits for disk" in reason and cache is None
    assert runner.calls == []
    hot = core._reading("/x", 1000, 850, 150, r)
    reason, cache = reclaim.cap_decision(target, runner, r, hot)
    assert reason and "under the 80 GiB cap" in reason
    assert cache == 50_000_000_000
    assert sum("buildx du" in " ".join(c) for c in runner.calls) == 1


def test_scheduled_cap_probes_the_cache_once(registry, monkeypatch) -> None:
    """The planned cap reuses the size cap_decision measured; a second probe could fail and crash."""
    cap, _, runner = _scheduled_cache_plan(registry, monkeypatch)
    assert cap.status is ReclaimStatus.PLANNED
    assert sum("buildx du" in " ".join(c) for c in runner.calls) == 1


def test_scheduled_cap_rechecks_disk_after_the_age_prune(
    registry, monkeypatch, tmp_path
) -> None:
    """The cap decision runs at apply time, after the earlier actions and under the lock."""
    _, actions, _ = _scheduled_cache_plan(registry, monkeypatch)
    fd = os.open(tmp_path / "docker-build.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        runner = FakeRunner({"": (0, "", "")})
        calls: list[str] = []

        def gate(_action) -> str | None:
            calls.append("gate")
            os.fstat(fd)  # raises if the lock is not held while the decision runs
            return "size cap waits for disk >= 85% (now 80%)"

        done = reclaim.apply_actions(
            actions, runner, build_lock=lambda: (fd, ""), cap_gate=gate
        )
        cap = next(a for a in done if "--max-used-space" in a.argv)
        assert cap.status is ReclaimStatus.SKIPPED and "waits for disk" in (
            cap.note or ""
        )
        assert calls == ["gate"]
        assert any("until=168h" in c for c in runner.calls)  # the age prune ran first
        assert not any("--max-used-space" in c for c in runner.calls)
        with pytest.raises(OSError):
            os.fstat(fd)  # the skipped cap still releases the lock
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def test_enforce_cap_needs_scheduled(capsys) -> None:
    assert cli.reclaim_main(["--enforce-cap"]) == 2
    assert "--enforce-cap needs --scheduled" in capsys.readouterr().err
    assert cli.reclaim_main(["--cap-now"]) == 2
    assert "--cap-now needs --scheduled" in capsys.readouterr().err


def test_cap_now_ignores_the_disk_level_but_not_the_cache_size(registry) -> None:
    """#869: the pc:update window trims a cache over the cap at any disk use, at plan and at apply time."""
    r = registry.retention
    target = core.Target(FleetHost.PC, [], local=True)
    over = f"Total: {r.build_cache_max_used_gb + 10}GiB\n"
    cool = core._reading("/x", 1000, 700, 300, r)  # 70% used: below warn
    reason, cache = reclaim.cap_decision(
        target, FakeRunner({"buildx du": (0, over, "")}), r, cool, any_level=True
    )
    assert reason is None and cache
    reason, _ = reclaim.cap_decision(
        target, FakeRunner({"buildx du": (0, over, "")}), r, None, any_level=True
    )
    assert reason is None  # no disk reading needed
    reason, _ = reclaim.cap_decision(
        target,
        FakeRunner({"buildx du": (0, "Total: 5GiB\n", "")}),
        r,
        cool,
        any_level=True,
    )
    assert reason and "under the 80 GiB cap" in reason
    gate = cli._scheduled_cap_gate(
        target,
        FakeRunner({"buildx du": (0, over, "")}),
        r,
        lambda _path: SimpleNamespace(total=1000, used=700, free=300),
        cap_now=True,
    )
    cap_action = reclaim.ReclaimAction.model_construct()
    assert gate(cap_action) is None
    strict = cli._scheduled_cap_gate(
        target,
        FakeRunner({"buildx du": (0, over, "")}),
        r,
        lambda _path: SimpleNamespace(total=1000, used=700, free=300),
    )
    assert "waits for disk" in (strict(cap_action) or "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("122.8GB", 122_800_000_000),
        ("1.5GiB", 1_610_612_736),
        ("512kB", 512_000),
        ("junk", None),
    ],
)
def test_parse_du_size(raw, expected) -> None:
    assert reclaim._parse_du_size(raw) == expected


def test_container_gone_between_listing_and_inspect_keeps_the_plan(
    registry, monkeypatch
) -> None:
    """Round 4: a vanished container must not abort the plan (the nightly cache prunes)."""
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    table = mac_docker_table(
        **{
            "inspect --type container --format {{.Id}} {{.State.FinishedAt}}": (
                1,
                "c-old-full 2026-10-01T16:00:00Z\n",
                "Error: No such container: c-fresh",
            )
        }
    )
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(registry, target, FakeRunner(table), NOW, scheduled=True)
    (containers,) = by_source(actions, ReclaimSource.DOCKER_CONTAINERS)
    assert containers.items == ["old-probe"]
    assert any(
        a.source is ReclaimSource.MISE_CACHE and a.status is ReclaimStatus.PLANNED
        for a in actions
    )


# ------------------------------------------------------------------ round 6 (Codex reviews)


def test_remote_partial_failure_keeps_the_matching_report() -> None:
    target = core.resolve_target(FleetHost.PC, FleetHost.MAC)
    reports, errors = cli.run_remote_leaf(
        target,
        FakeRunner({"host:reclaim": (1, _remote_payload("pc", True) + "\n", "")}),
        apply=True,
        include_volumes=False,
    )
    assert [r.target for r in reports] == [FleetHost.PC]
    assert errors and "exited 1" in (errors[0].message or "")


def test_image_removal_skips_ids_with_a_shielded_alias(registry, monkeypatch) -> None:
    table = mac_docker_table()
    rows = [json.loads(ln) for ln in table["image ls --format json"][1].splitlines()]
    rows.append(
        {"Repository": "dotfiles-v2", "Tag": "old", "ID": "a1", "CreatedAt": OLD}
    )
    body = "\n".join(json.dumps(r) for r in rows)
    table["image ls --no-trunc --format json"] = (0, body, "")
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(registry, target, FakeRunner(table), NOW)
    (unused,) = by_source(actions, ReclaimSource.DOCKER_IMAGES_UNUSED)
    # a1 is also tagged dotfiles-v2:old (persistent), so the whole ID is kept.
    assert "a1" not in unused.argv


def test_inventory_churn_keeps_scheduled_cache_prunes(registry, monkeypatch) -> None:
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    table = mac_docker_table(
        **{
            "inspect --type container --format {{.Image}}": (
                1,
                "d1\nabc123\n",
                "Error: No such container: c4",
            )
        }
    )
    target = core.Target(FleetHost.MAC, [], local=True)
    actions = reclaim.plan(registry, target, FakeRunner(table), NOW, scheduled=True)
    assert any(a.source is ReclaimSource.DOCKER_BUILD_CACHE for a in actions)
    # A real daemon failure mid-inventory: scheduled keeps its caches, interactive refuses.
    broken = mac_docker_table(
        **{"ps -a -q --no-trunc": (1, "", "Cannot connect to the Docker daemon")}
    )
    actions = reclaim.plan(registry, target, FakeRunner(broken), NOW, scheduled=True)
    planned = {a.source for a in actions if a.status is ReclaimStatus.PLANNED}
    assert (
        ReclaimSource.DOCKER_BUILD_CACHE in planned
        and ReclaimSource.MISE_CACHE in planned
    )
    assert any("inventory incomplete" in (a.note or "") for a in actions)
    with pytest.raises(RuntimeError):
        reclaim.plan(registry, target, FakeRunner(broken), NOW)


def test_inspect_failure_other_than_missing_is_not_partial_success() -> None:
    target = core.Target(FleetHost.MAC, [], local=True)
    runner = FakeRunner(
        {
            "inspect": (
                1,
                "c-old-full 2026-10-01T16:00:00Z\n",
                "error during connect: EOF",
            )
        }
    )
    with pytest.raises(RuntimeError):
        core.inspect_lines(target, runner, ["c-old", "c-fresh"], ["--format", "x"])


def test_id_lists_are_batched() -> None:
    ids = [f"id{i}" for i in range(250)]
    assert [len(b) for b in core.batches(ids)] == [100, 100, 50]


def test_uv_failures_other_than_a_busy_lock_fail(registry) -> None:
    from dotfiles_py.generated.host_reclaim_schema import ReclaimAction

    action = ReclaimAction(
        source=ReclaimSource.UV_CACHE,
        argv=["uv", "cache", "prune"],
        items=[],
        status=ReclaimStatus.PLANNED,
    )
    denied = FakeRunner({"uv": (2, "", "error: Permission denied opening lock file")})
    (done,) = reclaim.apply_actions([action], denied)
    assert done.status is ReclaimStatus.FAILED
    busy = FakeRunner({"uv": (2, "", "error: Timed out waiting for the cache lock")})
    (done,) = reclaim.apply_actions([action], busy)
    assert done.status is ReclaimStatus.SKIPPED


def test_container_rows_need_a_known_state_name_and_id(registry, monkeypatch) -> None:
    table = mac_docker_table()
    rows = [json.loads(ln) for ln in table["ps -a --format json"][1].splitlines()]
    rows += [
        {"Names": "odd-state", "ID": "c-odd", "State": "weird", "CreatedAt": OLD},
        {"Names": "", "ID": "c-noname", "State": "exited", "CreatedAt": OLD},
    ]
    table["ps -a --format json"] = (0, "\n".join(json.dumps(r) for r in rows), "")
    table["inspect --type container --format {{.Id}} {{.State.FinishedAt}}"] = (
        0,
        "c-old-full 2026-10-01T16:00:00Z\nc-odd-full 2026-10-01T16:00:00Z\n"
        "c-noname-full 2026-10-01T16:00:00Z\n",
        "",
    )
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    (containers,) = by_source(
        reclaim.plan(registry, target, FakeRunner(table), NOW),
        ReclaimSource.DOCKER_CONTAINERS,
    )
    assert containers.items == ["old-probe"]


def test_unexpected_sysctl_value_is_a_probe_failure_not_a_verdict() -> None:
    for out in ("", "2\n"):
        runner = FakeRunner({"kern.hv_vmm_present": (0, out, "")})
        with pytest.raises(core.HostProbeError):
            core.detect_local_host(runner, "darwin")


def test_wrong_json_shape_is_an_error_not_an_empty_inventory() -> None:
    with pytest.raises(ValueError):
        core.json_lines('["a", "b"]')
    target = core.Target(FleetHost.MAC, [], local=True)
    with pytest.raises(RuntimeError):
        core.docker_json(target, FakeRunner({"ps -a": (0, '["x"]', "")}), ["ps", "-a"])


def test_tart_missing_is_unknown_not_absent(registry, monkeypatch) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda t: None)
    target = core.Target(FleetHost.MAC, [], local=True)
    obs = core.observe(
        registry, target, FakeRunner(mac_docker_table()), with_docker=True
    )
    assert not any(o.kind is FleetKind.TART_VM for o in obs)
    resp = cli.collect_status(
        registry,
        [FleetHost.MAC],
        FleetHost.MAC,
        FakeRunner(mac_docker_table()),
        usage=lambda _p: Usage(100, 50, 50),
    )
    assert any("tart is not on PATH" in (e.message or "") for e in resp.errors)


def test_optional_telemetry_is_never_missing(registry) -> None:
    target = core.Target(FleetHost.PC, [], local=True)
    table = {
        "ps -a --format json": (
            0,
            jl({"Names": "pc-hub-caddy", "State": "running"}),
            "",
        ),
        "volume ls --format json": (0, "", ""),
        "image ls --format json": (0, "", ""),
    }
    obs = core.observe(registry, target, FakeRunner(table), with_docker=True)
    missing = {o.name for o in obs if o.drift is FleetDrift.MISSING}
    assert "pc-hub-beszel" in missing and "pc-hub-lgtm" not in missing
    assert core.shields(
        core.declared(registry, FleetHost.PC, FleetKind.CONTAINER, "pc-hub-lgtm")
    )


def test_data_volumes_and_mac_cert_runs_are_declared(registry) -> None:
    for host in (FleetHost.MAC, FleetHost.PC):
        names = {
            w.name
            for w in registry.workloads
            if w.host is host and w.kind is FleetKind.VOLUME
        }
        assert "dotfiles-v2-*" not in names and "dotfiles-v2-claude" in names
        assert (
            core.declared(
                registry, host, FleetKind.VOLUME, "dotfiles-v2-cpp-cert-build-pc-1"
            )
            is not None
        )
    assert (
        core.declared(
            registry, FleetHost.MAC, FleetKind.CONTAINER, "dotfiles-v2-cpp-cert-abc"
        )
        is not None
    )


def test_full_status_shows_reclaimable_even_when_disk_is_ok(
    registry, monkeypatch
) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda t: f"/bin/{t}")
    resp = cli.collect_status(
        registry,
        [FleetHost.MAC],
        FleetHost.MAC,
        FakeRunner(mac_docker_table()),
        usage=lambda _p: Usage(100, 50, 50),
    )
    lines, _ = cli.render_status(resp, None)
    assert any(ln.startswith("INFO  mac: reclaimable: Images") for ln in lines)


# ------------------------------------------------------------------ round 7


def test_multi_tag_images_are_reported_not_planned_to_fail(
    registry, monkeypatch
) -> None:
    table = mac_docker_table()
    rows = [json.loads(ln) for ln in table["image ls --format json"][1].splitlines()]
    rows.append({"Repository": "alpine", "Tag": "latest", "ID": "a1", "CreatedAt": OLD})
    table["image ls --no-trunc --format json"] = (
        0,
        "\n".join(json.dumps(r) for r in rows),
        "",
    )
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    unused = by_source(
        reclaim.plan(registry, target, FakeRunner(table), NOW),
        ReclaimSource.DOCKER_IMAGES_UNUSED,
    )
    report = [a for a in unused if a.status is ReclaimStatus.SKIPPED]
    planned = [a for a in unused if a.status is ReclaimStatus.PLANNED]
    assert report and report[0].items == ["alpine:3.20 alpine:latest"]
    assert planned and "a1" not in planned[0].argv
    assert planned[0].argv[-3:] == ["rmi", "b1", "u1"]


def test_remote_leaf_refuses_when_it_is_not_the_requested_host(monkeypatch) -> None:
    monkeypatch.setattr(core, "detect_local_host", lambda *_a, **_k: FleetHost.MAC)
    assert cli.reclaim_main(["--target", "pc", "--expect-local"]) == 2
    assert cli.reclaim_main(["--target", "host", "--expect-local"]) == 2


def test_probe_failure_fails_reclaim_instead_of_skipping(monkeypatch) -> None:
    def broken(*_a, **_k):
        raise core.HostProbeError("kern.hv_vmm_present probe failed")

    monkeypatch.setattr(core, "detect_local_host", broken)
    assert cli.reclaim_main(["--scheduled"]) == 1
    assert cli.status_main(["--target", "host", "--check", "drift"]) == 0
    assert cli.status_main(["--target", "host", "--check", "disk"]) == 1


# ------------------------------------------------------------------ round 8


def test_docker_config_and_buildx_overrides_are_cleared() -> None:
    argv = core.Target(FleetHost.MAC, [], local=True).docker()
    for var in ("DOCKER_CONFIG", "BUILDX_CONFIG", "BUILDX_BUILDER", "DOCKER_HOST"):
        assert ["-u", var] == argv[argv.index(var) - 1 : argv.index(var) + 1]


def test_context_on_another_engine_stops_reclaim(registry, monkeypatch) -> None:
    monkeypatch.setattr(reclaim.shutil, "which", lambda t: f"/bin/{t}")
    target = core.Target(FleetHost.MAC, [], local=True)
    remote = mac_docker_table(
        **{"context inspect desktop-linux": (0, "tcp://10.0.0.9:2376\n", "")}
    )
    with pytest.raises(RuntimeError, match="resolves to"):
        reclaim.plan(registry, target, FakeRunner(remote), NOW)
    actions = reclaim.plan(registry, target, FakeRunner(remote), NOW, scheduled=True)
    assert not any("docker" in a.argv for a in actions)
    assert any("docker skipped" in (a.note or "") for a in actions)
    builder = mac_docker_table(
        **{"buildx inspect desktop-linux": (0, "Driver: remote\n", "")}
    )
    with pytest.raises(RuntimeError, match="driver"):
        reclaim.plan(registry, target, FakeRunner(builder), NOW)


def _queued(source, argv, items):
    from dotfiles_py.generated.host_reclaim_schema import ReclaimAction

    return ReclaimAction(
        source=source, argv=argv, items=items, status=ReclaimStatus.PLANNED
    )


def test_image_tagged_after_planning_is_kept() -> None:
    action = _queued(
        ReclaimSource.DOCKER_IMAGES_UNUSED,
        ["docker", "rmi", "sha256:a", "sha256:b"],
        ["alpine:3.20", "ubuntu:26.10"],
    )
    runner = FakeRunner(
        {
            "image inspect": (
                0,
                'sha256:a ["alpine:3.20","dotfiles-v2:keep"]\nsha256:b ["ubuntu:26.10"]\n',
                "",
            ),
            "rmi": (0, "", ""),
        }
    )
    (done,) = reclaim.apply_actions([action], runner, NOW)
    assert done.argv == ["docker", "rmi", "sha256:b"] and done.items == ["ubuntu:26.10"]
    assert runner.calls[-1] == ["docker", "rmi", "sha256:b"]
    dangling = _queued(
        ReclaimSource.DOCKER_IMAGES_DANGLING,
        ["docker", "rmi", "sha256:c"],
        ["sha256:c"],
    )
    tagged = FakeRunner({"image inspect": (0, 'sha256:c ["dotfiles-v2:new"]\n', "")})
    (done,) = reclaim.apply_actions([dangling], tagged, NOW)
    assert done.status is ReclaimStatus.SKIPPED
    assert not any("rmi" in c for c in tagged.calls)


def test_replacement_volume_is_kept() -> None:
    action = _queued(
        ReclaimSource.DOCKER_VOLUMES,
        ["docker", "volume", "rm", "old-vol", "swapped-vol"],
        ["old-vol", "swapped-vol"],
    )
    runner = FakeRunner(
        {
            "volume inspect": (
                0,
                "old-vol 2026-10-01T16:00:00Z\nswapped-vol 2026-12-01T15:59:00Z\n",
                "",
            ),
            "volume rm": (0, "", ""),
        }
    )
    (done,) = reclaim.apply_actions([action], runner, NOW)
    assert done.argv == ["docker", "volume", "rm", "old-vol"]
    assert "changed since planning" in (done.note or "")


def test_recheck_daemon_error_fails_instead_of_removing() -> None:
    action = _queued(
        ReclaimSource.DOCKER_IMAGES_DANGLING,
        ["docker", "rmi", "sha256:c"],
        ["sha256:c"],
    )
    runner = FakeRunner({"image inspect": (1, "", "error during connect: EOF")})
    (done,) = reclaim.apply_actions([action], runner, NOW)
    assert done.status is ReclaimStatus.FAILED
    assert not any("rmi" in c for c in runner.calls)


def test_digest_only_image_counts_as_unchanged() -> None:
    assert reclaim._same_refs({"searxng/searxng@sha256:a7fc"}, {"searxng/searxng"})
    assert reclaim._same_refs(set(), {"searxng/searxng"})
    # A real tag appearing after planning is a change.
    assert not reclaim._same_refs({"searxng/searxng:keep"}, {"searxng/searxng"})
    assert not reclaim._same_refs({"alpine:3.20", "alpine:keep"}, {"alpine:3.20"})
    assert reclaim._same_refs({"alpine:3.20"}, {"alpine:3.20"})


def test_owner_kept_mac_builds_are_shielded(registry) -> None:
    for kind, name in (
        (FleetKind.IMAGE, "p2996-deps-probe:latest"),
        (FleetKind.IMAGE, "zcode-glm:3.18.2-47-ow"),
        (FleetKind.IMAGE, "ghcr.io/ray-manaloto/hft-toolchain:latest"),
        (FleetKind.VOLUME, "zcode-home"),
    ):
        assert core.shields(core.declared(registry, FleetHost.MAC, kind, name)), name


def test_lead_confirmed_pc_workloads_are_shielded(registry) -> None:
    for kind, name in (
        (FleetKind.CONTAINER, "shipkit"),
        (FleetKind.CONTAINER, "openshell-cpp-pc-gateway-1"),
        (FleetKind.IMAGE, "ghcr.io/nvidia/openshell/gateway:0.1.9"),
        (
            FleetKind.VOLUME,
            "0a2685f9e1bba489f6422f2194a4065a7eeae5faf7a0dfbae8be4f6460dc6eb3",
        ),
    ):
        assert core.shields(core.declared(registry, FleetHost.PC, kind, name)), name


# ------------------------------------------------------------------ reclaim diagnostics (2026-12-02)


def _planned(source: ReclaimSource, argv: list[str]):
    from dotfiles_py.generated.host_reclaim_schema import ReclaimAction

    return ReclaimAction(
        source=source, argv=argv, items=[], status=ReclaimStatus.PLANNED
    )


MISE_FAIL = (
    "INFO  pruning ~/.cache/mise/node/x\n"
    "mise ERROR failed to remove ~/.cache/mise/node: Directory not empty (os error 66)\n"
    "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information\n"
)


def test_failure_keeps_the_real_error_and_the_tail_not_the_footer() -> None:
    runner = FakeRunner({"mise cache prune": (1, "", MISE_FAIL)})
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.MISE_CACHE, ["mise", "cache", "prune", "-v"])],
        runner,
    )
    assert done.status is ReclaimStatus.FAILED
    assert "Directory not empty" in (done.note or "")
    assert "Run with --verbose" not in (done.note or "")
    assert done.output_tail[-1].endswith("for more information")
    assert len(done.output_tail) == 3
    assert len(runner.calls) == 1


def _mise_eacces(entry: Path) -> str:
    return (
        f"INFO  pruning {entry}\n"
        f"   0: failed to remove: {entry}\n"
        "   1: Permission denied (os error 13)\n"
    )


def _eacces_cache(tmp_path: Path) -> Path:
    cache = tmp_path / "mise-cache"
    (cache / "ruff" / "0.15.11").mkdir(parents=True)
    (cache / "ruff" / "0.15.11" / "bin_paths-1.msgpack.z").write_bytes(b"x")
    return cache


def test_root_owned_mise_cache_is_skipped_with_its_fix(
    tmp_path: Path, monkeypatch
) -> None:
    """#1118: entries another user owns are reported with the chown line, not failed."""
    cache = _eacces_cache(tmp_path)
    (cache / "mine").mkdir()
    foreign = {
        cache / "ruff" / "0.15.11",
        cache / "ruff" / "0.15.11" / "bin_paths-1.msgpack.z",
    }
    real_lstat = Path.lstat

    def lstat(self: Path):  # the two ruff entries are "root-owned"
        st = real_lstat(self)
        if self in foreign:
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, *tuple(st)[5:10])
            )
        return st

    monkeypatch.setattr(Path, "lstat", lstat)
    runner = FakeRunner(
        {
            "mise cache prune": (1, "", _mise_eacces(cache / "ruff" / "0.15.11")),
            "mise cache path": (0, f"{cache}\n", ""),
        }
    )
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.MISE_CACHE, ["mise", "cache", "prune", "-v"])], runner
    )
    assert done.status is ReclaimStatus.SKIPPED
    note = done.note or ""
    assert note.startswith(f"2 entries in {cache} are owned by another user")
    assert str(cache / "ruff" / "0.15.11") in note and "mine" not in note
    assert note.endswith(f'sudo chown -R "$(id -un)" {cache}')
    assert done.rc == 1
    # The same foreign entries do not excuse a Permission denied on an entry they do not explain.
    runner = FakeRunner(
        {
            "mise cache prune": (1, "", _mise_eacces(cache / "mine")),
            "mise cache path": (0, f"{cache}\n", ""),
        }
    )
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.MISE_CACHE, ["mise", "cache", "prune", "-v"])], runner
    )
    assert done.status is ReclaimStatus.FAILED


def test_mise_cache_eacces_without_foreign_entries_still_fails(tmp_path: Path) -> None:
    cache = _eacces_cache(tmp_path)
    runner = FakeRunner(
        {
            "mise cache prune": (1, "", _mise_eacces(cache / "ruff" / "0.15.11")),
            "mise cache path": (0, f"{cache}\n", ""),
        }
    )
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.MISE_CACHE, ["mise", "cache", "prune", "-v"])], runner
    )
    assert done.status is ReclaimStatus.FAILED
    assert "Permission denied" in (done.note or "")


def test_tail_is_bounded() -> None:
    noisy = "\n".join(f"line {i}" for i in range(50)) + "\nerror: boom\n"
    runner = FakeRunner({"npm": (1, "", noisy)})
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.NPM_CACHE, ["npm", "cache", "verify"])],
        runner,
    )
    assert len(runner.calls) == 1
    assert len(done.output_tail) == reclaim.TAIL_LINES
    assert done.note == "error: boom"


def test_freed_bytes_per_action_and_per_report() -> None:
    frees = iter([100, 160, 160, 150])
    actions = reclaim.apply_actions(
        [
            _planned(ReclaimSource.NPM_CACHE, ["npm", "cache", "verify"]),
            _planned(ReclaimSource.UV_CACHE, ["uv", "cache", "prune"]),
        ],
        FakeRunner({"npm": (0, "", ""), "uv": (0, "", "")}),
        free=lambda: next(frees),
    )
    assert [a.freed_bytes for a in actions] == [60, -10]
    target = core.Target(FleetHost.MAC, [], local=True)
    reading = core._reading
    r = core.load_registry().retention
    before = reading("/x", 1000, 900, 100, r)
    after = reading("/x", 1000, 850, 150, r)
    rep = reclaim.report(
        target, actions, apply=True, disk_before=before, disk_after=after
    )
    assert rep.freed_bytes == 50
    dry = reclaim.report(
        target, actions, apply=False, disk_before=before, disk_after=after
    )
    assert dry.freed_bytes is None
    lines, _ = cli.render_reclaim(
        HostReclaimResponse.model_validate(
            {
                "reports": [rep.model_dump(mode="json")],
                "timestamp": "20261202T120000.000000000+0000",
                "timestamp_unix_ns": 1,
                "errors": [],
                "returns": [],
            }
        )
    )
    assert any(ln.strip().startswith("freed:") for ln in lines)


def test_unmeasurable_free_space_leaves_freed_bytes_null() -> None:
    def broken() -> int:
        raise RuntimeError("df failed")

    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.NPM_CACHE, ["npm", "cache", "verify"])],
        FakeRunner({"npm": (0, "", "")}),
        free=broken,
    )
    assert done.status is ReclaimStatus.APPLIED and done.freed_bytes is None


def test_disk_full_refusal_uses_the_registry_fail_threshold(registry) -> None:
    gib = 1024**3
    full = Usage(total=100 * gib, used=95 * gib, free=5 * gib)
    msg = core.disk_full_refusal(registry, usage=lambda p: full, platform="darwin")
    assert msg and "95% used" in msg and "5.0 GiB free" in msg and "host:reclaim" in msg
    assert "/System/Volumes/Data" in msg
    ok = Usage(total=100 * gib, used=94 * gib, free=6 * gib)
    assert (
        core.disk_full_refusal(registry, usage=lambda p: ok, platform="linux") is None
    )


def test_failure_note_reads_the_whole_output_and_never_the_footer() -> None:
    progress = "\n".join(f"INFO pruning {i}" for i in range(30))
    note = reclaim._failure_note(
        "mise ERROR Permission denied (os error 13)\n", progress, 1
    )
    assert note.startswith("mise ERROR Permission denied")
    footer_only = reclaim._failure_note(
        "denied here\nmise ERROR Run with --verbose or MISE_VERBOSE=1 for more information\n",
        "",
        1,
    )
    assert footer_only == "denied here"
    assert reclaim._failure_note("", "", 3) == "exit 3"


def test_uv_busy_is_classified_from_the_full_output() -> None:
    noisy = "error: Timed out waiting for the cache lock\n" + "\n".join(
        f"x{i}" for i in range(40)
    )
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.UV_CACHE, ["uv", "cache", "prune"])],
        FakeRunner({"uv": (2, "", noisy)}),
    )
    assert done.status is ReclaimStatus.SKIPPED


def test_tail_keeps_stderr_ahead_of_verbose_stdout() -> None:
    progress = "\n".join(f"INFO pruning {i}" for i in range(25))
    tail = reclaim._tail("mise ERROR Permission denied (os error 13)\n", progress)
    assert len(tail) == reclaim.TAIL_LINES
    assert tail[0].startswith("mise ERROR Permission denied")
    assert tail[-1] == "INFO pruning 24"


def test_default_runner_keeps_output_printed_before_a_timeout() -> None:
    rc, out, err = core.default_runner(
        ["sh", "-c", "echo progress; echo 'real error' >&2; sleep 5"], 0.5
    )
    assert rc == 124 and "progress" in out
    assert (
        err.splitlines()[0] == "real error"
        and "timed out after" in err.splitlines()[-1]
    )


def test_no_usable_capacity_reads_as_full(registry) -> None:
    for usage in (
        Usage(total=0, used=0, free=0),
        Usage(total=100 * 1024**3, used=0, free=0),
    ):
        refusal = core.disk_full_refusal(
            registry, usage=lambda p, u=usage: u, platform="darwin"
        )
        assert refusal is not None and "100% used" in refusal


def test_output_masks_url_credentials() -> None:
    secret = "hunter" + "2-not-real"
    err = f"error: fetch https://bob:{secret}@example.com/x failed\n"
    (done,) = reclaim.apply_actions(
        [_planned(ReclaimSource.NPM_CACHE, ["npm", "cache", "verify"])],
        FakeRunner({"npm": (1, "", err)}),
    )
    text = "\n".join([done.note or "", *done.output_tail])
    assert secret not in text and "https://***@example.com/x" in text
