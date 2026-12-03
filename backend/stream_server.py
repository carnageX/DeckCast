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

def _build_pipeline() -> list:
    """
    Build the shell pipeline that produces fragmented-mp4 on stdout.

    On a Steam Deck this is:
      1. pulse -> wav (deck user, XDG_RUNTIME_DIR set)
      2. kmsgrab -> vaapi h264, mux with the audio above (root, /dev/dri)
      3. remux to fragmented mp4

    On anything else we fall back to a *demo* pipeline that produces a
    synthetic 720p H.264 test pattern so the plugin is still end-to-end
    testable off the Deck.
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
    # SteamOS 3 uses KWin (Wayland/Plasma).  x11grab, kmsgrab, and fb0 all
    # fail to capture the real compositor output.  The reliable method is to
    # use `spectacle` (KDE's screenshot tool) which CAN capture the Wayland
    # compositor output.
    #
    # Pipeline:
    #   1. spectacle captures frames at 30fps → PNG files → ffmpeg
    #   2. PipeWire/PulseAudio capture → wav → ffmpeg (second input)
    #   3. Encode H.264 (vaapi) + AAC
    #   4. Remux to fragmented MP4
    #
    # The shell script:
    #   - runs spectacle in a loop, capturing frames at 30fps to /tmp
    #   - runs ffmpeg with image2 demuxer (reading PNGs) + pulse audio
    #   - pipes the encoded stream to a second ffmpeg for MP4 remux
    pipeline_script = r"""
FRAME_DIR="/tmp/deckcast_frames"
mkdir -p "$FRAME_DIR"
rm -f "$FRAME_DIR"/*.png

# Video: capture frames using spectacle at 30fps (background)
(
  i=0
  while true; do
    FILE=$(printf "%s/frame_%05d.png" "$FRAME_DIR" $i)
    runuser -l deck -c "export XDG_RUNTIME_DIR=/run/user/1000; \
      export WAYLAND_DISPLAY=wayland-0; \
      spectacle -b -n -o '$FILE'" 2>/dev/null
    i=$((i+1))
    sleep 0.033
  done
) &
CAP_PID=$!

# Audio + Video → H.264 + AAC → MPEG-TS
runuser -l deck -c "export XDG_RUNTIME_DIR=/run/user/1000; \
  ffmpeg -loglevel warning \
    -framerate 30 -i '$FRAME_DIR/frame_%05d.png' \
    -f pulse -ac 2 -i 0 \
    -vaapi_device /dev/dri/renderD128 \
    -vf hwmap=derive_device=vaapi,scale_vaapi=format=nv12 \
    -c:v h264_vaapi -bf 1 -c:a aac -b:a 128k \
    -f mpegts pipe:1" | \
  ffmpeg -loglevel warning -f mpegts -i pipe:0 \
    -c copy -bsf:v h264_mp4toannexb \
    -movflags frag_keyframe+empty_moov \
    -max_muxing_queue_size 9999 \
    -f mp4 pipe:1

# Cleanup
kill $CAP_PID 2>/dev/null
rm -rf "$FRAME_DIR"
"""
    return ["sh", "-c", pipeline_script]


def start_capture() -> Optional[subprocess.Popen]:
    """Build and start the ffmpeg pipeline.  Returns the final Popen (whose
    stdout is the finished stream) or None on failure."""
    if shutil.which("ffmpeg") is None:
        log.error("ffmpeg not found on PATH; install it (e.g. `sudo apt install ffmpeg`)")
        return None

    pipeline = _build_pipeline()
    log.info("Starting capture: %s", " ".join(pipeline))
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
            # Capture a single PNG frame and return it.
            # Try multiple methods and report which works.
            methods = [
                ("spectacle",
                 'runuser -l deck -c "export XDG_RUNTIME_DIR=/run/user/1000; '
                 'export WAYLAND_DISPLAY=wayland-0; '
                 'spectacle -b -n -o /tmp/deckcast_debug_frame.png"'),
                ("fb0",
                 'cat /dev/fb0 | ffmpeg -y -loglevel error '
                 '-f rawvideo -pixel_format bgra -video_size 1280x800 -i pipe:0 '
                 '-frames:v 1 /tmp/deckcast_debug_frame.png'),
            ]
            
            results = []
            success = False
            for name, cmd in methods:
                try:
                    proc = subprocess.run(
                        ["sh", "-c", cmd],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
                    )
                    stderr = proc.stderr.decode(errors="replace")[:300]
                    if os.path.exists("/tmp/deckcast_debug_frame.png"):
                        results.append(f"{name}: OK")
                        success = True
                        break
                    else:
                        results.append(f"{name}: FAILED ({stderr})")
                        # Clean up partial file
                        with contextlib.suppress(Exception):
                            os.unlink("/tmp/deckcast_debug_frame.png")
                except Exception as e:
                    results.append(f"{name}: ERROR ({e})")
            
            if success:
                with open("/tmp/deckcast_debug_frame.png", "rb") as f:
                    png = f.read()
                # Add diagnostic info: check if the image is mostly white/black
                # by sampling a few pixels (simple heuristic)
                import struct
                # PNG signature
                if png[:8] == b'\x89PNG\r\n\x1a\n':
                    # Try to get image dimensions from IHDR
                    if len(png) > 24:
                        width, height = struct.unpack(">II", png[16:24])
                    else:
                        width, height = 0, 0
                else:
                    width, height = 0, 0
                
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("X-Image-Width", str(width))
                self.send_header("X-Image-Height", str(height))
                self.send_header("X-Image-Size-Bytes", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            else:
                self._send_json(500, {
                    "error": "all capture methods failed",
                    "details": results,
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
