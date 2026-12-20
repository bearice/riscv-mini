"""Tunnel engine: VXLAN/IPIP/GRE decapsulation and encapsulation (eth_xgmac domain).

  arb_tun -> rewriter (inner TTL/Hop Limit - 1 for encapsulation)
          -> queue (StoreForwardFIFO, frames committed on their last beat)
          -> header engine (strip X bytes, prepend an Lh-byte header, realign)
          -> output register -> source (recirculated into a pipe's ingress)

The caller reserves queue space for every frame it classifies ACT_RECIRC
(router_top), so ``sink`` only ever waits on arbitration, never on the engine.
``pop_beat``/``pop_last`` report queue releases for that reservation.

Every operation is "output = H[0:Lh] ++ in[X:]":

  VXLAN decap   X = l4_offset + 16 (UDP + VXLAN), Lh = 0
  IPIP decap    X = l4_offset,               Lh = 14
  GRE decap     X = l4_offset + 4 (+4 key),  Lh = 14
  encap         X = l3_offset (inner Ethernet header removed), Lh = template length

The 14-byte header of an IPIP/GRE decapsulation is the outer DMAC/SMAC (the outer
DMAC is the router's, so the recirculated frame passes the MY_MAC check) and the
inner EtherType. E = X - Lh is always even: the realign shift is E mod 16 (0..14)
and floor(E / 16) input beats are skipped (E > 0) or -floor(E / 16) - 1 header-only
beats are inserted before the first input beat (E < 0).

Encapsulation templates (8, table TABLE_ENCAP, addr = template * 8 + word):
  words 0..5: header bytes 0..95, byte 0 in data0[7:0] (only the first Lh bytes used)
  word 7:     data0[0] valid, [2:1] kind (0 IPIP, 1 GRE, 2 VXLAN), [3] outer IPv6,
              [7:4] underlay tun_id (VIF key of the recirculated outer frame),
              [14:8] Lh (even, 34..84), [31:16] IPv4 header checksum of the template
              header with Total Length 0 (and Protocol 0 for IPIP)
The header is outer Ethernet (DMAC = router MAC: the outer frame is routed again on
recirculation, then MAC-rewritten and TTL-decremented by the egress rewriter, so the
stored TTL is one above the wire value) + IPv4 (ID 0) or IPv6 + nothing (IPIP), GRE
(4 or 8 bytes) or UDP + VXLAN + inner Ethernet (DMAC, SMAC). Per packet the engine
fills in: IPv4 Total Length and header checksum / IPv6 Payload Length, the IPIP
protocol (4/41), the GRE protocol type and VXLAN inner EtherType (0x0800/0x86DD),
the UDP length and source port (0xC000 | flow_hash[13:0]); UDP checksum stays 0.
Templates may be rewritten only while no frame uses them.

Dropped (``drop_inner``) before any output beat: frames whose output would be
shorter than an Ethernet header (14 bytes) and encapsulation with an invalid
template. A VLAN-tagged VXLAN inner frame is recirculated and dropped by the
pipeline (a recirculated frame never carries a VLAN tag).
"""
from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    L3_IPV6,
    TUN_GRE,
    TUN_VXLAN,
    packet_meta_layout,
)
from gateware.machines.mega138k_ae350.peripherals.router.rewriter import PacketRewriter
from gateware.machines.mega138k_ae350.peripherals.router.tun_fifo import StoreForwardFIFO

KIND_IPIP = 0
KIND_GRE = 1
KIND_VXLAN = 2

# per-frame side word, stored with every beat in the queue RAM (5 x 36-bit columns
# with the 133-bit beat); template fields (kind, outer v6, Lh) are read again from
# the template meta when the engine picks the frame up
SIDE_FIELDS = [
    ('tun', 4),       # tun_id of the recirculated frame
    ('rc', 2),        # its recirc_cnt
    ('e', 8),         # X - Lh (signed)
    ('out_len', 12),  # output frame length
    ('encap', 1),
    ('iv6', 1),       # inner datagram is IPv6
    ('tmpl', 3),
    ('sport', 14),
    ('vxchk', 1),     # VXLAN decap: check the inner Ethernet header
    ('bad', 1),       # cannot be processed: consume and drop
]
SIDE_W = sum(w for _, w in SIDE_FIELDS)
N_TMPL = 8
HDR_WORDS = 6


def _keep_mask(n):
    """Contiguous keep mask for an n-byte beat (n in 1..16)."""
    return Mux(n >= 16, 0xFFFF, (Constant(1, 17) << n) - 1)


def _put_be16(word, byte_off, val):
    """Statements writing a big-endian 16-bit value at ``byte_off`` of a 128-bit word."""
    return [word[8 * byte_off:8 * byte_off + 8].eq(val[8:16]),
            word[8 * byte_off + 8:8 * byte_off + 16].eq(val[0:8])]


class TunnelEngine(LiteXModule):
    def __init__(self, queue_depth=512, queue_frames=16):
        self.sink = stream.Endpoint(mac128_layout())
        self.sink_meta = Record(packet_meta_layout())

        self.source = stream.Endpoint(mac128_layout())
        self.source_tun_id = Signal(4)
        self.source_recirc = Signal(2)

        # template table writes (TABLE_ENCAP), at most one every two cycles
        self.tmpl_wr_en = Signal()
        self.tmpl_wr_adr = Signal(6)
        self.tmpl_wr_data = Signal(128)

        # queue release (reservation bookkeeping)
        self.pop_beat = Signal()
        self.pop_last = Signal()

        # counters
        self.drop_inner = Signal(32)
        self.frames_in = Signal(32)       # queue frames fully consumed by the engine
        self.sent = Signal(32)            # frames whose last beat left ``source``

        self.QUEUE_DEPTH = queue_depth
        self.QUEUE_FRAMES = queue_frames

        # ------------------------------------------------------------------
        # Template storage: header words in BSRAM, per-template meta in flops
        # ------------------------------------------------------------------
        t_valid = Array(Signal(name=f't_valid{i}') for i in range(N_TMPL))
        t_kind = Array(Signal(2, name=f't_kind{i}') for i in range(N_TMPL))
        t_v6 = Array(Signal(name=f't_v6{i}') for i in range(N_TMPL))
        t_utun = Array(Signal(4, name=f't_utun{i}') for i in range(N_TMPL))
        t_lh = Array(Signal(7, name=f't_lh{i}') for i in range(N_TMPL))
        t_csum = Array(Signal(16, name=f't_csum{i}') for i in range(N_TMPL))
        # 64 bits wide (2 BSRAM instead of 4): a 128-bit table word is written as two
        # halves on consecutive cycles, and the header load reads two halves per word.
        tmem = Memory(64, N_TMPL * 16, name='rtr_tun_tmpl')
        tw = tmem.get_port(write_capable=True)
        tr = tmem.get_port(async_read=False)
        self.specials += tmem, tw, tr
        wr_q = Signal()
        wr_q2 = Signal()
        wr_adr_q = Signal(6)
        wr_data_q = Signal(128)
        self.sync += [
            wr_q.eq(self.tmpl_wr_en),
            wr_q2.eq(wr_q),
            If(self.tmpl_wr_en, wr_adr_q.eq(self.tmpl_wr_adr), wr_data_q.eq(self.tmpl_wr_data)),
        ]
        self.comb += [
            tw.adr.eq(Cat(wr_q2, wr_adr_q)),
            tw.dat_w.eq(Mux(wr_q2, wr_data_q[64:128], wr_data_q[0:64])),
            tw.we.eq((wr_q | wr_q2) & (wr_adr_q[0:3] < HDR_WORDS)),
        ]
        wt = wr_adr_q[3:6]
        self.sync += If(wr_q & (wr_adr_q[0:3] == 7),
            t_valid[wt].eq(wr_data_q[0]),
            t_kind[wt].eq(wr_data_q[1:3]),
            t_v6[wt].eq(wr_data_q[3]),
            t_utun[wt].eq(wr_data_q[4:8]),
            t_lh[wt].eq(wr_data_q[8:15]),
            t_csum[wt].eq(wr_data_q[16:32]),
        )

        # ------------------------------------------------------------------
        # Front: inner TTL rewrite (encap) + per-frame side word, two flop stages
        # ------------------------------------------------------------------
        rw = PacketRewriter()
        self.submodules.rw = rw
        m = self.sink_meta
        self.comb += [
            self.sink.connect(rw.sink),
            rw.meta.raw_bits().eq(m.raw_bits()),
            rw.meta.rw_op.eq(Cat(0, m.rw_op[0] & m.rw_op[1], 0)),
        ]
        in_fire = Signal()
        self.comb += in_fire.eq(self.sink.valid & self.sink.ready)

        # stage R: decode the arbiter meta, aligned with the rewriter output beat
        encap = m.rw_op[0]
        ti = m.out_vlan[0:3]
        r = Record([('x', 7), ('lh', 7), ('pkt_len', 12)]
                   + [f for f in SIDE_FIELDS if f[0] not in ('e', 'out_len')])
        x_dec = Signal(7)
        self.comb += x_dec.eq(m.l4_offset + Mux(m.tunnel_type == TUN_VXLAN, 16,
                                                Mux(m.tunnel_type == TUN_GRE, Mux(m.gre_key, 8, 4), 0)))
        self.sync += If(in_fire,
            r.x.eq(Mux(encap, m.l3_offset, x_dec)),
            r.lh.eq(Mux(encap, t_lh[ti], Mux(m.tunnel_type == TUN_VXLAN, 0, 14))),
            r.pkt_len.eq(m.pkt_len),
            r.tun.eq(Mux(encap, t_utun[ti], m.tun_id)),
            r.rc.eq(m.recirc_cnt + 1),
            r.encap.eq(encap),
            r.iv6.eq(Mux(encap, m.l3_type == L3_IPV6, m.tun_inner_v6)),
            r.tmpl.eq(ti),
            r.sport.eq(m.flow_hash[0:14]),
            r.vxchk.eq(~encap & (m.tunnel_type == TUN_VXLAN)),
            r.bad.eq(encap & ~t_valid[ti]),
        )

        # stage W: queue write, registered (the reserved queue never backpressures, so the
        # PacketBuffer egress mux never reaches the queue BSRAM directly)
        q = StoreForwardFIFO(depth=queue_depth, side_width=1, side_depth=queue_frames,
                             name='rtr_tun_queue', reserved=True, beat_side_width=SIDE_W)
        self.submodules.queue = q
        w_valid = Signal()
        w_last = Signal()
        w_data = Signal(128, reset_less=True)
        w_keep = Signal(16, reset_less=True)
        w = Record(SIDE_FIELDS)
        e_w = Signal((8, True))
        len_w = Signal((14, True))
        self.comb += [e_w.eq(r.x - r.lh), len_w.eq(r.pkt_len + r.lh - r.x)]
        self.sync += [
            w_valid.eq(rw.source.valid),
            w_last.eq(rw.source.last),
            w_data.eq(rw.source.data),
            w_keep.eq(rw.source.keep),
            w.e.eq(e_w),
            w.out_len.eq(len_w),
            *[getattr(w, n).eq(getattr(r, n)) for n, _ in SIDE_FIELDS if n not in ('e', 'out_len', 'bad')],
            # odd or out-of-range offsets never occur, but stay safe; an output frame
            # shorter than an Ethernet header is dropped here, before its first beat
            w.bad.eq(r.bad | e_w[0] | (e_w > 7 * 16 - 2) | (len_w < 14)),
        ]
        self.comb += [
            rw.source.ready.eq(1),
            q.sink.valid.eq(w_valid),
            q.sink.last.eq(w_last),
            q.sink.data.eq(w_data),
            q.sink.keep.eq(w_keep),
            q.sink_side.eq(0),
            q.sink_beat_side.eq(w.raw_bits()),
            q.end_valid.eq(w_valid & w_last),
            q.end_ok.eq(1),
        ]

        # ------------------------------------------------------------------
        # Output register: every drop is decided before a frame's first output beat,
        # so the engine streams straight into the recirculation input.
        # ------------------------------------------------------------------
        o = stream.PipeValid(mac128_layout() + [('side', 6)])
        self.submodules.out_reg = o
        self.comb += [
            o.source.connect(self.source, omit={'side'}),
            self.source_tun_id.eq(o.source.side[0:4]),
            self.source_recirc.eq(o.source.side[4:6]),
        ]
        self.sync += If(self.source.valid & self.source.ready & self.source.last,
                        self.sent.eq(self.sent + 1))
        self.committed = self.sent

        # ------------------------------------------------------------------
        # Register stage between the queue and the engine. Last-beat byte arithmetic is
        # done before it from the queue's stored length and the frame's shift (stored
        # with the beat), so the realign/abort decision after it is compare-free.
        # ------------------------------------------------------------------
        qside = Record(SIDE_FIELDS)
        self.comb += qside.raw_bits().eq(q.source_beat_side)
        q_sh = qside.e[0:4]
        q_n = q.source_nbytes
        q_out_bytes = Signal(5)
        q_flush_n = Signal(5)
        self.comb += [
            q_out_bytes.eq(16 - q_sh + q_n),
            q_flush_n.eq(q_n - q_sh),
        ]
        pv = stream.PipeValid(mac128_layout() + [('side', SIDE_W), ('last_short', 1), ('out_bytes', 5),
                                                 ('flush_n', 5)])
        self.submodules.q_reg = pv
        self.comb += [
            pv.sink.valid.eq(q.source.valid),
            pv.sink.data.eq(q.source.data),
            pv.sink.keep.eq(q.source.keep),
            pv.sink.last.eq(q.source.last),
            pv.sink.side.eq(q.source_beat_side),
            pv.sink.last_short.eq(q_n <= q_sh),
            pv.sink.out_bytes.eq(q_out_bytes),
            pv.sink.flush_n.eq(q_flush_n),
            q.source.ready.eq(pv.sink.ready),
        ]
        # Reservation release, registered: one cycle late only holds a reservation longer.
        self.sync += [
            self.pop_beat.eq(q.source.valid & q.source.ready),
            self.pop_last.eq(q.source.valid & q.source.ready & q.source.last),
        ]
        qs = pv.source
        hs = Record(SIDE_FIELDS)
        self.comb += hs.raw_bits().eq(qs.side)

        # ------------------------------------------------------------------
        # Per-frame registers, latched when the engine picks up a frame (IDLE)
        # ------------------------------------------------------------------
        fr = Record(SIDE_FIELDS + [('kind', 2), ('v6', 1)])
        fr_pos = Signal()          # E >= 0: skip input beats
        fr_skip = Signal(3)
        fr_ins = Signal(3)         # header-only beats before the first input beat
        fr_csum_t = Signal(16)
        sh = fr.e[0:4]

        ST_IDLE, ST_LOAD, ST_INS, ST_RUN = range(4)
        state = Signal(2)
        ld = Signal(4)             # template half-word being read (LOAD)
        ld_h = Signal(4)           # half-word whose data arrives this cycle
        ld_hv = Signal()
        ld_w = Signal(3)           # word completed this cycle (high half arrives)
        ld_v = Signal()
        ld_lo = Signal(64, reset_less=True)

        idx = Signal(3)            # input beat index, saturating at 7
        hold = Signal(128, reset_less=True)
        flush = Signal()           # one extra output beat owed from hold
        flush_n = Signal(5)
        out_first = Signal(reset=1)
        rem = Signal(7)            # header bytes still to overlay
        hdr = [Signal(128, reset_less=True, name=f'hdr{i}') for i in range(HDR_WORDS)]

        e_q = hs.e[4:8]            # floor(E / 16), signed
        start = Signal()
        self.comb += start.eq((state == ST_IDLE) & qs.valid & ~flush)
        self.sync += If(start,
            *[getattr(fr, n).eq(getattr(hs, n)) for n, _ in SIDE_FIELDS],
            fr.kind.eq(t_kind[hs.tmpl]),
            fr.v6.eq(t_v6[hs.tmpl]),
            fr_pos.eq(~hs.e[7]),
            fr_skip.eq(e_q[0:3]),
            fr_ins.eq(Mux(hs.e[7], ~e_q[0:3], 0)),
            fr_csum_t.eq(t_csum[hs.tmpl]),
            rem.eq(Mux(hs.encap, t_lh[hs.tmpl], Mux(hs.vxchk, 0, 14))),
            state.eq(Mux(hs.encap & ~hs.bad, ST_LOAD, ST_RUN)),
            ld.eq(0),
        )

        # Per-packet header fields from the frame registers. The registered ones are
        # valid from the second LOAD cycle; the first patched word (1) completes in the
        # fifth.
        v_len = Signal(16)
        v_ulen = Signal(16)
        v_sum = Signal(17)
        v_fold = Signal(16)
        v_csum = Signal(16)
        v_et = Signal(16)
        v_proto = Signal(8)
        self.comb += [
            v_et.eq(Mux(fr.iv6, 0x86DD, 0x0800)),
            v_proto.eq(Mux(fr.iv6, 41, 4)),
            v_fold.eq(v_sum[0:16] + v_sum[16]),
            v_csum.eq(~v_fold),
        ]
        self.sync += [
            v_len.eq(fr.out_len - Mux(fr.v6, 54, 14)),
            v_ulen.eq(fr.out_len - Mux(fr.v6, 54, 34)),
            # one's-complement sum: no second end-around carry (out_len < 4096)
            v_sum.eq((~fr_csum_t & 0xFFFF) + fr.out_len - 14 + Mux(fr.kind == KIND_IPIP, v_proto, 0)),
        ]

        # template read + patch
        self.comb += [
            tr.adr.eq(Cat(ld, fr.tmpl)),
            ld_v.eq(ld_hv & ld_h[0]),
            ld_w.eq(ld_h[1:4]),
        ]
        self.sync += If(ld_hv & ~ld_h[0], ld_lo.eq(tr.dat_r))
        patched = Signal(128)
        v4 = ~fr.v6
        k_ipip = fr.kind == KIND_IPIP
        k_gre = fr.kind == KIND_GRE
        k_vx = fr.kind == KIND_VXLAN
        sport = Cat(fr.sport, Constant(0b11, 2))
        self.comb += [
            patched.eq(Cat(ld_lo, tr.dat_r)),
            If(ld_w == 1,
                If(v4,
                    *_put_be16(patched, 0, v_len),
                    *_put_be16(patched, 8, v_csum),
                    If(k_ipip, patched[56:64].eq(v_proto)),
                ).Else(
                    *_put_be16(patched, 2, v_len),
                    If(k_ipip, patched[32:40].eq(v_proto)),
                ),
            ),
            If(v4 & (ld_w == 2),
                If(k_gre, *_put_be16(patched, 4, v_et)),
                If(k_vx,
                    *_put_be16(patched, 2, sport),
                    *_put_be16(patched, 6, v_ulen),
                ),
            ),
            If(v4 & k_vx & (ld_w == 3), *_put_be16(patched, 14, v_et)),
            If(fr.v6 & (ld_w == 3),
                If(k_gre, *_put_be16(patched, 8, v_et)),
                If(k_vx,
                    *_put_be16(patched, 6, sport),
                    *_put_be16(patched, 10, v_ulen),
                ),
            ),
            If(fr.v6 & k_vx & (ld_w == 5), *_put_be16(patched, 2, v_et)),
        ]

        # ------------------------------------------------------------------
        # Realign + header overlay
        # ------------------------------------------------------------------
        # realigned beat: hold[sh:16] followed by cur[0:sh]; flush beat: hold[sh:16] alone
        joined = Signal(128)
        tail = Signal(128)
        self.comb += [
            Case(sh, {s: joined.eq(Cat(hold[8 * s:], qs.data[:8 * s]) if s else hold) for s in range(0, 16, 2)}
                 | {'default': joined.eq(0)}),
            Case(sh, {s: tail.eq(hold[8 * s:]) for s in range(0, 16, 2)} | {'default': tail.eq(0)}),
        ]

        ob = o.sink
        body = Signal(128)
        emit = Signal()            # input beat produces an output beat
        ins_beat = Signal()
        last_short = qs.last_short
        out_bytes = qs.out_bytes
        out_data = Signal(128)
        self.comb += [
            ins_beat.eq(state == ST_INS),
            emit.eq((state == ST_RUN) & qs.valid & ~flush & ~fr.bad & (~fr_pos | (idx > fr_skip))),
            If(flush, body.eq(tail)).Elif(ins_beat, body.eq(0)).Else(body.eq(joined)),
            out_data.eq(Cat(*[Mux(rem > j, hdr[0][8 * j:8 * j + 8], body[8 * j:8 * j + 8])
                              for j in range(16)])),
        ]
        self.comb += [
            ob.data.eq(out_data),
            ob.first.eq(out_first),
            ob.side.eq(Cat(fr.tun, fr.rc)),
            If(flush,
                ob.valid.eq(1),
                ob.keep.eq(_keep_mask(flush_n)),
                ob.last.eq(1),
                qs.ready.eq(0),
            ).Elif(ins_beat,
                ob.valid.eq(1),
                ob.keep.eq(0xFFFF),
                ob.last.eq(0),
                qs.ready.eq(0),
            ).Elif(emit,
                ob.valid.eq(1),
                ob.last.eq(qs.last & last_short),
                ob.keep.eq(Mux(qs.last & last_short, _keep_mask(out_bytes), 0xFFFF)),
                qs.ready.eq(ob.ready),
            ).Elif(state == ST_RUN,
                # stripped header beats (and frames we cannot process) are consumed silently
                qs.ready.eq(qs.valid),
            ).Else(
                qs.ready.eq(0),
            ),
        ]
        out_fire = Signal()
        self.comb += out_fire.eq(ob.valid & ob.ready)

        qs_fire = Signal()
        self.comb += qs_fire.eq(qs.valid & qs.ready)
        # Drop events are registered pulses; the statistics counter adds them a cycle
        # later (both can fire in one cycle).
        drop_runt = Signal()
        self.sync += [
            drop_runt.eq(0),
            self.drop_inner.eq(self.drop_inner + drop_runt),
        ]

        # Header shift register: template words shift in during LOAD; every output beat
        # shifts the next header word into hdr[0].
        self.sync += [
            If(ld_v | out_fire,
                *[hdr[i].eq(hdr[i + 1]) for i in range(HDR_WORDS - 1)],
                hdr[HDR_WORDS - 1].eq(patched),
            ),
            # IPIP/GRE decap: outer DMAC/SMAC + inner EtherType from the first input beat
            # (its output starts at input beat >= 2, E >= 20)
            If(qs_fire & (idx == 0) & ~fr.encap,
                hdr[0].eq(Cat(qs.data[0:96], v_et[8:16], v_et[0:8])),
            ),
            If(out_fire, rem.eq(Mux(rem > 16, rem - 16, 0))),
        ]

        # LOAD: issue reads for half-words 0..11; a word shifts in when its high half
        # arrives (one cycle after its read)
        self.sync += [
            ld_hv.eq(0),
            If(state == ST_LOAD,
                If(ld < 2 * HDR_WORDS,
                    ld.eq(ld + 1),
                    ld_hv.eq(1),
                    ld_h.eq(ld),
                ).Else(
                    # the last word shifts in this cycle
                    state.eq(Mux(fr_ins != 0, ST_INS, ST_RUN)),
                ),
            ),
            If(ins_beat & out_fire,
                fr_ins.eq(fr_ins - 1),
                If(fr_ins == 1, state.eq(ST_RUN)),
            ),
        ]

        self.sync += [
            If(qs_fire,
                hold.eq(qs.data),
                If(qs.last,
                    idx.eq(0),
                    self.frames_in.eq(self.frames_in + 1),
                    If(emit & ~last_short,
                        flush.eq(1),
                        flush_n.eq(qs.flush_n),
                    ).Else(
                        state.eq(ST_IDLE),
                    ),
                    # frame ended before producing any output (runt or unsupported)
                    If(~emit & out_first,
                        drop_runt.eq(1),
                    ),
                ).Elif(idx != 7,
                    idx.eq(idx + 1),
                ),
            ),
            If(out_fire,
                out_first.eq(ob.last),
                If(ob.last & flush,
                    flush.eq(0),
                    state.eq(ST_IDLE),
                ),
            ),
        ]
