"""IPIP/GRE tunnel table: (outer VRF, kind, remote address, GRE key) -> tunnel local id.

8-entry flip-flop CAM (0 BSRAM), one lookup port per pipe, eth_xgmac domain.
The address/kind/key part of the match vector is registered straight from the
parser outputs (``src``/``v6``/``gre``/``keyp``/``key``, same cycle as the
policy's S1a registers); the VRF from the VIF lookup is only known one cycle
later (``vrf``, an S1a register), so the second stage folds it in and registers
the priority-selected result: ``hit``/``tun_id`` are flops ``LATENCY`` = 2 cycles
after the parser fields.

The remote address is an IPv4 address, or an IPv6 address folded to 32 bits (XOR
of its four 32-bit words, PacketParser.tun_src). IPIP and GRE carry no
authentication, so matching the fold admits nothing a spoofed real source
address would not; software must not install two IPv6 tunnels whose folds
collide in the same (VRF, kind, key).

Table Command Format (table_id = 0x7, addr = entry 0..7):
  data0[0]     valid
  data0[1]     kind: 0 IPIP (protocol 4/41), 1 GRE
  data0[2]     outer IPv6
  data0[3]     GRE key present (must match the packet's K bit)
  data0[7:4]   outer vrf_id
  data0[11:8]  tun_id (VIF entry port=3, vlan_id=tun_id)
  data1        GRE key (compared when data0[3] is set)
  data2        remote (outer source) address, IPv6 folded
"""
from functools import reduce
from operator import or_

from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.priority import priority_select


def _eq(a, b):
    # equality as a LUT tree (XOR + OR-reduce), not an ALU carry chain
    x = a ^ b
    return ~reduce(or_, [x[k] for k in range(len(x))])


def fold_v6(addr16):
    """Software helper: 32-bit fold of a 16-byte IPv6 address."""
    a = int.from_bytes(addr16, 'big')
    return (a ^ (a >> 32) ^ (a >> 64) ^ (a >> 96)) & 0xFFFFFFFF


class TunnelCAM(LiteXModule):
    LATENCY = 2

    def __init__(self, n_entries=8, n_pipes=2):
        self.wr_en = Signal()
        self.wr_idx = Signal(max=n_entries)
        self.wr_data0 = Signal(32)
        self.wr_data1 = Signal(32)
        self.wr_data2 = Signal(32)

        e_valid = [Signal() for _ in range(n_entries)]
        e_gre = [Signal() for _ in range(n_entries)]
        e_v6 = [Signal() for _ in range(n_entries)]
        e_keyp = [Signal() for _ in range(n_entries)]
        e_vrf = [Signal(4) for _ in range(n_entries)]
        e_tun = [Signal(4) for _ in range(n_entries)]
        e_key = [Signal(32) for _ in range(n_entries)]
        e_src = [Signal(32) for _ in range(n_entries)]

        # registered write (WR_LATENCY 1)
        self.WR_LATENCY = 1
        we = Signal(n_entries)
        wq = Signal(96)
        self.sync += [
            we.eq(Cat(*[self.wr_en & (self.wr_idx == i) for i in range(n_entries)])),
            wq.eq(Cat(self.wr_data0, self.wr_data1, self.wr_data2)),
        ]
        for i in range(n_entries):
            self.sync += If(we[i],
                e_valid[i].eq(wq[0]),
                e_gre[i].eq(wq[1]),
                e_v6[i].eq(wq[2]),
                e_keyp[i].eq(wq[3]),
                e_vrf[i].eq(wq[4:8]),
                e_tun[i].eq(wq[8:12]),
                e_key[i].eq(wq[32:64]),
                e_src[i].eq(wq[64:96]),
            )

        self.lookups = []
        for _ in range(n_pipes):
            lk = Record([('src', 32), ('v6', 1), ('gre', 1), ('keyp', 1), ('key', 32),
                         ('vrf', 4), ('hit', 1), ('tun_id', 4)])
            self.lookups.append(lk)
            m1 = Signal(n_entries)
            self.sync += m1.eq(Cat(*[
                e_valid[i] & _eq(e_src[i], lk.src) & (e_v6[i] == lk.v6) & (e_gre[i] == lk.gre)
                & (e_keyp[i] == lk.keyp) & (~e_keyp[i] | _eq(e_key[i], lk.key))
                for i in range(n_entries)
            ]))
            hit, sel = priority_select([m1[i] & (e_vrf[i] == lk.vrf) for i in range(n_entries)], e_tun)
            self.sync += [lk.hit.eq(hit), lk.tun_id.eq(Mux(hit, sel, 0))]
