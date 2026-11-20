"""
Minimal, self-contained implementation of the CASTv2 transport protocol.

Reference: https://chromecast.github.io/  ->  "Transport protocol"

Why not just use pychromecast?
    It works fine, but pulling in a third-party library means the plugin has to
    vendor ~100 files of pure Python into `py_modules` at build time, and
    pychromecast has had subtle incompatibilities across the Python versions
    Decky ships.  The surface of the protocol we actually need for screen
    casting is tiny (JSON over a length-prefixed framing scheme, plus an
    18-byte heartbeat), so we implement it directly - zero dependencies.

Wire format (verbatim from the spec):

  Heartbeat ("ping", 18 bytes, both directions):
      00 12 00 00 00 01 00 08 00 00 00 10 00 00 00 00 00 00
  The sender of a ping must answer with an identical 18-byte "ack".

  Application message (JSON, UTF-8), sent in either direction:
      [byte 0]  0x01  (message type = application message)
      [byte 1]  0x00  (channel)
      [byte 2]  (length >> 16) & 0xFF   -- top byte of the 24-bit length
      [byte 3]  (length >> 8) & 0xFF
      [byte 4]  length & 0xFF
      [byte 5..] the JSON body

  (The 5-byte header above is what pychromecast itself emits; "length" is the
  number of bytes of the JSON body that follow.)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

# The 18-byte heartbeat, verbatim from the spec.
PING = bytes.fromhex("001200000001000800000010000000000000")

NS_SYSTEM = "urn:x-cast:com.google.cast.system"
NS_MEDIA = "urn:x-cast:com.google.cast.media"


class CastTransportError(Exception):
    pass


class CastTransport:
    """
    A thin wrapper around one TCP connection to one Chromecast device (port 8009).
    All methods are `async`.
    """

    def __init__(self, host: str, port: int = 8009, timeout: float = 10.0):
        self.host = host
        self.port = port
        self.timeout = timeout

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._send_lock: Optional[asyncio.Lock] = None
        self._read_task: Optional[asyncio.Task] = None

        # pending request_id -> Future, so callers can await a specific reply
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_request_id = 1

        # listeners for push messages (no matching pending request)
        self._listeners: Dict[str, List[Callable[[dict], Any]]] = {}

    # ------------------------------------------------------------------ #
    #  connection management
    # ------------------------------------------------------------------ #

    async def connect(self):
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.timeout
        )
        self._read_task = asyncio.get_running_loop().create_task(
            self._read_loop(), name="cast-read-loop"
        )
        log.info("CASTv2 transport connected to %s:%s", self.host, self.port)

    async def close(self):
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._read_task
            self._read_task = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CastTransportError("connection closed"))
        self._pending.clear()
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
                await self._writer.wait_closed()
            self._writer = None
            self._reader = None

    def is_alive(self) -> bool:
        return (
            self._writer is not None
            and self._read_task is not None
            and not self._read_task.done()
        )

    # ------------------------------------------------------------------ #
    #  low-level framing
    # ------------------------------------------------------------------ #

    def _ensure_lock(self) -> asyncio.Lock:
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        return self._send_lock

    async def _send_raw(self, data: bytes):
        async with self._ensure_lock():
            assert self._writer is not None
            self._writer.write(data)
            await self._writer.drain()

    @staticmethod
    def _encode_message(payload: dict) -> bytes:
        body = json.dumps(payload).encode("utf-8")
        length = len(body)
        header = bytes(
            [0x01, 0x00, (length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF]
        )
        return header + body

    async def _send_json(self, payload: dict):
        await self._send_raw(self._encode_message(payload))

    async def _send_ping(self):
        await self._send_raw(PING)

    # ------------------------------------------------------------------ #
    #  read loop / dispatch
    # ------------------------------------------------------------------ #

    async def _read_exactly(self, n: int) -> bytes:
        assert self._reader is not None
        return await self._reader.readexactly(n)

    async def _read_loop(self):
        try:
            while True:
                first = (await self._read_exactly(1))[0]

                if first == 0x00:
                    # 18-byte heartbeat: answer it with an identical ping.
                    rest = await self._read_exactly(17)
                    await self._send_ping()
                    continue

                if first == 0x01:
                    # byte 1 = channel (unused), bytes 2-4 = 24-bit payload length
                    await self._read_exactly(1)  # channel
                    length_bytes = await self._read_exactly(3)
                    length = (
                        (length_bytes[0] << 16)
                        | (length_bytes[1] << 8)
                        | length_bytes[2]
                    )
                    body = await self._read_exactly(length)
                    try:
                        message = json.loads(body.decode("utf-8"))
                    except Exception:
                        log.warning("Unparseable CAST message: %s", body[:200])
                        continue
                    await self._dispatch(message)

                elif first == 0x02:
                    # Raw (binary) message — opaque to us.
                    # Header is 4 bytes after the type byte: 4-byte length.
                    # Skip the payload to keep the stream framed correctly.
                    length_bytes = await self._read_exactly(4)
                    length = (
                        (length_bytes[0] << 24)
                        | (length_bytes[1] << 16)
                        | (length_bytes[2] << 8)
                        | length_bytes[3]
                    )
                    if length > 0:
                        await self._read_exactly(length)

                else:
                    log.warning(
                        "Unknown CAST message type 0x%02x; "
                        "connection framing may be corrupted", first
                    )
                    return  # stop the read loop rather than desync
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("CAST read loop crashed")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CastTransportError("connection lost"))
            self._pending.clear()
            log.info("CAST transport to %s:%s disconnected", self.host, self.port)

    async def _dispatch(self, message: dict):
        req_id = message.get("requestId")

        # a reply to one of our own requests?
        if req_id is not None and req_id in self._pending:
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(message)
            return

        # otherwise it's a push message (e.g. "stop", "custom", ...)
        ns = message.get("namespace")
        for listener in self._listeners.get(ns, []):
            try:
                result = listener(message)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("CAST listener for %s raised", ns)

    # ------------------------------------------------------------------ #
    #  public API
    # ------------------------------------------------------------------ #

    async def request(self, ns: str, payload: dict, timeout: Optional[float] = None) -> dict:
        """
        Send a request and wait for the receiver's reply to it (matched by
        requestId).  Raises CastTransportError on timeout.
        """
        req_id = self._next_request_id
        self._next_request_id += 1
        message = {
            "namespace": ns,
            "type": payload.get("type"),
            **{k: v for k, v in payload.items() if k not in ("namespace", "type")},
            "requestId": req_id,
        }
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self._send_json(message)
        try:
            return await asyncio.wait_for(fut, timeout=timeout or self.timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise CastTransportError(f"Timeout waiting for reply to {ns}/{payload.get('type')}")

    async def fire_and_forget(self, ns: str, payload: dict, timeout: float = 3.0) -> dict:
        """Send a message we do not care about the reply to (best effort)."""
        try:
            return await self.request(ns, payload, timeout=timeout)
        except CastTransportError:
            return {"type": "no-reply", "namespace": ns}

    def on(self, ns: str, listener: Callable[[dict], Any]):
        self._listeners.setdefault(ns, []).append(listener)

    async def send_system_stop(self):
        """Ask the receiver to close all open sessions (the "power" gesture)."""
        return await self.fire_and_forget(NS_SYSTEM, {"type": "stop"})

    async def maybe_heartbeat(self, interval: float = 8.0, _last: float = 0.0):
        """Call periodically to keep the connection alive (ping/ack dance)."""
        now = time.monotonic()
        if now - _last >= interval:
            await self._send_ping()
            return now
        return _last
