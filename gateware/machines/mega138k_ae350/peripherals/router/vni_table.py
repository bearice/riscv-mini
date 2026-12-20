"""VXLAN VNI table: (outer VRF, VNI) -> tunnel local id (78.125 MHz, eth_xgmac domain).

16-entry flip-flop CAM (0 BSRAM), one lookup port per pipe. The match vector is
registered from the lookup inputs of the previous cycle; the priority select of
the result is combinational from that register (``LATENCY`` = 1).

Table Command Format (table_id = 0x6, addr = entry index 0..15):
  data0[0]     : valid
  data0[7:4]   : outer vrf_id
  data0[11:8]  : tun_id (selects the tunnel VIF: VIF entry port=3, vlan_id=tun_id)
  data1[23:0]  : VNI
"""
from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.priority import priority_select


class VNITable(LiteXModule):
    LATENCY = 1
    WR_LATENCY = 1

    def __init__(self, n_entries=16, n_pipes=2):
        self.wr_en = Signal()
        self.wr_idx = Signal(max=n_entries)
        self.wr_data0 = Signal(32)
        self.wr_data1 = Signal(32)

        e_valid = [Signal() for _ in range(n_entries)]
        e_vrf = [Signal(4) for _ in range(n_entries)]
        e_tun = [Signal(4) for _ in range(n_entries)]
        e_vni = [Signal(24) for _ in range(n_entries)]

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
            self.sync += If(we[i],
                e_valid[i].eq(wq_d0[0]),
                e_vrf[i].eq(wq_d0[4:8]),
                e_tun[i].eq(wq_d0[8:12]),
                e_vni[i].eq(wq_d1[0:24]),
            )
        # A row rewritten on the edge that captures the match vector answers with its
        # old payload in the next cycle (as in VIFTable).
        wr_oh = Signal(n_entries)
        old_tun = Signal(4)
        self.sync += [wr_oh.eq(we), old_tun.eq(Array(e_tun)[wq_idx])]

        self.lookups = []
        for _ in range(n_pipes):
            lk = Record([('vrf', 4), ('vni', 24), ('hit', 1), ('tun_id', 4)])
            self.lookups.append(lk)
            matches = Signal(n_entries)
            self.sync += matches.eq(Cat(*[
                e_valid[i] & (e_vrf[i] == lk.vrf) & (e_vni[i] == lk.vni)
                for i in range(n_entries)
            ]))
            hit, sel = priority_select([matches[i] for i in range(n_entries)],
                                       [Mux(wr_oh[i], old_tun, e_tun[i]) for i in range(n_entries)])
            self.comb += [lk.hit.eq(hit), lk.tun_id.eq(Mux(hit, sel, 0))]
