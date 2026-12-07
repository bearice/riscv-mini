"""GFX3D DDR read-ahead: keeps several sequential reads in flight.

The GFX3D engine waits for each 32-byte read before issuing the next, so a
sequential stream (command list, blit source row, TMEM load) costs one full
DDR latency per block. This unit sits between the engine and the GFX DDR
port. The engine announces a stream (first block, block count); the unit
then issues up to ``depth`` of its reads ahead into a ring. An engine read of
the stream's next block is answered from the ring; any other read goes to
DDR directly.

Two independent streams: A for the command list, B for blit rows and TMEM
loads (they alternate with command fetch, so they must not share a ring).
Ring data lives in one small RAM; everything else is a few registers.

Ordering and coherency:

* The controller returns this port's reads in issue order. A FIFO of
  response kinds (direct, A, B) routes each response.
* Restarting a stream discards its in-flight reads: they are counted as
  stale and dropped on arrival, which in-order return makes exact.
* An engine write to a block a stream has already read (issued and not yet
  consumed) restarts that stream at its head. Prefetch stops while a write
  waits, so the re-reads follow the write. Blocks not yet issued are read
  after the write anyway. The engine therefore sees the same data as with
  serial reads. Other masters' writes during a submission were never ordered
  against the engine's reads.
* An engine read of a stream's head waits for that block to be prefetched
  and returned, even if it was not issued yet, so a stream never skips a
  block.
"""
from migen import Array, Cat, Constant, If, Memory, Mux, Signal
from litex.gen import LiteXModule

KIND_DIRECT, KIND_A, KIND_B = 0, 1, 2


class _Stream:
    pass


class Gfx3DReadAhead(LiteXModule):
    def __init__(self, depth=4, max_fly=8, blk_bits=26, cnt_bits=16, hint_cnt_bits=27, perf=True):
        assert depth & (depth - 1) == 0
        # Engine side (the engine's DDR3UI-like master).
        self.e_cmd_en = Signal()
        self.e_cmd = Signal()                   # 1 read, 0 write
        self.e_blk = Signal(blk_bits)
        self.e_wdata = Signal(256)
        self.e_wmask = Signal(32)
        self.e_ready = Signal()
        self.e_rd_valid = Signal()
        self.e_rd_valid_g = [Signal(name=f"g3d_ra_rd_vld_g{k}") for k in range(8)]
        self.e_rd_data = Signal(256)
        self.enable = Signal()                  # engine busy; low kills streams
        self.hint_a = Signal()
        self.hint_a_blk = Signal(blk_bits)
        self.hint_a_cnt = Signal(hint_cnt_bits)
        self.hint_b = Signal()
        self.hint_b_blk = Signal(blk_bits)
        self.hint_b_cnt = Signal(hint_cnt_bits)
        # Port side.
        self.p_cmd_en = Signal()
        self.p_cmd = Signal()
        self.p_blk = Signal(blk_bits)
        self.p_wdata = Signal(256)
        self.p_wmask = Signal(32)
        self.p_free = Signal()                  # a command is taken this cycle
        self.p_rd_valid = Signal()
        self.p_rd_data = Signal(256)
        self.busy = Signal()
        # Debug counters (events): reads answered from a ring, prefetches.
        self.ev_hit = Signal()
        self.ev_prefetch = Signal()

        ptr_bits = (depth - 1).bit_length()
        # Prefetches (issued, including the one in the prefetch register)
        # stay below max_fly; one more slot holds the engine's direct read.
        kdepth = max_fly + 1
        fly_bits = kdepth.bit_length()

        # --- engine request register ---------------------------------------
        # A request is classified against the stream heads one cycle after it
        # arrives (cls). Heads only move for this request or on a hint,
        # and a hint withdraws the classification.
        rq_valid = Signal()
        cls = Signal()
        rq_cmd = Signal(reset_less=True)
        rq_blk = Signal(blk_bits, reset_less=True)
        rq_wdata = Signal(256, reset_less=True)
        rq_wmask = Signal(32, reset_less=True)
        ready_r = [Signal(reset=1, name=f"g3d_ra_ready{k}") for k in range(2)]
        for s in ready_r:
            s.attr.add(("syn_preserve", 1))
        self.comb += self.e_ready.eq(ready_r[0])

        # --- hints ------------------------------------------------------------
        # Two stages: stage 1 latches the engine's hint, stage 2 precomputes
        # blk + 1, the saturated count, count - 1 and count != 0, so that a
        # restart only selects registers. Counts saturate at 16 bits; a longer
        # stream stops prefetching early and its later reads go to DDR.
        def hint_regs(name, hint, hblk_in, hcnt_in):
            h1 = Signal(name=f"g3d_ra_h1{name}")
            b1 = Signal(blk_bits, reset_less=True, name=f"g3d_ra_h1{name}_blk")
            c1 = Signal(len(hcnt_in), reset_less=True, name=f"g3d_ra_h1{name}_cnt")
            h2 = Signal(name=f"g3d_ra_h2{name}")
            b2 = Signal(blk_bits, reset_less=True, name=f"g3d_ra_h2{name}_blk")
            b2p1 = Signal(blk_bits, reset_less=True, name=f"g3d_ra_h2{name}_blk_p1")
            c2 = Signal(cnt_bits, reset_less=True, name=f"g3d_ra_h2{name}_cnt")
            c2m1 = Signal(cnt_bits, reset_less=True, name=f"g3d_ra_h2{name}_cnt_m1")
            nz2 = Signal(reset_less=True, name=f"g3d_ra_h2{name}_nz")
            big = c1[cnt_bits:] != 0 if len(hcnt_in) > cnt_bits else Constant(0, 1)
            self.sync += [
                h1.eq(hint), If(hint, b1.eq(hblk_in), c1.eq(hcnt_in)),
                h2.eq(h1), b2.eq(b1), b2p1.eq(b1 + 1),
                c2.eq(Mux(big, (1 << cnt_bits) - 1, c1[:cnt_bits])),
                c2m1.eq(Mux(big, (1 << cnt_bits) - 2, c1[:cnt_bits] - 1)),
                nz2.eq(c1 != 0),
            ]
            return h1, (h2, b2, b2p1, c2, c2m1, nz2)
        h1a, hint_a2 = hint_regs("a", self.hint_a, self.hint_a_blk, self.hint_a_cnt)
        h1b, hint_b2 = hint_regs("b", self.hint_b, self.hint_b_blk, self.hint_b_cnt)
        hint_pend = Signal()
        self.comb += hint_pend.eq(h1a | h1b | hint_a2[0] | hint_b2[0])

        # --- response kind FIFO (shift register, head at 0) --------------------
        kinds = [Signal(2, reset_less=True) for _ in range(kdepth)]
        kc = Signal(fly_bits)
        k_push = Signal(); k_kind = Signal(2); k_pop = Signal()
        self.comb += k_pop.eq(self.p_rd_valid)
        head_kind = kinds[0]
        for k in range(kdepth):
            nxt = kinds[k + 1] if k + 1 < kdepth else kinds[k]
            self.sync += If(k_pop,
                If(k_push & (kc == k + 1), kinds[k].eq(k_kind)).Else(kinds[k].eq(nxt)),
            ).Elif(k_push & (kc == k), kinds[k].eq(k_kind))
        self.sync += kc.eq(kc + k_push - k_pop)

        # --- ring storage: one RAM, address = Cat(slot, stream) ----------------
        ring = Memory(256, 2 * depth, name="g3d_ra_ring")
        ring_w = ring.get_port(write_capable=True)
        ring_r = ring.get_port(has_re=False)
        self.specials += ring, ring_w, ring_r

        # --- streams ----------------------------------------------------------
        # Registers per stream; every counter keeps its +1/-1 neighbour and
        # flags (non-zero, full) so that updates are selects, not carry chains.
        #   head: next block the engine will consume; iss: next to prefetch;
        #   rem: blocks not yet issued; tot: blocks not yet consumed;
        #   n_out: issued and not consumed (ring occupancy).
        def make_stream(name, kind):
            s = _Stream()
            s.kind = kind
            def reg(w, suffix, reset_less=False):
                return Signal(w, reset_less=reset_less, name=f"g3d_ra_{name}_{suffix}")
            s.head, s.head_p1 = reg(blk_bits, "head"), reg(blk_bits, "head_p1")
            s.iss, s.iss_p1 = reg(blk_bits, "iss"), reg(blk_bits, "iss_p1")
            s.rem, s.rem_m1, s.rem_nz = reg(cnt_bits, "rem"), reg(cnt_bits, "rem_m1"), reg(1, "rem_nz")
            s.tot, s.tot_m1, s.tot_nz = reg(cnt_bits, "tot"), reg(cnt_bits, "tot_m1"), reg(1, "tot_nz")
            s.n_out, s.nonempty, s.full = reg(ptr_bits + 1, "nout"), reg(1, "nonempty"), reg(1, "full")
            s.n_fly = reg(fly_bits, "nfly")
            s.stale = reg(fly_bits, "stale")
            s.wp, s.rp = reg(ptr_bits, "wp"), reg(ptr_bits, "rp")
            s.vld = [reg(1, f"v{k}") for k in range(depth)]
            s.arr = Signal(); s.live = Signal()
            s.issue = Signal()                  # prefetch register loaded
            s.pop = reg(1, "pop")               # a hit consumed the head last cycle
            s.flush = Signal()
            s.can = Signal(); s.hit = Signal(); s.waiting = Signal()
            s.at_head = reg(1, "at_head")
            s.ovl = reg(1, "ovl")
            s.head_vld = Signal()
            diff = Signal(blk_bits)
            n_out_next = Signal(ptr_bits + 1)
            # Next +1/-1 values come from registers alone (kept nets), so a
            # step enable only selects them and never joins the carry logic.
            def kept(w, suffix):
                k = Signal(w, name=f"g3d_ra_{name}_{suffix}")
                k.attr.add(("syn_keep", 1))
                return k
            head_inc, iss_inc = kept(blk_bits, "head_inc"), kept(blk_bits, "iss_inc")
            rem_dec, tot_dec = kept(cnt_bits, "rem_dec"), kept(cnt_bits, "tot_dec")
            self.comb += [head_inc.eq(s.head_p1 + 1), iss_inc.eq(s.iss_p1 + 1),
                          rem_dec.eq(s.rem_m1 - 1), tot_dec.eq(s.tot_m1 - 1)]
            self.comb += [
                s.arr.eq(self.p_rd_valid & (head_kind == kind)),
                s.live.eq(s.arr & (s.stale == 0)),
                s.can.eq(s.rem_nz & ~s.full),
                # A read of the head: served once its block is in the ring.
                s.hit.eq(cls & rq_cmd & s.at_head & (s.nonempty | s.rem_nz)),
                s.waiting.eq(s.hit & ~s.nonempty),
                diff.eq(rq_blk - s.head),
                s.head_vld.eq(Array(s.vld)[s.rp] & s.nonempty),
                n_out_next.eq(s.n_out + s.issue - s.pop),
            ]
            s.step_regs = [
                # n_out only grows while a write waits if a prefetch was
                # already loaded, and an overlap needs the block issued.
                s.at_head.eq(rq_blk == s.head),
                s.ovl.eq((diff[ptr_bits + 1:] == 0) & (diff[:ptr_bits + 1] < s.n_out)),
                If(s.arr & (s.stale != 0), s.stale.eq(s.stale - 1)),
                If(s.live, Array(s.vld)[s.wp].eq(1), s.wp.eq(s.wp + 1)),
                If(s.pop, Array(s.vld)[s.rp].eq(0), s.rp.eq(s.rp + 1),
                   s.head.eq(s.head_p1), s.head_p1.eq(head_inc),
                   s.tot.eq(s.tot_m1), s.tot_m1.eq(tot_dec), s.tot_nz.eq(s.tot_m1 != 0)),
                s.n_out.eq(n_out_next),
                s.nonempty.eq(n_out_next != 0),
                s.full.eq(n_out_next == depth),
                s.n_fly.eq(s.n_fly + s.issue - s.live),
                If(s.issue, s.iss.eq(s.iss_p1), s.iss_p1.eq(iss_inc),
                   s.rem.eq(s.rem_m1), s.rem_m1.eq(rem_dec), s.rem_nz.eq(s.rem_m1 != 0)),
            ]
            # Restart: in-flight reads become stale (issue and pop never
            # coincide with it).
            s.restart_common = [
                s.n_out.eq(0), s.nonempty.eq(0), s.full.eq(0),
                s.n_fly.eq(0), s.wp.eq(0), s.rp.eq(0),
                *[v.eq(0) for v in s.vld],
                s.stale.eq(s.stale + s.n_fly - s.arr),
            ]
            return s

        A = make_stream("a", KIND_A)
        B = make_stream("b", KIND_B)
        streams = (A, B)

        # Every arrival writes its stream's slot wp. Stale arrivals all
        # precede the first live one after a restart, when no slot is valid,
        # so they only write a slot that a live arrival rewrites first.
        self.comb += [
            ring_w.we.eq(A.arr | B.arr),
            ring_w.adr.eq(Mux(B.arr, Cat(B.wp, Constant(1, 1)), Cat(A.wp, Constant(0, 1)))),
            ring_w.dat_w.eq(self.p_rd_data),
        ]

        # --- request classification ----------------------------------------
        is_wr = Signal(); serve = Signal(); fwd = Signal()
        any_hit = Signal(); sel_a = Signal(); sel_b = Signal()
        self.comb += [
            is_wr.eq(rq_valid & ~rq_cmd),
            # If both heads are this block, A owns it (B never serves it).
            sel_a.eq(A.hit), sel_b.eq(B.hit & ~A.at_head),
            any_hit.eq(sel_a | sel_b),
            serve.eq(~hint_pend & ((sel_a & A.head_vld) | (sel_b & B.head_vld))),
            fwd.eq(rq_valid & cls & ~hint_pend & ~any_hit),
            # The ring is read at the served slot; data is ready next cycle.
            ring_r.adr.eq(Mux(A.at_head, Cat(A.rp, Constant(0, 1)), Cat(B.rp, Constant(1, 1)))),
        ]

        # --- prefetch register ----------------------------------------------
        # Loading it issues the read (stream counters step); the port takes it
        # when no engine request is being forwarded.
        pf_valid = Signal()
        pf_blk = Signal(blk_bits, reset_less=True)
        pf_kind = Signal(2, reset_less=True)
        pf_load = Signal(); pf_take_b = Signal()
        # kc grows by at most one per cycle, so last cycle's kc < max_fly - 2
        # guarantees kc < max_fly - 1 now, without a compare on this path.
        kc_ok = Signal(reset=1)
        self.sync += kc_ok.eq(kc < max_fly - 2)
        self.comb += [
            pf_load.eq(~pf_valid & self.enable & ~hint_pend & ~is_wr
                       & kc_ok & (A.can | B.can)),
            # The stream the engine waits on goes first, then A.
            pf_take_b.eq(B.can & (~A.can | (B.waiting & ~A.waiting))),
            A.issue.eq(pf_load & ~pf_take_b),
            B.issue.eq(pf_load & pf_take_b),
        ]
        accept = Signal()
        self.comb += [
            self.p_cmd_en.eq(fwd | pf_valid),
            self.p_cmd.eq(Mux(fwd, rq_cmd, 1)),
            self.p_blk.eq(Mux(fwd, rq_blk, pf_blk)),
            self.p_wdata.eq(rq_wdata),
            self.p_wmask.eq(rq_wmask),
            accept.eq(self.p_cmd_en & self.p_free),
            k_push.eq(accept & self.p_cmd),
            k_kind.eq(Mux(fwd, KIND_DIRECT, pf_kind)),
        ]
        self.sync += [
            If(pf_load,
                pf_valid.eq(1),
                pf_blk.eq(Mux(pf_take_b, B.iss, A.iss)),
                pf_kind.eq(Mux(pf_take_b, KIND_B, KIND_A)),
            ).Elif(accept & ~fwd,
                pf_valid.eq(0),
            ),
        ]

        hint_of = {A: hint_a2, B: hint_b2}
        for s in streams:
            h2, hblk, hblk_p1, hcnt, hcnt_m1, hnz = hint_of[s]
            self.comb += s.flush.eq(cls & is_wr & s.ovl)
            self.sync += [
                *s.step_regs,
                s.pop.eq(serve & (sel_a if s is A else sel_b)),
                If(~self.enable,
                    *s.restart_common,
                    s.rem.eq(0), s.rem_nz.eq(0), s.tot.eq(0), s.tot_nz.eq(0),
                ).Elif(h2,
                    *s.restart_common,
                    s.head.eq(hblk), s.head_p1.eq(hblk_p1),
                    s.iss.eq(hblk), s.iss_p1.eq(hblk_p1),
                    s.rem.eq(hcnt), s.rem_m1.eq(hcnt_m1), s.rem_nz.eq(hnz),
                    s.tot.eq(hcnt), s.tot_m1.eq(hcnt_m1), s.tot_nz.eq(hnz),
                ).Elif(s.flush,
                    # Re-read every block not yet consumed, after the write.
                    *s.restart_common,
                    s.iss.eq(s.head), s.iss_p1.eq(s.head_p1),
                    s.rem.eq(s.tot), s.rem_m1.eq(s.tot_m1), s.rem_nz.eq(s.tot_nz),
                ),
            ]

        # --- engine request/response registers --------------------------------
        take = Signal(); done = Signal()
        self.comb += [
            take.eq(self.e_cmd_en & ready_r[1]),
            done.eq((accept & fwd) | serve),
        ]
        rq_valid_next = Signal()
        self.comb += rq_valid_next.eq(Mux(rq_valid, ~done, take))
        direct_arr = Signal()
        serve_q = Signal()
        self.comb += direct_arr.eq(self.p_rd_valid & (head_kind == KIND_DIRECT))
        self.sync += [
            rq_valid.eq(rq_valid_next),
            # Only hints move a head under a waiting request (a pop completes
            # the request), so a hint withdraws the classification. The pop
            # lands one cycle after the serve; the next request cannot be
            # classified before then.
            cls.eq(rq_valid & ~done & ~hint_pend),
            *[r.eq(~rq_valid_next) for r in ready_r],
            # The payload follows the engine while the slot is empty, so its
            # load enable is a register, not the engine's command decode.
            If(ready_r[1],
                rq_cmd.eq(self.e_cmd), rq_blk.eq(self.e_blk),
                rq_wdata.eq(self.e_wdata), rq_wmask.eq(self.e_wmask)),
            serve_q.eq(serve),
            # A direct response and a served hit never coincide: the engine
            # has one read outstanding.
            self.e_rd_valid.eq(direct_arr | serve_q),
            *[g.eq(direct_arr | serve_q) for g in self.e_rd_valid_g],
            self.e_rd_data.eq(Mux(direct_arr, self.p_rd_data, ring_r.dat_r)),
            self.ev_hit.eq(serve),
            self.ev_prefetch.eq(pf_load),
        ]
        for g in self.e_rd_valid_g:
            g.attr.add(("syn_preserve", 1))
        self.comb += self.busy.eq(rq_valid | pf_valid | (kc != 0) | hint_pend)
        from gateware.machines.mega138k_ae350.video_memory import perf_counters
        self.perf_clear = Signal()
        self.perf = perf_counters(self, [self.ev_hit, self.ev_prefetch],
                                  self.perf_clear, "g3d_ra_perf", perf)
