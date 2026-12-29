"""Unified PacketMeta and 16-byte RouterDMA header layouts.

All router data-plane modules operate in the 78.125 MHz ``eth_xgmac`` domain
(128-bit = 16 bytes/cycle = 10 Gbps per pipe). No new global clock domains
are introduced.

PacketMeta total width: 145 bits. It travels with every frame (metadata ring,
packet buffer, every egress arbiter, tunnel engine), so header fields that only
classification needs live in the parser's separate PacketFlow record.
RouterDMA header: 128 bits (16 bytes = exactly 1 data-plane beat = 1/2 DDR beat).
"""
from migen import *

# Longest frame the forwarding engine carries (bytes, no FCS): a 9216-byte jumbo frame
# plus a pushed 802.1Q tag, rounded up to whole 16-byte beats. PacketBuffer drops longer
# frames, and every frame store after the MAC (RX/TX frame FIFOs, packet buffers, tunnel
# queue, RouterDMA buffers) holds at least one frame of this size.
MAX_FRAME_BEATS = 577
MAX_FRAME_BYTES = 16 * MAX_FRAME_BEATS   # 9232
# Width of byte-length fields (frame length, VIF MTU): MAX_FRAME_BYTES < 2**14
LEN_BITS = 14

# Ingress port IDs
PORT_SFP0 = 0
PORT_SFP1 = 1
PORT_CPU = 2
PORT_RECIRC = 3

# L3 protocol classification
L3_OTHER = 0
L3_ARP = 1
L3_IPV4 = 2
L3_IPV6 = 3

# Tunnel classification
TUN_NONE = 0
TUN_IPIP = 1
TUN_GRE = 2

# Forwarding actions
ACT_DROP = 0
ACT_FWD_PORT0 = 1
ACT_FWD_PORT1 = 2
ACT_PUNT_CPU = 3
ACT_RECIRC = 4

# Punt reasons
PUNT_NONE = 0
PUNT_PORT_DEFAULT = 1
PUNT_ARP_ND = 2
PUNT_LOCAL_CPU = 3
PUNT_TTL_EXPIRED = 4
PUNT_L3_MISS = 5
PUNT_FLOW_MISS = 6
PUNT_ACL_PUNT = 7
PUNT_MTU_EXCEEDED = 8

# VLAN rewrite operations
VLAN_OP_NONE = 0
VLAN_OP_POP = 1
VLAN_OP_PUSH = 2
VLAN_OP_SWAP = 3

# Port forwarding modes (APB CTRL)
MODE_BRIDGE_CROSS = 0  # SFP0 <-> SFP1 wire-speed through full router pipeline
MODE_PUNT_ALL = 1      # Punt all frames to CPU via RouterDMA
MODE_L2_ARP_PUNT = 2   # Punt ARP/broadcast to CPU, bridge unicast across ports
MODE_DROP_ALL = 3      # Drop all frames
MODE_L3_ROUTE = 4      # Phase 2: VIF + IPv4/IPv6 LPM + Nexthop L3 wire-speed routing

# APB Table Command table_id (CMD_OP[7:4])
TABLE_SCRATCH = 0
TABLE_VIF = 1
# Route actions (hash LPM slot / TCAM action field)
ROUTE_FWD_NH = 0
ROUTE_LOCAL_CPU = 1
ROUTE_DROP = 2

TABLE_L3_V4 = 2
TABLE_L3_V6 = 3
TABLE_NEXTHOP = 4
TABLE_MY_MAC = 5
# 6 was the VXLAN VNI table (removed)
TABLE_TUN = 7      # IPIP/GRE tunnel CAM (tun_cam.py)
TABLE_ENCAP = 8    # encapsulation templates (tunnel.py)

# ACT_RECIRC frames: rw_op[0] marks encapsulation (the MAC rewrite never applies to a
# recirculated frame), rw_op[1] the inner TTL/Hop Limit decrement, out_vlan[2:0] the
# encapsulation template. Decapsulation keeps rw_op == 0.
RW_RECIRC_ENCAP = 1 << 0
RW_RECIRC_TTL = 1 << 1

# RouterDMA header flags (word 0 bits [7:4])
DMA_FLAG_DIRECT_TX = 1 << 0
DMA_FLAG_CSUM_VALID = 1 << 1


def packet_flow_layout():
    """Parsed header fields used only by classification (S1a), never carried with the frame."""
    return [
        ('ethertype', 16),
        ('ttl', 8),
        ('src_port', 16),
        ('dst_port', 16),
        ('src_ip', 32),      # IPv4 src IP (or lower 32b of IPv6)
        ('dst_ip', 32),      # IPv4 dst IP (or lower 32b of IPv6)
    ]


def packet_meta_layout():
    """Compact 145-bit metadata carried alongside each packet through the pipeline."""
    return [
        # Ingress & virtual interface identity (20b)
        ('in_port', 2),
        ('recirc_cnt', 2),
        ('vif', 8),
        ('vrf', 4),
        # Tunnel local id: for ACT_RECIRC frames the tunnel the outer frame terminates on
        # (tunnel CAM result); for recirculated inner frames (in_port PORT_RECIRC) the tunnel
        # they came out of, used as the VIF key instead of the inner VLAN.
        ('tun_id', 4),
        # Parsed frame fields (93b)
        ('pkt_len', LEN_BITS),
        ('has_vlan', 1),
        ('vlan_id', 12),
        ('l3_type', 3),
        ('l3_offset', 6),
        ('l4_offset', 7),
        ('l4_proto', 8),
        ('tcp_flags', 6),
        ('tunnel_type', 2),
        # IPIP/GRE outer frames: inner datagram is IPv6 (IPIP protocol 41, GRE 0x86DD);
        # GRE header carries a key (8 bytes instead of 4)
        ('tun_inner_v6', 1),
        ('gre_key', 1),
        ('flow_hash', 32),   # 32-bit folded 5-tuple hash (IPv4 & IPv6)
        # Forwarding & rewrite decisions (32b)
        ('action', 3),
        ('punt_reason', 4),
        ('rw_op', 3),        # [0]=l2_mac_rw, [1]=ttl_dec, [2]=vlan_op_en
        ('vlan_op', 2),
        ('out_vlan', 12),
        ('nexthop_id', 8),
    ]


def router_stream_layout():
    """128-bit internal router packet stream (data + keep + error + sideband meta)."""
    return [
        ('data', 128),
        ('keep', 16),
        ('error', 1),
    ]


def pack_dma_header(meta, out_port=0, flags=0):
    """Pack a PacketMeta Record into a 128-bit RouterDMA header (4 x 32-bit LE words).

    Word 0 [31:0]:  in_port[1:0] | out_port[3:2] | flags[7:4] | punt_reason[11:8]
                    | l3_type[14:12] | has_vlan[15] | pkt_len[29:16] | tunnel_type[31:30]
    Word 1 [63:32]: vif[7:0] | vrf[11:8] | tun_id[15:12] | l3_offset[21:16] | l4_offset[28:22]
    Word 2 [95:64]: vlan_id[11:0] | l4_proto[23:16] | recirc_cnt[25:24] | tcp_flags[31:26]
    Word 3 [127:96]: flow_hash[31:0]
    """
    w0 = Cat(
        meta.in_port,
        out_port if not isinstance(out_port, int) else Constant(out_port, 2),
        flags if not isinstance(flags, int) else Constant(flags, 4),
        meta.punt_reason,
        meta.l3_type,
        meta.has_vlan,
        meta.pkt_len,
        meta.tunnel_type,
    )
    w1 = Cat(
        meta.vif,
        meta.vrf,
        meta.tun_id,
        meta.l3_offset,
        meta.l4_offset,
        Constant(0, 3),
    )
    w2 = Cat(
        meta.vlan_id,
        Constant(0, 4),
        meta.l4_proto,
        meta.recirc_cnt,
        meta.tcp_flags,
    )
    w3 = meta.flow_hash
    return Cat(w0, w1, w2, w3)


def unpack_dma_header(word128):
    """Return a dict of slices unpacked from a 128-bit RouterDMA header."""
    w0 = word128[0:32]
    w1 = word128[32:64]
    w2 = word128[64:96]
    w3 = word128[96:128]
    return {
        'in_port': w0[0:2],
        'out_port': w0[2:4],
        'flags': w0[4:8],
        'direct_tx': w0[4],
        'punt_reason': w0[8:12],
        'l3_type': w0[12:15],
        'has_vlan': w0[15],
        'pkt_len': w0[16:30],
        'tunnel_type': w0[30:32],
        'vif': w1[0:8],
        'vrf': w1[8:12],
        'tun_id': w1[12:16],
        'l3_offset': w1[16:22],
        'l4_offset': w1[22:29],
        'vlan_id': w2[0:12],
        'l4_proto': w2[16:24],
        'recirc_cnt': w2[24:26],
        'tcp_flags': w2[26:32],
        'flow_hash': w3,
    }
