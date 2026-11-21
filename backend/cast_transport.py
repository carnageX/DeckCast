"""
Minimal, self-contained implementation of the CASTv2 transport protocol.

Wire format (from the official Cast protocol documentation):

  Every message on the wire is a "packet":
      [4 bytes]  payload length, big-endian unsigned 32-bit integer
      [N bytes]  protobuf-serialized CastMessage

  CastMessage fields (cast_channel.proto):
      1: protocol_version   (int32, always 0 = CASTV2_1_0)
      2: source_id          (string, e.g. "sender-0")
      3: destination_id     (string, e.g. "receiver-0" or a transportId)
      4: namespace          (string, e.g. "urn:x-cast:com.google.cast.receiver")
      5: payload_type       (int32, 0 = STRING, 1 = BINARY)
      6: payload_utf8       (string, JSON body when payload_type == 0)
      7: payload_binary     (bytes,  used when payload_type == 1)

  We implement the protobuf encoding/decoding by hand so the plugin has zero
  third-party dependencies.  The message set we need is small and well-defined.

Connection sequence (verified against the Cast protocol docs and pychromecast):
  1. TLS connect to port 8009 (TLS is REQUIRED; the Chromecast sends a
     TLS ClientHello response — plain TCP causes garbage on read).
  2. Send DeviceAuth challenge (empty binary) on namespace
     "urn:x-cast:com.google.cast.tp.deviceauth" with destination_id "receiver-0".
  3. Send CONNECT  on namespace "urn:x-cast:com.google.cast.tp.connection"
     with destination_id "receiver-0".
  4. Receive RECV_OK or RECEIVER_STATUS.
  5. Send LAUNCH on namespace "urn:x-cast:com.google.cast.receiver"
     with destination_id "receiver-0".
  6. Receive RECEIVER_STATUS containing the app's transportId.
  7. Send CONNECT to the app's transportId (destination_id = transportId).
  8. Send LOAD on namespace "urn:x-cast:com.google.cast.media"
     with destination_id = transportId.
  9. The receiver starts playing the stream.

  Heartbeat: PING on "urn:x-cast:com.google.cast.tp.heartbeat" every ~5 s.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import struct
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# ------------------------------------------------------------------ #
#  namespace constants
# ------------------------------------------------------------------ #

NS_CONNECTION  = "urn:x-cast:com.google.cast.tp.connection"
NS_RECEIVER    = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA       = "urn:x-cast:com.google.cast.media"
NS_SYSTEM      = "urn:x-cast:com.google.cast.system"
NS_HEARTBEAT   = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_DEVICEAUTH  = "urn:x-cast:com.google.cast.tp.deviceauth"

# The Default Media Receiver appId — this is what we use to open a session
# that can play an arbitrary HTTP stream URL.
MEDIA_RECEIVER_APP_ID = "CC1AD845"


class CastTransportError(Exception):
    pass


# ------------------------------------------------------------------ #
#  protobuf helpers (hand-rolled, zero dependencies)
# ------------------------------------------------------------------ #

def _encode_varint(value: int) -> bytes:
    """Encode an unsigned integer as a protobuf varint."""
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _decode_varint(data: bytes, offset: int) -> Tuple[int, int]:
    """Decode a protobuf varint from data at offset.  Returns (value, new_offset)."""
    result = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("truncated varint")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            break
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")
    return result, offset


def _encode_field(field_no: int, wire_type: int, payload: bytes) -> bytes:
    """Encode one protobuf field (tag + payload)."""
    tag = (field_no << 3) | wire_type
    return _encode_varint(tag) + payload


def _encode_string_field(field_no: int, value: str) -> bytes:
    """Encode a length-delimited string field (wire type 2)."""
    raw = value.encode("utf-8")
    return _encode_field(field_no, 2, _encode_varint(len(raw)) + raw)


def _encode_varint_field(field_no: int, value: int) -> bytes:
    """Encode a varint field (wire type 0)."""
    return _encode_field(field_no, 0, _encode_varint(value))


def _encode_bytes_field(field_no: int, data: bytes) -> bytes:
    """Encode a length-delimited bytes field (wire type 2)."""
    return _encode_field(field_no, 2, _encode_varint(len(data)) + data)


def encode_cast_message(
    source_id: str,
    destination_id: str,
    namespace: str,
    payload: dict,
    payload_binary: Optional[bytes] = None,
) -> bytes:
    """
    Encode a CastMessage protobuf and wrap it in the 4-byte length prefix.

    If `payload` is not None, it is JSON-serialized into payload_utf8
    (payload_type = 0).  If `payload_binary` is not None, it is put into
    payload_binary (payload_type = 1).
    """
    msg = bytearray()
    # field 1: protocol_version = 0 (CASTV2_1_0)
    msg += _encode_varint_field(1, 0)
    # field 2: source_id
    msg += _encode_string_field(2, source_id)
    # field 3: destination_id
    msg += _encode_string_field(3, destination_id)
    # field 4: namespace
    msg += _encode_string_field(4, namespace)

    if payload is not None:
        # field 5: payload_type = 0 (STRING)
        msg += _encode_varint_field(5, 0)
        # field 6: payload_utf8
        msg += _encode_string_field(6, json.dumps(payload))
    elif payload_binary is not None:
        # field 5: payload_type = 1 (BINARY)
        msg += _encode_varint_field(5, 1)
        # field 7: payload_binary
        msg += _encode_bytes_field(7, payload_binary)
    else:
        # empty message (e.g. deviceauth challenge): payload_type = 1, no binary
        msg += _encode_varint_field(5, 1)

    body = bytes(msg)
    return struct.pack("!I", len(body)) + body


def decode_cast_message(data: bytes) -> dict:
    """
    Decode a CastMessage protobuf (without the 4-byte length prefix).
    Returns a dict with keys: source_id, destination_id, namespace,
    payload_type, payload (dict or None).
    """
    result: Dict[str, Any] = {
        "source_id": "",
        "destination_id": "",
        "namespace": "",
        "payload_type": 0,
        "payload": None,
        "payload_binary": None,
    }
    offset = 0
    while offset < len(data):
        tag, offset = _decode_varint(data, offset)
        field_no = tag >> 3
        wire_type = tag & 0x07

        if wire_type == 0:  # varint
            value, offset = _decode_varint(data, offset)
            if field_no == 1:
                pass  # protocol_version, ignore
            elif field_no == 5:
                result["payload_type"] = value
            # other varint fields: ignore

        elif wire_type == 2:  # length-delimited
            length, offset = _decode_varint(data, offset)
            if offset + length > len(data):
                raise ValueError("truncated string/bytes field")
            raw = data[offset:offset + length]
            offset += length
            if field_no == 2:
                result["source_id"] = raw.decode("utf-8", "replace")
            elif field_no == 3:
                result["destination_id"] = raw.decode("utf-8", "replace")
            elif field_no == 4:
                result["namespace"] = raw.decode("utf-8", "replace")
            elif field_no == 6:
                try:
                    result["payload"] = json.loads(raw.decode("utf-8"))
                except Exception:
                    result["payload"] = raw.decode("utf-8", "replace")
            elif field_no == 7:
                result["payload_binary"] = raw
            # other fields: ignore

        else:
            raise ValueError(f"unsupported wire type {wire_type} for field {field_no}")

    return result


# ------------------------------------------------------------------ #
#  transport
# ------------------------------------------------------------------ #

class CastTransport:
    """
    A thin wrapper around one TCP connection to one Chromecast device (port 8009).
    All methods are `async`.

    The transport handles:
      * the 4-byte-length-prefixed protobuf CastMessage framing
      * the CONNECT handshake
      * sending/receiving JSON payloads on arbitrary namespaces
      * matching request/reply by requestId
    """

    SOURCE_ID = "sender-0"

    def __init__(self, host: str, port: int = 8009, timeout: float = 15.0):
        self.host = host
        self.port = port
        self.timeout = timeout

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._send_lock: Optional[asyncio.Lock] = None
        self._read_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None

        # pending request_id -> Future
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_request_id = 1

        # listeners: namespace -> [callback]
        self._listeners: Dict[str, List[Callable[[dict], Any]]] = {}

        # transportId of the launched app (set after LAUNCH)
        self.transport_id: Optional[str] = None

        # heartbeat: the Chromecast requires a PING every ~5 s
        self._last_ping: float = 0.0
        self._ping_interval: float = 4.0  # send slightly before the 5 s deadline

    # ------------------------------------------------------------------ #
    #  connection management
    # ------------------------------------------------------------------ #

    async def connect(self):
        """Open TLS connection, perform CONNECT handshake, start heartbeat."""
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(
                self.host, self.port, ssl=ctx,
                server_hostname=self.host,
            ),
            timeout=self.timeout,
        )
        self._read_task = asyncio.get_running_loop().create_task(
            self._read_loop(), name="cast-read-loop"
        )
        self._heartbeat_task = asyncio.get_running_loop().create_task(
            self._heartbeat_loop(), name="cast-heartbeat"
        )
        log.info("CASTv2 transport connected to %s:%s (TLS)", self.host, self.port)

        # 1. DeviceAuth challenge (required as first message; we send an
        #    empty payload — the response is optional and we don't verify).
        #    This must be a binary payload (payload_type=1) with empty data.
        await self._send_message_binary(NS_DEVICEAUTH, "receiver-0", b"")
        await asyncio.sleep(0.1)

        # 2. CONNECT on the connection namespace (establishes virtual connection).
        connect_payload = {
            "type": "CONNECT",
            "userAgent": "DeckCast/0.1 (Steam Deck)",
            "connType": 0,  # strong
        }
        await self._send_message(NS_CONNECTION, "receiver-0", connect_payload)
        log.info("CONNECT sent to receiver-0")

        # Wait briefly for the receiver to acknowledge.
        await asyncio.sleep(0.1)

    async def _heartbeat_loop(self):
        """Send PING to the receiver every ~4 seconds to keep the VC alive."""
        try:
            while True:
                await asyncio.sleep(self._ping_interval)
                if not self.is_alive():
                    break
                try:
                    await self._send_message(
                        NS_HEARTBEAT, "receiver-0", {"type": "PING"}
                    )
                except Exception:
                    break
        except (asyncio.CancelledError, Exception):
            pass

    async def close(self):
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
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
        log.info("CAST transport to %s:%s closed", self.host, self.port)

    def is_alive(self) -> bool:
        return (
            self._writer is not None
            and self._read_task is not None
            and not self._read_task.done()
        )

    # ------------------------------------------------------------------ #
    #  low-level send / read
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

    async def _send_message(
        self,
        namespace: str,
        destination_id: str,
        payload: dict,
    ):
        """Encode and send a single CastMessage (JSON payload)."""
        data = encode_cast_message(
            source_id=self.SOURCE_ID,
            destination_id=destination_id,
            namespace=namespace,
            payload=payload,
        )
        await self._send_raw(data)

    async def _send_message_binary(
        self,
        namespace: str,
        destination_id: str,
        payload_binary: bytes,
    ):
        """Encode and send a single CastMessage (binary payload)."""
        data = encode_cast_message(
            source_id=self.SOURCE_ID,
            destination_id=destination_id,
            namespace=namespace,
            payload=None,
            payload_binary=payload_binary,
        )
        await self._send_raw(data)

    async def _read_exactly(self, n: int) -> bytes:
        assert self._reader is not None
        return await self._reader.readexactly(n)

    async def _read_loop(self):
        """Continuously read length-prefixed CastMessages and dispatch them."""
        try:
            while True:
                # read 4-byte length prefix
                len_bytes = await self._read_exactly(4)
                length = struct.unpack("!I", len_bytes)[0]
                if length == 0:
                    continue
                if length > 64 * 1024 * 1024:  # sanity: 64 MiB max
                    log.error("Implausible message length %d; disconnecting", length)
                    break

                body = await self._read_exactly(length)
                try:
                    msg = decode_cast_message(body)
                except Exception as e:
                    log.warning("Failed to decode CastMessage: %s", e)
                    continue

                namespace = msg.get("namespace", "")
                payload = msg.get("payload")
                dest_id = msg.get("destination_id", "")

                if payload is not None:
                    payload_preview = repr(payload)[:200]
                else:
                    payload_preview = None
                log.debug(
                    "RCV ns=%s dest=%s payload=%s",
                    namespace, dest_id, payload_preview,
                )

                # dispatch (wrap so a bad message cannot kill the loop)
                try:
                    if payload is not None and isinstance(payload, dict):
                        await self._dispatch(namespace, dest_id, payload)
                    else:
                        # binary or non-dict payload: route to listeners anyway
                        for listener in self._listeners.get(namespace, []):
                            try:
                                result = listener({"payload_binary": msg.get("payload_binary")})
                                if asyncio.iscoroutine(result):
                                    await result
                            except Exception:
                                log.exception("CAST listener for %s raised", namespace)
                except Exception:
                    log.exception("CAST dispatch for ns=%s failed", namespace)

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

    async def _dispatch(self, namespace: str, dest_id: str, payload: dict):
        """Route an incoming message to the appropriate handler."""
        req_id = payload.get("requestId")

        # a reply to one of our own requests?
        if req_id is not None and req_id in self._pending:
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(payload)
            return

        # check for RECEIVER_STATUS with a new app (transportId)
        if payload.get("type") == "RECEIVER_STATUS" and "status" in payload:
            apps = payload["status"].get("applications", [])
            for app in apps:
                tid = app.get("transportId")
                if tid and app.get("appId") == MEDIA_RECEIVER_APP_ID:
                    self.transport_id = tid
                    log.info("App transportId: %s (appId=%s)", tid, app.get("appId"))

        # route to listeners
        for listener in self._listeners.get(namespace, []):
            try:
                result = listener(payload)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("CAST listener for %s raised", namespace)

    # ------------------------------------------------------------------ #
    #  public API
    # ------------------------------------------------------------------ #

    async def request(
        self,
        namespace: str,
        payload: dict,
        destination_id: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        """
        Send a request and wait for the reply (matched by requestId).
        `destination_id` defaults to "receiver-0"; use self.transport_id
        for app-level messages.
        """
        req_id = self._next_request_id
        self._next_request_id += 1
        msg_payload = {**payload, "requestId": req_id}
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        dest = destination_id or "receiver-0"
        await self._send_message(namespace, dest, msg_payload)

        try:
            return await asyncio.wait_for(fut, timeout=timeout or self.timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise CastTransportError(
                f"Timeout waiting for reply to {namespace}/{payload.get('type')}"
            )

    async def fire_and_forget(
        self,
        namespace: str,
        payload: dict,
        destination_id: Optional[str] = None,
        timeout: float = 5.0,
    ) -> dict:
        """Send a message we don't strictly need a reply to (best effort)."""
        try:
            return await self.request(
                namespace, payload, destination_id=destination_id, timeout=timeout
            )
        except CastTransportError:
            return {"type": "no-reply", "namespace": namespace}

    def on(self, namespace: str, listener: Callable[[dict], Any]):
        self._listeners.setdefault(namespace, []).append(listener)

    # ------------------------------------------------------------------ #
    #  high-level protocol helpers
    # ------------------------------------------------------------------ #

    async def launch_app(self, app_id: str = MEDIA_RECEIVER_APP_ID) -> str:
        """
        Launch an app and return its transportId.
        Sends LAUNCH to receiver-0, waits for RECEIVER_STATUS,
        then CONNECTs to the app's transportId.
        """
        reply = await self.request(
            NS_RECEIVER,
            {"type": "LAUNCH", "appId": app_id},
            destination_id="receiver-0",
            timeout=20.0,
        )
        # LAUNCH reply: {"status": 0} on success, or {"status": 4001, "appId": ...}
        # if the app is already running.  Both are fine.
        status = reply.get("status")
        if status is not None and status not in (0, 4001):
            log.warning("LAUNCH returned unexpected status: %s", reply)

        # Extract transportId from the reply if present
        apps = reply.get("status", {}).get("applications", [])
        for app in apps:
            if app.get("appId") == app_id and app.get("transportId"):
                self.transport_id = app["transportId"]
                break

        # If we didn't get it from the reply, give the read loop a moment
        # to process a broadcast RECEIVER_STATUS
        if not self.transport_id:
            for _ in range(10):
                await asyncio.sleep(0.5)
                if self.transport_id:
                    break
            if not self.transport_id:
                raise CastTransportError(
                    f"Could not obtain transportId for app {app_id}"
                )

        log.info("App launched: transportId=%s", self.transport_id)

        # CONNECT to the app
        await self._send_message(
            NS_CONNECTION,
            self.transport_id,
            {"type": "CONNECT", "userAgent": "DeckCast/0.1", "connType": 0},
        )
        await asyncio.sleep(0.1)
        log.info("CONNECTed to app transportId=%s", self.transport_id)
        return self.transport_id

    async def send_media_load(self, url: str, content_type: str = "video/mp4", title: str = "Steam Deck"):
        """Send a LOAD request to the media receiver to play a live stream."""
        if not self.transport_id:
            raise CastTransportError("No app session; call launch_app() first")

        load_payload = {
            "type": "LOAD",
            "media": {
                "contentId": url,
                "contentType": content_type,
                "streamType": "LIVE",
                "metadata": {
                    "metadataType": 0,
                    "title": title,
                },
            },
            "currentTime": 0,
            "autoplay": True,
            "activeTrackIds": [],
            "activeItemOnly": True,
        }
        # Use fire_and_forget since LOAD replies can be slow or absent
        await self.fire_and_forget(
            NS_MEDIA,
            load_payload,
            destination_id=self.transport_id,
            timeout=15.0,
        )
        log.info("LOAD sent: url=%s type=%s", url, content_type)

    async def send_media_play(self):
        if not self.transport_id:
            return
        await self.fire_and_forget(
            NS_MEDIA,
            {"type": "PLAY"},
            destination_id=self.transport_id,
            timeout=5.0,
        )

    async def send_media_pause(self):
        if not self.transport_id:
            return
        await self.fire_and_forget(
            NS_MEDIA,
            {"type": "PAUSE"},
            destination_id=self.transport_id,
            timeout=5.0,
        )

    async def send_media_stop(self):
        if not self.transport_id:
            return
        await self.fire_and_forget(
            NS_MEDIA,
            {"type": "STOP"},
            destination_id=self.transport_id,
            timeout=5.0,
        )

    async def send_system_stop(self):
        """Ask the receiver to stop all apps."""
        return await self.fire_and_forget(
            NS_RECEIVER,
            {"type": "STOP"},
            destination_id="receiver-0",
            timeout=5.0,
        )
