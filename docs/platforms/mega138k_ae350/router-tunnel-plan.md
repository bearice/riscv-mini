# 路由器隧道：IPIP / GRE 双向

状态：第 5 版（2026-12-20），基线 `da7de67`。第 3 版是 VXLAN 终结 + WireGuard 硬件解密；第 4 版放弃 WireGuard，做了 VXLAN、IPIP、GRE 的双向。本版去掉 VXLAN（解析、VNI 表、引擎的 VXLAN 解封装和模板类型），只保留无状态的 IPIP/GRE。`tests/mega138k_ae350/wg_ref.py` 保留，供以后参考。

## 目标

1. **解封装。** 终结于本机的 IPIP、GRE 在硬件中剥去外层，内层包以隧道 VIF/VRF 的身份重新进入 L3 流水线，按现有路由、nexthop、改写规则转发或上送。
2. **封装。** 路由的 nexthop 出接口是隧道 VIF（端口 PORT_RECIRC）时，硬件加上外层头。外层包回注流水线，在底层 VRF 里再查一次路由，从 SFP 口发出。
3. **底层支持 IPv4 和 IPv6**，内层同样是 IPv4 或 IPv6。

不在范围内：
- VXLAN（第 4 版实现过，已去掉；UDP 4789 按普通 UDP 处理）；
- gretap（GRE 承载以太网，协议 0x6558）；
- GRE 校验和、序列号、路由字段，以及版本非 0 的 GRE（这些帧照旧按 LOCAL 上送）；
- 外层为 IPv4 分片或带选项、IPv6 带扩展头的隧道包（上送）；
- WireGuard。

## 现状（与设计相关的事实）

- 每个 SFP 口一条流水线：解析器 → 10 级策略（`POLICY_STAGES = 10`，两口按时隙共用一条策略流水）→ PacketBuffer → 出口仲裁（SFP0/SFP1/punt/隧道）→ 改写 → TX。
- PacketBuffer 每条流水线只有一个 FIFO，队头帧由各出口仲裁按动作取走，所以任何出口卡住都会堵住同一流水线后面的帧。
- 表编程走 APB 表命令接口（data0–3，128 位）和 drain fence。
- 资源（r53，1G 网口关闭）：CLS 56482/69120（82%），BSRAM 281/340。

## 队列契约（P1 已实现，本版沿用）

### Q1. 隧道队列：原子预留，不堵出口

- 两条流水线共享一个隧道队列（2048 拍，16 帧），引擎只从它取帧。
- **末级策略预留。** 动作为 `ACT_RECIRC`（解封装和封装都是）时，按"拍数 + 1 个描述符"预留。预留失败的帧改为 `ACT_DROP`，计入 `tun_q_drop`（0x64）。
  - 准入只看一个寄存的 room 标志：队列（按已计入的预留和出队）还容得下 2 个最大帧（2 × 577 拍、2 个描述符）。所以队列要 2048 拍：留出这 1154 拍的余量后，还能放下一个最大帧。
  - 预留和出队经过一级寄存器才计入计数器，所以 room 标志不含最近两个周期的授权。每条流水线至多每 2 个周期提交一个 RECIRC 帧（这类帧至少 2 拍），这两个周期内的授权至多 2 帧，正好由"2 个最大帧"的余量覆盖。代价是队列最后约 2 个最大帧的空间不用于准入。
- 空间已经预留，`arb_tun` 搬运只受两条流水线互相仲裁影响。引擎慢只会让队列变满、在预留处丢弃，不堵 PacketBuffer。
- `arb_tun` 带宽是两条流水线共享的 10 Gbps。两个口同时线速收隧道流量时，在队列填满之前的过渡期，每条流水线搬隧道帧只有约 5 Gbps，可能挤掉普通帧。隧道流量主要从一个口进来时没有这个问题（`test_queue_full_drops_tunnel_not_transit` 验证）。

### Q2. 回注

- 引擎输出回注流水线 1，前面是逐帧轮转仲裁（SFP1 RX 对回注），SFP1 至多等一帧。
- 回注令牌桶限速（`TUN_CTRL[24:16]`，默认 51/256 拍每周期，约 2 Gbps），解封装和封装共用这份带宽。
- 回注帧以 `in_port = PORT_RECIRC` 进入。流水线 1 不论处于什么模式，回注帧一律按 L3 规则判定。目的 MAC 必须是路由器 MAC。

### Q3. 隧道键：tun_id

- 4 位 `tun_id`，解封装隧道和封装模板的底层身份共用这 16 个值，由软件分配。
- 回注帧的 VIF 键是（PORT_RECIRC, tun_id），不看内层 VLAN。
- 回注帧不带 VLAN：解封装合成的以太网头和封装模板都不带 VLAN。
  - 解封装：`tun_id` 来自隧道 CAM，选出隧道 VIF/VRF。
  - 封装：`tun_id` 是模板里的"底层 tun_id"，选出外层包所在的底层 VIF/VRF。

### Q4. 防环

- `recirc_cnt` 由引擎加一后随回注帧带回（以前只有 0/1）。
- 只有 `recirc_cnt == 0` 的帧会被解封装。
- 只有 `recirc_cnt ≤ 1` 的帧会被封装，否则按 `PUNT_LOCAL_CPU` 上送。所以"解封装 → 再封装"可以走通，任何环路最多回注两次。

### Q5. fence

按顺序采样，每一步先采样计数再等待：
1. 等两个 PacketBuffer 排空（FENCE0/1）。
2. TUN_FENCE（0x3C）：低 16 位已预留帧数，等高 16 位（引擎已处理帧数）追上。
3. TUN_FENCE2（0x60）：高、低 16 位都是已回注帧数（引擎已没有输出 FIFO，保留这个寄存器是为了兼容）。
4. 再等流水线 1 的 PacketBuffer 排空一次。

一个包最多回注两次，所以必要时把 2–4 再做一轮。

## 分类（策略）

### 解析器

- IPv4 协议号 / IPv6 下一头为 4、41 时记为 `TUN_IPIP`，为 47 时记为 `TUN_GRE`。IPv6 外层不带扩展头，IPv4 外层要求 IHL 5。
- GRE 头在 L4 位置（IPv4 34/38，IPv6 54/58，后者为带 VLAN 的偏移）：
  - C、R、S、严格源路由、递归、标志、版本必须全为 0，K 位不限；
  - 协议类型必须是 0x0800 或 0x86DD；
  - 有 K 位时取 32 位 key。
- 输出：
  - `l3tun_ok`：外层不分片，GRE 头合法，外层 IP 报文之后没有多余字节。最小帧补齐的字节例外，因为它们只会跟在内层报文后面。
  - `tun_src`：外层源地址，32 位。IPv4 直接给地址；IPv6 给 4 个 32 位字的异或折叠（`tun_cam.fold_v6`）。另有 `tun_v6`、`gre_key_val`。
  - 元数据新增 `tun_inner_v6`、`gre_key` 各 1 位，当时合计 263 位；之后只在分类阶段使用的 ethertype、TTL、端口、地址移到解析器单独的 `flow` 记录，随帧携带的元数据降到 143 位。

### 隧道 CAM（`tun_cam.py`，表号 7，8 项）

- 键：外层 VRF、类型（IPIP/GRE）、外层 IPv6、远端地址（32 位，IPv6 为折叠值）、key 存在位、key。结果是 `tun_id`。
- IPIP/GRE 本身不做认证，所以 IPv6 远端按折叠值匹配是可以接受的。但软件配置的各个 IPv6 远端，折叠值不能相同。
- 地址、类型、key 这部分匹配在 S1a 直接由解析器输出寄存；VRF 在 S1b 并入；结果在 S3 使用。
- 表命令：每项一条，addr = 项号（0..7）。
  - data0：[0] valid、[1] GRE、[2] IPv6、[3] 有 key、[7:4] vrf、[11:8] tun_id。
  - data1：key。
  - data2：远端地址。IPv6 写折叠值。

### 判定（S3）

- 路由命中 LOCAL 时，`l3tun_en` 且 `l3tun_ok` 且隧道 CAM 命中就判 `ACT_RECIRC`（解封装），否则照旧上送。
- 转发分支中，nexthop 的出 VIF 端口为 PORT_RECIRC（隧道 VIF）时判封装：`encap_en` 且 `recirc_cnt ≤ 1` 就判 `ACT_RECIRC`，否则上送。模板号取隧道 VIF 的 data1[18:16]。
  - TTL ≤ 1、nexthop 或出 VIF 无效、超 MTU 的检查仍在封装判定之前。
  - 隧道 VIF 的 MTU 是隧道（内层）MTU。引擎的帧长上限是 9232 − Lh 字节，所以这个 MTU 不能超过它。
  - 封装不检查 VLAN 操作，入口带不带 VLAN 都可以。
- `ACT_RECIRC` 帧的元数据约定：
  - `rw_op[0]`：1 表示封装；
  - `rw_op[1]`：内层 TTL 减一；
  - `out_vlan[2:0]`：模板号；
  - 解封装时 `rw_op = 0`，`tun_id` 为 CAM 结果。

## 隧道引擎（`tunnel.py`）

```
arb_tun ─► 改写器（封装时内层 TTL/Hop Limit 减一）─► 隧道队列（预留）
        ─► 头部引擎（剥 X 字节、前插 Lh 字节、重新对齐）─► 输出寄存器 ─► 回注
```

### 统一操作

每种操作都是"输出 = H[0:Lh] ++ 输入[X:]"：

| 操作 | X | Lh | H |
|---|---|---|---|
| IPIP 解封装 | l4_offset | 14 | 外层 DMAC/SMAC + 内层 EtherType |
| GRE 解封装 | l4_offset + 4（有 key 再 + 4） | 14 | 同上 |
| 封装 | l3_offset（去掉内层以太网头） | 模板长度 | 模板 + 逐包字段 |

- 令 E = X − Lh，它总是偶数。重新对齐的移位量是 E mod 16（0..14）。
  - E > 0 时，先跳过 ⌊E/16⌋ 个输入拍。
  - E < 0 时，在第一个输入拍之前插入 −⌊E/16⌋ − 1 个纯头部拍。
- 头部用一个 4 × 128 位移位寄存器覆盖在输出前 Lh 字节上：
  - 封装：每帧开始时从模板 BSRAM 读 4 个字，同时回填逐包字段。BSRAM 是 64 位宽，每字读两次，约 9 个周期，在 2 Gbps 回注限速下不是瓶颈。
  - IPIP/GRE 解封装：H 取自第一个输入拍。
- 解封装合成的以太网头沿用外层 DMAC，也就是路由器 MAC，所以回注后能通过 MY_MAC 检查。
- 引擎在帧的第一个输出拍之前就决定是否丢弃，所以输出不需要存储转发 FIFO，直接经过一级寄存器回注。丢弃并计数（`drop_inner`，0x68）的情况：
  - 输出短于 14 字节。在入队的 W 级按 `out_len` 判定。
  - 使用无效模板的封装。

### 封装模板（表号 8，8 个）

- 表命令：addr = 模板号 × 8 + 字。
  - 字 0..3：头部字节 0..63，字节 0 在 data0[7:0]（只用前 Lh 字节）。
  - 字 7：data0[0] valid、[1] 类型（0 IPIP，1 GRE）、[2] 必须为 0、[3] 外层 IPv6、[7:4] 底层 tun_id、[14:8] Lh（偶数，34..62，更大则模板无效）、[31:16] 模板 IPv4 头校验和。这个校验和按 Total Length = 0 计算，IPIP 还要按协议号 = 0 计算。
- 头部的组成：
  - 外层以太网：DMAC = 路由器 MAC，SMAC 任意。
  - IPv4（ID 0，DF）或 IPv6。TTL / Hop Limit 填线上值加一，因为回注后的出口改写会减一。
  - 之后按类型：IPIP 没有附加头；GRE 4 或 8 字节。
- 引擎逐包填写：
  - IPv4 Total Length 和头校验和（模板校验和增量更新）/ IPv6 Payload Length；
  - IPIP 协议号（4/41）；
  - GRE 协议类型（0x0800/0x86DD）。
- 模板只能在没有帧使用它时改写。
- 硬件每个 128 位字分两拍写入，所以连续两次模板写之间至少隔一拍。APB 表命令经过跨时钟域，本来就满足这个条件。

### 外层包的路由

- 外层包以（PORT_RECIRC, 底层 tun_id）回注，在底层 VRF 里查路由，走普通 nexthop。
- 出口改写器负责外层 MAC 改写和 TTL 减一，MTU 按底层出 VIF 检查。
- 底层出 VIF 带 VLAN 时，外层包在出口推入 VLAN（外层包本身不带 VLAN）。

## CSR

- `TUN_CTRL` 0x38：
  - [0] 保留（读 0，原 vxlan_en）；
  - [1] l3tun_en（IPIP/GRE 解封装）；
  - [2] encap_en；
  - [24:16] 回注令牌速率，单位 1/256 拍每周期，256 为不限速，默认 51。
- `TUN_FENCE` 0x3C、`TUN_FENCE2` 0x60、隧道队列丢弃 0x64、引擎丢弃 0x68。
- 表：隧道 CAM 7、封装模板 8（6 原为 VNI 表，已去掉）；隧道 VIF data1[18:16] 模板号（见 `router-vif-vlan.md`）。

## 控制面（Linux，待做）

完整设计见 [Linux 控制面](router-linux-control-plane.md) 第 6 节。

- 内核 ipip / ip6tnl / gre / ip6gre 设备对应硬件状态：
  - 解封装：隧道 CAM 项，加（PORT_RECIRC, tun_id）VIF。
  - 封装：模板，加隧道 VIF（端口 PORT_RECIRC、模板号、隧道 MTU）和指向它的 nexthop，加底层 VIF（PORT_RECIRC, 底层 tun_id）和底层路由。一个双向隧道的解封装（tun_id 键）和封装（模板号）可以共用同一个隧道 VIF。
- 底层邻居变化只影响底层 nexthop 的 MAC，模板不用改。

## 实现状态

| 部分 | 状态 |
|---|---|
| 解析器：IPIP（4/41）、GRE（含 key）、IPv4/IPv6 外层、远端地址 | 完成，`test_parser_tunnel.py` |
| 隧道 CAM | 完成 |
| 引擎：通用剥头/前插、模板封装、内层 TTL | 完成，`tunnel_engine_test.py`：IPIP / GRE 解封装，6 种模板封装，随机混合、线速、慢读 |
| router_top：CAM、隧道 VIF 封装、模板表、`recirc_cnt` 传递、CSR | 完成，`test_router_tunnel.py`：IPIP/GRE 终结（含负例），六种封装（含内层 IPv6 和带 VLAN 入口），解封装→再封装 |
| PnR、板测（与主机 Linux 隧道互通） | 待做 |
