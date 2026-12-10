"""Family parameters shared by the sweep brief, check, status and reprioritize tasks."""

from __future__ import annotations

import re

FAMILY_ORDER = (
    "renovate",
    "python",
    "jsts",
    "ai-clis",
    "hk",
    "cpp",
    "mise",
    "github",
    "devops",
    "apt",
)

FAMILIES = {
    "renovate": {
        "title": "Renovate-managed dependency bumps",
        "upstream": [
            "renovatebot/renovate",
            "ray-manaloto/renovate-config",
            "risu729/renovate-config",
        ],
        "preset": (
            "ray-manaloto/renovate-config (mirrors risu729/renovate-config); "
            "official base preset is renovatebot/config:recommended"
        ),
        "pins": [
            ".github/renovate.json5 (extends tag, custom managers, packageRules)",
            "npm:renovate in unix/home/.config/mise/config.toml",
            "docs/deps/renovate.md",
        ],
        "tools": ["renovate"],
        "history_terms": ["renovate", "automerge", "relock"],
        "focus": [
            "preset gap against risu729/renovate-config",
            "custom manager coverage for every hand-pinned file",
            "held deps, grouping and automerge rules",
        ],
    },
    "python": {
        "title": "Python runtime and packages",
        "upstream": [
            "python/cpython",
            "astral-sh/uv",
            "astral-sh/ruff",
            "astral-sh/ty",
            "pytest-dev/pytest",
        ],
        "preset": (
            "no dedicated preset: uv.lock plus Renovate own the graph; "
            "compare with risu729/dotfiles for mise pypi pinning"
        ),
        "pins": [
            "pyproject.toml ([project], [dependency-groups], ruff/ty/pytest config)",
            "uv.lock",
            "[tools] python, uv, ruff, ty and pypi:* in "
            "unix/home/.config/mise/config.toml",
        ],
        "tools": [
            "python",
            "uv",
            "ruff",
            "ty",
            "pytest",
            "gcovr",
            "repowise",
            "google-colab-cli",
            "kaggle",
            "modal",
            "oci-cli",
            "swig",
        ],
        "history_terms": ["python", "uv lock", "ruff", "pytest"],
        "focus": [
            "python floor vs pyproject requires-python",
            "lockfile freshness and uv exclude-newer policy",
            "ruff/ty rule coverage and pytest plugins",
        ],
    },
    "jsts": {
        "title": "Node, Bun and npm-packaged tools",
        "upstream": [
            "nodejs/node",
            "oven-sh/bun",
            "pnpm/pnpm",
            "prettier/prettier",
        ],
        "preset": (
            "no dedicated preset: mise npm/aqua backends plus aube locks; "
            "compare with risu729/dotfiles"
        ),
        "pins": [
            "[tools] node, bun, pnpm, prettier and npm:* in "
            "unix/home/.config/mise/config.toml",
            "unix/home/.config/opencode/opencode.json (npm plugins)",
            "unix/home/.config/mise/locks/ (aube npm sidecars)",
        ],
        "tools": [
            "node",
            "bun",
            "pnpm",
            "prettier",
            "@vercel/board",
            "ctx7",
            "openwiki",
            "skills",
            "apify-cli",
            "firecrawl-cli",
            "zcode-app-cli",
            "@opencode/browse",
        ],
        "history_terms": ["node", "npm", "bun", "aube"],
        "focus": [
            "prerelease pins (npm hyphenated versions need prerelease = true)",
            "aube lock sidecars vs mise.lock digests",
            "opencode plugin versions",
        ],
    },
    "ai-clis": {
        "title": "AI harness CLIs (native installers)",
        "upstream": [
            "anthropics/claude-code",
            "openai/codex",
            "sst/opencode",
            "vendor install docs for agy (Antigravity), hermes and zcode",
        ],
        "preset": (
            "native vendor installers only (never mise); compare with "
            "risu729/skills for skill packaging"
        ),
        "pins": [
            "mise.toml [tasks.bootstrap] (bootstrap:claude, bootstrap:opencode)",
            "npm:zcode-app-cli in unix/home/.config/mise/config.toml",
            "unix/home/.config/opencode/opencode.json",
            "unix/home/.gemini/, unix/home/.codex/, unix/home/.claude/",
        ],
        "tools": ["claude", "codex", "agy", "opencode", "hermes", "zcode", "openai"],
        "history_terms": ["claude", "codex", "agy", "opencode", "hermes"],
        "focus": [
            "new CLI flags and headless modes",
            "model pins and free-tier limits",
            "config schema drift (opencode.json, codex config, agy settings)",
        ],
    },
    "hk": {
        "title": "hk hooks and the shared preset",
        "upstream": [
            "jdx/hk",
            "ray-manaloto/hk-config",
            "risu729/hk-config",
        ],
        "preset": (
            "ray-manaloto/hk-config (mirrors risu729/hk-config) plus the "
            "official jdx/hk Builtins"
        ),
        "pins": [
            "hk.pkl (preset imports, Builtins.pkl tag)",
            "[tools] hk in unix/home/.config/mise/config.toml",
            "GATE_INERT_BASELINE and GATE_INERT_BASELINE_HK in tasks/py/doctor_checks.py",
        ],
        "tools": ["hk"],
        "history_terms": ["hk", "pre-push", "gate baseline"],
        "focus": [
            "new upstream linters or hook steps",
            "preset gap against hk-config",
            "gate baseline regeneration after an hk bump",
        ],
    },
    "cpp": {
        "title": "C++26 toolchain and container image",
        "upstream": [
            "llvm/llvm-project",
            "ray-manaloto/toolchains (clang-p2996)",
            "kitware/cmake",
            "ninja-build/ninja",
            "rui314/mold",
            "microsoft/vcpkg",
        ],
        "preset": (
            "official upstream pins; readiness policy is D45 and "
            "docs/project-containers.md"
        ),
        "pins": [
            "unix/home/.config/mise/config.container-cpp.toml",
            "unix/home/.config/mise/config.container.toml (clang-p2996)",
            "docker/ubuntu/Dockerfile (LLVM_VER and sha256 ARGs, apt packages)",
            "[tools] cmake, ninja, mold, vcpkg in unix/home/.config/mise/config.toml",
        ],
        "tools": ["clang-p2996", "cmake", "ninja", "mold", "vcpkg", "gcc", "swig"],
        "history_terms": ["clang", "llvm", "cmake", "cpp-modules", "reflection"],
        "focus": [
            "LLVM tarball pins need hand-edited sha256 ARGs",
            "clang-p2996 vs apt.llvm.org overlap",
            "C++26 readiness probe coverage",
        ],
    },
    "mise": {
        "title": "mise itself and its bootstrap pins",
        "upstream": ["jdx/mise", "jdx/packslip"],
        "preset": "official jdx/mise; compare with risu729/dotfiles bootstrap",
        "pins": [
            "min_version in mise.toml and in unix/home/.config/mise/config.toml",
            "ghcr.io/jdx/mise digest in docker/ubuntu/Dockerfile",
            "MISE_VER and PACKSLIP pins in tasks/vm/up and tasks/pc/up",
            "mise floor in tasks/env/doctor, AGENTS.md prose and the mise-bootstrap-ops skill",
        ],
        "tools": ["mise", "packslip"],
        "history_terms": ["mise", "bootstrap", "packslip"],
        "focus": [
            "min_version parity across every pin site",
            "new bootstrap, lockfile or dotfile-group features",
            "packslip provenance pin bumps",
        ],
    },
    "github": {
        "title": "GitHub CLI, Actions and shipping tooling",
        "upstream": [
            "cli/cli",
            "ray-manaloto/shipkit",
            "ray-manaloto/actions",
            "github/gh-stack",
            "github/gh-actions-lock",
        ],
        "preset": "ray-manaloto/actions and ray-manaloto/shipkit",
        "pins": [
            ".github/workflows/*.yml action SHAs",
            "[tools] github-cli, gh-stack, gh-actions-lock, shipkit, ghalint, pinact",
            "unix/home/.config/mise/assets/reviewer-plugins.json",
        ],
        "tools": [
            "gh",
            "github-cli",
            "shipkit",
            "gh-stack",
            "gh-actions-lock",
            "ghalint",
            "pinact",
        ],
        "history_terms": ["gh", "github actions", "shipkit", "pr:ship"],
        "focus": [
            "workflow action majors with breaking inputs",
            "shipkit protocol changes",
            "runner image pins (gha-runner Dockerfile)",
        ],
    },
    "devops": {
        "title": "Runtime, container and remote-host tooling",
        "upstream": [
            "tailscale/tailscale",
            "docker/buildx",
            "cirruslabs/tart",
            "jdx/pitchfork",
            "jdx/fnox",
            "FiloSottile/age",
            "ollama/ollama",
        ],
        "preset": "no dedicated preset",
        "pins": [
            "unix/home/.config/mise/config.toml",
            "unix/home/.config/mise/config.macos.toml",
            "unix/home/.config/mise/config.pc.toml (ollama)",
            "unix/home/.config/mise/config.container.toml (http:tailscale)",
        ],
        "tools": [
            "tailscale",
            "docker",
            "buildx",
            "tart",
            "pitchfork",
            "fnox",
            "doppler",
            "age",
            "cloud-sql-proxy",
            "firebase",
            "doctl",
            "oci-cli",
            "modal",
            "ollama",
        ],
        "history_terms": ["tailscale", "docker", "pitchfork", "fnox", "ollama"],
        "focus": [
            "held deps (tailscale floor >= 1.104.4)",
            "multi-site pins (ollama is pinned in three places)",
            "service unit or launchd changes",
        ],
    },
    "apt": {
        "title": "Ubuntu apt packages and the archive snapshot",
        "upstream": [
            "Ubuntu 26.10 archive (stonking)",
            "snapshot.ubuntu.com",
            "docs/deps/apt-pins.md",
        ],
        "preset": (
            "official Ubuntu archive; the snapshot is pinned in "
            "unix/home/.config/mise/assets/container/apt-snapshot.conf"
        ),
        "pins": [
            "apt:* entries in unix/home/.config/mise/config.container*.toml",
            "unix/home/.config/mise/assets/container/apt-snapshot.conf",
            "docker/ubuntu/Dockerfile apt packages",
        ],
        "tools": ["apt:"],
        "history_terms": ["apt", "snapshot", "ubuntu package"],
        "focus": [
            "apt pin freshness and APT::Snapshot age",
            "package removals from the snapshot",
            "Dockerfile packages that bypass mise pins",
        ],
    },
}


def family(name: str) -> dict | None:
    """Return one family entry, or None when the name is unknown."""
    return FAMILIES.get(name)


def normalize_tool(tool: str) -> str:
    """Drop a mise backend prefix and any owner/repo path from a tool name."""
    name = tool.strip().lower()
    if name.startswith("apt:"):
        return name
    if ":" in name:
        name = name.split(":", 1)[1]
    if name.startswith("@"):
        return name
    return name.rsplit("/", 1)[-1]


def family_for_tool(tool: str) -> str | None:
    """Map a mise tool name to a sweep family by exact or hyphen-prefixed match.

    When a tool is listed in two families, the first family in
    ``FAMILY_ORDER`` wins; see ``shared_tools`` (surfaced by ``sweep:status``)
    so the precedence is never silent.
    """
    normalized = normalize_tool(tool)
    if normalized.startswith("apt:"):
        return "apt"
    for family_name in FAMILY_ORDER:
        for marker in FAMILIES[family_name]["tools"]:
            marker = marker.lower()
            if normalized == marker or normalized.startswith(marker + "-"):
                return family_name
    return None


def shared_tools() -> dict:
    """Tools claimed by more than one family, mapped to their families in order."""
    owners: dict[str, list[str]] = {}
    for family_name in FAMILY_ORDER:
        for marker in FAMILIES[family_name]["tools"]:
            owners.setdefault(marker.lower(), []).append(family_name)
    return {tool: names for tool, names in sorted(owners.items()) if len(names) > 1}


SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def valid_segment(value: str) -> bool:
    """True when value is one safe path segment (no separators, no dot-only).

    PLAN_IDs and report names become path components under ``.planning/``;
    anything else (``..``, ``/``, ``\\``, leading dot) is rejected so a
    crafted id cannot traverse out of the plan directory.
    """
    return bool(value) and SEGMENT.fullmatch(value) is not None
