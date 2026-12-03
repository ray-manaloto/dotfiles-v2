"""LGTM state backup and restore (pc-hub-telemetry-qualify): unit fixtures without Docker.

The scratch-compose-project rehearsal of the real Docker engine is a leg of `tests/fixtures/otel/lgtm_boot.py`
(run with PC_HUB_DOCKER_FIXTURES=1 through `test_lgtm_boots_with_committed_settings`).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from pc_hub import backup as bk

REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeEngine:
    """Host-side stand-in for DockerEngine: python tarfile instead of the helper container."""

    def __init__(self, running: bool = True, fail: str | None = None) -> None:
        self.running = running
        self.fail = fail
        self.calls: list[str] = []

    def lgtm_running(self) -> bool:
        self.calls.append("inspect")
        return self.running

    def stop_lgtm(self) -> None:
        self.calls.append("stop")
        if self.fail == "stop":
            raise bk.BackupError(
                "could not stop the LGTM container; nothing was copied"
            )
        self.running = False

    def start_lgtm(self) -> None:
        self.calls.append("start")
        self.running = True

    def pack(self, state_dir: Path, dest: Path) -> None:
        self.calls.append("pack")
        with tarfile.open(dest, "w:gz") as tar:
            tar.add(state_dir / "lgtm_data", arcname="lgtm_data")

    def unpack(self, state_dir: Path, archive: Path, stage: str) -> None:
        self.calls.append("unpack")
        (state_dir / stage).mkdir(mode=0o700)
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(state_dir / stage, filter="data")

    def remove_stage(self, state_dir: Path, stage: str) -> None:
        shutil.rmtree(state_dir / stage, ignore_errors=True)


def seed(state: Path) -> Path:
    data = state / "lgtm_data"
    (data / "prometheus").mkdir(parents=True)
    (data / "loki").mkdir()
    (data / "prometheus" / "chunk").write_bytes(b"\x00\x01metrics" * 100)
    (data / "loki" / "idx").write_text("logs", encoding="utf-8")
    return data


def test_backup_stops_copies_restarts_and_round_trips(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    docker = FakeEngine()
    out = bk.backup(state, docker, now=1_000_000_000)
    assert out["stopped_lgtm"] is True and docker.running is True
    verbs = docker.calls
    assert verbs == [
        "inspect",
        "stop",
        "pack",
        "start",
    ]  # cold copy: stopped before the tar, started after
    archive = state / "backups" / str(out["archive"])
    assert bk.verify_archive(archive) == out["sha256"]

    (state / "lgtm_data" / "loki" / "idx").write_text("CORRUPT", encoding="utf-8")
    shutil.rmtree(state / "lgtm_data" / "prometheus")
    res = bk.restore(state, archive, docker, now=1_000_000_001)
    assert (state / "lgtm_data" / "loki" / "idx").read_text(encoding="utf-8") == "logs"
    assert (
        state / "lgtm_data" / "prometheus" / "chunk"
    ).read_bytes() == b"\x00\x01metrics" * 100
    kept = state / str(res["previous_kept_as"])
    assert (kept / "loki" / "idx").read_text(encoding="utf-8") == "CORRUPT"


def test_backup_restarts_lgtm_when_the_copy_fails(tmp_path: Path) -> None:
    state = tmp_path / "state"  # no lgtm_data: the archive step raises after the stop
    state.mkdir()
    docker = FakeEngine()
    with pytest.raises(bk.BackupError):
        bk.backup(state, docker)
    assert docker.running is True


def test_backup_never_copies_when_the_stop_fails(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    with pytest.raises(bk.BackupError, match="nothing was copied"):
        bk.backup(state, FakeEngine(fail="stop"))
    assert [p.name for p in (state / "backups").iterdir() if p.name != ".lock"] == []


def test_tampered_archive_is_refused_before_the_container_is_touched(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    seed(state)
    out = bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    archive = state / "backups" / str(out["archive"])
    archive.write_bytes(archive.read_bytes() + b"x")
    docker = FakeEngine()
    with pytest.raises(bk.BackupError, match="digest"):
        bk.restore(state, archive, docker)
    assert docker.calls == []


def test_archive_member_outside_lgtm_data_is_refused(tmp_path: Path) -> None:
    archive = tmp_path / "lgtm_data-20261201T000000Z.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("../escape")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    digest = bk._sha256(archive)
    archive.with_name(archive.name + ".sha256").write_text(
        f"{digest}  x\n", encoding="utf-8"
    )
    with pytest.raises(bk.BackupError, match="outside"):
        bk.verify_archive(archive)


def test_in_tree_symlink_round_trips(tmp_path: Path) -> None:
    state = tmp_path / "state"
    data = seed(state)
    (data / "latest").symlink_to("loki/idx")
    out = bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    assert bk.verify_archive(state / "backups" / str(out["archive"]))


def test_symlink_out_of_tree_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state"
    data = seed(state)
    (data / "link").symlink_to("/etc/passwd")
    with pytest.raises(bk.BackupError, match="link"):
        bk.backup(state, FakeEngine(running=False))


def test_failed_swap_keeps_the_live_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    seed(state)
    out = bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    archive = state / "backups" / str(out["archive"])
    real_rename = os.rename
    calls: list[int] = []

    def flaky(src: str | Path, dst: str | Path) -> None:
        calls.append(1)
        if len(calls) == 2:  # the second rename puts the extracted tree in place
            raise KeyboardInterrupt
        real_rename(src, dst)

    monkeypatch.setattr(bk.os, "rename", flaky)
    docker = FakeEngine()
    with pytest.raises(KeyboardInterrupt):
        bk.restore(state, archive, docker, now=1_000_000_001)
    assert (state / "lgtm_data" / "loki" / "idx").read_text(encoding="utf-8") == "logs"
    assert docker.running is True  # LGTM is started again after the interrupted swap


def test_unreadable_archive_body_leaves_the_live_directory(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    out = bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    archive = state / "backups" / str(out["archive"])
    archive.write_bytes(b"not a tarball")
    archive.with_name(archive.name + ".sha256").write_text(
        f"{bk._sha256(archive)}  x\n", encoding="utf-8"
    )
    with pytest.raises(tarfile.ReadError):
        bk.restore(state, archive, FakeEngine(running=False))
    assert (state / "lgtm_data" / "loki" / "idx").read_text(encoding="utf-8") == "logs"


def test_prune_keeps_the_newest(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    docker = FakeEngine(running=False)
    for stamp in (1_000_000_000, 1_000_000_100, 1_000_000_200, 1_000_000_300):
        bk.backup(state, docker, keep=2, now=stamp)
    names = sorted(p.name for p in (state / "backups").iterdir())
    archives = [n for n in names if n.endswith(".tar.gz")]
    assert len(archives) == 2 and len([n for n in names if n.endswith(".sha256")]) == 2
    assert archives == sorted(archives) and archives[-1].startswith("lgtm_data-2001")
    assert all(
        n >= "lgtm_data-20010909T014838Z" for n in archives
    )  # the two newest survive


def test_cli_reports_json_and_nonzero_on_error(tmp_path: Path) -> None:
    script = REPO_ROOT / "unix/home/.config/mise/lib/pc_hub/backup.py"
    res = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(script),
            "verify",
            str(tmp_path / "nope.tar.gz"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert json.loads(res.stdout)["ok"] is False


def test_backup_task_dry_run_and_argument_checks() -> None:
    task = REPO_ROOT / "tasks" / "hub" / "backup"
    env = {"PATH": "/usr/bin:/bin", "usage_host": "pc"}
    for var, value in (
        ("usage_archive", "lgtm_data-20261201T000000Z.tar.gz\n';touch /tmp/x;'"),
        ("usage_keep", "3\nfoo"),
        ("usage_host", "-oProxyCommand=x"),
    ):
        hostile = {
            **env,
            "usage_action": "restore",
            "usage_archive": "lgtm_data-20261201T000000Z.tar.gz",
            var: value,
        }
        out = subprocess.run(
            [str(task)], env=hostile, capture_output=True, text=True, check=False
        )
        assert out.returncode == 1 and "hub:backup" in out.stderr, var
    dry = subprocess.run(
        [str(task)],
        env={**env, "usage_action": "backup", "usage_dry_run": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0 and "DRY-RUN hub:backup" in dry.stdout
    assert "docker stop -t 120 pc-hub-lgtm" in dry.stdout
    bad = subprocess.run(
        [str(task)],
        env={**env, "usage_action": "restore", "usage_archive": "../../etc/passwd"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1 and "--archive" in bad.stderr


def make_archive(tmp_path: Path, members: list[tarfile.TarInfo]) -> Path:
    archive = tmp_path / "lgtm_data-20261201T000000Z.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for info in members:
            tar.addfile(info, io.BytesIO(b"x") if info.isfile() else None)
    archive.with_name(archive.name + ".sha256").write_text(
        f"{bk._sha256(archive)}  x\n", encoding="utf-8"
    )
    return archive


def member(name: str, kind: bytes, link: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    info.size = 1 if kind == tarfile.REGTYPE else 0
    return info


@pytest.mark.parametrize(
    ("members", "needle"),
    [
        ([member("/etc/passwd", tarfile.REGTYPE)], "outside"),
        ([member("lgtm_data/../lgtm_data/x", tarfile.REGTYPE)], "component"),
        ([member("lgtm_data/l", tarfile.SYMTYPE, "../x")], "link"),
        ([member("lgtm_data/l", tarfile.SYMTYPE, "/etc/passwd")], "link"),
        (
            [
                member("lgtm_data/s", tarfile.SYMTYPE, "."),
                member("lgtm_data/h", tarfile.LNKTYPE, "lgtm_data/s"),
            ],
            "link",
        ),
        ([member("lgtm_data/h", tarfile.LNKTYPE, "etc/passwd")], "link"),
        ([member("lgtm_data/dev", tarfile.CHRTYPE)], "special"),
        ([member("lgtm_data/fifo", tarfile.FIFOTYPE)], "special"),
    ],
)
def test_hostile_members_are_refused(
    tmp_path: Path, members: list[tarfile.TarInfo], needle: str
) -> None:
    with pytest.raises(bk.BackupError, match=needle):
        bk.verify_archive(make_archive(tmp_path, members))


def test_empty_sidecar_is_a_clean_error(tmp_path: Path) -> None:
    archive = make_archive(tmp_path, [member("lgtm_data/x", tarfile.REGTYPE)])
    archive.with_name(archive.name + ".sha256").write_text("", encoding="utf-8")
    with pytest.raises(bk.BackupError, match="empty"):
        bk.verify_archive(archive)


def test_failed_stop_still_tries_to_start_lgtm(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    docker = FakeEngine(fail="stop")
    with pytest.raises(bk.BackupError, match="nothing was copied"):
        bk.backup(state, docker)
    assert "start" in docker.calls


def test_failed_restart_is_reported_and_keeps_the_archive(tmp_path: Path) -> None:
    class NoRestart(FakeEngine):
        def start_lgtm(self) -> None:
            self.calls.append("start")
            raise bk.BackupError("the LGTM container did not restart")

    state = tmp_path / "state"
    seed(state)
    out = bk.backup(state, NoRestart(), now=1_000_000_000)
    assert "did not restart" in str(out["restart_error"])
    assert (state / "backups" / str(out["archive"])).is_file()


def test_restart_failure_is_kept_when_the_copy_also_fails(tmp_path: Path) -> None:
    class NoRestart(FakeEngine):
        def start_lgtm(self) -> None:
            self.calls.append("start")
            raise bk.BackupError("the LGTM container did not restart")

    state = tmp_path / "state"  # no lgtm_data: pack fails after the stop
    state.mkdir()
    with pytest.raises(bk.BackupError, match="also failed to restart") as caught:
        bk.backup(state, NoRestart())
    assert "did not restart" in str(caught.value)

    seed_state = tmp_path / "restore-state"
    seed(seed_state)
    good = bk.backup(seed_state, FakeEngine(), now=1_000_000_000)
    archive = seed_state / "backups" / str(good["archive"])

    class BrokenUnpack(NoRestart):
        def unpack(self, state_dir: Path, archive: Path, stage: str) -> None:
            raise bk.BackupError("unpack failed")

    with pytest.raises(bk.BackupError, match="also failed to restart"):
        bk.restore(seed_state, archive, BrokenUnpack())


def test_restart_failure_is_printed_when_the_copy_is_interrupted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Interrupted(FakeEngine):
        def start_lgtm(self) -> None:
            self.calls.append("start")
            raise bk.BackupError("the LGTM container did not restart")

        def pack(self, state_dir: Path, dest: Path) -> None:
            raise KeyboardInterrupt

    state = tmp_path / "state"
    seed(state)
    with pytest.raises(KeyboardInterrupt):
        bk.backup(state, Interrupted())
    assert "also failed to restart" in capsys.readouterr().err


def test_prune_never_removes_the_archive_just_written(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    for stamp in ("20300101T000000Z", "20300102T000000Z", "20200101T000000Z"):
        (backups / f"lgtm_data-{stamp}.tar.gz").write_bytes(b"x")
        (backups / f"lgtm_data-{stamp}.tar.gz.sha256").write_text("x")
    (backups / "lgtm_data-20250101T000000Z.tar.gz").write_bytes(b"orphan")  # no sidecar
    removed = bk.prune(backups, 1, protect="lgtm_data-20200101T000000Z.tar.gz")
    left = sorted(p.name for p in backups.iterdir())
    assert "lgtm_data-20200101T000000Z.tar.gz" in left
    assert removed == [
        "lgtm_data-20300101T000000Z.tar.gz",
        "lgtm_data-20300102T000000Z.tar.gz",
    ]
    assert "lgtm_data-20250101T000000Z.tar.gz" in left  # unpaired files are left alone


def test_second_concurrent_run_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    with bk._exclusive(state), pytest.raises(bk.BackupError, match="already running"):
        bk.backup(state, FakeEngine(running=False))


def test_same_second_name_is_not_overwritten(tmp_path: Path) -> None:
    state = tmp_path / "state"
    seed(state)
    bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    with pytest.raises(bk.BackupError, match="already exists"):
        bk.backup(state, FakeEngine(running=False), now=1_000_000_000)


def test_docker_engine_helper_is_hardened_and_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    def fake_run(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        seen.append(argv)
        if argv[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, b"sha256:img\n", b"")
        if argv[:3] == ["docker", "run", "--rm"]:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(bk.subprocess, "run", fake_run)
    with pytest.raises(bk.BackupError, match="helper failed"):
        bk.DockerEngine().pack(tmp_path, tmp_path / "out")
    run = next(a for a in seen if a[:3] == ["docker", "run", "--rm"])
    for flag in ("--read-only", "--network", "none", "--cap-drop", "ALL"):
        assert flag in run
    assert any(a[:3] == ["docker", "rm", "-f"] for a in seen)  # no orphaned helper


def _load_boot_fixture():
    import importlib.util

    fixture_dir = REPO_ROOT / "tests" / "fixtures" / "otel"
    sys.path.insert(0, str(fixture_dir))
    try:
        spec = importlib.util.spec_from_file_location(
            "lgtm_boot_under_test", fixture_dir / "lgtm_boot.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(fixture_dir))
    return module


def test_boot_fixture_leaves_container_names_to_compose(tmp_path: Path) -> None:
    boot = _load_boot_fixture()
    stack = boot.prepare_stack(tmp_path)
    assert "container_name:" in (boot.STACK / "compose.yaml").read_text()
    assert "container_name:" not in (stack / "compose.yaml").read_text()


def test_boot_fixture_teardown_removes_a_container_that_compose_down_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed `up` can finish creating a fixed-name container after `compose down` listed the project.

    The next `up` then fails on a name conflict instead of the guard's refusal (seen on the native amd64 runner).
    """
    boot = _load_boot_fixture()
    leftover = ["abc123", "def456"]
    removed: list[str] = []
    downs: list[tuple[str, ...]] = []

    def fake_compose(project, stack, env, *args):
        downs.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def fake_docker(*args, check=True):
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "\n".join(leftover), "")
        if args[0] == "rm":
            removed.extend(args[2:])
            leftover.clear()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(boot, "compose", fake_compose)
    monkeypatch.setattr(boot.replay, "docker", fake_docker)
    monkeypatch.setattr(boot.time, "sleep", lambda _s: None)

    boot.teardown("pchubtest", Path("/nonexistent"), {})

    assert removed == ["abc123", "def456"]
    assert downs == [("down", "-v", "--remove-orphans")] * 2


def test_boot_fixture_teardown_fails_closed_when_resource_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = _load_boot_fixture()
    monkeypatch.setattr(
        boot,
        "compose",
        lambda *args: subprocess.CompletedProcess(args, 0, "", ""),
    )

    def failed_listing(*args, check=True):
        if args[:2] == ("ps", "-aq"):
            return subprocess.CompletedProcess(args, 1, "", "daemon unavailable")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(boot.replay, "docker", failed_listing)
    with pytest.raises(RuntimeError, match=r"containers listing.*daemon unavailable"):
        boot.teardown("pchubtest", Path("/nonexistent"), {})


def test_boot_fixture_teardown_fails_when_container_removal_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = _load_boot_fixture()
    monkeypatch.setattr(
        boot,
        "compose",
        lambda *args: subprocess.CompletedProcess(args, 0, "", ""),
    )

    def failed_removal(*args, check=True):
        if args[:2] == ("ps", "-aq"):
            return subprocess.CompletedProcess(args, 0, "cid", "")
        if args[0] == "rm":
            return subprocess.CompletedProcess(args, 1, "", "removal denied")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(boot.replay, "docker", failed_removal)
    monkeypatch.setattr(boot.time, "sleep", lambda _s: None)
    with pytest.raises(RuntimeError, match=r"containers removal.*removal denied"):
        boot.teardown("pchubtest", Path("/nonexistent"), {})


def test_boot_fixture_project_scope_cleans_after_case_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = _load_boot_fixture()
    downs: list[tuple[str, ...]] = []
    projects_to_clean: list[str] = []

    def fake_compose(project, stack, env, *args):
        downs.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(boot, "compose", fake_compose)
    monkeypatch.setattr(
        boot.replay,
        "docker",
        lambda *args, check=True: subprocess.CompletedProcess(args, 0, "", ""),
    )

    with (
        pytest.raises(ValueError, match="case failed"),
        boot.project_scope(
            "pchubtest-case", Path("/nonexistent"), {}, projects_to_clean
        ),
    ):
        raise ValueError("case failed")

    assert projects_to_clean == []
    assert downs == [("down", "-v", "--remove-orphans")] * 2


def test_boot_fixture_teardown_removes_and_verifies_networks_and_volumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boot = _load_boot_fixture()
    resources = {"containers": ["cid"], "networks": ["net"], "volumes": ["vol"]}
    removed: list[tuple[str, ...]] = []
    downs: list[tuple[str, ...]] = []

    def fake_compose(project, stack, env, *args):
        downs.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def fake_docker(*args, check=True):
        if args[:2] == ("ps", "-aq"):
            kind = "containers"
        elif args[:2] == ("network", "ls"):
            kind = "networks"
        elif args[:2] == ("volume", "ls"):
            kind = "volumes"
        elif args[0] in {"rm", "network", "volume"}:
            removed.append(args)
            kind = {"rm": "containers", "network": "networks", "volume": "volumes"}[
                args[0]
            ]
            resources[kind].clear()
            return subprocess.CompletedProcess(args, 0, "", "")
        else:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "\n".join(resources[kind]), "")

    monkeypatch.setattr(boot, "compose", fake_compose)
    monkeypatch.setattr(boot.replay, "docker", fake_docker)
    monkeypatch.setattr(boot.time, "sleep", lambda _s: None)

    boot.teardown("pchubtest", Path("/nonexistent"), {})

    assert removed == [
        ("rm", "-f", "cid"),
        ("network", "rm", "net"),
        ("volume", "rm", "-f", "vol"),
    ]
    assert downs == [("down", "-v", "--remove-orphans")] * 2
    assert not any(resources.values())


def test_negative_boot_case_requires_proven_refusal_and_successful_listing() -> None:
    boot = _load_boot_fixture()
    completed_listing = subprocess.CompletedProcess([], 0, "", "")
    failed_listing = subprocess.CompletedProcess([], 1, "", "daemon unavailable")

    assert boot.missing_bind_refusal(
        "invalid mount config: bind source path does not exist: /tmp/secrets/otel_ingest_token"
    )
    assert not boot.missing_bind_refusal("unrelated network startup failure")
    assert not boot.negative_case_passed(1, True, failed_listing)
    assert not boot.negative_case_passed(1, False, completed_listing)
    assert boot.negative_case_passed(1, True, completed_listing)
    assert boot.EXPECTED_GUARD_REFUSALS["reused_secret_fails_closed"] == (
        "grafana_viewer_password reuses another secret's value"
    )


def _grafana_api_functions(script: str) -> str:
    """The `grafana_api*` shell functions of the lgtm wrapper, without the supervising code around them."""
    import re

    blocks = re.findall(r"^grafana_api\w*\(\) \{.*?^\}\n", script, flags=re.M | re.S)
    assert blocks, "grafana_api not found in the entrypoint"
    return "".join(blocks)


def run_grafana_api(
    script: str, tmp_path: Path, codes: list[str], method: str = "GET"
) -> tuple[str, int]:
    """Run grafana_api against a stub curl that answers `codes` in order (the last one repeats)."""
    stub = tmp_path / "bin"
    stub.mkdir()
    state = tmp_path / "calls"
    state.write_text("0")
    (stub / "curl").write_text(
        "#!/bin/bash\n"
        f'n=$(<"{state}"); n=$((n+1)); printf %s "$n" >"{state}"\n'
        f"codes=({' '.join(codes)})\n"
        "i=$((n-1)); ((i < ${#codes[@]})) || i=$((${#codes[@]}-1))\n"
        'printf %s "${codes[$i]}"\n'
    )
    (stub / "sleep").write_text("#!/bin/bash\nexit 0\n")
    for name in ("curl", "sleep"):
        (stub / name).chmod(0o755)
    program = (
        'admin_password="'
        + "not"
        + "-a-"
        + 'placeholder"\n'
        + _grafana_api_functions(script)
        + f'code=$(grafana_api {method} /api/health 2>/dev/null)\nprintf %s "${{code}}"\n'
    )
    run = subprocess.run(
        ["bash", "-c", program],
        env={"PATH": f"{stub}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    return run.stdout, int(state.read_text())


ENTRYPOINT = REPO_ROOT / "docker" / "pc-hub" / "lgtm" / "entrypoint.sh"


def test_grafana_api_retries_5xx_until_grafana_answers(tmp_path: Path) -> None:
    out, calls = run_grafana_api(
        ENTRYPOINT.read_text(), tmp_path, ["500", "000", "200"]
    )
    assert (out, calls) == ("200", 3)


def test_grafana_api_does_not_retry_a_4xx(tmp_path: Path) -> None:
    out, calls = run_grafana_api(ENTRYPOINT.read_text(), tmp_path, ["404", "200"])
    assert (out, calls) == ("404", 1)


def test_grafana_api_gives_up_on_a_persistent_5xx(tmp_path: Path) -> None:
    out, calls = run_grafana_api(ENTRYPOINT.read_text(), tmp_path, ["500"])
    assert (out, calls) == ("500", 6)


def test_restore_extracts_the_bytes_it_verified_not_a_swapped_archive(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    seed(state)
    out = bk.backup(state, FakeEngine(running=False), now=1_000_000_000)
    archive = state / "backups" / str(out["archive"])

    class Swapping(FakeEngine):
        def stop_lgtm(self) -> None:
            super().stop_lgtm()
            archive.write_bytes(b"swapped after the check")  # a racing writer

    docker = Swapping()
    bk.restore(state, archive, docker, now=1_000_000_001)
    assert (state / "lgtm_data" / "loki" / "idx").read_text(encoding="utf-8") == "logs"
    assert not list((state / "backups").glob(".restore-*"))  # the private copy is gone


def test_create_archive_never_writes_through_a_planted_part_path(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    seed(state)
    backups = state / "backups"
    backups.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    archive = backups / bk.archive_name(1_000_000_000)
    (backups / (archive.name + ".part")).symlink_to(victim)
    bk.create_archive(FakeEngine(), state, archive)
    assert victim.read_text(encoding="utf-8") == "keep"
    assert bk.verify_archive(archive)


def test_grafana_api_never_retries_a_post(tmp_path: Path) -> None:
    out, calls = run_grafana_api(
        ENTRYPOINT.read_text(), tmp_path, ["500", "200"], method="POST"
    )
    assert (out, calls) == ("500", 1)


def test_a_second_restore_in_the_same_second_keeps_both_previous_copies(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    seed(state)
    docker = FakeEngine(running=False)
    out = bk.backup(state, docker, now=1_000_000_000)
    archive = state / "backups" / str(out["archive"])
    first = bk.restore(state, archive, docker, now=1_000_000_001)
    second = bk.restore(state, archive, docker, now=1_000_000_001)
    assert first["previous_kept_as"] != second["previous_kept_as"]
    assert (state / str(second["previous_kept_as"])).is_dir()
    assert (state / "lgtm_data" / "loki" / "idx").read_text(encoding="utf-8") == "logs"
