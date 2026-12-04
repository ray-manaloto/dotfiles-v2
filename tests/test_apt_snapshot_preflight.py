"""Hermetic tests for the G19 apt snapshot pre-flight (fake apt-get and apt-helper)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS = REPO_ROOT / "unix" / "home" / ".config" / "mise" / "assets" / "container"
SCRIPT = ASSETS / "apt-snapshot-preflight.sh"
PIN = "20261201T192657Z"
SNAP = f"https://snapshot.ubuntu.com/ubuntu/{PIN}/dists"
BASH = shutil.which("bash") or "/bin/bash"

PRINT_URIS = "\n".join(
    [
        "'http://security.ubuntu.com/ubuntu/dists/stonking-security/InRelease' x 0 ",
        f"'{SNAP}/stonking/InRelease' a 0 ",
        f"'{SNAP}/stonking-updates/InRelease' b 0 ",
        f"'{SNAP}/stonking/main/binary-amd64/Packages.gz' c 0 ",
        f"'{SNAP}/stonking/main/binary-all/Packages.gz' d 0 ",
        f"'{SNAP}/stonking/universe/binary-amd64/Packages.gz' e 0 ",
        f"'{SNAP}/stonking-updates/main/binary-amd64/Packages.gz' f 0 ",
        "'https://snapshot.ubuntu.com/ubuntu/20990101T000000Z/dists/stonking/InRelease' g 0 ",
    ]
)

FAKE_APT_GET = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_LOG.apt-get"
[ "${FAKE_PRINT_URIS_RC:-0}" = 0 ] || { echo "E: broken sources" >&2; exit 100; }
cat "$FAKE_PRINT_URIS"
"""

# download-file: fails the URL named by $FAKE_FAIL_URL with $FAKE_FAIL_TEXT (apt-helper error
# format). cat-file: prints $FAKE_PACKAGES_TEXT (the probed Packages index, decompressed).
FAKE_APT_HELPER = """#!/bin/sh
if [ "$1" = cat-file ]; then
  [ "${FAKE_CAT_RC:-0}" = 0 ] || { echo "E: bad archive" >&2; exit 100; }
  printf '%s' "$FAKE_PACKAGES_TEXT"
  exit 0
fi
printf '%s\\n' "$*" >> "$FAKE_LOG.apt-helper"
for a in "$@"; do url_prev="$prev"; prev="$a"; done
url="$url_prev"
if [ -n "${FAKE_FAIL_URL:-}" ] && [ "$url" = "$FAKE_FAIL_URL" ]; then
  printf '%s\\n' "$FAKE_FAIL_TEXT" >&2
  exit 100
fi
# A downloader that reuses a non-empty destination (apt's 304 handling) leaves it untouched.
if [ "${FAKE_REUSE_DEST:-0}" = 1 ] && [ -s "$prev" ]; then
  :
else
  printf '%s' "$url" > "$prev"
fi
printf '%s\t%s\n' "$prev" "$(cat "$prev")" >> "$FAKE_LOG.dests"
"""

POOL_DEB = (
    "https://snapshot.ubuntu.com/ubuntu/"
    + PIN
    + "/pool/main/b/base-files/base-files_14_amd64.deb"
)
PACKAGES_TEXT = (
    "Package: adduser\nFilename: pool/main/a/adduser/adduser_3_all.deb\n\n"
    "Package: base-files\nFilename: pool/main/b/base-files/base-files_14_amd64.deb\n\n"
)


def _run(
    tmp_path: Path,
    *,
    extra_args: tuple[str, ...] = (),
    conf_text: str | None = None,
    uris: str = PRINT_URIS,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("apt-get", FAKE_APT_GET), ("apt-helper", FAKE_APT_HELPER)):
        fake = bin_dir / name
        fake.write_text(body, encoding="utf-8")
        fake.chmod(0o755)
    conf = tmp_path / "apt-snapshot.conf"
    conf.write_text(
        conf_text
        if conf_text is not None
        else f'# Single source of truth for the Ubuntu apt snapshot ID.\nAPT::Snapshot "{PIN}";\n',
        encoding="utf-8",
    )
    uris_file = tmp_path / "uris.txt"
    uris_file.write_text(uris + "\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TMPDIR": str(tmp_path),
        "APT_SNAPSHOT_PREFLIGHT_APT_GET": str(bin_dir / "apt-get"),
        "APT_SNAPSHOT_PREFLIGHT_APT_HELPER": str(bin_dir / "apt-helper"),
        "FAKE_LOG": str(tmp_path / "log"),
        "FAKE_PRINT_URIS": str(uris_file),
        "FAKE_PACKAGES_TEXT": PACKAGES_TEXT,
        **(env_extra or {}),
    }
    return subprocess.run(
        [BASH, str(SCRIPT), str(conf), *extra_args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _helper_urls(tmp_path: Path) -> list[str]:
    log = tmp_path / "log.apt-helper"
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [line.split()[-2] for line in lines]


def test_each_probe_url_gets_a_fresh_destination(tmp_path: Path) -> None:
    # F2 (#526 advisory): every InRelease used one destination, so a 304-style reuse of the
    # destination let one suite's file stand in for another's. Each URL must land in its own path
    # and hold its own content, and keep the compression suffix apt-helper cat-file decodes by.
    proc = _run(tmp_path, env_extra={"FAKE_REUSE_DEST": "1"})
    assert proc.returncode == 0, proc.stderr
    rows = [
        line.split("\t", 1)
        for line in (tmp_path / "log.dests").read_text(encoding="utf-8").splitlines()
    ]
    dests = [dest for dest, _ in rows]
    assert len(set(dests)) == len(dests) == 4, rows
    assert [content for _, content in rows] == _helper_urls(tmp_path)
    assert any(dest.endswith("/Packages.gz") for dest in dests)


def test_reachable_snapshot_probes_inrelease_and_base_main_packages(
    tmp_path: Path,
) -> None:
    proc = _run(tmp_path, extra_args=("-o", "Acquire::http::Proxy=http://p:3142"))
    assert proc.returncode == 0, proc.stderr
    assert (
        f"snapshot.ubuntu.com {PIN} reachable (3 indexes + 1 pool .deb" in proc.stdout
    )
    assert sorted(_helper_urls(tmp_path)) == sorted(
        [
            f"{SNAP}/stonking/InRelease",
            f"{SNAP}/stonking-updates/InRelease",
            f"{SNAP}/stonking/main/binary-amd64/Packages.gz",
            POOL_DEB,
        ]
    )
    apt_get_args = (tmp_path / "log.apt-get").read_text(encoding="utf-8")
    helper_args = (tmp_path / "log.apt-helper").read_text(encoding="utf-8")
    for args in (apt_get_args, helper_args):
        assert "-o Acquire::Retries=8" in args
        assert "-o Acquire::Retries::Delay::Maximum=60" in args
        assert "-o Acquire::https::Timeout=30" in args
        assert "-o Acquire::http::Proxy=http://p:3142" in args
    assert "--print-uris update" in apt_get_args


@pytest.mark.parametrize(
    "name", ["Packages", "Packages.xz", "Packages.zst", "Packages.lz4"]
)
def test_any_base_packages_compression_is_probed(tmp_path: Path, name: str) -> None:
    # apt picks the index compression (Acquire::CompressionTypes); none of them is a setup error.
    uris = PRINT_URIS.replace("/Packages.gz'", f"/{name}'")
    proc = _run(tmp_path, uris=uris)
    assert proc.returncode == 0, proc.stderr
    assert f"{SNAP}/stonking/main/binary-amd64/{name}" in _helper_urls(tmp_path)
    assert f"{SNAP}/stonking-updates/main/binary-amd64/{name}" not in _helper_urls(
        tmp_path
    )


def test_pdiff_urls_are_not_probed(tmp_path: Path) -> None:
    pdiff = f"{SNAP}/stonking/main/binary-amd64/Packages.diff/Index"
    proc = _run(tmp_path, uris=f"'{pdiff}' p 0 \n" + PRINT_URIS)
    assert proc.returncode == 0, proc.stderr
    assert pdiff not in _helper_urls(tmp_path)
    assert "reachable (3 indexes + 1 pool .deb" in proc.stdout


@pytest.mark.parametrize(
    ("fail_text", "expected"),
    [
        (
            f"E: Failed to fetch {SNAP}/stonking/InRelease  503  Service Unavailable [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} unavailable (HTTP 503); retry later",
        ),
        (
            f"E: Failed to fetch {SNAP}/stonking/InRelease  502  Bad Gateway [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} unavailable (HTTP 502); retry later",
        ),
        (
            f"E: Failed to fetch {SNAP}/stonking/InRelease  Connection timed out [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} unavailable (timeout after 30s); retry later",
        ),
        (
            f"E: Failed to fetch {SNAP}/stonking/InRelease  404  Not Found [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} not found (HTTP 404); check APT::Snapshot",
        ),
    ],
)
def test_unavailable_snapshot_fails_fast_with_clear_message(
    tmp_path: Path, fail_text: str, expected: str
) -> None:
    proc = _run(
        tmp_path,
        env_extra={
            "FAKE_FAIL_URL": f"{SNAP}/stonking/InRelease",
            "FAKE_FAIL_TEXT": fail_text,
        },
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert expected in proc.stderr
    assert f"url: {SNAP}/stonking/InRelease" in proc.stderr
    assert "reachable" not in proc.stdout
    assert "Unable to locate package" not in proc.stderr


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"conf_text": 'APT::Snapshot "latest";\n'}, "no APT::Snapshot"),
        ({"conf_text": "# no pin\n"}, "no APT::Snapshot"),
        ({"uris": f"'{SNAP}/stonking/InRelease' a 0"}, "no InRelease and main"),
        (
            {"uris": "'http://archive.ubuntu.com/ubuntu/dists/stonking/InRelease' a 0"},
            "no InRelease and main",
        ),
        ({"env_extra": {"FAKE_PRINT_URIS_RC": "1"}}, "--print-uris update failed"),
    ],
)
def test_setup_errors_exit_2_without_probing(
    tmp_path: Path, kwargs: dict, expected: str
) -> None:
    proc = _run(tmp_path, **kwargs)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert expected in proc.stderr
    assert _helper_urls(tmp_path) == []


def test_missing_conf_is_a_usage_error(tmp_path: Path) -> None:
    proc = subprocess.run(
        [BASH, str(SCRIPT), str(tmp_path / "absent.conf")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 2
    assert "usage:" in proc.stderr


@pytest.mark.parametrize(
    ("fail_text", "expected"),
    [
        (
            f"E: Failed to fetch {POOL_DEB}  503  Service Unavailable [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} unavailable (HTTP 503); retry later",
        ),
        (
            f"E: Failed to fetch {POOL_DEB}  502  Bad Gateway [IP: 185.125.189.36 443]",
            f"snapshot.ubuntu.com {PIN} unavailable (HTTP 502); retry later",
        ),
    ],
)
def test_pool_only_outage_fails_fast(
    tmp_path: Path, fail_text: str, expected: str
) -> None:
    # #520: dists/ answered while pool/ .debs returned 502/503.
    proc = _run(
        tmp_path, env_extra={"FAKE_FAIL_URL": POOL_DEB, "FAKE_FAIL_TEXT": fail_text}
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert expected in proc.stderr
    assert f"url: {POOL_DEB}" in proc.stderr
    assert "reachable" not in proc.stdout


def test_pool_probe_falls_back_to_first_package(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        env_extra={
            "FAKE_PACKAGES_TEXT": "Package: zsh\nFilename: pool/main/z/zsh/zsh_5_amd64.deb\n"
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert _helper_urls(tmp_path)[-1].endswith(
        "/" + PIN + "/pool/main/z/zsh/zsh_5_amd64.deb"
    )


@pytest.mark.parametrize(
    ("env_extra", "expected"),
    [
        ({"FAKE_PACKAGES_TEXT": "Package: zsh\n"}, "no Filename: entry"),
        ({"FAKE_CAT_RC": "1"}, "cannot read Packages.gz"),
    ],
)
def test_unreadable_index_is_a_setup_error(
    tmp_path: Path, env_extra: dict, expected: str
) -> None:
    proc = _run(tmp_path, env_extra=env_extra)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert expected in proc.stderr
    assert POOL_DEB not in _helper_urls(tmp_path)
