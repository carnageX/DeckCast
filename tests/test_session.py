"""Unit tests for backend.cast_session.

Uses a MockTransport that records calls and returns canned replies.
"""

import asyncio
import unittest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import backend.cast_session as cs
import backend.cast_transport as ct


class MockTransport:
    """Mimics the CastTransport API used by CastSession."""

    def __init__(self, replies=None, transport_id="web-5"):
        self.replies = replies or {}
        self.calls = []
        self._next_id = 1
        self._transport_id = transport_id

    async def launch_app(self, app_id="CC1AD845"):
        self.calls.append(("launch_app", app_id))
        if "launch_error" in self.replies:
            raise ct.CastTransportError(self.replies["launch_error"])
        return self._transport_id

    async def send_media_load(self, url, content_type="video/mp4", title="Steam Deck"):
        self.calls.append(("send_media_load", url, content_type, title))
        return {"status": 0}

    async def send_media_play(self):
        self.calls.append(("send_media_play",))
        return {"status": 0}

    async def send_media_pause(self):
        self.calls.append(("send_media_pause",))
        return {"status": 0}

    async def send_media_stop(self):
        self.calls.append(("send_media_stop",))
        return {"status": 0}

    async def send_system_stop(self):
        self.calls.append(("send_system_stop",))
        return {"status": 0}


class TestCastSession(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.mock = MockTransport()
        self.s = cs.CastSession(self.mock)

    # -- launch ---------------------------------------------------------------

    async def test_launch_success(self):
        tid = await self.s.launch()
        self.assertEqual(tid, "web-5")
        self.assertEqual(self.s.transport_id, "web-5")
        self.assertEqual(len(self.mock.calls), 1)
        self.assertEqual(self.mock.calls[0][0], "launch_app")

    async def test_launch_failure_raises(self):
        self.mock.replies["launch_error"] = "timeout"
        with self.assertRaises(ct.CastTransportError):
            await self.s.launch()
        self.assertIsNone(self.s.transport_id)

    # -- load_live ------------------------------------------------------------

    async def test_load_live_without_session_starts_one(self):
        url = "http://192.168.1.10:8069/live"
        await self.s.load_live(url)
        # Should have called launch_app (since no session) then send_media_load
        launch_calls = [c for c in self.mock.calls if c[0] == "launch_app"]
        load_calls = [c for c in self.mock.calls if c[0] == "send_media_load"]
        self.assertEqual(len(launch_calls), 1)
        self.assertEqual(len(load_calls), 1)
        self.assertEqual(load_calls[0][1], url)

    async def test_load_live_with_existing_session(self):
        self.s.transport_id = "web-5"
        url = "http://10.0.0.5:8069/live"
        await self.s.load_live(url)
        launch_calls = [c for c in self.mock.calls if c[0] == "launch_app"]
        load_calls = [c for c in self.mock.calls if c[0] == "send_media_load"]
        self.assertEqual(len(launch_calls), 0)  # no new launch
        self.assertEqual(len(load_calls), 1)
        self.assertEqual(load_calls[0][1], url)

    async def test_load_live_custom_params(self):
        self.s.transport_id = "web-5"
        await self.s.load_live(
            url="http://1.2.3.4:8069/live",
            content_type="video/webm",
            title="Deck Mirror",
        )
        load_calls = [c for c in self.mock.calls if c[0] == "send_media_load"]
        self.assertEqual(load_calls[0][2], "video/webm")
        self.assertEqual(load_calls[0][3], "Deck Mirror")

    # -- play / pause / stop --------------------------------------------------

    async def test_play_sends_play(self):
        self.s.transport_id = "web-5"
        await self.s.play()
        play_calls = [c for c in self.mock.calls if c[0] == "send_media_play"]
        self.assertEqual(len(play_calls), 1)

    async def test_play_no_session(self):
        # Should be a no-op without a transport_id
        await self.s.play()
        play_calls = [c for c in self.mock.calls if c[0] == "send_media_play"]
        self.assertEqual(len(play_calls), 0)

    async def test_pause_sends_pause(self):
        self.s.transport_id = "web-5"
        await self.s.pause()
        pause_calls = [c for c in self.mock.calls if c[0] == "send_media_pause"]
        self.assertEqual(len(pause_calls), 1)

    async def test_stop_sends_stop(self):
        self.s.transport_id = "web-5"
        await self.s.stop()
        stop_calls = [c for c in self.mock.calls if c[0] == "send_media_stop"]
        self.assertEqual(len(stop_calls), 1)

    async def test_stop_no_session(self):
        await self.s.stop()
        stop_calls = [c for c in self.mock.calls if c[0] == "send_media_stop"]
        self.assertEqual(len(stop_calls), 0)

    # -- close ----------------------------------------------------------------

    async def test_close_sends_system_stop(self):
        self.s.transport_id = "web-5"
        await self.s.close()
        self.assertIsNone(self.s.transport_id)
        stop_calls = [c for c in self.mock.calls if c[0] == "send_system_stop"]
        self.assertEqual(len(stop_calls), 1)

    async def test_close_no_session(self):
        # Should still try to send system stop (harmless)
        await self.s.close()
        self.assertIsNone(self.s.transport_id)
