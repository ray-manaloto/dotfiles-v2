"""Exercise the gate transport with real Git repositories and a local guest."""

import os
import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "tasks/gate/pc"
# gate:pc refuses to run inside a guest container (it is already Linux there), so the transport cannot be
# exercised in the container that runs the remote gate legs; the Mac and CI runs cover it.
IN_GUEST = (
    Path("/.dockerenv").exists() or os.environ.get("container") == "docker"  # noqa: SIM112 - the OCI convention is lowercase
)
pytestmark = [
    pytest.mark.skipif(IN_GUEST, reason="gate:pc is not applicable in a guest"),
    pytest.mark.macos_host,
]


@pytest.mark.parametrize(
    ("scenario", "transfer"),
    [
        ("branch", "range"),
        ("missing-guest-main", "full"),
        ("main", "cached"),
        ("missing-local-main", "full"),
        ("cached-without-local-main", "cached"),
        ("older-than-shallow-guest", "full"),
    ],
)
def test_bundle_transfer(tmp_path: Path, scenario: str, transfer: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    guest = tmp_path / "guest"
    guest.mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "GUEST_HOME": str(guest),
    }

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, env=env, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Gate Test")
    git("config", "user.email", "gate@example.invalid")
    git("commit", "-q", "--allow-empty", "-m", "basis")
    basis = git("rev-parse", "HEAD")
    if scenario not in {"missing-local-main", "cached-without-local-main"}:
        git("update-ref", "refs/remotes/origin/main", basis)
    upstream = tmp_path / "upstream"
    git("init", "-q", "--bare", str(upstream))
    if scenario == "older-than-shallow-guest":
        git("commit", "-q", "--allow-empty", "-m", "newer main")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        seed = guest / ".config/mise"
        seed.parent.mkdir(parents=True)
        git("clone", "-q", "--depth=1", source.as_uri(), str(seed))
        git("checkout", "-q", "--detach", basis)
    elif scenario != "missing-guest-main":
        git("push", "-q", str(upstream), "HEAD:refs/heads/main")
    git(
        "config",
        "--global",
        f"url.{upstream}.insteadOf",
        "https://github.com/ray-manaloto/dotfiles-v2.git",
    )
    if scenario in {"branch", "missing-guest-main", "missing-local-main"}:
        git("commit", "-q", "--allow-empty", "-m", "branch")
    head = git("rev-parse", "HEAD")

    stubs = {
        "ssh": """while [[ $1 == -o ]]; do shift 2; done
shift
export HOME="$GUEST_HOME"
cd "$HOME"
if [[ $1 == bash ]]; then exec "$@"; fi
mkdir -p .cache
mktemp -d .cache/gate-pc.XXXXXXXX
""",
        "scp": """while [[ $1 == -o ]]; do shift 2; done
if [[ $1 == *:* ]]; then
    cp "$GUEST_HOME/${1#*:}" "$2"
else
    cp "$1" "$GUEST_HOME/${2#*:}"
fi
""",
        "mise": """if [[ $2 == gate:slot ]]; then
    git rev-parse HEAD > ../junit.xml
fi
""",
    }
    for name, script in stubs.items():
        binary = binaries / name
        binary.write_text("#!/usr/bin/env bash\nset -eu\n" + script)
        binary.chmod(0o755)
    output = subprocess.check_output([GATE], cwd=source, env=env, text=True)
    assert f"transfer={transfer} " in output
    (scratch,) = (guest / ".cache").iterdir()
    assert (scratch / "junit.xml").read_text().strip() == head
    bundle = scratch / "head.bundle"
    if transfer == "cached":
        assert not bundle.exists()
    else:
        header = bundle.read_bytes().split(b"\n\n", 1)[0].splitlines()
        prerequisites = [
            line.split()[0][1:] for line in header if line.startswith(b"-")
        ]
        assert prerequisites == ([basis.encode()] if transfer == "range" else [])
