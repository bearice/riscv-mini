"""Stage 4 host RTL verification: 6-DSP 1/Q perspective recovery + 8-Bank ZBufferUnit v2."""
import math
import unittest
from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.gfx2d import Gfx2DEngine
from gateware.machines.mega138k_ae350.peripherals.gfx3d_persp import (
    PerspRecipUnit,
    ZBufferUnit,
    Z_LESS,
)
from gateware.machines.mega138k_ae350.peripherals.gfx3d_raster import TrapRasterizer
from gateware.machines.mega138k_ae350.peripherals.gfx3d_tmem import (
    Tmem4Bank,
    TmemSampler,
    WRAP_REPEAT,
)
from tests.mega138k_ae350.gfx3d_stage3_raster_test import (
    drive_trap,
    setup_triangle_traps,
)


def s48_to_float(v):
    if v & (1 << 47):
        v -= (1 << 48)
    return v / 65536.0


class PerspPipelineHarness(Module):
    def __init__(self):
        self.tri = ClockDomainsRenamer("ddr")(TrapRasterizer())
        self.persp = ClockDomainsRenamer("ddr")(PerspRecipUnit(clock_domain="ddr"))
        self.submodules += [self.tri, self.persp]

        x_d = [Signal(12) for _ in range(PerspRecipUnit.LATENCY)]
        y_d = [Signal(12) for _ in range(PerspRecipUnit.LATENCY)]
        self.sync.ddr += If(~self.persp.stall,
            x_d[0].eq(self.tri.x_out),
            y_d[0].eq(self.tri.y_out),
            *[x_d[i].eq(x_d[i - 1]) for i in range(1, PerspRecipUnit.LATENCY)],
            *[y_d[i].eq(y_d[i - 1]) for i in range(1, PerspRecipUnit.LATENCY)],
        )
        self.x_out = x_d[-1]
        self.y_out = y_d[-1]

        self.comb += [
            self.persp.valid_in.eq(self.tri.valid_out),
            self.persp.persp_en.eq(self.tri.persp_en_out),
            self.persp.s_q12_20.eq(self.tri.s_q12_20),
            self.persp.t_q12_20.eq(self.tri.t_q12_20),
            self.persp.q_clamped.eq(self.tri.q_clamped),
        ]


class LateZ8BankHarness(Module):
    def __init__(self):
        pal = Memory(32, 256)
        luts = [Memory(8, 256) for _ in range(4)]
        self.specials += [pal, *luts]
        pal_p = pal.get_port(clock_domain="ddr")
        lut_ps = [m.get_port(clock_domain="ddr") for m in luts]
        self.specials += [pal_p, *lut_ps]

        self.tri = TrapRasterizer()
        self.tmem = Tmem4Bank(depth_per_bank=256, clock_domain="ddr")
        self.sampler = TmemSampler(self.tmem)
        self.zbuf = ZBufferUnit(max_width=64, clock_domain="ddr")
        eng_raw = Gfx2DEngine(pal_p, lut_ps)
        self.eng = eng_raw

        self.submodules += [
            ClockDomainsRenamer("ddr")(self.tri),
            ClockDomainsRenamer("ddr")(self.tmem),
            ClockDomainsRenamer("ddr")(self.sampler),
            ClockDomainsRenamer("ddr")(self.zbuf),
            ClockDomainsRenamer("ddr")(eng_raw),
        ]

        x_delay = [Signal(12) for _ in range(TmemSampler.LATENCY)]
        y_delay = [Signal(12) for _ in range(TmemSampler.LATENCY)]
        z_delay = [Signal(32) for _ in range(TmemSampler.LATENCY)]
        rgba_delay = [Signal(32) for _ in range(TmemSampler.LATENCY)]
        self.sync.ddr += If(~self.sampler.stall,
            x_delay[0].eq(self.tri.x_out),
            *[x_delay[i].eq(x_delay[i-1]) for i in range(1, TmemSampler.LATENCY)],
            y_delay[0].eq(self.tri.y_out),
            *[y_delay[i].eq(y_delay[i-1]) for i in range(1, TmemSampler.LATENCY)],
            z_delay[0].eq(self.tri.z_out),
            *[z_delay[i].eq(z_delay[i-1]) for i in range(1, TmemSampler.LATENCY)],
            rgba_delay[0].eq(self.tri.rgba_out),
            *[rgba_delay[i].eq(rgba_delay[i-1]) for i in range(1, TmemSampler.LATENCY)],
        )

        self.comb += [
            self.tri.ready.eq(eng_raw.frag3d.ready),
            self.sampler.stall.eq(~eng_raw.frag3d.ready),
            self.zbuf.stall.eq(~eng_raw.frag3d.ready),
            self.sampler.valid_in.eq(self.tri.valid_out),
            self.sampler.u_q32_16.eq(self.tri.s_q12_20 << 0),
            self.sampler.v_q32_16.eq(self.tri.t_q12_20 << 0),

            self.zbuf.rd_x.eq(x_delay[-3]),
            self.zbuf.z_new_in.eq(z_delay[-3][16:32]),

            eng_raw.frag3d.valid.eq(self.sampler.valid_out),
            eng_raw.frag3d.p00.eq(self.sampler.p00),
            eng_raw.frag3d.p10.eq(self.sampler.p10),
            eng_raw.frag3d.p01.eq(self.sampler.p01),
            eng_raw.frag3d.p11.eq(self.sampler.p11),
            eng_raw.frag3d.wu.eq(self.sampler.wu),
            eng_raw.frag3d.wv.eq(self.sampler.wv),
            eng_raw.frag3d.bounds_discard.eq(self.sampler.bounds_discard),
            eng_raw.frag3d.x.eq(x_delay[-1]),
            eng_raw.frag3d.y.eq(y_delay[-1]),
            eng_raw.frag3d.z_new.eq(z_delay[-1][16:32]),
            eng_raw.frag3d.z_pass.eq(self.zbuf.z_pass_out),
            eng_raw.frag3d.rgba.eq(rgba_delay[-1]),

            self.zbuf.out_valid.eq(eng_raw.frag3d.out_valid),
            self.zbuf.out_x.eq(eng_raw.frag3d.out_x),
            self.zbuf.out_z_new.eq(eng_raw.frag3d.out_z),
            self.zbuf.out_we_color_raw.eq(eng_raw.frag3d.out_we_color),
            self.zbuf.out_we_z_raw.eq(eng_raw.frag3d.out_we_z),
        ]


class Stage4PerspZTest(unittest.TestCase):
    def test_75deg_perspective_accuracy_gate(self):
        dut = PerspPipelineHarness()
        verts = [
            (0.0, 48.0, 4096.0, 0.0, 0.0, 1.0, 255.0, 255.0, 255.0),
            (48.0, 48.0, 4096.0, 1024.0, 0.0, 1.0, 255.0, 255.0, 255.0),
            (24.0, 0.0, 61440.0, 512.0, 1024.0, 256.0, 255.0, 255.0, 255.0),
        ]
        # Convert to (x, y, z, s, t, q, r, g, b) with Q = w_min / w
        w_min = min(v[5] for v in verts)
        t_verts = [
            (x, y, z, u * (w_min / w), v_c * (w_min / w), w_min / w, r, g, b)
            for (x, y, z, u, v_c, w, r, g, b) in verts
        ]
        traps = setup_triangle_traps(t_verts, clip=(0, 0, 48, 48), persp=1, gouraud=0)
        obs = []

        def drive():
            yield dut.tri.fb_w.eq(48)
            yield dut.tri.fb_h.eq(48)
            yield dut.tri.ready.eq(1)
            yield dut.tri.row_sync_ack.eq(1)
            for t in traps:
                yield from drive_trap(dut.tri, t)
                for _ in range(15000):
                    yield
                    if (yield dut.persp.valid_out):
                        obs.append((
                            (yield dut.x_out),
                            (yield dut.y_out),
                            s48_to_float((yield dut.persp.u_q32_16)),
                            s48_to_float((yield dut.persp.v_q32_16)),
                        ))
                    if not (yield dut.tri.busy):
                        for _ in range(14):
                            yield
                            if (yield dut.persp.valid_out):
                                obs.append((
                                    (yield dut.x_out),
                                    (yield dut.y_out),
                                    s48_to_float((yield dut.persp.u_q32_16)),
                                    s48_to_float((yield dut.persp.v_q32_16)),
                                ))
                        break

        run_simulation(dut, {"ddr": drive()}, clocks={"ddr": 10})
        self.assertGreater(len(obs), 1000)

        x0, y0, _, u0, v0, w0, *_ = verts[0]
        x1, y1, _, u1, v1, w1, *_ = verts[1]
        x2, y2, _, u2, v2, w2, *_ = verts[2]
        area = (x1 - x0) * (y2 - y0) - (y1 - y0) * (x2 - x0)

        max_err_u, max_err_v = 0.0, 0.0
        for px, py, u_hw, v_hw in obs:
            xs, ys = px + 0.5, py + 0.5
            l0 = ((x1 - xs) * (y2 - ys) - (y1 - ys) * (x2 - xs)) / area
            l1 = ((x2 - xs) * (y0 - ys) - (y2 - ys) * (x0 - xs)) / area
            l2 = 1.0 - l0 - l1
            q_g = l0 / w0 + l1 / w1 + l2 / w2
            u_g = (l0 * (u0 / w0) + l1 * (u1 / w1) + l2 * (u2 / w2)) / q_g
            v_g = (l0 * (v0 / w0) + l1 * (v1 / w1) + l2 * (v2 / w2)) / q_g
            max_err_u = max(max_err_u, abs(u_hw - u_g))
            max_err_v = max(max_err_v, abs(v_hw - v_g))

        self.assertLessEqual(max_err_u, 0.5)
        self.assertLessEqual(max_err_v, 0.5)
        print(
            f"PASS GFX3D v2 Stage 4: 75deg perspective gate "
            f"({len(obs)} px, max_err_u={max_err_u:.5f}, max_err_v={max_err_v:.5f})"
        )

    def test_zbuf_sub_block_load_store_and_late_z(self):
        dut = LateZ8BankHarness()
        zbuf = dut.zbuf
        eng = dut.eng

        # Load a 256-bit beat (16 Z values) into blk=1 as sub-blocks,
        # stream Early-Z comparisons over pixels 16..23, then read it back.
        z_init = [0x8000 + i * 0x100 for i in range(16)]
        words32 = [z_init[2 * w] | (z_init[2 * w + 1] << 16) for w in range(8)]
        out_beat = [0]

        def drive():
            yield eng.frag3d.active.eq(1)
            yield eng.frag3d.tex_en.eq(0)
            yield zbuf.z_test_en.eq(1)
            yield zbuf.z_write_en.eq(1)
            yield zbuf.z_func.eq(Z_LESS)
            yield zbuf.color_write_en.eq(1)

            # Sub-block load of blk=1 (16*parts bits per cycle)
            beat = sum(w << (32 * i) for i, w in enumerate(words32))
            sw = 16 * zbuf.parts
            yield zbuf.ext_wr_en.eq(1)
            yield zbuf.ext_wr_blk.eq(1)
            for sub in range(zbuf.subs):
                yield zbuf.ext_wr_sub.eq(sub)
                yield zbuf.ext_wr_dat.eq((beat >> (sw * sub)) & ((1 << sw) - 1))
                yield
            yield zbuf.ext_wr_en.eq(0)
            yield

            # Run 8 fragments at x=16..23:
            # even x get Z=0x7000 (< z_init -> PASS and update Z!),
            # odd x get Z=0x9000 (> z_init -> FAIL and preserve z_init!)
            t_pass = {
                "is_tex": 0, "gouraud_en": 0, "persp_en": 0,
                "y_start": 0, "y_count": 1, "alpha_const": 0xFF,
                "xL_init": (16 << 16) + 0xFFFF, "dxL_dy": 0,
                "xR_init": (23 << 16) + 0xFFFF, "dxR_dy": 0,
                "z_init": 0x70000000, "dz_dx": 0x20000000, "dz_step0": 0,
                "r_init": 100 << 11, "g_init": 150 << 11, "b_init": 200 << 11,
            }
            # Even better: test alternating Z by running 2 single-pixel sweeps
            yield dut.tri.fb_w.eq(64)
            yield dut.tri.fb_h.eq(16)
            yield dut.tri.ready.eq(1)
            yield dut.tri.row_sync_ack.eq(1)
            for idx in range(8):
                z_v = 0x7000 if (idx % 2 == 0) else 0xA000
                px_t = dict(t_pass)
                px_t["xL_init"] = ((16 + idx) << 16) + 0xFFFF
                px_t["xR_init"] = ((16 + idx) << 16) + 0xFFFF
                px_t["z_init"] = z_v << 16
                px_t["dz_dx"] = 0
                yield from drive_trap(dut.tri, px_t)
                while (yield dut.tri.busy):
                    yield
                while (yield eng.frag3d.pipe_busy) or (yield dut.sampler.busy):
                    yield
                for _ in range(4):
                    yield

            # Sub-block readback of blk=1 (data valid the cycle after each read)
            sw = 16 * zbuf.parts
            yield zbuf.ext_rd_en.eq(1)
            yield zbuf.ext_rd_blk.eq(1)
            for sub in range(zbuf.subs):
                yield zbuf.ext_rd_sub.eq(sub)
                yield
                if sub:
                    out_beat[0] |= (yield zbuf.ext_rd_dat) << (sw * (sub - 1))
            yield zbuf.ext_rd_en.eq(0)
            yield
            out_beat[0] |= (yield zbuf.ext_rd_dat) << (sw * (zbuf.subs - 1))

        run_simulation(dut, {"ddr": drive()}, clocks={"ddr": 10})

        got = [(out_beat[0] >> (16 * i)) & 0xFFFF for i in range(16)]
        for i in range(8):
            exp = 0x7000 if (i % 2 == 0) else z_init[i]
            self.assertEqual(got[i], exp, f"blk1 lane {i}: got 0x{got[i]:04x}, exp 0x{exp:04x}")
        for i in range(8, 16):
            self.assertEqual(got[i], z_init[i], f"blk1 lane {i} must stay intact")
        print("PASS GFX3D v2 Stage 4: multi-memory ZBufferUnit sub-block load/store & Late-Z verified")

    def test_persp_recip_stall_varying_q(self):
        def run_seq(stalls):
            dut = ClockDomainsRenamer("ddr")(PerspRecipUnit(clock_domain="ddr"))
            samples = [
                (1 << 20, 2 << 20, 0x40000000),
                (3 << 20, 1 << 20, 0x20000000),
                (5 << 20, 7 << 20, 0x10000000),
                (2 << 20, 3 << 20, 0x08000000),
                (4 << 20, 5 << 20, 0x30000000),
            ]
            out = []

            def sim():
                idx = 0
                cyc = 0
                yield dut.persp_en.eq(1)
                while len(out) < len(samples) and cyc < 200:
                    st = stalls[cyc] if cyc < len(stalls) else 0
                    yield dut.stall.eq(st)
                    if idx < len(samples):
                        s, t, q = samples[idx]
                        yield dut.valid_in.eq(1)
                        yield dut.s_q12_20.eq(s)
                        yield dut.t_q12_20.eq(t)
                        yield dut.q_clamped.eq(q)
                        if not st:
                            idx += 1
                    else:
                        yield dut.valid_in.eq(0)
                    yield
                    if not st and (yield dut.valid_out):
                        out.append(((yield dut.u_q32_16), (yield dut.v_q32_16)))
                    cyc += 1

            run_simulation(dut, {"ddr": sim()}, clocks={"ddr": 10})
            return out

        ref = run_seq([0] * 40)
        stalled = run_seq([0, 0, 1, 1, 0, 1, 0, 0, 1, 1, 1, 0, 0, 1, 0])
        self.assertEqual(stalled, ref)
        print("PASS GFX3D Stage 4: PerspRecipUnit LUT freeze under stall verified")


if __name__ == "__main__":
    unittest.main()
