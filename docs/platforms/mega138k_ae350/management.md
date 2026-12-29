# 板载用户 Flash 与 TWI mux

适用机器：`mega138k_ae350`。用户 Flash U7 使用独立 fabric QSPI 控制器（`0xf8050000`），运行于 sys50，SCK 默认 25 MHz。I2C 使用硬核 ATCIIC100（`0xf0a00000`），SCL/SDA 由 fabric 提供开漏缓冲并回接硬核输入。

U4 使用官方 SPI Flash Instruction Memory 和 FR 接口，启动固件从物理 `0x600000` 延伸至 Flash 末尾；安装见 [bootloader](bootloader.md)。U7 容量由 Board JSON 的 `user_flash.size_bytes` 导出，BSP 以 JEDEC 密度核对实物。

## 物理连接

引脚来自核心板 `TANG_MEGA-138K-Pro_4071_Schematics.pdf` 的 U7 和 Dock `TANG_MEGA-138K_Pro-Dock-4071f_Schematics.pdf` 的 TWI_MUX/FPGA_STORAGE 页，唯一构建来源是 Board/Machine JSON。

| 设备信号 | FPGA 引脚 | 说明 |
| --- | --- | --- |
| U7 CSn / CLK | L25 / P20 | 3.3 V，SPI mode 0 |
| U7 DQ0/MOSI / DQ1/MISO | R21 / T22 | QSPI IO0 / IO1 |
| U7 DQ2/WPn / DQ3/HOLDn | R22 / R20 | QSPI IO2 / IO3，板上上拉 |
| 公共 SYS_TWI SCL / SDA | K25 / K26 | 3.3 V、外部 2.2 kΩ 上拉，开漏 |
| mux 选择位 0 / 1 / 2 | N19 / P19 / P26 | 分别来自硬 GPIO 位 20 / 21 / 22 |

mux 是两颗 74HC4051，共同切换 SCL/SDA，没有 I2C 控制地址。选择值按上述命名引脚的位序解释：bit0=N19、bit1=P19、bit2=P26；不要将图纸表头元组直接当作 GPIO 位序。两颗开关的引脚顺序不同，板上走线已补偿，使同一选择值的 SCL/SDA 进入同一分支。

GPIO 选择输出始终由 DATAOUT 驱动，复位选择 0；BSP 会配置方向、保存旧选择与旧方向，结束时恢复。K25/K26/N19/P19/P26 从保留列表转为明确的管理总线资源，其他摄像头/调试保留引脚不变。

## 接口与操作

SYSINFO 的 QSPI 设备项发布控制页、范围和寄存器 ABI 1；引脚、容量、控制器类型和设备表参与硬件 image ABI。I2C 保持原生寄存器布局，mux 使用硬 GPIO 位 20–22。

`board_management.h` 提供：

- `board_flash_init`：读取 JEDEC、SR1/SR2 和 SFDP；对已支持的 Winbond `EF4018` 启用四线读取。QE 采用 `50h` 后接 `01h` 的易失状态寄存器写法，保持 SR1 和 SR2 其余位。
- `board_flash_read`：`6Bh` 的 1-1-4 读取；命令、24-bit 地址和八个 dummy 时钟使用单线，数据使用四线。支持非对齐缓冲，越界在 MMIO 前拒绝。
- `board_flash_read_single`：`03h` 单线读取，用于同地址比对。
- `board_i2c_init`、`board_twi_mux_select/get`、`board_i2c_probe`、`board_i2c_read_register`：管理总线初始化、支路选择、ACK/NACK 和 repeated-START 读取。
- `board_flash_erase`：`06h` 写使能并确认 WEL 后发 `20h` 擦除一个 4 KiB 扇区（`BOARD_FLASH_SECTOR`），轮询 `05h` 的 busy 位，最长 1 秒。
- `board_flash_program`：同样写使能后发 `02h`，数据不得跨越 256 B 页（`BOARD_FLASH_PAGE`），按左对齐 4 字节分段发送，轮询 busy 最长 10 ms。
- `board_management_stop`：等待 QSPI 完成、恢复原始 QE 状态，禁用 I2C 并恢复 mux 选择和 GPIO 方向。失败时返回错误。

QSPI 以轮询方式使用，单线程、单所有者；寄存器/接收热循环位于 ILM。擦除/编程的传输错误或 busy 超时会使 Flash 回到未初始化状态，后续调用需重新 `board_flash_init`；WEL 未置位只返回错误。目前唯一的写入用途是 BIOS 的启动槽安装（[运行环境](runtime.md#持久启动)）；BIOS 在启动时初始化一次 U7，并保留其 JEDEC/容量供 `flash` 命令使用。I2C 时序使用保守标准速度配置。

| QSPI 偏移 | 寄存器 |
| --- | --- |
| `0x00 / 0x04 / 0x08` | ID=`0xae350b01`、ABI=1、能力=3（单线/四线） |
| `0x0c` | CONTROL：bit0 保持 CS，bit1 四线，bit2 接收，bits9:8 为字节数减一 |
| `0x10` | STATUS：bit0 busy |
| `0x14` | SCK 半周期分频减一，0–255；SCK=sys/(2×(divider+1)) |
| `0x18 / 0x1c` | TX DATA / RX DATA，1–4 字节，线上 MSB first；发送数据左对齐 |
| `0x20 / 0x24` | sys 源时钟 / Board Flash 容量 |

写 TX DATA 提交一次传输，CS 可在多次传输之间保持有效。busy 时修改 CONTROL、divider 或 DATA 返回 APB ERROR；部分写和未知偏移也被拒绝。控制器与总线均在 sys 域。

```sh
nix develop --command python scripts/mini.py build gateware --machine mega138k_ae350 --synthesize --purpose management
nix develop --command python scripts/mini.py build payload --machine mega138k_ae350 --source firmware/diagnostics/mega138k_ae350/ae350_bus_suite.c --purpose management-readonly
nix develop --command python scripts/mini.py board bus-suite --build <gateware-result.json> --payload <payload-result.json> --port <UART> --cpu-jtag-location <CPU-JTAG>
```

始终复用原 workspace（本轮为 default）。诊断通过 SRAM/UART 装载，UART 完成标记前不暂停 CPU。验证 JEDEC/SFDP、重复读取 CRC、guard、越界拒绝、EEPROM repeated-START 读取、未命中地址 NACK、八种选择读回及支路地址响应。EEPROM 只发送读指针，不写数据；不配置支路上的时钟芯片或其他设备。

下游地址响应只说明该选择值下有设备 ACK，不代表已枚举/验收该分支所有功能。TX DDC 的 EDID 读取与 HPD 查询现由 [video BSP](video.md#edid-与-hpd) 提供；实板读取、RX EDID slave/HPD、时钟配置和摄像头控制需分别验收。

## Linux 驱动

`firmware/linux/riscv_mini_ae350_i2c.c`（`CONFIG_I2C_AE350`，自动选中 `I2C_MUX`；内核同时打开 `I2C_CHARDEV`）包含两个平台驱动：

- `riscv-mini,ae350-i2c`（`i2c@f0a00000`）：轮询方式的 ATCIIC100 主机。每个 `i2c_msg` 是一次控制器事务（START、地址、数据，最后一条消息带 STOP），同一次传输中的消息之间用 repeated START。SETUP 用 DT 的 `riscv-mini,pclk-frequency`（APB 即 sys 时钟，`AE350_FABRIC_HZ` = 50 MHz）和 `clock-frequency`（默认 100 kHz）计算，公式与 BSP 相同。单条消息最多 255 字节；零长度读、10 位地址和 `I2C_M_RECV_LEN` 不支持。
- `riscv-mini,ae350-twi-mux`（`i2c-mux@f0700000`）：`i2c-parent` 指向上面的控制器，每个子节点 `i2c@<支路>` 成为一个 adapter：0 = SFP0（xe0），1 = SFP1（xe1），3 = HDMI TX DDC（板上实测该支路还有 0x60 的 MS5351 时钟芯片，Linux 不要写它）。驱动只通过 DoutClear/DoutSet 改 GPIO 位 20–22，probe 时把这三位设为输出。GPIO 页不独占映射，因为 LED 和按键也在这一页。

路由器驱动通过 `riscv-mini,sfp-i2c` 找到两个 SFP 支路，提供 `ethtool -m xe0|xe1`（见[路由器控制面](router-linux-control-plane.md#13-可观测性)）。

ATCIIC100 的行为（2026-12-28 用 JTAG 系统总线访问实测）：

- 主机模式下，ADDRHIT（粘滞位）表示地址得到 ACK。地址被 NACK 时 CMPL 置位、ADDRHIT 为 0；如果 CTRL 要求 STOP，控制器仍会发出 STOP。
- 读事务结束时 ACK 位为 0，因为主机对最后一个字节回 NACK。所以不能在事务结束后用 ADDRHIT 和 ACK 同时为 1 来判断读的地址应答；BSP 的紧循环能看到中间状态，所以没出问题。
- 4 字节 FIFO 收满或发空时，控制器拉低 SCL 等待软件，所以长读不需要紧循环，驱动在轮询间隙睡眠。
- 不带 STOP 的事务失败后，总线保持 BUSY、SCL 为低。单独发一个只含 STOP 位的 phase 就能释放总线。

板上验证（2026-12-28，r13 SRAM 启动）：两个驱动正常 probe，生成 i2c-0（控制器）和 i2c-1/2/3（支路 0/1/3）。`i2cdetect -y 1` 和 `-y 2` 在 0x50/0x51 有应答，`-y 3` 只有 0x60。`ethtool -m xe0` 读完 512 字节用时 0.42 s，内容与 JTAG 读出的一致（xe0 是 Intel FTLX8571D3BCVIT1 SN MY80LGD，xe1 是 AFBR-709DMZ-IN2 SN AD174430NKX）。对没有应答的地址，`i2cget` 返回 `ENXIO`。两个方向线速负载下，两只模块报告的 VCC 从 3.12 V 降到 3.07 V，负载结束后回到 3.12 V（SFP+ 规范下限 3.135 V）。

## 接口依据与验收

- [Winbond W25Q128JV 数据手册](https://www.winbond-electronics.com/pdf-7d/w25q128jvsjq.pdf)：QE、易失状态更新、`03h` 与 `6Bh` 时序。
- [Andes ATCIIC100 驱动](https://github.com/andestech/linux/blob/ast-v5_4_0-branch/drivers/i2c/busses/i2c-atciic100.c)和 [Zephyr 寄存器定义](https://github.com/zephyrproject-rtos/zephyr/blob/main/drivers/i2c/i2c_andes_atciic100.h)。

本轮结果见 [P7 验收记录](../../../reports/ae350-p7.md)，历史管理总线记录见 [先前验收](../../../reports/ae350-management.md)。
