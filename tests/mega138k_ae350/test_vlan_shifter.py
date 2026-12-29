"""VlanShifter (router egress stage 2): 802.1Q push/pop on the 128-bit beat stream.

Random frame lengths (every last-beat byte count), push/pop/pass mixes and random
source/sink stalls, checked byte-exact against a Python model.
"""
import random
import unittest

from migen import passive, run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.rewriter import VlanShifter


def model(frame, op, vid):
    if len(frame) <= 16:
        return frame
    if op == 'push':
        return frame[:12] + bytes([0x81, 0x00, vid >> 8, vid & 0xFF]) + frame[12:]
    if op == 'pop':
        return frame[:12] + frame[16:]
    return frame


def beats(frame):
    out = []
    for i in range(0, len(frame), 16):
        chunk = frame[i:i + 16]
        out.append((int.from_bytes(chunk.ljust(16, b'\0'), 'little'), (1 << len(chunk)) - 1,
                    i == 0, i + 16 >= len(frame)))
    return out


class TestVlanShifter(unittest.TestCase):
    def _run(self, cases, src_stall, sink_stall, seed):
        dut = VlanShifter()
        rng = random.Random(seed)
        got = []

        def src():
            for frame, op, vid in cases:
                for data, keep, first, last in beats(frame):
                    while rng.random() < src_stall:
                        yield dut.sink.valid.eq(0)
                        yield
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(data)
                    yield dut.sink.keep.eq(keep)
                    yield dut.sink.first.eq(first)
                    yield dut.sink.last.eq(last)
                    yield dut.push.eq(op == 'push')
                    yield dut.pop.eq(op == 'pop')
                    yield dut.vid.eq(vid)
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
            yield dut.sink.valid.eq(0)

        @passive
        def sink():
            cur = b''
            while True:
                rdy = int(rng.random() >= sink_stall)
                yield dut.source.ready.eq(rdy)
                yield
                if rdy and (yield dut.source.valid):
                    keep = yield dut.source.keep
                    data = yield dut.source.data
                    first = yield dut.source.first
                    last = yield dut.source.last
                    n = bin(keep).count('1')
                    self.assertEqual(keep, (1 << n) - 1, 'keep not contiguous')
                    if not last:
                        self.assertEqual(n, 16, 'short non-last beat')
                    self.assertEqual(bool(first), cur == b'', 'first flag')
                    cur += data.to_bytes(16, 'little')[:n]
                    if last:
                        got.append(cur)
                        cur = b''

        def wait():
            for _ in range(20 * sum(len(c[0]) // 16 + 3 for c in cases) + 200):
                if len(got) == len(cases):
                    return
                yield

        run_simulation(dut, [src(), sink(), wait()])
        self.assertEqual(len(got), len(cases))
        for i, ((frame, op, vid), g) in enumerate(zip(cases, got)):
            self.assertEqual(g.hex(), model(frame, op, vid).hex(), f'frame {i} op {op} len {len(frame)}')

    def _cases(self, seed, n):
        rng = random.Random(seed)
        cases = []
        for i in range(n):
            ln = rng.choice([17, 18, 20, 21, 28, 29, 31, 32, 33, 36, 37, 44, 45, 47, 48, 60, 64,
                             rng.randrange(16, 200), 8, 16])
            frame = bytes(rng.randrange(256) for _ in range(ln))
            cases.append((frame, rng.choice(['push', 'pop', 'pass']), rng.randrange(4096)))
        return cases

    def test_back_to_back(self):
        self._run(self._cases(1, 120), 0.0, 0.0, 1)

    def test_stalls(self):
        self._run(self._cases(2, 120), 0.3, 0.3, 2)

    def test_every_tail_length(self):
        cases = [(bytes(range(ln)), op, 0xABC) for ln in range(17, 66)
                 for op in ('push', 'pop', 'pass')]
        self._run(cases, 0.0, 0.5, 3)


if __name__ == '__main__':
    unittest.main()
