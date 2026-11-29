# AE350 GFX3D v2 改造设计方案与实施计划

> 适用机器：`mega138k_ae350`（板卡 `mega138k_pro`）。
> 状态：**设计方案 / 待实施**（替代 [gfx_3d.md](gfx_3d.md) 当前合入的 v1 硬件三角形 Setup 架构）。
>
> **实测基线锚点**：
> - **v1 Gateware（`247298905ef6`，run `20261122T121450384141Z-build-gfx3d-ii6-step3-r4-aac7ba`）**：
>   - GW5AST-138K 资源：`Logic 63,177/138,240 (46%)`、`Register 59,488/139,140 (43%)`、`CLS 55,263/69,120 (80%)`、`BSRAM 217/340 (64%)`、`DSP 60.5/298 (21%)`；100 MHz 全时钟 `setup: 0, hold: 0`。
> - **裸机 TinyGL 基准（[ae350_tinygl_bench.c](../../../firmware/diagnostics/mega138k_ae350/ae350_tinygl_bench.c)，1,000 三角形单纹理旋转网格）**：
>   - `$320 \times 240$`：SW `71.55 FPS`（`13.98 ms`） vs HW v1 **`24.09 FPS`（`41.50 ms`）**。
>   - `$640 \times 480$`：SW `25.28 FPS`（`39.54 ms`） vs HW v1 **`10.20 FPS`（`97.96 ms`，其中 FPGA 等待 `75.33 ms`，MMIO 提交 `5.51 ms`，顶点+裁剪 `3.08 ms`）**。
> - **Linux `6.18.64` + 1020 MiB + `Xfbdev` 基准（commit `1d35860`，run `20261123T064145533142Z-board-ae350-linux`）**：
>   - `glxgears`（`$300 \times 300$`）：SW `33.50 FPS`（`597 ms / 20 frames`） vs HW v1 **`13.33 FPS`（`2,250 ms / 30 frames`）**。
>   - `glxmesh`（`$320 \times 240$`, 1,000 tris）：SW `28.99 FPS`（`345 ms / 10 frames`） vs HW v1 **`8.21 FPS`（`2,435 ms / 20 frames`）**。

---

## 1. 系统瓶颈与架构第一原则（100 MHz CPU 内存总线 vs 256-bit DDR3 UI）

根据 [README.md](README.md) 与 [machine.json](../../../gateware/machines/mega138k_ae350/machine.json)，AE350 系统的真实数据通道瓶颈并不在 CPU 浮点算力，而在 **CPU 外部内存总线**：

| 通路 | 位宽与时钟域 | 实效带宽与开销特征 | 在 GFX3D v2 中的定位 |
|---|---|---|---|
| **CPU ↔ DDR3** (AndesCore A25) | CPU 核 800 MHz（32 KB L1I/L1D）；外部数据总线 **AHB-Lite 64-bit @ 100 MHz**（`mem` 域） | 经异步桥 + 32B Cache Line 填充/回写至 DDR3 仲裁器；读 DDR 延时长且受 L1D 容量限制 | **只做低频高复杂度几何计算**（FPU Setup），在用户态缓冲生成紧凑梯形命令流，由内核一次 `copy_from_user` + 校验写入私有 DMA 环 |
| **APB 控制面 ↔ 外设 CSR** | **APB 32-bit @ 50 MHz**（`sys` 域） | 跨时钟桥与握手开销大，单帧数万次 MMIO 带来数毫秒纯粹停顿 | **每帧仅约 3 次 MMIO**（写 `CMD_ADDR` / `CMD_BYTES` / `CTRL=START`） |
| **GFX ↔ DDR3 UI** ([DDRMemoryArbiter](../../../gateware/machines/mega138k_ae350/video_memory.py#L8)) | **256-bit @ 100 MHz**（32B/beat，单客户端最高每 2 周期获批 1 beat） | **理论极限 3.2 GB/s，单客户端突发极限 1.6 GB/s**；原生 32-bit byte-mask 写入，**无 cache-allocate 读惩罚**；RGB565 每 beat 写回 **16 像素** | 承担全部高吞吐内存操作：**Color+Z 清屏、Z 缓冲读写、原生 `RGB565` 像素写回、独占扫描输出拷贝** |

### 当前 Linux HW 通路为何反而更慢

v1 版本下，硬件渲染一帧在 Linux 中仍强迫 CPU 在 100 MHz AHB 总线上反复搬运像素与寄存器（以 `$320 \times 240$` 为例约 **1.65 MB/帧**，`$640 \times 480$` 约 **6.6 MB/帧**）：
1. **CPU 清屏**：[riscv_mini_ae350_fb.c](../../../firmware/linux/riscv_mini_ae350_fb.c#L662-L685) 用 CPU 循环填写 Color (`XRGB8888`) + Z (`16b`) 再 `ae350_cache_clean_range`；
2. **逐三角形 MMIO**：每帧约 1,000 个三角形 $\times 26$ 次 32-bit 寄存器写 + 轮询等待；
3. **CPU 回读与转码上屏**：`AE350_GFX3D_IOC_READBACK` 先对 `XRGB8888` 缓冲做 cache invalidate，再由 CPU 从 DDR 读出 4 字节/像素软件转为 `RGB565`、`copy_to_user` 到 XShm，再由 `Xfbdev` `XShmPutImage` 拷贝进 `/dev/fb0`。

### GFX3D v2 架构第一原则：**渲染期零 CPU 像素读写，安全可裁剪上屏**

- **渲染期间 CPU 0 字节读写 Color Buffer 和 Z Buffer**：清屏（Color + Z）、光栅化、Z 测试/写回全部由 FPGA 256-bit DDR3 UI 完成；CPU 只提交 **54–109 KB/帧** 的 32B 对齐命令流（含一次性 `copy_from_user` + 内核包级校验约 `0.3–0.5 ms`）；
- **上屏路径严格按显示所有权区分**：
  - **普通窗口化 X11 默认通路（`AE350_GL_PRESENT=x11`）**：保持标准 `XShmPutImage` / `XPutImage` 合成，保证**绝不覆盖前置重叠窗口**。内核为每个打开的 `/dev/ae350-gfx3d` 文件句柄分配**私有** `RGB565` 离屏缓冲并通过只读 `mmap` 暴露给该客户端；客户端在所有权不受他进程干扰的前提下做一次跨度感知行 `memcpy`（`$320 \times 240$` 仅 **150 KB**，免去 `XRGB8888 → RGB565` 软件转码与 `copy_to_user`）填入已绑定 `shmid` 的 XShm 段后交由 `Xfbdev` 按窗口可见区域上屏；
  - **显式独占直出通路（`AE350_GL_PRESENT=direct`）**：仅当裸机双缓冲或内核显式授权的独占全屏 `/dev/fb0` 会话（无任何重叠 X11 窗口）时，启用 `CMD_BLIT_RGB565` 硬件 DMA 直拷至 `/dev/fb0`，实现端到端 **0 字节 CPU 像素读写**。

---

## 2. 软硬分工与零乘法无漂移梯形算法

### 2.1 CPU 侧：预裁剪梯形分拆（共享头文件 `ae350_gfx3d_setup.h`）

由 800 MHz A25 硬件 FPU（`rv32imfd`）在裸机 [ae350_tinygl_bench.c](../../../firmware/diagnostics/mega138k_ae350/ae350_tinygl_bench.c) 与 Linux [glx_tinygl.c](../../../firmware/linux/x11-gl/glx_tinygl.c) 共用纯内联头文件 `ae350_gfx3d_setup.h`，每个三角形约 120–180 个 CPU 周期（1,000 个三角形背面剔除后约 550 个正面三角形，耗时 **< 0.15 ms**）：

1. **剔除与齐次归一化**：背面剔除、视口/裁剪盒提前剔除屏幕外三角形，计算 $Q_i = W_{\min}/W_i \in [2^{-8}, 1.0]$ 及 $S_i = U_i Q_i,\ T_i = V_i Q_i$。
2. **一次浮点倒数与平面梯度**：计算一次 `inv_area = 1.0f / area`，精确求得所有激活属性 $A \in \{Z, R, G, B, S, T, Q\}$ 的屏幕空间偏导数 $\partial A/\partial x,\ \partial A/\partial y$。
3. **Y 轴排序、平顶/平底拆分与严格左边界预裁剪合同（`Pre-Clipped Split`）**：
   - 按 $y_0 \le y_1 \le y_2$ 排序并按长边在左或右拆分为 1–2 个水平上下底梯形；垂直方向直接裁剪至 `[clip_y0, clip_y1)`。
   - **左边界约束（避免与硬件行递推冲突）**：硬件规定发射给 FPGA 的每一条梯形命令在所有扫描行 $y \in [y_{\text{start}}, y_{\text{start}} + y_{\text{count}})$ 上必须满足 **几何左端整数坐标 $x_{\text{first}}(y) \ge \text{clip\_x0} \ge 0$**：
     - **快速路径**（包围盒 `min_x >= clip_x0` 且 `max_x < clip_x1`，占帧内 95%+ 三角形）：直接打包为 1–2 个标准梯形。
     - **跨左边界路径**（`min(xL) < clip_x0`）：CPU 先跳过 $x_{\text{last}}(y) < \text{clip\_x0}$ 的不可见顶部/底部行，然后在斜左边恰好穿越 `clip_x0` 的整数扫描行 `y_split` 处将梯形**按行竖直劈成两段**（若右边 `xR` 也跨越 `clip_x0` 且导致某段有效宽度 $\le 0$，则同时舍弃不可见段）：
       1. **左端垂直接边子梯形**（原左边落在 `clip_x0` 左侧的行区段）：设置**垂直左边** `xL_start = (clip_x0 << 16) + 0xFFFF`、`dxL_dy = 0`（于是 $k = 0,\ \text{carry\_L} = 0$），属性行增量设为纯粹的 `step0_A = dA/dy`，起点属性按像素中心公式直接精确求值为 $A(\text{clip\_x0} + 0.5,\ y_{\text{sub\_start}} + 0.5)$；
       2. **未越界斜边子梯形**（原左边进入 `clip_x0` 右侧后的行区段）：保持原斜率 `dxL_dy` 与 `step0_A = dA/dy + floor(dxL_dy) * dA/dx`，起点锚定于该段首行未裁剪的几何中心 `(x_first_split + 0.5, y_split + 0.5)`。
       - 两段子梯形完全复用原三角形同一组平面偏导数 $(\partial A/\partial x,\ \partial A/\partial y)$，因此在切分缝处属性、深度与无缝填充规则 **100% 连续无漂移**。
     - **跨右边界路径**（`xR >= clip_x1`）：右边越界不影响以左边 `xL` 为锚点的属性递推；CPU 只需保证 `y_start + y_count <= fb_h`，右端越界像素由硬件写屏蔽拦截（若需完全跳过右屏外无效像素行周期，也可同样用 `clip_x1` 拆去整行全在 `clip_x1` 右侧的行或垂直截断右边）。
4. **Top-Left 填充规则预偏置**：
   设子梯形首行像素中心在 $y_c = y_{\text{start}} + 0.5$：
   - $\text{xL\_start} = \text{round\_q16\_16}(x_L(y_c) - 0.5) + \text{0xFFFF}$，硬件每行取算术高 16 位 `xL[31:16]` 即得 $\lceil x_L(y_c) - 0.5 \rceil$；
   - $\text{xR\_start} = \text{round\_q16\_16}(x_R(y_c) - 0.5) - 1$，硬件每行取算术高 16 位 `xR[31:16]` 即得 $\lceil x_R(y_c) - 0.5 \rceil - 1$。

### 2.2 零乘法无漂移换行递推（`step0` + `carry_L`）

硬件 [`TrapRasterizer`](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_raster.py) **禁止**在行推进阶段对 `xL` 做任何夹紧（`clamp`）。它无条件按下面整数恒等式递推：

令有符号 `Q16.16` 左边界斜率为 `dxL_dy`：
- 令 $k = \text{dxL\_dy} \ggg 16$（有符号算术右移，无论斜率为正或为负均严格满足 $k = \lfloor \text{dxL\_dy} / 2^{16} \rfloor \in \mathbb{Z}$）；
- 小数部分为无符号 16-bit $f_L = \text{dxL\_dy}[15:0] \in [0, 65535]$；
- 换行时：`carry_L = ({1'b0, xL[15:0]} + {1'b0, dxL_dy[15:0]})[16]` $\in \{0, 1\}$，因此每换行首像素横坐标精确增量恒等于 $\Delta X_{\text{first}} = k + \text{carry\_L}$；
- CPU 在 Setup 阶段算一次：
  $$\text{step0}_A = \text{fix}\!\left(\frac{\partial A}{\partial y} + k \cdot \frac{\partial A}{\partial x}\right)$$
- 硬件每换行仅执行 **两次定点加法**（无乘法、无除法、无累积漂移）：
  $$\text{xL} \leftarrow \text{xL} + \text{dxL\_dy}, \quad \text{xR} \leftarrow \text{xR} + \text{dxR\_dy}$$
  $$\text{row\_}A \leftarrow \text{row\_}A + \text{step0}_A + (\text{carry\_L}\ ?\ \text{d}A/\text{d}x\ :\ 0)$$

> **为什么此前禁用硬件左裁剪？** 若在行递推时将负的 `xL` 夹紧到 `0`，则当 `xL` 从 `-2` 步进到 `-1` 时 `carry_L + k = +1`，但裁剪后的可见首像素仍留在 `x = 0` 未移动，若继续按未裁剪的 `step0 + carry_L*dA_dx` 更新锚定在 `x=0` 的属性就会多加 1 个 `dA_dx` 发生漂移。通过 §2.1 由 CPU 预先垂直劈分左越界梯形（使硬件侧永远处于 `x_first >= clip_x0 >= 0` 或垂直 `dxL_dy == 0`），彻底消除了该问题。

### 2.3 定点格式与打包精度

| 属性 | 命令/硬件格式 | 范围与精度 | 说明 |
|---|---|---|---|
| **坐标边界 (`xL, dxL, xR, dxR`)** | 有符号 `Q16.16` (32-bit) | 像素 $[-32768, 32767]$ | 高 16 位 `x[31:16]` 即当前行整数边界 |
| **深度 (`Z`)** | 32-bit `Q16.16`（初始化为 `UQ16.16`，步进为有符号） | `[0, 65535.99998]` | 输出高 16 位 `[31:16]` 给 `ZBufferUnit` |
| **颜色 (`R, G, B`)** | **有符号 21-bit `Q10.11`**（3 通道共 63 bit 打包进 2×32-bit 字） | $[-512, 511]$，小数 $11\text{ bit}$（$1/2048$） | 640 px 累加截断误差 $< 0.16\text{ LSB}$，RGB888 饱和夹紧至 `[0, 255]` |
| **纹理齐次 (`S, T`)** | 有符号 32-bit `Q12.20` | 与 [gfx_3d.md §4.5](gfx_3d.md#L383) 一致 | 传入 `PerspRecipUnit` |
| **透视基准 (`Q`)** | `q_init` 为 `UQ2.30`，增量有符号 `Q2.30` | $[2^{-8}, 1.0]$ 夹紧 | 与 [PerspRecipUnit](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_persp.py#L36) 直接对接 |

颜色 63-bit 打包格式（每个 `(rgb_init, drgb_dx, drgb_step0)` 占 2 个 32-bit 字 `(lo, hi)`）：
- `lo[20:0]  = B[20:0]`
- `lo[31:21] = G[10:0]`
- `hi[9:0]   = G[20:11]`
- `hi[30:10] = R[20:0]`
- `hi[31]    = 0`（保留置零）

---

## 3. 32 字节对齐 DMA 命令流与寄存器规范（ABI v2）

### 3.1 冻结的 32-bit Wire 编码规范（所有包起始与长度均严格为 32B 整数倍）

每个命令包字 `W0` 的低 4 位固定为 `opcode = W0[3:0]`，所有保留位软件须写 `0`。

| `opcode` | 助记符 | 长度 | 唯一权威 32-bit 字布局（LSB-first Little-Endian，每字严格 32 bit） |
|---|---|---:|---|
| `0` | `CMD_END` | **32B (1 beat)** | `W0 = 0x00000000` (`op=0`, `[31:4]=0`)；`W1..W7 = 0`。执行 `BARRIER_DRAIN` 后结束整批命令流并置 `DONE`。 |
| `1` | `CMD_SET_TARGET` | **32B (1 beat)** | `W0`: `[3:0] op=1` \| `[5:4] fb_fmt` (`0=RGB565`, `1=XRGB8888`) \| `[7:6] rsv=0` \| `[19:8] fb_w[11:0]` \| `[31:20] fb_h[11:0]` (`4+2+2+12+12 = 32b`)<br/>`W1`: `fb_addr`（32B 对齐物理字节基址）<br/>`W2`: `fb_stride_bytes`（必须为 32 的倍数）<br/>`W3`: `zbuf_addr`（32B 对齐；0=禁用 Z）<br/>`W4`: `zbuf_stride_bytes`（32 的倍数，每像素 2B）<br/>`W5`: `[5:0] z_cfg` \| `[31:6] rsv=0`<br/>`W6`: `[24:0] tex_cfg` \| `[31:25] rsv=0`<br/>`W7`: `bg_color`（32-bit ARGB 越界默认色） |
| `2` | `CMD_CLEAR` | **32B (1 beat)** | `W0`: `[3:0] op=2` \| `[4] clear_color` \| `[5] clear_z` \| `[31:6] rsv=0`<br/>`W1`: `[11:0] x` \| `[15:12] rsv=0` \| `[27:16] y` \| `[31:28] rsv=0`<br/>`W2`: `[11:0] w` \| `[15:12] rsv=0` \| `[27:16] h` \| `[31:28] rsv=0`<br/>`W3`: `color_val`（`RGB565` 模式取 `[15:0]`；`XRGB8888` 模式取 `[31:0]`）<br/>`W4`: `[15:0] z_val` \| `[31:16] rsv=0`<br/>`W5..W7`: `0` |
| `3` | `CMD_TRAP_RGB` | **64B (2 beats)** | **Beat 0 (`W0..W7`)**：<br/>`W0`: `[3:0] op=3` \| `[4] gouraud_en` \| `[5] persp_en`（须为 `0`） \| `[6] ov_z_cfg` \| `[7] ov_tex_cfg`（须为 `0`） \| `[19:8] y_start[11:0]` \| `[31:20] y_count[11:0]`（**`4+1+1+1+1+12+12 = 32b`**）<br/>`W1`: `xL_start` (`Q16.16`)，`W2`: `dxL_dy` (`Q16.16`)<br/>`W3`: `xR_start` (`Q16.16`)，`W4`: `dxR_dy` (`Q16.16`)<br/>`W5`: `z_init` (`Q16.16`)，`W6`: `dz_dx` (`Q16.16`)，`W7`: `dz_step0` (`Q16.16`)<br/>**Beat 1 (`W8..W15`)**：<br/>`W8..W9`: `rgb_init_lo`, `rgb_init_hi` (3×21b `Q10.11`)<br/>`W10..W11`: `drgb_dx_lo`, `drgb_dx_hi`<br/>`W12..W13`: `drgb_step0_lo`, `drgb_step0_hi`<br/>`W14`: `[5:0] trap_z_cfg`（仅当 `W0[6]==1` 时覆盖生效） \| `[23:6] rsv=0` \| `[31:24] alpha_const`（**`alpha_const` 唯一权威字段**）<br/>`W15`: `[24:0] trap_tex_cfg`（`CMD_TRAP_RGB` 下须为 `0`） \| `[31:25] rsv=0` |
| `4` | `CMD_TRAP_TEX` | **128B (4 beats)** | **Beat 0–1 (`W0..W15`)**：与 `CMD_TRAP_RGB` 逐位同构，仅 `W0[3:0]=4`、`W0[5]=persp_en`、`W0[7]=ov_tex_cfg`（为 `1` 时由 `W15[24:0]` 覆盖 `tex_cfg`）<br/>**Beat 2 (`W16..W23`)**：<br/>`W16..W18`: `s_init, ds_dx, ds_step0` (`Q12.20`)<br/>`W19..W21`: `t_init, dt_dx, dt_step0` (`Q12.20`)<br/>`W22`: `q_init` (`UQ2.30`)，`W23`: `dq_dx` (`Q2.30`)<br/>**Beat 3 (`W24..W31`)**：<br/>`W24`: `dq_step0` (`Q2.30`)<br/>`W25..W31`: `0`（保留置零） |
| `5` | `CMD_BLIT_RGB565` | **32B (1 beat)** | `W0`: `[3:0] op=5` \| `[31:4] rsv=0`<br/>`W1`: `src_addr`（32B 对齐） \| `W2`: `src_stride_bytes`（32B 倍数）<br/>`W3`: `dst_addr`（32B 对齐） \| `W4`: `dst_stride_bytes`（32B 倍数）<br/>`W5`: `[15:0] dst_x` \| `[31:16] dst_y`<br/>`W6`: `[15:0] w` \| `[31:16] h`<br/>`W7`: `[15:0] src_x` \| `[31:16] src_y` |
| `6` | `CMD_LOAD_TMEM` | **32B (1 beat，可选)** | `W0`: `[3:0] op=6` \| `[4] src_is_rgb565` \| `[31:5] rsv=0`<br/>`W1`: `src_addr`（32B 对齐）<br/>`W2`: `[15:0] texel_count`（$\le 4096$） \| `[31:16] rsv=0`<br/>`W3`: `[24:0] tex_cfg` \| `[31:25] rsv=0`<br/>`W4..W7`: `0` |

#### 3.1.1 黄金 64 字节 `CMD_TRAP_RGB` 一致性测试向量（Firmware 与 RTL 必须逐字节一致）

输入梯形几何与平面梯度（斜左边 `dxL_dy = -0.5` 产生交替的 `carry_L`）：
- `y_start = 10`, `y_count = 4`, `gouraud_en = 1`, `persp_en = 0`, `ov_z_cfg = 1`, `ov_tex_cfg = 0`（`flags = 0x5`）
- `xL_start = 0x0010FFFF`（首行 `x_first = 16`）, `dxL_dy = -0.5` (`0xFFFF8000`, $k = -1, f_L = \text{0x8000}$)
- `xR_start = 0x0013FFFF`（首行 `x_last = 19`）, `dxR_dy = +0.25` (`0x00004000`)
- `Z(16.5, 10.5) = 1000.0`, `dZ/dx = +16.0`, `dZ/dy = -8.0` $\implies \text{dz\_step0} = -8.0 + (-1)\times 16.0 = -24.0$
- `RGB(16.5, 10.5) = (200.0, 100.0, 50.0)`, `dRGB/dx = (-4.0, +2.5, +1.0)`, `dRGB/dy = (+2.0, -1.5, +3.0)` $\implies \text{dRGB\_step0} = (+6.0, -4.0, +2.0)$
- `trap_z_cfg = 0x27`（`Z_TEST_EN | Z_WRITE_EN | Z_FUNC_LESS | COLOR_WRITE_EN`）, `alpha_const = 0xFF`, `trap_tex_cfg = 0x00000000`

精确 16 个 32-bit Little-Endian 编码字：
```text
W00 = 0x00400A53   W01 = 0x0010FFFF   W02 = 0xFFFF8000   W03 = 0x0013FFFF
W04 = 0x00004000   W05 = 0x03E80000   W06 = 0x00100000   W07 = 0xFFE80000
W08 = 0x00019000   W09 = 0x19000064   W10 = 0x80000800   W11 = 0x7F800002
W12 = 0x00001000   W13 = 0x00C003FC   W14 = 0xFF000027   W15 = 0x00000000
```
完整 64 字节字节流（Hex）：
```text
530a4000ffff10000080ffffffff1300004000000000e803000010000000e8ff0090010064000019000800800200807f00100000fc03c000270000ff00000000
```
对应逐行左起点真值（硬件解码与递推必须逐位匹配）：
- `y = 10`：`x = [16..19]`，`Z = 1000`，`RGB = (200.0, 100.0, 50.0)`
- `y = 11`（`carry_L = 1`）：`x = [16..20]`，`Z = 992`，`RGB = (202.0, 98.5, 53.0)`
- `y = 12`（`carry_L = 0`）：`x = [15..20]`，`Z = 968`，`RGB = (208.0, 94.5, 55.0)`
- `y = 13`（`carry_L = 1`）：`x = [15..20]`，`Z = 960`，`RGB = (210.0, 93.0, 58.0)`

### 3.2 APB CSR 寄存器映射（位于 `GFX2D_BASE = 0xf80c0000` 的 `+0x160..+0x194`）

移除原有的 `TRI0..TRI23`（`+0x100..+0x15C` 全部回收），在 [address_map.py](../../../gateware/machines/mega138k_ae350/address_map.py#L150) `GFX3D_REGS` 中定义 ABI v2 CSR：

| 偏移 | 名称 | 读写 | 说明 |
|---|---|---|---|
| `0x160` | `CTRL` | WO | `bit[0]=1` 启动执行 `[CMD_ADDR, CMD_ADDR + CMD_BYTES)` 命令流（要求 `2D busy==0 && 3D busy==0`） |
| `0x164` | `STATUS` | RO | `[0]=busy`, `[1]=done`, `[2]=err_param`（如 `CMD_ADDR`/`CMD_BYTES` 未 32B 对齐、`CMD_BYTES == 0` 或非法 opcode）, `[15:8]=VERSION`（固定为 **`2`**） |
| `0x168` | `FB_ADDR` | R/W | 当前颜色目标基址（可由 `CMD_SET_TARGET` 更新） |
| `0x16C` | `FB_STRIDE` | R/W | 当前颜色目标行跨度 |
| `0x170` | `TEX_CFG` | R/W | 纹理配置寄存器（也可由 `CMD_SET_TARGET`/`CMD_LOAD_TMEM`/`CMD_TRAP_TEX` 更新） |
| `0x174` | `BG_COLOR` | R/W | 边界默认色 |
| `0x178` | `Z_CFG` | R/W | 深度测试/写使能与比较函数 |
| `0x17C` | `ZBUF_ADDR` | R/W | 16-bit Z-Buffer 基址 |
| `0x180` | `TMEM_ADDR` | R/W | 保留现有 APB 写 TMEM 地址通道（每次写 `TMEM_DATA` 自增 1） |
| `0x184` | `TMEM_DATA` | WO | 保留现有 APB 写 TMEM 数据通道 |
| `0x188` | `PIXELS_OUT` | RO | 本次 CmdList 提交输出的总像素计数 |
| `0x18C` | `CMD_ADDR` | R/W | DMA 命令流物理起始地址（须 32B 对齐） |
| `0x190` | `CMD_BYTES` | R/W | 命令流最大字节数上限（须为 32 的正倍数；防止未遇 `CMD_END` 时死循环） |
| `0x194` | `CYCLES` | RO | 本次 CmdList 执行从 `START` 到 `DONE` 经历的 100 MHz DDR 时钟周期数 |

---

## 4. FPGA RTL 改造详细设计（5 大模块）

### 4.1 `Gfx3DCmdFetcher` 与清屏屏障合同（`gfx3d_cmd.py` + [gfx2d.py](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py)）
- **统一排空屏障（`BARRIER_DRAIN`）**：任何破坏性或切换目标/读出类命令（`CMD_CLEAR`、`CMD_SET_TARGET`、`CMD_BLIT_RGB565`、`CMD_END`）在修改任何状态或写 DDR 之前，**必须严格依次完成以下 4 步**：
  1. **等待片元流水线排空**：确认 `TrapRasterizer` 已空闲且 `~pipe_busy`（确保在清屏或切换前产生的所有像素均已离开 Late-Z 提交口）；
  2. **排空像素写合并缓冲**：将未满块的 `wb_cur` 与 `wb_pending` 全数写回 DDR，等待 `~wb_cur_valid & ~wb_pending_valid`（保证清屏之前画的像素**绝不可能晚于清屏落入 DDR**）；
  3. **按块刷回脏 Z 缓冲行**：检查 `z_row_valid` 与 40-bit 脏位图 `z_blk_dirty[0..39]`，将所有 `z_blk_dirty[b] == 1` 的 256-bit Z 块回写至 DDR3，然后才清零 `z_row_valid = 0`、`z_blk_loaded = 0`、`z_blk_dirty = 0`；
  4. **执行清屏/拷贝/切目标**：只有经过前 3 步屏障后，`CMD_CLEAR` 才能通过 256-bit byte-masked DDR 写（精确到 2 字节像素粒度）覆盖目标矩形 `[x, x+w) × [y, y+h)` 内的 Color 和/或 Z16。由此，即使部分清屏矩形横向跨越 16 像素 Z 块边界，矩形外的早期深度与颜色依然完好无损。
- **顺序 DMA 取指**：按 `cur_blk = CMD_ADDR[5:31]` 顺序读取 256-bit 命令 beat，`bytes_rem` 每读取 1 beat 减 32，归零自动视作隐式 `CMD_END`。`CMD_BLIT_RGB565` 通过双 beat 拼接桶形移位读写 DDR，完全不接触 GFX2D CSR 状态机，彻底规避 `fbcon`/IRQ 并发竞争。

### 4.2 精简 `TrapRasterizer` v2（替换 [gfx3d_raster.py](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_raster.py) 中的 `TriRasterizer`）
- **删除逻辑（共删减 ~750 行复杂 RTL）**：
  - 全部 `SETUP_AREA`、`SETUP_CLZ`、50 周期恢复除法器 `SETUP_DIV`、147-bit 16-通道梯度乘法与 `SETUP_GRAD_*`；
  - 2 块 `50×8` BSRAM `dx_mem / dy_mem`；
  - 每扫描线 36-bit 除法器 `SPAN_EDGE_DIV` 与 82-bit `SPAN_MAC` 乘法器；
  - 24 个 `TRI0..TRI23` MMIO 寄存器与重型合法性检查（`q_bad`、CW/CCW 互换、`sc_min > sc_max` 比较链）。
- **新增 5 状态 FSM（纯定点加法）**：`IDLE` → `ROW_CHECK` → `WALK` (`II=1`) → `ROW_STEP` (2 拍) → `DONE`：
  - `ROW_CHECK`：**先求横向可见交集，再触发 Z 块同步**：
    - 若 `y_count == 0` 直接进入 `DONE`；取有符号 16-bit 几何端点 `x_first_s = xL[31:16]`、`x_last_s = xR[31:16]`；
    - 求与合法屏幕横向边界 `[0, fb_w - 1]` 的交集：
      - `vis_x0 = (x_first_s < 0) ? 0 : x_first_s`
      - `vis_x1 = (x_last_s >= fb_w) ? (fb_w - 1) : x_last_s`
    - 判定整行空跨度标志：`row_empty = (y_cur >= fb_h) | (x_first_s > x_last_s) | (x_last_s < 0) | (x_first_s >= fb_w)`；
    - **交集为空（`row_empty == 1`）时：绝对不拉高 `row_sync_req`、不进入 `WALK`，直接跳入 `ROW_STEP`**（完全消除无效行 Z 预取与越界写风险）；
    - **交集非空（`row_empty == 0`）且启用 Z 缓冲时**：严格以 **`[vis_x0[11:4], vis_x1[11:4]]`** 作为本行起止 Z 块索引发起 `row_sync_req`，保证所有 DDR 读地址严格落在当前行 `zbuf_addr + y_cur * zbuf_stride_bytes` 与 `[0, (fb_w - 1) >> 4]` 块区间之内；
  - `WALK`（`II=1`）：`x_cur` 严格遍历可见区间 `[vis_x0, vis_x1]`（对于遵循 §2.1 预裁剪规则的合法梯形恒有 `vis_x0 == x_first_s`，起点与 `row_A` 零偏差；对于恶意负起点或右超限命令，可将单行最坏循环周期上界死锁控制在 `fb_w` 内且杜绝 `Z_LB`/颜色越界），每拍 `ready==1` 时同步累加 `dz_dx` / `drgb_dx`（及纹理模式 `ds_dx, dt_dx, dq_dx`），同时保留写使能纵深兜底 `out_bounds_kill = (y_cur >= fb_h) | (x_cur >= fb_w)`；
  - `ROW_STEP`（2 拍）：**绝不用 `vis_x0`/`vis_x1` 覆写或夹紧几何寄存器 `xL`/`xR`**——拍 1 无条件推进 `xL_next = xL + dxL_dy`、`xR_next = xR + dxR_dy` 与 `carry_L = ({1'b0, xL[15:0]} + {1'b0, dxL_dy[15:0]})[16]` 并给属性加 `step0`；拍 2 在 `carry_L==1` 时叠加 `dA_dx` 并递减 `y_rem`。

### 4.3 解锁片元管线真 `II=1` 与专用 `Frag3DMod`（[gfx3d_pipeline.py](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_pipeline.py) & [gfx2d.py](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py)）
- 现有 `PerspRecipUnit`（[gfx3d_persp.py#L36](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_persp.py#L36)）、`TmemSampler`（[gfx3d_tmem.py#L100](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_tmem.py#L100)）与 `BilinearFilter`（[gfx2d.py#L628](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py#L628)）均已是 **`II=1`**；仅 [gfx2d.py#L2264-L2280](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py#L2264-L2280) 复用 2D 折叠式 `ShaderALU` 才被 `alu_sub = 0..5` 卡死在 `II=6`。
- 保留 2D `ShaderALU` 原封不动（[gfx2d_host_test.py](../../../tests/mega138k_ae350/gfx2d_host_test.py) 零回归）；当 `frag3d.active == 1` 时，`bilinear.ce = ~frag3d.stall_in`，并在 `BilinearFilter.out` 后挂载 3 拍 `II=1` 专用 `Frag3DMod`（`tex_en ? mul_unorm8(tex, vert) : vert`，约 100 LUT + 1.5 DSP），直连 Late-Z `we_color / we_z`。

### 4.4 8-Bank 128-bit `ZBufferUnit` v2 与跨梯形行保留（[gfx3d_persp.py#L334](../../../gateware/machines/mega138k_ae350/peripherals/gfx3d_persp.py#L334) & [gfx2d.py#L2953](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py#L2953)）
1. **8-Bank 128-bit 宽端口 `Z_LB`**：拆为 **8 个 16-bit × 256 Bank**（按 `x[2:0]` 选 Bank，占 8 块 BSRAM）；管线正常读写 `Early-Z` / `Late-Z` 为单 Bank `II=1`；DDR 256-bit（16 个 Z16 像素）读写按奇偶 8 像素分 **2 拍**完成 unpack/pack（从 16 周期降至 **2 周期，8× 加速**）。
2. **跨梯形行保留与安全块级脏位图**：废除逐三角形重清与强刷；维护 `z_cur_y`、`z_blk_loaded[0..39]` 与 `z_blk_dirty[0..39]`（块编号严格受限于 `[vis_x0 >> 4, vis_x1 >> 4] ⊆ [0, (fb_w - 1) >> 4]`）。仅在行号切换（`y_cur != z_cur_y`）或遇到 `BARRIER_DRAIN`（`CMD_CLEAR` / `CMD_SET_TARGET` / `CMD_BLIT_RGB565` / `CMD_END`）时按 `z_blk_dirty` 刷回改写过的脏块，新梯形落在同一行且命中 `z_blk_loaded` 时 **0 额外 DDR 读开销**。

### 4.5 `II=1` 原生 `RGB565`/`XRGB8888` 写合并器（[gfx2d.py#L2922](../../../gateware/machines/mega138k_ae350/peripherals/gfx2d.py#L2922)）
- 删除 64×56-bit `px_fifo`（省 2 块 BSRAM）及 `wr_fsm` 每像素 `y * stride` 乘法器，改为在 `ROW_CHECK` 算一次 `row_fb_base = fb_addr + y * fb_stride_bytes`；
- 在 **`II=1`** 下直接按 `fb_fmt` 打包写入 `wb_cur`（`RGB565` 每 beat **16 像素**，`XRGB8888` 每 beat **8 像素**），跨 32B 边界或梯形/清屏屏障排空时 1 拍交由单级乒乓 `wb_pending` 排给 DDR3UI（`RGB565` 每 16 周期才发 1 beat，DDR3 接收余裕 8×）。

---

## 5. Linux 安全零写放大通路（UAPI v2 + 驱动 + `glx_tinygl.c`）

涉及文件：[ae350_gfx3d_uapi.h](../../../firmware/linux/ae350_gfx3d_uapi.h)、[riscv_mini_ae350_regs.h](../../../firmware/linux/riscv_mini_ae350_regs.h)、[riscv_mini_ae350_fb.c](../../../firmware/linux/riscv_mini_ae350_fb.c)、[glx_tinygl.c](../../../firmware/linux/x11-gl/glx_tinygl.c)。

### 5.1 消除 TOCTOU 的内核私有 DMA 命令环与按文件句柄隔离的结果缓冲

> **[!IMPORTANT] 两大安全/一致性底线：命令环绝不用户态共享 + 每文件句柄独占结果缓冲**
> 1. **防 TOCTOU**：`/dev/ae350-gfx3d` 节点权限为 `0666`，若将 DMA 命令缓冲可写映射给用户态，并发线程可在内核校验完之后改写命令内容或物理地址。
> 2. **防多客户端成品帧踩踏**：若多个客户端共用同一块全局 Color Buffer，客户端 A 的 `ioctl` 返回并进入用户态逐行 `memcpy` 时，客户端 B 可立即提交新帧将 A 正在读取的像素覆写。因此**每个 `open("/dev/ae350-gfx3d")` 必须拥有各自独立的私有 Color/Z/TMEM 上下文**。

具体防线与接口设计（`AE350_GFX3D_ABI_VERSION = 2`）：
1. **驱动缓冲分配与所有权隔离**（[riscv_mini_ae350_fb.c#L1096](../../../firmware/linux/riscv_mini_ae350_fb.c#L1096)）：
   - **共享私有命令环**（在 `probe` 分配，仅 `fb->gfx3d_lock` 持有者可用）：`fb->gfx3d_cmd_cpu / gfx3d_cmd_dma`（**512 KB 内核私有，绝不对任何进程 `mmap`**）；
   - **按打开文件句柄分配的私有渲染上下文 `struct ae350_gfx3d_ctx`**（在 `open()` 分配、`release()` 释放，并发上限如 `AE350_GFX3D_MAX_CLIENTS = 8`，单客户端约占 1.2 MB / 总可用 1,020 MB）：
     - `ctx->color_cpu / ctx->color_dma`：`PAGE_ALIGN(640 * 480 * 2)`（约 600 KB，`RGB565` 离屏成品缓冲），**仅对该 `filp` 允许只读 `mmap`（驱动拒绝带 `VM_WRITE` / `VM_MAYWRITE` 的映射）**；自 `ioctl` 返回起直到客户端自己下一次 `SUBMIT_CMDLIST`（或 `close`）之前，**任何其他进程/句柄均无权覆盖该缓冲**，彻底保证 XShm 逐行拷贝期间的所有权与帧完整性；
     - `ctx->z_cpu / ctx->z_dma`：`PAGE_ALIGN(640 * 480 * 2)`（约 600 KB，16-bit Z 缓冲），完全内核私有，不开放 `mmap`；
     - `ctx->tmem_shadow[4096]`（16 KB）+ `ctx->tex_cfg` / `ctx->tex_valid`：片上 4-Bank TMEM 为单套硬件共享资源，驱动以 `fb->tmem_owner` 懒惰切换机制在 `SUBMIT_CMDLIST` 持锁期自动恢复当前 `ctx` 的纹理状态（仅当上次使用硬件的不是同一个 `ctx` 时重装 TMEM），确保并发纹理客户端互不串扰；
     - `release()` 须先获取 `fb->gfx3d_lock`（等待任何硬件空闲）、清空匹配的 `fb->tmem_owner` 后再释放 `ctx` DMA 缓冲（Linux VFS 保证所有基于该 `filp` 的 `mmap` VMA 关闭后才调用 `release()`）。
2. **用户态暂存与一次性受控提交（`AE350_GFX3D_IOC_SUBMIT_CMDLIST`）**：
   - 用户态在自己的普通内存暂存区（`malloc`/静态缓冲）装配本帧命令流，通过 `{width, height, cmd_ptr, cmd_bytes, present_en, present_src_x, present_src_y, present_dst_x, present_dst_y, present_w, present_h}` 提交；
   - 内核在持有 `fb->gfx3d_lock` 期间完成以下严格序列，并直到 **`G3D_DONE` 返回前始终保持互斥锁，确保私有 DMA 命令缓冲内容不可变更**：
     1. 检验 `width/height` 合法（$1 \le w \le 640,\ 1 \le h \le 480$）、`cmd_bytes > 0`、`cmd_bytes % 32 == 0` 且 `cmd_bytes <= 512 KB - 96 B`；
     2. **一次性 `copy_from_user`** 将用户命令流拷入 `fb->gfx3d_cmd_cpu + 32`；
     3. **逐包遍历校验内核私有副本**（不回读用户态内存）：
        - 用户段仅允许白名单指令 **`{CMD_END(0), CMD_CLEAR(2), CMD_TRAP_RGB(3), CMD_TRAP_TEX(4)}`**，任何 `CMD_SET_TARGET`、`CMD_BLIT_RGB565`、`CMD_LOAD_TMEM` 或未知 opcode 一律返回 `-EINVAL`；
        - 按 opcode 核查实际包长（`32 / 64 / 128` 字节）不得超过剩余未解析字节（禁止截断包）；
        - 检查 `CMD_CLEAR` 所有保留位为 0，且矩形 `(x, y, w, h)` 用防溢出无符号减法算术满足 `x <= req.width && w <= req.width - x && y <= req.height && h <= req.height - y`；
        - 检查 `CMD_TRAP_RGB` / `CMD_TRAP_TEX` 标志与保留位（例如 `CMD_TRAP_RGB` 须满足 `persp_en == 0 && ov_tex_cfg == 0 && W15 == 0`），且 `y_start <= req.height && y_count <= req.height - y_start`；
        - **精确确定用户有效前缀结尾 `end_off`**：若在用户段内遇到首个 `CMD_END`，则 **`end_off` 设为该 `CMD_END` 所在的字节偏移**（有效用户命令前缀严格定义为 **`[32, end_off)`，排除用户自己的 `CMD_END` 并丢弃其后所有字节**）；若未遇 `CMD_END`，则 `end_off = 32 + cmd_bytes`；
     4. **由内核独占填装首部与从 `end_off` 开始的尾部指令**：
        - 在偏移 `0`（32B）填入内核构造的 `CMD_SET_TARGET`（强制写入 **`ctx->color_dma`**、**`ctx->z_dma`**、`fb_fmt = RGB565`、`stride = ALIGN(width, 16) * 2`）；
        - 若请求 `present_en == 1`：须确认调用者持有显式独占显示授权（如全屏/独占显示标志且无 X11 窗口竞争），**并用防溢出整型算术同时校验源矩形与目标 `/dev/fb0` 矩形**：
          - `present_w > 0 && present_h > 0`；
          - **源矩形约束（在本次 `req.width × req.height` 与 `ctx->color_dma` 边界内）**：`present_src_x <= req.width && present_w <= req.width - present_src_x` 且 `present_src_y <= req.height && present_h <= req.height - present_src_y`；
          - **目标矩形约束（在 `/dev/fb0` `fb->width × fb->height` 边界内）**：`present_dst_x <= fb->width && present_w <= fb->width - present_dst_x` 且 `present_dst_y <= fb->height && present_h <= fb->height - present_dst_y`；
          - 任何越界均返回 `-EINVAL`；全部合法后，**从 `end_off` 起写（覆盖原用户 `CMD_END` 槽位）** 填入内核构造的 `CMD_BLIT_RGB565`（`src_addr = ctx->color_dma, dst_addr = fb->dma[fb->active_slot]`），再在 `end_off + 32` 写入**唯一的最终 `CMD_END`**，`total_cmd_bytes = end_off + 64`；
        - 若未启用独占直出：直接**从 `end_off` 起写（覆盖原用户 `CMD_END` 槽位）** 写入**唯一的最终 `CMD_END`**，`total_cmd_bytes = end_off + 32`；
     5. 对 `fb->gfx3d_cmd_cpu[0 .. total_cmd_bytes)` 执行 `ae350_cache_clean_range`；按需恢复 `ctx` 的 TMEM；写 `G3D_CMD_ADDR`、`G3D_CMD_BYTES`、`G3D_CTRL = 1`；等待 `G3D_DONE`；读取 `G3D_PIXELS_OUT` 与 `G3D_CYCLES`；
     6. 维护读一致性并释放 `fb->gfx3d_lock`：非直出路径对 **`ctx->color_cpu`** 目标尺寸执行 `ae350_cache_inval_range` 供本句柄只读 `mmap` 安全读取（此后即使另一进程立即抢占锁提交帧，也只会写其自己的 `ctx2->color_dma`，绝不影响本客户端正在复制 `ctx->color_cpu`）；独占直出路径对 `/dev/fb0` 目标矩形执行 `ae350_fb_inval_rect`。

### 5.2 上屏策略：普通窗口默认走 X11 (`XShmPutImage`)，直出保留给显式独占路径

1. **普通 X11 窗口默认通路（`AE350_GL_PRESENT=x11`，默认启用）**：
   - `XTranslateCoordinates` 只能拿到窗口左上角起点，无法获取被其他前景窗口遮挡后的可见裁剪区（Region/ClipList），也不能阻止 blitter 运行瞬间窗口移动/升层，若强行 DMA 直写 `/dev/fb0` 会**直接画花前台覆盖窗口**，事后的 `XSync` 无法修复已被破坏的前台像素；
   - 同时需明确：**`XShmCreateImage` + `XShmAttach` 在协议层把 X Server 绑定到 `shmget` 分配的 SysV `shmid` 段**，若仅在客户端偷偷将 `ctx->ximg->data` 重指向 `/dev/ae350-gfx3d` 的 `mmap` 地址，X Server（`Xfbdev`）仍会去读旧的 SysV 共享内存段，**无法呈现真实硬件渲染画面**；
   - 因此，Phase 4 窗口化默认链路明确采用 **每客户端私有只读 `mmap` + 轻量 XShm 上屏**：
     1. 通过 `mmap(..., PROT_READ, MAP_SHARED, ctx->gfx_fd, 0)` 将**本 `gfx_fd` 私有**的 `RGB565` 离屏颜色缓冲以只读方式映射到进程空间；
     2. 在 `glXSwapBuffers` 提交完 `IOC_SUBMIT_CMDLIST` 后，在完全拥有 `ctx->color_cpu` 本帧数据所有权的前提下，按行执行**跨度感知 `memcpy`**，将原生 `RGB565` 离屏缓冲（`$320 \times 240 \times 2 = 150\text{ KB}`，零像素格式转码、零 `copy_to_user`、零内核缓冲分配）拷入已 `XShmAttach` 的 `shminfo.shmaddr`（`ctx->ximg->data`），随后调用 `XShmPutImage` + `XSync`，让 `Xfbdev` 完整负责窗口裁剪、叠放次序与重绘；
   - **后续演进说明**：连这 `150 KB` 拷贝都要在多窗口 X11 下消去的话，需要驱动程序与 X Server 共同支持的跨进程零拷贝缓冲共享与 Clip-Rect 协议（如 `DRI2`/`DRI3` + `dma-buf` 或 `Xfbdev` 专用裁剪表 DMA 扩展），列为 Phase 4 之后的长期增强，不混入本期范围。
2. **显式独占直出通路（`AE350_GL_PRESENT=direct`）**：
   - 保留 `CMD_BLIT_RGB565` 直拷 `/dev/fb0` 能力，但**严格限定用于裸机双缓冲、或不存在任何重叠 X11 窗口且获内核授权的独占全屏/Kiosk 直出场景**，避免与桌面多窗口语义冲突。

---

## 6. 资源、时序与性能预算

### 6.1 GW5AST-138K 资源与时序预算对比

| 指标 | Chip 总量 | GFX3D v1 实测 (`247298905ef6`) | GFX3D v2 预计增量 / 占率 | 关键依据 |
|---|---:|---|---|---|
| **CLS** | 69,120 | **55,263 (80%)** | **~51,500–53,500 (~75–77%)** | 删去 50b/36b 除法器、147b/82b 乘加、24×32b MMIO 及重校验网络（估算省 ~3,000–5,000 CLS）；新增 CmdFetcher + Frag3DMod + 256b 写合并约 +1,000–1,500 CLS |
| **BSRAM (18Kb)** | 340 | **217 (64%)** | **~221–223 (~65–66%)** | +8 块 128-bit `Z_LB`、-2 块 `dx/dy_mem`、-2 块 `px_fifo`（净增 ~4 块，距 340 块上限仍余 ~117 块） |
| **DSP (MULT27X18)** | 298 | **60.5 (21%)** | **~60–62 (~21%)** | 删 Setup/MAC 乘法；保留 `PerspRecipUnit` (6 DSP) + `Frag3DMod` (~1.5 DSP) |
| **100 MHz 时序闭合** | — | 0 setup / 0 hold | **0 setup / 0 hold（更宽松）** | 长组合路径与扇出显著收缩，`wr_fsm` / `Setup` 关键路径消失 |

### 6.2 端到端单帧耗时与 FPS 预算（800 MHz CPU / 100 MHz DDR UI）

> 注：下表所有 FPS 均严格按 $\text{FPS} = 1000 / T_{\text{total}}(\text{ms})$ 换算，并将 X11 `XSync` IPC 往返与调度等待单独拆分列出。

| 场景 | 子阶段 | v1 实测耗时 | v2 设计目标预算 | 关键优化来源 |
|---|---|---:|---:|---|
| **裸机 `$640 \times 480$`**<br/>(1,000 tris, 纹理+Z, 原生 `RGB565` 双缓冲直出) | 顶点+裁剪+CPU Setup+写 CmdList | `3.08 + 5.51 + 14.04 ≈ 22.6 ms` | **~3.8–4.5 ms** | 删除 26,000 次 MMIO；纯裸机顺序装配 109 KB CmdList |
| | 硬件 Clear (Color 565 + Z16) | `~5.4 ms` (GFX2D) | **~0.85 ms** | `CMD_CLEAR` 256-bit 全速 DMA 清屏 |
| | 硬件光栅化 + 8B-Z + DDR 写回 | `75.33 ms` | **~6.0–7.5 ms** | `II=6 → II=1` + 8-bank `Z_LB` + 跨梯形 Z 保留 + 16pix/beat `RGB565` 写合并 |
| | **单帧合计 / FPS** | **`97.96 ms` (`10.20 FPS`)** | **`~10.7–12.9 ms` (`~78–93 FPS`)** | 较 v1 提升 **~8×**，反超 SW (`25.28 FPS`) **~3×+** |
| **Linux X11 默认窗口模式 (`x11`)**<br/>`$320 \times 240$` (`glxgears` / `glxmesh`) | 顶点+Setup+`copy_from_user`+校验 | `~15–20 ms` | **~3.8–4.8 ms** | 1 次 54–109 KB `copy_from_user` + 包头校验（约 `0.3–0.5 ms`）+ `3` 次 MMIO |
| | 硬件 Clear + `II=1` Raster + Z | `~55–100 ms`（含 READBACK） | **~2.0–2.5 ms** | 硬件全包干渲染至每 fd 私有的 `RGB565` 离屏缓冲 |
| | 跨度感知 `RGB565` 150 KB 拷入 SysV XShm + `XShmPutImage` 提交 | （原含 XRGB→565 转码 + `copy_to_user` + XShmPutImage） | **~4.0–5.0 ms** | 只读 `mmap` + 原生 `RGB565` 行 `memcpy`（无转码）+ 标准 `XShmPutImage`（渲染+本地拷贝小计 `~9.8–12.3 ms`） |
| | `XSync` IPC 往返与客户端/`Xfbdev` 调度等待 | （计入上项） | **~1.5–4.0 ms** | `XShmPutImage` 跨进程 UNIX socket 唤醒与 `Xfbdev` 绘制合并/回执等待 |
| | **端到端单帧合计 / FPS** | **`75–122 ms` (`8.2–13.3 FPS`)** | **`~11.3–16.3 ms` (`~61–88 FPS`)** | 较 v1 提升 **~6×–9×**，稳定领先 SW (`29–33.5 FPS`) 且 **100% 尊重重叠窗口** |
| **Linux 显式独占直出 (`direct`)**<br/>`$320 \times 240$`（全屏无窗口遮挡） | Setup+`copy_from_user`+校验+硬件+`CMD_BLIT_RGB565`+返回收尾(`0.2–0.5 ms`) | — | **`~6.2–8.0 ms` (`~125–161 FPS` 无 VSYNC 上限)** | 免去 XShm 150 KB 拷贝与 X Server IPC，由 `CMD_BLIT_RGB565` 直接上屏（0 CPU 像素拷贝） |

> 上述 v2 帧率均为架构与时钟周期估算下的 **目标设计预算（Design Target）**，实际表现以板上 `G3D_CYCLES` 与 `ae350_tinygl_bench` / `--x11-test` 实测回执为准。

---

## 7. 分阶段实施路线、受影响文件与验收标准

### Phase 1：RTL 实现与 Migen 周期精确仿真验证
- **涉及文件**：
  - `gateware/machines/mega138k_ae350/peripherals/gfx3d_raster.py`（重构为 `TrapRasterizer` v2）
  - `gateware/machines/mega138k_ae350/peripherals/gfx3d_persp.py`（8-Bank 128-bit `ZBufferUnit` v2）
  - `gateware/machines/mega138k_ae350/peripherals/gfx3d_pipeline.py`（接入真 `II=1` 3 拍 `Frag3DMod` 与 8-bank Z）
  - `gateware/machines/mega138k_ae350/peripherals/gfx2d.py`（`Gfx3DCmdFetcher`、`BARRIER_DRAIN`、`CMD_CLEAR`、`CMD_BLIT_RGB565`、`II=1` 写合并器、ABI v2 CSR）
  - `gateware/machines/mega138k_ae350/address_map.py`（更新 `GFX3D_REGS`）
  - 若新增 `gfx3d_cmd.py`，同步加入 [ae350.py](../../../scripts/modular/machines/mega138k_ae350/ae350.py) 输入闭包清单
  - 仿真测试更新：[gfx3d_stage3_raster_test.py](../../../tests/mega138k_ae350/gfx3d_stage3_raster_test.py)、[gfx3d_stage4_persp_z_test.py](../../../tests/mega138k_ae350/gfx3d_stage4_persp_z_test.py)、[gfx3d_pipeline_test.py](../../../tests/mega138k_ae350/gfx3d_pipeline_test.py)、[gfx3d_soc_csr_test.py](../../../tests/mega138k_ae350/gfx3d_soc_csr_test.py)、[gfx2d_host_test.py](../../../tests/mega138k_ae350/gfx2d_host_test.py)
- **强制仿真验收测试集（必须全部通过）**：
  1. **Golden 64B 向量一致性**：RTL 解码 §3.1.1 给出的 64 字节 `CMD_TRAP_RGB` 黄金向量，逐行左起点与逐像素输出须与期望值 100% 匹配；
  2. **跨左裁剪边界梯形精度测试**：构造一条斜左边跨越 `x = 0` 且带 Z/RGB/STQ 梯度的三角形，经垂直分割成两段子梯形送入仿真，结果须与独立浮点像素中心 `(x + 0.5, y + 0.5)` 参考模型逐像素一致；
  3. **横向越界 Z 预取与行交集检验**：构造直接送入 RTL 的左全空 `[-24, -4]`、右全空 `[fb_w+8, fb_w+32]`、以及跨界 `[-12, 20]` / `[fb_w-8, fb_w+40]` 梯形，**记录并校验每一笔实际发出的 `DDR3UI` 读写地址与 `z_blk_loaded`/`z_blk_dirty` 索引**：空交集行必须 0 笔 DDR 事务；跨界行全部 Z 读写地址必须严格位于该行 `[0, (fb_w - 1) >> 4]` 区间内且不发生负索引回卷；
  4. **单提交内 Clear 屏障测试（`draw → partial CMD_CLEAR → depth-tested draw`）**：在同一条 CmdList 中先后执行“绘制三角形 A → 跨 16 像素 Z 块边界的部分区域 `CMD_CLEAR` → 深度测试绘制三角形 B”，核验 Color 与 Z DDR 内存中清屏矩形内被重置、矩形外旧颜色与旧深度完好保留、且 B 正确响应清屏内外两种深度；
  5. **2D 零回归与连续 `II=1` 吞吐验证**：[gfx2d_host_test.py](../../../tests/mega138k_ae350/gfx2d_host_test.py) 全数通过，且稳态每像素 `1 cycle/pixel`。

### Phase 2：Gateware 综合与 100 MHz PnR
- **构建命令**（严格复用 `--workspace default`）：
  `nix develop -c python scripts/mini.py build gateware --machine mega138k_ae350 --synthesize --workspace default --purpose gfx3d-v2`
- **验收标准**：100 MHz 主/DDR 时钟与全体派生时钟 `setup: 0, hold: 0`、无新增最小脉宽违例，CLS 占用率较 `80%` 明显下降。

### Phase 3：裸机固件重构与实板基准压测
- **涉及文件**：
  - 新增共用头文件 `firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d_setup.h`（同步加入 [busybox.py](../../../scripts/modular/machines/mega138k_ae350/busybox.py) 闭包）；
  - 更新 [ae350_gfx3d.h](../../../firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d.h)、[ae350_gfx3d.c](../../../firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d.c)、[ae350_tinygl_bench.c](../../../firmware/diagnostics/mega138k_ae350/ae350_tinygl_bench.c)。
- **验收标准**：
  - 新增主机/固件自测断言：C 语言打包器对 §3.1.1 测试用例输出的 64 字节与黄金十六进制串**逐字节一致**；
  - 仅通过 `board ae350-upload` 烧录至 FPGA SRAM + DDR 实板跑 `$320 \times 240$` 与 `$640 \times 480$` 基准（不写 Flash），记录实测 FPS 与 `G3D_CYCLES` 硬件剖析回执。

### Phase 4：Linux 6.18.64 驱动、X11/TinyGL 实板与 HDMI 采集卡验收
- **涉及文件**：
  - [ae350_gfx3d_uapi.h](../../../firmware/linux/ae350_gfx3d_uapi.h)、[riscv_mini_ae350_regs.h](../../../firmware/linux/riscv_mini_ae350_regs.h)、[riscv_mini_ae350_fb.c](../../../firmware/linux/riscv_mini_ae350_fb.c)
  - [glx_tinygl.c](../../../firmware/linux/x11-gl/glx_tinygl.c)
- **验收标准**：
  1. 执行 `nix develop -c python firmware/linux/install.py build/vendor/linux-6.18.64 --machine mega138k_ae350` 同步驱动并重新构建 `rootfs` 与 `Image`（保持 `<= 12 MiB`）；
  2. **内核安全边界与结尾包负向测试**：校验可写 `mmap` 被 `-EACCES`/`-EINVAL` 拒绝、非白名单 opcode / 截断包长 / 越界 `CMD_CLEAR` / 越界 `y_start + y_count` / 独占 `CMD_BLIT_RGB565` 源矩形与目标矩形越界及整型溢出均被拒绝、用户自带 `CMD_END` 后尾随字节被截断排除且不阻碍内核尾包（独占 `BLIT` + 唯一 `END`）执行、提交期间修改用户源暂存区不影响硬件私有副本；
  3. **多客户端隔离并发验收**：启动两个各自 `open("/dev/ae350-gfx3d")` 的进程（或双窗口）交替并发提交不同纯色与带纹理帧并经 XShm 上屏，**逐帧核对两窗口像素与 CRC**，确认零跨客户端帧覆写与零 TMEM 串扰；
  4. **窗口叠加正确性与实时性能实板测试**：在默认 `AE350_GL_PRESENT=x11` 下通过 `--x11-test` 运行 `AE350_X11_GL_ALL_PASS` 并叠加前置重叠测试窗口验证无画花覆盖；另可单独校验 `AE350_GL_PRESENT=direct`（显式独占全屏）及 `/dev/video0` 采集卡 HDMI 抓拍。

---

## 8. 实施前核对决策

1. **直接以 v2 RTL 替换 v1**：删除 `TriRasterizer` 内置 Setup/CLZ/除法器与 `TRI0..23` MMIO 接口，释放 GW5AST-138K 紧缺的 CLS 资源并统一维护单一接口；
2. **TOCTOU 免疫的私有命令环 + 每打开句柄私有结果缓冲**：命令缓冲**永不对用户态 `mmap`**，统一由用户态暂存 + 一次性 `copy_from_user` + 内核包级校验 + 内核从用户 `CMD_END` 偏移处接续写入尾包；Color/Z/TMEM 影子状态按 `open` 文件句柄独立隔离（Color 仅只读 `mmap` 给所属句柄），确保逐行 `memcpy` 期间所有权稳定不踩踏；
3. **默认 X11 合成（`x11`）+ 独占直出（`direct`）分离**：普通 X11 窗口默认经只读 `mmap` 跨度感知 `RGB565` 拷贝至 `XShm` 并由 `Xfbdev` 安全合成，消除重写重叠窗口风险；`CMD_BLIT_RGB565` 硬件直出（带源/目标双矩形内核校验）保留给裸机与显式独占全屏通路。
