"""The VA-API/QSV startup self-test must not run for VideoToolbox."""

import argparse
import logging

import pytest

from unifi.cams import base
from unifi.cams.rtsp import RTSPCam


def make_cam(backend):
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = argparse.Namespace(
        lo_h265_transcode=True, hw_device="/dev/null", hw_backend=backend
    )
    cam.logger = logging.getLogger("test")
    return cam


@pytest.fixture
def calls(monkeypatch):
    seen = []

    async def fake_check_hw(device, backend, pinned):
        seen.append(backend)
        return False, "no driver pinned"

    monkeypatch.setattr(base, "check_hw", fake_check_hw)
    return seen


async def test_skipped_for_videotoolbox(calls, caplog):
    cam = make_cam("videotoolbox")
    with caplog.at_level(logging.INFO):
        await cam._check_hw()
    assert calls == []
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


async def test_still_runs_for_vaapi(calls, caplog):
    cam = make_cam("vaapi")
    with caplog.at_level(logging.INFO):
        await cam._check_hw()
    assert calls == ["vaapi"]
    assert any(
        r.levelno == logging.ERROR and "iGPU check FAILED" in r.message
        for r in caplog.records
    )
