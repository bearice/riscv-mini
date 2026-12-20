"""TunnelEngine (VXLAN decap): all outer formats, inner lengths, drops, backpressure.

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/tunnel_engine_test.py
"""
import random
import unittest

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import passive, run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.tunnel import TunnelEngine

# (name, outer header bytes before UDP, l4_offset)
OUTER = [('v4', 34), ('v4tag', 38), ('v6', 54), ('v6tag', 58)]


def vxlan_frame(rng, l4_off, inner):
    """Outer bytes are random filler of the right length; the engine only uses l4_offset."""
    hdr = bytes(rng.randrange(256) for _ in range(l4_off + 16))
    return hdr + inner


def inner_frame(rng, n, vlan=False):
    et = b'\x81\x00' if vlan else rng.choice([b'\x08\x00', b'\x86\xdd', b'\x08\x06'])
    body = bytes(rng.randrange(256) for _ in range(max(0, n - 14)))
    return (bytes(rng.randrange(256) for _ in range(12)) + et + body)[:n]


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


def run(seed, n=40, in_gap=0.2, out_stall=0.3):
    rng = random.Random(seed)
    dut = TunnelEngine(queue_depth=512, queue_frames=16, out_depth=512)
    cases = []
    for _ in range(n):
        name, l4 = rng.choice(OUTER)
        kind = rng.random()
        if kind < 0.1:
            inner = inner_frame(rng, rng.randint(14, 200), vlan=True)
            ok = False
        elif kind < 0.15:
            inner = inner_frame(rng, rng.randint(1, 13))
            ok = False
        else:
            inner = inner_frame(rng, rng.randint(14, 1500))
            ok = True
        cases.append((vxlan_frame(rng, l4, inner), l4, rng.randrange(16), inner, ok))
    expected = [(inner, tid) for _, _, tid, inner, ok in cases if ok]
    got = []
    # The queue trusts its producer to reserve room (router_top does it at S4); emulate it.
    st = {'done': False, 'res_beats': 0, 'res_frames': 0}

    def releaser():
        while True:
            yield
            st['res_beats'] -= (yield dut.pop_beat)
            st['res_frames'] -= (yield dut.pop_last)

    def writer():
        for frame, l4, tid, _, _ in cases:
            bl = beats(frame)
            while (st['res_beats'] + len(bl) > dut.QUEUE_DEPTH
                   or st['res_frames'] + 1 > dut.QUEUE_FRAMES):
                yield
            st['res_beats'] += len(bl)
            st['res_frames'] += 1
            for data, keep, last in bl:
                if rng.random() < in_gap:
                    yield dut.sink.valid.eq(0)
                    yield
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq(data)
                yield dut.sink.keep.eq(keep)
                yield dut.sink.last.eq(int(last))
                yield dut.sink_tun_id.eq(tid)
                yield dut.sink_l4_offset.eq(l4)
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
                    got.append((cur, (yield dut.source_tun_id)))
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
            for k, ((ei, et), (gi, gt)) in enumerate(zip(expected, got)):
                self.assertEqual(gt, et, f'seed {seed} frame {k} tun_id')
                self.assertEqual(gi.hex(), ei.hex(), f'seed {seed} frame {k} len {len(ei)}')

    def test_random(self):
        self.check()

    def test_line_rate(self):
        self.check(in_gap=0.0, out_stall=0.0, seeds=2)

    def test_slow_reader(self):
        self.check(out_stall=0.8, seeds=2, n=25)


if __name__ == '__main__':
    unittest.main()
