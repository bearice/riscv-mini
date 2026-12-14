"""Migen simulations for the low-area CDC helpers in cdc_lean.py.

CounterMirror must only ever publish values a counter really held, refresh every
counter, and keep tracking after either side resets. LeanBusSynchronizer must
deliver coherent words (all fields from the same source cycle).
"""
import random
import unittest

from migen import *
from migen.sim import run_simulation, passive

from gateware.machines.mega138k_ae350.cdc_lean import CounterMirror, LeanBusSynchronizer


class _MirrorDUT(Module):
    # Counter k lives in its own range (k << 24 and up, reset to that base), so a
    # value published into another counter's slot is always detected.
    def __init__(self, n=5, width=32):
        self.clock_domains.cd_sys = ClockDomain()
        self.clock_domains.cd_src = ClockDomain()
        self.counters = [Signal(width, reset=(k + 1) << 24, name=f'cnt{k}') for k in range(n)]
        self.inc = Signal(n)
        for k, c in enumerate(self.counters):
            self.sync.src += If(self.inc[k], c.eq(c + (k + 1)))
        self.submodules.mirror = CounterMirror(self.counters, 'src')


class CounterMirrorTest(unittest.TestCase):
    def _run(self, src_period, sys_period, reset_src_at=None, reset_sys_at=None):
        n = len(_MirrorDUT().counters)
        dut = _MirrorDUT(n)
        history = [set([0, (k + 1) << 24]) for k in range(n)]
        seen = [[] for _ in range(n)]
        rnd = random.Random(src_period * 7 + sys_period + (reset_src_at or 0) + 3 * (reset_sys_at or 0))

        def pulse(domain, at):
            cycle = 0
            while True:
                if cycle == at:
                    yield domain.rst.eq(1)
                if cycle == at + 2:
                    yield domain.rst.eq(0)
                yield
                cycle += 1

        @passive
        def driver():
            while True:
                yield dut.inc.eq(rnd.getrandbits(n))
                yield
                for k in range(n):
                    history[k].add((yield dut.counters[k]))

        def checker():
            for _ in range(2500):
                yield
                for k in range(n):
                    v = yield dut.mirror.o[k]
                    if not seen[k] or seen[k][-1] != v:
                        seen[k].append(v)
            for k in range(n):
                for v in seen[k]:
                    self.assertIn(v, history[k], f'slot {k} published {v:#x}, never held by counter {k}')
                self.assertGreater(len(seen[k]), 10, f'counter {k} not refreshed')

        gens = {'src': [driver()], 'sys': [checker()]}
        if reset_src_at is not None:
            gens['src'].append(passive(pulse)(dut.cd_src, reset_src_at))
        if reset_sys_at is not None:
            gens['sys'].append(passive(pulse)(dut.cd_sys, reset_sys_at))
        run_simulation(dut, gens, clocks={'src': src_period, 'sys': sys_period})

    def test_faster_source(self):
        self._run(src_period=13, sys_period=20)

    def test_slower_source(self):
        self._run(src_period=31, sys_period=10)

    def test_source_reset_every_phase(self):
        # A source-only reset at each phase of a round trip (one trip is under
        # ~12 source cycles here) must not mislabel or stall the mirror.
        for at in range(300, 324):
            self._run(src_period=13, sys_period=20, reset_src_at=at)

    def test_destination_reset_every_phase(self):
        for at in range(200, 216):
            self._run(src_period=13, sys_period=20, reset_sys_at=at)

    def test_both_resets(self):
        for at in range(200, 210):
            self._run(src_period=31, sys_period=10, reset_src_at=at, reset_sys_at=at * 3 + 1)


class _BusDUT(Module):
    def __init__(self):
        self.clock_domains.cd_a = ClockDomain()
        self.clock_domains.cd_b = ClockDomain()
        self.word = Signal(16)
        self.sync.a += self.word.eq(self.word + 1)
        self.submodules.bs = LeanBusSynchronizer(64, 'a', 'b')
        # Four copies of the same word: any tear shows as unequal fields.
        self.comb += self.bs.i.eq(Cat(self.word, self.word, self.word, self.word))


class LeanBusSynchronizerTest(unittest.TestCase):
    def _run(self, pa, pb):
        dut = _BusDUT()
        outs = []

        def checker():
            for _ in range(3000):
                yield
                outs.append((yield dut.bs.o))

        @passive
        def reset_a():
            for _ in range(400):
                yield
            yield dut.cd_a.rst.eq(1)
            yield
            yield dut.cd_a.rst.eq(0)

        run_simulation(dut, {'a': [reset_a()], 'b': [checker()]}, clocks={'a': pa, 'b': pb})
        values = []
        for o in outs:
            f = [(o >> (16 * i)) & 0xFFFF for i in range(4)]
            self.assertEqual(len(set(f)), 1, f'torn word {o:#x}')
            values.append(f[0])
        self.assertGreater(len(set(values)), 50)
        # The source counter restarts once on its reset; values rise otherwise.
        drops = sum(1 for x, y in zip(values, values[1:]) if y < x)
        self.assertLessEqual(drops, 1)

    def test_fast_to_slow(self):
        self._run(7, 20)

    def test_slow_to_fast(self):
        self._run(23, 10)


if __name__ == '__main__':
    unittest.main()
