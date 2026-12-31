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
| MSP430 SBW protocol flow (`projects/esp32s3/main/msp430/sbw.c`) | `BSD-3-Clause` | Adapted from TI SLAU320AJ Replicator430 reference code, Copyright (c) 2016 Texas Instruments Incorporated; see notice below |
| `projects/HSLink-Pro/third_party_components/*` | Various | See `.gitmodules` and each submodule's own `LICENSE` |
| New additions (`projects/esp32s3/main/ccdebug/*`, `projects/esp32s3/main/msp430/*`, `projects/esp32s3/main/usb2uart_parity.h`, `projects/esp32s3/main/swire/*`, `projects/esp32s3/main/cjtag/gpio_snapshot.c`, `tools/*`, `tests/*`) | `GPL-3.0-or-later` | See [LICENSE-GPL-3.0](LICENSE-GPL-3.0) |

## Protocol References

- **TI SLAU320AJ** (MSP430 JTAG/SBW programming), **SLAU319AF** (MSP430 ROM BSL), **SLAS800** (MSP430G2x55) and **SLAU144K** (MSP430F2xx/G2xx Flash controller)

- **TI SLAA535A** (LaunchPad BSL entry pulse reference)

- **TI SWRS055G** (section 11) & **SWRA124** (CC2510 CC Debug protocol reference)

- **pvvx/TLSRPGM** (`TelinkSWire` protocol description)
- **pvvx/TlsrComSwireWriter** (`TLSR825xComFlasher.py`)
  - Used strictly as protocol references for the ESP32-S3 RMT SWire
    implementation (`projects/esp32s3/main/swire/`) and host tool
    (`tools/telink_sws.py`).


## Texas Instruments MSP430 Reference Code Notice

The MSP430 Spy-Bi-Wire timing and programming flow in
`projects/esp32s3/main/msp430/sbw.c` is adapted from the TI SLAU320
Replicator430 example code. The TI notice is:

```text
Copyright (C) 2016 Texas Instruments Incorporated

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice,
   this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
3. Neither the name of Texas Instruments Incorporated nor the names of its
   contributors may be used to endorse or promote products derived from this
   software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.
```
