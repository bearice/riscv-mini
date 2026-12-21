"""128-bit Egress Packet Rewriter (78.125 MHz, eth_xgmac domain).

Stage 1 (in place, 1 beat/cycle):
- Pass-through (``rw_op == 0``).
- L2 MAC rewrite (``rw_op[0]``): replaces DMAC (bytes 0..5) and SMAC (bytes 6..11).
- IPv4 TTL-1 + RFC 1624 incremental header checksum update (``rw_op[1]`` & IPv4).
- IPv6 HopLimit-1 (``rw_op[1]`` & IPv6).
- 802.1Q VID swap, PCP/DEI kept (``rw_op[2]`` & ``vlan_op == VLAN_OP_SWAP``).

Stage 2 (``VlanShifter``): 802.1Q push (insert 0x8100 + VID, PCP 0, at byte 12)
and pop (remove bytes 12..15), ``rw_op[2]`` & ``vlan_op`` PUSH / POP. Stage 1
works on the received layout (its offsets follow the ingress tag state), stage 2
then shifts the stream by 4 bytes.
"""
from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_IPV4,
    L3_IPV6,
    VLAN_OP_POP,
    VLAN_OP_PUSH,
    VLAN_OP_SWAP,
    packet_meta_layout,
)


def _keep_n(n):
    return (1 << n) - 1


class VlanShifter(LiteXModule):
    """802.1Q push/pop on a 128-bit beat stream (frames of >= 2 beats).

    ``push``/``pop``/``vid`` are sampled with the first beat of a frame. Non-last
    beats must have full keep; the last beat's keep is contiguous from byte 0.

    Push: out beat 0 = in0[0:12] ++ tag, beat k = in(k-1)[12:16] ++ in(k)[0:12]; a
    last beat of more than 12 bytes needs one extra output beat.
    Pop: out beat 0 = in0[0:12] ++ in1[0:4], beat k = in(k)[4:16] ++ in(k+1)[0:4], so
    each output beat waits for the next input beat; a last beat of more than 4
    bytes needs one extra output beat. An extra beat costs one input cycle.
    A 1-beat frame passes unchanged.

    The output is combinational from the input beat and the carry register (no
    output register): put a register stage after it. The extra beat's bytes are
    exactly the carry left by the last beat.
    """

    def __init__(self):
        self.sink = stream.Endpoint(mac128_layout())
        self.push = Signal()
        self.pop = Signal()
        self.vid = Signal(12)
        self.source = stream.Endpoint(mac128_layout())

        sk, so = self.sink, self.source
        d = sk.data
        op_push = Signal()
        op_pop = Signal()
        carry = Signal(96)          # push: [0:32] = previous beat's bytes 12..15; pop: bytes 4..15
        pend_first = Signal()       # pop: the next output beat is the frame's first
        flush = Signal()
        flush_keep = Signal(16)
        flush_err = Signal()
        err_acc = Signal()          # pop: error seen on the held beat

        # this beat's op (a 1-beat frame passes unchanged)
        push = Signal()
        pop = Signal()
        self.comb += [
            push.eq(Mux(sk.first, self.push & ~sk.last, op_push)),
            pop.eq(Mux(sk.first, self.pop & ~sk.last, op_pop)),
        ]
        tag = Cat(Constant(0x81, 8), Constant(0x00, 8), self.vid[8:12], Constant(0, 4), self.vid[0:8])
        # last beat byte count thresholds (keep is contiguous from byte 0)
        gt12 = sk.keep[12]
        gt4 = sk.keep[4]
        pop_hold = pop & sk.first   # pop's first beat produces no output
        fire = Signal()
        self.comb += [
            sk.ready.eq(~flush & (so.ready | pop_hold)),
            fire.eq(sk.valid & sk.ready),
        ]

        def out(data, keep, first, last, error):
            return [so.data.eq(data), so.keep.eq(keep), so.first.eq(first),
                    so.last.eq(last), so.error.eq(error)]

        self.comb += [
            If(flush,
                so.valid.eq(1),
                *out(Cat(carry, Constant(0, 32)), flush_keep, 0, 1, flush_err),
            ).Elif(push,
                so.valid.eq(sk.valid),
                If(sk.first,
                    *out(Cat(d[0:96], tag), 0xFFFF, 1, 0, sk.error),
                ).Elif(~sk.last | gt12,
                    *out(Cat(carry[0:32], d[0:96]), 0xFFFF, 0, 0, sk.error),
                ).Else(
                    *out(Cat(carry[0:32], d[0:96]), Cat(Constant(0xF, 4), sk.keep[0:12]), 0, 1, sk.error),
                ),
            ).Elif(pop,
                so.valid.eq(sk.valid & ~sk.first),
                If(~sk.last | gt4,
                    *out(Cat(carry, d[0:32]), 0xFFFF, pend_first, 0, err_acc | sk.error),
                ).Else(
                    *out(Cat(carry, d[0:32]), Cat(Constant(0xFFF, 12), sk.keep[0:4]),
                         pend_first, 1, err_acc | sk.error),
                ),
            ).Else(
                so.valid.eq(sk.valid),
                *out(d, sk.keep, sk.first, sk.last, sk.error),
            ),
        ]
        self.sync += [
            If(flush & so.ready, flush.eq(0)),
            If(fire,
                If(sk.first,
                    op_push.eq(push),
                    op_pop.eq(pop),
                ),
                If(push,
                    carry[0:32].eq(d[96:128]),
                    If(~sk.first & sk.last & gt12,
                        flush.eq(1),
                        flush_keep.eq(sk.keep[12:16]),
                        flush_err.eq(sk.error),
                    ),
                ).Elif(pop,
                    carry.eq(Mux(sk.first, d[0:96], d[32:128])),
                    pend_first.eq(sk.first),
                    err_acc.eq(sk.error),
                    If(~sk.first & sk.last & gt4,
                        flush.eq(1),
                        flush_keep.eq(sk.keep[4:16]),
                        flush_err.eq(sk.error),
                    ),
                ),
            ),
        ]


class PacketRewriter(LiteXModule):
    """128-bit egress header rewriter: in-place stage + VLAN push/pop shifter."""

    def __init__(self, vlan_shift=True, in_reg=None):
        """``vlan_shift=False`` keeps only stage 1 with its 1-cycle latency (no 802.1Q
        push/pop), for users that never shift (the tunnel engine's inner TTL rewrite).
        ``in_reg`` (default: same as ``vlan_shift``) registers the beat, the metadata
        fields and the new MACs before the rewrite logic, so the upstream arbiter and
        packet-buffer muxes do not chain into the checksum update."""
        if in_reg is None:
            in_reg = vlan_shift
        self.sink = stream.Endpoint(mac128_layout())
        self.meta = Record(packet_meta_layout())
        # Rewrite MACs (supplied by Nexthop table in Phase 2+; tie to 0 when rw_op[0]=0)
        self.new_dmac = Signal(48)
        self.new_smac = Signal(48)

        self.source = stream.Endpoint(mac128_layout())

        # Stage 1 output (registered) with the stage-2 op travelling in the payload.
        # s1 -> PipeReady -> shifter (combinational) -> PipeValid -> TX: the TX port's
        # ready (a mode mux over the TX FIFO) ends at the PipeValid and PipeReady flops
        # instead of running into the arbiter and packet buffers, and the TX FIFO write
        # comes straight from flops.
        s1_layout = mac128_layout() + [('push', 1), ('pop', 1), ('vid', 12)]
        s1 = stream.Endpoint(s1_layout)
        s1_push, s1_pop, s1_vid = s1.push, s1.pop, s1.vid
        if vlan_shift:
            self.submodules.in_pipe = in_pipe = stream.PipeReady(s1_layout)
            self.submodules.shifter = shifter = VlanShifter()
            self.submodules.out_pipe = out_pipe = stream.PipeValid(mac128_layout())
            self.comb += [
                s1.connect(in_pipe.sink),
                in_pipe.source.connect(shifter.sink, omit={'push', 'pop', 'vid'}),
                shifter.push.eq(in_pipe.source.push),
                shifter.pop.eq(in_pipe.source.pop),
                shifter.vid.eq(in_pipe.source.vid),
                shifter.source.connect(out_pipe.sink),
                out_pipe.source.connect(self.source),
            ]
        else:
            self.comb += s1.connect(self.source, omit={'push', 'pop', 'vid'})

        # Rewrite inputs: straight from the sink, or from an input register stage
        in_fields = [
            ('data', self.sink.data), ('keep', self.sink.keep), ('first', self.sink.first),
            ('last', self.sink.last), ('error', self.sink.error),
            ('rw_op', self.meta.rw_op), ('vlan_op', self.meta.vlan_op),
            ('has_vlan', self.meta.has_vlan), ('l3_type', self.meta.l3_type),
            ('out_vlan', self.meta.out_vlan), ('dmac', self.new_dmac), ('smac', self.new_smac),
        ]
        s1_free = Signal()
        fire = Signal()
        self.comb += s1_free.eq(~s1.valid | s1.ready)
        if in_reg:
            s0_valid = Signal()
            s0 = {n: Signal(len(v), name=f's0_{n}') for n, v in in_fields}
            self.comb += [
                self.sink.ready.eq(~s0_valid | s1_free),
                fire.eq(s0_valid & s1_free),
            ]
            self.sync += [
                If(s1_free, s0_valid.eq(0)),
                If(self.sink.valid & self.sink.ready,
                    s0_valid.eq(1),
                    *[s0[n].eq(v) for n, v in in_fields],
                ),
            ]
            inp = s0
        else:
            inp = dict(in_fields)
            self.comb += [
                self.sink.ready.eq(s1_free),
                fire.eq(self.sink.valid & s1_free),
            ]

        # Track beat index within current frame (0, 1, 2+)
        beat = Signal(2)

        # Extract 16 bytes of incoming beat as mutable list of 8-bit expressions
        in_bytes = [inp['data'][8 * i:8 * (i + 1)] for i in range(16)]
        mod_bytes = [Signal(8) for _ in range(16)]

        # Precompute RFC 1624 IPv4 checksum updates for untagged (bytes 24..25 -> off 8..9)
        # and tagged (bytes 28..29 -> off 12..13) on beat 1.
        untag_csum_in = Cat(in_bytes[9], in_bytes[8])  # BE16
        untag_sum = Signal(17)
        untag_csum_out = Signal(16)
        self.comb += [
            untag_sum.eq(untag_csum_in + 0x0100),
            untag_csum_out.eq(Mux(untag_sum[16] | (untag_sum[:16] == 0xFFFF),
                                  (untag_sum[:16] + 1) & 0xFFFF,
                                  untag_sum[:16])),
        ]

        tag_csum_in = Cat(in_bytes[13], in_bytes[12])  # BE16
        tag_sum = Signal(17)
        tag_csum_out = Signal(16)
        self.comb += [
            tag_sum.eq(tag_csum_in + 0x0100),
            tag_csum_out.eq(Mux(tag_sum[16] | (tag_sum[:16] == 0xFFFF),
                                (tag_sum[:16] + 1) & 0xFFFF,
                                tag_sum[:16])),
        ]

        do_mac = inp['rw_op'][0]
        do_ttl = inp['rw_op'][1]
        do_vlan_swap = inp['rw_op'][2] & (inp['vlan_op'] == VLAN_OP_SWAP) & inp['has_vlan']

        # Default: pass through unchanged
        for i in range(16):
            self.comb += mod_bytes[i].eq(in_bytes[i])

        # Beat 0 modifications: DMAC (0..5), SMAC (6..11), VLAN VID swap (14..15)
        self.comb += If(beat == 0,
            If(do_mac,
                *[mod_bytes[i].eq(inp['dmac'][8 * i:8 * (i + 1)]) for i in range(6)],
                *[mod_bytes[6 + i].eq(inp['smac'][8 * i:8 * (i + 1)]) for i in range(6)],
            ),
            If(do_vlan_swap,
                # Byte 14: PCP[7:5] | DEI[4] | VID[11:8]; Byte 15: VID[7:0]
                mod_bytes[14].eq(Cat(inp['out_vlan'][8:12], in_bytes[14][4:8])),
                mod_bytes[15].eq(inp['out_vlan'][0:8]),
            ),
        )

        # Beat 1 modifications: IPv4 TTL-1 + checksum, IPv6 HopLimit-1
        self.comb += If((beat == 1) & do_ttl,
            If(~inp['has_vlan'] & (inp['l3_type'] == L3_IPV4),
                # TTL @ byte 22 (off 6), Checksum @ bytes 24..25 (off 8..9)
                mod_bytes[6].eq(in_bytes[6] - 1),
                mod_bytes[8].eq(untag_csum_out[8:16]),
                mod_bytes[9].eq(untag_csum_out[0:8]),
            ).Elif(inp['has_vlan'] & (inp['l3_type'] == L3_IPV4),
                # TTL @ byte 26 (off 10), Checksum @ bytes 28..29 (off 12..13)
                mod_bytes[10].eq(in_bytes[10] - 1),
                mod_bytes[12].eq(tag_csum_out[8:16]),
                mod_bytes[13].eq(tag_csum_out[0:8]),
            ).Elif(~inp['has_vlan'] & (inp['l3_type'] == L3_IPV6),
                # HopLimit @ byte 21 (off 5)
                mod_bytes[5].eq(in_bytes[5] - 1),
            ).Elif(inp['has_vlan'] & (inp['l3_type'] == L3_IPV6),
                # HopLimit @ byte 25 (off 9)
                mod_bytes[9].eq(in_bytes[9] - 1),
            ),
        )

        vlan_en = inp['rw_op'][2]
        self.sync += [
            If(s1.ready,
                s1.valid.eq(0),
            ),
            If(fire,
                s1.valid.eq(1),
                s1.data.eq(Cat(*mod_bytes)),
                s1.keep.eq(inp['keep']),
                s1.first.eq(inp['first']),
                s1.last.eq(inp['last']),
                s1.error.eq(inp['error']),
                s1_push.eq(vlan_en & (inp['vlan_op'] == VLAN_OP_PUSH) & ~inp['has_vlan']),
                s1_pop.eq(vlan_en & (inp['vlan_op'] == VLAN_OP_POP) & inp['has_vlan']),
                s1_vid.eq(inp['out_vlan']),
                If(inp['last'],
                    beat.eq(0),
                ).Elif(beat < 2,
                    beat.eq(beat + 1),
                ),
            ),
        ]
