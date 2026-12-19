# CherryDAP + SWire • ESP32-S3

首版面向 TLSR8359F512ET32。已在 S3 实测 USB 命令、GPIO8 空载回环、空载超时和调试端口互斥，并在标注为 TLSR8359F512ET32 的板上验证 GPIO6 复位、停机、ID 读取（`0x5562`、版本 `0x01`）、绝对地址 512 KiB Flash 读取、按扇区擦除、写入与回读校验（注：不能仅凭 ID 识别封装或容量；部分芯片默认开启 Flash 状态寄存器写保护，如 `0x2C`，可使用 `flash --unlock-protect` 临时清除易失性 BP 位并在完成后自动恢复）。cJTAG 已验证探针接受连接及 `JTAG_Sequence`，尚未在本版上复测 TI 实物。

## 接线

| 用途 | ESP32-S3 GPIO |
| --- | --- |
| SWire 主机到目标 SWS | 8，单线开漏，内部弱上拉 |
| UART TX / RX | 4 / 5 |
| SWDIO / SWCLK | 16 / 17 |
| cJTAG TMSC / TCKC | 16 / 17 |
| JTAG TMS / TCK / TDI / TDO | 16 / 17 / 15 / 7 |
| 调试复位 | 6，接目标 nRST，开漏低有效，与 cJTAG 共用，切勿同时连接两个目标的复位线 |

目标独立供电，GND 共地。先确认目标 IO 兼容 3.3 V，低压目标需双向电平转换。使用短线，按总线电容选择外部上拉到兼容的 IO 电源，可先试 2.2 kΩ。避免向断电目标反灌。GPIO8 不与 UART 相连。

USB 原生口提供 CMSIS-DAP v2 和独立 CDC。SWire 使用同一 DAP 接口的独立厂商命令，运行前退出占用探针的调试软件。无需切换固件。未增加 SWO、MSC 拖放烧录或 BDT 兼容层。

## 按顺序验收

在仓库根目录运行。Python 依赖见 [`tools/requirements.txt`](../tools/requirements.txt)（`pyusb` 和 `libusb-package`）。`info` 不产生 GPIO 波形。`loopback` 会发脉冲，只在 GPIO8 悬空时运行。

```powershell
python tools/telink_sws.py info
python tools/telink_sws.py loopback
```

接好 GPIO6、GPIO8 和共地后运行以下命令。`--reset` 使探针拉低复位约 25 ms，释放后连续发送停机命令。默认 `--ticks 40` 对应 2 µs 发送单位，适配较长焊接线。`diagnose` 测试单脉冲，`restart` 只复位并释放目标。`id` 会试写 SWire 时钟分频寄存器并重复读 ID，不擦写 Flash。如目标休眠，可运行第二条并在提示后立即手动复位。激活会停 CPU。操作完成或失败后均建议给目标重新上电。

```powershell
python tools/telink_sws.py diagnose
python tools/telink_sws.py --reset id
python tools/telink_sws.py --reset backup original.bin
python tools/telink_sws.py --reset verify original.bin
python tools/telink_sws.py restart
```

> **重要修复说明**：早期按扇区连续读 FIFO 的实现中，实测相邻两次请求之间会额外前进一个字节（例如请求 48 字节实际前进 49 字节），导致漏读且两次重复读取仍会完全一致。请务必使用当前版本的 `tools/telink_sws.py`（每块独立发送绝对地址），S3 固件无需重刷。

`backup` 停 CPU，每个 USB 块独立发送 Flash `READ` 和绝对地址。分别以 48 和 47 字节读两遍 512 KiB，再单独跨读 127 个内部扇区边界。两遍内容及边界全部一致才保存，拒绝覆盖已有文件。工具还会检查全片重复和已知的 48/49 漏读特征。烧录前检查整片镜像和备份，截取的局部文件无法靠此方法排除旧版漏读。

再次上电后独立核对备份和板型，确认实际容量、固件偏移、校准区与保留区。工具不会解析固件或自动保护这些区域。先保留原始备份离线副本。

确认芯片 ID 与目标资料一致后才能写。下例中 `$chipId` 需设置为核实过的十六进制 ID，`$offset` 为确认过的字节偏移。工具只比较用户指定的 ID，不会自动判定型号或容量。

```powershell
python tools/telink_sws.py --reset flash firmware.bin --backup original.bin --expect-id $chipId --offset $offset
python tools/telink_sws.py --reset verify firmware.bin --offset $offset
```

写前比较受影响扇区与备份，保留范围外字节，跳过相同扇区。按 4 KiB 擦除，检查空白，按 256 字节编程并逐扇区回读。不执行整片擦除。若芯片开启了 Flash 状态寄存器写保护（如 Puya P25Q40 常见的 `0x2C`），默认会立即拒绝写入并提示；加上 `--unlock-protect` 后，工具会先使用易失性写使能（`0x50`）临时清除 BP 保护位（Puya `0x85` 芯片会保留 `SR2` 原值），擦写完成后无论成功或异常均尝试恢复原状态寄存器值。中断后若 Flash 已部分改变，不能假定再次执行会成功。

## 实现与复现

ESP-IDF 5.4.1，工程 `projects/esp32s3`。使用独立构建目录，原 `build` 缓存可能指向其他路径。SWire 命令由 `dap_main.c` 在掌握 USB 实际长度处处理，仅 ESP32-S3 启用。`0x9F` 仍是原 GPIO 快照。`0x9E` 后接 ASCII `SW`、操作码：`0` 查询、`1` 读、`2` 写、`3` 释放、`4` 空载回环、`5` 诊断与复位。操作 `5` 后接模式（`0` 脉宽、`1` 复位并停机、`2` 仅复位）和时间单位（20 至 100，每刻度 50 ns）。读写后接大端 24 位地址、单字节长度 1 至 48，写附数据。响应 `0x9E`、状态、可选数据。禁止填充与批处理。普通 DAP 请求或空闲两秒后释放 RMT，已连接调试端口时拒绝 SWire 传输。

协议参考 `pvvx/TLSRPGM` 的 TelinkSWire 说明与 `pvvx/TlsrComSwireWriter` 的 `TLSR825xComFlasher.py`。本板读取使用三字节地址，目标分频 24。未使用 `--reset` 时默认发送单位仍为 1 µs。

```powershell
python -B -m unittest discover -s tests -v
gcc -std=c11 -Wall -Werror -Iprojects/esp32s3/main/swire tests/swire.c projects/esp32s3/main/swire/protocol.c -o swire-test.exe
.\swire-test.exe
```
