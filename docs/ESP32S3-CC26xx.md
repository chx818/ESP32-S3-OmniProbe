# CherryDAP + cJTAG • TI CC26xx（ESP32-S3）

使用 ESP32-S3 运行本仓库固件，无需 OpenOCD 或 XDS110，即可直接通过 cJTAG（OScan1）诊断、备份、擦除并烧录 **TI CC2640R2F / CC26x0**。

内置主机工具位于 `tools/`，并附带源自 OpenOCD 的 TI 官方 BSD-3-Clause SRAM Flash Loader（`tools/loaders/cc26x0_algo.inc`）。

## 实测状态（诚实边界）

- 在真实 CC2640R2F 目标板上已验证：
  - `cjtag_diagnose.py` 只读 GPIO 快照与 cJTAG ID 读取（ICEPick `0xBB99A02F`）
  - `cjtag_target.py` ICEPick / CPU DAP（`0x4BA00477`）/ WUC 链路连接、通用 `DAP_JTAG_Sequence` 读写及整片 WUC 芯片擦除与 128 KiB 全读回校验
  - 基于同源 TI SRAM Flash Loader + `FlashTap` 打包时钟的 128 KiB 扇区擦写、逐扇区回读校验与复位启动
- 暂未在新整合固件版本上复测：
  - `DAP.c` / `CJTAG_DP.c` 的加速 `DAP_Transfer` 修复（本仓库烧录工具默认走稳妥的通用 `DAP_JTAG_Sequence` 路径，不依赖它）
  - 完整断点 / 单步调试

## 接线

| ESP32-S3 | CC26xx 目标板 | 说明 |
| --- | --- | --- |
| GPIO17 | `TCKC` / `TCK` | 时钟 |
| GPIO16 | `TMSC` / `TMS` | 双向数据 |
| GPIO6 | `nRESET` / `RESET_N` | 开漏低有效，切勿同时接两个目标板 |
| GND | GND | 必须共地 |
| 3V3 | VCC | 仅当目标板无供电且确认支持 3.3 V 输入时连接 |

> 无需连接 `TDI`、`TDO` 或 `UART`。电平为 3.3 V，切勿接入 5 V。

## 安装依赖

在仓库根目录执行：

```powershell
pip install -r tools/requirements.txt
```

## 常用操作（在仓库根目录运行）

### 1. 只读诊断（不擦写目标）

```powershell
python tools/cjtag_diagnose.py
python tools/cjtag_diagnose.py --read-id
```

### 2. 读取 ICEPick / CPU DAP / 内存

```powershell
python tools/cjtag_target.py --cpu --raw-memory
```

### 3. 读取目标信息与备份整片 Flash（默认 128 KiB）

```powershell
python tools/cc26xx_flash.py info
python tools/cc26xx_flash.py backup original-cc2640.bin
```

`backup` 会先做 ROM 突发/逐字读一致性对照，并拒绝覆盖已有文件。

### 4. 仅验证 SRAM Loader 启动（不改 Flash）

```powershell
python tools/cc26xx_flash.py flash firmware.bin --prepare-only
```

### 5. 烧录与校验

```powershell
python tools/cc26xx_flash.py flash firmware.bin
python tools/cc26xx_flash.py verify firmware.bin
```

工具默认校验 Cortex-M3 向量表及 CCFG 的擦除/DAP 解锁位，防止误刷锁死芯片；仅擦写与当前内容不同的 4 KiB 扇区，逐扇区回读校验，结束后执行系统复位和物理 `nRESET` 复位。

如需指定特定芯片（防止接错板子），可加 `--expect-ble-addr AA:BB:CC:DD:EE:FF`。

### 6. 整片 WUC 擦除（破坏性操作）

> 经验提示：如果全新或受保护的 CC2640R2F 在首次逐扇区擦写时返回 TI Loader 错误 `0x00040102`，请在确认完成备份并核对芯片后，先执行一次整片 WUC 擦除，再重新执行 `flash`。

```powershell
python tools/cc26xx_flash.py erase --yes-erase
```

## 参考

- TI `SWCU117I` 第 5.3 / 5.8 节（ICEPick、WUC 与芯片擦除流程）
- OpenOCD `contrib/loaders/flash/cc26xx/`（TI BSD-3-Clause SRAM Flash Loader）
