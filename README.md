# DeckCast

[![Build & Release](https://github.com/carnageX/DeckCast/actions/workflows/build-release.yml/badge.svg)](https://github.com/carnageX/DeckCast/actions/workflows/build-release.yml)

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

## Install & Usage

1. **Install the plugin.** Open Decky Loader on the Deck, go to *Install Plugin*, and either paste this repo's URL or upload the release zip from the GitHub Releases page.
2. **Open the plugin.** Go to *Settings → Plugins* and tap **DeckCast**.
3. **Wait for the scan.** The plugin automatically looks for Chromecasts on your network a moment after it opens. If nothing shows up, tap **Rescan**. Make sure both the Deck and the Chromecast are on the same Wi-Fi network.
4. **Tap a device to cast.** The Chromecast will fill its screen with your Deck's display and mirror its system audio.
5. **Tap the active device again to stop.**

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

## Further reading

- [Architecture](docs/architecture.md)
- [Project Layout](docs/project-layout.md)
- [Building](docs/building.md)
- [Requirements](docs/requirements.md)

---

## License

MIT — see [LICENSE](LICENSE).
