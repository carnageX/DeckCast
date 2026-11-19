# Requirements

- **SteamOS 3.4+** with the `deck` user and the VAAPI APU driver (stock images include both).
- **ffmpeg** on `PATH` with the `kmsgrab`, `h264_vaapi`, `pulse`, and `aac` builds enabled (the stock SteamOS `ffmpeg` has all four).
- **A standard Chromecast** (3rd or 4th gen) on the same Wi-Fi network as the Deck.
- **Root** — the plugin requests it via `"flags": ["root"]` in `plugin.json`. This is needed for `/dev/dri/card0` (kmsgrab) and for joining the mDNS multicast group.
