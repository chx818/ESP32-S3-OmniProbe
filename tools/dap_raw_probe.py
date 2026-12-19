# SPDX-License-Identifier: GPL-3.0-or-later
"""Raw CMSIS-DAP probe check over pyusb: capabilities + DAP_Connect ports.

Bypasses pyOCD so the result reflects the firmware, not the host stack.
CMSIS-DAP v2: command/response over bulk endpoints, first byte = command id.
"""
import sys

import libusb_package
import usb.core

VID, PID = 0x0D28, 0x0204

DAP_INFO = 0x00
DAP_CONNECT = 0x02
DAP_DISCONNECT = 0x03
ID_CAPABILITIES = 0xF0
ID_PACKET_COUNT = 0xF3
ID_PACKET_SIZE = 0xF4

PORT_NAMES = {0: "Default", 1: "SWD", 2: "JTAG", 3: "cJTAG"}


def main() -> int:
    backend = libusb_package.get_libusb1_backend()
    dev = usb.core.find(idVendor=VID, idProduct=PID, backend=backend)
    if dev is None:
        print("probe not found (0D28:0204)")
        return 1

    intf = dev[0].interfaces()[0]
    eps = [obj for obj in intf if hasattr(obj, "bEndpointAddress")]
    ep_out = next(e for e in eps if e.bEndpointAddress & 0x80 == 0)
    ep_in = next(e for e in eps if e.bEndpointAddress & 0x80 != 0)
    print(f"interface 0 alt 0: out=0x{ep_out.bEndpointAddress:02X} in=0x{ep_in.bEndpointAddress:02X}")

    try:
        dev.set_configuration()
    except usb.core.USBError:
        pass
    try:
        usb.util.claim_interface(dev, 0)
    except usb.core.USBError as exc:
        print("claim_interface:", exc)

    def xfer(payload: bytes, size: int = 512) -> bytes:
        dev.write(ep_out.bEndpointAddress, payload, timeout=2000)
        return bytes(dev.read(ep_in.bEndpointAddress, size, timeout=2000))

    def info(info_id: int) -> bytes:
        resp = xfer(bytes([DAP_INFO, info_id]))
        n = resp[1]
        return resp[2:2 + n]

    def connect(port: int) -> int:
        return xfer(bytes([DAP_CONNECT, port]))[1]

    caps = info(ID_CAPABILITIES)
    if len(caps) >= 2:
        caps16 = caps[0] | (caps[1] << 8)
        print(f"CAPABILITIES  = 0x{caps16:04X}  (byte0=0x{caps[0]:02X}, byte1=0x{caps[1]:02X})")
        print(f"  SWD              : {'YES' if caps[0] & 0x01 else 'no'}")
        print(f"  JTAG             : {'YES' if caps[0] & 0x02 else 'no'}")
        print(f"  Atomic commands  : {'YES' if caps[0] & 0x10 else 'no'}")
        print(f"  UART (USB CDC)   : {'YES' if caps[0] & 0x80 else 'no'}")
        print(f"  cJTAG  <-- 鍏抽敭   : {'YES' if caps[1] & 0x02 else 'no'}")
    else:
        print(f"CAPABILITIES  = {caps.hex()} (short response)")

    pc = info(ID_PACKET_COUNT)
    ps = info(ID_PACKET_SIZE)
    print("PACKET_COUNT  =", pc[0] if pc else "?")
    print("PACKET_SIZE   =", ps[0] if ps else "?")

    for port in (1, 2, 3):
        try:
            status = connect(port)
        except usb.core.USBError as exc:
            print(f"DAP_Connect({PORT_NAMES[port]:7s}) -> USB error: {exc}")
            continue
        accepted = status != 0x00
        label = PORT_NAMES.get(status, "disabled") if accepted else "disabled"
        print(f"DAP_Connect({PORT_NAMES[port]:7s}) -> 0x{status:02X}  {'ACCEPTED as ' + label if accepted else 'REJECTED'}")
        if accepted:
            xfer(bytes([DAP_DISCONNECT]))

    usb.util.release_interface(dev, 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())

