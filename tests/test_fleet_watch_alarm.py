"""Exercise the local Monitor transport without touching any real session."""

import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from filelock import Timeout

from fleet import watch, watch_alarm, watch_run


def test_receive_one_line_per_send(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    directory = Path(".")
    assert not watch_alarm.send(directory, "unreachable")
    with watch_alarm.receiver(directory) as server, ThreadPoolExecutor(1) as pool:
        server.settimeout(5)
        with pytest.raises(Timeout), watch_alarm.receiver(directory):
            pytest.fail("a second Monitor displaced the lead")
        for invalid in ("", " ", "a\nb", "\x1b[2J", "🌱", "a" * 513):
            assert not watch_alarm.send(directory, invalid)
        for line in ("STANDS-STILL pc/t5 idle 15 min", "ISSUES #123", "x" * 512):
            future = pool.submit(watch_alarm.send, directory, line)
            watch_alarm.forward(server)
            assert future.result()
            assert capsys.readouterr().out == line + "\n"
    assert not watch_alarm.send(directory, "gone")


def test_closed_output_is_not_a_receipt(tmp_path, monkeypatch):
    class ClosedOutput(io.StringIO):
        def flush(self):
            raise BrokenPipeError

    monkeypatch.chdir(tmp_path)
    with watch_alarm.receiver(Path(".")) as server, ThreadPoolExecutor(1) as pool:
        server.settimeout(5)
        future = pool.submit(watch_alarm.send, Path("."), "alarm")
        with monkeypatch.context() as mp:
            mp.setattr(watch_alarm.sys, "stdout", ClosedOutput())
            with pytest.raises(BrokenPipeError):
                watch_alarm.forward(server)
        assert not future.result()


def test_listen_uses_state_directory_without_collecting(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        watch_run.core, "detect_local_host", lambda _: watch_run.core.FleetHost.MAC
    )
    received = []
    monkeypatch.setattr(watch_alarm, "listen", received.append)
    assert watch.main(True, listen=True) == 2
    assert watch.main(False, listen=True) == 0
    assert received == [tmp_path / ".local/state/dotfiles-v2/fleet-watch"]
    assert not list(tmp_path.rglob("*.json"))
