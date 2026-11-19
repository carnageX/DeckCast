# DeckCast

Cast the **Steam Deck's screen (and audio)** to a **standard Chromecast**
(not a Chromecast with Google TV).

Built on the [official Decky plugin template](https://github.com/SteamDeckHomebrew/decky-plugin-template) with a self-contained implementation of the [CASTv2](https://chromecast.github.io/) protocol. No `pychromecast`, no `zeroconf`, no `flask`.

---

## How it works

A standard Chromecast has **no public "cast screen" endpoint** that a third party can drive over CASTv2. The only supported way to make one show our screen is to:

1. **Open a session** with the built-in media receiver (`urn:x-cast:com.google.media`).
2. **Load a live stream** from a URL the receiver can reach (our own LAN).
3. The receiver plays it full-screen — which, from the user's perspective, *is* a screen mirror.

So this plugin:

- captures the Deck's display with **ffmpeg / kmsgrab** (hardware H.264 encode via VAAPI on the APU) and audio from **PulseAudio**;
- re-muxes the result into **fragmented MP4** (`frag_keyframe + empty_moov`) so the receiver can start playing immediately without waiting for a final `moov` box;
- serves it on a small threaded HTTP server bound to `0.0.0.0:8069/live`;
- tells the receiver to `load` that URL as a `LIVE` stream, then `play`.

---

## Architecture

### `backend/cast_transport.py` — raw protocol layer

| Element | Implementation |
|---|---|
| Heartbeat | The exact 18-byte PING from the spec: `00 12 00 00 00 01 00 08 00 00 00 10 00 00 00 00 00 00`. When received (first byte `0x00`) the plugin replies with an identical 18-byte ack. |
| Application message | 5-byte header (`01 00 LEN_HI LEN_MID LEN_LO`) + JSON body. The 24-bit length is the byte count of the JSON that follows — matches pychromecast's own encoder. |
| Read loop | A single asyncio task reads 1 byte to distinguish ping vs. message, then reads the rest. Parsed JSON is dispatched to a pending-request Future (matched by `requestId`) or to registered push listeners. |
| `request()` | Assigns an incrementing `requestId`, registers a Future, sends the message, and `await`s the reply with a timeout. |
| `fire_and_forget()` | Sends and gives up on the reply (used for `stop`, `pause`, `play`). |

### `backend/cast_session.py` — screen-mirror command sequence

```
openSession  →  app: urn:x-cast:com.google.media
load         →  contentId:   http://<deck-ip>:8069/live
                contentType: video/mp2t
                streamType:  LIVE
play
```

This is the same technique used by `chromecast-decky-plugin` and pychromecast's live-stream support — the only way to "mirror a screen" to a plain Chromecast from an arbitrary sender.

### `backend/cast_discovery.py` — mDNS discovery

Self-contained mDNS implementation (~250 lines, zero dependencies). Joins `224.0.0.251:5353`, primes with two PTR queries for `cast-device._googlecast._tcp.local`, then accumulates:

- **SRV** records → port number
- **TXT** records → `fn` (friendly name), `md` (model)
- **A** records → IP address

Stale devices are pruned after 6 seconds of silence.

### `backend/stream_server.py` — the capture pipeline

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

### `main.py` — Decky entry point

Wires all four backend modules together. Decky calls `_main()` as an async task on load and `_unload()` on unload. Three public methods are directly callable from the frontend:

| Method | Description |
|---|---|
| `list_devices()` | Starts mDNS discovery if needed, waits 1.5 s, returns a list of discovered receivers. |
| `start_casting(device)` | Starts the stream server, opens a CASTv2 session, loads the live URL, and starts playback. |
| `stop_casting()` | Stops the session, closes the transport, and stops the stream server. |

### `src/index.tsx` — the UI

Built against the real Decky UI components (`ButtonItem`, `PanelSection`, `PanelSectionRow`, `staticClasses`) and `definePlugin` / `callable` / `toaster` from `@decky/api`.

**PanelSections:**

1. **Chromecast receivers on this network** — spinner while scanning; a "Rescan" button; one button per discovered device showing friendly name, model, and IP:port. Pressing a device starts casting; pressing the active device stops it.
2. **Status** — shows whether we're currently casting and to which device.
3. **Notes** — explains latency, audio, and network requirements.

An initial scan fires 1.5 s after the plugin loads.

---

## Project layout

```
main.py                    # Decky entry point (Plugin class)
backend/
  cast_transport.py        # CASTv2 framing + ping/ack + JSON dispatch
  cast_session.py          # high-level session / load / play / stop
  cast_discovery.py        # mDNS discovery of receivers
  stream_server.py         # threaded HTTP server for /live (ffmpeg pipeline)
src/
  index.tsx                # React frontend (Decky UI)
  types.d.ts               # asset module declarations
plugin.json                # name, author, root flag, publish metadata
package.json               # rollup build config + npm scripts
rollup.config.js           # @decky/rollup
tsconfig.json              # strict TS, react-jsx
requirements.txt           # Python deps (flask for Decky compatibility)
build.py                   # one-shot build + test + package → dist/*.zip
tests/
  run_tests.py             # test runner (all suites, verbose)
  test_transport.py        # CASTv2 framing, ping/ack, dispatch
  test_discovery.py        # mDNS record parsing, browser lifecycle
  test_session.py          # session open/load/play/stop
  test_stream_server.py    # HTTP server, ffmpeg pipeline (mocked)
  test_integration.py      # end-to-end with a stub Decky API
.github/workflows/
  build-release.yml        # CI: build + test + release (main -> stable, feat/fix -> pre, PR -> artifact)
```

---

## Building

```bash
npm install
npm run build
```

This produces `dist/index.js`. The Decky plugin loader expects it next to `main.py`. If you're zipping the plugin for upload, copy it to the root:

```bash
cp dist/index.js .
```

On the Deck itself the build is not required — the loader will build automatically on first load if `dist/` is missing and `npm` is available.

### One-shot build & package

For a distributable zip (ready to upload to Decky Loader), run:

```bash
python build.py
```

This:
1. Builds the frontend (`npm run build` → `dist/index.js`)
2. Runs the Python test suite
3. Packages everything into `dist/deckcast-<version>.zip`

The zip is laid out as `deckcast/` at the root, containing `main.py`, `plugin.json`, `requirements.txt`, `dist/index.js`, and `backend/*.py` — exactly what Decky expects.

Skip the test step with `--skip-tests`, or override the version with `--version X.Y.Z`.

### Continuous integration / release

A GitHub Action (`.github/workflows/build-release.yml`) builds and tests on every relevant push and pull request, and **releases only after the tests pass**. The version is read from `package.json` (single source of truth). Three lanes:

| Trigger | Result |
|---|---|
| **PR to `main`** | build + test + package → zip uploaded as a **workflow artifact** (no tag, no release). |
| **Push to `feat/*` or `fix/*`** | → **pre-release** `v<base>-pre.<N>` (orange badge on GitHub). `<N>` auto-increments per base version — no manual bump. |
| **Push to `main`** | → **stable release** `v<base>` (the `package.json` version, which you bump in a commit). |

**How versions increment (Model A):**

- **Stable (main):** you choose the number. Bump `package.json` in the PR/commit (e.g. `0.1.0 → 0.2.0` for a new feature, `0.1.0 → 0.1.1` for a fix) and merge. The CI ships exactly that number as `v0.2.0`. This is the *only* manual versioning step.
- **Pre-release (feature branch):** fully automatic. CI takes the *current* `package.json` base and appends `-pre.1`, `-pre.2`, … so an unstable build sorts *below* the stable it will become (`0.2.0-pre.3 < 0.2.0`). You never hand-edit a prerelease number.
- **Rolled-up notes:** each release's notes list the commit messages since the previous release (`git log <last>..HEAD`, merges excluded).

No extra secrets are needed — `GITHUB_TOKEN` is provided automatically for the current repository.

---

## Requirements

- **SteamOS 3.4+** with the `deck` user and the VAAPI APU driver (stock images include both).
- **ffmpeg** on `PATH` with the `kmsgrab`, `h264_vaapi`, `pulse`, and `aac` builds enabled (the stock SteamOS `ffmpeg` has all four).
- **A standard Chromecast** (3rd or 4th gen) on the same Wi-Fi network as the Deck.
- **Root** — the plugin requests it via `"flags": ["root"]` in `plugin.json`. This is needed for `/dev/dri/card0` (kmsgrab) and for joining the mDNS multicast group.

---

## Using

1. Install the plugin via Decky Loader (point at this repo or a zip).
2. Open the plugin in the Decky settings page.
3. The frontend automatically scans for Chromecasts on load (or press **Rescan**).
4. Press a device to start casting — the Deck starts encoding the screen and the Chromecast starts playing it.
5. Press the active device again to stop.

---

## Caveats

| Concern | Details |
|---|---|
| **Latency** | ~1–3 s end-to-end (kmsgrab + VAAPI H.264 + AAC + fragmented-mp4 + LAN). Fine for watching, not for competitive gaming. |
| **Audio** | Mirrors Deck **system** audio via Pulse (music, game audio, YouTube, etc.). Microphone is **not** mirrored — a standard Chromecast can't receive it anyway. |
| **Wi-Fi only** | The Deck and Chromecast must be on the same LAN. Wi-Fi Direct and "Guest mode" Chromecasts will not appear in discovery. |
| **Not a true mirror** | The receiver sees this as a *live video stream*, not a screen-share. The "true" cast-screen protocol is proprietary and only exposed to Google's own apps. |
| **`get_local_ip()`** | Uses the "connect to 8.8.8.8" trick (no packets actually sent). If the router blocks outbound UDP to 8.8.8.8:80 the fallback is `127.0.0.1` and the Chromecast won't be able to reach the stream. In that case hardcode the Deck's IP in `backend/stream_server.py`. |

---

## Tweaks

| What | Where | How |
|---|---|---|
| Capture resolution | `backend/stream_server.py` | add `-vf scale=1280:800:` before the encode |
| Audio bitrate | `backend/stream_server.py` | change `-b:a 128k` |
| HTTP port | `backend/stream_server.py` | change `DEFAULT_PORT` |
| Stream title | `backend/cast_session.py` | change `title=` in `load_live` |
| `load` timeout | `backend/cast_session.py` | change `timeout=20.0` in `load_live` |

---

## License

MIT — see [LICENSE](LICENSE).
