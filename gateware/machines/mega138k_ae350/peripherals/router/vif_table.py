"""Phase 2 Ingress Virtual Interface (VIF) Table (78.125 MHz, eth_xgmac domain).

Maps ``(in_port, has_vlan, vlan_id)`` -> ``(hit, vif_id, vrf_id, l3_en, mtu)``
for up to 16 active VLAN/port interfaces using a 0-BSRAM priority CAM so both
Pipe 0 and Pipe 1 look up concurrently in 1 cycle with zero BSRAM cost.

Table Command Format (table_id = 0x1, addr = entry index 0..15):
  data0[0]     : valid
  data0[1]     : port (0=SFP0, 1=SFP1)
  data0[2]     : match_vlan (1=tagged frame matching vid, 0=untagged frame)
  data0[15:4]  : vlan_id (12-bit)
  data0[23:16] : vif_id (8-bit)
  data0[27:24] : vrf_id (4-bit)
  data0[28]    : l3_en (1=enable L3 routing on this VIF)
  data1[11:0]  : mtu (12-bit, default 1518)
"""
from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.priority import priority_select


class VIFTable(LiteXModule):
    """Dual-port-readable 16-entry VIF CAM (0 BSRAM, combinational 2-pipe lookup)."""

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

        # Storage arrays (compact FF CAM: 16 x ~42 bits = ~672 FFs, 0 BSRAM)
        e_valid = [Signal() for _ in range(n_entries)]
        e_port = [Signal() for _ in range(n_entries)]
        e_m_vlan = [Signal() for _ in range(n_entries)]
        e_vid = [Signal(12) for _ in range(n_entries)]
        e_vif = [Signal(8) for _ in range(n_entries)]
        e_vrf = [Signal(4) for _ in range(n_entries)]
        e_l3_en = [Signal() for _ in range(n_entries)]
        e_mtu = [Signal(12) for _ in range(n_entries)]

        for i in range(n_entries):
            self.sync += [
                If(self.wr_en & (self.wr_idx == i),
                    e_valid[i].eq(self.wr_data0[0]),
                    e_port[i].eq(self.wr_data0[1]),
                    e_m_vlan[i].eq(self.wr_data0[2]),
                    e_vid[i].eq(self.wr_data0[4:16]),
                    e_vif[i].eq(self.wr_data0[16:24]),
                    e_vrf[i].eq(self.wr_data0[24:28]),
                    e_l3_en[i].eq(self.wr_data0[28]),
                    e_mtu[i].eq(self.wr_data1[0:12]),
                ),
            ]

        # Dual independent lookup ports (Pipe 0 and Pipe 1)
        self.lookups = []
        for _ in range(n_pipes):
            lk = Record([
                ('port', 1),
                ('has_vlan', 1),
                ('vlan_id', 12),
                ('hit', 1),
                ('vif_id', 8),
                ('vrf_id', 4),
                ('l3_en', 1),
                ('mtu', 12),
            ])
            self.lookups.append(lk)

            matches = [
                e_valid[i]
                & (e_port[i] == lk.port)
                & (e_m_vlan[i] == lk.has_vlan)
                & (~e_m_vlan[i] | (e_vid[i] == lk.vlan_id))
                for i in range(n_entries)
            ]
            hit_expr, sel = priority_select(
                matches, [Cat(e_vif[i], e_vrf[i], e_l3_en[i], e_mtu[i]) for i in range(n_entries)])
            vif_expr = Mux(hit_expr, sel[0:8], 0)
            vrf_expr = Mux(hit_expr, sel[8:12], 0)
            l3_expr = hit_expr & sel[12]
            mtu_expr = Mux(hit_expr, sel[13:25], 1518)
            self.comb += [
                lk.hit.eq(hit_expr),
                lk.vif_id.eq(vif_expr),
                lk.vrf_id.eq(vrf_expr),
                lk.l3_en.eq(l3_expr),
                lk.mtu.eq(mtu_expr),
            ]
