# 路由器隧道 VIF 与 WireGuard 硬件解密方案

状态：设计稿第 3 版（2026-12-14），基线 `cca4592`。未实现。第 2 版根据第 31 轮架构审查补齐了安全契约和队列契约；第 3 版根据第 32 轮审查修正了 IPv6 AllowedIPs、流水线 0 带宽、内核钩子、事件和 fence 顺序。

## 目标

1. **通用隧道 VIF。** 终结于本机的 VXLAN 和 WireGuard 流量在硬件中解包，内层包作为来自某个隧道 VIF/VRF 的流量重新进入 L3 流水线，按现有路由、nexthop、改写规则转发或上送。
2. **降速 WireGuard 硬件解密。** 两个 SFP 口共享一个 ChaCha20-Poly1305 解密引擎，目标约 1–2 Gbps。认证失败、重放、过期或越权的包在硬件内丢弃。
3. **Linux 控制面。** 板上 Linux 内核 WireGuard（`wg0`）负责握手、密钥和定时器；会话密钥由驱动下发到硬件表。

不在本阶段：WireGuard 加密方向（出隧道仍由内核软件加密后经注入口发送）、VXLAN 封装、线速解密、IPv4 分片的隧道报文、带扩展头的 IPv6 外层。

## 现状（与设计相关的事实）

- 每个 SFP 口一条流水线：解析器 → 9 级策略（`POLICY_STAGES = 9`）→ PacketBuffer → 出口仲裁（SFP0/SFP1/punt）→ 改写 → TX。
- **PacketBuffer 每条流水线只有一个 FIFO**，策略结果在帧尾提交时随描述符写入；队头帧由各出口仲裁按动作取走。所以任何出口卡住，都会堵住同一流水线后面的所有帧。
- **SFP0 RX** 前面是 `XGMAC128RxFrameFIFO(depth=256, reserve=128)`。MAC 不能反压，入口仲裁（SFP0 RX 对 CPU inject）等待期间的数据全靠这个 FIFO 吸收。这个 FIFO **是流式的**：帧头到了就往下游送，不等帧尾。
- VIF 表按（端口 1 位, VLAN）映射到（vif, vrf, l3_en, mtu）。解析器能识别 VXLAN（UDP 4789），但没有解包逻辑。
- 布局已经预留了 `PORT_RECIRC=3`、`ACT_RECIRC=4` 和元数据 `recirc_cnt`，目前未使用。
- RouterDMA 的 punt 头第 3 字（word 3）是 `flow_hash`，软件依赖它的语义。第 0/1/2 字还有共 13 位保留位。
- 表编程走 APB 表命令接口（data0–3，128 位）和 drain fence（`rx_ok_frames` 对 `frames_done`）。
- 资源（r30）：CLS 55057/69120（80%），BSRAM 319/340（剩 21 块），DSP 1.5/298。

## 安全契约（必须先满足，再写 RTL）

### S1. 每个接收密钥只有一个所有者

- **一个 keypair 要么一生归硬件，要么一生归内核，不迁移。**
  - 归硬件的 keypair：内核在**所有入口**（路由器 netdev、1G 管理口、回环）都丢弃它的数据包，不解密。内核补丁在 `wg_packet_receive` 的数据包路径上先检查 keypair 的 `hw_owned` 标志，再做解密。
  - 硬件撤下会话（过期、对端删除、接口关闭、AllowedIPs 超出硬件容量）后，这个 keypair 作废，不交还内核；需要时由内核重新握手。
  - 硬件装不下的 keypair（会话表满等）从创建起就归内核，硬件 CAM 里没有它的 index。
- **`hw_owned` 在 keypair 可见之前置位。** 在 `wg_noise_handshake_begin_session` 内、`wg_index_hashtable_insert` 之前设置，`wg_packet_receive` 永远看不到未标记的 keypair。
- **安装顺序：先硬件，后启用。**
  - 响应方：处理 initiation、生成 keypair 后，先标记 `hw_owned`，写硬件会话（含 fence），然后才发 response。
  - 发起方：处理 response、生成 keypair 后，先标记、写硬件，然后才发第一个数据包。
  - 内核握手在工作队列（`wg_packet_handshake_receive_worker`）里处理，可以睡眠。驱动的同步 APB 写入和 fence 放在这里，但必须在自旋锁之外。
- **撤下在不可睡眠的上下文里发生。** keypair 销毁（`keypair_free_rcu`、`wg_noise_keypairs_clear`）在 RCU 或自旋锁上下文里，不能等 APB 和 fence。驱动把硬件删除、fence 和槽位回收推迟到工作队列；槽位在 fence 完成前不能重用（generation 已经加一，在途帧会被丢弃）。
- 因 AllowedIPs 超出容量而撤下仍在使用的会话时，同时触发重新握手（`wg_packet_send_queued_handshake_initiation`），而不是让接收方向静默黑洞到 `REKEY_AFTER_TIME`。
  - 所以 keypair 收到第一个数据包之前，硬件已经持有它。内核从没解密过它的包，硬件重放窗口从全零开始就是正确的，不需要交接重放状态。
- **安装窗口内到达的包**：CAM 尚未命中，按 LOCAL 上送；内核看到 `hw_owned` 就丢弃。这种包至多是握手刚完成时的少量包，WG 会按正常机制重传或由下一个包确认。
- **硬件规则**：CAM 命中的数据包一律由硬件处理，失败就丢弃，**绝不上送内核**。只有 CAM 未命中的包才上送。

### S2. AllowedIPs 用全局最长前缀匹配

WireGuard 的规则是：内层源地址在**整个接口**所有对端的 AllowedIPs 上做最长前缀匹配，结果必须正好是解密所用的对端。只看本会话的前缀是错的。例如 A 有 `10.0.0.0/8`、B 有 `10.1.0.0/16` 时，A 发来源地址 `10.1.2.3` 的包必须拒绝。

- 硬件一张 AllowedIPs LPM 表，所有 WG 接口共用，每项带 tun_id 键（与 `L3RouteTable` 按 VRF 分区的方式相同）：（tun_id, 前缀）→ peer_id。
- **不能复用 `L3RouteTable`。** 它的 IPv6 只匹配高 64 位（/0–/64），而 WG 常用 `/128` 主机前缀（同一个 /64 内多个对端）。AllowedIPs 表的 IPv6 项做完整 128 位前缀/掩码匹配。
- 首期容量 16 条 IPv4、8 条 IPv6（128 位）。
- 会话表每项带 peer_id。只有满足 `lpm(内层源地址).peer_id == 会话.peer_id` 才接受；未命中也拒绝。
- 某个接口的 AllowedIPs 总数超过硬件容量时，整个接口不卸载。已有的硬件会话按 S1 撤下作废，之后的 keypair 全部归内核。
- AllowedIPs 变更时，驱动先更新 LPM 表，再做 fence（见 Q4），保证变更之后被接受的包都是按新表检查的。

### S3. 内核事件：确认、漫游、定时器、keepalive

被硬件处理掉的包内核看不到，但内核状态机依赖这些包。硬件在**认证通过且重放检查通过之后**产生事件。事件放在一个按接受顺序排列的事件 FIFO 里，作为短 punt 帧（reason `PUNT_TUN_EVENT`）经 `arb_punt` 送入 DDR 环。

**每个被接受的包至多产生一个事件**，事件带标志位掩码，下表各项可以同时置位：

| 标志 | 触发条件 | 内核动作 |
|---|---|---|
| FIRST | 会话第一个被接受的包 | `wg_noise_received_with_keypair`；返回真时再调用 `wg_timers_handshake_complete` 和 `wg_packet_send_staged_packets` |
| ENDPOINT | 外层源地址或端口与会话记录的不同（会话存一个 32 位端点哈希，事件携带完整地址） | 更新对端端点（漫游） |
| KEEPALIVE | 明文长度为 0 的数据包 | `wg_timers_any_authenticated_packet_received` 和 `_traversal`；**不调用** `wg_timers_data_received` |
| ALIVE | 会话有**非空**数据包被接受后，全局 250 ms 节拍时各发一次（每会话一个粘滞位，keepalive 不置位） | `wg_timers_data_received`，加上 `any_authenticated_packet_received` 和 `_traversal`，更新统计 |

- ALIVE 只统计非空包。如果 keepalive 也触发 `wg_timers_data_received`，两端会每 `KEEPALIVE_TIMEOUT`（10 s）互发 keepalive，形成乒乓。
- **FIRST 绝不丢。** 事件 FIFO 满时，带 FIRST 的帧在引擎提交前停顿等待，不丢弃。其他标志在 FIFO 满时可以合并进会话的粘滞位，下一次 ALIVE 时补发。

- 每个事件都带会话号、generation、最近的计数器值和外层地址。
- 同一会话的事件按接受顺序到达。内层目的是本机、经 punt 交给 `wg0` 的包也带会话号；内核的卸载接收钩子自己会再做一次确认检查，所以这类包和事件之间不要求先后顺序。
- 计数器上限：计数器 ≥ `REJECT_AFTER_MESSAGES` 的包一律丢弃，与内核相同。
- 过期：会话表每项带一个过期时间（16 位秒），和全局秒计数器比较。过期后硬件自己拒绝，不依赖驱动及时删除。驱动在 keypair 创建时按 `REJECT_AFTER_TIME` 写入过期时间。

### S4. 密钥只写不读

- 密钥经 8 个**只写**暂存寄存器写入。读这些寄存器返回 0。
- 用一条表命令（会话号、generation）把暂存密钥提交进会话表，提交后暂存寄存器立即清零。
- 会话表的表命令读只返回 valid、generation、receiver index、peer_id 和过期时间，**不返回密钥**。
- 表命令响应**不回显**写入数据，对 WG 表恒为 0。
- 密钥存储（1 块 BSRAM）不挂在任何可读总线上。

### S5. 认证前的明文不外流

- 引擎输出是**真正的存储转发** FIFO（不能复用流式的 `XGMAC128RxFrameFIFO`）。
  - 写指针和"已提交帧数"分开维护。读侧只在已提交帧数大于 0 时才开始读一帧。
  - tag 校验失败就把写指针回滚到帧起点。
- 认证前的明文只存在于引擎内部寄存器和这个 FIFO 的未提交区域里，两者都不连接调试抓包、计数器快照或任何 CPU 可读路径。
- 事件只在提交时产生。

## 队列契约

### Q1. 隧道队列：原子预留，不堵出口

- 新增一个两条流水线共享的**隧道队列**（8 KiB）。引擎只从它取帧。
- **在最后一级策略做预留。** 动作判定为 `ACT_RECIRC` 时，帧已经完整写进 PacketBuffer，拍数是精确的。预留内容为"拍数 + 1 个描述符"。
  - 两条流水线同一周期都请求时，一起判断：两个都放得下就都准；否则先看流水线 0，再看流水线 1。
  - 预留失败时动作改为 `ACT_DROP`，按原因计数（`tun_q_drop`）。
- **出队搬运不会因引擎慢而卡住。** PacketBuffer 队头的 `ACT_RECIRC` 帧由 `arb_tun` 搬进隧道队列。空间已经预留，搬运只受两条流水线互相仲裁的影响，每次至多等一帧（≤ 99 拍），与现有 `arb_sfp0/arb_sfp1` 的界限相同。引擎慢只会让隧道队列变满，然后在预留时丢弃，不会堵 PacketBuffer。
- 引擎取走一帧后释放这一帧的预留。
- **`arb_tun` 的带宽是两条流水线共享的 10 Gbps。** 两个口同时以线速收到隧道流量时（共 20 Gbps），在隧道队列还有空间、帧还在被搬运的那段时间里，每条流水线搬隧道帧只有约 5 Gbps，PacketBuffer 可能溢出，同一流水线的普通帧也会被丢。队列一满，后续隧道帧在预留处直接丢弃、不再搬运，这个过渡就结束了。隧道流量主要从一个口进来时（WAN 的典型情况）没有这个问题。仿真（`test_router_tunnel.py`，PacketBuffer 512 拍）验证：SFP0 以约 80% 线速送隧道帧和普通帧、SFP1 偶尔送隧道帧时，隧道队列被填满、隧道帧在预留处丢弃，普通帧零丢失，排空后每个获准的隧道帧恰好输出一次。注意：入口严格 100% 满载、没有任何帧间隙时，任何出口竞争都无法追回，这一点与是否有隧道无关。

### Q2. 回注：限定 SFP0 的等待，并承认流水线容量

- **容量是硬约束。** 每条流水线是 78.125 MHz × 128 位，即 10 Gbps。SFP0 跑满 10 Gbps 时，再加任何回注或 inject 都超出流水线 0 的容量，SFP0 RX FIFO 必然丢帧。交替仲裁只能限定单次等待，不能创造带宽：SFP0 轮到时 FIFO 是一进一出，非 SFP0 帧期间积压的数据只能靠帧间隙和低于线速的空隙慢慢消化。
- **回注进入流水线 1。** 隧道流量通常从一个口（WAN，SFP0）进来，回注到另一条流水线就不和它抢带宽。P1 固定回注到流水线 1，前面加一个入口仲裁（SFP1 RX 对回注，逐帧轮转，SFP1 至多等一帧）。流水线 0 的仲裁不变。以后如果隧道流量从 SFP1 进来，再考虑做成可选。
- 回注帧以 `in_port=PORT_RECIRC` 进入流水线 1。流水线 1 不论处于什么模式，回注帧一律按 L3 规则判定。
- 内层帧的目的 MAC 必须是路由器 MAC（与普通 L3 入口相同的 `is_mymac` 检查），否则丢弃。
- **仲裁规则从三方轮转改为"SFP0 与其他输入交替"。** 只要 SFP0 有请求，两帧非 SFP0 帧（inject 或回注）之间必须插入一帧 SFP0。所以 SFP0 每次至多等一帧（≤ 99 拍），与现在只有 inject 时相同，`reserve=128` 的保证不变。
- SFP0 RX FIFO 加深到 512 拍。宽度 145 位时 BSRAM 块数取决于列数，深度 256 和 512 用的块数相同，综合时确认。
- 回注带宽用令牌桶限速（CSR，默认 2 Gbps），限制它在所选流水线上占用的周期。超限时回注等待，输出 FIFO 变满，引擎停顿，隧道队列变满，最后在预留时丢弃。所以隧道链路自己只在预留处丢包，中间不丢帧、不截断。
- **SFP 不丢包的条件**是同一条流水线上的总负载（SFP RX + inject + 回注）不超过 10 Gbps，突发不超过 RX FIFO 能吸收的量。超出时 SFP RX FIFO 按现有规则整帧丢弃并计数，这是容量不足的正常结果。

### Q3. 隧道键：独立的 tun_id，不占 VLAN

- 内层帧可能自带 VLAN，VNI 也有 24 位，所以隧道键不能放在 VLAN 字段上。
- **VXLAN**：一张 16 项 CAM，键为（外层 VRF, VNI），结果为 tun_id（4 位）。在 S3 查表，未命中就按 LOCAL 上送。
- **WG**：会话表每项带 tun_id，标识它属于哪个 wg 接口。
- 引擎把 tun_id 作为 `p0_arb` 回注输入的边带元数据送出（仲裁器已经为每个输入带 meta）。解析器对 `in_port=PORT_RECIRC` 的帧不从 VLAN 取键。
- **VIF 表键的来源：** 端口字段扩到 2 位。端口为 PORT_RECIRC 时，12 位键字段取 tun_id，不取内层 VLAN，所以（PORT_RECIRC, tun_id）唯一确定隧道 VIF/VRF。
- 内层带 VLAN 的 VXLAN 帧：首期丢弃并计数，以后再按需支持。
- **防环**：`recirc_cnt ≥ 1` 的帧不再被分类为隧道。

### Q4. generation 与排空

- 会话表每项带 3 位 generation。S3 命中时把（会话号, generation）写进元数据。
- 引擎读密钥时比较 generation，帧尾提交前再比较一次。不一致就丢弃，计入 `stale`。
- 删除或替换会话时 generation 加一，并清除 valid。在途的旧帧因此不会用到新密钥，也不会在删除后被接受。
- **fence 扩展，必须按顺序采样。** 帧会从前一级流到后一级，同时采样所有计数会漏掉正在两级之间移动的帧。驱动按下面的顺序，每一步先采样计数再等待：
  1. 等两个 PacketBuffer 排空（现有 fence）。
  2. 采样隧道队列已预留帧数，等引擎已处理帧数追上。
  3. 采样输出 FIFO 已提交帧数，等回注已送出帧数追上。
  4. 等回注所进流水线的 PacketBuffer 再排空一次。
  - 完成后，驱动可以确认 VIF、VNI、AllowedIPs 变更之前进入的帧已经全部离开。

### Q5. 元数据与 DMA 头

- **不复用 `flow_hash`。** punt 头第 3 字的流哈希语义不变。
- 解析器提取的 UDP 载荷字段（WG 类型和 receiver index，或 VNI）只在策略流水线的寄存器里传递，不进元数据存储。
- 元数据新增 13 位：`tun_kind`（2）、`tun_id`（4）、`tun_slot`（4）、`tun_gen`（3）。合计 270 位。描述符 FIFO 和 `meta_dl` 按 36 位列取整，综合时确认是否需要多一列。
- DMA 头导出到保留位：`tun_kind` 放 word0[31:30]，`tun_id` 放 word1[15:12]，`tun_gen` 放 word1[31:29]，`tun_slot` 放 word2[15:12]。

## 架构

```
SFP RX ─► 解析 ─► 9 级策略 ─► PacketBuffer ─┬─► SFP0/SFP1 改写 ─► TX
            ▲      （末级：隧道预留）         ├─► punt ─► RouterDMA ─► Linux
            │                                └─► arb_tun ─► 隧道队列（共享，预留）
            │                                                   │
            │                                    引擎：VXLAN 剥头 / WG 解密+校验
            │                                                   │      └─► 事件 FIFO ─► arb_punt
            └── p0_arb（SFP0 交替 + 回注限速）◄── 输出 FIFO（存储转发，提交计数）
```

### 分类（策略 S3）

在现有"路由命中且动作为 LOCAL"的分支内增加隧道判定。目的地址本机、UDP、非分片、`recirc_cnt == 0`，并满足以下任一条件时，标记为隧道候选：

- **VXLAN**：目的端口 4789，VXLAN 使能，（外层 VRF, VNI）命中 VNI CAM。
- **WireGuard 数据包**：目的端口等于 CSR 配置的 WG 端口，消息类型为 4，receiver index 命中 16 项会话 CAM。

候选帧在末级策略做 Q1 预留，成功则动作为 `ACT_RECIRC`，失败则为 `ACT_DROP`。其余本机流量（WG 握手消息 1–3、cookie、CAM 未命中的数据包）照旧作为 LOCAL 上送。

### 隧道引擎（新模块，`eth_xgmac` 域）

- **VXLAN**：去掉外层 Ethernet/IP/UDP/VXLAN 头（IPv4 50 字节、IPv6 70 字节，外层带 VLAN 再加 4），把 128 位数据重新对齐。内层本身就是以太网帧。
- **WireGuard**：
  - 按会话号读出 32 字节接收密钥（1 块 BSRAM，32 位宽，8 拍读出），检查 generation 和过期时间。
  - 用计数器 0 生成 ChaCha20 块 0，得到 Poly1305 一次性密钥；再从计数器 1 开始生成密钥流，与密文异或。nonce 为 32 位 0 拼上 64 位小端计数器（已与 RFC 8439 和内核实现核对）。
  - Poly1305 对密文（补齐到 16 字节）和长度块计算 tag，与报文末尾 16 字节比较。AAD 为空。
  - 明文长度为 0 是 keepalive：只做认证、重放和事件，不输出帧。
  - 内层是 IP 包，按内层 IP 头的总长度截掉补齐字节，再在前面合成一个以太网头：目的为路由器 MAC，类型按 IP 版本。内层版本或长度不合法就丢弃。
  - 帧尾依次检查以下各项，任一失败都回滚整帧，并按原因计数：
    - tag；
    - generation；
    - 计数器上限；
    - **重放窗口**：每会话 64 位位图加最大计数器，只在全部检查通过后才更新；
    - **AllowedIPs**：S2 的全局 LPM。
- **输出**：S5 的存储转发 FIFO（`tun_fifo.py` 的 `StoreForwardFIFO`，已实现并通过仿真）。每项 146 位（数据、keep、error、last），要 5 列 BSRAM，512 深可容纳 5 个最大帧。输出 FIFO 满时引擎停顿，不丢帧。

### 解密核（降速）

- **ChaCha20**：4 个 quarter-round 单元并行。一个完整的 quarter-round 在 78 MHz 下有 4 级串行 32 位加法，放不进一个周期，所以每周期只做半个 quarter-round：每个 64 字节块约 40 拍，约 1 Gbps。
  - 目标是 2 Gbps：放两个核交替处理包，或者把块流水化。先做一个核，测出实际时序和面积再决定。
- **Poly1305**：用 26 位肢（5 肢）表示，每周期一行 5 个乘法，约 5–6 拍处理一个 16 字节块，跟得上 ChaCha20。乘法用 DSP（目前几乎全空），不占 CLS。

### 控制面（Linux）

1. **路由器网卡驱动**：
   - 两个 SFP 口各做成一个 netdev，punt 接收、inject 发送都通过 RouterDMA 的 DDR 环。
   - 表编程（VIF、L3、nexthop、VNI、AllowedIPs、隧道会话）走表命令接口和扩展后的 fence。
   - 先做最小可用版本：轮询或中断收发，加上 ethtool 计数。
2. **WireGuard 卸载补丁**（上游没有卸载接口，需要自带补丁）：
   - keypair 的 `hw_owned` 标志和数据包路径上的丢弃检查（S1）。
   - 握手完成钩子：按 S1 的顺序同步安装硬件会话。
   - keypair 销毁、对端删除、接口关闭时撤下硬件会话。
   - AllowedIPs 变更钩子（S2）。
   - 事件入口（S3）：FIRST、ENDPOINT、KEEPALIVE、ALIVE 分别调用内核原有的处理函数。
   - 卸载接收入口：解密后目的为本机的内层包，跳过解密，直接走 `wg0` 的后半段接收路径。
3. **VXLAN**：内核创建 vxlan 设备，驱动把（VRF, VNI）→ tun_id 写进 VNI CAM，把（PORT_RECIRC, tun_id）写进 VIF 表。

## 资源估计（未综合，只看量级）

| 部件 | CLS | BSRAM | DSP |
|---|---|---|---|
| 解析器、策略、VNI/会话 CAM、预留 | 约 1.5k | 0 | 0 |
| VXLAN 剥头与 128 位重新对齐 | 约 1k | 0 | 0 |
| ChaCha20 核（1 个） | 约 2–3k | 0 | 0 |
| Poly1305 | 约 1k | 0 | 约 20–40 |
| 会话表、重放、过期、事件 FIFO | 约 1k | 1 | 0 |
| AllowedIPs LPM（16 v4 + 8 v6，IPv6 为 128 位） | 约 1.5k | 0 | 0 |
| 隧道队列、输出 FIFO、两个回注仲裁、限速 | 约 1k | 10 | 0 |
| **合计** | **约 10–13k** | **约 11** | **约 30** |

全部做完 CLS 预计到 94–98%，BSRAM 剩约 10 块，时序几乎肯定收不住。**建议：先只做 P1。** P1 单独约 3k CLS、约 9–10 块 BSRAM，CLS 到 84% 左右。P1 收敛并板测通过后，再根据实际面积决定 P2 之前要先压缩多少。

## 分阶段与验收

| 阶段 | 内容 | 验收 |
|---|---|---|
| P1 | 隧道 VIF 框架：VIF 端口位与 tun_id 键、元数据与 DMA 头字段、隧道队列与原子预留、`arb_tun`、两条流水线的入口仲裁（交替）与限速、回注流水线选择、输出 FIFO（存储转发）、顺序 fence、VNI CAM、VXLAN 解包 | 仿真：VXLAN v4/v6、外层带/不带 VLAN、内层带 VLAN 丢弃、背靠背帧、两流水线同周期预留、预留失败丢弃且不堵 SFP 流量、总负载不超过 10 Gbps 时 SFP 不丢、回注后路由、fence；原有 router 测试不回归 |
| P2 | WireGuard 引擎：ChaCha20、Poly1305、会话表（只写密钥）、generation、过期、重放、全局 AllowedIPs、keepalive、事件、合成以太网头 | 仿真：RFC 8439 向量、`wg_ref.py` 参考包（多长度、keepalive、错误 tag、重放、越权与重叠前缀、IPv6 /128、过期、generation 替换中的在途帧、未知 index 走 punt、密钥读回为 0、事件 FIFO 满时 FIRST 不丢） |
| P3 | PnR 与时序收敛、板测 | 主机用 Python 构造 WG 包（测试密钥经 JTAG 写入）和 VXLAN 包，验证转发正确性、丢弃计数、事件和吞吐 |
| P4 | Linux 路由器驱动、WG 卸载补丁、内核配置 | 主机内核 `wg` 与板上 `wg0` 真实握手，经硬件解密转发，iperf 测吞吐；密钥轮换、对端删除、漫游、重放回归 |

每个阶段按现有流程：仿真回归、Codex 审查、PnR、SRAM 板测，不写 Flash。

## P1 实现状态

- `tun_fifo.py`：`StoreForwardFIFO`，既作隧道队列（末拍即提交），也作输出 FIFO。
- `tunnel.py`：`TunnelEngine`，VXLAN 剥头与 2/6/10 字节重新对齐；内层带 VLAN 或短于以太网头的帧丢弃并计数。
- `vni_table.py`：（VRF, VNI）→ tun_id 的 16 项 CAM，表号 6。
- 解析器提取 VNI、VXLAN I 标志、IPv4 分片标志，并要求外层 IP 长度与帧长一致（不允许 IP 报文之后还有字节）。IPv6 的 VNI 在第 5 拍。
- 元数据增加 `tun_id`（4 位，合计 261 位），DMA 头 word1[15:12]。P2 再加会话号和 generation。
- CSR：`TUN_CTRL` 0x38（[0] vxlan_en，[24:16] 回注令牌速率，单位 1/256 拍/周期，256 为不限速，默认 51）、`TUN_FENCE` 0x3C、`TUN_FENCE2` 0x60、隧道队列丢弃 0x64、内层丢弃 0x68。

## 实现时注意（第 32 轮指出的现有 RTL 接线）

- ~~VIF 查找的 `port` 接的是流水线编号~~：P1 已改为 2 位的 `parser.meta.in_port`，`recirc_override` 已接线。
- `router_top.py` 中表命令响应的 `rdata0` 在写操作时回显 `data0`，WG 表必须改为恒 0（S4）。

## 风险与待定

- **面积**：93% 左右的 CLS 下能否收敛时序很不确定。可选的退路：
  - 先只做 P1（VXLAN），WG 放到下一轮面积压缩之后；
  - IPv6 AllowedIPs 退到 64 位，凡有大于 /64 的前缀的接口不卸载（省约 1–1.5k CLS）；
  - 继续压缩现有模块。
- **内核补丁**维护成本：上游没有 WG 卸载接口，补丁需要跟随内核版本更新。S1 的丢弃检查必须覆盖内核所有的数据包接收路径。
- **IPv6 外层**：带扩展头的报文首期按 LOCAL 上送，需要确认解析器在这种情况下给出的 L4 偏移。
