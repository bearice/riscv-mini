"""Cross-check the Linux driver's hash LPM core against lpm_model.py.

firmware/linux/riscv_mini_ae350_router_lpm.h is built in user space
(router_lpm_harness.c). Random route adds, changes and deletes go through it;
its table writes are applied to an emulation of the hardware tables that
hashes with lpm_model's H3 rows. After every write, addresses inside the
changed route resolve to their result before or after the update (hitless);
after every update, sampled addresses resolve exactly as a reference
longest-prefix match over the installed routes.
"""
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import (  # noqa: E402
    FAMILIES, HASH_ROWS, N_BUCKETS, bucket_index, hash_input, prefix_mask, slot_bits,
    SUB_BUCKET, SUB_TCAM, SUB_STASH, SUB_CONFIG, SUB_MASK,
)

ENOSPC, E2BIG, ENOENT = 28, 7, 2


def fast_bucket(fam, way, prefix, vrf, cls):
    x = hash_input(fam, prefix, vrf, cls)
    b = 0
    for i, row in enumerate(HASH_ROWS[fam][way]):
        b |= ((x & row).bit_count() & 1) << i
    return b


class HwTables:
    """What the hardware holds, from the table commands alone."""

    def __init__(self, fam):
        p = FAMILIES[fam]
        self.fam, self.kb, self.slots = fam, p['kb'], p['slots']
        self.sw = slot_bits(self.kb)
        self.buckets = [[0] * N_BUCKETS for _ in range(2)]
        self.stash = [0] * p['n_stash']
        self.tcam = [[0] * 5 for _ in range(p['n_tcam'])]
        self.enable, self.len_a, self.len_b = 0, 0, 0
        self.masks = [0, 0]

    def write(self, sub, addr, d):
        word = sum(x << (32 * i) for i, x in enumerate(d))
        if sub == SUB_BUCKET:
            self.buckets[(addr >> 9) & 1][addr & 511] = word
        elif sub == SUB_STASH:
            self.stash[addr] = word
        elif sub == SUB_TCAM:
            self.tcam[addr] = list(d)
        elif sub == SUB_CONFIG:
            self.enable, self.len_a, self.len_b = d[0] & 1, (d[0] >> 8) & 0xFF, (d[0] >> 16) & 0xFF
        elif sub == SUB_MASK:
            self.masks[addr & 1] = word
        else:
            raise AssertionError(f'bad sub-table {sub}')

    def _slots(self, word, n):
        m = (1 << self.sw) - 1
        for i in range(n):
            s = (word >> (self.sw * i)) & m
            kb = self.kb
            yield (s & ((1 << kb) - 1), (s >> kb) & 0xF, (s >> (kb + 4)) & 1,
                   (s >> (kb + 5)) & 0xFF, (s >> (kb + 13)) & 3)

    def lookup(self, vrf, addr):
        if not self.enable:
            return None
        best = None
        for cls, cl in ((0, self.len_a), (1, self.len_b)):
            mask = self.masks[cls]
            assert mask == prefix_mask(self.kb, cl)
            key = addr & mask
            words = [self.buckets[w][fast_bucket(self.fam, w, key, vrf, cls)] for w in (0, 1)]
            cands = [s for w in words for s in self._slots(w, self.slots)]
            cands += [s for w in self.stash for s in self._slots(w, 1)]
            hits = {(nh, act - 1) for (p, v, c, nh, act) in cands
                    if act and p == key and v == vrf and c == cls}
            assert len(hits) <= 1, f'conflicting duplicates {hits}'
            if hits:
                nh, act = hits.pop()
                cand = (cl, 0, (act, nh))
                best = cand if best is None or cand[:2] > best[:2] else best
        for d in self.tcam:
            if not d[2] & 1 or ((d[2] >> 4) & 0xF) != vrf:
                continue
            if self.kb == 32:
                hit = (addr & d[3]) == d[0]
            else:
                hit = ((addr >> 64) & ((d[3] << 32) | d[4])) == ((d[0] << 32) | d[1])
            if hit:
                cand = ((d[2] >> 16) & 0xFF, 1, ((d[2] >> 1) & 3, (d[2] >> 8) & 0xFF))
                best = cand if best is None or cand[:2] > best[:2] else best
                break
        return None if best is None else best[2]


def ref_lookup(routes, kb, vrf, addr):
    for plen in range(kb, -1, -1):
        val = routes.get((vrf, addr & prefix_mask(kb, plen), plen))
        if val is not None:
            return val
    return None


class Harness:
    def __init__(self, exe):
        self.proc = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

    def run(self, line):
        """Send one command; return (writes, ret, used, n_tcam)."""
        self.proc.stdin.write(line + '\n')
        self.proc.stdin.flush()
        writes = []
        while True:
            out = self.proc.stdout.readline().split()
            if not out:
                raise AssertionError('harness died')
            if out[0] == 'W':
                v = [int(x, 16) for x in out[1:]]
                writes.append((v[0], v[1], v[2:7]))
            else:
                return writes, int(out[1]), int(out[2]), int(out[3])

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()


class LPMDriverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.exe = str(Path(cls.tmp.name) / 'lpm')
        subprocess.run(['cc', '-std=gnu11', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                        '-I' + str(ROOT / 'firmware/linux'),
                        str(Path(__file__).with_name('router_lpm_harness.c')), '-o', cls.exe], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def drive(self, fam, ops, sample_extra=64, seed=0):
        rnd = random.Random(seed)
        kb = FAMILIES[fam]['kb']
        hw = HwTables(fam)
        h = Harness(self.exe)
        routes = {}
        stats = dict(ok=0, refused=0, full=0, tcam_max=0, used_max=0)
        writes, ret, *_ = h.run(f'init {fam}')
        self.assertEqual(ret, 0)
        for w in writes:
            hw.write(*w)

        def samples(vrf, pfx, plen, n=6):
            out = [pfx, pfx | ((1 << (kb - plen)) - 1)]
            for _ in range(n):
                out.append(pfx | (rnd.getrandbits(kb - plen) if plen < kb else 0))
            return [(vrf, a) for a in out]

        for op in ops:
            kind, vrf, pfx, plen = op[:4]
            old = dict(routes)
            if kind == 'add':
                act, nh, soft = op[4:]
                line = f'add {vrf} {plen} {act} {nh} {int(soft)} {pfx:x}'
            elif kind == 'chg':
                act, nh = op[4:]
                line = f'chg {vrf} {plen} {act} {nh} {pfx:x}'
            else:
                line = f'del {vrf} {plen} {pfx:x}'
            writes, ret, used, ntcam = h.run(line)
            stats['tcam_max'] = max(stats['tcam_max'], ntcam)
            stats['used_max'] = max(stats['used_max'], used)
            key = (vrf, pfx, plen)
            if ret == 0:
                stats['ok'] += 1
                if kind == 'del':
                    routes.pop(key)
                else:
                    routes[key] = (act, nh)
            else:
                self.assertIn(-ret, (ENOSPC, E2BIG, ENOENT, 17), line)
                self.assertEqual(writes, [], f'{line}: failed update wrote the hardware')
                stats['refused' if -ret == ENOSPC else 'full'] += 1
                if -ret == ENOENT:
                    self.assertNotIn(key, routes)
                continue
            pts = samples(vrf, pfx, plen)
            for w in writes:
                hw.write(*w)
                for v, a in pts:
                    got = hw.lookup(v, a)
                    self.assertIn(got, (ref_lookup(old, kb, v, a), ref_lookup(routes, kb, v, a)),
                                  f'{line}: transient result for {a:x} after write {w}')
            for v, a in pts + [(rnd.randrange(3), rnd.getrandbits(kb)) for _ in range(4)]:
                self.assertEqual(hw.lookup(v, a), ref_lookup(routes, kb, v, a), f'{line}: {a:x}')
        # full sweep: every route's span edges and random addresses
        pts = []
        for (v, pfx, plen) in routes:
            pts += samples(v, pfx, plen, 2)
        pts += [(rnd.randrange(3), rnd.getrandbits(kb)) for _ in range(sample_extra)]
        for v, a in pts:
            self.assertEqual(hw.lookup(v, a), ref_lookup(routes, kb, v, a), f'final {a:x}')
        h.close()
        return routes, stats

    def random_ops(self, fam, n, seed, lengths, n_vrf=2, del_frac=0.25, soft_frac=0.2, base_bits=None):
        rnd = random.Random(seed)
        kb = FAMILIES[fam]['kb']
        live = []
        ops = []
        for _ in range(n):
            r = rnd.random()
            if live and r < del_frac:
                key = live.pop(rnd.randrange(len(live)))
                ops.append(('del', *key))
            elif live and r < del_frac + 0.1:
                key = rnd.choice(live)
                ops.append(('chg', *key, rnd.randrange(3), rnd.randrange(256)))
            else:
                plen = rnd.choice(lengths)
                # cluster prefixes so routes overlap: shared high bits
                hi = rnd.getrandbits(base_bits or 6) << (kb - (base_bits or 6))
                addr = hi | rnd.getrandbits(kb - (base_bits or 6))
                pfx = addr & prefix_mask(kb, plen)
                vrf = rnd.randrange(n_vrf)
                key = (vrf, pfx, plen)
                if key in live:
                    continue
                soft = plen == kb and rnd.random() < soft_frac
                ops.append(('add', vrf, pfx, plen, rnd.randrange(3), rnd.randrange(256), soft))
                live.append(key)
        return ops

    def test_hash_matches_model(self):
        rnd = random.Random(3)
        for fam in ('v4', 'v6'):
            kb = FAMILIES[fam]['kb']
            for _ in range(200):
                args = (rnd.randrange(2), rnd.getrandbits(kb), rnd.randrange(16), rnd.randrange(2))
                self.assertEqual(fast_bucket(fam, *args), bucket_index(fam, *args))

    def test_v4_overlapping(self):
        lengths = [8, 16, 19, 20, 21, 22, 23, 24, 24, 24, 26, 28, 29, 30, 31, 32, 32, 32]
        for seed in range(4):
            ops = self.random_ops('v4', 600, seed, lengths, base_bits=10)
            self.drive('v4', ops, seed=seed)

    def test_v6_overlapping(self):
        lengths = [32, 48, 60, 61, 62, 63, 64, 64, 64, 124, 126, 127, 128, 128, 128]
        for seed in range(3):
            ops = self.random_ops('v6', 400, seed, lengths, base_bits=12)
            self.drive('v6', ops, seed=seed)

    def test_v4_fill(self):
        """Fill to the cuckoo limit: hash failures fall to the TCAM, then refuse."""
        rnd = random.Random(7)
        ops, seen = [], set()
        while len(ops) < 2300:
            plen = rnd.choice([24, 32])
            pfx = rnd.getrandbits(32) & prefix_mask(32, plen)
            if (pfx, plen) in seen:
                continue
            seen.add((pfx, plen))
            ops.append(('add', 0, pfx, plen, 0, rnd.randrange(256), plen == 32 and rnd.random() < 0.3))
        routes, stats = self.drive('v4', ops, sample_extra=256, seed=7)
        self.assertGreater(stats['used_max'], 0.85 * 2048, stats)
        self.assertGreater(stats['full'] + stats['refused'], 0, stats)
        # then delete everything
        dels = [('del', *k) for k in routes]
        rnd.shuffle(dels)
        self.drive('v4', ops[:0] + [o for o in ops if o[0] == 'add'] + dels, seed=8)

    def test_v6_fill(self):
        rnd = random.Random(9)
        ops, seen = [], set()
        while len(ops) < 1100:
            plen = rnd.choice([64, 128])
            pfx = rnd.getrandbits(128) & prefix_mask(128, plen)
            if (pfx, plen) in seen:
                continue
            seen.add((pfx, plen))
            ops.append(('add', rnd.randrange(2), pfx, plen, 0, rnd.randrange(256), False))
        routes, stats = self.drive('v6', ops, sample_extra=256, seed=9)
        self.assertGreater(stats['used_max'], 0.85 * 1024, stats)


if __name__ == '__main__':
    unittest.main()
