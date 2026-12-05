"""Unit tests for the headless real-engine permission probe (logic only; the engine run is the evidence)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tasks/py/claude_permission_probe.py"
_spec = importlib.util.spec_from_file_location("claude_permission_probe", _PATH)
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
sys.modules["claude_permission_probe"] = probe
_spec.loader.exec_module(probe)

OVERLAY_ROOT = "1 0 0:1 / / rw - overlay overlay rw,lowerdir=/a"
BASE = "\n".join(
    [
        OVERLAY_ROOT,
        "2 1 0:2 / /proc rw - proc proc rw",
        "3 1 0:3 / /dev rw - tmpfs tmpfs rw",
        "4 1 8:1 /var/lib/docker/containers/abc/hosts /etc/hosts rw - ext4 /dev/vda1 rw",
        "5 1 8:1 /var/lib/docker/volumes/v/_data /home/dev/.cache rw - ext4 /dev/vda1 rw",
    ]
)


def event(*parts):
    return json.dumps({"message": {"content": list(parts)}})


def use(tool, name, command):
    return {"type": "tool_use", "id": tool, "name": name, "input": {"command": command}}


def result(tool, text, error=False):
    return {
        "type": "tool_result",
        "tool_use_id": tool,
        "content": text,
        "is_error": error,
    }


def test_results_count_only_bash_calls_with_real_execution_evidence() -> None:
    stream = "\n".join(
        [
            event(use("a", "Bash", "git push"), use("b", "Read", "mise run pr:ship x")),
            event(result("a", "git push needs approval", True), result("b", "ok")),
            json.dumps(
                {
                    "type": "result",
                    "permission_denials": [
                        {"tool_name": "Bash", "tool_use_id": "a"},
                        {"tool_name": "Read", "tool_use_id": "b"},
                    ],
                }
            ),
        ]
    )
    assert probe._results(stream) == [("git push", True)]
    final = json.dumps({"type": "result", "permission_denials": []})
    # F4: an error result without the stub marker is unproven (None), whatever its text says; only a clean result
    # or an error that carries STUB-RAN (an allowed stub that then hit EACCES) proves the command started.
    mixed = "\n".join(
        [
            event(
                use("c", "Bash", "cat /root/x"),
                use("d", "Bash", "ls"),
                use("e", "Bash", "mise run pr:ship /root/x"),
                use("f", "Bash", "echo hi"),
            ),
            event(
                result("c", "cat: /root/x: Permission denied", True),
                result("d", "needs approval was blocked permission", True),
                result(
                    "e",
                    [
                        {
                            "type": "text",
                            "text": "STUB-RAN\nmise: /root/x: Permission denied",
                        }
                    ],
                    True,
                ),
                result("f", "hi"),
            ),
            final,
        ]
    )
    assert probe._results(mixed) == [
        ("cat /root/x", None),
        ("ls", None),
        ("mise run pr:ship /root/x", False),
        ("echo hi", False),
    ]
    rows = [{"command": "a"}, {"command": "b"}]
    assert probe.call_errors("p", rows, [("a", False), ("b", True)]) == []
    assert probe.call_errors("p", rows, [("a", False), ("a", False), ("b", True)])
    assert probe.call_errors("p", rows, [("a", False)])
    assert probe.call_errors("p", rows, [("a", False), ("b ", True)])
    assert probe.call_errors("p", rows, [("a", False), ("b", True), ("c", False)])
    assert probe.call_errors("p", rows, [("a", False), ("b", None)])
    with pytest.raises(probe.ProbeError, match="no result event"):
        probe._results("\n".join(mixed.splitlines()[:2]))


def test_launch_restricts_the_model_to_the_bash_tool(monkeypatch, tmp_path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        raise OSError("stop")

    monkeypatch.setattr(probe.subprocess, "run", fake_run)
    with pytest.raises(OSError):
        probe._launch(
            "claude", tmp_path / "s.json", "default", "haiku", "1. x", tmp_path, {}
        )
    cmd = seen[0]
    assert cmd[cmd.index("--tools") + 1] == "Bash"
    assert "--strict-mcp-config" in cmd
    assert "--allowedTools" not in cmd


def test_containment_accepts_an_isolated_container_mount_table() -> None:
    assert probe.containment_problem(BASE, "/home/dev") is None


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ("6 1 0:50 / /workspace rw - virtiofs share rw", "host share"),
        ("6 1 0:50 / /workspace rw - fuse.grpcfuse grpcfuse rw", "host share"),
        ("6 1 0:50 / /mnt rw - 9p host rw", "host share"),
        (
            "6 1 8:1 /Users/me/dev /work rw - ext4 /dev/vda1 rw",
            "binds the host directory",
        ),
        ("6 1 8:1 /home/me /work rw - ext4 /dev/sda2 rw", "binds the host directory"),
        (
            "6 1 0:20 /docker.sock /var/run/docker.sock rw - tmpfs tmpfs rw",
            "exposes the host",
        ),
        (
            "6 1 0:20 / /run/host-services/ssh-auth.sock rw - tmpfs tmpfs rw",
            "exposes the host",
        ),
        (
            "6 1 8:1 /var/lib/docker/volumes/v/_data /home/dev rw - ext4 /dev/vda1 rw",
            "account-home",
        ),
        ("6 1 0:20 / /Users/me rw - tmpfs tmpfs rw", "account-home"),
    ],
)
def test_containment_refuses_host_exposure(extra: str, why: str) -> None:
    problem = probe.containment_problem(BASE + "\n" + extra, "/home/dev")
    assert problem and why in problem


def test_containment_needs_an_overlay_root() -> None:
    table = "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n2 1 0:2 / /proc rw - proc proc rw"
    assert "not an overlay" in str(probe.containment_problem(table, "/home/dev"))


def test_every_pass_requires_proven_containment_never_the_environment(
    monkeypatch, capsys
) -> None:
    passes: list[str] = []

    def fake_run(settings, rows, mode, work, model):
        passes.append("deny" if "Bash" in settings["permissions"]["allow"] else mode)
        return []

    monkeypatch.setattr(probe, "_run", fake_run)
    # The documented spoofs: container=docker, a marker file and a probe variable do not make a host contained.
    monkeypatch.setenv("container", "docker")
    monkeypatch.setenv("DOTFILES_PROBE_CONTAINED", "1")
    monkeypatch.setattr(probe.Path, "exists", lambda self: True)
    monkeypatch.setattr(
        probe.Path,
        "read_text",
        lambda self, **kw: "1 0 8:1 / / rw - apfs /dev/disk1 rw",
    )
    assert probe._contained() is False
    for which in ("deny", "allow", "auto", "both"):
        assert probe.main(["--pass", which]) == 2
        assert "refuses to run outside a container" in capsys.readouterr().err
    assert passes == []
    monkeypatch.setattr(probe.Path, "read_text", lambda self, **kw: BASE)
    monkeypatch.setattr(
        probe.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": "/home/dev"})()
    )
    assert probe._contained() is True


def test_a_project_container_with_a_host_workspace_is_not_isolated() -> None:
    # The shape of the dotfiles-v2 project container on Docker Desktop: a host home share and a secrets share.
    table = "\n".join(
        [
            OVERLAY_ROOT,
            "197 189 254:1 /docker/volumes/b/_data /build rw - ext4 /dev/vda1 rw",
            "198 189 0:47 /me/dev/containers/x /workspace rw - fakeowner /run/host_mark/Users rw,fakeowner",
            "203 189 0:47 /me/.local/state/agent-secrets/x /run/agent-secrets ro - fakeowner /run/host_mark/Users rw",
        ]
    )
    assert "host share" in str(probe.containment_problem(table, "/home/dev"))
    isolated = "\n".join(table.splitlines()[:2])
    assert probe.containment_problem(isolated, "/home/dev") is None
