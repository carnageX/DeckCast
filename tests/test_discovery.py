"""Unit tests for backend.cast_discovery.

We test the pure functions (_encode_name, _decode_name) and the
record-accumulation logic (_handle_record, _try_publish, list_devices, find)
without ever opening a real mDNS socket.  We call the private methods
directly on a CastBrowser instance with `_sock = None` (so _send_query is a
no-op) and feed it synthetic mDNS packets.

Note: `_handle_record` uses `name.lower()` (no trailing dot) as dict keys,
so all test keys must have no trailing dot.
"""

import struct
import time
import unittest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import backend.cast_discovery as cd


# ---------------------------------------------------------------------------
# _encode_name / _decode_name
# ---------------------------------------------------------------------------

class TestNameEncoding(unittest.TestCase):

    def test_encode_name(self):
        out = cd._encode_name("cast-device._googlecast._tcp.local.")
        expected = (
            b"\x0b" b"cast-device"
            b"\x0b" b"_googlecast"
            b"\x04" b"_tcp"
            b"\x05" b"local"
            b"\x00"
        )
        self.assertEqual(out, expected)

    def test_encode_name_no_trailing_dot(self):
        out = cd._encode_name("foo")
        self.assertEqual(out, b"\x03foo\x00")

    def test_decode_name_plain(self):
        encoded = cd._encode_name("cast-device._googlecast._tcp.local.")
        name, _ = cd._decode_name(encoded, 0)
        self.assertEqual(name, "cast-device._googlecast._tcp.local")

    def test_decode_name_single_label(self):
        encoded = cd._encode_name("local.")
        name, _ = cd._decode_name(encoded, 0)
        self.assertEqual(name, "local")

    def test_decode_name_two_labels(self):
        encoded = cd._encode_name("foo.bar.")
        name, _ = cd._decode_name(encoded, 0)
        self.assertEqual(name, "foo.bar")

    def test_decode_name_empty(self):
        data = b"\x00"
        name, off = cd._decode_name(data, 0)
        self.assertEqual(name, "")
        self.assertEqual(off, 1)

    def test_encode_decode_roundtrip(self):
        name = "cast-device._googlecast._tcp.local."
        encoded = cd._encode_name(name)
        decoded, _ = cd._decode_name(encoded, 0)
        self.assertEqual(decoded, name.rstrip("."))

    def test_decode_name_with_pointer(self):
        """Test the pointer branch of _decode_name."""
        # Build: "ab." then a pointer to offset 0
        # Offset 0: \x02 "ab" \x00  (5 bytes)
        # Pointer: \xC0 \x00
        data = b"\x02ab\x00\xC0\x00"
        name, off = cd._decode_name(data, 4)
        self.assertEqual(name, "ab")
        self.assertEqual(off, 6)


# ---------------------------------------------------------------------------
# CastBrowser record accumulation (no socket)
# ---------------------------------------------------------------------------

class TestRecordAccumulation(unittest.TestCase):

    def setUp(self):
        self.b = cd.CastBrowser()
        self.b._sock = None  # _send_query becomes a no-op
        self.b._running = True

    def _make_packet(self, name: str, rtype: int, rd: bytes) -> bytes:
        """Build a minimal mDNS response packet with one answer."""
        header = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 0)
        name_enc = cd._encode_name(name)
        record = name_enc + struct.pack("!HHIH", rtype, 1, 120, len(rd)) + rd
        return header + record

    def _send_ptr(self, instance: str):
        """Send a PTR record on cast-device._googlecast._tcp.local pointing
        at `instance`.  Required before SRV/TXT/A records will be accepted."""
        ptr_rd = cd._encode_name(instance + ".")
        packet = self._make_packet("cast-device._googlecast._tcp.local.", 12, ptr_rd)
        self.b._handle_packet(packet)

    # -- SRV ----------------------------------------------------------------

    def test_srv_record_sets_port(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        target = "cast1._googlecast._tcp.local."
        rd = struct.pack("!HHH", 0, 0, 8009) + cd._encode_name(target)
        packet = self._make_packet(key, 33, rd)

        self.b._handle_packet(packet)
        # _resolve_instance maps to the PTR instance
        self.assertEqual(self.b._srv_ports.get("dev"), 8009)

    def test_srv_record_short_rd_ignored(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        rd = struct.pack("!HH", 0, 0)  # only 4 bytes, needs 6
        packet = self._make_packet(key, 33, rd)

        self.b._handle_packet(packet)
        self.assertNotIn("dev", self.b._srv_ports)

    # -- TXT ----------------------------------------------------------------

    def test_txt_record_parses_fn_and_md(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        pairs = [b"fn=My Cast", b"md=Chromecast"]
        rd = b"".join(bytes([len(p)]) + p for p in pairs)
        packet = self._make_packet(key, 16, rd)

        self.b._handle_packet(packet)
        self.assertEqual(self.b._txt["dev"]["fn"], "My Cast")
        self.assertEqual(self.b._txt["dev"]["md"], "Chromecast")

    def test_txt_record_with_no_equals(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        rd = bytes([1]) + b"x"   # 1-char value, no '='
        packet = self._make_packet(key, 16, rd)

        self.b._handle_packet(packet)
        self.assertIn("dev", self.b._txt)
        self.assertEqual(len(self.b._txt["dev"]), 0)

    def test_txt_record_multiple_values_same_key(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        rd = b"".join([
            bytes([2]) + b"f1",
            bytes([2]) + b"f2",
        ])
        packet = self._make_packet(key, 16, rd)

        self.b._handle_packet(packet)
        # No '=' so nothing parsed, but key should exist
        self.assertIn("dev", self.b._txt)

    # -- A record ------------------------------------------------------------

    def test_a_record_sets_addr(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        rd = bytes([192, 168, 1, 42])
        packet = self._make_packet(key, 1, rd)

        self.b._handle_packet(packet)
        self.assertEqual(self.b._addrs["dev"], "192.168.1.42")

    def test_a_record_wrong_length_ignored(self):
        self._send_ptr("dev")
        key = "dev._googlecast._tcp.local"
        rd = bytes([1, 2, 3])  # 3 bytes, not 4
        packet = self._make_packet(key, 1, rd)

        self.b._handle_packet(packet)
        self.assertNotIn("dev", self.b._addrs)

    # -- Noise rejection -----------------------------------------------------

    def test_non_googlecast_ptr_is_rejected(self):
        """A PTR under _raop._tcp.local (Sonos/AirPlay) must be ignored."""
        ptr_rd = cd._encode_name("myspeaker.local.")
        packet = self._make_packet("_raop._tcp.local.", 12, ptr_rd)
        self.b._handle_packet(packet)
        self.assertEqual(len(self.b._devices), 0)

    def test_srv_under_unknown_service_is_rejected(self):
        """A SRV record under _ipp._tcp.local (printer) must be ignored."""
        key = "mprinter._ipp._tcp.local"
        rd = struct.pack("!HHH", 0, 0, 631) + cd._encode_name("printer.local.")
        packet = self._make_packet(key, 33, rd)
        self.b._handle_packet(packet)
        self.assertEqual(len(self.b._devices), 0)

    def test_local_name_without_ptr_is_rejected(self):
        """An A record on random.local (no _googlecast PTR) must be ignored."""
        rd = bytes([10, 0, 0, 5])
        packet = self._make_packet("random.local.", 1, rd)
        self.b._handle_packet(packet)
        self.assertEqual(len(self.b._devices), 0)
        self.assertEqual(self.b._addrs, {})

    # -- _try_publish --------------------------------------------------------

    def test_try_publish_no_addr_no_device(self):
        self.b._srv_ports["k"] = 8009
        self.b._txt["k"] = {"fn": "test"}
        self.b._try_publish("k")
        self.assertNotIn("k", self.b._devices)

    def test_try_publish_all_records_creates_device(self):
        inst = "livingroom.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Living Room", "md": "Chromecast"}
        self.b._addrs[inst] = "10.0.0.1"

        self.b._try_publish(inst)
        self.assertIn(inst, self.b._devices)
        d = self.b._devices[inst]
        self.assertEqual(d.host, "10.0.0.1")
        self.assertEqual(d.port, 8009)
        self.assertEqual(d.friendly_name, "Living Room")
        self.assertEqual(d.model, "Chromecast")
        self.assertEqual(d.name, "livingroom")

    def test_try_publish_updates_existing_device(self):
        inst = "livingroom.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Old Name"}
        self.b._addrs[inst] = "10.0.0.1"
        self.b._try_publish(inst)

        self.b._txt[inst] = {"fn": "New Name"}
        self.b._addrs[inst] = "10.0.0.2"
        old_seen = self.b._devices[inst].seen_at
        self.b._try_publish(inst)

        d = self.b._devices[inst]
        self.assertEqual(d.friendly_name, "New Name")
        self.assertEqual(d.host, "10.0.0.2")
        self.assertGreaterEqual(d.seen_at, old_seen)

    def test_try_publish_default_friendly_name(self):
        inst = "mydevice.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {}
        self.b._addrs[inst] = "10.0.0.5"

        self.b._try_publish(inst)
        d = self.b._devices[inst]
        self.assertEqual(d.friendly_name, "mydevice")

    def test_try_publish_default_port(self):
        inst = "dev.local"
        self.b._txt[inst] = {}
        self.b._addrs[inst] = "10.0.0.9"
        self.b._try_publish(inst)
        d = self.b._devices[inst]
        self.assertEqual(d.port, 8009)

    # -- the real-world 192.168.1.174 case ----------------------------------

    def test_chromecast_advertising_a_on_instance_local_is_found(self):
        """A PTR on the service type, with SRV/TXT/A all on the
        `<instance>.local` name (as the Chromecast spec example shows),
        must produce one published device — this is exactly the 174 bug."""
        # PTR: cast-device._googlecast._tcp.local. -> livingroom.local.
        ptr_rd = cd._encode_name("livingroom.local.")
        self.b._handle_packet(self._make_packet(
            "cast-device._googlecast._tcp.local.", 12, ptr_rd))
        # SRV on the instance
        srv_rd = struct.pack("!HHH", 0, 0, 8009) + cd._encode_name("livingroom.local.")
        self.b._handle_packet(self._make_packet("livingroom.local.", 33, srv_rd))
        # A record on the instance
        self.b._handle_packet(self._make_packet(
            "livingroom.local.", 1, bytes([192, 168, 1, 174])))

        devices = self.b.list_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].host, "192.168.1.174")
        self.assertEqual(devices[0].port, 8009)

    def test_chromecast_advertising_a_on_service_name_still_found(self):
        """Old-style: A record on the cast-device service name (what the
        original code path handled).  Must still work."""
        # PTR on the service type pointing at an instance
        ptr_rd = cd._encode_name("cast-device._googlecast._tcp.local.")
        self.b._handle_packet(self._make_packet(
            "cast-device._googlecast._tcp.local.", 12, ptr_rd))
        # SRV on the service name
        srv_rd = struct.pack("!HHH", 0, 0, 8009) + cd._encode_name("host.local.")
        self.b._handle_packet(self._make_packet(
            "cast-device._googlecast._tcp.local.", 33, srv_rd))
        # A record on the service name
        self.b._handle_packet(self._make_packet(
            "cast-device._googlecast._tcp.local.", 1, bytes([10, 0, 0, 7])))

        self.assertTrue(len(self.b.list_devices()) >= 1)

    # -- list_devices / find -------------------------------------------------

    def test_list_devices_returns_values(self):
        inst = "dev.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Test"}
        self.b._addrs[inst] = "1.2.3.4"
        self.b._try_publish(inst)

        devices = self.b.list_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].friendly_name, "Test")

    def test_list_devices_does_not_prune_on_read(self):
        """list_devices() must be safe to call repeatedly without dropping
        devices (rescan relies on this)."""
        inst = "old.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Old"}
        self.b._addrs[inst] = "1.1.1.1"
        self.b._try_publish(inst)

        # even a long time later, list_devices() must not delete it
        self.b._devices[inst].seen_at = time.monotonic() - 1000.0
        self.assertEqual(len(self.b.list_devices()), 1)
        self.assertEqual(len(self.b.list_devices()), 1)

    def test_find_by_friendly_name(self):
        inst = "kitchen.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Kitchen"}
        self.b._addrs[inst] = "2.2.2.2"
        self.b._try_publish(inst)

        d = self.b.find("Kitchen")
        self.assertIsNotNone(d)
        self.assertEqual(d.host, "2.2.2.2")

    def test_find_by_name(self):
        inst = "dev.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Kitchen"}
        self.b._addrs[inst] = "2.2.2.2"
        self.b._try_publish(inst)

        self.assertIsNotNone(self.b.find("dev"))

    def test_find_by_full_name(self):
        inst = "dev.local"
        self.b._srv_ports[inst] = 8009
        self.b._txt[inst] = {"fn": "Kitchen"}
        self.b._addrs[inst] = "2.2.2.2"
        self.b._try_publish(inst)

        self.assertIsNotNone(self.b.find(inst))

    def test_find_not_found(self):
        self.assertIsNone(self.b.find("nonexistent"))

    # -- PTR record ----------------------------------------------------------

    def test_ptr_record_does_not_crash(self):
        target = "dev._googlecast._tcp.local."
        rd = cd._encode_name(target)
        key = "cast-device._googlecast._tcp.local"
        packet = self._make_packet(key, 12, rd)

        self.b._handle_packet(packet)

    # -- short/invalid packets -----------------------------------------------

    def test_short_packet_ignored(self):
        self.b._handle_packet(b"\x00" * 5)
        self.assertEqual(len(self.b.list_devices()), 0)

    def test_empty_answer_section(self):
        header = struct.pack("!6H", 0, 0x8400, 0, 0, 0, 0)
        self.b._handle_packet(header)
        self.assertEqual(len(self.b.list_devices()), 0)

    def test_malformed_record_does_not_crash(self):
        header = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 0)
        # A name that's just a null byte
        packet = header + b"\x00"
        self.b._handle_packet(packet)

    # -- CastDevice __str__ ---------------------------------------------------

    def test_device_str_with_friendly(self):
        d = cd.CastDevice(
            name="dev", full_name="dev._googlecast._tcp.local.",
            host="1.2.3.4", port=8009, model="Chromecast",
            friendly_name="My Cast",
        )
        self.assertEqual(str(d), "My Cast (1.2.3.4:8009)")

    def test_device_str_without_friendly(self):
        d = cd.CastDevice(
            name="dev", full_name="dev._googlecast._tcp.local.",
            host="1.2.3.4",
        )
        self.assertEqual(str(d), "dev (1.2.3.4:8009)")


# ---------------------------------------------------------------------------
# _skip_record
# ---------------------------------------------------------------------------

class TestSkipRecord(unittest.TestCase):

    def test_skip_record(self):
        key = "dev._googlecast._tcp.local"
        rd = bytes([1, 2, 3, 4])
        name_enc = cd._encode_name(key)
        record = name_enc + struct.pack("!HHIH", 1, 1, 120, 4) + rd
        result = cd._skip_record(record, 0)
        self.assertEqual(result, len(record))

    def test_skip_record_short(self):
        data = cd._encode_name("a.b.c.")
        result = cd._skip_record(data, 0)
        self.assertGreaterEqual(result, 0)


# ---------------------------------------------------------------------------
# CastBrowser lifecycle (mock socket)
# ---------------------------------------------------------------------------

class TestBrowserLifecycle(unittest.IsolatedAsyncioTestCase):

    async def test_stop_clears_devices(self):
        b = cd.CastBrowser()
        key = "dev.local"
        b._addrs[key] = "1.2.3.4"
        b._srv_ports[key] = 8009
        b._txt[key] = {"fn": "test"}
        b._try_publish(key)
        self.assertEqual(len(b._devices), 1)

        # stop() should clear devices
        b._running = False
        b._read_task = None
        b._sock = None
        await b.stop()
        self.assertEqual(len(b._devices), 0)

    async def test_start_stop_cycle(self):
        b = cd.CastBrowser()
        # Can't really test start() without a real socket,
        # but we can verify the attributes
        self.assertFalse(b._running)
        self.assertIsNone(b._sock)
        self.assertIsNone(b._read_task)


if __name__ == "__main__":
    unittest.main()
