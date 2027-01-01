import contextlib
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path

import pytest
from test_opencode_paid import assert_gone

from mise_config_files import global_config

LAND = Path(__file__).resolve().parents[1] / "tasks/pr/land"
REPO_ROOT = LAND.parents[2]


def test_retire_only_managed_host_landing_links(tmp_path: Path) -> None:
    home = tmp_path / "isolated home"
    land = home / ".config/fnox/land"
    land.mkdir(parents=True)
    config = REPO_ROOT / "unix/home/.config/mise"
    hook = (
        global_config(config)["bootstrap"]["hooks"]["pre-dotfiles"]["run"]
        .replace("{{ config_root }}", str(home))
        .replace("{{ mise_config_dir }}", str(config))
    )

    def apply_twice() -> None:
        for _ in range(2):
            subprocess.run(
                ["sh", "-ec", hook],
                cwd=home,
                env={
                    "HOME": str(home),
                    "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                    "CLAUDE_CONFIG_DIR": str(home / ".claude"),
                    "CODEX_HOME": str(home / ".codex"),
                },
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=30,
            )

    first = land / "host-dotfiles-v2.toml"
    second = land / "host-shipkit.toml"
    source = tmp_path / "old/unix/home"
    first.symlink_to(source / ".config/mise/../../.config/fnox/land" / first.name)
    second.symlink_to(source / ".config/fnox/land" / second.name)
    apply_twice()
    assert not os.path.lexists(first) and not os.path.lexists(second)

    first.write_text("keep")
    other = tmp_path / "custom" / second.name
    second.symlink_to(other)
    apply_twice()
    assert first.read_text() == "keep"
    assert second.readlink() == other


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/ray-manaloto/guest-example",
        "git@github.com:ray-manaloto/guest-example.git",
        "ssh://git@github.com/ray-manaloto/guest-example.git",
    ],
)
def test_host_landing_scopes_proxy_to_declared_origin(tmp_path, monkeypatch, origin):
    home = tmp_path / 'home with "quotes"'
    agents = home / ".config/fnox/agents.toml"
    agents.parent.mkdir(parents=True)
    agents.write_text("[leases.gh-other]\n[leases.gh-guest-example] # project\n")
    monkeypatch.setattr(os, "environ", {"HOME": str(home)})
    main = runpy.run_path(str(REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"))[
        "main"
    ]
    monkeypatch.setitem(main.__globals__, "profile", lambda: None)
    monkeypatch.setitem(
        main.__globals__,
        "command",
        lambda *args: origin if args[0] == "git" else args[-1],
    )
    monkeypatch.setattr(sys, "argv", ["shipkit-land-gh", "repo", "view"])
    captured = []

    def run(cmd, **kwargs):
        config = Path(cmd[cmd.index("-c") + 1])
        captured.append(config)
        assert config.parent == Path(os.environ["GH_CONFIG_DIR"])
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert "--no-defaults" in cmd and "--no-daemon" in cmd
        assert tomllib.loads(config.read_text()) == {
            "import": [str(agents)],
            "proxy": {
                "egress": "strict",
                "rules": [
                    {
                        "lease": "gh-guest-example",
                        "domain": "api.github.com",
                        "header": "authorization",
                        "methods": ["GET", "POST"],
                        "paths": ["/graphql", "/repos/ray-manaloto/guest-example"],
                    }
                ],
            },
        }
        return types.SimpleNamespace(returncode=7)

    monkeypatch.setattr(subprocess, "run", run)
    assert main() == 7
    assert len(captured) == 1 and not captured[0].parent.exists()


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/ray-manaloto/test",
        "https://github.com/other/test-tools",
        "git@github.com.other:ray-manaloto/test-tools",
        "https://github.com/ray-manaloto/../test-tools",
        "ssh://git@github.com/ray-manaloto/test-tools.git?query",
    ],
)
def test_host_landing_rejects_undeclared_or_foreign_origin(
    tmp_path, monkeypatch, origin
):
    agents = tmp_path / ".config/fnox/agents.toml"
    agents.parent.mkdir(parents=True)
    agents.write_text(
        "# [leases.gh-test]\n[leases.gh-test.permissions]\n[leases.gh-test-tools]\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    helper = runpy.run_path(str(REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"))
    host_config = helper["host_config"]
    monkeypatch.setitem(host_config.__globals__, "command", lambda *args: origin)
    with pytest.raises(
        ValueError, match=r"^no landing lease configured for this origin$"
    ):
        host_config(tmp_path)
    assert not (tmp_path / "land.toml").exists()


@pytest.mark.parametrize(
    ("kind", "mount"),
    [("linux", "/run/agent-secrets"), ("vm", "/Volumes/My Shared Files/agent-secrets")],
)
def test_scoped_guest_lease_freshness(kind, mount, tmp_path, monkeypatch):
    home = REPO_ROOT / "unix/home"
    config = tomllib.loads((home / f".config/fnox/land/guest-{kind}.toml").read_text())
    lease = Path(config["providers"]["mounted_lease"]["file"])
    assert lease == Path(mount) / "gh-token.env"
    profile = runpy.run_path(str(home / ".local/bin/shipkit-land-gh"))["profile"]
    monkeypatch.setitem(
        profile.__globals__,
        "Path",
        lambda path: tmp_path if path == mount else tmp_path / "absent",
    )
    monkeypatch.delenv("container", raising=False)
    (tmp_path / "gh-token").write_text("legacy")
    with pytest.raises(FileNotFoundError):
        profile()
    keyed = tmp_path / lease.name
    keyed.write_text("GH_TOKEN=fixture")
    assert profile() == f"guest-{kind}"
    os.utime(keyed, (1, 1))
    with pytest.raises(ValueError, match="stale"):
        profile()


def _write_gh_stub(bin_dir: Path, merged: str, *, deny_merge_check=False) -> None:
    gh = bin_dir / "gh"
    gh.write_text(
        f"""#!/bin/sh
case "$*" in
  "repo view"*)
    case "$*" in *autoMergeAllowed*) echo 'Unknown JSON field: "autoMergeAllowed"' >&2; exit 1 ;; esac
    printf '%s\\n' '{{"nameWithOwner":"ray-manaloto/dotfiles-v2","defaultBranchRef":{{"name":"main"}}}}' ;;
  "api repos/ray-manaloto/dotfiles-v2")
    printf '%s\\n' '{{"allow_auto_merge":false}}' ;;
  "api -X GET repos/{{owner}}/{{repo}}/actions/workflows/ci.yml/runs?head_sha={merged}&event=push"*)
    printf '%s\\n' '{{"workflow_runs":[{{"id":9,"head_sha":"{merged}","status":"completed","conclusion":"success"}}]}}' ;;
  "pr list --state merged --head wt/fixture --base main --json number,headRefOid")
    printf '%s\\n' '[{{"number":1,"headRefOid":"{merged}"}}]' ;;
  "pr view"*)
    printf '%s\\n' '{{"state":"MERGED","url":"https://github.com/ray-manaloto/dotfiles-v2/pull/1","headRefName":"wt/fixture","baseRefName":"main","headRefOid":"{merged}","mergeCommit":{{"oid":"{merged}"}},"commits":[{{"committedDate":"1970-01-01T00:00:00Z"}}],"autoMergeRequest":null}}' ;;
  *)
    echo "unexpected gh $*" >&2
    exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    scoped = bin_dir / "shipkit-land-gh"
    deny = 'case "$*" in *"state,mergeCommit") exit 17;; esac\n'
    scoped.write_text(
        "#!/bin/sh\n" + (deny if deny_merge_check else "") + 'exec gh "$@"\n'
    )
    scoped.chmod(0o755)


def _wait_for_lockstep_receipt(state: Path, timeout: float = 90.0) -> dict:
    """Wait for the detached runner to finish (lock free, nothing dirty) and return last.json."""
    import fcntl
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lock, last = state / "runner.lock", state / "last.json"
        if lock.exists() and last.exists() and not (state / "dirty").exists():
            fd = os.open(lock, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return json.loads(last.read_text(encoding="utf-8"))
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
        time.sleep(0.2)
    log = state / "runner.log"
    tail = (
        log.read_text(encoding="utf-8")[-2000:] if log.exists() else "(no runner.log)"
    )
    raise AssertionError(
        f"no lock-step receipt under {state}: {sorted(p.name for p in state.iterdir())}\n{tail}"
    )


def _copy_shipkit_hooks(dest_repo: Path) -> None:
    (dest_repo / ".shipkit.toml").write_bytes(
        (REPO_ROOT / ".shipkit.toml").read_bytes()
    )
    (dest_repo / "tasks/pr").mkdir(parents=True, exist_ok=True)
    land_post = dest_repo / "tasks/pr/land-post"
    land_post.write_bytes((LAND.parent / "land-post").read_bytes())
    land_post.chmod(0o755)
    helper = dest_repo / "tasks/pr/land-dotfiles"
    helper.write_bytes((LAND.parent / "land-dotfiles").read_bytes())
    helper.chmod(0o755)
    (dest_repo / "tasks/pr/land-after").write_bytes(
        (LAND.parent / "land-after").read_bytes()
    )
    # land-after runs the mise floor guard first and stops when it is missing or fails (#1004 B3).
    (dest_repo / "tasks/py").mkdir(parents=True, exist_ok=True)
    for name in ("mise_host_floor.py", "deps_bulk_floor.py"):
        (dest_repo / "tasks/py" / name).write_bytes(
            (LAND.parents[1] / "py" / name).read_bytes()
        )


@pytest.mark.parametrize(
    "case",
    [
        "ahead",
        "in-sync",
        "doctor-fails",
        "dotfiles-drift",
        "busy-tab",
        "self-land",
        "self-no-learn",
        "self-auth-fails",
        "self-credential",
        "self-credential-url",
        "self-resume",
        "self-sync-retry",
        "self-launch-fails",
        "force-live-tabs",
        "scan-error",
        "no-tabs",
        "no-herdr",
        "plan-close",
        "watch-land",
        "watch-disabled",
        "watch-live",
        "watch-process",
        "watch-after-lead",
        "watch-no-review",
        "watch-doctor-fails",
    ],
)
def test_pr_land_requires_main_to_match_origin(tmp_path, case, agent_free_ps):
    watch = case.startswith("watch-")
    close_plan = case == "plan-close" or watch
    ahead = case == "ahead"
    doctor_fails = case in {"doctor-fails", "watch-doctor-fails"}
    dot_drift = case in {"dotfiles-drift", "self-resume"}
    self_land = case.startswith("self-")
    resume = case in {"self-resume", "self-sync-retry"}
    # Only these two (a direct land and a handoff) sync real targets and check main's roadmap: both are slow.
    full = case in {"in-sync", "self-land"}
    origin = tmp_path / "origin"
    main = tmp_path / "main"
    feature = tmp_path / "feature"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        PATH=os.pathsep.join((str(bin_dir), str(agent_free_ps), env["PATH"])),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_STATE_HOME=str(tmp_path / "state"),
        PLAN_ID="fix-land-test",
        usage_pr="1",
    )
    env.pop("usage_skip_learn_check", None)
    env.pop(
        "container", None
    )  # a guest never triggers the lock-step sync (#940); the gate may run in one
    # #131: the caller's shell may export a stale checkout venv; the post-land doctor must not see it.
    env["VIRTUAL_ENV"] = str(tmp_path / "caller" / ".venv")

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.com",
                *args,
            ],
            cwd=tmp_path,
            env=env,
            text=True,
        ).strip()

    git("init", "-q", "-b", "main", str(origin))
    if close_plan:
        # The landed plan is copied into main, so keep it out of the fixture commit.
        (origin / ".gitignore").write_text(".planning/\n", encoding="utf-8")
    # The merged main still lists a shipped path as Remaining: pr:land surfaces the drift.
    _copy_shipkit_hooks(origin)
    (origin / "tasks/py").mkdir(parents=True, exist_ok=True)
    (origin / "tasks/pr/land").write_bytes(LAND.read_bytes())
    for helper in (
        "pr_land_handoff.py",
        "betterleaks_cli.py",
        "pr_finish.py",
        "main_checkout_ff.py",
        "pr_ship_receipts.py",
        "mise_host_floor.py",
        "deps_bulk_floor.py",
        *(["doctor_checks.py"] if full else []),
    ):
        (origin / "tasks/py" / helper).write_bytes(
            (LAND.parents[1] / "py" / helper).read_bytes()
        )
    (origin / "tasks/env").mkdir(parents=True, exist_ok=True)
    (origin / "tasks/env/quota").write_text("#!/bin/sh\n", encoding="utf-8")
    for module in (
        "lockstep_sync.py",
        "image_inputs.py",
        "sync_watch.py",
        "event_source.py",
    ):
        (origin / "tasks/py" / module).write_bytes(
            (LAND.parents[1] / "py" / module).read_bytes()
        )
    sync_failure = tmp_path / "fail-trigger"
    if case == "self-sync-retry":
        sync_failure.touch()
        sync_script = origin / "tasks/py/lockstep_sync.py"
        sync_script.write_text(
            sync_script.read_text().replace(
                'if __name__ == "__main__":',
                f'if __name__ == "__main__" and Path({str(sync_failure)!r}).exists():\n'
                '    raise SystemExit(3)\nif __name__ == "__main__":',
            )
        )
    (origin / "ROADMAP.md").write_text(
        "- [ ] Work. **Remaining:** `tasks/env/quota`.\n", encoding="utf-8"
    )
    git("-C", str(origin), "add", ".shipkit.toml", "ROADMAP.md", "tasks")
    if close_plan:
        git("-C", str(origin), "add", ".gitignore")
    if watch:
        git("-C", str(origin), "commit", "-q", "-m", "Before merge")
        git("clone", "-q", str(origin), str(main))
        git("-C", str(origin), "commit", "-q", "--allow-empty", "-m", "Merged PR")
        git("-C", str(main), "fetch", "-q", "origin")
    else:
        git("-C", str(origin), "commit", "-q", "-m", "Merged PR")
        git("clone", "-q", str(origin), str(main))
    merged = git("-C", str(origin), "rev-parse", "HEAD")
    git(
        "-C",
        str(main),
        "worktree",
        "add",
        "-q",
        "-b",
        "wt/fixture",
        str(feature),
        merged,
    )
    with (main / ".git/info/exclude").open("a") as exclude:
        exclude.write("\nmise.local.toml\n")
    (feature / "mise.local.toml").write_text('[env]\nPLAN_ID = "fix-land-test"\n')
    if ahead:
        for message in ("First local commit", "Second local commit"):
            git("-C", str(main), "commit", "-q", "--allow-empty", "-m", message)
    local_head = git("-C", str(main), "rev-parse", "HEAD")
    local_commits = git("-C", str(main), "log", "--oneline", "origin/main..main")

    reviews = tmp_path / "state" / "agy-learn" / "reviews.jsonl"
    reviews.parent.mkdir(parents=True)
    reviews.write_text(
        json.dumps(
            {
                "plan_id": env["PLAN_ID"],
                "outcome": "no_new_proposals",
                "timestamp_unix_ns": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_gh_stub(bin_dir, merged, deny_merge_check=case == "self-auth-fails")
    # Scratch HOME so land-dotfiles never sees the real one; ~/.config/mise links into the fixture main.
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (main / "unix/home/.config/mise").mkdir(parents=True)
    (home / ".config/mise").symlink_to(main / "unix/home/.config/mise")
    env["HOME"] = str(home)
    mise = bin_dir / "mise"
    doctor_rc = 1 if doctor_fails else 0
    # The Herdr server can lack the caller's managed trust directory.
    worker_trust = tmp_path / "worker trust"
    if case == "self-land":
        env["CLAUDE_CONFIG_DIR"] = str(worker_trust)
    mise.write_text(
        # Simulate the active session resolver independently of the launch argv.
        '#!/bin/sh\ncase "$*" in *"roll:session t2") echo fixture-session; exit 0;; esac\n'
        'if [ "$1 $2" = "doctor project" ] && [ -n "$VIRTUAL_ENV" ]; then\n'
        '  echo "FAIL venv-leak: $VIRTUAL_ENV"; echo "1 failed"; exit 1\nfi\n'
        f'if [ "$1 $2" = "doctor project" ] && [ "{case}" = self-land ]; then\n'
        f'  test "$CLAUDE_CONFIG_DIR" = "{worker_trust}" || exit 18\nfi\n'
        'if [ "$1 $2" = "doctor project" ]; then\n'
        f'  echo "FAIL fake-check: boom"; echo "1 failed"; exit {doctor_rc}\nfi\n'
        'case "$*" in *"dot status --json"*)\n'
        f"  if [ {1 if dot_drift else 0} = 1 ]; then printf '%s\\n' "
        '\'{"files":[{"target":"~/.codex/AGENTS.md","state":"differs"}],"edits":[]}\'\n'
        "  else printf '%s\\n' '{\"files\":[],\"edits\":[]}'; fi; exit 0 ;; esac\n"
        "printf 'mise %s\\n' \"$*\"\n",
        encoding="utf-8",
    )
    mise.chmod(0o755)

    # A detached fixture sync must never contact the real pc host.
    (bin_dir / "ssh").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "ssh").chmod(0o755)
    hc_log = tmp_path / "hc.log"
    tabs = [
        {
            "address": "t1",
            "agent": "claude-code",
            "state": "finished",
            "status": "done",
            "cwd": str(feature),
            "where": "s / lane",
        },
        {
            "address": "t2",
            "agent": "codex",
            "state": "live",
            "status": "working",
            "cwd": str(feature),
            "where": "s / busy",
        },
    ]
    # Launch outside the target and change into a subdirectory after launch.
    tabs[1]["cwd"] = str(main)
    inside = self_land or case in {"busy-tab", "force-live-tabs", "watch-live"}
    nested = feature / "tasks"
    detail = {
        "address": "t2",
        "state": "live",
        "name": "busy",
        "cwd": str(main),
        "pid": os.getpid(),
        "foreground": {
            "cwd": str(nested if inside else main),
            "argv": ["codex", "resume", "--last"],
        },
    }
    if case == "no-tabs":
        tabs = []
    hc = bin_dir / "hc"
    stopped = tmp_path / "caller-stopped"
    lead = {"address": "lead", "where": "s / lead", "state": "live"}
    lead_detail = {**lead, "foreground": {"cwd": str(main)}}
    if self_land:
        (main / ".git/agy-code-review-receipt.json").write_text(
            json.dumps({"receipts": {merged: {"commit_sha": merged}}})
        )
        tabs.append(lead)
    docker = (
        bin_dir / "docker"
    )  # the lock-step run lists proj-* guests; never ask the real pc
    docker.write_text("#!/bin/sh\nexit 0\n")
    docker.chmod(0o755)
    hc.write_text(
        '#!/bin/sh\nif [ "$1" = run ]; then\n'
        '  test -z "${GH_TOKEN:-}${HTTPS_PROXY:-}" || exit 12\n'
        '  case "$*" in *fixture-secret*|*fixture-proxy*) exit 13;; esac\n'
        "fi\n"
        f"echo \"$*\" >> '{hc_log}'\n"
        'if [ "$1" = run ]; then\n'
        f"  [ '{case}' = self-launch-fails ] && exit 4\n"
        '  while [ "$#" -gt 0 ] && [ "$1" != -- ]; do if [ "$1" = --cwd ]; then cd "$2" || exit 1; fi; shift; done\n'
        '  shift; unset CLAUDE_CONFIG_DIR; export HC_TERMINAL_ID=finisher; exec "$@"\nfi\n'
        "if [ \"$1 $2\" = 'get finisher' ]; then printf '%s\\n' "
        '\'{"address":"finisher","parent":"t2","die_with_parent":false}\'; exit 0; fi\n'
        f"if [ \"$1 $2\" = 'get lead' ]; then printf '%s\\n' '{json.dumps(lead_detail)}'; exit 0; fi\n"
        f"if [ \"$1 $2\" = 'kill t2' ]; then\n"
        f"  if [ '{int(self_land)}' = 1 ]; then jq -e '.status == \"running\" and .learn_verified and .review_receipt.commit_sha == \"{merged}\"' "
        f"'{tmp_path}/state/dotfiles-v2/land/1.json' >/dev/null || exit 8; fi\n"
        f"  touch '{stopped}'; fi\n"
        f"if [ \"$1 $2\" = 'rm t2' ]; then test -f '{stopped}'; exit $?; fi\n"
        f"if [ \"$1\" = ls ] && [ -f '{stopped}' ]; then "
        f"printf '%s\\n' '{json.dumps([*tabs[:1], lead])}'; exit 0; fi\n"
        f"[ \"$1\" = ls ] && [ '{case}' = scan-error ] && exit 7\n"
        f"[ \"$1 $2\" = 'get t2' ] && printf '%s\\n' '{json.dumps(detail)}'\n"
        f"[ \"$1\" = ls ] && printf '%s\\n' '{json.dumps({'terminals': tabs, 'machines': [], 'hidden_finished': 0})}'\nexit 0\n",
        encoding="utf-8",
    )
    hc.chmod(0o755)
    if case == "no-herdr":
        hc.unlink()
        env["PATH"] = os.pathsep.join(
            directory
            for directory in env["PATH"].split(os.pathsep)
            if not (Path(directory) / "hc").exists()
        )
    env.pop("HC_TERMINAL_ID", None)
    env.pop("HERDR_TERMINAL", None)
    env.pop("SHIPKIT_LAND_PARENT", None)
    env.pop("usage_force_live_tabs", None)
    if case in {"self-no-learn", "watch-no-review"}:
        reviews.write_text("")
    if self_land:
        env["HC_TERMINAL_ID"] = "t2"
    if case == "self-land":
        env.pop("usage_pr")
    env["DOTFILES_LOCKSTEP_HOLD"] = "ctr-pc" if full else "mac,pc,ctr-pc,ctr-mac,vm"
    if case == "self-credential":
        env.update(
            GH_TOKEN="fixture-secret", HTTPS_PROXY="http://fixture-proxy.invalid"
        )
    if case == "self-credential-url":
        env["SSH_AUTH_SOCK"] = "http://fixture:fixture-" + "pass@example.invalid"
    if case == "force-live-tabs":
        env["usage_force_live_tabs"] = "true"
    plan_scripts = home / ".agents/skills/planning-with-files/scripts"
    if close_plan:
        # The writer is stubbed (host state is doctor pwf-plan-close's job); this pins the
        # land-post wiring: shipkit's SHIPKIT_* env reaches plan_close before the plan copy.
        (main / "tasks/py/plan_close.py").write_bytes(
            (LAND.parents[1] / "py/plan_close.py").read_bytes()
        )
        plan_scripts.mkdir(parents=True)
        (plan_scripts / "phase-status.sh").write_text(
            """#!/bin/sh
dir="$PWF_PLAN_ROOT/.planning/$PLAN_ID"
awk -v target="$1" -v new="$2" '
  /^### Phase / { num=$3; sub(/[^0-9].*/, "", num); inb = (num == target) }
  inb && !done && /\\*\\*Status:\\*\\*/ { sub(/\\*\\*Status:\\*\\*.*/, "**Status:** " new); done = 1 }
  { print }
' "$dir/task_plan.md" > "$dir/task_plan.md.tmp" && mv "$dir/task_plan.md.tmp" "$dir/task_plan.md"
""",
            encoding="utf-8",
        )
        (plan_scripts / "attest-plan.sh").write_text(
            """#!/bin/sh
dir="$PWF_PLAN_ROOT/.planning/$PLAN_ID"
shasum -a 256 "$dir/task_plan.md" | cut -d" " -f1 > "$dir/.attestation"
""",
            encoding="utf-8",
        )
        plan_dir = feature / ".planning" / env["PLAN_ID"]
        plan_dir.mkdir(parents=True)
        (plan_dir / "task_plan.md").write_text(
            "# Task Plan: Fixture\n\n## Phases\n\n### Phase 1: Discovery\n"
            "- [x] Done\n- **Status:** in_progress\n\n### Phase 2: Delivery\n"
            "- [x] Deliver\n- **Status:** pending\n"
        )
        (plan_dir / "progress.md").write_text("# Progress\n")
        (plan_dir / ".attestation").write_text("0" * 64 + "\n")

    if watch:
        _watch_fixture(case, main, feature, bin_dir, env, local_head, merged, git)
        return

    result = subprocess.run(
        ["bash", str(feature / "tasks/pr/land")],
        cwd=feature,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if case == "self-credential-url":
        assert result.returncode and "refused unverified Herdr handoff" in result.stderr
        assert feature.exists() and not stopped.exists()
        assert "run --outlive-parent" not in hc_log.read_text()
        assert "fixture-pass" not in result.stderr
        return
    if case == "self-no-learn":
        assert result.returncode and "missing post-task-learn" in result.stderr
        assert feature.exists() and not stopped.exists()
        assert "run --outlive-parent" not in hc_log.read_text()
        return
    if self_land:
        result_dir = tmp_path / "state/dotfiles-v2/land"
        journal = result_dir / "1.json"
        # A refusal during --print-self-tab precedes journal creation.
        assert journal.is_file(), (result.returncode, result.stderr)
        record = json.loads(journal.read_text())
        trace = (result_dir / "1.log").read_text()
        if case == "self-auth-fails":
            assert result.returncode and record["status"] == "failed"
            assert feature.exists() and not stopped.exists()
            assert "exit status 17" in trace
            for force in ("true", "false"):
                retry = subprocess.run(
                    ["bash", str(feature / "tasks/pr/land")],
                    cwd=feature,
                    env={**env, "usage_force_live_tabs": force},
                    capture_output=True,
                    text=True,
                )
                assert retry.returncode and feature.exists() and not stopped.exists()
                current = json.loads(journal.read_text())
                assert ("--force-live-tabs" in current["args"]) == (force == "true")
            return
        if case == "self-launch-fails":
            assert result.returncode == 4 and feature.exists() and not stopped.exists()
            assert record["status"] == "failed" and record["error"] in trace
            return
        if resume:
            assert result.returncode, trace
            assert not feature.exists(), trace
            if case == "self-resume":
                assert record["status"] == "failed" and "dotfiles not in sync" in trace
                mise.write_text(
                    mise.read_text().replace("if [ 1 = 1 ]", "if [ 0 = 1 ]")
                )
            else:
                assert record["status"] == "failed" and not record.get("sync_triggered")
                assert "could not trigger the lock-step sync" in trace
                sync_failure.unlink()
            for _ in range(2):
                result = subprocess.run(
                    ["bash", str(main / "tasks/pr/land")],
                    cwd=main,
                    env={**env, "usage_resume": "1"},
                    capture_output=True,
                    text=True,
                )
                assert result.returncode == 0, result.stderr
            assert hc_log.read_text().count("kill t2") == 1
            record = json.loads(journal.read_text())
            assert record["status"] == "success"
            assert record["sync_triggered"]
        else:
            assert record["status"] == "success", (record, trace)
            assert record["learn_verified"] and "Starting land #1" in trace
            result.stdout += trace
            result.stderr += trace

    assert git("-C", str(main), "rev-parse", "HEAD") == local_head
    assert git("-C", str(main), "rev-parse", "origin/main") == merged
    lockstep_state = tmp_path / "state" / "dotfiles-v2" / "lockstep"
    if case in {"busy-tab", "scan-error"}:
        assert feature.exists(), f"removed worktree despite {case}"
        assert result.returncode != 0, result.stdout
        assert ("busy (t2)" if case == "busy-tab" else "scan") in result.stderr
        assert not lockstep_state.exists()
        return
    if not ahead:
        # D20: a successful land triggers the all-target sync in the background, and it leaves a receipt for the merged sha.
        # The trigger writes the state directory before the land returns, so its absence means the land never got
        # there: report the land's own failure now instead of waiting for a receipt that cannot come.
        assert lockstep_state.is_dir(), (
            f"land triggered no lock-step sync (rc {result.returncode})\n{result.stdout}\n{result.stderr}"
        )
        receipt = _wait_for_lockstep_receipt(lockstep_state)
        assert receipt["sha"] == merged and receipt["trigger"] == "land", receipt
        assert set(receipt["targets"]) == {"mac", "pc", "ctr-pc", "ctr-mac", "vm"}
        held = {n for n, t in receipt["targets"].items() if t["status"] == "held"}
        assert held == ({"ctr-pc"} if full else set(receipt["targets"])), receipt
        if resume:
            # The resume can return while the detached sync still owns the fixture.
            return
    if ahead:
        assert not lockstep_state.exists()  # a refused land triggers nothing
        assert result.returncode == 3, result.stdout + result.stderr
        assert "REFUSED" in result.stderr
        assert local_commits and local_commits in result.stderr
        assert "removed worktree" not in result.stdout
        assert git("-C", str(feature), "rev-parse", "HEAD") == merged
    elif dot_drift:
        # shipkit downgrades the failing land-post hook to a warning; tasks/pr/land re-checks and fails.
        assert "land:post hook failed" in result.stderr, result.stderr
        assert "ERROR: dotfiles not in sync" in result.stderr
        assert "~/.codex/AGENTS.md=differs" in result.stderr
        assert result.returncode == 1, result.stdout + result.stderr
        assert not feature.exists()  # the land itself already happened
    else:
        assert result.returncode == int(doctor_fails), result.stdout + result.stderr
        assert (
            "pr:land: removed worktree fixture and branch wt/fixture" in result.stdout
        )
        assert not feature.exists()
        assert "live doctor on main" in result.stdout or doctor_fails
        calls = (
            hc_log.read_text(encoding="utf-8").splitlines() if hc_log.exists() else []
        )
        if case == "no-herdr":
            assert not (tmp_path / "state/dotfiles-v2/land/1.json").exists()
            assert not calls
        if case not in {"no-tabs", "no-herdr"}:
            assert "kill t1" in calls and "rm t1" in calls
            assert "herdr:tidy: closed lane (t1)" in result.stdout
        if case == "self-land":
            assert stopped.exists()
            assert calls.index("kill t2") < calls.index("rm t2")
            assert "fresh tab" in (result.stdout + result.stderr).lower()
        if case == "force-live-tabs":
            assert "WARNING" in result.stderr and "busy (t2)" in result.stderr
            retirement = (tmp_path / "state/shipkit/land/retired-tabs.log").read_text()
            assert "busy (t2) resume fixture-session" in retirement
        # Warn-only roadmap drift on the merged main is printed, never fatal.
        assert not full or (
            "pr:land: WARNING: roadmap-drift: ROADMAP.md:1 " in result.stderr
            and "`tasks/env/quota`" in result.stderr
        ), result.stderr
        if doctor_fails:
            assert "ERROR: live doctor on main failed" in result.stderr
            assert "FAIL fake-check: boom" in result.stdout
            assert (
                "pr:land: landed; only the live doctor is red"
                in result.stdout + result.stderr
            )
        if case == "plan-close":
            kept = main / ".planning" / env["PLAN_ID"]
            landing = f"- Landed: PR #1 merged {merged} (plan closed by pr:land)"
            progress = (kept / "progress.md").read_text(encoding="utf-8")
            assert progress.count(landing) == 1, (
                progress,
                result.stdout,
                result.stderr,
            )
            plan_text = (kept / "task_plan.md").read_text(encoding="utf-8")
            assert plan_text.count("**Status:** complete") == 2, plan_text


def _watch_fixture(case, main, feature, bin_dir, env, before, merged, git):
    """Real Git, watcher, Shipkit and land hooks. Only the host services and GitHub are fixtures."""
    assert before != merged
    env["DOTFILES_SYNC_WATCH_LAND"] = "0" if case == "watch-disabled" else "1"
    # Restrict the watcher's process inventory to its real PID. Other gate users may
    # have non-dumpable processes whose /proc links cannot be read. Keep the normal
    # ps fixture for Shipkit and read the watcher's actual cwd via /proc or lsof.
    ps = shutil.which("ps", path=env["PATH"])
    assert ps
    (bin_dir / "ps").write_text(
        "#!/bin/sh\n"
        'if [ "$*" = "-axo pid=,uid=,stat=" ]; then\n'
        '  echo "$PPID $(id -u) S"; exit 0\nfi\n'
        f'exec {shlex.quote(ps)} "$@"\n'
    )
    (bin_dir / "ps").chmod(0o755)
    if sys.platform == "darwin":
        lsof = shutil.which("lsof", path=env["PATH"])
        assert lsof
        (bin_dir / "lsof").write_text(
            f'#!/bin/sh\nexec {shlex.quote(lsof)} -p "$PPID" "$@"\n'
        )
        (bin_dir / "lsof").chmod(0o755)
    node = {
        "number": 1,
        "headRefName": "wt/fixture",
        "headRefOid": merged,
        "state": "MERGED",
        "baseRefName": "main",
        "isCrossRepository": False,
        "mergeCommit": {"oid": merged},
        "commits": {"nodes": [{"commit": {"committedDate": "1970-01-01T00:00:00Z"}}]},
    }
    repo = {
        "nameWithOwner": "ray-manaloto/dotfiles-v2",
        "b0": {"nodes": [node], "pageInfo": {"hasNextPage": False}},
    }
    response = json.dumps({"data": {"repository": repo}})
    scoped = bin_dir / "shipkit-land-gh"
    scoped.write_text(
        '#!/bin/sh\nif [ "$1 $2" = "api graphql" ]; then\n'
        f"  printf '%s\\n' '{response}'; exit 0\nfi\n"
        'exec gh "$@"\n'
    )
    calls = main.parent / "land-calls"
    mise = bin_dir / "mise"
    mise.write_text(
        "#!/bin/sh\n"
        f'if [ "$1 $2" = "which shipkit" ]; then echo "{env["DOTFILES_SHIPKIT_BIN"]}"; exit 0; fi\n'
        'if [ "$3 $4" = "run pr:land" ]; then\n'
        f'  test "$2" = "{main}" && test "$5 $6" = "--pr 1" && test "$#" = 6 || exit 23\n'
        '  test -z "${usage_force_live_tabs:-}${usage_skip_learn_check:-}${HC_TERMINAL_ID:-}${SHIPKIT_LAND_PARENT:-}" || exit 24\n'
        f'  echo land >> "{calls}"\n'
        '  cd "$DOTFILES_CALLER_DIR" || exit 25\n'
        '  export usage_pr="$6"; exec bash "$2/tasks/pr/land"\nfi\n' + mise.read_text()
    )
    state = Path(env["XDG_STATE_HOME"]) / "dotfiles-v2"
    # Run the existing lead path first in the no-op case. No watcher has claimed the PR yet.
    if case == "watch-after-lead":
        subprocess.run(
            ["bash", str(LAND)], cwd=feature, env=env, capture_output=True, check=True
        )
        assert _wait_for_lockstep_receipt(state / "lockstep")["sha"] == merged
        assert not feature.exists()
    start = git("-C", str(main), "rev-parse", "HEAD")
    assert start == (merged if case == "watch-after-lead" else before)
    present = feature.is_dir()
    (state / "lockstep").mkdir(parents=True, exist_ok=True)
    (state / "lockstep/last-success.json").write_text(json.dumps({"sha": merged}))
    # Even a previous observation of this head must retry a formerly occupied worktree.
    (state / "events").mkdir(exist_ok=True)
    (state / "events/sync-watch.json").write_text(json.dumps({"seen_sha": merged}))
    env.update(
        HC_TERMINAL_ID="t2",
        SHIPKIT_LAND_PARENT="t2",
        usage_force_live_tabs="true",
        usage_skip_learn_check="true",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tasks/py/sync_watch.py"),
            "--root",
            str(main),
            "--land-merged",
        ],
        cwd=feature / "tasks" if case == "watch-process" else main,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if present and not feature.exists():
        assert _wait_for_lockstep_receipt(state / "lockstep")["sha"] == merged
    doctor_failed = case == "watch-doctor-fails"
    assert result.returncode == int(doctor_failed), (result.stdout, result.stderr)
    retained = case in {
        "watch-disabled",
        "watch-live",
        "watch-process",
        "watch-no-review",
    }
    end = git("-C", str(main), "rev-parse", "HEAD")
    assert end == (before if retained else merged)
    assert (
        feature.exists()
        == bool(git("-C", str(main), "branch", "--list", "wt/fixture"))
        == retained
    )
    assert (calls.read_text().splitlines() if calls.exists() else []) == (
        ["land"] if case == "watch-land" or doctor_failed else []
    )
    assert not (state / "land/1.json").exists()
    notice = state / "land/1.watch.md"
    assert notice.exists() == (case == "watch-no-review" or doctor_failed)
    if doctor_failed:
        assert "pr:land exited 1" in notice.read_text()
    if retained:
        assert not (main / ".planning").exists()
        if case == "watch-disabled":
            assert (state.parent / "agy-learn/reviews.jsonl").read_text()
        elif case in {"watch-live", "watch-process"}:
            assert "live" in result.stdout
        else:
            assert "Missing current post-task-learn review" in notice.read_text()
            assert not (state.parent / "agy-learn/reviews.jsonl").read_text()
    else:
        kept = main / ".planning/fix-land-test"
        assert (kept / "task_plan.md").read_text().count("**Status:** complete") == 2
        assert (kept / "progress.md").read_text().count("Landed: PR #1") == 1
    sys.stdout.write(
        f"{case} main={start[:10]}->{end[:10]} merged={merged[:10]} worktree={present}->{feature.is_dir()} "
        f"branch={'present' if retained else 'absent'} watcher-lands={int(calls.exists())} notice={notice.exists()} rc={result.returncode}\n"
    )


# The fake mise treats main's .venv as fresh while uv.lock + pyproject.toml match the stamp its last
# `mise deps uv` wrote, mirroring `mise deps uv --explain` (exit 1 when stale).
FAKE_MISE = """#!/bin/sh
echo "$* venv=${VIRTUAL_ENV:-} root=${MISE_PROJECT_ROOT:-}" >> '{log}'
if [ "$1 $2" = "deps uv" ]; then
  cur="$(cat uv.lock pyproject.toml)"
  if [ "$3" = "--explain" ]; then [ "$cur" = "$(cat '{stamp}' 2>/dev/null)" ]; exit $?; fi
  if [ "{sync_fails}" = 1 ]; then echo "uv sync failed: boom"; exit 2; fi
  printf '%s' "$cur" > '{stamp}'; exit 0
fi
if [ "$1 $2" = "doctor project" ]; then echo "0 failed"; fi
exit 0
"""


@pytest.mark.parametrize(
    ("changed", "stamp", "sync_fails", "expect"),
    [
        ("uv.lock", "v1\nv1", False, "synced"),
        ("pyproject.toml", "v1\nv1", False, "synced"),
        ("README.md", "v1\nv1", False, "fresh"),
        # uv.lock reached main earlier (an owner pull, an older land): still resynced.
        ("README.md", "old\nv1", False, "synced"),
        ("uv.lock", "v1\nv1", True, "warned"),
    ],
    ids=["uv-lock", "pyproject", "unrelated", "stale-from-earlier-pull", "sync-fails"],
)
def test_pr_land_syncs_stale_venv(
    tmp_path, changed, stamp, sync_fails, expect, agent_free_ps
):
    origin, main, feature, bin_dir = (
        tmp_path / n for n in ("origin", "main", "feature", "bin")
    )
    bin_dir.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        PATH=os.pathsep.join((str(bin_dir), str(agent_free_ps), env["PATH"])),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_STATE_HOME=str(tmp_path / "state"),
        PLAN_ID="deps-uv-test",
        usage_pr="1",
    )
    env.pop("usage_skip_learn_check", None)
    env.pop("container", None)  # see the first land test (#940)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=f@example.com", *args],
            cwd=tmp_path,
            env=env,
            text=True,
        ).strip()

    git("init", "-q", "-b", "main", str(origin))
    _copy_shipkit_hooks(origin)
    for name in ("uv.lock", "pyproject.toml", "README.md"):
        (origin / name).write_text("v1\n", encoding="utf-8")
    git("-C", str(origin), "add", ".")
    git("-C", str(origin), "commit", "-q", "-m", "Base")
    git("clone", "-q", str(origin), str(main))
    (origin / changed).write_text("v2\n", encoding="utf-8")
    git("-C", str(origin), "commit", "-q", "-am", "Merged PR")
    merged = git("-C", str(origin), "rev-parse", "HEAD")
    git("-C", str(main), "fetch", "-q", "origin")
    git(
        "-C",
        str(main),
        "worktree",
        "add",
        "-q",
        "-b",
        "wt/fixture",
        str(feature),
        "origin/main",
    )

    with (main / ".git/info/exclude").open("a") as exclude:
        exclude.write("\nmise.local.toml\n")
    (feature / "mise.local.toml").write_text('[env]\nPLAN_ID = "deps-uv-test"\n')

    reviews = tmp_path / "state" / "agy-learn" / "reviews.jsonl"
    reviews.parent.mkdir(parents=True)
    reviews.write_text(
        json.dumps(
            {
                "plan_id": env["PLAN_ID"],
                "outcome": "no_new_proposals",
                "timestamp_unix_ns": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    log, stamp_file = tmp_path / "mise.log", tmp_path / "venv.stamp"
    stamp_file.write_text(stamp, encoding="utf-8")
    _write_gh_stub(bin_dir, merged)
    mise = bin_dir / "mise"
    mise.write_text(
        FAKE_MISE.replace("{log}", str(log))
        .replace("{stamp}", str(stamp_file))
        .replace("{sync_fails}", str(int(sync_fails))),
        encoding="utf-8",
    )
    mise.chmod(0o755)
    hc = bin_dir / "hc"
    hc.write_text("#!/bin/sh\nprintf '[]\\n'\n", encoding="utf-8")
    hc.chmod(0o755)
    # A stale caller venv and the worktree's mise project root must not reach the sync.
    env["VIRTUAL_ENV"] = str(tmp_path / "caller" / ".venv")
    env["MISE_PROJECT_ROOT"] = str(feature)

    result = subprocess.run(
        ["bash", str(LAND)],
        cwd=feature,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert git("-C", str(main), "rev-parse", "HEAD") == merged
    calls = log.read_text(encoding="utf-8").splitlines()
    clean = " venv= root="
    assert calls[0] == "deps uv --explain" + clean, calls
    synced_line = "main's .venv was stale; synced it"
    assert ("deps uv" + clean in calls) is (expect != "fresh"), calls
    assert (synced_line in result.stdout) is (expect == "synced"), out
    if expect == "synced":
        assert (
            stamp_file.read_text(encoding="utf-8")
            == (main / "uv.lock").read_text(encoding="utf-8").strip()
            + "\n"
            + (main / "pyproject.toml").read_text(encoding="utf-8").strip()
        )
    if expect == "warned":
        assert (
            "WARNING: could not verify or sync main's .venv; 'mise deps uv' failed (rc 2)"
            in out
        ), out
        assert "uv sync failed: boom" in out, out
        assert "removed worktree fixture" in result.stdout, (
            out
        )  # the land still completes
    # The sync precedes the post-land doctor, so the doctor sees the synced venv.
    doctor = [c for c in calls if c.startswith("doctor project")]
    assert doctor, calls
    assert calls.index("deps uv --explain" + clean) < calls.index(doctor[0]), calls


LAND_POST = LAND.parent / "land-post"


def _run_land_post_dotfiles(
    tmp_path,
    *,
    states,
    branch="main",
    link_into_main=True,
    sticky=False,
    status_cmd="",
    apply_rc=0,
    edits=(),
):
    """Run land-post with a fake `mise` shim; HOME and state are scratch, nothing real is applied."""
    main = tmp_path / "main"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (main / "unix/home/.config/mise", home / ".config", bin_dir):
        d.mkdir(parents=True)
    target = (
        main if link_into_main else tmp_path / "elsewhere"
    ) / "unix/home/.config/mise"
    target.mkdir(parents=True, exist_ok=True)
    (home / ".config/mise").symlink_to(target)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_STATE_HOME=str(tmp_path / "state"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        MISE_DATA_DIR=str(home / "mise-data"),
        MISE_CONFIG_DIR=str(home / "mise-cfg"),
        MISE_STATE_DIR=str(home / "mise-state"),
        SHIPKIT_MAIN_ROOT=str(main),
        SHIPKIT_PLAN_ID="fixture",
    )
    subprocess.run(["git", "init", "-q", "-b", branch, str(main)], check=True, env=env)
    (main / "tasks/pr").mkdir(parents=True)
    (main / "tasks/pr/land-dotfiles").write_bytes(
        (LAND.parent / "land-dotfiles").read_bytes()
    )
    entries = [{"target": f"~/{n}", "state": s} for n, s in states.items()]
    (tmp_path / "status.json").write_text(
        json.dumps({"files": entries, "edits": list(edits), "history": {}}),
        encoding="utf-8",
    )
    clean = json.dumps(
        {"files": [{"target": "~/x", "state": "applied"}], "edits": [], "history": {}}
    )
    log = tmp_path / "mise.log"
    (bin_dir / "mise").write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {log}\n"
        'case "$*" in\n'
        '  *"dot status --json"*)\n'
        f"    {status_cmd}\n"
        f"    if [ -e {tmp_path}/applied ] && [ -z \"{'1' if sticky else ''}\" ]; then printf '%s\\n' '{clean}'\n"
        f"    else cat {tmp_path}/status.json; fi ;;\n"
        f'  *"dot apply"*) touch {tmp_path}/applied; exit {apply_rc} ;;\n'
        '  *"doctor project"*) echo "0 failed" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bin_dir / "mise").chmod(0o755)
    p = subprocess.run(
        ["bash", str(LAND_POST)],
        cwd=main,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return p, [c for c in calls if "dot apply" in c], calls


def test_land_post_applies_dotfiles_only_when_they_differ(tmp_path):
    p, applies, _ = _run_land_post_dotfiles(
        tmp_path, states={".codex/AGENTS.md": "differs", ".zcode/AGENTS.md": "applied"}
    )
    assert p.returncode == 0, p.stderr
    assert applies == ["-C " + str(tmp_path / "home") + " dot apply"]
    assert "dotfiles: APPLIED 1 dotfile entries: ~/.codex/AGENTS.md=differs" in p.stdout


def test_land_post_skips_apply_when_dotfiles_match(tmp_path):
    p, applies, calls = _run_land_post_dotfiles(
        tmp_path, states={".codex/AGENTS.md": "applied"}
    )
    assert p.returncode == 0, p.stderr
    assert applies == []
    assert any("dot status --json" in c for c in calls)
    assert "dotfiles: OK" in p.stdout


def test_land_post_fails_closed_when_dotfiles_still_differ(tmp_path):
    p, applies, _ = _run_land_post_dotfiles(
        tmp_path, states={".hermes/SOUL.md": "differs"}, sticky=True
    )
    assert len(applies) == 1
    assert p.returncode == 1
    assert "still differ after dot apply: ~/.hermes/SOUL.md=differs" in p.stderr


def test_land_post_names_drifted_edits_by_path_and_kind(tmp_path):
    # `mise dot status --json` gives edits[] entries `path` and `edit`, not `target`; the message once read "None=differs".
    p, applies, _ = _run_land_post_dotfiles(
        tmp_path,
        states={},
        edits=[
            {
                "path": "~/.claude/settings.json",
                "edit": "merge:common",
                "state": "differs",
            }
        ],
        sticky=True,
    )
    assert len(applies) == 1
    assert p.returncode == 1
    assert (
        "still differ after dot apply: ~/.claude/settings.json (merge:common)=differs"
        in p.stderr
    )
    assert "None=" not in p.stderr


@pytest.mark.parametrize(
    ("branch", "link_into_main"), [("wt/other", True), ("main", False)]
)
def test_land_post_never_applies_off_main_or_foreign_config(
    tmp_path, branch, link_into_main
):
    p, applies, calls = _run_land_post_dotfiles(
        tmp_path,
        states={".codex/AGENTS.md": "differs"},
        branch=branch,
        link_into_main=link_into_main,
    )
    assert p.returncode == 0, p.stderr
    assert applies == []
    assert not any("dot status" in c for c in calls)
    assert "dotfiles: SKIP" in p.stdout


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"status_cmd": "echo boom >&2; exit 1"}, "dot status failed (rc 1)"),
        ({"status_cmd": "echo not-json; exit 0"}, "could not verify dotfiles"),
        ({"apply_rc": 3}, "dot apply failed (rc 3)"),
    ],
    ids=["status-fails", "status-garbage", "apply-fails"],
)
def test_land_post_fails_closed_on_dot_command_errors(tmp_path, kwargs, needle):
    p, _, _ = _run_land_post_dotfiles(
        tmp_path, states={".codex/AGENTS.md": "differs"}, **kwargs
    )
    assert p.returncode == 1
    assert "ERROR: dotfiles not in sync" in p.stderr
    assert needle in p.stderr


def test_land_post_warns_but_does_not_fail_or_apply_for_source_missing(tmp_path):
    p, applies, _ = _run_land_post_dotfiles(
        tmp_path, states={".codex/AGENTS.md": "source_missing", ".x": "applied"}
    )
    assert p.returncode == 0, p.stderr
    assert applies == []
    assert "WARNING: dotfile source missing" in p.stderr
    assert "~/.codex/AGENTS.md=source_missing" in p.stderr


def test_shipkit_land_gh_resolves_gh_without_mise_data_dir_in_minimal_helper_env(
    tmp_path: Path,
) -> None:
    """Contract: shipkit runs shipkit-land-gh with an allowlist that drops MISE_DATA_DIR.
    In a container guest with /opt/mise/installs (and/or /etc/profile.d/dotfiles-v2-env.sh),
    shipkit-land-gh must resolve gh and fnox without inherited MISE_DATA_DIR."""
    helper_src = REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"
    home = tmp_path / "home"
    land_cfg = home / ".config/fnox/land/guest-linux.toml"
    land_cfg.parent.mkdir(parents=True)
    land_cfg.write_text("[providers]\n", encoding="utf-8")

    guest_mise = tmp_path / "opt/mise"
    gh_bin = guest_mise / "installs/github-cli/2.106.1/bin/gh"
    gh_bin.parent.mkdir(parents=True)
    gh_bin.write_text('#!/bin/sh\nprintf \'{"name":"kb"}\\n\'\n', encoding="utf-8")
    gh_bin.chmod(0o755)
    fnox_bin = guest_mise / "installs/fnox/1.51.0/fnox"
    fnox_bin.parent.mkdir(parents=True)
    fnox_bin.write_text(
        "#!/bin/sh\n"
        "seen_no_daemon=0\n"
        "seen_proxy=0\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--no-daemon" ] && [ "$seen_proxy" -eq 0 ]; then seen_no_daemon=1; fi\n'
        '  if [ "$1" = "proxy" ]; then seen_proxy=1; fi\n'
        '  if [ "$1" = "--" ]; then\n'
        '    test "$seen_no_daemon" -eq 1 || exit 3\n'
        "    shift\n"
        '    exec "$@"\n'
        "  fi\n"
        "  shift\n"
        "done\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fnox_bin.chmod(0o755)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_mise = bindir / "mise"
    fake_mise.write_text(
        "#!/bin/sh\n"
        f'if [ "${{MISE_DATA_DIR:-}}" != "{guest_mise}" ]; then\n'
        '  echo "mise ERROR github-cli is not installed" >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$3 $4 $5" = "which --tool github-cli" ]; then\n'
        f'  printf "%s\\n" "{gh_bin}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$3 $4 $5" = "which --tool fnox" ]; then\n'
        f'  printf "%s\\n" "{fnox_bin}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)

    secrets = tmp_path / "run-agent-secrets"
    secrets.mkdir()
    (secrets / "gh-token.env").write_text("GH_TOKEN=fixture\n", encoding="utf-8")
    env_file = tmp_path / "dotfiles-v2-env.sh"
    env_file.write_text(f"export MISE_DATA_DIR={guest_mise}\n", encoding="utf-8")

    minimal_env = {
        "HOME": str(home),
        "LOGNAME": "dev",
        "MISE_ENV": "container",
        "PATH": f"{bindir}:/usr/bin:/bin",
        "PLAN_ID": "test-plan",
        "PWD": str(tmp_path),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "container": "docker",
    }

    def run_contract(
        use_env_file: bool, has_installs: bool, pass_guest_mise: bool
    ) -> subprocess.CompletedProcess[str]:
        installs_dir = guest_mise / "installs"
        renamed = guest_mise / "installs.hidden"
        if has_installs and renamed.exists():
            renamed.rename(installs_dir)
        elif not has_installs and installs_dir.exists():
            installs_dir.rename(renamed)
        mise_data_arg = (
            guest_mise if pass_guest_mise else (tmp_path / "absent-opt-mise")
        )
        script = (
            "import os, runpy, sys\n"
            "from pathlib import Path\n"
            f"ns = runpy.run_path({str(helper_src)!r}, run_name='under_test')\n"
            "g = ns['main'].__globals__\n"
            "g['profile'] = lambda: 'guest-linux'\n"
            f"g['GUEST_MISE_DATA'] = Path({str(mise_data_arg)!r})\n"
            f"g['CONTAINER_ENV_FILE'] = Path({str(env_file if use_env_file else tmp_path / 'absent.sh')!r})\n"
            "sys.argv = ['shipkit-land-gh', 'repo', 'view', '--json', 'name']\n"
            "raise SystemExit(ns['main']())\n"
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", script],
            cwd=tmp_path,
            env=minimal_env,
            capture_output=True,
            text=True,
            check=False,
        )

    import ast

    ast.parse(helper_src.read_text(encoding="utf-8"), feature_version=(3, 9))

    # Case 1: resolves via CONTAINER_ENV_FILE alone (GUEST_MISE_DATA absent, MISE_DATA_DIR unset)
    p1 = run_contract(use_env_file=True, has_installs=True, pass_guest_mise=False)
    assert p1.returncode == 0, p1.stderr
    assert json.loads(p1.stdout) == {"name": "kb"}

    # Case 2: resolves via GUEST_MISE_DATA/installs layout even without CONTAINER_ENV_FILE
    p2 = run_contract(use_env_file=False, has_installs=True, pass_guest_mise=True)
    assert p2.returncode == 0, p2.stderr
    assert json.loads(p2.stdout) == {"name": "kb"}

    # Case 3: without MISE_DATA_DIR and without guest /opt/mise/installs layout, fails closed
    p3 = run_contract(use_env_file=False, has_installs=False, pass_guest_mise=True)
    assert p3.returncode != 0


def test_shipkit_land_gh_prints_mise_data_dir_for_the_gh_wrapper(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guest gh wrapper (git credential helper) reuses this restore logic: the flag prints only the directory."""
    ns = runpy.run_path(
        str(REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"), run_name="under_test"
    )
    main = ns["main"]
    monkeypatch.setattr(sys, "argv", ["shipkit-land-gh", ns["PRINT_MISE_DATA_DIR"]])
    monkeypatch.setenv("MISE_DATA_DIR", "/opt/mise")
    assert main() == 0
    assert capsys.readouterr().out == "/opt/mise\n"
    monkeypatch.delenv("MISE_DATA_DIR")
    monkeypatch.setitem(main.__globals__, "ensure_guest_mise_env", lambda: None)
    assert main() == 1
    assert capsys.readouterr().out == ""


def test_shipkit_land_gh_resolve_fnox_falls_back_when_mise_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When mise is not executable (FileNotFoundError / OSError), resolve_fnox falls back to PATH."""
    import runpy

    ns = runpy.run_path(
        str(REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"), run_name="under_test"
    )
    resolve_fn = ns["resolve_fnox"]
    g = resolve_fn.__globals__

    def _missing_mise(*args: str) -> str:
        raise FileNotFoundError("mise not found")

    fake_fnox = tmp_path / "fnox"
    fake_fnox.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_fnox.chmod(0o755)
    monkeypatch.setitem(g, "command", _missing_mise)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert resolve_fn() == str(fake_fnox)


def test_shipkit_land_gh_passes_no_daemon_to_fnox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rotating mounted gh-token.env leases must pass --no-daemon to fnox proxy run."""
    ns = runpy.run_path(
        str(REPO_ROOT / "unix/home/.local/bin/shipkit-land-gh"), run_name="under_test"
    )
    g = ns["main"].__globals__
    home = tmp_path / "home"
    land_cfg = home / ".config/fnox/land/guest-linux.toml"
    land_cfg.parent.mkdir(parents=True)
    land_cfg.write_text("[daemon]\nenabled = false\n", encoding="utf-8")

    captured: list[list[str]] = []

    def _fake_command(*args: str) -> str:
        return "/opt/mise/gh" if "github-cli" in args else "/opt/mise/fnox"

    def _fake_run(cmd: list[str], **_kwargs: object) -> types.SimpleNamespace:
        captured.append(list(cmd))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setitem(g, "profile", lambda: "guest-linux")
    monkeypatch.setitem(g, "command", _fake_command)
    monkeypatch.setitem(g, "resolve_fnox", lambda: "/opt/mise/fnox")
    monkeypatch.setattr(g["subprocess"], "run", _fake_run)
    monkeypatch.setattr(sys, "argv", ["shipkit-land-gh", "repo", "view"])

    assert ns["main"]() == 0
    assert captured == [
        [
            "/opt/mise/fnox",
            "--non-interactive",
            "--no-daemon",
            "-c",
            str(land_cfg),
            "-P",
            "agents",
            "--no-defaults",
            "proxy",
            "run",
            "--",
            "/opt/mise/gh",
            "repo",
            "view",
        ]
    ]


def _land_dotfiles_strict(
    tmp_path, status: object, *, mode="--check", mise_cmd='cat "$STATUS_JSON"'
) -> subprocess.CompletedProcess:
    """Run the strict helper against a fake mise. Nothing real is read or applied."""
    main, home, bin_dir = tmp_path / "main", tmp_path / "home", tmp_path / "bin"
    for d in (main / "unix/home/.config/mise", home / ".config", bin_dir):
        d.mkdir(parents=True)
    (home / ".config/mise").symlink_to(main / "unix/home/.config/mise")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        STATUS_JSON=str(tmp_path / "status.json"),
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True, env=env)
    (tmp_path / "status.json").write_text(json.dumps(status), encoding="utf-8")
    shim = bin_dir / "mise"
    shim.write_text(f"#!/bin/sh\n{mise_cmd}\n")
    shim.chmod(0o755)
    return subprocess.run(
        ["bash", str(LAND.parent / "land-dotfiles"), mode, "--strict", str(main)],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    )


@pytest.mark.parametrize("mode", ["--check", "--apply"])
def test_failed_dot_status_cannot_report_success(tmp_path, mode) -> None:
    proc = _land_dotfiles_strict(
        tmp_path, {}, mode=mode, mise_cmd='printf "broken\\nOK tail\\n" >&2; exit 1'
    )
    assert proc.returncode == 1
    assert "dot status failed (rc 1)" in proc.stderr
    assert "OK tail" in proc.stderr and not proc.stdout


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"files": None, "edits": None},
        {"files": [], "edits": []},
        {"files": [{"target": "~/.a", "state": "applied"}], "edits": {}},
        {"files": [None]},
        {"files": [{"target": "~/.a", "state": ""}]},
        [],
    ],
)
def test_strict_dotfiles_requires_inventory(tmp_path, status) -> None:
    proc = _land_dotfiles_strict(tmp_path, status)
    assert proc.returncode == 1
    assert "inventory" in proc.stderr and "dot status --json" in proc.stderr
    assert "dot apply" not in proc.stderr


def test_strict_dotfiles_rechecks_inventory_after_apply(tmp_path) -> None:
    proc = _land_dotfiles_strict(
        tmp_path,
        {"files": [{"target": "~/.a", "state": "missing"}]},
        mode="--apply",
        mise_cmd='if [ "$4" = apply ]; then echo "{}" > "$STATUS_JSON"; else cat "$STATUS_JSON"; fi',
    )
    assert proc.returncode == 1 and "inventory" in proc.stderr
    assert "APPLIED" not in proc.stdout


def test_strict_dotfiles_accepts_edits_alone(tmp_path) -> None:
    status = {"edits": [{"path": "~/.a", "state": "applied"}]}
    proc = _land_dotfiles_strict(tmp_path, status)
    assert proc.returncode == 0, proc.stderr


def test_strict_dotfiles_check_is_an_allowlist_and_fails_on_orphans(tmp_path) -> None:
    """A rollout-blocking strict check passes only known-healthy states; an unknown state or an orphan fails."""
    ok = {
        "files": [
            {"target": "~/.a", "state": "applied"},
            {"target": "~/.b", "state": "absent"},
        ],
        "edits": [],
    }
    assert _land_dotfiles_strict(tmp_path / "ok", ok).returncode == 0
    unknown = {"files": [{"target": "~/.a", "state": "would_remove"}], "edits": []}
    proc = _land_dotfiles_strict(tmp_path / "unknown", unknown)
    assert proc.returncode == 1 and "~/.a=would_remove" in proc.stderr + proc.stdout
    orphan = {
        "files": [{"target": "~/.a", "state": "applied"}],
        "edits": [],
        "orphaned": [{"target": "~/.old"}],
    }
    proc = _land_dotfiles_strict(tmp_path / "orphan", orphan)
    assert proc.returncode == 1 and "~/.old=orphaned" in proc.stderr + proc.stdout
    assert (
        "dot apply --prune" in proc.stderr + proc.stdout
    )  # dot apply alone never clears an orphan
    stateless = {"files": [{"target": "~/.a"}], "edits": []}
    assert (
        _land_dotfiles_strict(tmp_path / "stateless", stateless).returncode == 1
    )  # fail closed


def _prep_land_post_env(
    tmp_path: Path, *, mise_body: str | None
) -> tuple[Path, Path, dict[str, str]]:
    """Build a scratch main checkout and environment for exercising land-post's dep runner."""
    main = tmp_path / "main"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (main / "tasks/pr", home / ".config", bin_dir):
        d.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        XDG_STATE_HOME=str(tmp_path / "state"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        MISE_DATA_DIR=str(home / "mise-data"),
        MISE_CONFIG_DIR=str(home / "mise-cfg"),
        MISE_STATE_DIR=str(home / "mise-state"),
        SHIPKIT_MAIN_ROOT=str(main),
        SHIPKIT_PLAN_ID="fixture",
        VIRTUAL_ENV=str(tmp_path / "caller-venv"),
        DOTFILES_DOCTOR_SCOPE="repo",
        MISE_PROJECT_ROOT=str(tmp_path / "caller-root"),
        MISE_CONFIG_ROOT=str(tmp_path / "caller-cfg"),
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True, env=env)
    (main / "tasks/pr/land-dotfiles").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    (main / "tasks/pr/land-dotfiles").chmod(0o755)
    (main / "tasks/py").mkdir(parents=True)
    (main / "tasks/py/plan_close.py").write_text(
        "import sys; sys.exit(0)\n", encoding="utf-8"
    )
    (main / "tasks/py/doctor_checks.py").write_text(
        "import sys; sys.exit(0)\n", encoding="utf-8"
    )
    if mise_body is not None:
        mise = bin_dir / "mise"
        mise.write_text("#!/bin/sh\n" + mise_body, encoding="utf-8")
        mise.chmod(0o755)
    return main, bin_dir, env


def test_land_post_deps_order_env_failures_and_continuation(tmp_path: Path) -> None:
    """Failed uv still runs bun; failed bun warns with one-line detail; env/cwd/stdin stay clean."""
    log = tmp_path / "mise.log"
    mise_body = f"""
if [ "$1" = "deps" ]; then
  stdin_bytes=$(wc -c | tr -d ' ')
  printf '%s|cwd=%s|yes=%s|data=%s|venv=%s|scope=%s|proot=%s|croot=%s|stdin=%s\\n' \\
    "$*" "$PWD" "${{MISE_YES:-}}" "${{MISE_DATA_DIR:-}}" "${{VIRTUAL_ENV:-}}" \\
    "${{DOTFILES_DOCTOR_SCOPE:-}}" "${{MISE_PROJECT_ROOT:-}}" "${{MISE_CONFIG_ROOT:-}}" "$stdin_bytes" >> '{log}'
  if [ "$2 $3" = "uv --explain" ]; then exit 1; fi
  if [ "$2" = "uv" ]; then printf 'uv first noise\\nuv tail error\\n'; exit 2; fi
  if [ "$2" = "bun" ]; then printf 'bun first noise\\nbun tail error\\n'; exit 3; fi
fi
exit 0
"""
    main, _, env = _prep_land_post_env(tmp_path, mise_body=mise_body)
    proc = subprocess.run(
        ["bash", str(LAND_POST)],
        cwd=tmp_path,
        env=env,
        input="caller-stdin-should-not-reach-mise\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    entries = log.read_text(encoding="utf-8").splitlines()
    assert [e.split("|", 1)[0] for e in entries] == [
        "deps uv --explain",
        "deps uv",
        "deps bun",
    ]
    expected_ctx = (
        f"cwd={main.resolve()}|yes=1|data={env['MISE_DATA_DIR']}"
        "|venv=|scope=|proot=|croot=|stdin=0"
    )
    assert all(e.split("|", 1)[1] == expected_ctx for e in entries), entries
    assert (
        "WARNING: could not verify or sync main's .venv; 'mise deps uv' failed (rc 2): uv tail error"
        in proc.stderr
    )
    assert "uv first noise" not in proc.stderr
    assert "WARNING: 'mise deps bun' failed (rc 3): bun tail error" in proc.stderr
    assert "bun first noise" not in proc.stderr


def test_land_post_deps_handles_missing_mise_without_extra_attempt(
    tmp_path: Path,
) -> None:
    """Missing mise on PATH produces bounded rc 124 warnings for both uv and bun and continues."""
    main, bin_dir, env = _prep_land_post_env(tmp_path, mise_body=None)
    # Build a minimal PATH without `mise` while retaining real binaries (never a mise shim for python3).
    (bin_dir / "python3").symlink_to(Path(sys.executable).resolve())
    for tool in ("bash", "sh", "env", "readlink", "git"):
        resolved = shutil.which(tool)
        assert resolved, f"missing {tool}"
        (bin_dir / tool).symlink_to(resolved)
    env["PATH"] = str(bin_dir)
    proc = subprocess.run(
        ["bash", str(LAND_POST)],
        cwd=main,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (
        "WARNING: could not verify or sync main's .venv; 'mise deps uv' failed (rc 124): did not complete:"
        in proc.stderr
    )
    assert "WARNING: 'mise deps bun' failed (rc 124): did not complete:" in proc.stderr


def test_land_post_deps_timeout_kills_term_resistant_child_after_leader_exits(
    tmp_path: Path,
) -> None:
    """Explain timeout skips extra uv attempt; bun timeout SIGKILLs a TERM-resistant orphan holding stdout."""
    script = tmp_path / "land-post-fast"
    text = LAND_POST.read_text(encoding="utf-8")
    for literal in ("timeout=300", "timeout=60", "grace=5.0"):
        assert literal in text, f"missing expected literal {literal} in land-post"
    patched = (
        text.replace("timeout=300", "timeout=1.0")
        .replace("timeout=60", "timeout=1.0")
        .replace("grace=5.0", "grace=0.3")
    )
    script.write_text(patched, encoding="utf-8")
    script.chmod(0o755)

    log = tmp_path / "calls.log"
    child_pid_file = tmp_path / "orphan.pid"
    mise_body = f"""
if [ "$1" = "deps" ]; then
  printf '%s\\n' "$*" >> '{log}'
  if [ "$2 $3" = "uv --explain" ]; then
    exec sleep 30
  fi
  if [ "$2" = "bun" ]; then
    # Wait until the TERM-resistant child installs its trap and writes its PID atomically, then let the leader exit first.
    sh -c 'trap "" TERM; printf "%s\\n" "$$" > "$1.tmp" && mv "$1.tmp" "$1"; exec sleep 30' sh '{child_pid_file}' &
    i=0
    while [ ! -f '{child_pid_file}' ] && [ "$i" -lt 40 ]; do
      sleep 0.05
      i=$((i + 1))
    done
    exit 0
  fi
fi
exit 0
"""
    main, _, env = _prep_land_post_env(tmp_path, mise_body=mise_body)
    try:
        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(script)],
            cwd=main,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        elapsed = time.monotonic() - started
        assert proc.returncode == 0, proc.stderr
        assert elapsed < 10.0, f"unbounded wait: {elapsed:.2f}s"
        calls = log.read_text(encoding="utf-8").splitlines()
        # Explain timeout must not trigger a second `deps uv` call, and `deps bun` still runs.
        assert calls == ["deps uv --explain", "deps bun"], calls
        assert "'mise deps uv' failed (rc 124): did not complete:" in proc.stderr
        assert "'mise deps bun' failed (rc 124): did not complete:" in proc.stderr
        assert child_pid_file.is_file()
        orphan_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        # The new parent may not have reaped the killed child yet.
        assert_gone(orphan_pid)
    except BaseException:
        if child_pid_file.is_file():
            raw = child_pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                with contextlib.suppress(OSError):
                    os.kill(int(raw), 9)
        raise


@pytest.mark.parametrize(("ostype", "purges"), [("darwin27", 1), ("linux-gnu", 0)])
def test_land_after_purges_the_trash_on_the_mac_only_and_never_fails_for_it(
    tmp_path: Path, ostype: str, purges: int
) -> None:
    main = tmp_path / "main"
    (main / "tasks/py").mkdir(parents=True)
    (main / "tasks/py/mise_host_floor.py").write_text("", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "mise.log"
    (bin_dir / "mise").write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {log}\n"
        'case "$*" in *trash_retention*) exit 1 ;; esac\n',
        encoding="utf-8",
    )
    (bin_dir / "mise").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "OSTYPE": ostype,
    }
    done = subprocess.run(
        ["bash", str(LAND.parent / "land-after"), str(main), "--sync-only"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = [c for c in log.read_text().splitlines() if "trash_retention" in c]
    assert len(calls) == purges, done.stderr
    if purges:
        assert calls[0].endswith("trash_retention.py --apply --trash-only --if-due")
        assert "the Trash purge failed" in done.stderr
    # --sync-only ends non-zero here only because this fixture has no lock-step script.
    assert "missing" in done.stderr
