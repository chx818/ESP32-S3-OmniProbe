# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import telink_sws as s


class TestFlash(unittest.TestCase):
    def test_absolute_reads(self):
        data = random.Random(8359).randbytes(s.SIZE)
        p = Mock()
        addresses = []
        def write(reg, value):
            if reg == s.DATA:
                self.assertEqual(value[0], 3)
                self.assertEqual(value[-1], 0)
                addresses.append(int.from_bytes(value[1:4], "big"))
        def read(reg, count):
            self.assertEqual(reg, s.DATA)
            addr = addresses[-1]
            addresses[-1] += count + 1  # device prefetch consumes one extra byte
            return data[addr:addr+count]
        p.write.side_effect = write
        p.read.side_effect = read
        for start in (0, 0xfee, s.SIZE-153):
            for chunk in (17, 47, 48):
                addresses.clear()
                self.assertEqual(s.read_flash(p, start, 153, chunk=chunk), data[start:start+153])
                self.assertEqual(len(addresses), (153+chunk-1)//chunk)
        with self.assertRaises(ValueError):
            s.read_flash(p, s.SIZE-1, 2)
        p.read.side_effect = lambda reg, count: bytes(count-1)
        with self.assertRaises(s.LinkError):
            s.read_flash(p, 0, 48)

    def test_legacy_capture(self):
        data = random.Random(123).randbytes(s.SIZE)
        s.validate_dump(data)
        old = bytes(data[(a + (a % s.SECTOR)//48) % s.SIZE] for a in range(s.SIZE))
        with self.assertRaisesRegex(ValueError, "48/49"):
            s.validate_dump(old)
        with self.assertRaisesRegex(ValueError, "48/49"):
            s.program(None, 0, old, data)
        with self.assertRaisesRegex(ValueError, "48/49"):
            s.program(None, 0, b"abc", old)

    @patch("telink_sws.read_flash")
    def test_backup_independent_checks(self, read):
        data = random.Random(48).randbytes(s.SIZE)
        read.side_effect = lambda p, a, n, **kw: data[a:a+n]
        self.assertEqual(s.checked_backup(None), data)
        self.assertEqual(read.call_count, 129)
        self.assertEqual(read.call_args_list[1].kwargs, {"chunk": 47})
        read.side_effect = [data, bytes(s.SIZE)]
        with self.assertRaisesRegex(s.LinkError, "block sizes"):
            s.checked_backup(None)
        read.side_effect = [data, data, bytes(41)]
        with self.assertRaisesRegex(s.LinkError, "boundary"):
            s.checked_backup(None)

    def test_packets(self):
        x = Mock(side_effect=[b"\x9e\0SW\x01\x08\x30", b"\x9e\0a", b"\x9e\0", b"\x9e\x02"])
        p = s.Probe(x)
        self.assertEqual(p.read(0x123456), b"a")
        x.assert_called_with(b"\x9eSW\x01\x12\x34\x56\x01")
        p.write(12, 5)
        x.assert_called_with(b"\x9eSW\x02\0\0\x0c\x01\x05")
        with self.assertRaises(s.LinkError):
            p.read(1)

    def test_spi_cleanup(self):
        p = Mock()
        with self.assertRaises(s.LinkError):
            with s.spi(p):
                raise s.LinkError()
        self.assertEqual(p.write.call_args_list[-2].args, (s.CTRL, 1))
        self.assertEqual(p.write.call_args_list[-1].args, (s.FIFO, 0))

    @patch("telink_sws.change")
    @patch("telink_sws.read_flash")
    def test_program(self, read, change):
        backup = random.Random(8359).randbytes(s.SIZE)
        flash = bytearray(backup)
        read.side_effect = lambda p, a, n: flash[a:a+n]
        def update(p, op, a, data=b""):
            if op == 0x20:
                self.assertEqual(a % s.SECTOR, 0)
                flash[a:a+s.SECTOR] = b"\xff"*s.SECTOR
            else:
                self.assertEqual((op, len(data), a % 256), (2, 256, 0))
                flash[a:a+256] = data
        change.side_effect = update
        with self.assertRaises(ValueError):
            s.program(None, s.SIZE-1, b"ab", backup)
        with self.assertRaises(s.LinkError):
            s.program(None, 0, b"a", backup[::-1])
        change.assert_not_called()
        s.program(None, 4095, b"ab", backup)
        self.assertEqual(flash, backup[:4095]+b"ab"+backup[4097:])
        change.side_effect = None
        with self.assertRaisesRegex(s.LinkError, "Erase failed"):
            s.program(None, 8192, b"ab", backup)


class FakeFlashProbe:
    """Simulates Telink MSPI register/status transactions over SWire."""

    def __init__(self, *, sr1=0x00, sr2=0x00, jedec=b"\x85\x60\x13", ignore_wrsr=False, fail_restore=False):
        self.sr1 = sr1
        self.sr2 = sr2
        self.jedec = jedec
        self.ignore_wrsr = ignore_wrsr
        self.fail_restore = fail_restore
        self.writes = []
        self.reads = []
        self._cmd = None
        self._auto = False
        self._vwe = False
        self._unlock_done = False

    def read(self, addr, count=1):
        self.reads.append((addr, count))
        if addr == s.CPU:
            return b"\x05"
        if addr == s.DATA:
            if not self._auto:
                return bytes([0xFF] * count)  # Mirrors real hardware without CTRL=0x0A
            if self._cmd == 0x05:
                return bytes([self.sr1] * count)
            if self._cmd == 0x35:
                return bytes([self.sr2] * count)
            if self._cmd == 0x9F:
                return (self.jedec * ((count + 2) // 3))[:count]
        raise AssertionError(f"Unexpected read 0x{addr:x} len={count}")

    def write(self, addr, data):
        raw = bytes([data]) if isinstance(data, int) else bytes(data)
        self.writes.append((addr, raw))
        if addr == s.FIFO and raw == b"\x80":
            self._cmd = None
            self._auto = False
        elif addr == s.CTRL:
            self._auto = raw == b"\x0a"
        elif addr == s.DATA:
            if raw == b"\x50":
                self._vwe = True
            elif raw[0] in (0x05, 0x35, 0x9F):
                assert len(raw) == 2 and raw[1] == 0, "Missing MSPI dummy byte"
                self._cmd = raw[0]
            elif raw[0] == 0x01:
                assert self._vwe, "Missing volatile SR write enable (0x50)"
                self._vwe = False
                if self.fail_restore and self._unlock_done:
                    raise s.LinkError("simulated disconnect on restore")
                if not self.ignore_wrsr:
                    self.sr1 = raw[1]
                    if len(raw) == 3:
                        self.sr2 = raw[2]
                    self._unlock_done = True


class TestProtection(unittest.TestCase):
    def test_status_uses_dummy_byte_and_auto_read(self):
        p = FakeFlashProbe(sr1=0x2C)
        self.assertEqual(s.status(p), 0x2C)
        self.assertIn((s.DATA, b"\x05\x00"), p.writes)
        self.assertIn((s.CTRL, b"\x0a"), p.writes)

    def test_unprotected_chip_untouched(self):
        p = FakeFlashProbe(sr1=0x00)
        with s.unlocked_flash(p, enabled=False):
            pass
        self.assertFalse(any(w == (s.DATA, b"\x50") for w in p.writes))

    def test_protected_chip_refused_without_flag(self):
        p = FakeFlashProbe(sr1=0x2C)
        with self.assertRaisesRegex(s.LinkError, "--unlock-protect"):
            with s.unlocked_flash(p, enabled=False):
                self.fail("Should not proceed while protected")
        self.assertEqual(p.sr1, 0x2C)
        self.assertFalse(any(w == (s.DATA, b"\x50") for w in p.writes))

    def test_puya_unlock_and_restore_preserves_sr2(self):
        p = FakeFlashProbe(sr1=0x2C, sr2=0x02, jedec=b"\x85\x60\x13")
        with s.unlocked_flash(p, enabled=True):
            self.assertEqual(p.sr1, 0x00)
            self.assertEqual(p.sr2, 0x02)
        self.assertEqual(p.sr1, 0x2C)
        self.assertEqual(p.sr2, 0x02)
        wrsr = [d for a, d in p.writes if a == s.DATA and d[:1] == b"\x01"]
        self.assertEqual(wrsr, [b"\x01\x00\x02", b"\x01\x2c\x02"])

    def test_non_puya_uses_8bit_wrsr_and_preserves_srp0(self):
        p = FakeFlashProbe(sr1=0xAC, sr2=0x00, jedec=b"\xc8\x40\x13")
        with s.unlocked_flash(p, enabled=True):
            self.assertEqual(p.sr1, 0x80)
        self.assertEqual(p.sr1, 0xAC)
        wrsr = [d for a, d in p.writes if a == s.DATA and d[:1] == b"\x01"]
        self.assertEqual(wrsr, [b"\x01\x80", b"\x01\xac"])

    def test_restore_runs_on_body_exception_and_does_not_mask(self):
        p = FakeFlashProbe(sr1=0x2C)
        with self.assertRaisesRegex(RuntimeError, "flash failed"):
            with s.unlocked_flash(p, enabled=True):
                raise RuntimeError("flash failed")
        self.assertEqual(p.sr1, 0x2C)

        p2 = FakeFlashProbe(sr1=0x2C, fail_restore=True)
        with self.assertRaisesRegex(RuntimeError, "root cause"):
            with s.unlocked_flash(p2, enabled=True):
                raise RuntimeError("root cause")

    def test_refuses_when_chip_ignores_unlock(self):
        p = FakeFlashProbe(sr1=0x2C, ignore_wrsr=True)
        with self.assertRaisesRegex(s.LinkError, "SR1 mismatch"):
            with s.unlocked_flash(p, enabled=True):
                self.fail("Must abort before erasing or writing")
