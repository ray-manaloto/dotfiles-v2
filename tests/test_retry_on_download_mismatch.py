"""retry-on-download-mismatch.sh re-runs only on a download-integrity signature and stays fail-closed.

GitHub's release CDN sometimes serves a 431-byte `618 jwt:expired` HTML body that mise saves as the
archive; mise 2026.12.0 fixed that path (jdx/mise#16283), so only the packslip signatures retry.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "unix/home/.config/mise/lib/retry-on-download-mismatch.sh"
MISMATCH = f"artifact flint.tar.gz: sha256 is {'a' * 64}, the packslip says {'b' * 64}"
BUNDLE = "bundle is not valid JSON: JSON error: expected value at line 2 column 1"
VERIFY = "verifying the packslip of aube@2.11.0: no accepted signer matched:"


@pytest.mark.parametrize(
    ("message", "fail_times", "expected_rc", "expected_calls"),
    [
        (f"{VERIFY}\n  {BUNDLE}", 1, 0, 2),
        (f"{VERIFY} {BUNDLE}", 3, 7, 2),
        (BUNDLE, 1, 7, 1),
        (f"{VERIFY}\n  signature mismatch", 1, 7, 1),
        (f"{VERIFY}\n  signature mismatch\n{BUNDLE}", 1, 7, 1),
    ],
)
def test_packslip_bundle_retry(
    tmp_path: Path, message: str, fail_times: int, expected_rc: int, expected_calls: int
) -> None:
    res, calls = _run(tmp_path, fail_times, message, attempts=2)
    assert (res.returncode, calls) == (expected_rc, expected_calls)


def _run(
    tmp_path: Path, fail_times: int, message: str, attempts: int = 4
) -> tuple[subprocess.CompletedProcess[str], int]:
    """Drive a stub command that fails `fail_times` times with `message`, then succeeds."""
    counter = tmp_path / "count"
    counter.write_text("0", encoding="utf-8")
    stub = tmp_path / "stub.sh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(($(cat "{counter}") + 1)); echo "$n" > "{counter}"\n'
        f'echo "${{MISE_URL_REPLACEMENTS:-unset}}" >> "{counter}.env"\n'
        f'if [ "$n" -le {fail_times} ]; then echo "{message}" >&2; exit 7; fi\n'
        "echo ok\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "DOWNLOAD_RETRY_DELAY": "0",
        "DOWNLOAD_RETRY_ATTEMPTS": str(attempts),
    }
    res = subprocess.run(
        ["bash", str(SCRIPT), str(stub)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return res, int(counter.read_text(encoding="utf-8"))


def test_recovers_from_transient_checksum_mismatch(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, fail_times=2, message=MISMATCH)
    assert res.returncode == 0
    assert calls == 3


def test_mise_checksum_mismatch_is_no_longer_retried(tmp_path: Path) -> None:
    message = "Checksum mismatch for file /opt/mise/downloads/x.tar.gz:"
    res, calls = _run(tmp_path, fail_times=99, message=message)
    assert res.returncode == 7
    assert calls == 1


@pytest.mark.parametrize("source", ["the packslip", "document"])
def test_recovers_from_transient_packslip_sha_mismatch(
    tmp_path: Path, source: str
) -> None:
    message = f"artifact flint.tar.gz: sha256 is {'a' * 64}, {source} says {'b' * 64}"
    res, calls = _run(tmp_path, fail_times=1, message=message)
    assert res.returncode == 0
    assert calls == 2


def test_persistent_mismatch_still_fails_closed(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, fail_times=99, message=MISMATCH, attempts=3)
    assert res.returncode == 7
    assert calls == 3
    assert "persisted after 3 attempts" in res.stderr


def test_unrelated_failure_is_not_retried(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, fail_times=99, message="mise ERROR: tool not found")
    assert res.returncode == 7
    assert calls == 1


def test_invalid_retry_settings_fail_closed(tmp_path: Path) -> None:
    for key, value in (
        ("DOWNLOAD_RETRY_DELAY", "abc"),
        ("DOWNLOAD_RETRY_ATTEMPTS", "0"),
    ):
        env = {"PATH": os.environ["PATH"], key: value}
        res = subprocess.run(
            ["bash", str(SCRIPT), "true"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 2


@pytest.mark.parametrize(
    ("status", "fail_times", "expected_rc", "calls"),
    [(404, 1, 0, 2), (410, 1, 0, 2), (404, 2, 7, 2), (403, 1, 7, 1)],
)
def test_tailscale_rc_promotion(
    tmp_path: Path, status: int, fail_times: int, expected_rc: int, calls: int
) -> None:
    url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"
    result, count = _run(tmp_path, fail_times, f"HTTP {status} for url ({url})")
    assert (result.returncode, count) == (expected_rc, calls)


def test_leading_zero_delay_is_decimal_not_octal(tmp_path: Path) -> None:
    marker = tmp_path / "seen"
    stub = tmp_path / "stub.sh"
    stub.write_text(
        f'#!/usr/bin/env bash\nif [ -e "{marker}" ]; then echo ok; exit 0; fi\n'
        f'touch "{marker}"; echo "{MISMATCH}" >&2; exit 7\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake_sleep = fakebin / "sleep"
    fake_sleep.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_sleep.chmod(0o755)
    env = {"PATH": f"{fakebin}:{os.environ['PATH']}", "DOWNLOAD_RETRY_DELAY": "08"}
    res = subprocess.run(
        ["bash", str(SCRIPT), str(stub)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "value too great" not in res.stderr
    assert "retrying in 8s" in res.stderr


def test_tailscale_rc_promotion_retries_through_the_stable_mirror(
    tmp_path: Path,
) -> None:
    url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"
    result, count = _run(tmp_path, 1, f"HTTP 404 for url ({url})")
    assert (result.returncode, count) == (0, 2)
    first, second = (tmp_path / "count.env").read_text().splitlines()
    assert first == "unset"
    assert json.loads(second) == {
        "https://pkgs.tailscale.com/release-candidate/": "https://pkgs.tailscale.com/stable/"
    }


def test_tailscale_rc_promotion_keeps_a_caller_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "count"
    counter.write_text("0", encoding="utf-8")
    stub = tmp_path / "stub.sh"
    url = "https://pkgs.tailscale.com/release-candidate/tailscale_1.106.3_arm64.tgz"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(($(cat "{counter}") + 1)); echo "$n" > "{counter}"\n'
        f'echo "HTTP 404 for url ({url})" >&2; exit 7\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    res = subprocess.run(
        ["bash", str(SCRIPT), str(stub)],
        env={
            "PATH": os.environ["PATH"],
            "DOWNLOAD_RETRY_DELAY": "0",
            "DOWNLOAD_RETRY_ATTEMPTS": "4",
            "MISE_URL_REPLACEMENTS": '{"x":"y"}',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    # A caller-supplied mirror policy is never overridden, so no promotion retry.
    assert res.returncode == 7
    assert counter.read_text(encoding="utf-8").strip() == "1"
