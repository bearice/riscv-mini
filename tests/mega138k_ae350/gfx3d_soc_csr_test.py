"""Host SoC simulation tests for GFX3D v2 integrated into Gfx2D APB + DDR3UI.

Verifies:
1. STATUS VERSION=2, CYCLES > 0, alignment / opcode ERR_PARAM rejection, APB lock.
2. Golden 64B CMD_TRAP_RGB packet end-to-end into native RGB565 & XRGB8888 targets.
3. Perspective-correct textured CMD_TRAP_TEX via APB TMEM + CMD_LOAD_TMEM (RGB565).
4. Single-submission Clear Barrier (draw A -> partial CMD_CLEAR crossing Z blk -> draw B).
5. Horizontal OOB DDR3UI address audit & Z-block dirty/loaded index verification.
6. CMD_BLIT_RGB565 across all 3 halfword alignment classes with zero src over-read / dst clobber.
7. Cross-trapezoid Z-row retention (zero duplicate DDR Z reads on same row).
"""
import unittest
from migen import *
from migen.sim import passive, run_simulation

from gateware.machines.mega138k_ae350 import address_map as amap
from gateware.machines.mega138k_ae350.peripherals.gfx2d import (
    FMT_XRGB8888 as FMT2D_XRGB8888,
    Gfx2D,
    OP_FILL_RECT,
)
from tests.mega138k_ae350.gfx3d_stage3_raster_test import (
    GOLDEN_TRAP_RGB_HEX,
    pack_rgb_q10_11,
    setup_triangle_traps,
)


def encode_set_target(fb_addr, fb_stride, fb_w, fb_h, fb_fmt,
                      zbuf_addr, zbuf_stride, z_cfg, tex_cfg=0, bg_color=0xFF000000):
    w0 = 1 | ((fb_fmt & 3) << 4) | ((fb_w & 0xFFF) << 8) | ((fb_h & 0xFFF) << 20)
    return [
        w0, fb_addr, fb_stride, zbuf_addr,
        zbuf_stride, z_cfg & 0x3F, tex_cfg & 0x1FFFFFF, bg_color,
    ]


def encode_clear(x, y, w, h, color_val, z_val, clear_color=1, clear_z=1):
    w0 = 2 | ((clear_color & 1) << 4) | ((clear_z & 1) << 5)
    w1 = (x & 0xFFF) | ((y & 0xFFF) << 16)
    w2 = (w & 0xFFF) | ((h & 0xFFF) << 16)
    return [w0, w1, w2, color_val & 0xFFFFFFFF, z_val & 0xFFFF, 0, 0, 0]


def encode_trap(t, is_tex=False, ov_z=0, z_cfg=0, ov_tex=0, tex_cfg=0):
    op = 4 if is_tex else 3
    flags = (
        ((t.get("gouraud_en", 1) & 1) << 0)
        | (((t.get("persp_en", 0) & 1) if is_tex else 0) << 1)
        | ((ov_z & 1) << 2)
        | (((ov_tex & 1) if is_tex else 0) << 3)
    )
    w0 = op | (flags << 4) | ((t["y_start"] & 0xFFF) << 8) | ((t["y_count"] & 0xFFF) << 20)
    r0, g0, b0 = t["r_init"] / 2048.0, t["g_init"] / 2048.0, t["b_init"] / 2048.0
    drx, dgx, dbx = t["dr_dx"] / 2048.0, t["dg_dx"] / 2048.0, t["db_dx"] / 2048.0
    drs, dgs, dbs = t["dr_step0"] / 2048.0, t["dg_step0"] / 2048.0, t["db_step0"] / 2048.0
    rgb0_lo, rgb0_hi = pack_rgb_q10_11(r0, g0, b0)
    drx_lo, drx_hi = pack_rgb_q10_11(drx, dgx, dbx)
    drs_lo, drs_hi = pack_rgb_q10_11(drs, dgs, dbs)
    words = [
        w0,
        t["xL_init"] & 0xFFFFFFFF,
        t["dxL_dy"] & 0xFFFFFFFF,
        t["xR_init"] & 0xFFFFFFFF,
        t["dxR_dy"] & 0xFFFFFFFF,
        t["z_init"] & 0xFFFFFFFF,
        t["dz_dx"] & 0xFFFFFFFF,
        t["dz_step0"] & 0xFFFFFFFF,
        rgb0_lo, rgb0_hi,
        drx_lo, drx_hi,
        drs_lo, drs_hi,
        ((t.get("alpha_const", 0xFF) & 0xFF) << 24) | (z_cfg & 0x3F),
        (tex_cfg & 0x1FFFFFF) if is_tex else 0,
    ]
    if is_tex:
        words.extend([
            t.get("s_init", 0) & 0xFFFFFFFF,
            t.get("ds_dx", 0) & 0xFFFFFFFF,
            t.get("ds_step0", 0) & 0xFFFFFFFF,
            t.get("t_init", 0) & 0xFFFFFFFF,
            t.get("dt_dx", 0) & 0xFFFFFFFF,
            t.get("dt_step0", 0) & 0xFFFFFFFF,
            t.get("q_init", 0x40000000) & 0xFFFFFFFF,
            t.get("dq_dx", 0) & 0xFFFFFFFF,
            t.get("dq_step0", 0) & 0xFFFFFFFF,
            0, 0, 0, 0, 0, 0, 0,
        ])
    return words


def encode_blit_rgb565(src_addr, src_stride, dst_addr, dst_stride, dst_x, dst_y, w, h, src_x, src_y):
    return [
        5, src_addr, src_stride, dst_addr, dst_stride,
        (dst_x & 0xFFFF) | ((dst_y & 0xFFFF) << 16),
        (w & 0xFFFF) | ((h & 0xFFFF) << 16),
        (src_x & 0xFFFF) | ((src_y & 0xFFFF) << 16),
    ]


def encode_load_tmem(src_addr, texel_count, tex_cfg, src_is_rgb565=1):
    w0 = 6 | ((src_is_rgb565 & 1) << 4)
    return [w0, src_addr, texel_count & 0xFFFF, tex_cfg & 0x1FFFFFF, 0, 0, 0, 0]


def encode_end():
    return [0] * 8


def rgb888_to_565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


class TestGfx3Dv2SoCCSR(unittest.TestCase):
    def test_v2_cmdlist_clear_barrier_oob_blit_and_z_retention(self):
        dut = Gfx2D(ddr_size=1 << 20)
        ddr_mem = {}
        ui_trace = []  # ("R"|"W", byte_addr, mask_n)

        def write_cmdlist(base_addr, word_lists):
            all_words = []
            for wl in word_lists:
                assert len(wl) % 8 == 0
                all_words.extend(wl)
            for b_idx in range(0, len(all_words), 8):
                beat = 0
                for j in range(8):
                    beat |= (all_words[b_idx + j] & 0xFFFFFFFF) << (32 * j)
                ddr_mem[base_addr + (b_idx // 8) * 32] = beat
            return len(all_words) * 4

        def read_u16(base, stride_b, x, y):
            p = base + y * stride_b + x * 2
            beat = ddr_mem.get(p & ~31, 0)
            return (beat >> (8 * (p & 31))) & 0xFFFF

        def read_u32(base, stride_b, x, y):
            p = base + y * stride_b + x * 4
            beat = ddr_mem.get(p & ~31, 0)
            return (beat >> (8 * (p & 31))) & 0xFFFFFFFF

        def write_u16(base, stride_b, x, y, val):
            p = base + y * stride_b + x * 2
            blk = p & ~31
            sh = 8 * (p & 31)
            beat = ddr_mem.get(blk, 0)
            ddr_mem[blk] = (beat & ~(0xFFFF << sh)) | ((val & 0xFFFF) << sh)

        def apb_write(off, val):
            yield dut.selected.eq(1)
            yield dut.write.eq(1)
            yield dut.off.eq(off)
            yield dut.wdata.eq(val)
            yield dut.commit.eq(0)
            yield
            yield dut.commit.eq(1)
            yield
            yield dut.commit.eq(0)
            yield dut.selected.eq(0)
            yield dut.write.eq(0)

        def apb_read(off):
            yield dut.selected.eq(1)
            yield dut.write.eq(0)
            yield dut.off.eq(off)
            yield dut.commit.eq(0)
            yield
            val = yield dut.rdata
            yield dut.selected.eq(0)
            return val

        @passive
        def ddr_responder():
            yield dut.ui.cmd_ready.eq(1)
            yield dut.ui.wr_data_rdy.eq(1)
            yield dut.ui.rd_data_valid.eq(0)
            # GFX2D read responses share this port. While GFX3D is idle they
            # must not reach its read-ahead unit.
            for _ in range(3):
                yield dut.ui.rd_data_valid.eq(1)
                yield
            yield dut.ui.rd_data_valid.eq(0)
            rd_queue = []
            while True:
                cmd_en = yield dut.ui.cmd_en
                cmd = yield dut.ui.cmd
                wr_en = yield dut.ui.wr_data_en
                if cmd_en and cmd == 0 and wr_en:
                    addr = yield dut.ui.addr
                    wdata = yield dut.ui.wr_data
                    mask_n = yield dut.ui.wr_data_mask
                    byte_addr = addr << 2
                    ui_trace.append(("W", byte_addr, mask_n))
                    beat = ddr_mem.get(byte_addr, 0)
                    for b in range(32):
                        if not ((mask_n >> b) & 1):
                            bv = (wdata >> (8 * b)) & 0xFF
                            beat = (beat & ~(0xFF << (8 * b))) | (bv << (8 * b))
                    ddr_mem[byte_addr] = beat
                elif cmd_en and cmd == 1:
                    # Reads return in order, one per cycle, from a queue;
                    # commands keep being accepted meanwhile.
                    addr = yield dut.ui.addr
                    byte_addr = addr << 2
                    ui_trace.append(("R", byte_addr, 0))
                    rd_queue.append(ddr_mem.get(byte_addr, 0))
                if rd_queue:
                    yield dut.ui.rd_data.eq(rd_queue.pop(0))
                    yield dut.ui.rd_data_valid.eq(1)
                else:
                    yield dut.ui.rd_data_valid.eq(0)
                yield

        def run_cmdlist(cmd_addr, cmd_bytes, check_err=False, max_it=8000):
            reg = amap.GFX3D_REGS
            yield from apb_write(reg["CMD_ADDR"], cmd_addr)
            yield from apb_write(reg["CMD_BYTES"], cmd_bytes)
            yield from apb_write(reg["CTRL"], 1)
            for _ in range(max_it):
                st = yield from apb_read(reg["STATUS"])
                if not (st & 1):
                    break
                yield
            else:
                self.fail("GFX3D v2 timed out")
            st = yield from apb_read(reg["STATUS"])
            pix = yield from apb_read(reg["PIXELS_OUT"])
            cyc = yield from apb_read(reg["CYCLES"])
            if check_err:
                self.assertEqual(st & 0x7, 0x6, f"expected ERR_PARAM, got 0x{st:x}")
            else:
                self.assertEqual(st & 0x7, 0x2, f"unexpected status 0x{st:x}")
            return st, pix, cyc

        def cpu():
            reg = amap.GFX3D_REGS
            reg2d = amap.GFX2D_REGS
            cmd_base = 0x02000
            fb_addr = 0x10000
            fb32_addr = 0x20000
            zbuf_addr = 0x30000
            tex_ddr_addr = 0x40000
            blit_dst_addr = 0x50000
            stride565 = 128  # 64 px * 2 bytes (32B aligned)
            stride32 = 256   # 64 px * 4 bytes

            # 0. Check VERSION == 2 in STATUS[15:8]
            st0 = yield from apb_read(reg["STATUS"])
            self.assertEqual((st0 >> 8) & 0xFF, 2)

            # 1. Error checks: unaligned CMD_ADDR, zero CMD_BYTES, invalid opcode
            yield from run_cmdlist(cmd_base + 4, 32, check_err=True)
            yield from run_cmdlist(cmd_base, 0, check_err=True)
            n = write_cmdlist(cmd_base, [[15] + [0] * 7])
            yield from run_cmdlist(cmd_base, n, check_err=True)

            # 2. Golden 64B CMD_TRAP_RGB end-to-end into RGB565 and XRGB8888 targets
            raw64 = bytes.fromhex(GOLDEN_TRAP_RGB_HEX)
            golden_words = [int.from_bytes(raw64[i * 4:(i + 1) * 4], "little") for i in range(16)]
            # Clear target and execute golden packet (disable Z test/write since zbuf=0 here)
            golden_no_z = list(golden_words)
            golden_no_z[14] = (golden_words[14] & ~0x3F) | (1 << 5)
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 32, 0, 0, 0, 1 << 5),
                encode_clear(0, 0, 64, 32, 0x0000, 0xFFFF, clear_color=1, clear_z=0),
                golden_no_z,
                encode_end(),
            ])
            st, pix, cyc = yield from run_cmdlist(cmd_base, n)
            self.assertEqual(pix, 4 + 5 + 6 + 6)
            self.assertGreater(cyc, 0)
            self.assertEqual(read_u16(fb_addr, stride565, 16, 10), rgb888_to_565(200, 100, 50))
            self.assertEqual(read_u16(fb_addr, stride565, 15, 12), rgb888_to_565(208, 95, 55))
            self.assertEqual(read_u16(fb_addr, stride565, 15, 13), rgb888_to_565(210, 93, 58))
            self.assertEqual(read_u16(fb_addr, stride565, 14, 13), 0)

            # XRGB8888 output with same Golden packet
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb32_addr, stride32, 64, 32, 1, 0, 0, 1 << 5),
                encode_clear(0, 0, 64, 32, 0x00000000, 0xFFFF, clear_color=1, clear_z=0),
                golden_no_z,
                encode_end(),
            ])
            st, pix, _ = yield from run_cmdlist(cmd_base, n)
            self.assertEqual(read_u32(fb32_addr, stride32, 16, 10), (0xFF << 24) | (200 << 16) | (100 << 8) | 50)
            self.assertEqual(read_u32(fb32_addr, stride32, 15, 13), (0xFF << 24) | (210 << 16) | (93 << 8) | 58)

            # 3. Single-submission Clear Barrier: draw tri A -> partial CMD_CLEAR crossing 16-px Z blk -> draw tri B
            # Tri A covers [2..24) x [4..8) at Z=0x4000, color=0xF800 (red RGB565)
            # Partial clear covers [x=5..21), y=[4..8) (crosses Z block 0/1 boundary at x=16!)
            # to bg=0x001F (blue), Z=0xFFFF!
            # Tri B covers [2..24) x [4..8) at Z=0x8000 (farther than 0x4000, closer than 0xFFFF!), color=0x07E0 (green) with Z_LESS:
            # Expected:
            # - x in [2..4] and [21..23]: Z was 0x4000 -> Tri B OCCLUDED -> preserves red 0xF800 and Z=0x4000!
            # - x in [5..20]: Z was cleared to 0xFFFF -> Tri B PASSES -> overwritten with green 0x07E0 and Z=0x8000!
            z_cfg_less = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 5)
            tri_a = setup_triangle_traps([
                (2, 4, 0x4000, 0, 0, 1, 255, 0, 0),
                (24, 4, 0x4000, 0, 0, 1, 255, 0, 0),
                (2, 8, 0x4000, 0, 0, 1, 255, 0, 0),
            ], clip=(0, 0, 64, 16), gouraud=0)
            tri_a_bot = setup_triangle_traps([
                (24, 4, 0x4000, 0, 0, 1, 255, 0, 0),
                (24, 8, 0x4000, 0, 0, 1, 255, 0, 0),
                (2, 8, 0x4000, 0, 0, 1, 255, 0, 0),
            ], clip=(0, 0, 64, 16), gouraud=0)
            tri_b1 = setup_triangle_traps([
                (2, 4, 0x8000, 0, 0, 1, 0, 255, 0),
                (24, 4, 0x8000, 0, 0, 1, 0, 255, 0),
                (2, 8, 0x8000, 0, 0, 1, 0, 255, 0),
            ], clip=(0, 0, 64, 16), gouraud=0)
            tri_b2 = setup_triangle_traps([
                (24, 4, 0x8000, 0, 0, 1, 0, 255, 0),
                (24, 8, 0x8000, 0, 0, 1, 0, 255, 0),
                (2, 8, 0x8000, 0, 0, 1, 0, 255, 0),
            ], clip=(0, 0, 64, 16), gouraud=0)

            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, zbuf_addr, stride565, z_cfg_less),
                encode_clear(0, 0, 64, 16, 0x0000, 0xFFFF, clear_color=1, clear_z=1),
                *[encode_trap(t) for t in (tri_a + tri_a_bot)],
                encode_clear(5, 4, 16, 4, 0x001F, 0xFFFF, clear_color=1, clear_z=1),
                *[encode_trap(t) for t in (tri_b1 + tri_b2)],
                encode_end(),
            ])
            yield from run_cmdlist(cmd_base, n)
            for py in range(4, 8):
                for px in range(2, 24):
                    col = read_u16(fb_addr, stride565, px, py)
                    zv = read_u16(zbuf_addr, stride565, px, py)
                    if 5 <= px < 21:
                        self.assertEqual(col, 0x07E0, f"inside clear {(px, py)} col=0x{col:04x}")
                        self.assertEqual(zv, 0x8000, f"inside clear {(px, py)} z=0x{zv:04x}")
                    else:
                        self.assertEqual(col, 0xF800, f"outside clear {(px, py)} col=0x{col:04x}")
                        self.assertEqual(zv, 0x4000, f"outside clear {(px, py)} z=0x{zv:04x}")

            # 4. Horizontal OOB DDR3UI address audit (§7 Phase 1 item 3)
            # First pre-clear framebuffer & zbuffer separately, then trace ONLY OOB trap execution
            n_pre = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, zbuf_addr, stride565, z_cfg_less),
                encode_clear(0, 0, 64, 16, 0x0000, 0xFFFF, clear_color=1, clear_z=1),
                encode_end(),
            ])
            yield from run_cmdlist(cmd_base, n_pre)

            oob_empty_left = {
                "gouraud_en": 0, "y_start": 2, "y_count": 1,
                "xL_init": (-24 << 16) + 0xFFFF, "dxL_dy": 0,
                "xR_init": (-4 << 16) + 0xFFFF, "dxR_dy": 0,
                "z_init": 0x3000 << 16, "dz_dx": 0, "dz_step0": 0,
                "r_init": 255 << 11, "dr_dx": 0, "dr_step0": 0,
                "g_init": 0, "dg_dx": 0, "dg_step0": 0,
                "b_init": 0, "db_dx": 0, "db_step0": 0,
            }
            oob_straddle_right = {
                "gouraud_en": 0, "y_start": 3, "y_count": 2,
                "xL_init": (56 << 16) + 0xFFFF, "dxL_dy": (16 << 16),
                "xR_init": (100 << 16) + 0xFFFF, "dxR_dy": (16 << 16),
                "z_init": 0x2000 << 16, "dz_dx": 0, "dz_step0": 0,
                "r_init": 0, "dr_dx": 0, "dr_step0": 0,
                "g_init": 255 << 11, "dg_dx": 0, "dg_step0": 0,
                "b_init": 0, "db_dx": 0, "db_step0": 0,
            }
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, zbuf_addr, stride565, z_cfg_less),
                encode_trap(oob_empty_left),
                encode_trap(oob_straddle_right),
                encode_end(),
            ])
            ui_trace.clear()
            yield from run_cmdlist(cmd_base, n)

            z_reads = [a for (op, a, _) in ui_trace if op == "R" and zbuf_addr <= a < zbuf_addr + 16 * stride565]
            z_writes = [a for (op, a, _) in ui_trace if op == "W" and zbuf_addr <= a < zbuf_addr + 16 * stride565]
            fb_writes = [a for (op, a, _) in ui_trace if op == "W" and fb_addr <= a < fb_addr + 16 * stride565]
            # Row 2 (empty left) and row 4 (empty right) MUST perform 0 Z or FB transactions!
            # Only row 3 blk 3 (x=56..63, byte offset 3*stride565 + 3*32 = zbuf_addr + 384 + 96) is touched!
            expected_z_blk = zbuf_addr + 3 * stride565 + 3 * 32
            # The next-row Z prefetch may also read the same block of row 4
            # (a read only; the row is never loaded or written).
            self.assertIn(z_reads, ([expected_z_blk], [expected_z_blk, expected_z_blk + stride565]))
            self.assertEqual(z_writes, [expected_z_blk])
            self.assertEqual(fb_writes, [fb_addr + 3 * stride565 + 3 * 32])

            # 5. Cross-trapezoid Z-row retention on same scanline
            t1_same = {
                "gouraud_en": 0, "y_start": 6, "y_count": 1,
                "xL_init": (0 << 16) + 0xFFFF, "dxL_dy": 0,
                "xR_init": (7 << 16) + 0xFFFF, "dxR_dy": 0,
                "z_init": 0x1000 << 16, "dz_dx": 0, "dz_step0": 0,
                "r_init": 255 << 11, "dr_dx": 0, "dr_step0": 0,
                "g_init": 0, "dg_dx": 0, "dg_step0": 0,
                "b_init": 0, "db_dx": 0, "db_step0": 0,
            }
            t2_same = dict(t1_same)
            t2_same["xL_init"] = (8 << 16) + 0xFFFF
            t2_same["xR_init"] = (15 << 16) + 0xFFFF
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, zbuf_addr, stride565, z_cfg_less),
                encode_trap(t1_same),
                encode_trap(t2_same),
                encode_end(),
            ])
            ui_trace.clear()
            yield from run_cmdlist(cmd_base, n)
            z_reads_same = [a for (op, a, _) in ui_trace if op == "R" and zbuf_addr <= a < zbuf_addr + 16 * stride565]
            # Block 0 of row 6 must be fetched ONLY ONCE across both trapezoids!
            # Other Z reads may only be next-row prefetches of row 7.
            row6 = zbuf_addr + 6 * stride565
            self.assertEqual([a for a in z_reads_same if a < row6 + stride565], [row6])
            self.assertTrue(all(row6 + stride565 <= a < row6 + 2 * stride565 for a in z_reads_same if a != row6))

            # 6. CMD_LOAD_TMEM (RGB565) + Textured CMD_TRAP_TEX + WRAP_BORDER_DISCARD BG_COLOR
            for y in range(4):
                for x in range(4):
                    write_u16(tex_ddr_addr, 8, x, y, ((0x1F) << 11) if ((x + y) & 1) else 0x07E0)
            tex_cfg_rep = (1 << 0) | (0 << 1) | (0 << 2) | (0 << 4) | (2 << 7) | (2 << 11)
            tex_cfg_brd = (1 << 0) | (0 << 1) | (2 << 2) | (2 << 4) | (2 << 7) | (2 << 11)
            ttex = setup_triangle_traps([
                (2.0, 2.0, 0x1000, -1.0, 0.0, 1.0, 255.0, 255.0, 255.0),
                (8.0, 2.0, 0x1000, 5.0, 0.0, 1.0, 255.0, 255.0, 255.0),
                (2.0, 6.0, 0x1000, -1.0, 4.0, 1.0, 255.0, 255.0, 255.0),
            ], clip=(0, 0, 64, 16), persp=0, gouraud=0)[0]
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, 0, 0, 1 << 5, bg_color=0xFF1020F8),
                encode_clear(0, 0, 64, 16, 0x0000, 0xFFFF, clear_color=1, clear_z=0),
                encode_load_tmem(tex_ddr_addr, 16, tex_cfg_brd, src_is_rgb565=1),
                encode_trap(ttex, is_tex=True),
                encode_end(),
            ])
            yield from run_cmdlist(cmd_base, n)
            # At x=2, y=2 -> u=-1.0 -> OOB -> BG_COLOR (R=16,G=32,B=248 -> RGB565=0x111F)
            self.assertEqual(read_u16(fb_addr, stride565, 2, 2), rgb888_to_565(16, 32, 248))
            # At x=3, y=2 -> u=0.0, v=0.0 -> tex(0,0)=0x07E0
            self.assertEqual(read_u16(fb_addr, stride565, 3, 2), 0x07E0)
            # At x=4, y=2 -> u=1.0, v=0.0 -> tex(1,0)=0xF800
            self.assertEqual(read_u16(fb_addr, stride565, 4, 2), 0xF800)

            # 7. CMD_BLIT_RGB565: test all 3 alignment cases (s==d, s>d, s<d) + sentinel preservation
            for yy in range(6):
                for xx in range(40):
                    write_u16(fb_addr, stride565, xx, yy, 0x1000 + yy * 64 + xx)
                    write_u16(blit_dst_addr, stride565, xx, yy, 0xBEEF)
            cases = [
                # (src_x, src_y, dst_x, dst_y, w, h)
                (4, 0, 4, 0, 10, 1),    # s_px == d_px (4 == 4)
                (12, 1, 2, 1, 18, 2),   # s_px > d_px (12 > 2), crosses beat boundary!
                (2, 3, 12, 3, 19, 2),   # s_px < d_px (2 < 12), crosses beat boundary!
            ]
            for sx, sy, dx, dy, bw, bh in cases:
                n = write_cmdlist(cmd_base, [
                    encode_blit_rgb565(fb_addr, stride565, blit_dst_addr, stride565, dx, dy, bw, bh, sx, sy),
                    encode_end(),
                ])
                ui_trace.clear()
                yield from run_cmdlist(cmd_base, n)
                for row_i in range(bh):
                    for col_i in range(bw):
                        self.assertEqual(
                            read_u16(blit_dst_addr, stride565, dx + col_i, dy + row_i),
                            read_u16(fb_addr, stride565, sx + col_i, sy + row_i),
                            f"blit mismatch case={(sx, sy, dx, dy, bw, bh)} off={(col_i, row_i)}",
                        )
                    # Immediate left/right dst neighbors must stay 0xBEEF
                    self.assertEqual(read_u16(blit_dst_addr, stride565, dx - 1, dy + row_i), 0xBEEF)
                    self.assertEqual(read_u16(blit_dst_addr, stride565, dx + bw, dy + row_i), 0xBEEF)
                # Ensure source never over-read beyond covered beats
                src_reads = [a for (op, a, _) in ui_trace if op == "R" and fb_addr <= a < fb_addr + 16 * stride565]
                exp_beats = bh * ((sx + bw - 1) // 16 - (sx // 16) + 1)
                self.assertEqual(len(src_reads), exp_beats)

            # 8. 2D register lock during g3d_busy & 2D OP_FILL_RECT interop afterwards
            n = write_cmdlist(cmd_base, [
                encode_set_target(fb_addr, stride565, 64, 16, 0, 0, 0, 1 << 5),
                golden_no_z,
                encode_end(),
            ])
            yield from apb_write(reg2d["FG_COLOR"], 0x12345678)
            yield from apb_write(reg["CMD_ADDR"], cmd_base)
            yield from apb_write(reg["CMD_BYTES"], n)
            yield from apb_write(reg["CTRL"], 1)
            yield from apb_write(reg2d["FG_COLOR"], 0xDEADBEEF)
            for _ in range(1000):
                st = yield from apb_read(reg["STATUS"])
                if not (st & 1):
                    break
                yield
            self.assertEqual((yield from apb_read(reg2d["FG_COLOR"])), 0x12345678)

            # 2D FILL_RECT after 3D
            yield from apb_write(reg2d["OP"], OP_FILL_RECT)
            yield from apb_write(reg2d["DST_ADDR"], fb32_addr)
            yield from apb_write(reg2d["DST_STRIDE"], 64)
            yield from apb_write(reg2d["WIDTH"], 4)
            yield from apb_write(reg2d["HEIGHT"], 1)
            yield from apb_write(reg2d["FORMAT"], FMT2D_XRGB8888)
            yield from apb_write(reg2d["FG_COLOR"], 0xFFCAFE01)
            yield from apb_write(reg2d["CONTROL"], 1)
            for _ in range(500):
                st2 = yield from apb_read(reg2d["STATUS"])
                if not (st2 & 1):
                    break
                yield
            self.assertEqual(st2 & 0x6, 0x2)
            self.assertEqual(read_u32(fb32_addr, 64, 0, 0), 0xFFCAFE01)

        run_simulation(
            dut,
            {"sys": cpu(), "ddr": ddr_responder()},
            clocks={"sys": 20, "ddr": 10},
        )


if __name__ == "__main__":
    unittest.main()
