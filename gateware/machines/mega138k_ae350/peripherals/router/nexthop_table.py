"""Adjacency / Nexthop Table (78.125 MHz, eth_xgmac domain).

Stores up to 256 L3 adjacency entries (ARP/ND resolved next-hops):
  - valid (1b)
  - out_vif (4b): output interface, an entry index of the VIF table. The output
    port, tag state and VID, L3 MTU and (tunnel VIFs) encapsulation template all
    come from that VIF entry.
  - dmac (48b, little-endian wire byte order)
  - smac (48b, little-endian wire byte order)

The MACs are read at egress from two 96-bit BSRAM copies per egress rewriter;
valid/out_vif at classification from a 32-bit BSRAM per pipe.

Table Command Format (table_id = 0x4, addr = nexthop_id 0..255):
  data0 : dmac[31:0]
  data1 : dmac[47:32] | (smac[15:0] << 16)
  data2 : smac[47:16]
  data3 : valid[0] | (out_vif[4:1] << 1); bits [31:5] must be 0

Update rule: valid/out_vif and the output VIF (port, VLAN, MTU) are resolved when a frame is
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
        ('out_vif', 4),
        ('dmac', 48),
        ('smac', 48),
    ]


class NexthopTable(LiteXModule):
    """256-entry adjacency table with independent ingress (meta) & egress (MAC) reads.

    BSRAM contents survive reset: software clears every entry (valid = 0) before
    enabling L3 forwarding, as it does for the hash LPM tables."""

    def __init__(self, n_entries=256, n_ingress=2):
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
        # comes from registered packet-buffer metadata, so this compare is short.
        wr_dmac = Cat(wr_data0, wr_data1[0:16])
        wr_smac = Cat(wr_data1[16:32], wr_data2)
        wr_mac_word = Cat(wr_dmac, wr_smac)
        wr_meta_word = wr_data3

        def bsram_port(name, width, wr_word, idx):
            # one BSRAM copy; returns its raw read data and this cycle's collision
            mem = Memory(width, n_entries, name=name)
            wr = mem.get_port(write_capable=True)
            rd = mem.get_port(has_re=True)
            self.specials += mem, wr, rd
            collide = Signal()
            self.comb += [
                wr.adr.eq(wr_idx),
                wr.dat_w.eq(wr_word),
                wr.we.eq(wr_en),
                collide.eq(wr_en & _eq(wr_idx, idx)),
                rd.adr.eq(idx),
                rd.re.eq(~collide),
            ]
            return rd.dat_r, collide

        def bsram_read(name, width, wr_word, idx):
            dat_r, collide = bsram_port(name, width, wr_word, idx)
            bypass = Signal()
            wr_word_q = Signal(width)
            out = Signal(width)
            self.comb += out.eq(Mux(bypass, wr_word_q, dat_r))
            self.sync += [bypass.eq(collide), wr_word_q.eq(wr_word)]
            return out

        # Ingress metadata lookup ports (one per policy pipeline, 1-cycle synchronous read).
        # 32 bits x 64 per pipe in BSRAM: the policy pipeline presents idx at S2 and uses
        # the result at S2b, which is exactly the read latency.
        self.ingress = []
        for i in range(n_ingress):
            lk = Record([
                ('idx', addr_bits),
                ('valid', 1),
                ('out_vif', 4),
            ])
            self.ingress.append(lk)
            meta = bsram_read(f'rtr_nh_meta{i}', 32, wr_meta_word, lk.idx)
            self.comb += [
                lk.out_vif.eq(meta[1:5]),
                lk.valid.eq(meta[0]),
            ]

        # 2 Egress MAC lookup ports (Rewriter 0 & Rewriter 1, 1-cycle synchronous read).
        # Each egress arbiter has 2 sources; every source has its own MAC copy read at
        # that source's head-frame nexthop id (idx0/idx1, straight from the packet
        # buffer meta), and the arbiter's choice for this read (sel, the grant or the
        # round-robin lookahead) is registered and picks the copy after the BSRAM. The
        # arbitration decision thus never reaches a BSRAM address/enable pin.
        #
        # The collision bypass is folded into that registered choice: use_wq is the
        # selected copy's collision, registered on the same edge as sel_q, so
        #   Mux(use_wq, wr_word_q, Mux(sel_q, dat_r1, dat_r0))
        # equals Mux(sel_q, Mux(bypass1, wq, dat_r1), Mux(bypass0, wq, dat_r0)) on every
        # cycle (both copies latch the same wr_word_q). Each output bit is then one
        # 5-input mux of flops and BSRAM outputs, with no shared select decode LUT in
        # front of all 96 bits. sel_q/use_wq are kept as preserved copies, one pair per
        # 24 output bits, so each select net reaches only its own group of muxes.
        self.EGRESS_SEL_GROUP = 24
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
            (dat_r0, collide0), (dat_r1, collide1) = [
                bsram_port(f'rtr_nh_mac{i}_{src}', 96, wr_mac_word, idx)
                for src, idx in enumerate((eg.idx0, eg.idx1))]
            wr_word_q = Signal(96)
            mac = Signal(96)
            self.sync += wr_word_q.eq(wr_mac_word)
            for lo in range(0, 96, self.EGRESS_SEL_GROUP):
                hi = lo + self.EGRESS_SEL_GROUP
                sel_q = Signal(name=f'eg{i}_sel_q_{lo}')
                use_wq = Signal(name=f'eg{i}_use_wq_{lo}')
                for r in (sel_q, use_wq):
                    r.attr.add(('syn_preserve', 1))
                self.sync += [
                    sel_q.eq(eg.sel),
                    use_wq.eq(Mux(eg.sel, collide1, collide0)),
                ]
                self.comb += mac[lo:hi].eq(Mux(use_wq, wr_word_q[lo:hi],
                                               Mux(sel_q, dat_r1[lo:hi], dat_r0[lo:hi])))
            self.comb += [
                eg.dmac.eq(mac[0:48]),
                eg.smac.eq(mac[48:96]),
            ]
