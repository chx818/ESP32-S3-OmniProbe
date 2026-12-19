# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import cc26xx_flash as cf


def make_image(size=cf.DEFAULT_FLASH_SIZE, stack=0x20004000, entry=0x101, erase_conf=0x100, dap0=0x00C50000):
    img = bytearray(b"\xff" * size)
    struct.pack_into("<2I", img, 0, stack, entry)
    struct.pack_into("<3I", img, size - 0x24, erase_conf, 0xFFFFFFFF, dap0)
    return bytes(img)


class TestCC26xx(unittest.TestCase):
    def test_bundled_loader_parses(self):
        self.assertTrue(cf.DEFAULT_LOADER.exists())
        loader = cf.load_loader(cf.DEFAULT_LOADER)
        self.assertGreater(len(loader), 512)
        self.assertLessEqual(len(loader), 0x4C00)
        self.assertEqual(loader[:2], b"\x08\xb5")

    def test_validate_image(self):
        cf.validate_image(make_image())
        with self.assertRaises(ValueError):
            cf.validate_image(b"\xff" * 1024)
        with self.assertRaisesRegex(ValueError, "vectors"):
            cf.validate_image(make_image(stack=0x10000000))
        with self.assertRaisesRegex(ValueError, "vectors"):
            cf.validate_image(make_image(entry=0x100))  # missing Thumb bit
        with self.assertRaisesRegex(ValueError, "CCFG"):
            cf.validate_image(make_image(erase_conf=0x0))
        with self.assertRaisesRegex(ValueError, "CCFG"):
            cf.validate_image(make_image(dap0=0x0))
        cf.validate_image(make_image(dap0=0x0), check_ccfg=False)

    def test_flash_tap_packs_tms_low(self):
        probe = Mock()
        def cmd(payload):
            groups = payload[1]
            # Verify each group returns matching byte count with status 0.
            idx = 2
            out = bytearray([0])
            for _ in range(groups):
                count = payload[idx] & 0x3F
                if count == 0:
                    count = 64
                size = (count + 7) // 8
                out.extend(bytes(size))
                idx += 1 + size
            return bytes(out)
        probe.command.side_effect = cmd
        tap = cf.FlashTap(probe)
        tap.state = "DRSHIFT"
        bits = [(0, 1), (0, 0), (0, 1), (0, 1), (1, 0)]
        out = tap.bits(bits)
        self.assertEqual(len(out), 5)
        self.assertEqual(tap.state, "DREXIT1")
        # 4 TMS=0 bits packed + 1 TMS=1 bit = 2 sequence groups.
        self.assertEqual(probe.command.call_args[0][0][1], 2)

    def test_read_bytes_splits_1k_window(self):
        dap = Mock()
        calls = []
        def read_words(addr, count):
            self.assertEqual((addr & 1023) + 4 * count <= 1024, True)
            calls.append((addr, count))
            return [addr + 4 * i for i in range(count)]
        dap.read_words.side_effect = read_words
        data = cf.read_bytes(dap, 0x3FC, 12)
        self.assertEqual(len(data), 12)
        self.assertEqual(calls, [(0x3FC, 1), (0x400, 2)])

    def test_program_sectors_erase_and_program(self):
        flash = bytearray(b"\xff" * (2 * cf.SECTOR_SIZE))
        flash[0] = 0x00  # forces erase of sector 0; sector 1 can be programmed without erase
        image = bytes([0xAA] * cf.SECTOR_SIZE + [0x55] * 512 + [0xFF] * (cf.SECTOR_SIZE - 512))
        sram = bytearray(0x5000)
        dap = Mock()
        dap.read32.return_value = 0  # BUFFER_EMPTY
        def read_words(addr, count):
            if addr >= cf.SRAM_BASE:
                off = addr - cf.SRAM_BASE
                return list(struct.unpack(f"<{count}I", sram[off:off + 4 * count]))
            return list(struct.unpack(f"<{count}I", flash[addr:addr + 4 * count]))
        def write_bytes(addr, data):
            off = addr - cf.SRAM_BASE
            sram[off:off + len(data)] = data
        def write_words(addr, words):
            dest, length, cmd, _ = words
            buf_off = (cf.BUF_A if addr == cf.PARAMS_A else cf.BUF_B) - cf.SRAM_BASE
            payload = bytes(sram[buf_off:buf_off + length])
            if cmd == cf.CMD_ERASE_AND_PROGRAM:
                flash[dest:dest + length] = payload
            elif cmd == cf.CMD_PROGRAM:
                for i, b in enumerate(payload):
                    flash[dest + i] &= b
        dap.read_words.side_effect = read_words
        dap.write_bytes.side_effect = write_bytes
        dap.write_words.side_effect = write_words
        out = cf.program_sectors(dap, image)
        self.assertEqual(out, image)
        self.assertEqual(bytes(flash), image)


if __name__ == "__main__":
    unittest.main()
