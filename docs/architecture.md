# Architecture

## `backend/cast_transport.py` — raw protocol layer

| Element | Implementation |
|---|---|
| Heartbeat | The exact 18-byte PING from the spec: `00 12 00 00 00 01 00 08 00 00 00 10 00 00 00 00 00 00`. When received (first byte `0x00`) the plugin replies with an identical 18-byte ack. |
| Application message | 5-byte header (`01 00 LEN_HI LEN_MID LEN_LO`) + JSON body. The 24-bit length is the byte count of the JSON that follows — matches pychromecast's own encoder. |
| Read loop | A single asyncio task reads 1 byte to distinguish ping vs. message, then reads the rest. Parsed JSON is dispatched to a pending-request Future (matched by `requestId`) or to registered push listeners. |
| `request()` | Assigns an incrementing `requestId`, registers a Future, sends the message, and `await`s the reply with a timeout. |
| `fire_and_forget()` | Sends and gives up on the reply (used for `stop`, `pause`, `play`). |

## `backend/cast_session.py` — screen-mirror command sequence

```
openSession  →  app: urn:x-cast:com.google.media
load         →  contentId:   http://<deck-ip>:8069/live
                contentType: video/mp2t
                streamType:  LIVE
play
```

This is the same technique used by `chromecast-decky-plugin` and pychromecast's live-stream support — the only way to "mirror a screen" to a plain Chromecast from an arbitrary sender.

## `backend/cast_discovery.py` — mDNS discovery

Self-contained mDNS implementation (~250 lines, zero dependencies). Joins `224.0.0.251:5353`, primes with two PTR queries for `cast-device._googlecast._tcp.local`, then accumulates:

- **SRV** records → port number
- **TXT** records → `fn` (friendly name), `md` (model)
- **A** records → IP address

Stale devices are pruned after 6 seconds of silence.

## `backend/stream_server.py` — the capture pipeline

A threaded HTTP server on `0.0.0.0:8069` that serves `GET /live` as a chunked-transfer fragmented-mp4 stream. The pipeline on the Deck (running as root):

```
# audio — run as deck user (Pulse socket is owned by deck)
runuser -l deck -c \
  "export XDG_RUNTIME_DIR=/run/user/1000; \
   ffmpeg -loglevel warning -f pulse -ac 2 -i 0 -f wav pipe:1"

# video — root, /dev/dri, hardware encode
  | ffmpeg -loglevel warning \
       -framerate 60 -device /dev/dri/card0 -f kmsgrab -i - \
       -f wav -i pipe:0 \
       -vaapi_device /dev/dri/renderD128 \
       -vf hwmap=derive_device=vaapi,scale_vaapi=format=nv12 \
       -c:v h264_vaapi -bf 1 -c:a aac -b:a 128k \
       -f mpegts pipe:1

# remux to fragmented MP4 (no final moov)
  | ffmpeg -loglevel warning -f mpegts -i pipe: \
       -c copy -bsf:v h264_mp4toannexb \
       -movflags frag_keyframe+empty_moov \
       -max_muxing_queue_size 9999 \
       -f mp4 pipe:1
```

Key design points:
- **kmsgrab** is zero-copy hardware screen capture — works directly on `/dev/dri/card0`, no V4L2 or framebuffer needed.
- **`frag_keyframe + empty_moov`** means the Chromecast can start decoding before the first keyframe arrives — no "waiting for moov" stall.
- **`runuser`** is used because Decky runs as root but the PulseAudio socket is owned by the `deck` user.
- On non-Linux dev boxes the pipeline falls back to a `lavfi` test pattern so the full stack is still testable end-to-end.

## `main.py` — Decky entry point

Wires all four backend modules together. Decky calls `_main()` as an async task on load and `_unload()` on unload. Three public methods are directly callable from the frontend:

| Method | Description |
|---|---|
| `list_devices()` | Starts mDNS discovery if needed, waits 1.5 s, returns a list of discovered receivers. |
| `start_casting(device)` | Starts the stream server, opens a CASTv2 session, loads the live URL, and starts playback. |
| `stop_casting()` | Stops the session, closes the transport, and stops the stream server. |

## `src/index.tsx` — the UI

Built against the real Decky UI components (`ButtonItem`, `PanelSection`, `PanelSectionRow`, `staticClasses`) and `definePlugin` / `callable` / `toaster` from `@decky/api`.

**PanelSections:**

1. **Chromecast receivers on this network** — spinner while scanning; a "Rescan" button; one button per discovered device showing friendly name, model, and IP:port. Pressing a device starts casting; pressing the active device stops it.
2. **Status** — shows whether we're currently casting and to which device.
3. **Notes** — explains latency, audio, and network requirements.

An initial scan fires 1.5 s after the plugin loads.
