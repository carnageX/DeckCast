"""
The concrete screen-mirror command sequence against the Chromecast.

Strategy:
  1. Launch the Default Media Receiver (appId CC1AD845) via the receiver
     namespace.  This gives us a transportId to talk to.
  2. CONNECT to that transportId on the connection namespace.
  3. Send LOAD on the media namespace with our live stream URL.
  4. Send PLAY to start playback.

This is the standard way to "mirror" a screen to a plain Chromecast:
feed it a live HTTP stream of the screen and tell the media receiver to
play it.  It is the same technique used by pychromecast's live-stream
support and by the GNOME Network Displays app.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from .cast_transport import (
    CastTransport,
    CastTransportError,
    MEDIA_RECEIVER_APP_ID,
    NS_MEDIA,
    NS_RECEIVER,
    NS_SYSTEM,
)

log = logging.getLogger(__name__)


class CastSession:
    def __init__(self, transport: CastTransport):
        self.transport = transport
        self.app_id = MEDIA_RECEIVER_APP_ID
        self.transport_id: Optional[str] = None

    # ------------------------------------------------------------------ #
    #  lifecycle
    # ------------------------------------------------------------------ #

    async def launch(self) -> str:
        """
        Launch the Default Media Receiver and establish a virtual connection
        to it.  Returns the transportId.
        """
        self.transport_id = await self.transport.launch_app(self.app_id)
        log.info("Cast session ready (transportId=%s)", self.transport_id)
        return self.transport_id

    async def load_live(
        self,
        url: str,
        content_type: str = "video/mp4",
        title: str = "Steam Deck",
    ):
        """
        Instruct the media receiver to play our live stream.
        `url` should be reachable from the Chromecast, e.g.
        http://<deck-ip>:8069/live
        """
        if not self.transport_id:
            await self.launch()
        await self.transport.send_media_load(url, content_type, title)

    async def play(self):
        if not self.transport_id:
            return
        await self.transport.send_media_play()

    async def pause(self):
        if not self.transport_id:
            return
        await self.transport.send_media_pause()

    async def stop(self):
        if not self.transport_id:
            return
        await self.transport.send_media_stop()

    async def close(self):
        """Stop the app and clean up."""
        try:
            await self.transport.send_system_stop()
        except Exception as e:
            log.warning("system stop failed: %s", e)
        self.transport_id = None
        log.info("Cast session closed")
