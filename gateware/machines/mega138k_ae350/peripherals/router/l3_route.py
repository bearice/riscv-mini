"""Phase 2 Dual-Stack IPv4/IPv6 LPM Route Table (78.125 MHz, eth_xgmac domain).

Provides concurrent 2-pipe (Pipe 0 & Pipe 1) longest-prefix-match lookup:
- IPv4: 32-entry priority TCAM (arbitrary prefix length /0../32 + 4-bit VRF).
  Software installs entries sorted from longest prefix (/32) to shortest (/0)
  so lowest matching index wins in 1 cycle with 0 BSRAM cost.
- IPv6: 16-entry priority TCAM matching the upper 64-bit network prefix
  (``dst_ip_v6[127:64]``) with arbitrary prefix length /0../64 + 4-bit VRF.

Route Actions:
  0 (ROUTE_FWD_NH)    : forward via ``nexthop_id[5:0]``
  1 (ROUTE_LOCAL_CPU) : punt to CPU (``PUNT_LOCAL_CPU``)
  2 (ROUTE_DROP)      : drop frame

Table Command Formats (eth_xgmac domain):
- IPv4 write (table_id = 0x2, addr = idx 0..31):
    data0 : IPv4 prefix (32-bit host-order, e.g. 0xC0A80100 for 192.168.1.0)
    data1 : IPv4 mask   (32-bit, e.g. 0xFFFFFF00 for /24, 0x00000000 for /0)
    data2 : valid[0] | action[2:1] | vrf[7:4] | nexthop_id[13:8]
- IPv6 write (table_id = 0x3, addr = idx 0..15):
    data0 : IPv6 dst[127:96] prefix (32-bit)
    data1 : IPv6 dst[95:64]  prefix (32-bit)
    data2 : valid[0] | action[2:1] | vrf[7:4] | nexthop_id[13:8] | prefix_len[22:16] (0..64;
            larger values install the entry as invalid)
"""
from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.priority import priority_select

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_IPV4,
    L3_IPV6,
)

ROUTE_FWD_NH = 0
ROUTE_LOCAL_CPU = 1
ROUTE_DROP = 2


def _prefix_len_to_mask64(plen):
    """Map 7-bit prefix length (0..64) to a 64-bit MSB-first bitmask."""
    mask = Signal(64)
    cases = {0: mask.eq(0)}
    for n in range(1, 65):
        val = ((1 << n) - 1) << (64 - n)
        cases[n] = mask.eq(val)
    return mask, cases


class L3RouteTable(LiteXModule):
    """IPv4 (32-entry) + IPv6 (16-entry) priority LPM TCAM, 3-cycle pipelined lookup."""

    def __init__(self, n_v4=32, n_v6=16, n_pipes=2):
        # IPv4 write port
        self.v4_wr_en = Signal()
        self.v4_wr_idx = Signal(max=n_v4)
        self.v4_wr_prefix = Signal(32)
        self.v4_wr_mask = Signal(32)
        self.v4_wr_meta = Signal(32)

        # IPv6 write port
        self.v6_wr_en = Signal()
        self.v6_wr_idx = Signal(max=n_v6)
        self.v6_wr_prefix_hi = Signal(32)
        self.v6_wr_prefix_lo = Signal(32)
        self.v6_wr_meta = Signal(32)

        # Precompute 64-bit mask from prefix_len on write (keeps lookup 0-LUT-overhead!)
        v6_wr_mask, v6_mask_cases = _prefix_len_to_mask64(self.v6_wr_meta[16:23])
        self.comb += Case(self.v6_wr_meta[16:23], v6_mask_cases)

        # IPv4 TCAM storage
        v4_valid = [Signal() for _ in range(n_v4)]
        v4_pfx = [Signal(32) for _ in range(n_v4)]
        v4_msk = [Signal(32) for _ in range(n_v4)]
        v4_vrf = [Signal(4) for _ in range(n_v4)]
        v4_act = [Signal(2) for _ in range(n_v4)]
        v4_nh = [Signal(6) for _ in range(n_v4)]

        for i in range(n_v4):
            self.sync += [
                If(self.v4_wr_en & (self.v4_wr_idx == i),
                    v4_valid[i].eq(self.v4_wr_meta[0]),
                    v4_act[i].eq(self.v4_wr_meta[1:3]),
                    v4_vrf[i].eq(self.v4_wr_meta[4:8]),
                    v4_nh[i].eq(self.v4_wr_meta[8:14]),
                    v4_pfx[i].eq(self.v4_wr_prefix & self.v4_wr_mask),
                    v4_msk[i].eq(self.v4_wr_mask),
                ),
            ]

        # IPv6 /0../64 TCAM storage
        v6_valid = [Signal() for _ in range(n_v6)]
        v6_pfx = [Signal(64) for _ in range(n_v6)]
        v6_msk = [Signal(64) for _ in range(n_v6)]
        v6_vrf = [Signal(4) for _ in range(n_v6)]
        v6_act = [Signal(2) for _ in range(n_v6)]
        v6_nh = [Signal(6) for _ in range(n_v6)]

        for i in range(n_v6):
            self.sync += [
                If(self.v6_wr_en & (self.v6_wr_idx == i),
                    # prefix_len > 64 is unsupported (would alias /0): install as invalid
                    v6_valid[i].eq(self.v6_wr_meta[0] & (self.v6_wr_meta[16:23] <= 64)),
                    v6_act[i].eq(self.v6_wr_meta[1:3]),
                    v6_vrf[i].eq(self.v6_wr_meta[4:8]),
                    v6_nh[i].eq(self.v6_wr_meta[8:14]),
                    v6_pfx[i].eq(Cat(self.v6_wr_prefix_lo, self.v6_wr_prefix_hi) & v6_wr_mask),
                    v6_msk[i].eq(v6_wr_mask),
                ),
            ]

        # Lookup ports. Three stages: the request is registered (so its wide fan-out to
        # every row starts from a flop), the next cycle registers the per-entry match
        # vectors (masked compares), and the last does the lowest-index priority select.
        # The result outputs are valid two cycles after the request inputs.
        self.LATENCY = 2
        self.lookups = []
        for _ in range(n_pipes):
            lk = Record([
                ('l3_type', 3),
                ('vrf_id', 4),
                ('dst_ip_v4', 32),
                ('dst_ip_v6_hi64', 64),
                ('hit', 1),
                ('action', 2),
                ('nexthop_id', 6),
            ])
            self.lookups.append(lk)

            q_lt = Signal(3)
            q_vrf = Signal(4)
            q_v4 = Signal(32)
            q_v6 = Signal(64)
            self.sync += [
                q_lt.eq(lk.l3_type),
                q_vrf.eq(lk.vrf_id),
                q_v4.eq(lk.dst_ip_v4),
                q_v6.eq(lk.dst_ip_v6_hi64),
            ]
            m4 = Signal(n_v4)
            m6 = Signal(n_v6)
            lt = Signal(3)
            # Cycle 0 captures the matches of the rows as they are before any write on the
            # same edge. A row rewritten on that edge must still answer with its old
            # action/nexthop in cycle 1 (masking it would expose a lower-priority route),
            # so the old payload is snapshotted with a one-hot marker of the written row.
            v4_pay = [Cat(v4_act[i], v4_nh[i]) for i in range(n_v4)]
            v6_pay = [Cat(v6_act[i], v6_nh[i]) for i in range(n_v6)]
            v4_wr_oh = Signal(n_v4)
            v6_wr_oh = Signal(n_v6)
            v4_old = Signal(8)
            v6_old = Signal(8)
            self.sync += [
                m4.eq(Cat(*[v4_valid[i] & (v4_vrf[i] == q_vrf) & ((q_v4 & v4_msk[i]) == v4_pfx[i])
                            for i in range(n_v4)])),
                m6.eq(Cat(*[v6_valid[i] & (v6_vrf[i] == q_vrf) & ((q_v6 & v6_msk[i]) == v6_pfx[i])
                            for i in range(n_v6)])),
                lt.eq(q_lt),
                v4_wr_oh.eq(Cat(*[self.v4_wr_en & (self.v4_wr_idx == i) for i in range(n_v4)])),
                v6_wr_oh.eq(Cat(*[self.v6_wr_en & (self.v6_wr_idx == i) for i in range(n_v6)])),
                v4_old.eq(Array(v4_pay)[self.v4_wr_idx]),
                v6_old.eq(Array(v6_pay)[self.v6_wr_idx]),
            ]

            # IPv4 / IPv6 priority encoders (lowest matching index wins)
            v4_hit, v4_sel = priority_select([m4[i] for i in range(n_v4)],
                                             [Mux(v4_wr_oh[i], v4_old, v4_pay[i]) for i in range(n_v4)])
            v6_hit, v6_sel = priority_select([m6[i] for i in range(n_v6)],
                                             [Mux(v6_wr_oh[i], v6_old, v6_pay[i]) for i in range(n_v6)])
            v4_a, v4_n = v4_sel[0:2], v4_sel[2:8]
            v6_a, v6_n = v6_sel[0:2], v6_sel[2:8]

            self.comb += [
                If(lt == L3_IPV4,
                    lk.hit.eq(v4_hit),
                    lk.action.eq(v4_a),
                    lk.nexthop_id.eq(v4_n),
                ).Elif(lt == L3_IPV6,
                    lk.hit.eq(v6_hit),
                    lk.action.eq(v6_a),
                    lk.nexthop_id.eq(v6_n),
                ).Else(
                    lk.hit.eq(0),
                    lk.action.eq(0),
                    lk.nexthop_id.eq(0),
                ),
            ]
