# SPDX-License-Identifier: GPL-3.0-or-later
"""Generic TI CC2640R2F / CC26x0 flash tool over ESP32-S3 CherryDAP cJTAG.

Uses TI's BSD-3-Clause CC26x0 SRAM flash loader (bundled at
``tools/loaders/cc26x0_algo.inc``, sourced from OpenOCD) and generic
``DAP_JTAG_Sequence`` scans. Contains no board- or application-specific logic.

See docs/ESP32S3-CC26xx.md for wiring and step-by-step verification.
"""

import argparse
import hashlib
from pathlib import Path
import re
import struct
import time

import usb.core

from cjtag_diagnose import Probe
from cjtag_target import RawDap, TRANSITIONS, Tap


DEFAULT_LOADER = Path(__file__).resolve().parent / "loaders" / "cc26x0_algo.inc"
DEFAULT_FLASH_SIZE = 0x20000  # 128 KiB (CC2640R2F)
SECTOR_SIZE = 4096

SRAM_BASE = 0x20000000
SRAM_STACK = 0x20004F00
BUF_A, PARAMS_A = 0x20001C00, 0x20001BD8
BUF_B, PARAMS_B = 0x20002C00, 0x20001BEC
READY_PARAMS = (0, 0, 0, 0, BUF_A, 0, 0, 0, 0, BUF_B)

CMD_PROGRAM = 2
CMD_ERASE_AND_PROGRAM = 3
BUFFER_FULL = 0xFFFFFFFF


class LoaderError(RuntimeError):
    pass


class FlashTap(Tap):
    """Packs consecutive TMS-low clocks inside stable TAP states for speed."""

    def bits(self, items):
        groups = []
        offset = 0
        state = self.state
        while offset < len(items):
            tms, tdi = items[offset]
            count, value = 1, int(tdi)
            if not tms and state in ("DRSHIFT", "IRSHIFT", "IDLE"):
                while (
                    offset + count < len(items)
                    and count < 64
                    and not items[offset + count][0]
                ):
                    value |= int(items[offset + count][1]) << count
                    count += 1
            groups.append((int(tms), count, value))
            state = TRANSITIONS[state][int(tms)]
            offset += count
        payload = bytearray([0x14, len(groups)])
        for tms, count, value in groups:
            payload.append(0x80 | (tms << 6) | (count & 63))
            payload.extend(value.to_bytes((count + 7) // 8, "little"))
        reply = self.probe.command(payload)
        expected_len = 1 + sum((count + 7) // 8 for _, count, _ in groups)
        if len(reply) != expected_len or reply[0]:
            raise RuntimeError("Invalid packed TAP reply")
        output = []
        cursor = 1
        for _, count, _ in groups:
            size = (count + 7) // 8
            value = int.from_bytes(reply[cursor:cursor + size], "little")
            output.extend((value >> bit) & 1 for bit in range(count))
            cursor += size
        self.state = state
        return output


def reset_target(probe, hold=0.15, settle=0.15):
    probe.command([0x10, 0, 0x80, 0, 0, 0, 0])
    time.sleep(hold)
    probe.command([0x10, 0x80, 0x80, 0, 0, 0, 0])
    time.sleep(settle)


def read_bytes(dap, address, count):
    data = bytearray()
    while len(data) < count:
        cursor = address + len(data)
        length = min(count - len(data), 1024 - (cursor & 1023))
        words = dap.read_words(cursor, (length + 3) // 4)
        data.extend(struct.pack(f"<{len(words)}I", *words)[:length])
    return bytes(data)


def read_ble_address(dap):
    raw = read_bytes(dap, 0x500012E8, 8)
    return ":".join(f"{b:02X}" for b in raw[:6][::-1])


def connect_target(probe, clock, expected_address=None):
    probe.ok([0x11, *clock.to_bytes(4, "little")])
    probe.ok([0x15, 1, 6])
    if probe.command([2, 3]) != b"\x03":
        raise RuntimeError("Probe rejected cJTAG")
    tap = FlashTap(probe)
    icepick_id = tap.scan(False, 32)
    if icepick_id & 0x0FFFFFFF != 0x0B99A02F:
        raise RuntimeError(f"Unexpected ICEPick ID: 0x{icepick_id:08X}")
    tap.connect_icepick()
    tap.select_cpu()
    tap.scan(True, 10, 0x3FE)
    dap_id = tap.scan(False, 33) & 0xFFFFFFFF
    if dap_id != 0x4BA00477:
        raise RuntimeError(f"Unexpected CPU DAP ID: 0x{dap_id:08X}")
    dap = RawDap(tap)
    dap.power_up()
    cpuid = dap.read32(0xE000ED00)
    if cpuid != 0x412FC231:
        raise RuntimeError(f"Unexpected CPU core CPUID: 0x{cpuid:08X}")
    dap.halt()
    address = read_ble_address(dap)
    if expected_address and address.upper() != expected_address.upper():
        raise ValueError(f"Connected target BLE address {address} != expected {expected_address}")
    return dap, address


def chip_erase(probe, clock=100_000):
    reset_target(probe)
    probe.ok([0x11, *int(clock).to_bytes(4, "little")])
    probe.ok([0x15, 1, 6])
    if probe.command([2, 3]) != b"\x03":
        raise RuntimeError("Probe rejected cJTAG")
    tap = Tap(probe)
    if tap.scan(False, 32) & 0x0FFFFFFF != 0x0B99A02F:
        raise RuntimeError("Unexpected ICEPick ID")
    tap.connect_icepick()
    tap.select_wuc()
    if tap.scan(True, 10, 0x3FF) & 0x3F != 0x11:
        raise RuntimeError("Unexpected WUC IR capture")
    marker = 0xA5A5A5A5
    if tap.scan(False, 40, marker) >> 2 != marker:
        raise RuntimeError("WUC bypass chain length mismatch")
    for request in (0x02, 0x20):  # CHIP_ERASE_REQ, MCU_VD_RESET_REQ
        tap.scan(True, 10, 0x3F1, "IRPAUSE")
        tap.scan(False, 9, request, "DRPAUSE")
        tap.idle(20)
    print("WUC chip erase requested; waiting 5s for ROM completion...", flush=True)
    time.sleep(5)


def load_loader(path):
    text = Path(path).read_text(encoding="utf-8")
    # Strip C comments so hex tokens in headers are never parsed as code bytes.
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//.*", "", text)
    loader = bytes(int(s, 16) for s in re.findall(r"0x([0-9a-fA-F]{2})(?=,|\s|$)", text))
    if not 512 < len(loader) <= 0x4C00 or loader[:2] != b"\x08\xb5":
        raise RuntimeError(f"Unexpected TI CC26x0 SRAM loader ({len(loader)} bytes)")
    return loader


def validate_image(image, flash_size=DEFAULT_FLASH_SIZE, check_ccfg=True):
    if len(image) != flash_size:
        raise ValueError(f"Image size {len(image)} does not match expected {flash_size} bytes")
    stack, entry = struct.unpack_from("<2I", image)
    if not 0x20000000 < stack <= 0x20005000 or not (entry & 1) or entry >= flash_size:
        raise ValueError(f"Invalid Cortex-M3 vectors: SP=0x{stack:08X} PC=0x{entry:08X}")
    if check_ccfg:
        erase_conf, _, dap0 = struct.unpack_from("<3I", image, flash_size - 0x24)
        if not (erase_conf & 0x100) or ((dap0 >> 16) & 0xFF) != 0xC5:
            raise ValueError(
                "Image CCFG would disable chip erase or CPU debug access "
                f"(ERASE_CONF=0x{erase_conf:08X}, TAP_DAP_0=0x{dap0:08X})"
            )


def wait_empty(dap, params, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = dap.read32(params + 12)
        if status == 0:
            return
        if status != BUFFER_FULL:
            raise LoaderError(f"TI Flash loader error: 0x{status:08X}")
        time.sleep(0.01)
    raise RuntimeError("TI Flash loader timed out")


def upload_and_start_loader(dap, loader):
    code = loader.rstrip(b"\0")
    for offset in range(0, len(code), 512):
        block = code[offset:offset + 512]
        dap.write_bytes(SRAM_BASE + offset, block)
        if read_bytes(dap, SRAM_BASE + offset, len(block)) != block:
            raise RuntimeError(f"SRAM loader readback mismatch at 0x{offset:X}")
    dap.run(SRAM_BASE, SRAM_STACK)
    time.sleep(0.05)
    ready = tuple(dap.read_words(PARAMS_A, 10))
    if ready != READY_PARAMS:
        raise RuntimeError(f"SRAM loader initialization failed: {[hex(v) for v in ready]}")


def read_full_flash(dap, size=DEFAULT_FLASH_SIZE, progress=True):
    # Sanity-check pipelined reads against independent single-word ROM reads.
    rom = dap.read_words(0x10000000, 8)
    independent = [dap.read32(0x10000000 + 4 * j) for j in range(8)]
    if rom != independent or len(set(rom)) < 2:
        raise RuntimeError("Pipelined ROM control read comparison failed")
    data = bytearray()
    started = time.monotonic()
    for address in range(0, size, 1024):
        data.extend(read_bytes(dap, address, min(1024, size - address)))
        if progress and (len(data) % 16384 == 0 or len(data) == size):
            print(f"Read {len(data)}/{size} bytes ({time.monotonic() - started:.1f}s)", flush=True)
    return bytes(data)


def program_sectors(dap, image, start_offset=0):
    """Erase/program only sectors differing from live Flash, verifying each."""
    index = 0
    verified = bytearray()
    for offset in range(start_offset, len(image), SECTOR_SIZE):
        expected = image[offset:offset + SECTOR_SIZE]
        actual = read_bytes(dap, offset, SECTOR_SIZE)
        if actual == expected:
            verified.extend(actual)
            print(f"Unchanged sector 0x{offset:05X}", flush=True)
            continue
        if any((cur & want) != want for cur, want in zip(actual, expected)):
            blocks = [(0, expected, CMD_ERASE_AND_PROGRAM)]
        else:
            blocks = [
                (pos, expected[pos:pos + 512], CMD_PROGRAM)
                for pos in range(0, SECTOR_SIZE, 512)
                if actual[pos:pos + 512] != expected[pos:pos + 512]
            ]
        for pos, block, command in blocks:
            buf, params = (BUF_A, PARAMS_A) if not (index & 1) else (BUF_B, PARAMS_B)
            wait_empty(dap, params)
            dap.write_bytes(buf, block)
            if read_bytes(dap, buf, len(block)) != block:
                raise RuntimeError(f"SRAM buffer mismatch at 0x{offset + pos:05X}")
            dap.write_words(params, [offset + pos, len(block), command, BUFFER_FULL])
            wait_empty(dap, params)
            if read_bytes(dap, offset + pos, len(block)) != block:
                raise RuntimeError(f"Flash block mismatch at 0x{offset + pos:05X}")
            index ^= 1
        actual = read_bytes(dap, offset, SECTOR_SIZE)
        if actual != expected:
            raise RuntimeError(f"Flash sector verification failed at 0x{offset:05X}")
        verified.extend(actual)
        print(f"Verified sector 0x{offset:05X}", flush=True)
    return bytes(verified)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clock", type=int, default=1_000_000, help="cJTAG clock Hz (10000..1000000)")
    parser.add_argument("--size", type=lambda s: int(s, 0), default=DEFAULT_FLASH_SIZE, help="Flash size in bytes (default: 0x20000)")
    parser.add_argument("--expect-ble-addr", help="Abort if connected target FCFG BLE address differs")
    parser.add_argument("--no-reset", action="store_true", help="Do not pulse NRST before attaching")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="Connect and print ICEPick, DAP, CPUID, BLE address, and CCFG")

    p_bak = sub.add_parser("backup", help="Read full Flash to a new file (refuses overwrite)")
    p_bak.add_argument("output", type=Path)

    p_ver = sub.add_parser("verify", help="Compare live Flash against an image file")
    p_ver.add_argument("image", type=Path)

    p_era = sub.add_parser("erase", help="Destructive chip erase via TI WUC")
    p_era.add_argument("--yes-erase", action="store_true", required=True)

    p_fl = sub.add_parser("flash", help="Validate, program changed sectors, and verify readback")
    p_fl.add_argument("image", type=Path)
    p_fl.add_argument("--loader", type=Path, default=DEFAULT_LOADER)
    p_fl.add_argument("--prepare-only", action="store_true", help="Verify SRAM loader startup without touching Flash")
    p_fl.add_argument("--retries", type=int, default=8, help="Reconnect retries on transient cJTAG errors")
    p_fl.add_argument("--allow-unsafe-ccfg", action="store_true", help="Skip CCFG erase/DAP lockout check")
    p_fl.add_argument("--readback", type=Path, help="Optional path to save post-write full readback")

    args = parser.parse_args()
    if not 10_000 <= args.clock <= 1_000_000:
        parser.error("--clock must be between 10000 and 1000000")
    if args.size % SECTOR_SIZE != 0 or args.size <= 0:
        parser.error("--size must be a positive multiple of 4096")

    if args.cmd == "info":
        with Probe() as probe:
            if not args.no_reset:
                reset_target(probe)
            dap, addr = connect_target(probe, args.clock, args.expect_ble_addr)
            print(f"FCFG BLE Address: {addr}")
            print(f"CPUID:            0x{dap.read32(0xE000ED00):08X}")
            print(f"CCFG ERASE_CONF:  0x{dap.read32(0x50003FDC):08X}")
            print(f"CCFG TAP_DAP_0:   0x{dap.read32(0x50003FE4):08X}")
        return 0

    if args.cmd == "backup":
        if args.output.exists():
            raise SystemExit(f"Refusing to overwrite existing file: {args.output}")
        with Probe() as probe:
            if not args.no_reset:
                reset_target(probe)
            dap, addr = connect_target(probe, args.clock, args.expect_ble_addr)
            print(f"Backing up {addr} ({args.size} bytes)...", flush=True)
            data = read_full_flash(dap, args.size)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(data)
        print(f"Saved {args.output} SHA256={hashlib.sha256(data).hexdigest()}")
        return 0

    if args.cmd == "verify":
        expected = args.image.read_bytes()
        if len(expected) != args.size:
            raise SystemExit(f"Image size {len(expected)} != expected {args.size}")
        with Probe() as probe:
            if not args.no_reset:
                reset_target(probe)
            dap, addr = connect_target(probe, args.clock, args.expect_ble_addr)
            print(f"Verifying {addr} ({args.size} bytes)...", flush=True)
            actual = read_full_flash(dap, args.size)
        if actual != expected:
            first = next(i for i in range(len(expected)) if actual[i] != expected[i])
            raise SystemExit(f"Mismatch at offset 0x{first:05X}")
        print(f"VERIFIED SHA256={hashlib.sha256(actual).hexdigest()}")
        return 0

    if args.cmd == "erase":
        with Probe() as probe:
            chip_erase(probe, min(args.clock, 100_000))
        return 0

    if args.cmd == "flash":
        image = args.image.read_bytes()
        validate_image(image, flash_size=args.size, check_ccfg=not args.allow_unsafe_ccfg)
        loader = load_loader(args.loader)
        print(
            f"Image validated: {len(image)} B, SHA256={hashlib.sha256(image).hexdigest()}; "
            f"loader {len(loader)} B",
            flush=True,
        )
        if args.prepare_only:
            with Probe() as probe:
                if not args.no_reset:
                    reset_target(probe)
                dap, addr = connect_target(probe, args.clock, args.expect_ble_addr)
                upload_and_start_loader(dap, loader)
                dap.halt()
            print(f"SRAM loader verified on {addr}; Flash unchanged")
            return 0

        verified = bytearray()
        failures = 0
        last_error = None
        while len(verified) < len(image) and failures < args.retries:
            try:
                with Probe() as probe:
                    if not args.no_reset:
                        reset_target(probe)
                    dap, addr = connect_target(probe, args.clock, args.expect_ble_addr)
                    print(f"Target {addr}, progress {len(verified)}/{len(image)}", flush=True)
                    upload_and_start_loader(dap, loader)
                    verified.extend(program_sectors(dap, image, start_offset=len(verified)))
                    dap.halt()
                    dap.write32(0xE000EDFC, 0)
                    dap.write32(0xE000ED0C, 0x05FA0004)
                    # External NRST reliably boots Flash app after exiting SRAM helper.
                    reset_target(probe, hold=0.1, settle=0.1)
            except LoaderError:
                raise
            except (RuntimeError, usb.core.USBError) as exc:
                last_error = exc
                failures += 1
                print(f"cJTAG interrupted ({failures}/{args.retries}): {exc}", flush=True)
        if len(verified) != len(image):
            raise RuntimeError(f"Stopped at {len(verified)}/{len(image)} verified bytes") from last_error
        if args.readback:
            args.readback.parent.mkdir(parents=True, exist_ok=True)
            args.readback.write_bytes(verified)
        print(f"VERIFIED full Flash SHA256={hashlib.sha256(verified).hexdigest()}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
