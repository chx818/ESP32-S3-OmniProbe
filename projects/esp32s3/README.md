# ESP32-S3 CherryDAP (SWD + JTAG + cJTAG + MSP430 SBW + Telink SWire)

Single-firmware multi-protocol debug probe for ESP32-S3 based on CherryDAP (CMSIS-DAP v2.1, WinUSB) and CherryUSB.

## Verification Status

| Feature | Implementation | Status |
| --- | --- | --- |
| CMSIS-DAP v2.1 (WinUSB) | `dap_main.c`, `DAP/` | Verified on ESP32-S3 (`0D28:0204`) |
| SWD (default port) | `DAP/Source/SW_DP.c` | Probe connect verified |
| Standard JTAG | `DAP/Source/JTAG_DP.c` | Probe connect verified |
| cJTAG (OScan1) + TI CC26xx | `main/cjtag/CJTAG_DP.c`, `tools/cjtag_*.py`, `tools/cc26xx_flash.py` | Generic `DAP_JTAG_Sequence` path verified on CC2640R2F (ICEPick/DAP/WUC chip erase, full readback, SRAM loader flashing); `DAP_Transfer` dispatch fix compiled, pending re-verification on target hardware |
| TI CC Debug / CC2510 | `main/ccdebug/`, `tools/cc2510.py` | Verified on GU440 (`CC2510F32`, `0x8104`) for ID/lock refresh, chip erase, F32 page programming, and full 32 KiB readback using `--drive-reset` |
| TI MSP430 SBW / BSL | `main/msp430/`, `tools/msp430.py` | Protocol v2, verified on `MSP430G2x55` (`HS_EL5102-0_V2-4`): probe/backup, whole-session CPU halt, segment/main erase, full and incremental programming, `.bin/.hex/.txt/.elf` input, Intel HEX/TI-TXT hardware write, ELF hardware verify, dual-read backup, automatic rollback, InfoB-D/InfoC factory guard, InfoB `CDID` node ID, `production-program` QA CSV flow and single-ID `batch-program`. InfoA never written; target restored to factory image after tests. BSL/UART is offline-tested only (wires not connected); G2553 code exists but lacks a hardware sample |
| USB2UART (CDC) | `main/usb2uart.c`, `main/usb2uart_parity.h` | Serial port enumerates and opens; CDC parity maps 0=None / 1=Odd / 2=Even (9600 8E1 for G2755 BSL verified in offline compile/mapping tests) |
| Telink SWire (RMT) | `main/swire/`, `tools/telink_sws.py` | Verified on `TLSR8359F512ET32` for loopback, empty timeout, port exclusion, auto-reset, halt, ID read (`0x5562` / `0x01`), absolute-address 512 KiB Flash read, erase, write, and readback verification (supports `flash --unlock-protect` for volatile BP unlock & restore) |
| Read-only GPIO snapshot | `main/cjtag/gpio_snapshot.c` (`0x9F`) | Verified |
| SWO trace | — | Not implemented |
| MSC drag-and-drop flashing | — | Not implemented |
| Official Telink BDT layer | — | Not implemented |

## Pinout

| Signal | ESP32-S3 GPIO | Notes |
| --- | --- | --- |
| SWD `SWDIO` / JTAG `TMS` / cJTAG `TMSC` | GPIO16 | Bidirectional |
| SWD `SWCLK` / JTAG `TCK` / cJTAG `TCKC` | GPIO17 | Clock |
| JTAG `TDI` | GPIO15 | Standard JTAG only |
| JTAG `TDO` | GPIO7 | Standard JTAG only |
| Telink `SWS` | GPIO8 | Open-drain single-wire with internal weak pull-up |
| `nRESET` | GPIO6 | Open-drain active-low, shared across protocols — do **not** connect two targets simultaneously |
| UART `TX` / `RX` | GPIO4 / GPIO5 | Dedicated USB-to-UART bridge; optional MSP430 ROM BSL P1.1/P2.2 fallback |
| MSP430 `SBWTDIO` / `NRST` | GPIO11 | Dedicated Bank-0 pin; bidirectional SBW data/reset |
| MSP430 `SBWTCK` / `TEST` | GPIO12 | Dedicated Bank-0 pin; SBW clock/test |

All I/O is **3.3 V**. Share `GND` with the target board and verify voltage compatibility before wiring.

## Compatibility & Build

- Uses a compact partition table (`partitions.csv`, `< 1.1 MB` total, no PSRAM required), so the same firmware works on **4 MB / 8 MB / 16 MB ESP32-S3** boards (and 2 MB with `--flash_size detect`).
- Portable defaults are kept in `sdkconfig.defaults`.
- GitHub Actions workflow `.github/workflows/esp32s3-build.yml` runs the offline tests and builds downloadable firmware binaries automatically.
- Ready out-of-the-box for **TI CC26xx** (`tools/cc26xx_flash.py` with bundled BSD-3-Clause TI SRAM loader), **TI MSP430 SBW/BSL** (`tools/msp430.py`), and **Telink TLSR8xxx** (`tools/telink_sws.py`).

Requires **ESP-IDF 5.4.x** (tested with 5.4.1).

```powershell
cd projects/esp32s3
idf.py -p <PORT> build flash
```

For a clean rebuild:

```powershell
idf.py -p <PORT> fullclean build flash
```

## Host Tools & Tests

Install Python dependencies from [`tools/requirements.txt`](../../tools/requirements.txt), then run from the repository root:

```powershell
python tools/dap_check.py
python tools/dap_raw_probe.py
python tools/telink_sws.py info
python tools/msp430.py info
python tools/msp430.py probe
python tools/msp430.py backup stellar-m.bin
python tools/msp430.py flash firmware.hex --dry-run
python tools/msp430.py production-program firmware.hex --id STELLAR-0001 --backup-dir backups

# Offline unit tests
python -B -m unittest discover -s tests -v
gcc -std=c11 -Wall -Werror -Iprojects/esp32s3/main/swire tests/swire.c projects/esp32s3/main/swire/protocol.c -o swire-test.exe
.\swire-test.exe
gcc -std=c11 -Wall -Wextra -Werror -Iprojects/esp32s3/main tests/usb2uart_parity.c -o parity-test.exe
.\parity-test.exe
```

## Detailed Guides

- [ESP32-S3 Usage Guide (中文)](../../docs/ESP32S3-Guide.md)
- [ESP32-S3 TI CC26xx cJTAG Guide (中文)](../../docs/ESP32S3-CC26xx.md)
- [ESP32-S3 TI CC2510 CC Debug Guide (中文)](../../docs/CC2510.md)
- [ESP32-S3 TI MSP430 SBW/BSL Guide (中文)](../../docs/MSP430-SBW-BSL.md)
- [ESP32-S3 Telink SWire Guide (中文)](../../docs/ESP32S3-SWire.md)
- [Third-Party Notices](../../THIRD_PARTY_NOTICES.md)
