"""Apple VideoToolbox (--hw-backend videotoolbox) command generation tests."""

import argparse
import logging
import shlex
import time

import pytest

from unifi.cams.base import UnifiCamBase
from unifi.cams.reolink import Reolink
from unifi.cams.rtsp import RTSPCam


def make_cam(*options, camera_type=RTSPCam):
    parser = argparse.ArgumentParser()
    camera_type.add_parser(parser)
    required = (
        ["--source", "rtsp://192.0.2.10/main"]
        if camera_type is RTSPCam
        else ["--username", "test", "--password", "test"]
    )
    cam = camera_type.__new__(camera_type)
    cam.args = parser.parse_args([*required, *options])
    cam.logger = logging.getLogger("test")
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = False
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.stream_fps = (20, 10)
    return cam


async def spawned_command(cam, stream, source, monkeypatch):
    commands = []

    class Process:
        def __init__(self, command, **kwargs):
            commands.append(command)
            self.pid = 5555

        def poll(self):
            return None

    async def get_source(_):
        return source

    cam.get_stream_source = get_source
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    monkeypatch.setattr("unifi.cams.base.subprocess.Popen", Process)
    await cam.start_video_stream(stream, "NAME", ("127.0.0.1", 7550))
    return commands[0]


def test_videotoolbox_is_a_hw_backend_choice():
    cam = make_cam("--hw-backend", "videotoolbox")
    assert cam.args.hw_backend == "videotoolbox"
    with pytest.raises(SystemExit):
        make_cam("--hw-backend", "unknown")


def test_videotoolbox_passthrough_without_transcode_flags(monkeypatch):
    cam = make_cam("--hw-backend", "videotoolbox", "--ffmpeg-args=-c:v copy -c:a copy")
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    for stream in ("video1", "video2", "video3"):
        assert cam.get_extra_ffmpeg_args(stream) == "-c:v copy -c:a copy"
        assert "-hwaccel" not in shlex.split(cam.get_base_ffmpeg_args(stream))


@pytest.mark.parametrize("scaling", [False, True])
async def test_videotoolbox_lo_pipeline(scaling, monkeypatch):
    options = [
        "--hw-backend",
        "videotoolbox",
        "--lo-h265-transcode",
        "--lo-width",
        "1920",
        "--lo-height",
        "576",
        "--lo-fps",
        "20",
        "--lo-transcode-bitrate",
        "1200k",
    ]
    if scaling:
        options.append("--lo-scale")
    cam = make_cam(*options)
    cmd = await spawned_command(cam, "video2", "rtsp://192.0.2.10/sub", monkeypatch)
    argv = shlex.split(cmd)
    input_idx = argv.index("-i")

    assert argv[argv.index("-hwaccel") + 1] == "videotoolbox"
    assert argv[argv.index("-hwaccel_output_format") + 1] == "videotoolbox_vld"
    assert argv.index("-hwaccel_output_format") < input_idx
    assert "-hwaccel_device" not in argv
    assert "qsv" not in cmd and "vaapi" not in cmd

    assert argv[argv.index("-c:v") + 1] == "hevc_videotoolbox"
    assert argv[argv.index("-realtime") + 1] == "1"
    assert argv[argv.index("-prio_speed") + 1] == "1"
    assert argv[argv.index("-allow_sw") + 1] == "0"
    assert argv[argv.index("-bf") + 1] == "0"
    assert argv[argv.index("-b:v") + 1] == "1200k"
    assert argv[argv.index("-maxrate") + 1] == "1800k"
    assert argv[argv.index("-g") + 1] == "20"
    assert (
        argv[argv.index("-bsf:v") + 1]
        == "hevc_metadata=tick_rate=20:num_ticks_poc_diff_one=1"
    )
    assert "unifi.hevc_flv" in argv
    if scaling:
        assert argv[argv.index("-vf") + 1] == "scale_vt=1920:576"
    else:
        assert "-vf" not in argv


async def test_videotoolbox_lo_audio_override(monkeypatch):
    cam = make_cam(
        "--hw-backend",
        "videotoolbox",
        "--lo-h265-transcode",
        "--lo-audio-args=-ar 16000 -ac 1 -codec:a aac -b:a 32k",
    )
    extra = cam.get_extra_ffmpeg_args("video2")
    assert extra.endswith("-ar 16000 -ac 1 -codec:a aac -b:a 32k")
    assert "-c:a copy" not in extra


async def test_videotoolbox_hi_transcode_pipeline(monkeypatch):
    cam = make_cam(
        "--hw-backend",
        "videotoolbox",
        "--hw-transcode",
        "--hi-fps",
        "25",
        "--transcode-width",
        "1920",
        "--transcode-height",
        "1080",
        "--transcode-bitrate",
        "4M",
    )
    cmd = await spawned_command(cam, "video1", "rtsp://192.0.2.10/main", monkeypatch)
    argv = shlex.split(cmd)
    assert argv[argv.index("-hwaccel") + 1] == "videotoolbox"
    assert argv[argv.index("-hwaccel_output_format") + 1] == "videotoolbox_vld"
    assert argv[argv.index("-vf") + 1] == "scale_vt=1920:1080"
    assert argv[argv.index("-c:v") + 1] == "h264_videotoolbox"
    assert argv[argv.index("-realtime") + 1] == "1"
    assert argv[argv.index("-prio_speed") + 1] == "1"
    assert argv[argv.index("-allow_sw") + 1] == "0"
    assert argv[argv.index("-b:v") + 1] == "4M"
    assert argv[argv.index("-maxrate") + 1] == "6M"
    assert argv[argv.index("-bf") + 1] == "0"
    assert argv[argv.index("-g") + 1] == "25"
    # H.264 VUI: tick_rate is twice the frame rate.
    assert argv[argv.index("-bsf:v") + 1] == "h264_metadata=tick_rate=50"
    assert "unifi.hevc_flv" not in argv

    # Lower channels stay untouched when only --hw-transcode is enabled.
    assert "-hwaccel" not in cam.get_base_ffmpeg_args("video2")
    assert cam.get_extra_ffmpeg_args("video2") == cam.args.ffmpeg_args


@pytest.mark.parametrize(
    "stream,encoder", [("video1", "h264_videotoolbox"), ("video2", "hevc_videotoolbox")]
)
def test_reolink_subclass_honours_videotoolbox(stream, encoder):
    cam = make_cam(
        "--hw-backend",
        "videotoolbox",
        "--hw-transcode",
        "--lo-h265-transcode",
        camera_type=Reolink,
    )
    argv = shlex.split(cam.get_extra_ffmpeg_args(stream))
    assert argv[argv.index("-c:v") + 1] == encoder
    assert "-vbsf" not in argv


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1M", "1500k"),
        ("1200k", "1800k"),
        ("1.5M", "2250k"),
        ("4M", "6M"),
        ("6M", "9M"),
        ("500000", "750k"),
        ("500001", "750002"),
        ("0M", "0M"),
        ("unparseable", "unparseable"),
    ],
)
def test_scale_bitrate_helper(raw, expected):
    assert UnifiCamBase._scale_bitrate(raw, 1.5) == expected


def test_videotoolbox_maxrate_falls_back_on_unparseable_bitrate():
    cam = make_cam(
        "--hw-backend",
        "videotoolbox",
        "--hw-transcode",
        "--transcode-bitrate",
        "custom",
        "--lo-h265-transcode",
        "--lo-transcode-bitrate",
        "weird",
    )
    hi_argv = shlex.split(cam.get_extra_ffmpeg_args("video1"))
    assert hi_argv[hi_argv.index("-b:v") + 1] == "custom"
    assert hi_argv[hi_argv.index("-maxrate") + 1] == "custom"

    lo_argv = shlex.split(cam.get_extra_ffmpeg_args("video2"))
    assert lo_argv[lo_argv.index("-b:v") + 1] == "weird"
    assert lo_argv[lo_argv.index("-maxrate") + 1] == "weird"


_BASE_TAIL = (
    "-avoid_negative_ts make_zero -fflags +genpts+discardcorrupt -timeout 15000000"
)
_QSV_BASE = f"-hwaccel qsv -qsv_device /dev/dri/renderD128 {_BASE_TAIL}"
_VAAPI_BASE = (
    "-hwaccel vaapi -hwaccel_device /dev/dri/renderD128"
    f" -hwaccel_output_format vaapi -threads 1 {_BASE_TAIL}"
)


@pytest.mark.parametrize(
    "backend,stream,base,extra",
    [
        (
            "qsv",
            "video1",
            _QSV_BASE,
            '-vf "vpp_qsv=w=2560:h=776" -c:v h264_qsv -b:v 6M'
            " -ar 32000 -ac 1 -codec:a aac -b:a 32k",
        ),
        (
            "qsv",
            "video2",
            _QSV_BASE,
            '-vf "vpp_qsv=w=1280:h=720" -c:v hevc_qsv -b:v 1M -g 15 -c:a copy',
        ),
        (
            "vaapi",
            "video1",
            _VAAPI_BASE,
            '-vf "scale_vaapi=w=2560:h=776:format=nv12" -c:v h264_vaapi -b:v 6M'
            " -g 15 -bf 0 -ar 16000 -ac 1 -codec:a aac -b:a 32k",
        ),
        (
            "vaapi",
            "video2",
            _VAAPI_BASE,
            '-vf "scale_vaapi=w=1280:h=720:format=nv12" -c:v hevc_vaapi -b:v 1M'
            " -g 15 -bf 0 -ar 16000 -ac 1 -codec:a aac -b:a 32k",
        ),
    ],
)
def test_qsv_and_vaapi_command_lines_are_unchanged(
    backend, stream, base, extra, monkeypatch
):
    """Golden strings captured before the VideoToolbox backend was added."""
    cam = make_cam(
        "--hw-backend",
        backend,
        "--hw-transcode",
        "--lo-h265-transcode",
        "--lo-scale",
    )
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    assert cam.get_base_ffmpeg_args(stream) == base
    assert cam.get_extra_ffmpeg_args(stream) == extra
