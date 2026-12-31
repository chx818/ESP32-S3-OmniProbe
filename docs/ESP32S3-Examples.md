# ESP32-S3 CherryDAP 端到端用例与排障速查

本文档提供从零开始可复制执行的完整操作用例。接线细节、协议说明与完整参数分别见 [ESP32S3-Guide.md](ESP32S3-Guide.md)、[ESP32S3-CC26xx.md](ESP32S3-CC26xx.md)、[CC2510.md](CC2510.md)、[MSP430-SBW-BSL.md](MSP430-SBW-BSL.md) 与 [ESP32S3-SWire.md](ESP32S3-SWire.md)。

> **通用前提**：所有 IO 均为 **3.3 V**；务必共地（`GND`）；`GPIO6`（`nRESET`）为多协议共用复位线，**一次只接一个目标板**。在仓库根目录运行以下命令前，请先执行 `pip install -r tools/requirements.txt`。

---

## 用例 1：全新 ESP32-S3 刷成探针并自检

1. 从 [Releases](https://github.com/chx818/ESP32-S3-OmniProbe/releases/latest) 下载 `CherryDAP-ESP32S3-merged.bin` 与 `SHA256SUMS.txt`。
2. 接到 ESP32-S3 的 **烧录串口**（如板载 CH343），从 `0x0` 一键刷入（适配 4 MB / 8 MB / 16 MB Flash，无需 PSRAM）：

   ```powershell
   python -m esptool --chip esp32s3 -b 460800 --before default_reset --after hard_reset write_flash --flash_mode dio --flash_size detect --flash_freq 80m 0x0 CherryDAP-ESP32S3-merged.bin
   ```

3. 改接到 ESP32-S3 的 **原生 USB 口**（或双口板同时插着），运行无目标板自检：

   ```powershell
   python tools/dap_raw_probe.py
   ```

   正常应能看到探针枚举为 `0D28:0204`、固件版本 `esp32s3-multiprotocol-1.1.0`，以及 `SWD`、`JTAG`、`cJTAG` 三个端口均可连接。若已安装可选依赖 `pyocd`，也可运行：

   ```powershell
   python tools/dap_check.py
   ```

---

## 用例 2：TI CC2640R2F 备份 → 烧录 → 校验（cJTAG）

接线：`GPIO17 → TCKC`，`GPIO16 → TMSC`，`GPIO6 → nRESET`，`GND → GND`（目标无供电且支持 3.3 V 时再接 `3V3 → VCC`）。

```powershell
# 1. 只读诊断：释放引脚并检查 GPIO 状态与目标 ID
python tools/cjtag_diagnose.py --read-id

# 2. 查看目标 ICEPick / CPUID / 出厂 BLE 地址 / CCFG 配置
python tools/cc26xx_flash.py info

# 3. 备份完整 128 KiB Flash（拒绝覆盖同名文件）
python tools/cc26xx_flash.py backup backup-cc2640.bin

# 4. 可选：仅测试 SRAM Flash Loader 启动，不改动目标 Flash
python tools/cc26xx_flash.py flash firmware.bin --prepare-only

# 5. 烧录并逐扇区回读校验（如要防接错板子，可加 --expect-ble-addr AA:BB:CC:DD:EE:FF）
python tools/cc26xx_flash.py flash firmware.bin

# 6. 独立全片校验
python tools/cc26xx_flash.py verify firmware.bin
```

预期关键信息：
- `cjtag_diagnose.py --read-id`：低 28 位为 `0x0B99A02F`（如 `0xBB99A02F`）。
- `cc26xx_flash.py info`：`CPUID: 0x412FC231`。
- 若全新或受保护板在首次逐扇区擦除时报 TI Loader 错误 `0x00040102`，在确认已完成备份后，先执行一次 WUC 整片擦除再重试 `flash`：

  ```powershell
  python tools/cc26xx_flash.py erase --yes-erase
  python tools/cc26xx_flash.py flash firmware.bin
  ```

---

## 用例 3：Telink TLSR8359 备份 → 解锁写保护烧录 → 校验（SWire）

接线：`GPIO8 → SWS`（PA7），`GPIO6 → nRESET`，`GND → GND`（目标无供电且支持 3.3 V 时再接 `3V3 → VCC`；如目标带电池供电则**不要**再接 `3V3`）。

```powershell
# 1. 仅查询探针 SWire 扩展（不发波形）
python tools/telink_sws.py info

# 2. 可选：GPIO8 完全悬空时做硬件回环自检
python tools/telink_sws.py loopback

# 3. 自动复位并读取芯片 ID（TLSR8359F512ET32 常见返回 0x5562 / rev 0x01）
python tools/telink_sws.py --reset id

# 4. 双块长（48B / 47B）+ 127 个扇区边界校验备份整片 512 KiB
python tools/telink_sws.py --reset backup backup-tlsr8359.bin

# 5. 烧录新固件（仅更新有差异的 4 KiB 扇区，--unlock-protect 临时清除并自动恢复易失性 BP 写保护）
python tools/telink_sws.py --reset flash firmware.bin --backup backup-tlsr8359.bin --expect-id 0x5562 --offset 0 --unlock-protect

# 6. 独立回读校验并重启目标
python tools/telink_sws.py --reset verify firmware.bin --offset 0
python tools/telink_sws.py restart
```

> 若新固件只是局部补丁或位于非 0 偏移，请把 `--offset 0` 改成核实过的字节偏移；`backup` 与 `flash` 之间请勿断线重接其他板子。

---

## 用例 4：作为普通 ARM SWD 调试器 + USB 转串口

- **SWD 接线**：`GPIO16 → SWDIO`，`GPIO17 → SWCLK`，`GPIO6 → nRESET`（可选），`GND → GND`。
  - **pyOCD**：
    ```powershell
    python -m pyocd list
    python -m pyocd cmd -t <target-name>
    ```
  - **OpenOCD**：选择 `interface cmsis-dap`（v2 走 WinUSB，无需装驱动）。
- **USB 转串口（CDC）**：`GPIO4`（TX）→ 目标 RX，`GPIO5`（RX）← 目标 TX，共地；打开系统枚举出的 CherryDAP CDC 串口即可（波特率跟随目标板）。

---

## 用例 5：TI MSP430（SBW / 可选 ROM BSL）

SBW 接线：`GPIO11 → NRST`（SBWTDIO），`GPIO12 → TEST`（SBWTCK），`GND → GND`（目标无电池且允许探针供电时再接 `3V3 → VCC`）。完整参数、InfoA-D 保护与 BSL 兜底见 [MSP430-SBW-BSL.md](MSP430-SBW-BSL.md)。

```powershell
# 1. 查询探针 MSP430 SBW 扩展
python tools/msp430.py info

# 2. 探测目标（G2x55 常见返回 JTAG ID 0x89 / Device ID 0x2955）
python tools/msp430.py probe

# 3. 备份完整主 Flash + Info 区
python tools/msp430.py backup backup-msp430.bin

# 4. 烧录演练与实际烧写（支持 .bin / .hex / .txt / .elf；InfoA 永不写入）
python tools/msp430.py flash firmware.hex --dry-run
python tools/msp430.py flash firmware.hex

# 5. 单板生产流程（自动备份、节点 ID、校验、QA CSV）
python tools/msp430.py production-program firmware.hex --id NODE-0001 --backup-dir backups
```

> 注意：`bsl-*` 命令需额外飞线 `GPIO4/5` 到目标 BSL 引脚，并安装 `tools/requirements.txt` 中的 `pyserial`。

---

## 用例 6：TI CC2510（CC Debug）

接线：`GPIO16 → P2_1`（DD），`GPIO17 → P2_2`（DC），`GPIO6 → RESET_N`（仅限专用 3.3 V 复位线），`GND → GND`。完整锁位刷新与擦除说明见 [CC2510.md](CC2510.md)。

```powershell
# 1. 查询探针 CC Debug 扩展
python tools/cc2510.py info

# 2. 识别芯片 ID 与锁定位状态（CC2510F32 常见返回 8104）
python tools/cc2510.py id --drive-reset

# 3. 备份主 Flash（按型号选 --kib 8 / 16 / 32）
python tools/cc2510.py backup --kib 32 tag01.bin

# 4. 烧录空片（更新已有固件加 --replace）并校验
python tools/cc2510.py flash --drive-reset firmware.bin
python tools/cc2510.py verify --kib 32 firmware.bin
```

> 若芯片处于锁定状态（`B6`），请先确认是否已授权整片擦除，再使用 `python tools/cc2510.py erase --drive-reset --confirm ERASE-F32`（探针不自动重试）。

---

## 常见报错速查

| 现象 | 常见原因与处理 |
| --- | --- |
| `probe not found (0D28:0204)` | 插到了 CH343 烧录口而非原生 USB 口；或探针尚未刷入本固件。 |
| `DAP port busy` | 另一个调试软件（pyOCD / OpenOCD / Keil）正占用 CMSIS-DAP；退出后再跑 SWire / cJTAG 工具。 |
| Windows 编译报 `Illegal byte sequence` | 仓库位于含中文字符的路径下；移至纯英文路径再运行 `idf.py build`。 |
| `TLSR8359` 一直 `no SWire reply` | 目标已休眠或接线松动；接好 `GPIO6 → nRESET` 后加 `--reset`，必要时检查共地或增加 2.2 kΩ 上拉。 |
| `Flash write protection is active (SR1=0x2c)` | 芯片出厂开启了 BP 写保护；确认备份无误后给 `telink_sws.py flash` 加上 `--unlock-protect`。 |
| `CC26xx` 逐扇区擦除报 `0x00040102` | 目标处于保护/需整片擦除状态；确认备份后先跑 `cc26xx_flash.py erase --yes-erase` 再 `flash`。 |
| 刷完目标不启动 | 运行 `python tools/telink_sws.py restart` 或给目标板重新上电。 |
| `MSP430` 找不到设备或 ID 异常 | 检查 `GPIO11`（NRST）/ `GPIO12`（TEST）与共地，确认未与电池同时接 `3V3`。 |
| `Invalid CC debug status`（CC2510） | 检查 `GPIO16/17/6` 接线与供电，重新确认 `id --drive-reset` 状态；不要把链路故障当成重新锁定或自动执行整片擦除。 |
