"""`ghcr_visibility.py visibility` fails closed on anything but the expected visibility (G26)."""

from __future__ import annotations

import email.message
import http.client
import io
import urllib.error
from typing import cast

import pytest
from tasks_py_loader import load_module

vis = load_module("ghcr_visibility")
PKG = "ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror"
TOKEN = "not" + "-a-real-token"


def _answer(monkeypatch: pytest.MonkeyPatch, result: object) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake(owner: str, name: str, _token: str) -> str | None:
        calls.append((owner, name))
        if isinstance(result, BaseException):
            raise result
        return cast("str | None", result)

    monkeypatch.setattr(vis, "read_visibility", fake)
    return calls


def test_private_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _answer(monkeypatch, "private")
    assert vis.visibility(PKG, "private", TOKEN) == 0
    assert calls == [("ray-manaloto", "dotfiles-v2-apt-mirror")]


@pytest.mark.parametrize("seen", ["public", "internal", None])
def test_any_other_visibility_fails(
    monkeypatch: pytest.MonkeyPatch, seen: str | None
) -> None:
    _answer(monkeypatch, seen)
    assert vis.visibility(PKG, "private", TOKEN) == 1


@pytest.mark.parametrize("code", [404, 403, 401, 500])
def test_unreadable_package_fails(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    err = urllib.error.HTTPError(
        "https://api.github.com/x", code, "no", email.message.Message(), io.BytesIO()
    )
    _answer(monkeypatch, err)
    assert vis.visibility(PKG, "private", TOKEN) == 1


@pytest.mark.parametrize(
    "err",
    [
        urllib.error.URLError("down"),
        TimeoutError("slow"),
        ConnectionResetError("reset"),
        http.client.RemoteDisconnected("closed"),
        http.client.IncompleteRead(b"{"),
    ],
)
def test_network_error_fails(monkeypatch: pytest.MonkeyPatch, err: Exception) -> None:
    _answer(monkeypatch, err)
    assert vis.visibility(PKG, "private", TOKEN) == 1


@pytest.mark.parametrize(
    ("package", "expect", "token"),
    [
        (PKG, "private", ""),
        ("docker.io/ray-manaloto/x", "private", TOKEN),
        (PKG, "secret", TOKEN),
    ],
)
def test_usage_errors(
    monkeypatch: pytest.MonkeyPatch, package: str, expect: str, token: str
) -> None:
    calls = _answer(monkeypatch, "private")
    assert vis.visibility(package, expect, token) == 2
    assert calls == []
