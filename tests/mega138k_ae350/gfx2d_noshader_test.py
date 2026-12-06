"""GFX2D built without the programmable shader (the SoC configuration).

PassALU must reproduce ShaderALU's single-stage ``MOV R0, SRC`` cycle for
cycle, plain scale blits must stay bit-exact, and shader-only requests must
report ERR_UNSUPPORTED with CAP_SHADER/CAP_LUT cleared.
"""
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from migen import If, Module, Mux, Signal
from migen.sim import run_simulation
from gateware.machines.mega138k_ae350 import address_map as amap
from gateware.machines.mega138k_ae350.peripherals.gfx2d import (
    Gfx2D, PassALU, ShaderALU, ERR_UNSUPPORTED, OP_SHADER, OP_SCALE_BLIT)
from tests.mega138k_ae350 import gfx2d_host_test as host

host.make = lambda: Gfx2D(ddr_size=host.DDR_SIZE, shader=False)


class _AluPair(Module):
    """Both ALUs under the engine's 6-slot alu_sub / alu_in_ce sequencing."""

    def __init__(self):
        self.go = Signal()
        self.pix = [Signal((16, True)) for _ in range(4)]
        self.real = real = ShaderALU(lut_ports=None, use_p0_mux=True)
        self.fake = fake = PassALU()
        self.submodules += real, fake
        lo, hi = host.enc(0x00, wr=0xF, s0=4, sat=1)
        alu_sub = Signal(3)
        started = Signal()
        in_ce = Signal()
        load = Signal()
        start = Signal()
        # T_COMP_START loads the first pixel; afterwards alu_sub counts 0..5
        # and every sixth cycle loads the next one (single-stage program).
        self.comb += [
            start.eq(self.go & ~started),
            load.eq(start | (started & (alu_sub == 5))),
        ]
        self.sync += If(start,
            started.eq(1), alu_sub.eq(0), in_ce.eq(1),
        ).Elif(started & (alu_sub == 5),
            alu_sub.eq(0), in_ce.eq(1),
        ).Elif(started,
            alu_sub.eq(alu_sub + 1), in_ce.eq(0),
        )
        for alu in (real, fake):
            self.comb += [
                alu.insts[0].eq((hi << 32) | lo),
                alu.last_stage.eq(0),
                alu.stage_idx.eq(0),
                alu.stage_next.eq(0),
                alu.next_in_ce.eq(load),
                alu.p_in.eq(Mux(in_ce, 0, alu.p_out)),
                alu.discard_in.eq(Mux(in_ce, 0, alu.discard_out)),
            ]
            for c in range(4):
                self.comb += [
                    alu.p0_src[c].eq(self.pix[c]),
                    alu.src_pix[c].eq(Mux(in_ce, self.pix[c], alu.src_out[c])),
                    alu.r_in[0][c].eq(Mux(in_ce, self.pix[c], alu.r_out[0][c])),
                ]
        self.alu_sub = alu_sub


class Gfx2DNoShaderTest(unittest.TestCase):
    _run_op = host.Gfx2DHostTest._run_op
    _fake_pump_factory = host.Gfx2DHostTest._fake_pump_factory
    _scale_case = host.Gfx2DHostTest._scale_case

    def test_pass_alu_matches_shader_mov(self):
        dut = _AluPair()
        rng = random.Random(7)
        mismatches = []

        def bench():
            for _ in range(24):          # instructions settle before start
                yield
            yield dut.go.eq(1)
            for cyc in range(600):
                if (yield dut.alu_sub) == 5 or cyc == 0:
                    for c in range(4):
                        yield dut.pix[c].eq(rng.randrange(256))
                yield
                if cyc > 14:
                    for c in range(4):
                        a = yield dut.real.r_out[0][c]
                        b = yield dut.fake.r_out[0][c]
                        if a != b:
                            mismatches.append((cyc, c, a, b))
                    da = yield dut.real.discard_out
                    db = yield dut.fake.discard_out
                    if da != db:
                        mismatches.append((cyc, 'discard', da, db))

        run_simulation(dut, bench())
        self.assertEqual(mismatches[:8], [])
        print('PASS GFX2D no-shader: PassALU == ShaderALU MOV R0,SRC cycle-exact')

    def test_cap_and_unsupported_requests(self):
        self.assertEqual(amap.gfx2d_cap(False),
                         amap.GFX2D_CAP & ~(amap.GFX2D_CAP_SHADER | amap.GFX2D_CAP_LUT))
        self.assertTrue(amap.gfx2d_cap(False) & amap.GFX2D_CAP_SCALE)
        d = host.make()

        def bench():
            yield [d.off.eq(8), d.write.eq(0), d.selected.eq(1), d.commit.eq(0)]
            yield
            yield d.commit.eq(1)
            yield
            cap = yield d.rdata
            self.assertEqual(cap, amap.gfx2d_cap(False))

        run_simulation(d, bench(), clocks={'sys': 10, 'ddr': 10})
        mem = bytearray(host.DDR_SIZE)
        src, scale, two, uses_dst = 1 << 4, 1 << 8, 1, 1 << 5
        base = {
            'OP': OP_SCALE_BLIT, 'SRC_ADDR': 0x1000, 'SRC_STRIDE': 64,
            'DST_ADDR': 0x8000, 'DST_STRIDE': 64, 'WIDTH': 8, 'HEIGHT': 2,
            'FORMAT': 4, 'SRC_WIDTH': 8, 'SRC_HEIGHT': 2,
            'UV_DU_DX': 0x10000, 'UV_DV_DY': 0x10000,
            **host.inst_regs(host.enc(0x00, wr=0xF, s0=4)),
        }
        for extra in ({'OP': OP_SHADER, 'SHADER_CFG': src},
                      {'SHADER_CFG': src | scale | two},
                      {'SHADER_CFG': src | scale | uses_dst}):
            d = host.make()
            self._run_op(d, self._fake_pump_factory(d, mem), {**base, **extra},
                         expect_err=ERR_UNSUPPORTED)
        self.assertEqual(bytes(mem[0x8000:0x8100]), bytes(0x100))
        print('PASS GFX2D no-shader: CAP clears SHADER/LUT; shader requests unsupported')

    def test_scale_upscale_nearest_bilinear(self):
        for bil in (0, 1):
            self._scale_case(12, 8, 6, 4, 0, 0x8000, 0, 0x8000, bil, max_cycles=6000)
        print('PASS GFX2D no-shader: nearest/bilinear upscale bit-exact')

    def test_scale_downscale_multi_tile(self):
        for bil in (0, 1):
            tile_ws = []
            self._scale_case(600, 2, 1210, 4, 0x8000, 0x20000, 0x4000, 0x18000, bil,
                             src_stride=1210 * 4, dst_addr=0x10000,
                             tile_ws=tile_ws, max_cycles=80000)
            self.assertEqual([t for t in tile_ws if t][:2], [512, 88])
        print('PASS GFX2D no-shader: 2x downscale over two tiles bit-exact')


if __name__ == '__main__':
    unittest.main()
