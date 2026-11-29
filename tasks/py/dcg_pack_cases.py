"""Check each custom dcg pack against its table of expected verdicts, through the real dcg binary.

`tests/fixtures/dcg-cases/<pack>.tsv` lists `deny|allow<TAB>command` lines for
`unix/home/.config/dcg/packs/<pack>.yaml`. Each command goes to `dcg test --stdin` as data with a
config that enables only that pack (dcg's core packs stay on), and the `Decision:` line of
`--explain` must match. Exit 1 on any mismatch or a malformed table. Run by the hk `dcg-packs` step.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "tests/fixtures/dcg-cases"
PACKS = ROOT / "unix/home/.config/dcg/packs"


def pack_id(pack: Path) -> str:
    for line in pack.read_text(encoding="utf-8").splitlines():
        if line.startswith("id: "):
            return line.removeprefix("id: ").strip()
    raise ValueError(f"{pack}: no `id:` line")


def decision(dcg: str, config: Path, command: str) -> str:
    proc = subprocess.run(
        [dcg, "test", "--stdin", "-c", str(config), "--dialect", "posix", "--explain"],
        input=command,
        capture_output=True,
        text=True,
        check=False,
    )
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.strip().startswith("Decision:"):
            return line.split(":", 1)[1].strip().lower()
    # No verdict means dcg itself failed (bad config, crash): report that, not a want/got mismatch.
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or [""]
    return f"no decision (exit {proc.returncode}: {tail[0][:200]})"


def check(dcg: str, table: Path) -> int:
    pack = PACKS / f"{table.stem}.yaml"
    if not pack.is_file():
        sys.stderr.write(f"{table}: no pack {pack.relative_to(ROOT)}\n")
        return 1
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "dcg.toml"
        # json.dumps yields a valid TOML basic string (quotes and backslashes escaped).
        config.write_text(
            f"[packs]\nenabled = [{json.dumps(pack_id(pack))}]\n"
            f"custom_paths = [{json.dumps(str(pack))}]\n",
            encoding="utf-8",
        )
        for n, raw in enumerate(table.read_text(encoding="utf-8").splitlines(), 1):
            if not raw.strip() or raw.startswith("#"):
                continue
            want, sep, command = raw.partition("\t")
            if not sep or want not in ("deny", "allow"):
                sys.stderr.write(
                    f"{table.name}:{n}: expected `deny|allow<TAB>command`\n"
                )
                bad += 1
                continue
            got = decision(dcg, config, command)
            if got != want:
                sys.stderr.write(
                    f"{table.name}:{n}: want {want}, dcg says {got}: {command}\n"
                )
                bad += 1
    return bad


def main() -> int:
    dcg = os.environ.get("DCG_BIN") or shutil.which("dcg")
    if not dcg:
        sys.stderr.write("dcg-pack-cases: dcg not found\n")
        return 1
    bad = sum(check(dcg, table) for table in sorted(CASES.glob("*.tsv")))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
