"""Phase 2 Adjacency / Nexthop Table (78.125 MHz, eth_xgmac domain).

Stores up to 64 L3 adjacency entries (ARP/ND resolved next-hops):
  - valid (1b)
  - out_port (1b: 0=SFP0, 1=SFP1)
  - vlan_op (2b: 0=NONE, 1=POP, 2=PUSH, 3=SWAP)
  - out_vlan (12b)
  - mtu (12b)
  - dmac (48b, little-endian wire byte order)
  - smac (48b, little-endian wire byte order)

Total width = 124 bits x 64 entries = 7,936 bits (~4 SDPB per read port, or
implemented cleanly as two mirrored 64x128 BSRAMs so Ingress Pipe 0/1 and
Egress Rewriter 0/1 read concurrently without contention).

Table Command Format (table_id = 0x4, addr = nexthop_id 0..63):
  data0 : dmac[31:0]
  data1 : dmac[47:32] | (smac[15:0] << 16)
  data2 : smac[47:16]
  data3 : valid[0] | (out_port[1] << 1) | (vlan_op[3:2] << 2)
          | (out_vlan[15:4] << 4) | (mtu[27:16] << 16)
          | (encap[28] << 28) | (template[31:29] << 29)

An encap adjacency (encap = 1) routes into a tunnel: the frame is encapsulated
with TunnelEngine template ``template`` and recirculated, so out_port, VLAN and
the MACs are unused; mtu is the tunnel's (inner) MTU.

Update rule: the ingress fields (port/VLAN/MTU) are resolved when a frame is
classified, but DMAC/SMAC are read at egress, so frames already queued see a
slot's new MACs. Rewriting the MACs of the same adjacency (e.g. ARP refresh) is
safe. To repoint an index to a different adjacency, install the new adjacency in
a free index, repoint the routes, then use the RouterTop drain fence
(FENCE0/FENCE1 at 0x30/0x34): sample `enqueued` after the last route write
completes and wait until `retired` has reached it on both pipes before reusing
the old index. A stalled egress keeps the fence open, which is the safe outcome.
"""
from functools import reduce
from operator import or_

from migen import *
from litex.gen import LiteXModule


def nexthop_entry_layout():
    return [
        ('valid', 1),
        ('out_port', 1),
        ('vlan_op', 2),
        ('out_vlan', 12),
        ('mtu', 12),
        ('dmac', 48),
        ('smac', 48),
    ]


class NexthopTable(LiteXModule):
    """64-entry adjacency table with independent ingress (meta) & egress (MAC) reads."""

    def __init__(self, n_entries=64):
        addr_bits = (n_entries - 1).bit_length()

        # Write port (eth_xgmac domain, from APB table CDC)
        self.wr_en = Signal()
        self.wr_idx = Signal(addr_bits)
        self.wr_data0 = Signal(32)
        self.wr_data1 = Signal(32)
        self.wr_data2 = Signal(32)
        self.wr_data3 = Signal(32)

        # Writes are registered once more here (WR_LATENCY) into copies that synthesis
        # may not merge with the other tables' identical write registers: merged, the
        # shared copy sat far from this table and its index compare (which gates the
        # BSRAM read enable) became a cross-chip path.
        self.WR_LATENCY = 1
        wr_en = Signal()
        wr_idx = Signal(addr_bits)
        wr_data0, wr_data1, wr_data2, wr_data3 = (Signal(32) for _ in range(4))
        for r in (wr_en, wr_idx):
            r.attr.add(('syn_preserve', 1))
        self.sync += [
            wr_en.eq(self.wr_en), wr_idx.eq(self.wr_idx),
            wr_data0.eq(self.wr_data0), wr_data1.eq(self.wr_data1),
            wr_data2.eq(self.wr_data2), wr_data3.eq(self.wr_data3),
        ]

        def _eq(a, b):
            # equality as a LUT tree (XOR + OR-reduce), not an ALU carry chain
            x = a ^ b
            return ~reduce(or_, [x[k] for k in range(len(x))])

        # Gowin BSRAM does not define the read data when the same address is written on
        # the same edge from the other port, and UG300 prohibits that access outright.
        # Every read below therefore skips the physical read on a collision (re = 0) and
        # returns the complete word being written instead, so a lookup sees either the
        # whole old entry (write on a later edge) or the whole new one. The read index
        # comes from registered packet-buffer metadata, so this compare is short. BSRAM contents also survive an eth_xgmac reset, so validity lives in a
        # reset-cleared bitmap that is sampled together with the RAM word.
        wr_dmac = Cat(wr_data0, wr_data1[0:16])
        wr_smac = Cat(wr_data1[16:32], wr_data2)
        wr_mac_word = Cat(wr_dmac, wr_smac)
        wr_meta_word = wr_data3

        valid_bits = Signal(n_entries)
        self.sync += If(wr_en,
            valid_bits.eq((valid_bits & ~(1 << wr_idx)) | (wr_data3[0] << wr_idx)))

        def bsram_read(name, width, wr_word, idx):
            mem = Memory(width, n_entries, name=name)
            wr = mem.get_port(write_capable=True)
            rd = mem.get_port(has_re=True)
            self.specials += mem, wr, rd
            collide = Signal()
            bypass = Signal()
            wr_word_q = Signal(width)
            out = Signal(width)
            self.comb += [
                wr.adr.eq(wr_idx),
                wr.dat_w.eq(wr_word),
                wr.we.eq(wr_en),
                collide.eq(wr_en & _eq(wr_idx, idx)),
                rd.adr.eq(idx),
                rd.re.eq(~collide),
                out.eq(Mux(bypass, wr_word_q, rd.dat_r)),
            ]
            self.sync += [bypass.eq(collide), wr_word_q.eq(wr_word)]
            return out

        # 2 Ingress metadata lookup ports (Pipe 0 & Pipe 1, 1-cycle synchronous read).
        # 32 bits x 64 per pipe in BSRAM: the policy pipeline presents idx at S2 and uses
        # the result at S2b, which is exactly the read latency.
        self.ingress = []
        for i in range(2):
            lk = Record([
                ('idx', addr_bits),
                ('valid', 1),
                ('out_port', 1),
                ('vlan_op', 2),
                ('out_vlan', 12),
                ('mtu', 12),
                ('encap', 1),
                ('template', 3),
            ])
            self.ingress.append(lk)
            meta = bsram_read(f'rtr_nh_meta{i}', 32, wr_meta_word, lk.idx)
            valid_q = Signal()
            self.sync += valid_q.eq(Mux(wr_en & _eq(wr_idx, lk.idx),
                                        wr_data3[0], (valid_bits >> lk.idx)[0]))
            self.comb += [
                Cat(lk.out_port, lk.vlan_op, lk.out_vlan, lk.mtu, lk.encap, lk.template).eq(meta[1:32]),
                lk.valid.eq(valid_q),
            ]

        # 2 Egress MAC lookup ports (Rewriter 0 & Rewriter 1, 1-cycle synchronous read).
        # Each egress arbiter has 2 sources; every source has its own MAC copy read at
        # that source's head-frame nexthop id (idx0/idx1, straight from the packet
        # buffer meta), and the arbiter's choice for this read (sel, the grant or the
        # round-robin lookahead) is registered and picks the copy after the BSRAM. The
        # arbitration decision thus never reaches a BSRAM address/enable pin.
        self.egress = []
        for i in range(2):
            eg = Record([
                ('idx0', addr_bits),
                ('idx1', addr_bits),
                ('sel', 1),
                ('dmac', 48),
                ('smac', 48),
            ])
            self.egress.append(eg)
            macs = [bsram_read(f'rtr_nh_mac{i}_{src}', 96, wr_mac_word, idx)
                    for src, idx in enumerate((eg.idx0, eg.idx1))]
            sel_q = Signal()
            mac = Signal(96)
            self.sync += sel_q.eq(eg.sel)
            self.comb += [
                mac.eq(Mux(sel_q, macs[1], macs[0])),
                eg.dmac.eq(mac[0:48]),
                eg.smac.eq(mac[48:96]),
            ]
