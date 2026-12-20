"""PacketParser IPIP/GRE classification (outer IPv4/IPv6, tagged/untagged).

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/test_parser_tunnel.py
"""
import unittest

from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.layout import TUN_GRE, TUN_IPIP, TUN_NONE, TUN_VXLAN
from gateware.machines.mega138k_ae350.peripherals.router.parser import PacketParser
from gateware.machines.mega138k_ae350.peripherals.router.tun_cam import fold_v6
from tunnel_pkts import KIND_GRE, KIND_IPIP, KIND_VXLAN, eth, inner_ip, ipv4, outer_frame

MAC_A = b'\x02\xaa\xbb\xcc\xdd\x01'
MAC_B = b'\x66\x77\x88\x99\xaa\xbb'
SRC4, DST4 = 0x0A000099, 0x0A000001
SRC6 = bytes.fromhex('20010db8000000020000000000000009')
DST6 = bytes.fromhex('20010db8000000010000000000000001')


def beats(frame):
    for off in range(0, len(frame), 16):
        chunk = frame[off:off + 16]
        yield int.from_bytes(chunk.ljust(16, b'\0'), 'little'), (1 << len(chunk)) - 1, off + 16 >= len(frame)


def parse(frames):
    dut = PacketParser(port_id=0)
    out = []

    def gen():
        yield dut.snoop_ready.eq(1)
        for f in frames:
            for word, keep, last in beats(f):
                yield dut.snoop_valid.eq(1)
                yield dut.snoop_data.eq(word)
                yield dut.snoop_keep.eq(keep)
                yield dut.snoop_last.eq(int(last))
                yield
                if (yield dut.meta_valid):
                    out.append((yield from snap()))
            yield dut.snoop_valid.eq(0)
            yield dut.snoop_last.eq(0)
            for _ in range(3):
                yield
                if (yield dut.meta_valid):
                    out.append((yield from snap()))

    def snap():
        return {
            'type': (yield dut.meta.tunnel_type),
            'ok': (yield dut.l3tun_ok),
            'vx': (yield dut.vxlan_ok),
            'src': (yield dut.tun_src),
            'v6': (yield dut.tun_v6),
            'key': (yield dut.gre_key_val),
            'k': (yield dut.meta.gre_key),
            'iv6': (yield dut.meta.tun_inner_v6),
            'l4': (yield dut.meta.l4_offset),
            'hdr_ok': (yield dut.l3_hdr_ok),
        }

    run_simulation(dut, gen())
    return out


class TestParserTunnel(unittest.TestCase):
    def test_ipip_gre_all_outer_formats(self):
        cases = []
        for v6 in (False, True):
            for vlan in (None, 0x123):
                for kind, key in ((KIND_IPIP, None), (KIND_GRE, None), (KIND_GRE, 0xDEADBEEF)):
                    for iv6 in (False, True):
                        inner = inner_ip(iv6, n_payload=30)
                        f = outer_frame(kind, inner, MAC_A, MAC_B, SRC6 if v6 else SRC4,
                                        DST6 if v6 else DST4, v6=v6, vlan=vlan, key=key, inner_v6=iv6)
                        cases.append((f, dict(v6=v6, vlan=vlan, kind=kind, key=key, iv6=iv6)))
        res = parse([f for f, _ in cases])
        self.assertEqual(len(res), len(cases))
        for (f, c), r in zip(cases, res):
            with self.subTest(**c):
                self.assertEqual(r['hdr_ok'], 1)
                self.assertEqual(r['type'], TUN_IPIP if c['kind'] == KIND_IPIP else TUN_GRE)
                self.assertEqual(r['ok'], 1)
                self.assertEqual(r['vx'], 0)
                self.assertEqual(r['v6'], int(c['v6']))
                src = fold_v6(SRC6) if c['v6'] else SRC4
                self.assertEqual(r['src'], src)
                self.assertEqual(r['iv6'], int(c['iv6']))
                self.assertEqual(r['k'], int(c['key'] is not None))
                if c['key'] is not None:
                    self.assertEqual(r['key'], c['key'])
                l4 = (54 if c['v6'] else 34) + (4 if c['vlan'] is not None else 0)
                self.assertEqual(r['l4'], l4)

    def test_rejected(self):
        inner = inner_ip(False, n_payload=30)
        frames = []
        # GRE with checksum present
        f = bytearray(outer_frame(KIND_GRE, inner, MAC_A, MAC_B, SRC4, DST4))
        f[34] |= 0x80
        frames.append(bytes(f))
        # GRE carrying Ethernet (gretap)
        f = bytearray(outer_frame(KIND_GRE, inner, MAC_A, MAC_B, SRC4, DST4))
        f[36:38] = b'\x65\x58'
        frames.append(bytes(f))
        # GRE version 1
        f = bytearray(outer_frame(KIND_GRE, inner, MAC_A, MAC_B, SRC4, DST4))
        f[35] |= 1
        frames.append(bytes(f))
        # fragmented outer IPv4
        frames.append(eth(MAC_A, MAC_B, 0x0800) + ipv4(SRC4, DST4, 4, inner, flags_frag=0x2000))
        # trailing bytes after the outer datagram of a frame larger than the minimum
        frames.append(outer_frame(KIND_IPIP, inner, MAC_A, MAC_B, SRC4, DST4, trailer=b'xyzw'))
        res = parse(frames)
        self.assertEqual(len(res), len(frames))
        for i, r in enumerate(res):
            with self.subTest(case=i):
                self.assertEqual(r['ok'], 0)

    def test_minimum_frame_padding_and_vxlan(self):
        # IPIP with a 20-byte inner header only: 54 bytes, padded to 60
        inner = ipv4(0xAC100005, 0xC0A83209, 59, b'', flags_frag=0)
        f = outer_frame(KIND_IPIP, inner, MAC_A, MAC_B, SRC4, DST4)
        padded = f + b'\0' * (60 - len(f))
        vx = outer_frame(KIND_VXLAN, eth(MAC_A, MAC_B, 0x0800) + inner_ip(False), MAC_A, MAC_B,
                         SRC4, DST4, vni=0x123456)
        res = parse([padded, vx])
        self.assertEqual(res[0]['ok'], 1)
        self.assertEqual(res[1]['type'], TUN_VXLAN)
        self.assertEqual(res[1]['vx'], 1)
        self.assertEqual(res[1]['ok'], 0)


if __name__ == '__main__':
    unittest.main()
