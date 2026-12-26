# SPDX-License-Identifier: GPL-3.0-or-later
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import cc2510 as cc


class CC2510Tests(unittest.TestCase):
    @patch("cc2510.time.sleep")
    def test_probe_power_pacing(self, sleep):
        packets = []
        def exchange(packet):
            if packet == b"\x9dCC\0":
                return b"\x9d\0CC\x01\x10\x11\x06\x30"
            packets.append(packet)
            addr = int.from_bytes(packet[4:6], "big")
            if packet[3] == 2:
                return b"\x9d\0" + bytes((addr+i) & 255 for i in range(packet[6]))
            self.assertEqual(packet[3], 12)
            return b"\x9d\0"
        p = cc.Probe(exchange)
        self.assertEqual(p.read(0x17ff,47), bytes([255])+bytes(range(46)))
        self.assertEqual([r[6] for r in packets], [12,12,12,11])
        packets.clear()
        data = bytes(range(48))
        p.command(12, b"\x03\xd0" + data)
        self.assertEqual([int.from_bytes(r[4:6],"big") for r in packets], [976,988,1000,1012])
        self.assertEqual(b"".join(r[6:] for r in packets), data)
        self.assertEqual(sleep.call_count, 8)

    def test_erase(self):
        p = Mock()
        p.identify.return_value = (4, 0xb2)
        with self.assertRaises(RuntimeError):
            cc.erase_locked(p)
        p.command.assert_not_called()
        p.identify.side_effect = [(4,0xb6), (4,0xb6)]
        p.enter.side_effect = [(4,0xb6), (4,0xb2)]
        p.command.side_effect = [bytes([0x36,1,0xb2,20])] + [bytes([90,165])]*3
        p.read.side_effect = lambda a,n: bytes([255])*n
        cc.erase_locked(p)
        self.assertEqual(sum(c.args[0]==10 for c in p.command.call_args_list),1)

    def test_locked_identification(self):
        def exchange(packet):
            if packet == b"\x9dCC\0":
                return b"\x9d\0CC\x01\x10\x11\x06\x30"
            self.assertIn(packet, (b"\x9dCC\x08\x01\x05\x0f", b"\x9dCC\x08\x05\x05\x0f"))
            result = b"\x34\0\0\xb6\0" if packet[4] == 5 else b"\x68\0\0\x81\x04"
            return b"\x9d\0\x03" + result + bytes(16)
        self.assertEqual(cc.Probe(exchange).identify(True), (4, 0xb6))

    def test_transport(self):
        x = Mock(side_effect=[b"\x9d\0CC\x01\x10\x11\x06\x30",
                              b"\x9d\0\x81\x04\xb2", b"\x9d\0xy", b"\x9d\x04", b"\x9d\0"])
        p = cc.Probe(x)
        self.assertEqual(p.enter(), (4, 0xb2))
        self.assertEqual(p.read(32766, 2), b"xy")
        x.assert_called_with(b"\x9dCC\x02\x7f\xfe\x02")
        with self.assertRaisesRegex(RuntimeError, "locked"):
            p.read(0, 1)
        with self.assertRaisesRegex(RuntimeError, "length"):
            p.read(0, 1)
        for a, n in [(-1, 1), (32767, 2), (0, 0), (0, 49)]:
            with self.assertRaises(ValueError):
                p.read(a, n)

    def test_backup(self):
        p = Mock()
        data = bytes(range(251))*131
        p.read.side_effect = lambda a, n: data[a:a+n]
        for size in (8192, 16384, 32768):
            self.assertEqual(cc.checked_backup(p, size), data[:size])
        p.read.side_effect = lambda a, n: bytes(n)
        with self.assertRaisesRegex(RuntimeError, "Uniform"):
            cc.checked_backup(p, 8192)
        p.read.side_effect = lambda a, n: bytes(n) if n == 47 else data[a:a+n]
        with self.assertRaisesRegex(RuntimeError, "disagree"):
            cc.checked_backup(p, 8192)
        p.read.side_effect = lambda a, n: bytes(n) if a == 1008 and n == 32 else data[a:a+n]
        with self.assertRaisesRegex(RuntimeError, "Boundary"):
            cc.checked_backup(p, 8192)

    @patch("cc2510.time.sleep", return_value=None)
    def test_flash_gu440(self, _sleep):
        p = Mock()
        memory = bytearray([255])*32768
        stage = bytearray()
        pages = []
        def command(op, data=b"", length=0):
            if op == 11:
                return bytes([90,165])
            if op == 12:
                self.assertEqual(int.from_bytes(data[:2], "big"), len(stage))
                self.assertLessEqual(len(data), 50)
                stage.extend(data[2:])
            elif op == 13:
                self.assertEqual(len(stage), 1024)
                self.assertEqual(data[2:], b"WRITE")
                pages.append(tuple(data[:2]))
                a = data[0]*1024
                memory[a:a+1024] = stage
                stage.clear()
            else:
                self.fail("Unexpected opcode")
        p.command.side_effect = command
        p.read.side_effect = lambda a,n: bytes(memory[a:a+n])
        image = bytes([2,0,5])+bytes(range(256))*4
        cc.flash(p, image)
        self.assertEqual(pages, [(1,0),(0,0)])
        cc.flash(p, image)
        self.assertEqual(len(pages), 2)
        with self.assertRaisesRegex(RuntimeError,"occupied"):
            cc.flash(p, image[:-3])
        cc.flash(p, image[:-3], True)
        self.assertEqual(pages[-1], (1,1))
        memory[-1] = 0
        with self.assertRaisesRegex(RuntimeError,"Reserved"):
            cc.flash(p,image,True)
        for bad in (b"", bytes(10), bytes([2])*31745):
            with self.assertRaises(ValueError):
                cc.flash(p,bad)

    @patch("cc2510.time.sleep", return_value=None)
    def test_flash_failure(self, _sleep):
        p = Mock()
        p.command.return_value = bytes([90,165])
        p.read.side_effect = lambda a,n: bytes([255])*n
        with self.assertRaisesRegex(RuntimeError,"Mismatch"):
            cc.flash(p, bytes([2])*2000)
        self.assertEqual(sum(a.args[0]==13 for a in p.command.call_args_list),1)
