"""GFX3D v2 DMA Command Fetcher, Barrier, 8-Bank Z Sync & II=1 Color Write Combiner."""
from functools import reduce
from operator import or_
from migen import *

from gateware.machines.mega138k_ae350.onehot_fsm import ExplicitOneHotFSM
from gateware.machines.mega138k_ae350.peripherals.gfx3d_pipeline import Gfx3DPipeline
from gateware.machines.mega138k_ae350.peripherals.gfx3d_raster import (
    unpack_rgb_q10_11_signals,
)

CMD_END = 0
CMD_SET_TARGET = 1
CMD_CLEAR = 2
CMD_TRAP_RGB = 3
CMD_TRAP_TEX = 4
CMD_BLIT_RGB565 = 5
CMD_LOAD_TMEM = 6

FMT_RGB565 = 0
FMT_XRGB8888 = 1


# Debug performance counters exposed at GFX3D CYCLES+4 (see gfx2d.Gfx2D).
PERF_COUNTERS = [
    "busy", "run_trap", "pixels", "fetch_wait", "fetch_other", "z_all",
    "z_load_wait", "z_reads", "z_writes", "z_sync_chk", "z_hits", "z_lookups",
    "clear", "tmem_blit", "barrier", "wb_stall", "raster_stall", "raster_idle",
    # Engine DDR handshake: reads accepted, cycles a read request waited for
    # the arbiter, cycles from acceptance to response, write request waits.
    "rd_reads", "rd_req_wait", "rd_inflight", "wr_req_wait",
    # DDRMemoryArbiter (all clients, latched when GFX3D completes): reads
    # issued to the controller, controller read latency cycles, cycles any
    # read was outstanding, controller back-pressure cycles, read responses
    # per client, all controller commands.
    "arb_ctrl_reads", "arb_ctrl_rd_lat", "arb_rd_busy", "arb_ctrl_stall",
    "arb_resp_cpu", "arb_resp_video", "arb_resp_gfx", "arb_cmds",
    "cpu_rd", "cpu_rd_busy", "cpu_rd_seq", "cpu_pf_hit", "cpu_wr",
    "cpu_pf_issue", "cpu_pf_wait",
    "ra_hits", "ra_prefetch",
]
N_ENGINE_PERF = PERF_COUNTERS.index("arb_ctrl_reads")


class Gfx3DEngine(Module):
    """DDR-domain GFX3D v2 command-list engine driving Gfx3DPipeline + DDR3UI."""

    def __init__(self, frag3d, ddr_size=1 << 30, z_max_width=1024, z_rows=8, perf=True,
                 z_prefetch=True):
        assert z_max_width >= 16 and z_max_width % 16 == 0
        assert z_rows >= 2 and z_rows & (z_rows - 1) == 0
        max_z_blks = z_max_width // 16
        z_blk_bits = (max_z_blks - 1).bit_length()
        z_slot_bits = (z_rows - 1).bit_length()

        self.frag3d = frag3d
        self.submodules.pipe = pipe = Gfx3DPipeline(
            frag3d, z_max_width=z_max_width, clock_domain="ddr",
            tmem_reg_wr=True, split_stall=True, z_rows=z_rows
        )

        # Control / status (DDR domain)
        self.start = Signal()
        self.busy = Signal()
        self.active = Signal()
        self.done = Signal()
        self.err_param = Signal()
        self.pixels_out = Signal(32)
        self.cycles = Signal(32)

        # CSR initial/config inputs (sampled on start)
        self.csr_cmd_addr = Signal(32)
        self.csr_cmd_bytes = Signal(32)
        self.csr_fb_addr = Signal(32)
        self.csr_fb_stride = Signal(16)
        self.csr_tex_cfg = Signal(32)
        self.csr_bg_color = Signal(32)
        self.csr_z_cfg = Signal(32)
        self.csr_zbuf_addr = Signal(32)

        # APB TMEM write port (active when ~self.busy)
        self.apb_tmem_wr_en = Signal()
        self.apb_tmem_wr_u = Signal(12)
        self.apb_tmem_wr_v = Signal(12)
        self.apb_tmem_wr_log2_w = Signal(4)
        self.apb_tmem_wr_base = Signal(12)
        self.apb_tmem_wr_dat = Signal(32)

        # DDR3UI master signals (DDR domain; rd_data/rd_valid already registered 1 cycle)
        self.ui_cmd = Signal()
        self.ui_cmd_en = Signal()
        self.ui_wr_en = Signal()
        self.ui_req_blk = Signal(26)
        ui_req_blk_r = Signal(26, reset_less=True)
        use_wb_blk = Signal()
        self.ui_wr_data = Signal(256)
        self.ui_wr_mask = Signal(32)  # active-low byte mask
        self.ui_cmd_ready = Signal()
        self.ui_wr_data_rdy = Signal()
        self.ui_rd_data = Signal(256)
        self.ui_rd_valid = Signal()
        self.ui_rd_valid_g = [Signal() for _ in range(8)]
        # Read-ahead stream hints (one-cycle pulses; see gfx3d_readahead):
        # A = command list, B = blit source row / TMEM load.
        self.ra_hint_a = Signal()
        self.ra_hint_a_blk = Signal(26)
        self.ra_hint_a_cnt = Signal(27)
        self.ra_hint_b = Signal()
        self.ra_hint_b_blk = Signal(26)
        self.ra_hint_b_cnt = Signal(27)

        # Cycle and pixel counters
        init_clear = Signal()
        cyc_lo = Signal(16, reset_less=True)
        cyc_hi = Signal(16, reset_less=True)
        cyc_carry = Signal(reset_less=True)
        pix_lo = Signal(16, reset_less=True)
        pix_hi = Signal(16, reset_less=True)
        pix_carry = Signal(reset_less=True)
        self.comb += [
            self.cycles.eq(Cat(cyc_lo, cyc_hi)),
            self.pixels_out.eq(Cat(pix_lo, pix_hi)),
        ]
        self.sync += [
            If(init_clear,
                cyc_lo.eq(0),
                cyc_hi.eq(0),
                cyc_carry.eq(0),
                pix_lo.eq(0),
                pix_hi.eq(0),
                pix_carry.eq(0),
            ).Elif(self.active,
                cyc_lo.eq(cyc_lo + 1),
                cyc_carry.eq(cyc_lo == 0xFFFE),
                If(cyc_carry, cyc_hi.eq(cyc_hi + 1)),
            ),
            If(self.active & pipe.zbuf.we_color,
                pix_lo.eq(pix_lo + 1),
                pix_carry.eq(pix_lo == 0xFFFE),
                If(pix_carry, pix_hi.eq(pix_hi + 1)),
            ),
        ]

        # Active target and default pipeline configuration
        fb_addr = Signal(32, reset_less=True)
        fb_stride_bytes = Signal(16, reset_less=True)
        fb_w = Signal(12, reset=640)
        fb_h = Signal(12, reset=480)
        fb_fmt = Signal(2, reset=FMT_RGB565)
        zbuf_addr = Signal(32, reset_less=True)
        zbuf_stride_bytes = Signal(16, reset_less=True)
        bg_color = Signal(32, reset_less=True)
        z_cfg_def = Signal(6, reset_less=True)
        tex_cfg_def = Signal(25, reset_less=True)

        # Effective per-trapezoid config
        trap_z_cfg = Signal(6, reset_less=True)
        trap_tex_cfg = Signal(25, reset_less=True)
        z_en_r = Signal(reset=0)
        self.comb += [
            pipe.zbuf.z_test_en.eq(trap_z_cfg[0]),
            pipe.zbuf.z_write_en.eq(trap_z_cfg[1]),
            pipe.zbuf.z_func.eq(trap_z_cfg[2:5]),
            pipe.zbuf.color_write_en.eq(trap_z_cfg[5]),
            pipe.sampler.tex_en.eq(trap_tex_cfg[0]),
            pipe.sampler.bilinear_en.eq(trap_tex_cfg[1]),
            pipe.sampler.wrap_u.eq(trap_tex_cfg[2:4]),
            pipe.sampler.wrap_v.eq(trap_tex_cfg[4:6]),
            pipe.sampler.border_kill_en.eq(trap_tex_cfg[6]),
            pipe.sampler.log2_tex_w.eq(trap_tex_cfg[7:11]),
            pipe.sampler.log2_tex_h.eq(trap_tex_cfg[11:15]),
            pipe.sampler.tmem_base.eq(trap_tex_cfg[15:25]),
            pipe.sampler.bg_color.eq(bg_color),
            pipe.tri.fb_w.eq(fb_w),
            pipe.tri.fb_h.eq(fb_h),
            frag3d.active.eq(self.active),
            frag3d.tex_en.eq(trap_tex_cfg[0]),
            frag3d.uses_dst.eq(0),
            frag3d.fb_addr.eq(fb_addr),
            frag3d.fb_stride_bytes.eq(fb_stride_bytes),
            frag3d.fb_fmt.eq(fb_fmt),
        ]

        # BLIT 1-pixel/cycle writeback interface (shared with wb_cur)
        bl_emit_px = Signal()
        bl_d_blk = Signal(26, reset_less=True)
        # bl_d_blk changes only in BLIT_ROW_START / BLIT_WR_NEXT and BLIT_STEP
        # always sits between, so a free-running +1 keeps the 26-bit
        # increment off the FSM update path.
        bl_d_blk_inc = Signal(26, reset_less=True)
        self.sync += bl_d_blk_inc.eq(bl_d_blk + 1)
        bl_d_px = Signal(4, reset_less=True)
        b1_h16 = Signal(16)

        # Color Write Combiner (II=1, RGB565 & XRGB8888, single ping-pong wb_pending)
        wb_cur_valid = Signal()
        wb_cur_valid.attr.add(("syn_maxfan", 32))
        wb_cur_blk = Signal(26, reset_less=True)
        wb_cur_words = [Signal(16, reset_less=True) for _ in range(16)]
        wb_cur_en = Signal(16, reset=0)
        wb_pending_valid = Signal()
        wb_pending_valid.attr.add(("syn_maxfan", 32))
        wb_pending_blk = Signal(26, reset_less=True)
        wb_pend_g = [Signal(reset=0, reset_less=True, name=f"g3d_wb_pend_g{k}") for k in range(7)]
        wb_pend_f3d_b = Signal(reset=0, reset_less=True, name="g3d_wb_pend_f3db")
        for _s in (wb_pend_f3d_b, *wb_pend_g):
            _s.attr.add(("syn_preserve", 1))

        # Shared 256-bit DDR write/staging buffer & byte enable mask
        tx_buf = Signal(256, reset_less=True)
        tx_mask = Signal(32, reset_less=True)
        self.comb += self.ui_req_blk.eq(Mux(use_wb_blk, wb_pending_blk, ui_req_blk_r))

        wb_cur_data = Cat(*wb_cur_words)
        wb_cur_mask = Cat(*[Replicate(wb_cur_en[h], 2) for h in range(16)])

        out_rgba = frag3d.out_rgba
        px16_out = Cat(out_rgba[3:8], out_rgba[10:16], out_rgba[19:24])
        px32_out = Cat(out_rgba[0:24], Constant(0xFF, 8))
        px_blk = frag3d.out_px_blk
        px_lane = frag3d.out_px_lane
        we_col = self.active & pipe.zbuf.we_color

        wb_miss = Signal()
        wb_promote_req = Signal()
        wb_promote_cur = Signal(reset=0, reset_less=True, name="g3d_wb_prom_ctrl")
        wb_prom_h = [Signal(reset=0, reset_less=True, name=f"g3d_wb_prom_h{h}") for h in range(16)]
        for _s in (wb_promote_cur, *wb_prom_h):
            _s.attr.add(("syn_preserve", 1))
        self.sync += [
            If(init_clear,
                wb_promote_cur.eq(0),
                *[p.eq(0) for p in wb_prom_h],
            ).Else(
                wb_promote_cur.eq(wb_promote_req & ~wb_promote_cur),
                *[p.eq(wb_promote_req & ~wb_promote_cur) for p in wb_prom_h],
            ),
        ]
        wb_clear_pending = Signal()
        tx_load_wb = Signal()

        wbs_in_valid = Signal()
        wbs_in_is32 = Signal()
        wbs_in_lane = Signal(4)
        lane_hit = [Signal() for _ in range(16)]

        # 1-cycle registered input staging decouples Frag3D/BLIT routing from wb_cur & tx_buf.
        wbs_valid = Signal(reset=0)
        wbs_valid.attr.add(("syn_maxfan", 16))
        wbs_blk = Signal(26, reset_less=True)
        wbs_lane_hit = Signal(16, reset_less=True)
        wbs_din_lo = Signal(16, reset_less=True)
        wbs_din_hi = Signal(16, reset_less=True)
        wbs_consume = Signal()
        wb_miss_hit = Signal()
        in_blk = Signal(26)
        in_neq_wbs_grp = [Signal() for _ in range(13)]
        in_neq_wbs_mid = [Signal() for _ in range(4)]
        in_neq_cur_grp = [Signal() for _ in range(13)]
        in_neq_cur_mid = [Signal() for _ in range(4)]
        in_neq_wbs = Signal()
        in_neq_cur = Signal()
        wbs_miss_next = Signal()
        wbs_valid_h = [Signal(reset=0, reset_less=True, name=f"g3d_wbs_vld_h{h}") for h in range(16)]
        wb_pend_tx_h = [Signal(reset=0, reset_less=True, name=f"g3d_wb_ptx_h{h}") for h in range(16)]
        enter_rd_wait = Signal()
        rd_wait_h = [Signal(reset=0, reset_less=True, name=f"g3d_rd_wait_h{h}") for h in range(16)]
        wbs_miss_ctrl = Signal(reset=0, reset_less=True, name="g3d_wbs_miss_ctrl")
        wbs_miss_blk = Signal(reset=0, reset_less=True, name="g3d_wbs_miss_blk")
        wbs_miss_h = [Signal(reset=0, reset_less=True, name=f"g3d_wbs_miss_h{h}") for h in range(16)]
        for _s in (wbs_miss_ctrl, wbs_miss_blk, *wbs_miss_h, *wbs_valid_h, *wb_pend_tx_h, *rd_wait_h):
            _s.attr.add(("syn_preserve", 1))

        self.comb += [
            frag3d.stall_in.eq(wb_pending_valid),
            *[frag3d.stall_in_g[k].eq(wb_pend_g[k]) for k in range(7)],
            frag3d.stall_in_b.eq(wb_pend_f3d_b),
            wbs_in_valid.eq(we_col | bl_emit_px),
            wbs_in_is32.eq((bl_emit_px == 0) & (fb_fmt == FMT_XRGB8888)),
            wbs_in_lane.eq(Mux(bl_emit_px, bl_d_px, px_lane)),
            *[lane_hit[h].eq(Mux(wbs_in_is32, wbs_in_lane[1:4] == (h >> 1), wbs_in_lane == h))
              for h in range(16)],
            wbs_consume.eq(wbs_valid & ~wb_pending_valid),
            in_blk.eq(Mux(bl_emit_px, bl_d_blk, px_blk)),
            *[in_neq_wbs_grp[g].eq(in_blk[2 * g:2 * g + 2] != wbs_blk[2 * g:2 * g + 2]) for g in range(13)],
            in_neq_wbs_mid[0].eq(Cat(*in_neq_wbs_grp[0:4]) != 0),
            in_neq_wbs_mid[1].eq(Cat(*in_neq_wbs_grp[4:8]) != 0),
            in_neq_wbs_mid[2].eq(Cat(*in_neq_wbs_grp[8:11]) != 0),
            in_neq_wbs_mid[3].eq(Cat(*in_neq_wbs_grp[11:13]) != 0),
            in_neq_wbs.eq(Cat(*in_neq_wbs_mid) != 0),
            *[in_neq_cur_grp[g].eq(in_blk[2 * g:2 * g + 2] != wb_cur_blk[2 * g:2 * g + 2]) for g in range(13)],
            in_neq_cur_mid[0].eq(Cat(*in_neq_cur_grp[0:4]) != 0),
            in_neq_cur_mid[1].eq(Cat(*in_neq_cur_grp[4:8]) != 0),
            in_neq_cur_mid[2].eq(Cat(*in_neq_cur_grp[8:11]) != 0),
            in_neq_cur_mid[3].eq(Cat(*in_neq_cur_grp[11:13]) != 0),
            in_neq_cur.eq(Cat(*in_neq_cur_mid) != 0),
            wbs_miss_next.eq(Mux(wbs_consume, in_neq_wbs, wb_cur_valid & ~wb_promote_cur & in_neq_cur)),
            wb_miss.eq(wbs_miss_ctrl),
            wb_miss_hit.eq(wbs_consume & wbs_miss_ctrl),
            tx_load_wb.eq(wb_miss_hit | (~wbs_consume & wb_promote_cur)),
        ]

        self.sync += [
            If(init_clear,
                wbs_valid.eq(0),
                *[v.eq(0) for v in wbs_valid_h],
                wb_cur_valid.eq(0),
                wb_cur_en.eq(0),
                wb_pending_valid.eq(0),
                *[p.eq(0) for p in wb_pend_g],
                *[p.eq(0) for p in wb_pend_tx_h],
                wb_pend_f3d_b.eq(0),
                wbs_miss_ctrl.eq(0),
                wbs_miss_blk.eq(0),
                *[m.eq(0) for m in wbs_miss_h],
            ).Else(
                If(~wb_pending_valid,
                    wbs_valid.eq(wbs_in_valid),
                    *[v.eq(wbs_in_valid) for v in wbs_valid_h],
                    wbs_blk.eq(in_blk),
                    wbs_lane_hit.eq(Cat(*lane_hit)),
                    wbs_din_lo.eq(Mux(bl_emit_px, b1_h16, Mux(fb_fmt == FMT_XRGB8888, px32_out[0:16], px16_out))),
                    wbs_din_hi.eq(Mux(bl_emit_px, b1_h16, Mux(fb_fmt == FMT_XRGB8888, px32_out[16:32], px16_out))),
                    wbs_miss_ctrl.eq(wbs_miss_next),
                    wbs_miss_blk.eq(wbs_miss_next),
                    *[m.eq(wbs_miss_next) for m in wbs_miss_h],
                ),
                If(wbs_consume,
                    wb_cur_valid.eq(1),
                    wb_cur_blk.eq(wbs_blk),
                    If(wb_miss,
                        wb_pending_valid.eq(1),
                        *[p.eq(1) for p in wb_pend_g],
                        *[p.eq(1) for p in wb_pend_tx_h],
                        wb_pend_f3d_b.eq(1),
                    ),
                    If(wbs_miss_blk,
                        wb_pending_blk.eq(wb_cur_blk),
                    ),
                    *[
                        If(wbs_lane_hit[h],
                            wb_cur_words[h].eq(wbs_din_hi if (h & 1) else wbs_din_lo),
                            wb_cur_en[h].eq(1),
                        ).Elif(wb_miss,
                            wb_cur_en[h].eq(0),
                        )
                        for h in range(16)
                    ],
                ).Elif(wb_promote_cur,
                    wb_pending_valid.eq(1),
                    *[p.eq(1) for p in wb_pend_g],
                    *[p.eq(1) for p in wb_pend_tx_h],
                    wb_pend_f3d_b.eq(1),
                    wb_pending_blk.eq(wb_cur_blk),
                    wb_cur_valid.eq(0),
                    wb_cur_en.eq(0),
                    wbs_miss_ctrl.eq(0),
                    wbs_miss_blk.eq(0),
                    *[m.eq(0) for m in wbs_miss_h],
                ),
                If(wb_clear_pending,
                    wb_pending_valid.eq(0),
                    *[p.eq(0) for p in wb_pend_g],
                    *[p.eq(0) for p in wb_pend_tx_h],
                    wb_pend_f3d_b.eq(0),
                ),
            ),
            If(init_clear | self.ui_rd_valid,
                *[r.eq(0) for r in rd_wait_h],
            ).Elif(enter_rd_wait,
                *[r.eq(1) for r in rd_wait_h],
            ),
        ]

        # Z-buffer retention & per-block dirty/loaded metadata
        z_row_valid = Signal()
        z_cur_y = Signal(12, reset_less=True)
        z_blk_loaded = [Signal(reset_less=True) for _ in range(max_z_blks)]
        z_blk_dirty = [Signal(reset_less=True) for _ in range(max_z_blks)]
        z_dirty_any = Signal(reset=0)
        z_dirty_min = Signal(z_blk_bits, reset_less=True)
        z_dirty_max = Signal(z_blk_bits, reset_less=True)

        # Row cache: ``z_rows`` Z row slots (slot = y mod z_rows) share the
        # ZBufferUnit memories.  The active row's metadata lives in the
        # registers above; parked rows keep theirs in ``g3d_ztab``.  Dirty
        # rows are written back only on eviction or at a barrier.
        z_slot = Signal(z_slot_bits, reset_less=True)
        self.comb += pipe.zbuf.slot.eq(z_slot)
        z_tab_w = 12 + 2 * z_blk_bits + 1 + 26 + 2 * max_z_blks
        # z_tab_q may be absorbed into the BSRAM output register; the
        # restore/flush cones read the fabric copy z_tab_q2.
        z_tab_q = Signal(z_tab_w, reset_less=True)
        z_tab_q2 = Signal(z_tab_w, reset_less=True)
        _o = [0]

        def _tf(w):
            s = z_tab_q2[_o[0]:_o[0] + w]
            _o[0] += w
            return s
        tq_y, tq_dmin, tq_dmax, tq_dany, tq_dma = _tf(12), _tf(z_blk_bits), _tf(z_blk_bits), _tf(1), _tf(26)
        tq_loaded = [_tf(1) for _ in range(max_z_blks)]
        tq_dirty = [_tf(1) for _ in range(max_z_blks)]
        assert _o[0] == z_tab_w
        z_restore = Signal()     # load the active-row registers from z_tab_q

        z_inv_all = Signal()
        z_mark_row_valid = Signal()
        z_set_loaded_en = Signal()
        z_clr_dirty_en = Signal()
        z_blk_idx = Signal(z_blk_bits, reset_less=True)
        z_cur_dirty_hit = Signal()
        z_cur_loaded_hit = Signal()
        self.comb += [
            z_cur_dirty_hit.eq(Array(z_blk_dirty)[z_blk_idx]),
            z_cur_loaded_hit.eq(Array(z_blk_loaded)[z_blk_idx]),
        ]

        z_out_blk = pipe.frag3d.out_x[4:4 + z_blk_bits]
        z_we = self.active & pipe.zbuf.we_z
        z_we_q = Signal(reset=0)
        z_we_q.attr.add(("syn_maxfan", 16))
        z_out_blk_q = Signal(z_blk_bits, reset_less=True)
        z_out_blk_q.attr.add(("syn_maxfan", 16))
        self.sync += [
            If(init_clear,
                z_we_q.eq(0),
            ).Else(
                z_we_q.eq(z_we),
            ),
            z_out_blk_q.eq(z_out_blk),
        ]

        z_inv_q = [Signal(reset=0, name=f"g3d_z_inv_q{k}") for k in range(4)]
        for _s in z_inv_q:
            _s.attr.add(("syn_preserve", 1))
        z_blk_mid = max_z_blks // 2
        self.sync += [
            *[q.eq(z_inv_all) for q in z_inv_q],
            If(z_restore,
                z_row_valid.eq(1),
                z_dirty_any.eq(tq_dany),
                z_dirty_min.eq(tq_dmin),
                z_dirty_max.eq(tq_dmax),
                *[v.eq(t) for v, t in zip(z_blk_loaded[:z_blk_mid], tq_loaded[:z_blk_mid])],
            ).Elif(z_inv_q[0],
                z_row_valid.eq(0),
                z_dirty_any.eq(0),
                *[v.eq(0) for v in z_blk_loaded[:z_blk_mid]],
            ).Else(
                If(z_mark_row_valid,
                    z_row_valid.eq(1),
                ),
                If(z_set_loaded_en,
                    *[If(z_blk_idx == b, z_blk_loaded[b].eq(1)) for b in range(z_blk_mid)],
                ),
                If(z_we_q,
                    z_dirty_any.eq(1),
                    If(~z_dirty_any | (z_out_blk_q < z_dirty_min), z_dirty_min.eq(z_out_blk_q)),
                    If(~z_dirty_any | (z_out_blk_q > z_dirty_max), z_dirty_max.eq(z_out_blk_q)),
                ),
            ),
            If(z_restore,
                *[v.eq(t) for v, t in zip(z_blk_loaded[z_blk_mid:], tq_loaded[z_blk_mid:])],
            ).Elif(z_inv_q[1],
                *[v.eq(0) for v in z_blk_loaded[z_blk_mid:]],
            ).Else(
                If(z_set_loaded_en,
                    *[If(z_blk_idx == b, z_blk_loaded[b].eq(1)) for b in range(z_blk_mid, max_z_blks)],
                ),
            ),
            If(z_restore,
                *[d.eq(t) for d, t in zip(z_blk_dirty[:z_blk_mid], tq_dirty[:z_blk_mid])],
            ).Elif(z_inv_q[2],
                *[d.eq(0) for d in z_blk_dirty[:z_blk_mid]],
            ).Else(
                If(z_clr_dirty_en,
                    *[If(z_blk_idx == b, z_blk_dirty[b].eq(0)) for b in range(z_blk_mid)],
                ),
                If(z_we_q,
                    *[If(z_out_blk_q == b, z_blk_dirty[b].eq(1)) for b in range(z_blk_mid)],
                ),
            ),
            If(z_restore,
                *[d.eq(t) for d, t in zip(z_blk_dirty[z_blk_mid:], tq_dirty[z_blk_mid:])],
            ).Elif(z_inv_q[3],
                *[d.eq(0) for d in z_blk_dirty[z_blk_mid:]],
            ).Else(
                If(z_clr_dirty_en,
                    *[If(z_blk_idx == b, z_blk_dirty[b].eq(0)) for b in range(z_blk_mid, max_z_blks)],
                ),
                If(z_we_q,
                    *[If(z_out_blk_q == b, z_blk_dirty[b].eq(1)) for b in range(z_blk_mid, max_z_blks)],
                ),
            ),
        ]

        # Span hit detection for tri.row_sync_req
        span_lo = Signal(z_blk_bits)
        span_hi = Signal(z_blk_bits)
        self.comb += [
            span_lo.eq(pipe.tri.row_x0[4:4 + z_blk_bits]),
            span_hi.eq(pipe.tri.row_x1[4:4 + z_blk_bits]),
        ]
        span_all_loaded = Signal()
        z_span_hit_r = Signal(reset_less=True)
        z_row_mismatch_r = Signal(reset_less=True)
        self.comb += span_all_loaded.eq(
            Cat(*[
                ((b < span_lo) | (b > span_hi)) | z_blk_loaded[b]
                for b in range(max_z_blks)
            ]) == Constant((1 << max_z_blks) - 1, max_z_blks)
        )
        self.sync += [
            z_span_hit_r.eq(z_row_valid & (z_cur_y == pipe.tri.row_y) & span_all_loaded),
            z_row_mismatch_r.eq(z_row_valid & (z_cur_y != pipe.tri.row_y)),
        ]

        # Command fetcher state & shared packet/beat registers
        # beat0/1/2 double as DMA staging for CMD_BLIT_RGB565 & CMD_LOAD_TMEM when no trap runs.
        cmd_cur_blk = Signal(26, reset_less=True)
        cmd_cur_blk_p1 = Signal(26, reset_less=True)
        self.sync += cmd_cur_blk_p1.eq(cmd_cur_blk + 1)
        cmd_beats_rem = Signal(27, reset_less=True)
        beat0 = Signal(256, reset_less=True)
        beat1 = Signal(256, reset_less=True)
        beat2 = Signal(256, reset_less=True)
        beat3_w24 = Signal(32, reset_less=True)
        cmd_op_lat = Signal(4, reset_less=True)

        # Shared 12x16 -> 28b row-offset multiplier across Z_FLUSH, Z_LOAD, CLEAR, BLIT
        mul_en = Signal()
        mul_y = Signal(12)
        mul_s = Signal(16)
        mul_y_q = Signal(12, reset_less=True)
        mul_s_q = Signal(16, reset_less=True)
        ymul_q = Signal(28, reset_less=True)
        self.sync += [
            If(mul_en,
                mul_y_q.eq(mul_y),
                mul_s_q.eq(mul_s),
            ),
            ymul_q.eq(mul_y_q * mul_s_q),
        ]

        # Post-barrier continuation target:
        # 0=FINISH, 1=SET_TARGET, 2=CLEAR, 3=BLIT, 4=LOAD_TMEM
        post_barrier = Signal(3, reset_less=True)
        z_sync_after_flush = Signal()  # 0=barrier return, 1=row_sync load

        # Z load/flush & shared DMA block counter
        dma_blk = Signal(26, reset_less=True)
        z_blk_end = Signal(z_blk_bits, reset_less=True)
        z_word_idx = Signal(3, reset_less=True)
        # DMA block base of the resident Z row, captured when it is loaded so
        # a later flush does not recompute (or re-multiply) its address.
        z_row_dma = Signal(26, reset_less=True)
        z_row_byte_addr = Signal(32)
        # dma_blk/z_blk_idx are stable for the whole Z_FLUSH_PACK burst.
        z_flush_blk = Signal(26, reset_less=True)
        self.sync += z_flush_blk.eq(dma_blk + z_blk_idx)
        self.comb += z_row_byte_addr.eq(zbuf_addr + ymul_q)

        # Next-row Z prefetch: when a row's span is loaded, read-ahead stream
        # B is pointed at the same blocks of the row below, so the next row
        # sync finds them in the ring (raster runs top to bottom).  All terms
        # are registered: zbuf base + stride is constant per target, the
        # next row's block base is captured in Z_LOAD_BASE beside z_row_dma,
        # and the hint itself is recomputed every cycle from registers.
        z_next_base_q = Signal(32, reset_less=True)
        z_next_dma = Signal(26, reset_less=True)
        z_span_lo_r = Signal(z_blk_bits, reset_less=True)
        z_pf_blk = Signal(26, reset_less=True)
        z_pf_cnt = Signal(z_blk_bits + 1, reset_less=True)
        self.sync += [
            z_next_base_q.eq(zbuf_addr + zbuf_stride_bytes),
            z_pf_blk.eq(z_next_dma + z_span_lo_r),
            z_pf_cnt.eq(z_blk_end - z_span_lo_r + 1),
        ]

        # Parked-row table and per-slot valid/dirty flags.
        z_park = Signal()        # write the active row into its slot
        z_take = Signal()        # slot z_tab_radr leaves the table
        z_inv_slots = Signal()   # drop every parked row
        z_bar_mode = Signal(reset=0)   # barrier write-back scan in progress
        z_bar_slot = Signal(z_slot_bits, reset_less=True)
        z_tab_radr = Signal(z_slot_bits, reset_less=True)
        z_slot_valid = Signal(z_rows, reset=0)
        z_slot_dirty = Signal(z_rows, reset_less=True)
        # Register file, written one cycle after Z_PARK through registered,
        # replicated per-row enables (the active-row registers are unchanged
        # until Z_FETCH4).  z_tab_q re-reads every cycle, so the entry is
        # current by the time Z_FETCH3 samples it.
        z_tab_rows = [Signal(z_tab_w, reset_less=True, name=f"g3d_ztab{i}")
                      for i in range(z_rows)]
        z_tab_wd = Signal(z_tab_w)
        z_tab_reps = 4
        z_tab_chunk = (z_tab_w + z_tab_reps - 1) // z_tab_reps
        z_tab_we = [[Signal(reset=0, name=f"g3d_ztab_we{i}_{c}") for c in range(z_tab_reps)]
                    for i in range(z_rows)]
        for row in z_tab_we:
            for s in row:
                s.attr.add(("syn_preserve", 1))
        self.sync += [
            *[we.eq(z_park & (z_slot == i)) for i, row in enumerate(z_tab_we) for we in row],
            *[If(z_tab_we[i][c],
                  z_tab_rows[i][c * z_tab_chunk:(c + 1) * z_tab_chunk].eq(
                      z_tab_wd[c * z_tab_chunk:(c + 1) * z_tab_chunk]))
              for i in range(z_rows) for c in range(z_tab_reps)],
        ]
        z_sel_valid = Signal()
        z_sel_dirty = Signal()
        self.comb += [
            z_tab_wd.eq(Cat(z_cur_y, z_dirty_min, z_dirty_max, z_dirty_any,
                                  z_row_dma, *z_blk_loaded, *z_blk_dirty)),
            z_sel_valid.eq(Array([z_slot_valid[i] for i in range(z_rows)])[z_tab_radr]),
            z_sel_dirty.eq(Array([z_slot_dirty[i] for i in range(z_rows)])[z_tab_radr]),
        ]
        z_hit_r = Signal(reset_less=True)     # parked row_y in slot z_tab_radr
        z_evict_r = Signal(reset_less=True)   # slot holds another dirty row
        self.sync += [
            z_tab_q.eq(Array(z_tab_rows)[z_tab_radr]),
            z_tab_q2.eq(z_tab_q),
            z_hit_r.eq(z_sel_valid & (z_tab_q[0:12] == pipe.tri.row_y)),
            z_evict_r.eq(z_sel_valid & z_sel_dirty),
            z_tab_radr.eq(Mux(z_bar_mode, z_bar_slot, pipe.tri.row_y[:z_slot_bits])),
            If(z_inv_slots,
                z_slot_valid.eq(0),
            ).Else(*[
                If(z_take & (z_tab_radr == i),
                    z_slot_valid[i].eq(0),
                ).Elif(z_park & (z_slot == i),
                    z_slot_valid[i].eq(1),
                    z_slot_dirty[i].eq(z_dirty_any),
                ) for i in range(z_rows)
            ]),
        ]

        # Clear working registers (constant fields alias beat0 directly; beat0 untouched until FETCH_CHK)
        clr_color_en = beat0[4]
        clr_z_en = beat0[5]
        clr_x = beat0[32:44]
        clr_y = beat0[48:60]
        clr_w = beat0[64:76]
        clr_h = beat0[80:92]
        clr_col_val = beat0[96:128]
        clr_z_val = beat0[128:144]
        clr_phase_z = Signal(reset_less=True)
        clr_row_addr = Signal(32, reset_less=True)
        clr_beat_off = Signal(5, reset_less=True)
        clr_row_bytes_total = Signal(16, reset_less=True)
        clr_row_rem = Signal(16, reset_less=True)
        clr_rows_left = Signal(12, reset_less=True)
        clr_stride_cur = Signal(16, reset_less=True)
        clr_pat32 = Signal(32, reset_less=True)
        clr_hi_nz = Signal()
        clr_sum7 = Signal(7)
        clr_end_c = Signal(6)
        clr_mask_c = Signal(32)
        clr_last_beat_r = Signal(reset_less=True)
        clr_last_row_r = Signal(reset_less=True)
        clr_rem_next_r = Signal(16, reset_less=True)
        self.comb += [
            clr_hi_nz.eq(clr_row_rem[6:16] != 0),
            clr_sum7.eq(clr_row_rem[0:6] + clr_beat_off),
            clr_end_c.eq(Mux(clr_hi_nz | (clr_sum7 >= 32), 32, clr_sum7[0:6])),
            clr_mask_c.eq(Cat(*[(clr_beat_off <= i) & (i < clr_end_c) for i in range(32)])),
        ]

        # BLIT working registers (constant fields alias beat0; beat1 holds src beat; 1 px/cycle into wb_cur)
        bl_src_addr = beat0[32:64]
        bl_src_stride = beat0[64:80]
        bl_dst_addr = beat0[96:128]
        bl_dst_stride = beat0[128:144]
        bl_dst_x = beat0[160:172]
        bl_dst_y = beat0[176:188]
        bl_w = beat0[192:204]
        bl_h = beat0[208:220]
        bl_src_x = beat0[224:236]
        bl_src_y = beat0[240:252]

        bl_src_row_byte = Signal(32, reset_less=True)
        bl_dst_row_byte = Signal(32, reset_less=True)
        bl_rows_left = Signal(12, reset_less=True)
        bl_s_idx = Signal(4, reset_less=True)
        bl_align_rem = Signal(4, reset_less=True)
        bl_px_rem = Signal(12, reset_less=True)
        bl_s_cur_valid = Signal(reset_less=True)
        bl_row_done = Signal(reset_less=True)

        # Decoupled 256-bit register control strobes (all DDR reads enter via tx_buf;
        # beat0/1/2 shift in 32 bits/cycle from tx_buf[0:32] to avoid 256b routing fanout)
        ld_beat0_sh32 = Signal()
        ld_beat1_sh32 = Signal()
        ld_beat2_sh32 = Signal()
        ld_beat3_tx = Signal()
        sh_b1_16 = Signal()
        tx_sh_z_in = Signal()
        tx_sh_z_out = Signal()
        tx_load_clr = Signal()
        tx_load_clrmask = Signal()
        tx_mask_all = Signal()
        tx_sh32 = Signal()
        tx_load_wb_h = [Signal(name=f"g3d_tx_ldwb_h{h}") for h in range(16)]
        tx_load_rd_h = [Signal(name=f"g3d_tx_ldrd_h{h}") for h in range(16)]
        bl_rd_cap_sh = Signal(reset=0, reset_less=True, name="g3d_bl_rd_cap_sh")
        bl_rd_cap_sh.attr.add(("syn_preserve", 1))
        bl_rd_cap_sh.attr.add(("syn_maxfan", 16))
        tx_sh_z_out_q = Signal(reset=0, reset_less=True, name="g3d_tx_sh_zout_q")
        tx_sh_z_in_q = Signal(reset=0, reset_less=True, name="g3d_tx_sh_zin_q")
        tx_load_clr_q = Signal(reset=0, reset_less=True, name="g3d_tx_ld_clr_q")
        tx_sh_z_in_h = [Signal(reset=0, reset_less=True, name=f"g3d_tx_zin_h{h}") for h in range(16)]
        tx_load_clr_h = [Signal(reset=0, reset_less=True, name=f"g3d_tx_lclr_h{h}") for h in range(16)]
        tx_sh_clr_q = [Signal(reset=0, reset_less=True, name=f"g3d_tx_shclr_q{h}") for h in range(16)]
        tx_buf_ce_h = [Signal(name=f"g3d_tx_ce_h{h}") for h in range(16)]
        for _s in (tx_sh_z_out_q, tx_sh_z_in_q, tx_load_clr_q, *tx_sh_z_in_h, *tx_load_clr_h, *tx_sh_clr_q):
            _s.attr.add(("syn_preserve", 1))
        for _sigs in (tx_load_wb_h, tx_load_rd_h, tx_buf_ce_h):
            for _sig in _sigs:
                _sig.attr.add(("syn_keep", 1))
        self.comb += [
            tx_sh32.eq(tx_sh_z_in | tx_sh_z_out | bl_rd_cap_sh),
            *[tx_load_wb_h[h].eq((wbs_valid_h[h] & ~wb_pend_tx_h[h] & wbs_miss_h[h])
                                 | (~(wbs_valid_h[h] & ~wb_pend_tx_h[h]) & wb_prom_h[h]))
              for h in range(16)],
            *[tx_load_rd_h[h].eq(rd_wait_h[h] & self.ui_rd_valid_g[h // 2]) for h in range(16)],
            *[tx_buf_ce_h[h].eq(tx_load_wb_h[h] | tx_load_rd_h[h] | tx_sh_clr_q[h]) for h in range(16)],
        ]

        z_parts, z_subs = pipe.zbuf.parts, pipe.zbuf.subs
        z_sw = 16 * z_parts
        self.comb += pipe.zbuf.ext_wr_dat.eq(
            Array([tx_buf[z_sw * q:z_sw * (q + 1)] for q in range(z_subs)])[pipe.zbuf.ext_wr_sub])
        # Z flush keeps tx_buf's 32-bit top shift-in: word w (lanes 2w, 2w+1)
        # is the (w % (parts/2))-th 32-bit slice of sub-block w // (parts/2).
        z_wps = z_parts // 2
        z_flush_w32 = Signal(32)
        self.comb += z_flush_w32.eq(
            Array([pipe.zbuf.ext_rd_dat[32 * i:32 * (i + 1)] for i in range(z_wps)])[z_word_idx[:max((z_wps - 1).bit_length(), 1)]]
            if z_wps > 1 else pipe.zbuf.ext_rd_dat[0:32])

        ld_beat1_sh32_h = [Signal(name=f"g3d_ld_b1_h{k}") for k in range(8)]
        for _s in ld_beat1_sh32_h:
            _s.attr.add(("syn_keep", 1))
        # sh_b1_16 is a pure function of the FSM state (BLIT_STEP/BLIT_ALIGN/
        # TMEM_UNPACK/TMEM_SKIP16).  Register per-slice replicas from the
        # next-state bits so each 32-bit beat1 slice gets its own CE FF instead
        # of one merged high-fanout LUT net.
        sh_b1_16_h = [Signal(reset=0, reset_less=True, name=f"g3d_sh_b1_q{k}") for k in range(8)]
        for _s in sh_b1_16_h:
            _s.attr.add(("syn_preserve", 1))
        self.comb += [s.eq(ld_beat1_sh32) for s in ld_beat1_sh32_h]
        self.sync += [
            If(ld_beat0_sh32,
                beat0.eq(Cat(beat0[32:256], tx_buf[0:32])),
            ),
            *[
                If(ld_beat1_sh32_h[k],
                    beat1[32*k:32*(k+1)].eq(
                        tx_buf[0:32] if k == 7 else beat1[32*(k+1):32*(k+2)]
                    ),
                ).Elif(sh_b1_16_h[k],
                    beat1[32*k:32*(k+1)].eq(
                        Cat(beat1[240:256], Constant(0, 16)) if k == 7
                        else beat1[32*k+16:32*(k+1)+16]
                    ),
                )
                for k in range(8)
            ],
            If(ld_beat2_sh32,
                beat2.eq(Cat(beat2[32:256], tx_buf[0:32])),
            ),
            If(ld_beat3_tx,
                beat3_w24.eq(tx_buf[0:32]),
            ),
            *[
                If(tx_buf_ce_h[h],
                    tx_buf[16 * h:16 * (h + 1)].eq(Mux(tx_load_wb_h[h],
                        wb_cur_data[16 * h:16 * (h + 1)],
                        Mux(tx_load_rd_h[h],
                            self.ui_rd_data[16 * h:16 * (h + 1)],
                            Mux(tx_load_clr_h[h],
                                clr_pat32[16 * (h & 1):16 * ((h & 1) + 1)],
                                tx_buf[16 * (h + 2):16 * (h + 3)] if h < 14
                                else Mux(tx_sh_z_in_h[h],
                                         z_flush_w32[16 * (h & 1):16 * ((h & 1) + 1)],
                                         Constant(0, 16)),
                            ),
                        ),
                    )),
                )
                for h in range(16)
            ],
            If(tx_load_wb,
                tx_mask.eq(wb_cur_mask),
            ).Elif(tx_mask_all,
                tx_mask.eq(0xFFFFFFFF),
            ).Elif(tx_load_clrmask,
                tx_mask.eq(clr_mask_c),
            ),
        ]

        # TMEM DMA load registers (uses beat1 as beat buffer; constant fields alias beat0)
        tmem_dma_en = Signal()
        tmem_dma_dat = Signal(32)
        tmem_dma_rgb565 = beat0[4]
        tmem_dma_cfg_new = beat0[96:121]
        tmem_dma_log2w = beat0[103:107]
        tmem_dma_base = Cat(beat0[111:121], Constant(0, 2))
        tmem_dma_rem = Signal(16, reset_less=True)
        tmem_dma_idx = Signal(16, reset_less=True)
        tmem_dma_lane = Signal(4, reset_less=True)

        tmem_u_c = Signal(12)
        tmem_v_c = Signal(12)
        tmem_wr_en_q = Signal(reset=0)
        tmem_wr_u_q = Signal(12, reset_less=True)
        tmem_wr_v_q = Signal(12, reset_less=True)
        tmem_wr_log2w_q = Signal(4, reset_less=True)
        tmem_wr_base_q = Signal(12, reset_less=True)
        tmem_wr_dat_q = Signal(32, reset_less=True)
        self.comb += [
            Case(tmem_dma_log2w, {
                0: [tmem_u_c.eq(0), tmem_v_c.eq(tmem_dma_idx[0:12])],
                **{k: [tmem_u_c.eq(tmem_dma_idx[0:k]), tmem_v_c.eq(tmem_dma_idx >> k)]
                   for k in range(1, 9)},
                "default": [tmem_u_c.eq(tmem_dma_idx[0:8]), tmem_v_c.eq(tmem_dma_idx >> 8)],
            }),
            pipe.tmem.wr_en.eq(tmem_wr_en_q),
            pipe.tmem.wr_u.eq(tmem_wr_u_q),
            pipe.tmem.wr_v.eq(tmem_wr_v_q),
            pipe.tmem.wr_log2_w.eq(tmem_wr_log2w_q),
            pipe.tmem.wr_base.eq(tmem_wr_base_q),
            pipe.tmem.wr_dat.eq(tmem_wr_dat_q),
        ]

        # Decode trap words (Beat 0/1/2/3) for TrapRasterizer
        w0 = beat0[0:32]
        w8, w9 = beat1[0:32], beat1[32:64]
        w10, w11 = beat1[64:96], beat1[96:128]
        w12, w13 = beat1[128:160], beat1[160:192]
        w14, w15 = beat1[192:224], beat1[224:256]

        r0_u, g0_u, b0_u, st_u0 = unpack_rgb_q10_11_signals(w8, w9)
        dr_u, dg_u, db_u, st_u1 = unpack_rgb_q10_11_signals(w10, w11)
        rs0_u, gs0_u, bs0_u, st_u2 = unpack_rgb_q10_11_signals(w12, w13)
        self.comb += st_u0 + st_u1 + st_u2

        trap_is_tex = Signal(reset_less=True)
        self.comb += [
            pipe.tri.is_tex.eq(trap_is_tex),
            pipe.tri.gouraud_en.eq(w0[4]),
            pipe.tri.persp_en.eq(Mux(trap_is_tex, w0[5], 0)),
            pipe.tri.y_start.eq(w0[8:20]),
            pipe.tri.y_count.eq(w0[20:32]),
            pipe.tri.alpha_const.eq(w14[24:32]),
            pipe.tri.xL_init.eq(beat0[32:64]),
            pipe.tri.dxL_dy.eq(beat0[64:96]),
            pipe.tri.xR_init.eq(beat0[96:128]),
            pipe.tri.dxR_dy.eq(beat0[128:160]),
            pipe.tri.z_init.eq(beat0[160:192]),
            pipe.tri.dz_dx.eq(beat0[192:224]),
            pipe.tri.dz_step0.eq(beat0[224:256]),
            pipe.tri.r_init.eq(r0_u),
            pipe.tri.g_init.eq(g0_u),
            pipe.tri.b_init.eq(b0_u),
            pipe.tri.dr_dx.eq(dr_u),
            pipe.tri.dg_dx.eq(dg_u),
            pipe.tri.db_dx.eq(db_u),
            pipe.tri.dr_step0.eq(rs0_u),
            pipe.tri.dg_step0.eq(gs0_u),
            pipe.tri.db_step0.eq(bs0_u),
            pipe.tri.s_init.eq(beat2[0:32]),
            pipe.tri.ds_dx.eq(beat2[32:64]),
            pipe.tri.ds_step0.eq(beat2[64:96]),
            pipe.tri.t_init.eq(beat2[96:128]),
            pipe.tri.dt_dx.eq(beat2[128:160]),
            pipe.tri.dt_step0.eq(beat2[160:192]),
            pipe.tri.q_init.eq(beat2[192:224]),
            pipe.tri.dq_dx.eq(beat2[224:256]),
            pipe.tri.dq_step0.eq(beat3_w24),
        ]

        # DDR3UI output (all writes stream through shared tx_buf)
        self.comb += [
            self.ui_wr_data.eq(tx_buf),
            self.ui_wr_mask.eq(~tx_mask),
        ]

        fsm = ExplicitOneHotFSM(reset_state="IDLE")
        self.submodules += fsm
        _sh_b1_next = (fsm.next_ongoing("BLIT_STEP") | fsm.next_ongoing("BLIT_ALIGN")
                       | fsm.next_ongoing("TMEM_UNPACK") | fsm.next_ongoing("TMEM_SKIP16"))
        self.sync += [s.eq(_sh_b1_next) for s in sh_b1_16_h]
        busy_r = Signal(reset=0, name="g3d_busy_r")
        active_r = Signal(reset=0, name="g3d_active_r")
        busy_r.attr.add(("syn_maxfan", 16))
        active_r.attr.add(("syn_maxfan", 16))
        self.comb += [
            self.busy.eq(busy_r),
            self.active.eq(active_r),
        ]

        z_cur_dirty_hit_r = Signal(reset_less=True)
        z_cur_loaded_hit_r = Signal(reset_less=True)
        z_blk_at_end_r = Signal(reset_less=True)
        clr_empty_r = Signal(reset_less=True)
        bl_empty_r = Signal(reset_less=True)
        tmem_empty_r = Signal(reset_less=True)
        zbuf_zero_r = Signal(reset_less=True)
        tmem_rem_is1_r = Signal(reset_less=True)
        cmd_hi_z0 = Signal(reset_less=True, name="g3d_cmd_hi_z0")
        cmd_hi_z1 = Signal(reset_less=True, name="g3d_cmd_hi_z1")
        cmd_hi_z2 = Signal(reset_less=True, name="g3d_cmd_hi_z2")
        cmd_lo_is0 = Signal(reset_less=True, name="g3d_cmd_lo_is0")
        cmd_lo_lt3 = Signal(reset_less=True, name="g3d_cmd_lo_lt3")
        cmd_rem_zero_r = Signal(reset=0, name="g3d_cmd_rem_zero_r")
        cmd_rem_lt32_r = Signal(reset_less=True, name="g3d_cmd_rem_lt32_r")
        cmd_rem_lt96_r = Signal(reset_less=True, name="g3d_cmd_rem_lt96_r")
        for _sig in (
            cmd_hi_z0, cmd_hi_z1, cmd_hi_z2, cmd_lo_is0, cmd_lo_lt3,
            cmd_rem_zero_r, cmd_rem_lt32_r, cmd_rem_lt96_r,
        ):
            _sig.attr.add(("syn_preserve", 1))

        self.sync += [
            tmem_wr_en_q.eq(Mux(busy_r, tmem_dma_en, self.apb_tmem_wr_en)),
            tmem_wr_u_q.eq(Mux(busy_r, tmem_u_c, self.apb_tmem_wr_u)),
            tmem_wr_v_q.eq(Mux(busy_r, tmem_v_c, self.apb_tmem_wr_v)),
            tmem_wr_log2w_q.eq(Mux(busy_r, tmem_dma_log2w, self.apb_tmem_wr_log2_w)),
            tmem_wr_base_q.eq(Mux(busy_r, tmem_dma_base, self.apb_tmem_wr_base)),
            tmem_wr_dat_q.eq(Mux(busy_r, tmem_dma_dat, self.apb_tmem_wr_dat)),
            z_cur_dirty_hit_r.eq(z_cur_dirty_hit),
            z_cur_loaded_hit_r.eq(z_cur_loaded_hit),
            z_blk_at_end_r.eq(z_blk_idx == z_blk_end),
            clr_empty_r.eq((clr_w == 0) | (clr_h == 0) | (~clr_color_en & ~clr_z_en)),
            bl_empty_r.eq((bl_w == 0) | (bl_h == 0)),
            tmem_empty_r.eq(beat0[64:80] == 0),
            zbuf_zero_r.eq(zbuf_addr == 0),
            z_en_r.eq((trap_z_cfg[0] | trap_z_cfg[1]) & ~zbuf_zero_r),
            cmd_hi_z0.eq(cmd_beats_rem[2:11] == 0),
            cmd_hi_z1.eq(cmd_beats_rem[11:20] == 0),
            cmd_hi_z2.eq(cmd_beats_rem[20:27] == 0),
            cmd_lo_is0.eq(cmd_beats_rem[0:2] == 0),
            cmd_lo_lt3.eq(cmd_beats_rem[0:2] != 3),
            If(init_clear | ~active_r,
                cmd_rem_zero_r.eq(0),
            ).Else(
                cmd_rem_zero_r.eq(cmd_hi_z0 & cmd_hi_z1 & cmd_hi_z2 & cmd_lo_is0),
            ),
            cmd_rem_lt32_r.eq(cmd_hi_z0 & cmd_hi_z1 & cmd_hi_z2 & cmd_lo_is0),
            cmd_rem_lt96_r.eq(cmd_hi_z0 & cmd_hi_z1 & cmd_hi_z2 & cmd_lo_lt3),
        ]

        g3d_pipe_busy_r = Signal()
        g3d_downstream_busy_r = Signal()
        fetch_beat_idx = Signal(2, reset_less=True)
        self.sync += [
            g3d_pipe_busy_r.eq(pipe.pipe_busy | wbs_valid | z_we_q),
            g3d_downstream_busy_r.eq(pipe.downstream_busy | wbs_valid | z_we_q),
        ]

        fsm.act("IDLE",
            self.done.eq(0),
            If(self.start,
                NextValue(busy_r, 1),
                NextValue(self.err_param, 0),
                NextState("INIT"),
            ),
        )
        fsm.act("INIT",
            init_clear.eq(1),
            self.ra_hint_a.eq(1),
            self.ra_hint_a_blk.eq(self.csr_cmd_addr[5:31]),
            self.ra_hint_a_cnt.eq(self.csr_cmd_bytes[5:32]),
            z_inv_all.eq(1),
            z_inv_slots.eq(1),
            NextValue(z_bar_mode, 0),
            NextValue(fb_addr, self.csr_fb_addr),
            NextValue(fb_stride_bytes, self.csr_fb_stride),
            NextValue(fb_w, 640),
            NextValue(fb_h, 480),
            NextValue(fb_fmt, FMT_RGB565),
            NextValue(zbuf_addr, self.csr_zbuf_addr),
            NextValue(zbuf_stride_bytes, self.csr_fb_stride),
            NextValue(tex_cfg_def, self.csr_tex_cfg[0:25]),
            NextValue(bg_color, self.csr_bg_color),
            NextValue(z_cfg_def, self.csr_z_cfg[0:6]),
            NextValue(trap_z_cfg, self.csr_z_cfg[0:6]),
            NextValue(trap_tex_cfg, self.csr_tex_cfg[0:25]),
            NextValue(cmd_cur_blk, self.csr_cmd_addr[5:31]),
            NextValue(cmd_beats_rem, self.csr_cmd_bytes[5:32]),
            If((self.csr_cmd_addr[0:5] != 0)
               | (self.csr_cmd_bytes == 0)
               | (self.csr_cmd_bytes[0:5] != 0),
                NextValue(self.err_param, 1),
                NextValue(active_r, 0),
                NextState("FINISH"),
            ).Else(
                NextValue(active_r, 1),
                NextState("FETCH_CHK"),
            ),
        )

        # --- Command Fetch & Decode ---
        fsm.act("FETCH_CHK",
            If(cmd_rem_zero_r,
                NextValue(post_barrier, 0),
                NextState("BARRIER_PIPE"),
            ).Else(
                NextValue(ui_req_blk_r, cmd_cur_blk),
                NextState("FETCH_B0_REQ"),
            ),
        )
        fsm.act("FETCH_B0_REQ",
            self.ui_cmd.eq(1),
            self.ui_cmd_en.eq(1),
            If(self.ui_cmd_ready,
                enter_rd_wait.eq(1),
                NextValue(cmd_cur_blk, cmd_cur_blk_p1),
                NextValue(cmd_beats_rem, cmd_beats_rem - 1),
                NextState("FETCH_B0_WAIT"),
            ),
        )
        fsm.act("FETCH_B0_WAIT",
            If(self.ui_rd_valid,
                NextValue(z_word_idx, 0),
                NextState("FETCH_B0_CAP"),
            ),
        )
        fsm.act("FETCH_B0_CAP",
            ld_beat0_sh32.eq(1),
            tx_sh_z_out.eq(1),
            If(z_word_idx == 0,
                NextValue(cmd_op_lat, tx_buf[0:4]),
            ),
            If(z_word_idx == 7,
                NextState("DECODE_B0"),
            ).Else(
                NextValue(z_word_idx, z_word_idx + 1),
            ),
        )
        fsm.act("DECODE_B0",
            If(cmd_op_lat == CMD_END,
                NextValue(post_barrier, 0),
                NextState("BARRIER_PIPE"),
            ).Elif(cmd_op_lat == CMD_SET_TARGET,
                NextValue(post_barrier, 1),
                NextState("BARRIER_PIPE"),
            ).Elif(cmd_op_lat == CMD_CLEAR,
                NextValue(post_barrier, 2),
                NextState("BARRIER_PIPE"),
            ).Elif((cmd_op_lat == CMD_TRAP_RGB) | (cmd_op_lat == CMD_TRAP_TEX),
                NextValue(trap_is_tex, cmd_op_lat == CMD_TRAP_TEX),
                If(((cmd_op_lat == CMD_TRAP_RGB) & cmd_rem_lt32_r)
                   | ((cmd_op_lat == CMD_TRAP_TEX) & cmd_rem_lt96_r),
                    NextValue(self.err_param, 1),
                    NextValue(post_barrier, 0),
                    NextState("BARRIER_PIPE"),
                ).Else(
                    NextValue(fetch_beat_idx, 1),
                    NextValue(ui_req_blk_r, cmd_cur_blk),
                    NextState("FETCH_BN_REQ"),
                ),
            ).Elif(cmd_op_lat == CMD_BLIT_RGB565,
                NextValue(post_barrier, 3),
                NextState("BARRIER_PIPE"),
            ).Elif(cmd_op_lat == CMD_LOAD_TMEM,
                NextValue(post_barrier, 4),
                NextState("BARRIER_PIPE"),
            ).Else(
                NextValue(self.err_param, 1),
                NextValue(post_barrier, 0),
                NextState("BARRIER_PIPE"),
            ),
        )

        # Fetch beats 1..3 for traps (shared multi-beat loop)
        fsm.act("FETCH_BN_REQ",
            self.ui_cmd.eq(1),
            self.ui_cmd_en.eq(1),
            If(self.ui_cmd_ready,
                enter_rd_wait.eq(1),
                NextValue(cmd_cur_blk, cmd_cur_blk_p1),
                NextValue(cmd_beats_rem, cmd_beats_rem - 1),
                NextState("FETCH_BN_WAIT"),
            ),
        )
        fsm.act("FETCH_BN_WAIT",
            If(self.ui_rd_valid,
                NextValue(z_word_idx, 0),
                NextState("FETCH_BN_CAP"),
            ),
        )
        fsm.act("FETCH_BN_CAP",
            If(fetch_beat_idx == 1,
                ld_beat1_sh32.eq(1),
                tx_sh_z_out.eq(1),
                If(z_word_idx == 7,
                    If(trap_is_tex,
                        NextValue(fetch_beat_idx, 2),
                        NextValue(ui_req_blk_r, cmd_cur_blk),
                        NextState("FETCH_BN_REQ"),
                    ).Else(
                        NextState("TRAP_WAIT_PIPE"),
                    ),
                ).Else(
                    NextValue(z_word_idx, z_word_idx + 1),
                ),
            ).Elif(fetch_beat_idx == 2,
                ld_beat2_sh32.eq(1),
                tx_sh_z_out.eq(1),
                If(z_word_idx == 7,
                    NextValue(fetch_beat_idx, 3),
                    NextValue(ui_req_blk_r, cmd_cur_blk),
                    NextState("FETCH_BN_REQ"),
                ).Else(
                    NextValue(z_word_idx, z_word_idx + 1),
                ),
            ).Else(
                ld_beat3_tx.eq(1),
                NextState("TRAP_WAIT_PIPE"),
            ),
        )

        # Before starting next trap: drain prior fragment pipeline (preserving wb_cur & Z_LB!)
        fsm.act("TRAP_WAIT_PIPE",
            If(wb_pending_valid,
                use_wb_blk.eq(1),
                self.ui_cmd.eq(0),
                self.ui_cmd_en.eq(1),
                self.ui_wr_en.eq(1),
                If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                    wb_clear_pending.eq(1),
                ),
            ).Elif(~g3d_pipe_busy_r,
                NextValue(trap_z_cfg, Mux(w0[6], w14[0:6], z_cfg_def)),
                NextValue(trap_tex_cfg, Mux(trap_is_tex, Mux(w0[7], w15[0:25], tex_cfg_def), 0)),
                NextState("TRAP_START"),
            ),
        )
        fsm.act("TRAP_START",
            pipe.tri.start.eq(1),
            NextState("RUN_TRAP"),
        )

        # Active Trapezoid Execution + II=1 Writeback Drain + Row-Sync Handler
        fsm.act("RUN_TRAP",
            If(wb_pending_valid,
                use_wb_blk.eq(1),
                self.ui_cmd.eq(0),
                self.ui_cmd_en.eq(1),
                self.ui_wr_en.eq(1),
                If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                    wb_clear_pending.eq(1),
                ),
            ).Elif(~pipe.tri.busy & ~g3d_pipe_busy_r,
                NextState("FETCH_CHK"),
            ).Elif(pipe.tri.row_sync_req & ~g3d_downstream_busy_r,
                If(~z_en_r,
                    pipe.tri.row_sync_ack.eq(1),
                ).Else(
                    NextState("Z_SYNC_CHK"),
                ),
            ),
        )
        fsm.act("Z_SYNC_CHK",
            # Start the new row's address multiply now; flush no longer uses
            # the multiplier, so Z_LOAD_INIT can skip its wait state.
            mul_en.eq(1),
            mul_y.eq(pipe.tri.row_y),
            mul_s.eq(zbuf_stride_bytes),
            If(z_span_hit_r,
                pipe.tri.row_sync_ack.eq(1),
                NextState("RUN_TRAP"),
            ).Else(
                NextValue(z_sync_after_flush, 1),
                If(z_row_valid & ~z_row_mismatch_r,
                    NextState("Z_LOAD_INIT"),
                ).Else(
                    # Park the active row, then look up the new row's slot.
                    If(z_row_valid,
                        NextState("Z_PARK"),
                    ).Else(
                        NextState("Z_FETCH"),
                    ),
                ),
            ),
        )
        fsm.act("Z_PARK",
            z_park.eq(1),
            If(z_bar_mode,
                NextState("Z_BAR_SCAN"),
            ).Else(
                NextState("Z_FETCH"),
            ),
        )
        # z_tab_radr is the slot being looked up (row_y's, or z_bar_slot in
        # the barrier scan).  Z_FETCH reads the table, z_tab_q holds the entry
        # in Z_FETCH3 (decision registered), z_tab_q2 in Z_FETCH4.
        fsm.act("Z_FETCH",
            NextState("Z_FETCH2"),
        )
        fsm.act("Z_FETCH2",
            NextState("Z_FETCH3"),
        )
        fsm.act("Z_FETCH3",
            NextState("Z_FETCH4"),
        )
        # The entry is restored unconditionally: on a miss Z_LOAD_INIT/BASE
        # rewrite z_cur_y/z_row_dma and the delayed z_inv_all clears the
        # bitmaps before Z_LOAD_SCAN samples them.
        fsm.act("Z_FETCH4",
            z_take.eq(1),
            z_restore.eq(1),
            NextValue(z_slot, z_tab_radr),
            NextValue(z_cur_y, tq_y),
            NextValue(z_row_dma, tq_dma),
            If(z_bar_mode | z_evict_r,
                # Barrier write-back, or evict a dirty row before loading.
                NextState("Z_EVICT"),
            ).Elif(z_hit_r,
                # Hit: resume the parked row (span may still need loads).
                NextState("Z_SYNC_WAIT"),
            ).Else(
                z_inv_all.eq(1),
                NextState("Z_LOAD_INIT"),
            ),
        )
        # Write back the restored parked row (dirty span from z_tab_q2).
        fsm.act("Z_EVICT",
            NextValue(dma_blk, tq_dma),
            NextValue(z_blk_idx, tq_dmin),
            NextValue(z_blk_end, tq_dmax),
            NextState("Z_FLUSH_PROBE"),
        )
        # Restored metadata reaches z_span_hit_r / z_row_mismatch_r.
        fsm.act("Z_SYNC_WAIT",
            NextState("Z_SYNC_CHK"),
        )
        # Barrier write-back: every dirty parked row, then drop all slots.
        fsm.act("Z_BAR_SCAN",
            If(Array([z_slot_valid[i] for i in range(z_rows)])[z_bar_slot] & Array([z_slot_dirty[i] for i in range(z_rows)])[z_bar_slot],
                NextState("Z_FETCH"),
            ).Elif(z_bar_slot == z_rows - 1,
                z_inv_all.eq(1),
                z_inv_slots.eq(1),
                NextValue(z_bar_mode, 0),
                NextState("BARRIER_DISPATCH"),
            ).Else(
                NextValue(z_bar_slot, z_bar_slot + 1),
            ),
        )

        # --- Unified BARRIER_DRAIN ---
        fsm.act("BARRIER_PIPE",
            If(~g3d_pipe_busy_r,
                NextState("BARRIER_WB"),
            ),
        )
        fsm.act("BARRIER_WB",
            If(wb_pending_valid,
                use_wb_blk.eq(1),
                self.ui_cmd.eq(0),
                self.ui_cmd_en.eq(1),
                self.ui_wr_en.eq(1),
                If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                    wb_clear_pending.eq(1),
                ),
            ).Elif(wb_cur_valid,
                wb_promote_req.eq(1),
            ).Else(
                NextValue(z_bar_mode, 1),
                NextValue(z_bar_slot, 0),
                NextValue(z_sync_after_flush, 0),
                If(z_row_valid & z_dirty_any,
                    NextState("Z_PARK"),
                ).Else(
                    NextState("Z_BAR_SCAN"),
                ),
            ),
        )
        fsm.act("BARRIER_DISPATCH",
            Case(post_barrier, {
                0: [NextValue(active_r, 0), NextState("FINISH")],
                1: NextState("DO_SET_TARGET"),
                2: NextState("DO_CLEAR_INIT"),
                3: NextState("DO_BLIT_INIT"),
                4: NextState("DO_TMEM_INIT"),
                "default": [NextValue(active_r, 0), NextState("FINISH")],
            }),
        )

        # --- Z-Buffer Flush Dirty Blocks (8-cycle 32-bit shift per dirty block) ---
        fsm.act("Z_FLUSH_SCAN",
            If(z_cur_dirty_hit_r,
                pipe.zbuf.ext_rd_en.eq(1),
                pipe.zbuf.ext_rd_blk.eq(z_blk_idx),
                pipe.zbuf.ext_rd_sub.eq(0),
                NextValue(z_word_idx, 0),
                NextState("Z_FLUSH_PACK"),
            ).Elif(z_blk_at_end_r,
                z_inv_all.eq(1),
                If(z_sync_after_flush,
                    NextState("Z_LOAD_INIT"),
                ).Else(
                    NextState("Z_BAR_SCAN"),
                ),
            ).Else(
                NextValue(z_blk_idx, z_blk_idx + 1),
                NextState("Z_FLUSH_PROBE"),
            ),
        )
        fsm.act("Z_FLUSH_PROBE",
            NextState("Z_FLUSH_SCAN"),
        )
        fsm.act("Z_FLUSH_PACK",
            tx_sh_z_in.eq(1),
            If(z_word_idx == 7,
                tx_mask_all.eq(1),
                NextValue(ui_req_blk_r, z_flush_blk),
                NextState("Z_FLUSH_ISSUE"),
            ).Else(
                pipe.zbuf.ext_rd_en.eq(1),
                pipe.zbuf.ext_rd_blk.eq(z_blk_idx),
                pipe.zbuf.ext_rd_sub.eq((z_word_idx + 1) >> max((z_wps - 1).bit_length(), 0)),
                NextValue(z_word_idx, z_word_idx + 1),
            ),
        )
        fsm.act("Z_FLUSH_ISSUE",
            self.ui_cmd.eq(0),
            self.ui_cmd_en.eq(1),
            self.ui_wr_en.eq(1),
            If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                NextState("Z_FLUSH_NEXT"),
            ),
        )
        fsm.act("Z_FLUSH_NEXT",
            z_clr_dirty_en.eq(1),
            If(z_blk_at_end_r,
                z_inv_all.eq(1),
                If(z_sync_after_flush,
                    NextState("Z_LOAD_INIT"),
                ).Else(
                    NextState("Z_BAR_SCAN"),
                ),
            ).Else(
                NextValue(z_blk_idx, z_blk_idx + 1),
                NextState("Z_FLUSH_PROBE"),
            ),
        )

        # --- Z-Buffer Row Load (8-cycle 32-bit unpack per beat) ---
        fsm.act("Z_LOAD_INIT",
            mul_en.eq(1),
            mul_y.eq(pipe.tri.row_y),
            mul_s.eq(zbuf_stride_bytes),
            NextValue(z_cur_y, pipe.tri.row_y),
            NextValue(z_blk_idx, span_lo),
            NextValue(z_blk_end, span_hi),
            NextValue(z_span_lo_r, span_lo),
            NextState("Z_LOAD_BASE"),
        )
        fsm.act("Z_LOAD_BASE",
            NextValue(dma_blk, z_row_byte_addr[5:31]),
            NextValue(z_row_dma, z_row_byte_addr[5:31]),
            NextValue(z_next_dma, (z_next_base_q + ymul_q)[5:31]),
            NextState("Z_LOAD_SCAN"),
        )
        fsm.act("Z_LOAD_SCAN",
            If(~z_cur_loaded_hit_r,
                NextValue(ui_req_blk_r, dma_blk + z_blk_idx),
                NextState("Z_LOAD_REQ"),
            ).Elif(z_blk_at_end_r,
                z_mark_row_valid.eq(1),
                NextState("Z_LOAD_DONE"),
            ).Else(
                NextValue(z_blk_idx, z_blk_idx + 1),
                NextState("Z_LOAD_PROBE"),
            ),
        )
        fsm.act("Z_LOAD_PROBE",
            NextState("Z_LOAD_SCAN"),
        )
        fsm.act("Z_LOAD_REQ",
            self.ui_cmd.eq(1),
            self.ui_cmd_en.eq(1),
            If(self.ui_cmd_ready,
                enter_rd_wait.eq(1),
                NextState("Z_LOAD_WAIT"),
            ),
        )
        fsm.act("Z_LOAD_WAIT",
            If(self.ui_rd_valid,
                NextValue(z_word_idx, 0),
                NextState("Z_LOAD_UNPACK"),
            ),
        )
        # tx_buf captured the 256-bit beat on ui_rd_valid; store it as
        # 16*parts-bit sub-blocks.
        fsm.act("Z_LOAD_UNPACK",
            pipe.zbuf.ext_wr_en.eq(1),
            pipe.zbuf.ext_wr_blk.eq(z_blk_idx),
            pipe.zbuf.ext_wr_sub.eq(z_word_idx),
            If(z_word_idx == z_subs - 1,
                z_set_loaded_en.eq(1),
                If(z_blk_at_end_r,
                    z_mark_row_valid.eq(1),
                    NextState("Z_LOAD_DONE"),
                ).Else(
                    NextValue(z_blk_idx, z_blk_idx + 1),
                    NextState("Z_LOAD_PROBE"),
                ),
            ).Else(
                NextValue(z_word_idx, z_word_idx + 1),
            ),
        )
        fsm.act("Z_LOAD_DONE",
            pipe.tri.row_sync_ack.eq(1),
            *([self.ra_hint_b.eq(1),
               self.ra_hint_b_blk.eq(z_pf_blk),
               self.ra_hint_b_cnt.eq(z_pf_cnt)] if z_prefetch else []),
            NextState("RUN_TRAP"),
        )

        # --- CMD_SET_TARGET ---
        fsm.act("DO_SET_TARGET",
            NextValue(fb_fmt, beat0[4:6]),
            NextValue(fb_w, beat0[8:20]),
            NextValue(fb_h, beat0[20:32]),
            NextValue(fb_addr, beat0[32:64]),
            NextValue(fb_stride_bytes, beat0[64:80]),
            NextValue(zbuf_addr, beat0[96:128]),
            NextValue(zbuf_stride_bytes, beat0[128:144]),
            NextValue(z_cfg_def, beat0[160:166]),
            NextValue(trap_z_cfg, beat0[160:166]),
            NextValue(tex_cfg_def, beat0[192:217]),
            NextValue(trap_tex_cfg, beat0[192:217]),
            NextValue(bg_color, beat0[224:256]),
            NextState("FETCH_CHK"),
        )

        # --- CMD_CLEAR (Masked 256-bit Color + Z DMA Clear) ---
        fsm.act("DO_CLEAR_INIT",
            If(clr_empty_r,
                NextState("FETCH_CHK"),
            ).Elif(clr_color_en,
                NextValue(clr_phase_z, 0),
                NextState("CLR_SETUP_PASS"),
            ).Else(
                NextValue(clr_phase_z, 1),
                NextState("CLR_SETUP_PASS"),
            ),
        )
        fsm.act("CLR_SETUP_PASS",
            If(clr_phase_z,
                If(zbuf_zero_r,
                    NextState("FETCH_CHK"),
                ).Else(
                    mul_en.eq(1),
                    mul_y.eq(clr_y),
                    mul_s.eq(zbuf_stride_bytes),
                    NextValue(clr_stride_cur, zbuf_stride_bytes),
                    NextValue(clr_row_bytes_total, Cat(Constant(0, 1), clr_w)),
                    NextValue(clr_pat32, Cat(clr_z_val, clr_z_val)),
                    NextValue(clr_rows_left, clr_h),
                    NextState("CLR_MUL_WAIT"),
                ),
            ).Else(
                mul_en.eq(1),
                mul_y.eq(clr_y),
                mul_s.eq(fb_stride_bytes),
                NextValue(clr_stride_cur, fb_stride_bytes),
                NextValue(clr_row_bytes_total, Mux(fb_fmt == FMT_XRGB8888, clr_w << 2, clr_w << 1)),
                NextValue(clr_pat32, Mux(fb_fmt == FMT_XRGB8888, clr_col_val, Cat(clr_col_val[0:16], clr_col_val[0:16]))),
                NextValue(clr_rows_left, clr_h),
                NextState("CLR_MUL_WAIT"),
            ),
        )
        fsm.act("CLR_MUL_WAIT",
            tx_load_clr.eq(1),
            NextState("CLR_PASS_BASE"),
        )
        # Pass base without the row term, registered every cycle: its inputs
        # are stable from CLR_SETUP_PASS on, so CLR_PASS_BASE adds only the
        # DSP product.
        clr_base_q = Signal(32, reset_less=True)
        self.sync += clr_base_q.eq(Mux(clr_phase_z,
            zbuf_addr + Cat(Constant(0, 1), clr_x),
            fb_addr + Mux(fb_fmt == FMT_XRGB8888, clr_x << 2, clr_x << 1)))
        fsm.act("CLR_PASS_BASE",
            NextValue(clr_row_addr, clr_base_q + ymul_q),
            NextState("CLR_ROW_START"),
        )
        fsm.act("CLR_ROW_START",
            NextValue(dma_blk, clr_row_addr[5:31]),
            NextValue(clr_beat_off, clr_row_addr[0:5]),
            NextValue(clr_row_rem, clr_row_bytes_total),
            NextState("CLR_BEAT_PREP"),
        )
        fsm.act("CLR_BEAT_PREP",
            NextValue(ui_req_blk_r, dma_blk),
            tx_load_clrmask.eq(1),
            NextValue(clr_last_beat_r, (~clr_hi_nz) & (clr_sum7 <= 32)),
            NextValue(clr_last_row_r, clr_rows_left == 1),
            NextValue(clr_rem_next_r, clr_row_rem - (32 - clr_beat_off)),
            NextState("CLR_BEAT_ISSUE"),
        )
        fsm.act("CLR_BEAT_ISSUE",
            self.ui_cmd.eq(0),
            self.ui_cmd_en.eq(1),
            self.ui_wr_en.eq(1),
            If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                NextState("CLR_BEAT_NEXT"),
            ),
        )
        fsm.act("CLR_BEAT_NEXT",
            If(clr_last_beat_r,
                If(clr_last_row_r,
                    If(~clr_phase_z & clr_z_en,
                        NextValue(clr_phase_z, 1),
                        NextState("CLR_SETUP_PASS"),
                    ).Else(
                        NextState("FETCH_CHK"),
                    ),
                ).Else(
                    NextValue(clr_rows_left, clr_rows_left - 1),
                    NextValue(clr_row_addr, clr_row_addr + clr_stride_cur),
                    NextState("CLR_ROW_START"),
                ),
            ).Else(
                NextValue(clr_row_rem, clr_rem_next_r),
                NextValue(clr_beat_off, 0),
                NextValue(dma_blk, dma_blk + 1),
                NextState("CLR_BEAT_PREP"),
            ),
        )

        # --- CMD_BLIT_RGB565 (1-pixel/cycle via wb_cur, arbitrary 2B alignment, zero src over-read) ---
        fsm.act("DO_BLIT_INIT",
            If(bl_empty_r,
                NextState("FETCH_CHK"),
            ).Else(
                mul_en.eq(1),
                mul_y.eq(bl_src_y),
                mul_s.eq(bl_src_stride),
                NextValue(bl_rows_left, bl_h),
                NextState("BLIT_MUL_DST"),
            ),
        )
        fsm.act("BLIT_MUL_DST",
            mul_en.eq(1),
            mul_y.eq(bl_dst_y),
            mul_s.eq(bl_dst_stride),
            NextState("BLIT_BASE"),
        )
        fsm.act("BLIT_BASE",
            NextValue(bl_src_row_byte, bl_src_addr + ymul_q + Cat(Constant(0, 1), bl_src_x)),
            NextState("BLIT_BASE2"),
        )
        fsm.act("BLIT_BASE2",
            NextValue(bl_dst_row_byte, bl_dst_addr + ymul_q + Cat(Constant(0, 1), bl_dst_x)),
            NextState("BLIT_ROW_START"),
        )
        fsm.act("BLIT_ROW_START",
            # The row's source blocks: bytes [row_byte, row_byte + 2*w).
            self.ra_hint_b.eq(1),
            self.ra_hint_b_blk.eq(bl_src_row_byte[5:31]),
            self.ra_hint_b_cnt.eq((bl_src_row_byte[0:5] + Cat(Constant(0, 1), bl_w) + 31) >> 5),
            NextValue(dma_blk, bl_src_row_byte[5:31]),
            NextValue(bl_d_blk, bl_dst_row_byte[5:31]),
            NextValue(bl_s_idx, bl_src_row_byte[1:5]),
            NextValue(bl_align_rem, bl_src_row_byte[1:5]),
            NextValue(bl_d_px, bl_dst_row_byte[1:5]),
            NextValue(bl_px_rem, bl_w),
            NextValue(bl_s_cur_valid, 0),
            NextState("BLIT_STEP"),
        )
        fsm.act("BLIT_STEP",
            sh_b1_16.eq(1),
            If(~bl_s_cur_valid,
                NextValue(ui_req_blk_r, dma_blk),
                NextState("BLIT_RD_REQ"),
            ).Else(
                bl_emit_px.eq(1),
                NextValue(bl_px_rem, bl_px_rem - 1),
                NextValue(bl_s_idx, bl_s_idx + 1),
                If((bl_s_idx == 15) & (bl_px_rem != 1),
                    NextValue(bl_s_cur_valid, 0),
                ),
                If((bl_px_rem == 1) | (bl_d_px == 15),
                    NextValue(bl_row_done, bl_px_rem == 1),
                    NextState("BLIT_FLUSH_WB"),
                ).Else(
                    NextValue(bl_d_px, bl_d_px + 1),
                ),
            ),
        )
        fsm.act("BLIT_RD_REQ",
            self.ui_cmd.eq(1),
            self.ui_cmd_en.eq(1),
            If(self.ui_cmd_ready,
                enter_rd_wait.eq(1),
                NextValue(dma_blk, dma_blk + 1),
                NextState("BLIT_RD_WAIT"),
            ),
        )
        fsm.act("BLIT_RD_WAIT",
            If(self.ui_rd_valid,
                NextValue(z_word_idx, 0),
                NextState("BLIT_RD_CAP"),
            ),
        )
        next_sh_z_out = (
            (fsm.ongoing("FETCH_B0_WAIT") & self.ui_rd_valid)
            | (fsm.ongoing("FETCH_BN_WAIT") & self.ui_rd_valid & (fetch_beat_idx != 3))
            | (fsm.ongoing("TMEM_RD_WAIT") & self.ui_rd_valid)
            | (tx_sh_z_out_q & (z_word_idx != 7))
        )
        next_sh_z_in = (
            (fsm.ongoing("Z_FLUSH_SCAN") & z_cur_dirty_hit_r)
            | (tx_sh_z_in_q & (z_word_idx != 7))
        )
        next_load_clr = fsm.ongoing("CLR_SETUP_PASS") & (~clr_phase_z | ~zbuf_zero_r)
        next_bl_rd_cap = (
            (fsm.ongoing("BLIT_RD_WAIT") & self.ui_rd_valid)
            | (bl_rd_cap_sh & (z_word_idx != 7))
        )
        next_sh_clr = next_sh_z_out | next_sh_z_in | next_load_clr | next_bl_rd_cap
        self.sync += If(init_clear,
            bl_rd_cap_sh.eq(0),
            tx_sh_z_out_q.eq(0),
            tx_sh_z_in_q.eq(0),
            tx_load_clr_q.eq(0),
            *[s.eq(0) for s in tx_sh_z_in_h],
            *[s.eq(0) for s in tx_load_clr_h],
            *[s.eq(0) for s in tx_sh_clr_q],
        ).Else(
            bl_rd_cap_sh.eq(next_bl_rd_cap),
            tx_sh_z_out_q.eq(next_sh_z_out),
            tx_sh_z_in_q.eq(next_sh_z_in),
            tx_load_clr_q.eq(next_load_clr),
            *[s.eq(next_sh_z_in) for s in tx_sh_z_in_h],
            *[s.eq(next_load_clr) for s in tx_load_clr_h],
            *[s.eq(next_sh_clr) for s in tx_sh_clr_q],
        )
        fsm.act("BLIT_RD_CAP",
            ld_beat1_sh32.eq(1),
            If(z_word_idx == 7,
                NextValue(bl_s_cur_valid, 1),
                If(bl_align_rem != 0,
                    NextState("BLIT_ALIGN"),
                ).Else(
                    NextState("BLIT_STEP"),
                ),
            ).Else(
                NextValue(z_word_idx, z_word_idx + 1),
            ),
        )
        fsm.act("BLIT_ALIGN",
            sh_b1_16.eq(1),
            NextValue(bl_align_rem, bl_align_rem - 1),
            If(bl_align_rem == 1,
                NextState("BLIT_STEP"),
            ),
        )
        fsm.act("BLIT_FLUSH_WB",
            If(wb_promote_cur,
                NextState("BLIT_WR_ISSUE"),
            ).Elif(~wbs_valid,
                wb_promote_req.eq(1),
            ),
        )
        fsm.act("BLIT_WR_ISSUE",
            use_wb_blk.eq(1),
            self.ui_cmd.eq(0),
            self.ui_cmd_en.eq(1),
            self.ui_wr_en.eq(1),
            If(self.ui_cmd_ready & self.ui_wr_data_rdy,
                wb_clear_pending.eq(1),
                NextState("BLIT_WR_NEXT"),
            ),
        )
        fsm.act("BLIT_WR_NEXT",
            If(bl_row_done,
                If(bl_rows_left == 1,
                    NextState("FETCH_CHK"),
                ).Else(
                    NextValue(bl_rows_left, bl_rows_left - 1),
                    NextValue(bl_src_row_byte, bl_src_row_byte + bl_src_stride),
                    NextValue(bl_dst_row_byte, bl_dst_row_byte + bl_dst_stride),
                    NextState("BLIT_ROW_START"),
                ),
            ).Else(
                NextValue(bl_d_blk, bl_d_blk_inc),
                NextValue(bl_d_px, 0),
                NextState("BLIT_STEP"),
            ),
        )

        # --- CMD_LOAD_TMEM ---
        fsm.act("DO_TMEM_INIT",
            NextValue(tex_cfg_def, tmem_dma_cfg_new),
            NextValue(trap_tex_cfg, tmem_dma_cfg_new),
            NextValue(dma_blk, beat0[37:63]),
            NextValue(tmem_dma_rem, beat0[64:80]),
            NextValue(tmem_rem_is1_r, beat0[64:80] == 1),
            NextValue(tmem_dma_idx, 0),
            If(tmem_empty_r,
                NextState("FETCH_CHK"),
            ).Else(
                self.ra_hint_b.eq(1),
                self.ra_hint_b_blk.eq(beat0[37:63]),
                self.ra_hint_b_cnt.eq(beat0[64:80]),
                NextValue(ui_req_blk_r, beat0[37:63]),
                NextState("TMEM_RD_REQ"),
            ),
        )
        fsm.act("TMEM_RD_REQ",
            self.ui_cmd.eq(1),
            self.ui_cmd_en.eq(1),
            If(self.ui_cmd_ready,
                enter_rd_wait.eq(1),
                NextValue(dma_blk, dma_blk + 1),
                NextState("TMEM_RD_WAIT"),
            ),
        )
        fsm.act("TMEM_RD_WAIT",
            If(self.ui_rd_valid,
                NextValue(z_word_idx, 0),
                NextState("TMEM_RD_CAP"),
            ),
        )
        fsm.act("TMEM_RD_CAP",
            ld_beat1_sh32.eq(1),
            tx_sh_z_out.eq(1),
            If(z_word_idx == 7,
                NextValue(tmem_dma_lane, 0),
                NextState("TMEM_UNPACK"),
            ).Else(
                NextValue(z_word_idx, z_word_idx + 1),
            ),
        )
        self.comb += b1_h16.eq(beat1[0:16])
        tmem_p32 = beat1[0:32]
        r5 = b1_h16[11:16]
        g6 = b1_h16[5:11]
        b5 = b1_h16[0:5]
        r8 = Cat(r5[2:5], r5)
        g8 = Cat(g6[4:6], g6)
        b8 = Cat(b5[2:5], b5)
        self.comb += [
            tmem_dma_en.eq(fsm.ongoing("TMEM_UNPACK")),
            tmem_dma_dat.eq(Mux(tmem_dma_rgb565, Cat(b8, g8, r8, Constant(0xFF, 8)), tmem_p32)),
        ]
        fsm.act("TMEM_UNPACK",
            sh_b1_16.eq(1),
            NextValue(tmem_dma_idx, tmem_dma_idx + 1),
            If(tmem_rem_is1_r,
                NextState("FETCH_CHK"),
            ).Elif((tmem_dma_rgb565 & (tmem_dma_lane == 15)) | (~tmem_dma_rgb565 & (tmem_dma_lane == 7)),
                NextValue(tmem_dma_rem, tmem_dma_rem - 1),
                NextValue(tmem_rem_is1_r, tmem_dma_rem == 2),
                NextValue(ui_req_blk_r, dma_blk),
                NextState("TMEM_RD_REQ"),
            ).Elif(tmem_dma_rgb565,
                NextValue(tmem_dma_rem, tmem_dma_rem - 1),
                NextValue(tmem_rem_is1_r, tmem_dma_rem == 2),
                NextValue(tmem_dma_lane, tmem_dma_lane + 1),
            ).Else(
                NextValue(tmem_dma_rem, tmem_dma_rem - 1),
                NextValue(tmem_rem_is1_r, tmem_dma_rem == 2),
                NextValue(tmem_dma_lane, tmem_dma_lane + 1),
                NextState("TMEM_SKIP16"),
            ),
        )
        fsm.act("TMEM_SKIP16",
            sh_b1_16.eq(1),
            NextState("TMEM_UNPACK"),
        )

        fsm.act("FINISH",
            self.done.eq(1),
            NextValue(busy_r, 0),
            NextValue(active_r, 0),
            NextState("IDLE"),
        )

        # Debug performance counters (accumulate across submissions until
        # perf_clear).  Each counts a registered state-group flag, so they
        # add no logic to the FSM cones.  Order matches PERF_COUNTERS.
        self.perf_clear = Signal()
        states = list(fsm.actions.keys())

        def _in(*names, prefix=None):
            sel = [n for n in states if n in names or (prefix and any(n.startswith(p) for p in prefix))]
            assert sel, (names, prefix)
            return reduce(or_, [fsm.ongoing(n) for n in sel])
        run_trap = fsm.ongoing("RUN_TRAP")
        z_fetch4 = fsm.ongoing("Z_FETCH4")
        perf_flags = [
            ~fsm.ongoing("IDLE"),                                           # busy
            run_trap,                                                       # run_trap
            we_col,                                                         # pixels
            _in("FETCH_B0_WAIT", "FETCH_BN_WAIT"),                          # fetch_wait
            _in("FETCH_CHK", "FETCH_B0_REQ", "FETCH_B0_CAP", "DECODE_B0",
                "FETCH_BN_REQ", "FETCH_BN_CAP", "TRAP_WAIT_PIPE", "TRAP_START"),  # fetch_other
            _in(prefix=("Z_",)),                                            # z_all
            fsm.ongoing("Z_LOAD_WAIT"),                                     # z_load_wait
            fsm.ongoing("Z_LOAD_REQ") & self.ui_cmd_ready,                  # z_reads
            fsm.ongoing("Z_FLUSH_ISSUE") & self.ui_cmd_ready & self.ui_wr_data_rdy,  # z_writes
            fsm.ongoing("Z_SYNC_CHK"),                                      # z_sync_chk
            z_fetch4 & ~z_bar_mode & z_hit_r,                               # z_hits
            z_fetch4 & ~z_bar_mode,                                         # z_lookups
            _in("DO_CLEAR_INIT", prefix=("CLR_",)),                         # clear
            _in("DO_TMEM_INIT", "DO_BLIT_INIT", prefix=("TMEM_", "BLIT_")), # tmem_blit
            _in("INIT", "FINISH", "DO_SET_TARGET", prefix=("BARRIER_",)),  # barrier (Z_BAR_SCAN is in z_all)
            run_trap & wb_pending_valid & ~(self.ui_cmd_ready & self.ui_wr_data_rdy),  # wb_stall
            run_trap & pipe.tri.valid_out & ~pipe.tri.ready,                # raster_stall
            run_trap & ~pipe.tri.valid_out,                                 # raster_idle
        ]
        rd_inflight = Signal(reset=0)
        self.sync += If(init_clear | self.ui_rd_valid,
            rd_inflight.eq(0),
        ).Elif(enter_rd_wait,
            rd_inflight.eq(1),
        )
        perf_flags += [
            enter_rd_wait,                                                  # rd_reads
            self.ui_cmd_en & self.ui_cmd & ~self.ui_cmd_ready,              # rd_req_wait
            rd_inflight,                                                    # rd_inflight
            self.ui_cmd_en & ~self.ui_cmd & ~(self.ui_cmd_ready & self.ui_wr_data_rdy),  # wr_req_wait
        ]
        assert len(perf_flags) == N_ENGINE_PERF
        from gateware.machines.mega138k_ae350.video_memory import perf_counters
        self.perf = perf_counters(self, perf_flags, self.perf_clear, "g3d_perf", perf)
