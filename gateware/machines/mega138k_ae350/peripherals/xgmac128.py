"""Lightweight 128-bit 10GBASE-R Ethernet MAC running at 78.125 MHz.

Replaces the encrypted vendor 156.25 MHz 64-bit 10G MAC (which fails timing on
GW5AST-138B C1/I0) with a clean, deeply pipelined 128-bit datapath:

- XGMIIGearbox64to128: thin synchronous 2:1 gearbox bridging 64-bit XGMII at
  156.25 MHz to 128-bit XGMII at 78.125 MHz (phase-locked 2:1 outputs of the
  same Xge_pll), with replicated local phase registers to eliminate high-fanout
  CE bottlenecks at 156.25 MHz.
- XGMAC128RX: 128-bit XGMII receiver supporting IEEE 802.3 4-byte aligned /S/
  start lanes (0, 4, 8, 12), preamble/SFD stripping, 2-stage pipelined CRC-32
  verification (<= 6 LUT levels per stage), and 4-byte FCS stripping.
- XGMAC128TX: 128-bit XGMII transmitter supporting automatic padding to 60B,
  2-stage pipelined CRC-32 FCS generation (<= 6 LUT levels per stage), Lane-0
  /S/ preamble insertion, /T/ termination, and >=12B inter-frame gap.
"""
from functools import reduce
from operator import xor

from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

XGMII_IDLE = 0x07
XGMII_START = 0xFB
XGMII_TERM = 0xFD
XGMII_ERR = 0xFE
ETH_PREAMBLE = 0x55
ETH_SFD = 0xD5
CRC32_POLY_REFLECTED = 0xEDB88320
CRC32_RESIDUE = 0xDEBB20E3  # Uninverted CRC32 over (payload + inverted FCS); ~0x2144DF1C


def _crc32_matrices(n_bytes):
    """Precompute linear GF(2) XOR matrices for CRC32 over ``n_bytes`` bytes."""
    n_bits = 8 * n_bytes
    state = [(1 << i, 0) for i in range(32)]
    for bit_idx in range(n_bits):
        c0, d0 = state[0]
        fb_c = c0
        fb_d = d0 ^ (1 << bit_idx)
        nxt = []
        for i in range(31):
            ci, di = state[i + 1]
            if (CRC32_POLY_REFLECTED >> i) & 1:
                nxt.append((ci ^ fb_c, di ^ fb_d))
            else:
                nxt.append((ci, di))
        nxt.append((fb_c, fb_d))
        state = nxt
    return [c for c, _ in state], [d for _, d in state]


_CRC32_CACHE = {}


def crc32_step_expr(crc_in, data_in, n_bytes):
    """Return a 32-bit Migen expression advancing ``crc_in`` by ``n_bytes``."""
    if n_bytes == 0:
        return crc_in
    if n_bytes not in _CRC32_CACHE:
        _CRC32_CACHE[n_bytes] = _crc32_matrices(n_bytes)
    c_rows, d_rows = _CRC32_CACHE[n_bytes]
    out_bits = []
    for bit in range(32):
        terms = []
        cm = c_rows[bit]
        dm = d_rows[bit]
        for i in range(32):
            if (cm >> i) & 1:
                terms.append(crc_in[i])
        for j in range(8 * n_bytes):
            if (dm >> j) & 1:
                terms.append(data_in[j])
        out_bits.append(reduce(xor, terms) if terms else Constant(0, 1))
    return Cat(*out_bits)


def crc32_stage1_hi(module, crc_in, data_in, length_hi):
    """Stage 1 of pipelined variable CRC-32: advance by 8B (bit 3) and 4B (bit 2).

    ``length_hi`` is 2 bits: ``length[2:4]`` (bit 1 = +8B, bit 0 = +4B).
    Returns ``(crc_mid, data_rem_32b)`` for Stage 2 (2B -> 1B).
    """
    c8 = Signal(32)
    c_a = Signal(32)
    d_a = Signal(64)
    c4 = Signal(32)
    c_b = Signal(32)
    d_b = Signal(32)
    module.comb += [
        c8.eq(crc32_step_expr(crc_in, data_in[:64], 8)),
        c_a.eq(Mux(length_hi[1], c8, crc_in)),
        d_a.eq(Mux(length_hi[1], data_in[64:128], data_in[:64])),
        c4.eq(crc32_step_expr(c_a, d_a[:32], 4)),
        c_b.eq(Mux(length_hi[0], c4, c_a)),
        d_b.eq(Mux(length_hi[0], d_a[32:64], d_a[:32])),
    ]
    return c_b, d_b


def crc32_stage2_lo(module, crc_mid, data_rem_32b, length_lo):
    """Stage 2 of pipelined variable CRC-32: advance by 2B (bit 1) and 1B (bit 0).

    ``length_lo`` is 2 bits: ``length[0:2]`` (bit 1 = +2B, bit 0 = +1B).
    """
    c2 = Signal(32)
    c_c = Signal(32)
    d_c = Signal(16)
    c1 = Signal(32)
    c_out = Signal(32)
    module.comb += [
        c2.eq(crc32_step_expr(crc_mid, data_rem_32b[:16], 2)),
        c_c.eq(Mux(length_lo[1], c2, crc_mid)),
        d_c.eq(Mux(length_lo[1], data_rem_32b[16:32], data_rem_32b[:16])),
        c1.eq(crc32_step_expr(c_c, d_c[:8], 1)),
        c_out.eq(Mux(length_lo[0], c1, c_c)),
    ]
    return c_out


def mac128_layout():
    return [
        ("data", 128),
        ("keep", 16),
        ("error", 1),
    ]


class XGMIIGearbox64to128(LiteXModule):
    """Synchronous 2:1 gearbox between 64-bit XGMII (156.25 MHz) and 128-bit (78.125 MHz).

    Uses 4 replicated local phase registers in the fast domain so each CE net
    drives <= 72 flip-flops, closing 156.25 MHz timing with wide margin.
    """
    def __init__(self, xgmii_domain="xgmii", mac_domain="mac"):
        self.rx64_d = Signal(64)
        self.rx64_c = Signal(8)
        self.tx64_d = Signal(64, reset=0x0707070707070707)
        self.tx64_c = Signal(8, reset=0xFF)

        self.rx128_d = Signal(128, reset=0x07070707070707070707070707070707)
        self.rx128_c = Signal(16, reset=0xFFFF)
        self.tx128_d = Signal(128)
        self.tx128_c = Signal(16)

        sync_fast = getattr(self.sync, xgmii_domain)
        sync_slow = getattr(self.sync, mac_domain)

        slow_tog = Signal()
        slow_tog.attr.add(("syn_preserve", 1))
        sync_slow += slow_tog.eq(~slow_tog)

        # 4 replicated REGISTERED phase detectors in the fast domain so
        # slow_tog only drives 5 local FFs and each tx/rx bank is driven
        # purely by a local fast-domain FF (closing 156.25 MHz with wide margin).
        tog_d = Signal(name="gb_tog_d")
        tog_d.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
        sync_fast += tog_d.eq(slow_tog)

        phase = [Signal(name=f"gb_phase_{k}", reset=1) for k in range(4)]
        for k in range(4):
            phase[k].attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            sync_fast += phase[k].eq(~(slow_tog ^ tog_d))

        # 1-cycle input/output pipeline registers in xgmii_clk domain to break
        # long cross-chip routing hops between SerDes Quad 1 PCS and fabric MACs.
        rx64_d_q = Signal(64, reset=0x0707070707070707)
        rx64_c_q = Signal(8, reset=0xFF)
        rx64_d_q.attr.add(("syn_preserve", 1))
        rx64_c_q.attr.add(("syn_preserve", 1))
        sync_fast += [
            rx64_d_q.eq(self.rx64_d),
            rx64_c_q.eq(self.rx64_c),
        ]

        # RX: split into low/high halves with separate phase signals.
        rx_lo_d = Signal(64, reset=0x0707070707070707)
        rx_lo_c = Signal(8, reset=0xFF)
        rx_pair_lo_d = Signal(64, reset=0x0707070707070707)
        rx_pair_hi_d = Signal(64, reset=0x0707070707070707)
        rx_pair_lo_c = Signal(8, reset=0xFF)
        rx_pair_hi_c = Signal(8, reset=0xFF)
        sync_fast += [
            If(phase[0],
                rx_lo_d.eq(rx64_d_q),
                rx_lo_c.eq(rx64_c_q),
            ).Else(
                rx_pair_lo_d.eq(rx_lo_d),
                rx_pair_lo_c.eq(rx_lo_c),
            ),
            If(~phase[1],
                rx_pair_hi_d.eq(rx64_d_q),
                rx_pair_hi_c.eq(rx64_c_q),
            ),
        ]
        sync_slow += [
            self.rx128_d.eq(Cat(rx_pair_lo_d, rx_pair_hi_d)),
            self.rx128_c.eq(Cat(rx_pair_lo_c, rx_pair_hi_c)),
        ]

        # TX: separate phase signals for tx64_d/c and tx_hi_d/c + output pipe reg.
        tx_hi_d = Signal(64, reset=0x0707070707070707)
        tx_hi_c = Signal(8, reset=0xFF)
        tx64_d_pre = Signal(64, reset=0x0707070707070707)
        tx64_c_pre = Signal(8, reset=0xFF)
        tx64_d_pre.attr.add(("syn_preserve", 1))
        tx64_c_pre.attr.add(("syn_preserve", 1))
        sync_fast += [
            If(phase[2],
                tx64_d_pre.eq(self.tx128_d[:64]),
                tx64_c_pre.eq(self.tx128_c[:8]),
            ).Else(
                tx64_d_pre.eq(tx_hi_d),
                tx64_c_pre.eq(tx_hi_c),
            ),
            If(phase[3],
                tx_hi_d.eq(self.tx128_d[64:]),
                tx_hi_c.eq(self.tx128_c[8:]),
            ),
            self.tx64_d.eq(tx64_d_pre),
            self.tx64_c.eq(tx64_c_pre),
        ]


class XGMAC128RX(LiteXModule):
    """128-bit 10GBASE-R XGMII Receiver (78.125 MHz) with 2-stage pipelined CRC-32."""
    def __init__(self):
        self.rxd = Signal(128)
        self.rxc = Signal(16)
        self.source = stream.Endpoint(mac128_layout())

        self.rx_frames = Signal(32)
        self.rx_bytes = Signal(32)
        self.rx_crc_errors = Signal(32)

        # ------------------------------------------------------------------
        # Stage 1: 32-byte sliding window + /S/ detection + 4-way alignment
        # ------------------------------------------------------------------
        prev_d = Signal(128, reset=0x07070707070707070707070707070707)
        prev_c = Signal(16, reset=0xFFFF)
        self.sync += [
            prev_d.eq(self.rxd),
            prev_c.eq(self.rxc),
        ]

        win_d = Signal(256)
        win_c = Signal(32)
        self.comb += [
            win_d.eq(Cat(prev_d, self.rxd)),
            win_c.eq(Cat(prev_c, self.rxc)),
        ]

        s_at = [Signal() for _ in range(4)]
        for k in range(4):
            lane = 4 * k
            self.comb += s_at[k].eq(
                self.rxc[lane] & (self.rxd[8 * lane:8 * (lane + 1)] == XGMII_START)
            )

        in_frame = Signal()
        pre_start = Signal()
        shift_sel = Signal(2)
        next_shift = Signal(2)

        aln_d = Signal(128)
        aln_c = Signal(16)
        self.comb += Case(shift_sel, {
            0: [aln_d.eq(win_d[0:128]),   aln_c.eq(win_c[0:16])],
            1: [aln_d.eq(win_d[32:160]),  aln_c.eq(win_c[4:20])],
            2: [aln_d.eq(win_d[64:192]),  aln_c.eq(win_c[8:24])],
            3: [aln_d.eq(win_d[96:224]),  aln_c.eq(win_c[12:28])],
        })

        is_term = [Signal() for _ in range(16)]
        is_ctrl_err = [Signal() for _ in range(16)]
        for i in range(16):
            b = aln_d[8 * i:8 * (i + 1)]
            self.comb += [
                is_term[i].eq(aln_c[i] & (b == XGMII_TERM)),
                is_ctrl_err[i].eq(aln_c[i] & (b != XGMII_TERM)),
            ]

        term_found = Signal()
        term_pos = Signal(4)
        self.comb += term_found.eq(Cat(*is_term) != 0)
        pos_expr = Constant(0, 4)
        for i in reversed(range(16)):
            pos_expr = Mux(is_term[i], Constant(i, 4), pos_expr)
        self.comb += term_pos.eq(pos_expr)

        s2_valid = Signal()
        s2_first = Signal()
        s2_data = Signal(128)
        s2_term = Signal()
        s2_tpos = Signal(4)
        s2_ctrl_err = Signal(16)

        first_beat = Signal()
        accept_start = Signal()
        term_win_pos = Signal(5)
        prev_s_at3 = Signal()
        self.comb += [
            accept_start.eq((~in_frame & ~pre_start) | (in_frame & term_found)),
            term_win_pos.eq(Cat(Constant(0, 2), shift_sel) + term_pos),
        ]

        prev_s3_ok = in_frame & term_found & (shift_sel == 0) & (term_pos <= 3) & prev_s_at3
        s_ok = [
            s_at[0] & (~in_frame | (term_win_pos < 16)),
            s_at[1] & (~in_frame | (term_win_pos < 20)),
            s_at[2] & (~in_frame | (term_win_pos < 24)),
            s_at[3],
        ]

        self.sync += [
            prev_s_at3.eq(s_at[3]),
            s2_valid.eq(in_frame),
            s2_first.eq(first_beat),
            s2_data.eq(aln_d),
            s2_term.eq(term_found),
            s2_tpos.eq(term_pos),
            s2_ctrl_err.eq(Cat(*is_ctrl_err)),

            If(in_frame,
                first_beat.eq(0),
                If(term_found,
                    in_frame.eq(0),
                ),
            ),

            If(pre_start,
                pre_start.eq(0),
                in_frame.eq(1),
                first_beat.eq(1),
                shift_sel.eq(next_shift),
            ).Elif(accept_start,
                If(prev_s3_ok,
                    in_frame.eq(1),
                    first_beat.eq(1),
                    shift_sel.eq(1),
                ).Elif(s_ok[0],
                    in_frame.eq(1),
                    first_beat.eq(1),
                    shift_sel.eq(2),
                ).Elif(s_ok[1],
                    in_frame.eq(1),
                    first_beat.eq(1),
                    shift_sel.eq(3),
                ).Elif(s_ok[2],
                    pre_start.eq(1),
                    next_shift.eq(0),
                ).Elif(s_ok[3],
                    pre_start.eq(1),
                    next_shift.eq(1),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # Stage 2a: Full 16B CRC-32 update + tail 8B->4B CRC-32 (<= 6 LUT levels)
        # ------------------------------------------------------------------
        crc_reg = Signal(32, reset=0xFFFFFFFF)
        crc_in = Signal(32)
        self.comb += crc_in.eq(Mux(s2_first, Constant(0xFFFFFFFF, 32), crc_reg))

        crc_full16 = crc32_step_expr(crc_in, s2_data, 16)
        crc_mid_hi, data_rem_32 = crc32_stage1_hi(self, crc_in, s2_data, s2_tpos[2:4])

        s2_err_before = []
        for i in range(16):
            before = ~s2_term | (Constant(i, 4) < s2_tpos)
            s2_err_before.append(before & s2_ctrl_err[i])
        s2_beat_err = Signal()
        self.comb += s2_beat_err.eq(Cat(*s2_err_before) != 0)

        s3_valid = Signal()
        s3_first = Signal()
        s3_data = Signal(128)
        s3_term = Signal()
        s3_tpos = Signal(4)
        s3_err = Signal()
        s3_crc_mid = Signal(32)
        s3_data_rem = Signal(32)

        self.sync += [
            s3_valid.eq(s2_valid),
            s3_first.eq(s2_first),
            s3_data.eq(s2_data),
            s3_term.eq(s2_term),
            s3_tpos.eq(s2_tpos),
            s3_err.eq(s2_beat_err),
            s3_crc_mid.eq(crc_mid_hi),
            s3_data_rem.eq(data_rem_32),
            If(s2_valid & ~s2_term,
                crc_reg.eq(crc_full16),
            ),
        ]

        # ------------------------------------------------------------------
        # Stage 2b: Tail 2B->1B CRC-32 + FCS residue check + 1-beat FCS strip
        # ------------------------------------------------------------------
        crc_tail_final = crc32_stage2_lo(self, s3_crc_mid, s3_data_rem, s3_tpos[0:2])
        fcs_ok = Signal()
        self.comb += fcs_ok.eq(crc_tail_final == CRC32_RESIDUE)

        hold_valid = Signal()
        hold_data = Signal(128)
        frame_err = Signal()

        flush_valid = Signal()
        flush_data = Signal(128)
        flush_keep = Signal(16)
        flush_err = Signal()

        keep_from_cnt = {n: (1 << n) - 1 for n in range(1, 17)}
        tpos_minus4_keep = Signal(16)
        self.comb += Case(s3_tpos, {
            n: tpos_minus4_keep.eq(keep_from_cnt[n - 4]) for n in range(5, 16)
        })
        tpos_plus12_keep = Signal(16)
        self.comb += Case(s3_tpos, {
            n: tpos_plus12_keep.eq(keep_from_cnt[n + 12]) for n in range(0, 5)
        })

        total_err = Signal()
        self.comb += total_err.eq(Mux(s3_first, s3_err, frame_err | s3_err) | ~fcs_ok)

        self.sync += [
            self.source.valid.eq(0),
            self.source.last.eq(0),
            self.source.error.eq(0),
            flush_valid.eq(0),

            If(flush_valid,
                self.source.valid.eq(1),
                self.source.data.eq(flush_data),
                self.source.keep.eq(flush_keep),
                self.source.last.eq(1),
                self.source.error.eq(flush_err),
            ),

            If(s3_valid,
                If(s3_first,
                    frame_err.eq(s3_err),
                ).Else(
                    frame_err.eq(frame_err | s3_err),
                ),

                If(~s3_term,
                    If(hold_valid,
                        self.source.valid.eq(1),
                        self.source.data.eq(hold_data),
                        self.source.keep.eq(0xFFFF),
                        self.source.last.eq(0),
                        self.source.error.eq(0),
                    ),
                    hold_valid.eq(1),
                    hold_data.eq(s3_data),
                    self.rx_bytes.eq(self.rx_bytes + 16),
                ).Else(
                    hold_valid.eq(0),
                    self.rx_frames.eq(self.rx_frames + 1),
                    self.rx_bytes.eq(self.rx_bytes + s3_tpos),
                    If(total_err,
                        self.rx_crc_errors.eq(self.rx_crc_errors + 1),
                    ),
                    If(s3_tpos <= 4,
                        If(hold_valid,
                            self.source.valid.eq(1),
                            self.source.data.eq(hold_data),
                            self.source.keep.eq(tpos_plus12_keep),
                            self.source.last.eq(1),
                            self.source.error.eq(total_err),
                        ),
                    ).Else(
                        If(hold_valid,
                            self.source.valid.eq(1),
                            self.source.data.eq(hold_data),
                            self.source.keep.eq(0xFFFF),
                            self.source.last.eq(0),
                            self.source.error.eq(0),
                        ),
                        flush_valid.eq(1),
                        flush_data.eq(s3_data),
                        flush_keep.eq(tpos_minus4_keep),
                        flush_err.eq(total_err),
                    ),
                ),
            ),
        ]


class XGMAC128TX(LiteXModule):
    """128-bit 10GBASE-R XGMII Transmitter (78.125 MHz) with 3-stage pipelined CRC & framing.

    Pipeline stages (every stage <= 6 LUT levels, easily > 130 MHz on GW5AST-138B):
      Stage 0: Pad FSM (registers incoming stream, pads short frames to >= 60B).
      Stage 1: Full 16B CRC-32 update + tail 8B->4B CRC-32.
      Stage 2: Tail 2B->1B CRC-32 -> registered ``fcs_q``.
      Stage 3: XGMII preamble/payload/FCS/term/IFG assembly using registered ``fcs_q``.
    """
    def __init__(self):
        self.sink = stream.Endpoint(mac128_layout())
        self.txd = Signal(128, reset=0x07070707070707070707070707070707)
        self.txc = Signal(16, reset=0xFFFF)

        self.tx_frames = Signal(32)
        self.tx_bytes = Signal(32)

        # ------------------------------------------------------------------
        # Stage 0: Input register + automatic padding to >= 60 bytes + IFG gap
        # ------------------------------------------------------------------
        # keep is unary (1 << n) - 1 for n in 1..16; popcount in 4-bit chunks
        # avoids a 16-input equality tree on the critical input path.
        keep_cnt = Signal(5)
        keep_nibs = [Signal(3) for _ in range(4)]
        for k in range(4):
            self.comb += keep_nibs[k].eq(
                self.sink.keep[4 * k + 0] + self.sink.keep[4 * k + 1]
                + self.sink.keep[4 * k + 2] + self.sink.keep[4 * k + 3]
            )
        self.comb += keep_cnt.eq(
            (keep_nibs[0] + keep_nibs[1]) + (keep_nibs[2] + keep_nibs[3])
        )

        masked_data = Signal(128)
        for i in range(16):
            self.comb += masked_data[8 * i:8 * (i + 1)].eq(
                Mux(self.sink.keep[i], self.sink.data[8 * i:8 * (i + 1)], 0)
            )

        beat_idx = Signal(12)
        gap_cnt = Signal(2)

        s1_valid = Signal()
        s1_first = Signal()
        s1_last = Signal()
        s1_data = Signal(128)
        s1_len = Signal(5)

        need_pad_more = Signal()
        need_pad_this = Signal()
        self.comb += [
            need_pad_more.eq(beat_idx < 3),
            need_pad_this.eq((beat_idx == 3) & (keep_cnt < 12)),
        ]
        eff_last_len = Signal(5)
        self.comb += eff_last_len.eq(Mux(need_pad_this, Constant(12, 5), keep_cnt))

        in_fsm = FSM(reset_state="IDLE")
        self.submodules.in_fsm = in_fsm

        # Default: no Stage-1 beat emitted unless active state drives it.
        in_fsm.act("IDLE",
            self.sink.ready.eq(1),
            NextValue(s1_valid, 0),
            NextValue(s1_first, 0),
            NextValue(s1_last, 0),
            If(self.sink.valid,
                NextValue(s1_valid, 1),
                NextValue(s1_first, 1),
                NextValue(s1_last, 0),
                NextValue(s1_data, masked_data),
                NextValue(s1_len, 16),
                NextValue(beat_idx, 1),
                If(self.sink.last,
                    NextState("PAD"),
                ).Else(
                    NextState("PAYLOAD"),
                ),
            ),
        )

        in_fsm.act("PAYLOAD",
            self.sink.ready.eq(1),
            NextValue(s1_valid, 0),
            NextValue(s1_first, 0),
            NextValue(s1_last, 0),
            If(self.sink.valid,
                NextValue(s1_valid, 1),
                NextValue(s1_data, masked_data),
                If(~self.sink.last,
                    NextValue(s1_last, 0),
                    NextValue(s1_len, 16),
                    NextValue(beat_idx, beat_idx + 1),
                ).Elif(need_pad_more,
                    NextValue(s1_last, 0),
                    NextValue(s1_len, 16),
                    NextValue(beat_idx, beat_idx + 1),
                    NextState("PAD"),
                ).Else(
                    NextValue(s1_last, 1),
                    NextValue(s1_len, eff_last_len),
                    # Reserve 1 or 2 idle bubbles after last beat for Stage 3 TAIL + IFG.
                    # If eff_last_len in 4..7 -> 1 bubble (TAIL fits >=12B idles).
                    # Otherwise (1..3 -> IFG; 8..16 -> TAIL + IFG) -> 2 bubbles.
                    NextValue(gap_cnt, Mux((eff_last_len >= 4) & (eff_last_len <= 7), 1, 2)),
                    NextState("GAP"),
                ),
            ),
        )

        in_fsm.act("PAD",
            self.sink.ready.eq(0),
            NextValue(s1_valid, 1),
            NextValue(s1_first, 0),
            NextValue(s1_data, 0),
            If(beat_idx < 3,
                NextValue(s1_last, 0),
                NextValue(s1_len, 16),
                NextValue(beat_idx, beat_idx + 1),
            ).Else(
                NextValue(s1_last, 1),
                NextValue(s1_len, 12),
                NextValue(gap_cnt, 2),  # len=12 -> TAIL + IFG = 2 bubbles
                NextState("GAP"),
            ),
        )

        in_fsm.act("GAP",
            self.sink.ready.eq(0),
            NextValue(s1_valid, 0),
            NextValue(s1_first, 0),
            NextValue(s1_last, 0),
            If(gap_cnt <= 1,
                NextState("IDLE"),
            ).Else(
                NextValue(gap_cnt, gap_cnt - 1),
            ),
        )

        # ------------------------------------------------------------------
        # Stage 1: Full 16B CRC-32 update + tail 8B CRC-32 (<= 4 LUT levels)
        # ------------------------------------------------------------------
        crc_reg = Signal(32, reset=0xFFFFFFFF)
        crc_in = Signal(32)
        self.comb += crc_in.eq(Mux(s1_first, Constant(0xFFFFFFFF, 32), crc_reg))

        crc_full16 = crc32_step_expr(crc_in, s1_data, 16)
        c8_val = Signal(32)
        crc_after_8 = Signal(32)
        data_rem_64 = Signal(64)
        self.comb += [
            c8_val.eq(crc32_step_expr(crc_in, s1_data[:64], 8)),
            crc_after_8.eq(Mux(s1_len[3], c8_val, crc_in)),
            data_rem_64.eq(Mux(s1_len[3], s1_data[64:128], s1_data[:64])),
        ]

        s2_valid = Signal()
        s2_first = Signal()
        s2_last = Signal()
        s2_data = Signal(128)
        s2_len = Signal(5)
        s2_crc_8 = Signal(32)
        s2_data_rem64 = Signal(64)
        s2_crc_full16 = Signal(32)

        self.sync += [
            s2_valid.eq(s1_valid),
            s2_first.eq(s1_first),
            s2_last.eq(s1_last),
            s2_data.eq(s1_data),
            s2_len.eq(s1_len),
            s2_crc_8.eq(crc_after_8),
            s2_data_rem64.eq(data_rem_64),
            s2_crc_full16.eq(crc_full16),
            If(s1_valid & ~s1_last,
                crc_reg.eq(crc_full16),
            ),
        ]

        # ------------------------------------------------------------------
        # Stage 2a: Tail 4B CRC-32 (<= 4 LUT levels)
        # ------------------------------------------------------------------
        c4_val = Signal(32)
        crc_after_4 = Signal(32)
        data_rem_32 = Signal(32)
        self.comb += [
            c4_val.eq(crc32_step_expr(s2_crc_8, s2_data_rem64[:32], 4)),
            crc_after_4.eq(Mux(s2_len[2], c4_val, s2_crc_8)),
            data_rem_32.eq(Mux(s2_len[2], s2_data_rem64[32:64], s2_data_rem64[:32])),
        ]

        s2b_valid = Signal()
        s2b_first = Signal()
        s2b_last = Signal()
        s2b_data = Signal(128)
        s2b_len = Signal(5)
        s2b_crc_mid = Signal(32)
        s2b_data_rem = Signal(32)
        s2b_crc_full16 = Signal(32)

        self.sync += [
            s2b_valid.eq(s2_valid),
            s2b_first.eq(s2_first),
            s2b_last.eq(s2_last),
            s2b_data.eq(s2_data),
            s2b_len.eq(s2_len),
            s2b_crc_mid.eq(crc_after_4),
            s2b_data_rem.eq(data_rem_32),
            s2b_crc_full16.eq(s2_crc_full16),
        ]

        # ------------------------------------------------------------------
        # Stage 2b: Tail 2B->1B CRC-32 -> registered s3_fcs (<= 5 LUT levels)
        # ------------------------------------------------------------------
        crc_tail_var = crc32_stage2_lo(self, s2b_crc_mid, s2b_data_rem, s2b_len[0:2])
        crc_final = Signal(32)
        self.comb += crc_final.eq(Mux(s2b_len[4], s2b_crc_full16, crc_tail_var))

        s3_valid = Signal()
        s3_first = Signal()
        s3_last = Signal()
        s3_data = Signal(128)
        s3_len = Signal(5)
        s3_fcs = Signal(32)

        self.sync += [
            s3_valid.eq(s2b_valid),
            s3_first.eq(s2b_first),
            s3_last.eq(s2b_last),
            s3_data.eq(s2b_data),
            s3_len.eq(s2b_len),
            s3_fcs.eq(~crc_final),
        ]

        # ------------------------------------------------------------------
        # Stage 3: Pure XGMII framing & tail assembly using registered s3_fcs
        # ------------------------------------------------------------------
        rem_d = Signal(64)
        tail_pending = Signal()
        tail_d = Signal(128)
        tail_c = Signal(16)

        comb_d = Signal(256)
        comb_c = Signal(32)
        cases = {}
        for n in range(1, 17):
            n_idle = 32 - (13 + n)
            d_parts = [rem_d, s3_data[:8 * n], s3_fcs, Constant(XGMII_TERM, 8)]
            if n_idle > 0:
                d_parts.append(Constant(int.from_bytes(bytes([XGMII_IDLE] * n_idle), "little"), 8 * n_idle))
            c_val = ((1 << (32 - (12 + n))) - 1) << (12 + n)
            cases[n] = [
                comb_d.eq(Cat(*d_parts)),
                comb_c.eq(Constant(c_val, 32)),
            ]
        self.comb += Case(s3_len, cases)

        preamble_d = Constant(0xD5555555555555FB, 64)
        preamble_c = Constant(0x01, 8)
        idle_128d = Constant(0x07070707070707070707070707070707, 128)
        idle_16c = Constant(0xFFFF, 16)

        self.sync += [
            tail_pending.eq(0),
            If(tail_pending,
                self.txd.eq(tail_d),
                self.txc.eq(tail_c),
            ).Elif(s3_valid,
                If(s3_first,
                    self.txd.eq(Cat(preamble_d, s3_data[:64])),
                    self.txc.eq(Cat(preamble_c, Constant(0, 8))),
                    rem_d.eq(s3_data[64:128]),
                    self.tx_bytes.eq(self.tx_bytes + 16),
                ).Elif(~s3_last,
                    self.txd.eq(Cat(rem_d, s3_data[:64])),
                    self.txc.eq(0),
                    rem_d.eq(s3_data[64:128]),
                    self.tx_bytes.eq(self.tx_bytes + 16),
                ).Else(
                    self.txd.eq(comb_d[:128]),
                    self.txc.eq(comb_c[:16]),
                    self.tx_frames.eq(self.tx_frames + 1),
                    self.tx_bytes.eq(self.tx_bytes + s3_len + 4),
                    If(s3_len > 3,
                        tail_pending.eq(1),
                        tail_d.eq(comb_d[128:256]),
                        tail_c.eq(comb_c[16:32]),
                    ),
                ),
            ).Else(
                self.txd.eq(idle_128d),
                self.txc.eq(idle_16c),
            ),
        ]


class XGMAC128(LiteXModule):
    """Complete 128-bit 10GBASE-R MAC (TX + RX) running in a single 78.125 MHz domain."""
    def __init__(self):
        self.tx = XGMAC128TX()
        self.rx = XGMAC128RX()
        self.sink = self.tx.sink
        self.source = self.rx.source
        self.xgmii_txd = self.tx.txd
        self.xgmii_txc = self.tx.txc
        self.xgmii_rxd = self.rx.rxd
        self.xgmii_rxc = self.rx.rxc
