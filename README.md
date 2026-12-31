# CherryDAP ESP32-S3 多协议调试烧录探针

**中文** | [English](README_en.md)

> A single-firmware **ESP32-S3** multi-protocol probe supporting ARM SWD, JTAG, TI cJTAG (CC26xx), TI CC Debug (CC2510), TI MSP430 Spy-Bi-Wire/BSL, Telink SWire (TLSR8xxx), and USB-to-UART, with bundled host tools (no OpenOCD or XDS110 required). See [README_en.md](README_en.md) for the English version.

随便找一块 **ESP32-S3** 开发板（4 MB / 8 MB / 16 MB Flash，无需 PSRAM），刷入本仓库的同一份固件，即可同时提供 **ARM SWD**、**标准 JTAG**、**TI cJTAG（CC26xx）**、**TI CC Debug（CC2510）**、**TI MSP430 SBW/BSL**、**Telink SWire（TLSR8xxx）** 和 **USB 转串口（CDC）**；配套主机工具开箱即用，无需另装 OpenOCD 或购买 XDS110。

本项目基于上游 [CherryDAP](https://github.com/cherry-embedded/CherryDAP)（CMSIS-DAP v2.1，WinUSB）、[CherryUSB](https://github.com/sakumisu/CherryUSB) 与 [ARMmbed DAPLink](https://github.com/ARMmbed/DAPLink) 扩展整理。

## 功能与实测状态

| 协议 / 功能 | ESP32-S3 引脚 | 状态 |
| --- | --- | --- |
| **CMSIS-DAP v2.1**（WinUSB，`0D28:0204`） | 原生 USB | 已在 ESP32-S3 实测通过 |
| **SWD**（默认端口） | `GPIO16`（SWDIO）、`GPIO17`（SWCLK） | 已验证探针连接 |
| [TI CC Debug / CC2510](docs/CC2510.md) | `GPIO16`（P2_1 / DD）、`GPIO17`（P2_2 / DC）、`GPIO6`（RESET_N） | GU440 F32 已实测识别、按页编程及全片回读校验，使用 --drive-reset |
| [TI MSP430 SBW / BSL](docs/MSP430-SBW-BSL.md) | `GPIO11`（SBWTDIO/NRST）、`GPIO12`（SBWTCK/TEST）；可选 `GPIO4/5` BSL UART | 协议 v2，G2x55（HS_EL5102-0_V2-4）已实机通过：持续 halt 的整片/段级擦写、`.bin/.hex/.txt/.elf` 输入、自动回滚、InfoB `CDID` 节点 ID、InfoC/D 工厂数据防误写、InfoA 永不写、单板生产流程与 QA CSV、单 ID 批处理；BSL 仅离线测试（待飞线），G2553 路径未实板验证 |
| **标准 JTAG** | `GPIO16`（TMS）、`GPIO17`（TCK）、`GPIO15`（TDI）、`GPIO7`（TDO） | 已验证探针连接 |
| **TI cJTAG（OScan1）/ CC26xx** | `GPIO16`（TMSC）、`GPIO17`（TCKC）、`GPIO6`（nRESET） | 通用 `DAP_JTAG_Sequence` 路径已在 CC2640R2F 实测通过（ICEPick/DAP/WUC 擦除、全片读回、TI SRAM Loader 烧录）；`DAP_Transfer` 分发修复已编译，待上板复测 |
| **Telink SWire / TLSR8359** | `GPIO8`（SWS）、`GPIO6`（nRESET） | 已在 TLSR8359F512ET32 实测回环、空载超时、端口互斥、自动复位、停机、ID 读取（`0x5562`/`0x01`）、绝对地址 512 KiB Flash 读取、擦除、写入与回读校验（支持 `flash --unlock-protect` 临时解除并自动恢复易失性写保护） |
| **USB 转串口（CDC）** | `GPIO4`（TX）、`GPIO5`（RX） | 已验证枚举并打开；已修复 CDC 偶校验映射（0=None/1=Odd/2=Even），支持 G2755 BSL 9600 8E1 |
| 只读 GPIO 快照（`0x9F`） | — | 已验证 |
| SWO / MSC 拖放烧录 / `RESET_TARGET` / 官方 Telink BDT | — | 未实现（复位使用 `nRESET` 引脚） |

> **安全提示**：所有 IO 均为 **3.3 V** 电平。接线前务必共地（GND）并确认目标板电平兼容；`GPIO6`（`nRESET`）为多协议共用复位线，**切勿同时连接两个目标板**。

## 快速上手

### 1. 给 ESP32-S3 刷入探针固件

固件采用精简分区表（`projects/esp32s3/partitions.csv`，总占用 `< 1.1 MB`），直接适配常见 **4 MB / 8 MB / 16 MB** ESP32-S3（2 MB 配合 `--flash_size detect` 也可装下）。

**方式 A — 直接刷写预编译固件**：前往 [Releases](https://github.com/chx818/ESP32-S3-OmniProbe/releases/latest) 下载固件（推荐直接用合并单文件 `CherryDAP-ESP32S3-merged.bin`，也提供分文件与 `SHA256SUMS.txt`）：

```powershell
# 推荐：合并单文件，从 0x0 直接刷入
python -m esptool --chip esp32s3 -b 460800 --before default_reset --after hard_reset write_flash --flash_mode dio --flash_size detect --flash_freq 80m 0x0 CherryDAP-ESP32S3-merged.bin

# 或分文件刷入
python -m esptool --chip esp32s3 -b 460800 --before default_reset --after hard_reset write_flash --flash_mode dio --flash_size detect --flash_freq 80m 0x0 bootloader.bin 0x8000 partition-table.bin 0x10000 CherryDAP.bin
```

**方式 B — 源码编译**（需要 ESP-IDF 5.4.x，实测 5.4.1；Windows 下请保持仓库在纯英文路径）：

```powershell
cd projects/esp32s3
idf.py -p <PORT> build flash
```

### 2. 安装主机端依赖

```powershell
pip install -r tools/requirements.txt
```

### 3. 诊断与烧录 TI CC26xx（cJTAG，无需 OpenOCD）

已内置源自 OpenOCD 的 TI BSD-3-Clause SRAM Flash Loader（`tools/loaders/cc26x0_algo.inc`）：

```powershell
python tools/cjtag_diagnose.py --read-id
python tools/cc26xx_flash.py info
python tools/cc26xx_flash.py backup original-cc2640.bin
python tools/cc26xx_flash.py flash firmware.bin
python tools/cc26xx_flash.py verify firmware.bin
```

接线、WUC 整片擦除与完整说明见 [docs/ESP32S3-CC26xx.md](docs/ESP32S3-CC26xx.md)。

### 4. 诊断与烧录 TI CC2510（CC Debug）

仅用于专用 3.3 V `RESET_N` 引脚（不要与共享复位线同时连接多个目标）：

```powershell
python tools/cc2510.py info
python tools/cc2510.py id --drive-reset
python tools/cc2510.py backup --kib 32 tag01.bin
python tools/cc2510.py flash --drive-reset firmware.bin
python tools/cc2510.py verify --kib 32 firmware.bin
```

接线、锁位刷新与擦除说明见 [docs/CC2510.md](docs/CC2510.md)。

### 5. 读取与烧录 Telink TLSR8xxx（SWire）

```powershell
python tools/telink_sws.py info
python tools/telink_sws.py --reset id
python tools/telink_sws.py --reset backup original.bin
python tools/telink_sws.py --reset verify original.bin
```

接线、绝对地址读取修复及擦写安全校验见 [docs/ESP32S3-SWire.md](docs/ESP32S3-SWire.md)。

### 6. 读取与烧录 TI MSP430（SBW / BSL）

```powershell
python tools/msp430.py info
python tools/msp430.py probe
python tools/msp430.py backup stellar-m.bin
python tools/msp430.py verify stellar-m.bin
python tools/msp430.py flash firmware.hex --dry-run
# 完整镜像默认整片擦除；--incremental 只更新变化段；局部镜像支持 --address
python tools/msp430.py flash firmware.hex --incremental
python tools/msp430.py flash patch.bin --address 0x8200
# 节点 ID 写入 InfoB 0x1080
python tools/msp430.py read-id
python tools/msp430.py write-id --id STELLAR-0001
# 生产流程：自动备份 + 节点 ID + 烧录 + 复位复探 + CSV 报告
python tools/msp430.py production-program firmware.hex --id STELLAR-0001 --backup-dir backups
# 顺序批处理 IDs（每片换板前提示）
python tools/msp430.py batch-program firmware.hex --ids-file ids.txt --backup-dir backups
```

接线、安全保护、协议和 BSL 说明见 [docs/MSP430-SBW-BSL.md](docs/MSP430-SBW-BSL.md)。该工具只选择产品名为 `CherryUSB CMSIS-DAP` 的原生 USB 接口，不会误选另一台同名 VID/PID 的调试器。

### 7. 通用 CMSIS-DAP 自检

```powershell
python tools/dap_raw_probe.py
python tools/dap_check.py   # 需要可选依赖 pyocd
```

## 常见用例

完整的从零操作步骤、预期输出与报错速查表见 **[docs/ESP32S3-Examples.md](docs/ESP32S3-Examples.md)**，涵盖：

1. **全新 ESP32-S3 刷机与无目标板自检**（`esptool` + `dap_raw_probe.py`）
2. **TI CC2640R2F 备份 / 烧录 / 校验**（含 `0x00040102` 整片擦除排错）
3. **Telink TLSR8359 备份 / `--unlock-protect` 解锁写保护烧录 / 校验**
4. **普通 ARM SWD（pyOCD / OpenOCD）与 USB 转串口 CDC**
5. **TI MSP430（SBW / 可选 ROM BSL）探测 / 备份 / InfoA 保护 / 烧录 / 生产流程**（详见 [MSP430 指南](docs/MSP430-SBW-BSL.md)）
6. **TI CC2510（CC Debug）识别 / 备份 / F32 分页烧录 / 校验**（详见 [CC2510 指南](docs/CC2510.md)）

## 离线单元测试

```powershell
python -B -m unittest discover -s tests -v
gcc -std=c11 -Wall -Werror -Iprojects/esp32s3/main/swire tests/swire.c projects/esp32s3/main/swire/protocol.c -o swire-test.exe
.\swire-test.exe
gcc -std=c11 -Wall -Wextra -Werror -Iprojects/esp32s3/main tests/usb2uart_parity.c -o parity-test.exe
.\parity-test.exe
```

## 目录结构

- `projects/esp32s3/` — ESP32-S3 探针固件（`cjtag/`、`ccdebug/`、`msp430/`、`swire/`、`partitions.csv`、`sdkconfig.defaults`）
- `tools/` — 主机端工具（`cjtag_diagnose.py`、`cjtag_target.py`、`cc26xx_flash.py`、`cc2510.py`、`msp430.py`、`telink_sws.py`、`dap_check.py`、`dap_raw_probe.py`、`loaders/cc26x0_algo.inc`）
- `tests/` — Python 与 C 离线单元测试
- `docs/` — [使用指南](docs/ESP32S3-Guide.md)、[CC26xx 指南](docs/ESP32S3-CC26xx.md)、[CC2510 指南](docs/CC2510.md)、[MSP430 SBW/BSL 指南](docs/MSP430-SBW-BSL.md)、[SWire 指南](docs/ESP32S3-SWire.md)
- `.github/workflows/esp32s3-build.yml` — 自动测试与 ESP32-S3 固件构建
- 保留未动的上游其他板卡工程：[bl616](projects/bl616/README.md)、[HSLink-Lite](projects/HSLink-Lite/README.md)、[HSLink-Pro](projects/HSLink-Pro/README.md)

## 许可证与致谢

本仓库包含宽松许可的上游组件，以及采用 **`GPL-3.0-or-later`** 许可的新增代码（`Apache-2.0` 与 `BSD-3-Clause` 均兼容 `GPL-3.0-or-later`；合并后的固件二进制按 `GPL-3.0-or-later` 条款分发）：

- **Apache-2.0**（[LICENSE](LICENSE)）：上游 CherryDAP、CherryUSB、CherryRB 与 ARMmbed `DAP/`
- **BSD-3-Clause**：`projects/esp32s3/main/cjtag/CJTAG_DP.c/.h`（`Copyright (c) 2025 runcheng,lu`）、`tools/loaders/cc26x0_algo.inc`（`Copyright (c) 2017-2018 Texas Instruments Incorporated`）
- **GPL-3.0-or-later**（[LICENSE-GPL-3.0](LICENSE-GPL-3.0)）：`projects/esp32s3/main/ccdebug/*`、`projects/esp32s3/main/msp430/*`、`projects/esp32s3/main/usb2uart_parity.h`、`projects/esp32s3/main/swire/*`、`projects/esp32s3/main/cjtag/gpio_snapshot.c`、`tools/*.py`、`tests/*`

完整版权矩阵与协议参考来源见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。本项目不宣称原创 cJTAG、CC Debug、MSP430 SBW 或 Telink SWire 协议。
