# Third-Party Notices and Licensing

This repository combines upstream permissive components with newly authored
additions licensed under **GPL-3.0-or-later**. Each component retains its own
original copyright and license notice.

> Compatibility note: Per FSF licensing compatibility guidance,
> **Apache-2.0** and **BSD-3-Clause** are compatible with **GPL-3.0-or-later**
> (whereas GPL-2.0-only would not be compatible with Apache-2.0). Combined
> firmware binaries incorporating GPL-3.0-or-later modules are distributed under
> GPL-3.0-or-later terms while preserving all upstream notices below.

## License Matrix

| Component / Path | License | Notes |
| --- | --- | --- |
| Upstream CherryDAP (`dap_main.c`, `dap_main.h`, `projects/*` base) | `Apache-2.0` | See [LICENSE](LICENSE) |
| `DAP/` (ARM Limited / ARMmbed DAPLink) | `Apache-2.0` | Retain original file headers |
| `CherryUSB/` (submodule) | `Apache-2.0` | See `CherryUSB/LICENSE` |
| `CherryRB/` (submodule) | `Apache-2.0` | See `CherryRB/LICENSE` |
| `projects/esp32s3/main/cjtag/CJTAG_DP.c`, `CJTAG_DP.h` | `BSD-3-Clause` | Copyright (c) 2025 `runcheng,lu`; ported from `projects/HSLink-Lite/CJTAG_DP/` |
| `tools/loaders/cc26x0_algo.inc` | `BSD-3-Clause` | Copyright (c) 2017-2018 Texas Instruments Incorporated; prebuilt from OpenOCD `contrib/loaders/flash/cc26xx/` |
| `projects/HSLink-Pro/third_party_components/*` | Various | See `.gitmodules` and each submodule's own `LICENSE` |
| New additions (`projects/esp32s3/main/ccdebug/*`, `projects/esp32s3/main/swire/*`, `projects/esp32s3/main/cjtag/gpio_snapshot.c`, `tools/*`, `tests/*`) | `GPL-3.0-or-later` | See [LICENSE-GPL-3.0](LICENSE-GPL-3.0) |

## Protocol References

- **TI SWRS055G** (section 11) & **SWRA124** (CC2510 CC Debug protocol reference)

- **pvvx/TLSRPGM** (`TelinkSWire` protocol description)
- **pvvx/TlsrComSwireWriter** (`TLSR825xComFlasher.py`)
  - Used strictly as protocol references for the ESP32-S3 RMT SWire
    implementation (`projects/esp32s3/main/swire/`) and host tool
    (`tools/telink_sws.py`).
