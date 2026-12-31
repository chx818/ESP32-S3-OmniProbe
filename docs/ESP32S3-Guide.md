# ESP32-S3 CherryDAP 使用指南

本文档面向基于 ESP32-S3 运行 CherryDAP（CMSIS-DAP v2.1）多协议调试器的日常使用与重新烧录。Telink SWire 的协议细节与验收流程见 [ESP32S3-SWire.md](ESP32S3-SWire.md)。

## 固件概况

| 项目 | 说明 |
| --- | --- |
| 协议栈 | CMSIS-DAP v2.1（WinUSB 免驱） |
| USB VID/PID | `0D28:0204` |
| 接口 0 | `CherryUSB CMSIS-DAP`（WinUSB） |
| 接口 1 | USB CDC 串口（USB 转 UART 桥） |
| 未实现功能 | SWO 跟踪、MSC 拖放烧录、官方 BDT 兼容层 |

## 引脚映射（统一固件，无需切换固件）

| 功能 | ESP32-S3 GPIO | 说明 |
| --- | --- | --- |
| SWD `SWDIO` / JTAG `TMS` / cJTAG `TMSC` | GPIO16 | 双向数据 |
| SWD `SWCLK` / JTAG `TCK` / cJTAG `TCKC` | GPIO17 | 时钟 |
| JTAG `TDI` | GPIO15 | 仅标准 JTAG |
| JTAG `TDO` | GPIO7 | 仅标准 JTAG |
| Telink `SWS` | GPIO8 | 单线开漏，内部弱上拉 |
| `nRESET` | GPIO6 | 开漏低有效，各协议共用，切勿同时连接两个目标板 |
| UART `TX` | GPIO4 | 接目标 RX |
| UART `RX` | GPIO5 | 接目标 TX |
| MSP430 `SBWTDIO` / `NRST` | GPIO11 | 专用 Bank-0 双向 SBW 数据/复位 |
| MSP430 `SBWTCK` / `TEST` | GPIO12 | 专用 Bank-0 SBW 时钟/测试 |

> 电平为 3.3 V。目标板独立供电并与探针共地（GND）；若目标板无供电且明确允许 3.3 V 输入，再由探针 3V3 供电。切勿向 3.3 V 目标板或断电目标板灌入 5 V / 反向电压。

## 上位机使用

- **pyOCD**：
  ```powershell
  python -m pyocd list                      # 确认识别到 CherryUSB CMSIS-DAP
  python -m pyocd cmd -t <target-name>      # 替换为实际目标型号
  ```
- **OpenOCD**：`interface cmsis-dap`（v2 走 WinUSB）
- **Keil / IAR**：调试器选择 CMSIS-DAP，端口选择 SWD

默认 SWD 时钟为 1 MHz，可在上位机中调整。

## 编译与烧录

工程使用精简分区表（`projects/esp32s3/partitions.csv`，总占用 `< 1.1 MB`，不依赖 PSRAM），可直接适配常见 **4 MB / 8 MB / 16 MB** ESP32-S3 开发板。默认可移植配置保存在 `projects/esp32s3/sdkconfig.defaults`。

需要 **ESP-IDF 5.4.x** 环境（实测版本 5.4.1）。在已加载 ESP-IDF 环境的终端中执行：

```powershell
cd projects/esp32s3
idf.py -p <PORT> build flash
```

如需干净重编：

```powershell
idf.py -p <PORT> fullclean build flash
```

> 请将 `<PORT>` 替换为 ESP32-S3 板载 USB-UART 烧录口（如 CH343 对应串口号），不要与 CherryDAP 提供的 CDC 桥接串口混淆。Windows 下请确保仓库位于纯英文路径（无中文字符），否则 ESP-IDF 5.4 / GCC 14 可能报 `Illegal byte sequence`。

## 更换引脚

- SWD / JTAG / cJTAG / UART / nRESET：`projects/esp32s3/main/port_common.h`
- Telink SWire：`projects/esp32s3/main/swire/swire.h`（`SWIRE_GPIO`）

修改后重新编译并烧录即可。MSP430 专用引脚在 `projects/esp32s3/main/msp430/sbw.c` 的 `SBW_TDIO`/`SBW_TCK`。

## 工具脚本

主机端依赖见 [`tools/requirements.txt`](../tools/requirements.txt)：

```powershell
pip install -r tools/requirements.txt
```

- `tools/cjtag_diagnose.py`：cJTAG 只读诊断与 GPIO 寄存器快照
- `tools/cjtag_target.py`：TI CC26xx ICEPick / WUC / ARM DAP 访问
- `tools/cc26xx_flash.py`：TI CC2640R2F / CC26x0 备份、擦除、烧录与校验（内置 BSD-3-Clause TI SRAM Loader，无需 OpenOCD），详见 [ESP32S3-CC26xx.md](ESP32S3-CC26xx.md)
- `tools/dap_check.py`：基于 pyOCD 的 CMSIS-DAP 冒烟测试（无需接目标板）
- `tools/dap_raw_probe.py`：绕过 pyOCD，通过 `pyusb` 直接检查 USB 能力位与 `DAP_Connect` 端口
- `tools/telink_sws.py`：Telink SWire（TLSR8359F512ET32）识别、备份、校验与烧录工具，详见 [ESP32S3-SWire.md](ESP32S3-SWire.md)
- `tools/msp430.py`：TI MSP430 Spy-Bi-Wire 探测/备份/校验/整片或段级烧录（`.bin/.hex/.txt/.elf`）、InfoB 节点 ID、生产 QA 流程与 BSL 工具，详见 [MSP430-SBW-BSL.md](MSP430-SBW-BSL.md)

```powershell
python tools/dap_check.py
python tools/dap_raw_probe.py
```

## 相对上游的主要改动说明

1. `DAP/Source/DAP.c`：
   - `DAP_JTAG_IDCode()` 初始化 `uint32_t data = 0`，修复 GCC 14 警告及潜在未初始化读取。
   - `DAP_JTAG_Transfer()` 按当前 `debug_port` 分发 `JTAG_IR` / `CJTAG_IR`。
2. `DAP/Source/DAP_vendor.c`：接入只读 GPIO 快照诊断命令（`0x9F` / `ID_DAP_Vendor31`）。
3. `dap_main.c`：在已知 USB 实际包长处分发 ESP32-S3 专属 SWire 厂商命令（`0x9E` / `ID_DAP_Vendor30`）。
4. `projects/esp32s3/main/`：新增 `cjtag/`（基于 BSD-3-Clause 的 `CJTAG_DP.c` 移植与只读 `gpio_snapshot.c`）与 `swire/`（基于 RMT 的单线收发模块）。
5. `projects/esp32s3/main/DAP_config.h`：启用 `DAP_CJTAG`，显式配置 GPIO 复用与开漏 `nRESET`，定义 `DAP_CPU_CLOCK`。
6. `projects/esp32s3/main/CMakeLists.txt`：加入 `cjtag/*.c`、`swire/*.c`、`esp_driver_rmt`、`CHERRYDAP_SWIRE=1` 及 GCC 14 兼容选项 `-Wno-error=maybe-uninitialized`。
