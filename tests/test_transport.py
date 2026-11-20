"""Unit tests for backend.cast_transport.

Covers:
  * _encode_message framing (5-byte header + JSON body)
  * PING constant (18 bytes, correct values)
  * request() / fire_and_forget() with a mocked writer
  * on() listener registration
  * _dispatch with replies and push messages
  * close() cancelling pending futures
  * maybe_heartbeat()
"""

import asyncio
import contextlib
import json
import sys
import unittest
import unittest.mock

sys.path.insert(0, ".")

import backend.cast_transport as ct


# ---------------------------------------------------------------------------
# _encode_message
# ---------------------------------------------------------------------------

class TestEncoding(unittest.TestCase):

    def test_encode_message_header(self):
        payload = {"a": 1}
        msg = ct.CastTransport._encode_message(payload)
        body = json.dumps(payload).encode("utf-8")
        expected_len = len(body)
        self.assertEqual(msg[0], 0x01)
        self.assertEqual(msg[1], 0x00)
        self.assertEqual(msg[2], (expected_len >> 16) & 0xFF)
        self.assertEqual(msg[3], (expected_len >> 8) & 0xFF)
        self.assertEqual(msg[4], expected_len & 0xFF)
        self.assertEqual(msg[5:], body)

    def test_encode_message_known_body(self):
        payload = {"namespace": "ns", "type": "t", "requestId": 1}
        msg = ct.CastTransport._encode_message(payload)
        body = msg[5:]
        decoded = json.loads(body.decode("utf-8"))
        self.assertEqual(decoded["namespace"], "ns")
        self.assertEqual(decoded["type"], "t")
        self.assertEqual(decoded["requestId"], 1)

    def test_encode_empty_dict(self):
        msg = ct.CastTransport._encode_message({})
        body = msg[5:]
        self.assertEqual(json.loads(body), {})

    def test_ping_length(self):
        self.assertEqual(len(ct.PING), 18)

    def test_ping_first_byte(self):
        self.assertEqual(ct.PING[0], 0x00)

    def test_ping_last_byte(self):
        self.assertEqual(ct.PING[17], 0x00)

    def test_ns_constants(self):
        self.assertEqual(ct.NS_SYSTEM, "urn:x-cast:com.google.cast.system")
        self.assertEqual(ct.NS_MEDIA, "urn:x-cast:com.google.cast.media")


# ---------------------------------------------------------------------------
# request() and fire_and_forget()
# ---------------------------------------------------------------------------

class TestRequest(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        """Create a CastTransport with a mocked writer so we can inspect
        what it would send, without a real connection."""
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        mock_writer = unittest.mock.AsyncMock()
        t._writer = mock_writer
        return t, mock_writer

    async def test_request_success_with_injected_reply(self):
        """request() sends a message and waits for a reply matched by requestId.
        We call _dispatch directly to simulate the reply."""
        t, writer = self._make_transport()
        t._pending = {}
        t._next_request_id = 1

        # Call request() but don't await it yet - start it as a task
        task = asyncio.ensure_future(
            t.request(ct.NS_MEDIA, {"type": "load"}, timeout=5.0)
        )
        # Let the task run until it awaits the future
        await asyncio.sleep(0.01)
        # Find the pending future and resolve it
        self.assertEqual(len(t._pending), 1)
        req_id = next(iter(t._pending))
        reply = {"requestId": req_id, "namespace": ct.NS_MEDIA, "status": 0}
        await t._dispatch(reply)
        result = await task
        self.assertEqual(result["status"], 0)

    async def test_request_timeout_raises(self):
        t, _ = self._make_transport()
        with self.assertRaises(ct.CastTransportError):
            await t.request(ct.NS_MEDIA, {"type": "load"}, timeout=0.1)

    async def test_fire_and_forget_success(self):
        t, writer = self._make_transport()
        task = asyncio.ensure_future(
            t.fire_and_forget(ct.NS_MEDIA, {"type": "play"}, timeout=5.0)
        )
        await asyncio.sleep(0.01)
        self.assertEqual(len(t._pending), 1)
        req_id = next(iter(t._pending))
        reply = {"requestId": req_id, "status": 0}
        await t._dispatch(reply)
        result = await task
        self.assertEqual(result["status"], 0)

    async def test_fire_and_forget_returns_no_reply_on_timeout(self):
        t, _ = self._make_transport()
        result = await t.fire_and_forget(ct.NS_MEDIA, {"type": "play"}, timeout=0.1)
        self.assertEqual(result.get("type"), "no-reply")
        self.assertEqual(result.get("namespace"), ct.NS_MEDIA)

    async def test_send_system_stop(self):
        t, writer = self._make_transport()
        task = asyncio.ensure_future(t.send_system_stop())
        await asyncio.sleep(0.01)
        self.assertEqual(len(t._pending), 1)
        req_id = next(iter(t._pending))
        reply = {"requestId": req_id, "status": 0}
        await t._dispatch(reply)
        result = await task
        self.assertEqual(result["status"], 0)


# ---------------------------------------------------------------------------
# on() listener registration
# ---------------------------------------------------------------------------

class TestOnListener(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        return t

    async def test_on_registers_listener(self):
        t = self._make_transport()
        called = []
        t.on("ns1", lambda m: called.append(m))
        await t._dispatch({"namespace": "ns1", "type": "x"})
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["type"], "x")

    async def test_on_multiple_listeners(self):
        t = self._make_transport()
        a, b = [], []
        t.on("ns", lambda m: a.append(m))
        t.on("ns", lambda m: b.append(m))
        await t._dispatch({"namespace": "ns", "type": "x"})
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 1)

    async def test_on_different_namespaces(self):
        t = self._make_transport()
        a, b = [], []
        t.on("ns1", lambda m: a.append(m))
        t.on("ns2", lambda m: b.append(m))
        await t._dispatch({"namespace": "ns1", "type": "x"})
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 0)


# ---------------------------------------------------------------------------
# _dispatch
# ---------------------------------------------------------------------------

class TestDispatch(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        return t

    async def test_dispatch_resolves_pending_future(self):
        t = self._make_transport()
        fut = asyncio.get_running_loop().create_future()
        t._pending[42] = fut
        await t._dispatch({"requestId": 42, "namespace": "ns", "status": 0})
        self.assertTrue(fut.done())
        self.assertEqual(fut.result()["status"], 0)
        self.assertNotIn(42, t._pending)

    async def test_push_listener_called(self):
        t = self._make_transport()
        seen = []
        t.on("ns1", lambda m: seen.append(m))
        msg = {"namespace": "ns1", "type": "push"}
        await t._dispatch(msg)
        self.assertEqual(seen, [msg])

    async def test_push_listener_exception_does_not_crash(self):
        t = self._make_transport()
        def bad(m):
            raise RuntimeError("boom")
        t.on("ns1", bad)
        # Should not raise
        await t._dispatch({"namespace": "ns1", "type": "x"})

    async def test_async_listener_called(self):
        t = self._make_transport()
        seen = []
        async def al(m):
            seen.append(m)
        t.on("ns1", al)
        await t._dispatch({"namespace": "ns1", "type": "x"})
        self.assertEqual(len(seen), 1)

    async def test_push_listener_not_called_for_other_ns(self):
        t = self._make_transport()
        seen = []
        t.on("ns1", lambda m: seen.append(m))
        await t._dispatch({"namespace": "ns2", "type": "x"})
        self.assertEqual(seen, [])

    async def test_dispatch_already_done_future_untouched(self):
        t = self._make_transport()
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({"pre": True})
        t._pending[7] = fut
        await t._dispatch({"requestId": 7, "namespace": "ns"})
        self.assertEqual(fut.result()["pre"], True)


# ---------------------------------------------------------------------------
# close() / is_alive()
# ---------------------------------------------------------------------------

class TestLifecycle(unittest.IsolatedAsyncioTestCase):

    def _make_transport(self):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()
        return t

    async def test_is_alive_false_when_not_connected(self):
        t = self._make_transport()
        self.assertFalse(t.is_alive())

    async def test_close_when_not_connected(self):
        t = self._make_transport()
        t._writer = None
        t._read_task = None
        await t.close()  # Should not raise

    async def test_close_cancels_pending(self):
        t = self._make_transport()
        fut = asyncio.get_running_loop().create_future()
        t._pending[99] = fut
        t._read_task = None
        await t.close()
        self.assertTrue(fut.done())
        with self.assertRaises(ct.CastTransportError):
            fut.result()

    async def test_maybe_heartbeat_sends_ping(self):
        t = self._make_transport()
        t._writer = unittest.mock.AsyncMock()
        await t.maybe_heartbeat(interval=0.0, _last=0.0)
        t._writer.write.assert_called()
        data = t._writer.write.call_args[0][0]
        self.assertEqual(len(data), 18)

    async def test_maybe_heartbeat_respects_interval(self):
        t = self._make_transport()
        t._writer = unittest.mock.AsyncMock()
        import time
        now = time.monotonic()
        t.maybe_heartbeat(interval=100.0, _last=now)
        t._writer.write.assert_not_called()


# ---------------------------------------------------------------------------
# _read_loop dispatch (integration with encoding)
# ---------------------------------------------------------------------------

class TestReadLoop(unittest.IsolatedAsyncioTestCase):
    """Verify the encoding→dispatch path works end-to-end."""

    def _make_transport_with_reader(self, messages: list):
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()

        mock_reader = unittest.mock.AsyncMock()
        # Queue up the raw bytes to be read
        chunks = []
        for m in messages:
            if isinstance(m, bytes) and len(m) == 18 and m[0] == 0x00:
                chunks.append(m[:1])
                chunks.append(m[1:])
            else:
                chunks.append(m)
        mock_reader.readexactly = unittest.mock.AsyncMock(
            side_effect=lambda n: chunks.pop(0) if chunks else asyncio.get_running_loop().create_future()
        )
        t._reader = mock_reader
        return t

    async def test_ping_ack(self):
        """Receiving a ping should cause the transport to send a ping back."""
        ping = ct.PING
        t = self._make_transport_with_reader([ping])

        # Run the read loop briefly
        task = asyncio.ensure_future(t._read_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        # The transport should have sent a ping back
        t._writer.write.assert_called()
        sent = t._writer.write.call_args[0][0]
        self.assertEqual(len(sent), 18)

    async def test_application_message_dispatched(self):
        """A 0x01 message should be decoded and dispatched to listeners."""
        body = json.dumps({"namespace": "ns1", "type": "hello"}).encode()
        header = bytes([0x01, 0x00, (len(body) >> 16) & 0xFF, (len(body) >> 8) & 0xFF, len(body) & 0xFF])
        raw = header + body

        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()

        mock_reader = unittest.mock.AsyncMock()
        pos = 0
        async def readexactly(n):
            nonlocal pos
            chunk = raw[pos:pos + n]
            pos += n
            if len(chunk) < n:
                raise asyncio.IncompleteReadError(chunk, n)
            return chunk
        mock_reader.readexactly = readexactly
        t._reader = mock_reader

        seen = []
        t.on("ns1", lambda m: seen.append(m))

        task = asyncio.ensure_future(t._read_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["type"], "hello")

    async def test_unknown_message_type_stops_loop(self):
        """A truly unknown first byte (e.g. 0x03) should stop the loop cleanly."""
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()

        async def readexactly(n):
            if n == 1:
                return b"\x03"
            raise asyncio.IncompleteReadError(b"", n)
        mock_reader = unittest.mock.AsyncMock()
        mock_reader.readexactly = readexactly
        t._reader = mock_reader

        task = asyncio.ensure_future(t._read_loop())
        await asyncio.sleep(0.05)
        self.assertTrue(task.done())  # loop exited on its own

    async def test_raw_message_type_02_skips_payload(self):
        """A 0x02 raw message should be read (4-byte length + payload) without error,
        and the loop should continue to the next message."""
        t = ct.CastTransport("127.0.0.1", 8009, timeout=1.0)
        t._writer = unittest.mock.AsyncMock()

        # Build a 0x02 raw message: type(1) + length(4) + payload
        raw_payload = b"\xde\xad\xbe\xef" * 4
        raw_msg = b"\x02" + (len(raw_payload)).to_bytes(4, "big") + raw_payload

        # Followed by a normal application message so we can confirm the loop continued
        body = json.dumps({"namespace": "ns1", "type": "after_raw"}).encode()
        app_msg = bytes([0x01, 0x00,
                         (len(body) >> 16) & 0xFF,
                         (len(body) >> 8) & 0xFF,
                         len(body) & 0xFF]) + body

        stream = raw_msg + app_msg
        pos = 0
        async def readexactly(n):
            nonlocal pos
            if pos + n > len(stream):
                raise asyncio.IncompleteReadError(b"", n)
            chunk = stream[pos:pos + n]
            pos += n
            return chunk
        mock_reader = unittest.mock.AsyncMock()
        mock_reader.readexactly = readexactly
        t._reader = mock_reader

        seen = []
        t.on("ns1", lambda m: seen.append(m))

        task = asyncio.ensure_future(t._read_loop())
        await asyncio.sleep(0.05)
        self.assertTrue(task.done())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["type"], "after_raw")


if __name__ == "__main__":
    unittest.main()
