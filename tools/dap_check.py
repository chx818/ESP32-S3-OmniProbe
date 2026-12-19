# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone CMSIS-DAP smoke test for the freshly flashed ESP32-S3 CherryDAP.

Does not need a target MCU: exercises the USB bulk endpoints and the DAP
command layer (DAP_Info, SWJ sequence, SWD/JTAG config, pin access).
"""
import sys

from pyocd.probe.pydapaccess import DAPAccessCMSISDAP

UID = "00000000000000000123456789ABCDEF"


def show(label, fn):
    try:
        print(f"{label:26s} = {fn()}")
    except Exception as exc:  # noqa: BLE001 - report and continue
        print(f"{label:26s} ERR {type(exc).__name__}: {exc}")


def main() -> int:
    dap = DAPAccessCMSISDAP(UID)
    dap.open()
    print("opened:", type(dap).__name__)
    show("vendor", lambda: dap.vendor_name)
    show("product", lambda: dap.product_name)
    show("firmware version", lambda: dap.firmware_version)
    show("protocol version", lambda: dap.protocol_version)
    show("vidpid", lambda: dap.vidpid)
    show("unique id", lambda: dap.get_unique_id())
    show("has swd sequence", lambda: dap.has_swd_sequence())
    show("has swo", lambda: dap.has_swo())
    show("target names", lambda: dap.target_names)
    show("board names", lambda: dap.board_names)

    # Command round-trip that does not depend on a target being attached.
    show("swj_sequence(16,0xFFFF)", lambda: dap.swj_sequence(16, 0xFFFF))
    show("set_clock(1MHz)", lambda: dap.set_clock(1000000))
    show("configure_swd", lambda: dap.configure_swd())
    show("swj mode", lambda: dap.get_swj_mode())
    show("pin_access", lambda: dap.pin_access())

    dap.close()
    print("closed cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
