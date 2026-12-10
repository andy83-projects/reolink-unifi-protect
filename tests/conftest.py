"""Tests must never reach a real camera (or anything beyond this machine).

Any socket connect or datagram send to a non-loopback address fails the test, so a
mistaken real ``Reboot`` or settings write cannot leave the test process.
"""

import shutil
import socket
import tempfile
from pathlib import Path

import pytest

_LOOPBACK = ("127.", "::1", "localhost")


def _is_local(address) -> bool:
    if isinstance(address, (str, bytes)):  # unix socket path
        return True
    host = str(address[0])
    return host.startswith(_LOOPBACK) or host in ("", "0.0.0.0")


@pytest.fixture(autouse=True)
def no_outside_network(monkeypatch):
    real_connect = socket.socket.connect
    real_sendto = socket.socket.sendto

    def connect(self, address):
        if not _is_local(address):
            raise AssertionError(f"test tried to connect to {address!r}")
        return real_connect(self, address)

    def sendto(self, data, *args):
        address = args[-1]
        if not _is_local(address):
            raise AssertionError(f"test tried to send to {address!r}")
        return real_sendto(self, data, *args)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "sendto", sendto)


@pytest.fixture(autouse=True)
def isolate_stats_tempdirs(tmp_path, monkeypatch):
    """Route unifi-cam-stats-* tempdirs into tmp_path and clean them up.

    On macOS (no /proc/self/io), tests that instantiate a camera without
    calling close() would otherwise leak empty unifi-cam-stats-* directories
    into $TMPDIR.
    """
    real_mkdtemp = tempfile.mkdtemp
    created: list[Path] = []

    def mkdtemp(*args, **kwargs):
        prefix = kwargs.get("prefix", args[1] if len(args) > 1 else "")
        if (
            isinstance(prefix, str)
            and prefix.startswith("unifi-cam-stats-")
            and "dir" not in kwargs
            and len(args) < 3
        ):
            kwargs["dir"] = str(tmp_path)
            path = real_mkdtemp(*args, **kwargs)
            created.append(Path(path))
            return path
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    yield
    for path in created:
        shutil.rmtree(path, ignore_errors=True)
