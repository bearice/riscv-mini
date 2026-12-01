"""Decode complete data islands at the three parallel TMDS outputs."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from migen import Signal
from migen.sim import run_simulation
from gateware.devices.video.hdmi.audio import HDMIAudio, TERC4


def check_bch(word, length):
    remainder = 0
    for bit in range(length):
        feedback = (word >> bit ^ remainder) & 1
        remainder = (remainder >> 1) ^ (0x83 if feedback else 0)
    return remainder == 0


class AudioIslandTest(unittest.TestCase):
    def test_stereo_packet_and_infoframes(self):
        tx = SimpleNamespace(frame_strobe=Signal(), frame_sample=Signal(32))
        pix = SimpleNamespace(**{name: Signal(12) for name in
            'x y width height line_last frame_last'.split()})
        pix.hsync, pix.vsync, pix.frame_start = Signal(), Signal(), Signal()
        dut = HDMIAudio(tx, pix)
        frames = [0x80017fff, 0xf0020003, 0, 0x1234abcd]
        packets = []

        def audio():
            for sample in frames:
                yield tx.frame_strobe.eq(1)
                yield tx.frame_sample.eq(sample)
                yield
            yield tx.frame_strobe.eq(0)
            for _ in range(420):
                yield
            for _ in range(96):
                yield tx.frame_strobe.eq(1)
                yield
                yield tx.frame_strobe.eq(0)
                for _ in range(41):
                    yield

        def raster():
            yield pix.width.eq(16)
            yield pix.line_last.eq(95)
            yield pix.height.eq(10)
            for row in range(35):
                header, subs = 0, [0]*4
                for x in range(96):
                    yield pix.x.eq(x)
                    yield pix.frame_start.eq(row == 0 and x == 0)
                    yield
                    if 30 <= x < 62:
                        a = TERC4.index((yield dut.symbols[0]))
                        b = TERC4.index((yield dut.symbols[1]))
                        c = TERC4.index((yield dut.symbols[2]))
                        bit = x - 30
                        header |= ((a >> 2) & 1) << bit
                        for i in range(4):
                            pair = ((b >> i) & 1) | (((c >> i) & 1) << 1)
                            subs[i] |= pair << (2*bit)
                self.assertTrue(check_bch(header, 32))
                self.assertTrue(all(check_bch(s, 64) for s in subs))
                packets.append((header & 0xffffff, [s & ((1<<56)-1) for s in subs]))
        run_simulation(dut, {'sys': audio(), 'hdmi_pix': raster()},
                       clocks={'sys': 10, 'hdmi_pix': 14})
        header, words = packets[0]
        self.assertEqual(header, 0x100f02)
        for sample, word in zip(frames, words):
            self.assertEqual((word >> 8) & 0xffff, sample & 0xffff)
            self.assertEqual((word >> 32) & 0xffff, sample >> 16)
        self.assertEqual([h & 255 for h,_ in packets[1:3]], [0x84, 0x82])
        for header, words in packets[1:3]:
            self.assertEqual((sum(header.to_bytes(3, 'little')) +
                              sum(sum(w.to_bytes(7, 'little')) for w in words)) % 256, 0)

        # The second complete CTS interval has 48 * 42 sys cycles.
        clocks = [words for header, words in packets if header == 1]
        self.assertEqual(len(clocks), 2)
        expected = bytes([0, 0, 1440 >> 8, 1440 & 255, 0, 0x18, 0])
        self.assertEqual(clocks[-1], [int.from_bytes(expected, 'little')] * 4)


if __name__ == '__main__':
    unittest.main()
