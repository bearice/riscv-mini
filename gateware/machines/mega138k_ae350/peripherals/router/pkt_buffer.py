"""8 KiB Store-and-Forward Circular Packet Buffer (78.125 MHz, eth_xgmac domain).

Features:
- Configurable BSRAM storage (default 512 x 128-bit = 8 KiB = 4 x 18 Kb SDPB).
- Atomic bad-FCS / oversized-frame abort via frame-start write pointer rollback.
- Non-blocking ingress (``sink.ready`` is always 1) with SOP-level tail drop
  when free space < max_frame_beats (accounting for in-flight commit beats),
  preventing head-of-line stall back into XGMAC128RX.
- 1 beat/cycle (10 Gbps) AXI-Stream egress with 3-slot register skid buffer
  (0 BSRAM, cuts BSRAM DO & downstream ``source.ready`` timing cleanly).
"""
from migen import *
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
        ('last_keep', 16),
        ('meta_raw', sum(w for _, w in packet_meta_layout())),
    ]


class PacketBuffer(LiteXModule):
    """Store-and-forward 128-bit packet buffer with atomic error abort."""

    def __init__(self, depth_beats=512, max_frame_beats=99, meta_depth=32, name_prefix='pktbuf'):
        assert (depth_beats & (depth_beats - 1)) == 0
        addr_bits = (depth_beats - 1).bit_length()
        beat_bits = max_frame_beats.bit_length() + 1
        meta_width = sum(w for _, w in packet_meta_layout())

        # Ingress stream (never stalls: ready is tied to 1)
        self.sink = stream.Endpoint(mac128_layout())
        # Metadata arriving 1 cycle after sink.last (from PacketParser + Policy)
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

        # ------------------------------------------------------------------
        # Data BSRAM (1024 x 128-bit = 16 KiB)
        # ------------------------------------------------------------------
        mem = Memory(128, depth_beats, name=f'{name_prefix}_data')
        self.specials += mem
        wr_port = mem.get_port(write_capable=True)
        rd_port = mem.get_port(has_re=True, async_read=False)
        self.specials += wr_port, rd_port

        # Descriptor / Metadata FIFO
        meta_fifo = stream.SyncFIFO(_desc_layout(addr_bits, beat_bits), depth=meta_depth, buffered=True)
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

        # 1-cycle registered commit pulse aligned with PacketParser's meta
        commit_valid = Signal()
        commit_start = Signal(addr_bits)
        commit_beats = Signal(beat_bits)
        commit_keep = Signal(16)

        # Must-Fix 1: include in-flight commit_beats & commit_valid so a 0-gap
        # back-to-back SOP arriving 1 cycle after last never over-commits.
        free_beats = Signal(addr_bits + 1)
        has_room = Signal()
        self.comb += [
            free_beats.eq(depth_beats - self.used_beats - Mux(commit_valid, commit_beats, 0)),
            has_room.eq(
                (free_beats >= max_frame_beats)
                & ((meta_fifo.level + commit_valid) < (meta_depth - 2))
            ),
        ]

        # Effective drop decision on current beat
        cur_drop = Signal()
        cur_overflow = Signal()
        self.comb += [
            cur_drop.eq(Mux(sop, ~has_room, dropping)),
            cur_overflow.eq(~sop & ~dropping & (wr_beat_cnt >= max_frame_beats)),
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
                                commit_keep.eq(self.sink.keep),
                            ),
                        ).Else(
                            sop.eq(0),
                            dropping.eq(0),
                            wr_frame_start.eq(wr_ptr),
                            wr_ptr.eq(wr_ptr + 1),
                            wr_beat_cnt.eq(1),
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
                                commit_keep.eq(self.sink.keep),
                            ),
                        ).Else(
                            wr_ptr.eq(wr_ptr + 1),
                            wr_beat_cnt.eq(wr_beat_cnt + 1),
                        ),
                    ),
                ),
            ),
        ]

        # Push committed frame descriptor + parser/policy metadata into meta_fifo
        self.comb += [
            meta_fifo.sink.valid.eq(commit_valid),
            meta_fifo.sink.start_ptr.eq(commit_start),
            meta_fifo.sink.beat_count.eq(commit_beats),
            meta_fifo.sink.last_keep.eq(commit_keep),
            meta_fifo.sink.meta_raw.eq(self.meta_in.raw_bits()),
            beats_added.eq(Mux(commit_valid, commit_beats, 0)),
        ]
        self.sync += If(commit_valid, self.rx_ok_frames.eq(self.rx_ok_frames + 1))

        # ------------------------------------------------------------------
        # Read Side: Registered BSRAM Reader + 3-slot Register Skid (0 BSRAM!)
        # ------------------------------------------------------------------
        # Stage R0 issues rd_port.adr (1-cycle BSRAM latency -> rd_port.dat_r).
        # Stage R1 captures rd_port.dat_r into a 3-entry FF skid buffer so:
        # 1) BSRAM DO never drives downstream combinational logic, and
        # 2) ``can_issue`` depends ONLY on local skid1/skid2 flags (zero
        #    combinational path from downstream ``source.ready`` to BSRAM RE),
        #    while sustaining 1 beat/cycle (10 Gbps) zero-bubble throughput.
        skid0_valid = Signal()
        skid0_data = Signal(128, reset_less=True)
        skid0_keep = Signal(16, reset_less=True)
        skid0_first = Signal(reset_less=True)
        skid0_last = Signal(reset_less=True)

        skid1_valid = Signal()
        skid1_data = Signal(128, reset_less=True)
        skid1_keep = Signal(16, reset_less=True)
        skid1_first = Signal(reset_less=True)
        skid1_last = Signal(reset_less=True)

        skid2_valid = Signal()
        skid2_data = Signal(128, reset_less=True)
        skid2_keep = Signal(16, reset_less=True)
        skid2_first = Signal(reset_less=True)
        skid2_last = Signal(reset_less=True)

        cur_meta_raw = Signal(meta_width)
        self.comb += self.source_meta.raw_bits().eq(cur_meta_raw)

        # Peek action of head descriptor
        head_meta = Record(packet_meta_layout())
        self.comb += head_meta.raw_bits().eq(meta_fifo.source.meta_raw)

        rd_active = Signal()
        rd_ptr = Signal(addr_bits)
        rd_rem = Signal(beat_bits)
        rd_first = Signal()
        rd_last_keep = Signal(16)
        rd_draining = Signal()  # waiting for skid to drain last beat of current frame

        # Pipeline register matching 1-cycle BSRAM read latency
        r1_valid = Signal()
        r1_first = Signal()
        r1_last = Signal()
        r1_keep = Signal(16)

        skid_pop = Signal()
        can_issue = Signal()
        issue_read = Signal()
        self.comb += [
            self.source.valid.eq(skid0_valid),
            self.source.data.eq(skid0_data),
            self.source.keep.eq(skid0_keep),
            self.source.first.eq(skid0_first),
            self.source.last.eq(skid0_last),
            self.source.error.eq(0),
            skid_pop.eq(skid0_valid & self.source.ready),
            # Completely decoupled from source.ready: when skid1 & skid2 are empty,
            # at most 2 beats (r1 + this new read) can arrive into skid1 & skid2
            # even if source.ready drops to 0 on the very same cycle.
            can_issue.eq(~skid1_valid & ~skid2_valid),
            issue_read.eq(rd_active & can_issue),
            rd_port.adr.eq(rd_ptr),
            rd_port.re.eq(issue_read),
        ]

        # Free beats as they are read (or immediately on ACT_DROP)
        drop_pop = Signal()
        start_pop = Signal()
        self.comb += [
            drop_pop.eq(~rd_active & ~rd_draining & meta_fifo.source.valid & (head_meta.action == ACT_DROP)),
            start_pop.eq(~rd_active & ~rd_draining & meta_fifo.source.valid & (head_meta.action != ACT_DROP)),
            meta_fifo.source.ready.eq(drop_pop | start_pop),
            beats_freed.eq(Mux(drop_pop, meta_fifo.source.beat_count, Mux(issue_read, 1, 0))),
        ]

        self.sync += [
            self.used_beats.eq(self.used_beats + beats_added - beats_freed),

            # BSRAM 1-cycle read pipeline stage
            r1_valid.eq(issue_read),
            r1_first.eq(rd_first),
            r1_last.eq(rd_rem == 1),
            r1_keep.eq(Mux(rd_rem == 1, rd_last_keep, 0xFFFF)),

            # 3-entry register skid buffer fed by (r1_valid, rd_port.dat_r)
            If(skid_pop,
                If(skid1_valid,
                    skid0_valid.eq(1),
                    skid0_data.eq(skid1_data),
                    skid0_keep.eq(skid1_keep),
                    skid0_first.eq(skid1_first),
                    skid0_last.eq(skid1_last),
                    If(skid2_valid,
                        skid1_valid.eq(1),
                        skid1_data.eq(skid2_data),
                        skid1_keep.eq(skid2_keep),
                        skid1_first.eq(skid2_first),
                        skid1_last.eq(skid2_last),
                        If(r1_valid,
                            skid2_valid.eq(1),
                            skid2_data.eq(rd_port.dat_r),
                            skid2_keep.eq(r1_keep),
                            skid2_first.eq(r1_first),
                            skid2_last.eq(r1_last),
                        ).Else(
                            skid2_valid.eq(0),
                        ),
                    ).Elif(r1_valid,
                        skid1_valid.eq(1),
                        skid1_data.eq(rd_port.dat_r),
                        skid1_keep.eq(r1_keep),
                        skid1_first.eq(r1_first),
                        skid1_last.eq(r1_last),
                        skid2_valid.eq(0),
                    ).Else(
                        skid1_valid.eq(0),
                        skid2_valid.eq(0),
                    ),
                ).Elif(r1_valid,
                    skid0_valid.eq(1),
                    skid0_data.eq(rd_port.dat_r),
                    skid0_keep.eq(r1_keep),
                    skid0_first.eq(r1_first),
                    skid0_last.eq(r1_last),
                    skid1_valid.eq(0),
                    skid2_valid.eq(0),
                ).Else(
                    skid0_valid.eq(0),
                    skid1_valid.eq(0),
                    skid2_valid.eq(0),
                ),
            ).Elif(r1_valid,
                If(~skid0_valid,
                    skid0_valid.eq(1),
                    skid0_data.eq(rd_port.dat_r),
                    skid0_keep.eq(r1_keep),
                    skid0_first.eq(r1_first),
                    skid0_last.eq(r1_last),
                ).Elif(~skid1_valid,
                    skid1_valid.eq(1),
                    skid1_data.eq(rd_port.dat_r),
                    skid1_keep.eq(r1_keep),
                    skid1_first.eq(r1_first),
                    skid1_last.eq(r1_last),
                ).Else(
                    skid2_valid.eq(1),
                    skid2_data.eq(rd_port.dat_r),
                    skid2_keep.eq(r1_keep),
                    skid2_first.eq(r1_first),
                    skid2_last.eq(r1_last),
                ),
            ),

            If(drop_pop,
                self.policy_drops.eq(self.policy_drops + 1),
            ).Elif(start_pop,
                rd_active.eq(1),
                rd_ptr.eq(meta_fifo.source.start_ptr),
                rd_rem.eq(meta_fifo.source.beat_count),
                rd_first.eq(1),
                rd_last_keep.eq(meta_fifo.source.last_keep),
                cur_meta_raw.eq(meta_fifo.source.meta_raw),
            ).Elif(rd_active,
                If(issue_read,
                    rd_ptr.eq(rd_ptr + 1),
                    rd_first.eq(0),
                    If(rd_rem == 1,
                        rd_active.eq(0),
                        rd_draining.eq(1),
                    ).Else(
                        rd_rem.eq(rd_rem - 1),
                    ),
                ),
            ).Elif(rd_draining,
                # Hold cur_meta_raw stable until the last beat exits skid0
                If(self.source.valid & self.source.ready & self.source.last,
                    rd_draining.eq(0),
                ),
            ),
        ]
