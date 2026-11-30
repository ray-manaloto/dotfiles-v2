# Source of truth: ray-manaloto/dotfiles-v2 .github/openai-review/; edit there and sync.
"""Repository policy loaded only from the trusted pipeline checkout."""

import json
import re
from pathlib import Path

POLICY_VALUES = {
    "$schema": ("./repo.schema.json",),
    "automatic_private_consent": (None, "ALLOW_PRIVATE_AUTOMATIC"),
    "autofix_transport": ("codex-action", "responses"),
    "decline_channel": ("outputs", "artifact"),
}
PROTECTED_LISTS = ("protected_files", "protected_directory_components")
POLICY_KEYS = {
    *POLICY_VALUES,
    *PROTECTED_LISTS,
    "autofix_path_pattern",
    "protect_test_fixtures",
}
# Optional: the Decisions severity floor for posting (zero-based low-to-critical score).
# Absent means triage.MIN_SEVERITY, so each repository opts in after its own shadow period.
OPTIONAL_KEYS = {"triage_min_severity"}
MAX_SEVERITY_SCORE = 3

# Every alternative has a literal directory root. The remaining syntax permits
# only the supported Python filename and subdirectory patterns.
LITERAL_ROOT = r"(?:(?:\\\.)?[A-Za-z0-9_-]+/)+"
AUTOFIX_PATH_SHAPE = re.compile(
    rf"^(?:{LITERAL_ROOT}|\(\?:{LITERAL_ROOT}(?:\|{LITERAL_ROOT})+\))"
    rf"(?:\(\?:\[A-Za-z0-9_-\]\+/\)\*|\(\?:{LITERAL_ROOT}\)\?)?"
    r"\[A-Za-z0-9_-\]\+\\\.py(?![\s\S])"
)
PATH_COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")


def load_repo_config(path):
    policy = json.loads(path.read_bytes())
    if not isinstance(policy, dict) or not (
        POLICY_KEYS <= policy.keys() <= POLICY_KEYS | OPTIONAL_KEYS
    ):
        raise ValueError("Invalid repository policy keys")
    if "triage_min_severity" in policy:
        floor = policy["triage_min_severity"]
        # Type check, then a range check with no float conversion: rejects bool, inf, NaN and huge ints.
        if type(floor) not in (int, float) or not 0 <= floor <= MAX_SEVERITY_SCORE:
            raise ValueError("Invalid repository policy triage_min_severity")
    for key, values in POLICY_VALUES.items():
        if policy[key] not in values:
            raise ValueError(f"Invalid repository policy {key}")
    if not isinstance(policy["protect_test_fixtures"], bool):
        raise ValueError("Invalid repository policy protect_test_fixtures")
    for key in PROTECTED_LISTS:
        items = policy[key]
        if (
            not isinstance(items, list)
            or not items
            or not all(
                isinstance(item, str) and PATH_COMPONENT.fullmatch(item)
                for item in items
            )
            or len(items) != len(set(items))
        ):
            raise ValueError(f"Invalid repository policy {key}")

    pattern = policy["autofix_path_pattern"]
    if not isinstance(pattern, str):
        raise ValueError("Invalid repository policy autofix_path_pattern")
    if not AUTOFIX_PATH_SHAPE.fullmatch(pattern):
        raise ValueError(
            "Autofix paths must use literal directory roots and Python filenames"
        )
    re.compile(pattern)
    return policy


REPO_CONFIG = load_repo_config(Path(__file__).with_name("repo.json"))
