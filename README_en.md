# CherryDAP ESP32-S3 Multi-Protocol Probe

[中文](README.md) | **English**

Turn almost any **ESP32-S3** board (4 MB / 8 MB / 16 MB Flash, no PSRAM required) into a single-firmware, multi-protocol debug and flashing probe for **ARM SWD**, **JTAG**, **TI cJTAG (CC26xx)**, **TI CC Debug (CC2510)**, **TI MSP430 Spy-Bi-Wire/BSL**, **Telink SWire (TLSR8xxx)**, and **USB-to-UART** — with no OpenOCD or XDS110 required for the bundled target tools.

Built on upstream [CherryDAP](https://github.com/cherry-embedded/CherryDAP) (CMSIS-DAP v2.1, WinUSB), [CherryUSB](https://github.com/sakumisu/CherryUSB), and [ARMmbed DAPLink](https://github.com/ARMmbed/DAPLink).

## Features & Verification Status

| Protocol / Feature | ESP32-S3 Pins | Status |
| --- | --- | --- |
| **CMSIS-DAP v2.1** (WinUSB, `0D28:0204`) | Native USB | Verified on ESP32-S3 |
| **SWD** (default port) | `GPIO16` (SWDIO), `GPIO17` (SWCLK) | Probe connect verified |
| TI CC Debug / CC2510 | `GPIO16` (P2_1 / DD), `GPIO17` (P2_2 / DC), `GPIO6` (RESET_N) | ID and lock status verified on GU440 via `python tools/cc2510.py id --drive-reset` (dedicated 3.3 V reset only). F32 page programming and full readback tested. See [CC2510](docs/CC2510.md). |
| TI MSP430 SBW / BSL | `GPIO11` (SBWTDIO/NRST), `GPIO12` (SBWTCK/TEST); optional `GPIO4/5` BSL UART | Protocol v2, verified on G2x55 (`HS_EL5102-0_V2-4`): CPU-halted full/segment erase and programming, `.bin/.hex/.txt/.elf` input, Intel HEX/TI-TXT hardware write, ELF hardware verify, dual-read backup, automatic rollback, InfoC/D factory-write guard, InfoB `CDID` node ID, `production-program` QA CSV flow and one-ID `batch-program`. InfoA is never written; target was restored to factory image after tests. BSL/UART is offline-tested only (wires not connected); G2553 path lacks hardware validation. See [MSP430 guide](docs/MSP430-SBW-BSL.md). |
| **Standard JTAG** | `GPIO16` (TMS), `GPIO17` (TCK), `GPIO15` (TDI), `GPIO7` (TDO) | Probe connect verified |
| **TI cJTAG (OScan1) / CC26xx** | `GPIO16` (TMSC), `GPIO17` (TCKC), `GPIO6` (nRESET) | Generic `DAP_JTAG_Sequence` path verified on CC2640R2F (ICEPick/DAP/WUC erase, full readback, SRAM loader flashing); `DAP_Transfer` dispatch fix compiled, pending hardware re-verification |
| **Telink SWire / TLSR8359** | `GPIO8` (SWS), `GPIO6` (nRESET) | Verified on TLSR8359F512ET32 for loopback, timeout, port exclusion, auto-reset, halt, ID read (`0x5562`/`0x01`), absolute-address 512 KiB Flash read, erase, write, and readback verification (supports `flash --unlock-protect` for volatile BP unlock & restore) |
| **USB2UART (CDC)** | `GPIO4` (TX), `GPIO5` (RX) | Enumerates and opens; CDC parity now maps 0=None / 1=Odd / 2=Even (9600 8E1 for G2755 BSL checked by compile/mapping tests) |
| Read-only GPIO snapshot (`0x9F`) | — | Verified |
| SWO trace / MSC drag-and-drop / `RESET_TARGET` / Telink BDT | — | Not implemented (reset uses `nRESET` pin) |

> **Hardware safety**: All I/O is **3.3 V**. Share `GND` with the target board and verify voltage compatibility before wiring. Do **not** connect two targets to the shared `GPIO6` (`nRESET`) line simultaneously.

## Quick Start

### 1. Flash an ESP32-S3 Board

The compact partition layout (`projects/esp32s3/partitions.csv`, `< 1.1 MB` total) fits **4 MB / 8 MB / 16 MB** ESP32-S3 boards (and 2 MB with `--flash_size detect`).

**Option A — Prebuilt binaries from Releases**: download from [Releases](https://github.com/chx818/ESP32-S3-OmniProbe/releases/latest) (single merged file `CherryDAP-ESP32S3-merged.bin`, separate `.bin` files, and `SHA256SUMS.txt`):

```powershell
# Recommended: single merged image at 0x0
python -m esptool --chip esp32s3 -b 460800 --before default_reset --after hard_reset write_flash --flash_mode dio --flash_size detect --flash_freq 80m 0x0 CherryDAP-ESP32S3-merged.bin

# Or flash separate files
python -m esptool --chip esp32s3 -b 460800 --before default_reset --after hard_reset write_flash --flash_mode dio --flash_size detect --flash_freq 80m 0x0 bootloader.bin 0x8000 partition-table.bin 0x10000 CherryDAP.bin
```

**Option B — Build from source** (ESP-IDF 5.4.x, tested with 5.4.1; on Windows keep the repository in an ASCII-only path):

```powershell
cd projects/esp32s3
idf.py -p <PORT> build flash
```

### 2. Install Host Tool Dependencies

```powershell
pip install -r tools/requirements.txt
```

### 3. Flash TI CC26xx (cJTAG, no OpenOCD needed)

Bundled TI BSD-3-Clause SRAM loader (`tools/loaders/cc26x0_algo.inc`):

```powershell
python tools/cjtag_diagnose.py --read-id
python tools/cc26xx_flash.py info
python tools/cc26xx_flash.py backup original-cc2640.bin
python tools/cc26xx_flash.py flash firmware.bin
python tools/cc26xx_flash.py verify firmware.bin
```

See [docs/ESP32S3-CC26xx.md](docs/ESP32S3-CC26xx.md) for wiring, WUC erase, and full options.

### 4. Identify / Flash TI CC2510 (CC Debug)

For targets with a dedicated 3.3 V `RESET_N` line only (do not share reset across multiple attached targets):

```powershell
python tools/cc2510.py info
python tools/cc2510.py id --drive-reset
python tools/cc2510.py backup --kib 32 tag01.bin
python tools/cc2510.py flash --drive-reset firmware.bin
python tools/cc2510.py verify --kib 32 firmware.bin
```

See [docs/CC2510.md](docs/CC2510.md) for wiring, lock-bit refresh, and erase details.

### 5. Read / Flash Telink TLSR8xxx (SWire)

```powershell
python tools/telink_sws.py info
python tools/telink_sws.py --reset id
python tools/telink_sws.py --reset backup original.bin
python tools/telink_sws.py --reset verify original.bin
```

See [docs/ESP32S3-SWire.md](docs/ESP32S3-SWire.md) for wiring, the absolute-address read fix, and Flash write safety checks.

### 6. Read / Flash TI MSP430 (SBW / BSL)

```powershell
python tools/msp430.py info
python tools/msp430.py probe
python tools/msp430.py backup stellar-m.bin
python tools/msp430.py verify stellar-m.bin
python tools/msp430.py flash firmware.hex --dry-run
# Full images default to full erase; --incremental updates changed 512 B segments only
python tools/msp430.py flash firmware.hex --incremental
python tools/msp430.py flash patch.bin --address 0x8200
python tools/msp430.py read-id
python tools/msp430.py write-id --id STELLAR-0001
python tools/msp430.py production-program firmware.hex --id STELLAR-0001 --backup-dir backups
python tools/msp430.py batch-program firmware.hex --ids-file ids.txt --backup-dir backups
```

See [docs/MSP430-SBW-BSL.md](docs/MSP430-SBW-BSL.md) for wiring, safety interlocks, protocol details, and BSL usage. The host tool selects only the native USB interface whose product string is `CherryUSB CMSIS-DAP`, avoiding a different CMSIS-DAP device with the same VID/PID.

### 7. General CMSIS-DAP Checks

```powershell
python tools/dap_raw_probe.py
python tools/dap_check.py   # requires optional pyocd
```

## Common Examples

Step-by-step copy-paste workflows, expected outputs, and a troubleshooting table are available in **[docs/ESP32S3-Examples.md](docs/ESP32S3-Examples.md)** (Chinese):

1. **Fresh ESP32-S3 probe flash & targetless self-test** (`esptool` + `dap_raw_probe.py`)
2. **TI CC2640R2F backup / flash / verify** (including `0x00040102` WUC erase fallback)
3. **Telink TLSR8359 backup / `--unlock-protect` flash / verify**
4. **Standard ARM SWD (pyOCD / OpenOCD) & USB-UART CDC**
5. **TI MSP430 (SBW / optional ROM BSL) probe / backup / InfoA protection / flash / production flow** (see [MSP430 guide](docs/MSP430-SBW-BSL.md))
6. **TI CC2510 (CC Debug) identify / backup / F32 page program / verify** (see [CC2510 guide](docs/CC2510.md))

## Offline Tests

```powershell
python -B -m unittest discover -s tests -v
gcc -std=c11 -Wall -Werror -Iprojects/esp32s3/main/swire tests/swire.c projects/esp32s3/main/swire/protocol.c -o swire-test.exe
.\swire-test.exe
gcc -std=c11 -Wall -Wextra -Werror -Iprojects/esp32s3/main tests/usb2uart_parity.c -o parity-test.exe
.\parity-test.exe
```

## Repository Layout

- `projects/esp32s3/` — ESP32-S3 probe firmware (`cjtag/`, `ccdebug/`, `msp430/`, `swire/`, `partitions.csv`, `sdkconfig.defaults`)
- `tools/` — Host utilities (`cjtag_diagnose.py`, `cjtag_target.py`, `cc26xx_flash.py`, `cc2510.py`, `msp430.py`, `telink_sws.py`, `dap_check.py`, `dap_raw_probe.py`, `loaders/cc26x0_algo.inc`)
- `tests/` — Offline Python and C unit tests
- `docs/` — [Usage Guide (中文)](docs/ESP32S3-Guide.md), [CC26xx Guide (中文)](docs/ESP32S3-CC26xx.md), [CC2510 Guide (中文)](docs/CC2510.md), [MSP430 SBW/BSL Guide (中文)](docs/MSP430-SBW-BSL.md), [SWire Guide (中文)](docs/ESP32S3-SWire.md)
- `.github/workflows/esp32s3-build.yml` — Automated tests and ESP32-S3 firmware build
- Other upstream board projects retained unchanged: [bl616](projects/bl616/README.md), [HSLink-Lite](projects/HSLink-Lite/README.md), [HSLink-Pro](projects/HSLink-Pro/README.md)

## Licensing & Attribution

This repository combines permissive upstream components with newly authored **`GPL-3.0-or-later`** additions (Apache-2.0 and BSD-3-Clause are compatible with GPL-3.0-or-later; combined binaries follow GPL-3.0-or-later terms):

- **Apache-2.0** ([LICENSE](LICENSE)): upstream CherryDAP, CherryUSB, CherryRB, and ARMmbed `DAP/`
- **BSD-3-Clause**: `projects/esp32s3/main/cjtag/CJTAG_DP.c/.h` (`Copyright (c) 2025 runcheng,lu`), `tools/loaders/cc26x0_algo.inc` (`Copyright (c) 2017-2018 Texas Instruments Incorporated`)
- **GPL-3.0-or-later** ([LICENSE-GPL-3.0](LICENSE-GPL-3.0)): `projects/esp32s3/main/ccdebug/*`, `projects/esp32s3/main/msp430/*`, `projects/esp32s3/main/usb2uart_parity.h`, `projects/esp32s3/main/swire/*`, `projects/esp32s3/main/cjtag/gpio_snapshot.c`, `tools/*.py`, `tests/*`

Protocol references and full attribution are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). This project does not claim originality for the cJTAG, CC Debug, MSP430 SBW, or Telink SWire protocols.
