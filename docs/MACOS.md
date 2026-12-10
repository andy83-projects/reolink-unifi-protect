# Running on macOS (Apple Silicon)

The bridge can run natively on an Apple Silicon Mac instead of a Linux host or
container. Decode and encode use VideoToolbox (`--hw-backend videotoolbox`), so
Intel QSV or AMD VA-API hardware is not needed. Linux behaviour is unchanged:
without `--hw-backend videotoolbox` every ffmpeg command line is identical to
before, and the stall watchdog keeps using `/proc` where it exists.

Tested on an M4 Max (macOS, ffmpeg 9.0.2 from Homebrew), with one proxy daemon
per camera.

## What you need

- **ffmpeg with VideoToolbox.** The Homebrew build has it: `brew install ffmpeg`
  (check with `ffmpeg -hide_banner -encoders | grep videotoolbox`). `nc` ships
  with macOS.
- **Python 3.12.** Newer interpreters (3.15 was tried) crash in
  `asyncio.get_event_loop()` in `main()`. Create a virtual environment with
  `python3.12 -m venv` and `pip install -r requirements.txt`.
- **A network path from the Mac to the cameras and the Protect NVR.** If the
  cameras are on a separate VLAN, the Mac needs an interface or route on it.
  Accurate time (NTP) matters here as on Linux.

## Flags

```
--hw-backend videotoolbox --hw-transcode          # high stream to H.264
--hw-backend videotoolbox --lo-h265-transcode     # medium/low streams to H.265
```

- Decoding uses `-hwaccel videotoolbox`; scaling (`--lo-scale`,
  `--transcode-width/height`) uses `scale_vt`, so frames stay on the GPU.
- Encoding uses `h264_videotoolbox` / `hevc_videotoolbox` with `-allow_sw 0`
  (a hardware encoder is required) and `-maxrate` at 1.5x the target bitrate.
- The VideoToolbox encoders do not write SPS/VPS timing info, so the encode
  arguments add a `*_metadata` bitstream filter with the frame rate
  (`--hi-fps` / `--lo-fps`).
- `--hw-device` is ignored, and the VA-API/QSV startup self-test is skipped.
- `--pgid-file PATH` (or `UNIFI_CAM_PGID_FILE`) keeps a list of the process
  groups of the running ffmpeg pipelines, so a supervisor can sweep any that
  survive a killed proxy. On SIGTERM/SIGINT the proxy stops all pipelines itself.

macOS has no `/proc`, so the stall watchdog reads a byte counter that
`unifi.clock_sync --stats-file` writes for each stream instead. This is
automatic; nothing needs configuring.

## Run it with launchd, as root

Run the daemons from `/Library/LaunchDaemons` as root. A LaunchDaemon that runs
as a regular user can fail with `EHOSTUNREACH` to cameras on the LAN, because
macOS Local Network privacy applies to Homebrew binaries and cannot be approved
for a background service.

Example for one camera, `/Library/LaunchDaemons/com.example.reolink-unifi-protect.cam1.plist`
(replace the placeholders; keep the file readable by root only, since it
contains credentials):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.reolink-unifi-protect.cam1</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/local/reolink-unifi-protect/.venv/bin/unifi-cam-proxy</string>
    <string>--host</string><string>192.0.2.1</string>
    <string>--cert</string><string>/usr/local/reolink-unifi-protect/client.pem</string>
    <string>--token</string><string>ADOPTION_TOKEN</string>
    <string>--mac</string><string>AA:BB:CC:00:11:22</string>
    <string>--ip</string><string>192.0.2.10</string>
    <string>--name</string><string>cam-1</string>
    <string>--fw-state-file</string><string>/usr/local/reolink-unifi-protect/state/cam1-fw.json</string>
    <string>--pgid-file</string><string>/usr/local/reolink-unifi-protect/state/cam1.pgids</string>
    <string>--hw-backend</string><string>videotoolbox</string>
    <string>--hw-transcode</string>
    <string>rtsp</string>
    <string>-s</string>
    <string>rtsp://admin:PASSWORD@192.0.2.10:554/h264Preview_01_main</string>
    <string>rtsp://admin:PASSWORD@192.0.2.10:554/h264Preview_01_sub</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
  <key>WorkingDirectory</key>
  <string>/usr/local/reolink-unifi-protect</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>/var/log/reolink-unifi-protect/cam1.log</string>
  <key>StandardErrorPath</key>
  <string>/var/log/reolink-unifi-protect/cam1.log</string>
</dict>
</plist>
```

Load it with `sudo launchctl bootstrap system <plist>`, stop it with
`sudo launchctl bootout system/com.example.reolink-unifi-protect.cam1`. Pass
the same flags you would use in `deploy/docker-compose.yml` (identity, `--hi-*`,
`--lo-*`, AI options).

At boot launchd can start the daemons before the route to the NVR is up; the
proxy retries those connection errors instead of exiting.

Each daemon only supervises its own pipelines. After a hard crash (SIGKILL,
power loss) the ffmpeg process groups it started can survive, because they run
in their own sessions. A start-up helper can kill whatever the previous run
recorded in `--pgid-file`:

```bash
#!/bin/sh
# Run before the proxy starts: kill process groups left by a crashed run.
f=/usr/local/reolink-unifi-protect/state/cam1.pgids
[ -f "$f" ] && while read -r pgid; do
  [ "$pgid" -gt 1 ] 2>/dev/null && kill -KILL -- "-$pgid" 2>/dev/null
done < "$f"
rm -f "$f"
```

## Capacity

On an M4 Max, about 8 streams of heavy decode plus 2 HEVC encodes ran at 1.0x
realtime. With 12 4K/5K HEVC streams the hardware HEVC decoder saturated and
ffmpeg reported error `-12909`. Plan for the decoder, not CPU cores: copying a
stream (`-c:v copy`) costs almost nothing, so keep the high stream as
passthrough where you can and transcode only the lower channels. Your numbers
depend on resolution, frame rate and chip.

## Related tools

`reostream` and `go2rtc` both publish macOS arm64 builds, so the optional relay
and re-streaming helpers can run natively as well.
