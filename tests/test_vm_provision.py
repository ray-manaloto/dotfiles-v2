"""Unit tests for fresh Tart VM disk verification and base-image cleanup logic."""

import pytest
from tasks_py_loader import load_module

vm = load_module("vm_provision")


def _disk_and_data(container_size=186_100_000_000, disk_size=192_000_000_000):
    disk = {
        "Size": disk_size,
        "Partitions": [
            {"Content": "Apple_APFS_ISC"},
            {"Content": "Apple_APFS", "DeviceIdentifier": "disk0s2"},
            {"Content": "Apple_APFS_Recovery", "Size": 5_400_000_000},
        ],
    }
    data = {
        "APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}],
        "APFSContainerSize": container_size,
        "MountPoint": "/System/Volumes/Data",
    }
    return disk, data


def test_verify_requires_data_growth_and_intact_recovery():
    disk, data = _disk_and_data(container_size=134_100_000_000)
    with pytest.raises(vm.CapacityPendingError, match="has not expanded"):
        vm.verify([disk], data, 192)

    data["APFSContainerSize"] = 186_100_000_000
    vm.verify([disk], data, 192)

    with pytest.raises(SystemExit, match="physical disk"):
        vm.verify([{**disk, "Size": 140_000_000_000}], data, 192)
    with pytest.raises(SystemExit, match="physical store"):
        vm.verify([disk], {**data, "APFSPhysicalStores": []}, 192)
    disk["Partitions"].pop()
    with pytest.raises(SystemExit, match="Recovery"):
        vm.verify([disk], data, 192)


def test_wait_for_capacity_retries_pending_expansion_and_stops_on_layout_error():
    disk, undersized = _disk_and_data(container_size=134_100_000_000)
    _, resized = _disk_and_data(container_size=186_100_000_000)
    states = iter([([disk], undersized), ([disk], undersized), ([disk], resized)])
    now = [0.0]
    sleeps = []

    def fake_sleep(sec):
        sleeps.append(sec)
        now[0] += sec

    vm.wait_for_capacity(
        lambda: next(states),
        192,
        timeout=10,
        interval=2,
        sleep=fake_sleep,
        monotonic=lambda: now[0],
    )
    assert sleeps == [2, 2]

    # Times out with SystemExit if APFS never expands.
    now[0] = 0.0
    with pytest.raises(SystemExit, match="has not expanded"):
        vm.wait_for_capacity(
            lambda: ([disk], undersized),
            192,
            timeout=4,
            interval=2,
            sleep=fake_sleep,
            monotonic=lambda: now[0],
        )

    # Missing Recovery fails immediately without sleeping.
    disk["Partitions"].pop()
    sleeps.clear()
    with pytest.raises(SystemExit, match="Recovery"):
        vm.wait_for_capacity(
            lambda: ([disk], resized),
            192,
            timeout=10,
            interval=2,
            sleep=fake_sleep,
            monotonic=lambda: now[0],
        )
    assert sleeps == []


@pytest.mark.parametrize("linked", [False, True])
def test_prepare_removes_extras_and_preserves_unrelated_lines_and_links(
    tmp_path, linked
):
    profile = tmp_path / ".profile"
    zsh = tmp_path / ".zprofile"
    keep = (
        b'if which rbenv > /dev/null; then eval "$(rbenv init -)"; fi\n'
        b"export ANDROID_HOME=$HOME/android-sdk\nexport ANDROID_SDK_ROOT=$ANDROID_HOME\n"
        b"export FLUTTER_HOME=$HOME/flutter\nexport PATH=$HOME/my-android-sdk:$PATH"
    )
    original = (
        b"export PATH=$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator\n"
        b"export PATH=$HOME/flutter:$HOME/flutter/bin/:$HOME/flutter/bin/cache/dart-sdk/bin:$PATH\n"
    ) + keep
    zsh.write_bytes(original)
    if linked:
        profile.symlink_to(zsh)
    else:
        profile.write_bytes(original)
    extras = [tmp_path / name for name in vm.EXTRAS]
    for directory in extras:
        directory.mkdir()
        (directory / "file").touch()
    vm.prepare(tmp_path)
    vm.prepare(tmp_path)
    assert not any(directory.exists() for directory in extras)
    assert profile.is_symlink() == linked
    assert profile.read_bytes() == zsh.read_bytes() == keep


def test_prepare_refuses_unexpected_symlinks_before_any_change(tmp_path):
    profile = tmp_path / ".zprofile"
    profile.write_bytes(next(iter(vm.BASE_LINES)))
    (tmp_path / "flutter").mkdir()
    (tmp_path / ".rbenv").symlink_to(tmp_path)
    with pytest.raises(SystemExit):
        vm.prepare(tmp_path)
    assert (tmp_path / "flutter").exists() and profile.read_bytes()

    (tmp_path / ".rbenv").unlink()
    other = tmp_path / "other"
    other.write_bytes(b"keep\n")
    (tmp_path / ".profile").symlink_to(other)
    with pytest.raises(SystemExit, match="unexpected symlink"):
        vm.prepare(tmp_path)
    assert (tmp_path / "flutter").exists() and other.read_bytes() == b"keep\n"
