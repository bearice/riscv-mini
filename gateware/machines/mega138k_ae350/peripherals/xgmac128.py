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
from operator import or_, xor

from migen import *
from migen.genlib.cdc import MultiReg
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


def _or_tree(nodes):
    """Balanced OR of 1-bit expressions (a flat reduce becomes a carry chain)."""
    nodes = list(nodes)
    if not nodes:
        return Constant(0, 1)
    while len(nodes) > 1:
        nodes = [nodes[i] | nodes[i + 1] if i + 1 < len(nodes) else nodes[i]
                 for i in range(0, len(nodes), 2)]
    return nodes[0]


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
    """Stage 1 of pipelined variable CRC-32: advance by 0/4/8/12 bytes.

    ``length_hi`` is 2 bits: ``length[2:4]`` (advance by ``4 * length_hi`` bytes).
    The four candidates are independent flat XOR trees selected by one 4:1 mux,
    instead of two chained 8B/4B steps.
    Returns ``(crc_mid, data_rem_32b)`` for Stage 2 (2B -> 1B).
    """
    c_b = Signal(32)
    d_b = Signal(32)
    cands = [crc_in] + [crc32_step_expr(crc_in, data_in[:32 * n], 4 * n) for n in (1, 2, 3)]
    module.comb += [
        Case(length_hi, {n: [c_b.eq(cands[n]), d_b.eq(data_in[32 * n:32 * n + 32])]
                         for n in range(4)}),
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
        # Data registers carry no reset (only the control-lane registers reset to
        # all-control): the xgmii reset otherwise fans out to every data flop. After
        # reset release a beat of stale data with control set can at most produce
        # one errored frame, which the MAC drops.
        self.tx64_d = Signal(64, reset_less=True)
        self.tx64_c = Signal(8, reset=0xFF)

        self.rx128_d = Signal(128, reset=0x07070707070707070707070707070707)
        self.rx128_c = Signal(16, reset=0xFFFF)
        self.tx128_d = Signal(128)
        self.tx128_c = Signal(16)

        sync_fast = getattr(self.sync, xgmii_domain)
        sync_slow = getattr(self.sync, mac_domain)

        # 4 replicated REGISTERED phase detectors in the fast domain, each with its
        # own slow-domain toggle and fast-domain delayed copy, so every detector is a
        # local 3-flop loop (the slow->fast hop is a half-period path: a shared toggle
        # placed far from one bank failed it) and each tx/rx bank is driven purely by a
        # local fast-domain FF. All toggles reset together, so the copies are equal.
        phase = [Signal(name=f"gb_phase_{k}", reset=1) for k in range(4)]
        for k in range(4):
            slow_tog = Signal(name=f"gb_slow_tog_{k}")
            slow_tog.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            sync_slow += slow_tog.eq(~slow_tog)
            tog_d = Signal(name=f"gb_tog_d_{k}")
            tog_d.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            sync_fast += tog_d.eq(slow_tog)
            phase[k].attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            sync_fast += phase[k].eq(~(slow_tog ^ tog_d))

        # Data registers carry no domain reset (it fanned out to every bit from one
        # synchronizer FF). Instead each bank has a local registered clear, high
        # during reset and the first cycle after it (rx_lo / rx_pair_hi: the first
        # two cycles, see the RX input stage), that loads XGMII IDLE (0x07):
        # the control registers reset to all-control, so data must read as IDLE
        # until both have been reloaded, or a control lane could carry a random
        # code (a false /S/ on RX, an error block on TX). It maps to the sync
        # set/reset pins and fans out only within its bank.
        # One clear copy per 16 data bits (a single copy per bank failed timing).
        clr_all = []
        clr_late = []
        def _bank_clear(name, nbits, after=None):
            # ``after``: copies that are this clear one cycle earlier; this one then
            # stays high one cycle longer (reset and the first two cycles after it).
            copies = []
            for k in range(nbits // 16):
                c = Signal(reset=1, name=f"gb_clr_{name}_{k}")
                c.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
                copies.append(c)
                if after is None:
                    clr_all.append(c)
                else:
                    clr_late.append(c.eq(after[k]))
            return copies
        # The RX input stage has no clear of its own (below); its clear copies only
        # feed the two banks that load from it, whose clear lasts one cycle longer.
        clr_rx_in = _bank_clear("rx_in", 64)
        clr_rx_lo = _bank_clear("rx_lo", 64, after=clr_rx_in)
        clr_rx_pair_lo = _bank_clear("rx_pair_lo", 64)
        clr_rx_pair_hi = _bank_clear("rx_pair_hi", 64, after=clr_rx_in)
        clr_tx_hi, clr_tx_pre, clr_tx_out = _bank_clear("tx_hi", 64), _bank_clear("tx_pre", 64), _bank_clear("tx_out", 64)
        sync_fast += [c.eq(0) for c in clr_all]
        sync_fast += clr_late

        # 1-cycle input/output pipeline registers in xgmii_clk domain to break
        # long cross-chip routing hops between SerDes Quad 1 PCS and fabric MACs.
        # The RX input pair is a bare register (no clear, no reset). Its only loads,
        # rx_lo and rx_pair_hi, stay cleared one cycle longer, through the one cycle
        # in which a clear here would have made it read IDLE / all-control, and they
        # load exactly that value then. So no clear runs from a bank-local flop
        # across the PCS-to-gearbox span into a LUT in front of each bit, and the
        # register is free to sit anywhere along that span.
        rx64_d_q = Signal(64, reset_less=True)
        rx64_c_q = Signal(8, reset=0xFF, reset_less=True)
        rx64_d_q.attr.add(("syn_preserve", 1))
        rx64_c_q.attr.add(("syn_preserve", 1))
        sync_fast += [
            rx64_d_q.eq(self.rx64_d),
            rx64_c_q.eq(self.rx64_c),
        ]

        # RX: split into low/high halves with separate phase signals.
        rx_lo_d = Signal(64, reset_less=True)
        rx_lo_c = Signal(8, reset=0xFF)
        rx_pair_lo_d = Signal(64, reset_less=True)
        rx_pair_hi_d = Signal(64, reset_less=True)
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
            *[If(clr_rx_lo[k], rx_lo_d[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
            If(clr_rx_lo[0], rx_lo_c.eq(0xFF)),
            If(clr_rx_pair_lo[0], rx_pair_lo_c.eq(0xFF)),
            If(clr_rx_pair_hi[0], rx_pair_hi_c.eq(0xFF)),
            *[If(clr_rx_pair_lo[k], rx_pair_lo_d[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
            *[If(clr_rx_pair_hi[k], rx_pair_hi_d[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
        ]
        sync_slow += [
            self.rx128_d.eq(Cat(rx_pair_lo_d, rx_pair_hi_d)),
            self.rx128_c.eq(Cat(rx_pair_lo_c, rx_pair_hi_c)),
        ]

        # TX: separate phase signals for tx64_d/c and tx_hi_d/c + output pipe reg.
        tx_hi_d = Signal(64, reset_less=True)
        tx_hi_c = Signal(8, reset=0xFF)
        tx64_d_pre = Signal(64, reset_less=True)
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
            *[If(clr_tx_hi[k], tx_hi_d[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
            If(clr_tx_hi[0], tx_hi_c.eq(0xFF)),
            If(clr_tx_pre[0], tx64_c_pre.eq(0xFF)),
            # tx64_c needs no clr_tx_out term: clr_tx_out is high only in the cycle
            # after a reset cycle (or at power-up), and then tx64_c_pre already holds
            # 0xFF from its own reset. Without it the domain reset drives tx64_c's set
            # pin directly instead of through a reset|clear LUT (the failing path).
            *[If(clr_tx_pre[k], tx64_d_pre[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
            *[If(clr_tx_out[k], self.tx64_d[16 * k:16 * (k + 1)].eq(0x0707)) for k in range(4)],
        ]


XGMII_SEQ = 0x9C


class XGMIIRxMonitor(LiteXModule):
    """Character-level RX counters on the 128-bit XGMII stream, ahead of the MAC.

    The MAC only counts frames it saw end to end, so a frame whose start character
    never arrives disappears without trace. These counters come from the raw
    characters instead:

    * ``starts`` / ``terms``: /S/ and /T/ control characters (any lane);
    * ``err_beats``: beats holding an /E/ (0xFE) control character;
    * ``seq_beats``: beats holding a sequence ordered set (0x9C at lane 0/4/8/12),
      i.e. local/remote fault signalling from the PCS;
    * ``fifo_drops``: frames the RX frame FIFO dropped or truncated (``drop`` input).

    Detection, population count and accumulation are separate register stages.
    """
    def __init__(self, width=32):
        self.rxd = Signal(128)
        self.rxc = Signal(16)
        self.drop = Signal()
        self.starts = Signal(width)
        self.terms = Signal(width)
        self.err_beats = Signal(width)
        self.seq_beats = Signal(width)
        self.fifo_drops = Signal(width)

        lane = lambda i: self.rxd[8 * i:8 * (i + 1)]
        s_v, t_v = Signal(16, reset_less=True), Signal(16, reset_less=True)
        e_q, q_q, d_q = Signal(), Signal(), Signal()
        self.sync += [
            s_v.eq(Cat(*[self.rxc[i] & (lane(i) == XGMII_START) for i in range(16)])),
            t_v.eq(Cat(*[self.rxc[i] & (lane(i) == XGMII_TERM) for i in range(16)])),
            e_q.eq(Cat(*[self.rxc[i] & (lane(i) == XGMII_ERR) for i in range(16)]) != 0),
            q_q.eq(Cat(*[self.rxc[i] & (lane(i) == XGMII_SEQ) for i in (0, 4, 8, 12)]) != 0),
            d_q.eq(self.drop),
        ]
        def popcount(v):
            return sum(v[i] for i in range(len(v)))
        s_n, t_n = Signal(5, reset_less=True), Signal(5, reset_less=True)
        e_d, q_d, d_d = Signal(), Signal(), Signal()
        self.sync += [s_n.eq(popcount(s_v)), t_n.eq(popcount(t_v)),
                      e_d.eq(e_q), q_d.eq(q_q), d_d.eq(d_q)]
        self.sync += [
            self.starts.eq(self.starts + s_n),
            self.terms.eq(self.terms + t_n),
            self.err_beats.eq(self.err_beats + e_d),
            self.seq_beats.eq(self.seq_beats + q_d),
            self.fifo_drops.eq(self.fifo_drops + d_d),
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

        # /T/ is detected per raw lane before alignment (the previous beat's flags
        # are registered), so the 4-way alignment selects 16 of 32 one-bit flags
        # instead of muxing 128 data bits ahead of 16 byte compares.
        cur_term = Signal(16)
        prev_term = Signal(16)
        self.comb += cur_term.eq(Cat(*[self.rxc[i] & (self.rxd[8 * i:8 * (i + 1)] == XGMII_TERM)
                                       for i in range(16)]))
        self.sync += prev_term.eq(cur_term)
        win_term = Signal(32)
        aln_term = Signal(16)
        self.comb += [
            win_term.eq(Cat(prev_term, cur_term)),
            Case(shift_sel, {k: aln_term.eq(win_term[4 * k:4 * k + 16]) for k in range(4)}),
        ]
        is_term = [aln_term[i] for i in range(16)]
        is_ctrl_err = [Signal() for _ in range(16)]
        for i in range(16):
            self.comb += is_ctrl_err[i].eq(aln_c[i] & ~aln_term[i])

        # term_found and the start-window tests below are OR slices of the 32 raw-lane
        # /T/ flags: the first /T/ at or after raw lane 4 * shift_sel lies before raw
        # lane N exactly when any /T/ in win_term[4 * shift_sel:N] does (N clipped to
        # the aligned window), so ltN == term_found & (4 * shift_sel + term_pos < N).
        # The previous-beat slices are registered from cur_term next to prev_term, so
        # the start decision skips the term_pos priority encoder and a 5-bit compare.
        p16 = [Signal(name=f"term_p16_{j}") for j in range(4)]  # any(prev_term[4j:16])
        p12 = [Signal(name=f"term_p12_{j}") for j in range(3)]  # any(prev_term[4j:12])
        p8 = [Signal(name=f"term_p8_{j}") for j in range(2)]    # any(prev_term[4j:8])
        self.sync += [
            *[p16[j].eq(_or_tree(cur_term[i] for i in range(4 * j, 16))) for j in range(4)],
            *[p12[j].eq(_or_tree(cur_term[i] for i in range(4 * j, 12))) for j in range(3)],
            *[p8[j].eq(_or_tree(cur_term[i] for i in range(4 * j, 8))) for j in range(2)],
        ]
        c4, c8, c12 = [_or_tree(cur_term[i] for i in range(n)) for n in (4, 8, 12)]
        term_found = Signal()
        lt8, lt12, lt16, lt20, lt24 = [Signal(name=f"term_lt{n}") for n in (8, 12, 16, 20, 24)]
        self.comb += Case(shift_sel, {
            0: [term_found.eq(p16[0]), lt8.eq(p8[0]), lt12.eq(p12[0]),
                lt16.eq(p16[0]), lt20.eq(p16[0]), lt24.eq(p16[0])],
            1: [term_found.eq(p16[1] | c4), lt8.eq(p8[1]), lt12.eq(p12[1]),
                lt16.eq(p16[1]), lt20.eq(p16[1] | c4), lt24.eq(p16[1] | c4)],
            2: [term_found.eq(p16[2] | c8), lt8.eq(0), lt12.eq(p12[2]),
                lt16.eq(p16[2]), lt20.eq(p16[2] | c4), lt24.eq(p16[2] | c8)],
            3: [term_found.eq(p16[3] | c12), lt8.eq(0), lt12.eq(0),
                lt16.eq(p16[3]), lt20.eq(p16[3] | c4), lt24.eq(p16[3] | c8)],
        })
        term_pos = Signal(4)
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
        prev_s_at2 = Signal()
        prev_s_at3 = Signal()
        self.comb += accept_start.eq((~in_frame & ~pre_start) | (in_frame & term_found))

        # /T/ and the next /S/ can share a raw beat with /T/ beyond the aligned window
        # (raw lanes >= 4 * shift_sel): the /T/ only shows up a beat later, when the
        # /S/ has gone by. The /T/'s window lane (4 * shift_sel + term_pos) then is its
        # raw lane in the previous beat, so a /S/ that beat held at lane 8 or 12 still
        # follows it. Gaps this short (5-8 bytes) appear once PCS clock compensation
        # deletes idles from a DIC-minimum 9-byte IPG. ltN implies term_found; s_ok
        # only matters under accept_start, i.e. with ~in_frame or term_found.
        prev_s2_ok = in_frame & prev_s_at2 & lt8
        prev_s3_ok = in_frame & prev_s_at3 & lt12
        s_ok = [
            s_at[0] & (~in_frame | lt16),
            s_at[1] & (~in_frame | lt20),
            s_at[2] & (~in_frame | lt24),
            s_at[3],
        ]

        self.sync += [
            prev_s_at2.eq(s_at[2]),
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
                If(prev_s2_ok,
                    in_frame.eq(1),
                    first_beat.eq(1),
                    shift_sel.eq(0),
                ).Elif(prev_s3_ok,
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
        # crc_reg is re-seeded whenever no frame continues into the next beat, so
        # a first beat always sees 0xFFFFFFFF without a seed mux on s2_first.
        crc_reg = Signal(32, reset=0xFFFFFFFF)
        crc_in = crc_reg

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
            ).Else(
                crc_reg.eq(0xFFFFFFFF),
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

        # The tail beat of a frame that ends past byte 4 leaves one cycle after
        # its predecessor; it parks in hold_data (empty once its predecessor has
        # been sent). The next frame's first beat can load hold_data no earlier
        # than that flush cycle, while the flush still reads the old value.
        flush_valid = Signal()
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
        # The error counter counts one cycle late: the CRC tail + residue compare stays
        # off its 32-bit carry chain (it ends in one flop instead).
        crc_err_pulse = Signal()
        self.sync += [
            crc_err_pulse.eq(s3_valid & s3_term & total_err),
            If(crc_err_pulse, self.rx_crc_errors.eq(self.rx_crc_errors + 1)),
        ]

        self.sync += [
            self.source.valid.eq(0),
            self.source.last.eq(0),
            self.source.error.eq(0),
            flush_valid.eq(0),

            If(flush_valid,
                self.source.valid.eq(1),
                self.source.data.eq(hold_data),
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
                        hold_data.eq(s3_data),
                        flush_keep.eq(tpos_minus4_keep),
                        flush_err.eq(total_err),
                    ),
                ),
            ),
        ]


def tx_dic_schedule(rot, q):
    """Stage 0 schedule after a frame's last beat, in 4-byte units.

    ``rot`` is the frame's payload rotation r / 4 (payload byte 0 on lane r, /S/ on
    lane (r + 8) mod 16) and ``q`` = (dic + n) // 4 for the deficit idle count ``dic``
    and the last beat's n bytes. The next /S/ goes to 4 * floor((T + 12 + dic) / 4)
    for the /T/ position T (IEEE 802.3 46.3.1.4 DIC: IPG 9..15 bytes, average 12),
    the new dic is (dic + n) mod 4. Returns (idle beats before the next first beat,
    next rotation)."""
    return (rot + q + 6) // 4 - 1, (rot + 2 + q) % 4


class XGMAC128TX(LiteXModule):
    """128-bit 10GBASE-R XGMII Transmitter (78.125 MHz) with pipelined CRC & framing.

    Frames start on any 4-byte lane (0, 4, 8, 12) with a deficit idle count, so
    back-to-back frames leave an IPG of 9..15 bytes averaging 12: full line rate for
    every frame length (a 16-byte start alignment loses up to 12.5% at 64 bytes).

    Pipeline stages (every stage <= 6 LUT levels):
      Stage 0: Pad FSM (registers incoming stream, pads short frames to >= 60B) and
               DIC schedule: idle beats after each frame and the next rotation.
      Stage 1: Full 16B CRC-32 update + tail 8B->4B CRC-32.
      Stage 2: Tail 2B->1B CRC-32 -> registered ``s3_fcs``.
      Stage 3: 33-lane framing window of one beat: preamble / payload rotated to its
               lane / FCS / term / idle, from registered one-hot lane selects.
      Stage 4: merge with the carry word (previous window's upper half) -> XGMII.
    """
    def __init__(self):
        self.sink = stream.Endpoint(mac128_layout())
        self.txd = Signal(128, reset=0x07070707070707070707070707070707)
        self.txc = Signal(16, reset=0xFFFF)

        self.tx_frames = Signal(32)
        self.tx_bytes = Signal(32)

        # ------------------------------------------------------------------
        # Stage 0: Input register + automatic padding to >= 60 bytes + DIC schedule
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
            # keep_cnt < 12; keep is unary, so that is keep[11] clear.
            need_pad_this.eq((beat_idx == 3) & ~self.sink.keep[11]),
        ]
        eff_last_len = Signal(5)
        self.comb += eff_last_len.eq(Mux(need_pad_this, Constant(12, 5), keep_cnt))

        # DIC schedule (tx_dic_schedule), in 4-byte units: ``rot`` is the payload
        # rotation of the next frame (reset: /S/ on lane 0), ``dic`` the deficit idle
        # count. Both advance at each last beat; ``s1_rot`` holds the frame's rotation
        # from its first beat. q = (dic + n) // 4 counts the thresholds 4j - dic
        # (j = 1..4) the last beat's byte count n reaches; keep is unary, so n >= k is
        # keep[k - 1] and q needs no popcount. A padded last beat has n = 12.
        rot = Signal(2, reset=2)
        dic = Signal(2)
        s1_rot = Signal(2)
        thr = [Signal(name=f"dic_thr{j}") for j in range(4)]
        for j in range(4):
            self.comb += Case(dic, {d: thr[j].eq(self.sink.keep[4 * (j + 1) - d - 1]) for d in range(4)})
        q_last = Signal(3)
        self.comb += q_last.eq(Mux(need_pad_this, 3, (thr[0] + thr[1]) + (thr[2] + thr[3])))
        bub_last, rot_n_last = Signal(2), Signal(2)
        bub_pad, rot_n_pad = Signal(2), Signal(2)
        self.comb += [
            Case(Cat(rot, q_last), {rr | (qq << 2): [bub_last.eq(tx_dic_schedule(rr, qq)[0]),
                                                     rot_n_last.eq(tx_dic_schedule(rr, qq)[1])]
                                    for rr in range(4) for qq in range(5)}),
            Case(rot, {rr: [bub_pad.eq(tx_dic_schedule(rr, 3)[0]), rot_n_pad.eq(tx_dic_schedule(rr, 3)[1])]
                       for rr in range(4)}),
        ]
        dic_n_last = Signal(2)
        self.comb += dic_n_last.eq(dic + Mux(need_pad_this, 0, keep_cnt[:2]))

        in_fsm = FSM(reset_state="IDLE")
        self.submodules.in_fsm = in_fsm

        # Frame error (any beat with sink.error) accumulated alongside Stage 1. A
        # frame marked bad upstream (RX CRC error, truncated by the RX frame FIFO)
        # is sent with an inverted FCS so the link partner can never accept it.
        s1_err = Signal()
        self.sync += If(self.sink.valid & self.sink.ready,
            s1_err.eq(self.sink.error | (s1_err & ~in_fsm.ongoing("IDLE"))),
        )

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
                NextValue(s1_rot, rot),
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
                    # 0..2 idle beats before the next frame's first beat (DIC schedule).
                    NextValue(rot, rot_n_last),
                    NextValue(dic, dic_n_last),
                    NextValue(gap_cnt, bub_last),
                    If(bub_last == 0,
                        NextState("IDLE"),
                    ).Else(
                        NextState("GAP"),
                    ),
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
                # n = 12 keeps dic; always >= 1 idle beat.
                NextValue(rot, rot_n_pad),
                NextValue(gap_cnt, bub_pad),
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
        s2_err = Signal()
        s2_rot = Signal(2)

        self.sync += [
            s2_valid.eq(s1_valid),
            s2_rot.eq(s1_rot),
            s2_err.eq(s1_err),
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
        s2b_err = Signal()
        s2b_rot = Signal(2)

        self.sync += [
            s2b_valid.eq(s2_valid),
            s2b_rot.eq(s2_rot),
            s2b_err.eq(s2_err),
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
            # Good frame: FCS = ~CRC. Errored frame: FCS = CRC (always wrong).
            s3_fcs.eq(Mux(s2b_err, crc_final, ~crc_final)),
        ]

        # ------------------------------------------------------------------
        # Stage 3 lane selects, registered from the stage 2b beat flags, length and
        # rotation (own preserved copies, so the CRC tail muxes on s2b_len see no
        # extra load). A beat's 33-lane framing window starts at lane 0 of the word
        # it is merged into: payload byte i of the beat on lane r + i (r = 4 * rot),
        # and on the last beat (n bytes, p = r + n) the FCS on lanes p..p+3, /T/ on
        # lane p + 4 (lane 32 = lane 0 of the word after next, only for r=12, n=16)
        # and idle above it. A first beat with r >= 8 also carries the preamble on
        # lanes r - 8 .. r - 1; with r < 8 its /S/ word goes out one cycle earlier.
        # Frames are >= 4 beats (padding), so no beat is both first and last.
        # ------------------------------------------------------------------
        s2b_len_ctl = Signal(5)
        s2b_rot_ctl = Signal(2)
        for sig in (s2b_len_ctl, s2b_rot_ctl):
            sig.attr.add(("syn_preserve", 1))
        self.sync += [s2b_len_ctl.eq(s2_len), s2b_rot_ctl.eq(s2_rot)]
        p_ctl = Signal(6)
        self.comb += p_ctl.eq(Cat(Constant(0, 2), s2b_rot_ctl) + s2b_len_ctl)

        s3_fat = Signal(29)    # FCS byte 0 on lane l
        s3_tat = Signal(33)    # /T/ on lane l
        s3_iat = Signal(32)    # idle on lane l
        s3_pre0 = Signal()     # first beat, r = 8: preamble on lanes 0..7
        s3_pre4 = Signal()     # first beat, r = 12: preamble on lanes 4..11
        self.sync += [
            *[s3_fat[l].eq(s2b_last & (p_ctl == l)) for l in range(29)],
            *[s3_tat[l].eq(s2b_last & (p_ctl + 4 == l)) for l in range(33)],
            *[s3_iat[l].eq(s2b_last & (p_ctl + 4 < l)) for l in range(32)],
            s3_pre0.eq(s2b_first & (s2b_rot_ctl == 2)),
            s3_pre4.eq(s2b_first & (s2b_rot_ctl == 3)),
        ]
        # Rotation one-hot, one preserved copy per 4 window lanes (each copy feeds
        # <= 32 data bits instead of one flop fanning out to all 256).
        s3_rsel = []
        for g in range(8):
            rs = Signal(4, name=f"s3_rsel{g}")
            rs.attr.add(("syn_preserve", 1))
            self.sync += [rs[rr].eq(s2b_rot_ctl == rr) for rr in range(4)]
            s3_rsel.append(rs)

        preamble = [XGMII_START] + [ETH_PREAMBLE] * 6 + [ETH_SFD]
        win_d = []
        win_c = []
        for l in range(33):
            terms = []
            for rr in range(4):
                i = l - 4 * rr
                if 0 <= i < 16 and l < 32:
                    terms.append(Replicate(s3_rsel[l // 4][rr], 8) & s3_data[8 * i:8 * (i + 1)])
            for k in range(4):
                if 0 <= l - k < 29:
                    terms.append(Replicate(s3_fat[l - k], 8) & s3_fcs[8 * k:8 * (k + 1)])
            terms.append(Replicate(s3_tat[l], 8) & XGMII_TERM)
            ctl = [s3_tat[l]]
            if l < 32:
                terms.append(Replicate(s3_iat[l], 8) & XGMII_IDLE)
                ctl.append(s3_iat[l])
            if l < 8:
                terms.append(Replicate(s3_pre0, 8) & preamble[l])
            if 4 <= l < 12:
                terms.append(Replicate(s3_pre4, 8) & preamble[l - 4])
            if l == 0:
                ctl.append(s3_pre0)
            if l == 4:
                ctl.append(s3_pre4)
            win_d.append(reduce(or_, terms))
            win_c.append(reduce(or_, ctl))

        # Window registers. Lanes outside the frame are don't-care (stage 4 takes
        # them from the carry word or overwrites them), so they load every cycle
        # with no CE and no reset.
        f_lo_d = Signal(128, reset_less=True)
        f_lo_c = Signal(16, reset_less=True)
        f_hi_d = Signal(128, reset_less=True)
        f_hi_c = Signal(16, reset_less=True)
        f_tovf = Signal()
        self.sync += [
            f_lo_d.eq(Cat(*win_d[:16])),
            f_lo_c.eq(Cat(*win_c[:16])),
            f_hi_d.eq(Cat(*win_d[16:32])),
            f_hi_c.eq(Cat(*win_c[16:32])),
            f_tovf.eq(s3_tat[32]),
        ]

        # Stage 4 merge selects, per 4-lane group g, registered here:
        #  - window beat: group from the carry word below the frame's first new lane
        #    b (r, or r - 8 for a first beat with r >= 8), from the window above;
        #  - /S/ word (next stage 3 beat is a first beat with r < 8, /S/ on lane
        #    o = r + 8): carry below o, preamble from o (o = 12: the rest of the
        #    preamble goes into the carry word);
        #  - otherwise the carry word (frame tail / idle).
        # The schedule guarantees the carry word holds only idle at and above b / o.
        s3_rot = Signal(2)
        self.sync += s3_rot.eq(s2b_rot)
        b_q = Signal(2)
        self.comb += b_q.eq(Mux(s3_first & s3_rot[1], s3_rot - 2, s3_rot))
        sword = Signal()
        self.comb += sword.eq(s2b_valid & s2b_first & ~s2b_rot[1])
        o_q = Signal(2)
        self.comb += o_q.eq(Cat(s2b_rot[0], 1))     # o = 8 (2) or 12 (3)
        m_pb = Signal(4, reset=0xF)     # out of reset: the (idle) carry word
        m_f = Signal(4)
        m_pre = Signal(4)
        m_o12 = Signal()
        # carry <- window upper half; one preserved copy per 4-lane group (36 loads)
        m_pbn_f = [Signal(name=f"m_pbn_f{g}") for g in range(4)]
        for sig in m_pbn_f:
            sig.attr.add(("syn_preserve", 1))
        m_pbn_pre = Signal()    # carry <- preamble tail (o = 12)
        self.sync += [
            *[m_pb[g].eq(Mux(s3_valid, g < b_q, ~sword | (g < o_q))) for g in range(4)],
            *[m_f[g].eq(s3_valid & (g >= b_q)) for g in range(4)],
            *[m_pre[g].eq(~s3_valid & sword & (g >= o_q)) for g in range(4)],
            m_o12.eq(s2b_rot[0]),
            *[sig.eq(s3_valid) for sig in m_pbn_f],
            m_pbn_pre.eq(~s3_valid & sword & s2b_rot[0]),
        ]

        # ------------------------------------------------------------------
        # Stage 4: XGMII word = carry word merged with the window / preamble.
        # ------------------------------------------------------------------
        pb_d = Signal(128, reset=0x07070707070707070707070707070707)
        pb_c = Signal(16, reset=0xFFFF)
        pb_tovf = Signal()
        # Preamble lanes of an /S/ word: o = 8 -> lanes 8..15, o = 12 -> lanes 12..15.
        pre_d = [None] * 16
        pre_c = [None] * 16
        for l in range(8, 16):
            if l < 12:
                pre_d[l], pre_c[l] = Constant(preamble[l - 8], 8), Constant(int(l == 8), 1)
            else:
                pre_d[l] = Mux(m_o12, Constant(preamble[l - 12], 8), Constant(preamble[l - 8], 8))
                pre_c[l] = m_o12 if l == 12 else Constant(0, 1)
        out_d = []
        out_c = []
        for l in range(16):
            g = l // 4
            dt = [Replicate(m_pb[g], 8) & pb_d[8 * l:8 * (l + 1)],
                  Replicate(m_f[g], 8) & f_lo_d[8 * l:8 * (l + 1)]]
            ct = [m_pb[g] & pb_c[l], m_f[g] & f_lo_c[l]]
            if pre_d[l] is not None:
                dt.append(Replicate(m_pre[g], 8) & pre_d[l])
                ct.append(m_pre[g] & pre_c[l])
            out_d.append(reduce(or_, dt))
            out_c.append(reduce(or_, ct))
        # Carry word for the next cycle.
        pbn_d = []
        pbn_c = []
        for l in range(16):
            if l < 4:
                tail = Mux(pb_tovf, Constant(XGMII_TERM, 8), Constant(XGMII_IDLE, 8)) if l == 0 \
                    else Constant(XGMII_IDLE, 8)
                rest = Mux(m_pbn_pre, Constant(preamble[l + 4], 8), tail)
                rest_c = ~m_pbn_pre
            else:
                rest, rest_c = Constant(XGMII_IDLE, 8), Constant(1, 1)
            pbn_d.append(Mux(m_pbn_f[l // 4], f_hi_d[8 * l:8 * (l + 1)], rest))
            pbn_c.append(Mux(m_pbn_f[l // 4], f_hi_c[l], rest_c))
        self.sync += [
            self.txd.eq(Cat(*out_d)),
            self.txc.eq(Cat(*out_c)),
            pb_d.eq(Cat(*pbn_d)),
            pb_c.eq(Cat(*pbn_c)),
            pb_tovf.eq(m_pbn_f[0] & f_tovf),
        ]

        # The byte counter adds a registered increment (one cycle late) so the
        # 32-bit adder is not chained behind the length decode.
        tx_bytes_inc = Signal(5)
        self.sync += [
            self.tx_bytes.eq(self.tx_bytes + tx_bytes_inc),
            tx_bytes_inc.eq(Mux(s3_valid, Mux(s3_last, s3_len + 4, 16), 0)),
            If(s3_valid & s3_last, self.tx_frames.eq(self.tx_frames + 1)),
        ]


def mac128_packed_layout():
    """mac128 beat as stored in FIFO memory: the 16-bit keep becomes the byte count - 1
    of the beat (4 bits). With first/last added by the stream endpoint this is 135 bits,
    four 36-bit BSRAM columns instead of five for the 147-bit full beat."""
    return [
        ("data", 128),
        ("nb_m1", 4),
        ("error", 1),
    ]


class Mac128PackedFIFO(LiteXModule):
    """``fifo_cls`` (stream.SyncFIFO / AsyncFIFO) storing mac128 beats packed.

    Stream contract: keep is all-ones on every beat but the last, and contiguous from
    byte 0 with at least one byte on the last. Every mac128 producer in this design
    (XGMAC128RX, the router egress, RouterDMA inject, the tunnel engine) meets it.
    """
    def __init__(self, fifo_cls, depth, **kwargs):
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())
        self.submodules.fifo = fifo = fifo_cls(mac128_packed_layout(), depth, **kwargs)
        if hasattr(fifo, 'level'):
            self.level = fifo.level

        nb_m1 = Signal(4)
        keep = Signal(16)
        # Highest kept byte of a contiguous keep: byte i is the top one when keep[i] is
        # set and keep[i + 1] is not, so each nb_m1 bit is an OR of 8 such edges (two
        # LUT levels instead of a 16-way compare on the TX/RX write path).
        k = self.sink.keep
        edge = [k[i] & ~k[i + 1] for i in range(15)] + [k[15]]
        self.comb += [
            *[nb_m1[b].eq(reduce(or_, [edge[i] for i in range(16) if (i >> b) & 1])) for b in range(4)],
            fifo.sink.valid.eq(self.sink.valid),
            self.sink.ready.eq(fifo.sink.ready),
            fifo.sink.first.eq(self.sink.first),
            fifo.sink.last.eq(self.sink.last),
            fifo.sink.data.eq(self.sink.data),
            fifo.sink.nb_m1.eq(nb_m1),
            fifo.sink.error.eq(self.sink.error),

            Case(fifo.source.nb_m1, {n: keep.eq((1 << (n + 1)) - 1) for n in range(16)}),
            self.source.valid.eq(fifo.source.valid),
            fifo.source.ready.eq(self.source.ready),
            self.source.first.eq(fifo.source.first),
            self.source.last.eq(fifo.source.last),
            self.source.data.eq(fifo.source.data),
            self.source.keep.eq(Mux(fifo.source.last, keep, 0xFFFF)),
            self.source.error.eq(fifo.source.error),
        ]


class XGMAC128RxFrameFIFO(LiteXModule):
    """Elastic RX buffer behind the non-stallable XGMAC128RX output.

    ``sink.ready`` is always 1: the MAC cannot pause, so any downstream stall
    (frame-locked ingress arbiter, CPU inject, peer TX FIFO) must be absorbed
    here. Overflow is handled per frame, never per beat:
      - a frame is admitted only if, at its first beat, it is guaranteed room
        for ``reserve`` beats; otherwise the whole frame is dropped;
      - an admitted frame that still meets a nearly full FIFO (longer than
        ``reserve`` beats under a long stall) is truncated: the beat written is
        marked ``last`` + ``error`` and the rest of the frame is dropped.
    Downstream therefore never sees two frames merged or a frame without ``last``.
    XGMAC128TX sends errored frames with an inverted FCS, so a truncated frame
    looped back or cross-forwarded is never accepted on the wire.
    """
    def __init__(self, depth=256, reserve=128):
        assert 2 < reserve < depth - 4
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())
        self.dropped = Signal()     # pulses on the first beat of a dropped frame
        self.truncated = Signal()   # pulses on the truncating beat

        self.submodules.fifo = fifo = Mac128PackedFIFO(stream.SyncFIFO, depth, buffered=True)
        in_frame = Signal()
        dropping = Signal()
        start = Signal()
        admit = Signal()
        accept = Signal()
        truncate = Signal()
        self.comb += [
            self.sink.ready.eq(1),
            start.eq(~in_frame),
            # Admission leaves room for ``reserve`` beats below the truncation
            # threshold (depth - 2), so frames up to ``reserve`` beats are never cut.
            admit.eq(fifo.level <= depth - 2 - reserve),
            accept.eq(Mux(start, admit, ~dropping)),
            truncate.eq(accept & ~self.sink.last & (fifo.level >= depth - 2)),
            fifo.sink.valid.eq(self.sink.valid & accept),
            fifo.sink.data.eq(self.sink.data),
            fifo.sink.keep.eq(self.sink.keep),
            fifo.sink.first.eq(start),
            fifo.sink.last.eq(self.sink.last | truncate),
            fifo.sink.error.eq(self.sink.error | truncate),
            fifo.source.connect(self.source),
            self.dropped.eq(self.sink.valid & start & ~admit),
            self.truncated.eq(self.sink.valid & truncate),
        ]
        self.sync += If(self.sink.valid,
            in_frame.eq(~self.sink.last),
            If(start,
                dropping.eq(~admit),
            ),
            If(truncate,
                dropping.eq(1),
            ),
        )


class XGMAC128TxFrameFIFO(LiteXModule):
    """Frame-level store-and-forward FIFO in front of XGMAC128TX.

    XGMII has no way to pause inside a frame: a mid-frame ``valid`` bubble makes
    XGMAC128TX send a corrupt frame (the bubble beat goes out inside the frame,
    which the link partner drops on the FCS). A frame is therefore released only once its last
    beat is in the FIFO, so the MAC always reads it back-to-back. Frames longer
    than ``depth - 8`` beats (never produced by this design) fall back to
    cut-through instead of deadlocking.
    """
    def __init__(self, depth=256):
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())

        self.submodules.fifo = fifo = Mac128PackedFIFO(stream.SyncFIFO, depth, buffered=True)
        frames = Signal(max=depth + 2)
        in_frame = Signal()
        in_last = Signal()
        out_fire = Signal()
        gate = Signal()
        frames_nz = Signal()
        near_full = Signal()
        # Registered write-ready: the FIFO occupancy never reaches the upstream egress
        # arbiter / PacketBuffer read logic combinationally. level <= depth-3 last cycle
        # leaves room for the one write that ready_r may still admit this cycle.
        ready_r = Signal()
        self.sync += ready_r.eq(fifo.level < depth - 2)
        self.comb += [
            self.sink.connect(fifo.sink, omit={'valid', 'ready'}),
            fifo.sink.valid.eq(self.sink.valid & ready_r),
            self.sink.ready.eq(ready_r),
            in_last.eq(self.sink.valid & self.sink.ready & self.sink.last),
            gate.eq(in_frame | frames_nz | near_full),
            self.source.valid.eq(fifo.source.valid & gate),
            fifo.source.ready.eq(self.source.ready & gate),
            self.source.data.eq(fifo.source.data),
            self.source.keep.eq(fifo.source.keep),
            self.source.error.eq(fifo.source.error),
            self.source.first.eq(fifo.source.first),
            self.source.last.eq(fifo.source.last),
            out_fire.eq(self.source.valid & self.source.ready),
        ]
        # gate inputs are flops: frames_nz is exact (from the next count); near_full is
        # one cycle late, which the 8-beat margin absorbs (the FIFO cannot fill first).
        frames_next = Signal(max=depth + 2)
        self.comb += frames_next.eq(frames + in_last - (out_fire & self.source.last))
        self.sync += [
            frames.eq(frames_next),
            # == (frames_next != 0), flattened so the late BSRAM-output `last` only
            # passes one AND/OR level instead of the subtract + 9-bit compare.
            frames_nz.eq(in_last | (frames >= 2) |
                         ((frames == 1) & ~(out_fire & self.source.last))),
            near_full.eq(fifo.level >= depth - 8),
            If(out_fire,
                in_frame.eq(~self.source.last),
            ),
        ]



def _bin2gray(b):
    return b ^ (b >> 1)


def _gray2bin(module, g):
    """Combinational Gray -> binary: bit i is the XOR of Gray bits i and above."""
    n = len(g)
    b = Signal(n)
    module.comb += b.eq(Cat(*[reduce(xor, [g[j] for j in range(i, n)]) for i in range(n)]))
    return b


class Mac128AsyncFrameStore(LiteXModule):
    """Dual-clock mac128 FIFO that publishes whole frames only.

    The write side advances a *committed* pointer at a frame's last beat (or when
    ``commit`` is pulsed); only the committed pointer crosses to the read side, so
    the reader sees a frame once all of it is stored and then reads it back to back
    at its own clock, whichever side is faster.

    The committed pointer jumps by a whole frame, so it cannot cross as a Gray code:
    several bits change at once and a synchronizer can capture a mix of old and new
    bits for a cycle. The reader stops while its read pointer equals the committed
    one, so a mixed value that happened to equal it stalled the read for a cycle
    inside a frame (seen on the board as a 16-byte hole near the frame end, an FCS
    error at the link partner). It therefore crosses as a held bus with a toggle
    handshake: the write side loads ``com_x`` and toggles ``com_req`` only after the
    previous value was acknowledged, the read side samples ``com_x`` once the
    synchronized toggle arrives (``com_x`` has then been stable for the synchronizer
    delay) and returns the toggle. Frames committed while a transfer is in flight go
    with the next one. The read pointer still crosses as a Gray code (it moves by one).

    The write side has no backpressure of its own: ``sink.ready`` is 1 and the owner
    must keep ``sink.valid`` low when ``level_w`` says the store is full. ``level_w``
    is registered, counts every beat written up to the previous cycle, and is
    conservative (the synchronized read pointer lags).

    The read side registers nothing after the block RAM: ``source`` is the RAM output,
    so a pipeline register follows it in this design (rx_buf / tx_buf).
    """
    def __init__(self, depth, wdomain, rdomain):
        assert depth >= 8 and depth & (depth - 1) == 0
        aw = log2_int(depth)
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())
        self.commit = Signal()          # wdomain: publish everything written so far
        self.level_w = Signal(aw + 1)   # wdomain

        width = 128 + 4 + 1 + 1
        mem = Memory(width, depth)
        wp = mem.get_port(write_capable=True, clock_domain=wdomain)
        rp = mem.get_port(has_re=True, clock_domain=rdomain)
        self.specials += mem, wp, rp

        # Write side
        k = self.sink.keep
        edge = [k[i] & ~k[i + 1] for i in range(15)] + [k[15]]
        nb_m1 = Signal(4)
        wr = Signal(aw + 1)
        com = Signal(aw + 1)
        com_x = Signal(aw + 1)          # wdomain: held while a transfer is in flight
        com_req = Signal()              # wdomain toggle
        com_ack = Signal()              # rdomain toggle
        com_ack_w = Signal()
        self.specials += MultiReg(com_ack, com_ack_w, wdomain)
        self._com_x, self._com_req, self._com_ack, self._com_ack_w = com_x, com_req, com_ack, com_ack_w
        rd_g_w = Signal(aw + 1)
        self.specials += MultiReg(rd_g_w_src := Signal(aw + 1), rd_g_w, wdomain)
        rd_w = _gray2bin(self, rd_g_w)
        # The next pointer is wr + sink.valid and level_w its distance to rd_w. Both
        # outcomes (no write / one write) are computed from flops in parallel and
        # sink.valid, which arrives late through the owner's source mux, only picks
        # between them, so it no longer runs through the incrementer and the subtract
        # carry chain. Values are identical to wr_next = wr + valid on every cycle.
        # syn_keep holds the candidates as nets, so synthesis cannot fold the select
        # back in front of the arithmetic.
        wr_p1 = Signal(aw + 1)
        lvl_0 = Signal(aw + 1)
        lvl_1 = Signal(aw + 1)
        for n in (wr_p1, lvl_0, lvl_1):
            n.attr.add(('syn_keep', 1))
        self.comb += [
            *[nb_m1[b].eq(reduce(or_, [edge[i] for i in range(16) if (i >> b) & 1])) for b in range(4)],
            self.sink.ready.eq(1),
            wp.adr.eq(wr[:aw]),
            wp.dat_w.eq(Cat(self.sink.data, nb_m1, self.sink.error, self.sink.last)),
            wp.we.eq(self.sink.valid),
            wr_p1.eq(wr + 1),
            lvl_0.eq(wr - rd_w),
            lvl_1.eq(wr_p1 - rd_w),
        ]
        sync_w = getattr(self.sync, wdomain)
        sync_w += [
            If(self.sink.valid,
                wr.eq(wr_p1),
                If(self.sink.last | self.commit, com.eq(wr_p1)),
                self.level_w.eq(lvl_1),
            ).Else(
                If(self.commit, com.eq(wr)),
                self.level_w.eq(lvl_0),
            ),
            If((com_req == com_ack_w) & (com_x != com),
                com_x.eq(com),
                com_req.eq(~com_req),
            ),
        ]

        # Read side
        com_req_r = Signal()
        self.specials += MultiReg(com_req, com_req_r, rdomain)
        self._com_req_r = com_req_r
        com_r = Signal(aw + 1)
        rd = Signal(aw + 1)
        ov = Signal()
        adv = Signal()
        # rd + 1 and the Gray codes of rd and rd + 1 are kept as flops (loaded with rd),
        # so the pointer update and the Gray pointer sent to the write side only select
        # between flops: no incrementer or Gray conversion behind adv.
        rd_p1 = Signal(aw + 1, reset=1)
        rd_gray = Signal(aw + 1)
        rd_p1_gray = Signal(aw + 1, reset=1)          # Gray code of 1 is 1
        sync_r = getattr(self.sync, rdomain)
        self.comb += [
            adv.eq((rd != com_r) & (~ov | self.source.ready)),
            rp.adr.eq(rd[:aw]),
            rp.re.eq(adv),
        ]
        sync_r += [
            If(com_req_r != com_ack,
                com_r.eq(com_x),
                com_ack.eq(com_req_r),
            ),
            If(adv,
                rd.eq(rd_p1),
                rd_p1.eq(rd_p1 + 1),
                rd_gray.eq(rd_p1_gray),
                rd_p1_gray.eq(_bin2gray(rd_p1 + 1)),
            ),
            If(adv, ov.eq(1)).Elif(self.source.ready, ov.eq(0)),
            rd_g_w_src.eq(Mux(adv, rd_p1_gray, rd_gray)),
        ]
        o_nb_m1 = rp.dat_r[128:132]
        keep = Signal(16)
        self.comb += [
            Case(o_nb_m1, {n: keep.eq((1 << (n + 1)) - 1) for n in range(16)}),
            self.source.valid.eq(ov),
            self.source.data.eq(rp.dat_r[:128]),
            self.source.error.eq(rp.dat_r[132]),
            self.source.last.eq(rp.dat_r[133]),
            self.source.keep.eq(Mux(self.source.last, keep, 0xFFFF)),
        ]


class XGMAC128RxFrameFIFOAsync(LiteXModule):
    """XGMAC128RxFrameFIFO across clocks: written by the MAC in ``wdomain``, read by the
    forwarding engine in ``rdomain``. Same per-frame admission and truncation rules;
    frames are handed over store-and-forward (see Mac128AsyncFrameStore)."""
    def __init__(self, depth=512, reserve=128, wdomain='eth_xgmac', rdomain='rtr'):
        assert 2 < reserve < depth - 4
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())
        self.dropped = Signal()
        self.truncated = Signal()

        self.submodules.store = store = Mac128AsyncFrameStore(depth, wdomain, rdomain)
        in_frame = Signal()
        dropping = Signal()
        start = Signal()
        admit = Signal()
        accept = Signal()
        truncate = Signal()
        self.comb += [
            self.sink.ready.eq(1),
            start.eq(~in_frame),
            admit.eq(store.level_w <= depth - 2 - reserve),
            accept.eq(Mux(start, admit, ~dropping)),
            truncate.eq(accept & ~self.sink.last & (store.level_w >= depth - 2)),
            store.sink.valid.eq(self.sink.valid & accept),
            store.sink.data.eq(self.sink.data),
            store.sink.keep.eq(self.sink.keep),
            store.sink.last.eq(self.sink.last | truncate),
            store.sink.error.eq(self.sink.error | truncate),
            store.source.connect(self.source),
            self.dropped.eq(self.sink.valid & start & ~admit),
            self.truncated.eq(self.sink.valid & truncate),
        ]
        getattr(self.sync, wdomain).__iadd__(If(self.sink.valid,
            in_frame.eq(~self.sink.last),
            If(start, dropping.eq(~admit)),
            If(truncate, dropping.eq(1)),
        ))


class XGMAC128TxFrameFIFOAsync(LiteXModule):
    """XGMAC128TxFrameFIFO across clocks: written by the forwarding engine in ``wdomain``,
    read by the MAC in ``rdomain``. A frame is released only once its last beat is
    stored (Mac128AsyncFrameStore), so the MAC reads it back to back. Frames longer
    than ``depth - 8`` beats (never produced by this design) are published early,
    i.e. cut through, instead of deadlocking."""
    def __init__(self, depth=256, wdomain='rtr', rdomain='eth_xgmac'):
        self.sink = stream.Endpoint(mac128_layout())
        self.source = stream.Endpoint(mac128_layout())
        self.submodules.store = store = Mac128AsyncFrameStore(depth, wdomain, rdomain)
        # Registered write-ready, as in XGMAC128TxFrameFIFO: level_w (writes up to the
        # previous cycle) <= depth - 3 leaves room for the write ready_r admits now.
        ready_r = Signal()
        near_full = Signal()
        getattr(self.sync, wdomain).__iadd__([
            ready_r.eq(store.level_w < depth - 2),
            near_full.eq(store.level_w >= depth - 8),
        ])
        self.comb += [
            self.sink.connect(store.sink, omit={'valid', 'ready'}),
            store.sink.valid.eq(self.sink.valid & ready_r),
            self.sink.ready.eq(ready_r),
            store.commit.eq(near_full),
            store.source.connect(self.source),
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
