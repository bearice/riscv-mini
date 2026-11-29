"""Stage 3 host RTL verification for GFX3D v2 TrapRasterizer.

Tests:
1. Golden 64-byte CMD_TRAP_RGB conformance vector (§3.1.1) bit-exact row/pixel decode.
2. Shared-edge seamlessness (axis-aligned & 30-deg rotated quads split into trapezoids).
3. Left-edge pre-clipped vertical split accuracy against floating-point (x+0.5, y+0.5).
4. Horizontal OOB intersection before row_sync_req + preserved geometric xL/xR recurrence.
"""
import math
import unittest
from migen import *
from migen.sim import run_simulation

from gateware.machines.mega138k_ae350.peripherals.gfx3d_raster import TrapRasterizer

GOLDEN_TRAP_RGB_HEX = (
    "530a4000ffff10000080ffffffff130000400000"
    "0000e803000010000000e8ff0090010064000019"
    "000800800200807f00100000fc03c000270000ff"
    "00000000"
)


def s32(v):
    v &= 0xFFFFFFFF
    return v - 0x100000000 if (v & 0x80000000) else v


def s21(v):
    v &= 0x1FFFFF
    return v - (1 << 21) if (v & (1 << 20)) else v


def pack_rgb_q10_11(r_f, g_f, b_f):
    def q(v):
        iv = int(round(v * 2048.0))
        iv = max(-(1 << 20), min((1 << 20) - 1, iv))
        return iv & 0x1FFFFF

    r, g, b = q(r_f), q(g_f), q(b_f)
    lo = (b | ((g & 0x7FF) << 21)) & 0xFFFFFFFF
    hi = (((g >> 11) & 0x3FF) | (r << 10)) & 0xFFFFFFFF
    return lo, hi


def unpack_rgb_q10_11(lo, hi):
    b = s21(lo & 0x1FFFFF)
    g = s21(((lo >> 21) & 0x7FF) | ((hi & 0x3FF) << 11))
    r = s21((hi >> 10) & 0x1FFFFF)
    return r, g, b


def setup_triangle_traps(verts, clip=(0, 0, 128, 128), persp=0, gouraud=1):
    """Reference CPU trapezoid setup + left-edge vertical clip split (§2.1).

    Each vertex: (x, y, z, s, t, q, r, g, b) in float screen coordinates.
    Returns list of dicts ready to drive TrapRasterizer ports.
    """
    cx0, cy0, cx1, cy1 = clip
    sv = sorted(verts, key=lambda v: v[1])
    (x0, y0, z0, s0, t0, q0, r0, g0, b0) = sv[0]
    (x1, y1, z1, s1, t1, q1, r1, g1, b1) = sv[1]
    (x2, y2, z2, s2, t2, q2, r2, g2, b2) = sv[2]

    area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
    if abs(area) < 1e-9:
        return []
    inv_a = 1.0 / area

    def grad(a0, a1, a2):
        dx = ((a1 - a0) * (y2 - y0) - (a2 - a0) * (y1 - y0)) * inv_a
        dy = ((x1 - x0) * (a2 - a0) - (x2 - x0) * (a1 - a0)) * inv_a
        return dx, dy

    dzx, dzy = grad(z0, z1, z2)
    drx, dry = grad(r0, r1, r2)
    dgx, dgy = grad(g0, g1, g2)
    dbx, dby = grad(b0, b1, b2)
    dsx, dsy = grad(s0, s1, s2)
    dtx, dty = grad(t0, t1, t2)
    dqx, dqy = grad(q0, q1, q2)

    dy02 = y2 - y0
    if dy02 <= 0:
        return []
    dx02 = (x2 - x0) / dy02
    x_mid = x0 + (y1 - y0) * dx02

    sub_spans = []
    if y1 > y0:
        dx01 = (x1 - x0) / (y1 - y0)
        if x1 < x_mid:
            sub_spans.append((y0, y1, x0, dx01, x0, dx02))
        else:
            sub_spans.append((y0, y1, x0, dx02, x0, dx01))
    if y2 > y1:
        dx12 = (x2 - x1) / (y2 - y1)
        if x1 < x_mid:
            sub_spans.append((y1, y2, x1, dx12, x_mid, dx02))
        else:
            sub_spans.append((y1, y2, x_mid, dx02, x1, dx12))

    def emit_seg(y_start, y_end, xa_l, dxl, xa_r, dxr, y_ref, clamped_left):
        yc = y_start + 0.5
        if clamped_left:
            xL_i = (cx0 << 16) + 0xFFFF
            dxl_i = 0
            k = 0
            x_anchor = cx0
        else:
            dxl_i = int(round(dxl * 65536.0))
            xL_i = int(round((xa_l + (yc - y_ref) * dxl - 0.5) * 65536.0)) + 0xFFFF
            k = dxl_i >> 16
            x_anchor = xL_i >> 16
        dxr_i = int(round(dxr * 65536.0))
        xR_i = int(round((xa_r + (yc - y_ref) * dxr - 0.5) * 65536.0)) - 1

        dx_a = (x_anchor + 0.5) - x0
        dy_a = yc - y0

        def attr_init(v0, gx, gy):
            return v0 + dx_a * gx + dy_a * gy

        def attr_step0(gx, gy):
            return gy + k * gx

        return {
            "is_tex": 1,
            "gouraud_en": gouraud,
            "persp_en": persp,
            "y_start": y_start,
            "y_count": y_end - y_start + 1,
            "alpha_const": 0xFF,
            "xL_init": xL_i,
            "dxL_dy": dxl_i,
            "xR_init": xR_i,
            "dxR_dy": dxr_i,
            "z_init": int(round(attr_init(z0, dzx, dzy) * 65536.0)) & 0xFFFFFFFF,
            "dz_dx": int(round(dzx * 65536.0)),
            "dz_step0": int(round(attr_step0(dzx, dzy) * 65536.0)),
            "r_init": int(round(attr_init(r0, drx, dry) * 2048.0)),
            "dr_dx": int(round(drx * 2048.0)),
            "dr_step0": int(round(attr_step0(drx, dry) * 2048.0)),
            "g_init": int(round(attr_init(g0, dgx, dgy) * 2048.0)),
            "dg_dx": int(round(dgx * 2048.0)),
            "dg_step0": int(round(attr_step0(dgx, dgy) * 2048.0)),
            "b_init": int(round(attr_init(b0, dbx, dby) * 2048.0)),
            "db_dx": int(round(dbx * 2048.0)),
            "db_step0": int(round(attr_step0(dbx, dby) * 2048.0)),
            "s_init": int(round(attr_init(s0, dsx, dsy) * (1 << 20))),
            "ds_dx": int(round(dsx * (1 << 20))),
            "ds_step0": int(round(attr_step0(dsx, dsy) * (1 << 20))),
            "t_init": int(round(attr_init(t0, dtx, dty) * (1 << 20))),
            "dt_dx": int(round(dtx * (1 << 20))),
            "dt_step0": int(round(attr_step0(dtx, dty) * (1 << 20))),
            "q_init": int(round(attr_init(q0, dqx, dqy) * (1 << 30))),
            "dq_dx": int(round(dqx * (1 << 30))),
            "dq_step0": int(round(attr_step0(dqx, dqy) * (1 << 30))),
        }

    traps = []
    for ya, yb, xal, dxl, xar, dxr in sub_spans:
        ys = max(cy0, math.ceil(ya - 0.5))
        ye = min(cy1 - 1, math.ceil(yb - 0.5) - 1)
        if ye < ys:
            continue
        dxl_i = int(round(dxl * 65536.0))
        dxr_i = int(round(dxr * 65536.0))
        xL_run = int(round((xal + (ys + 0.5 - ya) * dxl - 0.5) * 65536.0)) + 0xFFFF
        xR_run = int(round((xar + (ys + 0.5 - ya) * dxr - 0.5) * 65536.0)) - 1

        seg_start = None
        seg_mode = None
        for y in range(ys, ye + 1):
            xf = xL_run >> 16
            xl = xR_run >> 16
            eff_xl = min(cx1 - 1, xl)
            eff_xf = max(cx0, xf)
            if eff_xl < eff_xf:
                if seg_start is not None:
                    traps.append(emit_seg(seg_start, y - 1, xal, dxl, xar, dxr, ya, seg_mode))
                    seg_start = None
            else:
                mode = xf < cx0
                if seg_start is not None and mode != seg_mode:
                    traps.append(emit_seg(seg_start, y - 1, xal, dxl, xar, dxr, ya, seg_mode))
                    seg_start = None
                if seg_start is None:
                    seg_start = y
                    seg_mode = mode
            xL_run += dxl_i
            xR_run += dxr_i
        if seg_start is not None:
            traps.append(emit_seg(seg_start, ye, xal, dxl, xar, dxr, ya, seg_mode))
    return traps


def drive_trap(dut, t):
    for name in (
        "is_tex", "gouraud_en", "persp_en", "y_start", "y_count", "alpha_const",
        "xL_init", "dxL_dy", "xR_init", "dxR_dy",
        "z_init", "dz_dx", "dz_step0",
        "r_init", "dr_dx", "dr_step0",
        "g_init", "dg_dx", "dg_step0",
        "b_init", "db_dx", "db_step0",
        "s_init", "ds_dx", "ds_step0",
        "t_init", "dt_dx", "dt_step0",
        "q_init", "dq_dx", "dq_step0",
    ):
        yield getattr(dut, name).eq(t.get(name, 0))
    yield dut.start.eq(1)
    yield
    yield dut.start.eq(0)


class Stage3TrapRasterTest(unittest.TestCase):
    def test_golden_64b_cmd_trap_rgb_conformance(self):
        raw = bytes.fromhex(GOLDEN_TRAP_RGB_HEX)
        self.assertEqual(len(raw), 64)
        w = [int.from_bytes(raw[i * 4:(i + 1) * 4], "little") for i in range(16)]
        self.assertEqual(w[0] & 0xF, 3)

        r0, g0, b0 = unpack_rgb_q10_11(w[8], w[9])
        dr_dx, dg_dx, db_dx = unpack_rgb_q10_11(w[10], w[11])
        dr_s0, dg_s0, db_s0 = unpack_rgb_q10_11(w[12], w[13])

        trap = {
            "is_tex": 0,
            "gouraud_en": (w[0] >> 4) & 1,
            "persp_en": 0,
            "y_start": (w[0] >> 8) & 0xFFF,
            "y_count": (w[0] >> 20) & 0xFFF,
            "alpha_const": (w[14] >> 24) & 0xFF,
            "xL_init": s32(w[1]),
            "dxL_dy": s32(w[2]),
            "xR_init": s32(w[3]),
            "dxR_dy": s32(w[4]),
            "z_init": w[5],
            "dz_dx": s32(w[6]),
            "dz_step0": s32(w[7]),
            "r_init": r0, "dr_dx": dr_dx, "dr_step0": dr_s0,
            "g_init": g0, "dg_dx": dg_dx, "dg_step0": dg_s0,
            "b_init": b0, "db_dx": db_dx, "db_step0": db_s0,
        }

        dut = TrapRasterizer()
        rows = {}

        def sim():
            yield dut.fb_w.eq(128)
            yield dut.fb_h.eq(128)
            yield dut.ready.eq(1)
            yield dut.row_sync_ack.eq(1)
            yield from drive_trap(dut, trap)
            for _ in range(500):
                yield
                if (yield dut.valid_out):
                    px = (yield dut.x_out)
                    py = (yield dut.y_out)
                    z = (yield dut.z_out)
                    rgba = (yield dut.rgba_out)
                    rows.setdefault(py, []).append((px, z, rgba))
                if not (yield dut.busy):
                    break

        run_simulation(dut, sim())

        expected_rows = {
            10: (16, 19, 1000, 200, 100, 50),
            11: (16, 20, 992, 202, 99, 53),   # G=98.5 -> round_half_up = 99
            12: (15, 20, 968, 208, 95, 55),   # G=94.5 -> round_half_up = 95
            13: (15, 20, 960, 210, 93, 58),
        }
        self.assertEqual(set(rows.keys()), set(expected_rows.keys()))
        for py, (xf, xl, z0_exp, r0_e, g0_e, b0_e) in expected_rows.items():
            pts = rows[py]
            self.assertEqual([p[0] for p in pts], list(range(xf, xl + 1)))
            _, z_got, rgba_got = pts[0]
            self.assertEqual(z_got >> 16, z0_exp)
            self.assertEqual(rgba_got & 0xFF, b0_e)
            self.assertEqual((rgba_got >> 8) & 0xFF, g0_e)
            self.assertEqual((rgba_got >> 16) & 0xFF, r0_e)
            self.assertEqual((rgba_got >> 24) & 0xFF, 0xFF)
        print("PASS GFX3D v2 Stage 3: Golden 64B CMD_TRAP_RGB vector bit-exact across 4 rows")

    def test_shared_edge_seamlessness_and_left_clip_gradient(self):
        dut = TrapRasterizer()
        fb_hits = {}
        left_clip_obs = {}

        def v(x, y, z=100.0, u=0.0, vt=0.0, r=255.0, g=255.0, b=255.0):
            return (x, y, z, u, vt, 1.0, r, g, b)

        # 1) Axis-aligned 48x48 quad + 30-deg rotated 48x48 quad
        ax_traps = (
            setup_triangle_traps([v(10, 10), v(58, 10), v(10, 58)], clip=(0, 0, 128, 128), gouraud=0)
            + setup_triangle_traps([v(58, 10), v(58, 58), v(10, 58)], clip=(0, 0, 128, 128), gouraud=0)
        )
        ang = math.radians(30.0)
        ca, sa = math.cos(ang), math.sin(ang)
        def rp(lx, ly):
            return (64.0 + lx * ca - ly * sa, 64.0 + lx * sa + ly * ca)
        rot_traps = (
            setup_triangle_traps([v(*rp(-24, -24)), v(*rp(24, -24)), v(*rp(-24, 24))], clip=(0, 0, 128, 128), gouraud=0)
            + setup_triangle_traps([v(*rp(24, -24)), v(*rp(24, 24)), v(*rp(-24, 24))], clip=(0, 0, 128, 128), gouraud=0)
        )

        # 2) Sloped left edge crossing x = 0 with Z, RGB, S, T, Q gradients (§2.1 / §7)
        lc_verts = [
            (-8.0, 2.0, 100.0, 2.0, 1.0, 1.0, 40.0, 220.0, 60.0),
            (18.0, 2.0, 300.0, 18.0, 1.0, 0.5, 220.0, 40.0, 80.0),
            (6.0, 20.0, 220.0, 10.0, 19.0, 0.75, 100.0, 120.0, 240.0),
        ]
        lc_traps = setup_triangle_traps(lc_verts, clip=(0, 0, 128, 128), persp=1, gouraud=1)
        # Ensure it actually split into clamped & unclipped segments on left edge!
        self.assertGreaterEqual(len(lc_traps), 2)

        def sim():
            yield dut.fb_w.eq(128)
            yield dut.fb_h.eq(128)
            yield dut.ready.eq(1)
            yield dut.row_sync_ack.eq(1)

            for lbl, tlist in (("axis", ax_traps), ("rot", rot_traps), ("lclip", lc_traps)):
                for t in tlist:
                    yield from drive_trap(dut, t)
                    for _ in range(10000):
                        yield
                        if (yield dut.valid_out):
                            px = (yield dut.x_out)
                            py = (yield dut.y_out)
                            fb_hits[(lbl, px, py)] = fb_hits.get((lbl, px, py), 0) + 1
                            if lbl == "lclip":
                                left_clip_obs[(px, py)] = (
                                    (yield dut.z_out) / 65536.0,
                                    (yield dut.rgba_out),
                                    s32((yield dut.s_q12_20)) / float(1 << 20),
                                    s32((yield dut.t_q12_20)) / float(1 << 20),
                                    (yield dut.q_clamped) / float(1 << 30),
                                )
                        if not (yield dut.busy):
                            break

        run_simulation(dut, sim())

        ax_px = {(px, py): c for (lbl, px, py), c in fb_hits.items() if lbl == "axis"}
        self.assertEqual(len(ax_px), 48 * 48)
        self.assertTrue(all(c == 1 for c in ax_px.values()))

        rot_px = {(px, py): c for (lbl, px, py), c in fb_hits.items() if lbl == "rot"}
        self.assertGreater(len(rot_px), 2100)
        for (px, py), cnt in rot_px.items():
            self.assertEqual(cnt, 1, f"rot double-blend at {(px, py)}")
        for py in range(48, 80):
            for px in range(48, 80):
                self.assertEqual(rot_px.get((px, py), 0), 1, f"rot gap near center at {(px, py)}")

        # Independent float barycentric pixel-center (x+0.5, y+0.5) check across x=0 split!
        self.assertGreater(len(left_clip_obs), 80)
        x0, y0, z0, s0, t0, q0, r0, g0, b0 = lc_verts[0]
        x1, y1, z1, s1, t1, q1, r1, g1, b1 = lc_verts[1]
        x2, y2, z2, s2, t2, q2, r2, g2, b2 = lc_verts[2]
        area = (x1 - x0) * (y2 - y0) - (y1 - y0) * (x2 - x0)
        for (px, py), (z_hw, rgba_hw, s_hw, t_hw, q_hw) in left_clip_obs.items():
            xs, ys = px + 0.5, py + 0.5
            l0 = ((x1 - xs) * (y2 - ys) - (y1 - ys) * (x2 - xs)) / area
            l1 = ((x2 - xs) * (y0 - ys) - (y2 - ys) * (x0 - xs)) / area
            l2 = 1.0 - l0 - l1
            z_ref = l0 * z0 + l1 * z1 + l2 * z2
            r_ref = l0 * r0 + l1 * r1 + l2 * r2
            g_ref = l0 * g0 + l1 * g1 + l2 * g2
            b_ref = l0 * b0 + l1 * b1 + l2 * b2
            s_ref = l0 * s0 + l1 * s1 + l2 * s2
            t_ref = l0 * t0 + l1 * t1 + l2 * t2
            q_ref = l0 * q0 + l1 * q1 + l2 * q2
            self.assertLess(abs(z_hw - z_ref), 0.05)
            self.assertLessEqual(abs((rgba_hw & 0xFF) - int(round(b_ref))), 1)
            self.assertLessEqual(abs(((rgba_hw >> 8) & 0xFF) - int(round(g_ref))), 1)
            self.assertLessEqual(abs(((rgba_hw >> 16) & 0xFF) - int(round(r_ref))), 1)
            self.assertLess(abs(s_hw - s_ref), 0.01)
            self.assertLess(abs(t_hw - t_ref), 0.01)
            self.assertLess(abs(q_hw - q_ref), 0.002)
        print("PASS GFX3D v2 Stage 3: seamlessness + left-clip vertical split gradient accuracy verified")

    def test_horizontal_oob_intersection_before_row_sync_and_non_clamping_step(self):
        """Test raw OOB trapezoids directly on TrapRasterizer (§4.2, §7 Phase 1 item 3)."""
        dut = TrapRasterizer()
        row_syncs = []
        emitted = {}

        # Raw sloped trapezoid moving from off-left [-24, -4] into visible straddle [fb_w-8, fb_w+40]:
        # Row 0 (y=5): [-20..-10] -> completely left of 0 (empty -> 0 row_sync_req)
        # Row 1 (y=6): [-12..20]  -> straddles x=0 -> row_sync [0, 20], walk [0, 20], NO xL clamp!
        # Row 2 (y=7): [fb_w-8..fb_w+12] -> straddles right edge -> row_sync [fb_w-8, fb_w-1]
        # Row 3 (y=8): [fb_w+4..fb_w+32] -> completely right of fb_w -> empty (0 row_sync_req)
        trap_left = {
            "is_tex": 0, "gouraud_en": 1, "persp_en": 0,
            "y_start": 5, "y_count": 2, "alpha_const": 0xFF,
            "xL_init": (-20 << 16) + 0xFFFF, "dxL_dy": (8 << 16),
            "xR_init": (-10 << 16) + 0xFFFF, "dxR_dy": (30 << 16),
            "z_init": 100 << 16, "dz_dx": 2 << 16, "dz_step0": 16 << 16,
            "r_init": 10 << 11, "dr_dx": 0, "dr_step0": 0,
            "g_init": 20 << 11, "dg_dx": 0, "dg_step0": 0,
            "b_init": 30 << 11, "db_dx": 0, "db_step0": 0,
        }
        fb_w = 64
        trap_right = {
            "is_tex": 0, "gouraud_en": 1, "persp_en": 0,
            "y_start": 7, "y_count": 2, "alpha_const": 0xFF,
            "xL_init": ((fb_w - 8) << 16) + 0xFFFF, "dxL_dy": (12 << 16),
            "xR_init": ((fb_w + 12) << 16) + 0xFFFF, "dxR_dy": (20 << 16),
            "z_init": 200 << 16, "dz_dx": 1 << 16, "dz_step0": 12 << 16,
            "r_init": 40 << 11, "dr_dx": 0, "dr_step0": 0,
            "g_init": 50 << 11, "dg_dx": 0, "dg_step0": 0,
            "b_init": 60 << 11, "db_dx": 0, "db_step0": 0,
        }

        def sim():
            yield dut.fb_w.eq(fb_w)
            yield dut.fb_h.eq(64)
            yield dut.ready.eq(1)
            yield dut.row_sync_ack.eq(1)
            for t in (trap_left, trap_right):
                yield from drive_trap(dut, t)
                for _ in range(500):
                    yield
                    if (yield dut.row_sync_req):
                        row_syncs.append((
                            (yield dut.row_y),
                            (yield dut.row_x0),
                            (yield dut.row_x1),
                        ))
                    if (yield dut.valid_out):
                        emitted.setdefault((yield dut.y_out), []).append((yield dut.x_out))
                    if not (yield dut.busy):
                        break

        run_simulation(dut, sim())

        # Empty rows y=5 and y=8 MUST NOT emit row_sync_req or pixels!
        self.assertEqual(row_syncs, [(6, 0, 20), (7, fb_w - 8, fb_w - 1)])
        self.assertEqual(emitted.get(5, []), [])
        self.assertEqual(emitted[6], list(range(0, 21)))
        self.assertEqual(emitted[7], list(range(fb_w - 8, fb_w)))
        self.assertEqual(emitted.get(8, []), [])
        print("PASS GFX3D v2 Stage 3: horizontal OOB intersection before row_sync_req verified")

    def test_rgba_out_verilog_no_signed_width_inflation(self):
        from migen.fhdl.verilog import convert

        dut = TrapRasterizer()
        vsrc = str(convert(dut, ios={
            dut.start, dut.busy, dut.done, dut.fb_w, dut.fb_h,
            dut.is_tex, dut.gouraud_en, dut.persp_en,
            dut.y_start, dut.y_count, dut.alpha_const,
            dut.xL_init, dut.dxL_dy, dut.xR_init, dut.dxR_dy,
            dut.z_init, dut.dz_dx, dut.dz_step0,
            dut.r_init, dut.dr_dx, dut.dr_step0,
            dut.g_init, dut.dg_dx, dut.dg_step0,
            dut.b_init, dut.db_dx, dut.db_step0,
            dut.s_init, dut.ds_dx, dut.ds_step0,
            dut.t_init, dut.dt_dx, dut.dt_step0,
            dut.q_init, dut.dq_dx, dut.dq_step0,
            dut.rgba_out, dut.valid_out,
        }))
        lines = [ln.strip() for ln in vsrc.splitlines() if "rgba_out =" in ln]
        self.assertTrue(lines, "expected rgba_out assign in generated Verilog")
        for ln in lines:
            self.assertIn("{", ln)
            self.assertNotIn("$signed", ln)
            self.assertNotIn("?", ln)


if __name__ == "__main__":
    unittest.main()
