"""Unit tests for the 128-bit 78.125 MHz 10GBASE-R MAC and 64<->128 gearbox."""
import struct
import unittest
import zlib

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import run_simulation
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import (
    XGMIIRxMonitor,
    XGMAC128,
    XGMAC128RX,
    XGMAC128RxFrameFIFO,
    XGMAC128TxFrameFIFO,
    XGMIIGearbox64to128,
    XGMII_IDLE,
    XGMII_START,
    XGMII_TERM,
    XGMII_ERR,
    ETH_PREAMBLE,
    ETH_SFD,
    mac128_layout,
)


def _patch_write_only_ports(fragment):
    """Give write-only Memory ports (SyncFIFOBuffered) a dat_r for the pinned MemoryToArray."""
    for special in fragment.specials:
        if isinstance(special, Memory):
            for port in special.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(special.width)
    return fragment


def _make_frame(length, seed=0x10):
    return bytes((seed + i * 37) & 0xFF for i in range(length))


def _encode_xgmii_bytes(payload, start_pad_idles=0, corrupt_fcs=False, inject_err=False):
    """Build raw XGMII (byte, ctrl) stream for a frame with arbitrary leading idles."""
    assert start_pad_idles % 4 == 0
    fcs = zlib.crc32(payload) & 0xFFFFFFFF
    if corrupt_fcs:
        fcs ^= 0x00010000
    fcs_bytes = struct.pack("<I", fcs)
    stream = [(XGMII_IDLE, 1)] * start_pad_idles
    stream.append((XGMII_START, 1))
    stream.extend((ETH_PREAMBLE, 0) for _ in range(6))
    stream.append((ETH_SFD, 0))
    for idx, b in enumerate(payload):
        if inject_err and idx == 10:
            stream.append((XGMII_ERR, 1))
        else:
            stream.append((b, 0))
    for b in fcs_bytes:
        stream.append((b, 0))
    stream.append((XGMII_TERM, 1))
    # Ensure at least 12 bytes of IFG and pad to 16-byte multiple
    stream.extend((XGMII_IDLE, 1) for _ in range(16))
    while len(stream) % 16 != 0:
        stream.append((XGMII_IDLE, 1))
    return stream


def _pack_128(byte_ctrl_list):
    beats = []
    for off in range(0, len(byte_ctrl_list), 16):
        chunk = byte_ctrl_list[off:off + 16]
        d = 0
        c = 0
        for i, (b, ctrl) in enumerate(chunk):
            d |= (b & 0xFF) << (8 * i)
            c |= (ctrl & 1) << i
        beats.append((d, c))
    return beats


class TestXGMAC128(unittest.TestCase):
    def test_tx_rx_loopback_all_lengths(self):
        """Test TX->RX loopback across short (padded), all mod-16 remainders, and MTU frames."""
        dut = XGMAC128()
        dut.comb += [
            dut.xgmii_rxd.eq(dut.xgmii_txd),
            dut.xgmii_rxc.eq(dut.xgmii_txc),
        ]

        lengths = [14, 32, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 256, 1514, 1518]
        tx_frames = [_make_frame(n, seed=(n & 0xFF)) for n in lengths]
        expected = [f + bytes(max(0, 60 - len(f))) for f in tx_frames]
        received = []

        def tx_gen():
            yield dut.sink.valid.eq(0)
            yield dut.sink.last.eq(0)
            yield
            for frame in tx_frames:
                n = len(frame)
                for off in range(0, n, 16):
                    chunk = frame[off:off + 16]
                    last = (off + 16) >= n
                    val = int.from_bytes(chunk, "little")
                    keep = (1 << len(chunk)) - 1
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(val)
                    yield dut.sink.keep.eq(keep)
                    yield dut.sink.last.eq(int(last))
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
                yield dut.sink.last.eq(0)
                # Wait a cycle or go immediately back-to-back
            for _ in range(40):
                yield

        def rx_mon():
            cur = bytearray()
            while len(received) < len(tx_frames):
                if (yield dut.source.valid):
                    d = (yield dut.source.data)
                    keep = (yield dut.source.keep)
                    last = (yield dut.source.last)
                    err = (yield dut.source.error)
                    for i in range(16):
                        if (keep >> i) & 1:
                            cur.append((d >> (8 * i)) & 0xFF)
                    if last:
                        received.append((bytes(cur), err))
                        cur = bytearray()
                yield

        run_simulation(dut, [tx_gen(), rx_mon()])
        self.assertEqual(len(received), len(expected))
        for idx, ((got, err), want) in enumerate(zip(received, expected)):
            self.assertEqual(err, 0, f"Frame idx={idx} len={len(want)} reported CRC/RX error")
            self.assertEqual(got, want, f"Frame idx={idx} len={len(want)} payload mismatch")

    def test_rx_all_start_lanes_and_errors(self):
        """Test RX /S/ alignment on lanes 0, 4, 8, 12, bad FCS, and /E/ error detection."""
        dut = XGMAC128RX()
        cases = [
            (0, _make_frame(60, 1), False, False),
            (4, _make_frame(64, 2), False, False),
            (8, _make_frame(73, 3), False, False),
            (12, _make_frame(128, 4), False, False),
            (4, _make_frame(65, 5), True, False),   # Bad FCS
            (12, _make_frame(70, 6), False, True),  # XGMII /E/
        ]
        received = []

        def stim():
            yield dut.rxd.eq(0x07070707070707070707070707070707)
            yield dut.rxc.eq(0xFFFF)
            yield
            for lane, payload, bad_fcs, bad_err in cases:
                beats = _pack_128(_encode_xgmii_bytes(payload, start_pad_idles=lane,
                                                      corrupt_fcs=bad_fcs, inject_err=bad_err))
                for d, c in beats:
                    yield dut.rxd.eq(d)
                    yield dut.rxc.eq(c)
                    yield
            yield dut.rxd.eq(0x07070707070707070707070707070707)
            yield dut.rxc.eq(0xFFFF)
            for _ in range(10):
                yield

        def mon():
            cur = bytearray()
            while len(received) < len(cases):
                if (yield dut.source.valid):
                    d = (yield dut.source.data)
                    keep = (yield dut.source.keep)
                    last = (yield dut.source.last)
                    err = (yield dut.source.error)
                    for i in range(16):
                        if (keep >> i) & 1:
                            cur.append((d >> (8 * i)) & 0xFF)
                    if last:
                        received.append((bytes(cur), err))
                        cur = bytearray()
                yield

        run_simulation(dut, [stim(), mon()])
        self.assertEqual(len(received), len(cases))
        for idx, ((got, err), (lane, payload, bad_fcs, bad_err)) in enumerate(zip(received, cases)):
            expect_err = 1 if (bad_fcs or bad_err) else 0
            self.assertEqual(err, expect_err, f"Case {idx} lane={lane} error flag mismatch")
            if not expect_err:
                self.assertEqual(got, payload, f"Case {idx} lane={lane} payload mismatch")

    def test_gearbox_64_to_128_loopback(self):
        """End-to-end 128b TX -> 64b @ 156.25MHz -> 128b RX loopback."""
        class Top(Module):
            def __init__(self):
                self.clock_domains.cd_xgmii = ClockDomain("xgmii")
                self.clock_domains.cd_mac = ClockDomain("mac")
                self.submodules.gb = XGMIIGearbox64to128("xgmii", "mac")
                self.submodules.mac = ClockDomainsRenamer("mac")(XGMAC128())
                self.comb += [
                    self.gb.tx128_d.eq(self.mac.xgmii_txd),
                    self.gb.tx128_c.eq(self.mac.xgmii_txc),
                    self.gb.rx64_d.eq(self.gb.tx64_d),
                    self.gb.rx64_c.eq(self.gb.tx64_c),
                    self.mac.xgmii_rxd.eq(self.gb.rx128_d),
                    self.mac.xgmii_rxc.eq(self.gb.rx128_c),
                ]

        dut = Top()
        frames = [_make_frame(60, 0x20), _make_frame(65, 0x30), _make_frame(1514, 0x40)]
        received = []

        @passive
        def rx_mon():
            cur = bytearray()
            while True:
                if (yield dut.mac.source.valid):
                    d = (yield dut.mac.source.data)
                    keep = (yield dut.mac.source.keep)
                    last = (yield dut.mac.source.last)
                    err = (yield dut.mac.source.error)
                    for i in range(16):
                        if (keep >> i) & 1:
                            cur.append((d >> (8 * i)) & 0xFF)
                    if last:
                        received.append((bytes(cur), err))
                        cur = bytearray()
                yield

        def tx_gen():
            yield dut.mac.sink.valid.eq(0)
            for _ in range(4):
                yield
            for f in frames:
                n = len(f)
                for off in range(0, n, 16):
                    chunk = f[off:off + 16]
                    last = (off + 16) >= n
                    yield dut.mac.sink.valid.eq(1)
                    yield dut.mac.sink.data.eq(int.from_bytes(chunk, "little"))
                    yield dut.mac.sink.keep.eq((1 << len(chunk)) - 1)
                    yield dut.mac.sink.last.eq(int(last))
                    yield
                    while not (yield dut.mac.sink.ready):
                        yield
                yield dut.mac.sink.valid.eq(0)
                yield dut.mac.sink.last.eq(0)
            for _ in range(30):
                yield

        run_simulation(
            dut,
            {"mac": [tx_gen(), rx_mon()]},
            clocks={"xgmii": 6.4, "mac": 12.8},
        )
        self.assertEqual(len(received), len(frames))
        for (got, err), want in zip(received, frames):
            self.assertEqual(err, 0)
            self.assertEqual(got, want)

    def _tx_loopback(self, frames, bubble, use_fifo, err_beats=None):
        """128b source with mid-frame valid bubbles -> [TX frame FIFO] -> MAC TX ->
        XGMII loopback -> MAC RX. ``err_beats[k]`` marks sink.error on that beat of
        frame k. Returns [(bytes, error)] received."""
        class Top(Module):
            def __init__(self):
                self.submodules.mac = XGMAC128()
                if use_fifo:
                    self.submodules.txf = XGMAC128TxFrameFIFO(depth=256)
                    self.comb += self.txf.source.connect(self.mac.sink)
                    self.sink = self.txf.sink
                else:
                    self.sink = self.mac.sink
                self.comb += [
                    self.mac.xgmii_rxd.eq(self.mac.xgmii_txd),
                    self.mac.xgmii_rxc.eq(self.mac.xgmii_txc),
                ]

        dut = Top()
        received = []

        @passive
        def rx_mon():
            cur = bytearray()
            while True:
                if (yield dut.mac.source.valid):
                    d = (yield dut.mac.source.data)
                    keep = (yield dut.mac.source.keep)
                    for i in range(16):
                        if (keep >> i) & 1:
                            cur.append((d >> (8 * i)) & 0xFF)
                    if (yield dut.mac.source.last):
                        received.append((bytes(cur), (yield dut.mac.source.error)))
                        cur = bytearray()
                yield

        def tx_gen():
            k = 0
            for _ in range(4):
                yield
            for fi, f in enumerate(frames):
                eb = err_beats[fi] if err_beats else None
                for off in range(0, len(f), 16):
                    chunk = f[off:off + 16]
                    if bubble(k):
                        yield dut.sink.valid.eq(0)
                        yield
                    k += 1
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(int.from_bytes(chunk, "little"))
                    yield dut.sink.keep.eq((1 << len(chunk)) - 1)
                    yield dut.sink.last.eq(int(off + 16 >= len(f)))
                    yield dut.sink.error.eq(int(eb is not None and off // 16 == eb))
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
                yield dut.sink.last.eq(0)
                yield dut.sink.error.eq(0)
            for _ in range(200):
                yield

        run_simulation(_patch_write_only_ports(dut.get_fragment()), [tx_gen(), rx_mon()])
        return received

    def _rx_into_arbiter(self, mac_frames, cpu_frames, cpu_gap, use_fifo, depth=256, reserve=128, ifg=1, gaps=None, tail=None):
        """Non-stallable MAC-like RX stream (one beat per cycle, ``ifg`` idle cycles or
        ``gaps[k]`` after frame k) ->
        [RX frame FIFO] -> router _FrameArbiter port 0, competing with a CPU-inject
        source on port 1. Returns (port-0 frames [(beats, error)], drops, truncations)."""
        from gateware.machines.mega138k_ae350.peripherals.router.router_top import _FrameArbiter

        class Top(Module):
            def __init__(self):
                self.submodules.arb = _FrameArbiter(2)
                self.mac = stream.Endpoint(mac128_layout())
                self.cpu = stream.Endpoint(mac128_layout())
                self.from_cpu = Signal()
                if use_fifo:
                    self.submodules.rxf = XGMAC128RxFrameFIFO(depth=depth, reserve=reserve)
                    self.comb += [self.mac.connect(self.rxf.sink), self.rxf.source.connect(self.arb.sinks[0])]
                else:
                    self.comb += self.mac.connect(self.arb.sinks[0])
                self.comb += [
                    self.cpu.connect(self.arb.sinks[1]),
                    self.arb.reqs[0].eq(self.arb.sinks[0].valid),
                    self.arb.reqs[1].eq(self.arb.sinks[1].valid),
                    self.arb.source.ready.eq(1),
                    self.from_cpu.eq(self.arb.sinks[1].valid & self.arb.sinks[1].ready),
                ]

        dut = Top()
        out, stats = [], {"drop": 0, "trunc": 0}

        @passive
        def mon():
            cur = []
            while True:
                if (yield dut.arb.source.valid) and not (yield dut.from_cpu):
                    cur.append((yield dut.arb.source.data))
                    if (yield dut.arb.source.last):
                        out.append((cur, (yield dut.arb.source.error)))
                        cur = []
                if use_fifo:
                    stats["drop"] += (yield dut.rxf.dropped)
                    stats["trunc"] += (yield dut.rxf.truncated)
                yield

        def mac_gen():
            # Non-stallable: ready is ignored, exactly like XGMAC128RX.source
            for _ in range(8):
                yield
            for k, beats in enumerate(mac_frames):
                for i, d in enumerate(beats):
                    yield dut.mac.valid.eq(1)
                    yield dut.mac.data.eq(d)
                    yield dut.mac.keep.eq(0xFFFF)
                    yield dut.mac.last.eq(int(i == len(beats) - 1))
                    yield
                yield dut.mac.valid.eq(0)
                yield dut.mac.last.eq(0)
                for _ in range(gaps[k] if gaps else ifg):
                    yield
            for _ in range(tail if tail is not None else depth + 64 + sum(cpu_frames) * 2):
                yield

        @passive
        def cpu_gen():
            for _ in range(10):
                yield
            for n in cpu_frames:
                for i in range(n):
                    yield dut.cpu.valid.eq(1)
                    yield dut.cpu.data.eq(0xC0DE0000 + i)
                    yield dut.cpu.keep.eq(0xFFFF)
                    yield dut.cpu.last.eq(int(i == n - 1))
                    yield
                    while not (yield dut.cpu.ready):
                        yield
                yield dut.cpu.valid.eq(0)
                yield dut.cpu.last.eq(0)
                for _ in range(cpu_gap):
                    yield
            while True:
                yield

        run_simulation(_patch_write_only_ports(dut.get_fragment()), [mac_gen(), cpu_gen(), mon()])
        return out, stats["drop"], stats["trunc"]

    @staticmethod
    def _mac_frames(lengths):
        return [[(k << 16) | i for i in range(n)] for k, n in enumerate(lengths)]

    def test_rx_frame_fifo_absorbs_arbiter_grant_and_cpu_stalls(self):
        """The router ingress arbiter waits for a registered grant and is frame-locked
        to CPU inject; without RX elasticity, non-stallable MAC beats are lost."""
        frames = self._mac_frames([4, 1, 7, 96, 2, 5, 96, 3, 40, 96, 4])
        broken, _, _ = self._rx_into_arbiter(frames, [], 0, use_fifo=False)
        self.assertNotEqual([b for b, _ in broken], frames)
        # Realistic 10G spacing: >= 12B IPG + 8B preamble -> at least 2 idle beats
        # A max-size CPU inject frame in the middle of near-line-rate SFP traffic
        got, drops, trunc = self._rx_into_arbiter(frames, [96, 20], 300, use_fifo=True, ifg=2)
        self.assertEqual((drops, trunc), (0, 0))
        self.assertEqual([b for b, _ in got], frames)
        self.assertEqual([e for _, e in got], [0] * len(frames))

    def test_rx_frame_fifo_overload_drops_whole_frames(self):
        """Under sustained overload, frames are dropped or truncated whole: every frame
        delivered is either intact, or an error-flagged prefix of exactly one frame."""
        frames = self._mac_frames([96] * 16 + [6] * 8)
        got, drops, trunc = self._rx_into_arbiter(frames, [96] * 12, 0, use_fifo=True)
        self.assertGreater(drops, 0)
        seen = []
        for beats, err in got:
            k = beats[0] >> 16
            want = frames[k]
            self.assertEqual([b >> 16 for b in beats], [k] * len(beats))
            if err:
                self.assertEqual(beats, want[:len(beats)])
            else:
                self.assertEqual(beats, want)
            seen.append(k)
        self.assertEqual(seen, sorted(set(seen)))
        self.assertEqual(len(got) + drops, len(frames))

    def test_rx_frame_fifo_truncates_frame_longer_than_reserve(self):
        """A frame longer than the free space after admission is cut with last+error,
        and the following frame is delivered intact."""
        frames = self._mac_frames([20, 80, 6])
        got, drops, trunc = self._rx_into_arbiter(frames, [120], 0, use_fifo=True, depth=64, reserve=32,
                                                  gaps=[1, 300, 1])
        self.assertEqual(trunc, 1)
        self.assertEqual(got[-1], (frames[-1], 0))
        cut = [g for g in got if g[1]]
        self.assertEqual(len(cut), 1)
        k = cut[0][0][0] >> 16
        self.assertEqual(cut[0][0], frames[k][:len(cut[0][0])])

    def test_tx_frame_fifo_hides_source_bubbles(self):
        """Mid-frame source bubbles must never reach XGMII: without the frame FIFO the
        MAC emits idle inside the frame (the link partner sees a fragment)."""
        frames = [_make_frame(n, 0x11 * (i + 1)) for i, n in enumerate((60, 64, 95, 200, 1514, 61, 1000))]
        bubble = lambda k: k % 3 == 1
        got = self._tx_loopback(frames, bubble, use_fifo=True)
        self.assertEqual([g for g, _ in got], frames)
        self.assertEqual([e for _, e in got], [0] * len(frames))
        broken = self._tx_loopback(frames, bubble, use_fifo=False)
        self.assertNotEqual([g for g, e in broken if not e], frames)

    def test_tx_errored_frame_sent_with_bad_fcs(self):
        """A frame marked error (e.g. truncated by the RX frame FIFO, or an RX CRC
        error being cross-forwarded) must leave the wire with an invalid FCS, on the
        first, a middle or the last beat; neighbouring frames stay good."""
        frames = [_make_frame(n, 0x21 * (i + 1)) for i, n in enumerate((60, 200, 64, 1514, 95, 61, 300))]
        err_beats = [None, 0, None, 50, 5, None, 18]
        got = self._tx_loopback(frames, lambda k: False, use_fifo=True, err_beats=err_beats)
        self.assertEqual([g for g, _ in got], frames)
        self.assertEqual([e for _, e in got], [int(e is not None) for e in err_beats])

    def test_rx_monitor_counts_characters(self):
        dut = XGMIIRxMonitor()
        idle = (int('07' * 16, 16), 0xFFFF)
        def beat(chars):
            # chars: 16 entries, int = data byte, ('c', v) = control character
            d = c = 0
            for i, ch in enumerate(chars):
                if isinstance(ch, tuple):
                    d |= ch[1] << (8 * i); c |= 1 << i
                else:
                    d |= ch << (8 * i)
            return d, c
        S, T, E, Q, I = ('c', 0xFB), ('c', 0xFD), ('c', 0xFE), ('c', 0x9C), ('c', 0x07)
        beats = [
            beat([S] + [0x55] * 15),                 # start lane 0
            beat([0xAA] * 4 + [T] + [I] * 11),       # term
            beat([I] * 4 + [S] + [0x55] * 11),       # start lane 4
            beat([0xAA] * 2 + [E] + [0xAA] * 13),    # error inside frame
            beat([0xAA] * 8 + [T] + [I] * 3 + [S] + [0x55] * 3),  # term + start in one beat
            beat([0xAA] * 15 + [T]),                 # term
            beat([Q, 0, 0, 1] + [I] * 12),           # local fault ordered set
            beat([I] * 4 + [Q, 0, 0, 2] + [I] * 8),  # remote fault at lane 4
        ]
        def stim():
            for d, c in beats:
                yield dut.rxd.eq(d); yield dut.rxc.eq(c)
                yield dut.drop.eq(d == beats[3][0])
                yield
            yield dut.rxd.eq(idle[0]); yield dut.rxc.eq(idle[1]); yield dut.drop.eq(0)
            for _ in range(5):
                yield
            got = []
            for x in (dut.starts, dut.terms, dut.err_beats, dut.seq_beats, dut.fifo_drops):
                got.append((yield x))
            self.assertEqual(got, [3, 3, 1, 2, 1])
        run_simulation(dut, stim())

    def test_rx_back_to_back_dic_min_ifg(self):
        """Verify RX handles back-to-back 10GBASE-R DIC-compressed IFG (9-12B)
        where /T/ and the next frame's /S/ share the same 128-bit beat."""
        dut = XGMAC128RX()
        frames = [
            _make_frame(60, 0x10),
            _make_frame(61, 0x20),
            _make_frame(62, 0x30),
            _make_frame(63, 0x40),
            _make_frame(64, 0x50),
            _make_frame(65, 0x60),
            _make_frame(72, 0x70),
            _make_frame(73, 0x80),
        ]
        # Build a continuous XGMII byte stream with DIC minimum IFG (9..12B aligned to 4B /S/)
        stream_d = [XGMII_IDLE] * 16
        stream_c = [1] * 16
        for f in frames:
            fcs = zlib.crc32(f).to_bytes(4, "little")
            # Ensure /S/ is 4-byte aligned with at least 9 bytes (DIC min) after previous /T/
            stream_d.append(XGMII_START)
            stream_c.append(1)
            for _ in range(6):
                stream_d.append(0x55)
                stream_c.append(0)
            stream_d.append(0xD5)
            stream_c.append(0)
            for b in f + fcs:
                stream_d.append(b)
                stream_c.append(0)
            stream_d.append(XGMII_TERM)
            stream_c.append(1)
            # Minimum 9 bytes of IFG (8 idle bytes after /T/), then pad to 4B boundary
            for _ in range(8):
                stream_d.append(XGMII_IDLE)
                stream_c.append(1)
            while len(stream_d) % 4 != 0:
                stream_d.append(XGMII_IDLE)
                stream_c.append(1)
        for _ in range(128):
            stream_d.append(XGMII_IDLE)
            stream_c.append(1)
        while len(stream_d) % 16 != 0:
            stream_d.append(XGMII_IDLE)
            stream_c.append(1)

        received = []

        def stim():
            for off in range(0, len(stream_d), 16):
                d_val = 0
                c_val = 0
                for i in range(16):
                    d_val |= stream_d[off + i] << (8 * i)
                    c_val |= stream_c[off + i] << i
                yield dut.rxd.eq(d_val)
                yield dut.rxc.eq(c_val)
                yield

        @passive
        def mon():
            cur = bytearray()
            while True:
                if (yield dut.source.valid):
                    d = (yield dut.source.data)
                    keep = (yield dut.source.keep)
                    last = (yield dut.source.last)
                    err = (yield dut.source.error)
                    for i in range(16):
                        if (keep >> i) & 1:
                            cur.append((d >> (8 * i)) & 0xFF)
                    if last:
                        received.append((bytes(cur), err))
                        cur = bytearray()
                yield

        run_simulation(dut, [stim(), mon()])
        self.assertEqual(len(received), len(frames))
        for idx, ((got, err), want) in enumerate(zip(received, frames)):
            self.assertEqual(err, 0, f"DIC frame {idx} unexpected CRC/ctrl error")
            self.assertEqual(got, want, f"DIC frame {idx} payload mismatch")


def _back_to_back_received(frames, idles_after_term):
    """Feed frames back to back with ``idles_after_term`` idles after /T/ (then pad
    so /S/ is 4-byte aligned) and return the frames XGMAC128RX delivers."""
    dut = XGMAC128RX()
    seq = [(XGMII_IDLE, 1)] * 16
    for f in frames:
        seq.append((XGMII_START, 1))
        seq.extend((ETH_PREAMBLE, 0) for _ in range(6))
        seq.append((ETH_SFD, 0))
        seq.extend((b, 0) for b in f + zlib.crc32(f).to_bytes(4, "little"))
        seq.append((XGMII_TERM, 1))
        seq.extend((XGMII_IDLE, 1) for _ in range(idles_after_term))
        while len(seq) % 4:
            seq.append((XGMII_IDLE, 1))
    seq.extend((XGMII_IDLE, 1) for _ in range(128))
    while len(seq) % 16:
        seq.append((XGMII_IDLE, 1))
    received = []

    def stim():
        for d, c in _pack_128(seq):
            yield dut.rxd.eq(d)
            yield dut.rxc.eq(c)
            yield

    @passive
    def mon():
        cur = bytearray()
        while True:
            if (yield dut.source.valid):
                d = (yield dut.source.data)
                keep = (yield dut.source.keep)
                for i in range(16):
                    if (keep >> i) & 1:
                        cur.append((d >> (8 * i)) & 0xFF)
                if (yield dut.source.last):
                    received.append((bytes(cur), (yield dut.source.error)))
                    cur = bytearray()
            yield

    run_simulation(dut, [stim(), mon()])
    return received


class TestXGMAC128ShortIPG(unittest.TestCase):
    def test_rx_ipg_5_to_8_after_clock_compensation(self):
        """A receiver must accept IPGs down to 5 bytes: the PCS clock compensation
        deletes idle columns from a DIC-minimum (9-byte) gap. /T/ and the next /S/
        then share a 128-bit beat in every alignment."""
        frames = [_make_frame(60 + n, 0x11 * n + 1) for n in range(32)]
        for ipg in (5, 6, 7, 8, 9):
            got = _back_to_back_received(frames, ipg - 1)
            self.assertEqual(len(got), len(frames), f"IPG {ipg}: frames lost")
            for idx, ((data, err), want) in enumerate(zip(got, frames)):
                self.assertEqual((data, err), (want, 0), f"IPG {ipg}: frame {idx}")


def _decode_tx_stream(words):
    """Parse raw XGMII (data, ctrl) 128-bit words into [(s_pos, t_pos, frame)] (frame
    without FCS), asserting the framing: /S/ on a 4-byte lane, exact preamble, valid
    FCS, only idle between /T/ and the next /S/."""
    seq = []
    for d, c in words:
        for i in range(16):
            seq.append(((d >> (8 * i)) & 0xFF, (c >> i) & 1))
    out = []
    pos = 0
    while pos < len(seq):
        b, c = seq[pos]
        if c and b == XGMII_IDLE:
            pos += 1
            continue
        assert c and b == XGMII_START, f"byte {pos}: {b:#x}/{c} outside a frame"
        assert pos % 4 == 0, f"/S/ at byte {pos} not 4-byte aligned"
        pre = seq[pos + 1:pos + 8]
        assert pre == [(ETH_PREAMBLE, 0)] * 6 + [(ETH_SFD, 0)], f"preamble at {pos}"
        end = pos + 8
        while seq[end][1] == 0:
            end += 1
        assert seq[end] == (XGMII_TERM, 1), f"frame at {pos} ends with {seq[end]}"
        body = bytes(x for x, _ in seq[pos + 8:end])
        assert zlib.crc32(body[:-4]).to_bytes(4, "little") == body[-4:], f"FCS of frame at {pos}"
        out.append((pos, end, body[:-4]))
        pos = end + 1
    return out


class TestXGMAC128TxDIC(unittest.TestCase):
    """XGMAC128TX: 4-byte /S/ alignment with a deficit idle count (line rate)."""

    def _run(self, frames, gap_after=None):
        """Drive frames into XGMAC128TX (``gap_after[k]`` source idle cycles after
        frame k, default back to back) and return the decoded XGMII frames."""
        from gateware.machines.mega138k_ae350.peripherals.xgmac128 import XGMAC128TX
        dut = XGMAC128TX()
        words = []
        done = []

        def src():
            yield
            for k, f in enumerate(frames):
                for off in range(0, len(f), 16):
                    chunk = f[off:off + 16]
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(int.from_bytes(chunk, "little"))
                    yield dut.sink.keep.eq((1 << len(chunk)) - 1)
                    yield dut.sink.last.eq(int(off + 16 >= len(f)))
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
                for _ in range(gap_after[k] if gap_after else 0):
                    yield
            yield dut.sink.valid.eq(0)
            for _ in range(16):
                yield
            done.append(1)

        @passive
        def mon():
            while True:
                words.append(((yield dut.txd), (yield dut.txc)))
                yield

        run_simulation(dut, [src(), mon()])
        self.assertTrue(done)
        return _decode_tx_stream(words)

    @staticmethod
    def _dic_positions(frames):
        """Reference /S/ positions of back-to-back frames relative to the first."""
        pos, dic, ref = 0, 0, []
        for f in frames:
            ref.append(pos)
            t = pos + 8 + max(len(f), 60) + 4
            pos, dic = 4 * ((t + 12 + dic) // 4), (t + 12 + dic) % 4
        return ref

    def test_back_to_back_dic_line_rate(self):
        """Every last-beat length, padding and rotation combination: frames leave
        intact, /S/ positions follow the DIC exactly (IPG 9..15, mean 12)."""
        lengths = []
        for rep in range(4):
            lengths += [60 + ((n * 7 + rep * 5) % 64) for n in range(64)]
        lengths += [14, 33, 59, 1514, 61, 9014, 62, 1515, 63, 1516, 64, 1517, 65]
        frames = [_make_frame(n, (n * 3 + i) & 0xFF) for i, n in enumerate(lengths)]
        got = self._run(frames)
        self.assertEqual([g[2] for g in got], [f + bytes(max(0, 60 - len(f))) for f in frames])
        s0 = got[0][0]
        self.assertEqual([g[0] - s0 for g in got], self._dic_positions(frames))
        gaps = [b[0] - a[1] for a, b in zip(got, got[1:])]
        self.assertGreaterEqual(min(gaps), 9)
        self.assertLessEqual(max(gaps), 15)
        self.assertAlmostEqual(sum(gaps) / len(gaps), 12, delta=3 / len(gaps))

    def test_source_gaps_keep_min_ipg(self):
        """Idle source cycles between frames only stretch the gap; frames stay intact
        and no IPG drops below 9."""
        lengths = [60 + ((n * 11) % 70) for n in range(48)] + [1514, 60, 9014, 61]
        frames = [_make_frame(n, (n + 7 * i) & 0xFF) for i, n in enumerate(lengths)]
        gap_after = [(i * 5) % 4 for i in range(len(frames))]
        got = self._run(frames, gap_after)
        self.assertEqual([g[2] for g in got], frames)
        gaps = [b[0] - a[1] for a, b in zip(got, got[1:])]
        self.assertGreaterEqual(min(gaps), 9)


if __name__ == "__main__":
    unittest.main()
