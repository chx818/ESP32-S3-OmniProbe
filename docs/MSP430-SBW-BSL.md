# ESP32-S3 CherryDAP + MSP430 SBW / BSL

本文记录 ESP32-S3 CherryDAP 的 MSP430 扩展。固件使用独立的 CMSIS-DAP USB 厂商命令 **`0x9C` / `ID_DAP_Vendor28`**，不改变 SWD、标准 JTAG、cJTAG、CC Debug 和 Telink SWire 行为。

## 范围与实测状态

| 功能 | 状态 |
| --- | --- |
| Spy-Bi-Wire 进入、TAP 复位、熔丝检查、JTAG ID | **已实机验证**：MSP430G2755，`JTAG ID=0x89`，熔丝未吹 |
| Device ID、CPU 同步、halt/read/release | **已实机验证**：返回 `0x2955`，整片读取稳定 |
| 32 KiB 主 Flash + 256 B Info 区双读备份与回读校验 | **已实机验证**：两次整片读取一致，回读 SHA256 一致 |
| `FCTL3`/InfoA 只读诊断 | **已实机验证**：`FCTL3=0x9658`，`LOCKA=1`、`LOCK=1` |
| `ERASE_SEGMENT` / `ERASE_MAIN` / `WRITE_FLASH` | **已实机验证**：单段擦除/合成图样写入/回读/再擦除/原内容写回全部通过；整片 `ERASE_MAIN`、32 KiB 原厂镜像整片写回与回读全部通过，InfoA 与 `FCTL3` 未变 |
| 空闲自动释放、DAP 忙互斥、重复进出 | **已实机验证**：空闲 2.4 s 后拒绝 READ；DAP 连接时 ENTER 返回 BUSY；断开后正常；8 次连续 enter/read/leave 全部稳定 |
| 正常复位 `RESET` | **已实机验证**：复位后重新 probe 仍返回 `0x89/0x2955` |
| CPU 持续 halt 烧录会话（`FLASH_BEGIN/END`） | **已实机验证**：整片擦除、683 个 48 B 写入块与整片回读在同一 halt 会话内完成，结束后释放 CPU |
| `.bin/.hex/.txt/.elf` 镜像 | **已实机验证**：原始 `.bin`、Intel HEX、TI-TXT 实机烧写；MSP430 ELF `PT_LOAD` 实机只读校验；解析器离线测试覆盖错误校验和/重叠/越界/坏格式 |
| 512 B 段级增量更新 | **已实机验证**：只擦写变更段、保留同段未指定字节，回读整片一致；自动恢复路径有离线故障注入测试 |
| InfoB-D 安全读写与节点 ID | **已实机验证**：InfoB `0x1080` 写入/读取/冲突拒绝/替换/擦除；InfoD/InfoC 工厂数据默认拒绝写入；InfoA 始终不变 |
| 单板生产流程 `production-program` | **已实机验证**：自动探针/备份/节点 ID/增量或整片烧写/全片校验/复位后复探/QA CSV 报告；主 Flash 变化与无变化两条路径均通过 |
| 顺序批处理 `batch-program` | **已实机验证**（1 ID 单板回归）；多板换板提示、重复 ID 拒绝、失败行记录有离线测试 |
| ROM BSL 进场脉冲与 UART 协议 | 客户端、字节脉冲序列和离线帧测试完成；**BSL 飞线未接，尚未实机验证** |
| CDC 8E1 偶校验修复 | 固件编译和映射单测通过；BSL 实机通信待飞线后验证 |

> 阶段 1 首片目标读取结果（2026-12-31）：`HS_EL5102-0_V2-4`，JTAG 熔丝未吹，Device ID `0x2955`，32 KiB 主 Flash、256 B Info 区。完整备份保存在本地备份目录（`.gitignore` 已忽略 `**/backups/`）。所有生产化实机测试结束后，目标已再次恢复为原厂主 Flash + 原厂 Info 区，InfoB 测试节点 ID 已擦回空白。

## 接线

| ESP32-S3 | 目标板 | 说明 |
| --- | --- | --- |
| `3V3` | `BURN: VCC` | 仅目标无电池且允许探针供电时连接；**不要与纽扣电池同时供电** |
| `GND` | `BURN: GND` | 共地 |
| `GPIO11` | `BURN: NRST`（SBWTDIO） | 双向数据/复位，SBW 时由固件切换方向 |
| `GPIO12` | `BURN: TEST`（SBWTCK） | 时钟/测试模式 |
| `GPIO4`（CDC TX） | `P1.1`（G2755 BSL TX） | 仅 ROM BSL 兜底时飞线 |
| `GPIO5`（CDC RX） | `P2.2`（G2755 BSL RX） | 仅 ROM BSL 兜底时飞线 |

所有 GPIO 为 3.3 V。`GPIO11/12` 是 Bank-0 独立脚，不与现有 SWD/JTAG/cJTAG/CC2510/SWire 引脚冲突。G2553 的 BSL RX 是 `P1.5` 而非 `P2.2`。

## 实机操作

在仓库根目录运行：

```powershell
python tools/msp430.py info
python tools/msp430.py probe
```

`probe` 只读，不擦写目标。本次实测输出格式：

```text
JTAG ID=0x0089 fuse=clear supported=True
Device ID=0x2955 raw_bytes=29 55
Family=MSP430G2x55 family (G2755/G2855/G2955 share ID 0x2955)
FCTL3=0x9658 locka=LOCKED lock=True busy=False fail=False
InfoA bytes=64 non_ff=34 sha256=ff7cbf606cacaec510367bc220e1278596656cef9b567a97853ea990ebaa8021
```

### 备份与校验（只读目标）

```powershell
python tools/msp430.py backup stellar-m.bin
python tools/msp430.py verify stellar-m.bin
```

- `backup` 同时写入主 Flash 文件 `stellar-m.bin` 和 256 B Info 文件 `stellar-m.bin.info`；拒绝覆盖已有文件。
- 写入前读取两遍主 Flash 与 Info 区，任一不一致则不写任何文件。
- `verify` 校验主 Flash；若存在同名 `.info` 文件则也校验 Info 区。
- 在 G2755 上，主 Flash 为 `0x8000..0xFFFF`（32 KiB），Info 为 `0x1000..0x10FF`（256 B），其中 InfoA 为 `0x10C0..0x10FF`（64 B，含 `CALBC1/CALDCO` 等校准 TLV）。

本次首片备份哈希：

```text
main  32768 B  bb59ad435593a83fd6ff06dce8795e85b1c42906b46ff1f84a47fb90687bd128
info    256 B  a90ba88466a5a85fcbab38ff6f59e15f0945db9a171a1c332861ec0ba1373dd5
InfoA    64 B  ff7cbf606cacaec510367bc220e1278596656cef9b567a97853ea990ebaa8021
```

### 镜像格式、段级增量更新与烧录（默认保护 InfoA）

支持输入：

- `.bin`：完整 32 KiB 镜像不加 `--address`；小于整片的局部镜像必须给 `--address`
- `.hex` / `.ihex` / `.ihx`：Intel HEX（记录 00/01/02/03/04/05，校验和、重叠、越界严格检查）
- `.txt` / `.titxt`：TI-TXT（`@ADDR`、十六进制字节、`q`）
- `.elf`：MSP430 32-bit little-endian `ET_EXEC`（`EM_MSP430=105`），优先按 `PT_LOAD.p_paddr/p_filesz` 取 Flash 加载数据
- 未指定扩展名时按内容嗅探 ELF / Intel HEX / TI-TXT；所有加载地址必须落在目标主 Flash 内

```powershell
# 查看计划但不写入
python tools/msp430.py flash firmware.bin --dry-run

# 完整镜像默认整片擦除 + 写满 + 整片回读校验；InfoB-D/InfoA 全程不变
python tools/msp430.py flash firmware.bin
python tools/msp430.py flash firmware.hex
python tools/msp430.py flash firmware.elf

# 完整镜像只更新变化的 512 B 段（更快）
python tools/msp430.py flash firmware.bin --incremental

# 局部原始二进制：合并进当前 512 B 段，只擦写受影响段
python tools/msp430.py flash patch.bin --address 0x8200

# 校验任意支持的镜像；完整 .bin 若存在 NAME.bin.info 会一起校验 Info 区
python tools/msp430.py verify firmware.bin
python tools/msp430.py verify patch.hex
```

更新逻辑：

1. 先两次读取完整 32 KiB 主 Flash，内容不一致直接拒绝操作；保存可靠的原内容快照。
2. 对局部镜像与当前内容做字节合并，计算变化的 512 B 段；仅这些段参与擦写。
3. 所有主 Flash 擦除/编程/回读在 `FLASH_BEGIN` 创建的**单次持续 halt 会话**内完成；每个擦除段先确认全 `FF`，复位向量所在末段最后写入，整片回读一致后 `FLASH_END` 才释放 CPU。
4. 首次异常自动尝试用刚才的完整快照恢复主 Flash；恢复后再次整片读取、Info 区与 `FCTL3` 校验。
5. `flash` 的完整镜像默认整片擦除；`--incremental` 可对完整镜像也走段级更新；`--full-erase` 强制整片擦除但只接受完整镜像。

安全保护：

1. 只允许写主 Flash 范围（G2755 `0x8000..0xFFFF`，G2553 `0xC000..0xFFFF`）；主机和固件都会拒绝 Info 区混入主 Flash 写入。
2. 固件在每个擦写操作前读取 `FCTL3` 并要求 `LOCKA=1`（bit6）；`LOCKA=0` 立即拒绝。
3. 固件从不写 `0xA540`（会翻转 `LOCKA`）；擦写结束只写 `0xA510` 设置 `LOCK`，对 `LOCKA` 写 0 不改变状态。
4. 擦除后确认空白、写入后整片回读比对；任何不一致报错并自动恢复原快照。
5. 操作前后读取完整 256 B Info 区并比对，同时检查 `LOCKA=1`、`LOCK=1`、`BUSY=0`、`FAIL=0`。
6. 完整镜像可整片写入；局部镜像只能段级合并，不能用于整片擦除。

> 原厂固件已完整备份。对**其他板子**执行擦除/烧录前，先用 `probe`/`backup` 保存该板主 Flash 与 Info 并核对哈希；原厂固件一旦擦除只能从该板备份恢复。

### InfoD-C-B 与节点 ID（InfoA 永远不可写）

G2755 的 256 B Info 区布局（本批实测）：

| 地址 | 段 | 本批原厂内容 | 工具策略 |
| --- | --- | --- | --- |
| `0x1000..0x103F` | InfoD | 18 B 非 `FF` 工厂数据 | 默认拒绝写/擦；确需操作须 `--allow-factory-info` |
| `0x1040..0x107F` | InfoC | 18 B 非 `FF` 工厂数据 | 默认拒绝写/擦；确需操作须 `--allow-factory-info` |
| `0x1080..0x10BF` | InfoB | 全 `FF` | 节点 ID 配置页（`CDID` 记录） |
| `0x10C0..0x10FF` | InfoA | 34 B 非 `FF` 校准 TLV | **主机与固件均永不写入/擦除** |

Info 段操作命令：

```powershell
python tools/msp430.py info-read --address 0x1080 --length 64
python tools/msp430.py info-write --segment 0x1080 --file config64.bin
python tools/msp430.py info-erase --segment 0x1080

# 节点 ID（InfoB 0x1080）
python tools/msp430.py read-id
python tools/msp430.py write-id --id STELLAR-0001
python tools/msp430.py write-id --id STELLAR-0002 --replace-id
python tools/msp430.py erase-id
```

节点 ID 记录格式（固定 40 B，位于 64 B InfoB 前 40 B，后 24 B 保持 `FF`）：

| 偏移 | 长度 | 含义 |
| --- | --- | --- |
| `0..3` | 4 | ASCII magic `CDID` |
| `4` | 1 | 格式版本 `1` |
| `5` | 1 | ID 字节长度 `1..32` |
| `6..7` | 2 | CRC16-CCITT（init `FFFF`，poly `1021`）little-endian，覆盖 `0..5` + `8..39` |
| `8..39` | 32 | ASCII 节点 ID，右侧补 `00` |
| `40..63` | 24 | 固定 `FF`（保留） |

节点 ID 限 `[A-Za-z0-9][A-Za-z0-9._-]{0,31}`，用于文件名与报告也安全。写入流程先擦 InfoB、写 40 B + 24 B `FF`、回读记录与 CRC，再比对完整 256 B Info（只有目标段变化，其余字节必须原样）。InfoB 已有不同记录时默认拒绝，必须 `--replace-id`；任意 InfoB 写/擦都走同一套 `FLASH_BEGIN/END` 持续 halt 会话。

### 单板生产流程与批处理

```powershell
# 一片完整生产流程：识别/熔丝/LOCKA → 双读备份主 Flash+Info → 写节点 ID
# → 增量或整片烧写 → 整片回读 → Info/FCTL3/ID 校验 → 复位后复探 → CSV 报告
python tools/msp430.py production-program firmware.hex `
  --id STELLAR-0001 `
  --backup-dir backups `
  --report production-report.csv

# 可选：--incremental 只更新变化段；--overwrite-backup 覆盖同名备份；
# --replace-id 覆盖 InfoB 旧 ID；--no-reset 不自动复位

# 顺序处理多片：每个 ID 前提示换板并按 Enter；任意失败记录到报告并继续
python tools/msp430.py batch-program firmware.hex `
  --ids-file ids.txt `
  --backup-dir backups `
  --report production-report.csv
# ids.txt 每行一个节点 ID，空行和 # 注释忽略，重复/非法 ID 在开始前拒绝
```

生产流程要点：

- 镜像必须是覆盖全主 Flash 的完整镜像；默认整片擦除，`--incremental` 才只更新变化 512 B 段。
- 备份文件为 `<backup-dir>/<node-id>.bin` 与 `<node-id>.bin.info`，默认不覆盖；写入前先完成主 Flash 双读稳定与 Info 快照。
- 写节点 ID 或主 Flash 任一步开始后失败，自动尝试恢复**生产前的主 Flash 与 InfoB-D 快照**（不碰 InfoA 的工厂段内容），并在报告 `recovery=RESTORED/FAILED: ...` 记录。
- 成功后硬件复位并重新 `ENTER` 核对 `JTAG ID/Device ID`，报告 `post_reset_probe=OK`。
- 报告字段：`timestamp_utc,status,node_id,error,recovery,jtag_id,device_id,family,locka_before,locka_after,lock_after,image_file,image_sha256,main_before_sha256,info_before_sha256,desired_main_sha256,main_after_sha256,info_after_sha256,backup_main,backup_info,update_mode,changed_segments,id_action,post_reset_probe,duration_s`。
- 默认报告文件 `production-report.csv`，首次创建自动写表头，已有表头不一致会拒绝追加。

### 2026-12-31 实机验收记录

首片 `MSP430G2755` 全部通过，最终已恢复原厂固件（主 Flash/Info/InfoA 哈希与备份一致）：

1. **单段往返**：`0x8200..0x83FF` 原内容 → `ERASE_SEGMENT` → 全 `FF` → 512 B 合成图样（含 `0000/FFFF/AAAA/5555`）→ 回读 → 再擦 → 全 `FF` → 写回原内容 → 回读一致；Info 区与 `FCTL3` 未变。
2. **整片往返**：`erase --main` → 32768/32768 B 全 `FF`；`flash` 写回原厂 32 KiB 备份 → 逐字节校验；Info/InfoA/FCTL3 未变。
3. **协议 v2 持续 halt 会话**：整片擦除 + 683 个 48 B 写入块 + 整片校验在单个 `FLASH_BEGIN/END` 会话内完成；然后再次整片写回原厂镜像。
4. **段级增量**：局部 64 B 原始 `.bin`、64 B Intel HEX、64 B TI-TXT 均在 `0x8200` 只更新 1 个 512 B 段并整片回读一致；原内容恢复后整片哈希回到原厂值。ELF `PT_LOAD` 实机 `verify` 整片通过。
5. **InfoB-ID**：`read-id` 未编程 → `write-id SANDBOX-0001` → 冲突 ID 被拒 → `--replace-id SANDBOX-0002` → `erase-id` → 整片 Info 哈希回到原厂值；`info-write 0x1080` 64 B 模式与 `info-erase` 通过；`info-erase 0x1000` 被工厂数据保护拒绝。
6. **生产流程**：`production-program` 无主变化（写 ID/备份/报告/复位复探）通过；有主变化（`--incremental` 更新 1 段）通过；第二次 `--incremental --overwrite-backup` 写回原厂主镜像、ID 保持不变通过；`batch-program --no-prompt` 单 ID 通过。测试 ID 已全部擦除，目标回到原厂完整哈希。
7. **控制面**：空闲 2.4 s 自动释放；DAP SWD 忙时 ENTER 返回 `BUSY`、断开后正常；连续 8 次进出稳定。

## ROM BSL（备用路径，尚未硬件联调）

BSL 只作为 JTAG 熔丝已吹或 SBW 不可用时的最后手段。G2755 的 ROM BSL 为 BSL 2.03，9600 bps 8E1；Chip ID 仍为 `0x2955`，TX=`P1.1`、RX=`P2.2`。

```powershell
# 只在 BURN 的 NRST/TEST 上生成 TI 标准进场脉冲，然后释放引脚
python tools/msp430.py bsl-enter

# 打开 CherryDAP 的 CDC 串口（不是 CH343 下载口；将 <PORT> 替换为实际串口如 COM15 / /dev/ttyACMx）
python tools/msp430.py bsl-sync --port <PORT>
```

更完整的 BSL 会话命令：

```powershell
# 已进入 BSL 后，可先确认同步
python tools/msp430.py bsl-sync --port <PORT>

# 危险：mass erase 同时擦除主 Flash 与全部 Info 区，必须显式确认
python tools/msp430.py bsl-mass-erase --port <PORT> --allow-wipe-infoa

# mass erase 后密码区已全部变为 FF，可用 --blank 解锁（无需密码风险选项）
python tools/msp430.py bsl-unlock --port <PORT> --blank

# 用已知主 Flash 备份的最后 32 B（FFE0..FFFF 中断向量）解锁
python tools/msp430.py bsl-unlock --port <PORT> --image backup.bin --accept-password-risk

# 已解锁会话内执行
python tools/msp430.py bsl-erase-main --port <PORT> --device g2755
python tools/msp430.py bsl-erase-segment --port <PORT> --address 0x8200
python tools/msp430.py bsl-read --port <PORT> --address 0xFFE0 --length 32

# 一体化 BSL 兜底：自动进场、mass erase、全 FF 密码、写主 Flash、逐块校验、复位
python tools/msp430.py bsl-flash firmware.bin --port <PORT> --device g2755 --allow-wipe-infoa
```

BSL 风险：

- BSL 2.x 的 **Mass Erase 会擦除 InfoA 校准区**。`bsl-mass-erase`/`bsl-flash` 默认拒绝，必须加 `--allow-wipe-infoa`。
- BSL 2.x 在密码错误时可能自动整片擦除。带 `--image` 的 `bsl-unlock` 默认拒绝，必须显式加 `--accept-password-risk`；请先核对备份文件来源。`--blank` 仅用于刚完成 mass erase、密码已确认为 32 个 `FF` 的会话。
- `bsl-flash` 在擦除前先检查镜像尺寸与所选 `--device` 匹配；仅支持 `g2755`（`0x8000`，32 KiB）和 `g2553`（`0xC000`，16 KiB）。
- BSL 会话的 UART 依赖 CherryDAP CDC 在 `9600 8E1` 下正确映射偶校验。固件已修复 `usb2uart.c` 的 `UART_PARITY_DISABLE` 写死问题。
- `reset-target` 可在 BSL 写入后从硬件复位目标并释放 GPIO11/12（`python tools/msp430.py reset-target`）。

## `0x9C` 厂商协议

请求包：`9C 'M' 'S' opcode [args...]`；响应：`9C status [data...]`。仅支持**独立 USB vendor 包**，不支持 QueueCommands 批处理；实际 USB 长度由 `dap_main.c` 传入。普通 CMSIS-DAP 调试会话、CC Debug、SWire 与 MSP430 互斥，空闲 2 秒自动释放 GPIO11/12 为高阻。

| opcode | 请求参数 | 响应 data | 说明 |
| --- | --- | --- | --- |
| `0` INFO | 无 | `version, NRST, TEST, UART_TX, UART_RX, max_xfer` | 当前协议 v2：`2,11,12,4,5,48` |
| `1` ENTER | 无 | `jtag_id, flags, device_id_hi, device_id_lo` | flags：bit0 熔丝已吹、bit1 支持的型号、bit2 会话有效 |
| `2` LEAVE | 无 | 无 | 退出 SBW 并释放 GPIO11/12 |
| `3` READ | `addr_lo addr_hi len(<=48,even)` | `len` 字节 | 普通会话会临时 halt/release；`FLASH_BEGIN` 会话内保持 halt，用于段/整片回读 |
| `4` ERASE_MAIN | 无 | 无 | 仅主 Flash 整片擦除；G2x55 10600 strobe，G2xx3 19×5300 |
| `5` ERASE_SEGMENT | `addr_lo addr_hi` | 无 | 仅主 Flash 512 B 对齐段，4820 strobe |
| `6` WRITE_FLASH | `addr_lo addr_hi len(<=48,even) data...` | 无 | 仅主 Flash，逐字编程，跳过 `0xFFFF`；可在 `FLASH_BEGIN` 会话内连续调用 |
| `7` BSL_ENTRY | 无 | 无 | GPIO11/12 生成标准 ROM BSL 进场脉冲并释放 |
| `8` RESET | 无 | 无 | TEST 保持低，RST 正常低→高复位并释放 |
| `9` FLASH_BEGIN | 无 | 无 | 校验 LOCKA 后 halt CPU 并保持，后续擦写/READ 不再反复释放 CPU |
| `10` FLASH_END | 无 | 无 | 释放持续 halt 的 CPU；异常/空闲/切换协议时固件也会自动释放 |
| `11` INFO_ERASE | `segment_lo segment_hi` | 无 | 仅 InfoD/C/B 精确 64 B 段地址 `0x1000/0x1040/0x1080`；拒绝 InfoA |
| `12` INFO_WRITE | `addr_lo addr_hi len(<=48,even) data...` | 无 | 仅 InfoD-C-B `0x1000..0x10BF`，不得跨 64 B 段；拒绝 InfoA |

状态码：`0=OK`、`1=Malformed`、`2=Busy/DAP port active`、`3=No JTAG ID`、`4=Fuse blown`、`5=No session`、`6=Unsupported/unknown device`、`7=Invalid/protected address`、`8=InfoA LOCKA not set`、`9=Sync timeout`、`10=JTAG/hardware check failed`。

## SBW 时序与实现

- 路径：`projects/esp32s3/main/msp430/sbw.c` / `sbw.h`。基于 TI **SLAU320AJ** 与 TI Replicator430 的 16-bit MSP430 流程移植。
- 引脚：`GPIO11=SBWTDIO/NRST`、`GPIO12=SBWTCK/TEST`；用 `GPIO_OUT_W1TS/W1TC`、`GPIO_ENABLE_W1TS/W1TC` 直接寄存器操作。
- 每 bit 由 TMS、TDI、TDO 三个 slot 构成；TDO slot 关闭主控输出，读回后重新使能。**SBWTCK 低电平远小于 7 µs**。
- 关键时序在 FreeRTOS `portENTER_CRITICAL` 内执行，延时用 CPU cycle counter 校准。正常位时隙约 0.2 µs 半周期；Flash 擦写时 TCLK strobe 约 350 kHz（允许范围 250–450 kHz）。
- Fuse check 的两次 TMS 低脉冲之间插入 ≥10 µs 等待，满足 TI fuse sense 电流建立要求。
- 进入序列保持 TEST 低 4 ms、拉高 TEST 并等待 20 ms 后给首个 SBWTCK 下降沿；退出时保持 TEST 低 250 µs 并释放 NRST 为高，再设为 floating。
- 每次 ENTER 最多尝试 3 次；检查 `JTAG ID=0x89`、3 次 `0xAAAA/0x5555` 熔丝探测（任一匹配即判定已吹）、CPU 同步位 `0x0200`、运行 `ExecutePOR` 并写 `WDTCTL=0x5A80` 停看门狗。

### Device ID 说明

- 低功耗 16-bit MSP430 G2xx 的 TAP JTAG ID 是 **`0x89`**（8-bit）。
- `0x0FF0/0x0FF1` 处的芯片 ID 按 TI Replicator430 交换字节后为：
  - G2x55（G2755/G2855/G2955 同族）：**`0x2955`**（不是 `0x2755`）；
  - G2xx3（G2553 等）：**`0x2553`**。
- 同族不同 Flash/RAM 容量不能仅靠该 ID 区分；`HS_EL5102-0_V2-4` 的实际型号由丝印/引脚与已知容量确认。

## 编译与离线测试

固件：ESP-IDF 5.4.x（实测 5.4.1）。Windows 中文/空格路径下如遇 CMake/Kconfig 路径问题，请使用纯英文副本构建，再用 `idf.py` 或 `esptool write_flash` 写入板上实际 `factory` 偏移（仓库默认分区表为 `0x10000`）。

```powershell
# 在 ASCII 路径的源码副本中
idf.py -B <build-dir> build

# 主机端测试
python -B -m unittest discover -s tests -v
gcc -std=c11 -Wall -Werror -Iprojects/esp32s3/main/swire tests/swire.c projects/esp32s3/main/swire/protocol.c -o swire-test.exe
.\swire-test.exe
gcc -std=c11 -Wall -Wextra -Werror -Iprojects/esp32s3/main tests/usb2uart_parity.c -o parity-test.exe
.\parity-test.exe
```

Host BSL 需要 `pip install -r tools/requirements.txt`（含 `pyserial`）。

本次最终验收构建（ESP-IDF 5.4.1）：应用大小 `376336` B，SHA256 `EAF6D99F3A5464767C7E668A1DDB6526B8BC95D7147D9E0DC4C912C5AA209198`；主机测试 `67/67` 通过，C parity 与 SWire 测试通过，`esptool verify_flash` 在板上 `0x20000` 校验一致。

## 参考

- TI **SLAU320AJ** — *MSP430 Programming With the JTAG Interface*（SBW timing、fuse check、16-bit ReadMem/WriteFLASH/EraseFLASH）
- TI **SLAU319AF** — *MSP430 Flash Devices Bootloader (BSL)*（BSL 2.03、entry sequence、SSP 帧/校验、mass erase/密码风险）
- TI **SLAS800** — *MSP430G2x55 Mixed Signal Microcontroller*（G2755 内存图和 BSL 引脚）
- TI **SLAU144K** — *MSP430F2xx, MSP430G2xx Family User's Guide*（FCTL1/2/3、`LOCKA` bit6）
- TI **SLAA535A** — *LaunchPad-Based MSP430 UART BSL Interface*（共享 JTAG 引脚 BSL 进场波形）
