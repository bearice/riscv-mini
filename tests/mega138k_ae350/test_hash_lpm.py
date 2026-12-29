"""Block-RAM hash LPM (hash_lpm.py) against the reference driver/LPM (lpm_model.py)."""
import random
import unittest

from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.layout import L3_IPV4, L3_IPV6
from gateware.machines.mega138k_ae350.peripherals.router.hash_lpm import HashLPM
from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import (
    FAMILIES, FamilyModel, TableFull, prefix_mask, SUB_BUCKET, SUB_CONFIG, config_data0,
    encode_bucket, words, bucket_index, encode_slot,
)


def _routes(fam, rnd, n):
    kb = FAMILIES[fam]['kb']
    if fam == 'v4':
        lens = [32] * 6 + [24] * 6 + list(range(25, 32)) + list(range(20, 24)) + [0, 8, 16]
    else:
        lens = [128] * 6 + [64] * 6 + list(range(124, 128)) + list(range(60, 64)) + [0, 48, 56]
    base = [rnd.getrandbits(kb) for _ in range(3)]
    routes = {}
    while len(routes) < n:
        plen = rnd.choice(lens)
        if rnd.random() < 0.7:
            shift = kb - 40 if kb == 128 else 0
            a = rnd.choice(base) ^ (rnd.getrandbits(12) << shift)
        else:
            a = rnd.getrandbits(kb)
        routes[(rnd.randrange(2), a & prefix_mask(kb, plen), plen)] = (rnd.randrange(3), rnd.randrange(256))
    return routes


def _write(dut, fam, sub, idx, data):
    yield dut.wr_en.eq(1)
    yield dut.wr_v6.eq(int(fam == 'v6'))
    yield dut.wr_addr.eq((sub << 12) | idx)
    yield dut.wr_data.eq(sum(w << (32 * i) for i, w in enumerate(data)))
    yield
    yield dut.wr_en.eq(0)


def _slots(n_req):
    """Request cycles of the shared pipeline at full density: port 0 at even cycles,
    port 1 at odd ones, each port every 4 cycles."""
    out, c = [], 0
    while len(out) < n_req:
        if c % 4 in (0, 1):
            out.append(c)
        c += 1
    return out


class TestHashLPM(unittest.TestCase):
    def _run(self, seed, n_routes=40, n_probe=6):
        rnd = random.Random(seed)
        tables = {}
        routes = {}
        models = {}
        for fam in ('v4', 'v6'):
            m = FamilyModel(fam, seed=seed)
            while True:
                r = _routes(fam, rnd, n_routes)
                try:
                    tables[fam] = m.build(r)
                    break
                except TableFull:
                    continue
            routes[fam], models[fam] = r, m
        reqs = []
        for fam in ('v4', 'v6'):
            kb = FAMILIES[fam]['kb']
            for (vrf, pfx, plen) in routes[fam]:
                for _ in range(n_probe):
                    reqs.append((fam, vrf, pfx | (rnd.getrandbits(kb - plen) if plen < kb else 0)))
            reqs += [(fam, rnd.randrange(2), rnd.getrandbits(kb)) for _ in range(30)]
        rnd.shuffle(reqs)
        # a disabled family misses everything
        reqs += [('v4', 0, 0)]

        dut = HashLPM()
        lk = dut.lookups[0]
        got = {}
        cycles = _slots(len(reqs))

        def gen():
            for fam in ('v4', 'v6'):
                for sub, idx, data in tables[fam].commands():
                    yield from _write(dut, fam, sub, idx, data)
            for _ in range(4):
                yield
            t = 0
            for i, (fam, vrf, addr) in enumerate(reqs):
                while t < cycles[i]:
                    yield lk.valid.eq(0)
                    yield
                    t += 1
                yield lk.valid.eq(1)
                yield lk.l3_type.eq(L3_IPV4 if fam == 'v4' else L3_IPV6)
                yield lk.vrf_id.eq(vrf)
                yield lk.dst_ip_v4.eq(addr if fam == 'v4' else rnd.getrandbits(32))
                yield lk.dst_ip_v6.eq(addr if fam == 'v6' else rnd.getrandbits(128))
                yield
                t += 1
            yield lk.valid.eq(0)
            for _ in range(HashLPM.LATENCY + 2):
                yield

        @passive
        def mon():
            hist = []
            while True:
                hist.append((yield lk.valid))
                if len(hist) > HashLPM.LATENCY and hist[-1 - HashLPM.LATENCY]:
                    n = sum(hist[:-1 - HashLPM.LATENCY])
                    got[n] = ((yield lk.hit), (yield lk.action), (yield lk.nexthop_id))
                yield

        run_simulation(dut, [gen(), mon()])
        bad = []
        for i, (fam, vrf, addr) in enumerate(reqs[:-1]):
            want = models[fam].lookup(routes[fam], vrf, addr)
            hit, act, nh = got[i]
            have = (act, nh) if hit else None
            if have != want:
                bad.append((fam, vrf, hex(addr), have, want))
        self.assertEqual(bad, [])
        self.assertEqual(got[len(reqs) - 1][0], 1 if models['v4'].lookup(routes['v4'], 0, 0) else 0)
        return tables

    def test_random_tables_full_density(self):
        for seed in (1, 2):
            t = self._run(seed)
            self.assertTrue(t['v4'].tcam and t['v6'].tcam)

    def test_family_disable_and_write_collision(self):
        """A bucket rewritten (same content) on the cycle it is read still answers; a
        disabled family misses."""
        fam = 'v4'
        m = FamilyModel(fam)
        addr = 0xC0A80105
        routes = {(0, addr, 32): (0, 7)}
        tbl = m.build(routes)
        key = (0, 0, addr)
        way = 0 if key in tbl.table[0][bucket_index(fam, 0, addr, 0, 0)] else 1
        b = bucket_index(fam, way, addr, 0, 0)
        word = encode_bucket(fam, [tbl.slot_word(k) for k in tbl.table[way][b]])
        dut = HashLPM()
        lk = dut.lookups[0]
        res = []

        def gen():
            for sub, idx, data in tbl.commands():
                yield from _write(dut, fam, sub, idx, data)
            for _ in range(4):
                yield
            for i in range(40):
                yield lk.valid.eq(int(i % 4 == 0))
                yield lk.l3_type.eq(L3_IPV4)
                yield lk.vrf_id.eq(0)
                yield lk.dst_ip_v4.eq(addr)
                # rewrite the bucket on every cycle: some write lands on the read edge
                yield dut.wr_en.eq(1)
                yield dut.wr_v6.eq(0)
                yield dut.wr_addr.eq((SUB_BUCKET << 12) | (way << 9) | b)
                yield dut.wr_data.eq(word)
                yield
                if i >= HashLPM.LATENCY and (i - HashLPM.LATENCY) % 4 == 0:
                    res.append(((yield lk.hit), (yield lk.nexthop_id)))
            yield dut.wr_en.eq(0)
            yield from _write(dut, fam, SUB_CONFIG, 0, [config_data0(0, 32, 24)])
            for _ in range(4):
                yield
            yield lk.valid.eq(1)
            yield
            yield lk.valid.eq(0)
            for _ in range(HashLPM.LATENCY - 1):
                yield
            res.append(((yield lk.hit), (yield lk.nexthop_id)))

        run_simulation(dut, gen())
        self.assertEqual(res[:-1], [(1, 7)] * (len(res) - 1))
        self.assertEqual(res[-1][0], 0)


if __name__ == '__main__':
    unittest.main()
