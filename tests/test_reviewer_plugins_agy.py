"""agy plugins must install on a signed-out host, where `name@marketplace` is `unknown marketplace`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
MISE = ROOT / "unix/home/.config/mise"


def _lib():
    spec = importlib.util.spec_from_file_location(
        "reviewer_plugins_agy_under_test", MISE / "lib/reviewer_plugins.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("system", "env", "should_restart"),
    [("macos", "host", True), ("linux", "container", False), ("macos", "vm", False)],
)
def test_partial_plugin_sync_runs_restart_and_preserves_failure(
    monkeypatch, system, env, should_restart
) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_platform", lambda _: {"os": system, "env": env})
    monkeypatch.setattr(lib, "load_manifest", lambda: {})
    monkeypatch.setattr(
        lib,
        "sync",
        lambda *args, **kwargs: [
            "codex plugin add sample: rc=0",
            f"{lib.FAIL}unrelated harness failed",
        ],
    )
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return lib.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(lib.subprocess, "run", run)
    assert lib.main(["sync"]) == 1
    expected = ["mise", "run", "-q", "codex:restart-stale", "--plugin-changed"]
    assert calls == ([expected] if should_restart else [])


def _zip(path: Path, members: dict[str, str]) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in members.items():
            zf.writestr(name, body)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_agy(tmp_path: Path) -> Path:
    """Signed-out agy: marketplace ids fail, a directory install records its manifest."""
    agy = tmp_path / "agy"
    agy.write_text(
        "#!/bin/sh\n"
        'case "$3" in\n'
        '  *@*) echo "Error: unknown marketplace: x" >&2; exit 1;;\n'
        f'  *) cp "$3/plugin.json" "{tmp_path}/installed.json";;\n'
        "esac\n",
        encoding="utf-8",
    )
    agy.chmod(0o755)
    return agy


def test_manifest_agy_targets_are_signed_out_installable() -> None:
    lib = _lib()
    manifest = lib.load_manifest(MISE / "assets/reviewer-plugins.json")
    for name, target in manifest["agy"]["plugins"].items():
        assert lib.agy_target_errors(name, target) == [], name


@pytest.mark.parametrize(
    "target",
    [
        "chrome-devtools-plugin@antigravity-plugins-official",
        {"archive": "http://example.test/p.zip", "sha256": "0" * 64},
        {"archive": "https://example.test/p.zip", "sha256": "abc"},
    ],
)
def test_marketplace_ids_and_unpinned_archives_are_rejected(target) -> None:
    assert _lib().agy_target_errors("p", target)


def test_archive_install_verifies_sha_and_installs_from_directory(tmp_path) -> None:
    lib = _lib()
    src = tmp_path / "p.zip"
    digest = _zip(src, {"plugin.json": json.dumps({"name": "p"})})
    work = tmp_path / "work"
    work.mkdir()
    rc, out = lib.agy_install_archive(
        str(_fake_agy(tmp_path)), src.as_uri(), digest, work
    )
    assert (rc, out) == (0, ""), out
    assert json.loads((tmp_path / "installed.json").read_text())["name"] == "p"


def test_archive_install_refuses_sha_mismatch_and_traversal(tmp_path) -> None:
    lib = _lib()
    agy = str(_fake_agy(tmp_path))
    good = tmp_path / "good.zip"
    _zip(good, {"plugin.json": "{}"})
    work = tmp_path / "w1"
    work.mkdir()
    rc, out = lib.agy_install_archive(agy, good.as_uri(), "0" * 64, work)
    assert rc != 0 and "sha256 mismatch" in out
    evil = tmp_path / "evil.zip"
    digest = _zip(evil, {"../escape.txt": "x"})
    work = tmp_path / "w2"
    work.mkdir()
    rc, out = lib.agy_install_archive(agy, evil.as_uri(), digest, work)
    assert rc != 0 and "unsafe archive member" in out
    assert not (tmp_path / "escape.txt").exists()


def test_archive_install_failures_never_raise(tmp_path, monkeypatch) -> None:
    """An IncompleteRead-style error must come back as rc!=0 so sync() keeps going."""
    import http.client

    lib = _lib()

    def boom(*_a, **_k):
        raise http.client.IncompleteRead(b"abc", 997)

    monkeypatch.setattr(lib.urllib.request, "urlopen", boom)
    rc, out = lib.agy_install_archive(
        "agy", "https://example.test/p.zip", "0" * 64, tmp_path
    )
    assert rc != 0 and "download failed" in out
    monkeypatch.undo()
    bad = tmp_path / "bad.zip"
    digest = _zip(bad, {"plugin.json": "{}"})
    bad.write_bytes(bad.read_bytes()[:-30])  # corrupt central directory
    bad_digest = hashlib.sha256(bad.read_bytes()).hexdigest()
    assert digest != bad_digest
    rc, out = lib.agy_install_archive("agy", bad.as_uri(), bad_digest, tmp_path)
    assert rc != 0 and "extract failed" in out


def _stub_agy_only(lib, monkeypatch, runs: list[list[str]], state) -> None:
    monkeypatch.setattr(
        lib, "_bin", lambda name, home: "agy" if name == "agy" else None
    )
    monkeypatch.setattr(lib, "_json", state)

    def fake_run(argv, timeout=180):
        runs.append(list(argv))
        return 0, ""

    monkeypatch.setattr(lib, "_run", fake_run)


@pytest.mark.parametrize(
    "target",
    [
        {"archive": "https://example.test/p.zip"},
        {"archive": "https://example.test/p.zip", "sha256": "abc"},
        {"sha256": "0" * 64},
    ],
)
def test_sync_rejects_malformed_agy_archive_instead_of_stringifying_it(
    tmp_path, monkeypatch, target
) -> None:
    """#271 F1: a bad archive object must FAIL with the manifest error, never reach `agy plugin install <dict>`."""
    lib = _lib()
    runs: list[list[str]] = []
    _stub_agy_only(lib, monkeypatch, runs, lambda argv: [])
    log = lib.sync({"agy": {"plugins": {"p": target}}}, tmp_path)
    assert lib.sync_failed(log), log
    assert any("archive needs an https url" in ln for ln in log), log
    assert not [r for r in runs if "install" in r], runs


def test_sync_replaces_a_plugin_imported_from_claude(tmp_path, monkeypatch) -> None:
    lib = _lib()
    runs: list[list[str]] = []
    rows = [{"name": n, "source": "claude-code"} for n in ("egm", "skills")]
    _stub_agy_only(lib, monkeypatch, runs, lambda argv: rows)
    url = "https://github.com/o/r"
    lib.sync({"agy": {"plugins": {"egm": url, "skills": url}}}, tmp_path)
    assert [r[2] for r in runs] == ["install", "uninstall", "install"]


def test_unreadable_state_fails_the_harness_instead_of_reinstalling(
    tmp_path, monkeypatch
) -> None:
    """A failed `plugin list` used to read as 'nothing installed' and re-run every install."""
    lib = _lib()
    runs: list[list[str]] = []

    def boom(argv):
        raise lib.StateError("agy plugin list failed: rc=1")

    _stub_agy_only(lib, monkeypatch, runs, boom)
    target = "https://github.com/ray-manaloto/skills"
    log = lib.sync({"agy": {"plugins": {"skills": target}}}, tmp_path)
    assert lib.sync_failed(log), log
    assert any("cannot read agy plugin state" in ln for ln in log), log
    assert not [r for r in runs if "install" in r], runs
    errs = lib.check({"agy": {"plugins": {"skills": target}}}, tmp_path)
    assert any("cannot read agy plugin state" in e for e in errs), errs


@pytest.mark.parametrize("payload", [None, {"error": "x"}, "oops"])
def test_wrong_shape_claude_state_is_an_error_not_empty_state(
    monkeypatch, payload
) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_json", lambda argv: payload)
    with pytest.raises(lib.StateError):
        lib.claude_state("claude")


@pytest.mark.parametrize("payload", [None, [], {"installed": "x"}])
def test_wrong_shape_codex_state_is_an_error(monkeypatch, payload) -> None:
    lib = _lib()

    def fake(argv, **_):
        return {"marketplaces": []} if "marketplace" in argv else payload

    monkeypatch.setattr(lib, "_json", fake)
    with pytest.raises(lib.StateError):
        lib.codex_state("codex")


def test_codex_state_requires_the_installed_key(monkeypatch) -> None:
    lib = _lib()

    def fake(argv, **_):
        return {"marketplaces": []} if "marketplace" in argv else {}

    monkeypatch.setattr(lib, "_json", fake)
    with pytest.raises(lib.StateError):
        lib.codex_state("codex")


def _codex_fake(lib, failures):
    def fake(argv, **_):
        if "marketplace" in argv:
            return {"marketplaces": [{"name": "local-mp"}]}
        mp = argv[argv.index("-m") + 1]
        if mp in failures:
            raise lib.StateError(failures[mp])
        return {"installed": []}

    return fake


AUTH = "codex plugin list failed: rc=1 Error: chatgpt authentication required"


def test_codex_state_tolerates_unauthenticated_remote_catalog(monkeypatch) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_json", _codex_fake(lib, {"openai-curated-remote": AUTH}))
    assert lib.codex_state("codex") == (
        set(),
        {"local-mp"},
        {"openai-curated-remote": lib.SIGNIN},
    )


def test_codex_state_keeps_other_remote_failures_fatal(monkeypatch) -> None:
    lib = _lib()
    monkeypatch.setattr(
        lib,
        "_json",
        _codex_fake(lib, {"openai-curated-remote": "codex plugin list failed: rc=2"}),
    )
    with pytest.raises(lib.StateError):
        lib.codex_state("codex")


def test_codex_state_keeps_auth_failure_on_a_local_marketplace_fatal(
    monkeypatch,
) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_json", _codex_fake(lib, {"local-mp": AUTH}))
    with pytest.raises(lib.StateError):
        lib.codex_state("codex")


def _sync_codex_with_add_result(
    monkeypatch, pid: str, rc: int, out: str
) -> tuple[Any, list[str]]:
    lib = _lib()
    monkeypatch.setattr(lib, "_run", lambda argv: (rc, out))
    monkeypatch.setattr(lib, "_marketplaces", lambda spec, host: {})
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)
    return lib, lib._sync_codex({"plugins": [pid]}, {}, "codex", (set(), set(), {}))


def test_sync_codex_skips_remote_install_needing_a_chatgpt_sign_in(
    monkeypatch,
) -> None:
    lib, log = _sync_codex_with_add_result(
        monkeypatch,
        "coderabbit@openai-curated-remote",
        1,
        "Error: chatgpt authentication required for remote plugin catalog",
    )
    assert not lib.sync_failed(log), log
    assert any(ln.startswith("SKIP:") for ln in log), log


@pytest.mark.parametrize(
    ("pid", "out"),
    [
        ("coderabbit@openai-curated-remote", "Error: boom"),
        ("p@local-mp", "Error: chatgpt authentication required"),
    ],
)
def test_sync_codex_still_fails_other_install_errors(monkeypatch, pid, out) -> None:
    lib, log = _sync_codex_with_add_result(monkeypatch, pid, 1, out)
    assert lib.sync_failed(log), log


def _check_codex(lib, monkeypatch, tmp_path, blocked: dict[str, str]) -> list[str]:
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, home: {"codex": "codex"})
    monkeypatch.setattr(
        lib, "_read_states", lambda bins, **_kw: {"codex": (set(), set(), blocked)}
    )
    monkeypatch.setattr(lib, "_marketplaces", lambda spec, host: {})
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)
    return lib.check(
        {"codex": {"plugins": ["coderabbit@openai-curated-remote"]}},
        tmp_path,
        plugins_only=True,
    )


@pytest.mark.parametrize("signin", [True, False])
def test_check_does_not_call_a_signin_blocked_remote_plugin_missing(
    monkeypatch, tmp_path, signin
) -> None:
    lib = _lib()

    def no_requery(*a, **k):
        raise AssertionError("check must not re-query a catalog per plugin")

    monkeypatch.setattr(lib, "_json", no_requery)
    blocked = {"openai-curated-remote": lib.SIGNIN} if signin else {}
    errs = _check_codex(lib, monkeypatch, tmp_path, blocked)
    assert any("missing/disabled" in e for e in errs) is (not signin), errs


def test_check_still_reports_a_plugin_from_an_unblocked_marketplace(
    monkeypatch, tmp_path
) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, home: {"codex": "codex"})
    monkeypatch.setattr(
        lib,
        "_read_states",
        lambda bins, **_kw: {
            "codex": (set(), set(), {"openai-curated-remote": lib.SIGNIN})
        },
    )
    monkeypatch.setattr(lib, "_marketplaces", lambda spec, host: {})
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)
    errs = lib.check(
        {"codex": {"plugins": ["p@local-mp", "q@openai-curated-remote"]}},
        tmp_path,
        plugins_only=True,
    )
    assert errs == ["codex plugin missing/disabled: p@local-mp"], errs


REMOTE_PID = "coderabbit@openai-curated-remote"


def _timeout_subprocess(lib, calls: list[list[str]], *, timeout_on: str):
    """subprocess.run fake: `plugin list -m <timeout_on>` times out like the stale-cache VM read."""

    def run(argv, **kwargs):
        calls.append(list(argv))
        if argv[1:4] == ["plugin", "marketplace", "list"]:
            out = json.dumps({"marketplaces": [{"name": "local-mp"}]})
        elif argv[1:3] == ["plugin", "list"]:
            if argv[argv.index("-m") + 1] == timeout_on:
                raise lib.subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            out = json.dumps({"installed": [{"pluginId": "p@local-mp"}]})
        else:
            out = ""
        return lib.subprocess.CompletedProcess(argv, 0, out, "")

    return run


def _codex_only(lib, monkeypatch, plugins: list[str], home: Path | None = None) -> None:
    if home is not None:
        monkeypatch.setattr(lib.Path, "home", classmethod(lambda cls: home))
        monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(lib, "_platform", lambda _: {"os": "macos", "env": "vm"})
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, home: {"codex": "codex"})
    monkeypatch.setattr(lib, "load_manifest", lambda: {"codex": {"plugins": plugins}})
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)


def test_plugin_download_limits_and_failure_log(monkeypatch, capsys) -> None:
    lib = _lib()
    key = "CLAUDE_CODE_PLUGIN_GIT_TIMEOUT_MS"
    monkeypatch.delenv(key, raising=False)
    calls = []
    secret = "not" + "-a-real-one"

    def run(argv, **kwargs):
        env = kwargs.get("env") or lib.os.environ
        calls.append((kwargs["timeout"], env.get(key)))
        error = (
            f"Git clone timed out after 2s\nhttps://user:{secret}@example.org/repo\n"
            f'{{"access_token": "{secret}"}}\n'
            f"Authorization: Bearer {secret}\nand the repository exists."
        )
        if kwargs.get("stderr") == lib.subprocess.STDOUT:
            return lib.subprocess.CompletedProcess(argv, 1, error, None)
        return lib.subprocess.CompletedProcess(argv, 1, *error.rsplit("\n", 1))

    monkeypatch.setattr(lib.subprocess, "run", run)
    spec = {"marketplaces": {"m": "owner/repo"}, "plugins": ["p@m"]}
    log = lib._sync_claude(spec, {}, "/bin/claude", (set(), set()))
    lib._run(["codex", "plugin", "add", "p@m"])
    lib._run(["agy", "plugin", "install", "https://github.com/owner/repo"])
    lib._run(["claude", "plugin", "list", "--json"])
    lib._run(["agy", "plugin", "install", "/tmp/archive"])
    assert calls == [(900, "600000")] * 2 + [(900, None)] * 2 + [(180, None)] * 2
    assert lib.sync_failed(log) and "owner/repo: rc=1 Git clone timed out" in log[0]
    assert "and the repository exists." in log[0] and secret not in log[0]
    monkeypatch.setattr(lib, "__name__", "__main__")
    failure = lib._result(
        "owner/repo", 1, f"timeout\nAWS_SECRET_ACCESS_KEY={secret}\nToken: {secret}"
    )
    early = capsys.readouterr().out
    assert "owner/repo: rc=1 timeout" in early and secret not in early
    assert lib.sync_failed([failure])
    lib._emit([failure, "other: rc=0"], "up to date")
    assert capsys.readouterr().out == "other: rc=0\n"


def test_run_reports_a_timeout_with_its_own_rc(monkeypatch) -> None:
    lib = _lib()

    def run(argv, **kwargs):
        raise lib.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(lib.subprocess, "run", run)
    rc, out = lib._run(["codex", "plugin", "list"], timeout=5)
    assert rc == lib.TIMEOUT_RC
    assert "timed out after 5 seconds" in out
    with pytest.raises(lib.StateError) as err:
        lib._json(["codex", "plugin", "list"])
    assert err.value.timed_out is True
    assert err.value.auth_required is False


def test_cli_exiting_124_by_itself_is_not_a_timeout(monkeypatch) -> None:
    lib = _lib()

    def run(argv, **kwargs):
        return lib.subprocess.CompletedProcess(argv, lib.TIMEOUT_RC, "", "boom")

    monkeypatch.setattr(lib.subprocess, "run", run)
    with pytest.raises(lib.StateError) as err:
        lib._json(["codex", "plugin", "list"])
    assert err.value.timed_out is False


def test_codex_state_degrades_a_timed_out_remote_catalog(monkeypatch) -> None:
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess,
        "run",
        _timeout_subprocess(lib, calls, timeout_on="openai-curated-remote"),
    )
    assert lib.codex_state("codex") == (
        {"p@local-mp"},
        {"local-mp"},
        {"openai-curated-remote": lib.UNREACHABLE},
    )


TRANSPORT = (
    "Error: failed to list remote plugins\n"
    "    0: error sending request for url (https://chatgpt.com/backend-api/ps/plugins/installed)\n"
    "    1: operation timed out"
)


@pytest.mark.parametrize(
    ("mp", "degraded"), [("openai-curated-remote", True), ("local-mp", False)]
)
def test_codex_transport_error_degrades_only_a_remote_catalog(
    monkeypatch, mp, degraded
) -> None:
    """G13: Codex's own request timeout behind a dead link exits 1, not our timeout rc."""
    lib = _lib()

    def run(argv, **kwargs):
        if argv[1:3] == ["plugin", "list"]:
            if argv[argv.index("-m") + 1] == mp:
                return lib.subprocess.CompletedProcess(argv, 1, "", TRANSPORT)
            return lib.subprocess.CompletedProcess(
                argv, 0, json.dumps({"installed": []}), ""
            )
        out = json.dumps({"marketplaces": [{"name": "local-mp"}]})
        return lib.subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(lib.subprocess, "run", run)
    if degraded:
        assert lib.codex_state("codex")[2] == {mp: lib.UNREACHABLE}
    else:
        with pytest.raises(lib.StateError) as err:
            lib.codex_state("codex")
        assert err.value.transport_error is True


CATALOG_URL = "https://catalog.invalid/plugins?pageToken=x"
SENT = f"failed to send remote plugin catalog request to {CATALOG_URL}: "
STATUS = f"remote plugin catalog request to {CATALOG_URL} failed with status "


@pytest.mark.parametrize("mp", ["openai-curated-remote", "local-mp"])
@pytest.mark.parametrize(
    ("cause", "outage"),
    [
        (
            STATUS + '503 Service Unavailable: {"detail":{"retryable":false,'
            '"message":"Service temporarily unavailable"}}',
            True,
        ),
        (
            SENT + "error decoding response body\n    1: error decoding response body\n"
            "    2: request or response body error\n    3: operation timed out",
            True,
        ),
        ("installed plugin inventory fetch exceeded its overall time limit", True),
        (STATUS + "403 Forbidden: denied", False),
        (STATUS + "404 Not Found: upstream failed with status 503", False),
        (SENT + "too many redirects", False),
        (
            f"failed to parse remote plugin catalog response from {CATALOG_URL}: "
            "expected value at line 1 column 1",
            False,
        ),
    ],
)
def test_codex_catalog_outage_degrades_only_a_remote_catalog(
    monkeypatch, mp, cause, outage
) -> None:
    """#1389: a 5xx or a cut-off body is an outage; a 4xx, bad JSON or a local marketplace is not."""
    lib = _lib()
    err = (
        "Error: failed to list remote marketplace plugins\n\nCaused by:\n    0: "
        + cause
    )

    def run(argv, **kwargs):
        if argv[1:3] != ["plugin", "list"]:
            out = json.dumps({"marketplaces": [{"name": "local-mp"}]})
            return lib.subprocess.CompletedProcess(argv, 0, out, "")
        if argv[argv.index("-m") + 1] == mp:
            return lib.subprocess.CompletedProcess(argv, 1, "", err)
        return lib.subprocess.CompletedProcess(argv, 0, '{"installed": []}', "")

    monkeypatch.setattr(lib.subprocess, "run", run)
    if outage and mp == "openai-curated-remote":
        assert lib.codex_state("codex")[2] == {mp: lib.UNREACHABLE}
    else:
        with pytest.raises(lib.StateError):
            lib.codex_state("codex")


def test_codex_state_keeps_a_timed_out_local_marketplace_fatal(monkeypatch) -> None:
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess, "run", _timeout_subprocess(lib, calls, timeout_on="local-mp")
    )
    with pytest.raises(lib.StateError) as err:
        lib.codex_state("codex")
    assert err.value.timed_out is True


@pytest.mark.parametrize(
    ("env", "remote"),
    [
        ("7", 7),
        ("", 180),
        ("0", 180),
        ("x", 180),
        ("\u00b2", 180),
        ("9" * 5000, 180),
        ("86400", 86400),
        ("86401", 180),
        ("1000000000000", 180),
    ],
)
def test_remote_catalog_read_uses_its_own_bound(monkeypatch, env, remote) -> None:
    lib = _lib()
    seen: dict[str, int] = {}

    def run(argv, **kwargs):
        if argv[1:3] == ["plugin", "list"]:
            seen[argv[argv.index("-m") + 1]] = kwargs["timeout"]
            out = json.dumps({"installed": []})
        else:
            out = json.dumps({"marketplaces": [{"name": "local-mp"}]})
        return lib.subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(lib.subprocess, "run", run)
    monkeypatch.setenv(lib.REMOTE_LIST_TIMEOUT_ENV, env)
    lib.codex_state("codex")
    assert seen == {"local-mp": 180, "openai-curated-remote": remote}


def test_sync_skips_remote_plugins_when_the_remote_catalog_times_out(
    monkeypatch, capsys, tmp_path
) -> None:
    """G13: the VM's stale-cache catalog refetch outlasts the bound; sync must degrade, not fail."""
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess,
        "run",
        _timeout_subprocess(lib, calls, timeout_on="openai-curated-remote"),
    )
    _codex_only(lib, monkeypatch, ["p@local-mp", REMOTE_PID], home=tmp_path)
    assert lib.main(["sync", "--plugins-only"]) == 0
    out = capsys.readouterr().out
    assert "SKIP: codex remote marketplace openai-curated-remote unreachable" in out
    assert REMOTE_PID in out
    assert "FAIL" not in out
    # `plugin add` of a remote pid would refetch the same catalog and time out again.
    assert not [c for c in calls if c[1:3] == ["plugin", "add"]], calls


def test_sync_still_installs_local_plugins_when_the_remote_catalog_times_out(
    monkeypatch, tmp_path
) -> None:
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess,
        "run",
        _timeout_subprocess(lib, calls, timeout_on="openai-curated-remote"),
    )
    _codex_only(lib, monkeypatch, ["q@local-mp", REMOTE_PID], home=tmp_path)
    log = lib.sync(lib.load_manifest(), Path("/nonexistent"), plugins_only=True)
    assert "codex plugin add q@local-mp: rc=0" in log, log
    assert [c[3] for c in calls if c[1:3] == ["plugin", "add"]] == ["q@local-mp"]


def test_check_reports_a_timed_out_remote_catalog_as_degraded_not_drift(
    monkeypatch, capsys, tmp_path
) -> None:
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess,
        "run",
        _timeout_subprocess(lib, calls, timeout_on="openai-curated-remote"),
    )
    _codex_only(lib, monkeypatch, ["p@local-mp", REMOTE_PID], home=tmp_path)
    assert lib.main(["check", "--plugins-only"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and lib.is_advisory(out[0]), out
    assert REMOTE_PID in out[0]


def test_check_still_fails_local_drift_next_to_a_degraded_remote(
    monkeypatch, capsys, tmp_path
) -> None:
    lib = _lib()
    calls: list[list[str]] = []
    monkeypatch.setattr(
        lib.subprocess,
        "run",
        _timeout_subprocess(lib, calls, timeout_on="openai-curated-remote"),
    )
    _codex_only(lib, monkeypatch, ["q@local-mp", REMOTE_PID], home=tmp_path)
    assert lib.main(["check", "--plugins-only"]) == 1
    out = capsys.readouterr().out
    assert "codex plugin missing/disabled: q@local-mp" in out
    assert "DEGRADED: " in out


@pytest.mark.parametrize("payload", [{}, {"marketplaces": None}, {"marketplaces": {}}])
def test_codex_marketplace_list_with_the_wrong_shape_is_a_state_error(
    monkeypatch, payload
) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_json", lambda argv: payload)
    with pytest.raises(lib.StateError):
        lib.codex_state("codex")


def test_auth_failure_is_classified_from_the_full_output_not_the_excerpt(
    monkeypatch,
) -> None:
    lib = _lib()
    out = "Error: chatgpt authentication required\n" + "x" * 400
    monkeypatch.setattr(lib, "_run_checked", lambda argv, **_: (1, out, False))
    with pytest.raises(lib.StateError) as err:
        lib._json(["codex", "plugin", "list"])
    assert "authentication required" not in str(err.value)
    assert err.value.auth_required is True


@pytest.mark.parametrize(
    ("rows", "mps"),
    [
        ([{"enabled": True}], []),
        ([{"id": ""}], []),
        ([{"id": "a@b"}], [{"nme": "x"}]),
        (["a@b"], []),
    ],
)
def test_claude_rows_without_a_string_id_or_name_are_an_error(
    monkeypatch, rows, mps
) -> None:
    lib = _lib()
    monkeypatch.setattr(
        lib, "_json", lambda argv: mps if "marketplace" in argv else rows
    )
    with pytest.raises(lib.StateError):
        lib.claude_state("claude")


SHA = "a" * 40
OLD = "b" * 40


@pytest.mark.parametrize(
    ("config", "folders", "add_rcs", "expect_calls", "expect_fail"),
    [
        # live ref differs: remove, then add at the pin
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{OLD}"\n',
            [],
            [0],
            ["remove m", f"add o/r@{SHA}"],
            None,
        ),
        # pinned add fails after remove: roll back to the previous ref
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{OLD}"\n',
            [],
            [1, 0],
            [
                "remove m",
                f"add o/r@{SHA}",
                f"add https://github.com/o/r.git --ref {OLD}",
            ],
            "rolled back",
        ),
        # re-pointing a fork fails: roll back to the fork, not the pinned repo
        (
            f'[marketplaces.m]\nsource = "https://github.com/fork/r.git"\nref = "{OLD}"\n',
            [],
            [1, 0],
            [
                "remove m",
                f"add o/r@{SHA}",
                f"add https://github.com/fork/r.git --ref {OLD}",
            ],
            "rolled back",
        ),
        # ssh registration: rollback keeps ssh
        (
            f'[marketplaces.m]\nsource = "git@github.com:o/r.git"\nref = "{OLD}"\n',
            [],
            [1, 0],
            ["remove m", f"add o/r@{SHA}", f"add git@github.com:o/r.git --ref {OLD}"],
            "rolled back",
        ),
        # listed by codex but no source in config.toml: fail closed, never remove
        (f'[marketplaces.m]\nref = "{OLD}"\n', [], [0], [], "left untouched"),
        # already at the pin: nothing to do
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{SHA}"\n',
            [],
            [0],
            [],
            None,
        ),
        # a fork at the pinned commit is still drift: re-point to the pinned repo
        (
            f'[marketplaces.m]\nsource = "https://github.com/fork/r.git"\nref = "{SHA}"\n',
            [],
            [0],
            ["remove m", f"add o/r@{SHA}"],
            None,
        ),
        # same commit, whole clone: move to the declared folders
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{SHA}"\n',
            ["a", "b"],
            [0],
            ["remove m", f"add o/r@{SHA} --sparse a --sparse b"],
            None,
        ),
        # moving to other folders fails: the rollback keeps the old folders
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{OLD}"\nsparse_paths = ["old"]\n',
            ["a"],
            [1, 0],
            [
                "remove m",
                f"add o/r@{SHA} --sparse a",
                f"add https://github.com/o/r.git --ref {OLD} --sparse old",
            ],
            "rolled back",
        ),
        # the declared folders are already there: nothing to do
        (
            f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{SHA}"\nsparse_paths = ["a"]\n',
            ["a"],
            [0],
            [],
            None,
        ),
        # unreadable config: fail closed, never remove
        ("not toml [", [], [0], [], "cannot read codex config.toml"),
    ],
)
def test_sync_codex_repoints_pinned_marketplace(
    monkeypatch, tmp_path, config, folders, add_rcs, expect_calls, expect_fail
) -> None:
    lib = _lib()
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(config, encoding="utf-8")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    calls: list[str] = []
    rcs = iter(add_rcs)

    def run(argv, timeout=180):
        calls.append(" ".join(argv[3:]))
        return (0 if argv[3] == "remove" else next(rcs)), "out"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(lib, "_marketplaces", lambda spec, host: {"m": f"o/r@{SHA}"})
    log = lib._sync_codex(
        {"plugins": [], "sparse": {"m": folders} if folders else {}},
        {},
        "codex",
        (set(), {"m"}, {}),
        home=tmp_path,
    )
    assert calls == expect_calls
    fails = [line for line in log if line.startswith(lib.FAIL)]
    assert (not fails) if expect_fail is None else any(expect_fail in f for f in fails)


@pytest.mark.parametrize(
    ("source", "live_ref", "rcs", "expect_calls", "expect_fail"),
    [
        # moved: the installed plugin of that marketplace is installed again, after the add
        (f"o/r@{SHA}", OLD, [0, 0], ["remove m", f"add o/r@{SHA}", "add p@m"], None),
        # the plugin add fails: reported, and the new clone stays
        (f"o/r@{SHA}", OLD, [0, 1], ["remove m", f"add o/r@{SHA}", "add p@m"], "p@m"),
        # the marketplace add fails and is rolled back: the installed plugin is left alone
        (
            f"o/r@{SHA}",
            OLD,
            [1, 0],
            [
                "remove m",
                f"add o/r@{SHA}",
                f"add https://github.com/o/r.git --ref {OLD}",
            ],
            "rolled back",
        ),
        # nothing moved: no plugin command at all
        (f"o/r@{SHA}", SHA, [], [], None),
    ],
)
def test_sync_codex_installs_the_plugins_of_a_moved_marketplace_again(
    monkeypatch, tmp_path, source, live_ref, rcs, expect_calls, expect_fail
) -> None:
    lib = _lib()
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(
        f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{live_ref}"\n',
        encoding="utf-8",
    )
    copy = tmp_path / ".codex/plugins/cache/m/p/1.0.0"
    copy.mkdir(parents=True)
    (copy / ".codex-marketplace-install.json").write_text(
        json.dumps({"source": "https://github.com/o/r.git", "revision": live_ref}),
        encoding="utf-8",
    )
    monkeypatch.delenv("CODEX_HOME", raising=False)
    calls: list[str] = []
    left = iter(rcs)

    def run(argv, timeout=180):
        calls.append(" ".join(a for a in argv[2:] if a != "marketplace"))
        return (0 if "remove" in argv else next(left)), "out"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)
    spec = {
        "marketplaces": {"m": source, "other": "o/x"},
        "plugins": ["p@m", "q@other"],
    }
    state = ({"p@m", "q@other"}, {"m", "other"}, {})
    log = lib._sync_codex(spec, {}, "codex", state, home=tmp_path)
    assert calls == expect_calls
    fails = [line for line in log if line.startswith(lib.FAIL)]
    assert (not fails) if expect_fail is None else any(expect_fail in f for f in fails)


def _codex_home_with_plugin(
    tmp_path: Path, *, receipt: str | None, installed: str, clone_at: str = SHA
) -> tuple[Path, Path]:
    """A pinned marketplace `m` whose clone holds plugin `p`, and an installed copy of `p`."""
    codex = tmp_path / ".codex"
    clone = codex / ".tmp/marketplaces/m"
    copy = codex / "plugins/cache/m/p/1.0.0"
    for root, body in ((clone, "new"), (copy, installed)):
        (root / "hooks").mkdir(parents=True)
        (root / "hooks/run.sh").write_text(body, encoding="utf-8")
        (root / ".git").mkdir()
    (clone / ".claude-plugin").mkdir()
    catalog = json.dumps({"plugins": [{"name": "p", "source": "./"}]})
    (clone / ".claude-plugin/marketplace.json").write_text(catalog, encoding="utf-8")
    (copy / ".claude-plugin").mkdir()
    (copy / ".claude-plugin/marketplace.json").write_text(catalog, encoding="utf-8")
    (clone / ".git/HEAD").write_text(clone_at + "\n", encoding="utf-8")
    _write_receipt(clone, SHA)
    if receipt:
        _write_receipt(copy, receipt)
    (codex / "config.toml").write_text(
        f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "{SHA}"\n',
        encoding="utf-8",
    )
    return clone, copy


def _write_receipt(root: Path, revision: str) -> None:
    (root / ".codex-marketplace-install.json").write_text(
        json.dumps({"source": "https://github.com/o/r.git", "revision": revision}),
        encoding="utf-8",
    )


def _codex_runs(
    lib: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    add_rcs: list[int],
    *,
    upgrade_works: bool = True,
    upgrade_out: tuple[int, str] = (0, ""),
    folder: Path | None = None,
) -> Any:
    """Return (sync, check, calls); `plugin add` copies the clone, as Codex does, unless its rc says it failed."""
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)
    clone = tmp_path / ".codex/.tmp/marketplaces/m"
    copy = tmp_path / ".codex/plugins/cache/m/p/1.0.0"
    calls: list[str] = []
    left = iter(add_rcs)

    def run(argv, timeout=180):
        calls.append(" ".join(a for a in argv[2:] if a != "marketplace"))
        receipt = clone / ".codex-marketplace-install.json"
        if argv[2:] != ["add", "p@m"]:
            if argv[3] == "add":  # a fresh clone, and Codex writes no receipt here
                (clone / ".git/HEAD").write_text(SHA + "\n", encoding="utf-8")
                receipt.unlink(missing_ok=True)
            if argv[3] == "upgrade":
                if upgrade_works:
                    _write_receipt(clone, SHA)
                return upgrade_out
            return 0, ""
        rc = next(left)
        if rc == 0:
            shutil.rmtree(copy)
            source = folder or clone
            shutil.copytree(source, copy, ignore=lambda d, names: _links(d, names))
        return rc, "out"

    monkeypatch.setattr(lib, "_run", run)
    spec = {"marketplaces": {"m": f"o/r@{SHA}"}, "plugins": ["p@m"]}
    state = ({"p@m"}, {"m"}, {})
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, home: {"codex": "codex"})
    monkeypatch.setattr(lib, "_read_states", lambda b, **_kw: {"codex": state})
    return (
        lambda: lib._sync_codex(spec, {}, "codex", state, home=tmp_path),
        lambda: lib.check({"codex": spec}, tmp_path, plugins_only=True),
        calls,
    )


def _links(folder: str, names: list[str]) -> list[str]:
    return [n for n in names if (Path(folder) / n).is_symlink()]


def test_a_missed_codex_reinstall_is_red_and_repeated_until_it_succeeds(
    monkeypatch, tmp_path
) -> None:
    """The marketplace is at the pin, the installed copy is not, and no marketplace moves in this run (#1916)."""
    lib = _lib()
    _codex_home_with_plugin(tmp_path, receipt=OLD, installed="old")
    sync, check, calls = _codex_runs(lib, monkeypatch, tmp_path, [1, 0])
    errs = check()
    assert len(errs) == 1, errs
    assert "p@m" in errs[0]
    assert OLD[:12] in errs[0]
    assert SHA[:12] in errs[0]
    assert any(line.startswith(lib.FAIL) for line in sync())
    assert len(check()) == 1
    assert not lib.sync_failed(sync())
    assert check() == []
    assert sync() == []
    assert calls == ["add p@m", "add p@m"]


def test_a_codex_plugin_without_a_receipt_is_compared_with_the_clone(
    monkeypatch, tmp_path
) -> None:
    """A plugin in a subfolder never carries a receipt. It is reinstalled when its files differ, and only then."""
    lib = _lib()
    clone, copy = _codex_home_with_plugin(tmp_path, receipt=None, installed="old")
    (clone / "link").symlink_to("hooks")  # Codex does not copy links
    sync, check, calls = _codex_runs(lib, monkeypatch, tmp_path, [0])
    errs = check()
    assert len(errs) == 1, errs
    assert "hooks/run.sh" in errs[0]
    sync()
    assert calls == ["add p@m"]
    (copy / ".codex-marketplace-install.json").unlink()  # it is never in a subfolder
    (copy / ".git/index").write_text("refreshed", encoding="utf-8")
    (copy / "hooks/__pycache__").mkdir()
    (copy / "hooks/__pycache__/x.pyc").write_text("x", encoding="utf-8")
    assert check() == []
    assert sync() == []
    assert calls == ["add p@m"]


@pytest.mark.parametrize(
    ("damage", "want"),
    [
        (lambda clone, copy: (copy / "hooks/run.sh").chmod(0o755), "hooks/run.sh"),
        (lambda clone, copy: (copy / "extra").write_text("x"), "extra"),
        (
            lambda clone, copy: (copy / ".codex-marketplace-install.json").write_text(
                "{"
            ),
            "receipt",
        ),
        (
            lambda clone, copy: (copy / ".codex-marketplace-install.json").write_text(
                json.dumps({"source": "fork/r", "revision": SHA})
            ),
            "another repository",
        ),
        (
            lambda clone, copy: (clone / ".claude-plugin/marketplace.json").write_text(
                "{}"
            ),
            "not in the catalog",
        ),
        (lambda clone, copy: shutil.rmtree(copy), "no installed copy"),
    ],
)
def test_codex_copies_that_cannot_be_proven_are_not_at_the_pin(
    monkeypatch, tmp_path, damage, want
) -> None:
    lib = _lib()
    clone, copy = _codex_home_with_plugin(tmp_path, receipt=None, installed="new")
    _, check, _ = _codex_runs(lib, monkeypatch, tmp_path, [])
    assert check() == []
    damage(clone, copy)
    errs = check()
    assert len(errs) == 1, errs
    assert want in errs[0]


def test_a_manifest_that_codex_generated_is_not_drift(monkeypatch, tmp_path) -> None:
    """Codex writes one into the copy only when the source has none, so it would never match."""
    lib = _lib()
    clone, copy = _codex_home_with_plugin(tmp_path, receipt=None, installed="new")
    _, check, _ = _codex_runs(lib, monkeypatch, tmp_path, [])
    (copy / ".codex-plugin").mkdir()
    (copy / ".codex-plugin/plugin.json").write_text("{}", encoding="utf-8")
    assert check() == []
    (clone / ".claude-plugin/plugin.json").write_text("{}", encoding="utf-8")
    (copy / ".claude-plugin/plugin.json").write_text("{}", encoding="utf-8")
    assert len(check()) == 1


@pytest.mark.parametrize(
    ("kept", "drift"),
    [
        ("0.9.0", 0),
        ("0.10.0", 0),
        ("1.0.0-rc.1", 0),
        ("1.10.0", 1),
        ("2.0", 1),  # no semver: plain name order
        ("1.0.0.1", 1),
        ("0.9", 0),
    ],
)
def test_only_the_version_that_codex_uses_is_compared(
    monkeypatch, tmp_path, kept: str, drift: int
) -> None:
    """`codex:plugin-update` keeps the previous version for running sessions; Codex uses the highest one."""
    lib = _lib()
    _, copy = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    shutil.copytree(copy, copy.parent / kept)
    _write_receipt(copy.parent / kept, OLD)
    sync, check, calls = _codex_runs(lib, monkeypatch, tmp_path, [0])
    assert len(check()) == drift
    sync()
    assert len(calls) == drift


def test_prereleases_are_ordered_as_codex_orders_them(monkeypatch, tmp_path) -> None:
    lib = _lib()
    _, copy = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    for name, revision in (("1.0.1-rc.9", OLD), ("1.0.1-rc.10", SHA)):
        shutil.copytree(copy, copy.parent / name)
        _write_receipt(copy.parent / name, revision)
    _, check, _ = _codex_runs(lib, monkeypatch, tmp_path, [])
    assert check() == []


def test_a_local_copy_wins_over_every_version(monkeypatch, tmp_path) -> None:
    lib = _lib()
    _, copy = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    shutil.copytree(copy, copy.parent / "local")
    _write_receipt(copy.parent / "local", OLD)
    _, check, _ = _codex_runs(lib, monkeypatch, tmp_path, [])
    assert len(check()) == 1


def test_a_plugin_in_a_subfolder_is_compared_with_that_folder(
    monkeypatch, tmp_path
) -> None:
    """Codex copies the plugin's folder only, so the rest of the clone must not count."""
    lib = _lib()
    clone, copy = _codex_home_with_plugin(tmp_path, receipt=None, installed="old")
    (clone / "plugins").mkdir()
    folder = clone / "plugins/p"
    folder.mkdir()
    (clone / "hooks").rename(folder / "hooks")
    catalog = json.dumps({"plugins": [{"name": "p", "source": "./plugins/p"}]})
    for root in (clone, copy):
        (root / ".claude-plugin/marketplace.json").write_text(catalog, encoding="utf-8")
    (copy / ".claude-plugin/marketplace.json").unlink()
    sync, check, calls = _codex_runs(lib, monkeypatch, tmp_path, [0], folder=folder)
    errs = check()
    assert len(errs) == 1, errs
    assert "hooks/run.sh" in errs[0]
    sync()
    assert calls[-1] == "add p@m"
    assert check() == []


def test_skills_that_codex_generated_from_commands_are_not_drift(
    monkeypatch, tmp_path
) -> None:
    """Codex writes them into the copy at every install, so a reinstall would never settle it."""
    lib = _lib()
    clone, copy = _codex_home_with_plugin(tmp_path, receipt=None, installed="new")
    _, check, _ = _codex_runs(lib, monkeypatch, tmp_path, [])
    skill = copy / ".codex-plugin/migrated-command-skills/source-command-x/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("x", encoding="utf-8")
    assert check() == []
    shipped = clone / ".codex-plugin/migrated-command-skills/own/SKILL.md"
    shipped.parent.mkdir(parents=True)
    shipped.write_text("y", encoding="utf-8")
    errs = check()  # a plugin that brings the folder itself is compared in full
    assert len(errs) == 1, errs
    assert "migrated-command-skills/own" in errs[0]


@pytest.mark.parametrize("clone_at", [OLD, "ref: refs/heads/main", ""])
def test_a_codex_clone_not_proven_at_its_registered_pin_is_cloned_again(
    monkeypatch, tmp_path, clone_at
) -> None:
    """Without this, every `plugin add` would install the old commit again, and an old copy would match an old clone."""
    lib = _lib()
    _codex_home_with_plugin(tmp_path, receipt=None, installed="new", clone_at=clone_at)
    sync, check, calls = _codex_runs(lib, monkeypatch, tmp_path, [0])
    errs = check()
    assert len(errs) == 1, errs
    assert (OLD[:12] if clone_at == OLD else "unknown") in errs[0]
    sync()
    assert calls == ["remove m", f"add o/r@{SHA}", "upgrade m", "add p@m"]
    assert check() == []


@pytest.mark.parametrize("receipt", [None, OLD, "{"])
def test_sync_has_codex_write_the_receipt_of_a_pinned_clone(
    monkeypatch, tmp_path, receipt
) -> None:
    """Without it, the next Codex start clones and installs again, and the hook approval is void (#1916)."""
    lib = _lib()
    clone, _ = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    path = clone / ".codex-marketplace-install.json"
    path.unlink()
    if receipt == "{":
        path.write_text("{", encoding="utf-8")
    elif receipt:
        _write_receipt(clone, receipt)
    sync, _, calls = _codex_runs(lib, monkeypatch, tmp_path, [])
    assert not lib.sync_failed(sync())
    assert calls == ["upgrade m"]
    assert sync() == []
    assert calls == ["upgrade m"]


@pytest.mark.parametrize("upgrade_works", [True, False])
def test_a_failed_upgrade_says_why(monkeypatch, tmp_path, upgrade_works) -> None:
    """Codex can write the receipt and still fail to install a plugin from it."""
    lib = _lib()
    clone, _ = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    (clone / ".codex-marketplace-install.json").unlink()
    out = (1, "no access to https://user" + "@example.com/r")
    sync, _, _ = _codex_runs(
        lib, monkeypatch, tmp_path, [], upgrade_works=upgrade_works, upgrade_out=out
    )
    log = sync()
    assert not lib.sync_failed(log)
    assert len(log) == 1
    assert log[0].startswith(lib.DEGRADED)
    assert "rc=1" in log[0]
    assert "no access to https://<redacted>example.com/r" in log[0]


def test_a_receipt_that_codex_did_not_write_is_reported_and_tried_again(
    monkeypatch, tmp_path
) -> None:
    """Codex allows its upgrade 30 seconds. It repeats that by itself, so the sync does not fail."""
    lib = _lib()
    clone, _ = _codex_home_with_plugin(tmp_path, receipt=SHA, installed="new")
    (clone / ".codex-marketplace-install.json").unlink()
    sync, _, calls = _codex_runs(lib, monkeypatch, tmp_path, [], upgrade_works=False)
    for _ in range(2):
        log = sync()
        assert not lib.sync_failed(log)
        assert [line.startswith(lib.DEGRADED) for line in log] == [True]
    assert calls == ["upgrade m", "upgrade m"]


@pytest.mark.parametrize(
    ("source", "folders", "live", "on_disk", "want"),
    [
        (f"o/r@{SHA}", ["a", "b"], f'ref = "{SHA}"\n', ["a", "b"], "folders all, want"),
        ("o/r", ["a"], "", ["a"], "folders all, want"),
        (f"o/r@{SHA}", [], f'ref = "{SHA}"\nsparse_paths = ["a"]\n', ["a"], "want"),
        ("o/r", ["a"], 'ref = "x"\nsparse_paths = ["a"]\n', ["a"], None),
        ("o/r", [], 'sparse_paths = ["a"]\n', ["a"], None),
        ("o/r", ["a", "b"], 'sparse_paths = ["a", "b"]\n', ["a"], "no folder b"),
    ],
)
def test_check_compares_codex_marketplace_folders(
    monkeypatch, tmp_path, source, folders, live, on_disk, want
) -> None:
    lib = _lib()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for folder in on_disk:
        (tmp_path / ".codex/.tmp/marketplaces/m" / folder).mkdir(parents=True)
    (tmp_path / ".codex/.tmp/marketplaces/m/.git").mkdir()
    (tmp_path / ".codex/.tmp/marketplaces/m/.git/HEAD").write_text(SHA)
    (tmp_path / ".codex/config.toml").write_text(
        f'[marketplaces.m]\nsource = "https://github.com/o/r.git"\n{live}',
        encoding="utf-8",
    )
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, home: {"codex": "codex"})
    monkeypatch.setattr(
        lib, "_read_states", lambda b, **_kw: {"codex": (set(), {"m"}, {})}
    )
    spec: dict[str, Any] = {"marketplaces": {"m": source}, "plugins": []}
    if folders:
        spec["sparse"] = {"m": folders}
    errs = lib.check({"codex": spec}, tmp_path, plugins_only=True)
    assert (errs == []) if want is None else (len(errs) == 1 and want in errs[0]), errs


@pytest.mark.parametrize(
    "sparse", [{"typo": ["a"]}, {"m": []}, {"m": "a"}, {"m": ["/a"]}, {"m": ["--x"]}]
)
def test_gate_errors_reject_unusable_folders(sparse) -> None:
    spec = {"marketplaces": {"m": "o/r"}, "plugins": []}
    assert _lib().gate_errors({**spec, "sparse": {"m": ["a"]}}) == []
    assert _lib().gate_errors({**spec, "sparse": sparse})


# --- #1302: local remote-plugin install records, same-sync unreachable guard, --force-remote ---


def _seed_remote_record(
    codex_home: Path,
    name: str = "coderabbit",
    *,
    version: str | None = "1.1.4",
    body: str | bytes | None = None,
) -> Path:
    base = codex_home / "plugins" / "cache" / "openai-curated-remote" / name
    base.mkdir(parents=True, exist_ok=True)
    if version is not None:
        (base / version).mkdir(exist_ok=True)
    record = base / ".codex-remote-plugin-install.json"
    if body is None:
        record.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "remote_plugin_id": "plugins~Plugin_synthetic_test",
                }
            ),
            encoding="utf-8",
        )
    elif isinstance(body, bytes):
        record.write_bytes(body)
    else:
        record.write_text(body, encoding="utf-8")
    return record


def _install_fake_codex(tmp_path: Path, remote_script: str) -> tuple[Path, Path]:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "codex.log"
    codex = fake_bin / "codex"
    codex.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'if [ "$1" = "plugin" ] && [ "$2" = "marketplace" ] && [ "$3" = "list" ]; then\n'
        '  echo \'{"marketplaces":[{"name":"local-mp"}]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "plugin" ] && [ "$2" = "list" ] && [ "$3" = "-m" ] && [ "$4" = "openai-curated-remote" ]; then\n'
        + remote_script
        + "fi\n"
        'if [ "$1" = "plugin" ] && [ "$2" = "list" ] && [ "$3" = "-m" ] && [ "$4" = "local-mp" ]; then\n'
        '  echo \'{"installed":[{"pluginId":"p@local-mp","enabled":true}]}\'\n'
        "  exit 0\n"
        "fi\n"
        "echo '{\"installed\":[]}'\n",
        encoding="utf-8",
    )
    codex.chmod(0o755)
    return codex, log


def test_local_record_skips_remote_list_in_sync_check_and_reports_honestly(
    monkeypatch, tmp_path, capsys
) -> None:
    lib = _lib()
    home = tmp_path / "home"
    codex_home = tmp_path / "codex_home"
    home.mkdir()
    _seed_remote_record(codex_home)
    cache_dir = codex_home / "cache" / "remote_plugin_catalog"
    cache_dir.mkdir(parents=True)
    (cache_dir / "stale.json").write_text(
        json.dumps({"schema_version": 1, "fetched_at": "2026-12-01T00:00:00Z"}),
        encoding="utf-8",
    )
    codex, log = _install_fake_codex(
        tmp_path, 'echo "remote should not be called" >&2\nexit 99\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(lib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(lib, "_platform", lambda _: {"os": "linux", "env": "container"})
    monkeypatch.setattr(lib, "_harness_bins", lambda manifest, h: {"codex": str(codex)})
    monkeypatch.setattr(
        lib, "load_manifest", lambda: {"codex": {"plugins": ["p@local-mp", REMOTE_PID]}}
    )
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)

    assert lib.main(["sync", "--plugins-only"]) == 0
    sync_out = capsys.readouterr().out
    assert "INFO: codex remote marketplace openai-curated-remote:" in sync_out
    assert "local install records" in sync_out and REMOTE_PID in sync_out

    assert lib.main(["check", "--plugins-only"]) == 0
    check_out = capsys.readouterr().out
    assert "INFO: codex remote marketplace openai-curated-remote:" in check_out
    assert "local install records" in check_out and REMOTE_PID in check_out

    calls = log.read_text(encoding="utf-8").splitlines()
    assert not any("openai-curated-remote" in c for c in calls), calls


@pytest.mark.parametrize(
    "setup",
    [
        "missing",
        "truncated",
        "wrong-schema",
        "bool-schema",
        "blank-id",
        "oversized",
        "symlink-record",
        "no-version-dir",
        "dot-dir-only",
        "locally-disabled",
        "corrupt-config",
    ],
)
def test_local_record_falls_back_to_remote_when_missing_damaged_or_disabled(
    monkeypatch, tmp_path, setup
) -> None:
    lib = _lib()
    home = tmp_path / "home"
    codex_home = tmp_path / "codex_home"
    home.mkdir()
    codex_home.mkdir()
    if setup == "truncated":
        _seed_remote_record(codex_home, body='{"schema_version": 1, "remote_')
    elif setup == "wrong-schema":
        _seed_remote_record(
            codex_home, body=json.dumps({"schema_version": 2, "remote_plugin_id": "x"})
        )
    elif setup == "bool-schema":
        _seed_remote_record(
            codex_home,
            body=json.dumps({"schema_version": True, "remote_plugin_id": "x"}),
        )
    elif setup == "blank-id":
        _seed_remote_record(
            codex_home,
            body=json.dumps({"schema_version": 1, "remote_plugin_id": "   "}),
        )
    elif setup == "oversized":
        _seed_remote_record(
            codex_home,
            body=json.dumps(
                {"schema_version": 1, "remote_plugin_id": "a" * (16 * 1024 + 10)}
            ),
        )
    elif setup == "symlink-record":
        rec = _seed_remote_record(codex_home)
        target = tmp_path / "target.json"
        target.write_text(rec.read_text(encoding="utf-8"), encoding="utf-8")
        rec.unlink()
        rec.symlink_to(target)
    elif setup == "no-version-dir":
        _seed_remote_record(codex_home, version=None)
    elif setup == "dot-dir-only":
        _seed_remote_record(codex_home, version=".staging")
    elif setup == "locally-disabled":
        _seed_remote_record(codex_home)
        (codex_home / "config.toml").write_text(
            f'[plugins."{REMOTE_PID}"]\nenabled = false\n', encoding="utf-8"
        )
    elif setup == "corrupt-config":
        _seed_remote_record(codex_home)
        (codex_home / "config.toml").write_text("not toml [", encoding="utf-8")

    codex, log = _install_fake_codex(
        tmp_path,
        f'echo \'{{"installed":[{{"pluginId":"{REMOTE_PID}","enabled":true}}]}}\'\nexit 0\n',
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    installed, _, blocked = lib.codex_state(
        str(codex),
        home=home,
        declared_remote={"openai-curated-remote": {REMOTE_PID}},
    )
    assert REMOTE_PID in installed
    assert blocked == {}
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any("plugin list -m openai-curated-remote --json" in c for c in calls), calls


def test_unreachable_remote_read_is_not_repeated_in_same_sync_and_recovers(
    monkeypatch, tmp_path
) -> None:
    lib = _lib()
    home = tmp_path / "home"
    codex_home = tmp_path / "codex_home"
    home.mkdir()
    codex_home.mkdir()
    mode_file = tmp_path / "mode"
    mode_file.write_text("unreachable", encoding="utf-8")
    codex, log = _install_fake_codex(
        tmp_path,
        f'mode="$(cat "{mode_file}")"\n'
        'if [ "$mode" = "unreachable" ]; then\n'
        '  echo "Error: installed plugin inventory fetch exceeded its overall time limit" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'echo \'{{"installed":[{{"pluginId":"{REMOTE_PID}","enabled":true}}]}}\'\n'
        "exit 0\n",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv(lib.REMOTE_LIST_TIMEOUT_ENV, raising=False)
    manifest = {"codex": {"plugins": ["p@local-mp", REMOTE_PID]}}
    monkeypatch.setattr(lib, "_platform", lambda _: {"os": "linux", "env": "container"})
    monkeypatch.setattr(lib, "_harness_bins", lambda m, h: {"codex": str(codex)})
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)

    def remote_count() -> int:
        return sum(
            1
            for ln in log.read_text(encoding="utf-8").splitlines()
            if "plugin list -m openai-curated-remote --json" in ln
        )

    # Step 1 (sync): remote catalog fails unreachable once and records marker.
    sync_log = lib.sync(manifest, home, plugins_only=True)
    assert any(
        "SKIP: codex remote marketplace openai-curated-remote unreachable" in ln
        for ln in sync_log
    )
    assert remote_count() == 1

    # Step 2 (check in same sync): reuses marker without calling codex plugin list -m openai-curated-remote again.
    errs = lib.check(manifest, home, plugins_only=True)
    assert any(ln.startswith(lib.DEGRADED) and REMOTE_PID in ln for ln in errs), errs
    assert remote_count() == 1

    # Raising the timeout override bypasses the marker and clears it on success.
    mode_file.write_text("ok", encoding="utf-8")
    monkeypatch.setenv(lib.REMOTE_LIST_TIMEOUT_ENV, "300")
    errs2 = lib.check(manifest, home, plugins_only=True)
    assert errs2 == [], errs2
    assert remote_count() == 2
    assert not lib._unreachable_marker(home).exists()


def test_force_remote_bypasses_local_record_and_detects_account_disabled_plugin(
    monkeypatch, tmp_path, capsys
) -> None:
    lib = _lib()
    home = tmp_path / "home"
    codex_home = tmp_path / "codex_home"
    home.mkdir()
    _seed_remote_record(codex_home)
    codex, log = _install_fake_codex(
        tmp_path,
        f'echo \'{{"installed":[{{"pluginId":"{REMOTE_PID}","enabled":false}}]}}\'\nexit 0\n',
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    manifest = {"codex": {"plugins": ["p@local-mp", REMOTE_PID]}}
    monkeypatch.setattr(lib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(lib, "_platform", lambda _: {"os": "linux", "env": "container"})
    monkeypatch.setattr(lib, "_harness_bins", lambda m, h: {"codex": str(codex)})
    monkeypatch.setattr(lib, "load_manifest", lambda: manifest)
    monkeypatch.setattr(lib, "_applies", lambda spec, name, host: True)

    errs = lib.check(manifest, home, plugins_only=True, force_remote=True)
    assert errs == [f"codex plugin missing/disabled: {REMOTE_PID}"], errs
    assert any(
        "plugin list -m openai-curated-remote --json" in ln
        for ln in log.read_text(encoding="utf-8").splitlines()
    )

    # F2: --force-remote fails closed on UNREACHABLE (DEGRADED), while normal check stays advisory.
    unreachable_codex, _ = _install_fake_codex(
        tmp_path / "u",
        'echo "Error: installed plugin inventory fetch exceeded its overall time limit" >&2\nexit 1\n',
    )
    monkeypatch.setattr(
        lib, "_harness_bins", lambda m, h: {"codex": str(unreachable_codex)}
    )
    assert lib.main(["check", "--plugins-only", "--force-remote"]) == 1
    assert "DEGRADED:" in capsys.readouterr().out

    # F1: _bin("codex", home) finds ~/.local/bin/codex even under systemd's minimal PATH.
    bare_home = tmp_path / "bare-home"
    local_codex = bare_home / ".local" / "bin" / "codex"
    local_codex.parent.mkdir(parents=True)
    local_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    local_codex.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert lib._bin("codex", bare_home) == str(local_codex)

    # F7: --force-remote fails closed when codex CLI is absent or a dead shim.
    monkeypatch.setattr(lib, "_harness_bins", lambda m, h: {})
    assert lib.main(["check", "--plugins-only", "--force-remote"]) == 1
    assert "codex CLI not found" in capsys.readouterr().out
