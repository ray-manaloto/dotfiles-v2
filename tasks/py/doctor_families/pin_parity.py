"""Pin-parity family (D138): moved verbatim from doctor_checks.py.

Owns the mise-version-parity check: pinned mise versions must match across
Dockerfile, tasks/vm/up, tasks/pc/up, env:doctor, CI workflows, AGENTS.md,
the mise-bootstrap-ops skill, and config min_version pins. Registered as the
"mise-version-parity" family; doctor_checks.py delegates to it so the check
name, CLI subcommand and test-facing wrapper are unchanged.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from doctor_families import CheckResult, register


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _mise_action_with_version(lines: list[str], uses_idx: int) -> str | None:
    """Return `with.version` of the workflow step whose `uses:` is on `uses_idx`.

    Keys of a step mapping may come in any order, so this reads the whole step
    block and only accepts `version:` directly under that step's `with:`.
    """
    start = uses_idx
    while start >= 0 and not re.match(r"^\s*-\s", lines[start]):
        start -= 1
    if start < 0:
        return None
    item = re.match(r"^(\s*)-\s+", lines[start])
    assert item is not None
    item_indent, key_indent = len(item.group(1)), item.end()
    end = start + 1
    while end < len(lines) and (
        not lines[end].strip() or _indent(lines[end]) > item_indent
    ):
        end += 1
    block = lines[start:end]
    for i, row in enumerate(block):
        row_key = row[key_indent:] if i else row[item.end() :]
        if (i and _indent(row) != key_indent) or not re.match(
            r"with:\s*(?:#.*)?$", row_key
        ):
            continue
        child_indent = None
        for child in block[i + 1 :]:
            if not child.strip():
                continue
            if _indent(child) <= key_indent:
                break
            child_indent = child_indent or _indent(child)
            if _indent(child) != child_indent:
                continue
            m = re.match(r"^\s*version:\s*['\"]?([0-9]{4}\.[0-9]+\.[0-9]+)", child)
            if m:
                return m.group(1)
    return None


def check_mise_version_parity(repo_root: Path) -> list[str]:
    """Verify pinned mise versions match across Dockerfile, vm:up, pc:up, env:doctor, CI workflows, AGENTS.md, and configs."""
    errors: list[str] = []
    observed: dict[str, str] = {}

    dockerfile = repo_root / "docker" / "ubuntu" / "Dockerfile"
    if dockerfile.is_file():
        m = re.search(
            r"FROM\s+(?:ghcr\.io/jdx|jdxcode)/mise:([0-9]+\.[0-9]+\.[0-9]+)@",
            dockerfile.read_text(encoding="utf-8"),
        )
        if m:
            observed["docker/ubuntu/Dockerfile"] = m.group(1)
        else:
            errors.append(
                "mise-version-parity: missing pinned mise image in docker/ubuntu/Dockerfile"
            )

    vm_up = repo_root / "tasks" / "vm" / "up"
    if vm_up.is_file():
        m = re.search(
            r'^MISE_VER="([0-9]+\.[0-9]+\.[0-9]+)"',
            vm_up.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if m:
            observed["tasks/vm/up"] = m.group(1)
        else:
            errors.append("mise-version-parity: missing MISE_VER in tasks/vm/up")

    pc_up = repo_root / "tasks" / "pc" / "up"
    if pc_up.is_file():
        pc_text = pc_up.read_text(encoding="utf-8")
        m = re.search(r'^MISE_VER="([0-9]+\.[0-9]+\.[0-9]+)"', pc_text, re.MULTILINE)
        if m:
            observed["tasks/pc/up"] = m.group(1)
        else:
            errors.append("mise-version-parity: missing MISE_VER in tasks/pc/up")
        if vm_up.is_file():
            pin_re = re.compile(r'^PACKSLIP_MISE_PIN="(ps1_[a-z0-9]+)"', re.MULTILINE)
            vm_pin = pin_re.search(vm_up.read_text(encoding="utf-8"))
            pc_pin = pin_re.search(pc_text)
            if not vm_pin or not pc_pin:
                errors.append(
                    "mise-version-parity: missing PACKSLIP_MISE_PIN in tasks/vm/up or tasks/pc/up"
                )
            elif vm_pin.group(1) != pc_pin.group(1):
                errors.append(
                    "mise-version-parity: PACKSLIP_MISE_PIN skew between tasks/vm/up "
                    f"({vm_pin.group(1)}) and tasks/pc/up ({pc_pin.group(1)})"
                )

    workflows_dir = repo_root / ".github" / "workflows"
    if workflows_dir.is_dir():
        for wf in sorted(workflows_dir.glob("*.y*ml")):
            lines = wf.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                if "jdx/mise-action@" not in line:
                    continue
                found = _mise_action_with_version(lines, idx)
                rel = f"{wf.relative_to(repo_root)}:{idx + 1}"
                if found:
                    observed[rel] = found
                else:
                    errors.append(
                        f"mise-version-parity: {rel} uses jdx/mise-action without a pinned `version:`"
                    )

    agents_md = repo_root / "AGENTS.md"
    if agents_md.is_file():
        for ver in sorted(
            set(
                re.findall(
                    r"mise[ :]([0-9]{4}\.[0-9]+\.[0-9]+)",
                    agents_md.read_text(encoding="utf-8"),
                )
            )
        ):
            observed[f"AGENTS.md ({ver})"] = ver

    skill_md = (
        repo_root
        / "unix"
        / "home"
        / ".agents"
        / "skills"
        / "mise-bootstrap-ops"
        / "SKILL.md"
    )
    if skill_md.is_file():
        for ver in sorted(
            set(
                re.findall(
                    r"mise[ :]([0-9]{4}\.[0-9]+\.[0-9]+)",
                    skill_md.read_text(encoding="utf-8"),
                )
            )
        ):
            observed[f"mise-bootstrap-ops/SKILL.md ({ver})"] = ver

    pc_doctor = repo_root / "tasks" / "pc" / "doctor"
    if pc_doctor.is_file():
        pc_doctor_text = re.sub(
            r"(?m)^\s*#.*$", "", pc_doctor.read_text(encoding="utf-8")
        )
        if re.search(r"[0-9]{4}\.[0-9]+\.[0-9]+", pc_doctor_text):
            errors.append(
                "mise-version-parity: tasks/pc/doctor hardcodes a mise version; derive it from MISE_VER in tasks/pc/up"
            )
        elif not (
            re.search(
                r"\$\(mise --version\)\s*==[^\n]*EXPECTED_MISE_VER", pc_doctor_text
            )
            and re.search(r"EXPECTED_MISE_VER=%q", pc_doctor_text)
            and re.search(r"(?<![A-Z_])MISE_VER=", pc_doctor_text)
        ):
            errors.append(
                "mise-version-parity: tasks/pc/doctor must compare `mise --version` to EXPECTED_MISE_VER, exported from MISE_VER in tasks/pc/up"
            )

    env_doctor = repo_root / "tasks" / "env" / "doctor"
    if env_doctor.is_file():
        ed_text = env_doctor.read_text(encoding="utf-8")
        ed_vers = re.findall(r'"([0-9]{4}\.[0-9]+\.[0-9]+)"', ed_text)
        if not ed_vers:
            errors.append(
                "mise-version-parity: missing mise version check in tasks/env/doctor"
            )
        elif len(set(ed_vers)) != 1:
            errors.append(
                f"mise-version-parity: inconsistent versions in tasks/env/doctor: {sorted(set(ed_vers))}"
            )
        else:
            observed["tasks/env/doctor"] = ed_vers[0]

    for rel_toml in ("mise.toml", "unix/home/.config/mise/config.toml"):
        p = repo_root / rel_toml
        if p.is_file():
            data = tomllib.loads(p.read_text(encoding="utf-8"))
            mv = data.get("min_version")
            if isinstance(mv, str) and mv:
                observed[rel_toml] = mv
            else:
                errors.append(f"mise-version-parity: missing min_version in {rel_toml}")

    unique_vers = set(observed.values())
    if len(unique_vers) > 1:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(observed.items()))
        errors.append(f"mise-version-parity: version skew detected: {summary}")
    return errors


@register("mise-version-parity")
def check_family(repo_root: Path) -> CheckResult:
    return CheckResult(
        name="mise-version-parity",
        errors=check_mise_version_parity(repo_root),
        message="mise version parity verified",
    )
