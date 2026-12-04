import json
import subprocess

import pytest
from tasks_py_loader import load_module

ci_metrics = load_module("ci_metrics")


def _freeze_api_cutoff(monkeypatch) -> None:
    class FixedDateTime(ci_metrics.dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 2, tzinfo=tz)

    monkeypatch.setattr(ci_metrics.dt, "datetime", FixedDateTime)


def test_run_bounds_subprocess_and_sanitizes_error_output(monkeypatch) -> None:
    def stalled(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(ci_metrics.subprocess, "run", stalled)

    with pytest.raises(RuntimeError, match="timed out after 2 seconds") as error:
        ci_metrics._run(["gh", "api", "repos/private/repo"], timeout=2)
    assert "private" not in str(error.value)


def test_run_does_not_copy_subprocess_stderr(monkeypatch) -> None:
    def failed(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, args[0], stderr="credential=private-token"
        )

    monkeypatch.setattr(ci_metrics.subprocess, "run", failed)

    with pytest.raises(RuntimeError, match=r"failed \(exit 1\)") as error:
        ci_metrics._run(["gh", "api", "repos/example/repo"])
    assert "private-token" not in str(error.value)


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/example-org/project.name.git", "example-org/project.name"),
        ("git://github.com/example-org/project.name.git", "example-org/project.name"),
        (
            "ssh://git@github.com/example-org/project.name.git",
            "example-org/project.name",
        ),
        ("git@github.com:example-org/project.name.git", "example-org/project.name"),
        ("github.com:example-org/project.name", "example-org/project.name"),
    ],
)
def test_repository_accepts_supported_github_remote_forms(
    monkeypatch, remote, expected
) -> None:
    monkeypatch.setattr(ci_metrics, "_run", lambda _command: remote)

    assert ci_metrics.repository() == expected


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com.evil.example/example/repository.git",
        "https://evilgithub.com/example/repository.git",
        "https://api.github.com/example/repository.git",
        "https://github.com/example/repository/extra.git",
        "http://github.com/example/repository.git",
        "https://github.com/example/repo?query=bad",
    ],
)
def test_repository_rejects_unsupported_hosts_and_urls_without_echoing_remote(
    monkeypatch, remote
) -> None:
    monkeypatch.setattr(ci_metrics, "_run", lambda _command: remote)

    with pytest.raises(RuntimeError, match="GitHub repository") as error:
        ci_metrics.repository()
    assert remote not in str(error.value)


def test_recent_runs_uses_fixed_cutoff_deduplicates_and_fills_limit(
    monkeypatch,
) -> None:
    calls = []
    batches = {
        1: [
            {"id": 1, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 2, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 3, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 4, "created_at": "2026-12-03T00:00:00Z"},
        ],
        2: [
            {"id": 3, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 5, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 6, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 7, "created_at": "2026-12-01T00:00:00Z"},
        ],
    }

    def fake_api(endpoint, **params):
        calls.append(params.copy())
        return {"workflow_runs": batches.get(int(params["page"]), [])}

    monkeypatch.setattr(ci_metrics, "api", fake_api)
    monkeypatch.setattr(
        ci_metrics.dt,
        "datetime",
        type(
            "FixedDateTime",
            (ci_metrics.dt.datetime,),
            {"now": classmethod(lambda cls, tz=None: cls(2026, 12, 2, tzinfo=tz))},
        ),
    )

    runs = ci_metrics.recent_runs("example/repository", 4)

    assert [run["id"] for run in runs] == [1, 2, 3, 5]
    assert [call["page"] for call in calls] == ["1", "2"]
    assert all(call["per_page"] == "4" for call in calls)
    assert all(call["created"] == "<=2026-12-02T00:00:00Z" for call in calls)


def test_paged_items_rejects_malformed_nested_entries(monkeypatch) -> None:
    monkeypatch.setattr(ci_metrics, "api", lambda *args, **kwargs: {"jobs": [[]]})

    with pytest.raises(RuntimeError, match="non-object jobs entry"):
        ci_metrics.paged_items("repos/example/repo/jobs", "jobs")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_api_rejects_non_finite_json_numbers(monkeypatch, constant) -> None:
    monkeypatch.setattr(ci_metrics, "_run", lambda _command: f'{{"value":{constant}}}')

    with pytest.raises(RuntimeError, match="invalid JSON"):
        ci_metrics.api("repos/example/repository/actions/runs")


def test_run_jobs_queries_only_sampled_attempts_and_preserves_unknown(
    monkeypatch,
) -> None:
    requests = []

    def fake_api(endpoint, **params):
        requests.append(endpoint)
        if "/attempts/1/" in endpoint:
            return {"jobs": [{"id": 11, "name": "first", "run_attempt": 1}]}
        return {"jobs": [{"id": 21, "name": "latest"}]}

    monkeypatch.setattr(ci_metrics, "api", fake_api)

    result = ci_metrics.run_jobs("example/repository", {"id": 4, "run_attempt": 2})

    assert requests == [
        "repos/example/repository/actions/runs/4/attempts/1/jobs",
        "repos/example/repository/actions/runs/4/attempts/2/jobs",
    ]
    assert [job["run_attempt"] for job in result["jobs"]] == [1, 2]


@pytest.mark.parametrize(
    "job",
    [
        {"id": 21, "name": None, "run_attempt": 2},
        {"id": 21, "name": "latest", "run_attempt": True},
        {"id": 21, "name": "latest", "run_attempt": "invalid"},
    ],
)
def test_run_jobs_validates_typed_fields_before_attempt_filtering(
    monkeypatch, job
) -> None:
    monkeypatch.setattr(ci_metrics, "api", lambda *args, **kwargs: {"jobs": [job]})

    with pytest.raises(RuntimeError, match=r"invalid job name|invalid run_attempt"):
        ci_metrics.run_jobs("example/repository", {"id": 4, "run_attempt": 1})


def test_run_jobs_rejects_attempt_contradicting_exact_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(
        ci_metrics,
        "api",
        lambda *args, **kwargs: {
            "jobs": [{"id": 21, "name": "contradiction", "run_attempt": 2}]
        },
    )

    with pytest.raises(RuntimeError, match="conflicts with requested attempt"):
        ci_metrics.run_jobs("example/repository", {"id": 4, "run_attempt": 1})


@pytest.mark.parametrize(
    ("job", "message"),
    [
        ({"id": 21, "name": None}, "invalid job name"),
        ({"id": 21, "name": "latest", "run_attempt": True}, "invalid run_attempt"),
    ],
)
def test_main_reports_invalid_job_fields_without_traceback(
    monkeypatch, tmp_path, capsys, job, message
) -> None:
    _freeze_api_cutoff(monkeypatch)

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="https://github.com/example/repository.git\n",
                stderr="",
            )
        endpoint = command[4]
        if "workflows/ci.yml/runs" in endpoint:
            response = {
                "workflow_runs": [
                    {
                        "id": 4,
                        "run_attempt": 1,
                        "created_at": "2026-12-01T00:00:00Z",
                    }
                ]
            }
        else:
            response = {"jobs": [job]}
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(response), stderr=""
        )

    monkeypatch.setattr(ci_metrics.subprocess, "run", fake_run)

    result = ci_metrics.main(["--output", str(tmp_path / "report.md")])
    captured = capsys.readouterr()

    assert result == 1
    assert message in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("exact_attempt", [True, False])
def test_main_handles_attempt_identity_edges_without_traceback(
    monkeypatch, tmp_path, capsys, exact_attempt
) -> None:
    _freeze_api_cutoff(monkeypatch)

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="https://github.com/example/repository.git\n",
                stderr="",
            )
        endpoint = command[4]
        if "workflows/ci.yml/runs" in endpoint:
            run = {
                "id": 4,
                "created_at": "2026-12-01T00:00:00Z",
            }
            if exact_attempt:
                run["run_attempt"] = 1
            response = {"workflow_runs": [run]}
        elif exact_attempt:
            response = {"jobs": [{"id": 21, "name": "contradiction", "run_attempt": 2}]}
        else:
            response = {
                "jobs": [
                    {"id": 21, "name": "identified", "run_attempt": 2},
                    {"id": 22, "name": "sibling without identity"},
                ]
            }
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(response), stderr=""
        )

    monkeypatch.setattr(ci_metrics.subprocess, "run", fake_run)
    output = tmp_path / "report.json"

    result = ci_metrics.main(["--json", "--output", str(output)])
    captured = capsys.readouterr()

    if exact_attempt:
        assert result == 1
        assert "conflicts with requested attempt" in captured.err
        assert "Traceback" not in captured.err
        assert not output.exists()
    else:
        assert result == 0
        assert (
            json.loads(output.read_text(encoding="utf-8"))["jobs"][-2:][0]["attempt"]
            == 2
        )
        assert (
            json.loads(output.read_text(encoding="utf-8"))["jobs"][-1]["attempt"]
            is None
        )


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ("[]", "non-object JSON response"),
        (json.dumps({"workflow_runs": [[]]}), "non-object workflow_runs entry"),
        (
            json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": 1,
                            "created_at": "2026-12-01T00:00:00Z",
                            "pull_requests": [None],
                        }
                    ]
                }
            ),
            "invalid pull_requests",
        ),
    ],
)
def test_main_reports_invalid_api_shapes_without_traceback(
    monkeypatch, tmp_path, capsys, response, message
) -> None:
    _freeze_api_cutoff(monkeypatch)

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="https://github.com/example/repository.git\n",
                stderr="",
            )
        return subprocess.CompletedProcess(command, 0, stdout=response, stderr="")

    monkeypatch.setattr(ci_metrics.subprocess, "run", fake_run)

    result = ci_metrics.main(["--output", str(tmp_path / "report.md")])
    captured = capsys.readouterr()

    assert result == 1
    assert message in captured.err
    assert "Traceback" not in captured.err
