"""Post-build cleanup decisions (tasks/py/build_cache_cleanup.py, #869): in-use skip, previous-image guards."""

from __future__ import annotations

import json
from pathlib import Path

from tasks_py_loader import load_module

bcc = load_module("build_cache_cleanup")

PREV = "sha256:" + "a" * 64
ENGINE = ["docker"]


def _du(*reclaimable: bool) -> str:
    return "\n".join(
        json.dumps({"ID": str(i), "Reclaimable": r}) for i, r in enumerate(reclaimable)
    )


def _clean(
    responses: dict[str, str | None], *, pc: bool = True, keep_previous: bool = False
):
    ran: list[tuple[str, list[str]]] = []
    failed: list[str] = []

    def probe(argv: list[str]) -> str | None:
        key = next(k for k in responses if k in " ".join(argv))
        return responses[key]

    def fail(label: str) -> int:
        failed.append(label)
        return 1

    rc = bcc.clean_after_build(
        ENGINE,
        cap_gb=80,
        keep_cachemounts=pc,
        skip_when_in_use=pc,
        previous=PREV,
        keep_previous=keep_previous,
        run=lambda label, argv: ran.append((label, argv)) or 0,
        probe=probe,
        log=lambda _text: None,
        fail=fail,
    )
    return rc, [label for label, _ in ran], ran, failed


def test_in_use_records_parse() -> None:
    assert bcc.in_use_records(_du(True, True)) == 0
    assert bcc.in_use_records(_du(True, False, False)) == 2
    assert bcc.in_use_records("") == 0
    assert bcc.in_use_records(None) is None
    assert bcc.in_use_records("not json") is None
    assert bcc.in_use_records(json.dumps({"ID": "x"})) is None


def test_pc_prunes_with_registry_cap_and_drops_the_unused_superseded_image() -> None:
    rc, labels, ran, _ = _clean({"buildx du": _du(True), "dangling": PREV, "ps": ""})
    assert rc == 0 and labels == ["prune build cache", "remove superseded image"]
    assert ran[0][1] == [
        "docker",
        "buildx",
        "prune",
        "--force",
        "--filter",
        "type!=exec.cachemount",
        "--max-used-space",
        "80gb",
    ]


def test_pc_skips_the_prune_while_a_build_holds_records_or_du_is_unreadable() -> None:
    for du in (_du(True, False), None):
        rc, labels, _, _ = _clean({"buildx du": du, "dangling": "", "ps": ""})
        assert rc == 0 and labels == []


def test_previous_image_kept_when_a_container_uses_it_or_swap_deferred() -> None:
    rc, labels, _, _ = _clean(
        {"buildx du": _du(True), "dangling": PREV, "ps": "c0ffee"}
    )
    assert rc == 0 and labels == ["prune build cache"]
    rc, labels, _, _ = _clean(
        {"buildx du": _du(True), "dangling": PREV, "ps": ""}, keep_previous=True
    )
    assert rc == 0 and labels == ["prune build cache"]


def test_unreadable_image_listing_is_a_failed_step() -> None:
    rc, _, _, failed = _clean({"buildx du": _du(True), "dangling": None, "ps": ""})
    assert rc == 1 and failed == ["inspect superseded image"]


def test_mac_prunes_without_du_probe() -> None:
    rc, labels, _, _ = _clean({"dangling": "", "ps": ""}, pc=False)
    assert rc == 0 and labels == ["prune build cache"]


def test_mac_cli_keeps_cache_mounts(capsys) -> None:
    """D171 (#1212): the Mac post-build prune keeps exec.cachemount records, so the next build reuses downloads."""
    rc = bcc.main(["--host", "mac", "--dry-run", "--", "docker"])
    out = capsys.readouterr().out
    assert rc == 0
    assert (
        "would run prune build cache: docker buildx prune --force "
        "--filter type!=exec.cachemount --max-used-space 20gb"
    ) in out


def test_registry_cap_reads_the_real_registry_shape(tmp_path: Path) -> None:
    reg = tmp_path / bcc.REGISTRY
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"retention": {"build_cache_max_used_gb": 42}}))
    assert bcc.registry_cap_gb(tmp_path) == 42
    reg.write_text(json.dumps({"retention": {"build_cache_max_used_gb": True}}))
    try:
        bcc.registry_cap_gb(tmp_path)
    except ValueError:
        pass
    else:
        raise AssertionError("a boolean cap must be refused")
