"""Store-and-forward frame FIFO with deferred commit/abort (tunnel engine output).

The writer streams a frame in, then decides its fate later (for WireGuard the
Poly1305 tag is only known after the last beat). Until that decision the frame
lives only in the uncommitted region of the ring:

- the reader starts a frame only when the committed-frame count is non-zero,
  so no beat of an undecided frame ever reaches ``source``;
- abort rolls the write pointer back to the frame start, so the next frame
  overwrites the rejected plaintext.

``sink.ready`` deasserts when the ring is full or when the previous frame is
still undecided (``sink`` stalls at the next first beat); the producer is
expected to stall, never to drop. ``end_valid``/``end_ok`` may arrive in the
cycle of ``sink.last`` or any later cycle; one decision per frame.

``sink_side`` (e.g. tun_id) is sampled with the decision and presented on
``source_side`` for the whole outgoing frame. ``sink_beat_side`` (``beat_side_width``
bits) is stored with every beat in the ring itself and comes out as
``source_beat_side`` with that beat: per-frame data that is known from the first beat
on costs a block-RAM column instead of side-FIFO flip-flops (GW5AST has no
distributed RAM).

Stream contract: keep is all-ones except on a frame's last beat, where it is
contiguous from byte 0; ``error`` is not stored (``source.error`` is 0); a frame
is at most ``depth - 1`` beats (the registered almost-full keeps one slot).
"""
from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout


class StoreForwardFIFO(LiteXModule):
    def __init__(self, depth=512, side_width=4, side_depth=8, name=None, reserved=False,
                 beat_side_width=0):
        # reserved: the producer reserves room (beats and frames) before writing and
        # decides each frame on its last beat, so sink.ready is constant 1.
        assert depth & (depth - 1) == 0 and side_depth & (side_depth - 1) == 0
        aw = (depth - 1).bit_length()

        self.sink = stream.Endpoint(mac128_layout())
        self.sink_side = Signal(side_width)
        self.sink_beat_side = Signal(max(beat_side_width, 1))
        self.end_valid = Signal()
        self.end_ok = Signal()

        self.source = stream.Endpoint(mac128_layout())
        self.source_nbytes = Signal(5)   # valid bytes of the head beat (16 unless last)
        self.source_side = Signal(side_width)
        self.source_beat_side = Signal(max(beat_side_width, 1))

        self.committed = Signal(32)     # frames published (drain fence)
        self.aborted = Signal(32)
        self.sent = Signal(32)          # frames whose last beat left ``source``

        # Entry: data | last | byte count - 1. Frame streams carry a partial keep only on
        # their last beat (contiguous from byte 0) and never set error here, so 133 bits
        # (4 x 36-bit BSRAM columns) instead of data | keep | error | last (146, 5 columns).
        ew = 128 + 1 + 4 + beat_side_width
        mem = Memory(ew, depth, name=name)
        self.specials += mem
        wp = mem.get_port(write_capable=True)
        rp = mem.get_port(has_re=True, async_read=False)
        self.specials += wp, rp

        # Per-frame side data FIFO, pushed on commit. side_depth bounds the number
        # of committed-but-unsent frames.
        side_fifo = stream.SyncFIFO([('side', side_width)], side_depth)
        self.submodules.side_fifo = side_fifo

        # ------------------------------------------------------------------
        # Write side
        # ------------------------------------------------------------------
        wr_ptr = Signal(aw + 1)
        frame_start = Signal(aw + 1)
        rd_free_ptr = Signal(aw + 1)     # first beat not yet released by the reader
        pending = Signal()               # a complete frame awaits its decision
        in_frame = Signal()              # beats of the current frame have been written

        # Registered almost-full: at most one beat is written per cycle, so a flag computed
        # from this cycle's pointers (one slot of margin) is safe to use next cycle and
        # keeps the pointer subtraction off sink.ready.
        used = Signal(aw + 1)            # modular: (aw+1)-bit pointers wrap
        full_r = Signal()
        side_ok_r = Signal(reset=1)
        self.comb += used.eq(wr_ptr - rd_free_ptr)
        self.sync += [
            full_r.eq(used >= depth - 1),
            side_ok_r.eq(side_fifo.level < side_depth - 1),
        ]

        # byte count - 1 of the incoming beat (keep is contiguous from byte 0)
        nb_m1 = Signal(4)
        self.comb += Case(self.sink.keep, {**{(1 << (n + 1)) - 1: nb_m1.eq(n) for n in range(16)},
                                           'default': nb_m1.eq(15)})

        decide = Signal()
        self.comb += [
            decide.eq(self.end_valid & (pending | (self.sink.valid & self.sink.ready & self.sink.last))),
            # Block the next frame's first beat until the current frame is decided, and
            # keep one side_fifo slot per frame.
            self.sink.ready.eq(1 if reserved else (~full_r & ~pending & (in_frame | side_ok_r))),
            wp.adr.eq(wr_ptr[:aw]),
            wp.dat_w.eq(Cat(self.sink.data, self.sink.last, nb_m1,
                            self.sink_beat_side[:beat_side_width] if beat_side_width else [])),
            wp.we.eq(self.sink.valid & self.sink.ready),
            side_fifo.sink.valid.eq(decide & self.end_ok),
            side_fifo.sink.side.eq(self.sink_side),
        ]
        # end pointer of the frame being decided: wr_ptr after this cycle's write
        end_ptr = Signal(aw + 1)
        self.comb += end_ptr.eq(wr_ptr + (self.sink.valid & self.sink.ready))

        self.sync += [
            If(self.sink.valid & self.sink.ready,
                wr_ptr.eq(wr_ptr + 1),
                in_frame.eq(~self.sink.last),
                If(self.sink.last & ~self.end_valid, pending.eq(1)),
            ),
            If(decide,
                pending.eq(0),
                If(self.end_ok,
                    frame_start.eq(end_ptr),
                    self.committed.eq(self.committed + 1),
                ).Else(
                    wr_ptr.eq(frame_start),
                    self.aborted.eq(self.aborted + 1),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # Read side: issue BSRAM reads only below the committed end pointer.
        # ------------------------------------------------------------------
        rd_ptr = Signal(aw + 1)
        commit_end = Signal(aw + 1)      # end pointer of all committed frames
        self.sync += If(decide & self.end_ok, commit_end.eq(end_ptr))

        # 3-slot output skid; reads issued only when a slot is guaranteed. A read lands
        # in the skid one cycle after issue and shows in sk_cnt the cycle after that, so
        # with registered-only issue terms (pop stays off the BSRAM address path) three
        # slots are what sustains one beat per cycle; occupancy never exceeds three.
        sk_data = [Signal(ew, reset_less=True) for _ in range(3)]
        sk_wr = Signal(2)
        sk_rd = Signal(2)
        sk_cnt = Signal(2)
        r1_valid = Signal()
        issue = Signal()
        pop = Signal()
        self.comb += [
            issue.eq((rd_ptr != commit_end) & ((sk_cnt + r1_valid) < 3)),
            rp.adr.eq(rd_ptr[:aw]),
            rp.re.eq(issue),
            pop.eq(self.source.valid & self.source.ready),
        ]
        head = Signal(ew)
        self.comb += [
            head.eq(Mux(sk_rd[1], sk_data[2], Mux(sk_rd[0], sk_data[1], sk_data[0]))),
            self.source.valid.eq(sk_cnt != 0),
            self.source.data.eq(head[:128]),
            self.source.last.eq(head[128]),
            self.source.keep.eq(Mux(head[128], (Constant(2, 18) << head[129:133]) - 1, 0xFFFF)),
            self.source_nbytes.eq(Mux(head[128], head[129:133] + 1, 16)),
            self.source.error.eq(0),
            self.source_side.eq(side_fifo.source.side),
            self.source_beat_side.eq(head[133:] if beat_side_width else 0),
            side_fifo.source.ready.eq(pop & self.source.last),
        ]
        out_first = Signal(reset=1)
        self.comb += self.source.first.eq(out_first)
        self.sync += [
            r1_valid.eq(issue),
            If(issue, rd_ptr.eq(rd_ptr + 1)),
            If(r1_valid,
                Case(sk_wr, {k: sk_data[k].eq(rp.dat_r) for k in range(3)}),
                sk_wr.eq(Mux(sk_wr == 2, 0, sk_wr + 1)),
            ),
            If(pop,
                sk_rd.eq(Mux(sk_rd == 2, 0, sk_rd + 1)),
                rd_free_ptr.eq(rd_free_ptr + 1),
                out_first.eq(self.source.last),
                If(self.source.last, self.sent.eq(self.sent + 1)),
            ),
            sk_cnt.eq(sk_cnt + r1_valid - pop),
        ]
