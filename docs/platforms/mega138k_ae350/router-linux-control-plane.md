# 路由器 Linux 控制面设计

状态：设计稿（2026-12-21），驱动尚未实现。路由部分已按哈希 LPM 更新（硬件 `c66242f`，见 [查表移入 BSRAM](router-lookup-bsram.md)）。硬件侧另见 [VIF 与 VLAN](router-vif-vlan.md)、[隧道](router-tunnel-plan.md)、[共享流水线](router-shared-pipeline-plan.md)。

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
| 帧长 | 最大 1584 字节（99 拍） | 接口 `max_mtu` 由此推出 |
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

## 3. 驱动结构

一个平台驱动 `riscv_mini_ae350_router.c`（`firmware/linux/` 下，与现有 `riscv_mini_ae350_eth.c` 同一套安装方式）。内部模块：

| 模块 | 职责 |
|---|---|
| `hw` | CSR 访问；表命令（加锁，轮询 busy/done）；fence |
| `nic` | 两个 netdev `xe-0_0_0`、`xe-0_0_1`；RouterDMA 环；NAPI；链路状态 |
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

- `xe-0_0_0`、`xe-0_0_1` 是普通以太网 netdev。接口按 Junos 风格命名（xe-FPC/PIC/端口，板载 RGMII 管理口为 `fxp0`）；Linux 接口名不允许 `/`，按 Junos Evolved 的做法写成 `_`，VLAN 子接口即 `xe-0_0_1.30`，对应 Junos 的 unit。两者使用同一个 MAC，即硬件的 MY_MAC。MAC 来自设备树，没有就随机生成。
- 改任何一个端口的 MAC，都会同时改另一个端口和 MY_MAC。原因：硬件只认一个本机 MAC。
- 不声明 VLAN 硬件卸载（`NETIF_F_HW_VLAN_CTAG_RX/TX` 都关）。VLAN 的收发由内核 8021q 在软件里处理，上送帧本来就带着标签。
- `max_mtu` = 1584 − 14 − 4 = 1566。实现时核对 1584 是否包含 FCS。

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
| 0、1 | `xe-0_0_0`、`xe-0_0_1` | 帧原样交给协议栈。带标签的帧由 8021q 交给对应的 VLAN 子接口 |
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
| 端口 netdev `xe-0_0_0`/`xe-0_0_1` | （端口，不带 VLAN） | 端口，不带标签 |
| 8021q 子接口 `xe-0_0_1.30`（协议 802.1Q） | （端口，带 VLAN，VID 30） | 端口，带 VID 30 |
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
| `l3_en` | netdev 为 up，且该接口的 IPv4 或 IPv6 转发已开启（`net.ipv4.conf.<dev>.forwarding` / `net.ipv6.conf.<dev>.forwarding`） |
| MTU | netdev 的 MTU（IP 层），最大 4095 |
| 模板号 | 隧道 VIF 的模板 |

`l3_en` 为 0 时，这个接口收到的报文全部上送。这样转发开关仍然由内核决定。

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
| IPv6 远端的异或折叠值和其他 IPv6 隧道不冲突 | 隧道 CAM 只匹配折叠值 |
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
3. 隧道 MTU ≤ 引擎上限 1584 − Lh。

底层路由或邻居变化时重新判断这三条。

### 解封装的语义差异

- 硬件解封装不处理外层 ECN 到内层的传播。
- 硬件解封装不更新隧道 netdev 的收包计数，这部分计数从硬件计数器补。

## 7. VRF

- 内核 VRF 设备（l3mdev）的路由表号映射到硬件 VRF 1..15；main/local 表是 VRF 0。
- 第一个接口加入某个 VRF 时分配硬件 VRF 号，最后一个接口离开时回收。
- FIB 事件里路由所在的表号决定它装进哪个 VRF；没有映射的表不装。
- 有非默认的策略路由规则（`ip rule`；VRF 自动加的 l3mdev 规则不算）时进入 abort，因为硬件只能按 VRF 查表。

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

- **陷阱 nexthop：** nexthop 0 固定指向 CPU 陷阱 VIF（端口 2，MTU 4095）。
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
| `ethtool -S sfpN` | 端口计数（收帧、缓冲丢弃、错误丢弃、策略丢弃）、按原因分类的上送计数、隧道队列/引擎丢弃、RouterDMA 计数 |
| debugfs `router/` | VIF、LPM、nexthop、隧道 CAM、模板的影子表；LPM 各级装载率、stash/TCAM 占用、cuckoo 搬移和插入失败计数；长度级；abort 状态与原因；重新全量装载的触发项 |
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
