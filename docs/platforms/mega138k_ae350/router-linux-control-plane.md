# 路由器 Linux 控制面设计

状态：C1–C5 已实现（`firmware/linux/riscv_mini_ae350_router.c`、`riscv_mini_ae350_router_lpm.h`），2026-12-22 在 r70 上板验证，实现与本文的差异见第 16 节。路由部分按哈希 LPM 设计（硬件 `c66242f`，见 [查表移入 BSRAM](router-lookup-bsram.md)）。硬件侧另见 [VIF 与 VLAN](router-vif-vlan.md)、[隧道](router-tunnel-plan.md)、[共享流水线](router-shared-pipeline-plan.md)。

## 1. 目标与范围

板上 Linux 用标准工具（`ip link/addr/route/neigh`、`ip tunnel`、VRF）配置网络。驱动把其中硬件能表达的部分装进路由器表，其余流量上送 CPU，由内核软件转发。用户不需要知道硬件表的存在。

原则：
- **内核是唯一的真相。** 硬件表是内核 FIB/邻居/接口状态的缓存。装不进硬件的东西走软件，结果必须与纯软件转发一致；只允许变慢，不允许转错。
- **上送即回落。** 硬件判"未命中/TTL 超时/超 MTU/不认识"的帧原样交给内核，由内核转发、回 ICMP 或丢弃，硬件不生成任何控制报文。
- **形态参照 switchdev 路由驱动**（如 mlxsw 的 RIF/FIB/邻居 offload），全部在内核驱动里完成，不需要用户态守护进程。

不在本版范围：二层桥接 offload、ECMP、NAT/防火墙 offload、组播路由、QinQ、gretap。遇到这些，相关流量全部走软件（见第 11 节）。

## 2. 控制面看到的硬件（约束来源）

| 资源 | 规格 | 对设计的影响 |
|---|---|---|
| VIF 表 | 16 项，键（端口，带不带 VLAN，VID）或（隧道口，tun_id）；同一项兼作出接口 | 每个可 offload 的 L3 netdev 占一项（第 5 节） |
| 本机 MAC | 全局 1 个 | 所有 L3 接口必须共用一个 MAC |
| IPv4 LPM | 2 个哈希长度级（默认 /32、/24），2 路 cuckoo 共 2048 槽，按 85% 装载上限约 1700 项；另有 4 项 TCAM，前缀长度任意 | 驱动做路由展开、cuckoo 插入和 TCAM 兜底（第 8 节） |
| IPv6 LPM | 2 个哈希长度级（默认 /128、/64），1024 槽约 480 项，加 4 项 stash；8 项 TCAM，只比较高 64 位（≤ /64） | /128 主机路由可以硬件转发；/65–/123 只能装成 /64 陷阱 |
| nexthop | 256 项：DMAC、SMAC、出 VIF 表项号、valid | 按（出 VIF，邻居）共享 |
| 隧道 CAM / 封装模板 | 各 8 项；tun_id 共 16 个 | 每个 offload 隧道占一项 CAM 和一个模板 |
| VRF | 4 位 | 最多 16 个 VRF（含默认） |
| 帧长 | 最大 9232 字节（577 拍，不含 FCS） | 接口 `max_mtu` 由此推出（见下文“巨型帧”） |
| 表接口 | 只写，不能读回；单条命令原子（最多 5 个数据字，160 位） | 驱动影子表是唯一记录；LPM 存储在 BSRAM 里，复位不清零，加载时必须逐桶写空（第 8 节） |
| 慢路径 | RouterDMA：一对收发描述符环，每帧前加 16 字节头 | 两个端口共用一个 NAPI |

L3 模式下流水线对帧的判定（与控制面相关的部分）：
- 广播和 ARP：上送（`ARP_ND`）；组播（含 IPv6 ND 的 33:33）：上送。
- 目的 MAC 不是本机 MAC 的单播：**丢弃**。
- VIF 未命中、VIF 的 `l3_en` 为 0、非 IP：上送（`LOCAL_CPU`）。
- 路由未命中：上送（`L3_MISS`）；路由动作 LOCAL：上送，命中隧道 CAM 时改为硬件解封装；路由动作 DROP：丢弃。
- TTL ≤ 1：上送（`TTL_EXPIRED`）；nexthop 或出 VIF 无效：上送（`L3_MISS`）；超过出 VIF 的 MTU：上送（`MTU_EXCEEDED`）。
- 出 VIF 端口为 2（CPU）：上送（`LOCAL_CPU`）。第 8 节的"陷阱"用的就是它。
- 上送的帧不经过改写，VLAN 标签仍在帧里。头部带 in_port、入 VIF 号（未命中为 0）、tun_id、上送原因。
- CPU 注入的帧按头部 `out_port` 直接从 SFP0/SFP1 发出，不经过查表和改写。

### 巨型帧

转发引擎最长处理 577 拍（9232 字节，不含 FCS）的帧：一个 9216 字节的帧，再推入一个 802.1Q 标签。这样 IP MTU 9000 的帧带一个标签（9018 字节）放得下；经 IPv6 GRE 带 key（外层头 62 字节）封装后是 9062 字节，也放得下。路由器 ID 为 `0xae350d02`（v2），以和旧位流的布局区分。

- **帧缓冲（每个口）：**
  - SFP RX 帧 FIFO 1024 拍。帧开始时至少要空 256 拍，所以 256 拍以内的帧不会被截断。更长的帧只在下游停顿、FIFO 填满时才会被截断，截断后标为错帧，在 PacketBuffer 丢弃。
  - PacketBuffer 2048 拍。它在帧开始时为一个最大帧留空间，而它和前面的 RX FIFO 都是存储转发，所以要这么深，线速连续的最大帧才不会隔一个丢一个。超过 577 拍的帧整帧丢弃，计入错帧丢弃。
  - SFP TX 帧 FIFO 1024 拍，存储转发，能放下一个最大帧。
  - 隧道队列 2048 拍（见[隧道](router-tunnel-plan.md)）。
  - RouterDMA 的注入和上送缓冲各 1024 拍。`RouterDMA.mtu` = 16 + 9232 = 9248 字节，即描述符 capacity 的上限。
- **长度字段 14 位：** VIF 的 MTU 在 data1[13:0]，模板号移到 data1[18:16]。16 字节上送头里，`pkt_len` 在字 0 的 [29:16]，`tunnel_type` 移到 [31:30]。
- **驱动：** 每个描述符的缓冲（`SLOT`）是 9248 字节，收发环各 64 项，各约 580 KiB。收到帧后，只对实际读过的字节做 cache 维护，所以小帧不需要处理整个 9 KiB 的缓冲。
- **混合 MTU：** 从 9000 的口进、1500 的口出的报文按“超过出 VIF 的 MTU”上送（`MTU_EXCEEDED`）。带 DF 的 IPv4 和 IPv6 由内核回 ICMP，路径 MTU 发现正常；不带 DF 的 IPv4 由内核软件分片，吞吐很低。
- **fxp0：** 板载 RGMII 管理口仍是 LiteEth，MTU 1530，不支持巨型帧。

板上验证（2026-12-26，gateware `64232e1e8091`，SRAM 加载，主机 netns 两口 MTU 9000，`build/sweep/jumbo/jumbo_interop.py`）：IPv4/IPv6 9000 字节路由、VLAN push/pop/swap、IPIP/GRE/ip6tnl/ip6gre 四种隧道（各自最大隧道 MTU）、VRF 都在硬件转发，没有上送和丢弃；对路由器本身 ping 9000 字节（上送 + 注入）通过；出 VIF 改成 1500 后超长报文上送，主机收到 ICMP frag needed，1500 字节仍然转发；改回 9000 后（清掉主机缓存的 PMTU）恢复。看门狗软件重启照常（2.5 秒，复位原因 3）。

### SFP+ 发送 MAC：4 字节起始与 DIC

XGMAC128 的发送端（78.125 MHz，128 位 XGMII 字）原来每帧都从字的 lane 0 起始，帧尾之后还要留 1–2 个空字，帧间隔平均远大于 12 字节，长帧出口也到不了线速（1518 字节约 98.5%）。现在：

- **起始位置：** /S/ 可以在 lane 0、4、8、12（10GBASE-R 允许 /S/ 在每个 64 位块的 lane 0 或 4）。
- **DIC（802.3 46.3.1.4）：** 下一个 /S/ 在 `4 × floor((T + 12 + D) / 4)`，T 是 /T/ 的位置，D 是累计的差额，新的 D = `(T + 12 + D) mod 4`。这样帧间隔在 9–15 字节之间，长期平均 12 字节，任何帧长都能达到线速。帧间隔按 /T/ 计入。
- **流水线：**
  - 级 0 在最后一拍算出下一帧的起始 lane 和要插几个空字（`tx_dic_schedule`）。
  - 级 3 按起始 lane 和长度生成 33 个 lane 的窗口。FCS、/T/、idle 的位置都是寄存的 one-hot。
  - 级 4 把窗口和上一个字留下的部分合成输出字。
- **单元测试：** `test_xgmac128.py` 里的 `TestXGMAC128TxDIC` 逐字节解码输出：/S/ 4 字节对齐，前导码、FCS 正确，帧间只有 idle，背靠背时 /S/ 位置和 DIC 公式一致，帧间隔 9–15 字节、平均 12。

**提交指针跨时钟域的问题：** 新 MAC 比路由器（85 MHz）快，TX 帧 FIFO（`Mac128AsyncFrameStore`）常常读空，读指针紧跟在提交指针后面。

- **原来的做法：** 提交指针按 Gray 码跨到 MAC 时钟域。但它每次跳一整帧，Gray 码会同时变好几位，同步器可能采到新旧混合的值。混合值恰好等于读指针时，读端在帧内停一拍。
- **后果：** MAC 把这一拍当 16 个 0 字节发出去，主机收到 1530 字节、FCS 错的帧。抓包看到 16 字节的洞插在偏移 1504 或 1488。旧 MAC 比路由器慢，FIFO 总有积压，读指针碰不到提交指针，所以问题一直没暴露。
- **修正：** 提交指针改成保持住的总线，加 toggle 请求/应答握手。写端只在上一次传送已应答后才装入 `com_x` 并翻转请求；读端在同步后的请求到达时才采样 `com_x`，这时它已经稳定了一个同步器延迟。传送进行中提交的帧随下一次一起过去。读指针每次只加 1，仍按 Gray 码跨。RX 帧 FIFO 用的是同一个模块，一并修正。
- **防回归：** `test_async_frame_fifo.py` 的 `test_commit_pointer_crosses_as_held_bus`。

板上对比（2026-12-28，SRAM 加载，主机 netns 两口 MTU 9000，`build/sweep/dic/tput.sh`；路由器丢弃是两口 `hw_rx_buffer_drops` 之和）：

| 测试 | r13（`64232e1e8091`，旧 MAC） | 新 MAC + 握手（`96c94d5b688c`） |
|---|---|---|
| TCP MTU 9000 单流，正/反向 | 9.88 / 9.88 Gbps，路由器丢弃约 300 | 9.90 / 9.90 Gbps，丢弃 0 |
| TCP MSS 1460 单流，正/反向 | 6.93 / 7.50 Gbps，丢弃 3192 / 3559 | 9.40 / 9.40 Gbps，丢弃 0 |
| TCP MSS 1460 4 流 | 8.84 Gbps，丢弃 10232 | 9.42 Gbps，丢弃 0 |
| pktgen 1518 字节线速，400 万帧 | 路由器丢弃 35773（转发 99.1%），主机收到 98.55% | 丢弃 0，SFP1 MAC 发出 100.0000% |
| pktgen 64 字节线速，2000 万帧 | 转发 74.8%，其余是路由器丢弃 | 转发 74.2%（SFP1 MAC 发出数），其余是路由器丢弃 |
| 主机 CRC 错误 | 0 | 0（各项 TCP、两方向 UDP 1472/8972 字节 1–10 Gbps 扫描、抓包 264.9 万帧全是 1514 字节） |

- **64 字节帧的上限：** 卡在转发引擎，不在 MAC。引擎每个 64 字节帧约需 8 个 85 MHz 周期，约 10.7 Mpps。
- **中间版本 r1（`cfd9953b3b70`）：** 只换了 MAC、没有握手。TCP 已经没有路由器丢弃，但 xe1 → 主机方向每次测试有 200–300 个 CRC 错误，这就是上面的提交指针问题。
- **UDP 过载时的丢包：** 1472 字节 4 流时接收端约 5% 丢包。主机接收口的 `rx_pkts_nic` 加 `rx_missed_errors` 等于发送数，帧都到了主机网卡，是主机接收不过来，不是路由器丢的。

## 3. 驱动结构

一个平台驱动 `riscv_mini_ae350_router.c`（`firmware/linux/` 下，与现有 `riscv_mini_ae350_eth.c` 同一套安装方式）。内部模块：

| 模块 | 职责 |
|---|---|
| `hw` | CSR 访问；表命令（加锁，轮询 busy/done）；fence |
| `nic` | 两个 netdev `xe0`、`xe1`；RouterDMA 环；NAPI；链路状态 |
| `vif` | netdev → VIF 的映射和生命周期（第 5 节） |
| `fib` | IPv4/IPv6 FIB notifier；LPM 模型（展开、cuckoo、stash/TCAM 兜底）；陷阱；abort（第 8 节） |
| `nh` | nexthop 表；邻居事件；邻居保活（第 9 节） |
| `tun` | 隧道 netdev 识别；CAM、模板、tun_id 分配（第 6 节） |
| `dbg` | debugfs 影子表转储；`ethtool -S` 计数器 |

并发：
- 所有表更新放进一个有序 workqueue 串行执行，持有驱动 mutex。
- 内核通知分两类：
  - netdev、inetaddr、FIB 通知在进程上下文里来（持 RTNL），直接拷贝参数入队；
  - 邻居事件（netevent）在软中断里来，只拷贝参数入队。
- 表命令一条只要几微秒，用 `readl_poll_timeout` 等 done 即可。

## 4. 网卡部分

### 端口 netdev

- `xe0`、`xe1` 是普通以太网 netdev（板载 RGMII 管理口为 `fxp0`），VLAN 子接口即 `xe1.30`。两者使用同一个 MAC，即硬件的 MY_MAC。MAC 来自设备树，没有就随机生成。
- 改任何一个端口的 MAC，都会同时改另一个端口和 MY_MAC。原因：硬件只认一个本机 MAC。
- 不声明 VLAN 硬件卸载（`NETIF_F_HW_VLAN_CTAG_RX/TX` 都关）。VLAN 的收发由内核 8021q 在软件里处理，上送帧本来就带着标签。
- `max_mtu` = 9232 − 14 − 4 = 9214。9232 不含 FCS。

### 端口模式

| 情况 | 模式 |
|---|---|
| netdev down | `DROP_ALL` |
| up，正常 | `L3_ROUTE` |
| up，但不能安全地用 L3 模式（见下） | `PUNT_ALL` |

- 端口没有任何 VIF 时，`L3_ROUTE` 的行为就是一块普通网卡：只收发给本机 MAC 的单播、广播和组播，全部上送。所以 `L3_ROUTE` 是默认模式，不存在"先软件后硬件"的切换。
- 要退回 `PUNT_ALL` 的情况：端口或其 VLAN 子接口被加入 bridge/bond/team，或其上有 macvlan，或某个上层接口的 MAC 与 MY_MAC 不同。这些情况下，`L3_ROUTE` 会把发往其他 MAC 的单播丢掉，结果会出错。代价是这个端口全部走软件。
- 混杂模式（tcpdump）不改变端口模式。tcpdump 只能看到上送的流量，文档和 `ethtool -S` 里注明。

### 收（上送）

NAPI 从收环取帧，按 16 字节头分发：

| in_port | 送到 | 处理 |
|---|---|---|
| 0、1 | `xe0`、`xe1` | 帧原样交给协议栈。带标签的帧由 8021q 交给对应的 VLAN 子接口 |
| 3（回注） | tun_id 对应的隧道 netdev | 去掉解封装合成的 14 字节以太网头，按其 EtherType 设 `skb->protocol`，作为隧道口收到的 L3 报文交给协议栈 |
| 3，tun_id 是底层 tun_id | 丢弃并计数 | 这是硬件封装后外层包在底层查表失败。驱动应保证不发生，见第 6 节 |

- 头部里的 VIF 号和上送原因只用于计数和调试，分发不依赖它们。
- 上送原因计数按原因分类，在 `ethtool -S` 中输出。

### 发（注入）

- `ndo_start_xmit` 在帧前加 16 字节头：`out_port` = 端口号，`DIRECT_TX`。帧不足 60 字节时先补齐。
- 两个 netdev 共用一个发送环。环满时两个队列都停，回收时一起唤醒。
- 本机产生的流量和软件转发的流量都走这条路，帧由内核完整构造好，包括 VLAN 标签和隧道外层头。

## 5. VIF 在 Linux 中怎么处理

### 5.1 对应关系

VIF 不是一个独立的 Linux 对象，而是"一个 L3 netdev 的硬件映像"，相当于 mlxsw 的 RIF。驱动看到符合条件的 netdev，就为它分配一个 VIF 表项：

| Linux 对象 | VIF 键 | 出口属性 |
|---|---|---|
| 端口 netdev `xe0`/`xe1` | （端口，不带 VLAN） | 端口，不带标签 |
| 8021q 子接口 `xe1.30`（协议 802.1Q） | （端口，带 VLAN，VID 30） | 端口，带 VID 30 |
| 可 offload 的 ipip/gre/ip6tnl/ip6gre netdev | （隧道口，该隧道的 tun_id） | 隧道口，模板号（第 6 节） |
| 每个承载隧道外层的底层 VRF | （隧道口，底层 tun_id） | 只用于入口，不被 nexthop 引用 |
| （驱动保留）CPU 陷阱 | 端口 2，键永不命中 | 端口 2：任何指向它的路由都上送 |

VRF master 自己不是 VIF，它决定其下 VIF 的 `vrf` 字段（第 7 节）。

不建 VIF 的 netdev（流量在软件里处理）：
- 802.1ad 子接口、VLAN 套 VLAN；
- bridge、bond、macvlan，及加入它们的端口；
- 不满足第 6 节条件的隧道；
- 其他驱动的 netdev。

### 5.2 字段来源

| VIF 字段 | 来源 |
|---|---|
| 表项号 | 驱动分配（0..15，15 固定给 CPU 陷阱） |
| `vif_id` | 表项号 + 1（0 保留，上送头中表示 VIF 未命中） |
| 端口、带 VLAN、VID | 端口 netdev，或 VLAN 子接口的下层端口和 VID |
| `vrf` | netdev 的 l3mdev master 对应的硬件 VRF 号，没有则为 0 |
| `l3_en` | netdev 为 up，且该接口的 IPv4 和 IPv6 转发都已开启（`net.ipv4.conf.<dev>.forwarding` 和 `net.ipv6.conf.<dev>.forwarding`，且 IPv6 没有被 `disable_ipv6` 关掉） |
| MTU | netdev 的 MTU（IP 层），字段 14 位，最大 16383 |
| 模板号 | 隧道 VIF 的模板 |

`l3_en` 为 0 时，这个接口收到的报文全部上送。这样转发开关仍然由内核决定。硬件只有这一位，两个地址族共用：只开了一个族的转发时，两个族都走软件，否则另一个族会被硬件转发。`/init` 和 commit 都会同时打开两个族的转发，只有在 shell 里手动改 sysctl 才会出现这种情况。

### 5.3 生命周期

- **创建：** netdev 为 up、类型符合 5.1、未被加入非 VRF 的 master 时创建。触发事件：`NETDEV_UP`、`NETDEV_CHANGEUPPER`、`NETDEV_REGISTER`（VLAN 子接口）。
  - 不要求接口有地址。没有地址的接口在硬件里不会有路由或邻居指向它，入口未命中路由时照样上送，行为正确。
- **修改：**
  - MTU、VRF、`l3_en` 变化时，原地重写该表项。一条表命令原子地写入 data0/data1。
  - VRF 变化时内核会刷掉该接口的路由和邻居，随后的 FIB/邻居事件会照常删除和重装硬件路由。
- **删除：** `NETDEV_DOWN`、`NETDEV_UNREGISTER`、加入 bridge/bond 时删除，按第 10 节的顺序：
  1. 把所有引用它的 nexthop 改为无效；指向这些 nexthop 的路由命中后会上送 `L3_MISS`，由软件转发。
  2. fence。
  3. 把 VIF 表项写为无效，再 fence，然后释放表项号。
- **用尽：** 16 项用完时，新接口不建 VIF，在 `dmesg` 和 debugfs 中报告。这个接口的流量全部走软件；指向它的路由在硬件中走陷阱。
- **MAC：** 上层接口的 MAC 被改成与 MY_MAC 不同时（`NETDEV_CHANGEADDR`），所在端口退回 `PUNT_ALL`。原因见第 4 节。

### 5.4 预算

16 项的典型用法：

| 用途 | 项数 |
|---|---|
| CPU 陷阱 | 1 |
| 两个端口的不带标签接口 | 2 |
| VLAN 子接口 | 若干 |
| 隧道 | 每个隧道 1 |
| 底层 VRF | 有隧道时，每个底层 VRF 1（通常就 1） |

例如 2 端口 + 6 个 VLAN + 4 个隧道 + 1 个底层 VRF + 陷阱 = 14 项。

## 6. 隧道

### 可 offload 的条件

驱动在 `NETDEV_REGISTER`/`NETDEV_CHANGE` 时，用 `rtnl_link_ops->kind` 识别 `ipip`、`gre`、`ip6tnl`、`ip6gre`，读取隧道参数。满足全部条件才 offload：

| 条件 | 原因 |
|---|---|
| `local`、`remote` 都是固定地址（不是 any/NBMA） | 模板是固定头 |
| TTL 固定（不是 inherit），TOS 固定 | 模板字段固定 |
| GRE 不带 csum/seq；`ikey == okey` 或都没有 | 硬件只支持可选 key |
| ip6tnl/ip6gre 设了 `encaplimit none` | 硬件模板和解析都不支持目的选项扩展头 |
| 底层 VRF（`link` 或所在 VRF）有对应的硬件 VRF | 外层包在底层 VRF 里再查一次路由 |
| 没有其他已 up 的同类隧道（同为 ipip/sit、gre、ip6tnl 或 ip6gre）可能收到它的包：远端相同（IPv6 比较折叠值）且 key 相同，或者远端为 any、collect_md、回退设备（`gre0` 等，up 时） | 隧道 CAM 不匹配本端地址，IPv6 远端只匹配折叠值；否则 CAM 项会把另一条隧道的包解封装到这条隧道里。冲突的隧道全部走软件，冲突消失后（另一条删除或 down）自动重新上硬件。底层 VRF 不参与比较（内核查隧道时也会跨 link 回退），所以这条规则偏保守 |
| CAM、模板、tun_id 都还有余量 | — |

不满足的隧道 netdev 不建 VIF，照常在软件里工作：外层包上送，内核解封装；发往它的流量走陷阱，内核封装。

### 硬件状态

| 硬件对象 | 内容 |
|---|---|
| tun_id | 为隧道分配一个，与底层 tun_id 共用 16 个值 |
| 隧道 CAM 项 | 底层 VRF、类型、是否 IPv6、远端（IPv6 写折叠值）、key → tun_id |
| 模板 | 外层以太网头（DMAC = MY_MAC）+ 外层 IP（TTL = 配置值 + 1）+ GRE 头；底层 tun_id |
| 隧道 VIF | （隧道口，tun_id），vrf = 隧道 netdev 的 VRF，MTU = 隧道 MTU，模板号 |
| 底层 VIF | （隧道口，底层 tun_id），vrf = 底层 VRF，`l3_en` = 1 |
| 隧道 nexthop | 出 VIF = 隧道 VIF，MAC 不用 |
| 本端地址的 LOCAL 路由 | 解封装要求外层目的地址命中路由动作 LOCAL（第 8 节） |

### 封装的前提

封装后的外层包回注，在底层 VRF 里再查路由。查表失败时会以 in_port 3 上送，而内核无法正确处理这种帧，因为它的源地址是本机地址，会被当成 martian 丢掉。所以只有同时满足下面三条，驱动才让路由指向隧道 nexthop，否则这些路由指向陷阱、由内核封装：
1. 远端在底层 VRF 中的最长匹配路由已装进硬件，且它的 nexthop 有效；
2. 隧道 MTU + 外层头长 ≤ 那个底层出 VIF 的 MTU；
3. 隧道 MTU ≤ 引擎上限 9232 − Lh。

底层路由或邻居变化时重新判断这三条。

### 解封装的语义差异

- 硬件解封装不处理外层 ECN 到内层的传播。
- 硬件解封装不更新隧道 netdev 的收包计数，这部分计数从硬件计数器补。

## 7. VRF

- 内核 VRF 设备（l3mdev）的路由表号映射到硬件 VRF 1..15；main/local 表是 VRF 0。
- 第一个接口加入某个 VRF 时分配硬件 VRF 号，最后一个接口离开时回收。
- FIB 事件里路由所在的表号决定它装进哪个 VRF；没有映射的表不装。
- 有非默认的策略路由规则（`ip rule`；VRF 自动加的 l3mdev 规则不算）时进入 abort，因为硬件只能按 VRF 查表。
- debugfs `reload` 和 RouterDMA 故障后的自动恢复都会先检查内核里是否还有这类规则、default 表里是否还有路由；还有的话该地址族保持 abort，不会悄悄回到硬件转发。

## 8. 路由（FIB offload）

### LPM 模型

硬件结构、展开规则和合并规则见 [查表移入 BSRAM](router-lookup-bsram.md) 第 3–5、7 节，这里只写驱动要做的事。

**参考实现。** `gateware/machines/mega138k_ae350/peripherals/router/lpm_model.py` 是硬件与驱动的共同约定：
- H3 种子矩阵、槽格式、子表地址、TCAM 和配置字编码；
- `FamilyModel`：从一个路由集合全量构建出桶、stash、TCAM，满足展开不变式；
  - IPv6 /65–/123 换成 /64 陷阱（见下文"IPv6 的装法"）要由驱动在交给模型之前做；模型遇到长于 TCAM 键宽、又展开不了的前缀，会报 `TableFull`。
- `RouteShadow`：全量重建后按差异给出表命令。它**不保证**无中断更新的写入顺序，只适合"先装表、后送流量"的测试和板测脚本。

C 驱动使用同一份常量，并用这个模型做交叉测试：随机路由集合下，驱动生成的硬件映像必须与 `FamilyModel` 的查找结果逐地址一致。

**表命令。** 表号 `TABLE_L3_V4` / `TABLE_L3_V6`，`addr[15:12]` 选子表：

| 子表 | 地址 | 数据 |
|---|---|---|
| `SUB_BUCKET` 0 | `addr[9]` = 路，`addr[8:0]` = 桶号 | 整桶内容（IPv4 两槽 94 位，IPv6 一槽 143 位） |
| `SUB_TCAM` 1 | 项号 | `data2` = valid、动作、vrf、nexthop、前缀长度；前缀和掩码按高位对齐（IPv4：`data0`/`data3`；IPv6：`data0`–`data1` / `data3`–`data4`） |
| `SUB_STASH` 2 | 项号（仅 IPv6） | 槽内容 |
| `SUB_CONFIG` 3 | — | `data0` = `fam_en`、级 A 长度、级 B 长度 |
| `SUB_MASK` 4 | `addr[0]` = 级 | 该级的前缀掩码。由驱动写入，与长度一起改 |

槽内容（低位在前）：前缀、vrf、级号、nexthop、内部动作。内部动作 0 表示空槽，1–3 对应 FWD / LOCAL / DROP。

**增量更新（无中断）。** 一条命令只改一个桶、一个 stash 项或一个 TCAM 项。驱动保证每一步之后的查找结果都等于旧表或新表：
- **加路由：** 先在影子副本上算出它影响的全部哈希条目（展开出的条目，以及因覆盖关系要改值的条目），整批试插（含 cuckoo 搬移）。全部成功才下发；任何一条失败，整条路由改装 TCAM，不对硬件做部分写入。
- **cuckoo 搬移：** 先写新位置，再清旧位置。搬移中间同一个键可能同时在两处，硬件允许重复命中。
- **删路由：** 若它下面露出一条更短路由的展开条目，**原地覆盖**，不能先删后加。删除 TCAM 路由时，先写好它下面重新生效的哈希条目，再删 TCAM 项。
- **TCAM 内部：** 按前缀长度降序，序号小的优先。插入时从最后一项开始依次把第 i 项写到 i+1，再写新项；删除时从被删项开始依次把 i+1 写到 i，最后一项写成无效。中间状态只是"多一个重复项"。
- **插入失败的处理顺序：** 邻居主机路由直接不装（它被直连陷阱覆盖，结果仍正确）→ IPv6 放 stash → 放 TCAM → 该族 abort。

**长度级。** 默认 IPv4 /32、/24，IPv6 /128、/64。以 /56 为主的 IPv6 部署可以在加载时（模块参数）或经 debugfs 把 IPv6 级 B 改成 /56。修改步骤：
1. 写 `fam_en = 0`，然后 fence。此后该族查找一律未命中，按 `L3_MISS` 上送，由软件转发；
2. 写两级的掩码和长度，按新长度重建并重写整张表；
3. 写 `fam_en = 1`。

**初始化。** BSRAM 内容不随复位清零。驱动加载时和 PLL 重新锁定后：
1. 端口保持非 L3 模式（`port_mode` 的复位值是 `MODE_BRIDGE_CROSS`），各族 `fam_en = 0`；
2. 写空全部桶（每族 2 路 × 512 桶）、stash 和 TCAM，写掩码和长度；
3. 装入路由，写 `fam_en = 1`；
4. 最后才把端口切到 L3 模式。

总共约 2100 条命令，在毫秒量级。

**容量计数。** 上限按展开后的条目数计，不按路由条数计：IPv4 哈希约 1700 项（85%），IPv6 约 480 项。一条 /22 在 /24 级展开成 4 项，展开上限是 16 项。

### 内核路由到硬件项

| 内核路由 | 硬件项 |
|---|---|
| 单播，有网关，单路径，出口有 VIF | FWD → nexthop（出 VIF，网关邻居） |
| 单播，有网关，出口没有 VIF / 多路径 | FWD → 陷阱 nexthop |
| 直连网段（scope link，无网关） | FWD → 陷阱 nexthop；IPv4 另装邻居主机路由（第 9 节） |
| 本机地址（local 表） | IPv4：/32 LOCAL；IPv6：见下 |
| blackhole | DROP |
| unreachable、prohibit、throw | FWD → 陷阱（由内核回 ICMP） |
| broadcast、multicast、anycast | 不装 |
| 指向 offload 隧道的路由 | FWD → 隧道 nexthop（满足第 6 节前提时），否则陷阱 |

- **陷阱 nexthop：** nexthop 0 固定指向 CPU 陷阱 VIF（端口 2，MTU 16383）。
  - 不用路由动作 LOCAL 做陷阱，原因是 LOCAL 会触发隧道 CAM 匹配：发往直连网段里其他主机的 GRE/IPIP 包，会被硬件当成终结于本机而错误解封装。
  - 陷阱经过 TTL 检查，TTL ≤ 1 的包上送原因是 `TTL_EXPIRED` 而不是 `LOCAL_CPU`，但都交给内核处理，结果一样。

### IPv6 的装法

| 前缀长度 L（默认级 /128、/64） | 装法 |
|---|---|
| /128 | /128 级 |
| /124–/127 | 展开成 ≤ 16 条 /128 |
| /65–/123 | 展开超过上限，TCAM 只有 64 位也放不下：在 /64 级装一条**陷阱**。同前缀的真实 /64 路由也一起变成陷阱，这个 /64 里的流量走软件 |
| /64 | /64 级 |
| /60–/63 | 展开成 ≤ 16 条 /64 |
| /0–/59 | TCAM（8 项），包括默认路由 |

- 点对点 /127 直连网段展开成 2 条 /128 陷阱。对端邻居的 /128 主机路由比 /127 更长，按展开不变式，对端那个槽装的是主机路由，所以发往对端的流量可以硬件转发。
- 本机 IPv6 地址装 /128 LOCAL。
- 直连 /64 里已解析的邻居可以装 /128 主机路由（第 9 节），**发往直连 IPv6 主机的流量可以硬件转发**。
- offload 隧道的 IPv6 本端地址也装 /128 LOCAL，只有发往这个地址的 IPIP/GRE 会被解封装。因此不再要求隧道本端地址独占一个 /64。

### 正确性和 abort

- 部分装载会转错。例如 /25 装不下，而覆盖它的 /24 在硬件里，/25 的流量就会被硬件按 /24 转发。
- 所以任何一条路由装不进（哈希、stash、TCAM 都满，VRF 不可映射，规则不支持）时，该地址族进入 **abort**。邻居主机路由除外，它装不进时直接不装：
  - 重建该族的表，只保留本机地址的 LOCAL 项，加一条 0/0 → 陷阱（放 TCAM）；
  - 该地址族的转发全部回到软件，`dmesg` 报告原因；
  - 退出 abort 需要用户写 debugfs 触发一次重新全量装载，不自动来回切换。
- 用 `fib_alias_hw_flags_set` / `fib6_info_hw_flags_set` 给路由标 `offload` / `trap`，用户在 `ip route` 里能直接看到每条路由是硬件转发还是上送。

## 9. 邻居与 nexthop

### nexthop

- 键是（出 VIF，邻居）：同一出口的同一网关被所有路由共享，引用计数，计数归零时释放。
- 内容：DMAC = 邻居 MAC，SMAC = MY_MAC，出 VIF 表项号；`valid` 取决于邻居状态。
  - 邻居处于 `NUD_VALID` 时 valid = 1；否则 valid = 0，命中后上送 `L3_MISS`。内核软件转发时会自己发 ARP/ND，解析成功后产生 `NEIGH_UPDATE`，驱动把 nexthop 置为有效。
  - 邻居 MAC 变化时原地重写 nexthop。一条命令同时写入 DMAC 和 valid，不会出现新旧混合。
- 预算 256 项。nexthop 0 固定是陷阱；用尽时新路由指向陷阱。邻居主机路由每个邻居占一个 nexthop，所以 nexthop 号优先分给网关；主机路由只用剩下的号码。

### 直连邻居的主机路由

- 对直连网段里已解析的邻居 N，装一条主机路由 → nexthop(出 VIF, N)：IPv4 装进 /32 级，IPv6 装进 /128 级。
- 只有在内核里覆盖 N 的最长路由正是这个直连路由时，才装这条主机路由。否则，比如有一条 /25 经其他网关覆盖了 N，主机路由就会改变转发结果。
- 路由变化时重新检查已装的主机路由。
- 主机路由排在真实路由之后才分配。哈希装载到上限、cuckoo 插入失败或 nexthop 不够时，宁可不装：这些流量走直连陷阱，不进 stash 和 TCAM，也不会触发 abort。

### 保活

- 硬件转发的流量不会刷新内核邻居，邻居会变成 STALE，最终被回收，nexthop 随之失效，流量退回软件。
- 对策：每个 `DELAY_PROBE_TIME`，驱动对所有被有效 nexthop 引用的邻居调用 `neigh_event_send`，让内核按正常状态机去确认它们。
- 邻居变成 `NUD_FAILED` 时 nexthop 失效，流量上送，内核回 ICMP 主机不可达。

## 10. 更新顺序与 fence

- **原则：先装后拆。** 新对象写好之后再改指向它的引用；旧对象确认没有在途帧引用之后才释放或复用。
- 需要 fence 的场景：释放或复用 VIF 表项号、nexthop 号、模板号、tun_id，以及改写正被引用的模板。
- **fence 步骤：** 按 [隧道](router-tunnel-plan.md) Q5 的顺序做：
  1. 等两个 PacketBuffer 的 FENCE0/1 排空；
  2. 等 TUN_FENCE；
  3. 等 TUN_FENCE2；
  4. 再等流水线 1 排空一次。

  一个包最多回注两次，所以必要时把 2–4 再做一轮。fence 在 workqueue 里等，不持有 RTNL。
- 表命令本身保证：DONE 返回之后进入的帧一定看到新表项。

## 11. 软件慢路径的语义

上送的帧交给内核，各种情况的结果都与纯软件转发相同：

| 上送原因 | 内核行为 |
|---|---|
| `L3_MISS`（无路由、nexthop 无效、陷阱） | 正常查 FIB 转发；需要时发 ARP/ND；无路由时回 ICMP 不可达 |
| `TTL_EXPIRED` | 转发时 TTL 减到 0，回 ICMP 超时 |
| `MTU_EXCEEDED` | 带 DF 的回 ICMP 需要分片 / IPv6 包过大；不带 DF 的由软件分片 |
| `LOCAL_CPU` | 本机接收，或软件转发（VIF 未命中、`l3_en` = 0、陷阱） |
| `ARP_ND`、组播 | 协议栈正常处理 |

注意事项：
- 慢路径吞吐受 CPU 限制，比硬件低几个数量级。硬件里没有上送限速，上送过多时 DMA 收环满会丢帧，计入 RouterDMA `rx_drops`。
- 设计目标是让常见流量命中硬件，陷阱只承接少量流量。

## 12. 与 netfilter/NAT 的关系

- 硬件转发的包不经过 netfilter 的 FORWARD 链和 conntrack。
- 驱动对每个端口提供 offload 开关（ethtool 私有标志 `l3-offload`，默认开）。
  - 关闭后，该端口上所有 VIF 的 `l3_en` 写 0，这个端口的流量全部走软件，防火墙和 NAT 规则照常生效。
  - 启用 offload 时需要接受"经硬件转发的路径不受过滤"。
- 以后做 NAT 时，可以接 nf_flowtable 的硬件卸载接口（`TC_SETUP_FT`），按连接装流表。元数据里已经预留了 `PUNT_FLOW_MISS`。这需要新的硬件流表，不在本版范围。

## 13. 可观测性

| 手段 | 内容 |
|---|---|
| `ip route` / `ip -6 route` | 每条路由的 `offload`/`trap` 标志 |
| `ethtool -S xe0` / `xe1` | 端口计数（收帧、缓冲丢弃、错误丢弃、策略丢弃）、按原因分类的上送计数、隧道队列/引擎丢弃、RouterDMA 计数 |
| debugfs `ae350-router/` | `state`：VIF、LPM、nexthop、隧道、路由记录的影子表；LPM 各级装载率、stash/TCAM 占用、cuckoo 搬移和插入失败计数；长度级；abort 状态与原因；硬件端口模式、隧道丢弃计数、fence 计数、按原因分类的上送计数。`control`：写 `reload` 触发重新全量装载 |
| `ethtool -m xe0` / `xe1`；CLI `show interfaces diagnostics optics` | 光模块的 A0h/A2h（SFF-8472）内容：厂商、型号、序列号、类型，以及温度、供电电压、偏置电流、收发光功率、告警标志和门限。经 Dock TWI mux 的支路 0/1 读取（DT `riscv-mini,sfp-i2c`，驱动见[管理总线](management.md#linux-驱动)）。每次访问时才查找 I2C adapter，路由器驱动的 probe 不等 I2C；空笼子返回 `ENXIO` |
| `dmesg` | 资源用尽、abort、不可 offload 的隧道和接口 |

硬件没有按 VIF 或按路由的计数器，硬件转发的包不计入 VLAN 子接口和隧道 netdev 的统计。

## 14. 已知限制与后续硬件改进

| 限制 | 可能的硬件改进 |
|---|---|
| IPv6 /65–/123 前缀只能装成 /64 陷阱 | 128 位 TCAM 或第三个长度级 |
| LPM 容量：IPv4 约 1700、IPv6 约 480 项（展开后） | 加桶。PnR 把 32/36 位宽的 BSRAM 记 2 个 site，18 位宽的记 1 个，成本主要看宽度：桶数从 512 加到 1024、改用 18 位宽原语时，site 数估计不变。需要实测确认（r68 还剩 86 个 site） |
| 主机路由数受 nexthop 256 项限制 | 主机表直接存 DMAC，或扩 nexthop |
| 全局只有一个本机 MAC | 每个 VIF 一个 MAC 索引 |
| 没有上送限速 | 按上送原因的令牌桶 |
| 没有 ECMP | nexthop 组 + 流哈希（元数据已带 `flow_hash`） |
| 硬件转发不计入接口统计 | 按 VIF 的收发计数器 |
| 硬件转发绕过防火墙和 NAT | 流表（第 12 节） |

## 15. 分阶段实施与验证

| 阶段 | 内容 | 板上验证 |
|---|---|---|
| C1 网卡 | 端口 netdev、RouterDMA 收发、NAPI、链路、MY_MAC、端口模式；加载时清空全部表，不装任何 VIF | 板子经 SFP 与主机互 ping、ssh；软件转发 |
| C2 VIF + 路由 | 端口 VIF、陷阱、LPM 初始化清表、IPv4/IPv6 FIB offload（展开、cuckoo、TCAM 兜底）、nexthop、邻居（含 /128 主机路由）、保活、abort、offload 标志 | 驱动 LPM 代码先与 `lpm_model.py` 交叉测试（随机路由增删，逐地址比较）；板上沿用现有主机拓扑，路由由 `ip route` 配置；对比硬件转发与上送计数；增删路由期间持续 ping 不丢包；表满触发 abort |
| C3 VLAN + VRF | 8021q 子接口 VIF、VRF 映射、端口模式回退 | 现有 VLAN push/pop/swap 用例改由 Linux 配置 |
| C4 隧道 | 隧道识别、CAM、模板、封装前提判断、解封装上送分发 | 现有 IPIP/GRE/ip6tnl/ip6gre 互通用例改由 Linux 配置 |
| C5 观测 | ethtool、debugfs | — |

- 每个阶段的板测都用现有主机侧 netns 拓扑，把表编程从 JTAG 写寄存器改为在板上 Linux 里执行 `ip` 命令。
- 现有 `tun_interop_vif.py` 的 18 个用例在 C4 完成时应全部通过，且转发全部在硬件中完成：上送计数不增长，邻居解析和首包除外。

## 16. 实现状态（2026-12-22）

### 实现与设计的差异

| 设计 | 实现 | 影响 |
|---|---|---|
| abort 时重建该族的表，只保留 LOCAL 项和 0/0 陷阱 | 清空该族的表并写 `fam_en = 0`，所有查找未命中，按 `L3_MISS` 上送 | 转发结果相同。该族的隧道解封装也回到软件 |
| 封装前提不满足时，路由改指陷阱 | 路由仍指向隧道 nexthop，只把它的 `valid` 写 0；硬件对无效 nexthop 按 `L3_MISS` 上送 | 结果相同，前提变化时不必重写路由 |
| `l3_en` 跟随转发开关 | 转发 sysctl 没有通知事件，由保活定时器每 5 秒检查一次 | 改 sysctl 后最多 5 秒生效 |
| 长度级可以经 debugfs 修改 | 只能在加载时用模块参数 `v6_len_b` 设置 | — |
| 直连邻居都可以装主机路由 | IPv6 链路本地邻居（fe80::/10）不装 | 同一个链路本地地址可以出现在多条链路上，主机路由的键里没有接口；链路本地目的地址本来就不转发 |

模块参数：`recirc_rate`（回注令牌速率，默认 51/256 拍每周期）、`v6_len_b`（IPv6 级 B 长度，默认 64）。

### 板上验证

r70 位流从 SRAM 运行，内核内嵌 BusyBox initramfs。`ip6tnl`、`ip6gre` 隧道用一个小的 netlink 工具建立，因为 BusyBox `ip` 不支持这两种类型。主机侧拓扑与 `tun_interop_vif.py` 相同，每个 netns 占用一个 SFP 口。

- **LPM 交叉测试：** `tests/mega138k_ae350/test_router_lpm_driver.py` 把驱动的 LPM 代码编译成用户态程序，用 `lpm_model.py` 的哈希按命令流模拟硬件。随机增删重叠路由、填满再删空，检查三件事：每次写入后，抽样地址的查找结果等于旧表或新表；每步操作后逐地址正确；失败的操作不写硬件。
- **C2：**
  - IPv4/IPv6 的直连主机路由、网关路由都由硬件转发，转发期间端口收包计数不增长。测试过的前缀长度：/20 展开、/25 和 /16 和 /12 进 TCAM、IPv6 /48 和 /40 进 TCAM、直连 /16 下的主机路由。
  - 在持续 ping（每 2 ms 一个，IPv4、IPv6 各 20000 个）期间增删约 1250 条路由，其中包括覆盖被 ping 前缀的更长路由，没有丢包。
  - 删除路由后回 ICMP 网络不可达；TTL 超时、超过 MTU（需要分片）由内核回 ICMP。
  - 邻居 MAC 改变后，nexthop 原地更新。
  - abort：
    - 在 default 表加路由会触发 abort，之后流量走软件；写 `reload` 后回到硬件。
    - 连续添加 /24 路由，约 1530 条（哈希 75%，cuckoo 搬移 483 次）时，有两条装不进哈希，TCAM 也满，触发 abort。切换瞬间 40000 个 ping 丢了 2 个。删除这些路由后 `reload` 没有丢包。
    - 实测容量低于第 8 节估计的约 1700 条。
- **C3：**
  - VLAN 的 push、pop、swap 由硬件转发。
  - 两个 VRF 的地址空间完全重叠时，VRF 之间互相隔离，VRF 内由硬件转发。
  - 删除 VLAN 子接口、VRF 后，影子表一致，`dmesg` 没有警告。
- **C4：**
  - ipip、gre（带 key）、ip6tnl、ip6gre 四种隧道都 offload 成功。
  - IPv4 内层经四种隧道、IPv6 内层经两种 IPv6 隧道，封装和解封装都在硬件中完成，共 1800 个 ping，没有上送。
  - 发往本机隧道地址的流量由硬件解封装，再交给隧道 netdev。
  - `tun_interop_vif.py` 的 18 个用例改成在 Linux 上配置后全部通过。期间 `l3_miss`、`ttl_expired`、`mtu_exceeded` 上送计数不变，没有隧道队列丢弃或引擎丢弃；只有 ARP/ND 保活造成的少量上送。
- **C5：** debugfs、`ethtool -i/-S`、`ethtool xe0`（10000baseSR、FIBRE）在板上可用。关闭 `l3-offload` 后，该端口的 VIF 在 debugfs 中显示 `l3=0`，ping 改走软件（端口收包计数随之增长，RTT 约 163 ms）；重新打开后回到硬件（收包计数不变，RTT 0.12 ms）。

## 17. 路由器 rootfs 与 Junos 风格 CLI

`mini.py build busybox --router` 生成两样东西：系统镜像 `rootfs.squashfs`（zstd）和加载器 `loader.cpio`。`mini.py build linux --initramfs loader.cpio` 把加载器内嵌进内核（Image 约 8.4 MB）。系统镜像不在内核里，所以不受 os.kernel 12 MiB 的限制；第 18 节说明它怎么加载。系统镜像的内容：

- 静态 musl、BusyBox，以及完整 iproute2 6.18（`ip`、`tc`、`bridge`、`ss` 等，覆盖 BusyBox 同名小工具）、libmnl、ethtool 6.15、dropbear 2026.95（只有服务端和 dropbearkey）、e2fsprogs 1.47.4（mke2fs、e2fsck、tune2fs）。
- `/usr/sbin/cli`：Junos 风格 CLI，源码在 `firmware/linux/router/cli/`，开机由 `/init` 在串口上启动。退出后会重新拉起；`start shell` 进入 sh。
- root 的登录 shell 是 cli：`ssh root@<fxp0 地址>` 直接进入 `root@ae350>`；`ssh root@<地址> 'show route'` 执行一条操作命令后退出。

### 配置模型

- `configure` 进入配置模式。支持 `set`/`delete`/`edit`/`up`/`top`/`show`、`commit [check | and-quit | comment]`、`rollback N`、`load (merge|override|replace|set) (FILE|terminal)`、`save`、`run`、`status`；`show | compare [rollback N]`、`| display set`。
- 层级：`system`（host-name、domain-name、name-server、root-authentication、services ssh）、`interfaces`、`routing-options`（static route，`rib inet6.0`）、`routing-instances`（instance-type virtual-router 或 vrf）。
- 管道：`match`、`except`、`find`、`count`、`last`、`no-more`、`save`。
- 编辑：Tab 补全，`?` 列出候选，上下键翻历史。
- 配置保存在 SD 卡的 CONFIG 分区（`/config`）：`router.conf`、`rollback/1.conf`–`9.conf`、`commit.log`。commit 在应用之前先把候选配置写进 `router.conf.tmp` 并 fsync，写不进（分区满、只读等）时 commit 失败，什么都不改；应用成功后再把它原子地改名成 `router.conf`，旧的 `router.conf` 成为 `rollback/1.conf`；文件和目录都 fsync。改名失败时用旧配置恢复运行状态，commit 报错。CONFIG 不存在时 `/config` 在 RAM 里，开机会提示。第一次开机从 `/etc/router-factory.conf` 复制出 `router.conf`；开机由 `cli --boot` 应用。
- `system ntp { server ...; }`：commit 时启动 BusyBox ntpd。不写 server 时用 fxp0 DHCP 租约里的 NTP 服务器（option 42）。`show ntp status|associations`，`set date ntp [server]` 立即对时。板上没有 RTC，开机时间从 1970 年开始，对上时以前的日志和 commit 时间是 1970 年。

### ssh 与 root 认证

- `set system root-authentication plain-text-password` 提示输入两次密码，配置里只保存 SHA-512 crypt 串（`encrypted-password`）。`ssh-ed25519`、`ssh-rsa`、`ssh-ecdsa` 填公钥整行（加引号）。
- commit 时写 `/etc/shadow`（没有密码时为 `*`）和 `/root/.ssh/authorized_keys`。
- `system services ssh { port N; root-login allow|deny|deny-password; }`：commit 时启动、重启或停止 dropbear。只停监听进程，已建立的会话保留。主机密钥是 Ed25519，第一次启动时生成，存在 `/config/ssh/host_ed25519_key`，开机之间不变（CONFIG 不存在时每次开机重新生成）。
- 默认配置打开了 `services ssh`，但设置 root-authentication 之前无法登录。
- 串口和 ssh 可以同时开 CLI。commit 串行执行；另一会话先 commit 后，本会话没有未提交的修改时自动跟上，有修改时 commit 报 `configuration database modified`，用 `rollback 0` 丢弃修改并载入当前配置。

### 名字映射

| Junos | Linux |
|---|---|
| 未打 tag 端口的 `xe0 unit 0` | `xe0` |
| `vlan-tagging` 端口的 `unit N vlan-id V` | `xe0.N`（VLAN V） |
| `native-vlan-id V` 对应的 unit | 端口本身（不带 tag） |
| `gr<N> unit U` | `gr<N>.U`（gre 或 ip6gre，按 `tunnel source` 的族） |
| `ip<N> unit U` | `ip<N>.U`（ipip 或 ip6tnl `mode any`） |
| `lo0.0` | `lo` |
| routing-instance `X` | VRF 设备 `X`，表号 = 1000 + 名字哈希，冲突时顺延 |

- 物理口的 `mtu` 是介质 MTU：Linux MTU = 值 − 14，打 tag 再 − 4。`family inet mtu` 直接设置三层 MTU。
- IPv6 隧道设 `encaplimit none`，ttl 默认 64。
- 一条 route 只能有一个 `next-hop`，不支持 ECMP：硬件的一条路由只对应一个下一跳，多下一跳只能退回软件转发。配置多个时 commit check 报错，不改动运行状态；换下一跳要先 `delete ... next-hop` 再 `set`。内核也不打开 `CONFIG_IP_ROUTE_MULTIPATH`。在 shell 里手动加的 IPv6 多路径路由仍按陷阱走软件。

### commit

- 配置先编译成一组对象。每个对象有一条幂等的 `ip` 命令和对应的撤销命令。
- 新旧配置比较后：
  1. 先按相反阶段顺序撤销删掉的对象（`ip -force -batch`）。
  2. 再应用新对象，以及受影响设备（重建、移入 VRF、状态改变）上的依赖对象（`ip -batch`，出错即失败）。
  3. 最后单独装路由。装不进的路由只给警告（`not installed`），与 Junos 中不活跃的路由类似。
- 第 2 步失败时，用旧配置恢复，commit 报错。
- 管理口 fxp0：配置里没有 `interfaces fxp0` 时由 `/init` 启动的 udhcpc 管理。commit 第一次把 fxp0 加进配置时，先建 `/var/run/fxp0.configured`（之后 udhcpc 脚本不再改 fxp0），停掉 udhcpc 并等它退出（它同步执行脚本，退出后就不会再有续租回调），再删掉 fxp0 上的 IPv4 地址（租约或回退地址）和 udhcpc 加的路由（`proto boot`），然后才应用配置。commit 把 fxp0 从配置里删掉时，撤销完配置的地址后重新启动 udhcpc。
- `CLI_DRY_RUN=1` 只打印要执行的 `ip` 命令，主机单元测试 `tests/mega138k_ae350/test_router_cli.py` 用它检查编译结果。

### 操作命令

`show version`（含正在运行的软件版本和槽）、`show interfaces [名字] [terse|brief|detail|extensive|descriptions]`、`show route [前缀] [table X] [exact]`、`show route summary|instance|forwarding-table`（Hardware 列显示 offload/trap）、`show arp`、`show ipv6 neighbors`、`show system commit|memory|processes|storage|uptime`、`show log messages`、`show chassis hardware`（含每个 SFP+ 笼子的 `Xcvr` 行：类型、厂商、型号、序列号）、`show interfaces diagnostics optics [xe0|xe1]`（Junos 格式的光模块诊断）、`show pfe state|statistics traffic`、`clear arp`、`clear ipv6 neighbors`、`ping`/`traceroute [routing-instance X]`、`file list|show`、`request pfe reload`、`start shell`。软件和存储命令见第 18 节。

### 板上验证（2026-12-23，r70）

- `board linux --router-test` 通过：开机进入 CLI，默认配置已应用，并执行几条操作命令。
- 用 CLI 以 set 形式输入第 16 节的整个测试拓扑（VLAN、native VLAN、四种隧道、静态路由、VRF `red`），一次 commit。四条隧道都 offload，`tun_interop_vif.py` 的 18 个用例全部通过，转发都在硬件中完成。
- ssh（2026-12-23）：经串口用 `plain-text-password` 设置密码并加入 Ed25519 公钥后，从主机通过 fxp0 用公钥和密码都能登录，交互会话（Tab 补全、配置模式）和单条命令都正常。改成 `root-login deny-password` 后密码登录被拒，公钥仍可登录。
- 已知限制：板上没有 RTC，没对上 NTP 前 commit 时间从 1970 年开始；通过串口连续输入整段配置时，曾有一次一行丢了字符（`next-hop` 缺失，commit check 报错），重新输入那一行后正常；原因未查明。

## 18. 存储、启动与软件更新

### SD 卡分区

`request system storage initialize` 把卡重新分区（MBR，至少 8 GiB 的卡），剩余空间不分配：

| 分区 | 文件系统 | 大小 | 卷标 | 挂载点 | 内容 |
|---|---|---|---|---|---|
| p1 | FAT32，可启动标志 | 2 GiB | BOOT | `/boot`，只读；更新软件时临时可写 | `boot.bin`、`bootslot.env`、`slot-a/`、`slot-b/` |
| p2 | ext4 | 2 GiB | CONFIG | `/config` | 配置、rollback、commit.log、ssh 主机密钥 |
| p3 | ext4 | 4 GiB | VAR | `/var` | `log/messages`（syslogd）、`tmp/`（软件包暂存）；`/var/run` 链接到 `/run` |

- 命令会先把 `/config` 和日志复制到 RAM，分区格式化后再搬回去。
- 从 SD 卡启动的系统正在使用这张卡，不能初始化。要先用开发启动（下文）。
- 每次开机，CONFIG 和 VAR 先跑 `e2fsck -p` 再挂载。修不好的分区不挂载，相应目录留在 RAM 里。

### 槽与 boot.bin

- `boot.bin` 是 OpenSBI + U-Boot（`mini.py build uboot` 的输出，和 fw_payload.bin 是同一个文件）。BIOS 的 `boot sd` 先找 `boot.bin`，没有时再找旧名字 `fw_payload.bin`。
- 每个槽目录：`kernel.img`（内嵌加载器的 Image）、`ae350-router.dtb`、`rootfs.squashfs`、`manifest.txt`（`name=ae350-router`、`version`、`hardware`、三个文件的 `<文件>.sha256`）。
- `bootslot.env` 只有两行：`active=slot-a|slot-b` 和 `try=`。

### 启动流程

1. BIOS `boot sd` 加载 `boot.bin`。
2. U-Boot `sdboot` 读 `bootslot.env`。
   - 如果 `try` 非空：先把它清掉写回卡上（`fatwrite`），再启动 `try` 指定的槽。
   - 否则启动 `active`。
   - 槽的文件读不出来时改用 `active`。两个槽都不行时，最后尝试卡根目录的旧文件 `Image` 和 `mega138k_ae350.dtb`。
3. U-Boot 加载 `slot-X/kernel.img` 和 DTB，各打印 CRC32，命令行加 `ae350.slot=slot-X`。
4. 加载器（`firmware/linux/router/loader/init`）找到卷标 BOOT 的分区，只读挂上，把 `slot-X/rootfs.squashfs` 通过 loop 设备挂成下层，tmpfs 作上层，组成 overlayfs，然后 `switch_root`。根目录可写，但写入的内容重启后丢失（与 RouterOS 相同），持久数据只在 `/config` 和 `/var`。
5. `/init` 挂上 CONFIG 和 VAR，启动 syslogd 和 fxp0 的 DHCP，运行 `cli --boot`。配置应用成功后，`ae350-software confirm` 把正在运行的槽写成 `active`。

因此新槽只试一次：它没能起来时 `try` 已经清掉，下次开机回到原来的槽。U-Boot 只能发现加载失败；内核或系统在启动途中挂死，由看门狗复位后回到原来的槽。

### 看门狗与重启

硬件是系统控制页（0xf8001000，见[地址图](address-map.md)）。看门狗超时和软件复位都与按 RESET 键相同：路由器构建里 fabric、DDR 和路由三个 PLL 一起复位（RGMII PLL 随 sys 复位重启），AE350 核和全部 fabric 外设重新开始，FPGA 不重新配置。DDR 控制器随时钟冻结，PLL 重新锁定后带着原来的校准继续运行，CPU 等到这之后才放开。

系统控制页改变了硬件 ABI。复位后 ROM 只启动 ABI 相同的 U7 BIOS，旧 BIOS 会被拒绝（`ERR ABI`），停在 ROM loader。所以带看门狗的位流写进 U4 时，U7 的 BIOS 也要换成同一硬件构建的 BIOS，否则重启或看门狗复位后不会自动启动。

- U-Boot 启动槽之前打开看门狗（120 秒，`wdt_arm`），条件是这个槽自己的 DTB 里有 `/soc/watchdog@f8001000` 节点。看门狗之前的旧软件包（旧的 active 槽、回滚目标）没有驱动喂狗，打开会每 120 秒复位一次，所以这些槽不开。走旧的 SD 根文件系统回退时先关掉（`wdt_off`）。
- 驱动 `riscv_mini_ae350_sysctl` 发现看门狗已经在运行，就由内核代为喂狗，最多 180 秒（`CONFIG_WATCHDOG_OPEN_TIMEOUT`），直到用户态打开 `/dev/watchdog`。
- `/init` 在 `cli --boot` 和槽确认之后启动 busybox `watchdog -T 30 -t 5`。用户态卡死 30 秒后复位。
- 驱动同时注册为系统重启处理程序（优先级 255，高于 SBI SRST 的 192），`reboot -f` 直接写复位键，不依赖 OpenSBI SRST。重启时看门狗不停：如果关机过程（`device_shutdown()`）卡住，看门狗照样会复位。
- 上次复位原因在 `/sys/class/watchdog/watchdog0/reset_cause`（power-on / reset-key / watchdog / software），`show version` 显示为 `Last reset:`。看门狗复位后 `bootstatus` 带 `WDIOF_CARDRESET`。

板上检查（SRAM，不写 Flash 和 SD）：

- `board linux ... --router-test --watchdog-test alive|reboot|expire`：要求驱动已加载，且 `show version` 显示驱动读到的复位原因。
  - `alive`：先在 shell 里确认 `/sys/class/watchdog/watchdog0/state` 为 `active`、watchdog 守护进程在运行，再等 150 秒，期间不能复位。
  - `reboot`：执行 `request system reboot`，要求 20 秒内出现 ROM banner。更晚的复位只可能是 30 秒看门狗替一个没起作用的重启处理程序复位，判为失败。
  - `expire`：先 `sync`（CONFIG/VAR 以读写方式挂载），再 `kill -9` 掉 watchdog 守护进程，要求 20 秒内不复位、50 秒内复位（内核在非 magic close 时还会喂一次，所以实际是 kill 后约 30 秒）。
  - 复位后 ROM 必须报 `POST 600d0000` 和 `DDR INIT OK`；`ERR TRAP`、`ERR DDR INIT` 直接判失败。
- 复位原因寄存器用 `board jtag --exec 'expect-word 0xf8001024 <原因>'` 核对。注意：用 JTAG 触发的复位（`write-word 0xf8001020 0x72737421`）之后，CPU 停在调试暂停状态，要等下一条 `resume` 才运行。这种复位测不到 CPU 放行的时序，热复位的健壮性要用 Linux 里的 `reboot`/看门狗来测。
- 用 JTAG 预先打开看门狗（`write-word 0xf8001014 0x1d4c0; write-word 0xf8001010 1`），再接 `--watchdog-test alive`，就模拟了 U-Boot 启动槽的情况：驱动要显示 `(running)`。
- `--watchdog-test reboot|expire` 加 `--cpu-jtag-location` 时，复位后再用 CPU JTAG 读 RESET_CAUSE（reboot 应为 3，expire 应为 2）和 `calib_cycles`（不能为 0），结果写进回执。ROM POST 看不出 CPU 是否按过期的 DDR 状态提前放行，这一项能看出。
- 复位后不重新配置 FPGA 再启动一次：`board run ... --keep-configuration` 要求 CPU 以 M 模式空闲在 ROM 里（ROM 镜像或它拷进 ILM 的 loader，回读核对）；Linux 或 BIOS 在运行时拒绝。它用 CPU JTAG 以 M 模式重启 ROM（先核对 ROM 内容），再上传 BIOS。复位原因和复位后的硬件状态都保留，接着可以 `board linux`。
  - 只有 U7 里没有与运行中位流 ABI 相同的 BIOS 时，复位后 CPU 才会停在 ROM（ROM 报 `ERR ABI` 后进 loader）。U7 有匹配的 BIOS 时，ROM 3 秒后自动启动它，BIOS 再从 SD 启动系统；要停在 ROM，须在 `BL> ` 之后 3 秒内从串口发任意字节。
  - 这项检查只说明 CPU 在 ROM 里，不能证明板子刚复位过：对运行中的 BIOS 做 JTAG `restart`，CPU 也会回到 ROM，而 BIOS 打开的 DMA 仍在运行。
  - 运行中的位流本身不回读，回执的 `running_configuration` 注明这一点。

### 开发启动

`board linux --initrd rootfs.squashfs` 不经过 SD 卡。BIOS 通过 TFTP 把 squashfs 放进 `os.initrd`（0x10000000，64 MiB），并在 DTB 副本的 `/chosen` 里写入 `linux,initrd-start/end`。内核把这个非 cpio 的 initrd 存成 `/initrd.image`（`CONFIG_BLK_DEV_RAM`），加载器用它代替槽里的镜像。`show version` 显示 `development image (loaded as the initrd)`。

为此 fw_jump 不再内嵌 DTB（`FW_FDT_PATH` 只用于 fw_payload）。否则 OpenSBI 会把内嵌的副本搬到 os.dtb 上，覆盖 BIOS 加载的 DTB，`/chosen` 的修改就丢了。

### 软件包与命令

- `mini.py build router-package --machine mega138k_ae350 --kernel <linux result> --dtb <opensbi result> --rootfs <busybox result> --hardware-revision <位流>` 生成 `ae350-router-<版本>.tar`，内容就是一个槽目录的四个文件。默认版本是 `<UTC 日期>-<git sha>`；工作区有未提交修改时再加 `-dirty.HHMM`。`--hardware-revision` 只记进 manifest，供 `show system software` 显示，不做检查；早期的包写 `r70`，2026-12-25 的包写位流 gateware digest 的前 12 位（`fcaedd3b82b2`）。
- `request system software add <http://…|tftp://host/文件|路径>`：
  1. 下载到 `/var/tmp/software`，核对 manifest 里的 sha256；
  2. 写进没有在运行的那个槽：先写 `slot-X.new`，再核对一次，然后换名；
  3. 设置 `try=`。如果 `active` 槽是空的，新槽直接成为 `active`。
- `request system software rollback`：把另一个槽设为 `active`，下次开机生效。
- `show system software`：显示启动的槽、`active`/`try` 和两个槽的版本。
- `request system boot-loader install <url>`：原子替换 `boot.bin`。
- `show system storage`：显示分区和挂载情况。
- `request system storage initialize`：初始化存储，见上文。
- `request system reboot`：`sync` 后 `reboot -f`，经系统控制页整机复位。

### 板上验证（2026-12-23，r70，SRAM 加载的 BIOS）

依次验证了：

1. 开发启动（squashfs initrd），`--router-test` 通过。
2. `storage initialize` 分区、格式化，并接管 `/config`。
3. `boot-loader install` 和 `software add` 装入 slot-a。
4. commit 一条 NTP 配置后从 SD 启动：BIOS 加载 boot.bin，U-Boot 启动 slot-a，CRC 与主机文件一致，配置还在。
5. `software add` 新版本到 slot-b：下次开机 U-Boot 清掉 `try`，启动 slot-b，Linux 确认后 `active=slot-b`。
6. 把 `try` 改成不存在的 `slot-c`：U-Boot 加载失败后启动 slot-b。
7. `software rollback` 后启动 slot-a。

从 SD 开机到进入 CLI 约 25 秒，其中加载器挂 squashfs 约 8 秒，两个 ext4 分区的 e2fsck 和挂载约 11 秒。

### 板上验证（2026-12-25，看门狗，提交 12740e3）

位流 gateware `fcaedd3b82b2`（PnR setup/hold 0/0），BIOS `69ef52ddd291`，U-Boot `caf4cc`，内核 `0f4aeb`，rootfs `28719e`。

先在 SRAM 上测（不写 Flash 和 SD）：

| 检查 | 结果 |
|---|---|
| 重新配置 FPGA 两次 | RESET_CAUSE 都是 0（上电），`calib_cycles` 不为 0 |
| `--watchdog-test reboot` | 2.5 秒出现 ROM banner，RESET_CAUSE 3（`20261225T054329488542Z-board-ae350-linux`） |
| `--watchdog-test expire` | kill 守护进程后 32.4 秒复位，RESET_CAUSE 2（`20261225T054508263913Z-board-ae350-linux`） |
| `--watchdog-test alive` | 150 秒不复位，看门狗 `active`（`20261225T054722773705Z-board-ae350-linux`） |
| Linux 里连续 `request system reboot` | 12 次都正常复位（记下时间的 9 次都是 2.5 秒），每次 RESET_CAUSE 3、`calib_cycles` 约 1.357M、`POST 600d0000`，没有 `ERR TRAP` 或 SD 不可用 |

然后写入持久存储，用 JTAG RELOAD 从 Flash 启动验证（没有断电冷启动）：

1. U4：`board update` 写入位流（`20261225T124935627418Z-board-ae350-update`）。bootloader 与 2026-12-21 装的 bootrom 相同，沿用那次安装回执，0x600000 区未改。
2. U7：`board bios-install` 写入同一硬件构建的 BIOS，镜像 ABI 1290707343（`20261225T125341654564Z-board-ae350-bios-install`）。
3. 只换 Flash 时，从 Flash 启动 SD 上旧的 slot-b 也正常（`20261225T125400458924Z-board-ae350-autoboot`），但旧软件没有看门狗驱动，旧 boot.bin 也不开看门狗。
4. 在 slot-b 的 CLI 里 `request system boot-loader install` 换上新 boot.bin，`request system software add` 把 `ae350-router 2026.12.25-12740e3` 装进 slot-a。
5. 从 Flash 无人干预启动：U-Boot 输出 `booting slot-a` 和 `watchdog armed (120 s)`，驱动报告 `watchdog 120s (running)`，slot-a 确认为 active，`--router-test` 通过（`20261225T134512207716Z-board-ae350-autoboot`）。
6. 在这个系统里 `request system reboot`：2.5 秒出现 ROM banner，ROM → U7 BIOS → SD → slot-a 自动回到 CLI，U-Boot 再次开启看门狗，`show version` 显示 `Last reset: software`。

### 部署（2026-12-28，提交 23d06fa）

巨型帧、SFP 模块 I2C 和 TX MAC 修正一起写入持久存储。位流 gateware `96c94d5b688c`（PnR setup/hold 0/0），BIOS payload `2e9871c9adde`（镜像 ABI 1438020026），软件包 `ae350-router 2026.12.28-23d06fa`（内核 `1d5b9e`、rootfs `37be92`、DTB 来自 OpenSBI `f9a580`）。SRAM 上的板测见第 2 节“SFP+ 发送 MAC”。

1. 在 SRAM 启动的开发系统里 `request system software add`，装进 slot-b，`try=slot-b`（`build/sweep/sd/software-add-r2.log`）。
2. U4：`board update --method programmer --cable-serial FT5AW9FX`（`20261228T110525611044Z-board-ae350-update`），回读一致。bootloader `22a090bffcde` 没变，沿用 2026-12-21 的 bootrom 安装回执。
3. U7：BIOS 的硬件 ABI 变了（旧 1290707343），JTAG RELOAD 后 ROM 停在 `BL>`。先 `board run` 这个 BIOS，再 `board bios-install`（`20261228T111135008394Z-board-ae350-bios-install`），回读一致。
4. 从 Flash 无人干预启动（`board verify --suite autoboot --reload-from-flash --router-test`，`20261228T111152833331Z-board-ae350-autoboot`）：U-Boot `booting slot-b`、`watchdog armed (120 s)`，路由器驱动 probe，slot-b 确认为 active，`--router-test` 通过。
5. 在这个系统上重跑 `tput.sh`：巨型帧互通 20/20；TCP MTU 9000 9.88/9.89 Gbps，MSS 1460 9.39/9.41，4 流 9.41；路由器丢弃和主机 CRC 都是 0；pktgen 1518 字节 400 万帧全部转发。
6. 随后在这个系统（slot-b）里再执行一次 `request system software add`，把同一个包装进 slot-a（`build/sweep/sd/software-add-slot-a-r2.log`）。`request system reboot` 后 2.5 秒出现 ROM banner，U-Boot `booting slot-a`、看门狗开启，slot-a 确认为 active，`Last reset: software`；巨型帧互通 20/20。

SD 的 boot.bin 没有换（仍是 U-Boot `caf4cc`）。新构建的 U-Boot（`a45a6e`）只多了 U-Boot 自己不用的 I2C 设备树节点，Linux 用的是槽里的 DTB。

### 已知限制

- 现在 U4 是 gateware `96c94d5b688c`，U7 是 BIOS `2e9871c9adde`，SD 的 boot.bin 是 U-Boot `caf4cc`，slot-a（active）和 slot-b 都是 `2026.12.28-23d06fa`。
- 路由器 ID 变成 v2（`0xae350d02`）后，v1 的软件包（`12740e3` 及更早）在这个位流上 probe 时会被拒绝（`-ENODEV`），只剩 fxp0，不能再作回滚目标。
- 之前的部署：
  - roll4（2026-12-25）：U4 `20261225T124935627418Z-board-ae350-update`，U7 `20261225T125341654564Z-board-ae350-bios-install`。
  - r70：U4 `20261223T052050294503Z-board-ae350-update`，U7 `20261223T052513276004Z-board-ae350-bios-install`，autoboot `20261223T052603135362Z-board-ae350-autoboot`。
- **2026-12-25 写入的 roll4（U4 `fcaedd3b82b2`、slot-a `12740e3`）SFP 口不能转发，2026-12-28 的部署已替换。** roll3 给 PacketBuffer 描述符 FIFO 加了一个异步读的 1 位影子 Memory；GW5AST 没有分布式 RAM，GowinSynthesis 把它并进描述符的 BSRAM 并提前一拍读，空 FIFO 写入后下一拍弹出的描述符读到旧值，帧积压在缓冲里、ARP 被当成策略丢弃。仿真是真正的异步读，看不出来；那次板测只跑了 CLI，没有 SFP 流量。fxp0 不受影响。修正（标志位改成触发器，`test_no_async_ram.py` 防回归）从 `64232e1e8091` 起生效。
- 从 Flash 启动都用 JTAG RELOAD 验证，没有做断电冷启动。
- 试启动回退时（`try` 指向不存在的槽），有一次串口控制台在 `uname` 之后不再有输出，但系统已经起来（ssh 可以连接）。重复两次没能复现。
