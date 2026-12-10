"""Core.run() must retry (not crash) on "network not up yet" errors at boot.

A launchd daemon on macOS can start before the route or ARP entry for the NVR
exists; websockets.connect then raises OSError ENETUNREACH / EHOSTDOWN and the
process would exit instead of retrying.
"""

import asyncio
import errno
import logging

import pytest
import websockets

from unifi import core as core_mod
from unifi.core import Core


class _Args:
    host = "192.0.2.10"
    token = "abcd-secret-token-value"
    mac = "02:00:00:00:00:01"
    sysid = None


def _make_core() -> Core:
    c = Core.__new__(Core)  # skip __init__ (it loads a TLS cert from disk)
    c.host = _Args.host
    c.token = _Args.token
    c.mac = _Args.mac
    c.args = _Args()
    c.logger = logging.getLogger("test-core")
    c.cam = None
    c.guid = "g"
    c.ssl_context = None
    return c


def _status_error(code: int) -> Exception:
    try:
        return websockets.exceptions.InvalidStatusCode(code, None)
    except TypeError:  # older websockets signature
        return websockets.exceptions.InvalidStatusCode(code)


@pytest.fixture
def no_sleep(monkeypatch):
    async def _instant(*_a, **_k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


@pytest.mark.parametrize(
    "eno", [errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENETDOWN]
)
def test_transient_network_errors_are_retried(monkeypatch, no_sleep, eno):
    calls = []

    async def fake_connect(*_a, **_k):
        calls.append(1)
        if len(calls) <= 2:
            raise OSError(eno, "simulated")
        raise _status_error(500)  # ends the loop: non-retryable, re-raised

    monkeypatch.setattr(websockets, "connect", fake_connect)
    with pytest.raises(websockets.exceptions.InvalidStatusCode):
        asyncio.run(_make_core().run())
    assert len(calls) == 3  # two transient failures retried, then the third attempt


def test_other_oserrors_still_raise(monkeypatch, no_sleep):
    calls = []

    async def fake_connect(*_a, **_k):
        calls.append(1)
        raise OSError(errno.EACCES, "simulated")

    monkeypatch.setattr(websockets, "connect", fake_connect)
    with pytest.raises(OSError):
        asyncio.run(_make_core().run())
    assert len(calls) == 1


def test_403_never_logs_full_token(monkeypatch, no_sleep, caplog):
    async def fake_connect(*_a, **_k):
        raise _status_error(403)

    monkeypatch.setattr(websockets, "connect", fake_connect)
    with caplog.at_level(logging.INFO, logger="test-core"):
        with pytest.raises(websockets.exceptions.InvalidStatusCode):
            asyncio.run(_make_core().run())
    assert "is invalid" in caplog.text
    assert _Args.token not in caplog.text
    assert "abcd…" in caplog.text


def test_retryable_set_covers_macos_boot_errnos():
    assert errno.ENETUNREACH in core_mod._RETRYABLE_CONNECT_ERRNOS
    assert errno.EHOSTDOWN in core_mod._RETRYABLE_CONNECT_ERRNOS
