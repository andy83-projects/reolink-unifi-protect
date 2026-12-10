import argparse
import asyncio
import logging
import os
import signal
import sys
from shutil import which

import coloredlogs

# House: pyunifiprotect was renamed to uiprotect and dropped from PyPI for
# Python 3.12+; uiprotect is the maintained drop-in (same ProtectApiClient).
from uiprotect import ProtectApiClient

from unifi import fw_state
from unifi.cams import (
    DahuaCam,
    FrigateCam,
    HikvisionCam,
    Reolink,
    ReolinkNVRCam,
    RTSPCam,
)
from unifi.core import Core
from unifi.version import __version__

CAMS = {
    "amcrest": DahuaCam,
    "dahua": DahuaCam,
    "frigate": FrigateCam,
    "hikvision": HikvisionCam,
    "lorex": DahuaCam,
    "reolink": Reolink,
    "reolink_nvr": ReolinkNVRCam,
    "rtsp": RTSPCam,
}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--host", "-H", required=True, help="NVR ip address and port")
    parser.add_argument("--nvr-username", required=False, help="NVR username")
    parser.add_argument("--nvr-password", required=False, help="NVR password")
    parser.add_argument(
        "--cert",
        "-c",
        required=True,
        default="client.pem",
        help="Client certificate path",
    )
    parser.add_argument(
        "--token", "-t", required=False, default=None, help="Adoption token"
    )
    parser.add_argument("--mac", "-m", default="AABBCCDDEEFF", help="MAC address")
    parser.add_argument(
        "--ip",
        "-i",
        default="192.168.1.10",
        help="IP address of camera (only used to display in UI)",
    )
    parser.add_argument(
        "--name",
        "-n",
        default="unifi-cam-proxy",
        help="Name of camera (only works for UFV)",
    )
    parser.add_argument(
        "--model",
        default="UVC G3",
        choices=[
            "UVC",
            "UVC AI 360",
            "UVC AI Bullet",
            "UVC AI THETA",
            "UVC AI DSLR",
            "UVC Pro",
            "UVC Dome",
            "UVC Micro",
            "UVC G3",
            "UVC G3 Battery",
            "UVC G3 Dome",
            "UVC G3 Micro",
            "UVC G3 Mini",
            "UVC G3 Instant",
            "UVC G3 Pro",
            "UVC G3 Flex",
            "UVC G4 Bullet",
            "UVC G4 Pro",
            "UVC G4 PTZ",
            "UVC G4 Doorbell",
            "UVC G4 Doorbell Pro",
            "UVC G4 Doorbell Pro PoE",
            "UVC G4 Dome",
            "UVC G4 Instant",
            "UVC G5 Bullet",
            "UVC G5 Dome",
            "UVC G5 Flex",
            "UVC G5 Pro",
            "AFi VC",
            "Vision Pro",
        ],
        help="Hardware model to identify as",
    )
    parser.add_argument(
        "--fw-version",
        "-f",
        default="UVC.S2L.v4.23.8.67.0eba6e3.200526.1046",
        help="Firmware version to initiate connection with",
    )
    # House: Protect >=3.0 stopped copying `model` from the hello into the
    # camera record; model recognition keys on the numeric sysid (+ platform,
    # firmwareBuild, and the hex `camera-model` WSS header). When --sysid is
    # set, the full identity is sent and --fw-version should be the SHORT
    # form (e.g. "5.3.95").
    parser.add_argument(
        "--sysid",
        default=None,
        help="Hex system id of the emulated model (e.g. 0xa598 = UVC G5 Pro)",
    )
    parser.add_argument(
        "--platform",
        default=None,
        help="Camera platform code matching --sysid (e.g. sav837gw)",
    )
    parser.add_argument(
        "--fw-build",
        default=None,
        help="firmwareBuild string (e.g. 148b9a3.260612.645)",
    )
    parser.add_argument(
        "--fw-state-file",
        default=None,
        help="JSON file that remembers the firmware version adopted from"
        " Protect's update pushes across restarts (put it on a volume)",
    )
    parser.add_argument(
        "--pgid-file",
        default=os.environ.get("UNIFI_CAM_PGID_FILE") or None,
        help="File listing the process groups of the running ffmpeg pipelines"
        " (default: $UNIFI_CAM_PGID_FILE, else not written). A supervisor"
        " such as launchd can use it to sweep pipelines left behind by a"
        " killed proxy",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="increase output verbosity"
    )

    sp = parser.add_subparsers(
        help="Camera implementations",
        dest="impl",
        required=True,
    )
    for name, impl in CAMS.items():
        subparser = sp.add_parser(name)
        impl.add_parser(subparser)
    return parser.parse_args()


async def generate_token(args, logger):
    try:
        protect = ProtectApiClient(
            args.host, 443, args.nvr_username, args.nvr_password, verify_ssl=False
        )
        await protect.update()
        response = await protect.api_request("cameras/manage-payload")
        return response["mgmt"]["token"]
    except Exception:
        logger.exception(
            "Could not automatically fetch token, please see docs at"
            " https://unifi-cam-proxy.com/"
        )
        return None
    finally:
        await protect.close_session()


def install_signal_handlers(loop, cam, core_task, logger) -> None:
    """On SIGTERM/SIGINT, tear down every ffmpeg pipeline process group.

    The pipelines run in their own sessions, so they would otherwise outlive
    the proxy. A second signal escalates straight to SIGKILL.
    """
    triggered = False

    def _handle(sig_num: int) -> None:
        nonlocal triggered
        sig_name = signal.Signals(sig_num).name
        if not triggered:
            triggered = True
            logger.info(f"Received {sig_name}; shutting down cleanly")
            cam._shutting_down = True
            if not core_task.done():
                core_task.cancel()
        else:
            logger.warning(f"Received second {sig_name}; sending SIGKILL")
            cam.terminate_pipelines(timeout=0.0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle, sig)
        except (NotImplementedError, RuntimeError):
            pass


async def run():
    args = parse_args()
    klass = CAMS[args.impl]

    core_logger = logging.getLogger("Core")
    class_logger = logging.getLogger(klass.__name__)

    level = logging.INFO
    if args.verbose:
        level = logging.DEBUG

    for logger in [core_logger, class_logger]:
        coloredlogs.install(level=level, logger=logger)

    # Preflight checks
    for binary in ["ffmpeg", "nc"]:
        if which(binary) is None:
            logger.error(f"{binary} is not installed")
            sys.exit(1)

    if not args.token:
        args.token = await generate_token(args, logger)

    if not args.token:
        logger.error("A valid token is required")
        sys.exit(1)

    if args.fw_state_file:
        args.fw_version = fw_state.load(
            args.fw_state_file,
            args.fw_version,
            short_form=bool(args.sysid),
            logger=class_logger,
        )

    cam = klass(args, logger)
    c = Core(args, cam, core_logger)
    loop = asyncio.get_running_loop()
    core_task = asyncio.create_task(c.run())
    install_signal_handlers(loop, cam, core_task, core_logger)
    try:
        await core_task
    except asyncio.CancelledError:
        pass
    finally:
        cam.terminate_pipelines(timeout=3.0)
        cam._remove_scratch_files()


def main():
    loop = asyncio.get_event_loop()
    loop.run_until_complete(run())


if __name__ == "__main__":
    main()
