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
    def __init__(self, replies=None):
        self.replies = replies or {}
        self.calls = []
        self._next_id = 1

    async def request(self, ns, payload, timeout=None):
        self.calls.append(("request", ns, payload, timeout))
        key = payload.get("type", "")
        if key in self.replies:
            return self.replies[key]
        # default: success
        return {"status": 0, "sessionId": 1, "mediaSessionId": 100,
                "requestId": self._next_id}

    async def fire_and_forget(self, ns, payload, timeout=None):
        self.calls.append(("fire_and_forget", ns, payload, timeout))
        key = payload.get("type", "")
        if key in self.replies:
            return self.replies[key]
        return {"status": 0, "requestId": self._next_id}


class TestCastSession(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.mock = MockTransport()
        self.s = cs.CastSession(self.mock)

    # -- start ---------------------------------------------------------------

    async def test_start_success(self):
        sid = await self.s.start()
        self.assertEqual(sid, 1)
        self.assertEqual(self.s.session_id, 1)
        self.assertEqual(len(self.mock.calls), 1)
        self.assertEqual(self.mock.calls[0][0], "request")
        self.assertEqual(self.mock.calls[0][2]["type"], "openSession")

    async def test_start_failure_raises(self):
        self.mock.replies["openSession"] = {"status": 1, "message": "denied"}
        with self.assertRaises(ct.CastTransportError):
            await self.s.start()
        self.assertIsNone(self.s.session_id)

    # -- close ---------------------------------------------------------------

    async def test_close_sends_close_session(self):
        self.s.session_id = 5
        await self.s.close()
        self.assertIsNone(self.s.session_id)
        self.assertIsNone(self.s.load_token)
        # Should have called fire_and_forget with closeSession
        ff = [c for c in self.mock.calls if c[0] == "fire_and_forget"]
        self.assertEqual(len(ff), 1)
        self.assertEqual(ff[0][2]["type"], "closeSession")
        self.assertEqual(ff[0][2]["sessionId"], 5)

    async def test_close_no_session(self):
        # Should be a no-op
        await self.s.close()
        self.assertEqual(len(self.mock.calls), 0)

    # -- load_live ------------------------------------------------------------

    async def test_load_live_success(self):
        await self.s.load_live("http://192.168.1.10:8069/live")
        self.assertEqual(self.s.load_token, 100)
        self.assertEqual(self.s.session_id, 1)
        # Check the load payload
        req = [c for c in self.mock.calls if c[0] == "request"]
        load_calls = [c for c in req if c[2].get("type") == "load"]
        self.assertEqual(len(load_calls), 1)
        media = load_calls[0][2]["media"]
        self.assertEqual(media["contentId"], "http://192.168.1.10:8069/live")
        self.assertEqual(media["streamType"], "LIVE")
        self.assertEqual(media["contentType"], "video/mp2t")

    async def test_load_live_custom_params(self):
        await self.s.load_live(
            "http://10.0.0.1:8069/live",
            content_type="application/vnd.apple.mpegurl",
            width=1920, height=1080, title="My Deck",
        )
        req = [c for c in self.mock.calls if c[0] == "request"]
        load_calls = [c for c in req if c[2].get("type") == "load"]
        media = load_calls[0][2]["media"]
        self.assertEqual(media["contentType"], "application/vnd.apple.mpegurl")
        self.assertEqual(media["metadata"]["title"], "My Deck")
        self.assertEqual(media["customData"]["width"], 1920)

    async def test_load_live_failure_raises(self):
        self.mock.replies["load"] = {"status": 2, "message": "unsupported"}
        # Open session first
        self.mock.replies["openSession"] = {"status": 0, "sessionId": 1}
        with self.assertRaises(ct.CastTransportError):
            await self.s.load_live("http://1.2.3.4:8069/live")

    async def test_load_live_without_session_starts_one(self):
        await self.s.load_live("http://1.2.3.4:8069/live")
        # Should have called openSession (auto-start)
        types = [c[2].get("type") for c in self.mock.calls if c[0] == "request"]
        self.assertIn("openSession", types)

    # -- play / pause / stop ---------------------------------------------------

    async def test_play_sends_play(self):
        self.s.session_id = 7
        await self.s.play()
        ff = [c for c in self.mock.calls if c[0] == "fire_and_forget"]
        self.assertEqual(len(ff), 1)
        self.assertEqual(ff[0][2]["type"], "play")
        self.assertEqual(ff[0][2]["sessionId"], 7)

    async def test_play_no_session(self):
        await self.s.play()
        self.assertEqual(len(self.mock.calls), 0)

    async def test_pause_sends_pause(self):
        self.s.session_id = 7
        await self.s.pause()
        ff = [c for c in self.mock.calls if c[0] == "fire_and_forget"]
        self.assertEqual(ff[0][2]["type"], "pause")

    async def test_stop_sends_stop(self):
        self.s.session_id = 7
        await self.s.stop()
        ff = [c for c in self.mock.calls if c[0] == "fire_and_forget"]
        self.assertEqual(ff[0][2]["type"], "stop")

    async def test_stop_no_session(self):
        await self.s.stop()
        self.assertEqual(len(self.mock.calls), 0)


if __name__ == "__main__":
    unittest.main()
