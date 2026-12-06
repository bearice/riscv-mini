"""GFX3D v2 Fixed-Point Trapezoid Rasterizer (CPU pre-setup + zero-multiply span stepper).

Replaces hardware triangle setup/CLZ/division/82b MAC with:
- Pre-computed horizontal visible intersection [vis_x0, vis_x1] = [xL, xR] & [0, fb_w-1]
  before asserting Z-buffer row_sync_req (skips empty/off-screen scanlines cleanly).
- Non-clamping geometric edge recurrence in ROW_STEP using step0 + carry_L * dA_dx.
- II=1 pixel streamer feeding PerspRecipUnit -> TmemSampler -> ZBufferUnit -> Frag3DPort.
"""
from migen import *
from gateware.machines.mega138k_ae350.onehot_fsm import ExplicitOneHotFSM


def _round_clamp_u8_q10_11(sig_s21):
    """Round and clamp signed 21-bit Q10.11 value to unsigned [0, 255]."""
    ext = Signal((22, True))
    shifted = Signal((11, True))
    out = Signal(8)
    comb = [
        ext.eq(sig_s21 + 1024),
        shifted.eq(ext[11:22]),
        out.eq(Mux(shifted < 0, 0, Mux(shifted > 255, 255, shifted[0:8]))),
    ]
    return out, comb


def unpack_rgb_q10_11_signals(lo, hi):
    """Unpack 3x21-bit signed Q10.11 {R, G, B} from (lo, hi) 32-bit words."""
    r = Signal((21, True))
    g = Signal((21, True))
    b = Signal((21, True))
    stmts = [
        b.eq(lo[0:21]),
        g.eq(Cat(lo[21:32], hi[0:10])),
        r.eq(hi[10:31]),
    ]
    return r, g, b, stmts


class TrapRasterizer(Module):
    """Zero-multiply fixed-point trapezoid walker (II=1)."""

    def __init__(self):
        # Control & status
        self.start = Signal()
        self.busy = Signal()
        self.done = Signal()

        # Target frame bounds
        self.fb_w = Signal(12)
        self.fb_h = Signal(12)

        # Latched per-trapezoid command fields
        self.is_tex = Signal()
        self.gouraud_en = Signal()
        self.persp_en = Signal()
        self.y_start = Signal(12)
        self.y_count = Signal(12)
        self.alpha_const = Signal(8)

        # Signed Q16.16 edge & depth parameters
        self.xL_init = Signal((32, True))
        self.dxL_dy = Signal((32, True))
        self.xR_init = Signal((32, True))
        self.dxR_dy = Signal((32, True))
        self.z_init = Signal(32)
        self.dz_dx = Signal((32, True))
        self.dz_step0 = Signal((32, True))

        # Signed 21-bit Q10.11 color parameters
        self.r_init = Signal((21, True))
        self.dr_dx = Signal((21, True))
        self.dr_step0 = Signal((21, True))
        self.g_init = Signal((21, True))
        self.dg_dx = Signal((21, True))
        self.dg_step0 = Signal((21, True))
        self.b_init = Signal((21, True))
        self.db_dx = Signal((21, True))
        self.db_step0 = Signal((21, True))

        # Signed 32-bit Q12.20 (S, T) and Q2.30 (Q) texture parameters
        self.s_init = Signal((32, True))
        self.ds_dx = Signal((32, True))
        self.ds_step0 = Signal((32, True))
        self.t_init = Signal((32, True))
        self.dt_dx = Signal((32, True))
        self.dt_step0 = Signal((32, True))
        self.q_init = Signal((32, True))
        self.dq_dx = Signal((32, True))
        self.dq_step0 = Signal((32, True))

        # Pixel output stream
        self.ready = Signal(reset=1)
        self.valid_out = Signal()
        self.x_out = Signal(12)
        self.y_out = Signal(12)
        self.z_out = Signal(32)
        self.rgba_out = Signal(32)
        self.s_q12_20 = Signal((32, True))
        self.t_q12_20 = Signal((32, True))
        self.q_clamped = Signal(32)
        self.persp_en_out = Signal()

        # Per-scanline Z-buffer row-sync handshake
        self.row_sync_req = Signal()
        self.row_sync_ack = Signal()
        self.row_y = Signal(12)
        self.row_x0 = Signal(12)
        self.row_x1 = Signal(12)

        # Row-start geometric edges and accumulators (NEVER clamped by vis_x0/vis_x1).
        # Static trapezoid/frame inputs remain held on ports while busy, avoiding 21 redundant FFs.
        y_cur = Signal(12, reset_less=True)
        y_rem = Signal(12, reset_less=True)
        xL = Signal((32, True), reset_less=True)
        xR = Signal((32, True), reset_less=True)
        row_z = Signal(32, reset_less=True)
        row_r = Signal((21, True), reset_less=True)
        row_g = Signal((21, True), reset_less=True)
        row_b = Signal((21, True), reset_less=True)
        row_s = Signal((32, True), reset_less=True)
        row_t = Signal((32, True), reset_less=True)
        row_q = Signal((32, True), reset_less=True)
        carry_L = Signal(reset_less=True)

        # Active scanline visible span & pixel accumulators
        vis_x0_r = Signal(12, reset_less=True)
        vis_x1_r = Signal(12, reset_less=True)
        x_cur = Signal(12, reset_less=True)
        cur_z = Signal(32, reset_less=True)
        cur_r = Signal((21, True), reset_less=True)
        cur_g = Signal((21, True), reset_less=True)
        cur_b = Signal((21, True), reset_less=True)
        cur_s = Signal((32, True), reset_less=True)
        cur_t = Signal((32, True), reset_less=True)
        cur_q = Signal((32, True), reset_less=True)

        dr_dx_e = Signal((21, True))
        dg_dx_e = Signal((21, True))
        db_dx_e = Signal((21, True))
        dr_s0_e = Signal((21, True))
        dg_s0_e = Signal((21, True))
        db_s0_e = Signal((21, True))

        # Local registered framebuffer bounds (isolates external fb_w/fb_h from span walk/check)
        fb_w_r = Signal(12, reset=640)
        fb_h_r = Signal(12, reset=480)
        fb_w_m1_r = Signal(12, reset=639)
        fb_empty_r = Signal(reset=0)
        row_empty_r = Signal(reset_less=True)
        row_empty_r.attr.add(("syn_maxfan", 16))
        vis_x1_m1_r = Signal(12, reset_less=True)
        x_at_end_r = Signal(reset_less=True)
        x_at_end_r.attr.add(("syn_maxfan", 32))
        y_last_r = Signal(reset_less=True)
        self.sync += [
            fb_w_r.eq(self.fb_w),
            fb_h_r.eq(self.fb_h),
            fb_w_m1_r.eq(self.fb_w - 1),
            fb_empty_r.eq((self.fb_w == 0) | (self.fb_h == 0)),
        ]

        # Signed horizontal bounds intersection [vis_x0, vis_x1] = [xL, xR] & [0, fb_w-1]
        x_first_s = Signal((16, True))
        x_last_s = Signal((16, True))
        fb_w_s = Signal((16, True))
        vis_x0_c = Signal(12)
        vis_x1_c = Signal(12)
        row_empty_c = Signal()
        self.comb += [
            dr_dx_e.eq(Mux(self.gouraud_en, self.dr_dx, 0)),
            dg_dx_e.eq(Mux(self.gouraud_en, self.dg_dx, 0)),
            db_dx_e.eq(Mux(self.gouraud_en, self.db_dx, 0)),
            dr_s0_e.eq(Mux(self.gouraud_en, self.dr_step0, 0)),
            dg_s0_e.eq(Mux(self.gouraud_en, self.dg_step0, 0)),
            db_s0_e.eq(Mux(self.gouraud_en, self.db_step0, 0)),
            x_first_s.eq(xL[16:32]),
            x_last_s.eq(xR[16:32]),
            fb_w_s.eq(Cat(fb_w_r, Constant(0, 4))),
            vis_x0_c.eq(Mux(x_first_s < 0, 0, x_first_s[0:12])),
            vis_x1_c.eq(Mux(x_last_s >= fb_w_s, fb_w_m1_r, x_last_s[0:12])),
            row_empty_c.eq(
                (y_cur >= fb_h_r)
                | (x_first_s > x_last_s)
                | (x_last_s < 0)
                | (x_first_s >= fb_w_s)
            ),
        ]

        # xL/xR/y_cur only change in the start cycle and ROW_STEP1, and
        # ROW_CHK_PREP always follows a quiet cycle (ROW_PRE / ROW_STEP2), so
        # the intersection can be registered free-running.
        vis_x0_q = Signal(12, reset_less=True)
        vis_x1_q = Signal(12, reset_less=True)
        row_empty_q = Signal(reset_less=True)
        self.sync += [
            vis_x0_q.eq(vis_x0_c),
            vis_x1_q.eq(vis_x1_c),
            row_empty_q.eq(row_empty_c),
        ]

        # Output conversions
        r_u8, r_comb = _round_clamp_u8_q10_11(cur_r)
        g_u8, g_comb = _round_clamp_u8_q10_11(cur_g)
        b_u8, b_comb = _round_clamp_u8_q10_11(cur_b)
        self.comb += r_comb + g_comb + b_comb

        q_min = Constant(0x00400000, 32)
        q_max = Constant(0x40000000, 32)
        eff_persp = Signal()
        self.comb += [
            eff_persp.eq(self.is_tex & self.persp_en),
            self.x_out.eq(x_cur),
            self.y_out.eq(y_cur),
            self.z_out.eq(cur_z),
            self.rgba_out.eq(Cat(b_u8, g_u8, r_u8, self.alpha_const)),
            self.s_q12_20.eq(Mux(self.is_tex, cur_s, 0)),
            self.t_q12_20.eq(Mux(self.is_tex, cur_t, 0)),
            self.persp_en_out.eq(eff_persp),
            self.q_clamped.eq(
                Mux(
                    eff_persp == 0,
                    q_max,
                    Mux(cur_q < 0x00400000, q_min, Mux(cur_q > 0x40000000, q_max, cur_q[0:32])),
                )
            ),
            self.row_y.eq(y_cur),
            self.row_x0.eq(vis_x0_r),
            self.row_x1.eq(vis_x1_r),
        ]

        # Registered row-step enables & per-channel attribute CEs isolate FSM decode from datapath fanout.
        row_load_init = Signal()
        row_step1_en = Signal()
        row_step2_en = Signal()
        row_ce_comb = Signal()
        row_ce_z_q = Signal(reset=0, name="g3d_row_ce_z_q")
        row_ce_r_q = Signal(reset=0, name="g3d_row_ce_r_q")
        row_ce_g_q = Signal(reset=0, name="g3d_row_ce_g_q")
        row_ce_b_q = Signal(reset=0, name="g3d_row_ce_b_q")
        row_ce_s_q = Signal(reset=0, name="g3d_row_ce_s_q")
        row_ce_t_q = Signal(reset=0, name="g3d_row_ce_t_q")
        row_ce_q_q = Signal(reset=0, name="g3d_row_ce_q_q")
        row_load_z_q = Signal(reset_less=True, name="g3d_row_ld_z_q")
        row_load_col_q = Signal(reset_less=True, name="g3d_row_ld_col_q")
        row_load_stq_q = Signal(reset_less=True, name="g3d_row_ld_stq_q")
        row_s1_z_q = Signal(reset_less=True, name="g3d_row_s1_z_q")
        row_s1_col_q = Signal(reset_less=True, name="g3d_row_s1_col_q")
        row_s1_stq_q = Signal(reset_less=True, name="g3d_row_s1_stq_q")
        for _rsig in (
            row_ce_z_q, row_ce_r_q, row_ce_g_q, row_ce_b_q,
            row_ce_s_q, row_ce_t_q, row_ce_q_q,
            row_load_z_q, row_load_col_q, row_load_stq_q,
            row_s1_z_q, row_s1_col_q, row_s1_stq_q,
        ):
            _rsig.attr.add(("syn_preserve", 1))

        # step_ok[ch] == WALK & ~x_at_end_r, registered per attribute channel
        # so the walk step CE is a local ``ready & step_ok`` (see WALK).
        step_ok = {ch: Signal(reset=0, name=f"g3d_step_ok_{ch}") for ch in "zrgbstq"}
        for _s in step_ok.values():
            _s.attr.add(("syn_preserve", 1))
            _s.attr.add(("syn_maxfan", 24))
        step_ok_set = Signal()      # ROW_SYNC -> WALK
        step_ok_set_v = Signal()
        step_ok_upd = Signal()      # WALK step accepted
        step_ok_upd_v = Signal()
        step_ok_hold = Signal()     # WALK stalled
        cur_load_en = Signal()
        cur_load_en.attr.add(("syn_maxfan", 16))
        cur_step_en = Signal()
        cur_load_z = Signal(name="g3d_cur_ld_z")
        cur_load_r = Signal(name="g3d_cur_ld_r")
        cur_load_g = Signal(name="g3d_cur_ld_g")
        cur_load_b = Signal(name="g3d_cur_ld_b")
        cur_load_s = Signal(name="g3d_cur_ld_s")
        cur_load_t = Signal(name="g3d_cur_ld_t")
        cur_load_q = Signal(name="g3d_cur_ld_q")
        cur_ce_z = Signal(name="g3d_cur_ce_z")
        cur_ce_r = Signal(name="g3d_cur_ce_r")
        cur_ce_g = Signal(name="g3d_cur_ce_g")
        cur_ce_b = Signal(name="g3d_cur_ce_b")
        cur_ce_s = Signal(name="g3d_cur_ce_s")
        cur_ce_t = Signal(name="g3d_cur_ce_t")
        cur_ce_q = Signal(name="g3d_cur_ce_q")
        for _ce_sig in (
            cur_load_z, cur_load_r, cur_load_g, cur_load_b,
            cur_load_s, cur_load_t, cur_load_q,
            cur_ce_z, cur_ce_r, cur_ce_g, cur_ce_b,
            cur_ce_s, cur_ce_t, cur_ce_q,
        ):
            _ce_sig.attr.add(("syn_keep", 1))
            _ce_sig.attr.add(("syn_maxfan", 16))
        self.comb += [
            row_ce_comb.eq(row_load_init | row_step1_en | row_step2_en),
            cur_load_z.eq(cur_load_en),
            cur_load_r.eq(cur_load_en),
            cur_load_g.eq(cur_load_en),
            cur_load_b.eq(cur_load_en),
            cur_load_s.eq(cur_load_en),
            cur_load_t.eq(cur_load_en),
            cur_load_q.eq(cur_load_en),
            cur_ce_z.eq(cur_load_en | (self.ready & step_ok["z"])),
            cur_ce_r.eq(cur_load_en | (self.ready & step_ok["r"])),
            cur_ce_g.eq(cur_load_en | (self.ready & step_ok["g"])),
            cur_ce_b.eq(cur_load_en | (self.ready & step_ok["b"])),
            cur_ce_s.eq((cur_load_en | (self.ready & step_ok["s"])) & self.is_tex),
            cur_ce_t.eq((cur_load_en | (self.ready & step_ok["t"])) & self.is_tex),
            cur_ce_q.eq((cur_load_en | (self.ready & step_ok["q"])) & self.is_tex),
        ]
        self.sync += [
            row_ce_z_q.eq(row_ce_comb),
            row_ce_r_q.eq(row_ce_comb),
            row_ce_g_q.eq(row_ce_comb),
            row_ce_b_q.eq(row_ce_comb),
            row_ce_s_q.eq(row_ce_comb),
            row_ce_t_q.eq(row_ce_comb),
            row_ce_q_q.eq(row_ce_comb),
            row_load_z_q.eq(row_load_init),
            row_load_col_q.eq(row_load_init),
            row_load_stq_q.eq(row_load_init),
            row_s1_z_q.eq(row_step1_en),
            row_s1_col_q.eq(row_step1_en),
            row_s1_stq_q.eq(row_step1_en),
            If(row_ce_z_q,
                row_z.eq(Mux(row_load_z_q, self.z_init,
                    (row_z + Mux(row_s1_z_q, self.dz_step0, self.dz_dx))[0:32])),
            ),
            If(row_ce_r_q,
                row_r.eq(Mux(row_load_col_q, self.r_init[0:21],
                    (row_r + Mux(row_s1_col_q, dr_s0_e, dr_dx_e))[0:21])),
            ),
            If(row_ce_g_q,
                row_g.eq(Mux(row_load_col_q, self.g_init[0:21],
                    (row_g + Mux(row_s1_col_q, dg_s0_e, dg_dx_e))[0:21])),
            ),
            If(row_ce_b_q,
                row_b.eq(Mux(row_load_col_q, self.b_init[0:21],
                    (row_b + Mux(row_s1_col_q, db_s0_e, db_dx_e))[0:21])),
            ),
            If(row_ce_s_q,
                row_s.eq(Mux(row_load_stq_q, self.s_init[0:32],
                    (row_s + Mux(row_s1_stq_q, self.ds_step0, self.ds_dx))[0:32])),
            ),
            If(row_ce_t_q,
                row_t.eq(Mux(row_load_stq_q, self.t_init[0:32],
                    (row_t + Mux(row_s1_stq_q, self.dt_step0, self.dt_dx))[0:32])),
            ),
            If(row_ce_q_q,
                row_q.eq(Mux(row_load_stq_q, self.q_init[0:32],
                    (row_q + Mux(row_s1_stq_q, self.dq_step0, self.dq_dx))[0:32])),
            ),
            If(cur_ce_z,
                cur_z.eq(Mux(cur_load_z, row_z, (cur_z + self.dz_dx)[0:32])),
            ),
            If(cur_ce_r,
                cur_r.eq(Mux(cur_load_r, row_r[0:21], (cur_r + dr_dx_e)[0:21])),
            ),
            If(cur_ce_g,
                cur_g.eq(Mux(cur_load_g, row_g[0:21], (cur_g + dg_dx_e)[0:21])),
            ),
            If(cur_ce_b,
                cur_b.eq(Mux(cur_load_b, row_b[0:21], (cur_b + db_dx_e)[0:21])),
            ),
            If(cur_ce_s,
                cur_s.eq(Mux(cur_load_s, row_s[0:32], (cur_s + self.ds_dx)[0:32])),
            ),
            If(cur_ce_t,
                cur_t.eq(Mux(cur_load_t, row_t[0:32], (cur_t + self.dt_dx)[0:32])),
            ),
            If(cur_ce_q,
                cur_q.eq(Mux(cur_load_q, row_q[0:32], (cur_q + self.dq_dx)[0:32])),
            ),
        ]

        self.sync += [
            If(step_ok_set,
                *[s.eq(step_ok_set_v) for s in step_ok.values()],
            ).Elif(step_ok_upd,
                *[s.eq(step_ok_upd_v) for s in step_ok.values()],
            ).Elif(~step_ok_hold,
                *[s.eq(0) for s in step_ok.values()],
            )
        ]

        carry_sum = Signal(17)
        self.comb += carry_sum.eq(
            Cat(xL[0:16], Constant(0, 1)) + Cat(self.dxL_dy[0:16], Constant(0, 1))
        )

        self.submodules.fsm = fsm = ExplicitOneHotFSM(reset_state="IDLE")
        self.comb += self.busy.eq(~fsm.ongoing("IDLE"))

        fsm.act("IDLE",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            If(self.start,
                If(self.y_count == 0,
                    NextState("DONE"),
                ).Else(
                    NextValue(y_cur, self.y_start),
                    NextValue(y_rem, self.y_count),
                    NextValue(y_last_r, self.y_count == 1),
                    NextValue(xL, self.xL_init),
                    NextValue(xR, self.xR_init),
                    row_load_init.eq(1),
                    NextState("ROW_PRE"),
                ),
            ),
        )

        fsm.act("ROW_PRE",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            NextState("ROW_CHK_PREP"),
        )

        fsm.act("ROW_CHK_PREP",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            If(fb_empty_r,
                NextState("DONE"),
            ).Else(
                NextValue(row_empty_r, row_empty_q),
                NextValue(vis_x0_r, vis_x0_q),
                NextValue(vis_x1_r, vis_x1_q),
                NextState("ROW_CHECK"),
            ),
        )

        fsm.act("ROW_CHECK",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            If(row_empty_r,
                If(y_last_r,
                    NextState("DONE"),
                ).Else(
                    NextState("ROW_STEP1"),
                ),
            ).Else(
                NextValue(x_cur, vis_x0_r),
                NextValue(vis_x1_m1_r, vis_x1_r - 1),
                NextValue(x_at_end_r, vis_x0_r == vis_x1_r),
                cur_load_en.eq(1),
                NextState("ROW_SYNC"),
            ),
        )

        fsm.act("ROW_SYNC",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(1),
            If(self.row_sync_ack,
                step_ok_set.eq(1),
                step_ok_set_v.eq(~x_at_end_r),
                NextState("WALK"),
            ),
        )

        fsm.act("WALK",
            self.done.eq(0),
            self.row_sync_req.eq(0),
            self.valid_out.eq(1),
            step_ok_hold.eq(~self.ready),
            If(self.ready,
                step_ok_upd.eq(1),
                step_ok_upd_v.eq(~x_at_end_r & (x_cur != vis_x1_m1_r)),
                If(x_at_end_r,
                    If(y_last_r,
                        NextState("DONE"),
                    ).Else(
                        NextState("ROW_STEP1"),
                    ),
                ).Else(
                    NextValue(x_cur, x_cur + 1),
                    NextValue(x_at_end_r, x_cur == vis_x1_m1_r),
                    cur_step_en.eq(1),
                ),
            ),
        )

        fsm.act("ROW_STEP1",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            NextValue(carry_L, carry_sum[16]),
            NextValue(xL, xL + self.dxL_dy),
            NextValue(xR, xR + self.dxR_dy),
            NextValue(y_cur, y_cur + 1),
            NextValue(y_rem, y_rem - 1),
            NextValue(y_last_r, y_rem == 2),
            row_step1_en.eq(1),
            NextState("ROW_STEP2"),
        )

        fsm.act("ROW_STEP2",
            self.done.eq(0),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            If(carry_L,
                row_step2_en.eq(1),
            ),
            NextState("ROW_CHK_PREP"),
        )

        fsm.act("DONE",
            self.done.eq(1),
            self.valid_out.eq(0),
            self.row_sync_req.eq(0),
            NextState("IDLE"),
        )
