"""Tests for graceful SIGTERM pipeline teardown and PGID file tracking."""

import argparse
import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from unifi.cams.rtsp import RTSPCam
from unifi.main import install_signal_handlers


class FakeHandle:
    def __init__(self, pid: int, rc=None):
        self.pid = pid
        self._rc = rc
        self.polled = 0

    def poll(self):
        self.polled += 1
        return self._rc

    def kill(self):
        self._rc = -9


def make_bare_cam(tmp_dir: Path | None = None) -> RTSPCam:
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = parser.parse_args(["--source", "rtsp://192.0.2.10/main"])
    cam.logger = logging.getLogger("test")
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = False
    cam._msg_id = 0
    cam._init_time = time.time()
    cam._motion_snapshot_file = None
    cam._smart_snapshot_files = {}
    cam._watchdog_task = None
    cam._request_tasks = set()
    cam.runner = None
    cam.sink_runner = None
    cam.snapshot_stream = None
    cam.snapshot_dir = str(tmp_dir) if tmp_dir else "/tmp"
    cam.stream_fps = (20, 10)
    return cam


def test_terminate_pipelines_sigterm_then_clean_and_idempotent(tmp_path, monkeypatch):
    cam = make_bare_cam()
    pgid_file = tmp_path / "cam.pgids"
    monkeypatch.setenv("UNIFI_CAM_PGID_FILE", str(pgid_file))

    h1 = FakeHandle(pid=10101)
    h2 = FakeHandle(pid=20202)
    cam._ffmpeg_handles = {"video1": h1, "video2": h2, "video3": h2}
    cam._pipeline_pgids = {10101, 20202}
    pgid_file.write_text("10101\n20202\n", encoding="ascii")

    alive = {10101, 20202}
    sent: list[tuple[int, int]] = []

    def fake_getpgid(pid):
        return pid

    def fake_killpg(pgid, sig):
        sent.append((pgid, int(sig)))
        if sig == 0:
            if pgid not in alive:
                raise ProcessLookupError
            return
        if sig == signal.SIGTERM:
            alive.discard(pgid)

    monkeypatch.setattr(os, "getpgid", fake_getpgid)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    cam.terminate_pipelines(timeout=1.0)
    assert (10101, int(signal.SIGTERM)) in sent
    assert (20202, int(signal.SIGTERM)) in sent
    assert all(sig != int(signal.SIGKILL) for _, sig in sent)
    assert cam._ffmpeg_handles == {}
    assert not pgid_file.exists()

    # Calling a second time is a safe no-op.
    before = len(sent)
    cam.terminate_pipelines(timeout=1.0)
    assert len(sent) == before


def test_terminate_pipelines_escalates_to_sigkill_on_stubborn_pgid(monkeypatch):
    cam = make_bare_cam()
    cam._ffmpeg_handles = {"video1": FakeHandle(pid=30303)}
    cam._pipeline_pgids = {30303}

    sent: list[tuple[int, int]] = []

    monkeypatch.setattr(os, "getpgid", lambda pid: pid)

    def fake_killpg(pgid, sig):
        sent.append((pgid, int(sig)))
        # Stubborn: stays alive on SIGTERM and sig=0 probes.

    monkeypatch.setattr(os, "killpg", fake_killpg)
    cam.terminate_pipelines(timeout=0.05)

    assert (30303, int(signal.SIGTERM)) in sent
    assert (30303, int(signal.SIGKILL)) in sent


def test_pgid_file_written_atomically_and_cleared_on_stop(tmp_path, monkeypatch):
    cam = make_bare_cam()
    pgid_file = tmp_path / "run" / "front-cam.pgids"
    monkeypatch.setenv("UNIFI_CAM_PGID_FILE", str(pgid_file))

    h1 = FakeHandle(pid=41001)
    h2 = FakeHandle(pid=41002)
    alive = {41001, 41002}

    monkeypatch.setattr(os, "getpgid", lambda pid: pid)

    def fake_killpg(pgid, sig):
        if sig == 0:
            if pgid not in alive:
                raise ProcessLookupError
            return
        alive.discard(pgid)

    monkeypatch.setattr(os, "killpg", fake_killpg)

    cam._ffmpeg_handles["video1"] = h1
    cam._record_pipeline_pgid(h1)
    assert pgid_file.exists()
    assert (pgid_file.stat().st_mode & 0o777) == 0o600
    assert pgid_file.read_text(encoding="ascii") == "41001\n"
    assert list(pgid_file.parent.glob("*.tmp.*")) == []

    cam._ffmpeg_handles["video2"] = h2
    cam._record_pipeline_pgid(h2)
    assert pgid_file.read_text(encoding="ascii") == "41001\n41002\n"

    cam.stop_video_stream("video1")
    assert pgid_file.read_text(encoding="ascii") == "41002\n"

    cam.stop_video_stream("video2")
    assert not pgid_file.exists()


async def test_close_skips_motion_stop_when_shutting_down(tmp_path, monkeypatch):
    cam = make_bare_cam(tmp_path)
    cam._shutting_down = True
    motion_called = False

    async def boom_motion():
        nonlocal motion_called
        motion_called = True

    terminated = []
    monkeypatch.setattr(cam, "trigger_motion_stop", boom_motion)
    monkeypatch.setattr(
        cam, "terminate_pipelines", lambda timeout=3.0: terminated.append(timeout)
    )
    await cam.close()
    assert not motion_called
    assert terminated == [3.0]


def test_signal_handler_kills_real_setsid_pipeline_on_sigterm(tmp_path):
    """End-to-end subprocess check: SIGTERM kills a real setsid sleep chain cleanly."""
    pgid_file = tmp_path / "sub.pgids"
    ready_file = tmp_path / "ready"
    script = tmp_path / "runner.py"
    script.write_text(
        f"""
import asyncio, logging, os, subprocess, time
from unifi.cams.rtsp import RTSPCam
from unifi.main import install_signal_handlers

async def main():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = type("A", (), {{}})()
    cam.logger = logging.getLogger("t")
    cam._ffmpeg_handles = {{}}
    cam._stream_meta = {{}}
    cam._motion_snapshot_file = None
    cam._smart_snapshot_files = {{}}
    cam._watchdog_task = None
    cam._request_tasks = set()
    cam.runner = None
    cam.sink_runner = None
    cam.snapshot_stream = None
    cam.snapshot_dir = {str(tmp_path)!r}

    h = subprocess.Popen(
        "/bin/bash -c 'sleep 60 | sleep 60'",
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=True,
        start_new_session=True,
    )
    cam._ffmpeg_handles["video1"] = h
    cam._record_pipeline_pgid(h)
    with open({str(ready_file)!r}, "w") as f:
        f.write(str(os.getpgid(h.pid)))

    async def idle():
        try:
            await asyncio.sleep(60)
        finally:
            await cam.close()

    loop = asyncio.get_running_loop()
    task = asyncio.create_task(idle())
    install_signal_handlers(loop, cam, task, cam.logger)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        cam.terminate_pipelines(timeout=3.0)
        cam._remove_scratch_files()

asyncio.run(main())
""",
        encoding="utf-8",
    )

    repo_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, UNIFI_CAM_PGID_FILE=str(pgid_file), PYTHONPATH=repo_root)
    proc = subprocess.Popen([sys.executable, str(script)], env=env)
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists(), "subprocess did not start pipeline in time"
        pipeline_pgid = int(ready_file.read_text(encoding="ascii").strip())
        assert pgid_file.read_text(encoding="ascii").strip() == str(pipeline_pgid)

        # Pipeline group is live before SIGTERM.
        os.killpg(pipeline_pgid, 0)

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5.0)
        assert rc == 0

        # Pipeline group must be completely gone (0 survivors) and pgid file removed.
        with pytest.raises(ProcessLookupError):
            os.killpg(pipeline_pgid, 0)
        assert not pgid_file.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        if ready_file.exists():
            try:
                os.killpg(int(ready_file.read_text().strip()), signal.SIGKILL)
            except (ProcessLookupError, ValueError, OSError):
                pass


def test_pgid_file_flag_takes_precedence_over_environment(tmp_path, monkeypatch):
    cam = make_bare_cam()
    monkeypatch.setenv("UNIFI_CAM_PGID_FILE", str(tmp_path / "env.pgids"))
    assert cam._pgid_file() == tmp_path / "env.pgids"
    cam.args.pgid_file = str(tmp_path / "flag.pgids")
    assert cam._pgid_file() == tmp_path / "flag.pgids"
    monkeypatch.delenv("UNIFI_CAM_PGID_FILE")
    cam.args.pgid_file = None
    assert cam._pgid_file() is None
