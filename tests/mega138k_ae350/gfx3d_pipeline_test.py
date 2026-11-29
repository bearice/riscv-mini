"""Integrated GFX3D v2 pipeline host verification (TrapRasterizer + Persp + TMEM + 8B-Z + Frag3DPort)."""
import unittest
from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.gfx2d import Gfx2DEngine
from gateware.machines.mega138k_ae350.peripherals.gfx3d_persp import Z_LESS
from gateware.machines.mega138k_ae350.peripherals.gfx3d_pipeline import Gfx3DPipeline
from gateware.machines.mega138k_ae350.peripherals.gfx3d_tmem import WRAP_REPEAT
from tests.mega138k_ae350.gfx3d_stage3_raster_test import (
    drive_trap,
    setup_triangle_traps,
)


class PipelineHarness(Module):
    def __init__(self):
        pal = Memory(32, 256)
        luts = [Memory(8, 256) for _ in range(4)]
        self.specials += [pal, *luts]
        pal_p = pal.get_port(clock_domain="ddr")
        lut_ps = [m.get_port(clock_domain="ddr") for m in luts]
        self.specials += [pal_p, *lut_ps]

        self.eng = Gfx2DEngine(pal_p, lut_ps)
        self.g3d = Gfx3DPipeline(self.eng.frag3d, tmem_depth_per_bank=256, z_max_width=64)
        self.submodules += [
            ClockDomainsRenamer("ddr")(self.eng),
            ClockDomainsRenamer("ddr")(self.g3d),
        ]


class Gfx3DPipelineTest(unittest.TestCase):
    def test_persp_bilinear_gouraud_and_z_overlap(self):
        dut = PipelineHarness()
        eng = dut.eng
        g3d = dut.g3d

        fb = {}
        zb = {}

        # Pre-clear Z row 2 to 0xFFFF in 8-bank Z_LB, then draw far (Z=0x8000) and near (Z=0x4000)
        far_verts = [
            (0.0, 2.0, 0x8000, 0.0, 0.0, 1.0, 64.0, 64.0, 255.0),
            (12.0, 2.0, 0x8000, 8.0 / 4.0, 0.0, 1.0 / 4.0, 64.0, 64.0, 255.0),
            (0.0, 4.0, 0x8000, 0.0, 8.0 / 2.0, 1.0 / 2.0, 64.0, 64.0, 255.0),
        ]
        near_verts = [
            (4.0, 2.0, 0x4000, 0.0, 0.0, 1.0, 64.0, 255.0, 64.0),
            (12.0, 2.0, 0x4000, 8.0 / 2.0, 0.0, 1.0 / 2.0, 64.0, 255.0, 64.0),
            (4.0, 4.0, 0x4000, 0.0, 8.0, 1.0, 64.0, 255.0, 64.0),
        ]
        far_traps = setup_triangle_traps(far_verts, clip=(0, 2, 12, 3), persp=1, gouraud=1)
        near_traps = setup_triangle_traps(near_verts, clip=(0, 2, 12, 3), persp=1, gouraud=1)

        def run_traps(traps, z_test, z_write):
            yield g3d.zbuf.z_test_en.eq(z_test)
            yield g3d.zbuf.z_write_en.eq(z_write)
            yield g3d.zbuf.z_func.eq(Z_LESS)
            yield g3d.zbuf.color_write_en.eq(1)
            for t in traps:
                yield from drive_trap(g3d.tri, t)
                for _ in range(500):
                    yield
                    if (yield g3d.zbuf.we_color):
                        px = (yield eng.frag3d.out_x)
                        py = (yield eng.frag3d.out_y)
                        fb[(px, py)] = (yield eng.frag3d.out_rgba)
                    if (yield g3d.zbuf.we_z):
                        px = (yield eng.frag3d.out_x)
                        py = (yield eng.frag3d.out_y)
                        zb[(px, py)] = (yield eng.frag3d.out_z)
                    if not (yield g3d.pipe_busy):
                        for _ in range(40):
                            yield
                            if (yield g3d.zbuf.we_color):
                                px = (yield eng.frag3d.out_x)
                                py = (yield eng.frag3d.out_y)
                                fb[(px, py)] = (yield eng.frag3d.out_rgba)
                            if (yield g3d.zbuf.we_z):
                                px = (yield eng.frag3d.out_x)
                                py = (yield eng.frag3d.out_y)
                                zb[(px, py)] = (yield eng.frag3d.out_z)
                        break

        def drive():
            yield eng.frag3d.active.eq(1)
            yield eng.frag3d.tex_en.eq(1)
            yield g3d.tri.fb_w.eq(64)
            yield g3d.tri.fb_h.eq(64)
            yield g3d.tri.row_sync_ack.eq(1)
            yield g3d.sampler.tex_en.eq(1)
            yield g3d.sampler.bilinear_en.eq(1)
            yield g3d.sampler.wrap_u.eq(WRAP_REPEAT)
            yield g3d.sampler.wrap_v.eq(WRAP_REPEAT)
            yield g3d.sampler.log2_tex_w.eq(3)
            yield g3d.sampler.log2_tex_h.eq(3)

            yield g3d.tmem.wr_log2_w.eq(3)
            yield g3d.tmem.wr_base.eq(0)
            for ty in range(8):
                for tx in range(8):
                    yield g3d.tmem.wr_u.eq(tx)
                    yield g3d.tmem.wr_v.eq(ty)
                    yield g3d.tmem.wr_dat.eq(0xFFFFFFFF)
                    yield g3d.tmem.wr_en.eq(1)
                    yield
            yield g3d.tmem.wr_en.eq(0)

            yield from run_traps(far_traps, z_test=0, z_write=1)
            yield from run_traps(near_traps, z_test=1, z_write=1)

        run_simulation(dut, {"ddr": drive()}, clocks={"ddr": 10})

        for px in range(4):
            self.assertEqual(zb[(px, 2)], 0x8000)
            self.assertEqual(fb[(px, 2)] & 0xFF, 255)
        for px in range(4, 8):
            self.assertEqual(zb[(px, 2)], 0x4000)
            self.assertEqual((fb[(px, 2)] >> 8) & 0xFF, 255)
        print("PASS GFX3D v2 Pipeline: II=1 integrated persp + TMEM + 8B-Z + Frag3DMod verified")


if __name__ == "__main__":
    unittest.main()
