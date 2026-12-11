"""Unit tests for the 128-bit 78.125 MHz 10GBASE-R MAC and 64<->128 gearbox."""
import struct
import unittest
import zlib

from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import (
    XGMAC128,
    XGMAC128RX,
    XGMIIGearbox64to128,
    XGMII_IDLE,
    XGMII_START,
    XGMII_TERM,
    XGMII_ERR,
    ETH_PREAMBLE,
    ETH_SFD,
)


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


if __name__ == "__main__":
    unittest.main()
