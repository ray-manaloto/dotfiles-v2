"""Routing and refusal logic for `compute:offload`, driven by a fake runner (no network)."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "tasks/py/compute_offload.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("compute_offload", MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compute = _load_module()


class FakeRunner:
    """Records calls and answers from a handler: handler(argv, input_text) -> (code, out, err)."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, argv, *, input_text=None, timeout=None):
        argv = list(argv)
        self.calls.append({"argv": argv, "input": input_text, "timeout": timeout})
        code, stdout, stderr = self.handler(argv, input_text)
        return types.SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


def _which_all(_name):
    return "/fake/bin/tool"


def _which_none(_name):
    return None


def _pc_reachable(argv, _input):
    if argv[:1] == ["ssh"] and argv[-1:] == ["true"]:
        return 0, "", ""
    return 0, "ran\n", ""


# ---------------------------------------------------------------- probes / ladder


def test_pc_probe_success_selects_pc_first(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert [row["target"] for row in rows] == ["pc", "gha", "colab", "kaggle"]
    assert rows[0]["available"] is True
    chosen = compute.choose_target(rows)
    assert chosen is not None and chosen["target"] == "pc"


def test_pc_probe_timeout_degrades_and_ladder_moves_on(tmp_path):
    def handler(argv, _input):
        if argv[:1] == ["ssh"]:
            raise TimeoutError("slow")
        return 0, "", ""

    runner = FakeRunner(handler)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[0]["available"] is False
    assert "TimeoutError" in rows[0]["reason"]


def test_gha_unconfigured_and_unallowlisted(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    gha = rows[1]
    assert gha["available"] is False
    assert "not configured" in gha["reason"]

    rows = compute.evaluate_targets(
        runner,
        env={"COMPUTE_OFFLOAD_GHA_WORKFLOW": "evil.yml"},
        home=tmp_path,
        which=_which_all,
    )
    assert rows[1]["available"] is False
    assert "not in gh-dispatch-allowlist.json" in rows[1]["reason"]


def test_gha_allowlisted_is_fixed_input_only(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(
        runner,
        env={"COMPUTE_OFFLOAD_GHA_WORKFLOW": "ci.yml"},
        home=tmp_path,
        which=_which_all,
    )
    assert rows[1]["available"] is False
    assert "fixed inputs" in rows[1]["reason"]


def test_colab_probe_needs_adc_file(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[2]["available"] is False
    assert "no local ADC" in rows[2]["reason"]

    adc = tmp_path / ".config/gcloud/application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text("{}", encoding="utf-8")
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[2]["available"] is True


def test_kaggle_probe_needs_credentials(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[3]["available"] is False
    assert "not logged in" in rows[3]["reason"]

    rows = compute.evaluate_targets(
        runner, env={"KAGGLE_API_TOKEN": "fake-token"}, home=tmp_path, which=_which_all
    )
    assert rows[3]["available"] is False
    assert "KAGGLE_USERNAME unset" in rows[3]["reason"]

    rows = compute.evaluate_targets(
        runner,
        env={"KAGGLE_API_TOKEN": "fake-token", "KAGGLE_USERNAME": "someuser"},
        home=tmp_path,
        which=_which_all,
    )
    assert rows[3]["available"] is True


def test_missing_clis_degrade_without_network(tmp_path):
    runner = FakeRunner(_pc_reachable)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_none)
    assert all(row["available"] is False for row in rows)
    assert compute.choose_target(rows) is None
    assert runner.calls == []


# ---------------------------------------------------------------- payload scan


def test_scan_refuses_secret_categories_without_echoing_text():
    cases = {
        "private-key": "-----BEGIN RSA PRIVATE " + "KEY-----\nabc",
        "github-token": "ghp_" + "A" * 20,
        "api-key": "sk-" + "a" * 20,
        "aws-access-key": "AKIA" + "B" * 16,
        "bearer-token": "Authorization: Bearer " + "c" * 20,
        "secret-assignment": "API_KEY=" + "d" * 16,
        "private-home-path": "cat /Users/someone/secret.txt",
        "env-dump": "print" + "env",
        "credential-reference": "curl -H 'Authorization: Bearer $" + "MY_TOKEN'",
        "base64-decode": "echo abc | base64 " + "-d",
    }
    assert "private-home-path" in compute.scan_payload(
        "cat /home/some" + "one/secret.txt"
    )
    for category, payload in cases.items():
        found = compute.scan_payload(payload)
        assert category in found, (category, found)


def test_scan_allows_benign_payload():
    assert compute.scan_payload("python3 -m pytest tests/test_x.py -q && nproc") == []
    assert compute.scan_payload("echo token_count=3") == []
    assert compute.scan_payload("env FOO=bar python3 x.py") == []
    assert compute.scan_payload("echo $HOME") == []


def test_main_refuses_secret_payload_before_any_probe(tmp_path, capsys):
    runner = FakeRunner(_pc_reachable)
    code = compute.main(
        [
            "run",
            "--kind",
            "test" + "s",
            "--payload-cmd",
            "echo sk-" + "a" * 20,
            "--yes",
        ],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 2
    assert runner.calls == []
    err = capsys.readouterr().err
    assert "api-key" in err
    assert "sk-" + "a" * 20 not in err


# ---------------------------------------------------------------- execution


def test_pc_execution_runs_payload_over_ssh_and_writes_output(tmp_path, capsys):
    def handler(argv, input_text):
        if argv[:1] == ["ssh"] and argv[-1:] == ["true"]:
            return 0, "", ""
        assert input_text == "nproc\n"
        return 0, "24\n", ""

    runner = FakeRunner(handler)
    out = tmp_path / "job.log"
    code = compute.main(
        [
            "run",
            "--kind",
            "batch",
            "--payload-cmd",
            "nproc",
            "--out",
            str(out),
            "--yes",
        ],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert "target: pc" in text
    assert "\n24\n" in text
    printed = capsys.readouterr().out
    assert f"output: {out}" in printed


def test_dry_run_evaluates_but_never_executes(tmp_path, capsys):
    runner = FakeRunner(_pc_reachable)
    code = compute.main(
        ["run", "--kind", "tests", "--payload-cmd", "nproc"],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 0
    # Only the `true` probe reached the runner; no `bash -s` job ran.
    assert all(call["argv"][-1:] == ["true"] for call in runner.calls)
    assert "dry-run" in capsys.readouterr().out


def test_payload_file_python_runs_as_python_on_pc(tmp_path):
    script = tmp_path / "job.py"
    script.write_text("print(sum(range(11)))\n", encoding="utf-8")
    seen = {}

    def handler(argv, input_text):
        if argv[:1] == ["ssh"] and argv[-1:] == ["true"]:
            return 0, "", ""
        seen["argv"] = argv
        seen["input"] = input_text
        return 0, "55\n", ""

    runner = FakeRunner(handler)
    code = compute.main(
        [
            "run",
            "--kind",
            "batch",
            "--payload-file",
            str(script),
            "--out",
            str(tmp_path / "o.log"),
            "--yes",
        ],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 0
    assert seen["argv"][-2:] == ["python3", "-"]
    assert "bash" not in seen["argv"]
    assert seen["input"] == "print(sum(range(11)))\n"
    assert "55" in (tmp_path / "o.log").read_text(encoding="utf-8")


def test_shell_payload_runs_as_bash_on_pc(tmp_path):
    seen = {}

    def handler(argv, input_text):
        if argv[:1] == ["ssh"] and argv[-1:] == ["true"]:
            return 0, "", ""
        seen["argv"] = argv
        seen["input"] = input_text
        return 0, "24\n", ""

    runner = FakeRunner(handler)
    code = compute.main(
        [
            "run",
            "--kind",
            "batch",
            "--payload-cmd",
            "nproc",
            "--out",
            str(tmp_path / "o.log"),
            "--yes",
        ],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 0
    assert seen["argv"][-2:] == ["bash", "-s"]
    assert "--" in seen["argv"]


def test_later_rung_chosen_when_pc_unavailable(tmp_path, capsys):
    adc = tmp_path / ".config/gcloud/application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text("{}", encoding="utf-8")

    def handler(argv, _input):
        if argv[:1] == ["ssh"]:
            return 1, "", "Connection refused"
        if argv[:1] == ["colab"] and "usage" in argv:
            return 0, "Current balance: 12.50 compute units\n", ""
        return 0, "", ""

    runner = FakeRunner(handler)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[0]["available"] is False
    assert rows[2]["available"] is True
    assert "balance 12.50 CU" in rows[2]["reason"]
    chosen = compute.choose_target(rows)
    assert chosen is not None and chosen["target"] == "colab"

    code = compute.main(
        ["run", "--kind", "tests", "--payload-cmd", "nproc"],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_all,
    )
    assert code == 0
    assert "target: colab" in capsys.readouterr().out


def test_colab_probe_failure_reason_names_output_not_cause(tmp_path):
    adc = tmp_path / ".config/gcloud/application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text("{}", encoding="utf-8")

    def handler(argv, _input):
        if argv[:1] == ["colab"]:
            return 1, "", "network unreachable"
        return 0, "", ""

    runner = FakeRunner(handler)
    rows = compute.evaluate_targets(runner, env={}, home=tmp_path, which=_which_all)
    assert rows[2]["available"] is False
    assert "network unreachable" in rows[2]["reason"]
    assert "not accepted" not in rows[2]["reason"]


def test_no_available_target_exits_2(tmp_path, capsys):
    runner = FakeRunner(_pc_reachable)
    code = compute.main(
        ["run", "--kind", "tests", "--payload-cmd", "nproc", "--yes"],
        runner=runner,
        env={},
        home=tmp_path,
        which=_which_none,
    )
    assert code == 2
    assert "no available target" in capsys.readouterr().err


def test_both_payloads_and_bad_timeout_refused(tmp_path):
    runner = FakeRunner(_pc_reachable)
    assert (
        compute.main(
            [
                "run",
                "--kind",
                "tests",
                "--payload-cmd",
                "nproc",
                "--payload-file",
                "x.py",
            ],
            runner=runner,
            env={},
            home=tmp_path,
            which=_which_all,
        )
        == 2
    )
    assert (
        compute.main(
            [
                "run",
                "--kind",
                "tests",
                "--payload-cmd",
                "nproc",
                "--timeout-seconds",
                "99999",
            ],
            runner=runner,
            env={},
            home=tmp_path,
            which=_which_all,
        )
        == 2
    )
    assert runner.calls == []


def test_doctor_always_exits_zero_with_rows(tmp_path, capsys):
    runner = FakeRunner(_pc_reachable)
    code = compute.main(
        ["doctor"], runner=runner, env={}, home=tmp_path, which=_which_all
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "[OK] pc:" in out
    assert "[--] colab:" in out


def test_doctor_canary_reads_recorded_rows_and_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "offload-access.json").write_text(
        '[{"target": "pc", "available": false, "reason": "ssh probe failed"}]',
        encoding="utf-8",
    )
    code = compute.main(
        ["doctor"], env={"DOTFILES_DOCTOR_CANARY": "1"}, home=tmp_path, which=_which_all
    )
    assert code == 1
    assert "[--] pc: ssh probe failed" in capsys.readouterr().out


def test_doctor_degrades_to_u_row_on_probe_error(tmp_path, capsys, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(compute, "evaluate_targets", boom)
    code = compute.main(["doctor"], env={}, home=tmp_path, which=_which_all)
    assert code == 0
    assert "[U]" in capsys.readouterr().out


# ---------------------------------------------------------------- colab / kaggle fakes


def test_colab_execution_stops_session(tmp_path, monkeypatch):
    monkeypatch.setattr(compute.time, "sleep", lambda _s: None)
    calls = []

    def handler(argv, _input):
        calls.append(argv)
        if "run" in argv:
            # The fake colab CLI creates the sessions file next to --config.
            config = Path(argv[argv.index("--config") + 1])
            config.write_text("{}", encoding="utf-8")
            return 0, "hello\n__compute_exit__=0\n", ""
        if "stop" in argv:
            return 0, "[colab] Session terminated.\n", ""
        return 0, "", ""

    runner = FakeRunner(handler)
    code, output = compute.execute_colab("echo hello", False, runner, 60.0)
    assert code == 0
    assert "hello" in output
    assert any("stop" in call for call in calls)


def test_colab_stop_failure_preserves_session_dir():
    def handler(argv, _input):
        if "run" in argv:
            config = Path(argv[argv.index("--config") + 1])
            config.write_text("{}", encoding="utf-8")
            return 0, "__compute_exit__=0\n", ""
        if "stop" in argv:
            return 1, "", "unassign failed"
        return 0, "", ""

    runner = FakeRunner(handler)
    with pytest.raises(compute.Refused) as excinfo:
        compute.execute_colab("echo hi", False, runner, 60.0)
    match = re.search(r"preserved at (\S+)", str(excinfo.value))
    assert match is not None
    preserved = Path(match.group(1))
    try:
        assert preserved.is_file()
    finally:
        shutil.rmtree(preserved.parent, ignore_errors=True)


def test_colab_sigterm_attempts_stop_and_cleans_up():
    seen = {}

    def handler(argv, _input):
        if "run" in argv:
            config = Path(argv[argv.index("--config") + 1])
            config.write_text("{}", encoding="utf-8")
            seen["root"] = config.parent
            os.kill(os.getpid(), signal.SIGTERM)
            return 0, "__compute_exit__=0\n", ""
        if "stop" in argv:
            seen["stopped"] = True
            return 0, "[colab] Session terminated.\n", ""
        return 0, "", ""

    runner = FakeRunner(handler)
    with pytest.raises(SystemExit):
        compute.execute_colab("echo hi", False, runner, 60.0)
    assert seen.get("stopped") is True
    assert not seen["root"].exists()


def _kaggle_handler(result_text, output_text, delete_code=0):
    calls = []

    def handler(argv, _input):
        calls.append(argv)
        if "push" in argv:
            return 0, "", ""
        if "status" in argv:
            return 0, 'someuser/slug has status "KernelWorkerStatus.COMPLETE"\n', ""
        if "output" in argv:
            directory = Path(argv[argv.index("-p") + 1])
            (directory / "result.json").write_text(result_text, encoding="utf-8")
            (directory / "output.txt").write_text(output_text, encoding="utf-8")
            return 0, "", ""
        if "delete" in argv:
            return delete_code, "", ""
        return 0, "", ""

    return handler, calls


def test_kaggle_execution_success_and_delete():
    handler, calls = _kaggle_handler('{"exit_code": 3}', "kag-out\n")
    runner = FakeRunner(handler)
    code, output = compute.execute_kaggle(
        "echo hi", False, runner, 60.0, {"KAGGLE_USERNAME": "someuser"}
    )
    assert code == 3
    assert output == "kag-out\n"
    assert any("delete" in call for call in calls)


def test_kaggle_delete_failure_still_returns_result(capsys):
    handler, _calls = _kaggle_handler('{"exit_code": 0}', "ok\n", delete_code=1)
    runner = FakeRunner(handler)
    code, output = compute.execute_kaggle(
        "echo hi", False, runner, 60.0, {"KAGGLE_USERNAME": "someuser"}
    )
    assert (code, output) == (0, "ok\n")
    assert "failed to delete remote kernel" in capsys.readouterr().err


def test_kaggle_malformed_result_is_refused_not_traceback():
    handler, _calls = _kaggle_handler("not json", "ok\n")
    runner = FakeRunner(handler)
    with pytest.raises(compute.Refused, match=r"unreadable result\.json"):
        compute.execute_kaggle(
            "echo hi", False, runner, 60.0, {"KAGGLE_USERNAME": "someuser"}
        )


def test_kaggle_requires_username():
    runner = FakeRunner(lambda argv, _input: (0, "", ""))
    with pytest.raises(compute.Refused):
        compute.execute_kaggle("echo hi", False, runner, 60.0, {})


def test_allowed_task_file_declares_yes_and_kind_choices():
    text = (ROOT / "tasks/compute/offload").read_text(encoding="utf-8")
    assert 'flag "--yes"' in text
    assert 'flag "--kind <kind>"' in text
    assert '"tests"' in text and '"build"' in text and '"batch"' in text
    # The python CLI must accept every flag the task forwards.
    impl = MODULE_PATH.read_text(encoding="utf-8")
    for flag in (
        "--payload-cmd",
        "--payload-file",
        "--out",
        "--timeout-seconds",
        "--yes",
    ):
        assert flag in impl
        assert flag in text
