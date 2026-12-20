"""Tunnel engine (P1: VXLAN decapsulation), 78.125 MHz eth_xgmac domain.

  arb_tun -> queue (StoreForwardFIFO, frames committed on their last beat)
          -> VXLAN decap (strip outer Ethernet/IP/UDP/VXLAN, realign)
          -> out_fifo (StoreForwardFIFO: a frame is published only once decap
             accepted it) -> source (recirculated into a pipe's ingress)

The caller reserves queue space for every frame it classifies ACT_RECIRC
(router_top), so ``sink`` only ever waits on arbitration, never on the engine.
``pop_beat``/``pop_last`` report queue releases for that reservation.

Outer header length is ``l4_offset + 16`` (UDP 8 + VXLAN 8): 50/54 bytes for
IPv4 (untagged/tagged), 70/74 for IPv6, i.e. skip 3 or 4 beats and shift the
rest by 2, 6 or 10 bytes. Other offsets are never classified (IPv4 IHL 5 and
IPv6 without extension headers only) and are dropped here defensively.
Inner frames that are VLAN-tagged or shorter than an Ethernet header are
dropped (``drop_inner``).
"""
from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.tun_fifo import StoreForwardFIFO

# side word carried with each queued frame
SIDE_W = 4 + 7      # tun_id | l4_offset


def _keep_bytes(keep):
    """Byte count of a contiguous-from-byte-0 keep mask (0..16)."""
    cnt = Signal(5)
    cases = {(1 << n) - 1: cnt.eq(n) for n in range(17)}
    cases['default'] = cnt.eq(16)
    return cnt, Case(keep, cases)


def _keep_mask(n):
    """Contiguous keep mask for an n-byte beat (n in 1..16)."""
    return Mux(n >= 16, 0xFFFF, (Constant(1, 17) << n) - 1)


class TunnelEngine(LiteXModule):
    def __init__(self, queue_depth=512, queue_frames=16, out_depth=512):
        self.sink = stream.Endpoint(mac128_layout())
        self.sink_tun_id = Signal(4)
        self.sink_l4_offset = Signal(7)

        self.source = stream.Endpoint(mac128_layout())
        self.source_tun_id = Signal(4)

        # queue release (reservation bookkeeping)
        self.pop_beat = Signal()
        self.pop_last = Signal()

        # counters
        self.drop_inner = Signal(32)
        self.frames_in = Signal(32)       # queue frames fully consumed by decap

        self.QUEUE_DEPTH = queue_depth
        self.QUEUE_FRAMES = queue_frames

        # ------------------------------------------------------------------
        # Queue
        # ------------------------------------------------------------------
        q = StoreForwardFIFO(depth=queue_depth, side_width=SIDE_W, side_depth=queue_frames,
                             name='rtr_tun_queue', reserved=True)
        self.submodules.queue = q
        # The reserved queue never backpressures, so the write side is a plain flop
        # stage: the PacketBuffer egress mux never reaches the queue BSRAM directly.
        w_valid = Signal()
        w_last = Signal()
        w_data = Signal(128, reset_less=True)
        w_keep = Signal(16, reset_less=True)
        w_side = Signal(SIDE_W, reset_less=True)
        self.comb += [
            self.sink.ready.eq(1),
            q.sink.valid.eq(w_valid),
            q.sink.last.eq(w_last),
            q.sink.data.eq(w_data),
            q.sink.keep.eq(w_keep),
            q.sink_side.eq(w_side),
            q.end_valid.eq(w_valid & w_last),
            q.end_ok.eq(1),
        ]
        self.sync += [
            w_valid.eq(self.sink.valid),
            w_last.eq(self.sink.last),
            w_data.eq(self.sink.data),
            w_keep.eq(self.sink.keep),
            w_side.eq(Cat(self.sink_tun_id, self.sink_l4_offset)),
        ]

        # ------------------------------------------------------------------
        # Output FIFO
        # ------------------------------------------------------------------
        o = StoreForwardFIFO(depth=out_depth, side_width=4, side_depth=8, name='rtr_tun_out')
        self.submodules.out_fifo = o
        self.comb += [
            o.source.connect(self.source),
            self.source_tun_id.eq(o.source_side),
        ]
        self.committed = o.committed
        self.sent = o.sent

        # ------------------------------------------------------------------
        # VXLAN decap
        # ------------------------------------------------------------------
        # Register stage between the queue and decap: the queue's side word (a 16-entry
        # FIFO read mux) is decoded into shift/skip before it, and decap logic starts
        # from flops. Queue reservations are released as beats leave the queue.
        q_l4_off = q.source_side[4:11]
        q_sh_sel = Signal(2)     # 0: shift 2, 1: shift 6, 2: shift 10, 3: unsupported
        q_skip = Signal(3)
        self.comb += Case(q_l4_off, {
            34: [q_sh_sel.eq(0), q_skip.eq(3)],     # 50 = 3*16 + 2
            38: [q_sh_sel.eq(1), q_skip.eq(3)],     # 54 = 3*16 + 6
            54: [q_sh_sel.eq(1), q_skip.eq(4)],     # 70 = 4*16 + 6
            58: [q_sh_sel.eq(2), q_skip.eq(4)],     # 74 = 4*16 + 10
            'default': [q_sh_sel.eq(3), q_skip.eq(7)],
        })
        # Byte-count arithmetic for the last beat is also done here, from the queue's
        # stored length, so the realign/abort decision after q_reg is compare-free.
        q_sh = Signal(5)
        q_n = q.source_nbytes
        q_out_bytes = Signal(5)
        q_flush_n = Signal(5)
        q_last_short = Signal()
        self.comb += [
            Case(q_sh_sel, {0: q_sh.eq(2), 1: q_sh.eq(6), 2: q_sh.eq(10), 'default': q_sh.eq(0)}),
            q_last_short.eq(q_n <= q_sh),
            q_out_bytes.eq(16 - q_sh + q_n),
            q_flush_n.eq(q_n - q_sh),
        ]
        pv = stream.PipeValid(mac128_layout() + [('sh_sel', 2), ('skip', 3), ('tun_id', 4),
                                                 ('last_short', 1), ('out_bytes', 5),
                                                 ('flush_n', 5), ('emit_runt', 1),
                                                 ('flush_runt', 1)])
        self.submodules.q_reg = pv
        self.comb += [
            pv.sink.valid.eq(q.source.valid),
            pv.sink.data.eq(q.source.data),
            pv.sink.keep.eq(q.source.keep),
            pv.sink.last.eq(q.source.last),
            pv.sink.sh_sel.eq(q_sh_sel),
            pv.sink.skip.eq(q_skip),
            pv.sink.tun_id.eq(q.source_side[0:4]),
            pv.sink.last_short.eq(q_last_short),
            pv.sink.out_bytes.eq(q_out_bytes),
            pv.sink.flush_n.eq(q_flush_n),
            pv.sink.emit_runt.eq(q_out_bytes < 14),
            pv.sink.flush_runt.eq(q_flush_n < 14),
            q.source.ready.eq(pv.sink.ready),
        ]
        # Reservation release, registered: one cycle late only holds a reservation longer.
        self.sync += [
            self.pop_beat.eq(q.source.valid & q.source.ready),
            self.pop_last.eq(q.source.valid & q.source.ready & q.source.last),
        ]
        qs = pv.source
        tun_id = qs.tun_id
        sh_sel = qs.sh_sel
        skip = qs.skip
        sh = Signal(5)
        self.comb += Case(sh_sel, {0: sh.eq(2), 1: sh.eq(6), 2: sh.eq(10), 'default': sh.eq(0)})

        idx = Signal(3)          # input beat index, saturating at 7
        hold = Signal(128, reset_less=True)
        flush = Signal()         # one extra output beat owed from hold
        flush_n = Signal(5)
        out_first = Signal(reset=1)
        bad = Signal()           # current output frame will be aborted


        # During a flush beat the queue has already popped the frame's last beat, so its
        # side word belongs to the next frame: the flush uses values latched at that pop.
        sh_sel_q = Signal(2)
        tun_id_q = Signal(4)
        flush_runt_q = Signal()
        self.sync += If(qs.valid & qs.ready, sh_sel_q.eq(sh_sel), tun_id_q.eq(tun_id),
                        flush_runt_q.eq(qs.flush_runt))

        # realigned beat: hold[sh:16] followed by cur[0:sh]; flush beat: hold[sh:16] alone
        joined = Signal(128)
        tail = Signal(128)
        self.comb += [
            Case(sh_sel, {k: joined.eq(Cat(hold[8 * s:], qs.data[:8 * s]))
                          for k, s in ((0, 2), (1, 6), (2, 10))} | {'default': joined.eq(0)}),
            Case(sh_sel_q, {k: tail.eq(hold[8 * s:])
                            for k, s in ((0, 2), (1, 6), (2, 10))} | {'default': tail.eq(0)}),
        ]

        ob = o.sink
        emit = Signal()          # input beat produces an output beat
        last_short = qs.last_short   # last input beat fits in this output beat
        out_bytes = qs.out_bytes
        inner_et = Signal(16)
        self.comb += [
            emit.eq(qs.valid & ~flush & (idx > skip) & (sh_sel != 3)),
            # inner EtherType: output bytes 12..13 of the first output beat
            inner_et.eq(Mux(flush, Cat(tail[8 * 13:8 * 14], tail[8 * 12:8 * 13]),
                            Cat(joined[8 * 13:8 * 14], joined[8 * 12:8 * 13]))),
            If(flush,
                ob.valid.eq(1),
                ob.data.eq(tail),
                ob.keep.eq(_keep_mask(flush_n)),
                ob.last.eq(1),
                qs.ready.eq(0),
            ).Elif(emit,
                ob.valid.eq(1),
                ob.data.eq(joined),
                ob.last.eq(qs.last & last_short),
                ob.keep.eq(Mux(qs.last & last_short, _keep_mask(out_bytes), 0xFFFF)),
                qs.ready.eq(ob.ready),
            ).Else(
                # header beats (and frames we cannot decapsulate) are consumed silently
                qs.ready.eq(qs.valid & ~flush),
            ),
        ]
        out_fire = Signal()
        first_bad = Signal()
        self.comb += [
            out_fire.eq(ob.valid & ob.ready),
            # first output beat: VLAN-tagged inner frame, or the whole inner frame is
            # shorter than an Ethernet header
            first_bad.eq(out_first & (
                (inner_et == 0x8100) | (inner_et == 0x88A8)
                | (ob.last & Mux(flush, flush_runt_q, qs.emit_runt)))),
        ]
        # The commit/abort decision reaches the FIFO one cycle after the last beat (its
        # contract allows any later cycle): the output-beat decode and inner-EtherType
        # compare end in flops instead of the side FIFO's write enable. The FIFO holds
        # the next frame's first beat for that cycle; the stripped outer-header beats
        # leave room for it.
        self.sync += [
            o.end_valid.eq(out_fire & ob.last),
            o.end_ok.eq(~bad & ~first_bad),
            o.sink_side.eq(Mux(flush, tun_id_q, tun_id)),
        ]
        in_fire = Signal()
        # Drop events are registered pulses; the statistics counter adds them a cycle
        # later (both can fire in one cycle).
        drop_runt = Signal()
        drop_abort = Signal()
        self.sync += [
            drop_runt.eq(0), drop_abort.eq(0),
            self.drop_inner.eq(self.drop_inner + drop_runt + drop_abort),
        ]
        self.comb += [
            in_fire.eq(qs.valid & qs.ready),
        ]
        self.sync += [
            If(in_fire,
                hold.eq(qs.data),
                If(qs.last,
                    idx.eq(0),
                    self.frames_in.eq(self.frames_in + 1),
                    If(emit & ~last_short,
                        flush.eq(1),
                        flush_n.eq(qs.flush_n),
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
                If(ob.last,
                    bad.eq(0),
                    flush.eq(0),
                    If(bad | first_bad, drop_abort.eq(1)),
                ).Elif(first_bad,
                    bad.eq(1),
                ),
            ),
        ]
