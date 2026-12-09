"""graphify tasks: index/verify/blast behavior with a stubbed graphify CLI.

The tasks invoke graphify through `mise x pypi:graphifyy -- graphify ...`;
tests put a fake `mise` first on PATH that delegates to a fake graphify
python script, so no network, model, or real index is involved. HOME is a
tmp dir; repos are tmp git repos.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "tasks/graphify/index"
VERIFY = ROOT / "tasks/graphify/verify"
BLAST = ROOT / "tasks/graphify/blast"

FAKE_GRAPHIFY = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

SCENARIO = os.environ.get("FAKE_GRAPHIFY_SCENARIO", "basic")
args = sys.argv[1:]
KNOWN = {"helper", "main_entry", "orphan"}
NODES = [
    {"id": "helper", "label": "helper()", "source_file": "src/app.py"},
    {"id": "main_entry", "label": "main_entry()", "source_file": "src/app.py"},
    {"id": "orphan", "label": "orphan()", "source_file": "src/app.py"},
]
EDGES = [
    {"source": "main_entry", "target": "helper"},
    {"source": "main_entry", "target": "orphan"},
]


def flag_value(name):
    if name in args:
        i = args.index(name)
        return args[i + 1] if i + 1 < len(args) else None
    return None


def clean_name(name):
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    return name[:-2] if name.endswith("()") else name


def graph_dir(root):
    go = os.environ.get("GRAPHIFY_OUT", "").strip()
    if go in ("", ".", ".."):
        return Path(root) / "graphify-out"
    p = Path(go)
    return p if p.is_absolute() else Path(root) / p


def write_graph(root):
    gd = graph_dir(root)
    gd.mkdir(parents=True, exist_ok=True)
    target = gd / "graph.json"
    target.write_text(json.dumps({"nodes": NODES, "edges": EDGES}))
    return target


def is_global(graph):
    return bool(graph) and "global-graph" in graph


def known(name):
    name = clean_name(name)
    if SCENARIO == "cpp" and "operator" in name:
        return True
    return name in KNOWN


def do_def():
    name = sys.argv[2]
    graph = flag_value("--graph")
    if is_global(graph):
        if SCENARIO == "corrupt-global":
            sys.stderr.write("error: corrupt graph file\n")
            return 1
        if SCENARIO == "ambiguous-global":
            sys.stdout.write("ambiguous: multiple nodes match\n")
            return 3
        if SCENARIO == "miss-global":
            sys.stdout.write("not found: no symbol matching '%s'\n" % name)
            return 4
    if SCENARIO == "ghost" and clean_name(name) == "ghost":
        sys.stdout.write("not found: no symbol matching 'ghost'\n")
        return 4
    if known(name):
        sys.stdout.write("src/app.py:1  def %s\n" % clean_name(name))
        return 0
    sys.stdout.write("not found: no symbol matching '%s'\n" % name)
    return 4


def main():
    if not args:
        return 2
    cmd = args[0]
    if cmd in ("extract", "update"):
        positional = [a for a in args[1:] if not a.startswith("-") and a not in ("--out",)]
        if "--out" in args:
            root = args[args.index("--out") + 1]
        else:
            root = positional[0]
        target = write_graph(root)
        sys.stdout.write("wrote %s - 3 nodes, 2 edges\n" % target)
        return 0
    if cmd == "outline":
        target = args[1]
        if SCENARIO == "outline-fail":
            sys.stdout.write("not found: no file matching\n")
            return 4
        if SCENARIO == "cpp" and target.endswith("ops.cpp"):
            sys.stdout.write("src/ops.cpp:1  operator bool()\n")
            return 0
        if target.endswith("app.py"):
            if SCENARIO == "unlocated":
                lines = ["src/app.py:1  helper()", "src/app.py  orphan()"]
                sys.stdout.write("\n".join(lines) + "\n")
                return 0
            lines = ["src/app.py:1  helper()", "src/app.py:4  main_entry()", "src/app.py:8  orphan()"]
            if SCENARIO == "ghost":
                lines.append("src/app.py:12  ghost()")
            sys.stdout.write("\n".join(lines) + "\n")
            return 0
        sys.stdout.write("not found: no file matching\n")
        return 4
    if cmd == "def":
        return do_def()
    if cmd == "callers":
        name = clean_name(args[1])
        if name == "helper":
            sys.stdout.write("src/app.py:5  main_entry()\n")
            return 0
        if name == "orphan":
            sys.stdout.write("src/app.py:9  main_entry()\n")
            return 0
        if known(args[1]):
            return 0
        sys.stdout.write("not found: no symbol matching '%s'\n" % args[1])
        return 4
    if cmd == "tests":
        name = clean_name(args[1])
        if name == "helper":
            sys.stdout.write("tests/test_app.py:3  test_helper()\n")
            return 0
        if known(args[1]):
            sys.stdout.write("no tests found exercising %s()\n" % name)
            return 0
        sys.stdout.write("not found: no symbol matching '%s'\n" % args[1])
        return 4
    if cmd == "affected":
        name = clean_name(args[1])
        sys.stdout.write("Affected nodes for %s()\n" % name)
        if name == "helper":
            sys.stdout.write("- main_entry() [calls] src/app.py:L5\n- orphan() [calls] src/app.py:L9\n")
        elif name == "orphan":
            sys.stdout.write("- main_entry() [calls] src/app.py:L9\n")
        return 0
    if cmd == "chain":
        sys.stdout.write("src/app.py:5  %s() -> %s()\n" % (clean_name(args[1]), clean_name(args[2])))
        return 0
    if cmd == "importers":
        if clean_name(args[1]) == "helper":
            sys.stdout.write("tests/test_app.py:1  imports helper\n")
        return 0
    if cmd == "global":
        action = args[1]
        gpath = Path.home() / ".graphify" / "global-graph.json"
        if action == "path":
            sys.stdout.write(str(gpath) + "\n")
            return 0
        if action == "add":
            tag = flag_value("--as") or "repo"
            src = json.loads(Path(args[2]).read_text())
            new_nodes = []
            for node in src.get("nodes", []):
                copied = dict(node)
                copied["repo"] = tag
                new_nodes.append(copied)
            existing = []
            if gpath.exists():
                existing = [n for n in json.loads(gpath.read_text()).get("nodes", []) if n.get("repo") != tag]
            gpath.parent.mkdir(parents=True, exist_ok=True)
            gpath.write_text(json.dumps({"nodes": existing + new_nodes, "edges": []}))
            sys.stdout.write("Added '%s' to global graph\n" % tag)
            return 0
        if action == "list":
            if gpath.exists():
                tags = sorted({n.get("repo", "?") for n in json.loads(gpath.read_text()).get("nodes", [])})
                for tag in tags:
                    sys.stdout.write("  %s\n" % tag)
            return 0
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
"""

FAKE_MISE = """#!/usr/bin/env bash
while [[ $# -gt 0 && $1 != -- ]]; do shift; done
[[ $# -gt 0 ]] && shift
[[ ${1:-} == graphify ]] && shift
exec "${FAKE_GRAPHIFY_BIN:?}" "$@"
"""


def _chmod_x(path: Path) -> None:
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _fake_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    graphify = fakebin / "graphify-fake"
    graphify.write_text(FAKE_GRAPHIFY)
    _chmod_x(graphify)
    mise = fakebin / "mise"
    mise.write_text(FAKE_MISE)
    _chmod_x(mise)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": f"{fakebin}:/usr/bin:/bin:{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "FAKE_GRAPHIFY_BIN": str(graphify),
    }
    env.update(extra)
    return env


def _run(task: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(task)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _git_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, env=env)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=graphify-test",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
        env=env,
    )
    return path


APP_PY = "def helper(x):\n    return x + 1\n"


def test_index_rejects_missing_repo(tmp_path) -> None:
    env = _fake_env(tmp_path)
    res = _run(INDEX, {**env, "usage_repo": str(tmp_path / "nope")})
    assert res.returncode == 2
    assert "existing git repository" in res.stderr


def test_index_rejects_non_git_dir(tmp_path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    env = _fake_env(tmp_path)
    res = _run(INDEX, {**env, "usage_repo": str(plain)})
    assert res.returncode == 2
    assert "existing git repository" in res.stderr


def test_index_inrepo_counts(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    env = _fake_env(tmp_path)
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    assert "nodes=3" in res.stdout and "edges=2" in res.stdout
    assert (repo / "graphify-out" / "graph.json").is_file()


def test_index_state_dir_default(tmp_path) -> None:
    repo = _git_repo(tmp_path / "widget", {"src/app.py": APP_PY})
    home = tmp_path / "home"
    env = _fake_env(tmp_path)
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    digest = hashlib.sha256(str(repo).encode()).hexdigest()[:12]
    artifact = (
        home
        / ".local"
        / "state"
        / "graphify"
        / f"widget-{digest}"
        / "graphify-out"
        / "graph.json"
    )
    assert artifact.is_file()
    assert not (repo / "graphify-out").exists()


def test_index_honors_graphify_out_relative(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    env = _fake_env(tmp_path, GRAPHIFY_OUT="custom-out")
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    assert (repo / "custom-out" / "graph.json").is_file()
    assert f"artifact={repo}/custom-out/graph.json" in res.stdout


def test_index_honors_graphify_out_absolute(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    abs_out = tmp_path / "abs-out"
    env = _fake_env(tmp_path, GRAPHIFY_OUT=str(abs_out))
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    assert (abs_out / "graph.json").is_file()


def test_index_graphify_out_dot_uses_default(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    env = _fake_env(tmp_path, GRAPHIFY_OUT=".")
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    assert (repo / "graphify-out" / "graph.json").is_file()
    assert f"artifact={repo}/graphify-out/graph.json" in res.stdout


def test_index_graphify_out_whitespace_trimmed(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    env = _fake_env(tmp_path, GRAPHIFY_OUT=" custom-out ")
    res = _run(INDEX, {**env, "usage_repo": str(repo)})
    assert res.returncode == 0, res.stderr
    assert (repo / "custom-out" / "graph.json").is_file()
    assert f"artifact={repo}/custom-out/graph.json" in res.stdout


def _verify_repo(tmp_path: Path, touch: str = "orphan") -> Path:
    # Fake outline lines: helper=1, main_entry=4, orphan=8 (spans between them).
    lines = [
        "def helper(x):",
        "    return x + 1",
        "",
        "def main_entry(x):",
        "    return helper(x) * 2",
        "",
        "# pad",
        "def orphan(x):",
        "    return helper(x) + 5",
    ]
    repo = _git_repo(
        tmp_path / "dotfiles-v2-wt", {"src/app.py": "\n".join(lines) + "\n"}
    )
    modified = list(lines)
    if touch == "orphan":
        modified[8] = "    return helper(x) + 6"
    elif touch == "helper":
        modified[1] = "    return x + 2"
    (repo / "src" / "app.py").write_text("\n".join(modified) + "\n")
    return repo


def test_verify_warn_only_exit0(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    env = _fake_env(tmp_path)
    res = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "main"})
    assert res.returncode == 0, res.stderr
    assert "NO-TEST orphan" in res.stdout
    # helper's span does not intersect the orphan-only diff, so it is not reported.
    assert "OK helper" not in res.stdout


def test_verify_strict_exit1(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    env = _fake_env(tmp_path)
    res = _run(
        VERIFY,
        {**env, "usage_repo": str(repo), "usage_base": "main", "usage_strict": "true"},
    )
    assert res.returncode == 1
    assert "NO-TEST orphan" in res.stdout


def test_verify_missing_def_strict(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    # Append lines 10-12 so the ghost span (fake line 12) intersects the diff.
    with (repo / "src" / "app.py").open("a") as fh:
        fh.write("\n\n# tail\n")
    env = _fake_env(tmp_path, FAKE_GRAPHIFY_SCENARIO="ghost")
    warn = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "main"})
    assert warn.returncode == 0, warn.stderr
    assert "MISSING-DEF ghost" in warn.stdout
    strict = _run(
        VERIFY,
        {**env, "usage_repo": str(repo), "usage_base": "main", "usage_strict": "true"},
    )
    assert strict.returncode == 1


def test_verify_bad_base_exit2(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    env = _fake_env(tmp_path)
    res = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "no-such-ref"})
    assert res.returncode == 2
    assert "base ref" in res.stderr


def test_verify_outline_label_with_spaces_preserved(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/ops.cpp": "bool x;\n"})
    (repo / "src" / "ops.cpp").write_text("bool x = true;\n")
    env = _fake_env(tmp_path, FAKE_GRAPHIFY_SCENARIO="cpp")
    res = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "main"})
    assert res.returncode == 0, res.stderr
    assert "OK operator bool (src/ops.cpp)" in res.stdout


def test_verify_unlocated_outline_rows_kept(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    env = _fake_env(tmp_path, FAKE_GRAPHIFY_SCENARIO="unlocated")
    res = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "main"})
    assert res.returncode == 0, res.stderr
    # helper is the only located symbol (span to EOF, intersects); unlocated orphan reported separately.
    assert "symbols=2" in res.stdout
    assert "OK helper" in res.stdout
    assert "UNLOCATED ?orphan" in res.stdout


def test_verify_strict_ignores_untouched_symbols(tmp_path) -> None:
    repo = _verify_repo(tmp_path, touch="helper")
    env = _fake_env(tmp_path)
    res = _run(
        VERIFY,
        {**env, "usage_repo": str(repo), "usage_base": "main", "usage_strict": "true"},
    )
    assert res.returncode == 0, res.stderr
    assert "OK helper" in res.stdout
    assert "NO-TEST orphan" not in res.stdout


def test_verify_outline_fail_strict(tmp_path) -> None:
    repo = _verify_repo(tmp_path)
    env = _fake_env(tmp_path, FAKE_GRAPHIFY_SCENARIO="outline-fail")
    warn = _run(VERIFY, {**env, "usage_repo": str(repo), "usage_base": "main"})
    assert warn.returncode == 0, warn.stderr
    assert "OUTLINE-FAIL src/app.py" in warn.stdout
    strict = _run(
        VERIFY,
        {**env, "usage_repo": str(repo), "usage_base": "main", "usage_strict": "true"},
    )
    assert strict.returncode == 1
    assert "OUTLINE-FAIL src/app.py" in strict.stdout


def _blast_home(tmp_path: Path, names: tuple[str, ...]) -> dict[str, str]:
    home = tmp_path / "home"
    base = home / "dev" / "github" / "ray-manaloto"
    for name in names:
        _git_repo(base / name, {"src/app.py": APP_PY})
    return _fake_env(tmp_path)


def test_blast_global_happy_attribution(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit", "hk-config"))
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 0, res.stderr
    assert "mode=global" in res.stdout
    assert "repo: shipkit-" in res.stdout
    assert "repo: hk-config-" in res.stdout


def test_blast_corrupt_global_falls_back(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit", "hk-config"))
    env["FAKE_GRAPHIFY_SCENARIO"] = "corrupt-global"
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 0, res.stderr
    assert "global rc=1" in res.stdout
    assert "mode=sequential" in res.stdout
    assert "HIT shipkit" in res.stdout


def test_blast_ambiguous_global_falls_back(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit",))
    env["FAKE_GRAPHIFY_SCENARIO"] = "ambiguous-global"
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 0, res.stderr
    assert "global rc=3" in res.stdout
    assert "mode=sequential" in res.stdout


def test_blast_genuine_miss_stays_global(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit",))
    env["FAKE_GRAPHIFY_SCENARIO"] = "miss-global"
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 0, res.stderr
    assert "MISS (global)" in res.stdout
    assert "mode=global" in res.stdout
    assert "mode=sequential" not in res.stdout


def test_blast_forced_sequential(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit",))
    env["GRAPHIFY_BLAST_SEQUENTIAL"] = "1"
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 0, res.stderr
    assert "mode=sequential" in res.stdout


def test_blast_repo_validation(tmp_path) -> None:
    env = _fake_env(tmp_path)
    missing = _run(
        BLAST, {**env, "usage_symbol": "helper", "usage_repo": str(tmp_path / "nope")}
    )
    assert missing.returncode == 2
    assert "existing git repository" in missing.stderr
    plain = tmp_path / "plain"
    plain.mkdir()
    not_git = _run(BLAST, {**env, "usage_symbol": "helper", "usage_repo": str(plain)})
    assert not_git.returncode == 2
    assert "existing git repository" in not_git.stderr


def test_blast_missing_symbol_fails(tmp_path) -> None:
    env = _fake_env(tmp_path)
    res = _run(BLAST, env)
    assert res.returncode != 0
    assert "usage_symbol" in res.stderr


def test_index_same_basename_distinct_keys(tmp_path) -> None:
    home = tmp_path / "home"
    env = _fake_env(tmp_path)
    artifacts = []
    for parent in ("a", "b"):
        repo = _git_repo(tmp_path / parent / "widget", {"src/app.py": APP_PY})
        res = _run(INDEX, {**env, "usage_repo": str(repo)})
        assert res.returncode == 0, res.stderr
        digest = hashlib.sha256(str(repo).encode()).hexdigest()[:12]
        artifact = (
            home
            / ".local"
            / "state"
            / "graphify"
            / f"widget-{digest}"
            / "graphify-out"
            / "graph.json"
        )
        assert artifact.is_file(), artifact
        artifacts.append(artifact)
    assert artifacts[0] != artifacts[1]


def test_blast_same_basename_distinct_tags(tmp_path) -> None:
    home = tmp_path / "home"
    env = _fake_env(tmp_path)
    for parent in ("a", "b"):
        repo = _git_repo(tmp_path / parent / "widget", {"src/app.py": APP_PY})
        res = _run(BLAST, {**env, "usage_symbol": "helper", "usage_repo": str(repo)})
        assert res.returncode == 0, res.stderr
    global_file = home / ".graphify" / "global-graph.json"
    repos = {node["repo"] for node in json.loads(global_file.read_text())["nodes"]}
    assert len([r for r in repos if r.startswith("widget-")]) == 2


def test_index_subdir_repo_normalizes_to_root(tmp_path) -> None:
    repo = _git_repo(tmp_path / "dotfiles-v2-wt", {"src/app.py": APP_PY})
    env = _fake_env(tmp_path)
    res = _run(INDEX, {**env, "usage_repo": str(repo / "src")})
    assert res.returncode == 0, res.stderr
    assert (repo / "graphify-out" / "graph.json").is_file()


def test_blast_absolute_graphify_out_rejected_multi(tmp_path) -> None:
    env = _blast_home(tmp_path, ("shipkit", "hk-config"))
    env["GRAPHIFY_OUT"] = str(tmp_path / "abs-out")
    res = _run(BLAST, {**env, "usage_symbol": "helper"})
    assert res.returncode == 2
    assert "absolute GRAPHIFY_OUT" in res.stderr
