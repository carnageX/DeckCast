"""
The concrete screen-mirror command sequence against the Chromecast.

For a *standard* Chromecast (not Google TV), there is no dedicated "cast
screen" protocol endpoint exposed over CASTv2 that a third party is allowed to
drive the way the official cast screen app does.  What we *can* do - and what
works reliably on a bare Chromecast - is:

  1. Open a session with the built-in media receiver
     (app: "urn:x-cast:com.google.media").
  2. Load our own live HLS/TS stream from the Deck, served over the LAN by a
     small HTTP server (see `stream_server.py`).
  3. The receiver plays it full-screen - i.e. it mirrors whatever we feed it.

This is the same approach used by `chromecast-decky-plugin`
(https://github.com/lufinkey/chromecast-decky-plugin) and by pychromecast's
`Chromecast.play_media` for live streams.  It is, to our knowledge, the only
way to "cast a screen" to a plain Chromecast from an arbitrary sender.

If/when Google exposes the true cast-screen protocol publicly, we would swap
the `load` payload below for the native one - the rest of the plugin is
protocol-agnostic.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from .cast_transport import (
    CastTransport,
    CastTransportError,
    NS_MEDIA,
    NS_SYSTEM,
)

log = logging.getLogger(__name__)


class CastSession:
    def __init__(self, transport: CastTransport):
        self.transport = transport
        self.app_id = "urn:x-cast:com.google.media"
        self.session_id: Optional[int] = None
        self.load_token: Optional[int] = None

    # ------------------------------------------------------------------ #
    #  lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> int:
        """Open the media-receiver session and return the session id."""
        reply = await self.transport.request(
            NS_MEDIA, {"type": "openSession", "appId": self.app_id}
        )
        if reply.get("status") != 0:
            raise CastTransportError(f"openSession failed: {reply}")
        self.session_id = reply.get("sessionId")
        log.info("Cast session %s opened (app=%s)", self.session_id, self.app_id)
        return self.session_id

    async def close(self):
        if self.session_id is None:
            return
        try:
            await self.transport.fire_and_forget(
                NS_MEDIA, {"type": "closeSession", "sessionId": self.session_id}
            )
        except Exception as e:
            log.warning("closeSession failed: %s", e)
        finally:
            self.session_id = None
            self.load_token = None

    # ------------------------------------------------------------------ #
    #  media control
    # ------------------------------------------------------------------ #

    async def load_live(
        self,
        url: str,
        content_type: str = "video/mp2t",
        width: int = 1280,
        height: int = 800,
        title: str = "Steam Deck",
    ):
        """
        Instruct the receiver to play our live stream (our "screen mirror").
        `url` should be reachable from the Chromecast, e.g.
        http://<deck-ip>:8069/live
        """
        if self.session_id is None:
            await self.start()

        load = {
            "type": "load",
            "sessionId": self.session_id,
            "media": {
                "contentId": url,
                "contentType": content_type,
                "streamType": "LIVE",
                "metadata": {
                    "metadataType": 0,
                    "title": title,
                },
                # These two fields tell the receiver the video is 1080p-class
                # so it can pick the right decode path; harmless if ignored.
                "customData": {"width": width, "height": height},
            },
        }
        reply = await self.transport.request(NS_MEDIA, load, timeout=20.0)
        if reply.get("status") != 0:
            raise CastTransportError(f"load failed: {reply}")
        self.load_token = reply.get("mediaSessionId")
        log.info(
            "Receiver will now play %s (mediaSession=%s)",
            url,
            self.load_token,
        )

    async def play(self):
        if self.session_id is None:
            return
        await self.transport.fire_and_forget(
            NS_MEDIA, {"type": "play", "sessionId": self.session_id}
        )

    async def stop(self):
        if self.session_id is None:
            return
        await self.transport.fire_and_forget(
            NS_MEDIA, {"type": "stop", "sessionId": self.session_id}
        )

    async def pause(self):
        if self.session_id is None:
            return
        await self.transport.fire_and_forget(
            NS_MEDIA, {"type": "pause", "sessionId": self.session_id}
        )
