# SPDX-License-Identifier: GPL-3.0-or-later
"""CC2510 DD/DC support for the ESP32-S3 CherryDAP vendor extension."""
import argparse
import hashlib
from datetime import date
import time
from contextlib import contextmanager
from pathlib import Path

ERRORS = ("OK", "Malformed packet", "Another DAP port is active",
          "No stable CC2510 ID. Check power, DD, DC and reset",
          "Debug locked", "CPU not halted or clock unstable",
          "Session expired", "RESET_N did not change level", "Erase timeout; do not retry",
          "SRAM upload mismatch", "Page programming timeout", "Invalid CC debug status")


class Probe:
    def __init__(self, exchange):
        self.exchange = exchange
        if self.command(0, length=7) != b"CC\x01\x10\x11\x06\x30":
            raise RuntimeError("Unsupported pin map or firmware version")

    def command(self, opcode, payload=b"", length=0):
        # GU440 shares DC with the boost enable. Bound the uninterrupted
        # clock train on probe power, including callers outside this CLI.
        if opcode == 12 and 14 < len(payload) <= 50:
            start = int.from_bytes(payload[:2], "big")
            if start + len(payload)-2 > 1024:
                raise ValueError("Stage exceeds page")
            for i in range(0, len(payload)-2, 12):
                self.command(12, (start+i).to_bytes(2, "big") + payload[2+i:14+i])
            return b""
        if opcode in (2, 12, 13):
            time.sleep(0.012 if opcode == 2 else 0.022)
        r = self.exchange(b"\x9dCC" + bytes([opcode]) + payload)
        if len(r) < 2 or r[0] != 0x9d:
            raise RuntimeError("Missing CC Debug extension")
        if r[1]:
            reason = ERRORS[r[1]] if r[1] < len(ERRORS) else "Unknown status"
            raise RuntimeError(f"{reason} (opcode={opcode}, args={payload[:3].hex()})")
        if len(r) != length+2:
            raise RuntimeError("Unexpected USB response length")
        return r[2:]

    def identify(self, drive_reset=False):
        # Separate reset cycles keep this path free of HALT and DEBUG_INSTR.
        def query(status):
            mode = int(drive_reset) | (4 if status else 0)
            r = self.command(8, bytes([mode, 5, 15]), 22)
            if r[0] != 3 or r[1] != (0x34 if status else 0x68) or r[2] & 2:
                raise RuntimeError("Clock or command echo failed")
            return r[4:6]
        chip = query(False)
        if chip[0] != 0x81 or query(False) != chip:
            raise RuntimeError("No stable CC2510 ID. For GU440 see docs/CC2510.md")
        status = query(True)[0]
        if status in (0, 255) or query(True)[0] != status:
            raise RuntimeError("Invalid or unstable CC2510 status")
        return chip[1], status

    def enter(self, driven=False):
        part, version, status = self.command(9 if driven else 1, length=3)
        if part != 0x81:
            raise RuntimeError("Not a CC2510")
        return version, status

    def read(self, address, length):
        if not 1 <= length <= 48 or address < 0 or address + length > 32768:
            raise ValueError("Invalid CODE range")
        result = bytearray()
        while len(result) < length:
            n = min(12, length - len(result))
            request = (address + len(result)).to_bytes(2, "big") + bytes([n])
            result.extend(self.command(2, request, n))
        return bytes(result)


@contextmanager
def connect():
    import usb.core
    import usb.util
    import libusb_package
    devices = list(usb.core.find(find_all=True, idVendor=0x0d28, idProduct=0x0204,
                                 backend=libusb_package.get_libusb1_backend()))
    if len(devices) != 1:
        raise RuntimeError(f"Expected one probe, found {len(devices)}")
    dev = devices[0]
    usb.util.claim_interface(dev, 0)
    try:
        def exchange(data):
            if dev.write(2, data, timeout=2000) != len(data):
                raise RuntimeError("Short USB write")
            return bytes(dev.read(0x81, 64, timeout=2000))
        yield Probe(exchange)
    finally:
        usb.util.release_interface(dev, 0)
        usb.util.dispose_resources(dev)


def dump(p, size, chunk):
    return b"".join(p.read(a, min(chunk, size-a)) for a in range(0, size, chunk))


def checked_backup(p, size):
    first = dump(p, size, 48)
    if len(first) != size or len(set(first)) < 2:
        raise RuntimeError("Uniform or incomplete read. No backup saved")
    if first != dump(p, size, 47):
        raise RuntimeError("48 and 47 byte reads disagree")
    for addr in range(1024, size, 1024):
        if p.read(addr-16, 32) != first[addr-16:addr+16]:
            raise RuntimeError(f"Boundary mismatch at 0x{addr:04x}")
    return first


def blank_check(p):
    if p.identify(True) not in ((4, 0xb2), (4, 0xb6)) or p.enter(True) != (4, 0xb2):
        raise RuntimeError("Expected 8104, erase done, unlocked and halted")
    print("After lock refresh: 8104 status B2, unlocked")
    for chunk in (48, 47):
        if p.command(11, length=2) != b"\x5a\xa5":
            raise RuntimeError("Accumulator readback failed")
        data = dump(p, 32768, chunk)
        if data != b"\xff"*32768:
            raise RuntimeError(f"Blank check failed, non-FF count {32768-data.count(255)}")
        print(f"Blank 32768/32768, chunk={chunk}, SHA256={hashlib.sha256(data).hexdigest()}")
    if p.command(11, length=2) != b"\x5a\xa5":
        raise RuntimeError("Final accumulator check failed")


def erase_locked(p):
    if p.identify(True) != (4, 0xb6) or p.enter(True) != (4, 0xb6):
        raise RuntimeError("Refusing erase: expected locked 8104/B6")
    print("Before: 8104 B6. Issuing one chip erase.", flush=True)
    first, busy, last, polls = p.command(10, b"ERASE-F32", 4)
    print(f"Erase response {first:02X}, busy observed={busy}, status={last:02X}, poll={polls}", flush=True)
    if last == 255 or not last & 0x80:
        raise RuntimeError("Erase completion not confirmed")
    time.sleep(0.05)
    blank_check(p)


def flash_read(p, address, length):
    for attempt in range(4):
        try:
            if attempt:
                p.command(3)
                time.sleep(0.5)
                if p.enter(True) != (4, 0xb2):
                    raise RuntimeError("Could not confirm unlocked GU440")
                if p.command(11, length=2) != bytes([90, 165]):
                    raise RuntimeError("Accumulator test failed")
            time.sleep(0.003)
            return p.read(address, length)
        except RuntimeError as exc:
            if attempt == 3 or not str(exc).startswith(("Debug locked", "No stable CC2510", "Invalid CC debug status")):
                raise
            print(f"{exc}. Checking ID again before retry.", flush=True)


def flash_dump(p, chunk):
    return b"".join(flash_read(p, a, min(chunk, 32768-a)) for a in range(0,32768,chunk))


def flash(p, image, replace=False):
    if not 3 <= len(image) <= 31*1024 or image[0] != 2:
        raise ValueError("Expected raw F32 application starting with LJMP, max 31 KiB")
    if p.command(11, length=2) != bytes([90, 165]):
        raise RuntimeError("Accumulator test failed")
    expected = image.ljust(32768, b"\xff")
    original = flash_dump(p, 48)
    if original[-1024:] != expected[-1024:]:
        raise RuntimeError("Reserved last page is not blank")
    pages = []
    for a in range(30*1024, -1, -1024):
        old, new = original[a:a+1024], expected[a:a+1024]
        if old == new:
            continue
        erase = old != b"\xff"*1024
        if erase and not replace:
            raise RuntimeError(f"Page {a//1024} occupied, use --replace for an update")
        pages.append((a, new, erase))
    for a, data, erase in pages:
        print(f"Page {a//1024} erase={erase}", flush=True)
        for i in range(0, 1024, 48):
            p.command(12, i.to_bytes(2, "big") + data[i:i+48])
        p.command(13, bytes([a//1024, erase]) + b"WRITE")
        for i in range(0, 1024, 47):
            part = data[i:i+47]
            actual = flash_read(p, a+i, len(part))
            if actual != part:
                raise RuntimeError(f"Mismatch near {a+i:04x}: {actual.hex()} expected {part.hex()}")
    if flash_dump(p, 43) != expected:
        raise RuntimeError("Full verification failed")
    print("Verified 32768 bytes SHA256", hashlib.sha256(expected).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("info", help="Check probe only")
    commands.add_parser("sync", help="Set GU440 clock from PC local time").add_argument(
        "--drive-reset", required=True, action="store_true")
    write = commands.add_parser("flash", help="CC2510F32 GU440 raw application, verify and reset")
    write.add_argument("file", type=Path)
    write.add_argument("--replace", action="store_true", help="Erase changed nonblank application pages")
    write.add_argument("--drive-reset", required=True, action="store_true")
    commands.add_parser("report", help="Reset and read retained GU440 diagnostics").add_argument(
        "--drive-reset", required=True, action="store_true")
    erase = commands.add_parser("erase", help="Irreversibly erase locked GU440 only")
    erase.add_argument("--confirm", required=True, choices=["ERASE-F32"])
    for cmd in (erase, commands.add_parser("blank")):
        cmd.add_argument("--drive-reset", required=True, action="store_true")
    check = commands.add_parser("probe", help="One reset and one ID or status command, no HALT")
    check.add_argument("--drive-reset", action="store_true", help="Only for compatible unshared 3.3 V reset")
    check.add_argument("--wait8", action="store_true", help="Experimental AN118 comparison")
    check.add_argument("--status", action="store_true")
    check.add_argument("--normal-drive", action="store_true")
    commands.add_parser("diag", help="Sample DD/DC with weak pulls during reset, then read raw ID")
    commands.add_parser("trace", help="Compare pin levels after normal and debug reset")
    commands.add_parser("capture", help="Measure two DC pulses at the probe using RMT")
    ident = commands.add_parser("id", help="Read ID and status twice without HALT")
    ident.add_argument("--drive-reset", action="store_true",
                       help="GU440 only: actively release a dedicated 3.3 V RESET_N")
    commands.add_parser("step", help="Execute one instruction at reset and print PC")
    for name in ("backup", "verify"):
        cmd = commands.add_parser(name)
        cmd.add_argument("file", type=Path)
        cmd.add_argument("--kib", required=True, type=int, choices=(8, 16, 32))
        cmd.add_argument("--drive-reset", action="store_true")
    args = parser.parse_args()
    if args.action == "backup" and args.file.exists():
        parser.error("Backup already exists")
    if args.action == "verify":
        expected = args.file.read_bytes()
        if len(expected) != args.kib * 1024:
            parser.error("Expected a full main Flash image for the selected capacity")
    with connect() as p:
        print("CC Debug v1: GPIO16 DD, GPIO17 DC, GPIO6 RESET_N")
        if args.action == "info":
            return
        if args.action == "probe":
            mode = args.drive_reset | (args.wait8 << 1) | (args.status << 2) | (args.normal_drive << 3)
            r = p.command(8, bytes([mode, 5, 15]), 22)
            value = "timeout" if r[2] & 2 else r[4:5 if args.status else 6].hex()
            print(f"DC={r[0]:02b} echo={r[1]:02x} DD={r[2]&1} wait={r[3]} "
                  f"captured={r[6:6+r[3]].hex()} reply={value}")
            return
        if args.action == "capture":
            for width in (2, 5, 20, 50):
                raw = p.command(7, bytes([width]), 49)
                pulses = []
                for i in range(1, 49, 2):
                    word = int.from_bytes(raw[i:i+2], "little")
                    if not word & 0x7fff:
                        break
                    pulses.append(f"{word >> 15}:{(word & 0x7fff)/20:g}")
                print(f"{width} us requested, level:us", *pulses)
            return
        if args.action == "trace":
            for edges in (0, 2):
                samples = p.command(6, bytes([edges]), 48)
                print(f"{edges} DC edges during reset, approximately 200 us/sample")
                for bit, label in enumerate(("DD ", "DC ", "RST")):
                    print(label, "".join(str((v >> bit) & 1) for v in samples))
            return
        if args.action == "diag":
            r = p.command(5, length=12)
            print("Raw ID/rev:", r[:2].hex(), r[2:4].hex())
            print("Weak pulls 00 01 10 11 (DC DD):", *(f"{v:02b}" for v in r[4:8]))
            print("DC high readback:", *r[8:10], "DD command echo:", r[10:].hex())
            return
        if args.action == "id":
            rev, status = p.identify(args.drive_reset)
            if args.drive_reset and status == 0xb6:
                try:
                    refreshed = p.enter(True)
                    if refreshed[0] != rev:
                        raise RuntimeError("ID changed during lock refresh")
                    status = refreshed[1]
                finally:
                    p.command(3)
            print(f"CC2510 0x81 rev 0x{rev:02x} status 0x{status:02x} locked={bool(status & 4)}")
            return
        try:
            if args.action == "erase":
                return erase_locked(p)
            if args.action == "blank":
                return blank_check(p)
            rev, status = p.enter(getattr(args, "drive_reset", False))
            print(f"CC2510 0x81 rev 0x{rev:02x} status 0x{status:02x} locked={bool(status & 4)}")
            if status & 4 or status & 0x22 != 0x22:
                raise RuntimeError("Target locked or not halted")
            if args.action in ("flash", "report", "sync"):
                if (rev, status) != (4, 0xb2):
                    raise RuntimeError("Expected unlocked GU440 8104 B2")
                if args.action == "report":
                    r = p.command(14, length=32)
                    print(r.hex(" "))
                    if r[0] == 0x47:
                        rate = int.from_bytes(r[22:24], "big", signed=True)
                        print(f"Before reset: stage={r[1]:02x} uptime_mod256={r[30]} "
                              f"time={r[3]:02d}:{r[4]:02d}:{r[5]:02d} valid={r[6]} "
                              f"ntag={r[7]:02x} CC={r[16:20].hex()} flash_jedec={r[27:30].hex()} syncs={r[21]} "
                              f"period_adjust={rate*3/1664000*1e6:+.1f}ppm "
                              f"refreshes={r[14]} busy_mask={r[13]} timeout={r[15]}")
                        if r[31] & 128:
                            print(f"frame_bytes={int.from_bytes(r[24:26], 'big')} "
                                  f"ready_mask={r[31]&7} "
                                  f"wait_ready(1,2,4)={tuple(int(bool(r[31]&v)) for v in (1,2,4))}")
                    print("Reset clears current time. Use sync --drive-reset to restart.")
                    return
                if args.action == "flash":
                    flash(p, args.file.read_bytes(), args.replace)
                now = time.localtime()
                # STAGE writes only SRAM. First four bytes reserved for local date.
                days = (date(*now[:3]) - date(1970, 1, 1)).days
                p.command(12, b"\x00\x00GD" + days.to_bytes(2, "big"))
                p.command(15, bytes(now[3:6]))
                print("PC local time", time.strftime("%H:%M:%S", now))
                return
            if args.action == "step":
                print("PC=0x" + p.command(4, length=2).hex())
                return
            if args.action == "backup":
                data = checked_backup(p, args.kib*1024)
                with args.file.open("xb") as f:
                    f.write(data)
                print("SHA256", hashlib.sha256(data).hexdigest())
            else:
                if dump(p, len(expected), 43) != expected:
                    raise RuntimeError("Verify failed")
                print("Verified")
        finally:
            p.command(3)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        raise SystemExit(f"Stopped: {exc}") from exc
