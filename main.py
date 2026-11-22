"""
Decky plugin: cast the Steam Deck screen (and audio) to a standard Chromecast.

Design
------
This plugin implements the CASTv2 protocol directly (see `backend/`):

  * `cast_transport.py`   - the low-level transport (framing, ping/ack, JSON)
  * `cast_session.py`     - the high-level session/media control
  * `cast_discovery.py`   - mDNS discovery of receivers
  * `stream_server.py`    - a threaded HTTP server that serves `/live`

Why this approach?
    A standard Chromecast (not Google TV) has no public "cast screen" endpoint
    that third parties can drive over CASTv2; the only supported way to
    "mirror" a screen is to open a session with the built-in media receiver and
    `load` a live stream.  We therefore serve the Deck's own display (captured
    with ffmpeg/kmsgrab + VAAPI H.264 + Pulse audio) as a live fragmented-mp4
    stream on a local HTTP server, and tell the receiver to play it.  This is
    the same technique used by `chromecast-decky-plugin` and by pychromecast's
    live-stream support.

Decky integration
    * `_main()` runs in an asyncio task for the life of the plugin; it starts
      the mDNS browser and the stream server on demand.
    * The frontend (see `src/index.tsx`) can call `list_devices()`,
      `start_casting(device)` and `stop_casting()` over the Decky `callable`
      bridge.
    * `plugin.json` sets `"flags": ["root"]` because capturing the display via
      `/dev/dri/card0` and joining the mDNS multicast group both require root.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import pathlib

# Decky sets these for us; if they're missing (e.g. when running locally)
# fall back to sensible defaults so the plugin still works under `python main.py`.
#
# Only the plugin ROOT goes on sys.path (not backend/ itself): `backend` must
# be imported as a proper package (`import backend.cast_session`) so the
# relative import inside cast_session.py resolves. Putting backend/ directly
# on the path would let those modules be loaded under two identities and break
# the relative import under Decky.
PLUGIN_DIR = str(pathlib.Path(__file__).parent.resolve())
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

try:
    import decky
except ImportError:  # running outside Decky
    import types
    decky = types.ModuleType("decky")
    decky.logger = logging.getLogger("decky")
    decky.emit = lambda *a, **kw: None
    decky.DECKY_HOME = os.path.expanduser("~")
    decky.DECKY_USER_HOME = os.path.expanduser("~")
    decky.DECKY_PLUGIN_SETTINGS_DIR = decky.DECKY_HOME
    decky.DECKY_PLUGIN_RUNTIME_DIR = decky.DECKY_HOME
    decky.DECKY_PLUGIN_LOG_DIR = decky.DECKY_HOME
    decky.migrate_settings = lambda *a, **kw: None
    decky.migrate_runtime = lambda *a, **kw: None
    decky.migrate_logs = lambda *a, **kw: None

import backend.cast_transport as transport_mod
import backend.cast_session as session_mod
import backend.cast_discovery as discovery_mod
import backend.stream_server as stream_mod

logging.basicConfig(
    level=logging.INFO,
    format="[deckcast] %(asctime)s %(levelname)s %(message)s",
)
log = decky.logger if hasattr(decky, "logger") else logging.getLogger("deckcast")


class Plugin:
    """Decky entry point.  Decky instantiates this class and calls `_main()`
    (an async task) when the plugin loads, and `_unload()` when it unloads.
    """

    # ------------------------------------------------------------------ #
    #  state
    # ------------------------------------------------------------------ #

    browser: "discovery_mod.CastBrowser | None" = None
    session: "session_mod.CastSession | None" = None
    transport: "transport_mod.CastTransport | None" = None
    stream_server_started: bool = False
    _active_device_name: str = ""
    _main_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    #  Decky lifecycle hooks
    # ------------------------------------------------------------------ #

    async def _main(self):
        log.info("deckcast plugin loaded; waiting for user action")
        self._main_task = asyncio.current_task()

        # Start the stream server immediately so /debug/frame and /status
        # are available without first initiating a cast.
        if not stream_mod.StreamServer.is_running():
            try:
                stream_mod.StreamServer.start()
                log.info("Stream server started at plugin load")
            except Exception:
                log.exception("Failed to start stream server at plugin load")

    async def _unload(self):
        log.info("deckcast plugin unloading")
        await self.stop_casting()
        await self.stop_discovery()

    async def _uninstall(self):
        log.info("deckcast plugin uninstalling")
        await self._unload()

    async def _migration(self):
        pass

    # ------------------------------------------------------------------ #
    #  public API (callable from the frontend)
    # ------------------------------------------------------------------ #

    async def start_discovery(self) -> None:
        if self.browser is not None:
            return
        self.browser = discovery_mod.CastBrowser()
        await self.browser.start()

    async def stop_discovery(self) -> None:
        if self.browser is not None:
            await self.browser.stop()
            self.browser = None

    async def list_devices(self) -> list:
        if self.browser is None:
            await self.start_discovery()
        else:
            # actively re-broadcast queries so a device we missed gets
            # another chance to answer (this is what "Rescan" is for)
            self.browser.rescan()
        # give the browser a moment to find anything
        await asyncio.sleep(2.0)
        return [self._device_to_dict(d) for d in self.browser.list_devices()]

    async def get_active_device(self) -> dict | None:
        if not self._active_device_name or self.session is None:
            return None
        return {"name": self._active_device_name}

    async def start_casting(self, device: dict) -> None:
        name = device.get("friendly_name") or device.get("name") or device.get("full_name")
        host = device.get("host")
        port = int(device.get("port", 8009))

        # make sure the stream server is up
        if not stream_mod.StreamServer.is_running():
            stream_mod.StreamServer.start()
        url = stream_mod.StreamServer.stream_url()

        # build the transport
        tr = transport_mod.CastTransport(host, port)
        await tr.connect()
        tr.on(transport_mod.NS_MEDIA, lambda m: log.info("receiver -> %s", m))

        session = session_mod.CastSession(tr)
        await session.load_live(url)
        await session.play()

        # replace any previous session
        if self.session is not None:
            await self._safe_close_session()
        self.transport = tr
        self.session = session
        self._active_device_name = name
        log.info("Casting to %s (%s:%s) via %s", name, host, port, url)
        try:
            await decky.emit("cast_state_changed", {"casting": True, "device": name})
        except Exception:
            pass

    async def stop_casting(self) -> None:
        await self._safe_close_session()
        stream_mod.StreamServer.stop()
        self._active_device_name = ""
        log.info("Casting stopped")
        try:
            await decky.emit("cast_state_changed", {"casting": False})
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  internal helpers
    # ------------------------------------------------------------------ #

    async def _safe_close_session(self):
        if self.session is not None:
            try:
                await self.session.stop()
            except Exception as e:
                log.warning("stop failed: %s", e)
            try:
                await self.session.close()
            except Exception as e:
                log.warning("closeSession failed: %s", e)
            try:
                await self.transport.close()
            except Exception as e:
                log.warning("transport close failed: %s", e)
        self.session = None
        self.transport = None

    @staticmethod
    def _device_to_dict(d: "discovery_mod.CastDevice") -> dict:
        return {
            "name": d.name,
            "full_name": d.full_name,
            "friendly_name": d.friendly_name,
            "model": d.model,
            "host": d.host,
            "port": d.port,
        }
