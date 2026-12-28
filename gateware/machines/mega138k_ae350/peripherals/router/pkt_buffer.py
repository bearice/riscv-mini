"""Store-and-Forward Circular Packet Buffer (eth_xgmac domain).

Features:
- Configurable BSRAM storage (the router uses 2048 x 128-bit = 32 KiB).
- Atomic bad-FCS / oversized-frame abort via frame-start write pointer rollback.
- Non-blocking ingress (``sink.ready`` is always 1) with SOP-level tail drop
  when free space < max_frame_beats (accounting for in-flight commit beats),
  preventing head-of-line stall back into XGMAC128RX.
- 1 beat/cycle (10 Gbps) AXI-Stream egress with 3-slot register skid buffer
  (0 BSRAM, cuts BSRAM DO & downstream ``source.ready`` timing cleanly).
"""
from functools import reduce
from operator import or_

from migen import *
from migen.genlib.fifo import _inc
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    ACT_DROP,
    packet_meta_layout,
)


def _desc_layout(addr_bits=10, beat_bits=8):
    return [
        ('start_ptr', addr_bits),
        ('beat_count', beat_bits),
        # bytes - 1 of the last beat: keep is contiguous from byte 0, and 4 bits instead
        # of 16 keep the descriptor within five 36-bit block-RAM columns
        ('last_nb', 4),
        ('meta_raw', sum(w for _, w in packet_meta_layout())),
    ]


def _keep_nb_m1(keep):
    """Byte count - 1 of a contiguous (thermometer) 16-bit keep, as OR trees."""
    edge = [keep[i] & ~keep[i + 1] for i in range(15)] + [keep[15]]
    return Cat(*[reduce(or_, [edge[i] for i in range(16) if (i >> b) & 1]) for b in range(4)])


def _nb_m1_keep(nb):
    """Thermometer keep of a beat with ``nb + 1`` bytes."""
    return Cat(*[nb >= i for i in range(16)])


class _DescFIFO(LiteXModule):
    """``stream.SyncFIFO(layout, depth, buffered=True)``, cycle-exact at its ports
    (``sink``, ``source``, ``level``) and with the same storage, built inline so the
    storage FIFO's empty and full decodes of its level are flops updated with the
    level. The pop enable (which also enables the level, the read pointer and the
    read port) is then one LUT from flops instead of a decode of the 6-bit level.

    ``peek`` (optional) maps the sink endpoint to a 1-bit property of an entry. It is
    kept in a 1-bit shadow of the storage (written with it, read asynchronously at the
    read pointer), so the flop ``peek_q`` equals it for the source entry whenever
    ``source.valid``, and ``peek_next`` is the value ``peek_q`` takes next cycle.
    """

    def __init__(self, layout, depth, peek=None):
        assert depth >= 2
        self.sink = sink = stream.Endpoint(layout)
        self.source = source = stream.Endpoint(layout)
        self.depth = depth
        self.level = Signal(max=depth + 2)

        # # #

        # Same packing as stream._FIFOWrapper
        description = sink.description
        fifo_layout = [
            ('payload', description.payload_layout),
            ('param', description.param_layout),
            ('first', 1),
            ('last', 1),
        ]
        fifo_in = Record(fifo_layout)
        fifo_out = Record(fifo_layout)
        self.comb += [
            fifo_in.first.eq(sink.first),
            fifo_in.last.eq(sink.last),
            fifo_in.payload.eq(sink.payload),
            fifo_in.param.eq(sink.param),
            source.first.eq(fifo_out.first),
            source.last.eq(fifo_out.last),
            source.payload.eq(fifo_out.payload),
            source.param.eq(fifo_out.param),
        ]

        # Storage FIFO (as migen SyncFIFO, fwft=False) holding q_level entries
        storage = Memory(layout_len(fifo_layout), depth)
        wrport = storage.get_port(write_capable=True, read_capable=False, mode=READ_FIRST)
        rdport = storage.get_port(async_read=False, has_re=True, mode=READ_FIRST)
        self.specials += storage, wrport, rdport
        produce = Signal(max=depth)
        consume = Signal(max=depth)
        q_level = Signal(max=depth + 1)
        q_ne = Signal()      # == (q_level != 0), updated with q_level
        q_full = Signal()    # == (q_level == depth), updated with q_level
        q_we = Signal()
        q_re = Signal()
        # Output register valid (SyncFIFOBuffered.readable)
        out_valid = Signal()
        self.comb += [
            sink.ready.eq(~q_full),
            q_we.eq(sink.valid & ~q_full),
            q_re.eq(q_ne & (~out_valid | source.ready)),
            wrport.adr.eq(produce),
            wrport.dat_w.eq(fifo_in.raw_bits()),
            wrport.we.eq(q_we),
            rdport.adr.eq(consume),
            rdport.re.eq(q_re),
            fifo_out.raw_bits().eq(rdport.dat_r),
            source.valid.eq(out_valid),
            self.level.eq(q_level + out_valid),
        ]
        self.sync += [
            If(q_we, _inc(produce, depth)),
            If(q_re, _inc(consume, depth)),
            If(q_we & ~q_re,
                q_level.eq(q_level + 1),
                q_ne.eq(1),
                q_full.eq(q_level == depth - 1),
            ).Elif(q_re & ~q_we,
                q_level.eq(q_level - 1),
                q_ne.eq(q_level != 1),
                q_full.eq(0),
            ),
            If(q_re,
                out_valid.eq(1),
            ).Elif(source.ready,
                out_valid.eq(0),
            ),
        ]
        # The storage holds an entry (a pop refills source within a cycle)
        self.q_ne = q_ne

        if peek is not None:
            # The read port only loads on q_re and otherwise holds its data (the source
            # entry), so peek_q follows it exactly. A read and a write never share an
            # address in one cycle (produce == consume only when empty, with no read, or
            # full, with no write).
            #
            # The flags are flip-flops with a read multiplexer, not a Memory. GW5AST has
            # no distributed RAM: GowinSynthesis merged an asynchronous-read 1-bit Memory
            # sharing the storage's write port into the storage block RAM and retimed the
            # read one cycle early. An entry written into an empty FIFO and popped in the
            # next cycle then read stale on the board (descriptor and flag), which the
            # simulator's true asynchronous read never shows.
            # One-hot copies of produce/consume (rotating with them) select the flag to
            # write and to read: no address decode in front of the write enables, and
            # the read is an AND-OR of the flags instead of a binary multiplexer.
            self.peek_q = Signal()
            self.peek_next = Signal()
            flags = Signal(depth, name='peek_flags')
            p_oh = Signal(depth, reset=1, name='peek_produce_oh')
            c_oh = Signal(depth, reset=1, name='peek_consume_oh')
            self.sync += [
                If(q_we, p_oh.eq(Cat(p_oh[-1], p_oh[:-1]))),
                If(q_re, c_oh.eq(Cat(c_oh[-1], c_oh[:-1]))),
            ]
            for i in range(depth):
                self.sync += If(q_we & p_oh[i], flags[i].eq(peek(sink)))
            self.comb += self.peek_next.eq(Mux(q_re, (flags & c_oh) != 0, self.peek_q))
            self.sync += self.peek_q.eq(self.peek_next)


class PacketBuffer(LiteXModule):
    """Store-and-forward 128-bit packet buffer with atomic error abort."""

    def __init__(self, depth_beats=512, max_frame_beats=99, meta_depth=32, name_prefix='pktbuf',
                 commit_delay=0):
        assert (depth_beats & (depth_beats - 1)) == 0
        # has_room resets to 1: an empty buffer must hold one maximum frame and descriptor
        assert depth_beats >= max_frame_beats and meta_depth > 3
        addr_bits = (depth_beats - 1).bit_length()
        beat_bits = max_frame_beats.bit_length() + 1
        meta_width = sum(w for _, w in packet_meta_layout())

        # Ingress stream (never stalls: ready is tied to 1)
        self.sink = stream.Endpoint(mac128_layout())
        # Metadata for a frame, valid commit_delay cycles after its commit (the cycle after
        # sink.last), sampled when the delayed descriptor is pushed (PacketParser + Policy)
        self.meta_in = Record(packet_meta_layout())

        # Egress stream + sideband metadata (stable throughout the frame)
        self.source = stream.Endpoint(mac128_layout())
        self.source_meta = Record(packet_meta_layout())

        # Status & counters (eth_xgmac domain)
        self.used_beats = Signal(addr_bits + 1)
        self.rx_ok_frames = Signal(32)
        self.rx_buf_drops = Signal(32)
        self.rx_err_drops = Signal(32)
        self.policy_drops = Signal(32)
        # Frames retired from the queue (policy-dropped at the head, or last beat handed
        # downstream). With rx_ok_frames this gives software an exact drain fence.
        self.frames_done = Signal(32)

        # ------------------------------------------------------------------
        # Data BSRAM (1024 x 128-bit = 16 KiB)
        # ------------------------------------------------------------------
        mem = Memory(128, depth_beats, name=f'{name_prefix}_data')
        self.specials += mem
        wr_port = mem.get_port(write_capable=True)
        rd_port = mem.get_port(has_re=True, async_read=False)
        self.specials += wr_port, rd_port

        # Descriptor / Metadata FIFO (stream.SyncFIFO(buffered=True) behaviour), with the
        # head's "action != ACT_DROP" also kept as a flop (peek_q / peek_next)
        act_lo = 0
        for fname, fwidth in packet_meta_layout():
            if fname == 'action':
                break
            act_lo += fwidth
        act_hi = act_lo + dict(packet_meta_layout())['action']
        meta_fifo = _DescFIFO(_desc_layout(addr_bits, beat_bits), depth=meta_depth,
                              peek=lambda s: s.meta_raw[act_lo:act_hi] != ACT_DROP)
        self.submodules.meta_fifo = meta_fifo

        # ------------------------------------------------------------------
        # Write Side (Store-and-Forward with Atomic Abort)
        # ------------------------------------------------------------------
        self.comb += self.sink.ready.eq(1)

        wr_ptr = Signal(addr_bits)
        wr_frame_start = Signal(addr_bits)
        wr_beat_cnt = Signal(beat_bits)
        sop = Signal(reset=1)
        dropping = Signal()
        # == (wr_beat_cnt >= max_frame_beats), a flop updated with wr_beat_cnt, so the
        # BSRAM write enable and the write-side register enables carry no compare
        beat_ovf = Signal(reset=int(0 >= max_frame_beats))

        # 1-cycle registered commit pulse (the cycle after sink.last)
        commit_valid = Signal()
        commit_start = Signal(addr_bits)
        commit_beats = Signal(beat_bits)
        commit_nb = Signal(4)

        # commit_delay: the caller's registered policy pipeline delivers meta_in this many
        # cycles after the parser; the descriptor waits in a matching delay line.
        dl_valid = [commit_valid]
        dl_start = [commit_start]
        dl_beats = [commit_beats]
        dl_keep = [commit_nb]
        for _ in range(commit_delay):
            v, st, bt, kp = Signal(), Signal(addr_bits), Signal(beat_bits), Signal(4)
            self.sync += [v.eq(dl_valid[-1]), st.eq(dl_start[-1]), bt.eq(dl_beats[-1]), kp.eq(dl_keep[-1])]
            dl_valid.append(v); dl_start.append(st); dl_beats.append(bt); dl_keep.append(kp)
        out_valid, out_start, out_beats, out_keep = dl_valid[-1], dl_start[-1], dl_beats[-1], dl_keep[-1]
        # A descriptor is pushed next cycle (sampling meta_in, which the caller registers
        # this cycle): only committed frames, never ones dropped for room or a bad FCS.
        self.commit_next = Signal()
        if commit_delay >= 1:
            self.comb += self.commit_next.eq(dl_valid[-2])

        # Must-Fix 1: a commit's beats count as used from the cycle after commit_valid
        # (used_beats reserves them before the delayed push), and descriptors still in the
        # delay line are tracked in pending_descs, so a 0-gap back-to-back SOP never
        # over-commits. has_room(t+1) is a registered compare of a constant with bounds
        # registered at t-1, so no adder sits in front of the compare:
        #   used(t) + beats_now(t) <= used(t-1) + beats_now(t-1) + next_beats(t-1)
        #     (a commit at t is the frame that ended at t-1; frees only lower it)
        #   next_beats(t) <= 1 after a last beat (the next frame may be 1 beat), else
        #     <= wr_beat_cnt(t-1) + 2 mid-frame, else 2
        # and likewise for descriptors. Frees and FIFO pops are ignored, so the flag can
        # only be conservative (by a couple of beats and cycles).
        has_room = Signal(reset=1)
        pending_descs = Signal(max=commit_delay + 2)
        self.sync += pending_descs.eq(pending_descs + commit_valid - out_valid)
        last_now = Signal()
        next_beats = Signal(beat_bits)
        beats_now = Signal(beat_bits)
        nb_bound = Signal(beat_bits + 1)
        beats_bound = Signal(addr_bits + 3)
        descs_bound = Signal(max=meta_depth + commit_delay + 8)
        self.comb += [
            last_now.eq(self.sink.valid & self.sink.last),
            next_beats.eq(Mux(last_now, Mux(sop, 1, wr_beat_cnt + 1), 0)),
            beats_now.eq(Mux(commit_valid, commit_beats, 0)),
            nb_bound.eq(Mux(last_now, next_beats + 1, Mux(sop, 2, wr_beat_cnt + 2))),
        ]
        self.sync += [
            beats_bound.eq(self.used_beats + beats_now + nb_bound),
            descs_bound.eq(meta_fifo.level + pending_descs + commit_valid + last_now + 1),
            has_room.eq((beats_bound + max_frame_beats <= depth_beats)
                        & (descs_bound < (meta_depth - 2))),
        ]

        # Effective drop decision on current beat
        cur_drop = Signal()
        cur_overflow = Signal()
        self.comb += [
            cur_drop.eq(Mux(sop, ~has_room, dropping)),
            cur_overflow.eq(~sop & ~dropping & beat_ovf),
            wr_port.adr.eq(wr_ptr),
            wr_port.dat_w.eq(self.sink.data),
            wr_port.we.eq(self.sink.valid & ~cur_drop & ~cur_overflow),
        ]

        # Track beats added/freed each cycle to update used_beats accurately
        beats_added = Signal(beat_bits)
        beats_freed = Signal(beat_bits)

        self.sync += [
            commit_valid.eq(0),
            If(self.sink.valid,
                If(sop,
                    If(~has_room,
                        self.rx_buf_drops.eq(self.rx_buf_drops + 1),
                        If(~self.sink.last,
                            sop.eq(0),
                            dropping.eq(1),
                        ),
                    ).Else(
                        If(self.sink.last,
                            # Single-beat frame (<= 16 bytes)
                            If(self.sink.error,
                                self.rx_err_drops.eq(self.rx_err_drops + 1),
                            ).Else(
                                wr_ptr.eq(wr_ptr + 1),
                                wr_frame_start.eq(wr_ptr + 1),
                                commit_valid.eq(1),
                                commit_start.eq(wr_ptr),
                                commit_beats.eq(1),
                                commit_nb.eq(_keep_nb_m1(self.sink.keep)),
                            ),
                        ).Else(
                            sop.eq(0),
                            dropping.eq(0),
                            wr_frame_start.eq(wr_ptr),
                            wr_ptr.eq(wr_ptr + 1),
                            wr_beat_cnt.eq(1),
                            beat_ovf.eq(int(1 >= max_frame_beats)),
                        ),
                    ),
                ).Else(
                    If(dropping,
                        If(self.sink.last,
                            sop.eq(1),
                            dropping.eq(0),
                        ),
                    ).Elif(cur_overflow,
                        # Frame exceeded max_frame_beats: roll back write pointer
                        wr_ptr.eq(wr_frame_start),
                        self.rx_err_drops.eq(self.rx_err_drops + 1),
                        If(self.sink.last,
                            sop.eq(1),
                            dropping.eq(0),
                        ).Else(
                            dropping.eq(1),
                        ),
                    ).Else(
                        If(self.sink.last,
                            sop.eq(1),
                            If(self.sink.error,
                                # Bad FCS: atomic rollback to wr_frame_start
                                wr_ptr.eq(wr_frame_start),
                                self.rx_err_drops.eq(self.rx_err_drops + 1),
                            ).Else(
                                wr_ptr.eq(wr_ptr + 1),
                                wr_frame_start.eq(wr_ptr + 1),
                                commit_valid.eq(1),
                                commit_start.eq(wr_frame_start),
                                commit_beats.eq(wr_beat_cnt + 1),
                                commit_nb.eq(_keep_nb_m1(self.sink.keep)),
                            ),
                        ).Else(
                            wr_ptr.eq(wr_ptr + 1),
                            wr_beat_cnt.eq(wr_beat_cnt + 1),
                            # wr_beat_cnt < max_frame_beats here, so the + 1 cannot wrap
                            beat_ovf.eq(wr_beat_cnt >= max_frame_beats - 1),
                        ),
                    ),
                ),
            ),
        ]

        # Push committed frame descriptor + parser/policy metadata into meta_fifo
        self.comb += [
            meta_fifo.sink.valid.eq(out_valid),
            meta_fifo.sink.start_ptr.eq(out_start),
            meta_fifo.sink.beat_count.eq(out_beats),
            meta_fifo.sink.last_nb.eq(out_keep),
            meta_fifo.sink.meta_raw.eq(self.meta_in.raw_bits()),
            beats_added.eq(Mux(commit_valid, commit_beats, 0)),
        ]
        # Counted at commit (not at the delayed push): a frame commits no later than its
        # policy lookup, so the drain fence covers every frame that may have used a table
        # entry before a write. frames_done still counts it once it leaves (or is dropped).
        self.sync += If(commit_valid, self.rx_ok_frames.eq(self.rx_ok_frames + 1))

        # ------------------------------------------------------------------
        # Read Side: Registered BSRAM Reader + 3-slot Register Skid (0 BSRAM!)
        # ------------------------------------------------------------------
        # Stage R0 issues rd_port.adr (1-cycle BSRAM latency -> rd_port.dat_r).
        # Stage R1 captures rd_port.dat_r into a 3-entry FF skid buffer so:
        # 1) BSRAM DO never drives downstream combinational logic, and
        # 2) ``can_issue`` depends ONLY on the local ring occupancy (zero
        #    combinational path from downstream ``source.ready`` to BSRAM RE),
        #    while sustaining 1 beat/cycle (10 Gbps) zero-bubble throughput.
        # The skid is a 3-slot ring: a beat from the BSRAM is written into the slot
        # at sk_wr (CE = local r1_valid only) and a pop only advances sk_rd, so the
        # downstream ``source.ready`` never fans out to the 3 x 147 data flops.
        sk_data = [Signal(128, reset_less=True) for _ in range(3)]
        sk_keep = [Signal(16, reset_less=True) for _ in range(3)]
        sk_first = [Signal(reset_less=True) for _ in range(3)]
        sk_last = [Signal(reset_less=True) for _ in range(3)]
        sk_wr = Signal(2)
        sk_rd = Signal(2)
        sk_rd.attr.add(('syn_maxfan', 32))   # selects 147 output bits + meta per port
        sk_cnt = Signal(2)

        cur_meta_raw = Signal(meta_width)
        self.comb += self.source_meta.raw_bits().eq(cur_meta_raw)

        rd_active = Signal()
        rd_ptr = Signal(addr_bits)
        rd_rem = Signal(beat_bits)
        rd_rem1 = Signal()      # == (rd_rem == 1), a flop updated with rd_rem
        rd_first = Signal()
        rd_last_nb = Signal(4)
        rd_draining = Signal()  # waiting for skid to drain last beat of current frame

        # Pipeline register matching 1-cycle BSRAM read latency
        r1_valid = Signal()
        r1_first = Signal()
        r1_last = Signal()
        r1_keep = Signal(16)

        skid_pop = Signal()
        src_last_fire = Signal()
        done_inc = Signal(2)
        can_issue = Signal()
        issue_read = Signal()
        self.comb += [
            self.source.valid.eq(sk_cnt != 0),
            Case(sk_rd, {k: [
                self.source.data.eq(sk_data[k]),
                self.source.keep.eq(sk_keep[k]),
                self.source.first.eq(sk_first[k]),
                self.source.last.eq(sk_last[k]),
            ] for k in range(3)}),
            self.source.error.eq(0),
            skid_pop.eq((sk_cnt != 0) & self.source.ready),
            src_last_fire.eq(self.source.valid & self.source.ready & self.source.last),
            # Completely decoupled from source.ready: with at most 1 beat held,
            # at most 2 beats (r1 + this new read) can still arrive, filling the
            # ring even if source.ready drops to 0 on the very same cycle.
            can_issue.eq(sk_cnt <= 1),
            issue_read.eq(rd_active & can_issue),
            rd_port.adr.eq(rd_ptr),
            rd_port.re.eq(issue_read),
        ]

        # Descriptor pops (the FIFO pops on head_pop):
        #   head_pop  = ~rd_active & ~rd_draining & meta_fifo.source.valid
        #   start_pop = head_pop & (head action != ACT_DROP)   (start reading the frame)
        #   drop_pop  = head_pop & (head action == ACT_DROP)   (free it at the head)
        # are flops, computed a cycle ahead from the next-state equations. With V =
        # meta_fifo.source.valid, Q = its storage holds an entry and N = meta_fifo.peek_q
        # (head action != ACT_DROP, exact while V), the next cycle's head_pop is
        #   rd_active   -> 0 (still reading, or draining next)
        #   idle        -> Q & ~(V & N)   (a start leaves idle; a drop or no head refills
        #                                  the head from the storage)
        #   rd_draining -> last beat leaves the skid & (V | Q)
        # and the next head's N is meta_fifo.peek_next. One preserved copy per enable
        # group, so every pop enable (FIFO pop, read start, each cur_meta_raw slice, drop
        # counters) is a flop with <= 48 loads, and source.ready is one LUT from their D.
        V = meta_fifo.source.valid
        Q = meta_fifo.q_ne
        N = meta_fifo.peek_q
        pop_idle = Signal(name='pop_idle')
        hp_r0 = Signal(name='hp_r0')     # next head_pop if source.ready == 0
        hp_r1 = Signal(name='hp_r1')     # next head_pop if source.ready == 1
        nd_next = meta_fifo.peek_next
        for s in (hp_r0, hp_r1, nd_next):
            s.attr.add(('syn_keep', 1))
        self.comb += [
            pop_idle.eq(Q & ~(V & N)),
            hp_r0.eq(~rd_active & ~rd_draining & pop_idle),
            hp_r1.eq(~rd_active & Mux(rd_draining,
                                     self.source.valid & self.source.last & (V | Q),
                                     pop_idle)),
        ]

        def pop_flop(name, kind):
            s = Signal(name=name)
            s.attr.add(('syn_preserve', 1))
            hp_next = Mux(self.source.ready, hp_r1, hp_r0)
            self.sync += s.eq({'head': hp_next,
                               'start': hp_next & nd_next,
                               'drop': hp_next & ~nd_next}[kind])
            return s

        head_pop = pop_flop('head_pop_q', 'head')
        start_pop = pop_flop('start_pop_q', 'start')
        drop_pop = pop_flop('drop_pop_q', 'drop')

        # Free beats as they are read (or immediately on ACT_DROP)
        self.comb += [
            meta_fifo.source.ready.eq(head_pop),
            beats_freed.eq(Mux(drop_pop, meta_fifo.source.beat_count, Mux(issue_read, 1, 0))),
        ]

        # cur_meta_raw (source_meta) loads on start_pop, in slices of <= 48 bits, each
        # enabled by its own start_pop copy
        meta_slice = 48
        for k in range((meta_width + meta_slice - 1) // meta_slice):
            sl = slice(meta_slice * k, min(meta_slice * (k + 1), meta_width))
            start_pop_m = pop_flop(f'start_pop_m{k}', 'start')
            self.sync += If(start_pop_m, cur_meta_raw[sl].eq(meta_fifo.source.meta_raw[sl]))

        # The read pointer, remaining count and first flag load the head descriptor on
        # start_pop (rd_active is 0) and step on every issued read (rd_active is 1). rd_rem
        # also steps past the last beat (the old logic held it at 1): it is used only while
        # rd_active (rd_rem1 always equals rd_rem == 1, r1_last and r1_keep reach the skid
        # only with r1_valid), and it is reloaded before the next frame.
        rd_step = Signal()
        self.comb += rd_step.eq(start_pop | issue_read)

        self.sync += [
            self.used_beats.eq(self.used_beats + beats_added - beats_freed),

            # BSRAM 1-cycle read pipeline stage
            r1_valid.eq(issue_read),
            r1_first.eq(rd_first),
            r1_last.eq(rd_rem1),
            r1_keep.eq(Mux(rd_rem1, _nb_m1_keep(rd_last_nb), 0xFFFF)),

            # 3-slot ring skid fed by (r1_valid, rd_port.dat_r)
            If(r1_valid,
                Case(sk_wr, {k: [
                    sk_data[k].eq(rd_port.dat_r),
                    sk_keep[k].eq(r1_keep),
                    sk_first[k].eq(r1_first),
                    sk_last[k].eq(r1_last),
                ] for k in range(3)}),
                sk_wr.eq(Mux(sk_wr == 2, 0, sk_wr + 1)),
            ),
            If(skid_pop,
                sk_rd.eq(Mux(sk_rd == 2, 0, sk_rd + 1)),
            ),
            sk_cnt.eq(sk_cnt + r1_valid - skid_pop),

            # Retirements are counted one cycle late (registered increment) so the
            # egress ready chain does not feed the 16-bit adder. The fence only ever
            # sees `retired` late, which is conservative.
            done_inc.eq(drop_pop + src_last_fire),
            self.frames_done.eq(self.frames_done + done_inc),
            If(drop_pop,
                self.policy_drops.eq(self.policy_drops + 1),
            ),
            If(rd_step,
                If(rd_active,
                    rd_ptr.eq(rd_ptr + 1),
                    rd_rem.eq(rd_rem - 1),
                    rd_rem1.eq(rd_rem == 2),
                ).Else(
                    rd_ptr.eq(meta_fifo.source.start_ptr),
                    rd_rem.eq(meta_fifo.source.beat_count),
                    rd_rem1.eq(meta_fifo.source.beat_count == 1),
                ),
                rd_first.eq(~rd_active),
            ),
            If(start_pop,
                rd_last_nb.eq(meta_fifo.source.last_nb),
            ),
            rd_active.eq(Mux(rd_active, ~(can_issue & rd_rem1), start_pop)),
            If(rd_active,
                If(can_issue & rd_rem1,
                    rd_draining.eq(1),
                ),
            ).Elif(rd_draining,
                # Hold cur_meta_raw stable until the last beat leaves the skid
                If(src_last_fire,
                    rd_draining.eq(0),
                ),
            ),
        ]
