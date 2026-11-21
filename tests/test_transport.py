"""Unit tests for backend.cast_transport.

Covers:
  * protobuf encoding/decoding round-trip
  * encode_cast_message length prefix
  * request() / fire_and_forget() with a mocked writer
  * on() listener registration
  * _dispatch with replies and push messages
  * close() cancelling pending futures
  * namespace constants
"""

import asyncio
import contextlib
import json
import struct
import sys
import unittest
import unittest.mock

sys.path.insert(0, ".")

import backend.cast_transport as ct


# ---------------------------------------------------------------------------
# protobuf helpers
# ---------------------------------------------------------------------------

class TestProtobuf(unittest.TestCase):

    def test_encode_varint_small(self):
        self.assertEqual(ct._encode_varint(0), b"\x00")
        self.assertEqual(ct._encode_varint(1), b"\x01")
        self.assertEqual(ct._encode_varint(127), b"\x7F")
        self.assertEqual(ct._encode_varint(128), b"\x80\x01")
        self.assertEqual(ct._encode_varint(300), b"\xAC\x02")

    def test_decode_varint_small(self):
        val, off = ct._decode_varint(b"\x00", 0)
        self.assertEqual(val, 0)
        val, off = ct._decode_varint(b"\x01", 0)
        self.assertEqual(val, 1)
        val, off = ct._decode_varint(b"\x7F", 0)
        self.assertEqual(val, 127)
        val, off = ct._decode_varint(b"\x80\x01", 0)
        self.assertEqual(val, 128)
        val, off = ct._decode_varint(b"\xAC\x02", 0)
        self.assertEqual(val, 300)

    def test_encode_decode_string_field(self):
        encoded = ct._encode_string_field(2, "hello")
        # field 2, wire type 2 -> tag = (2 << 3) | 2 = 18 = 0x12
        self.assertEqual(encoded[0], 0x12)
        # length
        self.assertEqual(encoded[1], 5)
        self.assertEqual(encoded[2:7], b"hello")

    def test_encode_decode_varint_field(self):
        encoded = ct._encode_varint_field(1, 0)
        # field 1, wire type 0 -> tag = (1 << 3) | 0 = 8 = 0x08
        self.assertEqual(encoded, b"\x08\x00")

    def test_encode_bytes_field(self):
        data = b"\x01\x02\x03"
        encoded = ct._encode_bytes_field(7, data)
        # field 7, wire type 2 -> tag = (7 << 3) | 2 = 58 = 0x3A
        self.assertEqual(encoded[0], 0x3A)
        self.assertEqual(encoded[1], 3)
        self.assertEqual(encoded[2:], data)


# ---------------------------------------------------------------------------
# encode_cast_message / decode_cast_message round-trip
# ---------------------------------------------------------------------------

class TestCastMessage(unittest.TestCase):

    def test_roundtrip_string_payload(self):
        payload = {"type": "CONNECT", "userAgent": "test"}
        pkt = ct.encode_cast_message(
            source_id="sender-0",
            destination_id="receiver-0",
            namespace="urn:x-cast:com.google.cast.tp.connection",
            payload=payload,
        )
        # First 4 bytes are length
        length = struct.unpack("!I", pkt[:4])[0]
        body = pkt[4:]
        self.assertEqual(length, len(body))

        decoded = ct.decode_cast_message(body)
        self.assertEqual(decoded["source_id"], "sender-0")
        self.assertEqual(decoded["destination_id"], "receiver-0")
        self.assertEqual(
            decoded["namespace"],
            "urn:x-cast:com.google.cast.tp.connection",
        )
        self.assertEqual(decoded["payload_type"], 0)
        self.assertEqual(decoded["payload"]["type"], "CONNECT")
        self.assertEqual(decoded["payload"]["userAgent"], "test")

    def test_roundtrip_binary_payload(self):
        binary = b"\x01\x02\x03\x04"
        pkt = ct.encode_cast_message(
            source_id="sender-0",
            destination_id="receiver-0",
            namespace="urn:x-cast:com.google.cast.tp.deviceauth",
            payload=None,
            payload_binary=binary,
        )
        length = struct.unpack("!I", pkt[:4])[0]
        body = pkt[4:]
        self.assertEqual(length, len(body))

        decoded = ct.decode_cast_message(body)
        self.assertEqual(decoded["payload_type"], 1)
        self.assertEqual(decoded["payload_binary"], binary)

    def test_roundtrip_empty_message(self):
        """deviceauth challenge: no payload, no binary."""
        pkt = ct.encode_cast_message(
            source_id="sender-0",
            destination_id="receiver-0",
            namespace="urn:x-cast:com.google.cast.tp.deviceauth",
            payload=None,
            payload_binary=None,
        )
        length = struct.unpack("!I", pkt[:4])[0]
        body = pkt[4:]
        decoded = ct.decode_cast_message(body)
        self.assertEqual(decoded["source_id"], "sender-0")
        self.assertEqual(decoded["destination_id"], "receiver-0")
        self.assertEqual(decoded["payload"], None)

    def test_roundtrip_media_load_payload(self):
        payload = {
            "type": "LOAD",
            "requestId": 1,
            "media": {
                "contentId": "http://192.168.1.10:8069/live",
                "contentType": "video/mp4",
                "streamType": "LIVE",
            },
            "autoplay": True,
        }
        pkt = ct.encode_cast_message(
            source_id="sender-0",
            destination_id="web-5",
            namespace="urn:x-cast:com.google.cast.media",
            payload=payload,
        )
        length = struct.unpack("!I", pkt[:4])[0]
        body = pkt[4:]
        decoded = ct.decode_cast_message(body)
        self.assertEqual(decoded["destination_id"], "web-5")
        self.assertEqual(decoded["payload"]["type"], "LOAD")
        self.assertEqual(decoded["payload"]["requestId"], 1)
        self.assertEqual(decoded["payload"]["media"]["streamType"], "LIVE")
        self.assertTrue(decoded["payload"]["autoplay"])

    def test_roundtrip_unicode(self):
        payload = {"title": "Héllo Wörld — 日本語"}
        pkt = ct.encode_cast_message(
            source_id="s", destination_id="d",
            namespace="ns", payload=payload,
        )
        body = pkt[4:]
        decoded = ct.decode_cast_message(body)
        self.assertEqual(decoded["payload"]["title"], "Héllo Wörld — 日本語")

    def test_length_prefix_is_4_bytes_be(self):
        pkt = ct.encode_cast_message(
            source_id="s", destination_id="d",
            namespace="ns", payload={"a": 1},
        )
        self.assertEqual(len(pkt) >= 4, True)
        declared = struct.unpack("!I", pkt[:4])[0]
        self.assertEqual(declared, len(pkt) - 4)


# ---------------------------------------------------------------------------
# namespace constants
# ---------------------------------------------------------------------------

class TestNamespaceConstants(unittest.TestCase):

    def test_ns_connection(self):
        self.assertEqual(ct.NS_CONNECTION, "urn:x-cast:com.google.cast.tp.connection")

    def test_ns_receiver(self):
        self.assertEqual(ct.NS_RECEIVER, "urn:x-cast:com.google.cast.receiver")

    def test_ns_media(self):
        self.assertEqual(ct.NS_MEDIA, "urn:x-cast:com.google.cast.media")

    def test_ns_system(self):
        self.assertEqual(ct.NS_SYSTEM, "urn:x-cast:com.google.cast.system")

    def test_ns_heartbeat(self):
        self.assertEqual(ct.NS_HEARTBEAT, "urn:x-cast:com.google.cast.tp.heartbeat")

    def test_media_receiver_app_id(self):
        self.assertEqual(ct.MEDIA_RECEIVER_APP_ID, "CC1AD845")


# ---------------------------------------------------------------------------
# request() and fire_and_forget()
# ---------------------------------------------------------------------------

class TestRequest(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        t._pending = {}
        t._next_request_id = 1
        return t

    async def test_request_success_with_injected_reply(self):
        """request() sends a message and waits for a reply matched by requestId."""
        t = self._make_transport()

        task = asyncio.ensure_future(
            t.request(ct.NS_MEDIA, {"type": "LOAD"}, timeout=5.0)
        )
        await asyncio.sleep(0.01)
        self.assertEqual(len(t._pending), 1)
        req_id = next(iter(t._pending))
        reply = {"requestId": req_id, "status": 0}
        await t._dispatch("ns", "dest", reply)
        result = await task
        self.assertEqual(result["status"], 0)

    async def test_request_timeout_raises(self):
        t = self._make_transport()
        with self.assertRaises(ct.CastTransportError):
            await t.request(ct.NS_MEDIA, {"type": "LOAD"}, timeout=0.1)

    async def test_fire_and_forget_success(self):
        t = self._make_transport()
        task = asyncio.ensure_future(
            t.fire_and_forget(ct.NS_MEDIA, {"type": "PLAY"}, timeout=5.0)
        )
        await asyncio.sleep(0.01)
        self.assertEqual(len(t._pending), 1)
        req_id = next(iter(t._pending))
        reply = {"requestId": req_id, "status": 0}
        await t._dispatch("ns", "dest", reply)
        result = await task
        self.assertEqual(result["status"], 0)

    async def test_fire_and_forget_returns_no_reply_on_timeout(self):
        t = self._make_transport()
        result = await t.fire_and_forget(ct.NS_MEDIA, {"type": "PLAY"}, timeout=0.1)
        self.assertEqual(result.get("type"), "no-reply")
        self.assertEqual(result.get("namespace"), ct.NS_MEDIA)

    async def test_send_system_stop(self):
        t = self._make_transport()
        # send_system_stop is fire-and-forget; should return a dict (no-reply
        # on timeout) without raising
        result = await t.send_system_stop()
        self.assertIn("type", result)


# ---------------------------------------------------------------------------
# on() listener registration and _dispatch
# ---------------------------------------------------------------------------

class TestOnListener(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        t._pending = {}
        return t

    async def test_on_registers_listener(self):
        t = self._make_transport()
        called = []
        t.on("ns1", lambda m: called.append(m))
        await t._dispatch("ns1", "dest", {"type": "x"})
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["type"], "x")

    async def test_on_multiple_listeners(self):
        t = self._make_transport()
        a, b = [], []
        t.on("ns", lambda m: a.append(m))
        t.on("ns", lambda m: b.append(m))
        await t._dispatch("ns", "dest", {"type": "x"})
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 1)

    async def test_on_different_namespaces(self):
        t = self._make_transport()
        a, b = [], []
        t.on("ns1", lambda m: a.append(m))
        t.on("ns2", lambda m: b.append(m))
        await t._dispatch("ns1", "dest", {"type": "x"})
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 0)


class TestDispatch(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        t._pending = {}
        return t

    async def test_dispatch_resolves_pending_future(self):
        t = self._make_transport()
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        t._pending[42] = fut
        await t._dispatch("ns", "dest", {"requestId": 42, "status": 0})
        self.assertTrue(fut.done())
        self.assertEqual(fut.result()["status"], 0)

    async def test_dispatch_already_done_future_untouched(self):
        t = self._make_transport()
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.set_result({"status": 99})
        t._pending[7] = fut
        await t._dispatch("ns", "dest", {"requestId": 7, "status": 0})
        self.assertEqual(fut.result()["status"], 99)  # unchanged

    async def test_push_listener_called(self):
        t = self._make_transport()
        called = []
        t.on("ns1", lambda m: called.append(m))
        await t._dispatch("ns1", "dest", {"type": "x"})
        self.assertEqual(len(called), 1)

    async def test_push_listener_exception_does_not_crash(self):
        t = self._make_transport()
        def bad(m):
            raise RuntimeError("boom")
        t.on("ns1", bad)
        # should not raise
        await t._dispatch("ns1", "dest", {"type": "x"})

    async def test_push_listener_not_called_for_other_ns(self):
        t = self._make_transport()
        a = []
        t.on("ns1", lambda m: a.append(m))
        await t._dispatch("ns2", "dest", {"type": "x"})
        self.assertEqual(len(a), 0)

    async def test_async_listener_called(self):
        t = self._make_transport()
        called = []
        async def handler(m):
            await asyncio.sleep(0)
            called.append(m)
        t.on("ns1", handler)
        await t._dispatch("ns1", "dest", {"type": "x"})
        self.assertEqual(len(called), 1)


# ---------------------------------------------------------------------------
# close() behaviour
# ---------------------------------------------------------------------------

class TestClose(unittest.IsolatedAsyncioTestCase):

    async def test_close_cancels_pending_futures(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        t._pending[1] = fut
        t._writer = unittest.mock.AsyncMock()
        t._writer.close = unittest.mock.AsyncMock()
        t._writer.wait_closed = unittest.mock.AsyncMock()
        await t.close()
        self.assertTrue(fut.done())
        self.assertIsInstance(fut.exception(), ct.CastTransportError)

    async def test_close_with_no_writer(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        await t.close()  # should not raise


# ---------------------------------------------------------------------------
# transport_id tracking via _dispatch
# ---------------------------------------------------------------------------

class TestTransportIdTracking(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        t._pending = {}
        return t

    async def test_receiver_status_sets_transport_id(self):
        t = self._make_transport()
        payload = {
            "type": "RECEIVER_STATUS",
            "requestId": 0,
            "status": {
                "applications": [
                    {
                        "appId": "CC1AD845",
                        "transportId": "web-5",
                        "sessionId": "abc-123",
                    }
                ],
                "volume": {"level": 1.0, "muted": False},
            },
        }
        self.assertIsNone(t.transport_id)
        await t._dispatch(ct.NS_RECEIVER, "*", payload)
        self.assertEqual(t.transport_id, "web-5")

    async def test_receiver_status_other_app_ignored(self):
        t = self._make_transport()
        payload = {
            "type": "RECEIVER_STATUS",
            "requestId": 0,
            "status": {
                "applications": [
                    {
                        "appId": "OTHER_APP",
                        "transportId": "web-99",
                    }
                ],
            },
        }
        await t._dispatch(ct.NS_RECEIVER, "*", payload)
        self.assertIsNone(t.transport_id)
