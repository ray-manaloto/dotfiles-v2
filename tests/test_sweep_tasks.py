"""sweep:brief and sweep:status behaviour."""

from __future__ import annotations

import json

from tasks_py_loader import load_module

brief = load_module("sweep_brief")
status = load_module("sweep_status")
families = load_module("sweep_families")


def test_every_family_renders_a_brief(capsys):
    for name in families.FAMILY_ORDER:
        capsys.readouterr()
        assert brief.main([name, "--plan-id", "PLAN"]) == 0
        out = capsys.readouterr().out
        assert f"# Toolchain sweep stream brief: {name}" in out
        assert ".planning/PLAN/reports/" in out
        assert "## Decisions log first" in out
        assert "## Report schema" in out


def test_brief_is_deterministic(capsys):
    brief.main(["python", "--plan-id", "P"])
    first = capsys.readouterr().out
    brief.main(["python", "--plan-id", "P"])
    second = capsys.readouterr().out
    assert first == second


def test_brief_without_family_lists_families(capsys):
    assert brief.main([]) == 0
    out = capsys.readouterr().out
    assert "renovate" in out
    assert "apt" in out


def test_brief_unknown_family(capsys):
    assert brief.main(["nope"]) == 2
    assert "unknown family" in capsys.readouterr().err


def test_brief_json(capsys):
    assert brief.main(["python", "--json", "--plan-id", "P"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "dotfiles-v2/sweep-brief/1"
    assert payload["family"] == "python"
    assert payload["report_path"] == ".planning/P/reports/python.md"


def fake_mise(tmp_path, stdout):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "mise"
    script.write_text(f"#!/usr/bin/env bash\nprintf '%s' '{stdout}'\n")
    script.chmod(0o755)
    return bin_dir


def test_status_maps_mise_outdated_tools(tmp_path, capsys, monkeypatch):
    bin_dir = fake_mise(
        tmp_path,
        json.dumps(
            {
                "python": {},
                "ruff": {},
                "npm:@vercel/board": {},
                "tailscale": {},
            }
        ),
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert status.main(["--repo", str(repo), "--plan-id", "P", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert payload["source"] == "mise outdated --json (+ --bump)"
    assert rows["python"]["outdated"] == 2
    assert rows["jsts"]["outdated"] == 1
    assert rows["devops"]["outdated"] == 1
    assert rows["renovate"]["outdated"] == 0
    assert payload["shared_tools"]["swig"] == ["python", "cpp"]


def test_status_falls_back_to_report_pins(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    reports = tmp_path / "repo" / ".planning" / "P" / "reports"
    reports.mkdir(parents=True)
    (reports / "python.md").write_text(
        "# python sweep\n\n## Pins\n\n"
        "| Pin | Current | Upstream latest | Outdated |\n"
        "| --- | --- | --- | --- |\n"
        "| python | 3.14 | 3.15 | yes |\n"
        "| uv | 0.13 | 0.13 | no |\n"
    )
    assert (
        status.main(["--repo", str(tmp_path / "repo"), "--plan-id", "P", "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert payload["source"] == "mise not on PATH"
    assert rows["python"]["outdated"] == 1
    assert rows["python"]["source"] == "report"
    assert rows["jsts"]["outdated"] is None
    assert rows["jsts"]["source"] == "-"


def test_status_no_mise_disables_the_probe(tmp_path, capsys, monkeypatch):
    bin_dir = fake_mise(tmp_path, "{}")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert (
        status.main(["--repo", str(repo), "--plan-id", "P", "--no-mise", "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "disabled (--no-mise)"


def test_status_text_names_the_data_source(tmp_path, capsys, monkeypatch):
    bin_dir = fake_mise(tmp_path, "{}")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert status.main(["--repo", str(repo), "--plan-id", "P"]) == 0
    out = capsys.readouterr().out
    assert "data source: mise outdated --json" in out
    assert "covers this checkout's config only" in out
    assert "shared tool oci-cli: counted in python only" in out


def test_status_unknown_family(tmp_path, capsys):
    assert status.main(["--repo", str(tmp_path), "--families", "nope"]) == 2
    assert "unknown family nope" in capsys.readouterr().err


def test_family_table_covers_every_name():
    assert set(families.FAMILY_ORDER) == set(families.FAMILIES)
    assert families.family_for_tool("npm:@vercel/board") == "jsts"
    assert families.family_for_tool("apt:curl") == "apt"
    assert (
        families.family_for_tool(
            "packslip:github.com/ray-manaloto/toolchains/clang-p2996"
        )
        == "cpp"
    )
    assert families.family_for_tool("something-unknown") is None


def test_brief_template_rows_are_todo_placeholders(capsys):
    assert brief.main(["python", "--plan-id", "P"]) == 0
    out = capsys.readouterr().out
    assert "| TODO | TODO | TODO | TODO |" in out
    assert "| python | 3.15.2 | 3.15.2 | no |" not in out


def test_shared_tools_precedence():
    assert families.shared_tools() == {
        "modal": ["python", "devops"],
        "oci-cli": ["python", "devops"],
        "swig": ["python", "cpp"],
    }
    assert families.family_for_tool("oci-cli") == "python"
    assert families.family_for_tool("pypi:modal") == "python"
    assert families.family_for_tool("swig") == "python"


def test_status_escaped_pipe_row_counts(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    reports = tmp_path / "repo" / ".planning" / "P" / "reports"
    reports.mkdir(parents=True)
    (reports / "python.md").write_text(
        "# python sweep\n\n## Pins\n\n"
        "| Pin | Current | Upstream latest | Outdated |\n"
        "| --- | --- | --- | --- |\n"
        "| gcc \\| clang | 16 | 17 | yes |\n"
        "| uv | 0.13 | 0.13 | no |\n"
    )
    cells = status.sweep_check.cells("| gcc \\| clang | 16 | 17 | yes |")
    assert cells == ["gcc | clang", "16", "17", "yes"]
    repo = tmp_path / "repo"
    assert status.main(["--repo", str(repo), "--plan-id", "P", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert rows["python"]["outdated"] == 1
    assert rows["python"]["source"] == "report"


def test_status_unknown_freshness_is_not_zero(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    reports = tmp_path / "repo" / ".planning" / "P" / "reports"
    reports.mkdir(parents=True)
    (reports / "python.md").write_text(
        "# python sweep\n\n## Pins\n\n"
        "| Pin | Current | Upstream latest |\n"
        "| --- | --- | --- |\n"
        "| python | 3.15 | unknown |\n"
    )
    assert (
        status.main(["--repo", str(tmp_path / "repo"), "--plan-id", "P", "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert rows["python"]["outdated"] is None
    assert rows["python"]["source"] == "-"


def test_status_split_reports_combine(tmp_path, capsys):
    reports = tmp_path / "repo" / ".planning" / "P" / "reports"
    reports.mkdir(parents=True)
    template = (
        "# python sweep\n\n## Pins\n\n"
        "| Pin | Current | Upstream latest | Outdated |\n"
        "| --- | --- | --- | --- |\n"
        "| python | 3.14 | 3.15 | yes |\n"
    )
    (reports / "python-runtime.md").write_text(template)
    (reports / "python-packages.md").write_text(
        template.replace("3.14 | 3.15 | yes", "0.13 | 0.13 | no")
    )
    assert (
        status.main(
            [
                "--repo",
                str(tmp_path / "repo"),
                "--plan-id",
                "P",
                "--no-mise",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert rows["python"]["report"] is True
    assert rows["python"]["outdated"] == 1
    assert rows["python"]["source"] == "report"


def test_status_bump_probe_unions_tools(tmp_path, capsys, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "mise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--bump" ]; then printf \'%s\' \'{"ruff":{},"node":{}}\'; exit 0; fi\n'
        "done\n"
        "printf '%s' '{\"ruff\":{}}'\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert status.main(["--repo", str(repo), "--plan-id", "P", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    rows = {row["family"]: row for row in payload["families"]}
    assert payload["source"] == "mise outdated --json (+ --bump)"
    assert rows["python"]["outdated"] == 1
    assert rows["jsts"]["outdated"] == 1


def test_status_empty_mise_output_is_a_named_fallback(tmp_path, capsys, monkeypatch):
    bin_dir = fake_mise(tmp_path, "")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert status.main(["--repo", str(repo), "--plan-id", "P", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "mise outdated --json returned no output"
    rows = {row["family"]: row for row in payload["families"]}
    assert rows["python"]["outdated"] is None
