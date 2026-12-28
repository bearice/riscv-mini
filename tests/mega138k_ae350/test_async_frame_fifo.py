"""Dual-clock MAC <-> forwarding-engine frame FIFOs (Mac128AsyncFrameStore)."""
import random
import unittest

from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import (
    XGMAC128RxFrameFIFOAsync, XGMAC128TxFrameFIFOAsync,
)
from gateware.machines.mega138k_ae350.peripherals.ethernet_sfp_10g import FRAME_FIFO_BEATS, RX_RESERVE_BEATS
from gateware.machines.mega138k_ae350.peripherals.router.layout import MAX_FRAME_BEATS


def _frames(lengths):
    return [[(k << 16) | i for i in range(n)] for k, n in enumerate(lengths)]


def _run(dut, wdomain, rdomain, frames, wper, rper, **kw):
    return _run_with(dut, wdomain, rdomain, frames, wper, rper, **kw)


def _run_with(dut, wdomain, rdomain, frames, wper, rper, *, w_bubble=None, r_stall=None,
              nonstall=False, ifg=2, tail=1500, extra=None):
    """Write ``frames`` in ``wdomain``; read in ``rdomain``. Returns
    (frames read [(beats, error)], number of mid-frame read gaps)."""
    out, gaps = [], [0]
    done = [False]

    def writer():
        for _ in range(10):
            yield
        for k, beats in enumerate(frames):
            for i, d in enumerate(beats):
                if w_bubble and w_bubble(k, i):
                    yield dut.sink.valid.eq(0)
                    yield
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq(d)
                yield dut.sink.keep.eq(0xFFFF)
                yield dut.sink.last.eq(int(i == len(beats) - 1))
                yield
                while not nonstall and not (yield dut.sink.ready):
                    yield
            yield dut.sink.valid.eq(0)
            yield dut.sink.last.eq(0)
            for _ in range(ifg):
                yield
        for _ in range(tail):
            yield
        done[0] = True

    @passive
    def reader():
        cur, n = [], 0
        while True:
            stall = bool(r_stall and r_stall(n))
            n += 1
            yield dut.source.ready.eq(int(not stall))
            yield
            if (yield dut.source.valid) and (yield dut.source.ready):
                cur.append((yield dut.source.data))
                if (yield dut.source.last):
                    out.append((cur, (yield dut.source.error)))
                    cur = []
            elif cur and not stall:
                gaps[0] += 1

    gens = {wdomain: [writer()], rdomain: [reader()]}
    for dom, g in (extra or {}).items():
        gens[dom] += g
    run_simulation(dut, gens, clocks={wdomain: wper, rdomain: rper})
    return out, gaps[0]


class TestAsyncFrameFIFO(unittest.TestCase):
    def _tx(self, wper, rper, **kw):
        lengths = [4, 1, 5, 96, 2, 3, 40, 96, 7, 4, 1, 60]
        frames = _frames(lengths)
        dut = XGMAC128TxFrameFIFOAsync(depth=256, wdomain='rtr', rdomain='eth_xgmac')
        got, gaps = _run(dut, 'rtr', 'eth_xgmac', frames, wper, rper, **kw)
        self.assertEqual([g for g, _ in got], frames)
        self.assertEqual([e for _, e in got], [0] * len(frames))
        self.assertEqual(gaps, 0, 'MAC saw a bubble inside a frame')

    def test_tx_writer_faster_with_bubbles(self):
        self._tx(59, 64, w_bubble=lambda k, i: (k + i) % 3 == 1)

    def test_tx_writer_slower_with_bubbles(self):
        self._tx(71, 64, w_bubble=lambda k, i: (k * 7 + i) % 5 == 2)

    def test_tx_backpressure_when_full(self):
        # Reader far slower: the writer must stall on ready, nothing lost or reordered.
        self._tx(20, 64)

    def _rx(self, wper, rper, lengths, *, r_stall=None, depth=512, reserve=128, ifg=2):
        frames = _frames(lengths)
        dut = XGMAC128RxFrameFIFOAsync(depth=depth, reserve=reserve, wdomain='eth_xgmac', rdomain='rtr')
        drops = [0]
        got, gaps = _run(dut, 'eth_xgmac', 'rtr', frames, wper, rper,
                         r_stall=r_stall, nonstall=True, ifg=ifg, tail=depth * 8)
        return frames, got, gaps

    def test_rx_line_rate_into_faster_engine(self):
        """The engine clock is faster than the MAC: frames still reach it back to back."""
        frames, got, gaps = self._rx(64, 59, [4, 5, 96, 4, 4, 4, 96, 5, 4, 60, 4])
        self.assertEqual(got, [(f, 0) for f in frames])
        self.assertEqual(gaps, 0)

    def test_rx_engine_stalls_absorbed(self):
        rnd = random.Random(7)
        stalls = {n for n in range(4000) if rnd.random() < 0.3}
        frames, got, gaps = self._rx(64, 59, [96, 4, 4, 40, 96, 5, 4, 4, 96],
                                     r_stall=lambda n: n in stalls)
        self.assertEqual(got, [(f, 0) for f in frames])

    def test_rx_overload_drops_whole_frames(self):
        """Engine much slower than line rate: frames are dropped or truncated whole."""
        frames, got, _ = self._rx(64, 200, [96] * 12 + [6] * 8, depth=128, reserve=48)
        self.assertLess(len(got), len(frames))
        seen = []
        for beats, err in got:
            k = beats[0] >> 16
            self.assertEqual([b >> 16 for b in beats], [k] * len(beats))
            self.assertEqual(beats, frames[k][:len(beats)] if err else frames[k])
            seen.append(k)
        self.assertEqual(seen, sorted(set(seen)))

    # Production depths (ethernet_sfp_10g.FRAME_FIFO_BEATS) with jumbo frames
    def test_tx_jumbo_store_and_forward(self):
        """A maximum frame between small ones reaches the MAC whole, with no bubble."""
        lengths = [4, MAX_FRAME_BEATS, 1, 564, 5, MAX_FRAME_BEATS, 3]
        frames = _frames(lengths)
        dut = XGMAC128TxFrameFIFOAsync(depth=FRAME_FIFO_BEATS, wdomain='rtr', rdomain='eth_xgmac')
        got, gaps = _run(dut, 'rtr', 'eth_xgmac', frames, 71, 64,
                         w_bubble=lambda k, i: (k * 7 + i) % 5 == 2)
        self.assertEqual([g for g, _ in got], frames)
        self.assertEqual([e for _, e in got], [0] * len(frames))
        self.assertEqual(gaps, 0, 'MAC saw a bubble inside a frame')

    def test_rx_jumbo_under_stalls(self):
        """Engine stalls: frames up to the reserve are delivered whole or dropped whole;
        a longer one may also be truncated (marked bad), never corrupted or reordered."""
        rnd = random.Random(11)
        stalls = {n for n in range(20000) if rnd.random() < 0.45}
        lengths = [MAX_FRAME_BEATS, 4, 564, 4, 4, MAX_FRAME_BEATS, 40, MAX_FRAME_BEATS, 5, 200]
        frames, got, _ = self._rx(64, 59, lengths, r_stall=lambda n: n in stalls,
                                  depth=FRAME_FIFO_BEATS, reserve=RX_RESERVE_BEATS)
        seen = []
        for beats, err in got:
            k = beats[0] >> 16
            self.assertEqual([b >> 16 for b in beats], [k] * len(beats))
            if err:
                self.assertGreater(len(frames[k]), RX_RESERVE_BEATS)
                self.assertEqual(beats, frames[k][:len(beats)])
            else:
                self.assertEqual(beats, frames[k])
            seen.append(k)
        self.assertEqual(seen, sorted(set(seen)))
        self.assertIn(0, seen)

    def test_rx_jumbo_line_rate(self):
        """Back-to-back maximum frames into the faster engine all arrive whole."""
        frames, got, gaps = self._rx(64, 59, [MAX_FRAME_BEATS] * 3 + [4] * 3 + [MAX_FRAME_BEATS] * 2,
                                     depth=FRAME_FIFO_BEATS, reserve=RX_RESERVE_BEATS)
        self.assertEqual(got, [(f, 0) for f in frames])
        self.assertEqual(gaps, 0)

    def test_commit_pointer_crosses_as_held_bus(self):
        """The committed pointer jumps by a whole frame, so it must not cross as a Gray
        code (a synchronizer can catch a mix of old and new bits; on the board that
        stalled the MAC read inside a frame). It crosses as a bus held for a toggle
        handshake: it never changes while a transfer is in flight, and the read side
        only samples it after it has been stable for a read-clock cycle."""
        lengths = [95, 4, 95, 95, 5, 60, 95, 4, 4, 4, 95, 1, 95]
        frames = _frames(lengths)
        for wper, rper in ((59, 64), (64, 59)):
            dut = XGMAC128TxFrameFIFOAsync(depth=256, wdomain='rtr', rdomain='eth_xgmac')
            st = dut.store
            errs = []
            hist = []

            @passive
            def wmon():
                prev = None
                while True:
                    x, req, ackw = (yield st._com_x), (yield st._com_req), (yield st._com_ack_w)
                    if prev is not None and prev[1] != prev[2] and x != prev[0]:
                        errs.append(f'com_x changed in flight {prev[0]} -> {x}')
                    prev = (x, req, ackw)
                    yield

            @passive
            def rmon():
                last = None
                while True:
                    x, req_r, ack = (yield st._com_x), (yield st._com_req_r), (yield st._com_ack)
                    if req_r != ack:
                        hist.append(x)
                        if last != x:
                            errs.append(f'sampled com_x {x} not stable (was {last})')
                    last = x
                    yield

            got, gaps = _run_with(dut, 'rtr', 'eth_xgmac', frames, wper, rper,
                                  extra={'rtr': [wmon()], 'eth_xgmac': [rmon()]})
            self.assertEqual([g for g, _ in got], frames)
            self.assertEqual(gaps, 0)
            self.assertEqual(errs, [])
            self.assertGreater(len(hist), 3)


if __name__ == '__main__':
    unittest.main()
