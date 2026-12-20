"""4-beat 128-bit Wire-Speed Packet Parser (78.125 MHz, eth_xgmac domain).

Snoops an incoming 128-bit ``mac128_layout()`` stream with zero stall and
emits a complete ``PacketMeta`` on the final beat (``last``) of every frame,
synchronized 1:1 with PacketBuffer frame commit.

Supports:
- Ethernet II & 802.1Q / 802.1ad single VLAN tag
- ARP (0x0806), IPv4 (0x0800), IPv6 (0x86DD)
- TCP (6), UDP (17), ICMP (1), ICMPv6 (58), VXLAN (UDP 4789)
- IPIP (IPv4 protocol / IPv6 next header 4 and 41) and GRE (47) over IPv4 or IPv6:
  GRE version 0 without checksum/routing/sequence, optional key, protocol 0x0800/0x86DD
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
    """Snooping 4-beat 128-bit packet parser.

    Two register stages: stage A registers the beat together with every decode of its
    raw bytes, stage B extracts fields from those flops. meta_valid pulses
    LATENCY cycles after the frame's last beat is accepted.
    """

    LATENCY = 2

    def __init__(self, port_id=0):
        # Snooped stream interface (valid/last/data/keep/ready)
        self.snoop_valid = Signal()
        self.snoop_ready = Signal()
        self.snoop_last = Signal()
        self.snoop_data = Signal(128)
        self.snoop_keep = Signal(16)
        self.in_port_override = Signal(2, reset=port_id)
        self.recirc_override = Signal(2, reset=0)
        self.tun_id_override = Signal(4, reset=0)

        # Registered LATENCY-cycles-after-last output valid so ALL beat 0..4 fields
        # (including 60-64B frames ending on beat 3) are stably latched and
        # timing into PacketBuffer's meta FIFO is purely register-to-register.
        self.meta_valid = Signal()
        self.meta = Record(packet_meta_layout())
        self.dst_is_bcast = Signal()
        # Sideband fields kept outside PacketMeta to keep the meta FIFO narrow:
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
        # - vni / vxlan_ok: VXLAN (UDP 4789) with the I flag set on a non-fragmented outer
        #   IPv4 (IHL 5) or IPv6 (no extension header) packet; vni is its 24-bit VNI.
        self.vni = Signal(24)
        self.vxlan_ok = Signal()
        # - l3tun_ok: IPIP or GRE (meta.tunnel_type) that the tunnel engine can decapsulate:
        #   non-fragmented outer IPv4 (IHL 5) or IPv6 (no extension header), a supported GRE
        #   header, and no bytes after the outer datagram except minimum-frame padding.
        # - tun_src: outer source address, IPv6 folded to 32 bits (XOR of its four words),
        #   tun_v6: outer is IPv6, gre_key_val: the GRE key when meta.gre_key is set.
        self.l3tun_ok = Signal()
        self.tun_src = Signal(32)
        self.tun_v6 = Signal()
        self.gre_key_val = Signal(32)

        # ------------------------------------------------------------------
        # Stage A: input register + every data-dependent decode.
        # Compares on the raw beat (ethertypes, protocol numbers, UDP 4789), the IPv4
        # checksum adder trees and the IPv6 hash XOR terms are computed here and
        # registered, so stage B's register enables and muxes start from flops only.
        # A keeps its own copy of the beat counter and the VLAN / IPv6 class so it can
        # pre-select the per-beat checksum and hash contributions.
        # ------------------------------------------------------------------
        fire = Signal()
        self.comb += fire.eq(self.snoop_valid & self.snoop_ready)

        d = self.snoop_data

        # keep is unary (contiguous from byte 0), so its byte count is a thermometer-to-binary
        # decode: each output bit is an OR of edge terms k[i] & ~k[j].
        k = self.snoop_keep
        def _edge(i):
            return k[i] & ~k[i + 1] if i < 15 else k[15]
        keep_bytes = Signal(5)
        self.comb += keep_bytes.eq(Cat(*[
            reduce(or_, [_edge(i) for i in range(16) if ((i + 1) >> bit) & 1])
            for bit in range(5)
        ]))

        def _clamp_ihl(ihl_bytes):
            return Mux(ihl_bytes >= 20, ihl_bytes, 20)

        # Beat 0 decode (bytes 0..15)
        b0_tpid = Signal(16)
        b0_is_vlan = Signal()
        b0_l3_type = Signal(3)
        b0_ihl_bytes = Signal(6)
        self.comb += [
            b0_tpid.eq(_be16(d, 12)),
            b0_is_vlan.eq((b0_tpid == 0x8100) | (b0_tpid == 0x88A8)),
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

        # Beat 1 decode (bytes 16..31) for the tagged ethertype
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

        # A-local frame position and class (mirrors stage B one cycle earlier)
        a_beat = Signal(3)   # saturates at 5
        a_vlan = Signal()    # frame carries a VLAN tag (latched at beat 0)
        a_v6u = Signal()     # untagged IPv6 (latched at beat 0)
        a_v6t = Signal()     # tagged IPv6 (latched at beat 1)
        self.sync += If(fire,
            If(self.snoop_last,
                a_beat.eq(0),
            ).Elif(a_beat < 5,
                a_beat.eq(a_beat + 1),
            ),
            If(a_beat == 0,
                a_vlan.eq(b0_is_vlan),
                a_v6u.eq(~b0_is_vlan & (b0_l3_type == L3_IPV6)),
                a_v6t.eq(0),
            ),
            If((a_beat == 1) & a_vlan,
                a_v6t.eq(b1_vlan_l3 == L3_IPV6),
            ),
        )

        # Per-beat IPv4 checksum contribution (stage B: sum = beat0 ? q : sum + q)
        sum_c = Signal(20)
        self.comb += Case(a_beat, {
            0: sum_c.eq(Mux(b0_is_vlan, 0, _be16(d, 14))),
            1: sum_c.eq(Mux(a_vlan, _wsum(range(2, 16, 2)), _wsum(range(0, 16, 2)))),
            2: sum_c.eq(Mux(a_vlan, _wsum(range(0, 6, 2)), _be16(d, 0))),
            'default': sum_c.eq(0),
        })

        # Per-beat IPv6 5-tuple hash contribution (stage B: hash = beat0 ? 0 : hash ^ q)
        top16 = Cat(_be16(d, 14), Constant(0, 16))
        hash_c = Signal(32)
        self.comb += Case(a_beat, {
            1: If(a_vlan,
                   If(b1_vlan_l3 == L3_IPV6, hash_c.eq(_be32(d, 10) ^ top16)),
               ).Elif(a_v6u,
                   hash_c.eq(_be32(d, 6) ^ _be32(d, 10) ^ top16),
               ),
            2: If(a_v6u,
                   hash_c.eq(_be32(d, 0) ^ _be32(d, 6) ^ _be32(d, 10) ^ top16),
               ).Elif(a_v6t,
                   hash_c.eq(_be32(d, 0) ^ _be32(d, 4) ^ _be32(d, 10) ^ top16),
               ),
            3: If(a_v6u,
                   hash_c.eq(_be32(d, 0)),
               ).Elif(a_v6t,
                   hash_c.eq(_be32(d, 0) ^ _be32(d, 4)),
               ),
            'default': hash_c.eq(0),
        })

        def _q(src, width=None):
            r = Signal(width if width is not None else len(src))
            self.sync += r.eq(src)
            return r

        # Registered beat and decodes; consumed by stage B one cycle later
        q_valid = _q(fire)
        q_last = _q(fire & self.snoop_last)
        q_d = Signal(128)
        q_kb = Signal(5)
        q_in_port = Signal(2, reset=port_id)
        q_recirc = Signal(2)
        q_tun_id = Signal(4)
        self.sync += [
            q_d.eq(d),
            q_kb.eq(keep_bytes),
            If(fire & (a_beat == 0),
                q_in_port.eq(self.in_port_override),
                q_recirc.eq(self.recirc_override),
                q_tun_id.eq(self.tun_id_override),
            ),
        ]
        q_b = [_q(fire & (a_beat == n), 1) for n in range(5)]
        q_sum = _q(sum_c)
        q_hash = _q(hash_c)
        # beat-0 decodes
        q_b0_bcast = _q(d[0:48] == 0xFFFFFFFFFFFF)
        q_b0_vlan = _q(b0_is_vlan)
        q_b0_l3 = _q(b0_l3_type)
        q_b0_v4u = _q(~b0_is_vlan & (b0_l3_type == L3_IPV4))
        q_b0_v6u = _q(~b0_is_vlan & (b0_l3_type == L3_IPV6))
        q_b0_ihl5 = _q(_clamp_ihl(b0_ihl_bytes) == 20)
        q_b0_l4off = _q(Mux(b0_l3_type == L3_IPV4, 14 + _clamp_ihl(b0_ihl_bytes),
                            Mux(b0_l3_type == L3_IPV6, 54, 0)), 7)
        # beat-1 (tagged) decodes
        q_b1_l3 = _q(b1_vlan_l3)
        q_b1_v4 = _q(b1_vlan_l3 == L3_IPV4)
        q_b1_v6 = _q(b1_vlan_l3 == L3_IPV6)
        q_b1_ihl5 = _q(_clamp_ihl(b1_vlan_ihl_bytes) == 20)
        q_b1_l4off = _q(Mux(b1_vlan_l3 == L3_IPV4, 18 + _clamp_ihl(b1_vlan_ihl_bytes),
                            Mux(b1_vlan_l3 == L3_IPV6, 58, 0)), 7)
        # Tagged: IPv4 Total Length @ 20..21 (off 4..5); IPv6 Payload Length @ 22..23 (off 6..7)
        q_b1_len_tag = _q(Mux(b1_vlan_l3 == L3_IPV6, _be16(d, 6) + 40, _be16(d, 4)), 17)
        # Untagged IPv6 Payload Length @ 18..19 (off 2..3)
        q_len_v6u = _q(_be16(d, 2) + 40, 17)
        # IPv4 flags/fragment offset: tagged @ off 8..9, untagged @ off 4..5
        q_frag8 = _q(_be16(d, 8)[0:14] != 0)
        q_frag4 = _q(_be16(d, 4)[0:14] != 0)
        # Protocol / next-header compares at the four beat-1 positions:
        # tagged IPv4 @ off 11, untagged IPv4 @ off 7, tagged IPv6 @ off 8, untagged IPv6 @ off 4
        q_proto = {}
        for off in (11, 7, 8, 4):
            p = d[8 * off:8 * off + 8]
            q_proto[off] = {n: _q(p == v) for n, v in (('tcp', 6), ('udp', 17), ('ipip', 4),
                                                         ('ip6ip', 41), ('gre', 47))}
        # UDP destination port 4789 at the three positions that can hold it
        q_vx = {off: _q(_be16(d, off) == 4789) for off in (4, 8, 12)}
        # GRE header at the three positions that can hold it (beat 2 off 2/6, beat 3 off 6/10):
        # C, R, S, strict source route, recursion, flags and version all 0 (K free), protocol
        # IPv4 or IPv6.
        q_gre_ok = {}
        q_gre_v6 = {}
        for off in (2, 6, 10):
            pt = _be16(d, off + 2)
            q_gre_ok[off] = _q(((_be16(d, off) & 0xDFFF) == 0) & ((pt == 0x0800) | (pt == 0x86DD)))
            q_gre_v6[off] = _q(pt == 0x86DD)

        # ------------------------------------------------------------------
        # Stage B: per-frame field extraction from stage-A flops
        # ------------------------------------------------------------------
        a = q_d
        byte_acc = Signal(12)

        # Latched per-frame parsed state
        r_bcast = Signal()
        r_dmac = Signal(48)
        r_v6_dst_hi64 = Signal(64)
        r_v6_tmp48 = Signal(48)
        # One-hot frame class, latched at beat 0 (untagged) or beat 1 (tagged)
        r_v4_untag = Signal()
        r_v4_tag = Signal()
        r_v6_untag = Signal()
        r_v6_tag = Signal()
        r_ihl5 = Signal()        # IPv4 header is exactly 20 bytes
        r_tcp = Signal()         # r_l4_proto == 6
        r_udp = Signal()         # r_l4_proto == 17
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
        r_tmp16 = Signal(16)  # carries cross-beat 16-bit half of IPv4 dst/src IP
        r_ip_ver = Signal(4)
        r_ihl_raw = Signal(4)
        r_vni = Signal(24)
        r_vx_i = Signal()        # VXLAN flags I bit (0x08)
        r_frag = Signal()        # IPv4 MF set or fragment offset != 0
        r_ip_sum = Signal(20)  # IPv4 header one's-complement sum (10 x 16-bit words)
        r_ip_len = Signal(17)
        r_pkt_len = Signal(12)
        r_inner_v6 = Signal()    # IPIP protocol 41 / GRE protocol 0x86DD
        r_gre_ok = Signal()      # supported GRE header at the L4 position
        r_gre_k = Signal()       # GRE key present
        r_gre_key = Signal(32)
        r_src_fold = Signal(32)  # XOR of IPv6 source words 0..2 (word 3 is r_src_ip)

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

        total_len = Signal(12)
        self.comb += total_len.eq(Mux(q_b[0], q_kb, byte_acc + q_kb))

        r_in_port = Signal(2, reset=port_id)
        r_recirc = Signal(2)
        r_tun_id = Signal(4)
        r_meta_valid = Signal()

        # Hash fold: simple, timing-clean 32-bit XOR mix of 5-tuple + VLAN
        hash_comb = Signal(32)
        self.comb += hash_comb.eq(
            r_src_ip ^ Cat(r_dst_ip[16:32], r_dst_ip[0:16])
            ^ Cat(r_src_port, r_dst_port)
            ^ Cat(r_l4_proto, r_vlan_id, Constant(0, 12))
            ^ r_v6_hash
        )

        # Registered output metadata (valid LATENCY cycles after fire & snoop_last)
        self.comb += [
            self.meta_valid.eq(r_meta_valid),
            self.dst_is_bcast.eq(r_bcast),
            self.dst_mac.eq(r_dmac),
            self.dst_ip_v6_hi64.eq(r_v6_dst_hi64),
            self.vni.eq(r_vni),
            # ... and no bytes after the outer IP datagram (they would become inner bytes)
            self.vxlan_ok.eq((r_tunnel_type == TUN_VXLAN) & r_vx_i & ~r_frag
                             & ((r_ip_len + r_l3_offset) == r_pkt_len)),
            # IPIP/GRE inner frames are IP datagrams: padding of a minimum-size outer frame
            # only trails the inner datagram (l3_hdr_ok already rejects truncation)
            self.l3tun_ok.eq(((r_tunnel_type == TUN_IPIP) | ((r_tunnel_type == TUN_GRE) & r_gre_ok))
                             & ~r_frag & (r_ihl5 | (r_l3_type == L3_IPV6))
                             & (((r_ip_len + r_l3_offset) == r_pkt_len) | (r_pkt_len <= 60))),
            self.tun_src.eq(r_src_ip ^ r_src_fold),
            self.tun_v6.eq(r_l3_type == L3_IPV6),
            self.gre_key_val.eq(r_gre_key),
            self.meta.tun_inner_v6.eq(r_inner_v6),
            self.meta.gre_key.eq(r_gre_k & (r_tunnel_type == TUN_GRE)),
            self.meta.in_port.eq(r_in_port),
            self.meta.tun_id.eq(r_tun_id),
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

        def _l4_flags(off):
            p = q_proto[off]
            return [r_tcp.eq(p['tcp']), r_udp.eq(p['udp'])]

        def _tun_flags(off):
            p = q_proto[off]
            return [If(p['ipip'] | p['ip6ip'], r_tunnel_type.eq(TUN_IPIP)),
                    If(p['gre'], r_tunnel_type.eq(TUN_GRE)),
                    r_inner_v6.eq(p['ip6ip'])]

        def _gre(off, key):
            # GRE header at beat offset ``off``; key: expression of the 32-bit key field
            # (or None when it continues into the next beat)
            return [r_gre_ok.eq(q_gre_ok[off]),
                    r_gre_k.eq(a[8 * off + 5]),
                    If(r_tunnel_type == TUN_GRE, r_inner_v6.eq(q_gre_v6[off]))] + \
                   ([r_gre_key.eq(key)] if key is not None else [])

        # Sequential per-beat extraction
        self.sync += [
            r_meta_valid.eq(0),
            If(q_valid,
                If(q_last,
                    byte_acc.eq(0),
                    r_pkt_len.eq(total_len),
                    r_meta_valid.eq(1),
                ).Else(
                    byte_acc.eq(total_len),
                ),

                # Checksum / IPv6 hash accumulate pre-selected stage-A contributions
                r_ip_sum.eq(Mux(q_b[0], q_sum, r_ip_sum + q_sum)),
                r_v6_hash.eq(Mux(q_b[0], 0, r_v6_hash ^ q_hash)),

                # Beat 0: bytes 0..15
                If(q_b[0],
                    r_in_port.eq(q_in_port),
                    r_recirc.eq(q_recirc),
                    r_tun_id.eq(q_tun_id),
                    r_vni.eq(0),
                    r_vx_i.eq(0),
                    r_frag.eq(0),
                    r_inner_v6.eq(0),
                    r_gre_ok.eq(0),
                    r_gre_k.eq(0),
                    r_gre_key.eq(0),
                    r_src_fold.eq(0),
                    r_bcast.eq(q_b0_bcast),
                    r_dmac.eq(a[0:48]),
                    r_v6_dst_hi64.eq(0),
                    r_v6_tmp48.eq(0),
                    r_has_vlan.eq(q_b0_vlan),
                    r_v4_untag.eq(q_b0_v4u),
                    r_v6_untag.eq(q_b0_v6u),
                    r_v4_tag.eq(0),
                    r_v6_tag.eq(0),
                    r_vlan_id.eq(Mux(q_b0_vlan, _be16(a, 14)[0:12], 0)),
                    r_ethertype.eq(Mux(q_b0_vlan, 0, _be16(a, 12))),
                    r_l3_type.eq(q_b0_l3),
                    r_l3_offset.eq(Mux(q_b0_vlan, 18, 14)),
                    r_ihl5.eq(q_b0_ihl5),
                    r_l4_offset.eq(q_b0_l4off),
                    # Reset L3/L4 fields for new frame
                    r_l4_proto.eq(0),
                    r_tcp.eq(0),
                    r_udp.eq(0),
                    r_ttl.eq(0),
                    r_tcp_flags.eq(0),
                    r_tunnel_type.eq(TUN_NONE),
                    r_src_port.eq(0),
                    r_dst_port.eq(0),
                    r_src_ip.eq(0),
                    r_dst_ip.eq(0),
                    r_tmp16.eq(0),
                    r_ip_ver.eq(a[8 * 14 + 4:8 * 15]),
                    r_ihl_raw.eq(a[8 * 14:8 * 14 + 4]),
                    r_ip_len.eq(0),
                ),

                # Beat 1: bytes 16..31
                If(q_b[1],
                    If(r_has_vlan,
                        r_ethertype.eq(_be16(a, 0)),
                        r_l3_type.eq(q_b1_l3),
                        r_v4_tag.eq(q_b1_v4),
                        r_v6_tag.eq(q_b1_v6),
                        r_ip_ver.eq(a[8 * 2 + 4:8 * 3]),
                        r_ihl_raw.eq(a[8 * 2:8 * 2 + 4]),
                        r_ip_len.eq(q_b1_len_tag),
                        r_frag.eq(q_b1_v4 & q_frag8),
                        r_ihl5.eq(q_b1_ihl5),
                        r_l4_offset.eq(q_b1_l4off),
                        If(q_b1_v4,
                            # Tagged IPv4 starts at byte 18 (beat1 offset 2):
                            # TTL @ 26 (off 10), Proto @ 27 (off 11), SrcIP[31:16] @ 30..31 (off 14..15)
                            r_ttl.eq(a[8 * 10:8 * 11]),
                            r_l4_proto.eq(a[8 * 11:8 * 12]),
                            *_l4_flags(11),
                            r_tmp16.eq(_be16(a, 14)),
                            *_tun_flags(11),
                        ).Elif(q_b1_v6,
                            # Tagged IPv6 starts at byte 18 (beat1 offset 2):
                            # NextHdr @ 24 (off 8), HopLimit @ 25 (off 9)
                            r_l4_proto.eq(a[8 * 8:8 * 9]),
                            *_l4_flags(8),
                            r_ttl.eq(a[8 * 9:8 * 10]),
                            *_tun_flags(8),
                            # SrcIP word 0 @ 26..29 (off 10..13), word 1 [31:16] @ 30..31
                            r_src_fold.eq(_be32(a, 10) ^ Cat(Constant(0, 16), _be16(a, 14))),
                        ),
                    ).Else(
                        # Untagged: IPv4 Total Length @ 16..17 (off 0..1); IPv6 Payload Length @ 18..19
                        r_ip_len.eq(Mux(r_v6_untag, q_len_v6u, _be16(a, 0))),
                        # Untagged IPv4 flags/fragment offset @ 20..21 (off 4..5)
                        r_frag.eq(r_v4_untag & q_frag4),
                        If(r_v4_untag,
                            # Untagged IPv4 starts at byte 14:
                            # TTL @ 22 (off 6), Proto @ 23 (off 7), SrcIP @ 26..29 (off 10..13), DstIP[31:16] @ 30..31
                            r_ttl.eq(a[8 * 6:8 * 7]),
                            r_l4_proto.eq(a[8 * 7:8 * 8]),
                            *_l4_flags(7),
                            r_src_ip.eq(_be32(a, 10)),
                            r_tmp16.eq(_be16(a, 14)),
                            *_tun_flags(7),
                        ).Elif(r_v6_untag,
                            # Untagged IPv6 starts at byte 14:
                            # NextHdr @ 20 (off 4), HopLimit @ 21 (off 5)
                            r_l4_proto.eq(a[8 * 4:8 * 5]),
                            *_l4_flags(4),
                            r_ttl.eq(a[8 * 5:8 * 6]),
                            *_tun_flags(4),
                            # SrcIP words 0, 1 @ 22..29 (off 6..13), word 2 [31:16] @ 30..31
                            r_src_fold.eq(_be32(a, 6) ^ _be32(a, 10) ^ Cat(Constant(0, 16), _be16(a, 14))),
                        ),
                    ),
                ),

                # Beat 2: bytes 32..47
                If(q_b[2],
                    If(r_v4_untag,
                        # DstIP[15:0] @ 32..33 (off 0..1)
                        r_dst_ip.eq(Cat(_be16(a, 0), r_tmp16)),
                        If(r_ihl5,
                            # L4 starts @ 34 (off 2): SrcPort @ 34..35, DstPort @ 36..37, TCP flags @ 47 (off 15)
                            If(r_tcp | r_udp,
                                r_src_port.eq(_be16(a, 2)),
                                r_dst_port.eq(_be16(a, 4)),
                                If(r_udp & q_vx[4],
                                    r_tunnel_type.eq(TUN_VXLAN),
                                ),
                                # VXLAN header @ 42: flags @ 42 (off 10), VNI[23:8] @ 46..47
                                r_vx_i.eq(a[8 * 10 + 3]),
                                r_vni.eq(Cat(Constant(0, 8), _be16(a, 14))),
                            ),
                            If(r_tcp,
                                r_tcp_flags.eq(a[8 * 15:8 * 15 + 6]),
                            ),
                            # GRE @ 34 (off 2), key @ 38..41 (off 6..9)
                            *_gre(2, _be32(a, 6)),
                        ),
                    ).Elif(r_v4_tag,
                        # SrcIP[15:0] @ 32..33 (off 0..1), DstIP @ 34..37 (off 2..5)
                        r_src_ip.eq(Cat(_be16(a, 0), r_tmp16)),
                        r_dst_ip.eq(_be32(a, 2)),
                        If(r_ihl5,
                            # L4 starts @ 38 (off 6): SrcPort @ 38..39, DstPort @ 40..41
                            If(r_tcp | r_udp,
                                r_src_port.eq(_be16(a, 6)),
                                r_dst_port.eq(_be16(a, 8)),
                                If(r_udp & q_vx[8],
                                    r_tunnel_type.eq(TUN_VXLAN),
                                ),
                                # VXLAN header @ 46: flags @ 46 (off 14)
                                r_vx_i.eq(a[8 * 14 + 3]),
                            ),
                            # GRE @ 38 (off 6), key @ 42..45 (off 10..13)
                            *_gre(6, _be32(a, 10)),
                        ),
                    ),
                    # IPv6 is exclusive with the IPv4 cases above (one-hot class);
                    # independent Ifs keep the IPv4/L4 conditions off the IPv6 register enables.
                    If(r_v6_untag,
                        # Untagged IPv6: SrcIP[47:0] @ 32..37 (off 0..5), DstIP[127:64] @ 38..45 (off 6..13)
                        r_src_ip.eq(_be32(a, 2)),
                        # word 2 [15:0] @ 32..33
                        r_src_fold.eq(r_src_fold ^ Cat(_be16(a, 0), Constant(0, 16))),
                        r_v6_dst_hi64.eq(Cat(_be32(a, 10), _be32(a, 6))),
                    ),
                    If(r_v6_tag,
                        # Tagged IPv6: SrcIP[79:0] @ 32..41 (off 0..9), DstIP[127:80] @ 42..47 (off 10..15)
                        r_src_ip.eq(_be32(a, 6)),
                        # word 1 [15:0] @ 32..33, word 2 @ 34..37
                        r_src_fold.eq(r_src_fold ^ Cat(_be16(a, 0), Constant(0, 16)) ^ _be32(a, 2)),
                        r_v6_tmp48.eq(Cat(_be16(a, 14), _be32(a, 10))),
                    ),
                ),

                # Beat 3: bytes 48..63
                If(q_b[3],
                    If(r_v4_tag & r_ihl5 & r_tcp,
                        # Tagged IPv4 TCP flags @ byte 51 (off 3)
                        r_tcp_flags.eq(a[8 * 3:8 * 3 + 6]),
                    ),
                    # IPv4 VNI: untagged VNI[7:0] @ 48 (off 0); tagged VNI @ 50..52 (off 2..4)
                    If(r_v4_tag,
                        r_vni.eq(Cat(a[8 * 4:8 * 5], a[8 * 3:8 * 4], a[8 * 2:8 * 3])),
                    ),
                    If(r_v4_untag,
                        r_vni[0:8].eq(a[0:8]),
                    ),
                    If(r_v6_untag,
                        # Untagged IPv6: DstIP[47:0] @ 48..53 (off 0..5), L4 @ 54..57 (off 6..9)
                        r_dst_ip.eq(_be32(a, 2)),
                        If(r_tcp | r_udp,
                            r_src_port.eq(_be16(a, 6)),
                            r_dst_port.eq(_be16(a, 8)),
                            If(r_udp & q_vx[8],
                                r_tunnel_type.eq(TUN_VXLAN),
                            ),
                        ),
                        # VXLAN header @ 62: flags @ 62 (off 14)
                        r_vx_i.eq(a[8 * 14 + 3]),
                        # GRE @ 54 (off 6), key @ 58..61 (off 10..13)
                        *_gre(6, _be32(a, 10)),
                    ),
                    If(r_v6_tag,
                        # Tagged IPv6: DstIP[79:64] @ 48..49 (off 0..1), DstIP[63:0] @ 50..57, L4 @ 58..61
                        r_v6_dst_hi64.eq(Cat(_be16(a, 0), r_v6_tmp48)),
                        r_dst_ip.eq(_be32(a, 6)),
                        If(r_tcp | r_udp,
                            r_src_port.eq(_be16(a, 10)),
                            r_dst_port.eq(_be16(a, 12)),
                            If(r_udp & q_vx[12],
                                r_tunnel_type.eq(TUN_VXLAN),
                            ),
                        ),
                        # GRE @ 58 (off 10), key @ 62..65 (off 14..15 + next beat)
                        *_gre(10, None),
                        r_gre_key[16:32].eq(_be16(a, 14)),
                    ),
                ),

                # Beat 4: bytes 64..79 (IPv6 VXLAN header)
                If(q_b[4],
                    If(r_v6_untag,
                        # Untagged IPv6: VNI @ 66..68 (off 2..4)
                        r_vni.eq(Cat(a[8 * 4:8 * 5], a[8 * 3:8 * 4], a[8 * 2:8 * 3])),
                    ),
                    If(r_v6_tag,
                        # Tagged IPv6: VXLAN header @ 66: flags @ 66 (off 2), VNI @ 70..72 (off 6..8)
                        r_vx_i.eq(a[8 * 2 + 3]),
                        r_vni.eq(Cat(a[8 * 8:8 * 9], a[8 * 7:8 * 8], a[8 * 6:8 * 7])),
                        r_gre_key[0:16].eq(_be16(a, 0)),
                    ),
                ),
            ),
        ]
