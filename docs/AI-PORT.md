# Using a bridged camera with an AI Port

The bridge gives Protect typed smart detections from the camera's own AI
(`--reolink-push-ai`, the AI sidecar), so you don't need an AI Port. You can
still pair a bridged camera with one: a hardware UniFi AI Port, or a virtual
one such as the AI Port that [Keystone](https://github.com/seeARMS/keystone)
emulates. These notes come from Protect 7.4.x with bridged cameras that emulate
a UVC G5 Pro.

## Pairing

Pair the camera in Protect the usual way (the AI Port's settings, then pick the
cameras). The bridge needs no changes: the AI Port pulls the camera's stream
from Protect like any other UniFi camera.

## Capacity

Protect counts a bridged camera as the UniFi model it emulates, not as a
third-party camera, so it uses less AI Port capacity:

| Camera as Protect sees it | Capacity points |
|---|---|
| Bridged camera emulating a UniFi model, 4K | 0.5 |
| Bridged camera emulating a UniFi model, 2K | 0.25 |
| Third-party (ONVIF) camera, 4K | 1.0 |

A hardware AI Port has 1 point. Keystone's virtual AI Port advertises 3, so
several bridged 4K cameras fit on one.

## The camera's own detections stop while it is paired

While a camera is paired with an AI Port, Protect's detection daemon (`ds`)
ignores the smart detect events the camera sends itself, so detections come
only from the AI Port. `--reolink-push-ai` and the AI sidecar keep running, but
Protect drops their events. Nothing is logged on the bridge side. When you
unpair the camera, Protect uses the camera's events again without a restart.

So choose per camera: the camera's on-board AI (no extra hardware, moving boxes
from the camera), or the AI Port's detections.

## Stream timing

The AI Port reads the camera's stream from Protect over RTSP all the time, so
uneven frame pacing affects it more than it affects a viewer. Two options help:

- `--trailer-clock media` takes the stream timestamps from the FLV tags' own
  media timestamps instead of the time each tag was read. This gives smooth RTP
  pacing for RTSP clients, even when the camera's stream arrives in bursts
  over TCP.
- `--audio-trailer-clock` set to the camera's AAC sample rate (for example
  `16000`; the default is 11025) gives correct audio RTP timestamps.
