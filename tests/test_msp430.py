# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import msp430 as m


INFO_OK = bytes((0x9C, 0, m.PROTOCOL_VERSION, m.GPIO_NRST, m.GPIO_TEST, m.UART_TX, m.UART_RX, m.MAX_XFER))


def make_probe(handler, calls=None):
    def exchange(request):
        if calls is not None:
            calls.append(bytes(request))
        if bytes(request) == m.MAGIC + bytes((m.OP_INFO,)):
            return INFO_OK
        return handler(bytes(request))
    return m.Probe(exchange)


class FakeTransport:
    def __init__(self, reads):
        self.reads = list(reads)
        self.writes = []

    def write(self, data):
        self.writes.append(bytes(data))

    def read_exact(self, count):
        if not self.reads:
            return b""
        data = self.reads.pop(0)
        if len(data) != count:
            raise AssertionError(f"scripted read has {len(data)} bytes, asked for {count}")
        return data


class ProtocolTests(unittest.TestCase):
    def test_info_and_enter(self):
        calls = []

        def handler(req):
            self.assertEqual(req, m.MAGIC + bytes((m.OP_ENTER,)))
            return bytes((0x9C, 0, 0x89, 0x06, 0x29, 0x55))

        p = make_probe(handler, calls)
        entered = p.enter()
        self.assertEqual(calls[0], m.MAGIC + bytes((m.OP_INFO,)))
        self.assertEqual(entered.jtag_id, 0x89)
        self.assertEqual(entered.device_id, 0x2955)
        self.assertTrue(entered.supported)
        self.assertTrue(entered.session_active)
        self.assertFalse(entered.fuse_blown)

    def test_fuse_blown_has_no_device_id(self):
        p = make_probe(lambda req: bytes((0x9C, 0, 0x89, 0x01, 0, 0)))
        entered = p.enter()
        self.assertTrue(entered.fuse_blown)
        self.assertFalse(entered.supported)
        self.assertFalse(entered.session_active)
        self.assertEqual(entered.device_id, 0)

    def test_error_status_is_mapped(self):
        p = make_probe(lambda req: bytes((0x9C, 2)))
        with self.assertRaisesRegex(m.ProtocolError, "Another DAP port"):
            p.enter()

    def test_response_length_is_checked(self):
        p = make_probe(lambda req: bytes((0x9C, 0, 0, 0, 0)))
        with self.assertRaisesRegex(m.ProtocolError, "response length"):
            p.enter()

    def test_read_memory_chunks_and_packs_requests(self):
        reads = []

        def handler(req):
            self.assertEqual(req[:4], m.MAGIC + bytes((m.OP_READ,)))
            addr = req[4] | (req[5] << 8)
            count = req[6]
            reads.append((addr, count))
            return bytes((0x9C, 0)) + bytes(((addr + i) & 0xFF for i in range(count)))

        p = make_probe(handler)
        data = p.read_memory(0x0FF2, 50)
        self.assertEqual(reads, [(0x0FF2, 48), (0x1022, 2)])
        expected = b"".join(bytes((addr + i) & 0xFF for i in range(n))
                            for addr, n in reads)
        self.assertEqual(data, expected)

    def test_read_bounds_and_alignment(self):
        p = make_probe(lambda req: self.fail("exchange must not run"))
        for addr, length in [(0, 0), (1, 2), (0, 1), (0xFFFF, 2), (-2, 2), (0, 0x10002)]:
            with self.assertRaises(ValueError):
                p.read_memory(addr, length)

    def test_write_flash_chunks_and_request_shape(self):
        target = m.TARGETS[0x2955]
        packets = []

        def handler(req):
            packets.append(req)
            return bytes((0x9C, 0))

        p = make_probe(handler)
        data = bytes(range(50))
        p.write_flash(target, 0x8000, data)
        self.assertEqual(len(packets), 2)
        self.assertEqual(packets[0][1:4], b"MS" + bytes((m.OP_WRITE_FLASH,)))
        self.assertEqual(int.from_bytes(packets[0][4:6], "little"), 0x8000)
        self.assertEqual(packets[0][6], 48)
        self.assertEqual(packets[0][7:], data[:48])
        self.assertEqual(int.from_bytes(packets[1][4:6], "little"), 0x8030)
        self.assertEqual(packets[1][6], 2)
        self.assertEqual(packets[1][7:], data[48:])

    def test_write_flash_protects_infoa_and_bounds(self):
        target = m.TARGETS[0x2955]
        p = make_probe(lambda req: self.fail("invalid write reached firmware"))
        cases = [
            (0x10C0, b"\x00\x00"),
            (0x10BE, b"\x00\x00\x00\x00"),
            (0x1000, b"\x00\x00"),
            (0x7FFE, b"\x00\x00\x00\x00"),
            (0x8001, b"\x00\x00"),
            (0x8000, b"\x00"),
            (target.main_end - 2, b"\x00\x00\x00\x00"),
        ]
        for addr, data in cases:
            with self.subTest(addr=hex(addr), length=len(data)):
                with self.assertRaises(ValueError):
                    p.write_flash(target, addr, data)

    def test_infoa_overlap_rules(self):
        self.assertFalse(m.in_info_a(0x10BF, 1))
        self.assertTrue(m.in_info_a(0x10BF, 2))
        self.assertTrue(m.in_info_a(0x10C0, 1))
        self.assertTrue(m.in_info_a(0x10E0, 0x40))
        self.assertFalse(m.in_info_a(0x1100, 2))
        self.assertFalse(m.in_info_a(0x10FF, 0))

    def test_segment_alignment(self):
        g = m.TARGETS[0x2955]
        m.validate_segment(g, 0x8000)
        m.validate_segment(g, 0x8200)
        for addr in (0x7FFF, 0x8001, 0x8100, 0x10000):
            with self.assertRaises(ValueError):
                m.validate_segment(g, addr)
        g3 = m.TARGETS[0x2553]
        m.validate_segment(g3, 0xC000)
        with self.assertRaises(ValueError):
            m.validate_segment(g3, 0x8200)

    def test_fctl3_bits(self):
        f = m.parse_fctl3(0x9650)
        self.assertTrue(f.locka)
        self.assertTrue(f.lock)
        self.assertFalse(f.busy)
        self.assertFalse(f.fail)

    def test_target_table_reflects_ti_ids_and_maps(self):
        self.assertEqual(m.TARGETS[0x2955].main_start, 0x8000)
        self.assertEqual(m.TARGETS[0x2955].main_size, 32768)
        self.assertEqual(m.TARGETS[0x2553].main_start, 0xC000)
        self.assertNotIn(0x2755, m.TARGETS)

    def test_infoa_summary_and_backup_path(self):
        data = b"\xFF" * m.INFO_A_SIZE
        summary = m.infoa_summary(data)
        self.assertIn("non_ff=0", summary)
        self.assertIn(hashlib.sha256(data).hexdigest(), summary)
        self.assertEqual(m.backup_info_path(Path("tag.bin")), Path("tag.bin.info"))


class BslTests(unittest.TestCase):
    def test_ti_example_checksum(self):
        prefix = bytes.fromhex("80 14 04 04 00 0F 0E 00")
        self.assertEqual(m.bsl_checksum(prefix), bytes.fromhex("75 E0"))
        self.assertEqual(m.bsl_frame(0x14, bytes((0x00, 0x0F, 0x0E, 0x00))), prefix + bytes.fromhex("75 E0"))

    def test_frame_rejects_odd_or_oversize_payload(self):
        for payload in (b"", b"\x00", b"\x00" * (m.BSL_MAX_BLOCK + 6)):
            with self.assertRaises(ValueError):
                m.bsl_frame(0x12, payload)

    def test_rx_block_and_password_frames(self):
        t = FakeTransport([b"\x90", b"\x90"])
        b = m.BSL(t)
        body = bytes(range(16))
        b.rx_block(0x8000, body)
        expected = m.MAGIC  # keep test variable naming clear below
        self.assertEqual(t.writes[0], b"\x80")
        self.assertEqual(t.writes[1], m.bsl_frame(0x12, bytes((0x00, 0x80, 0x10, 0x00)) + body))
        self.assertEqual(t.writes[1][1:5], bytes((0x12, 0x14, 0x14, 0x00)))

        t2 = FakeTransport([b"\x90", b"\x90"])
        m.BSL(t2).rx_password(b"\xFF" * 32)
        frame = t2.writes[1]
        self.assertEqual(frame[1], 0x10)
        self.assertEqual(frame[2], 0x24)
        self.assertEqual(frame[8:40], b"\xFF" * 32)

    def test_tx_block_parses_and_checks_response(self):
        header = bytes((0x80, 0x00, 4, 4))
        body = bytes((0x12, 0x34, 0x56, 0x78))
        checksum = m.bsl_checksum(header + body)
        t = FakeTransport([b"\x90", header, body + checksum])
        data = m.BSL(t).tx_block(0xFFE0, 4)
        self.assertEqual(data, body)
        self.assertEqual(t.writes[0], b"\x80")
        self.assertEqual(t.writes[1], m.bsl_frame(0x14, bytes((0xE0, 0xFF, 4, 0))))

    def test_tx_block_bad_checksum_is_rejected(self):
        header = bytes((0x80, 0x00, 2, 2))
        body = b"\xAA\x55"
        checksum = bytearray(m.bsl_checksum(header + body))
        checksum[0] ^= 0xFF
        t = FakeTransport([b"\x90", header, body + bytes(checksum)])
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            m.BSL(t).tx_block(0xFFE0, 2)

    def test_bsl_nak_is_reported(self):
        t = FakeTransport([b"\x90", b"\xA0"])
        with self.assertRaisesRegex(RuntimeError, "returned 0xa0"):
            m.BSL(t).mass_erase()

    def test_wipe_consent_and_image_size_guard(self):
        with self.assertRaisesRegex(RuntimeError, "InfoA"):
            m.bsl_require_wipe_consent(False)
        m.bsl_require_wipe_consent(True)
        with self.assertRaises(ValueError):
            m.do_bsl_flash("COMx", m.TARGETS[0x2955], b"short", None)

    def test_unlock_cli_accepts_blank_after_mass_erase(self):
        args = m.make_parser().parse_args(["bsl-unlock", "--port", "COM15", "--blank"])
        self.assertTrue(args.blank)
        self.assertIsNone(args.image)
        with self.assertRaisesRegex(ValueError, "needs --image FILE or --blank"):
            m.main(["bsl-unlock", "--port", "COM15"])

    def test_readonly_verification_image_mismatch_report(self):
        self.assertIn("offset 0x0001", m.mismatch(b"\x00\x00", b"\x00\x01"))
        self.assertIn("no mismatch", m.mismatch(b"\x00", b"\x00"))



def intel_record(address: int, record_type: int, data: bytes = b"") -> str:
    body = bytes((len(data), (address >> 8) & 0xFF, address & 0xFF, record_type)) + bytes(data)
    checksum = (-sum(body)) & 0xFF
    return ":" + (body + bytes((checksum,))).hex().upper()


def synthetic_msp430_elf(address: int, payload: bytes) -> bytes:
    e_ident = b"\x7fELF" + bytes((1, 1, 1, 0)) + bytes(8)
    header = e_ident + struct.pack(
        "<HHIIIIIHHHHHH", 2, 105, 1, 0, 52, 0, 0, 52, 32, 1, 40, 0, 0)
    ph = struct.pack("<IIIIIIII", 1, 0x100, address, address, len(payload), len(payload) + 4, 5, 2)
    return header + ph + bytes(0x100 - len(header) - len(ph)) + payload


class MemoryProbe:
    """Small in-memory model of the main/Info Flash state used by host tests."""

    def __init__(self, target, main_bytes, info_bytes=None):
        self.target = target
        self.main = bytearray(main_bytes)
        self.info = bytearray(info_bytes if info_bytes is not None else b"\xFF" * m.INFO_SIZE)
        self.flash_open = False
        self.ops = []
        self.fail_write_address = None
        self.fail_write_count = 0
        self.fail_info_after = False

    def enter(self):
        self.ops.append(("enter",))
        return m.EnterResult(0x89, 0x06, 0x2955)

    def leave(self):
        self.ops.append(("leave",))

    def reset_target(self):
        self.ops.append(("reset",))

    def flash_begin(self):
        if self.flash_open:
            raise AssertionError("nested FLASH_BEGIN")
        self.flash_open = True
        self.ops.append(("begin",))

    def flash_end(self):
        if not self.flash_open:
            raise AssertionError("FLASH_END without begin")
        self.flash_open = False
        self.ops.append(("end",))

    def info_erase(self, address):
        if not self.flash_open:
            raise AssertionError("INFO_ERASE outside flash session")
        self.ops.append(("info_erase", address))
        off = address - m.INFO_START
        self.info[off:off + m.INFO_SEGMENT_SIZE] = b"\xFF" * m.INFO_SEGMENT_SIZE

    def info_write(self, address, data):
        if not self.flash_open:
            raise AssertionError("INFO_WRITE outside flash session")
        data = bytes(data)
        self.ops.append(("info_write", address, len(data)))
        off = address - m.INFO_START
        for i, byte in enumerate(data):
            self.info[off + i] &= byte

    def read_memory(self, address, length):
        if m.INFO_START <= address and address + length <= m.INFO_END:
            off = address - m.INFO_START
            return bytes(self.info[off:off + length])
        if self.target.main_start <= address and address + length <= self.target.main_end:
            off = address - self.target.main_start
            return bytes(self.main[off:off + length])
        if address == m.FCTL3_ADDR and length == 2:
            return bytes((0x50, 0x96))  # FCTL3 read image: LOCKA=1, LOCK=1
        raise AssertionError(f"unexpected read {address:#x}+{length}")

    def read_u16(self, address):
        return int.from_bytes(self.read_memory(address, 2), "little")

    def erase_main(self):
        if not self.flash_open:
            raise AssertionError("ERASE_MAIN outside flash session")
        self.ops.append(("erase_main",))
        self.main[:] = b"\xFF" * len(self.main)

    def erase_segment(self, target, address):
        if not self.flash_open:
            raise AssertionError("ERASE_SEGMENT outside flash session")
        self.ops.append(("erase_segment", address))
        off = address - target.main_start
        self.main[off:off + m.MAIN_SEGMENT_SIZE] = b"\xFF" * m.MAIN_SEGMENT_SIZE

    def write_flash(self, target, address, data):
        if not self.flash_open:
            raise AssertionError("WRITE_FLASH outside flash session")
        if self.fail_write_address is not None and address >= self.fail_write_address and self.fail_write_count > 0:
            self.fail_write_count -= 1
            raise RuntimeError("simulated write failure")
        self.ops.append(("write", address, len(data)))
        off = address - target.main_start
        for i, byte in enumerate(bytes(data)):
            self.main[off + i] &= byte


class ImageTests(unittest.TestCase):
    def test_intel_hex_full_parse_and_validation(self):
        lines = [
            intel_record(0x0000, 0x04, b"\x00\x00"),
            intel_record(0x8000, 0x00, b"\x01\x02\x03"),
            intel_record(0x0000, 0x04, b"\x00\x00"),
            intel_record(0xFFFE, 0x00, b"\xAA\xBB"),
            intel_record(0, 0x01),
        ]
        image = m.parse_intel_hex(("\n".join(lines) + "\n").encode())
        self.assertEqual(len(image.segments), 2)
        self.assertEqual((image.segments[0].address, image.segments[0].data), (0x8000, b"\x01\x02\x03"))
        self.assertEqual((image.segments[1].address, image.segments[1].data), (0xFFFE, b"\xAA\xBB"))

    def test_intel_hex_rejects_bad_records(self):
        good = intel_record(0x8000, 0, b"\x01\x02")
        eof = intel_record(0, 1)
        bad_checksum = good[:-2] + "00"
        for text in (good, bad_checksum + "\n" + eof, good + "\n" + eof + "\n" + good,
                     ":ZZ\n"):
            with self.subTest(text=text[:20]):
                with self.assertRaises(ValueError):
                    m.parse_intel_hex(text.encode())

    def test_intel_hex_detects_overlap(self):
        text = "\n".join((intel_record(0x8000, 0, b"\x01\x02"),
                          intel_record(0x8001, 0, b"\x03"), intel_record(0, 1)))
        with self.assertRaisesRegex(ValueError, "overlap"):
            m.parse_intel_hex(text.encode())

    def test_ti_txt_parse(self):
        text = "@8000\n01 02 03 04\n@FFFE\nAA BB\nq\n"
        image = m.parse_ti_txt(text.encode())
        self.assertEqual([(s.address, s.data) for s in image.segments],
                         [(0x8000, b"\x01\x02\x03\x04"), (0xFFFE, b"\xAA\xBB")])
        with self.assertRaises(ValueError):
            m.parse_ti_txt(b"@8000\n01 02\n")  # missing q

    def test_elf_parse_pt_load(self):
        payload = bytes(range(32))
        image = m.parse_elf_image(synthetic_msp430_elf(0x8100, payload))
        self.assertEqual(image.segments, (m.FlashSegment(0x8100, payload),))
        with self.assertRaises(ValueError):
            m.parse_elf_image(synthetic_msp430_elf(0x20000, payload))
        with self.assertRaises(ValueError):
            m.parse_elf_image(b"\x7fELF")

    def test_load_raw_bin_requires_address_for_partial(self):
        target = m.TARGETS[0x2955]
        with tempfile.TemporaryDirectory() as tmp:
            full = Path(tmp) / "full.bin"
            full.write_bytes(bytes(target.main_size))
            partial = Path(tmp) / "part.bin"
            partial.write_bytes(bytes(64))
            self.assertTrue(m.is_full_image(m.load_image_file(full, target), target))
            with self.assertRaisesRegex(ValueError, "--address"):
                m.load_image_file(partial, target)
            image = m.load_image_file(partial, target, 0x8200)
            self.assertEqual(image.segments[0].address, 0x8200)
            with self.assertRaises(ValueError):
                m.load_image_file(partial, target, 0x7FF0)
            hx = Path(tmp) / "part.hex"
            hx.write_text(intel_record(0x8200, 0, bytes(64)) + "\n" + intel_record(0, 1) + "\n")
            with self.assertRaises(ValueError):
                m.load_image_file(hx, target, 0x8200)

    def test_incremental_plan_merges_only_changed_segments(self):
        target = m.TARGETS[0x2955]
        current = bytes(target.main_size)
        image = m.make_flash_image([(0x8200, b"\x11\x22\x33\x44")])
        plan = m.build_update_plan(target, current, image)
        self.assertEqual(plan.mode, "incremental")
        self.assertEqual(len(plan.changed), 1)
        self.assertEqual(plan.changed[0][0], 0x8200)
        self.assertEqual(len(plan.changed[0][1]), 512)
        self.assertEqual(plan.desired[0x200:0x204], b"\x11\x22\x33\x44")
        self.assertEqual(plan.desired[0:0x200], current[0:0x200])
        self.assertEqual(plan.changed_bytes, 512)

    def test_full_plan_orders_reset_vector_last(self):
        target = m.TARGETS[0x2955]
        current = b"\xFF" * target.main_size
        full = bytearray(b"\xFF" * target.main_size)
        full[0x200:0x204] = b"\x01\x02\x03\x04"
        full[0x7FFE:0x8000] = b"\x34\x12"
        image = m.make_flash_image([(target.main_start, bytes(full))])
        plan = m.build_update_plan(target, current, image)
        self.assertEqual(plan.mode, "full-erase")
        self.assertEqual(plan.changed[-1][0], target.main_end - m.MAIN_SEGMENT_SIZE)
        inc = m.build_update_plan(target, current, image, force_incremental=True)
        self.assertEqual(inc.mode, "incremental")
        self.assertEqual(len(inc.changed), 2)
        self.assertEqual(inc.changed[-1][0], target.main_end - m.MAIN_SEGMENT_SIZE)
        with self.assertRaises(ValueError):
            m.build_update_plan(target, current, m.make_flash_image([(0x8200, b"\x00\x00")]),
                                force_full=True)
        with self.assertRaises(ValueError):
            m.build_update_plan(target, current, image, force_full=True, force_incremental=True)
        same = m.build_update_plan(target, current, m.make_flash_image([(target.main_start, current)]))
        self.assertEqual(same.mode, "up-to-date")
        self.assertFalse(same.has_changes)

    def test_flash_session_full_and_rollback_end(self):
        target = m.TARGETS[0x2955]
        current = bytes(target.main_size)
        desired = bytearray(current)
        desired[0x200] = 0xA5
        full_image = m.make_flash_image([(target.main_start, bytes(desired))])
        plan = m.build_update_plan(target, current, full_image, force_full=True)
        model = MemoryProbe(target, current)
        m._program_plan_session(model, target, plan)
        self.assertEqual(bytes(model.main), plan.desired)
        self.assertEqual(model.ops[0], ("begin",))
        self.assertEqual(model.ops[-1], ("end",))
        self.assertIn(("erase_main",), model.ops)

        inc = m.build_update_plan(target, current,
                                  m.make_flash_image([(0x8200, b"\x12\x34")]))
        model2 = MemoryProbe(target, current)
        m._program_plan_session(model2, target, inc)
        self.assertEqual(bytes(model2.main), inc.desired)
        self.assertEqual([op for op in model2.ops if op[0] == "erase_segment"], [("erase_segment", 0x8200)])
        self.assertEqual(model2.ops[-1], ("end",))

        model3 = MemoryProbe(target, current)
        model3.fail_write_address = 0x8200
        model3.fail_write_count = 1
        with self.assertRaisesRegex(RuntimeError, "simulated write failure"):
            m._program_plan_session(model3, target, inc)
        self.assertFalse(model3.flash_open)
        self.assertEqual(model3.ops[-1], ("end",))

    def test_describe_image_digest_stable(self):
        target = m.TARGETS[0x2955]
        image = m.make_flash_image([(0x8000, b"\x01\x02"), (0x8200, b"\x03\x04")])
        self.assertIn("2 segment", m.describe_image(image, target))
        self.assertEqual(m.image_digest(image), m.image_digest(image))


class NodeIdAndReportTests(unittest.TestCase):
    def test_crc16_known_vector(self):
        self.assertEqual(m.crc16_ccitt(b"123456789"), 0x29B1)

    def test_node_id_round_trip_and_segment_layout(self):
        for node_id in ("A", "STELLAR-0001", "A" * 32, "tag_01.test"):
            record = m.encode_node_id(node_id)
            self.assertEqual(len(record), 40)
            segment = m.node_id_segment(node_id)
            self.assertEqual(len(segment), 64)
            self.assertEqual(segment[40:], b"\xFF" * 24)
            self.assertEqual(m.decode_node_id(segment), node_id)
        self.assertIsNone(m.decode_node_id(b"\xFF" * 64))

    def test_node_id_rejects_corruption_and_bad_names(self):
        segment = bytearray(m.node_id_segment("STELLAR-0001"))
        segment[6] ^= 1
        with self.assertRaisesRegex(ValueError, "CRC"):
            m.decode_node_id(bytes(segment))
        for bad in ("", "has space", "a/b", "toolong-" + "x" * 30, "ä"):
            with self.assertRaises(ValueError):
                m.validate_node_id(bad)

    def test_info_segment_and_range_guards(self):
        for addr in m.INFO_SEGMENTS:
            m.validate_info_segment(addr)
        for addr in (0x1001, 0x1010, 0x10C0, 0x1100):
            with self.assertRaises(ValueError):
                m.validate_info_segment(addr)
        m.validate_info_range(0x1080, 48)
        m.validate_info_range(0x10B0, 16)
        for addr, length in ((0x10C0, 2), (0x10B0, 32), (0x1081, 2), (0x1080, 1), (0x1080, 50)):
            with self.assertRaises(ValueError):
                m.validate_info_range(addr, length)

    def test_probe_info_ops_pack_correctly(self):
        packets = []
        def handler(req):
            packets.append(req)
            op = req[3]
            if op in (m.OP_INFO_WRITE,):
                return bytes((0x9C, 0))
            if op in (m.OP_INFO_ERASE, m.OP_FLASH_BEGIN, m.OP_FLASH_END):
                return bytes((0x9C, 0))
            raise AssertionError(req.hex())
        p = make_probe(handler)
        p.flash_begin(); p.flash_end(); p.info_erase(0x1080)
        p.info_write(0x1080, bytes(range(64)))
        self.assertEqual(packets[0], m.MAGIC + bytes((m.OP_FLASH_BEGIN,)))
        self.assertEqual(packets[1], m.MAGIC + bytes((m.OP_FLASH_END,)))
        self.assertEqual(packets[2], m.MAGIC + bytes((m.OP_INFO_ERASE, 0x80, 0x10)))
        self.assertEqual(len(packets), 5)  # begin, end, erase, write 48, write 16
        self.assertEqual(packets[3][6], 48)
        self.assertEqual(packets[3][7:], bytes(range(48)))
        self.assertEqual(packets[4][4:7], bytes((0xB0, 0x10, 16)))
        self.assertEqual(packets[4][7:], bytes(range(48, 64)))

    def test_report_creation_append_and_header_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.csv"
            row = m.make_report_row("STELLAR-0001")
            row["status"] = "PASS"
            row["main_after_sha256"] = "abc"
            m.append_report(report, row)
            row2 = m.make_report_row("STELLAR-0002")
            m.append_report(report, row2)
            text = report.read_text(encoding="utf-8").splitlines()
            self.assertEqual(sum(1 for line in text if line.startswith("timestamp_utc")), 1)
            self.assertEqual(len(text), 3)
            report.write_text("wrong,header\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "header mismatch"):
                m.append_report(report, row2)

    def test_read_id_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ids.txt"
            path.write_text("# line comment\n\nSTELLAR-0001\nSTELLAR-0002\n", encoding="utf-8")
            self.assertEqual(m.read_id_file(path), ["STELLAR-0001", "STELLAR-0002"])
            path.write_text("STELLAR-0001\nSTELLAR-0001\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                m.read_id_file(path)
            path.write_text("bad id\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                m.read_id_file(path)


class ProductionFlowTests(unittest.TestCase):
    def _info(self):
        info = bytearray(b"\xFF" * m.INFO_SIZE)
        info[0:64] = bytes((i * 3 + 7) & 0xFF for i in range(64))      # InfoD factory data
        info[64:128] = bytes((i * 5 + 1) & 0xFF for i in range(64))    # InfoC factory data
        info[0xC0:0x100] = bytes((i * 7 + 9) & 0xFF for i in range(64)) # InfoA
        return bytes(info)

    def test_production_cycle_success(self):
        target = m.TARGETS[0x2955]
        initial = bytes((i * 11 + 3) & 0xFF for i in range(target.main_size))
        desired = bytearray(initial)
        desired[0x200:0x210] = bytes(range(16))
        info = self._info()
        model = MemoryProbe(target, initial, info)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            image = tmp / "firmware.bin"
            image.write_bytes(bytes(desired))
            backups = tmp / "backups"
            report = tmp / "report.csv"
            row = m.production_program(
                model, image, None, "STELLAR-0001", backups, report,
                overwrite_backup=False, replace_id=False, incremental=False, reset=True)
            self.assertEqual(row["status"], "PASS")
            self.assertEqual(row["post_reset_probe"], "OK")
            self.assertEqual(row["id_action"], "written")
            self.assertEqual(row["recovery"], "")
            self.assertEqual(bytes(model.main), bytes(desired))
            self.assertEqual(m.decode_node_id(bytes(model.info[0x80:0xC0])), "STELLAR-0001")
            self.assertEqual(bytes(model.info[0xC0:0x100]), info[0xC0:0x100])
            self.assertEqual(bytes(model.info[0:64]), info[0:64])
            self.assertEqual(bytes(model.info[64:128]), info[64:128])
            self.assertEqual((backups / "STELLAR-0001.bin").read_bytes(), initial)
            self.assertEqual((backups / "STELLAR-0001.bin.info").read_bytes(), info)
            self.assertFalse(model.flash_open)
            self.assertEqual(row["main_after_sha256"], hashlib.sha256(bytes(desired)).hexdigest())
            self.assertTrue(report.exists())
            with report.open(encoding="utf-8") as f:
                rows = list(__import__("csv").DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "PASS")

            # A second production run without CPU work is a safe no-op.
            model2 = MemoryProbe(target, bytes(desired), bytes(model.info))
            backups2 = tmp / "backups2"
            row2 = m.production_program(
                model2, image, None, "STELLAR-0001", backups2, tmp / "report2.csv",
                incremental=False, reset=False)
            self.assertEqual(row2["update_mode"], "up-to-date")
            self.assertEqual(row2["id_action"], "unchanged")
            self.assertEqual(row2["status"], "PASS")

    def test_production_existing_id_requires_replace(self):
        target = m.TARGETS[0x2955]
        initial = bytes(target.main_size)
        info = bytearray(self._info())
        info[0x80:0xC0] = m.node_id_segment("STELLAR-OLD")
        model = MemoryProbe(target, initial, bytes(info))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            image = tmp / "firmware.bin"
            image.write_bytes(initial)
            with self.assertRaises(RuntimeError) as ctx:
                m.production_program(model, image, None, "STELLAR-NEW", tmp / "backups",
                                     tmp / "report.csv", reset=False)
            self.assertIn("--replace-id", str(ctx.exception))
            self.assertIn("STELLAR-OLD", str(ctx.exception))
            self.assertEqual(bytes(info), bytes(model.info))
            self.assertEqual(bytes(model.main), initial)

    def test_production_recovers_from_main_write_failure(self):
        target = m.TARGETS[0x2955]
        initial = bytes(target.main_size)
        desired = bytes((0x5A if i % 3 == 0 else 0) for i in range(target.main_size))
        info = self._info()
        model = MemoryProbe(target, initial, info)
        model.fail_write_address = target.main_start
        model.fail_write_count = 1
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            image = tmp / "firmware.bin"
            image.write_bytes(desired)
            report = tmp / "report.csv"
            with self.assertRaises(m.ProductionError) as ctx:
                m.production_program(model, image, None, "STELLAR-RECOVER", tmp / "backups",
                                     report, reset=True)
            row = ctx.exception.row
            self.assertEqual(row["status"], "FAIL")
            self.assertEqual(row["recovery"], "RESTORED")
            self.assertEqual(bytes(model.main), initial)
            self.assertEqual(bytes(model.info), info)
            self.assertFalse(model.flash_open)
            with report.open(encoding="utf-8") as f:
                rows = list(__import__("csv").DictReader(f))
            self.assertEqual(rows[-1]["status"], "FAIL")
            self.assertEqual(rows[-1]["recovery"], "RESTORED")

if __name__ == "__main__":
    unittest.main()
