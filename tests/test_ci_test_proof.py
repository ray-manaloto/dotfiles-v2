"""Check the gate with JUnit from synthetic attempts and actual pytest ID shapes."""

from xml.etree import ElementTree as ET

import pytest
from tasks_py_loader import load_module

gate = load_module("ci_test_proof")
PROOF = "a" * 40 + "-42-2"
NODES = [
    "tests/test_a.py::test_x[key::a.b]",
    "tests/test_a.py::test_x[key::c.d]",
    "tests/sub/test_c.py::TestClass::test_x",
    "tests/test_disk_watch.py::test_real_counters_read_this_process",
]


@pytest.fixture
def attempt(tmp_path):
    folder = tmp_path / f"pytest-{PROOF}-collection"
    folder.mkdir()
    collection = folder / "collection.txt"
    collection.write_text("\n".join(NODES) + "\n\n4 tests collected in 0.31s\n")
    paths = []
    for i, (module, name) in enumerate(
        [
            ("tests.test_a", "test_x[key::a.b]"),
            ("tests.test_a", "test_x[key::c.d]"),
            ("tests.sub.test_c.TestClass", "test_x"),
            ("tests.test_disk_watch", "test_real_counters_read_this_process"),
        ],
        1,
    ):
        folder = tmp_path / f"pytest-{PROOF}-{i}"
        folder.mkdir()
        path = folder / "pytest.xml"
        root = ET.Element("testsuites")
        suite = ET.SubElement(
            root,
            "testsuite",
            name=f"{PROOF}-{i}/4",
            tests="1",
            errors="0",
            failures="0",
            skipped=str(int(i == 4)),
        )
        case = ET.SubElement(
            suite, "testcase", classname=module, name=name, time="0.23"
        )
        if i == 4:
            ET.SubElement(
                case, "skipped", type="pytest.skip", message="libproc is macOS only"
            )
        ET.ElementTree(root).write(path)
        paths.append(path)
    return collection, paths


def test_exact_partition_including_a_known_skip(tmp_path, attempt, capsys):
    gate.verify(tmp_path, PROOF)
    result = capsys.readouterr().out
    assert "Verified 4 unique tests over 4 shards" in result
    assert f"Skipped {NODES[-1]}: libproc is macOS only" in result


@pytest.mark.parametrize(
    "before,after",
    [
        ("a" * 40, "b" * 40),
        ("-42-2", "-22-2"),
        ("-42-2", "-42-1"),
        ("-4/4", "-3/4"),
        ("-4/4", "-4/5"),
        ('tests="1"', 'tests="0"'),
        ('name="test_real_counters_read_this_process"', 'name="unknown"'),
        ("libproc is macOS only", "missing tool"),
        ("pytest.skip", "pytest.xfail"),
        ('failures="0"', 'failures="1"'),
        ("0.23", "nan"),
        ("0.23", "-1"),
    ],
)
def test_rejects_stale_partial_or_unexpected_results(tmp_path, attempt, before, after):
    _, paths = attempt
    path = paths[-1]
    path.write_text(path.read_text().replace(before, after))
    with pytest.raises(ValueError):
        gate.verify(tmp_path, PROOF)


def move(path, old, new):
    """Give a report the identity that another attempt or job would have uploaded."""
    folder = path.parent.with_name(path.parent.name.replace(old, new))
    path.parent.rename(folder)
    moved = folder / path.name
    moved.write_text(moved.read_text().replace(old, new))
    return moved


def test_restarted_shard_counts_with_the_reports_kept_from_attempt_one(
    tmp_path, attempt, capsys
):
    collection, paths = attempt
    for path in [collection, *paths[:3]]:
        move(path, "-42-2", "-42-1")
    gate.verify(tmp_path, PROOF)
    assert "Verified 4 unique tests over 4 shards" in capsys.readouterr().out


def test_newest_attempt_of_a_shard_replaces_the_older_one(tmp_path, attempt):
    _, paths = attempt
    old = tmp_path / paths[0].parent.name.replace("-42-2", "-42-1")
    old.mkdir()
    good = paths[0].read_text()
    bad = good.replace('failures="0"', 'failures="1"')
    (old / "pytest.xml").write_text(bad.replace("-42-2", "-42-1"))
    gate.verify(tmp_path, PROOF)

    (old / "pytest.xml").write_text(good.replace("-42-2", "-42-1"))
    paths[0].write_text(bad)
    with pytest.raises(ValueError, match="incomplete results"):
        gate.verify(tmp_path, PROOF)


@pytest.mark.parametrize(
    "old,new",
    [
        ("a" * 40, "b" * 40),  # another commit
        ("-42-2", "-22-2"),  # another run
        ("-42-2", "-42-3"),  # an attempt after this one
        ("-42-2", "-42-0"),
        ("-42-2-4", "-42-2-04"),
        ("-42-2-4", "-42-2-5"),  # shard 4 is missing
        ("-42-2-4", "-42-2-extra"),
    ],
)
def test_rejects_a_foreign_or_misnumbered_report(tmp_path, attempt, old, new):
    _, paths = attempt
    move(paths[-1], old, new)
    with pytest.raises(ValueError, match="report"):
        gate.verify(tmp_path, PROOF)


def test_rejects_a_missing_collection(tmp_path, attempt):
    collection, _ = attempt
    collection.unlink()
    collection.parent.rmdir()
    with pytest.raises(ValueError, match="collection"):
        gate.verify(tmp_path, PROOF)


def test_duplicate_cannot_hide_a_missing_parameter(tmp_path, attempt):
    _, paths = attempt
    paths[1].write_text(paths[1].read_text().replace("c.d", "a.b"))
    with pytest.raises(ValueError, match="duplicate"):
        gate.verify(tmp_path, PROOF)


def test_missing_shard_fails_even_if_remaining_results_cover_collection(
    tmp_path, attempt
):
    collection, paths = attempt
    collection.write_text("\n".join(NODES[:-1]) + "\n\n3 tests collected in 0.21s\n")
    paths[-1].unlink()
    paths[-1].parent.rmdir()
    with pytest.raises(ValueError, match="shard"):
        gate.verify(tmp_path, PROOF)


@pytest.mark.parametrize(
    "edit",
    [
        "",
        "tests/test_a.py::test_x\n\n1/2 tests collected (1 deselected) in 0.12s",
        "tests/test_a.py::test_x\ntests/test_a.py::test_x\n\n2 tests collected in 0.12s",
        "\n".join([*NODES, "tests/test_new.py::test_missing"])
        + "\n\n5 tests collected in 0.31s",
    ],
)
def test_rejects_empty_filtered_duplicate_or_unfinished_inventory(
    tmp_path, attempt, edit
):
    collection, _ = attempt
    collection.write_text(edit)
    with pytest.raises(ValueError):
        gate.verify(tmp_path, PROOF)
