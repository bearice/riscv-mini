"""4-beat 128-bit Wire-Speed Packet Parser (78.125 MHz, eth_xgmac domain).

Snoops an incoming 128-bit ``mac128_layout()`` stream with zero stall and
emits a complete ``PacketMeta`` on the final beat (``last``) of every frame,
synchronized 1:1 with PacketBuffer frame commit.

Supports:
- Ethernet II & 802.1Q / 802.1ad single VLAN tag
- ARP (0x0806), IPv4 (0x0800), IPv6 (0x86DD)
- TCP (6), UDP (17), ICMP (1), ICMPv6 (58), GRE (47), IPIP (4), VXLAN (UDP 4789)
- 32-bit folded 5-tuple hash covering both IPv4 and IPv6
- Broadcast/multicast destination MAC detection (for L2/ARP punt policy)
"""
from functools import reduce
from operator import or_

from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_ARP,
    L3_IPV4,
    L3_IPV6,
    L3_OTHER,
    TUN_GRE,
    TUN_IPIP,
    TUN_NONE,
    TUN_VXLAN,
    packet_meta_layout,
)


def _be16(data, byte_off):
    """Read big-endian 16-bit integer at ``byte_off`` (0..14) inside 128-bit LE beat."""
    b0 = data[8 * byte_off:8 * (byte_off + 1)]
    b1 = data[8 * (byte_off + 1):8 * (byte_off + 2)]
    return Cat(b1, b0)


def _be32(data, byte_off):
    """Read big-endian 32-bit integer at ``byte_off`` (0..12) inside 128-bit LE beat."""
    b0 = data[8 * byte_off:8 * (byte_off + 1)]
    b1 = data[8 * (byte_off + 1):8 * (byte_off + 2)]
    b2 = data[8 * (byte_off + 2):8 * (byte_off + 3)]
    b3 = data[8 * (byte_off + 3):8 * (byte_off + 4)]
    return Cat(b3, b2, b1, b0)


class PacketParser(LiteXModule):
    """Snooping 4-beat 128-bit packet parser."""

    def __init__(self, port_id=0):
        # Snooped stream interface (valid/last/data/keep/ready)
        self.snoop_valid = Signal()
        self.snoop_ready = Signal()
        self.snoop_last = Signal()
        self.snoop_data = Signal(128)
        self.snoop_keep = Signal(16)
        self.in_port_override = Signal(2, reset=port_id)
        self.recirc_override = Signal(2, reset=0)

        # Registered 1-cycle-after-last output valid so ALL beat 0..3 fields
        # (including 60-64B frames ending on beat 3) are stably latched and
        # timing into PacketBuffer's meta FIFO is purely register-to-register.
        self.meta_valid = Signal()
        self.meta = Record(packet_meta_layout())
        self.dst_is_bcast = Signal()
        # Sideband fields kept outside PacketMeta to preserve 257-bit meta FIFO width:
        # - dst_mac: 48-bit DMAC in little-endian wire byte order (for my_mac L3 check)
        # - dst_ip_v6_hi64: upper 64-bit IPv6 destination prefix (for /0../64 LPM)
        self.dst_mac = Signal(48)
        self.dst_ip_v6_hi64 = Signal(64)
        # - l3_hdr_ok: IPv4 version==4, IHL>=5 and (when IHL==5) a valid header checksum;
        #   IPv6 version==6; 1 for non-IP. A malformed header is never routed.
        # - ipv4_opts: IPv4 with options (IHL>5); checksum not verified here, slow path only.
        self.l3_hdr_ok = Signal()
        self.ipv4_opts = Signal()
        # - ip_len: declared L3 datagram length (IPv4 Total Length; IPv6 Payload Length + 40).
        #   l3_hdr_ok also requires header <= ip_len <= received L3 bytes (no truncation).
        self.ip_len = Signal(17)

        fire = Signal()
        self.comb += fire.eq(self.snoop_valid & self.snoop_ready)

        # keep is unary (contiguous from byte 0), so its byte count is a thermometer-to-binary
        # decode: each output bit is an OR of edge terms k[i] & ~k[j], one or two LUT levels
        # instead of an adder tree in front of the length accumulator.
        k = self.snoop_keep
        def _edge(i):
            return k[i] & ~k[i + 1] if i < 15 else k[15]
        keep_bytes = Signal(5)
        self.comb += keep_bytes.eq(Cat(*[
            reduce(or_, [_edge(i) for i in range(16) if ((i + 1) >> bit) & 1])
            for bit in range(5)
        ]))

        beat = Signal(3)  # saturates at 4
        byte_acc = Signal(12)

        # Latched per-frame parsed state
        r_bcast = Signal()
        r_dmac = Signal(48)
        r_v6_dst_hi64 = Signal(64)
        r_v6_tmp48 = Signal(48)
        # IPv6 tagged/untagged flags latched with r_l3_type (beat 0, or beat 1 behind a
        # VLAN tag), so
        # the beat-2/3 capture enables (64-bit IPv6 dst) decode from a single flop.
        r_v6_untag = Signal()
        r_v6_tag = Signal()
        r_has_vlan = Signal()
        r_vlan_id = Signal(12)
        r_ethertype = Signal(16)
        r_l3_type = Signal(3)
        r_l3_offset = Signal(6)
        r_l4_offset = Signal(7)
        r_l4_proto = Signal(8)
        r_ttl = Signal(8)
        r_tcp_flags = Signal(6)
        r_tunnel_type = Signal(2)
        r_src_port = Signal(16)
        r_dst_port = Signal(16)
        r_src_ip = Signal(32)
        r_dst_ip = Signal(32)
        r_v6_hash = Signal(32)
        r_ipv4_ihl_bytes = Signal(6)
        r_tmp16 = Signal(16)  # carries cross-beat 16-bit half of IPv4 dst/src IP
        r_ip_ver = Signal(4)
        r_ihl_raw = Signal(4)
        r_ip_sum = Signal(20)  # IPv4 header one's-complement sum (10 x 16-bit words)
        r_ip_len = Signal(17)
        r_pkt_len = Signal(12)

        d = self.snoop_data

        # Beat 0 combinational decode (bytes 0..15)
        b0_dmac = d[0:48]
        b0_bcast = Signal()
        b0_tpid = Signal(16)
        b0_is_vlan = Signal()
        b0_vlan_id = Signal(12)
        b0_l3_type = Signal(3)
        b0_ihl_bytes = Signal(6)
        self.comb += [
            b0_bcast.eq(b0_dmac == 0xFFFFFFFFFFFF),
            b0_tpid.eq(_be16(d, 12)),
            b0_is_vlan.eq((b0_tpid == 0x8100) | (b0_tpid == 0x88A8)),
            b0_vlan_id.eq(_be16(d, 14)[0:12]),
            b0_ihl_bytes.eq(Cat(Constant(0, 2), d[8 * 14:8 * 14 + 4])),
            If(b0_is_vlan,
                b0_l3_type.eq(L3_OTHER),
            ).Elif(b0_tpid == 0x0806,
                b0_l3_type.eq(L3_ARP),
            ).Elif(b0_tpid == 0x0800,
                b0_l3_type.eq(L3_IPV4),
            ).Elif(b0_tpid == 0x86DD,
                b0_l3_type.eq(L3_IPV6),
            ).Else(
                b0_l3_type.eq(L3_OTHER),
            ),
        ]

        # Beat 1 combinational decode (bytes 16..31) for tagged ethertype
        b1_vlan_et = Signal(16)
        b1_vlan_l3 = Signal(3)
        b1_vlan_ihl_bytes = Signal(6)
        self.comb += [
            b1_vlan_et.eq(_be16(d, 0)),
            b1_vlan_ihl_bytes.eq(Cat(Constant(0, 2), d[8 * 2:8 * 2 + 4])),
            If(b1_vlan_et == 0x0806,
                b1_vlan_l3.eq(L3_ARP),
            ).Elif(b1_vlan_et == 0x0800,
                b1_vlan_l3.eq(L3_IPV4),
            ).Elif(b1_vlan_et == 0x86DD,
                b1_vlan_l3.eq(L3_IPV6),
            ).Else(
                b1_vlan_l3.eq(L3_OTHER),
            ),
        ]

        # IPv4 header checksum partial sums per beat (header = 10 BE16 words)
        def _wsum(offs):
            # Balanced adder tree (log2 depth); sum() would build a linear chain.
            terms = [_be16(d, o) for o in offs]
            while len(terms) > 1:
                nxt = [terms[k] + terms[k + 1] for k in range(0, len(terms) - 1, 2)]
                if len(terms) % 2:
                    nxt.append(terms[-1])
                terms = nxt
            return terms[0]
        b1_sum_untag = Signal(20)   # beat1 bytes 16..31 = header words 1..8
        b1_sum_tag = Signal(20)     # beat1 bytes 18..31 = header words 0..6
        b2_sum_untag = Signal(20)   # beat2 bytes 32..33 = header word 9
        b2_sum_tag = Signal(20)     # beat2 bytes 32..37 = header words 7..9
        self.comb += [
            b1_sum_untag.eq(_wsum(range(0, 16, 2))),
            b1_sum_tag.eq(_wsum(range(2, 16, 2))),
            b2_sum_untag.eq(_be16(d, 0)),
            b2_sum_tag.eq(_wsum(range(0, 6, 2))),
        ]
        ip_fold1 = Signal(17)
        ip_fold2 = Signal(16)
        l3_rx_len = Signal(12)
        len_ok = Signal()
        self.comb += [
            ip_fold1.eq(r_ip_sum[0:16] + r_ip_sum[16:20]),
            ip_fold2.eq(ip_fold1[0:16] + ip_fold1[16]),
            self.ip_len.eq(r_ip_len),
            l3_rx_len.eq(r_pkt_len - r_l3_offset),
            len_ok.eq(r_ip_len <= l3_rx_len),
            self.ipv4_opts.eq((r_l3_type == L3_IPV4) & (r_ihl_raw > 5)),
            If(r_l3_type == L3_IPV4,
                self.l3_hdr_ok.eq((r_ip_ver == 4) & (r_ihl_raw >= 5) & ((r_ihl_raw != 5) | (ip_fold2 == 0xFFFF))
                                  & (r_ip_len >= Cat(Constant(0, 2), r_ihl_raw)) & len_ok),
            ).Elif(r_l3_type == L3_IPV6,
                self.l3_hdr_ok.eq((r_ip_ver == 6) & len_ok),
            ).Else(
                self.l3_hdr_ok.eq(1),
            ),
        ]

        # Next-state values for current beat
        total_len = Signal(12)
        self.comb += total_len.eq(Mux(beat == 0, keep_bytes, byte_acc + keep_bytes))

        r_in_port = Signal(2, reset=port_id)
        r_recirc = Signal(2)
        r_meta_valid = Signal()

        # Hash fold: simple, timing-clean 32-bit XOR mix of 5-tuple + VLAN
        hash_comb = Signal(32)
        self.comb += hash_comb.eq(
            r_src_ip ^ Cat(r_dst_ip[16:32], r_dst_ip[0:16])
            ^ Cat(r_src_port, r_dst_port)
            ^ Cat(r_l4_proto, r_vlan_id, Constant(0, 12))
            ^ r_v6_hash
        )

        # Registered output metadata (valid 1 cycle after fire & snoop_last)
        self.comb += [
            self.meta_valid.eq(r_meta_valid),
            self.dst_is_bcast.eq(r_bcast),
            self.dst_mac.eq(r_dmac),
            self.dst_ip_v6_hi64.eq(r_v6_dst_hi64),
            self.meta.in_port.eq(r_in_port),
            self.meta.recirc_cnt.eq(r_recirc),
            self.meta.vif.eq(0),
            self.meta.vrf.eq(0),
            self.meta.pkt_len.eq(r_pkt_len),
            self.meta.has_vlan.eq(r_has_vlan),
            self.meta.vlan_id.eq(r_vlan_id),
            self.meta.ethertype.eq(r_ethertype),
            self.meta.l3_type.eq(r_l3_type),
            self.meta.l3_offset.eq(r_l3_offset),
            self.meta.l4_offset.eq(r_l4_offset),
            self.meta.l4_proto.eq(r_l4_proto),
            self.meta.ttl.eq(r_ttl),
            self.meta.tcp_flags.eq(r_tcp_flags),
            self.meta.tunnel_type.eq(r_tunnel_type),
            self.meta.src_port.eq(r_src_port),
            self.meta.dst_port.eq(r_dst_port),
            self.meta.src_ip.eq(r_src_ip),
            self.meta.dst_ip.eq(r_dst_ip),
            self.meta.flow_hash.eq(hash_comb),
            # Decision fields default to 0 (filled by lookup / policy stage)
            self.meta.action.eq(0),
            self.meta.punt_reason.eq(0),
            self.meta.rw_op.eq(0),
            self.meta.vlan_op.eq(0),
            self.meta.out_vlan.eq(0),
            self.meta.nexthop_id.eq(0),
        ]

        # Sequential per-beat extraction
        self.sync += [
            r_meta_valid.eq(0),
            If(fire,
                If(self.snoop_last,
                    beat.eq(0),
                    byte_acc.eq(0),
                    r_pkt_len.eq(total_len),
                    r_meta_valid.eq(1),
                ).Else(
                    If(beat < 4,
                        beat.eq(beat + 1),
                    ),
                    byte_acc.eq(total_len),
                ),

                # Beat 0: bytes 0..15
                If(beat == 0,
                    r_in_port.eq(self.in_port_override),
                    r_recirc.eq(self.recirc_override),
                    r_bcast.eq(b0_bcast),
                    r_dmac.eq(b0_dmac),
                    r_v6_dst_hi64.eq(0),
                    r_v6_tmp48.eq(0),
                    r_has_vlan.eq(b0_is_vlan),
                    r_v6_untag.eq(~b0_is_vlan & (b0_l3_type == L3_IPV6)),
                    r_v6_tag.eq(b0_is_vlan & (b0_l3_type == L3_IPV6)),
                    r_vlan_id.eq(Mux(b0_is_vlan, b0_vlan_id, 0)),
                    r_ethertype.eq(Mux(b0_is_vlan, 0, b0_tpid)),
                    r_l3_type.eq(b0_l3_type),
                    r_l3_offset.eq(Mux(b0_is_vlan, 18, 14)),
                    r_ipv4_ihl_bytes.eq(Mux(b0_ihl_bytes >= 20, b0_ihl_bytes, 20)),
                    r_l4_offset.eq(
                        Mux(b0_l3_type == L3_IPV4, 14 + Mux(b0_ihl_bytes >= 20, b0_ihl_bytes, 20),
                            Mux(b0_l3_type == L3_IPV6, 54, 0))
                    ),
                    # Reset L3/L4 fields for new frame
                    r_l4_proto.eq(0),
                    r_ttl.eq(0),
                    r_tcp_flags.eq(0),
                    r_tunnel_type.eq(TUN_NONE),
                    r_src_port.eq(0),
                    r_dst_port.eq(0),
                    r_src_ip.eq(0),
                    r_dst_ip.eq(0),
                    r_v6_hash.eq(0),
                    r_tmp16.eq(0),
                    r_ip_ver.eq(d[8 * 14 + 4:8 * 15]),
                    r_ihl_raw.eq(d[8 * 14:8 * 14 + 4]),
                    r_ip_sum.eq(Mux(b0_is_vlan, 0, _be16(d, 14))),
                    r_ip_len.eq(0),
                ),

                # Beat 1: bytes 16..31
                If(beat == 1,
                    If(r_has_vlan,
                        r_ethertype.eq(b1_vlan_et),
                        r_l3_type.eq(b1_vlan_l3),
                        r_v6_tag.eq(b1_vlan_l3 == L3_IPV6),
                        r_ip_ver.eq(d[8 * 2 + 4:8 * 3]),
                        r_ihl_raw.eq(d[8 * 2:8 * 2 + 4]),
                        r_ip_sum.eq(b1_sum_tag),
                        # Tagged: IPv4 Total Length @ 20..21 (off 4..5); IPv6 Payload Length @ 22..23 (off 6..7)
                        r_ip_len.eq(Mux(b1_vlan_l3 == L3_IPV6, _be16(d, 6) + 40, _be16(d, 4))),
                        r_ipv4_ihl_bytes.eq(Mux(b1_vlan_ihl_bytes >= 20, b1_vlan_ihl_bytes, 20)),
                        r_l4_offset.eq(
                            Mux(b1_vlan_l3 == L3_IPV4, 18 + Mux(b1_vlan_ihl_bytes >= 20, b1_vlan_ihl_bytes, 20),
                                Mux(b1_vlan_l3 == L3_IPV6, 58, 0))
                        ),
                        If(b1_vlan_l3 == L3_IPV4,
                            # Tagged IPv4 starts at byte 18 (beat1 offset 2):
                            # TTL @ 26 (off 10), Proto @ 27 (off 11), SrcIP[31:16] @ 30..31 (off 14..15)
                            r_ttl.eq(d[8 * 10:8 * 11]),
                            r_l4_proto.eq(d[8 * 11:8 * 12]),
                            r_tmp16.eq(_be16(d, 14)),
                            If(d[8 * 11:8 * 12] == 4, r_tunnel_type.eq(TUN_IPIP)),
                            If(d[8 * 11:8 * 12] == 47, r_tunnel_type.eq(TUN_GRE)),
                        ).Elif(b1_vlan_l3 == L3_IPV6,
                            # Tagged IPv6 starts at byte 18 (beat1 offset 2):
                            # NextHdr @ 24 (off 8), HopLimit @ 25 (off 9), SrcIP[127:80] @ 26..31 (off 10..15)
                            r_l4_proto.eq(d[8 * 8:8 * 9]),
                            r_ttl.eq(d[8 * 9:8 * 10]),
                            r_v6_hash.eq(_be32(d, 10) ^ Cat(_be16(d, 14), Constant(0, 16))),
                        ),
                    ).Else(
                        r_ip_sum.eq(r_ip_sum + b1_sum_untag),
                        # Untagged: IPv4 Total Length @ 16..17 (off 0..1); IPv6 Payload Length @ 18..19 (off 2..3)
                        r_ip_len.eq(Mux(r_l3_type == L3_IPV6, _be16(d, 2) + 40, _be16(d, 0))),
                        If(r_l3_type == L3_IPV4,
                            # Untagged IPv4 starts at byte 14:
                            # TTL @ 22 (off 6), Proto @ 23 (off 7), SrcIP @ 26..29 (off 10..13), DstIP[31:16] @ 30..31 (off 14..15)
                            r_ttl.eq(d[8 * 6:8 * 7]),
                            r_l4_proto.eq(d[8 * 7:8 * 8]),
                            r_src_ip.eq(_be32(d, 10)),
                            r_tmp16.eq(_be16(d, 14)),
                            If(d[8 * 7:8 * 8] == 4, r_tunnel_type.eq(TUN_IPIP)),
                            If(d[8 * 7:8 * 8] == 47, r_tunnel_type.eq(TUN_GRE)),
                        ).Elif(r_l3_type == L3_IPV6,
                            # Untagged IPv6 starts at byte 14:
                            # NextHdr @ 20 (off 4), HopLimit @ 21 (off 5), SrcIP[127:48] @ 22..31 (off 6..15)
                            r_l4_proto.eq(d[8 * 4:8 * 5]),
                            r_ttl.eq(d[8 * 5:8 * 6]),
                            r_v6_hash.eq(_be32(d, 6) ^ _be32(d, 10) ^ Cat(_be16(d, 14), Constant(0, 16))),
                        ),
                    ),
                ),

                # Beat 2: bytes 32..47
                If(beat == 2,
                    r_ip_sum.eq(r_ip_sum + Mux(r_has_vlan, b2_sum_tag, b2_sum_untag)),
                    If(~r_has_vlan & (r_l3_type == L3_IPV4),
                        # DstIP[15:0] @ 32..33 (off 0..1)
                        r_dst_ip.eq(Cat(_be16(d, 0), r_tmp16)),
                        If(r_ipv4_ihl_bytes == 20,
                            # L4 starts @ 34 (off 2): SrcPort @ 34..35, DstPort @ 36..37, TCP flags @ 47 (off 15)
                            If((r_l4_proto == 6) | (r_l4_proto == 17),
                                r_src_port.eq(_be16(d, 2)),
                                r_dst_port.eq(_be16(d, 4)),
                                If((r_l4_proto == 17) & (_be16(d, 4) == 4789),
                                    r_tunnel_type.eq(TUN_VXLAN),
                                ),
                            ),
                            If(r_l4_proto == 6,
                                r_tcp_flags.eq(d[8 * 15:8 * 15 + 6]),
                            ),
                        ),
                    ).Elif(r_has_vlan & (r_l3_type == L3_IPV4),
                        # SrcIP[15:0] @ 32..33 (off 0..1), DstIP @ 34..37 (off 2..5)
                        r_src_ip.eq(Cat(_be16(d, 0), r_tmp16)),
                        r_dst_ip.eq(_be32(d, 2)),
                        If(r_ipv4_ihl_bytes == 20,
                            # L4 starts @ 38 (off 6): SrcPort @ 38..39, DstPort @ 40..41
                            If((r_l4_proto == 6) | (r_l4_proto == 17),
                                r_src_port.eq(_be16(d, 6)),
                                r_dst_port.eq(_be16(d, 8)),
                                If((r_l4_proto == 17) & (_be16(d, 8) == 4789),
                                    r_tunnel_type.eq(TUN_VXLAN),
                                ),
                            ),
                        ),
                    ),
                    # IPv6 is exclusive with the IPv4 cases above (same l3_type/VLAN decode);
                    # independent Ifs keep the IPv4/L4 conditions off the IPv6 register enables.
                    If(r_v6_untag,
                        # Untagged IPv6: SrcIP[47:0] @ 32..37 (off 0..5), DstIP[127:64] @ 38..45 (off 6..13)
                        r_src_ip.eq(_be32(d, 2)),
                        r_v6_dst_hi64.eq(Cat(_be32(d, 10), _be32(d, 6))),
                        r_v6_hash.eq(r_v6_hash ^ _be32(d, 0) ^ _be32(d, 6) ^ _be32(d, 10) ^ Cat(_be16(d, 14), Constant(0, 16))),
                    ),
                    If(r_v6_tag,
                        # Tagged IPv6: SrcIP[79:0] @ 32..41 (off 0..9), DstIP[127:80] @ 42..47 (off 10..15)
                        r_src_ip.eq(_be32(d, 6)),
                        r_v6_tmp48.eq(Cat(_be16(d, 14), _be32(d, 10))),
                        r_v6_hash.eq(r_v6_hash ^ _be32(d, 0) ^ _be32(d, 4) ^ _be32(d, 10) ^ Cat(_be16(d, 14), Constant(0, 16))),
                    ),
                ),

                # Beat 3: bytes 48..63
                If(beat == 3,
                    If(r_has_vlan & (r_l3_type == L3_IPV4) & (r_ipv4_ihl_bytes == 20) & (r_l4_proto == 6),
                        # Tagged IPv4 TCP flags @ byte 51 (off 3)
                        r_tcp_flags.eq(d[8 * 3:8 * 3 + 6]),
                    ),
                    # IPv6 is exclusive with the IPv4 cases above (same l3_type/VLAN decode);
                    # independent Ifs keep the IPv4/L4 conditions off the IPv6 register enables.
                    If(r_v6_untag,
                        # Untagged IPv6: DstIP[47:0] @ 48..53 (off 0..5), L4 @ 54..57 (off 6..9)
                        r_dst_ip.eq(_be32(d, 2)),
                        r_v6_hash.eq(r_v6_hash ^ _be32(d, 0)),
                        If((r_l4_proto == 6) | (r_l4_proto == 17),
                            r_src_port.eq(_be16(d, 6)),
                            r_dst_port.eq(_be16(d, 8)),
                            If((r_l4_proto == 17) & (_be16(d, 8) == 4789),
                                r_tunnel_type.eq(TUN_VXLAN),
                            ),
                        ),
                    ),
                    If(r_v6_tag,
                        # Tagged IPv6: DstIP[79:64] @ 48..49 (off 0..1), DstIP[63:0] @ 50..57, L4 @ 58..61
                        r_v6_dst_hi64.eq(Cat(_be16(d, 0), r_v6_tmp48)),
                        r_dst_ip.eq(_be32(d, 6)),
                        r_v6_hash.eq(r_v6_hash ^ _be32(d, 0) ^ _be32(d, 4)),
                        If((r_l4_proto == 6) | (r_l4_proto == 17),
                            r_src_port.eq(_be16(d, 10)),
                            r_dst_port.eq(_be16(d, 12)),
                            If((r_l4_proto == 17) & (_be16(d, 12) == 4789),
                                r_tunnel_type.eq(TUN_VXLAN),
                            ),
                        ),
                    ),
                ),
            ),
        ]
