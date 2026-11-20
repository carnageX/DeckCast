"""
mDNS discovery of Chromecast receivers.

Why implement it ourselves instead of using `zeroconf`?
    Because we can.  The mDNS record types we care about (PTR, SRV, TXT, A)
    are simple, and a self-contained implementation is ~200 lines of code and
    zero dependencies.  It is also trivially auditable.

What we do:
  1. Join the mDNS multicast group 224.0.0.251:5353 on the default interface.
  2. When we see a PTR record for `cast-device._googlecast._tcp.local`, we
     query for its SRV, TXT and A records.
  3. When we see an SRV for a cast-device target name, we record the port and
     query for the target's A record.
  4. When we see a TXT record for the cast-device target name, we record
     `fn` (friendly name) and `md` (model).
  5. When we see an A record matching the target name, we combine everything
     into a `CastDevice` and publish it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

log = logging.getLogger(__name__)

MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353

TYPE_A = 1
TYPE_PTR = 12
TYPE_TXT = 16
TYPE_SRV = 33


def _encode_name(name: str) -> bytes:
    parts = [p for p in name.split(".") if p]
    out = b""
    for p in parts:
        out += bytes([len(p)]) + p.encode("utf-8")
    return out + b"\x00"


def _decode_name(data: bytes, offset: int):
    """Returns (name, new_offset).  Handles compressed pointers."""
    labels: list = []
    jumps = 0
    original = offset
    while True:
        if offset >= len(data):
            break
        length = data[offset]
        if length == 0:
            offset += 1
            break
        if (length & 0xC0) == 0xC0:
            if jumps > 10:
                raise ValueError("too many name pointers")
            if offset == original:
                jumps += 1
            ptr = struct.unpack_from("!H", data, offset)[0] & 0x3FFF
            sub, _ = _decode_name(data, ptr)
            labels.append(sub)
            offset += 2  # consume the pointer itself; name continues from it
            break
        labels.append(data[offset + 1:offset + 1 + length].decode("utf-8", "replace"))
        offset += 1 + length
    return ".".join(l for l in labels if l), offset


@dataclass
class CastDevice:
    name: str                      # mDNS service instance name
    full_name: str                 # full target name (lowercased)
    host: str
    port: int = 8009
    model: str = ""
    friendly_name: str = ""
    seen_at: float = field(default_factory=time.monotonic)

    def __str__(self) -> str:
        return f"{self.friendly_name or self.name} ({self.host}:{self.port})"


class CastBrowser:
    """
    A long-running task that listens for Chromecast receivers and maintains a
    `devices` dict keyed by the (lowercased) target service name.
    """

    def __init__(self):
        self._sock: Optional[socket.socket] = None
        # devices keyed by PTR instance (e.g. "livingroom.local")
        self._devices: Dict[str, CastDevice] = {}
        # transient state we accumulate between SRV / TXT / A answers, keyed
        # by whichever name carries the record (instance OR the service name)
        self._srv_ports: Dict[str, int] = {}
        self._txt: Dict[str, Dict[str, str]] = {}
        self._addrs: Dict[str, str] = {}
        # instance -> host, filled in by PTR answers so we can resolve the
        # A record that arrives under the *service* name
        self._ptr_map: Dict[str, str] = {}
        self._running = False
        self._read_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ------------------------------------------------------------------ #
    #  lifecycle
    # ------------------------------------------------------------------ #

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._running = True

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with contextlib.suppress(OSError):
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        self._sock.bind(("", MDNS_PORT))
        mreq = struct.pack(
            "4s4s", socket.inet_aton(MDNS_ADDR), socket.inet_aton("0.0.0.0")
        )
        self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        self._sock.setblocking(False)

        # prime the pump with a couple of queries
        self._send_query(b"cast-device._googlecast._tcp.local.", TYPE_PTR)
        self._send_query(b"_googlecast._tcp.local.", TYPE_PTR)

        self._read_task = self._loop.create_task(self._read_loop(), name="mdns-read")
        log.info("mDNS browser listening on port %s", MDNS_PORT)

    async def stop(self):
        self._running = False
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._read_task
            self._read_task = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        self._devices.clear()
        log.info("mDNS browser stopped")

    # ------------------------------------------------------------------ #
    #  mDNS wire format
    # ------------------------------------------------------------------ #

    async def _read_loop(self):
        assert self._sock is not None and self._loop is not None
        while self._running:
            try:
                data, _addr = await self._loop.sock_recvfrom(self._sock, 65535)
            except (OSError, asyncio.CancelledError):
                break
            except Exception:
                log.exception("mDNS recvfrom failed")
                continue
            self._handle_packet(data)

    def _handle_packet(self, data: bytes):
        try:
            if len(data) < 12:
                return
            _id, flags, qd, an, ns, ar = struct.unpack_from("!6H", data)
            offset = 12
            for _ in range(qd):
                _name, offset = _decode_name(data, offset)
                offset += 4
            for _ in range(an):
                try:
                    self._handle_record(data, offset)
                except Exception as e:
                    log.debug("bad mDNS answer: %s", e)
                offset = _skip_record(data, offset)
        except Exception:
            log.exception("mDNS packet parse failed")

    # Names we treat as "this is a Chromecast instance" — the instance name
    # we accumulate SRV/TXT/A under, and publish one device per instance.
    _INSTANCE_HINTS = (".local", "_googlecast")

    def _is_instance_name(self, name: str) -> bool:
        """True if `name` (already lowercased, dotted) looks like a service
        instance rather than the bare service type — e.g. `myroom.local`,
        `cast-device._googlecast._tcp.local`, `581333ef-…._googlecast…`.

        The bare type `_googlecast._tcp.local` / `cast-device._googlecast…`
        with nothing before it is *not* an instance, but anything with a
        non-empty first label is.
        """
        n = name.lower()
        if n in ("_googlecast._tcp.local",):
            return False
        # must end with one of our known service families
        if not (n.endswith("_googlecast._tcp.local") or n.endswith(".local")):
            return False
        first = n.split(".", 1)[0]
        return bool(first) and first not in ("cast-device", "media-receiver")

    def _handle_record(self, data: bytes, offset: int):
        name, offset = _decode_name(data, offset)
        if offset + 10 > len(data):
            return
        rtype, _rclass, _ttl, rdlength = struct.unpack_from("!HHIH", data, offset)
        offset += 10
        rd = data[offset:offset + rdlength]
        key = name.lower()

        if rtype == TYPE_PTR:
            # PTR lives on the *service type* name; its RDATA is the instance.
            target, _ = _decode_name(rd, 0)
            instance = target.lower().rstrip(".")
            if instance.endswith("_googlecast._tcp.local") or instance.endswith(".local"):
                # remember the instance so an A record arriving under the
                # bare service name can still be associated with it
                self._ptr_map[key] = instance
                # ask for everything about the instance
                inst = target.encode("utf-8")
                self._send_query(inst, TYPE_SRV)
                self._send_query(inst, TYPE_TXT)
                self._send_query(inst, TYPE_A)
        elif rtype == TYPE_SRV:
            if len(rd) < 6:
                return
            _prio, _weight, port = struct.unpack_from("!HHH", rd, 0)
            target, _ = _decode_name(rd, 6)
            inst = self._resolve_instance(key, target)
            self._srv_ports[inst] = port
            self._send_query(target.encode("utf-8"), TYPE_A)
            self._try_publish(inst)
        elif rtype == TYPE_TXT:
            inst = self._resolve_instance(key, None)
            txt = self._txt.setdefault(inst, {})
            i = 0
            while i < len(rd):
                ln = rd[i]
                pair = rd[i + 1:i + 1 + ln].decode("utf-8", "replace")
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    txt[k.lower()] = v
                i += 1 + ln
        elif rtype == TYPE_A:
            if len(rd) == 4:
                inst = self._resolve_instance(key, None)
                self._addrs[inst] = ".".join(str(b) for b in rd)
                self._try_publish(inst)

    def _resolve_instance(self, name: str, target: Optional[str]) -> str:
        """Pick the canonical instance key for a record that arrived under
        `name`, using `target` (the SRV's target, if any) as a hint.

        Preference order:
          1. the record's own name, if it's already an instance name
          2. the PTR-mapped instance for this service type
          3. the SRV target, if it's an instance name
          4. the name itself (fallback, keeps us from losing the record)
        """
        name_l = name.lower().rstrip(".")
        if self._is_instance_name(name_l):
            return name_l
        if name_l in self._ptr_map:
            return self._ptr_map[name_l]
        if target:
            t = target.lower().rstrip(".")
            if self._is_instance_name(t):
                return t
        return name_l

    def _try_publish(self, inst: str):
        """Publish/refresh the device for `inst` if we have an A record for it."""
        host = self._addrs.get(inst)
        if not host:
            return
        port = self._srv_ports.get(inst, 8009)
        txt = self._txt.get(inst, {})
        # instance names like "livingroom.local" -> friendly fallback "livingroom"
        fallback_name = inst.split(".")[0] or inst
        friendly = txt.get("fn", fallback_name)
        model = txt.get("md", "")

        device = self._devices.get(inst)
        if device is None:
            device = CastDevice(
                name=fallback_name,
                full_name=inst,
                host=host,
                port=port,
                model=model,
                friendly_name=friendly,
            )
            self._devices[inst] = device
            log.info("Discovered Chromecast: %s", device)
        else:
            device.host = host
            device.port = port
            device.friendly_name = friendly
            device.model = model
            device.seen_at = time.monotonic()

    def _send_query(self, name: bytes, qtype: int):
        if self._sock is None:
            return
        # header: unicast-response bit set, 1 question
        header = struct.pack("!6H", 0x8000, 0x0000, 1, 0, 0, 0)
        question = _encode_name(name.decode("utf-8", "replace")) + struct.pack(
            "!HH", qtype, 1
        )
        try:
            self._sock.sendto(header + question, (MDNS_ADDR, MDNS_PORT))
        except Exception as e:
            log.debug("mDNS query failed: %s", e)

    # ------------------------------------------------------------------ #
    #  public API
    # ------------------------------------------------------------------ #

    def rescan(self) -> None:
        """Actively re-broadcast queries for every record type, so a device
        we didn't happen to catch on the initial burst gets another chance.
        Safe to call while the browser is running."""
        self._send_query(b"cast-device._googlecast._tcp.local.", TYPE_PTR)
        self._send_query(b"_googlecast._tcp.local.", TYPE_PTR)
        # also nudge any instances we've already seen about
        for inst in set(self._ptr_map.values()) | set(self._devices.keys()):
            i = inst.encode("utf-8")
            self._send_query(i, TYPE_SRV)
            self._send_query(i, TYPE_TXT)
            self._send_query(i, TYPE_A)

    def list_devices(self) -> list:
        """Return the currently-known devices.

        This deliberately does NOT prune stale entries: the caller (the
        plugin) is free to call it on a timer, and pruning here would drop
        a device the moment it stopped refreshing — which, for a receiver
        that only re-announces occasionally, would make it flicker out of
        the list.  Pruning is handled by `stop()`.
        """
        return list(self._devices.values())

    def find(self, name: str) -> Optional[CastDevice]:
        for d in self._devices.values():
            if d.friendly_name == name or d.name == name or d.full_name == name.lower():
                return d
        return None


def _skip_record(data: bytes, offset: int) -> int:
    name, offset = _decode_name(data, offset)
    if offset + 10 > len(data):
        return len(data)
    _rtype, _rclass, _ttl, rdlength = struct.unpack_from("!HHIH", data, offset)
    return offset + 10 + rdlength
