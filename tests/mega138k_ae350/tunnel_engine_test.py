"""TunnelEngine: VXLAN/IPIP/GRE decapsulation and template encapsulation.

Random mixes of every outer format (IPv4/IPv6, tagged/untagged, GRE with and
without key), inner lengths, encapsulation templates (IPIP/GRE/VXLAN over
IPv4/IPv6, tagged and untagged inner frames), drops and output backpressure.

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/tunnel_engine_test.py
"""
import random
import unittest

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import passive, run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_IPV4, L3_IPV6, TUN_GRE, TUN_IPIP, TUN_VXLAN,
)
from gateware.machines.mega138k_ae350.peripherals.router.tunnel import TunnelEngine
from tunnel_pkts import (
    KIND_GRE, KIND_IPIP, KIND_VXLAN, encap_expected, eth, inner_ip, ip_ttl_dec, outer_frame,
    template, template_meta, template_words,
)

ROUTER_MAC = b'\x02\xaa\xbb\xcc\xdd\x01'
PEER_MAC = b'\x66\x77\x88\x99\xaa\xbb'
SRC4, DST4 = 0x0A000099, 0x0A000001
SRC6 = bytes.fromhex('20010db8000000020000000000000009')
DST6 = bytes.fromhex('20010db8000000010000000000000001')

# (kind, outer v6, GRE key, underlay tun_id)
TEMPLATES = [
    (KIND_IPIP, False, None, 9),
    (KIND_IPIP, True, None, 10),
    (KIND_GRE, False, None, 11),
    (KIND_GRE, True, 0x01020304, 12),
    (KIND_VXLAN, False, None, 13),
    (KIND_VXLAN, True, None, 14),
    (KIND_GRE, False, 0xCAFEF00D, 15),
]
INVALID_TMPL = 7
INNER_DMAC = b'\x52\x54\x00\xaa\x00\x01'
INNER_SMAC = b'\x52\x54\x00\xaa\x00\x02'


def template_hdr(kind, v6, key):
    return template(kind, v6, ROUTER_MAC, b'\x02\x00\x00\x00\x00\x99', DST6 if v6 else DST4,
                    SRC6 if v6 else SRC4, ttl=65, key=key, vni=0x123456,
                    inner_dmac=INNER_DMAC, inner_smac=INNER_SMAC)


def beats(frame):
    out = []
    for i in range(0, len(frame), 16):
        chunk = frame[i:i + 16]
        out.append((int.from_bytes(chunk.ljust(16, b'\0'), 'little'), (1 << len(chunk)) - 1,
                    i + 16 >= len(frame)))
    return out


def _sim(dut, gens):
    fragment = dut.get_fragment()
    for special in fragment.specials:
        if isinstance(special, Memory):
            for port in special.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(special.width)
    run_simulation(fragment, gens)


def rand_inner_eth(rng, n, vlan=False):
    et = b'\x81\x00' if vlan else rng.choice([b'\x08\x00', b'\x86\xdd', b'\x08\x06'])
    body = bytes(rng.randrange(256) for _ in range(max(0, n - 14)))
    return (bytes(rng.randrange(256) for _ in range(12)) + et + body)[:n]


def make_case(rng, kinds):
    """(frame, meta dict, expected output or None, expected tun_id, expected recirc_cnt)"""
    op = rng.choice(kinds)
    tid = rng.randrange(16)
    meta = dict(tun_id=tid, recirc_cnt=0, rw_op=0, out_vlan=0, tunnel_type=0, l4_offset=0,
                l3_offset=14, gre_key=0, tun_inner_v6=0, l3_type=L3_IPV4, has_vlan=0,
                flow_hash=rng.getrandbits(32))
    if op == 'vxlan':
        v6, vlan = rng.random() < 0.5, rng.random() < 0.5
        l4 = (54 if v6 else 34) + 4 * vlan
        r = rng.random()
        if r < 0.1:
            # tagged inner: passed on (the pipeline drops recirculated tagged frames)
            inner, ok = rand_inner_eth(rng, rng.randint(14, 200), vlan=True), True
        elif r < 0.15:
            inner, ok = rand_inner_eth(rng, rng.randint(1, 13)), False
        else:
            inner, ok = rand_inner_eth(rng, rng.randint(14, 1500)), True
        frame = bytes(rng.randrange(256) for _ in range(l4 + 16)) + inner
        meta.update(tunnel_type=TUN_VXLAN, l4_offset=l4)
        return frame, meta, inner if ok else None, tid, 1
    if op in ('ipip', 'gre'):
        v6, vlan, iv6 = rng.random() < 0.5, rng.random() < 0.5, rng.random() < 0.5
        key = rng.getrandbits(32) if op == 'gre' and rng.random() < 0.5 else None
        inner = inner_ip(iv6, n_payload=rng.randint(0, 1400), seed=rng.randrange(256))
        kind = KIND_IPIP if op == 'ipip' else KIND_GRE
        frame = outer_frame(kind, inner, ROUTER_MAC, PEER_MAC, SRC6 if v6 else SRC4, DST6 if v6 else DST4,
                            v6=v6, vlan=0x55 if vlan else None, key=key, inner_v6=iv6)
        meta.update(tunnel_type=TUN_IPIP if op == 'ipip' else TUN_GRE, l4_offset=(54 if v6 else 34) + 4 * vlan,
                    l3_offset=18 if vlan else 14, gre_key=int(key is not None), tun_inner_v6=int(iv6),
                    l3_type=L3_IPV6 if v6 else L3_IPV4, has_vlan=int(vlan))
        expected = ROUTER_MAC + PEER_MAC + (b'\x86\xdd' if iv6 else b'\x08\x00') + inner
        return frame, meta, expected, tid, 1
    # encap
    t = rng.randrange(len(TEMPLATES) + 1)
    if t == len(TEMPLATES):
        t = INVALID_TMPL
    vlan, iv6 = rng.random() < 0.5, rng.random() < 0.5
    rc = rng.randrange(2)
    inner = inner_ip(iv6, ttl=rng.randint(2, 255), n_payload=rng.randint(0, 1380), seed=rng.randrange(256))
    frame = eth(ROUTER_MAC, PEER_MAC, 0x86DD if iv6 else 0x0800, 0x77 if vlan else None) + inner
    l3_off = 18 if vlan else 14
    meta.update(rw_op=0b011, out_vlan=t, l3_offset=l3_off, l3_type=L3_IPV6 if iv6 else L3_IPV4,
                has_vlan=int(vlan), recirc_cnt=rc)
    if t == INVALID_TMPL:
        return frame, meta, None, 0, rc + 1
    kind, v6, key, utun = TEMPLATES[t]
    hdr = template_hdr(kind, v6, key)
    rewritten = frame[:l3_off] + ip_ttl_dec(frame[l3_off:])
    expected = encap_expected(kind, v6, hdr, rewritten, l3_off, meta['flow_hash'], iv6)
    return frame, meta, expected, utun, rc + 1


def run(seed, n=40, in_gap=0.2, out_stall=0.3, kinds=('vxlan', 'ipip', 'gre', 'encap')):
    rng = random.Random(seed)
    dut = TunnelEngine(queue_depth=512, queue_frames=16)
    cases = [make_case(rng, kinds) for _ in range(n)]
    expected = [(exp, tid, rc) for _, _, exp, tid, rc in cases if exp is not None]
    got = []
    # The queue trusts its producer to reserve room (router_top does it at S4); emulate it.
    st = {'done': False, 'res_beats': 0, 'res_frames': 0}

    def releaser():
        while True:
            yield
            st['res_beats'] -= (yield dut.pop_beat)
            st['res_frames'] -= (yield dut.pop_last)

    def writer():
        for t, (kind, v6, key, utun) in enumerate(TEMPLATES + [(0, False, None, 0)]):
            hdr = template_hdr(kind, v6, key)
            for wi, word in enumerate(template_words(hdr)):
                yield dut.tmpl_wr_en.eq(1)
                yield dut.tmpl_wr_adr.eq(t * 8 + wi)
                yield dut.tmpl_wr_data.eq(word)
                yield
                yield dut.tmpl_wr_en.eq(0)   # at most one table write per two cycles
                yield
            meta_word = template_meta(kind, v6, hdr, utun) & ~(1 if t == INVALID_TMPL else 0)
            yield dut.tmpl_wr_adr.eq(t * 8 + 7)
            yield dut.tmpl_wr_data.eq(meta_word)
            yield dut.tmpl_wr_en.eq(1)
            yield
            yield dut.tmpl_wr_en.eq(0)
            yield
        yield dut.tmpl_wr_en.eq(0)
        yield
        for frame, meta, _, _, _ in cases:
            bl = beats(frame)
            while (st['res_beats'] + len(bl) > dut.QUEUE_DEPTH
                   or st['res_frames'] + 1 > dut.QUEUE_FRAMES):
                yield
            st['res_beats'] += len(bl)
            st['res_frames'] += 1
            for name, val in meta.items():
                yield getattr(dut.sink_meta, name).eq(val)
            yield dut.sink_meta.pkt_len.eq(len(frame))
            for data, keep, last in bl:
                if rng.random() < in_gap:
                    yield dut.sink.valid.eq(0)
                    yield
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq(data)
                yield dut.sink.keep.eq(keep)
                yield dut.sink.last.eq(int(last))
                yield
                while not (yield dut.sink.ready):
                    yield
            yield dut.sink.valid.eq(0)
        st['done'] = True

    def reader():
        cur = b''
        idle = 0
        while idle < 600:
            ready = int(rng.random() >= out_stall)
            yield dut.source.ready.eq(ready)
            yield
            if (yield dut.source.valid) and ready:
                data = yield dut.source.data
                keep = yield dut.source.keep
                nb = bin(keep).count('1')
                cur += data.to_bytes(16, 'little')[:nb]
                if (yield dut.source.last):
                    got.append((cur, (yield dut.source_tun_id), (yield dut.source_recirc)))
                    cur = b''
                idle = 0
            elif st['done']:
                idle += 1

    _sim(dut, [writer(), reader(), passive(releaser)()])
    return expected, got, cases


class TunnelEngineTest(unittest.TestCase):
    def check(self, **kw):
        for seed in range(kw.pop('seeds', 4)):
            expected, got, cases = run(seed, **kw)
            self.assertEqual(len(got), len(expected), f'seed {seed}')
            for k, ((ef, et, erc), (gf, gt, grc)) in enumerate(zip(expected, got)):
                self.assertEqual(gt, et, f'seed {seed} frame {k} tun_id')
                self.assertEqual(grc, erc, f'seed {seed} frame {k} recirc_cnt')
                self.assertEqual(gf.hex(), ef.hex(), f'seed {seed} frame {k} len {len(ef)}')

    def test_random(self):
        self.check()

    def test_vxlan_decap(self):
        self.check(kinds=('vxlan',), seeds=2)

    def test_l3_decap(self):
        self.check(kinds=('ipip', 'gre'), seeds=2)

    def test_encap(self):
        self.check(kinds=('encap',), seeds=3)

    def test_line_rate(self):
        self.check(in_gap=0.0, out_stall=0.0, seeds=2)

    def test_slow_reader(self):
        self.check(out_stall=0.8, seeds=2, n=25)


if __name__ == '__main__':
    unittest.main()
