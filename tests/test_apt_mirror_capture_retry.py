"""The capture resumes after transient snapshot errors (G26, D87): docker/apt-mirror/retry.sh.

A fake downloader stands in for apt with APT::Keep-Downloaded-Packages: it keeps every file it fetched
in an archive dir and fetches only the missing ones on each run. A fault plan injects HTTP 5xx
answers (in apt's own error format) for chosen packages on chosen attempts.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RETRY = REPO / "docker" / "apt-mirror" / "retry.sh"

# fake-apt <archives> <faults> <calls-log> pkg...: one run of "apt-get install --download-only".
# A fault line "<attempt> <pkg> <message>" makes that package fail on that attempt with the message.
FAKE_APT = r"""#!/usr/bin/env bash
set -uo pipefail
archives="$1" faults="$2" calls="$3"
shift 3
attempt=$(($(wc -l < "${calls}") + 1))
fetched=() failed=0
for pkg in "$@"; do
	[[ -e "${archives}/${pkg}.deb" ]] && continue
	msg="$(awk -v a="${attempt}" -v p="${pkg}" '$1 == a && $2 == p { $1 = ""; $2 = ""; sub(/^  /, ""); print }' "${faults}")"
	if [[ -n "${msg}" ]]; then
		echo "E: Failed to fetch https://snapshot.example/pool/${pkg}.deb  ${msg}"
		failed=1
		continue
	fi
	echo "Get: ${pkg}"
	: > "${archives}/${pkg}.deb"
	fetched+=("${pkg}")
done
echo "${fetched[*]:-}" >> "${calls}"
if [[ ${failed} -eq 1 ]]; then
	echo "E: Unable to fetch some archives, maybe run apt update or try with --fix-missing?"
	exit 100
fi
"""


def _run(
    tmp_path: Path, faults: str, delays: str = "0 0 0"
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    archives = tmp_path / "archives"
    archives.mkdir()
    (tmp_path / "faults").write_text(faults)
    calls = tmp_path / "calls"
    calls.write_text("")
    fake = tmp_path / "fake-apt"
    fake.write_text(FAKE_APT)
    fake.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f'. "{RETRY}"\n'
        f'capture_retry "phase test" "{fake}" "{archives}" "{tmp_path / "faults"}" "{calls}" a b c\n'
        "echo DONE\n"
    )
    env = {**os.environ, "CAPTURE_RETRY_DELAYS": delays}
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, check=False
    )
    return result, calls.read_text().splitlines()


def test_injected_5xx_resumes_with_only_the_missing_packages(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        "1 b 503  Service Unavailable [IP: 192.0.2.1 443]\n2 c 502  Bad Gateway\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DONE" in result.stdout
    # Attempt 1 keeps a and c; b got 503. Attempt 2 fetches b (c is already kept). Attempt 3 is not needed.
    assert calls == ["a c", "b"]
    assert result.stderr.count("transient download failure") == 1
    assert sorted(p.name for p in (tmp_path / "archives").iterdir()) == [
        "a.deb",
        "b.deb",
        "c.deb",
    ]


def test_every_attempt_failing_returns_the_command_status(tmp_path: Path) -> None:
    faults = "".join(f"{n} b 503  Service Unavailable\n" for n in range(1, 5))
    result, calls = _run(tmp_path, faults)
    assert result.returncode == 100
    assert "DONE" not in result.stdout
    assert calls == ["a c", "", "", ""]  # 1 run + 3 retries, then the real exit status
    assert result.stderr.count("transient download failure") == 3


def _transient(tmp_path: Path, log: str) -> bool:
    (tmp_path / "log").write_text(log)
    return (
        subprocess.run(
            ["bash", "-c", f'. "{RETRY}"; capture_transient "{tmp_path / "log"}"'],
            check=False,
        ).returncode
        == 0
    )


def test_transient_matches_only_apt_error_shapes(tmp_path: Path) -> None:
    assert _transient(
        tmp_path,
        "E: Failed to fetch https://snapshot.example/x.deb  503  Service Unavailable [IP: 192.0.2.1 443]\n",
    )
    assert _transient(
        tmp_path,
        "Err:7 https://snapshot.example/ubuntu stonking/main amd64 make amd64 4.4.1-3\n"
        "  502  Bad Gateway [IP: 192.0.2.1 443]\n",
    )
    assert _transient(tmp_path, "W: Temporary failure resolving 'snapshot.example'\n")
    # apt's size lines carry a 5xx-looking number before a capital letter; a real failure next to
    # them (dpkg, held packages) must not be retried.
    assert not _transient(
        tmp_path,
        "Need to get 512 MB of archives.\nAfter this operation, 530 MB of additional disk space\n"
        "Fetched 530 MB in 20s (26.5 MB/s)\ndpkg: error processing package x (--configure)\n",
    )
    assert not _transient(
        tmp_path, "E: Failed to fetch https://snapshot.example/x.deb  404  Not Found\n"
    )


def test_size_lines_with_a_real_failure_are_not_retried(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'set -e; . "{RETRY}"; capture_retry x bash -c '
            '\'echo "Need to get 512 MB of archives."; echo "dpkg: error"; exit 7\'',
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "CAPTURE_RETRY_DELAYS": "0 0"},
        check=False,
    )
    assert result.returncode == 7
    assert result.stdout.count("Need to get 512 MB") == 1
    assert "transient download failure" not in result.stderr


def test_non_transient_failure_is_not_retried(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "1 b 404  Not Found\n")
    assert result.returncode == 100
    assert calls == ["a c"]
    assert "transient download failure" not in result.stderr


def test_streams_output_and_keeps_errexit(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "1 a 503  Service Unavailable\n")
    assert "Get: b" in result.stdout
    assert "E: Failed to fetch" in result.stdout
    errexit = subprocess.run(
        ["bash", "-c", f'set -e; . "{RETRY}"; capture_retry x false; echo AFTER'],
        capture_output=True,
        text=True,
        env={**os.environ, "CAPTURE_RETRY_DELAYS": "0"},
        check=False,
    )
    assert errexit.returncode == 1
    assert "AFTER" not in errexit.stdout
