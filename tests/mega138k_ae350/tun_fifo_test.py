"""StoreForwardFIFO: deferred commit/abort, no pre-commit publication, ordering.

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/tun_fifo_test.py
"""
import random
import unittest

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.tun_fifo import StoreForwardFIFO


def _run(seed, depth=64, n_frames=60, max_beats=20, decide_delay=6, src_stall=0.3, gap=0.2):
    rng = random.Random(seed)
    dut = StoreForwardFIFO(depth=depth, side_width=4, side_depth=4)
    # frames: (beats, ok, side); beat data encodes (frame, beat)
    frames = [(rng.randint(1, max_beats), rng.random() < 0.6, rng.randrange(16)) for _ in range(n_frames)]
    expected = [(i, b, s) for i, (b, ok, s) in enumerate(frames) if ok]
    state = {'decided': -1, 'out': [], 'cur': [], 'violations': [], 'done_tx': False}

    def writer():
        for i, (beats, ok, side) in enumerate(frames):
            for k in range(beats):
                if rng.random() < gap:
                    yield dut.sink.valid.eq(0)
                    while rng.random() < gap:
                        yield
                    yield
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq((i << 16) | k)
                yield dut.sink.keep.eq(0xFFFF)
                yield dut.sink.last.eq(int(k == beats - 1))
                same_cycle = (k == beats - 1) and decide_delay == 0
                yield dut.end_valid.eq(int(same_cycle))
                yield dut.end_ok.eq(int(ok))
                yield dut.sink_side.eq(side)
                yield
                while not (yield dut.sink.ready):
                    yield
                yield dut.end_valid.eq(0)
                if same_cycle:
                    state['decided'] = i
            yield dut.sink.valid.eq(0)
            if decide_delay:
                for _ in range(rng.randint(0, decide_delay)):
                    yield
                yield dut.end_valid.eq(1)
                yield dut.end_ok.eq(int(ok))
                yield dut.sink_side.eq(side)
                yield
                yield dut.end_valid.eq(0)
                state['decided'] = i
        state['done_tx'] = True

    def reader():
        idle = 0
        while idle < 400:
            ready = int(rng.random() >= src_stall)
            yield dut.source.ready.eq(ready)
            yield
            if (yield dut.source.valid) and ready:
                data = yield dut.source.data
                f, k = data >> 16, data & 0xFFFF
                if f > state['decided']:
                    state['violations'].append(('undecided', f, k))
                if not frames[f][1]:
                    state['violations'].append(('aborted', f, k))
                first = yield dut.source.first
                if first != (len(state['cur']) == 0):
                    state['violations'].append(('first', f, k))
                state['cur'].append((f, k))
                if (yield dut.source.last):
                    side = yield dut.source_side
                    fr = {x for x, _ in state['cur']}
                    beats = [y for _, y in state['cur']]
                    if len(fr) != 1 or beats != list(range(len(beats))):
                        state['violations'].append(('merge', state['cur'][:4]))
                    state['out'].append((f, len(beats), side))
                    state['cur'] = []
                idle = 0
            elif state['done_tx']:
                idle += 1

    fragment = dut.get_fragment()
    for special in fragment.specials:
        if isinstance(special, Memory):
            for port in special.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(special.width)
    run_simulation(fragment, [writer(), reader()])
    return expected, state, dut


class StoreForwardFIFOTest(unittest.TestCase):
    def check(self, **kw):
        for seed in range(kw.pop('seeds', 6)):
            expected, st, _ = _run(seed, **kw)
            self.assertEqual(st['violations'], [], f'seed {seed}')
            self.assertEqual(st['out'], expected, f'seed {seed}')

    def test_delayed_decision(self):
        self.check()

    def test_same_cycle_decision(self):
        self.check(decide_delay=0)

    def test_full_ring_backpressure(self):
        # frames up to depth - 1 beats (the registered almost-full keeps one slot), slow
        # reader: ring fills, writer must stall not drop
        self.check(depth=32, max_beats=31, src_stall=0.7, seeds=4)

    def test_line_rate(self):
        # no gaps, no stall: committed frames stream back to back
        self.check(gap=0.0, src_stall=0.0, decide_delay=0, seeds=3)


if __name__ == '__main__':
    unittest.main()
