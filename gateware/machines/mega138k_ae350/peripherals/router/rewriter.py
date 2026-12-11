"""128-bit Egress Packet Rewriter (78.125 MHz, eth_xgmac domain).

Supports wire-speed (1 beat/cycle) packet header modifications:
- Pass-through (``rw_op == 0``): 1-cycle registered pass-through, zero bubble.
- L2 MAC rewrite (``rw_op[0]``): replaces DMAC (bytes 0..5) and SMAC (bytes 6..11).
- IPv4 TTL-1 + RFC 1624 incremental header checksum update (``rw_op[1]`` & IPv4).
- IPv6 HopLimit-1 (``rw_op[1]`` & IPv6).
- 802.1Q VLAN VID swap (``rw_op[2]`` & ``vlan_op == VLAN_OP_SWAP``).

Note: VLAN push/pop (+4/-4 byte stream shift) is cleanly extensible in Phase 2
without changing the external interface.
"""
from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_IPV4,
    L3_IPV6,
    VLAN_OP_SWAP,
    packet_meta_layout,
)


class PacketRewriter(LiteXModule):
    """1-cycle pipelined 128-bit egress header rewriter."""

    def __init__(self):
        self.sink = stream.Endpoint(mac128_layout())
        self.meta = Record(packet_meta_layout())
        # Rewrite MACs (supplied by Nexthop table in Phase 2+; tie to 0 when rw_op[0]=0)
        self.new_dmac = Signal(48)
        self.new_smac = Signal(48)

        self.source = stream.Endpoint(mac128_layout())

        # Track beat index within current frame (0, 1, 2+)
        beat = Signal(2)
        fire = Signal()
        self.comb += [
            self.sink.ready.eq(~self.source.valid | self.source.ready),
            fire.eq(self.sink.valid & self.sink.ready),
        ]

        # Extract 16 bytes of incoming beat as mutable list of 8-bit expressions
        in_bytes = [self.sink.data[8 * i:8 * (i + 1)] for i in range(16)]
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

        do_mac = self.meta.rw_op[0]
        do_ttl = self.meta.rw_op[1]
        do_vlan_swap = self.meta.rw_op[2] & (self.meta.vlan_op == VLAN_OP_SWAP) & self.meta.has_vlan

        # Default: pass through unchanged
        for i in range(16):
            self.comb += mod_bytes[i].eq(in_bytes[i])

        # Beat 0 modifications: DMAC (0..5), SMAC (6..11), VLAN VID swap (14..15)
        self.comb += If(beat == 0,
            If(do_mac,
                *[mod_bytes[i].eq(self.new_dmac[8 * i:8 * (i + 1)]) for i in range(6)],
                *[mod_bytes[6 + i].eq(self.new_smac[8 * i:8 * (i + 1)]) for i in range(6)],
            ),
            If(do_vlan_swap,
                # Byte 14: PCP[7:5] | DEI[4] | VID[11:8]; Byte 15: VID[7:0]
                mod_bytes[14].eq(Cat(self.meta.out_vlan[8:12], in_bytes[14][4:8])),
                mod_bytes[15].eq(self.meta.out_vlan[0:8]),
            ),
        )

        # Beat 1 modifications: IPv4 TTL-1 + checksum, IPv6 HopLimit-1
        self.comb += If((beat == 1) & do_ttl,
            If(~self.meta.has_vlan & (self.meta.l3_type == L3_IPV4),
                # TTL @ byte 22 (off 6), Checksum @ bytes 24..25 (off 8..9)
                mod_bytes[6].eq(in_bytes[6] - 1),
                mod_bytes[8].eq(untag_csum_out[8:16]),
                mod_bytes[9].eq(untag_csum_out[0:8]),
            ).Elif(self.meta.has_vlan & (self.meta.l3_type == L3_IPV4),
                # TTL @ byte 26 (off 10), Checksum @ bytes 28..29 (off 12..13)
                mod_bytes[10].eq(in_bytes[10] - 1),
                mod_bytes[12].eq(tag_csum_out[8:16]),
                mod_bytes[13].eq(tag_csum_out[0:8]),
            ).Elif(~self.meta.has_vlan & (self.meta.l3_type == L3_IPV6),
                # HopLimit @ byte 21 (off 5)
                mod_bytes[5].eq(in_bytes[5] - 1),
            ).Elif(self.meta.has_vlan & (self.meta.l3_type == L3_IPV6),
                # HopLimit @ byte 25 (off 9)
                mod_bytes[9].eq(in_bytes[9] - 1),
            ),
        )

        self.sync += [
            If(self.source.ready,
                self.source.valid.eq(0),
            ),
            If(fire,
                self.source.valid.eq(1),
                self.source.data.eq(Cat(*mod_bytes)),
                self.source.keep.eq(self.sink.keep),
                self.source.first.eq(self.sink.first),
                self.source.last.eq(self.sink.last),
                self.source.error.eq(self.sink.error),
                If(self.sink.last,
                    beat.eq(0),
                ).Elif(beat < 2,
                    beat.eq(beat + 1),
                ),
            ),
        ]
