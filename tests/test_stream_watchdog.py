"""Self-heal watchdog for stalled video streams.

The proxy launches each stream as a shell pipeline
(``ffmpeg | hevc_flv | clock_sync | nc``) and tracked only the *shell*
PID. When the camera's uplink collapses (ffmpeg alive but starved) or the
NVR drops the FLV socket (nc dies), the shell stays alive, so the old
``poll()`` check reported the dead stream as healthy forever and recording
stopped until a manual restart. These tests pin the watchdog that detects
"alive but producing no output" and restarts the pipeline.
"""

import argparse
import logging
import os

import pytest

from unifi.cams.base import SmartDetectObjectType  # noqa: F401
from unifi.cams.rtsp import RTSPCam


class FakeHandle:
    def __init__(self, rc=None, pid=4242):
        self._rc = rc
        self.pid = pid
        self.killed = False

    @property
    def returncode(self):
        return self._rc

    def poll(self):
        return self._rc

    def kill(self):
        self.killed = True
        self._rc = -9


@pytest.fixture
def cert(tmp_path_factory):
    import subprocess

    d = tmp_path_factory.mktemp("cert")
    key, crt = d / "k.pem", d / "c.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(crt),
            "-days",
            "1",
            "-subj",
            "/CN=t",
        ],
        check=True,
        capture_output=True,
    )
    pem = d / "client.pem"
    pem.write_bytes(key.read_bytes() + crt.read_bytes())
    return pem


@pytest.fixture
def cam(cert, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    calls = {"start": [], "stop": []}

    async def fake_start(idx, name, dest):
        calls["start"].append((idx, name, dest))
        cam._ffmpeg_handles[idx] = FakeHandle()

    def fake_stop(idx):
        calls["stop"].append(idx)
        cam._ffmpeg_handles.pop(idx, None)
        cam._stream_meta.pop(idx, None)

    monkeypatch.setattr(cam, "start_video_stream", fake_start)
    monkeypatch.setattr(cam, "stop_video_stream", fake_stop)
    cam._test_calls = calls
    return cam


def arm(cam, idx="video1", rc=None, bytes_out=1000):
    cam._ffmpeg_handles[idx] = FakeHandle(rc=rc)
    cam._stream_meta[idx] = ("streamName", ("10.0.0.1", 7550))
    cam._output = {idx: bytes_out}
    return idx


async def test_silent_stream_is_restarted(cam, monkeypatch):
    idx = arm(cam, bytes_out=1000)
    monkeypatch.setattr(cam, "_stream_output_bytes", lambda i: cam._output.get(i))
    progress = {}
    # t=0 establishes a baseline; output never advances afterward.
    await cam._watchdog_tick(progress, now=0.0)
    await cam._watchdog_tick(progress, now=cam.STREAM_SILENCE_LIMIT_SEC - 1)
    assert cam._test_calls["stop"] == []  # not yet past the limit
    await cam._watchdog_tick(progress, now=cam.STREAM_SILENCE_LIMIT_SEC + 1)
    assert cam._test_calls["stop"] == [idx]
    assert cam._test_calls["start"] and cam._test_calls["start"][0][0] == idx


async def test_flowing_stream_not_restarted(cam, monkeypatch):
    idx = arm(cam, bytes_out=1000)
    monkeypatch.setattr(cam, "_stream_output_bytes", lambda i: cam._output.get(i))
    progress = {}
    for n in range(6):
        cam._output[idx] = 1000 + n * 50_000  # bytes keep flowing
        await cam._watchdog_tick(progress, now=n * cam.STREAM_WATCHDOG_INTERVAL_SEC)
    assert cam._test_calls["stop"] == []
    assert cam._test_calls["start"] == []


async def test_exited_stream_is_respawned(cam, monkeypatch):
    idx = arm(cam, rc=1)  # pipeline exited outright
    monkeypatch.setattr(cam, "_stream_output_bytes", lambda i: None)
    await cam._watchdog_tick({}, now=0.0)
    assert cam._test_calls["start"] and cam._test_calls["start"][0][0] == idx


async def test_protect_stopped_stream_is_left_alone(cam, monkeypatch):
    # Protect asked for the stream off: no handle, no meta -> watchdog skips.
    monkeypatch.setattr(cam, "_stream_output_bytes", lambda i: None)
    await cam._watchdog_tick({}, now=0.0)
    assert cam._test_calls["start"] == []
    assert cam._test_calls["stop"] == []


async def test_unmeasurable_output_is_not_restarted(cam, monkeypatch):
    # /proc unavailable (e.g. dev machine) -> None -> never a false restart.
    arm(cam, bytes_out=1000)
    monkeypatch.setattr(cam, "_stream_output_bytes", lambda i: None)
    progress = {}
    for n in range(5):
        await cam._watchdog_tick(progress, now=n * 60.0)
    assert cam._test_calls["stop"] == []


def test_real_stop_kills_group_and_forgets_stream(cert, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    h = FakeHandle(pid=4242)
    cam._ffmpeg_handles["video1"] = h
    cam._stream_meta["video1"] = ("s", ("10.0.0.1", 7550))

    killed_groups = []
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed_groups.append(pgid))

    cam.stop_video_stream("video1")

    assert killed_groups == [4242]  # whole pipeline group, not just the shell
    assert "video1" not in cam._ffmpeg_handles
    assert "video1" not in cam._stream_meta


def test_real_stop_falls_back_when_group_gone(cert, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    h = FakeHandle(pid=4242)
    cam._ffmpeg_handles["video1"] = h

    def boom(pid):
        raise ProcessLookupError

    monkeypatch.setattr(os, "getpgid", boom)
    cam.stop_video_stream("video1")
    assert h.killed
    assert "video1" not in cam._ffmpeg_handles


def test_close_streams_tolerates_handle_removal(cert, monkeypatch):
    # stop now mutates _ffmpeg_handles; close_streams must not choke.
    # Stub the kill: these fake pids are real pids on the host, and as
    # root (CI containers) a real killpg would SIGKILL the test runner.
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    for i in ("video1", "video2", "video3"):
        cam._ffmpeg_handles[i] = FakeHandle(pid=1)
    cam.close_streams()  # must not raise "dict changed size during iteration"
    assert cam._ffmpeg_handles == {}


# --- macOS / non-/proc clock_sync stats-file fallback -----------------------


def _make_minimal_flv(
    payload: bytes = b"\x17\x01\x00\x00\x00\x00\x00\x00\x01\x65",
) -> bytes:
    """Build a valid FLV stream with 2 video tags for clock_sync tests."""
    header = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00"
    size = len(payload)
    tag_hdr = bytes([9, (size >> 16) & 0xFF, (size >> 8) & 0xFF, size & 0xFF])
    tag1 = tag_hdr + b"\x00\x00\x00\x00\x00\x00\x00" + payload
    prev1 = (11 + size).to_bytes(4, "big")
    tag2 = tag_hdr + b"\x00\x00\x28\x00\x00\x00\x00" + payload
    prev2 = (11 + size).to_bytes(4, "big")
    return header + tag1 + prev1 + tag2 + prev2


def test_clock_sync_writes_atomic_stats_file(tmp_path):
    import subprocess
    import sys

    stats_file = tmp_path / "video1.bytes"
    flv_in = _make_minimal_flv()
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "unifi.clock_sync",
            "--write-timestamps",
            "--stats-file",
            str(stats_file),
            "--stats-interval",
            "0.0",
        ],
        input=flv_in,
        capture_output=True,
        check=True,
    )
    assert stats_file.exists()
    reported = int(stats_file.read_text(encoding="ascii").strip())
    assert reported == len(res.stdout)
    assert reported > len(flv_in)
    assert list(tmp_path.glob("*.tmp.*")) == []


async def test_stats_file_fallback_when_proc_absent(cert, tmp_path, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
        ffmpeg_args="-c:v copy -c:a copy",
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    commands = []

    class Process:
        def __init__(self, command, **kwargs):
            commands.append(command)
            self.pid = 7777

        def poll(self):
            return None

    monkeypatch.setattr(cam, "_has_proc_io", lambda: False)
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    monkeypatch.setattr("unifi.cams.base.subprocess.Popen", Process)

    await cam.start_video_stream("video1", "HI", ("127.0.0.1", 7550))
    assert "--stats-file " in commands[0]
    stats_path = cam._stream_stats_files["video1"]
    assert stats_path.name == "video1.bytes"

    # Before first flush, missing stats file reports 0 (catches startup hangs).
    assert cam._stream_output_bytes("video1") == 0

    # Once clock_sync writes bytes, _stream_output_bytes returns that count.
    stats_path.write_text("123456\n", encoding="ascii")
    assert cam._stream_output_bytes("video1") == 123456

    # Cleanup removes the temp stats dir completely.
    stats_dir = cam._stats_dir
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)
    await cam.close()
    assert not stats_dir.exists()


async def test_watchdog_restarts_when_stats_file_stops_growing(cert, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    monkeypatch.setattr(cam, "_has_proc_io", lambda: False)

    calls = {"stop": [], "start": []}

    def fake_stop(idx):
        calls["stop"].append(idx)
        cam._ffmpeg_handles.pop(idx, None)
        cam._stream_meta.pop(idx, None)

    async def fake_start(idx, name, dest):
        calls["start"].append(idx)
        cam._ffmpeg_handles[idx] = FakeHandle(pid=8889)

    monkeypatch.setattr(cam, "stop_video_stream", fake_stop)
    monkeypatch.setattr(cam, "start_video_stream", fake_start)

    stats_path = cam._stream_stats_path("video1")
    cam._ffmpeg_handles["video1"] = FakeHandle(pid=8888)
    cam._stream_meta["video1"] = ("HI", ("127.0.0.1", 7550))

    progress = {}
    stats_path.write_text("50000\n", encoding="ascii")
    await cam._watchdog_tick(progress, now=0.0)
    stats_path.write_text("100000\n", encoding="ascii")
    await cam._watchdog_tick(progress, now=2.0)
    assert calls["stop"] == []

    # File stops growing at 100000 -> restart fires once the silence limit
    # (counted from the last growth at now=2.0) has elapsed.
    limit = cam.STREAM_SILENCE_LIMIT_SEC
    await cam._watchdog_tick(progress, now=2.0 + limit - 1)
    assert calls["stop"] == []
    await cam._watchdog_tick(progress, now=2.0 + limit + 0.5)
    assert calls["stop"] == ["video1"]
    assert calls["start"] == ["video1"]

    cam._remove_scratch_files()


def test_stats_tempdir_isolated_inside_tmp_path(cert, tmp_path, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    monkeypatch.setattr(cam, "_has_proc_io", lambda: False)
    path = cam._stream_stats_path("video1")
    assert path is not None
    assert path.parent.parent == tmp_path
    assert path.parent.name.startswith("unifi-cam-stats-")


def test_linux_proc_path_omits_stats_file_arg(cert, monkeypatch):
    args = argparse.Namespace(
        cert=str(cert),
        source=["rtsp://cam/main"],
        snapshot_url="http://cam/snap",
        rtsp_transport="tcp",
        hi_width=1920,
        hi_height=1080,
    )
    cam = RTSPCam(args, logging.getLogger("test"))
    monkeypatch.setattr(cam, "_has_proc_io", lambda: True)
    assert cam._clock_sync_stats_arg("video1") == ""
    monkeypatch.setattr(cam, "_has_proc_io", lambda: False)
    assert cam._clock_sync_stats_arg("video1").startswith(" --stats-file ")
    cam._remove_scratch_files()
