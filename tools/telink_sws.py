# SPDX-License-Identifier: GPL-3.0-or-later
"""CherryDAP native SWire for TLSR8359F512ET32. See docs/ESP32S3-SWire.md."""
import argparse
from contextlib import contextmanager
import hashlib
from pathlib import Path
import time

SIZE, SECTOR, PAGE, CHUNK = 512 * 1024, 4096, 256, 48
DATA, CTRL, FIFO, DIV, CPU = 0x0C, 0x0D, 0xB3, 0xB2, 0x602
ERRORS = ("ok", "invalid packet", "DAP port busy", "RMT error", "no SWire reply",
          "bad SWire waveform", "SWS held low")


class LinkError(RuntimeError):
    pass


class Probe:
    def __init__(self, exchange):
        self.exchange = exchange
        if self.command(0, b"", 5) != b"SW\x01\x08\x30":
            raise LinkError("Expected CherryDAP SWire v1 on GPIO8")

    def command(self, op, body=b"", size=0):
        reply = self.exchange(b"\x9eSW" + bytes([op]) + body)
        if len(reply) < 2 or reply[0] != 0x9e:
            raise LinkError("Missing SWire extension or unexpected USB reply")
        if reply[1]:
            code = reply[1]
            raise LinkError(ERRORS[code] if code < len(ERRORS) else f"status {code}")
        if len(reply) != size + 2:
            raise LinkError("Incorrect SWire response length")
        return reply[2:]

    def read(self, addr, count=1):
        if not 1 <= count <= CHUNK:
            raise ValueError("read length")
        return self.command(1, addr.to_bytes(3, "big") + bytes([count]), count)

    def write(self, addr, data):
        if isinstance(data, int):
            data = bytes([data])
        if not 1 <= len(data) <= CHUNK:
            raise ValueError("write length")
        self.command(2, addr.to_bytes(3, "big") + bytes([len(data)]) + data)


@contextmanager
def connect():
    import usb.core
    import usb.util
    import libusb_package
    devices = list(usb.core.find(find_all=True, idVendor=0x0D28, idProduct=0x0204,
                                 backend=libusb_package.get_libusb1_backend()))
    if len(devices) != 1:
        raise LinkError(f"Expected one CherryDAP, found {len(devices)}")
    dev = devices[0]
    usb.util.claim_interface(dev, 0)
    try:
        def exchange(packet):
            if dev.write(0x02, packet, timeout=2000) != len(packet):
                raise LinkError("Short USB write")
            return bytes(dev.read(0x81, 64, timeout=2000))
        probe = Probe(exchange)
        try:
            yield probe
        finally:
            probe.command(3)
    finally:
        usb.util.release_interface(dev, 0)
        usb.util.dispose_resources(dev)


def identify(p):
    # Target return unit is 1 us, independent of the master's TX setting.
    for div in (24, 16, 32, 48):
        p.write(DIV, div)
        try:
            if p.read(DIV) != bytes([div]):
                continue
            ident = p.read(0x7d, 3)
            if ident == p.read(0x7d, 3) and ident[1:] not in (b"\0\0", b"\xff\xff"):
                return int.from_bytes(ident[1:], "little"), ident[0], div
        except LinkError as exc:
            if str(exc) not in ERRORS[4:6]:
                raise
    raise LinkError("No stable ID. Check power, GPIO8, pull-up and target sleep state.")


@contextmanager
def spi(p):
    # Telink MSPI FIFO mode keeps SWire's register pointer fixed.
    try:
        p.write(FIFO, 0x80)
        p.write(CTRL, 0)
        yield
    finally:
        try:
            p.write(CTRL, 1)
        finally:
            p.write(FIFO, 0)


def read_flash(p, offset, size, *, chunk=CHUNK):
    if offset < 0 or size <= 0 or offset + size > SIZE or not 1 <= chunk <= CHUNK:
        raise ValueError("Flash range")
    result = bytearray()
    while len(result) < size:
        address = offset + len(result)
        count = min(chunk, size - len(result))
        # MSPI auto-read advances one extra byte between SWire requests.
        # Reissue READ at an absolute address for every single USB block.
        with spi(p):
            p.write(DATA, b"\x03" + address.to_bytes(3, "big") + b"\0")
            p.write(CTRL, 0x0a)
            block = p.read(DATA, count)
            if len(block) != count:
                raise LinkError(f"Short read at 0x{address:x}")
            result.extend(block)
    return bytes(result)


def read_flash_reg(p, opcode, count=1):
    # Telink MSPI needs a dummy clock byte and auto-read mode (CTRL=0x0A)
    # to shift out status and JEDEC ID registers reliably.
    with spi(p):
        p.write(DATA, bytes([opcode, 0]))
        p.write(CTRL, 0x0A)
        data = p.read(DATA, count)
        if len(data) != count:
            raise LinkError(f"Short register read for 0x{opcode:02x}")
        return data


def status(p):
    return read_flash_reg(p, 0x05)[0]


def write_volatile_status(p, sr1, sr2=None):
    if p.read(CPU) != b"\x05" or status(p) & 1:
        raise LinkError("CPU not stopped or flash busy")
    with spi(p):
        p.write(DATA, 0x50)  # Volatile SR Write Enable (no NV wear)
    payload = bytes([0x01, sr1]) if sr2 is None else bytes([0x01, sr1, sr2])
    with spi(p):
        p.write(DATA, payload)
    deadline = time.monotonic() + 1
    while status(p) & 1:
        if time.monotonic() > deadline:
            raise LinkError("Flash status write timeout")
        time.sleep(0.005)
    actual_sr1 = status(p)
    if (actual_sr1 & ~0x02) != (sr1 & ~0x02):
        raise LinkError(f"Flash SR1 mismatch: wrote 0x{sr1:02x}, read 0x{actual_sr1:02x}")
    if sr2 is not None:
        actual_sr2 = read_flash_reg(p, 0x35)[0]
        if actual_sr2 != sr2:
            raise LinkError(f"Flash SR2 mismatch: wrote 0x{sr2:02x}, read 0x{actual_sr2:02x}")


@contextmanager
def unlocked_flash(p, enabled):
    orig_sr1 = status(p)
    mid = read_flash_reg(p, 0x9F, 3)
    if not (orig_sr1 & 0x7C):
        yield
        return
    if not enabled:
        raise LinkError(
            f"Flash write protection is active (SR1=0x{orig_sr1:02x}, JEDEC={mid.hex()}). "
            "Re-run with --unlock-protect to temporarily clear BP bits and restore them."
        )
    if orig_sr1 & 0x01:
        raise LinkError("Flash busy before status unlock")
    orig_sr1 &= ~0x02  # Ignore transient WEL bit when restoring
    # Puya parts (JEDEC manufacturer 0x85) use a 16-bit status register; preserve SR2.
    sr2 = read_flash_reg(p, 0x35)[0] if mid[0] == 0x85 else None
    target_sr1 = orig_sr1 & ~0x7C
    write_volatile_status(p, target_sr1, sr2)
    print(f"Volatile unlock: SR1 0x{orig_sr1:02x} -> 0x{target_sr1:02x} (JEDEC {mid.hex()})", flush=True)
    body_exc = None
    try:
        yield
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        try:
            write_volatile_status(p, orig_sr1, sr2)
            print(f"Restored flash SR1=0x{orig_sr1:02x}", flush=True)
        except BaseException as restore_exc:
            if body_exc is None:
                raise
            print(
                f"WARNING: failed to restore flash SR1=0x{orig_sr1:02x}: {restore_exc}",
                flush=True,
            )


def change(p, opcode, address, data=b""):
    if p.read(CPU) != b"\x05" or status(p) & 1:
        raise LinkError("CPU not stopped or flash busy")
    with spi(p):
        p.write(DATA, 6)
    if status(p) & 3 != 2:
        raise LinkError("Write enable failed")
    with spi(p):
        p.write(DATA, bytes([opcode]) + address.to_bytes(3, "big"))
        for i in range(0, len(data), CHUNK):
            p.write(DATA, data[i:i+CHUNK])
    deadline = time.monotonic() + 3
    while status(p) & 1:
        if time.monotonic() > deadline:
            raise LinkError("Flash busy timeout")
        time.sleep(0.005)


def validate_dump(data):
    if len(data) != SIZE or len(set(data)) < 3:
        raise ValueError("Expected non-uniform 512 KiB flash contents")
    if any(data[:n] * (SIZE // n) == data for n in (4096, 65536, 131072, 262144)):
        raise ValueError("Repeated flash contents, check address wrap")
    # Earlier captures restarted READ once per sector. After 83 USB blocks
    # the following sector appeared 83 bytes early. Compare only sampled bytes.
    tail = {i + i // 48 - SECTOR: i for i in range(4013, SECTOR)}
    pairs = [(i, tail[i+i//48]) for i in range(85) if i+i//48 in tail]
    matches = 0
    for addr in range(0, SIZE, SECTOR):
        if len(set(data[addr:addr+80])) >= 5 and all(
                data[addr+j] == data[addr-SECTOR+k] for j, k in pairs):
            matches += 1
    if matches >= 2:
        raise ValueError(f"Legacy 48/49 read error at {matches} boundaries. Do not restore.")


def checked_backup(p):
    first = read_flash(p, 0, SIZE)
    validate_dump(first)
    second = read_flash(p, 0, SIZE, chunk=47)
    if first != second:
        addr = next(i for i in range(SIZE) if first[i] != second[i])
        raise LinkError(f"Different block sizes disagree at 0x{addr:x}")
    for addr in range(SECTOR, SIZE, SECTOR):
        if read_flash(p, addr-19, 41) != first[addr-19:addr+22]:
            raise LinkError(f"Sector boundary mismatch at 0x{addr:x}")
    return first


def program(p, offset, image, backup):
    validate_dump(backup)
    if offset < 0 or not image or offset + len(image) > SIZE:
        raise ValueError("Empty or out-of-range image")
    if len(image) == SIZE:
        validate_dump(image)
    start = offset // SECTOR * SECTOR
    end = (offset + len(image) + SECTOR - 1) // SECTOR * SECTOR
    if read_flash(p, start, end-start) != backup[start:end]:
        raise LinkError("Current sectors differ from backup. No erase performed.")
    target = bytearray(backup)
    target[offset:offset+len(image)] = image
    for addr in range(start, end, SECTOR):
        sector = target[addr:addr+SECTOR]
        if sector == backup[addr:addr+SECTOR]:
            continue
        print(f"Updating 0x{addr:06x}", flush=True)
        change(p, 0x20, addr)
        if read_flash(p, addr, SECTOR) != b"\xff" * SECTOR:
            raise LinkError(f"Erase failed at 0x{addr:x}")
        for i in range(0, SECTOR, PAGE):
            page = sector[i:i+PAGE]
            if page != b"\xff" * PAGE:
                change(p, 2, addr+i, page)
        if read_flash(p, addr, SECTOR) != sector:
            raise LinkError(f"Verify failed at 0x{addr:x}")


def number(s):
    return int(s, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="GPIO6 open-drain reset and CPU stop")
    parser.add_argument("--ticks", type=int, default=40, choices=range(20,101), metavar="20..100",
                        help="TX unit in 50 ns ticks for --reset and diagnose")
    parser.add_argument("--activate-ms", type=int, choices=range(1, 10001), metavar="1..10000",
                        help="send CPU stop repeatedly while manually resetting target")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("info")
    commands.add_parser("diagnose")
    commands.add_parser("restart")
    commands.add_parser("loopback", help="GPIO8 must be disconnected")
    commands.add_parser("id")
    commands.add_parser("backup").add_argument("file", type=Path)
    for name in ("verify", "flash"):
        cmd = commands.add_parser(name)
        cmd.add_argument("file", type=Path)
        cmd.add_argument("--offset", type=number, default=0)
        if name == "flash":
            cmd.add_argument("--backup", required=True, type=Path)
            cmd.add_argument("--expect-id", required=True, type=number)
            cmd.add_argument("--unlock-protect", action="store_true",
                             help="temporarily clear volatile BP write-protect bits and restore after flashing")
    args = parser.parse_args()
    if args.reset and args.action in ("info", "diagnose", "loopback", "restart"):
        parser.error("--reset is for id, backup, verify or flash")
    if args.action in ("flash", "verify"):
        image = args.file.read_bytes()
        if not image or args.offset < 0 or args.offset + len(image) > SIZE:
            parser.error("Invalid image range")
    if args.action == "flash":
        backup = args.backup.read_bytes()
        validate_dump(backup)
        if len(image) == SIZE:
            validate_dump(image)
    if args.action == "backup" and args.file.exists():
        parser.error("Backup file already exists")
    with connect() as p:
        print("CherryDAP SWire v1, GPIO8")
        if args.action == "info":
            return
        if args.action == "diagnose":
            d = p.command(5, bytes([0, args.ticks]), 8)
            print(f"nRST={d[0]} SWS={d[1]}->{d[6]} low={int.from_bytes(d[4:6], 'little')*50} ns")
            return
        if args.reset or args.action == "restart":
            restart = args.action == "restart"
            d = p.command(5, bytes([2 if restart else 1, args.ticks]), 8)
            print(f"nRST={d[0]}->{d[2]}->{d[4]} SWS={d[1]}->{d[3]}->{d[6]} stop packets={d[5]}")
            if d[2] or not d[4]:
                raise LinkError("Check GPIO6 reset wiring")
            if restart:
                return
        if args.action == "loopback":
            if p.command(4, size=4) != bytes([0, 85, 170, 255]):
                raise LinkError("Loopback mismatch")
            print("GPIO8 RMT loopback OK")
            return
        if args.activate_ms:
            print("Reset target now", flush=True)
            until = time.monotonic() + args.activate_ms / 1000
            while time.monotonic() < until:
                p.write(CPU, 5)
        chip, rev, div = identify(p)
        print(f"Chip ID 0x{chip:04x}, rev 0x{rev:02x}, divider {div}")
        if args.action == "id":
            return
        if args.action == "flash" and chip != args.expect_id:
            raise LinkError("Unexpected chip ID")
        p.write(CPU, 5)
        if p.read(CPU) != b"\x05":
            raise LinkError("CPU stop not confirmed")
        if args.action == "backup":
            data = checked_backup(p)
            with args.file.open("xb") as dest:
                dest.write(data)
            print("SHA256", hashlib.sha256(data).hexdigest())
        elif args.action == "verify":
            if read_flash(p, args.offset, len(image)) != image:
                raise LinkError("Verify failed")
        else:
            with unlocked_flash(p, args.unlock_protect):
                program(p, args.offset, image, backup)
        print("Verified. Use python tools/telink_sws.py restart or power-cycle the target to resume.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        raise SystemExit(f"Stopped: {exc}") from exc
