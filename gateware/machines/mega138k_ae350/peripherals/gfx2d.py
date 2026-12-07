"""GFX2D 2D pixel engine with Phase 2 programmable shader pipeline (Step 6c)."""
from functools import reduce
from operator import or_

from migen import (Array, Case, Cat, ClockDomainsRenamer, Constant,
                   If, Memory, Mux, NextState, NextValue, Replicate, Signal)
from litex.gen import LiteXModule
from gateware.machines.mega138k_ae350 import address_map as amap
from gateware.machines.mega138k_ae350.ddr3_ahb import DDR3UI
from gateware.machines.mega138k_ae350.onehot_fsm import ExplicitOneHotFSM, OneHotFSM
from gateware.machines.mega138k_ae350.peripherals.gfx3d_readahead import Gfx3DReadAhead
from gateware.machines.mega138k_ae350.peripherals.gfx3d_cmd import (
    Gfx3DEngine, PERF_COUNTERS, N_ENGINE_PERF)

ERR_NONE = 0
ERR_UNSUPPORTED = 1
ERR_BUSY = 2
ERR_PARAM = 3
ERR_ADDR = 4
ERR_TIMEOUT = 5

OP_FILL_RECT = 0
OP_COPY_AREA = 1
OP_IMAGE_BLIT = 2
OP_SHADER = 3
OP_SCALE_BLIT = 4

FMT_RGB565 = 0
FMT_RGB888 = 1
FMT_XRGB8888 = 2
FMT_XRGB1555 = 3
FMT_ARGB8888 = 4
FMT_ARGB1555 = 5
FMT_INDEX8 = 6
FMT_MONO1 = 7

DESC_NAMES = (
    'OP', 'SRC_ADDR', 'DST_ADDR', 'SRC_STRIDE', 'DST_STRIDE',
    'WIDTH', 'HEIGHT', 'FG_COLOR', 'BG_COLOR', 'BLIT_SRC_WB',
    'FORMAT', 'SHADER_CFG', 'SRC_WIDTH', 'SRC_HEIGHT',
    'UV_START_U', 'UV_START_V', 'UV_DU_DX', 'UV_DV_DY',
    'INST0_LO', 'INST0_HI', 'INST1_LO', 'INST1_HI',
    'INST2_LO', 'INST2_HI', 'INST3_LO', 'INST3_HI',
    'UNIFORM0', 'UNIFORM1', 'UNIFORM2', 'UNIFORM3',
    'UNIFORM4', 'UNIFORM5', 'UNIFORM6', 'UNIFORM7',
    'LUT_ADDR',
)


class ShaderALU(LiteXModule):
    def __init__(self, lut_ports=None, use_p0_mux=False):
        self.insts = [Signal(64) for _ in range(4)]
        self.stage_idx = Signal(2)
        self.stage_next = Signal(2)
        self.last_stage = Signal(2)
        self.r_in = [[Signal((16, True)) for _ in range(4)] for _ in range(4)]
        self.src_pix = [Signal((16, True)) for _ in range(4)]
        self.dst_pix = [Signal((16, True)) for _ in range(4)]
        if use_p0_mux:
            self.next_in_ce = Signal()
            self.p0_src = [Signal((16, True)) for _ in range(4)]
            self.p0_dst = [Signal((16, True)) for _ in range(4)]
            self.p0_r2 = [Signal((16, True)) for _ in range(4)]
            self.p0_r3 = [Signal((16, True)) for _ in range(4)]
        # FG/BG/uniforms are unorm8 channels held static for a whole command.
        self.fg_pix = [Signal(8) for _ in range(4)]
        self.bg_pix = [Signal(8) for _ in range(4)]
        self.uniforms = [[Signal(8) for _ in range(4)] for _ in range(8)]
        self.p_in = Signal()
        self.discard_in = Signal()

        self.r_out = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        self.src_out = [Signal((16, True), reset_less=True) for _ in range(4)]
        self.dst_out = [Signal((16, True), reset_less=True) for _ in range(4)]
        self.p_out = Signal()
        self.discard_out = Signal()

        # Instructions and last_stage are static for a whole command; select
        # the active stage's instruction by stage_idx.
        insts_r = [Signal(64, reset_less=True) for _ in range(4)]
        for _ir in insts_r:
            _ir.attr.add(("syn_preserve", 1))
        inst = Signal(64, reset_less=True)
        last_stage = Signal(2, reset_less=True)
        self.sync += [
            [insts_r[s].eq(self.insts[s]) for s in range(4)],
            inst.eq(Array(insts_r)[self.stage_next]),
            last_stage.eq(self.last_stage),
        ]

        opcode = Signal(6)
        pred = Signal(2)
        dst_idx = Signal(4)
        wr_msk = Signal(4)
        src0_idx = Signal(4)
        src1_idx = Signal(4)
        src2_idx = Signal(4)
        swz0 = Signal(8)
        swz1 = Signal(8)
        swz2 = Signal(8)
        sat = Signal()
        use_imm = Signal()
        sub_op = Signal(2)
        imm8 = Signal(8)

        self.comb += [
            opcode.eq(inst[58:64]),
            pred.eq(inst[56:58]),
            dst_idx.eq(inst[52:56]),
            wr_msk.eq(inst[48:52]),
            src0_idx.eq(inst[44:48]),
            src1_idx.eq(inst[40:44]),
            src2_idx.eq(inst[36:40]),
            swz0.eq(inst[28:36]),
            swz1.eq(inst[20:28]),
            swz2.eq(inst[12:20]),
            sat.eq(inst[11]),
            use_imm.eq(inst[10]),
            sub_op.eq(inst[8:10]),
            imm8.eq(inst[0:8]),
        ]

        stage_active = Signal()
        self.comb += stage_active.eq(self.stage_idx <= last_stage)

        pred_ok = Signal()
        self.comb += [
            If(pred == 0, pred_ok.eq(1))
            .Elif(pred == 1, pred_ok.eq(self.p_in == 1))
            .Elif(pred == 2, pred_ok.eq(self.p_in == 0))
            .Else(pred_ok.eq(1))
        ]

        def select_src(idx_slice, is_s1=False):
            # FG/BG/U0..U7 operands and idx decode are static per stage, so
            # pre-register 4 entries and mux by stage_idx.
            # When use_p0_mux=True (Gfx2DEngine, where insts settle 10+ cycles
            # before T_COMP_START), stage insts_r[st] into a local 1-cycle
            # register per stage so cross-chip insts_r placement does not sit
            # on the 4-bit decode.
            if use_p0_mux:
                idx_locs = [Signal(4, reset_less=True) for _ in range(4)]
                for _il in idx_locs:
                    _il.attr.add(("syn_preserve", 1))
                if is_s1:
                    uimm_locs = [Signal(reset_less=True) for _ in range(4)]
                    imm8_locs = [Signal(8, reset_less=True) for _ in range(4)]
                    for _s in (*uimm_locs, *imm8_locs):
                        _s.attr.add(("syn_preserve", 1))
            static_tbl = [[Signal(8, reset_less=True) for _ in range(4)] for _ in range(4)]
            for st in range(4):
                if use_p0_mux:
                    self.sync += idx_locs[st].eq(insts_r[st][idx_slice])
                    idx_st = idx_locs[st]
                else:
                    idx_st = insts_r[st][idx_slice]
                if use_p0_mux and is_s1:
                    self.sync += [
                        uimm_locs[st].eq(insts_r[st][10]),
                        imm8_locs[st].eq(insts_r[st][0:8]),
                    ]
                    uimm_st = uimm_locs[st]
                    imm8_st = imm8_locs[st]
                else:
                    uimm_st = Constant(0, 1)
                    imm8_st = insts_r[st][0:8]
                for c in range(4):
                    uni = Signal(8, reset_less=True)
                    self.sync += uni.eq(
                        Array([self.uniforms[u][c] for u in range(8)])[idx_st[0:3]])
                    fgbg = Mux(idx_st[0], self.bg_pix[c], self.fg_pix[c])
                    val_st = Mux(idx_st[3], uni, fgbg)
                    if use_p0_mux and is_s1:
                        val_st = Mux(uimm_st, imm8_st, val_st)
                    self.sync += static_tbl[st][c].eq(val_st)

            static_q = [Signal(8, reset_less=True) for _ in range(4)]
            self.sync += [
                static_q[c].eq(Array([static_tbl[st][c] for st in range(4)])[self.stage_next])
                for c in range(4)
            ]

            if not use_p0_mux:
                sel_tbl = [[Signal(reset_less=True) for _ in range(7)] for _ in range(4)]
                for st in range(4):
                    idx_st = insts_r[st][idx_slice]
                    self.sync += [sel_tbl[st][k].eq(idx_st == k) for k in range(6)]
                    self.sync += sel_tbl[st][6].eq(idx_st >= 6)
                sel = [Signal(reset_less=True) for _ in range(7)]
                self.sync += [
                    sel[k].eq(Array([sel_tbl[st][k] for st in range(4)])[self.stage_next])
                    for k in range(7)
                ]
                cands = [*self.r_in, self.src_pix, self.dst_pix, static_q]
                res = [Signal((16, True)) for _ in range(4)]
                for c in range(4):
                    self.comb += res[c].eq(reduce(or_, [
                        Mux(s, cand[c], 0) for s, cand in zip(sel, cands)]))
                return res

            # Fold next_in_ce and (for S1) use_imm into local per-channel
            # select strobes (max fanout = 16), bypassing both external
            # alu_in_ce muxes and the post-swizzle use_imm mux.
            st_rout = [[Signal(reset_less=True) for _ in range(4)] for _ in range(4)]
            st_src_out = [Signal(reset_less=True) for _ in range(4)]
            st_dst_out = [Signal(reset_less=True) for _ in range(4)]
            st_p0_src = [Signal(reset_less=True) for _ in range(4)]
            st_p0_dst = [Signal(reset_less=True) for _ in range(4)]
            st_p0_r2 = [Signal(reset_less=True) for _ in range(4)]
            st_p0_r3 = [Signal(reset_less=True) for _ in range(4)]
            st_static = [Signal(reset_less=True) for _ in range(4)]
            for st in range(4):
                idx_st = idx_locs[st]
                uimm_st = uimm_locs[st] if is_s1 else Constant(0, 1)
                self.sync += [
                    *[st_rout[st][k].eq(~uimm_st & (idx_st == k)) for k in range(4)],
                    st_src_out[st].eq(~uimm_st & (idx_st == 4)),
                    st_dst_out[st].eq(~uimm_st & (idx_st == 5)),
                    st_p0_src[st].eq(~uimm_st & ((idx_st == 0) | (idx_st == 4))),
                    st_p0_dst[st].eq(~uimm_st & ((idx_st == 1) | (idx_st == 5))),
                    st_p0_r2[st].eq(~uimm_st & (idx_st == 2)),
                    st_p0_r3[st].eq(~uimm_st & (idx_st == 3)),
                    st_static[st].eq(uimm_st | (idx_st >= 6)),
                ]

            nxt_ce = self.next_in_ce
            sel_rout_n = [Array([st_rout[st][k] for st in range(4)])[self.stage_next] for k in range(4)]
            sel_src_n = Array(st_src_out)[self.stage_next]
            sel_dst_n = Array(st_dst_out)[self.stage_next]
            sel_p0s_n = Array(st_p0_src)[self.stage_next]
            sel_p0d_n = Array(st_p0_dst)[self.stage_next]
            sel_p0r2_n = Array(st_p0_r2)[self.stage_next]
            sel_p0r3_n = Array(st_p0_r3)[self.stage_next]
            sel_stat_n = Array(st_static)[self.stage_next]

            res = [Signal((16, True)) for _ in range(4)]
            for c in range(4):
                cand_list = [
                    self.r_out[0][c], self.r_out[1][c], self.r_out[2][c], self.r_out[3][c],
                    self.src_out[c], self.dst_out[c],
                    self.p0_src[c], self.p0_dst[c], self.p0_r2[c], self.p0_r3[c],
                ]
                sels = [Signal(reset_less=True) for _ in range(11)]
                for _s in sels:
                    _s.attr.add(("syn_preserve", 1))
                self.sync += [
                    *[sels[k].eq(~nxt_ce & sel_rout_n[k]) for k in range(4)],
                    sels[4].eq(~nxt_ce & sel_src_n),
                    sels[5].eq(~nxt_ce & sel_dst_n),
                    sels[6].eq(nxt_ce & sel_p0s_n),
                    sels[7].eq(nxt_ce & sel_p0d_n),
                    sels[8].eq(nxt_ce & sel_p0r2_n),
                    sels[9].eq(nxt_ce & sel_p0r3_n),
                    sels[10].eq(sel_stat_n),
                ]
                terms = [Mux(s, cand, 0) for s, cand in zip(sels[:10], cand_list)]
                terms.append(Mux(sels[10], static_q[c], 0))
                self.comb += res[c].eq(reduce(or_, terms))
            return res

        s0_raw = select_src(slice(44, 48))
        s1_raw = select_src(slice(40, 44), is_s1=True)
        s2_raw = select_src(slice(36, 40))

        def apply_swz(raw, swz):
            out = [Signal((16, True)) for _ in range(4)]
            for c in range(4):
                self.comb += out[c].eq(Array(raw)[swz[2*c : 2*c+2]])
            return out

        s0_vec = apply_swz(s0_raw, swz0)
        s1_swz = apply_swz(s1_raw, swz1)
        if use_p0_mux:
            s1_vec = s1_swz
        else:
            s1_vec = [Signal((16, True)) for _ in range(4)]
            self.comb += [
                If(use_imm, [s1_vec[c].eq(imm8) for c in range(4)])
                .Else([s1_vec[c].eq(s1_swz[c]) for c in range(4)])
            ]
        s2_vec = apply_swz(s2_raw, swz2)

        inst_is_wb = Signal()
        is_cmp = Signal()
        is_discard = Signal()
        self.comb += [
            inst_is_wb.eq(
                stage_active & pred_ok & (opcode != 0x38) & (opcode != 0x39)
            ),
            is_cmp.eq(
                stage_active & pred_ok & ((opcode == 0x38) | (pred == 3))
            ),
            is_discard.eq(stage_active & pred_ok & (opcode == 0x39)),
        ]
        p1_we = [
            [Signal(reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p2_we = [
            [Signal(reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p1_is_cmp = Signal(reset_less=True)
        p2_is_cmp = Signal(reset_less=True)
        p1_is_discard = Signal(reset_less=True)
        p2_is_discard = Signal(reset_less=True)

        # Pipeline Sub-stage 1 registers (P1)
        p1_s0 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p1_s1 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p1_s2 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p1_r = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p1_src = [Signal((16, True), reset_less=True) for _ in range(4)]
        p1_dst = [Signal((16, True), reset_less=True) for _ in range(4)]
        p1_p = Signal()
        p1_discard = Signal()
        p1_wr_msk = Signal(4, reset_less=True)
        p1_opcode = Signal(6, reset_less=True)
        p1_sat = Signal(reset_less=True)
        p1_sub_op = Signal(2, reset_less=True)
        p1_imm8 = Signal(8, reset_less=True)
        # Bits of S0[14:0] that reach bit 8 or above after SHL / SHR by
        # IMM8[3:0], so SAT overflow does not wait for the barrel shifter.
        p1_shl_ovf = Signal(15, reset_less=True)
        p1_shr_ovf = Signal(15, reset_less=True)

        for c in range(4):
            self.sync += [
                p1_s0[c].eq(s0_vec[c]),
                p1_s1[c].eq(s1_vec[c]),
                p1_s2[c].eq(s2_vec[c]),
                p1_src[c].eq(self.src_pix[c]),
                p1_dst[c].eq(self.dst_pix[c]),
            ]
            for r in range(4):
                self.sync += [
                    p1_r[r][c].eq(self.r_in[r][c]),
                    p1_we[r][c].eq(inst_is_wb & (dst_idx == r) & wr_msk[c]),
                ]
        self.sync += [
            p1_p.eq(self.p_in),
            p1_discard.eq(self.discard_in),
            p1_is_cmp.eq(is_cmp),
            p1_is_discard.eq(is_discard),
            p1_wr_msk.eq(wr_msk),
            p1_opcode.eq(opcode),
            p1_sat.eq(sat),
            p1_sub_op.eq(sub_op),
            p1_imm8.eq(imm8),
            p1_shl_ovf.eq(Cat(*[1 if i >= 8 else imm8[0:4] >= 8 - i
                                for i in range(15)])),
            p1_shr_ovf.eq(Cat(*[imm8[0:4] <= i - 8 if i >= 8 else 0
                                for i in range(15)])),
        ]

        # Pipeline Sub-stage 2 registers (P2)
        p2_s0 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_s1 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_s2 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_r = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p2_src = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_dst = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_p = Signal()
        p2_discard = Signal()
        p2_wr_msk = Signal(4, reset_less=True)
        p2_opcode = Signal(6, reset_less=True)
        p2_sat = Signal(reset_less=True)

        # Saturation is applied in P3: the clamp would otherwise land on the
        # flip-flop reset pin behind the 17-bit subtract and flag decode.
        p2_arith = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_logic = [Signal((16, True), reset_less=True) for _ in range(4)]
        p2_arith_sat = [Signal(2, reset_less=True) for _ in range(4)]
        p2_logic_sat = [Signal(2, reset_less=True) for _ in range(4)]
        # Multiplier operands are registered here without logic after them:
        # Gowin folds these registers into the DSP inputs, so the operand
        # select network must not feed the DSPs directly.
        p2_lerp_diff = [Signal((17, True), reset_less=True) for _ in range(4)]
        p2_lerp_w = [Signal(10, reset_less=True) for _ in range(4)]
        p2_match_ch = [Signal(reset_less=True) for _ in range(4)]
        p2_imm8 = Signal(8, reset_less=True)

        for c in range(4):
            s0 = p1_s0[c]
            s1 = p1_s1[c]
            s2 = p1_s2[c]

            add_val = Signal((17, True))
            sub_val = Signal((17, True))
            rsub_val = Signal((17, True))
            s0_lt_s1 = Signal()
            s0_eq_s1 = Signal()
            diff_val = Signal((17, True))
            min_val = Signal((17, True))
            max_val = Signal((17, True))
            clamp_val = Signal((17, True))
            shl_val = Signal((16, True))
            shr_val = Signal((16, True))

            self.comb += [
                add_val.eq(s0 + s1),
                sub_val.eq(s0 - s1),
                rsub_val.eq(s1 - s0),
                s0_lt_s1.eq(sub_val[16]),
                s0_eq_s1.eq(s0 == s1),
                diff_val.eq(Mux(s0_lt_s1, rsub_val, sub_val)),
                min_val.eq(Mux(s0_lt_s1, s0, s1)),
                max_val.eq(Mux(s0_lt_s1, s1, s0)),
                clamp_val.eq(Mux(s0_lt_s1, s1, Mux(s0 > s2, s2, s0))),
                shl_val.eq(s0 << p1_imm8[0:4]),
                shr_val.eq(s0 >> p1_imm8[0:4]),
            ]

            def sat_flags(val, sign):
                return Cat(val[sign], ~val[sign] & (val[8:sign] != 0))

            # Saturation selects two range flags alongside the raw result
            # instead of muxing six separately clamped values. DIFF/MIN/MAX
            # flags come from their candidates, in parallel with the compare.
            s0_fl = sat_flags(s0, 15)
            s1_fl = sat_flags(s1, 15)
            sub_fl = sat_flags(sub_val, 16)
            rsub_fl = sat_flags(rsub_val, 16)
            arith_raw = Signal((16, True))
            arith_flags = Signal(2)
            self.comb += Case(p1_opcode[0:3], {
                0: [arith_raw.eq(s0), arith_flags.eq(s0_fl)],
                1: [arith_raw.eq(add_val), arith_flags.eq(sat_flags(add_val, 16))],
                2: [arith_raw.eq(sub_val), arith_flags.eq(sub_fl)],
                3: [arith_raw.eq(diff_val),
                    arith_flags.eq(Mux(s0_lt_s1, rsub_fl, sub_fl))],
                4: [arith_raw.eq(min_val),
                    arith_flags.eq(Mux(s0_lt_s1, s0_fl, s1_fl))],
                5: [arith_raw.eq(max_val),
                    arith_flags.eq(Mux(s0_lt_s1, s1_fl, s0_fl))],
                6: [arith_raw.eq(clamp_val), arith_flags.eq(0)],
                "default": [arith_raw.eq(s0), arith_flags.eq(0)],
            })

            s0_pos = ~s0[15]
            logic_raw = Signal((16, True))
            logic_flags = Signal(2)
            self.comb += Case(p1_opcode[0:3], {
                0: [logic_raw.eq(s0 & s1), logic_flags.eq(0)],
                1: [logic_raw.eq(s0 | s1), logic_flags.eq(0)],
                2: [logic_raw.eq(s0 ^ s1), logic_flags.eq(0)],
                3: [logic_raw.eq(shl_val), logic_flags.eq(Cat(
                    s0[15], s0_pos & ((s0[0:15] & p1_shl_ovf) != 0)))],
                4: [logic_raw.eq(shr_val), logic_flags.eq(Cat(
                    s0[15], s0_pos & ((s0[0:15] & p1_shr_ovf) != 0)))],
                "default": [logic_raw.eq(s0 & s1), logic_flags.eq(0)],
            })

            self.sync += [
                p2_s0[c].eq(s0),
                p2_s1[c].eq(s1),
                p2_s2[c].eq(s2),
                p2_src[c].eq(p1_src[c]),
                p2_dst[c].eq(p1_dst[c]),
                p2_arith[c].eq(arith_raw),
                p2_logic[c].eq(logic_raw),
                p2_arith_sat[c].eq(Mux(p1_sat, arith_flags, 0)),
                p2_logic_sat[c].eq(Mux(p1_sat, logic_flags, 0)),
                p2_lerp_diff[c].eq(sub_val),
                p2_lerp_w[c].eq(s2[0:8] + (s2[0:8] >> 7)),
                p2_match_ch[c].eq(
                    Mux(p1_sub_op == 0, s0_eq_s1,
                    Mux(p1_sub_op == 1, ~s0_eq_s1,
                    Mux(p1_sub_op == 2, s0_lt_s1, ~s0_lt_s1)))
                ),
            ]
            for r in range(4):
                self.sync += [
                    p2_r[r][c].eq(p1_r[r][c]),
                    p2_we[r][c].eq(p1_we[r][c]),
                ]

        self.sync += [
            p2_p.eq(p1_p),
            p2_discard.eq(p1_discard),
            p2_is_cmp.eq(p1_is_cmp),
            p2_is_discard.eq(p1_is_discard),
            p2_wr_msk.eq(p1_wr_msk),
            p2_opcode.eq(p1_opcode),
            p2_sat.eq(p1_sat),
            p2_imm8.eq(p1_imm8),
        ]

        # Pipeline Sub-stage 3 (Multiply)
        p3_prod16 = [Signal(16, reset_less=True) for _ in range(4)]
        p3_lerp_prod = [Signal((27, True), reset_less=True) for _ in range(4)]
        if lut_ports is not None:
            # LUT read ports register the address in P2 and return data
            # alongside the P2 registers.
            p3_lut = [Signal(8, reset_less=True) for _ in range(4)]
            for c in range(4):
                s0 = p1_s0[c]
                self.comb += lut_ports[c].adr.eq(
                    Mux(s0 < 0, 0, Mux(s0 > 255, 255, s0[0:8])))
                self.sync += p3_lut[c].eq(lut_ports[c].dat_r)

        p3_arith = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_logic = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_match_ch = [Signal(reset_less=True) for _ in range(4)]
        p3_s0 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_s1 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_s2 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_r = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p3_we = [
            [Signal(reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p3_src = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_dst = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3_p = Signal(reset_less=True)
        p3_discard = Signal(reset_less=True)
        p3_is_cmp = Signal(reset_less=True)
        p3_is_discard = Signal(reset_less=True)
        p3_wr_msk = Signal(4, reset_less=True)
        p3_opcode = Signal(6, reset_less=True)
        p3_sat = Signal(reset_less=True)
        p3_imm8 = Signal(8, reset_less=True)

        for c in range(4):
            self.sync += [
                p3_prod16[c].eq(p2_s0[c][0:8] * p2_s1[c][0:8]),
                p3_lerp_prod[c].eq(p2_lerp_diff[c] * p2_lerp_w[c]),
                p3_arith[c].eq(Mux(p2_arith_sat[c][0], 0,
                               Mux(p2_arith_sat[c][1], 255, p2_arith[c]))),
                p3_logic[c].eq(Mux(p2_logic_sat[c][0], 0,
                               Mux(p2_logic_sat[c][1], 255, p2_logic[c]))),
                p3_match_ch[c].eq(p2_match_ch[c]),
                p3_s0[c].eq(p2_s0[c]),
                p3_s1[c].eq(p2_s1[c]),
                p3_s2[c].eq(p2_s2[c]),
                p3_src[c].eq(p2_src[c]),
                p3_dst[c].eq(p2_dst[c]),
            ]
            for r in range(4):
                self.sync += [
                    p3_r[r][c].eq(p2_r[r][c]),
                    p3_we[r][c].eq(p2_we[r][c]),
                ]

        self.sync += [
            p3_p.eq(p2_p),
            p3_discard.eq(p2_discard),
            p3_is_cmp.eq(p2_is_cmp),
            p3_is_discard.eq(p2_is_discard),
            p3_wr_msk.eq(p2_wr_msk),
            p3_opcode.eq(p2_opcode),
            p3_sat.eq(p2_sat),
            p3_imm8.eq(p2_imm8),
        ]

        # Pipeline Sub-stage 3b (Register post-DSP / post-multiply intermediates)
        p3b_unorm = [Signal(8, reset_less=True) for _ in range(4)]
        p3b_mul_scaled = [Signal(16, reset_less=True) for _ in range(4)]
        p3b_lerp_hi = [Signal((18, True), reset_less=True) for _ in range(4)]
        p3b_dot3_01 = Signal(17, reset_less=True)
        p3b_dot3_2c = Signal(17, reset_less=True)
        p3b_arith = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_logic = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_alt = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_s1 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_s2 = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_r = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p3b_we = [
            [Signal(reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p3b_src = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_dst = [Signal((16, True), reset_less=True) for _ in range(4)]
        p3b_p = Signal(reset_less=True)
        p3b_discard = Signal(reset_less=True)
        p3b_is_cmp = Signal(reset_less=True)
        p3b_is_discard = Signal(reset_less=True)
        p3b_all_match = Signal(reset_less=True)
        p3b_opcode = Signal(6, reset_less=True)
        p3b_sat = Signal(reset_less=True)

        all_match = Signal()
        self.comb += all_match.eq(
            (~p3_wr_msk[0] | p3_match_ch[0]) &
            (~p3_wr_msk[1] | p3_match_ch[1]) &
            (~p3_wr_msk[2] | p3_match_ch[2]) &
            (~p3_wr_msk[3] | p3_match_ch[3])
        )

        self.sync += [
            p3b_dot3_01.eq(p3_prod16[0] + p3_prod16[1]),
            p3b_dot3_2c.eq(p3_prod16[2] + 128),
            p3b_p.eq(p3_p),
            p3b_discard.eq(p3_discard),
            p3b_is_cmp.eq(p3_is_cmp),
            p3b_is_discard.eq(p3_is_discard),
            p3b_all_match.eq(all_match),
            p3b_opcode.eq(p3_opcode),
            p3b_sat.eq(p3_sat),
        ]
        for c in range(4):
            rounded_product = Signal(17)
            rounding_low = Signal(10)
            self.comb += [
                rounded_product.eq(p3_prod16[c] + Constant(128, 17)),
                rounding_low.eq(rounded_product[:8] + rounded_product[8:17]),
            ]
            self.sync += [
                p3b_unorm[c].eq(rounded_product[8:17] + rounding_low[8:10]),
                p3b_mul_scaled[c].eq(p3_prod16[c] >> p3_imm8[0:4]),
                p3b_lerp_hi[c].eq(p3_lerp_prod[c][8:26] + p3_lerp_prod[c][7]),
                p3b_arith[c].eq(p3_arith[c]),
                p3b_logic[c].eq(p3_logic[c]),
                p3b_alt[c].eq(p3_lut[c] if lut_ports is not None else p3_s0[c]),
                p3b_s1[c].eq(p3_s1[c]),
                p3b_s2[c].eq(p3_s2[c]),
                p3b_src[c].eq(p3_src[c]),
                p3b_dst[c].eq(p3_dst[c]),
            ]
            for r in range(4):
                self.sync += [
                    p3b_r[r][c].eq(p3_r[r][c]),
                    p3b_we[r][c].eq(p3_we[r][c]),
                ]

        # Pipeline Sub-stage 4 (Post-multiply Math)
        p4_mult = [Signal((17, True), reset_less=True) for _ in range(4)]
        p4_mult_sat = Signal(reset_less=True)
        p4_arith = [Signal((16, True), reset_less=True) for _ in range(4)]
        p4_logic = [Signal((16, True), reset_less=True) for _ in range(4)]
        p4_alt = [Signal((16, True), reset_less=True) for _ in range(4)]
        p4_opcode = Signal(6, reset_less=True)
        p4_r = [
            [Signal((16, True), reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p4_we = [
            [Signal(reset_less=True) for _ in range(4)] for _ in range(4)
        ]
        p4_src = [Signal((16, True), reset_less=True) for _ in range(4)]
        p4_dst = [Signal((16, True), reset_less=True) for _ in range(4)]
        p4_p = Signal(reset_less=True)
        p4_discard = Signal(reset_less=True)
        p4_is_cmp = Signal(reset_less=True)
        p4_is_discard = Signal(reset_less=True)
        p4_all_match = Signal(reset_less=True)

        dot3_res = Signal(16)
        self.comb += dot3_res.eq((p3b_dot3_01 + p3b_dot3_2c) >> 8)

        for c in range(4):
            prod_unorm = Signal(16)
            muladd_res = Signal((17, True))
            lerp_res = Signal((18, True))
            self.comb += [
                prod_unorm.eq(p3b_unorm[c]),
                muladd_res.eq(p3b_s2[c] + prod_unorm),
                lerp_res.eq(p3b_lerp_hi[c] + p3b_s1[c]),
            ]

            # SAT on the multiply group only clamps upward, and the clamp is
            # decided from the stored 17-bit result in the writeback
            # sub-stage, so no compare follows the post-multiply adders.
            mult_raw = Signal((17, True))
            mult_cases = {
                0: mult_raw.eq(prod_unorm),
                1: mult_raw.eq(p3b_mul_scaled[c]),
                2: mult_raw.eq(muladd_res),
                3: mult_raw.eq(lerp_res[0:16]),
                4: mult_raw.eq(dot3_res),
                "default": mult_raw.eq(prod_unorm),
            }
            self.comb += Case(p3b_opcode[0:3], mult_cases)

            self.sync += [
                p4_mult[c].eq(mult_raw),
                p4_arith[c].eq(p3b_arith[c]),
                p4_logic[c].eq(p3b_logic[c]),
                p4_alt[c].eq(p3b_alt[c]),
            ]

        for r in range(4):
            for c in range(4):
                self.sync += [
                    p4_r[r][c].eq(p3b_r[r][c]),
                    p4_we[r][c].eq(p3b_we[r][c]),
                ]

        clamp_ops = (1, 2, 4)
        self.sync += [
            p4_mult_sat.eq(p3b_sat & reduce(or_, [p3b_opcode[0:3] == k for k in clamp_ops])),
            p4_p.eq(p3b_p),
            p4_discard.eq(p3b_discard),
            p4_is_cmp.eq(p3b_is_cmp),
            p4_is_discard.eq(p3b_is_discard),
            p4_all_match.eq(p3b_all_match),
            p4_opcode.eq(p3b_opcode),
            [p4_src[c].eq(p3b_src[c]) for c in range(4)],
            [p4_dst[c].eq(p3b_dst[c]) for c in range(4)],
        ]

        # Pipeline Sub-stage 5 (Result Muxing, Writeback & Outputs)
        for c in range(4):
            res_ch = Signal((16, True))
            self.comb += Case(p4_opcode[4:6], {
                0: res_ch.eq(p4_arith[c]),
                1: res_ch.eq(Mux(p4_mult_sat & (p4_mult[c] > 255), 255, p4_mult[c][0:16])),
                2: res_ch.eq(p4_logic[c]),
                3: res_ch.eq(p4_alt[c]),
            })
            for r in range(4):
                self.sync += [
                    If(p4_we[r][c],
                        self.r_out[r][c].eq(res_ch)
                    ).Else(
                        self.r_out[r][c].eq(p4_r[r][c])
                    )
                ]

        self.sync += [
            If(p4_is_cmp,
                self.p_out.eq(p4_all_match)
            ).Else(
                self.p_out.eq(p4_p)
            ),
            If(p4_is_discard & p4_all_match,
                self.discard_out.eq(1)
            ).Else(
                self.discard_out.eq(p4_discard)
            ),
            [self.src_out[c].eq(p4_src[c]) for c in range(4)],
            [self.dst_out[c].eq(p4_dst[c]) for c in range(4)],
        ]


class PassALU(LiteXModule):
    """ShaderALU stand-in for builds without the programmable shader.

    It reproduces the single-stage ``MOV R0, SRC`` program: the source
    pixel travels the same six registers as ShaderALU's p1..p4/src_out path
    (which matches the engine's 6-slot ``alu_sub`` rotation), and R0 is that
    source. Predicates and discard stay clear. Plain scale blits keep their
    exact timing and output; programmable shading is reported unsupported.
    """
    DEPTH = 6

    def __init__(self):
        self.insts = [Signal(64) for _ in range(4)]
        self.stage_idx = Signal(2)
        self.stage_next = Signal(2)
        self.last_stage = Signal(2)
        self.r_in = [[Signal((16, True)) for _ in range(4)] for _ in range(4)]
        self.src_pix = [Signal((16, True)) for _ in range(4)]
        self.dst_pix = [Signal((16, True)) for _ in range(4)]
        self.next_in_ce = Signal()
        self.p0_src = [Signal((16, True)) for _ in range(4)]
        self.p0_dst = [Signal((16, True)) for _ in range(4)]
        self.p0_r2 = [Signal((16, True)) for _ in range(4)]
        self.p0_r3 = [Signal((16, True)) for _ in range(4)]
        self.fg_pix = [Signal(8) for _ in range(4)]
        self.bg_pix = [Signal(8) for _ in range(4)]
        self.uniforms = [[Signal(8) for _ in range(4)] for _ in range(8)]
        self.p_in = Signal()
        self.discard_in = Signal()

        self.r_out = [[Signal((16, True)) for _ in range(4)] for _ in range(4)]
        self.src_out = [Signal((16, True), reset_less=True) for _ in range(4)]
        self.dst_out = [Signal((16, True)) for _ in range(4)]
        self.p_out = Signal()
        self.discard_out = Signal()

        for c in range(4):
            chain = [Signal((16, True), reset_less=True)
                     for _ in range(self.DEPTH - 1)]
            src = self.src_pix[c]
            for reg in chain:
                self.sync += reg.eq(src)
                src = reg
            self.sync += self.src_out[c].eq(src)
            self.comb += self.r_out[0][c].eq(self.src_out[c])


class BilinearFilter(LiteXModule):
    """2x2 texture filter built from the LERP primitive of the shader ISA.

    top = LERP(P10, P00, wu), bot = LERP(P11, P01, wu) and
    out = LERP(bot, top, wv), with LERP(S, D, w) = ((S - D) * w + (D << 8)
    + 128) >> 8 per channel and w the expanded 0..256 weight. Zero weights
    return P00 exactly. out follows the inputs by LATENCY cycles.
    """
    LATENCY = 6

    def __init__(self, split_ce=False):
        self.p00 = Signal(32)
        self.p10 = Signal(32)
        self.p01 = Signal(32)
        self.p11 = Signal(32)
        self.wu = Signal(9)
        self.wv = Signal(9)
        self.ce = Signal(reset=1)
        self.ce.attr.add(("syn_maxfan", 16))
        if split_ce:
            self.ce_ch = [Signal(reset=1) for _ in range(4)]
            for _c in self.ce_ch:
                _c.attr.add(("syn_maxfan", 16))
        self.out = Signal(32, reset_less=True)

        wu1 = Signal(9, reset_less=True)
        wv_d = [Signal(9, reset_less=True) for _ in range(4)]
        self.sync += If(self.ce, wu1.eq(self.wu), wv_d[0].eq(self.wv))
        self.sync += If(self.ce, *[wv_d[i].eq(wv_d[i - 1]) for i in range(1, 4)])

        for c in range(4):
            sl = slice(8 * c, 8 * c + 8)
            ch_ce = self.ce_ch[c] if split_ce else self.ce
            # Differences and pass-through endpoints are registered with no
            # logic after them so they can sit in the DSP input registers.
            dt = Signal((9, True), reset_less=True)
            db = Signal((9, True), reset_less=True)
            e00 = Signal(8, reset_less=True)
            e01 = Signal(8, reset_less=True)
            self.sync += If(ch_ce,
                dt.eq(self.p10[sl] - self.p00[sl]),
                db.eq(self.p11[sl] - self.p01[sl]),
                e00.eq(self.p00[sl]),
                e01.eq(self.p01[sl]),
            )
            pt = Signal((18, True), reset_less=True)
            pb = Signal((18, True), reset_less=True)
            e00_q = Signal(8, reset_less=True)
            e01_q = Signal(8, reset_less=True)
            self.sync += If(ch_ce,
                pt.eq(dt * wu1),
                pb.eq(db * wu1),
                e00_q.eq(e00),
                e01_q.eq(e01),
            )
            # D << 8 is spelled as an explicit 16-bit Cat: Migen wraps the
            # unsigned term in a signed concatenation, where a Verilog shift
            # keeps its operand's 8-bit width and would drop D entirely.
            top_full = Signal((19, True))
            bot_full = Signal((19, True))
            top = Signal(8, reset_less=True)
            bot = Signal(8, reset_less=True)
            self.comb += [
                top_full.eq((pt + Cat(Constant(0, 8), e00_q) + 128) >> 8),
                bot_full.eq((pb + Cat(Constant(0, 8), e01_q) + 128) >> 8),
            ]
            self.sync += If(ch_ce, top.eq(top_full[0:8]), bot.eq(bot_full[0:8]))

            dv = Signal((9, True), reset_less=True)
            top_q = Signal(8, reset_less=True)
            self.sync += If(ch_ce, dv.eq(bot - top), top_q.eq(top))
            pv = Signal((18, True), reset_less=True)
            top_qq = Signal(8, reset_less=True)
            self.sync += If(ch_ce, pv.eq(dv * wv_d[3]), top_qq.eq(top_q))
            out_full = Signal((19, True))
            self.comb += out_full.eq((pv + Cat(Constant(0, 8), top_qq) + 128) >> 8)
            self.sync += If(ch_ce, self.out[sl].eq(out_full[0:8]))


class Frag3DPort:
    """Shared 3D fragment injection and Late-Z sideband interface (GFX3D v2 II=1).

    Shares Gfx2DEngine's BilinearFilter while bypassing the 6-cycle time-multiplexed
    2D ShaderALU via a dedicated 3-stage II=1 Frag3DMod datapath.
    """
    LATENCY = BilinearFilter.LATENCY + 3

    def __init__(self):
        self.active = Signal()
        self.valid = Signal()
        self.tex_en = Signal()
        self.uses_dst = Signal()
        self.p00 = Signal(32)
        self.p10 = Signal(32)
        self.p01 = Signal(32)
        self.p11 = Signal(32)
        self.wu = Signal(9)
        self.wv = Signal(9)
        self.rgba = Signal(32)
        self.dst_adr = Signal(10)
        self.x = Signal(16)
        self.y = Signal(16)
        self.z_new = Signal(16)
        self.z_pass = Signal()
        self.bounds_discard = Signal()
        self.stall_in = Signal()
        self.stall_in_g = [Signal() for _ in range(7)]
        self.stall_in_b = Signal()
        self.fb_addr = Signal(32)
        self.fb_stride_bytes = Signal(16)
        self.fb_fmt = Signal(2)

        self.ready = Signal()
        self.ready_g = [Signal() for _ in range(7)]
        self.pipe_busy = Signal()
        self.out_valid = Signal()
        self.out_rgba = Signal(32)
        self.out_x = Signal(16)
        self.out_y = Signal(16)
        self.out_z = Signal(16)
        self.out_z_pass = Signal()
        self.out_bounds_discard = Signal()
        self.out_shader_discard = Signal()
        self.out_frag_kill = Signal()
        self.out_we_color = Signal()
        self.out_we_z = Signal()
        self.out_px_blk = Signal(26)
        self.out_px_lane = Signal(4)


class Gfx2DEngine(LiteXModule):
    def __init__(self, pal_port, lut_ports, ddr_size=1 << 30,
                 response_timeout=1 << 18, ext_rd_valid=False, shader=True):
        self.ui = DDR3UI()
        self.req = Signal()
        self.ack = Signal()
        self.done_err = Signal(32)
        self.desc = desc = [Signal(32) for _ in DESC_NAMES]
        self.busy = Signal(reset_less=True)
        self.frag3d = frag3d = Frag3DPort()
        if ext_rd_valid:
            self.rd_vld_copy = Signal()
            self.rd_vld_blit = Signal()
            self.rd_vld_src_upk = Signal()
            self.rd_vld_pal_upk = Signal()
            self.rd_vld_dst_upk = Signal()

        local_desc = [Signal(32, reset_less=True) for _ in DESC_NAMES]
        op = local_desc[0][0:4]
        src_addr, dst_addr, src_stride, dst_stride = local_desc[1:5]
        width, height, fg, bg, blit_wb = local_desc[5:10]
        fmt = local_desc[10][0:4]
        shader_cfg = local_desc[11][0:16]
        src_w, src_h = local_desc[12], local_desc[13]
        uv_start_u, uv_start_v, uv_du_dx, uv_dv_dy = local_desc[14:18]
        inst0_lo, inst0_hi = local_desc[18], local_desc[19]
        inst1_lo, inst1_hi = local_desc[20], local_desc[21]
        inst1_hi.attr.add(("syn_maxfan", 16))
        inst2_lo, inst2_hi = local_desc[22], local_desc[23]
        inst3_lo, inst3_hi = local_desc[24], local_desc[25]
        uniforms_raw = local_desc[26:34]
        lut_addr_reg = local_desc[34]

        inst0 = Cat(inst0_lo, inst0_hi)
        inst1 = Cat(inst1_lo, inst1_hi)
        inst2 = Cat(inst2_lo, inst2_hi)
        inst3 = Cat(inst3_lo, inst3_hi)

        last_stage = shader_cfg[0:2] if shader else Constant(0, 2)
        uses_src = shader_cfg[4]
        uses_dst = shader_cfg[5]
        bilinear_en = shader_cfg[6]
        dither_en = shader_cfg[7]
        scale_en = shader_cfg[8]
        src_fmt_override = shader_cfg[11]
        scaled_comb = (op >= OP_SHADER) & scale_en
        scaled = Signal(reset_less=True)
        bil = Signal(reset_less=True)
        src_w_m1 = Signal(32, reset_less=True)
        src_h_m1 = Signal(32, reset_less=True)
        self.sync += [
            scaled.eq(scaled_comb),
            bil.eq(scaled_comb & bilinear_en),
            src_w_m1.eq(src_w - 1),
            src_h_m1.eq(src_h - 1),
        ]

        # Scaled tile width: the largest candidate W whose worst-case source
        # span ((W-1)*dU + 0xFFFF)[47:16] + BILINEAR + 1 fits the 1024-pixel
        # line buffer, i.e. (W-1)*dU <= (1023 - BILINEAR) << 16, which for
        # integers is dU <= floor(((1023 - BILINEAR) << 16) / (W-1)). W=1
        # always fits. Free-running from the descriptor like the other decodes.
        du = uv_du_dx
        w_cands = (1024, 1023, 1022, 512, 256, 128, 64, 32, 16)
        w_pass = []
        for w in w_cands:
            p = Signal(reset_less=True)
            self.sync += p.eq(Mux(bil, du <= ((1022 << 16) // (w - 1)),
                                  du <= ((1023 << 16) // (w - 1))))
            w_pass.append(p)
        w_pick = Constant(1, 11)
        for w, p in reversed(list(zip(w_cands, w_pass))):
            w_pick = Mux(p, w, w_pick)
        w_step = Signal(11, reset_less=True)
        self.sync += w_step.eq(Mux(scaled, w_pick, 1024))

        src_format_comb = Signal(4)
        src_format = Signal(4, reset_less=True)
        dst_format = Signal(4, reset_less=True)
        dst_format.attr.add(("syn_maxfan", 16))
        # The descriptor is stable before start (see height_m1_q), so the
        # widely used 32-bit format decode, dst_format and src_format are registered.
        fmt32 = Signal(reset_less=True)
        fmt32.attr.add(("syn_maxfan", 64))
        self.sync += [
            fmt32.eq(fmt == FMT_XRGB8888),
            dst_format.eq(fmt[0:4]),
            src_format.eq(src_format_comb),
        ]
        self.comb += [
            src_format_comb.eq(Mux((op >= OP_SHADER) & src_fmt_override,
                                   shader_cfg[12:16], fmt[0:4])),
        ]

        def get_bpp_shift(f):
            return Mux((f == FMT_XRGB8888) | (f == FMT_ARGB8888), 2,
                   Mux(f == FMT_INDEX8, 0, 1))

        dst_bpp_shift = Signal(2, reset_less=True)
        src_bpp_shift = Signal(2, reset_less=True)
        dst_bpp_shift.attr.add(("syn_maxfan", 16))
        src_bpp_shift.attr.add(("syn_maxfan", 16))
        ubase_bpp_sh = Signal(2, reset_less=True, name="g2d_ubase_bpp_sh")
        src_off_bpp_sh = Signal(2, reset_less=True, name="g2d_soff_bpp_sh")
        dst_off_bpp_sh = Signal(2, reset_less=True, name="g2d_doff_bpp_sh")
        for _s in (ubase_bpp_sh, src_off_bpp_sh, dst_off_bpp_sh):
            _s.attr.add(("syn_preserve", 1))
        self.sync += [
            dst_bpp_shift.eq(get_bpp_shift(dst_format)),
            src_bpp_shift.eq(get_bpp_shift(src_format_comb)),
            ubase_bpp_sh.eq(get_bpp_shift(src_format_comb)),
            src_off_bpp_sh.eq(get_bpp_shift(src_format_comb)),
            dst_off_bpp_sh.eq(get_bpp_shift(dst_format)),
        ]

        req_sync = [Signal() for _ in range(2)]
        self.sync += [req_sync[0].eq(self.req), req_sync[1].eq(req_sync[0])]
        start = req_sync[1] != self.ack

        row_bytes = Signal(32, reset_less=True)
        src_row_bytes = Signal(32, reset_less=True)
        row = Signal(32, reset_less=True)
        row_step = Signal(32, reset_less=True)
        row_alu = Signal(16, reset_less=True)
        rows_left = Signal(32, reset_less=True)
        rows_left_m1 = Signal(32, reset_less=True)
        rows_left_eq2 = Signal(reset_less=True)
        self.sync += [rows_left_m1.eq(rows_left - 1), rows_left_eq2.eq(rows_left == 2)]
        last_row = Signal(reset_less=True)
        beat = Signal(32, reset_less=True)
        beats = Signal(16, reset_less=True)
        elapsed = Signal(max=response_timeout + 1)
        elapsed_timeout = Signal()
        self.sync += elapsed_timeout.eq(elapsed >= response_timeout - 1)
        err = Signal(3)

        beat_base = Signal(32, reset_less=True)
        row_start = Signal(32, reset_less=True)
        src_row_start = Signal(32, reset_less=True)
        limit = Signal(32, reset_less=True)
        src_limit = Signal(32, reset_less=True)
        dir_down = Signal(reset_less=True)
        self.sync += [
            row_bytes.eq(width << dst_bpp_shift),
            src_row_bytes.eq(Mux(scaled, src_w, width) << src_bpp_shift),
        ]
        # Row address limits are descriptor-derived and first read in
        # ROW_SETUP, several INIT states after start, so they free-run.
        src_row_limit = Signal(32, reset_less=True)
        src_blit_limit = Signal(32, reset_less=True)
        self.sync += [
            limit.eq(ddr_size - row_bytes),
            src_row_limit.eq(ddr_size - src_row_bytes),
            src_blit_limit.eq(ddr_size - blit_wb),
            src_limit.eq(Mux(op == OP_IMAGE_BLIT, src_blit_limit, src_row_limit)),
        ]

        delta_dst = Signal(32, reset_less=True)
        delta_src = Signal(32, reset_less=True)
        neg_src_stride = Signal(32, reset_less=True)
        neg_dst_stride = Signal(32, reset_less=True)
        nxt_row_start_reg = Signal(32, reset_less=True)
        nxt_src_row_start_reg = Signal(32, reset_less=True)
        beat_byte = Signal(32, reset_less=True)
        # Every write-send state leaves through a PREP state, so beat_byte
        # never advances on consecutive cycles and its increment is registered.
        nxt_beat_byte = Signal(32, reset_less=True)
        self.sync += nxt_beat_byte.eq(Cat(Constant(0, 5), beat_byte[5:32] + 1))
        rb_hi5 = Signal(16, reset_less=True)
        rb_lo5 = Signal(5, reset_less=True)
        # row_start changes only on the cycle before ROW_SETUP, so off5 is
        # valid from ROW_CHECK: fill_word is captured there and the row
        # geometry (one more register stage) is read in ROW_PASCAL.
        off5 = Signal(5, reset_less=True)
        self.sync += off5.eq(row_start[0:5])
        first_mask = Signal(32, reset_less=True)
        last_mask = Signal(32, reset_less=True)
        beats_w = Signal(16)
        geo_sum = Signal(7)
        self.comb += geo_sum.eq(off5 + rb_lo5 + 31)
        self.comb += beats_w.eq(rb_hi5 + geo_sum[5:7])
        beats_w_reg = Signal(16, reset_less=True)
        first_mask_reg = Signal(32, reset_less=True)
        last_mask_reg = Signal(32, reset_less=True)
        first_end = Signal(6)
        byte_end = Signal(6)
        self.comb += byte_end.eq(off5 + rb_lo5)
        self.comb += first_end.eq(Mux((rb_hi5 != 0) | byte_end[5],
                                     Constant(32, 6), byte_end))
        first_bits = [(off5 <= i) & (i < first_end) for i in range(32)]
        last_count = Signal(6)
        last_offset = Signal(5)
        self.comb += [last_offset.eq(byte_end - Constant(1, 6)),
                      last_count.eq(Cat(last_offset, Constant(0, 1)) + Constant(1, 6))]
        last_bits = [i < last_count for i in range(32)]
        self.sync += [beats_w_reg.eq(beats_w),
                      first_mask_reg.eq(Cat(*first_bits)),
                      last_mask_reg.eq(Cat(*last_bits))]
        beats_left = Signal(16, reset_less=True)
        is_last_beat = Signal(reset_less=True)
        first_beat = Signal(reset_less=True)
        beat_mask = Signal(32)
        self.comb += beat_mask.eq(Mux(first_beat, first_mask,
                                     Mux(is_last_beat, last_mask, 0xffffffff)))
        src_beat_base = Signal(32, reset_less=True)
        # Keep beat_buf for C_WPREP out_data; give each unpacker a dedicated
        # local capture buffer so one 256-bit source is not routed cross-chip.
        beat_buf = Signal(256, reset_less=True)
        blit_buf = Signal(256, reset_less=True, name="g2d_blit_buf")
        tile_unpack_buf = Signal(256, reset_less=True, name="g2d_tile_upk_buf")
        for _b in (beat_buf, blit_buf, tile_unpack_buf):
            _b.attr.add(("syn_preserve", 1))
        b_byte_idx = Signal(5, reset_less=True)
        src_beat_loaded = Signal(reset_less=True)
        src_byte_off = Signal(32, reset_less=True)
        bytes_in_beat = Signal(8, reset_less=True)
        bytes_in_beat_zero = Signal(reset_less=True)
        src_bytes_left = Signal(16, reset_less=True)
        src_bytes_left_zero = Signal(reset_less=True)
        bit_buf = Signal(24, reset_less=True)
        bit_cnt = Signal(5, reset_less=True)

        pat32_w0 = fg[:32]
        pat32_w1 = Cat(fg[24:32], fg[0:24])
        pat32_w2 = Cat(fg[16:32], fg[0:16])
        pat32_w3 = Cat(fg[8:32], fg[0:8])
        pat32_word = Signal(32)
        self.comb += pat32_word.eq(
            Mux(off5[0:2] == 0, pat32_w0,
            Mux(off5[0:2] == 1, pat32_w1,
            Mux(off5[0:2] == 2, pat32_w2, pat32_w3)))
        )
        pat16_even = Cat(fg[:16], fg[:16])
        pat16_odd = Cat(Cat(fg[8:16], fg[0:8]), Cat(fg[8:16], fg[0:8]))
        pat16_word = Signal(32)
        self.comb += pat16_word.eq(Mux(off5[0], pat16_odd, pat16_even))
        fill_word_comb = Signal(32)
        self.comb += fill_word_comb.eq(
            Mux(fmt32, pat32_word, pat16_word)
        )
        fill_word = Signal(32, reset_less=True)
        fill_pattern = Signal(256)
        self.comb += fill_pattern.eq(Cat(*[fill_word] * 8))

        blit_pix_per_beat = Signal(5, reset_less=True)
        fg_blit_q = Signal(32, reset_less=True)
        bg_blit_q = Signal(32, reset_less=True)
        for _s in (fg_blit_q, bg_blit_q):
            _s.attr.update({("syn_preserve", 1), ("syn_maxfan", 8)})
        self.sync += [fg_blit_q.eq(fg[:32]), bg_blit_q.eq(bg[:32])]
        blit_expanded = Signal(256)
        blit_pix_16 = [Mux(bit_buf[23 - j], fg_blit_q[:16], bg_blit_q[:16]) for j in range(16)]
        blit_pix_32 = [Mux(bit_buf[23 - j], fg_blit_q[:32], bg_blit_q[:32]) for j in range(8)]
        self.comb += blit_expanded.eq(
            Mux(fmt32, Cat(*blit_pix_32), Cat(*blit_pix_16)))
        blit_exp_reg = Signal(256, reset_less=True)
        self.sync += blit_exp_reg.eq(blit_expanded)

        # Output DDR registers
        req_blk = Signal(26, reset_less=True)
        out_data = Signal(256, reset_less=True)
        out_mask = Signal(32, reset_less=True)
        is_rd_state = Signal()
        src_byte = Signal(8)
        self.comb += src_byte.eq(
            Array([blit_buf[i*8:(i+1)*8] for i in range(32)])[b_byte_idx]
        )
        src_byte_q = Signal(8)

        # Line Buffers. SRC_LB holds two source-row slots (slot = row[0]),
        # each split into even/odd column banks so a bilinear 2x2 fetch
        # reads both horizontal neighbours of a slot in one cycle.
        src_lb_w = [[None, None], [None, None]]
        src_lb_r = [[None, None], [None, None]]
        for k in range(2):
            for b, bank in enumerate("eo"):
                mem = Memory(32, 512, name="src_lb%d_%s" % (k, bank))
                src_lb_w[k][b] = mem.get_port(write_capable=True, clock_domain="ddr")
                src_lb_r[k][b] = mem.get_port(has_re=True, clock_domain="ddr")
                self.specials += mem, src_lb_w[k][b], src_lb_r[k][b]
        self.dst_lb = Memory(32, 1024, name="dst_lb")
        self.out_lb = Memory(33, 1024, name="out_lb")

        self.dst_lb_w = self.dst_lb.get_port(write_capable=True, clock_domain="ddr")
        self.dst_lb_r = self.dst_lb.get_port(has_re=True, clock_domain="ddr")

        self.out_lb_w = self.out_lb.get_port(write_capable=True, clock_domain="ddr")
        self.out_lb_r = self.out_lb.get_port(clock_domain="ddr")

        self.specials += [
            self.dst_lb, self.dst_lb_w, self.dst_lb_r,
            self.out_lb, self.out_lb_w, self.out_lb_r,
        ]

        # Tile FSM signals
        tile_x = Signal(16, reset_less=True)
        rem_w = Signal(16, reset_less=True)
        self.tile_w = tile_w = Signal(11, reset_less=True)
        lb_rem = Signal(11, reset_less=True)
        comp_rem = Signal(11, reset_less=True)
        comp_out_rem = Signal(11, reset_less=True)
        wb_rem = Signal(11, reset_less=True)
        tile_wb_done = Signal(reset_less=True)
        t_src_blk = Signal(26, reset_less=True)
        t_src_off = Signal(5, reset_less=True)
        t_dst_base_blk = Signal(26, reset_less=True)
        t_dst_base_blk_p1 = Signal(26, reset_less=True)
        self.sync += t_dst_base_blk_p1.eq(t_dst_base_blk + 1)
        t_dst_blk = Signal(26, reset_less=True)
        # T_DST_RREQ is always entered at least one cycle after t_dst_blk
        # last changed, so its increment can be registered.
        t_dst_blk_p1 = Signal(26, reset_less=True)
        self.sync += t_dst_blk_p1.eq(t_dst_blk + 1)
        t_dst_off = Signal(5, reset_less=True)
        t_src_is_first = Signal(reset_less=True)
        t_dst_is_first = Signal(reset_less=True)
        sub_idx = Signal(6, reset_less=True)
        sub_idx_s32 = Signal(3, reset_less=True, name="g2d_sub_s32")
        sub_idx_s16 = Signal(4, reset_less=True, name="g2d_sub_s16")
        sub_idx_s8 = Signal(5, reset_less=True, name="g2d_sub_s8")
        sub_idx_d32 = Signal(3, reset_less=True, name="g2d_sub_d32")
        sub_idx_d16 = Signal(4, reset_less=True, name="g2d_sub_d16")
        for _s in (sub_idx_s32, sub_idx_s16, sub_idx_s8, sub_idx_d32, sub_idx_d16):
            _s.attr.add(("syn_preserve", 1))
            _s.attr.add(("syn_maxfan", 16))
        lb_wr_ptr = Signal(11, reset_less=True)
        lb_is_last_pix = Signal(reset_less=True)
        wb_is_last_pix = Signal(reset_less=True)

        alu_sub = Signal(3)
        alu_stage = Signal(2)
        alu_stage_next = Signal(2)
        pipe_ce = Signal(reset=1, reset_less=True, name="g2d_pipe_ce")
        pipe_ce.attr.add(("syn_preserve", 1))
        pipe_ce.attr.add(("syn_maxfan", 12))
        alu_in_ce = [Signal(reset=1, reset_less=True, name=f"g2d_alu_ince_{g}") for g in range(8)]
        for _s in alu_in_ce:
            _s.attr.add(("syn_preserve", 1))
        busy_f3d_local = Signal(reset=0, name="g2d_busy_f3d_local")
        busy_f3d_local_b = Signal(reset=0, name="g2d_busy_f3d_locb")
        busy_f3d_ext = Signal(reset=0, name="g2d_busy_f3d_ext")
        busy_f3d_g = [Signal(reset=0, name=f"g2d_busy_f3d_g{k}") for k in range(7)]
        for _b in (busy_f3d_local, busy_f3d_local_b, busy_f3d_ext, *busy_f3d_g):
            _b.attr.add(("syn_preserve", 1))
        f3d_ce = Signal(reset=1, name="g3d_pipe_ce")
        f3d_ce_b = Signal(name="g3d_pipe_ce_b")
        self.comb += [
            f3d_ce.eq(~busy_f3d_local & ~frag3d.stall_in),
            f3d_ce_b.eq(~busy_f3d_local_b & ~frag3d.stall_in_b),
        ]

        def delayed(sig, n):
            for _ in range(n):
                q = Signal(len(sig), reset_less=True)
                self.sync += If(pipe_ce, q.eq(sig))
                sig = q
            return sig

        def delayed_3d(sig, n):
            for _ in range(n):
                q = Signal(len(sig), reset_less=True)
                self.sync += If(f3d_ce, q.eq(sig))
                sig = q
            return sig

        # UV state of scaled ops: U(x) = U0 + x*dU and V(y) = V0 + y*dV as
        # 48-bit UQ32.16, V per row and U at each tile start. The tile-width
        # bound keeps the integer offset from U_first below 1024 inside a
        # tile, so a 27-bit accumulator of frac(U_first) + k*dU covers it.
        v_acc = Signal(48, reset_less=True)
        u_first = Signal(48, reset_less=True)
        u_acc = Signal(27, reset_less=True)
        # V advances once per row, so its next value adds in two 24-bit
        # halves over two cycles.
        v_lo = Signal(25, reset_less=True)
        v_hi = Signal(24, reset_less=True)
        self.sync += [
            v_lo.eq(v_acc[0:24] + uv_dv_dy[0:24]),
            v_hi.eq(v_acc[24:48] + uv_dv_dy[24:32] + v_lo[24]),
        ]
        v_nxt = Cat(v_lo[0:24], v_hi)

        # Per-tile source geometry is a free-running pipeline from tile_w,
        # u_first and v_acc; the tile FSM waits for it in T_SETUP_W.
        tw_m1 = Signal(10, reset_less=True)
        mu_a = Signal(10, reset_less=True)
        mu_b = Signal(32, reset_less=True)
        mu_lo = Signal(26, reset_less=True)
        mu_hi = Signal(26, reset_less=True)
        u_span = Signal(42, reset_less=True)
        u_last = Signal(48, reset_less=True)
        u_next = Signal(48, reset_less=True)
        uf_ge = Signal(reset_less=True)
        u_base = Signal(14, reset_less=True)
        u_end_raw = Signal(33, reset_less=True)
        u_end = Signal(14, reset_less=True)
        src_span_px = Signal(15, reset_less=True)
        span_bad = Signal(reset_less=True)
        span_is1 = Signal(reset_less=True)
        lim_raw = Signal(14, reset_less=True)
        lim_c = Signal(11, reset_less=True)
        # The 32-bit V clamp compare is split into registered halves.
        v_hi_gt = Signal(reset_less=True)
        v_hi_eq = Signal(reset_less=True)
        v_lo_ge = Signal(reset_less=True)
        v_ge = Signal()
        self.comb += v_ge.eq(v_hi_gt | (v_hi_eq & v_lo_ge))
        y0 = Signal(14, reset_less=True)
        y1 = Signal(14, reset_less=True)
        top_slot = Signal(reset_less=True)
        bot_slot = Signal(reset_less=True)
        wv = Signal(9, reset_less=True)
        ufi = u_first[16:48]
        vi = v_acc[16:48]
        fv = v_acc[8:16]
        self.sync += [
            tw_m1.eq(tile_w - 1),
            mu_a.eq(tw_m1),
            mu_b.eq(du),
            mu_lo.eq(mu_a * mu_b[0:16]),
            mu_hi.eq(mu_a * mu_b[16:32]),
            u_span.eq(mu_lo + (mu_hi << 16)),
            u_last.eq(u_first + u_span),
            u_next.eq(u_last + du),
            uf_ge.eq(ufi >= src_w_m1),
            u_base.eq(Mux(uf_ge, src_w_m1, ufi)[0:14]),
            u_end_raw.eq(u_last[16:48] + bil),
            u_end.eq(Mux(u_end_raw >= src_w_m1, src_w_m1, u_end_raw)[0:14]),
            src_span_px.eq(u_end - u_base + 1),
            span_bad.eq(src_span_px > 1024),
            span_is1.eq(src_span_px == 1),
            # Local index limit of the right edge clamp: pixels at or past
            # it sample SRC_WIDTH-1 and reuse it as their right neighbour.
            lim_raw.eq(src_w_m1[0:14] - u_base),
            lim_c.eq(Mux(scaled,
                     Mux(uf_ge, 0, Mux(lim_raw >= 1024, 1024, lim_raw)), 1024)),
            v_hi_gt.eq(vi[16:32] > src_h_m1[16:32]),
            v_hi_eq.eq(vi[16:32] == src_h_m1[16:32]),
            v_lo_ge.eq(vi[0:16] >= src_h_m1[0:16]),
            y0.eq(Mux(v_ge, src_h_m1, vi)[0:14]),
            y1.eq(Mux(bil & ~v_ge, y0 + 1, y0)),
            top_slot.eq(scaled & y0[0]),
            bot_slot.eq(scaled & y1[0]),
            wv.eq(Mux(bil, fv + (fv >> 7), 0)),
        ]

        # Source row cache tags, one per SRC_LB slot (slot = row[0]).
        tag_valid = [Signal() for _ in range(2)]
        tag_row = [Signal(14, reset_less=True) for _ in range(2)]
        tag_ub = [Signal(14, reset_less=True) for _ in range(2)]
        tag_ue = [Signal(14, reset_less=True) for _ in range(2)]

        def tag_hit(y):
            hits = [tag_valid[k] & (tag_row[k] == y) & (tag_ub[k] == u_base) &
                    (tag_ue[k] >= u_end) for k in range(2)]
            return Mux(y[0], hits[1], hits[0])
        hit0 = Signal(reset_less=True)
        hit1 = Signal(reset_less=True)
        need_y1 = Signal(reset_less=True)
        self.sync += [
            hit0.eq(tag_hit(y0)),
            hit1.eq(tag_hit(y1)),
            need_y1.eq(y1 != y0),
        ]

        # Source row address src_addr + y * SRC_STRIDE + (u_base << bpp),
        # free-running from load_y; the FSM waits for it in T_SC_ADDR.
        load_y = Signal(14, reset_less=True)
        load_slot = Signal(reset_less=True)
        my_a = Signal(14, reset_less=True)
        my_b = Signal(32, reset_less=True)
        my_lo = Signal(30, reset_less=True)
        my_hi = Signal(16, reset_less=True)
        y_off = Signal(32, reset_less=True)
        sc_row_addr = Signal(32, reset_less=True)
        u_base_bytes = Signal(16, reset_less=True)
        sc_src_addr = Signal(32, reset_less=True)
        self.sync += [
            my_a.eq(load_y),
            my_b.eq(src_stride),
            my_lo.eq(my_a * my_b[0:16]),
            my_hi.eq(my_a * my_b[16:32]),
            y_off.eq(my_lo + (my_hi << 16)),
            sc_row_addr.eq(src_addr + y_off),
            u_base_bytes.eq(u_base << ubase_bpp_sh),
            sc_src_addr.eq(sc_row_addr + u_base_bytes),
        ]
        setup_wait = Signal(4, reset_less=True)

        # Compute pipeline signals. The sampling front end adds FE_LAT
        # cycles ahead of Stage 0.
        fe_lat = 4 + BilinearFilter.LATENCY
        comp_idx = Signal(11, reset_less=True)
        comp_out_idx = Signal(11, reset_less=True)
        comp_pipe_vld = Signal(3 + fe_lat, reset_less=True)
        p0_src_pix = [Signal((16, True), reset_less=True) for _ in range(4)]
        p0_dst_pix = [Signal((16, True), reset_less=True) for _ in range(4)]
        p0_fetch_x = Signal(16, reset_less=True)
        p0_r3 = [Signal(16, reset_less=True) for _ in range(4)]

        # Time-multiplexed Shader ALU (5-cycle pipeline x 4 passes = 20 cycles per 5 pixels)
        if shader:
            self.stage0 = alu = ShaderALU(lut_ports=lut_ports, use_p0_mux=True)
        else:
            self.stage0 = alu = PassALU()
        for s_idx, inst in enumerate((inst0, inst1, inst2, inst3)):
            self.comb += alu.insts[s_idx].eq(inst)
        self.comb += [
            alu.stage_idx.eq(alu_stage),
            alu.stage_next.eq(alu_stage_next),
            alu.last_stage.eq(last_stage),
        ]
        uniforms_alu = [Signal(32, reset_less=True) for _ in range(8)]
        self.sync += [uniforms_alu[u].eq(uniforms_raw[u]) for u in range(8)]
        # Unpack uniforms to 4 channels each: 0=.b, 1=.g, 2=.r, 3=.a
        for u in range(8):
            u_raw = uniforms_alu[u]
            self.comb += [alu.uniforms[u][c].eq(u_raw[8*c:8*(c+1)])
                          for c in range(4)]

        # Sampling front end, one pixel per pipe_ce tick from comp_idx / u_acc:
        # A) local source index and U fraction, B) right edge clamp,
        # C) bank addresses, D) bank read, E) 2x2 neighbour select, then the
        # bilinear filter. Unscaled ops sample local index comp_idx with
        # zero weights, which returns P00 unchanged.
        fa_rel = Signal(11, reset_less=True)
        fa_fu = Signal(8, reset_less=True)
        fa_x = Signal(16, reset_less=True)
        self.sync += If(pipe_ce,
            fa_rel.eq(Mux(scaled, u_acc[16:27], comp_idx)),
            fa_fu.eq(Mux(scaled, u_acc[8:16], 0)),
            fa_x.eq(tile_x + comp_idx),
        )
        fb_i0 = Signal(10, reset_less=True)
        fb_rc = Signal(reset_less=True)
        fb_fu = Signal(8, reset_less=True)
        fb_x = Signal(16, reset_less=True)
        self.sync += If(pipe_ce,
            fb_rc.eq(fa_rel >= lim_c),
            fb_i0.eq(Mux(fa_rel >= lim_c, lim_c, fa_rel)),
            fb_fu.eq(fa_fu),
            fb_x.eq(fa_x),
        )
        # Local index i lives in bank i[0] at address i >> 1, so the pair
        # (i, i + 1) is even[(i + 1) >> 1] and odd[i >> 1].
        fc_eadr = Signal(9, reset_less=True)
        fc_oadr = Signal(9, reset_less=True)
        fc_odd = Signal(reset_less=True)
        fc_rc = Signal(reset_less=True)
        fc_fu = Signal(8, reset_less=True)
        fc_x = Signal(16, reset_less=True)
        fc_uc = Signal(14, reset_less=True)
        self.sync += If(pipe_ce,
            fc_eadr.eq((fb_i0 + 1) >> 1),
            fc_oadr.eq(fb_i0 >> 1),
            fc_odd.eq(fb_i0[0]),
            fc_rc.eq(fb_rc),
            fc_fu.eq(fb_fu),
            fc_x.eq(fb_x),
            fc_uc.eq(u_base + fb_i0),
        )
        for k in range(2):
            self.comb += [
                src_lb_r[k][0].adr.eq(fc_eadr),
                src_lb_r[k][0].re.eq(pipe_ce),
                src_lb_r[k][1].adr.eq(fc_oadr),
                src_lb_r[k][1].re.eq(pipe_ce),
            ]
        fd_odd = Signal(reset_less=True)
        fd_rc = Signal(reset_less=True)
        fd_fu = Signal(8, reset_less=True)
        fd_x = Signal(16, reset_less=True)
        fd_uc = Signal(14, reset_less=True)
        self.sync += If(pipe_ce,
            fd_odd.eq(fc_odd),
            fd_rc.eq(fc_rc),
            fd_fu.eq(fc_fu),
            fd_x.eq(fc_x),
            fd_uc.eq(fc_uc),
        )

        def neighbours(slot):
            even = Mux(slot, src_lb_r[1][0].dat_r, src_lb_r[0][0].dat_r)
            odd = Mux(slot, src_lb_r[1][1].dat_r, src_lb_r[0][1].dat_r)
            left = Mux(fd_odd, odd, even)
            return left, Mux(fd_rc, left, Mux(fd_odd, even, odd))
        top_l, top_r = neighbours(top_slot)
        bot_l, bot_r = neighbours(bot_slot)
        fe_p = [Signal(32, reset_less=True) for _ in range(4)]
        fe_wu = Signal(9, reset_less=True)
        fe_fu = Signal(8, reset_less=True)
        fe_x = Signal(16, reset_less=True)
        fe_uc = Signal(14, reset_less=True)
        self.sync += If(pipe_ce,
            fe_p[0].eq(top_l), fe_p[1].eq(top_r),
            fe_p[2].eq(bot_l), fe_p[3].eq(bot_r),
            fe_wu.eq(Mux(bil, fd_fu + (fd_fu >> 7), 0)),
            fe_fu.eq(fd_fu),
            fe_x.eq(fd_x),
            fe_uc.eq(fd_uc),
        )
        self.bilinear = bilinear = BilinearFilter(split_ce=True)
        bil_pipe_ce_top = Signal(reset=1, reset_less=True, name="g2d_bil_pipe_ce_top")
        bil_pipe_ce_top.attr.add(("syn_preserve", 1))
        bil_pipe_ce_ch = [Signal(reset=1, reset_less=True, name=f"g2d_bil_pipe_ce_ch{c}") for c in range(4)]
        for _s in bil_pipe_ce_ch:
            _s.attr.add(("syn_preserve", 1))
        self.comb += [
            bilinear.ce.eq(Mux(frag3d.active, f3d_ce, bil_pipe_ce_top)),
            *[bilinear.ce_ch[c].eq(Mux(frag3d.active, f3d_ce, bil_pipe_ce_ch[c])) for c in range(4)],
            bilinear.p00.eq(Mux(frag3d.active, frag3d.p00, fe_p[0])),
            bilinear.p10.eq(Mux(frag3d.active, frag3d.p10, fe_p[1])),
            bilinear.p01.eq(Mux(frag3d.active, frag3d.p01, fe_p[2])),
            bilinear.p11.eq(Mux(frag3d.active, frag3d.p11, fe_p[3])),
            bilinear.wu.eq(Mux(frag3d.active, frag3d.wu, fe_wu)),
            bilinear.wv.eq(Mux(frag3d.active, frag3d.wv, wv)),
        ]
        ff_x = delayed(fe_x, BilinearFilter.LATENCY)
        ff_uc = delayed(fe_uc, BilinearFilter.LATENCY)
        ff_fu = delayed(fe_fu, BilinearFilter.LATENCY)

        # Stage 0 inputs (with P0 pipeline register). The DST read trails
        # comp_idx by FE_LAT cycles so it lands with the filtered source.
        self.comb += [
            self.dst_lb_r.re.eq(pipe_ce),
            self.dst_lb_r.adr.eq(delayed(comp_idx, fe_lat - 1)),
        ]
        src_lb_dat = bilinear.out
        dst_lb_dat = Signal(32, reset_less=True)
        self.sync += If(pipe_ce, dst_lb_dat.eq(self.dst_lb_r.dat_r))
        src_lb_ch = [
            Cat(src_lb_dat[0:8], Constant(0, 8)),
            Cat(src_lb_dat[8:16], Constant(0, 8)),
            Cat(src_lb_dat[16:24], Constant(0, 8)),
            Cat(src_lb_dat[24:32], Constant(0, 8)),
        ]
        dst_lb_ch = [
            Cat(dst_lb_dat[0:8], Constant(0, 8)),
            Cat(dst_lb_dat[8:16], Constant(0, 8)),
            Cat(dst_lb_dat[16:24], Constant(0, 8)),
            Cat(dst_lb_dat[24:32], Constant(0, 8)),
        ]
        fg_alu = Signal(32, reset_less=True)
        bg_alu = Signal(32, reset_less=True)
        self.sync += [
            fg_alu.eq(fg),
            bg_alu.eq(bg),
        ]
        fg_ch = [
            Cat(fg_alu[0:8], Constant(0, 8)),
            Cat(fg_alu[8:16], Constant(0, 8)),
            Cat(fg_alu[16:24], Constant(0, 8)),
            Cat(fg_alu[24:32], Constant(0, 8)),
        ]
        bg_ch = [
            Cat(bg_alu[0:8], Constant(0, 8)),
            Cat(bg_alu[8:16], Constant(0, 8)),
            Cat(bg_alu[16:24], Constant(0, 8)),
            Cat(bg_alu[24:32], Constant(0, 8)),
        ]
        p0_r2 = [Signal((16, True), reset_less=True) for _ in range(4)]
        # R3 = {V_frac, U_frac, V_clamp, U_clamp} on scaled ops and
        # {0, 0, Y, X} otherwise.
        self.sync += If(pipe_ce,
            p0_fetch_x.eq(ff_x),
            p0_r3[0].eq(Mux(scaled, ff_uc, ff_x)),
            p0_r3[1].eq(Mux(scaled, y0, row_alu)),
            p0_r3[2].eq(Mux(scaled, ff_fu, 0)),
            p0_r3[3].eq(Mux(scaled, fv, 0)),
            p0_r2[0].eq(ff_x[0:16]),
            p0_r2[1].eq(row_alu),
            p0_r2[2].eq(0),
            p0_r2[3].eq(0),
            [p0_src_pix[c].eq(Mux(uses_src, src_lb_ch[c], fg_ch[c])) for c in range(4)],
            [p0_dst_pix[c].eq(Mux(uses_dst, dst_lb_ch[c], bg_ch[c])) for c in range(4)],
        )
        # FG/BG are static for the whole command.
        for c in range(4):
            self.comb += [
                alu.fg_pix[c].eq(fg_ch[c]),
                alu.bg_pix[c].eq(bg_ch[c]),
                alu.p0_src[c].eq(p0_src_pix[c]),
                alu.p0_dst[c].eq(p0_dst_pix[c]),
                alu.p0_r2[c].eq(p0_r2[c]),
                alu.p0_r3[c].eq(p0_r3[c]),
                alu.src_pix[c].eq(Mux(alu_in_ce[2 * c], p0_src_pix[c], alu.src_out[c])),
                alu.dst_pix[c].eq(Mux(alu_in_ce[2 * c], p0_dst_pix[c], alu.dst_out[c])),
                alu.r_in[0][c].eq(Mux(alu_in_ce[2 * c], p0_src_pix[c], alu.r_out[0][c])),
                alu.r_in[1][c].eq(Mux(alu_in_ce[2 * c + 1], p0_dst_pix[c], alu.r_out[1][c])),
                alu.r_in[2][c].eq(Mux(alu_in_ce[2 * c + 1], p0_r2[c], alu.r_out[2][c])),
                alu.r_in[3][c].eq(Mux(alu_in_ce[2 * c + 1], p0_r3[c], alu.r_out[3][c])),
            ]
        self.comb += [
            alu.p_in.eq(Mux(alu_in_ce[0], 0, alu.p_out)),
            alu.discard_in.eq(Mux(alu_in_ce[0], 0, alu.discard_out)),
        ]

        # Writeback packer signals
        wb_idx = Signal(11)
        cur_wb_blk = Signal(26, reset_less=True)
        nxt_cur_wb_blk = Signal(26, reset_less=True)
        byte_slot = Signal(6, reset_less=True)
        byte_slot.attr.add(("syn_maxfan", 32))
        byte_full = Signal()
        self.comb += byte_full.eq(
            Mux(dst_bpp_shift == 2, byte_slot == 28, byte_slot == 30)
        )

        rd_vld_fsm = Signal(name_override="gfx2d_rd_vld_fsm")
        rd_vld_fsm.attr.add(("syn_keep", 1))
        rd_vld_buf = Signal(name_override="gfx2d_rd_vld_buf")
        rd_vld_buf.attr.add(("syn_keep", 1))
        self.comb += [
            rd_vld_fsm.eq(self.ui.rd_data_valid),
            rd_vld_buf.eq(self.ui.rd_data_valid),
        ]

        self.fsm = fsm = ExplicitOneHotFSM(reset_state='IDLE')
        self.sync += [local_desc[i].eq(desc[i]) for i in range(len(DESC_NAMES))]
        # Responses arrive only for this engine's single outstanding read,
        # whose wait state consumes them, so no state decode is needed on
        # the 256-bit capture enable.
        self.sync += [
            If(self.rd_vld_copy if ext_rd_valid else rd_vld_buf,
               beat_buf.eq(self.ui.rd_data)),
            If(self.rd_vld_blit if ext_rd_valid else rd_vld_buf,
               blit_buf.eq(self.ui.rd_data)),
            If((self.rd_vld_src_upk | self.rd_vld_pal_upk | self.rd_vld_dst_upk) if ext_rd_valid else rd_vld_buf,
               tile_unpack_buf.eq(self.ui.rd_data)),
        ]
        self.comb += [
            is_rd_state.eq(fsm.ongoing('C_RSEND') | fsm.ongoing('B_RD_SEND') |
                           fsm.ongoing('T_SRC_RREQ') | fsm.ongoing('T_DST_RREQ')),
            self.ui.cmd.eq(Mux(is_rd_state, 1, 0)),
            self.ui.burst.eq(0),
            self.ui.addr.eq(Cat(Constant(0, 3), req_blk)),
            self.ui.wr_data.eq(out_data),
            self.ui.wr_data_mask.eq(~out_mask),
        ]
        # The COPY_AREA read address src_beat_base + beat * 32 advances with
        # beat, and the IMAGE_BLIT source step src_beat_base + 32 is
        # free-running: src_beat_base never steps on consecutive cycles.
        c_rd_base = Signal(32, reset_less=True)
        src_beat_inc = Signal(32, reset_less=True)
        c_rd_base_inc = Signal(32, reset_less=True)
        self.sync += [
            src_beat_inc.eq(src_beat_base + 32),
            c_rd_base_inc.eq(Cat(Constant(0, 5), c_rd_base[5:32] + 1)),
        ]
        rd_base = Signal(32)
        self.comb += rd_base.eq(Mux(fsm.ongoing('B_RD_PREP'), src_beat_base, c_rd_base))
        # HEIGHT is stable for several cycles before start is seen. Two
        # stages keep the decrement out of the INIT multiplier input
        # register that Gowin absorbs into the DSP.
        height_m1 = Signal(32, reset_less=True)
        height_m1_q = Signal(32, reset_less=True)
        self.sync += [height_m1.eq(height - 1), height_m1_q.eq(height_m1)]
        # Scaled ops read the whole SRC_WIDTH x SRC_HEIGHT texture.
        src_rows_m1 = Signal(32, reset_less=True)
        src_rows_m1_q = Signal(32, reset_less=True)
        self.sync += [src_rows_m1.eq(Mux(scaled, src_h_m1, height_m1)),
                      src_rows_m1_q.eq(src_rows_m1)]
        fsm.act('IDLE',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(self.busy, 0),
                NextValue(busy_f3d_local, 0),
                NextValue(busy_f3d_local_b, 0),
                NextValue(busy_f3d_ext, 0),
                *[NextValue(b, 0) for b in busy_f3d_g],
                If(start & ~frag3d.active, NextValue(err, 0),
                   NextValue(self.busy, 1),
                   NextValue(busy_f3d_local, 1),
                   NextValue(busy_f3d_local_b, 1),
                   NextValue(busy_f3d_ext, 1),
                   *[NextValue(b, 1) for b in busy_f3d_g],
                   NextState('INIT')))

        src_span = Signal(32, reset_less=True)
        dst_span = Signal(32, reset_less=True)
        src_step_total = Signal(32, reset_less=True)
        dst_step_total = Signal(32, reset_less=True)
        row_start_down = Signal(32, reset_less=True)
        src_row_start_down = Signal(32, reset_less=True)
        width_bytes = Signal(32, reset_less=True)
        # Per-command row state loads here rather than on IDLE & start, so
        # start stays out of these wide registers' enables. Nothing reads
        # them before ROW_SETUP.
        fsm.act('INIT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(row, 0), NextValue(rows_left, height),
                NextValue(last_row, height == 1), NextValue(beat, 0),
                NextValue(row_start, dst_addr),
                NextValue(src_row_start, src_addr),
                [NextValue(v, 0) for v in tag_valid],
                NextValue(src_step_total, src_rows_m1_q * src_stride),
                NextValue(dst_step_total, height_m1_q * dst_stride),
                NextValue(blit_pix_per_beat, Mux(fmt32, 8, 16)),
                NextValue(width_bytes, (width + 7) >> 3),
                NextState('INIT2'))

        cmp_dst_stride = Signal(reset_less=True)
        cmp_src_stride = Signal(reset_less=True)
        cmp_blit_wb = Signal(reset_less=True)
        cmp_right_overlap = Signal(reset_less=True)
        cmp_stride_equal = Signal(reset_less=True)
        cmp_bpp_equal = Signal(reset_less=True)
        cmp_width_le_1024 = Signal(reset_less=True)
        cmp_addr_lt = Signal(reset_less=True)
        overlap_src_lt_dst = Signal(reset_less=True)
        overlap_dst_lt_src = Signal(reset_less=True)
        unequal_stride_overlap = Signal(reset_less=True)
        bad_shader_overlap = Signal(reset_less=True)
        mem_overlap = Signal(reset_less=True)
        dst_align_bad = Signal(reset_less=True)
        src_align_bad = Signal(reset_less=True)
        src_end = Signal(33, reset_less=True)
        dst_end = Signal(33, reset_less=True)
        cur_mem_overlap = Signal()
        dir_down_step = Signal()
        overlap_safe = Signal()
        dst_src_diff = Signal(32, reset_less=True)
        self.sync += dst_src_diff.eq(dst_addr - src_addr)
        self.comb += [
            cur_mem_overlap.eq(overlap_src_lt_dst & overlap_dst_lt_src),
            overlap_safe.eq((~scale_en) & (~bilinear_en) &
                            cmp_bpp_equal & cmp_stride_equal & cmp_width_le_1024),
            dir_down_step.eq(Mux(op == OP_COPY_AREA,
                                 cmp_stride_equal & cmp_addr_lt,
                             Mux(op >= OP_SHADER,
                                 uses_src & cur_mem_overlap &
                                     overlap_safe & cmp_addr_lt,
                                 0))),
        ]
        fsm.act('INIT2',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(src_span, src_step_total + src_row_bytes),
                NextValue(dst_span, dst_step_total + row_bytes),
                NextValue(row_start_down, dst_addr + dst_step_total),
                NextValue(src_row_start_down, src_addr + src_step_total),
                NextValue(cmp_dst_stride, dst_stride < row_bytes),
                NextValue(cmp_src_stride, src_stride < src_row_bytes),
                NextValue(cmp_blit_wb, blit_wb < width_bytes),
                NextValue(cmp_right_overlap,
                          (src_addr < dst_addr) & (dst_src_diff < row_bytes)),
                NextValue(cmp_stride_equal, src_stride == dst_stride),
                NextValue(cmp_bpp_equal, src_bpp_shift == dst_bpp_shift),
                NextValue(cmp_width_le_1024, width <= 1024),
                NextValue(cmp_addr_lt, src_addr < dst_addr),
                NextValue(dst_align_bad,
                          Mux(dst_bpp_shift == 2,
                              (dst_addr[0:2] != 0) | (dst_stride[0:2] != 0),
                              Mux(dst_bpp_shift == 1,
                                  (dst_addr[0] != 0) | (dst_stride[0] != 0), 0))),
                NextValue(src_align_bad,
                          Mux(src_bpp_shift == 2,
                              (src_addr[0:2] != 0) | (src_stride[0:2] != 0),
                              Mux(src_bpp_shift == 1,
                                  (src_addr[0] != 0) | (src_stride[0] != 0), 0))),
                NextState('INIT2B'))

        dst_addr_q = Signal(32, reset_less=True)
        self.sync += dst_addr_q.eq(dst_addr)
        fsm.act('INIT2B',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(src_end, src_addr + src_span),
                NextValue(dst_end, dst_addr_q + dst_span),
                NextValue(rb_hi5, row_bytes >> 5),
                NextValue(rb_lo5, row_bytes[0:5]),
                NextState('INIT2B2'))

        # Scaled ops address source rows directly, so the whole texture is
        # bounds-checked once instead of per destination row.
        # src_step_total keeps only 32 bits of (SRC_HEIGHT-1) * SRC_STRIDE.
        # With SRC_HEIGHT <= 16384, a high half (rows * STRIDE[31:16]) below
        # ceil(ddr_size / 2^16) bounds the product below 2^32, so it did not
        # wrap; at or above it the texture is past the end of DDR anyway.
        assert ddr_size <= 1 << 31
        ext_rows = Signal(14, reset_less=True)
        ext_stride_hi = Signal(16, reset_less=True)
        ext_hi = Signal(30, reset_less=True)
        ext_big = Signal(reset_less=True)
        self.sync += [
            ext_rows.eq(src_rows_m1_q[0:14]),
            ext_stride_hi.eq(src_stride[16:32]),
            ext_hi.eq(ext_rows * ext_stride_hi),
            ext_big.eq(ext_hi >= (ddr_size + 0xFFFF) >> 16),
        ]
        scaled_src_oob = Signal(reset_less=True)
        fsm.act('INIT2B2',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(overlap_src_lt_dst, src_addr < dst_end),
                NextValue(overlap_dst_lt_src, dst_addr_q < src_end),
                NextValue(scaled_src_oob, scaled & (ext_big | (src_end > ddr_size))),
                NextState('INIT2C'))

        bad_blit_dst = Mux(fmt32,
                           (dst_addr[0:2] != 0) | (dst_stride[0:2] != 0),
                           (dst_addr[0] != 0) | (dst_stride[0] != 0))
        fmt_hi_bad = local_desc[10][4:32] != 0
        op_hi_bad = local_desc[0][4:32] != 0
        legacy_fmt_bad = (op < OP_SHADER) & ((fmt == FMT_RGB888) | (fmt > FMT_XRGB1555))
        dst_fmt_bad = fmt_hi_bad | (dst_format == FMT_RGB888) | \
                      (dst_format >= FMT_INDEX8) | legacy_fmt_bad
        src_fmt_bad = (src_format == FMT_RGB888) | (src_format >= FMT_MONO1)
        inst_bad = Signal(reset_less=True)
        inst_bad_terms = []
        for k, inst in enumerate((inst0, inst1, inst2, inst3)):
            inst_op = inst[58:64]
            misplaced = []
            if k != 1:
                misplaced.append(inst_op == 0x14)
            if k != 2:
                misplaced.append(inst_op == 0x30)
            inst_bad_terms.append((last_stage >= k) &
                                  reduce(or_, misplaced))
        self.sync += inst_bad.eq(reduce(or_, inst_bad_terms) if shader else 0)
        # BILINEAR_EN => SCALE_EN => USES_SRC, and OP_SCALE_BLIT requires
        # SCALE_EN, so the datapath only ever sees consistent modes.
        src_dim_bad = (src_w == 0) | (src_w > 16384) | \
                      (src_h == 0) | (src_h > 16384)
        cfg_bad = (inst_bad |
                   ((op == OP_SCALE_BLIT) & ~scale_en) |
                   (scale_en & ~uses_src) |
                   (bilinear_en & ~scale_en) |
                   (scale_en & src_dim_bad))
        dim_bad = (width == 0) | (height == 0) | \
                  ((op >= OP_SHADER) & ((width > 16384) | (height > 16384)))

        cur_unequal_stride = (~cmp_stride_equal) & cur_mem_overlap
        cur_bad_shader = uses_src & cur_mem_overlap & (~overlap_safe)

        # Checks of the descriptor alone free-run; INIT2C only ORs them with
        # the comparisons registered during INIT2..INIT2B2.
        # Three register levels: local_desc settles at least five cycles
        # before INIT2C reads desc_bad (IDLE start, INIT .. INIT2B2).
        # Without the programmable shader only the plain one-stage MOV scale
        # remains: OP_SHADER, extra stages and DST reads are unsupported.
        if shader:
            shader_unsup = Constant(0, 1)
        else:
            shader_unsup = ((op == OP_SHADER) |
                            ((op == OP_SCALE_BLIT) &
                             ((shader_cfg[0:2] != 0) | uses_dst)))
        unsup_q = Signal(reset_less=True)
        self.sync += unsup_q.eq((op > OP_SCALE_BLIT) | shader_unsup)
        desc_bad = Signal(reset_less=True)
        desc_bad_flags = [Signal(reset_less=True) for _ in range(8)]
        desc_bad_terms = [Signal(reset_less=True) for _ in range(3)]
        f = desc_bad_flags
        self.sync += [
            f[0].eq((op > OP_SCALE_BLIT) | op_hi_bad | shader_unsup),
            f[1].eq(dim_bad),
            f[2].eq(dst_fmt_bad),
            f[3].eq((src_addr[0:5] != dst_addr[0:5]) |
                    (src_stride[0:5] != dst_stride[0:5])),
            f[4].eq((fmt == FMT_RGB888) | (blit_wb > 65535) | bad_blit_dst),
            f[5].eq(cfg_bad),
            f[6].eq(uses_src & src_fmt_bad),
            f[7].eq(op >= OP_SHADER),
            desc_bad_terms[0].eq(f[0] | f[1] | f[2]),
            desc_bad_terms[1].eq(((op == OP_COPY_AREA) & f[3]) |
                                 ((op == OP_IMAGE_BLIT) & f[4])),
            desc_bad_terms[2].eq(f[7] & (f[5] | f[6])),
            desc_bad.eq(reduce(or_, desc_bad_terms)),
        ]
        static_bad = (
            desc_bad |
            cmp_dst_stride |
            ((op == OP_COPY_AREA) & (
                cmp_src_stride |
                cmp_right_overlap |
                cur_unequal_stride
            )) |
            ((op == OP_IMAGE_BLIT) & cmp_blit_wb) |
            ((op >= OP_SHADER) & (
                dst_align_bad |
                (uses_src & (cmp_src_stride | src_align_bad)) |
                cur_bad_shader
            ))
        )
        static_bad_reg = Signal(reset_less=True)

        fsm.act('INIT2C',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(mem_overlap, cur_mem_overlap),
                NextValue(unequal_stride_overlap, cur_unequal_stride),
                NextValue(bad_shader_overlap, cur_bad_shader),
                NextValue(dir_down, dir_down_step),
                NextValue(neg_src_stride, -src_stride),
                NextValue(neg_dst_stride, -dst_stride),
                NextValue(static_bad_reg, static_bad),
                NextState('INIT3'))

        fsm.act('INIT3',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(delta_dst, Mux(dir_down, neg_dst_stride, dst_stride)),
                NextValue(delta_src, Mux(op == OP_IMAGE_BLIT, blit_wb,
                                         Mux(dir_down, neg_src_stride, src_stride))),
                If(static_bad_reg,
                   NextValue(err, Mux(unsup_q, ERR_UNSUPPORTED, ERR_PARAM)),
                   NextState('FINISH')
                ).Elif(scaled_src_oob,
                   NextValue(err, ERR_ADDR),
                   NextState('FINISH')
                ).Elif(dir_down,
                   NextState('C_DOWN_INIT')
                ).Else(
                   NextState('ROW_SETUP')))
        fsm.act('C_DOWN_INIT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(row_start, row_start_down),
                NextValue(src_row_start, src_row_start_down),
                NextValue(row, height - 1),
                NextState('ROW_SETUP'))
        bad_row_addr_reg = Signal(reset_less=True)
        fsm.act('ROW_SETUP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(bad_row_addr_reg,
                          (row_start > limit) |
                          ((op != OP_FILL_RECT) & ~scaled &
                           (src_row_start > src_limit))),
                NextValue(nxt_row_start_reg, row_start + delta_dst),
                NextValue(nxt_src_row_start_reg, src_row_start + delta_src),
                NextState('ROW_CHECK'))
        fsm.act('ROW_CHECK',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(fill_word, fill_word_comb),
                If(bad_row_addr_reg,
                    NextValue(err, ERR_ADDR), NextState('FINISH')
                ).Else(
                    NextState('ROW_PASCAL')
                ))
        self.sync += [
            row_step.eq(Mux(dir_down, row - 1, row + 1)),
            row_alu.eq(row[0:16]),
        ]
        op_is_copy_r = Signal(reset_less=True, name="g2d_op_copy_r")
        op_is_blit_r = Signal(reset_less=True, name="g2d_op_blit_r")
        op_is_shader_r = Signal(reset_less=True, name="g2d_op_shader_r")
        op_is_fill_r = Signal(reset_less=True, name="g2d_op_fill_r")
        for _sig in (op_is_copy_r, op_is_blit_r, op_is_shader_r, op_is_fill_r):
            _sig.attr.add(("syn_preserve", 1))
            _sig.attr.add(("syn_maxfan", 8))
        self.sync += [
            op_is_copy_r.eq(op == OP_COPY_AREA),
            op_is_blit_r.eq(op == OP_IMAGE_BLIT),
            op_is_shader_r.eq(op >= OP_SHADER),
            op_is_fill_r.eq(op == OP_FILL_RECT),
        ]

        pascal_ce_g = [Signal(reset=0, name=f"g2d_pascal_ce_g{k}") for k in range(4)]
        pascal_copy_ce = Signal(reset=0, name="g2d_pascal_copy_ce")
        pascal_blit_ce_a = Signal(reset=0, name="g2d_pascal_blit_ce_a")
        pascal_blit_ce_b = Signal(reset=0, name="g2d_pascal_blit_ce_b")
        pascal_shader_ce_a = Signal(reset=0, name="g2d_pascal_shader_ce_a")
        pascal_shader_ce_b = Signal(reset=0, name="g2d_pascal_shader_ce_b")
        for _sig in (*pascal_ce_g, pascal_copy_ce, pascal_blit_ce_a, pascal_blit_ce_b,
                     pascal_shader_ce_a, pascal_shader_ce_b):
            _sig.attr.add(("syn_preserve", 1))
        row_go = fsm.ongoing('ROW_CHECK') & ~bad_row_addr_reg
        self.sync += [
            *[ce.eq(row_go) for ce in pascal_ce_g],
            pascal_copy_ce.eq(row_go & op_is_copy_r),
            pascal_blit_ce_a.eq(row_go & op_is_blit_r),
            pascal_blit_ce_b.eq(row_go & op_is_blit_r),
            pascal_shader_ce_a.eq(row_go & op_is_shader_r),
            pascal_shader_ce_b.eq(row_go & op_is_shader_r),
            If(pascal_ce_g[0],
                beats.eq(beats_w_reg),
                beats_left.eq(beats_w_reg),
                is_last_beat.eq(beats_w_reg == 1),
                first_beat.eq(1),
            ),
            If(pascal_ce_g[1],
                beat_base.eq(row_start & ~Constant(31, 32)),
                beat_byte.eq(row_start & ~Constant(31, 32)),
            ),
            If(pascal_ce_g[2],
                first_mask.eq(first_mask_reg),
            ),
            If(pascal_ce_g[3],
                last_mask.eq(last_mask_reg),
            ),
            If(pascal_copy_ce,
                src_beat_base.eq(src_row_start & ~Constant(31, 32)),
                c_rd_base.eq(src_row_start & ~Constant(31, 32)),
            ),
            If(pascal_blit_ce_a,
                src_beat_base.eq(src_row_start & ~Constant(31, 32)),
                src_byte_off.eq(src_row_start[0:5]),
                bytes_in_beat.eq(32 - src_row_start[0:5]),
                bytes_in_beat_zero.eq(0),
                src_beat_loaded.eq(0),
            ),
            If(pascal_blit_ce_b,
                src_bytes_left.eq(blit_wb),
                src_bytes_left_zero.eq(blit_wb == 0),
                bit_buf.eq(0),
                bit_cnt.eq(Mux(fmt32, row_start[2:5], row_start[1:5])),
            ),
            If(pascal_shader_ce_a,
                tile_x.eq(0),
                rem_w.eq(width),
            ),
            If(pascal_shader_ce_b,
                u_first.eq(uv_start_u),
            ),
        ]

        fsm.act('ROW_PASCAL',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(op_is_copy_r, NextState('C_RPREP')),
                If(op_is_blit_r, NextState('B_FETCH')),
                If(op_is_shader_r, NextState('T_SETUP')),
                If(op_is_fill_r, NextState('PREP')))
        down = dir_down

        fsm.act('ROW_INC',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(row, row_step),
                NextValue(rows_left, rows_left_m1),
                NextValue(last_row, rows_left_eq2),
                NextValue(beat, 0),
                NextValue(row_start, nxt_row_start_reg),
                NextValue(src_row_start, nxt_src_row_start_reg),
                NextState('ROW_SETUP'))
        # V loads one cycle after INIT / ROW_INC from registered strobes, so
        # the 48-bit enable does not fan out from the FSM state. Nothing
        # reads V before T_SETUP, and the next ROW_INC is rows away.
        v_init_q = Signal(reset_less=True)
        v_inc_q = Signal(reset_less=True)
        self.sync += [
            v_init_q.eq(fsm.ongoing('INIT')),
            v_inc_q.eq(fsm.ongoing('ROW_INC')),
            If(v_init_q, v_acc.eq(uv_start_v))
            .Elif(v_inc_q, v_acc.eq(v_nxt)),
        ]

        # Existing OP fast paths
        fsm.act('PREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, beat_byte[5:31]),
                NextState('PREP_DATA'))
        fsm.act('PREP_DATA', NextState('SEND'))
        fsm.act('SEND',
                self.ui.cmd_en.eq(1), self.ui.wr_data_en.eq(1),
                self.ui.wr_data_end.eq(1),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ).Elif(self.ui.cmd_ready & self.ui.wr_data_rdy,
                    If(is_last_beat,
                        If(last_row, NextState('FINISH'))
                        .Else(NextState('ROW_INC')),
                    ).Else(NextState('PREP')),
                ))

        fsm.act('C_RPREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, rd_base[5:31]),
                NextState('C_RSEND'))
        fsm.act('C_RSEND',
                self.ui.cmd_en.eq(1), self.ui.wr_data_en.eq(0),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ).Elif(self.ui.cmd_ready,
                    NextState('C_RWAIT'),
                ))
        fsm.act('C_RWAIT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(rd_vld_fsm,
                    NextState('C_WPREP'),
                ).Elif(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ))
        fsm.act('C_WPREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, beat_byte[5:31]),
                NextState('C_WPREP_DATA'))
        fsm.act('C_WPREP_DATA', NextState('C_WSEND'))
        fsm.act('C_WSEND',
                self.ui.cmd_en.eq(1), self.ui.wr_data_en.eq(1),
                self.ui.wr_data_end.eq(1),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ).Elif(self.ui.cmd_ready & self.ui.wr_data_rdy,
                    If(is_last_beat,
                        If(last_row, NextState('FINISH'))
                        .Else(NextState('ROW_INC')),
                    ).Else(NextState('C_RPREP')),
                ))

        bit_enough = Mux(fmt32, bit_cnt[3] | bit_cnt[4], bit_cnt[4])
        fsm.act('B_FETCH',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(bit_enough | src_bytes_left_zero, NextState('B_EXP'))
                .Elif(bytes_in_beat_zero, NextState('B_NEXT_BEAT'))
                .Elif(~src_beat_loaded, NextState('B_RD_PREP'))
                .Else(NextValue(src_byte_q, src_byte),
                      NextState('B_ACCUM')))
        fsm.act('B_ACCUM',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(bit_buf,
                          bit_buf |
                              (Cat(Constant(0, 16), src_byte_q) >> bit_cnt)),
                NextValue(bit_cnt, bit_cnt + 8),
                NextValue(src_byte_off, src_byte_off + 1),
                NextValue(bytes_in_beat, bytes_in_beat - 1),
                NextValue(bytes_in_beat_zero, bytes_in_beat == 1),
                NextValue(b_byte_idx, b_byte_idx + 1),
                NextValue(src_bytes_left, src_bytes_left - 1),
                NextValue(src_bytes_left_zero, src_bytes_left == 1),
                NextState('B_FETCH'))
        fsm.act('B_NEXT_BEAT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(src_beat_base, src_beat_inc),
                NextValue(src_byte_off, 0), NextValue(bytes_in_beat, 32),
                NextValue(bytes_in_beat_zero, 0),
                NextValue(src_beat_loaded, 0),
                NextState('B_RD_PREP'))
        fsm.act('B_RD_PREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, rd_base[5:31]),
                NextState('B_RD_SEND'))
        fsm.act('B_RD_SEND',
                self.ui.cmd_en.eq(1), self.ui.wr_data_en.eq(0),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ).Elif(self.ui.cmd_ready,
                    NextState('B_RD_WAIT'),
                ))
        fsm.act('B_RD_WAIT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(rd_vld_fsm,
                    NextValue(b_byte_idx, src_byte_off[0:5]),
                    NextValue(src_beat_loaded, 1), NextState('B_FETCH'),
                ).Elif(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ))
        fsm.act('B_EXP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('B_PREP'))
        fsm.act('B_PREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, beat_byte[5:31]),
                NextState('B_PREP_DATA'))
        fsm.act('B_PREP_DATA', NextState('B_WSEND'))
        fsm.act('B_WSEND',
                self.ui.cmd_en.eq(1), self.ui.wr_data_en.eq(1),
                self.ui.wr_data_end.eq(1),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH'),
                ).Elif(self.ui.cmd_ready & self.ui.wr_data_rdy,
                    NextValue(bit_buf,
                              Mux(fmt32, bit_buf << 8, bit_buf << 16)),
                    NextValue(bit_cnt,
                              Mux(bit_cnt > blit_pix_per_beat,
                                  bit_cnt - blit_pix_per_beat, 0)),
                    If(is_last_beat,
                        If(last_row, NextState('FINISH'))
                        .Else(NextState('ROW_INC')),
                    ).Else(NextState('B_FETCH')),
                ))

        # The response watchdog counts in every send/wait state and clears
        # on a command handshake or anywhere else, so it needs no enable
        # built from the per-state transitions.
        elapsed_count = Signal()
        elapsed_clear = Signal()
        wr_send = Signal()
        for s in (elapsed_count, elapsed_clear):
            s.attr.add(("syn_keep", 1))
        self.comb += [
            wr_send.eq(fsm.ongoing('SEND') | fsm.ongoing('C_WSEND') |
                       fsm.ongoing('B_WSEND') | fsm.ongoing('T_WB_SEND')),
            elapsed_count.eq(is_rd_state | wr_send |
                fsm.ongoing('C_RWAIT') | fsm.ongoing('B_RD_WAIT') |
                fsm.ongoing('T_SRC_RWAIT') | fsm.ongoing('T_DST_RWAIT')),
            elapsed_clear.eq(~elapsed_count | (self.ui.cmd_ready &
                (is_rd_state | (wr_send & self.ui.wr_data_rdy)))),
        ]
        self.sync += If(elapsed_clear, elapsed.eq(0)).Else(elapsed.eq(elapsed + 1))

        # The three write-send states advance the beat counters identically.
        # One kept enable from registered terms stops synthesis from folding
        # it into the timeout and request-block enables.
        beat_advance = Signal()
        beat_advance.attr.add(("syn_keep", 1))
        self.comb += beat_advance.eq(
            (fsm.ongoing('SEND') | fsm.ongoing('C_WSEND') | fsm.ongoing('B_WSEND')) &
            ~elapsed_timeout & self.ui.cmd_ready & self.ui.wr_data_rdy & ~is_last_beat)
        self.sync += If(beat_advance,
            beat.eq(beat + 1),
            c_rd_base.eq(c_rd_base_inc),
            beats_left.eq(beats_left - 1),
            is_last_beat.eq(beats_left == 2),
            first_beat.eq(0),
            beat_byte.eq(nxt_beat_byte))

        # OP_SHADER Tile FSM
        tile_is_last = Signal(reset_less=True)
        calc_t_w = Signal(16)
        self.comb += [
            calc_t_w.eq(Mux(rem_w > w_step, w_step, rem_w)),
        ]
        cur_src_byte = Signal(32)
        cur_dst_byte = Signal(32)
        self.comb += [
            cur_src_byte.eq(src_row_start + (tile_x << src_bpp_shift)),
            cur_dst_byte.eq(row_start + (tile_x << dst_bpp_shift)),
        ]
        # tile_x and the row starts settle on the edge into T_SETUP and hold
        # until T_TILE_NEXT, so a free-running registered sum is valid from
        # T_SETUP2 on. This keeps the 32-bit adder off the FSM latch path.
        t_src_addr_reg = Signal(32, reset_less=True)
        t_dst_addr_reg = Signal(32, reset_less=True)
        self.sync += [
            t_src_addr_reg.eq(cur_src_byte),
            t_dst_addr_reg.eq(cur_dst_byte),
        ]

        # Settle time of the free-running tile geometry (tile_w -> span
        # check) and of the row address pipeline (load_y -> sc_src_addr).
        geo_wait = 11
        addr_wait = 6
        fsm.act('T_SETUP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(tile_w, calc_t_w[0:11]),
                NextValue(tile_is_last, rem_w <= w_step),
                NextValue(setup_wait, geo_wait),
                If(scaled,
                    NextState('T_SETUP_W')
                ).Else(
                    NextState('T_SETUP2')
                ))

        fsm.act('T_SETUP_W',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(setup_wait, setup_wait - 1),
                If(setup_wait == 0, NextState('T_SETUP_CHK')))

        # The step choice already bounds every tile's span; a tile whose
        # exact span still exceeds the line buffer falls back to one pixel,
        # whose span is at most 1 + BILINEAR_EN.
        fsm.act('T_SETUP_CHK',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(span_bad,
                    NextValue(tile_w, 1),
                    NextValue(tile_is_last, rem_w == 1),
                    NextValue(setup_wait, geo_wait),
                    NextState('T_SETUP_W')
                ).Else(
                    NextState('T_SETUP2')
                ))

        fsm.act('T_SETUP2',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(t_src_blk, t_src_addr_reg[5:31]),
                NextValue(t_src_off, t_src_addr_reg[0:5]),
                NextValue(t_dst_base_blk, t_dst_addr_reg[5:31]),
                NextValue(t_dst_blk, t_dst_addr_reg[5:31]),
                NextValue(t_dst_off, t_dst_addr_reg[0:5]),
                NextValue(t_src_is_first, 1),
                NextValue(t_dst_is_first, 1),
                NextValue(req_blk,
                          Mux(uses_src,
                              t_src_addr_reg[5:31], t_dst_addr_reg[5:31])),
                NextValue(lb_wr_ptr, 0),
                NextValue(lb_rem, tile_w),
                NextValue(lb_is_last_pix, tile_w == 1),
                If(scaled,
                    NextState('T_SC_ROW')
                ).Elif(uses_src,
                    NextState('T_SRC_START')
                ).Elif(uses_dst,
                    NextState('T_DST_START')
                ).Else(
                    NextState('T_COMP_START')
                ))

        # Scaled source rows: fetch y0 and (bilinear) y1 into their slots
        # unless the slot tag already covers this tile's [u_base, u_end].
        fsm.act('T_SC_ROW',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(setup_wait, addr_wait),
                If(~hit0,
                    NextValue(load_y, y0),
                    NextValue(load_slot, y0[0]),
                    NextState('T_SC_ADDR')
                ).Elif(need_y1 & ~hit1,
                    NextValue(load_y, y1),
                    NextValue(load_slot, y1[0]),
                    NextState('T_SC_ADDR')
                ).Elif(uses_dst,
                    NextState('T_DST_START')
                ).Else(
                    NextState('T_COMP_START')
                ))

        fsm.act('T_SC_ADDR',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(setup_wait, setup_wait - 1),
                If(setup_wait == 0, NextState('T_SC_ADDR2')))

        fsm.act('T_SC_ADDR2',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(t_src_blk, sc_src_addr[5:31]),
                NextValue(t_src_off, sc_src_addr[0:5]),
                NextValue(t_src_is_first, 1),
                NextValue(req_blk, sc_src_addr[5:31]),
                NextValue(lb_wr_ptr, 0),
                NextValue(lb_rem, src_span_px[0:11]),
                NextValue(lb_is_last_pix, span_is1),
                NextState('T_SRC_START'))

        # Tags change here; T_SC_TAG2 lets hit0/hit1 pick them up before
        # T_SC_ROW decides on the next row.
        fsm.act('T_SC_TAG',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                [If(load_slot == k,
                    NextValue(tag_valid[k], 1),
                    NextValue(tag_row[k], load_y),
                    NextValue(tag_ub[k], u_base),
                    NextValue(tag_ue[k], u_end))
                 for k in range(2)],
                NextState('T_SC_TAG2'))

        fsm.act('T_SC_TAG2',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('T_SC_ROW'))

        fsm.act('T_SRC_START',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('T_SRC_RREQ'))

        fsm.act('T_DST_START',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(lb_wr_ptr, 0),
                NextValue(lb_rem, tile_w),
                NextValue(lb_is_last_pix, tile_w == 1),
                NextValue(req_blk, t_dst_blk),
                NextState('T_DST_RREQ'))

        src_first_sub_q = Signal(5, reset_less=True)
        src_first_last_q = Signal(reset_less=True)
        self.sync += [
            src_first_sub_q.eq(t_src_off >> src_off_bpp_sh),
            src_first_last_q.eq(
                Mux(src_off_bpp_sh == 2, t_src_off[2:5] == 0b111,
                Mux(src_off_bpp_sh == 1, t_src_off[1:5] == 0b1111,
                    t_src_off[0:5] == 0b11111))),
        ]
        init_src_sub = Signal(5)
        self.comb += init_src_sub.eq(
            Mux(t_src_is_first, src_first_sub_q, 0))
        src_last_sub = Signal(6, reset_less=True)
        src_penult_sub = Signal(6, reset_less=True)
        src_sub_is_last = Signal(reset_less=True)
        self.sync += [
            src_last_sub.eq(
                Mux(src_bpp_shift == 2, 7, Mux(src_bpp_shift == 1, 15, 31))),
            src_penult_sub.eq(
                Mux(src_bpp_shift == 2, 6, Mux(src_bpp_shift == 1, 14, 30))),
        ]

        fsm.act('T_SRC_RREQ',
                self.ui.cmd_en.eq(1),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH')
                ).Elif(self.ui.cmd_ready,
                    NextValue(t_src_blk, t_src_blk + 1),
                    NextValue(sub_idx, init_src_sub),
                    NextValue(sub_idx_s32, init_src_sub[0:3]),
                    NextValue(sub_idx_s16, init_src_sub[0:4]),
                    NextValue(sub_idx_s8, init_src_sub[0:5]),
                    NextValue(src_sub_is_last, t_src_is_first & src_first_last_q),
                    NextValue(t_src_is_first, 0),
                    NextState('T_SRC_RWAIT')
                ))

        fsm.act('T_SRC_RWAIT',
                self.ui.cmd_en.eq(0),
                If(rd_vld_fsm,
                    NextState('T_SRC_UNPACK')
                ).Elif(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH')
                ))

        # Unpack logic for SRC
        src_p32 = Signal(32)
        src_p16 = Signal(16)
        src_argb = Signal(32)
        self.comb += [
            src_p32.eq(Array([tile_unpack_buf[i*32:(i+1)*32]
                           for i in range(8)])[sub_idx_s32]),
            src_p16.eq(Array([tile_unpack_buf[i*16:(i+1)*16]
                           for i in range(16)])[sub_idx_s16]),
            If((src_format == FMT_XRGB8888) | (src_format == FMT_ARGB8888),
                src_argb.eq(Cat(src_p32[0:24],
                                Mux(src_format == FMT_XRGB8888,
                                    Constant(0xFF, 8), src_p32[24:32])))
            ).Elif(src_format == FMT_RGB565,
                src_argb.eq(Cat(
                    Cat(src_p16[2:5], src_p16[0:5]),
                    Cat(src_p16[9:11], src_p16[5:11]),
                    Cat(src_p16[13:16], src_p16[11:16]),
                    Constant(0xFF, 8)
                ))
            ).Elif(src_format == FMT_XRGB1555,
                src_argb.eq(Cat(
                    Cat(src_p16[2:5], src_p16[0:5]),
                    Cat(src_p16[7:10], src_p16[5:10]),
                    Cat(src_p16[12:15], src_p16[10:15]),
                    Constant(0xFF, 8)
                ))
            ).Elif(src_format == FMT_ARGB1555,
                src_argb.eq(Cat(
                    Cat(src_p16[2:5], src_p16[0:5]),
                    Cat(src_p16[7:10], src_p16[5:10]),
                    Cat(src_p16[12:15], src_p16[10:15]),
                    Mux(src_p16[15], Constant(0xFF, 8), Constant(0, 8))
                ))
            ).Else(
                src_argb.eq(Cat(src_p32[0:24], Constant(0xFF, 8)))
            )
        ]

        # SRC line-buffer writes trail T_SRC_UNPACK by two cycles: one for
        # the PAL_RAM read and one to register its output before the LB.
        src_wr_req = Signal()
        src_p8 = Signal(8)
        s1_vld = Signal(reset_less=True)
        s1_ptr = Signal(11, reset_less=True)
        s1_dat = Signal(32, reset_less=True)
        s1_pal = Signal(reset_less=True)
        s1_slot = Signal(reset_less=True)
        s2_vld = Signal(reset_less=True)
        s2_ptr = Signal(11, reset_less=True)
        s2_dat = Signal(32, reset_less=True)
        s2_slot = Signal(reset_less=True)
        self.comb += [
            src_p8.eq(Array([tile_unpack_buf[i*8:(i+1)*8]
                             for i in range(32)])[sub_idx_s8]),
            pal_port.adr.eq(src_p8),
        ]
        for k in range(2):
            for b in range(2):
                self.comb += [
                    src_lb_w[k][b].we.eq(s2_vld & (s2_slot == k) & (s2_ptr[0] == b)),
                    src_lb_w[k][b].adr.eq(s2_ptr >> 1),
                    src_lb_w[k][b].dat_w.eq(s2_dat),
                ]
        self.sync += [
            s1_vld.eq(src_wr_req),
            s1_ptr.eq(lb_wr_ptr),
            s1_dat.eq(src_argb),
            s1_pal.eq(src_format == FMT_INDEX8),
            s1_slot.eq(scaled & load_slot),
            s2_vld.eq(s1_vld),
            s2_ptr.eq(s1_ptr),
            s2_dat.eq(Mux(s1_pal, pal_port.dat_r, s1_dat)),
            s2_slot.eq(s1_slot),
        ]

        fsm.act('T_SRC_UNPACK',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                src_wr_req.eq(1),
                If(lb_is_last_pix,
                    NextValue(lb_wr_ptr, 0),
                    NextValue(lb_rem, tile_w),
                    NextValue(lb_is_last_pix, tile_w == 1),
                    If(scaled,
                        NextState('T_SC_TAG')
                    ).Elif(uses_dst,
                        NextState('T_DST_START')
                    ).Else(NextState('T_SRC_DRAIN'))
                ).Else(
                    NextValue(lb_wr_ptr, lb_wr_ptr + 1),
                    NextValue(lb_rem, lb_rem - 1),
                    NextValue(sub_idx, sub_idx + 1),
                    NextValue(sub_idx_s32, sub_idx_s32 + 1),
                    NextValue(sub_idx_s16, sub_idx_s16 + 1),
                    NextValue(sub_idx_s8, sub_idx_s8 + 1),
                    NextValue(src_sub_is_last, sub_idx == src_penult_sub),
                    NextValue(lb_is_last_pix, lb_rem == 2),
                    If(src_sub_is_last,
                        NextValue(req_blk, t_src_blk),
                        NextState('T_SRC_RREQ')
                    )
                ))

        # Lets the last trailing SRC LB write land before compute reads it.
        fsm.act('T_SRC_DRAIN',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('T_COMP_START'))

        dst_first_sub_q = Signal(5, reset_less=True)
        dst_first_last_q = Signal(reset_less=True)
        self.sync += [
            dst_first_sub_q.eq(t_dst_off >> dst_off_bpp_sh),
            dst_first_last_q.eq(
                Mux(dst_off_bpp_sh == 2, t_dst_off[2:5] == 0b111,
                Mux(dst_off_bpp_sh == 1, t_dst_off[1:5] == 0b1111,
                    t_dst_off[0:5] == 0b11111))),
        ]
        init_dst_sub = Signal(5)
        self.comb += init_dst_sub.eq(
            Mux(t_dst_is_first, dst_first_sub_q, 0))
        dst_last_sub = Signal(6, reset_less=True)
        dst_penult_sub = Signal(6, reset_less=True)
        dst_sub_is_last = Signal(reset_less=True)
        self.sync += [
            dst_last_sub.eq(
                Mux(dst_bpp_shift == 2, 7, Mux(dst_bpp_shift == 1, 15, 31))),
            dst_penult_sub.eq(
                Mux(dst_bpp_shift == 2, 6, Mux(dst_bpp_shift == 1, 14, 30))),
        ]

        # DST prefetch
        fsm.act('T_DST_RREQ',
                self.ui.cmd_en.eq(1),
                If(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH')
                ).Elif(self.ui.cmd_ready,
                    NextValue(t_dst_blk, t_dst_blk_p1),
                    NextValue(sub_idx, init_dst_sub),
                    NextValue(sub_idx_d32, init_dst_sub[0:3]),
                    NextValue(sub_idx_d16, init_dst_sub[0:4]),
                    NextValue(dst_sub_is_last, t_dst_is_first & dst_first_last_q),
                    NextValue(t_dst_is_first, 0),
                    NextState('T_DST_RWAIT')
                ))

        fsm.act('T_DST_RWAIT',
                self.ui.cmd_en.eq(0),
                If(rd_vld_fsm,
                    NextState('T_DST_UNPACK')
                ).Elif(elapsed_timeout,
                    NextValue(err, ERR_TIMEOUT), NextState('FINISH')
                ))

        dst_p32 = Signal(32)
        dst_p16 = Signal(16)
        dst_argb = Signal(32)
        self.comb += [
            dst_p32.eq(Array([tile_unpack_buf[i*32:(i+1)*32]
                           for i in range(8)])[sub_idx_d32]),
            dst_p16.eq(Array([tile_unpack_buf[i*16:(i+1)*16]
                           for i in range(16)])[sub_idx_d16]),
            If((dst_format == FMT_XRGB8888) | (dst_format == FMT_ARGB8888),
                dst_argb.eq(Cat(dst_p32[0:24],
                                Mux(dst_format == FMT_XRGB8888,
                                    Constant(0xFF, 8), dst_p32[24:32])))
            ).Elif(dst_format == FMT_RGB565,
                dst_argb.eq(Cat(
                    Cat(dst_p16[2:5], dst_p16[0:5]),
                    Cat(dst_p16[9:11], dst_p16[5:11]),
                    Cat(dst_p16[13:16], dst_p16[11:16]),
                    Constant(0xFF, 8)
                ))
            ).Elif(dst_format == FMT_XRGB1555,
                dst_argb.eq(Cat(
                    Cat(dst_p16[2:5], dst_p16[0:5]),
                    Cat(dst_p16[7:10], dst_p16[5:10]),
                    Cat(dst_p16[12:15], dst_p16[10:15]),
                    Constant(0xFF, 8)
                ))
            ).Elif(dst_format == FMT_ARGB1555,
                dst_argb.eq(Cat(
                    Cat(dst_p16[2:5], dst_p16[0:5]),
                    Cat(dst_p16[7:10], dst_p16[5:10]),
                    Cat(dst_p16[12:15], dst_p16[10:15]),
                    Mux(dst_p16[15], Constant(0xFF, 8), Constant(0, 8))
                ))
            ).Else(
                dst_argb.eq(Cat(dst_p32[0:24], Constant(0xFF, 8)))
            )
        ]

        # DST line-buffer writes trail T_DST_UNPACK by one cycle; compute
        # reads DST_LB no earlier than T_COMP_STREAM, after the last write.
        dst_wr_req = Signal()
        d1_vld = Signal(reset_less=True)
        d1_ptr = Signal(11, reset_less=True)
        d1_dat = Signal(32, reset_less=True)
        self.sync += [
            d1_vld.eq(dst_wr_req),
            d1_ptr.eq(lb_wr_ptr),
            d1_dat.eq(dst_argb),
        ]
        self.comb += [
            self.dst_lb_w.we.eq(d1_vld),
            self.dst_lb_w.adr.eq(d1_ptr),
            self.dst_lb_w.dat_w.eq(d1_dat),
        ]

        fsm.act('T_DST_UNPACK',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                dst_wr_req.eq(1),
                If(lb_is_last_pix,
                    NextValue(lb_wr_ptr, 0),
                    NextState('T_COMP_START')
                ).Else(
                    NextValue(lb_wr_ptr, lb_wr_ptr + 1),
                    NextValue(lb_rem, lb_rem - 1),
                    NextValue(sub_idx, sub_idx + 1),
                    NextValue(sub_idx_d32, sub_idx_d32 + 1),
                    NextValue(sub_idx_d16, sub_idx_d16 + 1),
                    NextValue(dst_sub_is_last, sub_idx == dst_penult_sub),
                    NextValue(lb_is_last_pix, lb_rem == 2),
                    If(dst_sub_is_last,
                        NextValue(req_blk, t_dst_blk),
                        NextState('T_DST_RREQ')
                    )
                ))

        # Streaming compute
        comp_active = Signal(reset_less=True)
        comp_out_last = Signal(reset_less=True)
        out_r0_sat = [Signal(8) for _ in range(4)]
        for c in range(4):
            r0 = alu.r_out[0][c]
            self.comb += out_r0_sat[c].eq(
                Mux(r0 < 0, 0, Mux(r0 > 255, 255, r0[0:8])))

        self.comb += [
            alu.stage_next.eq(
                Mux(fsm.ongoing("T_COMP_START"), 0,
                Mux(alu_sub == 5, Mux(alu_stage >= last_stage, 0, alu_stage + 1), alu_stage))
            ),
            alu.next_in_ce.eq(
                fsm.ongoing("T_COMP_START") |
                ((alu_sub == 5) & (alu_stage >= last_stage))
            ),
        ]
        self.sync += [
            If(fsm.ongoing("T_COMP_START"),
                alu_sub.eq(0),
                alu_stage.eq(0),
                pipe_ce.eq(1),
                *[s.eq(1) for s in alu_in_ce],
                bil_pipe_ce_top.eq(1),
                *[s.eq(1) for s in bil_pipe_ce_ch],
            ).Elif(alu_sub == 5,
                alu_sub.eq(0),
                alu_stage.eq(Mux(alu_stage >= last_stage, 0, alu_stage + 1)),
                pipe_ce.eq(alu_stage >= last_stage),
                *[s.eq(alu_stage >= last_stage) for s in alu_in_ce],
                bil_pipe_ce_top.eq(alu_stage >= last_stage),
                *[s.eq(alu_stage >= last_stage) for s in bil_pipe_ce_ch],
            ).Else(
                alu_sub.eq(alu_sub + 1),
                pipe_ce.eq(0),
                *[s.eq(0) for s in alu_in_ce],
                bil_pipe_ce_top.eq(0),
                *[s.eq(0) for s in bil_pipe_ce_ch],
            )
        ]

        # Dedicated 3-stage II=1 Frag3DMod datapath (shares BilinearFilter only).
        # Store 72-bit (x, y, z, rgba) 6-cycle sideband in a block-RAM FIFO.
        f3d_vld_pipe = Signal(Frag3DPort.LATENCY)
        self.sync += If(f3d_ce,
            f3d_vld_pipe.eq(Cat(frag3d.active & frag3d.valid & frag3d.ready,
                                f3d_vld_pipe[0:Frag3DPort.LATENCY - 1]))
        )
        f3d_sb6_mem = Memory(72, 16, name="f3d_sb6_mem")
        f3d_sb6_w = f3d_sb6_mem.get_port(write_capable=True, clock_domain="ddr")
        f3d_sb6_r = f3d_sb6_mem.get_port(has_re=True, clock_domain="ddr")
        self.specials += [f3d_sb6_mem, f3d_sb6_w, f3d_sb6_r]
        f3d_sb6_wp = Signal(4)
        f3d_sb6_rp = Signal(4)
        self.comb += [
            f3d_sb6_w.adr.eq(f3d_sb6_wp),
            f3d_sb6_w.we.eq(f3d_ce),
            f3d_sb6_w.dat_w.eq(Cat(frag3d.x[0:12], frag3d.y[0:12],
                                   frag3d.z_new, frag3d.rgba)),
            f3d_sb6_rp.eq(f3d_sb6_wp - (BilinearFilter.LATENCY - 1)),
            f3d_sb6_r.adr.eq(f3d_sb6_rp),
            f3d_sb6_r.re.eq(f3d_ce),
        ]
        self.sync += If(f3d_ce, f3d_sb6_wp.eq(f3d_sb6_wp + 1))
        f3d_flags_out = delayed_3d(
            Cat(frag3d.z_pass, frag3d.tex_en, frag3d.bounds_discard),
            BilinearFilter.LATENCY,
        )
        sb6_x = f3d_sb6_r.dat_r[0:12]
        sb6_y = f3d_sb6_r.dat_r[12:24]
        sb6_z = f3d_sb6_r.dat_r[24:40]
        sb6_rgba = f3d_sb6_r.dat_r[40:72]
        sb6_zp = f3d_flags_out[0]
        sb6_tex_en = f3d_flags_out[1]
        sb6_bd = f3d_flags_out[2]

        # M0 -> M1 -> M2 (3-stage II=1 texture * vertex modulation + address calc)
        f3d_m0_tex = Signal(32, reset_less=True)
        f3d_m0_vert = Signal(32, reset_less=True)
        f3d_m0_x = Signal(12, reset_less=True)
        f3d_m0_y = Signal(12, reset_less=True)
        f3d_m0_z = Signal(16, reset_less=True)
        f3d_m0_zp = Signal(reset_less=True)
        f3d_m0_bd = Signal(reset_less=True)
        f3d_m0_ymul = Signal(28, reset_less=True)

        f3d_m1_prod = [Signal(16, reset_less=True) for _ in range(4)]
        f3d_m1_x = Signal(12, reset_less=True)
        f3d_m1_y = Signal(12, reset_less=True)
        f3d_m1_z = Signal(16, reset_less=True)
        f3d_m1_zp = Signal(reset_less=True)
        f3d_m1_bd = Signal(reset_less=True)
        f3d_m1_row_addr = Signal(32, reset_less=True)
        f3d_m1_x_off = Signal(16, reset_less=True)

        f3d_m2_rgba = Signal(32, reset_less=True)
        f3d_m2_x = Signal(12, reset_less=True)
        f3d_m2_y = Signal(12, reset_less=True)
        f3d_m2_z = Signal(16, reset_less=True)
        f3d_m2_zp = Signal(reset_less=True)
        f3d_m2_bd = Signal(reset_less=True)
        f3d_m2_addr = Signal(32, reset_less=True)

        # Local CE-free target copies keep external FSM-CE control off DSP input registers.
        f3d_fb_addr_r = Signal(32, reset_less=True)
        f3d_fb_stride_r = Signal(16, reset_less=True)
        f3d_fb_fmt_r = Signal(2, reset_less=True)
        self.sync += [
            f3d_fb_addr_r.eq(frag3d.fb_addr),
            f3d_fb_stride_r.eq(frag3d.fb_stride_bytes),
            f3d_fb_fmt_r.eq(frag3d.fb_fmt),
        ]

        self.sync += If(f3d_ce_b,
            f3d_m0_tex.eq(Mux(sb6_tex_en, bilinear.out, 0xFFFFFFFF)),
            f3d_m0_vert.eq(sb6_rgba),
            f3d_m0_x.eq(sb6_x),
            f3d_m0_y.eq(sb6_y),
            f3d_m0_z.eq(sb6_z),
            f3d_m0_zp.eq(sb6_zp),
            f3d_m0_bd.eq(sb6_bd),
            f3d_m0_ymul.eq(sb6_y * f3d_fb_stride_r),

            *[f3d_m1_prod[c].eq(
                f3d_m0_tex[8 * c:8 * (c + 1)] * f3d_m0_vert[8 * c:8 * (c + 1)] + 128
            ) for c in range(4)],
            f3d_m1_x.eq(f3d_m0_x),
            f3d_m1_y.eq(f3d_m0_y),
            f3d_m1_z.eq(f3d_m0_z),
            f3d_m1_zp.eq(f3d_m0_zp),
            f3d_m1_bd.eq(f3d_m0_bd),
            f3d_m1_row_addr.eq(f3d_fb_addr_r + f3d_m0_ymul),
            f3d_m1_x_off.eq(Mux(f3d_fb_fmt_r == 1, f3d_m0_x << 2, f3d_m0_x << 1)),

            *[f3d_m2_rgba[8 * c:8 * (c + 1)].eq(
                (f3d_m1_prod[c] + (f3d_m1_prod[c] >> 8)) >> 8
            ) for c in range(4)],
            f3d_m2_x.eq(f3d_m1_x),
            f3d_m2_y.eq(f3d_m1_y),
            f3d_m2_z.eq(f3d_m1_z),
            f3d_m2_zp.eq(f3d_m1_zp),
            f3d_m2_bd.eq(f3d_m1_bd),
            f3d_m2_addr.eq(f3d_m1_row_addr + f3d_m1_x_off),
        )

        self.comb += [
            frag3d.ready.eq(~busy_f3d_ext & ~frag3d.stall_in),
            *[frag3d.ready_g[k].eq(~busy_f3d_g[k] & ~frag3d.stall_in_g[k]) for k in range(7)],
            frag3d.pipe_busy.eq((comp_pipe_vld != 0) | (f3d_vld_pipe != 0)),
            frag3d.out_valid.eq(f3d_vld_pipe[Frag3DPort.LATENCY - 1] & f3d_ce),
            frag3d.out_rgba.eq(f3d_m2_rgba),
            frag3d.out_x.eq(f3d_m2_x),
            frag3d.out_y.eq(f3d_m2_y),
            frag3d.out_z.eq(f3d_m2_z),
            frag3d.out_z_pass.eq(f3d_m2_zp),
            frag3d.out_bounds_discard.eq(f3d_m2_bd),
            frag3d.out_shader_discard.eq(0),
            frag3d.out_frag_kill.eq((~frag3d.out_z_pass) | frag3d.out_bounds_discard),
            frag3d.out_we_color.eq(frag3d.out_valid & ~frag3d.out_frag_kill),
            frag3d.out_we_z.eq(frag3d.out_valid & ~frag3d.out_frag_kill),
            frag3d.out_px_blk.eq(f3d_m2_addr[5:31]),
            frag3d.out_px_lane.eq(f3d_m2_addr[1:5]),
        ]
        fsm.act('T_COMP_START',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(comp_idx, 0),
                NextValue(comp_out_idx, 0),
                NextValue(comp_pipe_vld, 0),
                NextValue(comp_active, 1),
                NextValue(comp_rem, tile_w),
                NextValue(comp_out_rem, tile_w),
                NextValue(comp_out_last, tile_w == 1),
                NextValue(u_acc, u_first[0:16]),
                NextState('T_COMP_STREAM'))

        pipe_top = len(comp_pipe_vld) - 1
        # OUT_LB writes are registered one cycle so the pipeline-valid and
        # stall terms do not reach the BSRAM write strobe directly.
        lb_we_q = Signal(reset=0)
        lb_adr_q = Signal(len(self.out_lb_w.adr), reset_less=True)
        lb_dat_q = Signal(33, reset_less=True)
        lb_we_d = Signal()
        self.sync += [
            lb_we_q.eq(lb_we_d),
            lb_adr_q.eq(comp_out_idx),
            lb_dat_q.eq(Cat(*out_r0_sat, alu.discard_out)),
        ]
        self.comb += [
            self.out_lb_w.we.eq(lb_we_q),
            self.out_lb_w.adr.eq(lb_adr_q),
            self.out_lb_w.dat_w.eq(lb_dat_q),
        ]
        fsm.act('T_COMP_STREAM',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                If(pipe_ce,
                    If(comp_active,
                        NextValue(comp_idx, comp_idx + 1),
                        NextValue(comp_rem, comp_rem - 1),
                        NextValue(u_acc, u_acc + du[0:27]),
                        NextValue(comp_pipe_vld,
                                  Cat(Constant(1, 1), comp_pipe_vld[0:pipe_top])),
                        If(comp_rem == 1,
                            NextValue(comp_active, 0)
                        )
                    ).Else(
                        NextValue(comp_pipe_vld,
                                  Cat(Constant(0, 1), comp_pipe_vld[0:pipe_top])),
                    ),

                    If(comp_pipe_vld[pipe_top],
                        lb_we_d.eq(1),
                        NextValue(comp_out_idx, comp_out_idx + 1),
                        NextValue(comp_out_rem, comp_out_rem - 1),
                        NextValue(comp_out_last, comp_out_rem == 2),
                        If(comp_out_last,
                            NextState('T_COMP_DRAIN')
                        )
                    )
                ))

        # The last registered OUT_LB write lands here, before T_WB_SETUP
        # reads address 0.
        fsm.act('T_COMP_DRAIN',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('T_WB_SETUP'))

        # Writeback phase
        bayer_matrix = [
            0, 8, 2, 10,
            12, 4, 14, 6,
            3, 11, 1, 9,
            15, 7, 13, 5,
        ]
        wb_x = Signal(16)
        wb_thresh = Signal(4)
        # OUT_LB data must be valid in T_WB_READ so the packed pixel can be
        # registered before T_WB_PACK; present wb_idx's next value early.
        wb_idx_p1 = Signal(11, reset_less=True)
        self.comb += [
            wb_x.eq(tile_x + wb_idx),
            wb_thresh.eq(
                Array([Constant(v, 4) for v in bayer_matrix])[
                    Cat(wb_x[0:2], row_alu[0:2])]),
            If(fsm.ongoing('T_WB_SETUP'),
                self.out_lb_r.adr.eq(0)
            ).Elif(fsm.ongoing('T_WB_PACK'),
                self.out_lb_r.adr.eq(wb_idx_p1)
            ).Else(
                self.out_lb_r.adr.eq(wb_idx)
            ),
        ]

        fsm.act('T_WB_SETUP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(wb_idx, 0),
                NextValue(wb_idx_p1, 1),
                NextValue(wb_rem, tile_w),
                NextValue(tile_wb_done, 0),
                NextValue(byte_slot, t_dst_off),
                NextValue(cur_wb_blk, t_dst_base_blk),
                NextValue(nxt_cur_wb_blk, t_dst_base_blk_p1),
                NextValue(req_blk, t_dst_base_blk),
                NextValue(wb_is_last_pix, tile_w == 1),
                NextState('T_WB_READ'))

        # Pixel dither and pack
        out_b = Signal(8)
        out_g = Signal(8)
        out_r = Signal(8)
        out_a = Signal(8)
        out_disc = Signal()
        self.comb += [
            out_b.eq(self.out_lb_r.dat_r[0:8]),
            out_g.eq(self.out_lb_r.dat_r[8:16]),
            out_r.eq(self.out_lb_r.dat_r[16:24]),
            out_a.eq(self.out_lb_r.dat_r[24:32]),
            out_disc.eq(self.out_lb_r.dat_r[32]),
        ]

        dith_g_off = Signal(4)
        # Saturate on the carry of one 9-bit sum rather than a second compare.
        sum_r = Signal(9)
        sum_g = Signal(9)
        sum_b = Signal(9)
        self.comb += [
            dith_g_off.eq(Mux(dst_format == FMT_RGB565,
                              wb_thresh >> 2, wb_thresh >> 1)),
            sum_r.eq(out_r + (wb_thresh >> 1)),
            sum_g.eq(out_g + dith_g_off),
            sum_b.eq(out_b + (wb_thresh >> 1)),
        ]

        # Only the 16-bit formats are dithered. The channels are registered
        # straight after OUT_LB in T_WB_READ; T_WB_PACK packs them under the
        # static format select.
        dith16 = Signal(reset_less=True)
        ch_r = Signal(8, reset_less=True)
        ch_g = Signal(8, reset_less=True)
        ch_b = Signal(8, reset_less=True)
        ch_a = Signal(8, reset_less=True)
        out_disc_q = Signal(reset_less=True)
        self.sync += [
            dith16.eq(dither_en & ((dst_format == FMT_RGB565) |
                                   (dst_format == FMT_XRGB1555) |
                                   (dst_format == FMT_ARGB1555))),
            ch_r.eq(Mux(dith16, Mux(sum_r[8], 255, sum_r[0:8]), out_r)),
            ch_g.eq(Mux(dith16, Mux(sum_g[8], 255, sum_g[0:8]), out_g)),
            ch_b.eq(Mux(dith16, Mux(sum_b[8], 255, sum_b[0:8]), out_b)),
            ch_a.eq(out_a),
            out_disc_q.eq(out_disc),
        ]

        packed_pix = Signal(32)
        pix_bytes = Signal(4)
        self.comb += [
            If(dst_format == FMT_RGB565,
                packed_pix.eq(Cat(ch_b[3:8], ch_g[2:8], ch_r[3:8])),
                pix_bytes.eq(2)
            ).Elif(dst_format == FMT_XRGB1555,
                packed_pix.eq(
                    Cat(ch_b[3:8], ch_g[3:8], ch_r[3:8], Constant(1, 1))),
                pix_bytes.eq(2)
            ).Elif(dst_format == FMT_ARGB1555,
                packed_pix.eq(
                    Cat(ch_b[3:8], ch_g[3:8], ch_r[3:8], ch_a[7])),
                pix_bytes.eq(2)
            ).Elif(dst_format == FMT_ARGB8888,
                packed_pix.eq(Cat(ch_b, ch_g, ch_r, ch_a)),
                pix_bytes.eq(4)
            ).Else(
                packed_pix.eq(Cat(ch_b, ch_g, ch_r, Constant(0xFF, 8))),
                pix_bytes.eq(4)
            )
        ]

        fsm.act('T_WB_READ',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextState('T_WB_PACK'))

        # Explicit 16-halfword update of out_data/out_mask outside ExplicitOneHotFSM
        # so zero slice NextValues exist inside fsm.act().
        ld_out_fill = Signal()
        ld_out_copy = Signal()
        ld_out_blit = Signal()
        clr_out_mask = Signal()
        pack_out_en = Signal()
        out_mask_zero = Signal(reset_less=True)
        self.sync += out_mask_zero.eq(out_mask == 0)
        self.comb += [
            ld_out_fill.eq(fsm.ongoing('PREP')),
            ld_out_copy.eq(fsm.ongoing('C_WPREP')),
            ld_out_blit.eq(fsm.ongoing('B_PREP')),
            clr_out_mask.eq(
                fsm.ongoing('T_WB_SETUP') |
                (fsm.ongoing('T_WB_SEND') &
                 (out_mask_zero | (self.ui.cmd_ready & self.ui.wr_data_rdy)))
            ),
            pack_out_en.eq(fsm.ongoing('T_WB_PACK')),
        ]
        for h in range(16):
            hw_sl = slice(16 * h, 16 * (h + 1))
            mk_sl = slice(2 * h, 2 * (h + 1))
            hit_lo16 = byte_slot == (2 * h)
            if h & 1:
                hit_hi32 = (dst_bpp_shift == 2) & (byte_slot == 2 * (h - 1))
                pack_hit = hit_lo16 | hit_hi32
                pack_word = Mux(hit_hi32, packed_pix[16:32], packed_pix[0:16])
            else:
                pack_hit = hit_lo16
                pack_word = packed_pix[0:16]
            write_word = Signal(16, reset_less=True)
            write_enable = Signal()
            self.sync += [
                write_enable.eq(ld_out_fill | ld_out_copy | ld_out_blit |
                                (pack_out_en & pack_hit)),
                write_word.eq(Mux(ld_out_fill, fill_pattern[hw_sl],
                                  Mux(ld_out_copy, beat_buf[hw_sl],
                                      Mux(ld_out_blit, blit_exp_reg[hw_sl], pack_word)))),
                If(write_enable, out_data[hw_sl].eq(write_word)),
                If(ld_out_fill,
                    out_mask[mk_sl].eq(beat_mask[mk_sl]),
                ).Elif(ld_out_copy,
                    out_mask[mk_sl].eq(beat_mask[mk_sl]),
                ).Elif(ld_out_blit,
                    out_mask[mk_sl].eq(beat_mask[mk_sl]),
                ).Else(
                    If(clr_out_mask,
                        out_mask[mk_sl].eq(0),
                    ).Elif(pack_out_en & pack_hit & ~out_disc_q,
                        out_mask[mk_sl].eq(0x3),
                    ),
                ),
            ]

        fsm.act('T_WB_PACK',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(byte_slot, byte_slot + pix_bytes),
                NextValue(wb_idx, wb_idx + 1),
                NextValue(wb_idx_p1, wb_idx_p1 + 1),
                NextValue(wb_rem, wb_rem - 1),
                NextValue(wb_is_last_pix, wb_rem == 2),
                NextValue(tile_wb_done, wb_is_last_pix),
                If(byte_full | wb_is_last_pix,
                    NextState('T_WB_PREP')
                ).Else(
                    NextState('T_WB_READ')
                ))

        fsm.act('T_WB_PREP',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(req_blk, cur_wb_blk),
                NextValue(nxt_cur_wb_blk, cur_wb_blk + 1),
                NextState('T_WB_SEND'))

        fsm.act('T_WB_SEND',
                If(out_mask_zero,
                    NextValue(cur_wb_blk, nxt_cur_wb_blk),
                    NextValue(byte_slot, 0),
                    If(tile_wb_done,
                        NextState('T_TILE_NEXT')
                    ).Else(
                        NextState('T_WB_READ')
                    )
                ).Else(
                    self.ui.cmd_en.eq(1),
                    self.ui.wr_data_en.eq(1),
                    self.ui.wr_data_end.eq(1),
                    If(elapsed_timeout,
                        NextValue(err, ERR_TIMEOUT), NextState('FINISH')
                    ).Elif(self.ui.cmd_ready & self.ui.wr_data_rdy,
                        NextValue(cur_wb_blk, nxt_cur_wb_blk),
                        NextValue(byte_slot, 0),
                        If(tile_wb_done,
                            NextState('T_TILE_NEXT')
                        ).Else(
                            NextState('T_WB_READ')
                        )
                    )
                ))

        fsm.act('T_TILE_NEXT',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(tile_x, tile_x + tile_w),
                NextValue(rem_w, rem_w - tile_w),
                NextValue(u_first, u_next),
                If(tile_is_last,
                    If(last_row, NextState('FINISH'))
                    .Else(NextState('ROW_INC'))
                ).Else(
                    NextState('T_SETUP')
                ))

        fsm.act('FINISH',
                self.ui.cmd_en.eq(0), self.ui.wr_data_en.eq(0),
                NextValue(self.busy, 0),
                NextValue(busy_f3d_local, 0),
                NextValue(busy_f3d_local_b, 0),
                NextValue(busy_f3d_ext, 0),
                *[NextValue(b, 0) for b in busy_f3d_g],
                NextValue(self.done_err, err), NextValue(self.ack, ~self.ack),
                NextState('IDLE'))


class Gfx2D(LiteXModule):
    def __init__(self, ddr_size=1 << 30, shader=True, perf=True):
        self.off = Signal(12)
        self.write = Signal()
        self.wdata = Signal(32)
        self.commit = Signal()
        self.selected = Signal()
        self.rdata = Signal(32)
        self.ok = Signal()
        self.irq = Signal()
        self.ui = DDR3UI()

        reg = amap.GFX2D_REGS
        desc = {}
        for name in DESC_NAMES:
            desc[name] = Signal(32)
            setattr(self, name.lower(), desc[name])
        self.busy = Signal()
        self.done = Signal()
        self.error = Signal()
        self.last_error = Signal(32)
        self.commands = Signal(32)
        self.errors = Signal(32)
        self.irq_pending = Signal()
        self.irq_enable = Signal()

        # PAL_RAM expands INDEX8 sources; LUT_RAM is one 256x8 table per
        # channel (0=.b .. 3=.a) so Stage 2 can look up 4 indices per cycle.
        self.pal_ram = pal_ram = Memory(32, 256, name="gfx2d_pal_ram")
        self.pal_w = pal_w = pal_ram.get_port(write_capable=True, clock_domain="sys")
        self.pal_r = pal_r = pal_ram.get_port(clock_domain="ddr")
        self.specials += pal_ram, pal_w, pal_r
        self.lut_rams = []
        lut_ws, lut_rs = [], []
        for c in range(4):
            lut_ram = Memory(8, 256, name="gfx2d_lut_ram%d" % c)
            lut_w = lut_ram.get_port(write_capable=True, clock_domain="sys")
            lut_r = lut_ram.get_port(clock_domain="ddr")
            self.specials += lut_ram, lut_w, lut_r
            self.lut_rams.append(lut_ram)
            lut_ws.append(lut_w)
            lut_rs.append(lut_r)

        self.engine = engine = ClockDomainsRenamer('ddr')(
            Gfx2DEngine(pal_r, lut_rs, ddr_size=ddr_size, ext_rd_valid=True,
                        shader=shader)
        )
        for i, name in enumerate(DESC_NAMES):
            self.comb += engine.desc[i].eq(desc[name])
        # The arbiter qualifies rd_data_valid with its ownership state; one
        # register keeps that cone off the 256-bit beat capture enables.
        rd_data_q = Signal(256, reset_less=True)
        rd_valid_q = Signal()
        rd_valid_q.attr.add(("syn_maxfan", 32))
        rd_valid_copy = Signal(reset=0, name="g2d_rd_vld_copy")
        rd_valid_blit = Signal(reset=0, name="g2d_rd_vld_blit")
        rd_valid_src_upk = Signal(reset=0, name="g2d_rd_vld_supk")
        rd_valid_pal_upk = Signal(reset=0, name="g2d_rd_vld_pupk")
        rd_valid_dst_upk = Signal(reset=0, name="g2d_rd_vld_dupk")
        for _s in (rd_valid_copy, rd_valid_blit, rd_valid_src_upk,
                   rd_valid_pal_upk, rd_valid_dst_upk):
            _s.attr.add(("syn_preserve", 1))
            _s.attr.add(("syn_maxfan", 16))
        rd_valid_g3d_fsm = Signal(reset=0, name="g3d_rd_vld_fsm")
        # GFX3D owns the port (engine busy, completion pending or read-ahead
        # draining). Only its own responses reach the read-ahead unit, whose
        # response FIFO must not count GFX2D reads.
        g3d_owns_rd = Signal(reset=0, name="g3d_owns_rd")
        for _s in (rd_valid_g3d_fsm, g3d_owns_rd):
            _s.attr.add(("syn_preserve", 1))
        self.sync.ddr += [
            rd_data_q.eq(self.ui.rd_data),
            rd_valid_q.eq(self.ui.rd_data_valid),
            rd_valid_copy.eq(self.ui.rd_data_valid),
            rd_valid_blit.eq(self.ui.rd_data_valid),
            rd_valid_src_upk.eq(self.ui.rd_data_valid),
            rd_valid_pal_upk.eq(self.ui.rd_data_valid),
            rd_valid_dst_upk.eq(self.ui.rd_data_valid),
            rd_valid_g3d_fsm.eq(self.ui.rd_data_valid & g3d_owns_rd),
        ]
        self.submodules.g3d_engine = g3d_engine = ClockDomainsRenamer("ddr")(
            Gfx3DEngine(engine.frag3d, ddr_size=ddr_size, z_max_width=1024, z_rows=2, perf=perf)
        )
        self.g3d_pipe = g3d_engine.pipe
        self.g3d_busy = Signal()
        self.g3d_done = Signal()
        self.g3d_err_param = Signal()
        self.g3d_pixels_out = Signal(32)
        self.g3d_cycles = Signal(32)
        # Undocumented debug window at GFX3D CYCLES+4 (kept out of
        # GFX3D_REGS so image_abi is unchanged): write selects a counter
        # (bit 31 also clears them all), read returns the snapshot taken at
        # the last completion.  Names: gfx3d_cmd.PERF_COUNTERS.
        g3d_perf_sel = Signal(6)
        g3d_perf_clr_req = Signal()
        # DDR-domain counters from outside (DDR arbiter, CPU port), latched
        # when GFX3D completes; perf_clear_ddr clears them with the engine's.
        # The read-ahead unit's own counters come last.
        n_ra_perf = 2
        self.ext_perf = [Signal(32, name=f"g3d_ext_perf{k}")
                         for k in range(len(PERF_COUNTERS) - N_ENGINE_PERF - n_ra_perf)]
        self.perf_clear_ddr = Signal()

        g3d_fb_addr = Signal(32, reset_less=True)
        g3d_fb_stride = Signal(16, reset_less=True)
        g3d_tex_cfg = Signal(32, reset_less=True)
        g3d_bg_color = Signal(32, reset_less=True)
        g3d_z_cfg = Signal(32, reset_less=True)
        g3d_zbuf_addr = Signal(32, reset_less=True)
        g3d_tmem_addr = Signal(16, reset_less=True)
        g3d_cmd_addr = Signal(32, reset_less=True)
        g3d_cmd_bytes = Signal(32, reset_less=True)

        g3d_done_pend = Signal(reset=0)
        g3d_idle_ui_ctrl = Signal(reset=1, name="g3d_idle_ui_ctrl")
        g3d_idle_ui_ctrl.attr.add(("syn_preserve", 1))
        g3d_idle_ui_q = [Signal(reset=1, name=f"g3d_idle_ui_q{k}") for k in range(8)]
        for _s in g3d_idle_ui_q:
            _s.attr.add(("syn_preserve", 1))
        # GFX3D reads go through a read-ahead unit that keeps sequential
        # streams in flight. It owns the port until its last read returns.
        self.submodules.g3d_ra = g3d_ra = ClockDomainsRenamer("ddr")(Gfx3DReadAhead(perf=perf))
        self.sync.ddr += [
            g3d_idle_ui_ctrl.eq(~(g3d_engine.busy | g3d_done_pend | g3d_ra.busy)),
            g3d_owns_rd.eq(g3d_engine.busy | g3d_done_pend | g3d_ra.busy),
            *[g3d_idle_ui_q[k].eq(~(g3d_engine.busy | g3d_done_pend | g3d_ra.busy)) for k in range(8)],
        ]

        # 1-entry registered DDR3UI request buffer in the ddr domain isolates
        # Gfx2DEngine/Gfx3DEngine FSM & writeback cones from DDRMemoryArbiter.
        int_cmd = Signal(3)
        int_cmd_en = Signal()
        int_addr = Signal(29)
        int_wdata = Signal(256)
        int_wmask = Signal(32)
        ui_req_valid_arb = Signal(reset=0, name="gfx2d_ui_req_valid_arb")
        ui_req_valid_ctrl = Signal(reset=0, name="gfx2d_ui_req_valid_ctrl")
        ui_req_valid_g2d = Signal(reset=0, name="gfx2d_ui_req_valid_g2d")
        ui_req_valid_g3d = Signal(reset=0, name="gfx2d_ui_req_valid_g3d")
        ui_req_valid_g2d.attr.add(("syn_maxfan", 8))
        ui_req_valid_g3d.attr.add(("syn_maxfan", 8))
        ui_req_free_ctrl = Signal(reset=1, name="gfx2d_ui_req_free_ctrl")
        ui_req_free_q = [Signal(reset=1, name=f"gfx2d_ui_req_free_q{k}") for k in range(8)]
        for _s in (ui_req_valid_arb, ui_req_valid_ctrl, ui_req_valid_g2d,
                   ui_req_valid_g3d, ui_req_free_ctrl, *ui_req_free_q):
            _s.attr.add(("syn_preserve", 1))
        ui_req_cmd_q = Signal(3, reset_less=True)
        ui_req_is_wr_q = Signal(reset_less=True)
        ui_req_addr_q = Signal(29, reset_less=True)
        ui_req_wdata_q = Signal(256, reset_less=True)
        ui_req_wmask_q = Signal(32, reset_less=True)
        self.ui_req_valid = ui_req_valid_ctrl

        ui_out_accept = Signal()
        next_ui_req_valid = Signal()
        self.comb += [
            ui_out_accept.eq(ui_req_valid_ctrl & self.ui.cmd_ready &
                             ((ui_req_cmd_q == 1) | self.ui.wr_data_rdy)),
            next_ui_req_valid.eq(Mux(ui_req_valid_ctrl, ~ui_out_accept, int_cmd_en)),
            engine.ui.cmd_ready.eq(~ui_req_valid_g2d),
            engine.ui.wr_data_rdy.eq(~ui_req_valid_g2d),
            engine.ui.rd_data.eq(rd_data_q),
            engine.ui.rd_data_valid.eq(rd_valid_q),
            engine.rd_vld_copy.eq(rd_valid_copy),
            engine.rd_vld_blit.eq(rd_valid_blit),
            engine.rd_vld_src_upk.eq(rd_valid_src_upk),
            engine.rd_vld_pal_upk.eq(rd_valid_pal_upk),
            engine.rd_vld_dst_upk.eq(rd_valid_dst_upk),
            g3d_ra.e_cmd_en.eq(g3d_engine.ui_cmd_en),
            g3d_ra.e_cmd.eq(g3d_engine.ui_cmd),
            g3d_ra.e_blk.eq(g3d_engine.ui_req_blk),
            g3d_ra.e_wdata.eq(g3d_engine.ui_wr_data),
            g3d_ra.e_wmask.eq(g3d_engine.ui_wr_mask),
            g3d_ra.enable.eq(g3d_engine.busy),
            g3d_ra.hint_a.eq(g3d_engine.ra_hint_a),
            g3d_ra.hint_a_blk.eq(g3d_engine.ra_hint_a_blk),
            g3d_ra.hint_a_cnt.eq(g3d_engine.ra_hint_a_cnt),
            g3d_ra.hint_b.eq(g3d_engine.ra_hint_b),
            g3d_ra.hint_b_blk.eq(g3d_engine.ra_hint_b_blk),
            g3d_ra.hint_b_cnt.eq(g3d_engine.ra_hint_b_cnt),
            g3d_ra.p_free.eq(~ui_req_valid_g3d),
            g3d_ra.p_rd_valid.eq(rd_valid_g3d_fsm),
            g3d_ra.p_rd_data.eq(rd_data_q),
            g3d_ra.perf_clear.eq(self.perf_clear_ddr),
            g3d_engine.ui_cmd_ready.eq(g3d_ra.e_ready),
            g3d_engine.ui_wr_data_rdy.eq(g3d_ra.e_ready),
            g3d_engine.ui_rd_data.eq(g3d_ra.e_rd_data),
            g3d_engine.ui_rd_valid.eq(g3d_ra.e_rd_valid),
            *[g3d_engine.ui_rd_valid_g[k].eq(g3d_ra.e_rd_valid_g[k]) for k in range(8)],
            int_cmd.eq(Mux(g3d_idle_ui_ctrl, engine.ui.cmd, g3d_ra.p_cmd)),
            int_cmd_en.eq(Mux(g3d_idle_ui_ctrl, engine.ui.cmd_en, g3d_ra.p_cmd_en)),
            int_addr.eq(Mux(g3d_idle_ui_ctrl, engine.ui.addr,
                            Cat(Constant(0, 3), g3d_ra.p_blk))),
            *[
                int_wdata[32 * k:32 * (k + 1)].eq(
                    Mux(g3d_idle_ui_q[k],
                        engine.ui.wr_data[32 * k:32 * (k + 1)],
                        g3d_ra.p_wdata[32 * k:32 * (k + 1)])
                )
                for k in range(8)
            ],
            *[
                int_wmask[4 * k:4 * (k + 1)].eq(
                    Mux(g3d_idle_ui_q[k],
                        engine.ui.wr_data_mask[4 * k:4 * (k + 1)],
                        g3d_ra.p_wmask[4 * k:4 * (k + 1)])
                )
                for k in range(8)
            ],
            self.ui.cmd.eq(ui_req_cmd_q),
            self.ui.cmd_en.eq(ui_req_valid_arb),
            self.ui.addr.eq(ui_req_addr_q),
            self.ui.burst.eq(0),
            self.ui.wr_data.eq(ui_req_wdata_q),
            self.ui.wr_data_mask.eq(ui_req_wmask_q),
            self.ui.wr_data_en.eq(ui_req_valid_arb & ui_req_is_wr_q),
            self.ui.wr_data_end.eq(ui_req_valid_arb & ui_req_is_wr_q),
        ]
        self.sync.ddr += [
            ui_req_valid_arb.eq(next_ui_req_valid),
            ui_req_valid_ctrl.eq(next_ui_req_valid),
            ui_req_valid_g2d.eq(next_ui_req_valid),
            ui_req_valid_g3d.eq(next_ui_req_valid),
            ui_req_free_ctrl.eq(~next_ui_req_valid),
            *[ui_req_free_q[k].eq(~next_ui_req_valid) for k in range(8)],
            If(ui_req_free_ctrl,
                ui_req_cmd_q.eq(int_cmd),
                ui_req_is_wr_q.eq(int_cmd == 0),
                ui_req_addr_q.eq(int_addr),
            ),
            *[
                If(ui_req_free_q[k],
                    ui_req_wdata_q[32 * k:32 * (k + 1)].eq(int_wdata[32 * k:32 * (k + 1)]),
                    ui_req_wmask_q[4 * k:4 * (k + 1)].eq(int_wmask[4 * k:4 * (k + 1)]),
                )
                for k in range(8)
            ],
        ]
        g2d_ack_seen_ddr = Signal(reset=0)
        g2d_ack_fenced = Signal(reset=0)
        self.sync.ddr += [
            If((engine.ack != g2d_ack_seen_ddr) & ~ui_req_valid_ctrl,
                g2d_ack_seen_ddr.eq(engine.ack),
                g2d_ack_fenced.eq(~g2d_ack_fenced),
            ),
        ]
        self.req = Signal()
        self.comb += engine.req.eq(self.req)
        ack_sync = [Signal() for _ in range(2)]
        self.sync += [ack_sync[0].eq(g2d_ack_fenced), ack_sync[1].eq(ack_sync[0])]
        ack_seen = Signal()
        complete = ack_sync[1] != ack_seen

        widx = Signal(6)
        words = [Constant(0, 32) for _ in range(48)]
        words[0] = Constant(amap.GFX2D_ID, 32)
        words[1] = Constant(amap.ABI_VERSION, 32)
        words[2] = Constant(amap.gfx2d_cap(shader), 32)
        words[3] = Constant(0, 32)
        words[4] = self.busy | (self.done << 1) | (self.error << 2)
        words[5] = self.irq_pending
        words[6] = self.irq_enable
        words[7] = self.last_error
        for name, sig in desc.items():
            words[reg[name] >> 2] = sig
        words[18] = self.commands
        words[19] = self.errors
        words[20] = Constant(0, 32)
        words[46] = Constant(0, 32)

        reg3d = amap.GFX3D_REGS
        rdata_2d = Signal(32)
        rdata_3d = Signal(32)
        words3d = [Constant(0, 32) for _ in range(39)]
        words3d[25] = (self.g3d_busy | (self.g3d_done << 1) |
                       (self.g3d_err_param << 2) | (2 << 8))
        words3d[26] = g3d_fb_addr
        words3d[27] = g3d_fb_stride
        words3d[28] = g3d_tex_cfg
        words3d[29] = g3d_bg_color
        words3d[30] = g3d_z_cfg
        words3d[31] = g3d_zbuf_addr
        words3d[32] = g3d_tmem_addr
        words3d[34] = self.g3d_pixels_out
        words3d[35] = g3d_cmd_addr
        words3d[36] = g3d_cmd_bytes
        words3d[37] = self.g3d_cycles
        ext_ddr = list(self.ext_perf) + list(g3d_ra.perf)
        assert len(g3d_ra.perf) == n_ra_perf
        # Without perf counters (the normal build) there are no snapshots and
        # the window reads all ones, which the driver reports as absent.
        g3d_ext_ddr_r = [Signal(32, reset_less=True, name=f"g3d_ext_ddr_r{k}")
                         for k in range(len(ext_ddr))] if perf else []
        g3d_perf_src = list(g3d_engine.perf) + g3d_ext_ddr_r
        assert not perf or len(g3d_perf_src) == len(PERF_COUNTERS) <= 64
        g3d_perf_sys = [Signal(32, reset_less=True, name=f"g3d_perf_sys{k}")
                        for k in range(len(g3d_perf_src))] if perf else []
        words3d[38] = Array(g3d_perf_sys)[g3d_perf_sel] if perf else Constant(0xFFFFFFFF, 32)

        rdata3d_cases = {i: rdata_3d.eq(words3d[i])
                         for i in range(25, 39) if i != 33}
        rdata3d_cases["default"] = rdata_3d.eq(0)

        rdata_cases_2d = {i: rdata_2d.eq(words[i])
                          for i in range(len(words))
                          if not (i == 3 or i == 20 or i == 46)}
        rdata_cases_2d["default"] = rdata_2d.eq(0)

        read_ok = Signal()
        is_write_reg = Signal()
        write_ok = Signal()
        read_ok_3d = Signal()
        write_ok_3d = Signal()

        self.comb += [
            widx.eq(self.off[2:8]),
            Case(widx, rdata_cases_2d),
            Case(widx, rdata3d_cases),
            self.rdata.eq(Mux(self.off[8], rdata_3d, rdata_2d)),
            read_ok.eq((self.off[0:2] == 0) & (self.off[8:12] == 0) &
                       (widx <= 46) & (widx != 3)),
            is_write_reg.eq((self.off[0:2] == 0) & (self.off[8:12] == 0) &
                            (widx >= 3) & (widx <= 46) &
                            (widx != 4) & (widx != 7) &
                            (widx != 18) & (widx != 19)),
            write_ok.eq(is_write_reg & ((widx != 3) | self.wdata[0])),
            read_ok_3d.eq((self.off[0:2] == 0) & (self.off[8:12] == 1) &
                          (widx >= 25) & (widx <= 38) & (widx != 33)),
            write_ok_3d.eq((self.off[0:2] == 0) & (self.off[8:12] == 1) &
                           (((widx >= 24) & (widx <= 36) & (widx != 25) & (widx != 34)) |
                            (widx == 38)) &
                           ((widx != 24) | self.wdata[0])),
            self.ok.eq(self.selected & Mux(
                self.off[8],
                Mux(self.write, write_ok_3d, read_ok_3d),
                Mux(self.write, write_ok, read_ok),
            )),
        ]

        # The fabric holds a transaction for at least one cycle before its
        # single commit cycle, so writes decode from local copies and the
        # register enables do not hang off the shared APB address.
        off_d = Signal(12, reset_less=True)
        wdata_d = Signal(32, reset_less=True)
        write_d = Signal(reset_less=True)
        self.sync += [off_d.eq(self.off), wdata_d.eq(self.wdata),
                      write_d.eq(self.selected & self.write & self.ok)]
        go = self.commit & write_d

        self.sync += self.irq.eq(self.irq_pending & self.irq_enable)

        self.sync += If(complete,
                        ack_seen.eq(ack_sync[1]), self.busy.eq(0), self.done.eq(1),
                        self.error.eq(engine.done_err != 0),
                        self.last_error.eq(engine.done_err),
                        self.irq_pending.eq(1))

        busy_write_err = Signal()
        self.comb += busy_write_err.eq(
            go & self.busy &
            (off_d != reg['IRQ_ENABLE']) &
            (off_d != reg['IRQ_STATUS']) &
            (off_d != reg['CLEAR_ERRORS'])
        )
        self.sync += [
            If(busy_write_err,
                self.errors.eq(self.errors + 1),
                self.last_error.eq(ERR_BUSY),
                self.error.eq(1),
            ).Elif(complete & (engine.done_err != 0),
                self.errors.eq(self.errors + 1),
            )
        ]

        # Table writes are registered so the APB decode does not fan out
        # straight into five BSRAM write ports.
        lut_wr_act = go & (off_d == reg['LUT_DATA']) & (~self.busy) & (~self.g3d_busy)
        pal_we_q = Signal()
        lut_we_q = Signal()
        tbl_adr_q = Signal(8, reset_less=True)
        tbl_dat_q = Signal(32, reset_less=True)
        self.sync += [
            pal_we_q.eq(lut_wr_act & desc['LUT_ADDR'][8]),
            lut_we_q.eq(lut_wr_act & (~desc['LUT_ADDR'][8])),
            tbl_adr_q.eq(desc['LUT_ADDR'][0:8]),
            tbl_dat_q.eq(wdata_d),
        ]
        self.comb += [
            pal_w.we.eq(pal_we_q),
            pal_w.adr.eq(tbl_adr_q),
            pal_w.dat_w.eq(tbl_dat_q),
        ]
        for c, lut_w in enumerate(lut_ws):
            self.comb += [
                lut_w.we.eq(lut_we_q),
                lut_w.adr.eq(tbl_adr_q),
                lut_w.dat_w.eq(tbl_dat_q[8*c:8*(c+1)]),
            ]

        desc_cases = {
            reg[name]: [If(~self.busy & ~self.g3d_busy, sig.eq(wdata_d))]
            for name, sig in desc.items()
        }

        g3d_req = Signal()
        g3d_ack = Signal()
        g3d_ack_sync = [Signal() for _ in range(2)]
        g3d_ack_seen = Signal()
        g3d_err_ddr = Signal(reset_less=True)
        g3d_pix_ddr_r = Signal(32, reset_less=True)
        g3d_cyc_ddr_r = Signal(32, reset_less=True)
        g3d_complete = g3d_ack_sync[1] != g3d_ack_seen
        self.sync += [
            g3d_ack_sync[0].eq(g3d_ack),
            g3d_ack_sync[1].eq(g3d_ack_sync[0]),
            If(g3d_complete,
                g3d_ack_seen.eq(g3d_ack_sync[1]),
                self.g3d_busy.eq(0),
                self.g3d_done.eq(1),
                self.g3d_err_param.eq(g3d_err_ddr),
                self.g3d_pixels_out.eq(g3d_pix_ddr_r),
                self.g3d_cycles.eq(g3d_cyc_ddr_r),
                # The engine is idle from done until the next CTRL start.
                *[d.eq(s) for d, s in zip(g3d_perf_sys, g3d_perf_src)],
            ),
        ]

        tmem_req = Signal()
        tmem_dat_q = Signal(32, reset_less=True)
        tmem_adr_q = Signal(16, reset_less=True)
        tmem_log2w_q = Signal(4, reset_less=True)
        tmem_base_q = Signal(12, reset_less=True)

        self.sync += If(go, Case(off_d, {
            reg['CONTROL']: [
                If(~self.busy & ~self.g3d_busy,
                   self.commands.eq(self.commands + 1), self.busy.eq(1),
                   self.done.eq(0), self.error.eq(0), self.last_error.eq(ERR_NONE),
                   self.req.eq(~self.req))],
            reg['IRQ_ENABLE']: self.irq_enable.eq(wdata_d[0]),
            reg['IRQ_STATUS']: If(wdata_d[0], self.irq_pending.eq(0)),
            reg['CLEAR_ERRORS']: [
                If(wdata_d[0], self.done.eq(0), self.error.eq(0),
                   self.last_error.eq(ERR_NONE))],
            reg['LUT_DATA']: [
                If(~self.busy & ~self.g3d_busy, desc['LUT_ADDR'][0:8].eq(desc['LUT_ADDR'][0:8] + 1))],
            **desc_cases,
            reg3d['CTRL']: [
                If(~self.busy & ~self.g3d_busy & wdata_d[0],
                   self.g3d_busy.eq(1), self.g3d_done.eq(0),
                   self.g3d_err_param.eq(0), g3d_req.eq(~g3d_req))],
            reg3d['FB_ADDR']: [If(~self.g3d_busy, g3d_fb_addr.eq(wdata_d))],
            reg3d['FB_STRIDE']: [If(~self.g3d_busy, g3d_fb_stride.eq(wdata_d[0:16]))],
            reg3d['TEX_CFG']: [If(~self.g3d_busy, g3d_tex_cfg.eq(wdata_d))],
            reg3d['BG_COLOR']: [If(~self.g3d_busy, g3d_bg_color.eq(wdata_d))],
            reg3d['Z_CFG']: [If(~self.g3d_busy, g3d_z_cfg.eq(wdata_d))],
            reg3d['ZBUF_ADDR']: [If(~self.g3d_busy, g3d_zbuf_addr.eq(wdata_d))],
            reg3d['TMEM_ADDR']: [If(~self.g3d_busy, g3d_tmem_addr.eq(wdata_d[0:16]))],
            reg3d['TMEM_DATA']: [
                If(~self.busy & ~self.g3d_busy,
                   tmem_dat_q.eq(wdata_d),
                   tmem_adr_q.eq(g3d_tmem_addr),
                   tmem_log2w_q.eq(g3d_tex_cfg[7:11]),
                   tmem_base_q.eq(g3d_tex_cfg[15:25]),
                   tmem_req.eq(~tmem_req),
                   g3d_tmem_addr.eq(g3d_tmem_addr + 1))],
            reg3d['CMD_ADDR']: [If(~self.g3d_busy, g3d_cmd_addr.eq(wdata_d))],
            reg3d['CMD_BYTES']: [If(~self.g3d_busy, g3d_cmd_bytes.eq(wdata_d))],
            reg3d['CYCLES'] + 4: [
                g3d_perf_sel.eq(wdata_d[0:6]),
                If(~self.g3d_busy & wdata_d[31], g3d_perf_clr_req.eq(~g3d_perf_clr_req))],
        }))

        # --- GFX3D v2 DDR-domain CDC + TMEM write + Gfx3DEngine ---
        g3d_req_sync = [Signal() for _ in range(2)]
        g3d_req_seen = Signal()
        tmem_sync = [Signal() for _ in range(2)]
        tmem_seen = Signal()
        perf_clr_sync = [Signal() for _ in range(3)]
        self.sync.ddr += [
            perf_clr_sync[0].eq(g3d_perf_clr_req),
            perf_clr_sync[1].eq(perf_clr_sync[0]),
            perf_clr_sync[2].eq(perf_clr_sync[1]),
        ]
        self.comb += [
            g3d_engine.perf_clear.eq(perf_clr_sync[2] != perf_clr_sync[1]),
            self.perf_clear_ddr.eq(perf_clr_sync[2] != perf_clr_sync[1]),
        ]
        tmem_wr_pulse = Signal()
        tmem_u = Signal(12)
        tmem_v = Signal(12)
        self.sync.ddr += [
            g3d_req_sync[0].eq(g3d_req),
            g3d_req_sync[1].eq(g3d_req_sync[0]),
            If(g3d_req_sync[1] != g3d_req_seen, g3d_req_seen.eq(g3d_req_sync[1])),
            If(g3d_engine.done,
                g3d_done_pend.eq(1),
                g3d_err_ddr.eq(g3d_engine.err_param),
                g3d_pix_ddr_r.eq(g3d_engine.pixels_out),
                g3d_cyc_ddr_r.eq(g3d_engine.cycles),
            ).Elif(g3d_done_pend & ~ui_req_valid_ctrl & ~g3d_ra.busy,
                g3d_done_pend.eq(0),
                g3d_ack.eq(~g3d_ack),
            ),
            tmem_sync[0].eq(tmem_req),
            tmem_sync[1].eq(tmem_sync[0]),
            If(tmem_sync[1] != tmem_seen, tmem_seen.eq(tmem_sync[1])),
        ]
        # External counters are snapshotted one cycle after done, from
        # replicated registered strobes rather than the FSM state decode. The
        # acknowledgement is no earlier than that same edge.
        g3d_snap = [Signal(name=f"g3d_perf_snap{k}") for k in range(4)]
        for _s in g3d_snap:
            _s.attr.add(("syn_preserve", 1))
        self.sync.ddr += [
            *[q.eq(g3d_engine.done) for q in g3d_snap],
            *[If(g3d_snap[k % 4], d.eq(s)) for k, (d, s) in enumerate(zip(g3d_ext_ddr_r, ext_ddr))],
        ]
        self.comb += [
            g3d_engine.start.eq(g3d_req_sync[1] != g3d_req_seen),
            g3d_engine.csr_cmd_addr.eq(g3d_cmd_addr),
            g3d_engine.csr_cmd_bytes.eq(g3d_cmd_bytes),
            g3d_engine.csr_fb_addr.eq(g3d_fb_addr),
            g3d_engine.csr_fb_stride.eq(g3d_fb_stride),
            g3d_engine.csr_tex_cfg.eq(g3d_tex_cfg),
            g3d_engine.csr_bg_color.eq(g3d_bg_color),
            g3d_engine.csr_z_cfg.eq(g3d_z_cfg),
            g3d_engine.csr_zbuf_addr.eq(g3d_zbuf_addr),
            tmem_wr_pulse.eq(tmem_sync[1] != tmem_seen),
            Case(tmem_log2w_q, {
                0: [tmem_u.eq(0), tmem_v.eq(tmem_adr_q)],
                **{k: [tmem_u.eq(tmem_adr_q[0:k]), tmem_v.eq(tmem_adr_q >> k)]
                   for k in range(1, 9)},
                "default": [tmem_u.eq(tmem_adr_q[0:8]), tmem_v.eq(tmem_adr_q >> 8)],
            }),
            g3d_engine.apb_tmem_wr_en.eq(tmem_wr_pulse),
            g3d_engine.apb_tmem_wr_u.eq(tmem_u),
            g3d_engine.apb_tmem_wr_v.eq(tmem_v),
            g3d_engine.apb_tmem_wr_log2_w.eq(tmem_log2w_q),
            g3d_engine.apb_tmem_wr_base.eq(tmem_base_q),
            g3d_engine.apb_tmem_wr_dat.eq(tmem_dat_q),
        ]
