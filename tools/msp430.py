# SPDX-License-Identifier: GPL-3.0-or-later
"""MSP430 Spy-Bi-Wire + ROM BSL host tool for the ESP32-S3 CherryDAP."""
from __future__ import annotations

import argparse
import csv
import hashlib
import re
import struct
import sys
import time
from datetime import datetime, timezone
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

VID = 0x0D28
PID = 0x0204
PRODUCT = "CherryUSB CMSIS-DAP"
DAP_OUT_EP = 0x02
DAP_IN_EP = 0x81
USB_TIMEOUT_MS = 5000

VENDOR = 0x9C
MAGIC = b"\x9cMS"
PROTOCOL_VERSION = 2
GPIO_NRST = 11
GPIO_TEST = 12
UART_TX = 4
UART_RX = 5
MAX_XFER = 48

OP_INFO = 0
OP_ENTER = 1
OP_LEAVE = 2
OP_READ = 3
OP_ERASE_MAIN = 4
OP_ERASE_SEGMENT = 5
OP_WRITE_FLASH = 6
OP_BSL_ENTRY = 7
OP_RESET = 8
OP_FLASH_BEGIN = 9
OP_FLASH_END = 10
OP_INFO_ERASE = 11
OP_INFO_WRITE = 12

INFO_START = 0x1000
INFO_END = 0x1100
INFO_SIZE = INFO_END - INFO_START
INFO_RW_START = 0x1000
INFO_RW_END = 0x10C0
INFO_SEGMENT_SIZE = 64
INFO_SEGMENTS = (0x1000, 0x1040, 0x1080)       # InfoD, InfoC, InfoB
FACTORY_INFO_SEGMENTS = (0x1000, 0x1040)        # factory data seen on G2755
CONFIG_INFO_SEGMENT = 0x1080                    # blank InfoB on G2755, used for node ID
INFO_A_START = 0x10C0
INFO_A_END = 0x1100
INFO_A_SIZE = INFO_A_END - INFO_A_START
MAIN_SEGMENT_SIZE = 512
NODE_ID_MAGIC = b"CDID"
NODE_ID_VERSION = 1
NODE_ID_MAX = 32
FCTL3_ADDR = 0x012C
FCTL3_LOCK = 0x0010
FCTL3_LOCKA = 0x0040

ERRORS = (
    "OK",
    "Malformed packet",
    "Another DAP port is active",
    "No MSP430 JTAG ID (check power, SBW wiring and reset)",
    "JTAG fuse is blown",
    "No active MSP430 SBW session",
    "Unsupported MSP430 device",
    "Invalid or protected address",
    "InfoA LOCKA is not set; refusing flash operation",
    "CPU synchronization timeout",
    "JTAG ID or hardware check failed",
)

BSL_SYNC = 0x80
BSL_ACK = 0x90
BSL_NAK = 0xA0
BSL_MAX_BLOCK = 250


@dataclass(frozen=True)
class Target:
    family: str
    main_start: int
    main_size: int
    fast_flash: bool

    @property
    def main_end(self) -> int:
        return self.main_start + self.main_size


# TI SLAU319AF Table 5-7: G2xx5 and G2xx3 report these chip IDs, shared by
# several flash/RAM variants. The PCB silkscreen decides the actual part.
TARGETS = {
    0x2955: Target("MSP430G2x55 family (G2755/G2855/G2955 share ID 0x2955)",
                   0x8000, 32768, True),
    0x2553: Target("MSP430G2xx3 family (G2553 and siblings share ID 0x2553)",
                   0xC000, 16384, False),
}
BSL_TARGETS = {"g2755": TARGETS[0x2955], "g2553": TARGETS[0x2553]}


class ProtocolError(RuntimeError):
    pass


def _hex(value: int) -> str:
    return f"0x{value:04x}"


def in_info_a(address: int, length: int) -> bool:
    return length > 0 and address < INFO_A_END and address + length > INFO_A_START


def validate_read_args(address: int, length: int, limit: int | None = None) -> None:
    if not isinstance(address, int) or not isinstance(length, int):
        raise ValueError("address and length must be integers")
    if address < 0 or address > 0xFFFF or length <= 0:
        raise ValueError("invalid read range or length")
    if limit is not None and length > limit:
        raise ValueError(f"read length exceeds the single-command limit of {limit}")
    if (address & 1) or (length & 1):
        raise ValueError("MSP430 reads must use an even address and even length")
    if address + length > 0x10000:
        raise ValueError("read range exceeds the 16-bit address space")


def validate_main_range(target: Target, address: int, length: int) -> None:
    if length <= 0 or (address & 1) or (length & 1):
        raise ValueError("flash operations need a non-empty even range")
    if address < target.main_start or address >= target.main_end:
        raise ValueError(f"address {_hex(address)} is outside main Flash "
                         f"{_hex(target.main_start)}..{_hex(target.main_end - 1)}")
    if address + length > target.main_end:
        raise ValueError("flash range crosses the end of main Flash")
    if in_info_a(address, length):
        raise ValueError(f"InfoA ({_hex(INFO_A_START)}..{_hex(INFO_A_END - 1)}) is read-only protected")


def validate_segment(target: Target, address: int) -> None:
    if address < target.main_start or address >= target.main_end:
        raise ValueError("erase-segment address is outside main Flash")
    if (address - target.main_start) % MAIN_SEGMENT_SIZE:
        raise ValueError("erase-segment address must be 512-byte aligned within main Flash")


def validate_info_segment(address: int) -> None:
    if address not in INFO_SEGMENTS:
        raise ValueError(
            f"Info segment must be one of {', '.join(_hex(x) for x in INFO_SEGMENTS)}; "
            f"InfoA {_hex(INFO_A_START)}..{_hex(INFO_A_END - 1)} is never writable")


def validate_info_span(address: int, length: int) -> None:
    if length <= 0 or length > INFO_SEGMENT_SIZE or (address & 1) or (length & 1):
        raise ValueError("Info writes need a non-empty even range within one 64-byte segment")
    if address < INFO_RW_START or address + length > INFO_RW_END:
        raise ValueError("Info range must stay inside InfoD-C-B 0x1000..0x10bf")
    first = (address - INFO_START) // INFO_SEGMENT_SIZE
    last = (address + length - 1 - INFO_START) // INFO_SEGMENT_SIZE
    if first != last:
        raise ValueError("Info write range must not cross a 64-byte segment boundary")


def validate_info_range(address: int, length: int) -> None:
    if length > MAX_XFER:
        raise ValueError("single Info write command is limited to 48 bytes")
    validate_info_span(address, length)


@dataclass(frozen=True)
class EnterResult:
    jtag_id: int
    flags: int
    device_id: int

    @property
    def fuse_blown(self) -> bool:
        return bool(self.flags & 0x01)

    @property
    def supported(self) -> bool:
        return bool(self.flags & 0x02)

    @property
    def session_active(self) -> bool:
        return bool(self.flags & 0x04)


@dataclass(frozen=True)
class Fctl3:
    raw: int

    @property
    def fail(self) -> bool:
        return bool(self.raw & 0x0080)

    @property
    def locka(self) -> bool:
        return bool(self.raw & FCTL3_LOCKA)

    @property
    def lock(self) -> bool:
        return bool(self.raw & FCTL3_LOCK)

    @property
    def busy(self) -> bool:
        return bool(self.raw & 0x0001)


def parse_fctl3(raw: int) -> Fctl3:
    return Fctl3(raw & 0xFFFF)


@dataclass(frozen=True)
class FlashSegment:
    address: int
    data: bytes

    @property
    def end(self) -> int:
        return self.address + len(self.data)


@dataclass(frozen=True)
class FlashImage:
    segments: tuple[FlashSegment, ...]

    @property
    def size(self) -> int:
        return sum(len(seg.data) for seg in self.segments)

    @property
    def start(self) -> int:
        return self.segments[0].address

    @property
    def end(self) -> int:
        return self.segments[-1].end


@dataclass(frozen=True)
class UpdatePlan:
    mode: str
    desired: bytes
    changed: tuple[tuple[int, bytes], ...]

    @property
    def has_changes(self) -> bool:
        return bool(self.changed)

    @property
    def changed_bytes(self) -> int:
        return len(self.changed) * MAIN_SEGMENT_SIZE


def make_flash_image(chunks) -> FlashImage:
    memory: dict[int, int] = {}
    for base, data in chunks:
        data = bytes(data)
        for i, byte in enumerate(data):
            address = base + i
            if address < 0 or address > 0xFFFF:
                raise ValueError(f"image address {address:#x} is outside MSP430 16-bit Flash")
            if address in memory:
                raise ValueError(f"overlapping image data at {_hex(address)}")
            memory[address] = byte
    if not memory:
        raise ValueError("image contains no data")
    addresses = sorted(memory)
    segments: list[FlashSegment] = []
    start = addresses[0]
    current = bytearray((memory[start],))
    previous = start
    for address in addresses[1:]:
        if address == previous + 1:
            current.append(memory[address])
        else:
            segments.append(FlashSegment(start, bytes(current)))
            start = address
            current = bytearray((memory[address],))
        previous = address
    segments.append(FlashSegment(start, bytes(current)))
    return FlashImage(tuple(segments))


def parse_intel_hex(raw: bytes) -> FlashImage:
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("Intel HEX must be ASCII") from exc
    chunks: list[tuple[int, bytes]] = []
    base = 0
    eof = False
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        if eof:
            raise ValueError(f"Intel HEX line {lineno}: data after EOF record")
        if not line.startswith(":") or len(line) < 11:
            raise ValueError(f"Intel HEX line {lineno}: malformed record")
        try:
            record = bytes.fromhex(line[1:])
        except ValueError as exc:
            raise ValueError(f"Intel HEX line {lineno}: non-hex digits") from exc
        if len(record) < 5 or len(record) != 5 + record[0]:
            raise ValueError(f"Intel HEX line {lineno}: byte-count mismatch")
        if sum(record) & 0xFF:
            raise ValueError(f"Intel HEX line {lineno}: checksum mismatch")
        offset = (record[1] << 8) | record[2]
        record_type = record[3]
        payload = record[4:-1]
        if record_type == 0x00:
            if payload:
                chunks.append((base + offset, payload))
        elif record_type == 0x01:
            if payload:
                raise ValueError(f"Intel HEX line {lineno}: EOF record must be empty")
            eof = True
        elif record_type == 0x02:
            if len(payload) != 2:
                raise ValueError(f"Intel HEX line {lineno}: extended segment address must be 2 bytes")
            base = int.from_bytes(payload, "big") << 4
        elif record_type == 0x04:
            if len(payload) != 2:
                raise ValueError(f"Intel HEX line {lineno}: extended linear address must be 2 bytes")
            base = int.from_bytes(payload, "big") << 16
        elif record_type in (0x03, 0x05):
            if len(payload) != 4:
                raise ValueError(f"Intel HEX line {lineno}: start address must be 4 bytes")
        else:
            raise ValueError(f"Intel HEX line {lineno}: unsupported record type 0x{record_type:02x}")
    if not eof:
        raise ValueError("Intel HEX is missing EOF record")
    return make_flash_image(chunks)


def parse_ti_txt(raw: bytes) -> FlashImage:
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("TI-TXT must be ASCII") from exc
    chunks: list[tuple[int, bytes]] = []
    current: int | None = None
    eof = False
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        if eof:
            raise ValueError(f"TI-TXT line {lineno}: data after q terminator")
        if line[0] == "@":
            try:
                current = int(line[1:], 16)
            except ValueError as exc:
                raise ValueError(f"TI-TXT line {lineno}: invalid address") from exc
            if not 0 <= current <= 0xFFFF:
                raise ValueError(f"TI-TXT line {lineno}: address is outside 16-bit Flash")
            continue
        if line.lower() == "q":
            eof = True
            continue
        if current is None:
            raise ValueError(f"TI-TXT line {lineno}: data before @address")
        tokens = line.split()
        if not all(re.fullmatch(r"[0-9A-Fa-f]+", token) for token in tokens):
            raise ValueError(f"TI-TXT line {lineno}: invalid data token")
        try:
            data = bytes.fromhex("".join(tokens))
        except ValueError as exc:
            raise ValueError(f"TI-TXT line {lineno}: odd hex digit count") from exc
        chunks.append((current, data))
        current += len(data)
    if not eof:
        raise ValueError("TI-TXT is missing q terminator")
    return make_flash_image(chunks)


def parse_elf_image(raw: bytes) -> FlashImage:
    if len(raw) < 52 or raw[:4] != b"\x7fELF":
        raise ValueError("not an ELF file")
    if raw[4] != 1 or raw[5] != 1:
        raise ValueError("only little-endian 32-bit ELF (MSP430) is supported")
    e_type, e_machine = struct.unpack_from("<HH", raw, 16)
    if e_type != 2:
        raise ValueError("only linked ET_EXEC ELF images are supported")
    if e_machine != 105:
        raise ValueError(f"ELF machine {e_machine} is not EM_MSP430 (105)")
    e_phoff, e_shoff = struct.unpack_from("<II", raw, 28)
    e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum = struct.unpack_from("<HHHHH", raw, 40)
    if e_ehsize != 52:
        raise ValueError("unexpected ELF header size")
    chunks: list[tuple[int, bytes]] = []
    if e_phoff and e_phnum:
        if e_phentsize < 32:
            raise ValueError("invalid ELF program-header entry size")
        for index in range(e_phnum):
            off = e_phoff + index * e_phentsize
            if off + 32 > len(raw):
                raise ValueError("ELF program header is truncated")
            p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz = struct.unpack_from("<IIIIII", raw, off)
            if p_type != 1 or p_filesz == 0:
                continue
            if p_filesz > p_memsz:
                raise ValueError("ELF PT_LOAD filesz exceeds memsz")
            if p_offset + p_filesz > len(raw):
                raise ValueError("ELF PT_LOAD data is truncated")
            chunks.append((p_paddr, raw[p_offset:p_offset + p_filesz]))
    if not chunks and e_shoff and e_shnum:
        if e_shentsize < 40:
            raise ValueError("invalid ELF section-header entry size")
        for index in range(e_shnum):
            off = e_shoff + index * e_shentsize
            if off + 40 > len(raw):
                raise ValueError("ELF section header is truncated")
            sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from("<IIIIII", raw, off)
            if not (sh_flags & 0x2) or sh_type == 8 or sh_size == 0:
                continue
            if sh_offset + sh_size > len(raw):
                raise ValueError("ELF section data is truncated")
            chunks.append((sh_addr, raw[sh_offset:sh_offset + sh_size]))
    if not chunks:
        raise ValueError("ELF contains no loadable Flash data")
    return make_flash_image(chunks)


def validate_image_for_target(image: FlashImage, target: Target) -> None:
    for seg in image.segments:
        if seg.address < target.main_start or seg.end > target.main_end:
            raise ValueError(
                f"image segment {_hex(seg.address)}..{_hex(seg.end - 1)} is outside main Flash "
                f"{_hex(target.main_start)}..{_hex(target.main_end - 1)}")


def is_full_image(image: FlashImage, target: Target) -> bool:
    return (len(image.segments) == 1 and image.segments[0].address == target.main_start and
            len(image.segments[0].data) == target.main_size)


def load_image_file(path: Path, target: Target, raw_address: int | None = None) -> FlashImage:
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix == ".bin":
        if raw_address is None:
            if len(raw) != target.main_size:
                raise ValueError(
                    f"Raw binary is {len(raw)} bytes, not the full {target.main_size}-byte main Flash; "
                    "pass --address for a partial binary image")
            base = target.main_start
        else:
            base = raw_address
        image = make_flash_image([(base, raw)])
    else:
        if raw_address is not None:
            raise ValueError("--address is only valid for raw .bin images")
        if suffix in (".hex", ".ihex", ".ihx"):
            image = parse_intel_hex(raw)
        elif suffix in (".txt", ".titxt"):
            image = parse_ti_txt(raw)
        elif suffix == ".elf":
            image = parse_elf_image(raw)
        else:
            stripped = raw.lstrip()
            if raw.startswith(b"\x7fELF"):
                image = parse_elf_image(raw)
            elif stripped.startswith(b":"):
                image = parse_intel_hex(raw)
            elif stripped.startswith(b"@") or stripped.lower().startswith(b"q"):
                image = parse_ti_txt(raw)
            else:
                raise ValueError("unknown image format; use .bin, .hex, .txt or .elf")
    validate_image_for_target(image, target)
    return image


def overlay_image(current: bytes, target: Target, image: FlashImage) -> bytes:
    if len(current) != target.main_size:
        raise ValueError("current main Flash image size mismatch")
    validate_image_for_target(image, target)
    desired = bytearray(current)
    for seg in image.segments:
        rel = seg.address - target.main_start
        desired[rel:rel + len(seg.data)] = seg.data
    return bytes(desired)


def build_update_plan(target: Target, current: bytes, image: FlashImage,
                      force_full: bool = False, force_incremental: bool = False) -> UpdatePlan:
    if force_full and force_incremental:
        raise ValueError("--full-erase and --incremental are mutually exclusive")
    if force_full and not is_full_image(image, target):
        raise ValueError("--full-erase requires a complete image covering all main Flash")
    full_mode = force_full or (is_full_image(image, target) and not force_incremental)
    desired = overlay_image(current, target, image)
    changed: list[tuple[int, bytes]] = []
    for offset in range(0, target.main_size, MAIN_SEGMENT_SIZE):
        block = desired[offset:offset + MAIN_SEGMENT_SIZE]
        if block != current[offset:offset + MAIN_SEGMENT_SIZE]:
            changed.append((target.main_start + offset, block))
    # Write the reset-vector segment last, leaving all code/vector data final
    # before the last segment is committed.
    reset_segment = target.main_end - MAIN_SEGMENT_SIZE
    changed.sort(key=lambda item: (item[0] == reset_segment, item[0]))
    mode = "full-erase" if full_mode else "incremental"
    if not changed:
        mode = "up-to-date"
    return UpdatePlan(mode, desired, tuple(changed))


def image_digest(image_or_desired: FlashImage | bytes,
                 target: Target | None = None) -> str:
    digest = hashlib.sha256()
    if isinstance(image_or_desired, FlashImage):
        digest.update(b"flash-image-v1\x00")
        for seg in image_or_desired.segments:
            digest.update(struct.pack("<HH", seg.address, len(seg.data)))
            digest.update(seg.data)
    else:
        digest.update(bytes(image_or_desired))
    return digest.hexdigest()


def read_image_slice(probe, address: int, length: int) -> bytes:
    if length <= 0 or address < 0 or address + length > 0x10000:
        raise ValueError("invalid image read range")
    start = address & ~1
    end = (address + length + 1) & ~1
    if end > 0x10000:
        end = 0x10000
    data = probe.read_memory(start, end - start)
    offset = address - start
    result = data[offset:offset + length]
    if len(result) != length:
        raise RuntimeError("short read while extracting image slice")
    return result


def describe_image(image: FlashImage, target: Target) -> str:
    if is_full_image(image, target):
        return f"full {len(image.segments[0].data)} B at {_hex(image.start)}"
    return (f"{image.size} B in {len(image.segments)} segment(s) "
            f"{_hex(image.start)}..{_hex(image.end - 1)} sha256={image_digest(image)}")


class Probe:
    """Direct 0x9C vendor protocol client. No target changes happen until enter()."""

    def __init__(self, exchange):
        self.exchange = exchange
        r = bytes(exchange(MAGIC + bytes((OP_INFO,))))
        if len(r) < 8 or r[0] != VENDOR:
            raise ProtocolError("CherryDAP has no MSP430 extension (0x9C)")
        if r[1] != 0:
            raise ProtocolError(f"MSP430 INFO failed: {ERRORS[r[1]] if r[1] < len(ERRORS) else r[1]}")
        version, nr, test, tx, rx, max_xfer = r[2:8]
        if (version < PROTOCOL_VERSION or (nr, test) != (GPIO_NRST, GPIO_TEST) or
                (tx, rx) != (UART_TX, UART_RX) or max_xfer < MAX_XFER):
            raise ProtocolError(
                f"Unsupported MSP430 firmware: protocol={version}, pins={nr}/{test}, "
                f"uart={tx}/{rx}, max_xfer={max_xfer}")

    def _raw(self, packet: bytes) -> bytes:
        r = bytes(self.exchange(packet))
        if len(r) < 2 or r[0] != VENDOR:
            raise ProtocolError("Missing MSP430 vendor response")
        return r

    def _command(self, opcode: int, args: bytes = b"", data_len: int = 0) -> bytes:
        r = self._raw(MAGIC + bytes((opcode,)) + bytes(args))
        status = r[1]
        if status != 0:
            reason = ERRORS[status] if status < len(ERRORS) else f"Unknown status {status}"
            extra = f", args={bytes(args)[:3].hex()}"
            raise ProtocolError(f"{reason} (opcode={opcode}{extra})")
        if len(r) != 2 + data_len:
            raise ProtocolError(f"Unexpected response length {len(r)} (expected {2 + data_len})")
        return r[2:]

    def enter(self) -> EnterResult:
        r = self._command(OP_ENTER, data_len=4)
        return EnterResult(r[0], r[1], (r[2] << 8) | r[3])

    def leave(self) -> None:
        self._command(OP_LEAVE)

    def read_memory(self, address: int, length: int) -> bytes:
        validate_read_args(address, length)
        result = bytearray()
        offset = 0
        while offset < length:
            count = min(MAX_XFER, length - offset)
            addr = address + offset
            args = bytes((addr & 0xFF, addr >> 8, count))
            result.extend(self._command(OP_READ, args, data_len=count))
            offset += count
        return bytes(result)

    def read_u16(self, address: int) -> int:
        return int.from_bytes(self.read_memory(address, 2), "little")

    def erase_main(self) -> None:
        self._command(OP_ERASE_MAIN)

    def erase_segment(self, target: Target, address: int) -> None:
        validate_segment(target, address)
        self._command(OP_ERASE_SEGMENT, bytes((address & 0xFF, address >> 8)))

    def write_flash(self, target: Target, address: int, data: bytes) -> None:
        validate_main_range(target, address, len(data))
        offset = 0
        while offset < len(data):
            count = min(MAX_XFER, len(data) - offset)
            if count & 1:
                count -= 1
                if count <= 0:
                    raise ValueError("internal chunk error")
            addr = address + offset
            args = bytes((addr & 0xFF, addr >> 8, count)) + data[offset:offset + count]
            self._command(OP_WRITE_FLASH, args)
            offset += count

    def bsl_entry(self) -> None:
        self._command(OP_BSL_ENTRY)

    def reset_target(self) -> None:
        self._command(OP_RESET)

    def flash_begin(self) -> None:
        self._command(OP_FLASH_BEGIN)

    def flash_end(self) -> None:
        self._command(OP_FLASH_END)

    def info_erase(self, address: int) -> None:
        validate_info_segment(address)
        self._command(OP_INFO_ERASE, bytes((address & 0xFF, address >> 8)))

    def info_write(self, address: int, data: bytes) -> None:
        validate_info_span(address, len(data))
        offset = 0
        while offset < len(data):
            count = min(MAX_XFER, len(data) - offset)
            if count & 1:
                count -= 1
                if count <= 0:
                    raise ValueError("internal info chunk error")
            addr = address + offset
            args = bytes((addr & 0xFF, addr >> 8, count)) + data[offset:offset + count]
            self._command(OP_INFO_WRITE, args)
            offset += count


def _get_usb_string(dev, index: int) -> str:
    if not index:
        return ""
    import usb.util
    try:
        return usb.util.get_string(dev, index, 0x0409) or ""
    except Exception:
        return ""


@contextmanager
def connect(serial: str | None = None):
    """Bind only CherryUSB CMSIS-DAP; never select an unrelated CMSIS-DAP."""
    import libusb_package
    import usb.core
    import usb.util

    backend = libusb_package.get_libusb1_backend()
    product_candidates = []
    # Windows libusb can briefly fail product-string lookups immediately after
    # the previous process releases the interface. Retry enumeration instead
    # of misreporting a connected CherryDAP as missing.
    for attempt in range(6):
        product_candidates = []
        for dev in usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=backend):
            product = _get_usb_string(dev, dev.iProduct)
            if product == PRODUCT:
                uid = _get_usb_string(dev, dev.iSerialNumber)
                product_candidates.append((dev, uid))
        if product_candidates:
            break
        time.sleep(0.2)
    candidates = [(dev, uid) for dev, uid in product_candidates if serial is None or uid == serial]
    if len(candidates) != 1:
        found = ", ".join(uid or f"bus{dev.bus}.addr{dev.address}" for dev, uid in candidates)
        raise RuntimeError(
            f"Expected one {PRODUCT} USB probe (found {len(candidates)}: {found or 'none'}). "
            "Unrelated CMSIS-DAP devices are ignored; close other tools or use --serial.")
    dev, _uid = candidates[0]
    try:
        usb.util.claim_interface(dev, 0)
    except usb.core.USBError as exc:
        raise RuntimeError("Could not claim CherryDAP interface 0; close pyOCD/OpenOCD or another tool") from exc

    def exchange(data: bytes) -> bytes:
        payload = bytes(data)
        if dev.write(DAP_OUT_EP, payload, timeout=USB_TIMEOUT_MS) != len(payload):
            raise RuntimeError("Short USB write")
        return bytes(dev.read(DAP_IN_EP, 64, timeout=USB_TIMEOUT_MS))

    try:
        yield Probe(exchange)
    finally:
        usb.util.release_interface(dev, 0)
        usb.util.dispose_resources(dev)


def infoa_summary(data: bytes) -> str:
    if len(data) != INFO_A_SIZE:
        raise ValueError("InfoA data must be 64 bytes")
    non_ff = [i for i, b in enumerate(data) if b != 0xFF]
    digest = hashlib.sha256(data).hexdigest()
    return f"bytes={len(data)} non_ff={len(non_ff)} sha256={digest}"


def mismatch(expected: bytes, actual: bytes) -> str:
    for i, (a, b) in enumerate(zip(expected, actual)):
        if a != b:
            return f"first mismatch at offset 0x{i:04x}: expected 0x{a:02x}, got 0x{b:02x}"
    if len(expected) != len(actual):
        return f"length mismatch: expected {len(expected)}, got {len(actual)}"
    return "no mismatch"


def backup_info_path(path: Path) -> Path:
    return Path(str(path) + ".info")


def require_flashable(probe: Probe, entered: EnterResult) -> tuple[Target, Fctl3]:
    if entered.fuse_blown:
        raise RuntimeError("JTAG fuse is blown: SBW memory access is disabled (BSL fallback only)")
    target = TARGETS.get(entered.device_id)
    if target is None or not entered.supported:
        raise RuntimeError(f"Unsupported or unrecognised MSP430 device ID {_hex(entered.device_id)}")
    fctl3 = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    if not fctl3.locka:
        raise RuntimeError(
            "InfoA LOCKA is not set (FCTL3=0x%04x). Refusing flash erase/program so calibration "
            "cannot be destroyed; repair the lock state first." % fctl3.raw)
    return target, fctl3


def _check_info_untouched(probe: Probe, before: bytes, fctl_before: Fctl3) -> Fctl3:
    after = probe.read_memory(INFO_START, INFO_SIZE)
    fctl_after = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    if after != before:
        raise RuntimeError("Info memory changed unexpectedly: " + mismatch(before, after))
    if not fctl_after.locka:
        raise RuntimeError(f"InfoA LOCKA cleared after flash operation (FCTL3=0x{fctl_after.raw:04x})")
    if not fctl_after.lock and fctl_before.lock:
        raise RuntimeError(f"Flash LOCK bit did not stay set (FCTL3=0x{fctl_after.raw:04x})")
    return fctl_after


def probe_target(probe: Probe) -> dict:
    entered = probe.enter()
    result = {"entered": entered}
    if entered.fuse_blown or not entered.session_active:
        return result
    raw_id = probe.read_memory(0x0FF0, 4)
    result["device_id_bytes"] = raw_id[:2]
    result["fctl3"] = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    info = probe.read_memory(INFO_START, INFO_SIZE)
    result["info"] = info
    result["infoa"] = info[INFO_A_START - INFO_START:]
    return result


def do_backup(probe: Probe, path: Path) -> None:
    entered = probe.enter()
    target, _fctl3 = require_flashable(probe, entered)
    main = probe.read_memory(target.main_start, target.main_size)
    info = probe.read_memory(INFO_START, INFO_SIZE)
    if probe.read_memory(target.main_start, target.main_size) != main:
        raise RuntimeError("Main Flash readback was unstable; no backup written")
    if probe.read_memory(INFO_START, INFO_SIZE) != info:
        raise RuntimeError("Info memory readback was unstable; no backup written")
    info_path = backup_info_path(path)
    if path.exists() or info_path.exists():
        raise FileExistsError(f"Backup target already exists: {path} or {info_path}")
    with path.open("xb") as f:
        f.write(main)
    with info_path.open("xb") as f:
        f.write(info)
    print(f"main  {len(main)} bytes sha256={hashlib.sha256(main).hexdigest()} -> {path}")
    print(f"info  {len(info)} bytes sha256={hashlib.sha256(info).hexdigest()} -> {info_path}")
    print("InfoA", infoa_summary(info[INFO_A_START - INFO_START:]))


def _check_image_bytes(probe: Probe, image: FlashImage) -> None:
    for seg in image.segments:
        actual = read_image_slice(probe, seg.address, len(seg.data))
        if actual != seg.data:
            raise RuntimeError(
                f"Main Flash verify failed at {_hex(seg.address)}: " + mismatch(seg.data, actual))


def do_verify(probe: Probe, path: Path, address: int | None = None,
              verify_info: bool = True) -> None:
    entered = probe.enter()
    target, _fctl3 = require_flashable(probe, entered)
    image = load_image_file(path, target, address)
    _check_image_bytes(probe, image)
    if is_full_image(image, target):
        full = image.segments[0].data
        print(f"Verified full main Flash: {len(full)} bytes sha256={hashlib.sha256(full).hexdigest()}")
    else:
        print(f"Verified {image.size} bytes in {len(image.segments)} segment(s); "
              f"canonical_sha256={image_digest(image)}")
    if verify_info and path.suffix.lower() == ".bin" and address is None and is_full_image(image, target):
        info_path = backup_info_path(path)
        if info_path.exists():
            expected_info = info_path.read_bytes()
            if len(expected_info) != INFO_SIZE:
                raise ValueError(f"{info_path} must be {INFO_SIZE} bytes")
            actual_info = probe.read_memory(INFO_START, INFO_SIZE)
            if actual_info != expected_info:
                raise RuntimeError("Info memory verify failed: " + mismatch(expected_info, actual_info))
            print(f"Verified Info memory: {INFO_SIZE} bytes sha256={hashlib.sha256(actual_info).hexdigest()}")
        else:
            print(f"No {info_path}; skipped Info memory comparison")


def _read_stable_main(probe: Probe, target: Target) -> bytes:
    first = probe.read_memory(target.main_start, target.main_size)
    second = probe.read_memory(target.main_start, target.main_size)
    if first != second:
        raise RuntimeError("Main Flash readback was unstable; refusing destructive operation")
    return first


def _program_plan_session(probe: Probe, target: Target, plan: UpdatePlan) -> None:
    probe.flash_begin()
    op_error: Exception | None = None
    try:
        if plan.mode == "full-erase":
            probe.erase_main()
            blank = probe.read_memory(target.main_start, target.main_size)
            if any(b != 0xFF for b in blank):
                index = next(i for i, b in enumerate(blank) if b != 0xFF)
                raise RuntimeError(
                    f"Main Flash did not erase at {_hex(target.main_start + index)}: 0x{blank[index]:02x}")
            probe.write_flash(target, target.main_start, plan.desired)
        else:
            for address, segment in plan.changed:
                probe.erase_segment(target, address)
                blank = probe.read_memory(address, MAIN_SEGMENT_SIZE)
                if any(b != 0xFF for b in blank):
                    index = next(i for i, b in enumerate(blank) if b != 0xFF)
                    raise RuntimeError(
                        f"Segment {_hex(address)} did not erase at {_hex(address + index)}: 0x{blank[index]:02x}")
                probe.write_flash(target, address, segment)
        actual = probe.read_memory(target.main_start, target.main_size)
        if actual != plan.desired:
            raise RuntimeError("Programming verify failed: " + mismatch(plan.desired, actual))
    except Exception as exc:  # FLASH_END must still be sent
        op_error = exc
    try:
        probe.flash_end()
    except Exception as end_exc:
        if op_error is None:
            raise
        raise RuntimeError(f"{op_error}; FLASH_END also failed: {end_exc}") from op_error
    if op_error is not None:
        raise op_error


def _program_full_session(probe: Probe, target: Target, full_image: bytes) -> None:
    if len(full_image) != target.main_size:
        raise ValueError("full image size mismatch")
    changed = tuple(
        (target.main_start + offset, full_image[offset:offset + MAIN_SEGMENT_SIZE])
        for offset in range(0, target.main_size, MAIN_SEGMENT_SIZE)
    )
    _program_plan_session(probe, target, UpdatePlan("full-erase", bytes(full_image), changed))


def do_flash_image(probe: Probe, path: Path, address: int | None = None,
                   force_incremental: bool = False, force_full: bool = False,
                   dry_run: bool = False) -> UpdatePlan:
    entered = probe.enter()
    target, fctl_before = require_flashable(probe, entered)
    image = load_image_file(path, target, address)
    print(f"Target {target.family} ID={_hex(entered.device_id)} image={describe_image(image, target)}")
    current = _read_stable_main(probe, target)
    info_before = probe.read_memory(INFO_START, INFO_SIZE)
    plan = build_update_plan(target, current, image, force_full, force_incremental)
    print(f"Update mode={plan.mode} changed_segments={len(plan.changed)} "
          f"changed_bytes={plan.changed_bytes} desired_sha256={hashlib.sha256(plan.desired).hexdigest()}")
    for address, _segment in plan.changed:
        print(f"  segment {_hex(address)}..{_hex(address + MAIN_SEGMENT_SIZE - 1)}")
    if not plan.has_changes:
        _check_info_untouched(probe, info_before, fctl_before)
        print("Main Flash is already up to date; Info memory and FCTL3 unchanged")
        return plan
    if dry_run:
        print("Dry run: no Flash or Info bytes were changed")
        return plan

    try:
        _program_plan_session(probe, target, plan)
        after = probe.read_memory(target.main_start, target.main_size)
        if after != plan.desired:
            raise RuntimeError("Post-program verify failed: " + mismatch(plan.desired, after))
        fctl_after = _check_info_untouched(probe, info_before, fctl_before)
        print(f"Flashed and verified {len(plan.desired)} bytes "
              f"sha256={hashlib.sha256(plan.desired).hexdigest()}")
        print(f"InfoA preserved; FCTL3=0x{fctl_after.raw:04x} locka=locked lock={fctl_after.lock}")
        return plan
    except Exception as primary:
        print(f"Flash failed: {primary}; attempting automatic restore of pre-update main Flash")
        try:
            _program_full_session(probe, target, current)
            restored = probe.read_memory(target.main_start, target.main_size)
            if restored != current:
                raise RuntimeError("restored main Flash verify failed: " + mismatch(current, restored))
            _check_info_untouched(probe, info_before, fctl_before)
        except Exception as recovery:
            raise RuntimeError(
                f"Flash failed ({primary}) and automatic restore also failed ({recovery}); "
                "do not disconnect the board") from primary
        print("Automatic restore passed; main Flash is back to its pre-update snapshot")
        raise RuntimeError(f"Flash failed but pre-update snapshot was restored: {primary}") from primary


def do_erase(probe: Probe, segment: int | None) -> None:
    entered = probe.enter()
    target, fctl_before = require_flashable(probe, entered)
    info_before = probe.read_memory(INFO_START, INFO_SIZE)
    if segment is None:
        probe.erase_main()
        start, size = target.main_start, target.main_size
        label = "Main Flash"
    else:
        probe.erase_segment(target, segment)
        start, size = segment, 512
        label = f"segment {_hex(segment)}"
    actual = probe.read_memory(start, size)
    if any(b != 0xFF for b in actual):
        index = next(i for i, b in enumerate(actual) if b != 0xFF)
        raise RuntimeError(f"{label} did not erase completely (0x{start + index:04x}=0x{actual[index]:02x})")
    fctl_after = _check_info_untouched(probe, info_before, fctl_before)
    print(f"Erased {label} ({size} bytes); InfoA preserved; FCTL3=0x{fctl_after.raw:04x}")


# ------------------------------------------------- InfoB-D and node ID

def _expected_info(info_before: bytes, segment: int, desired_segment: bytes) -> bytes:
    if len(info_before) != INFO_SIZE or len(desired_segment) != INFO_SEGMENT_SIZE:
        raise ValueError("invalid Info snapshot sizes")
    expected = bytearray(info_before)
    offset = segment - INFO_START
    expected[offset:offset + INFO_SEGMENT_SIZE] = desired_segment
    return bytes(expected)


def _check_info_expected(probe: Probe, expected: bytes, fctl_before: Fctl3) -> Fctl3:
    actual = probe.read_memory(INFO_START, INFO_SIZE)
    if actual != expected:
        raise RuntimeError("Info memory verify failed: " + mismatch(expected, actual))
    fctl_after = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    if not fctl_after.locka:
        raise RuntimeError(f"InfoA LOCKA cleared (FCTL3=0x{fctl_after.raw:04x})")
    if not fctl_after.lock and fctl_before.lock:
        raise RuntimeError(f"Flash LOCK bit did not stay set (FCTL3=0x{fctl_after.raw:04x})")
    if fctl_after.fail or fctl_after.busy:
        raise RuntimeError(f"FCTL3 reports failure/busy (0x{fctl_after.raw:04x})")
    return fctl_after


def _program_info_segment(probe: Probe, segment: int, desired_segment: bytes) -> tuple[Fctl3, bool]:
    validate_info_segment(segment)
    desired_segment = bytes(desired_segment)
    if len(desired_segment) != INFO_SEGMENT_SIZE:
        raise ValueError("Info segment image must be exactly 64 bytes")
    info_before = probe.read_memory(INFO_START, INFO_SIZE)
    fctl_before = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    if not fctl_before.locka:
        raise RuntimeError("InfoA LOCKA is not set; refusing Info segment operation")
    offset = segment - INFO_START
    if info_before[offset:offset + INFO_SEGMENT_SIZE] == desired_segment:
        fctl_after = _check_info_expected(probe, info_before, fctl_before)
        return fctl_after, False
    expected = _expected_info(info_before, segment, desired_segment)
    probe.flash_begin()
    op_error: Exception | None = None
    try:
        probe.info_erase(segment)
        blank = probe.read_memory(segment, INFO_SEGMENT_SIZE)
        if blank != b"\xFF" * INFO_SEGMENT_SIZE:
            raise RuntimeError(f"Info segment {_hex(segment)} did not erase to FF")
        probe.info_write(segment, desired_segment)
        actual = probe.read_memory(segment, INFO_SEGMENT_SIZE)
        if actual != desired_segment:
            raise RuntimeError(f"Info segment {_hex(segment)} verify failed: " + mismatch(desired_segment, actual))
    except Exception as exc:
        op_error = exc
    try:
        probe.flash_end()
    except Exception as end_exc:
        if op_error is None:
            raise
        raise RuntimeError(f"{op_error}; FLASH_END also failed: {end_exc}") from op_error
    if op_error is not None:
        raise op_error
    fctl_after = _check_info_expected(probe, expected, fctl_before)
    return fctl_after, True


def do_info_read(probe: Probe, address: int, length: int) -> None:
    validate_read_args(address, length)
    if address < INFO_START or address + length > INFO_END:
        raise ValueError("range is outside Info memory 0x1000..0x10ff")
    entered = probe.enter()
    require_flashable(probe, entered)
    data = probe.read_memory(address, length)
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        print(f"{address + i:04x}: {chunk.hex(' ')}")


def do_info_write(probe: Probe, segment: int, data: bytes, allow_factory: bool = False,
                  dry_run: bool = False) -> None:
    validate_info_segment(segment)
    if segment in FACTORY_INFO_SEGMENTS and not allow_factory:
        raise RuntimeError(
            f"Info segment {_hex(segment)} contains factory calibration on G2755; "
            "pass --allow-factory-info only after saving a verified backup")
    data = bytes(data)
    if len(data) > INFO_SEGMENT_SIZE:
        raise ValueError("Info segment data cannot exceed 64 bytes")
    desired = data + b"\xFF" * (INFO_SEGMENT_SIZE - len(data))
    print(f"Info segment {_hex(segment)} target_sha256={hashlib.sha256(desired).hexdigest()} "
          f"data={len(data)} B pad={INFO_SEGMENT_SIZE - len(data)} B")
    if dry_run:
        print("Dry run: no Info bytes were changed")
        return
    entered = probe.enter()
    require_flashable(probe, entered)
    fctl_after, changed = _program_info_segment(probe, segment, desired)
    print(f"Info segment {_hex(segment)} {'written and verified' if changed else 'already matches'}; "
          f"FCTL3=0x{fctl_after.raw:04x} locka=locked")


def do_info_erase(probe: Probe, segment: int, allow_factory: bool = False,
                  dry_run: bool = False) -> None:
    do_info_write(probe, segment, b"", allow_factory=allow_factory, dry_run=dry_run)


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def validate_node_id(node_id: str) -> str:
    if not isinstance(node_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", node_id):
        raise ValueError("node ID must be 1..32 ASCII characters: letters, digits, dot, underscore, hyphen, "
                         "and start with a letter or digit")
    return node_id


def encode_node_id(node_id: str) -> bytes:
    validate_node_id(node_id)
    encoded = node_id.encode("ascii")
    header = NODE_ID_MAGIC + bytes((NODE_ID_VERSION, len(encoded)))
    payload = encoded + b"\x00" * (NODE_ID_MAX - len(encoded))
    crc = crc16_ccitt(header + payload)
    record = header + struct.pack("<H", crc) + payload
    if len(record) != 40:
        raise AssertionError("internal node ID record length")
    return record


def decode_node_id(segment: bytes) -> str | None:
    segment = bytes(segment)
    if len(segment) != INFO_SEGMENT_SIZE:
        raise ValueError("node ID segment must be 64 bytes")
    if segment == b"\xFF" * INFO_SEGMENT_SIZE:
        return None
    record = segment[:40]
    if segment[40:] != b"\xFF" * 24:
        raise ValueError("node ID record has non-FF reserved bytes")
    if record[:4] != NODE_ID_MAGIC or record[4] != NODE_ID_VERSION:
        raise ValueError("InfoB does not contain a CDID v1 node ID record")
    length = record[5]
    if not 1 <= length <= NODE_ID_MAX:
        raise ValueError(f"invalid node ID length {length}")
    payload = record[8:40]
    if any(payload[length:]):
        raise ValueError("node ID padding is not zero")
    stored_crc = int.from_bytes(record[6:8], "little")
    if stored_crc != crc16_ccitt(record[:6] + payload):
        raise ValueError("node ID CRC mismatch")
    try:
        text = payload[:length].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("node ID is not ASCII") from exc
    validate_node_id(text)
    return text


def node_id_segment(node_id: str) -> bytes:
    record = encode_node_id(node_id)
    return record + b"\xFF" * (INFO_SEGMENT_SIZE - len(record))


def do_read_id(probe: Probe) -> None:
    entered = probe.enter()
    require_flashable(probe, entered)
    segment = probe.read_memory(CONFIG_INFO_SEGMENT, INFO_SEGMENT_SIZE)
    node_id = decode_node_id(segment)
    if node_id is None:
        print(f"Node ID: <unprogrammed> (InfoB {_hex(CONFIG_INFO_SEGMENT)} is blank)")
    else:
        print(f"Node ID: {node_id} (InfoB {_hex(CONFIG_INFO_SEGMENT)})")


def do_write_id(probe: Probe, node_id: str, replace_id: bool = False,
                dry_run: bool = False) -> None:
    validate_node_id(node_id)
    entered = probe.enter()
    require_flashable(probe, entered)
    current = probe.read_memory(CONFIG_INFO_SEGMENT, INFO_SEGMENT_SIZE)
    desired = node_id_segment(node_id)
    if current == desired:
        print(f"Node ID {node_id} is already present in InfoB {_hex(CONFIG_INFO_SEGMENT)}")
        return
    if current != b"\xFF" * INFO_SEGMENT_SIZE and not replace_id:
        try:
            existing = decode_node_id(current)
            detail = f"node ID {existing!r}" if existing else "nonblank data"
        except ValueError:
            detail = "nonblank non-CDID data"
        raise RuntimeError(
            f"InfoB {_hex(CONFIG_INFO_SEGMENT)} already contains {detail}; pass --replace-id to overwrite")
    if dry_run:
        print(f"Dry run: would write node ID {node_id} to InfoB {_hex(CONFIG_INFO_SEGMENT)}")
        return
    fctl_after, _changed = _program_info_segment(probe, CONFIG_INFO_SEGMENT, desired)
    readback = decode_node_id(probe.read_memory(CONFIG_INFO_SEGMENT, INFO_SEGMENT_SIZE))
    if readback != node_id:
        raise RuntimeError("node ID readback mismatch")
    print(f"Node ID {node_id} written and verified in InfoB {_hex(CONFIG_INFO_SEGMENT)}; "
          f"FCTL3=0x{fctl_after.raw:04x}")


def do_erase_id(probe: Probe, force: bool = False, dry_run: bool = False) -> None:
    entered = probe.enter()
    require_flashable(probe, entered)
    current = probe.read_memory(CONFIG_INFO_SEGMENT, INFO_SEGMENT_SIZE)
    if current == b"\xFF" * INFO_SEGMENT_SIZE:
        print("Node ID segment is already blank")
        return
    if not force:
        try:
            decode_node_id(current)
        except ValueError as exc:
            raise RuntimeError(f"InfoB is not a valid CDID record ({exc}); pass --force to erase it") from exc
    if dry_run:
        print(f"Dry run: would erase InfoB {_hex(CONFIG_INFO_SEGMENT)}")
        return
    fctl_after, _changed = _program_info_segment(probe, CONFIG_INFO_SEGMENT, b"\xFF" * INFO_SEGMENT_SIZE)
    if probe.read_memory(CONFIG_INFO_SEGMENT, INFO_SEGMENT_SIZE) != b"\xFF" * INFO_SEGMENT_SIZE:
        raise RuntimeError("node ID segment erase verify failed")
    print(f"Node ID erased; InfoB {_hex(CONFIG_INFO_SEGMENT)} is blank; FCTL3=0x{fctl_after.raw:04x}")


# ------------------------------------------------------- production workflow

PRODUCTION_REPORT_FIELDS = (
    "timestamp_utc", "status", "node_id", "error", "recovery",
    "jtag_id", "device_id", "family", "locka_before", "locka_after", "lock_after",
    "image_file", "image_sha256", "main_before_sha256", "info_before_sha256",
    "desired_main_sha256", "main_after_sha256", "info_after_sha256",
    "backup_main", "backup_info", "update_mode", "changed_segments",
    "id_action", "post_reset_probe", "duration_s",
)


class ProductionError(RuntimeError):
    def __init__(self, message: str, row: dict):
        super().__init__(message)
        self.row = row


def make_report_row(node_id: str = "") -> dict:
    row = {key: "" for key in PRODUCTION_REPORT_FIELDS}
    row["timestamp_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row["status"] = "FAIL"
    row["node_id"] = node_id
    return row


def append_report(path: Path, row: dict) -> None:
    path = Path(path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    if exists:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f), None)
        if header != list(PRODUCTION_REPORT_FIELDS):
            raise RuntimeError(f"report header mismatch in {path}")
    with path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=PRODUCTION_REPORT_FIELDS, extrasaction="ignore")
        if not exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in PRODUCTION_REPORT_FIELDS})


def _restore_board_snapshot(probe: Probe, target: Target, main_before: bytes, info_before: bytes,
                            reset: bool) -> None:
    current_main = probe.read_memory(target.main_start, target.main_size)
    if current_main != main_before:
        _program_full_session(probe, target, main_before)
    current_info = probe.read_memory(INFO_START, INFO_SIZE)
    for segment in INFO_SEGMENTS:
        offset = segment - INFO_START
        expected = info_before[offset:offset + INFO_SEGMENT_SIZE]
        if current_info[offset:offset + INFO_SEGMENT_SIZE] != expected:
            _program_info_segment(probe, segment, expected)
    if probe.read_memory(target.main_start, target.main_size) != main_before:
        raise RuntimeError("main Flash recovery verify failed")
    if probe.read_memory(INFO_START, INFO_SIZE) != info_before:
        raise RuntimeError("Info memory recovery verify failed")
    fctl_after = parse_fctl3(probe.read_u16(FCTL3_ADDR))
    if not fctl_after.locka or not fctl_after.lock:
        raise RuntimeError(f"FCTL3 unsafe after recovery: 0x{fctl_after.raw:04x}")
    if reset:
        probe.reset_target()


def production_program(probe: Probe, image_path: Path, raw_address: int | None, node_id: str,
                       backup_dir: Path, report_path: Path | None = None,
                       overwrite_backup: bool = False, replace_id: bool = False,
                       incremental: bool = False, reset: bool = True) -> dict:
    started = time.monotonic()
    row = make_report_row(node_id)
    error: Exception | None = None
    target: Target | None = None
    main_before: bytes | None = None
    info_before: bytes | None = None
    modified = False
    entered: EnterResult | None = None
    try:
        validate_node_id(node_id)
        entered = probe.enter()
        row.update(jtag_id=_hex(entered.jtag_id), device_id=_hex(entered.device_id))
        target, fctl_before = require_flashable(probe, entered)
        row.update(family=target.family, locka_before=str(fctl_before.locka))
        image = load_image_file(image_path, target, raw_address)
        if not is_full_image(image, target):
            raise ValueError("production workflow requires a complete main-Flash image")
        row.update(image_file=str(image_path), image_sha256=hashlib.sha256(image_path.read_bytes()).hexdigest())
        print(f"Production target {target.family} ID={_hex(entered.device_id)} Node ID={node_id}")

        main_before = _read_stable_main(probe, target)
        info_before = probe.read_memory(INFO_START, INFO_SIZE)
        row.update(main_before_sha256=hashlib.sha256(main_before).hexdigest(),
                   info_before_sha256=hashlib.sha256(info_before).hexdigest())

        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        main_path = backup_dir / f"{node_id}.bin"
        info_path = backup_info_path(main_path)
        if (main_path.exists() or info_path.exists()) and not overwrite_backup:
            raise FileExistsError(
                f"Production backup already exists: {main_path} or {info_path}; use --overwrite-backup")
        with main_path.open("wb" if overwrite_backup else "xb") as f:
            f.write(main_before)
        with info_path.open("wb" if overwrite_backup else "xb") as f:
            f.write(info_before)
        row.update(backup_main=str(main_path), backup_info=str(info_path))
        print(f"Backup saved: {main_path} ({len(main_before)} B), {info_path} ({len(info_before)} B)")

        plan = build_update_plan(target, main_before, image, force_incremental=incremental,
                                 force_full=not incremental)
        row.update(update_mode=plan.mode, changed_segments=len(plan.changed),
                   desired_main_sha256=hashlib.sha256(plan.desired).hexdigest())

        desired_info = bytearray(info_before)
        id_offset = CONFIG_INFO_SEGMENT - INFO_START
        desired_id_segment = node_id_segment(node_id)
        current_id_segment = info_before[id_offset:id_offset + INFO_SEGMENT_SIZE]
        if current_id_segment == desired_id_segment:
            row["id_action"] = "unchanged"
            print("Node ID already matches; InfoB unchanged")
        else:
            if current_id_segment != b"\xFF" * INFO_SEGMENT_SIZE and not replace_id:
                try:
                    existing = decode_node_id(current_id_segment)
                    detail = f"node ID {existing!r}" if existing else "nonblank data"
                except ValueError:
                    detail = "nonblank non-CDID data"
                raise RuntimeError(
                    f"InfoB {_hex(CONFIG_INFO_SEGMENT)} already contains {detail}; use --replace-id")
            modified = True
            _program_info_segment(probe, CONFIG_INFO_SEGMENT, desired_id_segment)
            desired_info[id_offset:id_offset + INFO_SEGMENT_SIZE] = desired_id_segment
            row["id_action"] = "written"
            print(f"Node ID {node_id} written and verified in InfoB")

        if plan.has_changes:
            modified = True
            _program_plan_session(probe, target, plan)
            print(f"Main Flash updated ({plan.mode}), {plan.changed_bytes} bytes in {len(plan.changed)} segment(s)")
        else:
            print("Main Flash already matches production image; no erase/program performed")

        final_main = probe.read_memory(target.main_start, target.main_size)
        if final_main != plan.desired:
            raise RuntimeError("production main Flash verify failed: " + mismatch(plan.desired, final_main))
        final_info = probe.read_memory(INFO_START, INFO_SIZE)
        if final_info != bytes(desired_info):
            raise RuntimeError("production Info verify failed: " + mismatch(bytes(desired_info), final_info))
        fctl_after = parse_fctl3(probe.read_u16(FCTL3_ADDR))
        if not fctl_after.locka or not fctl_after.lock or fctl_after.fail or fctl_after.busy:
            raise RuntimeError(f"FCTL3 unsafe after production: 0x{fctl_after.raw:04x}")
        if decode_node_id(final_info[id_offset:id_offset + INFO_SEGMENT_SIZE]) != node_id:
            raise RuntimeError("node ID decode verify failed")
        row.update(main_after_sha256=hashlib.sha256(final_main).hexdigest(),
                   info_after_sha256=hashlib.sha256(final_info).hexdigest(),
                   locka_after=str(fctl_after.locka), lock_after=str(fctl_after.lock))

        if reset:
            probe.reset_target()
            post = probe.enter()
            if post.fuse_blown or post.device_id != entered.device_id or post.jtag_id != entered.jtag_id:
                raise RuntimeError("post-reset probe identity mismatch")
            row["post_reset_probe"] = "OK"
            probe.leave()
        row["status"] = "PASS"
        print(f"Production PASS: Node ID={node_id}, main_sha256={row['main_after_sha256']}, "
              f"info_sha256={row['info_after_sha256']}")
    except Exception as exc:
        error = exc
        row["error"] = str(exc)
        print(f"Production ERROR: {exc}")
        if modified and main_before is not None and info_before is not None and target is not None:
            print("Attempting automatic recovery to the verified pre-production snapshot")
            try:
                # A failure may have happened after RESET released the SBW
                # session (for example during the post-reset probe). Re-enter
                # from a clean session before restoring content.
                probe.enter()
                _restore_board_snapshot(probe, target, main_before, info_before, reset=reset)
                row["recovery"] = "RESTORED"
                row["main_after_sha256"] = hashlib.sha256(main_before).hexdigest()
                row["info_after_sha256"] = hashlib.sha256(info_before).hexdigest()
                print("Recovery PASS: original main Flash and Info memory restored and verified")
            except Exception as rec_exc:
                row["recovery"] = f"FAILED: {rec_exc}"
                print(f"Recovery FAILED: {rec_exc}")
    finally:
        row["duration_s"] = f"{time.monotonic() - started:.3f}"
        if report_path is not None:
            try:
                append_report(Path(report_path), row)
            except Exception as report_exc:
                if error is None:
                    error = report_exc
                    row["status"] = "FAIL"
                    row["error"] = f"report write failed: {report_exc}"
                print(f"Report write failed: {report_exc}")
    if error is not None:
        raise ProductionError(str(error), row) from error
    return row


def read_id_file(path: Path) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for lineno, raw_line in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            validate_node_id(line)
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: {exc}") from exc
        if line in seen:
            raise ValueError(f"{path}:{lineno}: duplicate node ID {line!r}")
        seen.add(line)
        ids.append(line)
    if not ids:
        raise ValueError(f"{path} contains no node IDs")
    return ids


# ---------------------------------------------------------------- ROM BSL

def bsl_checksum(prefix: bytes) -> bytes:
    if len(prefix) & 1:
        raise ValueError("BSL checksum input must have even length")
    value = 0
    for i in range(0, len(prefix), 2):
        value ^= prefix[i] | (prefix[i + 1] << 8)
    value = (~value) & 0xFFFF
    return bytes((value & 0xFF, value >> 8))


def bsl_frame(command: int, payload: bytes) -> bytes:
    payload = bytes(payload)
    if not payload or len(payload) & 1 or len(payload) > BSL_MAX_BLOCK + 4:
        raise ValueError("BSL payload must be non-empty, even and at most 254 bytes")
    prefix = bytes((0x80, command, len(payload), len(payload))) + payload
    return prefix + bsl_checksum(prefix)


class BSL:
    def __init__(self, transport):
        self.transport = transport

    def _read_exact(self, length: int) -> bytes:
        data = self.transport.read_exact(length)
        if len(data) != length:
            raise RuntimeError(f"BSL short read: expected {length}, got {len(data)}")
        return data

    def sync(self) -> None:
        self.transport.write(bytes((BSL_SYNC,)))
        ack = self._read_exact(1)[0]
        if ack != BSL_ACK:
            raise RuntimeError(f"BSL sync failed: 0x{ack:02x}")

    def command(self, command: int, payload: bytes) -> None:
        self.sync()
        self.transport.write(bsl_frame(command, payload))
        ack = self._read_exact(1)[0]
        if ack != BSL_ACK:
            raise RuntimeError(f"BSL command 0x{command:02x} returned 0x{ack:02x}")

    def mass_erase(self) -> None:
        self.command(0x18, bytes((0x00, 0x00, 0x06, 0xA5)))

    def rx_password(self, password: bytes) -> None:
        password = bytes(password)
        if len(password) != 32:
            raise ValueError("BSL password is exactly 32 bytes")
        self.command(0x10, bytes((0x00, 0x00, 0x00, 0x00)) + password)

    def erase_segment(self, address: int) -> None:
        if not 0 <= address <= 0xFFFE or address & 1:
            raise ValueError("invalid BSL segment address")
        self.command(0x16, bytes((address & 0xFF, address >> 8, 0x02, 0xA5)))

    def erase_main(self, address: int) -> None:
        if not 0 <= address <= 0xFFFE or address & 1:
            raise ValueError("invalid BSL erase address")
        self.command(0x16, bytes((address & 0xFF, address >> 8, 0x04, 0xA5)))

    def rx_block(self, address: int, data: bytes) -> None:
        data = bytes(data)
        if not 0 <= address <= 0xFFFE or address & 1:
            raise ValueError("invalid BSL block address")
        if not data or len(data) & 1 or len(data) > BSL_MAX_BLOCK:
            raise ValueError("BSL block must be even-length, non-empty and <=250 bytes")
        payload = bytes((address & 0xFF, address >> 8, len(data) & 0xFF, len(data) >> 8)) + data
        self.command(0x12, payload)

    def tx_block(self, address: int, length: int) -> bytes:
        if not 0 <= address <= 0xFFFE or address & 1:
            raise ValueError("invalid BSL block address")
        if length <= 0 or length & 1 or length > BSL_MAX_BLOCK:
            raise ValueError("BSL read length must be even, non-empty and <=250")
        self.sync()
        payload = bytes((address & 0xFF, address >> 8, length & 0xFF, length >> 8))
        self.transport.write(bsl_frame(0x14, payload))
        header = self._read_exact(4)
        if not 0x80 <= header[0] <= 0x8F or header[2] != header[3]:
            raise RuntimeError(f"Invalid BSL response header {header.hex(' ')}")
        count = header[2]
        if count & 1 or count > BSL_MAX_BLOCK:
            raise RuntimeError(f"Invalid BSL response length {count}")
        tail = self._read_exact(count + 2)
        body, checksum = tail[:count], tail[count:]
        if bsl_checksum(header + body) != checksum:
            raise RuntimeError("BSL response checksum mismatch")
        return body


class SerialTransport:
    def __init__(self, port: str, timeout: float = 2.0):
        import serial
        self.timeout = timeout
        self.serial = serial.Serial(
            port=port, baudrate=9600, bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_EVEN, stopbits=serial.STOPBITS_ONE,
            timeout=0.2, write_timeout=2.0)

    def write(self, data: bytes) -> None:
        n = self.serial.write(data)
        self.serial.flush()
        if n != len(data):
            raise RuntimeError(f"Serial short write: {n}/{len(data)}")

    def read_exact(self, length: int) -> bytes:
        deadline = time.monotonic() + self.timeout
        data = bytearray()
        while len(data) < length and time.monotonic() < deadline:
            chunk = self.serial.read(length - len(data))
            if chunk:
                data.extend(chunk)
        return bytes(data)

    def close(self) -> None:
        self.serial.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def bsl_require_wipe_consent(allowed: bool) -> None:
    if not allowed:
        raise RuntimeError(
            "ROM BSL mass erase wipes main Flash AND information memory including InfoA "
            "CALBC1/CALDCO. Re-run with --allow-wipe-infoa only if losing calibration is acceptable.")


def do_bsl_flash(port: str, target: Target, image: bytes, serial: str | None) -> None:
    if len(image) != target.main_size:
        raise ValueError(f"Image is {len(image)} bytes; expected {target.main_size}")

    with connect(serial) as probe:
        probe.bsl_entry()
    time.sleep(0.05)
    with SerialTransport(port) as transport:
        bsl = BSL(transport)
        bsl.sync()
        bsl.mass_erase()
        bsl.rx_password(b"\xFF" * 32)
        if bsl.tx_block(0xFFE0, 2) != b"\xFF\xFF":
            raise RuntimeError("BSL unlock after mass erase failed")
        offset = 0
        while offset < len(image):
            chunk = image[offset:offset + BSL_MAX_BLOCK]
            bsl.rx_block(target.main_start + offset, chunk)
            offset += len(chunk)
        offset = 0
        while offset < len(image):
            count = min(BSL_MAX_BLOCK, len(image) - offset)
            expected = image[offset:offset + count]
            actual = bsl.tx_block(target.main_start + offset, count)
            if actual != expected:
                raise RuntimeError("BSL verify failed: " + mismatch(expected, actual))
            offset += count
    with connect(serial) as probe:
        probe.reset_target()
    print(f"BSL flashed and verified {len(image)} bytes sha256={hashlib.sha256(image).hexdigest()}")
    print("Target reset after BSL session; InfoA was explicitly allowed to be wiped")


def run_bsl_command(port: str, command: str, value=None) -> None:
    with SerialTransport(port) as transport:
        bsl = BSL(transport)
        if command == "sync":
            bsl.sync()
            print("BSL synchronized (0x90 ACK)")
        elif command == "mass-erase":
            bsl.mass_erase()
            print("BSL mass erase completed")
        elif command == "unlock":
            bsl.rx_password(bytes(value))
            data = bsl.tx_block(0xFFE0, 2)
            print(f"BSL unlocked; vector word FFE0={data.hex(' ')}")
        elif command == "erase-main":
            bsl.erase_main(int(value))
            print(f"BSL erased main Flash at {_hex(int(value))}")
        elif command == "erase-segment":
            bsl.erase_segment(int(value))
            print(f"BSL erased segment at {_hex(int(value))}")
        elif command == "read":
            address, length = value
            data = bsl.tx_block(address, length)
            print(data.hex(" "))
        else:
            raise ValueError(f"unsupported BSL command {command}")


# --------------------------------------------------------------------- CLI

def hex_int(text: str) -> int:
    try:
        return int(text, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {text}") from exc


def add_probe_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--serial", default=None,
                        help="CherryDAP USB serial string if multiple probes exist")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MSP430 Spy-Bi-Wire/BSL tool for ESP32-S3 CherryDAP")
    sub = parser.add_subparsers(dest="action", required=True)

    p = sub.add_parser("info", help="query firmware protocol and pin map only")
    add_probe_arg(p)
    p = sub.add_parser("probe", help="enter SBW and print ID/fuse/Info memory summary (read-only)")
    add_probe_arg(p)
    p = sub.add_parser("backup", help="back up main Flash and 256-byte Info memory (read-only)")
    p.add_argument("file", type=Path)
    add_probe_arg(p)

    p = sub.add_parser("verify", help="verify .bin/.hex/.txt/.elf image and optional FILE.info")
    p.add_argument("file", type=Path)
    p.add_argument("--address", type=hex_int, default=None,
                   help="base address for a partial raw .bin image")
    p.add_argument("--main-only", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("flash", help="program .bin/.hex/.txt/.elf; InfoA is preserved")
    p.add_argument("file", type=Path)
    p.add_argument("--address", type=hex_int, default=None,
                   help="base address for a partial raw .bin image")
    p.add_argument("--incremental", action="store_true",
                   help="only erase/program changed 512-byte segments (default: full erase for a full image)")
    p.add_argument("--full-erase", action="store_true",
                   help="force full main erase; requires a complete image")
    p.add_argument("--dry-run", action="store_true", help="read and print the update plan without changing Flash")
    add_probe_arg(p)

    p = sub.add_parser("erase", help="erase main Flash or one 512-byte main segment")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--main", action="store_true")
    group.add_argument("--segment", type=hex_int, metavar="ADDR")
    add_probe_arg(p)

    p = sub.add_parser("read", help="read even-aligned bytes from main/peripheral/Info address space")
    p.add_argument("--address", type=hex_int, required=True)
    p.add_argument("--length", type=hex_int, required=True)
    add_probe_arg(p)

    p = sub.add_parser("info-read", help="read bytes from Info memory 0x1000..0x10ff")
    p.add_argument("--address", type=hex_int, required=True)
    p.add_argument("--length", type=hex_int, required=True)
    add_probe_arg(p)

    p = sub.add_parser("info-write", help="erase and write one 64-byte Info segment; InfoA is never writable")
    p.add_argument("--segment", type=hex_int, required=True)
    p.add_argument("--file", type=Path, required=True, help="0..64 bytes; remainder is programmed as FF")
    p.add_argument("--allow-factory-info", action="store_true",
                   help="allow writing InfoD/InfoC (factory calibration data on G2755)")
    p.add_argument("--dry-run", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("info-erase", help="erase one 64-byte Info segment; InfoA is never writable")
    p.add_argument("--segment", type=hex_int, required=True)
    p.add_argument("--allow-factory-info", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("read-id", help="decode the CDID node ID stored in InfoB 0x1080")
    add_probe_arg(p)

    p = sub.add_parser("write-id", help="write and verify a node ID record in InfoB 0x1080")
    p.add_argument("--id", required=True)
    p.add_argument("--replace-id", action="store_true", help="overwrite an existing different InfoB record")
    p.add_argument("--dry-run", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("erase-id", help="restore InfoB 0x1080 to all FF")
    p.add_argument("--force", action="store_true", help="erase non-CDID InfoB content")
    p.add_argument("--dry-run", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("production-program", help="one-board production cycle: verify, backup, node ID, flash, QA report")
    p.add_argument("image", type=Path)
    p.add_argument("--id", required=True)
    p.add_argument("--backup-dir", type=Path, required=True)
    p.add_argument("--report", type=Path, default=Path("production-report.csv"))
    p.add_argument("--address", type=hex_int, default=None)
    p.add_argument("--overwrite-backup", action="store_true")
    p.add_argument("--replace-id", action="store_true")
    p.add_argument("--incremental", action="store_true")
    p.add_argument("--no-reset", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("batch-program", help="sequential production cycle for IDs listed in a file")
    p.add_argument("image", type=Path)
    p.add_argument("--ids-file", type=Path, required=True)
    p.add_argument("--backup-dir", type=Path, required=True)
    p.add_argument("--report", type=Path, default=Path("production-report.csv"))
    p.add_argument("--address", type=hex_int, default=None)
    p.add_argument("--overwrite-backup", action="store_true")
    p.add_argument("--replace-id", action="store_true")
    p.add_argument("--incremental", action="store_true")
    p.add_argument("--no-reset", action="store_true")
    p.add_argument("--no-prompt", action="store_true")
    add_probe_arg(p)

    p = sub.add_parser("bsl-enter", help="generate the ROM BSL entry pulse on GPIO11/12")
    add_probe_arg(p)
    p = sub.add_parser("reset-target", help="generate a normal RST pulse and leave pins floating")
    add_probe_arg(p)

    p = sub.add_parser("bsl-sync", help="open CDC at 9600 8E1 and send the BSL sync byte")
    p.add_argument("--port", required=True, help="CherryDAP CDC COM port, for example COM15")
    p = sub.add_parser("bsl-mass-erase", help="DESTRUCTIVE BSL mass erase (requires explicit consent)")
    p.add_argument("--port", required=True)
    p.add_argument("--allow-wipe-infoa", action="store_true")
    p = sub.add_parser("bsl-unlock", help="send a password captured from a known backup")
    p.add_argument("--port", required=True)
    p.add_argument("--image", type=Path, help="main Flash backup; last 32 bytes are vectors")
    p.add_argument("--blank", action="store_true",
                   help="use the all-FF password produced by a BSL mass erase")
    p.add_argument("--accept-password-risk", action="store_true")
    p = sub.add_parser("bsl-erase-main", help="use an unlocked BSL session to erase main Flash")
    p.add_argument("--port", required=True)
    p.add_argument("--device", choices=sorted(BSL_TARGETS), default="g2755")
    p = sub.add_parser("bsl-erase-segment", help="use an unlocked BSL session to erase one segment")
    p.add_argument("--port", required=True)
    p.add_argument("--device", choices=sorted(BSL_TARGETS), default="g2755")
    p.add_argument("--address", type=hex_int, required=True)
    p = sub.add_parser("bsl-read", help="use an unlocked BSL session to read memory")
    p.add_argument("--port", required=True)
    p.add_argument("--address", type=hex_int, required=True)
    p.add_argument("--length", type=hex_int, required=True)
    p = sub.add_parser("bsl-flash", help="full BSL fallback; always wipes InfoA and requires consent")
    p.add_argument("file", type=Path)
    p.add_argument("--port", required=True)
    p.add_argument("--device", choices=sorted(BSL_TARGETS), default="g2755")
    p.add_argument("--allow-wipe-infoa", action="store_true")
    add_probe_arg(p)
    return parser


def do_probe(probe: Probe) -> None:
    data = probe_target(probe)
    entered: EnterResult = data["entered"]
    print(f"JTAG ID={_hex(entered.jtag_id)} fuse={'BLOWN' if entered.fuse_blown else 'clear'} "
          f"supported={entered.supported}")
    if entered.fuse_blown:
        print("Memory access is disabled; only a ROM BSL fallback can be considered.")
        return
    if not entered.session_active:
        print("No active SBW session.")
        return
    did = entered.device_id
    target = TARGETS.get(did)
    print(f"Device ID={_hex(did)} raw_bytes={data['device_id_bytes'].hex(' ')}")
    print(f"Family={target.family if target else 'unsupported/unknown'}")
    fctl3: Fctl3 = data["fctl3"]
    print(f"FCTL3=0x{fctl3.raw:04x} locka={'LOCKED' if fctl3.locka else 'UNLOCKED'} "
          f"lock={fctl3.lock} busy={fctl3.busy} fail={fctl3.fail}")
    print("InfoA", infoa_summary(data["infoa"]))
    print("InfoA hex:", data["infoa"].hex(" "))


def run_batch_program(args) -> None:
    ids = read_id_file(args.ids_file)
    failures: list[str] = []
    for index, node_id in enumerate(ids, 1):
        print(f"\n[{index}/{len(ids)}] Target node ID: {node_id}")
        if not args.no_prompt:
            print("Connect/swap the target board, then press Enter to program it...")
            try:
                input()
            except EOFError as exc:
                raise RuntimeError("stdin ended before all batch IDs were processed") from exc
        try:
            with connect(args.serial) as probe:
                try:
                    row = production_program(
                        probe, args.image, args.address, node_id, args.backup_dir, args.report,
                        overwrite_backup=args.overwrite_backup, replace_id=args.replace_id,
                        incremental=args.incremental, reset=not args.no_reset)
                finally:
                    try:
                        probe.leave()
                    except Exception:
                        pass
            print(f"[{index}/{len(ids)}] {node_id}: PASS "
                  f"main={row['main_after_sha256'][:12]} info={row['info_after_sha256'][:12]}")
        except ProductionError as exc:
            failures.append(node_id)
            print(f"[{index}/{len(ids)}] {node_id}: FAIL ({exc}); recovery={exc.row.get('recovery', '')}")
        except Exception as exc:
            failures.append(node_id)
            row = make_report_row(node_id)
            row["error"] = str(exc)
            row["duration_s"] = "0.000"
            try:
                append_report(args.report, row)
            except Exception as report_exc:
                print(f"Report write failed: {report_exc}")
            print(f"[{index}/{len(ids)}] {node_id}: SETUP/TRANSPORT FAIL ({exc})")
    if failures:
        raise RuntimeError(f"batch completed with {len(failures)} failure(s): {', '.join(failures)}")
    print(f"Batch PASS: {len(ids)}/{len(ids)} boards")


def main(argv=None) -> int:
    args = make_parser().parse_args(argv)
    action = args.action

    if action in ("bsl-sync", "bsl-mass-erase", "bsl-unlock", "bsl-erase-main",
                  "bsl-erase-segment", "bsl-read"):
        if action == "bsl-mass-erase":
            bsl_require_wipe_consent(args.allow_wipe_infoa)
            run_bsl_command(args.port, "mass-erase")
        elif action == "bsl-unlock":
            if args.blank:
                password = b"\xFF" * 32
            else:
                if args.image is None:
                    raise ValueError("bsl-unlock needs --image FILE or --blank")
                if not args.accept_password_risk:
                    raise RuntimeError("A wrong password can automatically erase Flash on BSL 2.x; "
                                       "re-run with --accept-password-risk after checking the backup")
                image = args.image.read_bytes()
                if len(image) < 32:
                    raise ValueError("backup image is shorter than the 32-byte BSL password")
                password = image[-32:]
            run_bsl_command(args.port, "unlock", password)
        elif action == "bsl-erase-main":
            target = BSL_TARGETS[args.device]
            run_bsl_command(args.port, "erase-main", target.main_start)
        elif action == "bsl-erase-segment":
            target = BSL_TARGETS[args.device]
            validate_segment(target, args.address)
            run_bsl_command(args.port, "erase-segment", args.address)
        elif action == "bsl-read":
            validate_read_args(args.address, args.length, BSL_MAX_BLOCK)
            run_bsl_command(args.port, "read", (args.address, args.length))
        else:
            run_bsl_command(args.port, "sync")
        return 0

    if action == "bsl-flash":
        bsl_require_wipe_consent(args.allow_wipe_infoa)
        image = args.file.read_bytes()
        target = BSL_TARGETS[args.device]
        do_bsl_flash(args.port, target, image, args.serial)
        return 0

    if action == "production-program":
        with connect(args.serial) as probe:
            try:
                production_program(
                    probe, args.image, args.address, args.id, args.backup_dir, args.report,
                    overwrite_backup=args.overwrite_backup, replace_id=args.replace_id,
                    incremental=args.incremental, reset=not args.no_reset)
            finally:
                try:
                    probe.leave()
                except Exception:
                    pass
        return 0

    if action == "batch-program":
        run_batch_program(args)
        return 0

    with connect(args.serial) as probe:
        try:
            if action == "info":
                print(f"MSP430 extension v{PROTOCOL_VERSION} pins={GPIO_NRST}/{GPIO_TEST} "
                      f"uart={UART_TX}/{UART_RX} max_xfer={MAX_XFER} "
                      "features=flash-session,infoB-D,node-id")
            elif action == "probe":
                do_probe(probe)
            elif action == "backup":
                do_backup(probe, args.file)
            elif action == "verify":
                do_verify(probe, args.file, address=args.address, verify_info=not args.main_only)
            elif action == "flash":
                do_flash_image(probe, args.file, address=args.address,
                               force_incremental=args.incremental, force_full=args.full_erase,
                               dry_run=args.dry_run)
            elif action == "erase":
                do_erase(probe, None if args.main else args.segment)
            elif action == "read":
                validate_read_args(args.address, args.length)
                data = probe.read_memory(args.address, args.length)
                for i in range(0, len(data), 16):
                    chunk = data[i:i + 16]
                    print(f"{args.address + i:04x}: {chunk.hex(' ')}")
            elif action == "info-read":
                do_info_read(probe, args.address, args.length)
            elif action == "info-write":
                do_info_write(probe, args.segment, args.file.read_bytes(),
                              allow_factory=args.allow_factory_info, dry_run=args.dry_run)
            elif action == "info-erase":
                do_info_erase(probe, args.segment, allow_factory=args.allow_factory_info,
                              dry_run=args.dry_run)
            elif action == "read-id":
                do_read_id(probe)
            elif action == "write-id":
                do_write_id(probe, args.id, replace_id=args.replace_id, dry_run=args.dry_run)
            elif action == "erase-id":
                do_erase_id(probe, force=args.force, dry_run=args.dry_run)
            elif action == "bsl-enter":
                probe.bsl_entry()
                print("ROM BSL entry sequence generated on GPIO11/12; pins released")
            elif action == "reset-target":
                probe.reset_target()
                print("Normal target reset generated; pins released")
            else:
                raise ValueError(f"unknown action {action}")
        finally:
            try:
                probe.leave()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError, KeyboardInterrupt) as exc:
        raise SystemExit(f"Stopped: {exc}") from exc
