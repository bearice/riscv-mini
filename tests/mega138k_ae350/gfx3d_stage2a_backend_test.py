"""Stage 2a host RTL verification: GFX3D v2 II=1 Frag3DPort (BilinearFilter + Frag3DMod)."""
import unittest
from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.gfx2d import Gfx2DEngine


def pack_rgba(b, g, r, a):
    return ((a & 0xFF) << 24) | ((r & 0xFF) << 16) | ((g & 0xFF) << 8) | (b & 0xFF)


def unpack_rgba(v):
    return (v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF, (v >> 24) & 0xFF)


def ref_lerp_ch(s, d, w):
    return ((s - d) * w + (d << 8) + 128) >> 8


def ref_bilinear(p00, p10, p01, p11, wu, wv):
    c00, c10, c01, c11 = map(unpack_rgba, (p00, p10, p01, p11))
    out = []
    for c in range(4):
        top = ref_lerp_ch(c10[c], c00[c], wu) & 0xFF
        bot = ref_lerp_ch(c11[c], c01[c], wu) & 0xFF
        out.append(ref_lerp_ch(bot, top, wv) & 0xFF)
    return pack_rgba(*out)


def ref_mul_unorm8(a, b):
    ca, cb = unpack_rgba(a), unpack_rgba(b)
    out = []
    for c in range(4):
        raw = ca[c] * cb[c] + 128
        out.append((raw + (raw >> 8)) >> 8)
    return pack_rgba(*out)


class Stage2aHarness(Module):
    def __init__(self):
        pal = Memory(32, 256)
        luts = [Memory(8, 256) for _ in range(4)]
        self.specials += [pal, *luts]
        pal_p = pal.get_port(clock_domain="ddr")
        lut_ps = [m.get_port(clock_domain="ddr") for m in luts]
        self.specials += [pal_p, *lut_ps]

        eng_raw = Gfx2DEngine(pal_p, lut_ps)
        self.eng = eng_raw
        self.submodules.eng_ddr = ClockDomainsRenamer("ddr")(eng_raw)


class Stage2aBackendTest(unittest.TestCase):
    def test_ii1_frag3d_modulation_stall_and_address_calc(self):
        dut = Stage2aHarness()
        eng = dut.eng

        fb_addr = 0x02000000
        fb_stride = 128  # bytes (64 px RGB565)
        fb_fmt = 0  # RGB565

        vecs = [
            # (p00, p10, p01, p11, wu, wv, rgba, tex_en, x, y, z, z_pass, bdisc, stall_before)
            (pack_rgba(100, 150, 200, 255), pack_rgba(120, 160, 210, 255),
             pack_rgba(110, 170, 220, 255), pack_rgba(130, 180, 230, 255),
             64, 128, pack_rgba(255, 128, 64, 255), 1, 10, 20, 0x1111, 1, 0, False),
            # z_pass = 0 -> killed
            (pack_rgba(200, 100, 50, 255), 0, 0, 0, 0, 0,
             pack_rgba(255, 255, 255, 255), 1, 11, 20, 0x2222, 0, 0, False),
            # bounds_discard = 1 with stall cycle -> killed
            (pack_rgba(80, 90, 100, 255), 0, 0, 0, 0, 0,
             pack_rgba(255, 255, 255, 200), 1, 12, 20, 0x3333, 1, 1, True),
            # tex_en = 0 untextured vertex color passthrough back-to-back II=1
            (pack_rgba(1, 2, 3, 4), 0, 0, 0, 0, 0,
             pack_rgba(42, 84, 126, 255), 0, 13, 21, 0x4444, 1, 0, False),
            (pack_rgba(1, 2, 3, 4), 0, 0, 0, 0, 0,
             pack_rgba(10, 20, 30, 255), 0, 14, 21, 0x5555, 1, 0, False),
            (pack_rgba(1, 2, 3, 4), 0, 0, 0, 0, 0,
             pack_rgba(99, 150, 200, 255), 0, 15, 21, 0x6666, 1, 0, False),
        ]

        observed = []
        valid_out_cycles = []
        cyc = [0]

        def drive():
            yield eng.frag3d.active.eq(1)
            yield eng.frag3d.fb_addr.eq(fb_addr)
            yield eng.frag3d.fb_stride_bytes.eq(fb_stride)
            yield eng.frag3d.fb_fmt.eq(fb_fmt)
            yield

            for v in vecs:
                p00, p10, p01, p11, wu, wv, rgba, tex_en, x, y, z, zp, bd, stall = v
                if stall:
                    yield eng.frag3d.stall_in.eq(1)
                    yield eng.frag3d.valid.eq(1)
                    yield
                    self.assertEqual((yield eng.frag3d.ready), 0)
                    yield eng.frag3d.stall_in.eq(0)
                yield eng.frag3d.valid.eq(1)
                yield eng.frag3d.tex_en.eq(tex_en)
                yield eng.frag3d.p00.eq(p00)
                yield eng.frag3d.p10.eq(p10)
                yield eng.frag3d.p01.eq(p01)
                yield eng.frag3d.p11.eq(p11)
                yield eng.frag3d.wu.eq(wu)
                yield eng.frag3d.wv.eq(wv)
                yield eng.frag3d.rgba.eq(rgba)
                yield eng.frag3d.x.eq(x)
                yield eng.frag3d.y.eq(y)
                yield eng.frag3d.z_new.eq(z)
                yield eng.frag3d.z_pass.eq(zp)
                yield eng.frag3d.bounds_discard.eq(bd)
                yield
                while not (yield eng.frag3d.ready):
                    yield

            yield eng.frag3d.valid.eq(0)
            while (yield eng.frag3d.pipe_busy):
                yield
            for _ in range(10):
                yield

        def monitor():
            for _ in range(200):
                cyc[0] += 1
                if (yield eng.frag3d.out_valid):
                    valid_out_cycles.append(cyc[0])
                    observed.append((
                        (yield eng.frag3d.out_rgba),
                        (yield eng.frag3d.out_x),
                        (yield eng.frag3d.out_y),
                        (yield eng.frag3d.out_z),
                        (yield eng.frag3d.out_z_pass),
                        (yield eng.frag3d.out_bounds_discard),
                        (yield eng.frag3d.out_shader_discard),
                        (yield eng.frag3d.out_frag_kill),
                        (yield eng.frag3d.out_we_color),
                        (yield eng.frag3d.out_we_z),
                        (yield eng.frag3d.out_px_blk),
                        (yield eng.frag3d.out_px_lane),
                    ))
                yield

        run_simulation(dut, {"ddr": [drive(), monitor()]}, clocks={"ddr": 10})

        self.assertEqual(len(observed), len(vecs))
        # Last 3 fragments were injected back-to-back with no stall -> 1 cycle/pixel!
        self.assertEqual(valid_out_cycles[-1] - valid_out_cycles[-2], 1)
        self.assertEqual(valid_out_cycles[-2] - valid_out_cycles[-3], 1)

        for idx, v in enumerate(vecs):
            p00, p10, p01, p11, wu, wv, rgba, tex_en, x, y, z, zp, bd, _ = v
            if tex_en:
                tex = ref_bilinear(p00, p10, p01, p11, wu, wv)
                exp_rgba = ref_mul_unorm8(tex, rgba)
            else:
                exp_rgba = rgba
            kill = 1 if (zp == 0 or bd == 1) else 0
            we = 0 if kill else 1
            byte_addr = fb_addr + y * fb_stride + x * 2
            exp_blk = byte_addr >> 5
            exp_lane = (byte_addr >> 1) & 0xF
            self.assertEqual(
                observed[idx],
                (exp_rgba, x, y, z, zp, bd, 0, kill, we, we, exp_blk, exp_lane),
                f"mismatch at idx={idx}",
            )
        print("PASS GFX3D v2 Stage 2a: II=1 BilinearFilter + Frag3DMod + stall freeze verified")


if __name__ == "__main__":
    unittest.main()
