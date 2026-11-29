"""Check every custom dcg pack against its table of expected verdicts, through the real dcg binary.

Every `unix/home/.config/dcg/packs/<pack>.yaml` must have `tests/fixtures/dcg-cases/<pack>.tsv`, with
lines `deny|allow<TAB>command[<TAB>rule]` (a literal `\\n` in the command is a newline). Each command
goes to `dcg test --stdin` as data with a config that enables only that pack (dcg's core packs stay
on), and the `Decision:` line of `--explain` must match. A deny row naming a rule must be blocked by
that rule (`Rule ID: <pack id>:<rule>`).

Coverage: every destructive pattern in a pack must block at least one deny row, and a pack with
safe_patterns needs at least one allow row. Exit 1 on any mismatch, malformed row, missing table,
table without a pack, or uncovered rule. Run by the hk `dcg-packs` step.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "tests/fixtures/dcg-cases"
PACKS = ROOT / "unix/home/.config/dcg/packs"
RULE_ID = re.compile(r"^\s*Rule ID:\s*(\S+)")


TOP_KEY = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*?)\s*(?:#.*)?$")
NAME_KEY = re.compile(r"^\s+(?:-\s+)?name:\s*(.+?)\s*(?:\s#.*)?$")


def unquote(value: str) -> str:
    return (
        value[1:-1]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\""
        else value
    )


def pack_rules(pack: Path) -> tuple[str, list[str], bool]:
    """The pack id, its destructive pattern names, and whether it declares safe_patterns.

    A small reader for the flat dcg pack layout (no YAML library in the hook's isolated python): top-level
    `key: value` lines, and list items under destructive_patterns whose `name:` may sit on the `- ` line or
    a later one, quoted or not, with trailing comments. Fails closed: a pack with no id or no destructive
    pattern names raises, so a layout this reader misses cannot pass as "every rule covered".
    """
    pack_id, rules, section, has_safe = "", [], "", False
    for line in pack.read_text(encoding="utf-8").splitlines():
        top = TOP_KEY.match(line)
        if top:
            section, value = top.group(1), top.group(2)
            if section == "id":
                pack_id = unquote(value)
            has_safe = has_safe or (
                section == "safe_patterns"
                and value.replace(" ", "") not in ("[]", "~", "null")
            )
            continue
        if section == "destructive_patterns":
            found = NAME_KEY.match(line)
            if found:
                rules.append(unquote(found.group(1)))
    if not pack_id:
        raise ValueError(f"{pack}: no `id:` line")
    if not rules:
        raise ValueError(f"{pack}: no destructive_patterns names found")
    dupes = sorted({r for r in rules if rules.count(r) > 1})
    if dupes:
        raise ValueError(f"{pack}: duplicate destructive pattern names {dupes}")
    return pack_id, rules, has_safe


def real_binary(name: str) -> str | None:
    """The tool's real path, not a mise shim: the shim needs the user's HOME, which decide() replaces."""
    found = shutil.which(name)
    mise = shutil.which("mise")
    if found and mise and "/mise/shims/" in found:
        try:
            proc = subprocess.run(
                [mise, "which", name],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (subprocess.TimeoutExpired, OSError):  # fmt: skip
            return None
        path = proc.stdout.strip()
        return path if proc.returncode == 0 and path else None
    return found


def decide(dcg: str, config: Path, command: str) -> tuple[str, str]:
    """(decision, rule id) for one command; the decision is `no decision (...)` when dcg fails."""
    # Hermetic: no DCG_* overrides, and HOME/XDG point at the temp dir so user config, allowlists and
    # allow-once codes cannot flip a verdict.
    home = str(config.parent)
    env = {k: v for k, v in os.environ.items() if not k.startswith("DCG_")}
    env.update(HOME=home, XDG_CONFIG_HOME=home, XDG_DATA_HOME=home, XDG_STATE_HOME=home)
    argv = [
        dcg,
        "test",
        "--stdin",
        "-c",
        str(config),
        "--dialect",
        "posix",
        "--explain",
    ]
    try:
        proc = subprocess.run(
            argv,
            input=command,
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return "no decision (dcg timed out)", ""
    verdict, rule = "", ""
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.strip().startswith("Decision:") and not verdict:
            verdict = line.split(":", 1)[1].strip().lower()
        found = RULE_ID.match(line)
        if found and not rule:
            rule = found.group(1)
    if verdict:
        return verdict, rule
    # No verdict means dcg itself failed (bad config, crash): report that, not a want/got mismatch.
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or [""]
    return f"no decision (exit {proc.returncode}: {tail[0][:200]})", ""


def check(dcg: str, pack: Path, table: Path) -> int:
    pack_id, rules, has_safe = pack_rules(pack)
    hit: set[str] = set()
    allows = 0
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "dcg.toml"
        # json.dumps yields a valid TOML basic string (quotes and backslashes escaped).
        config.write_text(
            f"[packs]\nenabled = [{json.dumps(pack_id)}]\n"
            f"custom_paths = [{json.dumps(str(pack))}]\n",
            encoding="utf-8",
        )
        for n, raw in enumerate(table.read_text(encoding="utf-8").splitlines(), 1):
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            fields = raw.split("\t")
            want = fields[0]
            # Real tabs separate columns; write a tab inside a command as \t and a newline as \n.
            command = (
                fields[1].replace("\\n", "\n").replace("\\t", "\t")
                if len(fields) > 1
                else ""
            )
            named = fields[2].strip() if len(fields) > 2 else ""
            if (
                len(fields) > 3
                or want not in ("deny", "allow")
                or not command.strip()
                or (named and (want != "deny" or named not in rules))
            ):
                sys.stderr.write(
                    f"{table.name}:{n}: expected `deny|allow<TAB>command[<TAB>rule]`"
                    " (rule only on deny rows, and one of the pack's destructive patterns)\n"
                )
                bad += 1
                continue
            got, rule = decide(dcg, config, command)
            if got != want:
                sys.stderr.write(
                    f"{table.name}:{n}: want {want}, dcg says {got}: {command}\n"
                )
                bad += 1
                continue
            allows += want == "allow"
            short = (
                rule.removeprefix(f"{pack_id}:")
                if rule.startswith(f"{pack_id}:")
                else ""
            )
            if short and want == "deny":
                hit.add(short)
            if named and short != named:
                sys.stderr.write(
                    f"{table.name}:{n}: want rule {named}, dcg names {rule or 'none'}: {command}\n"
                )
                bad += 1
    for rule in rules:
        if rule not in hit:
            sys.stderr.write(
                f"{table.name}: no deny row is blocked by {pack_id}:{rule}\n"
            )
            bad += 1
    if has_safe and not allows:
        sys.stderr.write(
            f"{table.name}: {pack.name} has safe_patterns but no allow row\n"
        )
        bad += 1
    return bad


def main() -> int:
    dcg = os.environ.get("DCG_BIN") or real_binary("dcg")
    if not dcg:
        sys.stderr.write(
            "dcg-pack-cases: no runnable dcg (not on PATH, or a mise shim with no installed version)\n"
        )
        return 1
    packs = {p.stem: p for p in sorted(PACKS.glob("*.yaml"))}
    tables = {t.stem: t for t in sorted(CASES.glob("*.tsv"))}
    bad = 0
    for stem in sorted(packs.keys() - tables.keys()):
        sys.stderr.write(
            f"dcg-pack-cases: pack {stem}.yaml has no table tests/fixtures/dcg-cases/{stem}.tsv\n"
        )
        bad += 1
    for stem in sorted(tables.keys() - packs.keys()):
        sys.stderr.write(f"dcg-pack-cases: table {stem}.tsv has no pack {stem}.yaml\n")
        bad += 1
    for stem in sorted(packs.keys() & tables.keys()):
        try:
            bad += check(dcg, packs[stem], tables[stem])
        except ValueError as exc:
            sys.stderr.write(f"dcg-pack-cases: {exc}\n")
            bad += 1
    if not packs:
        sys.stderr.write("dcg-pack-cases: no custom packs found\n")
        bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
