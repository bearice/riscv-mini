"""Packet builders and software reference models for the router tunnel tests.

Covers outer IPv4/IPv6 (optionally VLAN-tagged) carrying IPIP (4/41), GRE
(version 0, optional key) or VXLAN, the inner IPv4/IPv6 datagrams, and the
encapsulation template format of TunnelEngine (TABLE_ENCAP).
"""
import struct

KIND_IPIP = 0
KIND_GRE = 1
KIND_VXLAN = 2


def csum(data: bytes) -> int:
    if len(data) % 2:
        data += b'\0'
    s = 0
    for i in range(0, len(data), 2):
        s += (data[i] << 8) | data[i + 1]
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def eth(dmac, smac, ethertype, vlan=None):
    h = dmac + smac
    if vlan is not None:
        h += struct.pack('!HH', 0x8100, vlan)
    return h + struct.pack('!H', ethertype)


def ipv4(src, dst, proto, payload, ttl=64, ident=0, flags_frag=0x4000, ihl_opts=b''):
    """IPv4 datagram; src/dst are ints."""
    ihl = 5 + len(ihl_opts) // 4
    h = bytearray(struct.pack('!BBHHHBBHII', 0x40 | ihl, 0, ihl * 4 + len(payload), ident,
                              flags_frag, ttl, proto, 0, src, dst) + ihl_opts)
    struct.pack_into('!H', h, 10, csum(bytes(h)))
    return bytes(h) + payload


def ipv6(src, dst, nh, payload, hlim=64):
    """IPv6 datagram; src/dst are 16-byte strings."""
    return struct.pack('!IHBB', 0x60000000, len(payload), nh, hlim) + src + dst + payload


def udp(sport, dport, payload, cs=0):
    return struct.pack('!HHHH', sport, dport, 8 + len(payload), cs) + payload


def gre(proto, payload, key=None):
    flags = 0x2000 if key is not None else 0
    h = struct.pack('!HH', flags, proto)
    if key is not None:
        h += struct.pack('!I', key)
    return h + payload


def vxlan_hdr(vni, payload):
    return struct.pack('!BBHI', 0x08, 0, 0, vni << 8) + payload


def inner_ip(v6, ttl=64, n_payload=20, src4=0xAC100005, dst4=0xC0A83209,
             src6=bytes.fromhex('fd000000000000000000000000000005'),
             dst6=bytes.fromhex('fd000000000000010000000000000009'), seed=0):
    body = udp(1000, 2000, bytes((seed + i) & 0xFF for i in range(n_payload)))
    if v6:
        return ipv6(src6, dst6, 17, body, hlim=ttl)
    return ipv4(src4, dst4, 17, body, ttl=ttl, ident=0x1234, flags_frag=0)


def ip_ttl_dec(ip):
    """Inner datagram after TTL/Hop Limit - 1 (IPv4 header checksum recomputed)."""
    b = bytearray(ip)
    if b[0] >> 4 == 4:
        b[8] -= 1
        b[10:12] = b'\0\0'
        ihl = (b[0] & 15) * 4
        struct.pack_into('!H', b, 10, csum(bytes(b[:ihl])))
    else:
        b[7] -= 1
    return bytes(b)


def outer_frame(kind, inner_ip_or_frame, dmac, smac, src, dst, v6=False, vlan=None,
                key=None, vni=0, inner_v6=None, ttl=64, sport=49152, trailer=b''):
    """Tunnel frame. For IPIP/GRE pass the inner IP datagram, for VXLAN the inner
    Ethernet frame. src/dst: ints for IPv4, 16-byte strings for IPv6."""
    if kind == KIND_IPIP:
        proto = 41 if inner_v6 else 4
        payload = inner_ip_or_frame
    elif kind == KIND_GRE:
        proto = 47
        payload = gre(0x86DD if inner_v6 else 0x0800, inner_ip_or_frame, key)
    else:
        proto = 17
        payload = udp(sport, 4789, vxlan_hdr(vni, inner_ip_or_frame))
    if v6:
        ip = ipv6(src, dst, proto, payload, hlim=ttl)
        et = 0x86DD
    else:
        ip = ipv4(src, dst, proto, payload, ttl=ttl)
        et = 0x0800
    return eth(dmac, smac, et, vlan) + ip + trailer


# ---------------------------------------------------------------------------
# Encapsulation templates (TABLE_ENCAP)
# ---------------------------------------------------------------------------

def template(kind, v6, outer_dmac, outer_smac, src, dst, ttl=64, key=None, vni=0,
             inner_dmac=b'', inner_smac=b''):
    """Header bytes as stored in the template RAM and the template meta word fields.

    Length fields, the inner protocol (IPIP), GRE protocol type, UDP source port and
    the VXLAN inner EtherType are patched per packet; the IPv4 header checksum is
    stored over a header with total length 0 (and protocol 0 for IPIP).
    """
    proto = {KIND_IPIP: 0, KIND_GRE: 47, KIND_VXLAN: 17}[kind]
    if kind == KIND_GRE:
        l4 = gre(0, b'', key)
    elif kind == KIND_VXLAN:
        l4 = udp(0, 4789, b'')[:4] + b'\0\0\0\0' + vxlan_hdr(vni, b'') + inner_dmac + inner_smac + b'\0\0'
    else:
        l4 = b''
    if v6:
        ip = struct.pack('!IHBB', 0x60000000, 0, proto, ttl) + src + dst
        et = 0x86DD
    else:
        ip = bytearray(struct.pack('!BBHHHBBHII', 0x45, 0, 0, 0, 0x4000, ttl, proto, 0, src, dst))
        struct.pack_into('!H', ip, 10, csum(bytes(ip)))
        ip = bytes(ip)
        et = 0x0800
    hdr = eth(outer_dmac, outer_smac, et) + ip + l4
    return hdr


def template_words(hdr):
    """Six 128-bit table words (little-endian byte order within a word)."""
    hdr = hdr.ljust(96, b'\0')
    return [int.from_bytes(hdr[16 * i:16 * i + 16], 'little') for i in range(6)]


def template_meta(kind, v6, hdr, utun):
    """Template meta word (word 7, data0): valid, kind, v6, underlay tun_id, header
    length and the stored IPv4 header checksum."""
    cs = 0 if v6 else struct.unpack_from('!H', hdr, 24)[0]
    return 1 | (kind << 1) | (int(v6) << 3) | (utun << 4) | (len(hdr) << 8) | (cs << 16)


def encap_expected(kind, v6, hdr, inner_frame, l3_off, flow_hash, inner_v6):
    """Reference encapsulation: template header + inner datagram (TTL already applied)."""
    inner = inner_frame[l3_off:]
    h = bytearray(hdr)
    if kind == KIND_VXLAN:
        struct.pack_into('!H', h, len(h) - 2, 0x86DD if inner_v6 else 0x0800)
    out_len = len(h) + len(inner)
    ip0 = 14
    if v6:
        struct.pack_into('!H', h, ip0 + 4, out_len - 54)
        if kind == KIND_IPIP:
            h[ip0 + 6] = 41 if inner_v6 else 4
        l4 = 54
    else:
        struct.pack_into('!H', h, ip0 + 2, out_len - 14)
        if kind == KIND_IPIP:
            h[ip0 + 9] = 41 if inner_v6 else 4
        h[ip0 + 10:ip0 + 12] = b'\0\0'
        struct.pack_into('!H', h, ip0 + 10, csum(bytes(h[ip0:ip0 + 20])))
        l4 = 34
    if kind == KIND_GRE:
        struct.pack_into('!H', h, l4 + 2, 0x86DD if inner_v6 else 0x0800)
    if kind == KIND_VXLAN:
        struct.pack_into('!H', h, l4, 0xC000 | (flow_hash & 0x3FFF))
        struct.pack_into('!H', h, l4 + 4, out_len - l4)
    return bytes(h) + inner
