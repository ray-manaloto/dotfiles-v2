"""Exercise the local Monitor transport without touching any real session."""

import io
import os
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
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


class ClosedOutput(io.StringIO):
    def flush(self):
        raise BrokenPipeError


def test_closed_output_is_not_a_receipt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with watch_alarm.receiver(Path(".")) as server, ThreadPoolExecutor(1) as pool:
        server.settimeout(5)
        future = pool.submit(watch_alarm.send, Path("."), "alarm")
        with monkeypatch.context() as mp:
            mp.setattr(watch_alarm.sys, "stdout", ClosedOutput())
            with pytest.raises(BrokenPipeError):
                watch_alarm.forward(server)
        assert not future.result()


def test_listener_ends_with_its_reader(tmp_path, monkeypatch):
    """ssh leaves the listener on pc behind when its Monitor ends (#1695)."""
    monkeypatch.chdir(tmp_path)
    reader, writer = os.pipe()
    with os.fdopen(writer, "w") as output, ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(watch_alarm.sys, "stdout", output)
        listener = pool.submit(watch_alarm.listen, Path("."))
        while not watch_alarm.send(Path("."), "alarm"):
            assert not listener.done()
        assert os.read(reader, 99) == b"alarm\n"
        assert not listener.done()
        os.close(reader)
        try:
            listener.result(5)
        finally:
            watch_alarm.send(Path("."), "stop a listener that did not notice")
    with watch_alarm.receiver(Path(".")):
        pass  # The next Monitor can start at once.


def test_only_a_confirmed_line_is_a_receipt(tmp_path, monkeypatch):
    """A Mac that is asleep or off the network leaves its ssh connection open (#1695)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(watch_alarm, "_CONFIRM", 2)
    heard = []
    for reply in (b"", b"x", b"+"):
        (out, stdout), (stdin, back) = os.pipe(), os.pipe()

        def mac(out=out, back=back, reply=reply):
            heard.append(os.read(out, 99))
            os.write(back, reply)

        with (
            ThreadPoolExecutor(2) as pool,
            os.fdopen(stdout, "w") as output,
            os.fdopen(stdin) as answers,
        ):
            monkeypatch.setattr(watch_alarm.sys, "stdout", output)
            monkeypatch.setattr(watch_alarm.sys, "stdin", answers)
            listener = pool.submit(watch_alarm.listen, Path("."), True)
            pool.submit(mac)
            before, sent = len(heard), False
            while len(heard) == before and not listener.done():
                sent = watch_alarm.send(Path("."), "alarm")
            os.close(back)
            try:
                ended = listener.result(5)
            finally:
                os.close(out)
                wait([listener], 5)  # It still needs the pipes to notice that.
        assert sent is (reply == b"+")
        assert ended is sent  # After a miss it ends, so a late answer confirms nothing.
    assert heard == [b"alarm\n"] * 3  # A lost answer repeats the alarm.


def test_mac_confirms_a_line_and_ends_with_its_reader(tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    lib = str(Path(watch_alarm.__file__).parents[1])
    code = (
        f"import signal, sys; signal.alarm(20); sys.path.insert(0, {lib!r}); "
        "from pathlib import Path; from fleet.watch_alarm import listen; sys.exit(not listen(Path('.'), True))"
    )
    with monkeypatch.context() as mp, ThreadPoolExecutor(1) as pool:
        mp.setattr(watch_alarm, "_SSH", (sys.executable, "-c", code))
        reader, writer = os.pipe()
        # The last line is still in the buffer when the file is closed.
        with suppress(BrokenPipeError), os.fdopen(writer, "w") as output:
            mp.setattr(watch_alarm.sys, "stdout", output)
            monitor = pool.submit(watch_alarm.listen_pc)
            while not watch_alarm.send(Path("."), "alarm"):
                assert not monitor.done()
            assert os.read(reader, 99) == b"alarm\n"
            os.close(reader)
            ended = monitor.result(5)  # Without waiting for the next alarm.
    assert ended == 1
    with watch_alarm.receiver(Path(".")):
        pass
    monkeypatch.setattr(watch_alarm, "_SSH", ("false",))
    assert watch_alarm.listen_pc() == 1
    assert capfd.readouterr().out == (
        "ERROR the listener on pc ended with exit code 1\n"
    )


def test_mac_does_not_confirm_what_it_could_not_print(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code = "import sys; print('alarm', flush=True); open('got', 'w').write(sys.stdin.read())"
    monkeypatch.setattr(watch_alarm, "_SSH", (sys.executable, "-c", code))
    reader, writer = os.pipe()  # Still open when the alarm comes in.
    with os.fdopen(reader), os.fdopen(writer, "w") as pipe:
        output = ClosedOutput()
        monkeypatch.setattr(output, "fileno", pipe.fileno)
        with monkeypatch.context() as mp, pytest.raises(BrokenPipeError):
            mp.setattr(watch_alarm.sys, "stdout", output)
            watch_alarm.listen_pc()
    assert Path("got").read_text() == ""


def test_listen_uses_state_directory_without_collecting(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    host = watch_run.core.FleetHost.MAC
    monkeypatch.setattr(watch_run.core, "detect_local_host", lambda _: host)
    received = []
    monkeypatch.setattr(watch_alarm, "listen", lambda *a: received.append(a) is None)
    monkeypatch.setattr(watch_alarm, "listen_pc", lambda: 7)
    assert watch.main(True, listen=True) == 2
    assert watch.main(False, listen=True, listen_pc=True) == 2
    assert watch.main(False, listen=True) == 0
    assert watch.main(False, listen_confirmed=True) == 0
    directory = tmp_path / ".local/state/dotfiles-v2/fleet-watch"
    assert received == [(directory, False), (directory, True)]
    assert watch.main(False, listen_pc=True) == 7
    host = watch_run.core.FleetHost.PC
    assert watch.main(False, listen_pc=True) == 2
    assert not list(tmp_path.rglob("*.json"))
