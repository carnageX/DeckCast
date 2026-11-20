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
        # devices keyed by instance (e.g. "dev", "livingroom.local")
        self._devices: Dict[str, CastDevice] = {}
        # transient state we accumulate between SRV / TXT / A answers, keyed
        # by the resolved instance
        self._srv_ports: Dict[str, int] = {}
        self._txt: Dict[str, Dict[str, str]] = {}
        self._addrs: Dict[str, str] = {}
        # service-name -> instance, filled in by PTR answers
        self._ptr_map: Dict[str, str] = {}
        # set of instance names we've confirmed via a PTR (authoritative)
        self._known_instances: set = set()
        self._running = False
        self._read_task: Optional[asyncio.Task] = None
        self._retry_task: Optional[asyncio.Task] = None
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
        for t in (self._read_task, self._retry_task):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        self._read_task = None
        self._retry_task = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        self._devices.clear()
        log.info("mDNS browser stopped")

    async def _retry_loop(self):
        """Periodically re-query for instances we've seen a PTR for but
        haven't fully resolved (missing SRV/TXT/A).  Some Chromecasts
        only answer the 2nd or 3rd query."""
        while self._running:
            await asyncio.sleep(3)
            if not self._running or self._sock is None:
                break
            for inst in list(self._known_instances):
                if inst in self._devices and self._srv_ports.get(inst) and self._addrs.get(inst):
                    continue
                log.info("[mDNS] RETRY querying instance %s", inst)
                i = inst.encode("utf-8")
                self._send_query(i, TYPE_SRV)
                self._send_query(i, TYPE_TXT)
                self._send_query(i, TYPE_A)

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
                    self._log_record(data, offset)
                    self._handle_record(data, offset)
                except Exception as e:
                    log.debug("bad mDNS answer: %s", e)
                offset = _skip_record(data, offset)
        except Exception:
            log.exception("mDNS packet parse failed")

    def _log_record(self, data: bytes, offset: int):
        """Log every mDNS answer record we see (name, type, RDATA summary).
        Useful for diagnosing "why doesn't my Chromecast show up"."""
        try:
            name, off = _decode_name(data, offset)
            if off + 10 > len(data):
                return
            rtype, _rclass, _ttl, rdlength = struct.unpack_from("!HHIH", data, off)
            off += 10
            rd = data[off:off + rdlength]
            _TYPE_NAMES = {1: "A", 12: "PTR", 16: "TXT", 33: "SRV"}
            tname = _TYPE_NAMES.get(rtype, f"#{rtype}")

            # Summarize RDATA in a useful way
            if rtype == TYPE_PTR:
                target, _ = _decode_name(rd, 0)
                detail = f"-> {target}"
            elif rtype == TYPE_SRV:
                _p, _w, port = struct.unpack_from("!HHH", rd, 0)
                target, _ = _decode_name(rd, 6)
                detail = f"port={port} target={target}"
            elif rtype == TYPE_TXT:
                parts = []
                i = 0
                while i < len(rd):
                    ln = rd[i]
                    parts.append(rd[i + 1:i + 1 + ln].decode("utf-8", "replace"))
                    i += 1 + ln
                detail = " ".join(parts)
            elif rtype == TYPE_A and len(rd) == 4:
                detail = ".".join(str(b) for b in rd)
            else:
                detail = f"rdlength={rdlength}"
            log.info("[mDNS] %-5s %s %s", tname, name, detail)
        except Exception:
            pass  # never let logging crash the packet handler

    # The service types a real Chromecast advertises.  We only accept
    # instances of these — anything else (Sonos, HomeKit, printers, etc.)
    # is noise and must be filtered out.
    _KNOWN_SERVICE_TYPES = frozenset({
        "cast-device._googlecast._tcp.local",
        "media-receiver._googlecast._tcp.local",
    })

    def _is_chromecast_instance(self, name: str) -> bool:
        """True if `name` (already lowercased, dotted, no trailing dot) is a
        Chromecast service instance we should accept.

        Accepts:
          - `<anything>._googlecast._tcp.local`  (the PTR instance form)
          - `<anything>.local`  (the SRV/TXT/A instance form, only if we've
            already seen a PTR for this instance — checked by the caller)

        Rejects:
          - the bare service type `_googlecast._tcp.local`
          - anything that doesn't end in one of the known service types
        """
        n = name.lower().rstrip(".")
        if not n:
            return False
        # Accept any instance under a known _googlecast service type
        for st in self._KNOWN_SERVICE_TYPES:
            if n == st or n.endswith("." + st):
                return True
        # Also accept `<x>.local` — but only if we've seen a PTR mapping to
        # it (the caller checks _ptr_map before calling this).  We return
        # True here and let the caller do the PTR check.
        if n.endswith(".local"):
            return True
        return False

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
            # Only accept PTRs under the _googlecast service types.
            name_l = key.lower().rstrip(".")
            if not any(name_l == st or name_l.endswith("." + st) for st in self._KNOWN_SERVICE_TYPES):
                return
            target, _ = _decode_name(rd, 0)
            instance = target.lower().rstrip(".")
            if not instance:
                return
            # remember the instance so records arriving under the
            # bare service name can still be associated with it
            self._ptr_map[name_l] = instance
            # mark this instance as confirmed (authoritative)
            self._known_instances.add(instance)
            # also register the instance as a key in _ptr_map so that
            # _resolve_instance can find it when a record arrives under
            # the instance name itself (e.g. "dev._googlecast._tcp.local")
            self._ptr_map[instance] = instance
            # ask for everything about the instance — send to BOTH the
            # instance name and the service-type name, because some
            # Chromecasts only answer queries on the service-type name.
            inst = target.encode("utf-8")
            self._send_query(inst, TYPE_SRV)
            self._send_query(inst, TYPE_TXT)
            self._send_query(inst, TYPE_A)
            svc = name_l.encode("utf-8")
            self._send_query(svc, TYPE_SRV)
            self._send_query(svc, TYPE_TXT)
            self._send_query(svc, TYPE_A)
        elif rtype == TYPE_SRV:
            if len(rd) < 6:
                return
            _prio, _weight, port = struct.unpack_from("!HHH", rd, 0)
            target, _ = _decode_name(rd, 6)
            inst = self._resolve_instance(key, target)
            if inst is None:
                return
            self._srv_ports[inst] = port
            self._send_query(target.encode("utf-8"), TYPE_A)
            self._try_publish(inst)
        elif rtype == TYPE_TXT:
            inst = self._resolve_instance(key, None)
            if inst is None:
                return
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
                if inst is None:
                    return
                self._addrs[inst] = ".".join(str(b) for b in rd)
                self._try_publish(inst)

    def _resolve_instance(self, name: str, target: Optional[str]) -> Optional[str]:
        """Pick the canonical instance key for a record that arrived under
        `name`, using `target` (the SRV's target, if any) as a hint.

        Returns None if the record doesn't look like a Chromecast at all
        (e.g. a Sonos `_raop._tcp.local` record, or a random `.local` name
        we never saw a `_googlecast` PTR for).

        Preference order:
          1. PTR-mapped instance (authoritative: the PTR told us the instance)
          2. the record's own name, if it's a known `_googlecast` instance
          3. the SRV target, if it's a known `_googlecast` instance
          4. None (reject — not a Chromecast)
        """
        name_l = name.lower().rstrip(".")
        _suffix = "_googlecast._tcp.local"
        # 1. PTR-mapped: we saw a `_googlecast` PTR under this name
        if name_l in self._ptr_map:
            return self._ptr_map[name_l]
        # 2. The record's name *is* a known instance (e.g. "dev")
        if name_l in self._known_instances:
            return name_l
        # 3. Name is `<x>._googlecast._tcp.local` -> extract `x`
        if name_l.endswith("." + _suffix):
            prefix = name_l[:-(len(_suffix) + 1)]
            if prefix:
                return prefix
        # 4. SRV target is `<x>._googlecast._tcp.local` -> extract `x`
        if target:
            t = target.lower().rstrip(".")
            if t.endswith("." + _suffix):
                prefix = t[:-(len(_suffix) + 1)]
                if prefix:
                    return prefix
        # 5. Reject
        return None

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
        # header: ID=0 (mDNS standard), flags=0, 1 question
        header = struct.pack("!6H", 0x0000, 0x0000, 1, 0, 0, 0)
        question = _encode_name(name.decode("utf-8", "replace")) + struct.pack(
            "!HH", qtype, 1
        )
        try:
            self._sock.sendto(header + question, (MDNS_ADDR, MDNS_PORT))
            _TQ = {1: "A", 12: "PTR", 16: "TXT", 33: "SRV"}
            log.info("[mDNS] QUERY %s %s", _TQ.get(qtype, qtype), name.decode("utf-8", "replace"))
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
