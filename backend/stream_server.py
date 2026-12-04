"""
A small threaded HTTP server that serves one endpoint - `/live` - whose body is
a live video+audio stream of the Steam Deck's display and default audio sink.

Implementation notes:
  * We capture with `ffmpeg`:
        video  -f kmsgrab            (Linux KMS grab, zero-copy, low latency)
        audio  -f pulse              (PulseAudio sink monitor)
  * Encode with `-c:v h264_vaapi` (hardware H.264 on the APU) and
    `-c:a aac`.
  * Re-mux into **fragmented MP4** with `frag_keyframe + empty_moov` so the
    Chromecast's media receiver can start playing immediately, without
    waiting for a final `moov` box.
  * The server runs in a *daemon thread* so we can shut it down cleanly.
  * Binding to 0.0.0.0 is required: the Chromecast must reach the Deck over
    the LAN.

This module is written to be **portable** — if you run it on a non-Deck
dev box (Windows, macOS, Linux without Pulse) it will still start, and the
`/live` endpoint will return 501 with a helpful message instead of crashing.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

log = logging.getLogger(__name__)

DEFAULT_PORT = 8069

from . import bin_fetch  # noqa: E402  (grim locator / first-run downloader)


def get_local_ip() -> str:
    """Best-effort discovery of the Deck's LAN IP.

    Uses the "connect to 8.8.8.8" trick (no packets are actually sent), so it
    works on any machine that is on a LAN with a default route.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


# ------------------------------------------------------------------ #
#  capture pipeline
# ------------------------------------------------------------------ #

def _build_pipeline(grim_path: str | None = None) -> list:
    """
    Build the shell pipeline that produces fragmented-mp4 on stdout.

    On a Steam Deck this is:
      1. grim captures frames at ~20fps → PNG sequence (Wayland wlr-screencopy)
      2. ffmpeg reads the PNG sequence (image2 demuxer) + PulseAudio
      3. Encode H.264 (VA-API) + AAC → MPEG-TS → fragmented MP4

    On anything else we fall back to a *demo* pipeline that produces a
    synthetic 720p H.264 test pattern so the plugin is still end-to-end
    testable off the Deck.

    `grim_path` is the resolved path to a `grim` binary.  It is *injected* by
    the caller (which owns the resolve/download decision) so this function
    stays pure and unit-testable.  If None on Linux, we emit a pipeline that
    fails fast with a clear message rather than hanging.
    """
    if sys.platform != "linux":
        return [
            "ffmpeg", "-loglevel", "warning",
            "-f", "lavfi", "-i", "testsrc=duration=30:size=1280x720:rate=60",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4", "pipe:1",
        ]

    # Linux / Steam Deck: real pipeline.
    #
    # SteamOS 3 uses KWin (Wayland/Plasma).  The fast, low-level capture path
    # is `grim`, which speaks the Wayland `wlr-screencopy` protocol directly to
    # KWin (no portal round-trip, no KDE UI process to spawn).  We run `grim`
    # in a tight loop to produce a PNG sequence, then feed it to ffmpeg's
    # image2 demuxer alongside the PipeWire/Pulse audio, and encode to
    # fragmented H.264 MP4 for the Chromecast.
    if not grim_path:
        log.error(
            "No `grim` path supplied to _build_pipeline; "
            "the /live stream cannot capture the screen."
        )
        return ["sh", "-c", "echo 'grim not available' >&2; exit 1"]

    # Embed the resolved grim path (single-quoted; it's a trusted absolute path
    # we produced, but guard anyway).
    grim_safe = grim_path.replace("'", "'\\''")
    # Bundled libs live alongside grim (…/bin/grim  →  …/bin/lib), per the
    # asset layout produced by scripts/build_grim.sh.  Only apply LD_LIBRARY_
    # PATH when we actually have a bundled lib/ dir (i.e. the downloaded copy,
    # not a system grim).
    lib_dir = os.path.join(os.path.dirname(grim_path), "lib")
    if not (os.path.isdir(lib_dir) and os.path.exists(os.path.join(lib_dir, "libwayland-client.so"))):
        lib_dir = ""
    ld_prefix = (
        f"export LD_LIBRARY_PATH='{lib_dir}'${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}; "
        if lib_dir else ""
    )

    pipeline_script = r"""
set -e
FRAME_DIR="/tmp/deckcast_frames"
mkdir -p "$FRAME_DIR"
rm -f "$FRAME_DIR"/*.png

""" + ld_prefix + r"""

# Video: capture frames using grim at ~20fps (background loop)
(
  i=0
  while true; do
    FILE=$(printf "%s/frame_%05d.png" "$FRAME_DIR" $i)
    env XDG_RUNTIME_DIR=/run/user/1000 \
        WAYLAND_DISPLAY=wayland-0 \
        HOME=/home/deck \
      __GRIM__ "$FILE" 2>/dev/null || true
    i=$((i+1))
    sleep 0.05
  done
) &
CAP_PID=$!

# Audio + Video → H.264 (VA-API) + AAC → MPEG-TS → fragmented MP4
env XDG_RUNTIME_DIR=/run/user/1000 \
    WAYLAND_DISPLAY=wayland-0 \
    HOME=/home/deck \
  ffmpeg -loglevel warning \
    -framerate 20 -i "$FRAME_DIR/frame_%05d.png" \
    -f pulse -ac 2 -i 0 \
    -vaapi_device /dev/dri/renderD128 \
    -vf hwmap=derive_device=vaapi,scale_vaapi=format=nv12 \
    -c:v h264_vaapi -bf 1 -c:a aac -b:a 128k \
    -f mpegts pipe:1 | \
  ffmpeg -loglevel warning -f mpegts -i pipe:0 \
    -c copy -bsf:v h264_mp4toannexb \
    -movflags frag_keyframe+empty_moov \
    -max_muxing_queue_size 9999 \
    -f mp4 pipe:1

# Cleanup
kill $CAP_PID 2>/dev/null || true
rm -rf "$FRAME_DIR"
""".replace("__GRIM__", f"'{grim_safe}'")
    return ["sh", "-c", pipeline_script]


def start_capture() -> Optional[subprocess.Popen]:
    """Build and start the ffmpeg pipeline.  Returns the final Popen (whose
    stdout is the finished stream) or None on failure."""
    if shutil.which("ffmpeg") is None:
        log.error("ffmpeg not found on PATH; install it (e.g. `sudo apt install ffmpeg`)")
        return None

    # Resolve (and, on first run, download) a working grim.  This is the one
    # place the network is touched; it's a no-op once a grim is present.
    grim_path = bin_fetch.ensure_grim()
    pipeline = _build_pipeline(grim_path)
    log.info("Starting capture (grim=%s): %s", grim_path, " ".join(pipeline[:3]))
    try:
        return subprocess.Popen(
            pipeline,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except Exception:
        log.exception("Failed to start capture pipeline")
        return None


def stop_capture():
    proc = _StreamHandler.stream_proc
    if proc is None:
        return
    _StreamHandler.stream_proc = None

    # Only kill the whole process GROUP if this process has its OWN group
    # (start_capture() launches the real pipeline with start_new_session=True
    # so it does).  killpg() on a pgid that equals our OWN group would SIGKILL
    # the calling process and every sibling — which is exactly how a test's
    # fake `sleep` process used to take the runner down with it.  Guarded by a
    # pgid comparison so we can never signal ourselves.
    try:
        if proc.pid is not None and os.getpgid(proc.pid) != os.getpgrp():
            os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()

    with contextlib.suppress(Exception):
        proc.wait(timeout=3)
    # Belt and braces: if it's somehow still alive, kill it directly.
    with contextlib.suppress(Exception):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
    log.info("Capture pipeline stopped")


# ------------------------------------------------------------------ #
#  HTTP handler
# ------------------------------------------------------------------ #

class _StreamHandler(BaseHTTPRequestHandler):
    stream_proc: Optional[subprocess.Popen] = None  # class-level, shared
    protocol_version = "HTTP/1.1"  # Chromecast requires HTTP/1.1

    def log_message(self, fmt, *args):  # silence default stderr logging
        log.debug(fmt, *args)

    def _send_json(self, status: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            self._send_json(200, {
                "capture_running": self.stream_proc is not None and self.stream_proc.poll() is None,
                "ffmpeg": shutil.which("ffmpeg"),
                "ip": get_local_ip(),
            })
            return

        if self.path == "/debug/frame":
            # One-shot capture via grim (the Deck's fast Wayland capture path).
            # bin_fetch resolves a working grim (system or downloaded) and
            # capture_png() runs it with the right Wayland session env.
            import tempfile
            grim_path = bin_fetch.ensure_grim()
            if not grim_path:
                self._send_json(500, {
                    "error": "grim not available",
                    "hint": "no system grim and the first-run download failed",
                })
                return

            fd, out_path = tempfile.mkstemp(prefix="deckcast_frame_", suffix=".png")
            os.close(fd)
            ok = bin_fetch.capture_png(grim_path, out_path, timeout=20)
            png = None
            if ok:
                try:
                    with open(out_path, "rb") as f:
                        png = f.read()
                except OSError:
                    png = None
            with contextlib.suppress(OSError):
                os.unlink(out_path)

            if png:
                log.info("Debug frame: captured %d bytes via grim", len(png))
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            else:
                log.warning("Debug frame: grim capture failed")
                self._send_json(500, {
                    "error": "screen capture failed",
                    "hint": "grim could not produce a frame (is a Wayland session running?)",
                })
            return

        if self.path not in ("/live", "/"):
            self.send_error(404)
            return

        # (re)start the capture pipeline on every request so the stream is
        # always fresh for the new viewer.
        stop_capture()
        proc = start_capture()
        if proc is None:
            self._send_json(500, {"error": "capture pipeline failed to start"})
            return
        type(self).stream_proc = proc

        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        assert proc.stdout is not None
        bytes_sent = 0
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                bytes_sent += len(chunk)
                self.wfile.write(b"%x\r\n" % len(chunk))
                self.wfile.write(chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            stop_capture()
        finally:
            if type(self).stream_proc is proc:
                type(self).stream_proc = None
            if bytes_sent == 0:
                # Stream produced no data — drain stderr to see why
                with contextlib.suppress(Exception):
                    stderr = proc.stderr.read(4096) if proc.stderr else b""
                log.warning(
                    "Stream produced 0 bytes; ffmpeg stderr: %s",
                    stderr.decode(errors="replace") if stderr else "(empty)",
                )


# ------------------------------------------------------------------ #
#  public singleton
# ------------------------------------------------------------------ #

class StreamServer:
    _instance: Optional["StreamServer"] = None
    _lock = threading.Lock()

    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT):
        self.host = host
        self.port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @classmethod
    def _make_server(cls, host: str, port: int) -> ThreadingHTTPServer:
        # daemon_threads=True so handler threads never hold the process open
        # (critical for clean unittest shutdown); a per-connection timeout so
        # a stalled client can't wedge a handler thread forever.
        httpd = ThreadingHTTPServer((host, port), _StreamHandler)
        httpd.daemon_threads = True
        httpd.timeout = 5
        return httpd

    @classmethod
    def start(cls, port: int = DEFAULT_PORT) -> "StreamServer":
        with cls._lock:
            if cls._instance is not None:
                return cls._instance
            server = cls(port=port)
            server._httpd = cls._make_server(server.host, server.port)
            server._thread = threading.Thread(
                target=server._httpd.serve_forever,
                name="cast-stream-server",
                daemon=True,
            )
            server._thread.start()
            cls._instance = server
            log.info("Stream server listening on %s:%s", server.host, server.port)
            return server

    @classmethod
    def stop(cls):
        with cls._lock:
            instance = cls._instance
            cls._instance = None
        if instance is None:
            return
        # stop_capture() can block on process teardown; run it OUTSIDE the lock
        # so a handler thread calling stop_capture() can't deadlock on it.
        stop_capture()
        with contextlib.suppress(Exception):
            instance._httpd.shutdown()
        with contextlib.suppress(Exception):
            instance._httpd.server_close()
        instance._httpd = None
        instance._thread = None
        log.info("Stream server stopped")

    @classmethod
    def is_running(cls) -> bool:
        return cls._instance is not None and cls._instance._httpd is not None

    @classmethod
    def stream_url(cls) -> str:
        return f"http://{get_local_ip()}:{DEFAULT_PORT}/live"
