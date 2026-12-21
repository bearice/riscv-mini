# 路由器 VIF 与 VLAN

状态：2026-12-20，基线 `da7de67`。VIF 表同时是入口接口表和出口接口表；VLAN 的推入、弹出、替换由出接口决定。

## 模型

- VIF（虚拟接口）是"端口 + VLAN"或"隧道"。VIF 表 16 项，全部在触发器里（0 BSRAM）。
- **入口**：优先级 CAM 按（入端口，是否带 VLAN，VID）匹配，得到 vif_id、VRF、l3_en。隧道内层帧的键是（PORT_RECIRC, tun_id）。
- **出口**：nexthop 只记录出接口（VIF 表项号 0..15）和 DMAC/SMAC。出端口、是否带 VLAN、VID、L3 MTU、封装模板都取自那个 VIF 表项。
- 同一项两用：例如"SFP1 VLAN 20"这一项，既匹配 SFP1 上收到的 VLAN 20 帧，也是发往 SFP1 VLAN 20 的出接口。只用于出口的项也占 CAM，给它一个不会收到的键即可。

## 表格式

VIF（表 1，addr = 表项号）：

| 字段 | 位置 |
|---|---|
| valid | data0[0] |
| 端口（0 SFP0，1 SFP1，3 隧道） | data0[1]（低位）、data0[3]（高位） |
| 带 VLAN | data0[2] |
| VID（隧道 VIF 为 tun_id） | data0[15:4] |
| vif_id | data0[23:16] |
| VRF | data0[27:24] |
| l3_en | data0[28] |
| 出口 L3 MTU（IP 报文长度） | data1[11:0] |
| 封装模板（隧道 VIF） | data1[14:12] |

nexthop（表 4，addr = nexthop 号 0..63）：

- data0..2：DMAC、SMAC（不变）；
- data3：[0] valid，[4:1] 出 VIF 表项号，其余位写 0。

## 判定（S2 / S2b / S3）

判定在共享策略流水里做，两个端口按时隙共用一套（见 `router-shared-pipeline-plan.md` 第 13 节）。

- S2：LPM 结果寄存，发出 nexthop BSRAM 读。
- S2b：nexthop BSRAM 输出出 VIF 号，先寄存一拍。
- S2c：用寄存后的出 VIF 号从触发器里选出 valid、端口、带 VLAN、VID 和模板，并把 `ip_len` 和选出的 MTU 比较，各寄存一拍。S3 判定的输入仍然都是触发器。
- S3：
  - nexthop 或出 VIF 无效：上送 `L3_MISS`；
  - 超 MTU：上送 `MTU_EXCEEDED`；
  - 出端口为隧道：封装（见 `router-tunnel-plan.md`）；
  - 出端口为 2（CPU）：上送 `LOCAL_CPU`；
  - 否则转发到 SFP0/SFP1，VLAN 操作由入口 × 出口的带 VLAN 状态决定：

| 入口 | 出口 | 操作 |
|---|---|---|
| 不带 | 不带 | NONE |
| 带 | 带 | SWAP（改 VID，保留 PCP/DEI） |
| 带 | 不带 | POP |
| 不带 | 带 | PUSH（PCP 0） |

以前"标签状态不一致就上送"的规则已经去掉。

## 出口改写

- 第 1 级（原地改写，按入口布局）：MAC、TTL/Hop Limit 和 IPv4 校验和、VID 替换。
- 第 2 级 `VlanShifter`：流整体移 4 字节。
  - PUSH：在字节 12 插入 0x8100 + VID。最后一拍超过 12 字节时多出一拍。
  - POP：去掉字节 12..15。每个输出拍要等下一个输入拍（一拍前瞻），最后一拍超过 4 字节时多出一拍。
  - 多出的一拍占一个输入周期，每帧至多一次。1 拍的帧原样通过。

## 更新规则

出 VIF 的属性在分类时读取，所以已在队列中的帧不受 VIF 修改影响，但同一时刻正在分类的帧可能读到新旧混合的值。修改正被 nexthop 引用的 VIF 项时，与 nexthop 一样：先装新项，改 nexthop 指向，再用 drain fence 等旧项无人使用。

## 测试

- `tests/mega138k_ae350/test_vlan_shifter.py`：PUSH/POP/直通，所有尾拍长度，随机背压，与 Python 模型逐字节比较。
- `tests/mega138k_ae350/test_router_phase2.py`：SWAP（保留 PCP）、PUSH、POP、出 VIF MTU。
- `tests/mega138k_ae350/test_router_tunnel.py`：隧道 VIF 封装，底层出 VIF。
