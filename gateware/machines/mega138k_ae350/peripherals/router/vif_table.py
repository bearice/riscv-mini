"""Virtual Interface (VIF) Table (78.125 MHz, eth_xgmac domain).

Up to 16 port/VLAN/tunnel interfaces held in flops (0 BSRAM). Each entry is used
in both directions:

- Ingress: a priority CAM maps ``(in_port, has_vlan, vlan_id)`` ->
  ``(hit, vif_id, vrf_id, l3_en)``; both pipes look up concurrently.
- Egress: a nexthop names its output interface by entry index (0..15). The entry's
  port, tag state, VID, L3 MTU and (tunnel VIFs) encapsulation template are read
  straight from the entry flops (``egress_fields``), so the frame leaves tagged
  with the VID exactly when the output interface is a tagged VIF.

Table Command Format (table_id = 0x1, addr = entry index 0..15):
  data0[0]     : valid
  data0[1]     : port[0]  (port 0=SFP0, 1=SFP1, 3=PORT_RECIRC tunnel)
  data0[2]     : match_vlan (1=tagged frame matching vid, 0=untagged frame)
  data0[3]     : port[1]
  For port 3 (recirculated tunnel inner frames) the lookup key is the frame's
  tun_id instead of its VLAN: program match_vlan=1 and vlan_id=tun_id.
  data0[15:4]  : vlan_id (12-bit)
  data0[23:16] : vif_id (8-bit)
  data0[27:24] : vrf_id (4-bit)
  data0[28]    : l3_en (1=enable L3 routing on this VIF)
  data1[13:0]  : egress L3 MTU (IP datagram length; larger routed frames punt)
  data1[18:16] : encapsulation template (port 3 tunnel VIFs; egress only)

An egress-only VIF (e.g. a second tunnel VIF using another template) still sits
in the CAM; give it a key no frame arrives with. Changing an entry that queued
frames may still be using as their output interface follows the nexthop rule:
install a new entry, repoint the nexthops, then wait for the drain fence.
"""
from functools import reduce
from operator import or_

from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.layout import LEN_BITS
from gateware.machines.mega138k_ae350.peripherals.router.priority import priority_select


def lut_eq(a, b):
    """``a == b`` as XOR + OR-reduce (a 1-bit expression).

    GowinSynthesis maps a variable-to-variable ``==`` to an ALU carry chain; this form
    stays a shallow LUT tree. Also used for the router's own-MAC compare (router_top).
    """
    x = a ^ b
    return ~reduce(or_, [x[k] for k in range(len(x))])


class VIFTable(LiteXModule):
    """Dual-port-readable 16-entry VIF CAM (0 BSRAM, 2-pipe lookup).

    The per-entry match vector is registered from the lookup inputs of the PREVIOUS
    cycle; the priority select of the result is combinational from that register.
    The caller must hold ``port``/``has_vlan``/``vlan_id`` for at least one cycle
    before it samples the result (the router's parser latches them on beat 0 and
    reads the result after the last beat, so this holds for frames of >= 2 beats).
    """

    def __init__(self, n_entries=16, n_pipes=2):
        # Write interface (eth_xgmac domain, driven by APB table CDC)
        self.wr_en = Signal()
        self.wr_idx = Signal(max=n_entries)
        self.wr_data0 = Signal(32)
        self.wr_data1 = Signal(32)

        # Router's own L2 MAC address (48-bit, little-endian byte order matching wire)
        self.my_mac_wr_en = Signal()
        self.my_mac_wr_lo = Signal(32)
        self.my_mac_wr_hi = Signal(16)
        self.my_mac = Signal(48)

        self.sync += [
            If(self.my_mac_wr_en,
                self.my_mac.eq(Cat(self.my_mac_wr_lo, self.my_mac_wr_hi)),
            ),
        ]

        # Storage arrays (16 x 47 bits of flops, 0 BSRAM)
        e_valid = [Signal() for _ in range(n_entries)]
        e_port = [Signal(2) for _ in range(n_entries)]
        e_m_vlan = [Signal() for _ in range(n_entries)]
        e_vid = [Signal(12) for _ in range(n_entries)]
        e_vif = [Signal(8) for _ in range(n_entries)]
        e_vrf = [Signal(4) for _ in range(n_entries)]
        e_l3_en = [Signal() for _ in range(n_entries)]
        e_mtu = [Signal(LEN_BITS) for _ in range(n_entries)]
        e_tmpl = [Signal(3) for _ in range(n_entries)]
        # Egress view of every entry (flops), indexed by the nexthop's out_vif
        self.egress_fields = [dict(valid=e_valid[i], port=e_port[i], tagged=e_m_vlan[i],
                                   vid=e_vid[i], mtu=e_mtu[i], tmpl=e_tmpl[i])
                              for i in range(n_entries)]

        # Writes are registered once before they land (WR_LATENCY, as in
        # L3RouteTable): the one-hot row enables and the data are flops, so the
        # snapshot below reads its old row through a flop-driven index.
        self.WR_LATENCY = 1
        we = Signal(n_entries)
        wq_idx = Signal(max=n_entries)
        wq_d0 = Signal(32)
        wq_d1 = Signal(32)
        self.sync += [
            we.eq(Cat(*[self.wr_en & (self.wr_idx == i) for i in range(n_entries)])),
            wq_idx.eq(self.wr_idx),
            wq_d0.eq(self.wr_data0),
            wq_d1.eq(self.wr_data1),
        ]
        for i in range(n_entries):
            self.sync += [
                If(we[i],
                    e_valid[i].eq(wq_d0[0]),
                    e_port[i].eq(Cat(wq_d0[1], wq_d0[3])),
                    e_m_vlan[i].eq(wq_d0[2]),
                    e_vid[i].eq(wq_d0[4:16]),
                    e_vif[i].eq(wq_d0[16:24]),
                    e_vrf[i].eq(wq_d0[24:28]),
                    e_l3_en[i].eq(wq_d0[28]),
                    e_mtu[i].eq(wq_d1[0:LEN_BITS]),
                    e_tmpl[i].eq(wq_d1[16:19]),
                ),
            ]

        # A row rewritten on the edge that captures the match vector must still answer
        # with its old payload in the next cycle, so the written row and its old payload
        # are snapshotted (as in L3RouteTable).
        pay = [Cat(e_vif[i], e_vrf[i], e_l3_en[i]) for i in range(n_entries)]
        wr_oh = Signal(n_entries)
        old_pay = Signal(13)
        self.sync += [
            wr_oh.eq(we),
            old_pay.eq(Array(pay)[wq_idx]),
        ]

        # Dual independent lookup ports (Pipe 0 and Pipe 1)
        self.lookups = []
        for _ in range(n_pipes):
            lk = Record([
                ('port', 2),
                ('has_vlan', 1),
                ('vlan_id', 12),
                ('hit', 1),
                ('vif_id', 8),
                ('vrf_id', 4),
                ('l3_en', 1),
            ])
            self.lookups.append(lk)

            # equalities as LUT trees (lut_eq), not ALU carry chains
            matches = Signal(n_entries)
            self.sync += matches.eq(Cat(*[
                e_valid[i]
                & lut_eq(e_port[i], lk.port)
                & lut_eq(e_m_vlan[i], lk.has_vlan)
                & (~e_m_vlan[i] | lut_eq(e_vid[i], lk.vlan_id))
                for i in range(n_entries)
            ]))
            hit_expr, sel = priority_select(
                [matches[i] for i in range(n_entries)],
                [Mux(wr_oh[i], old_pay, pay[i]) for i in range(n_entries)])
            vif_expr = Mux(hit_expr, sel[0:8], 0)
            vrf_expr = Mux(hit_expr, sel[8:12], 0)
            l3_expr = hit_expr & sel[12]
            self.comb += [
                lk.hit.eq(hit_expr),
                lk.vif_id.eq(vif_expr),
                lk.vrf_id.eq(vrf_expr),
                lk.l3_en.eq(l3_expr),
            ]
