"""
DeckCast — screen capture helpers for the Steam Deck (KDE Plasma / Wayland).

The Deck's real screen is in a GPU buffer that X11, /dev/fb0 and most tools
cannot read. The one path that reliably produces a real image of the Plasma UI
is `spectacle`, which drives the KDE ScreenCast/Screenshot portal internally
(the same portal Steam's Remote Play uses). Verified: 238 KB PNG of the real
desktop, exit code 0.

What this module provides:
  - grab_frame_png()  — one-shot full-screen PNG (used by /debug/frame)
  - DECK_ENV          — the session environment spectacle needs

For **live** casting the pipeline in stream_server.py runs `spectacle` in a
loop at ~20 fps target (real throughput limited to ~2-3 fps by spectacle
startup overhead) and feeds the PNG sequence to ffmpeg's image2 demuxer.
This is the fastest capture path available in pure Python without a native
PipeWire helper. A C-based PipeWire client (or Steam's streaming_client)
would be needed for 30+ fps.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess

log = logging.getLogger(__name__)

# The plugin runs as the `deck` user; spectacle needs the Deck's user session
# environment (WAYLAND_DISPLAY, XDG_RUNTIME_DIR, HOME) to talk to KWin.
_DECK_ENV = {
    "XDG_RUNTIME_DIR": "/run/user/1000",
    "WAYLAND_DISPLAY": "wayland-0",
    "HOME": "/home/deck",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
}


def _deck_uid_gid() -> tuple[int, int]:
    """Return the (uid, gid) of the `deck` user, falling back to the caller."""
    import pwd, grp
    try:
        return pwd.getpwnam("deck").pw_uid, grp.getgrnam("deck").gr_gid
    except KeyError:
        return os.getuid(), os.getgid()


def grab_frame_png(out_path: str | None = None, timeout: float = 15.0) -> bytes | None:
    """Capture the whole screen to a PNG file and return its bytes.

    Uses `spectacle` run as the `deck` user with the Deck session environment.
    Returns the PNG bytes, or None on any failure (logged).
    """
    if out_path is None:
        out_path = "/tmp/deckcast_frame.png"

    with contextlib.suppress(OSError):
        if os.path.exists(out_path):
            os.unlink(out_path)

    uid, gid = _deck_uid_gid()

    try:
        proc = subprocess.run(
            ["spectacle", "-b", "-n", "-o", out_path],
            env=_DECK_ENV,
            user=uid,
            group=gid,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        log.warning("grab_frame: spectacle not found on PATH")
        return None
    except subprocess.TimeoutExpired:
        log.warning("grab_frame: spectacle timed out after %ss", timeout)
        return None
    except Exception as e:
        log.warning("grab_frame: spectacle failed: %s", e)
        return None

    stderr = proc.stderr.decode(errors="replace")[:300]

    if proc.returncode != 0 or not os.path.exists(out_path):
        log.warning("grab_frame: spectacle rc=%s stderr=%s", proc.returncode, stderr)
        return None

    try:
        with open(out_path, "rb") as f:
            data = f.read()
    except OSError as e:
        log.warning("grab_frame: could not read %s: %s", out_path, e)
        return None

    # Clean up the temp file — we've read it into memory.
    with contextlib.suppress(OSError):
        os.unlink(out_path)

    if not data:
        log.warning("grab_frame: empty PNG")
        return None

    log.debug("grab_frame: got %d bytes", len(data))
    return data
