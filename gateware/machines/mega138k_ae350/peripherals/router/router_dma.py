"""DDR3 Descriptor-Ring Slow-Path DMA for Tang Mega 138K Pro Router.

Reuses ``EthernetDDRPort`` (256-bit @ 100 MHz ``ddr`` domain) and the same
32-byte cache-line-aligned descriptor format as ``EthernetDMA`` so AE350
Linux drivers and bare-metal diagnostics share one proven ring ABI.

Every frame transferred across DDR3 carries a prepended 16-byte
``router_dma_hdr`` (exactly one 128-bit beat = half a 256-bit DDR beat):
- Punt  (eth_xgmac -> DDR -> CPU): hardware prepends 16B header from PacketMeta.
- Inject (CPU -> DDR -> eth_xgmac): software prepends 16B header; hardware
  strips Beat 0 to expose ``inject_hdr`` alongside the Ethernet payload stream.
"""
from functools import reduce
from operator import or_

from migen import *
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.ethernet_dma import EthernetDDRPort
from gateware.machines.mega138k_ae350.sd_cdc import name_memory
from gateware.machines.mega138k_ae350.peripherals.xgmac128 import Mac128PackedFIFO, mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    MAX_FRAME_BEATS,
    pack_dma_header,
    packet_meta_layout,
    unpack_dma_header,
)


class RouterDMA(LiteXModule):
    """DDR3 descriptor-ring DMA bridging eth_xgmac (128b) <-> ddr (256b)."""

    # 16-byte router_dma_hdr + the longest frame the router carries (9232 B): 9248 B
    mtu = 16 * (MAX_FRAME_BEATS + 1)
    # frame buffers: the inject buffer holds a frame, the RX buffer header + frame
    BUF_BEATS = 1 << MAX_FRAME_BEATS.bit_length()
    assert MAX_FRAME_BEATS + 1 <= BUF_BEATS and mtu % 32 == 0

    def __init__(self, ram_bytes=1 << 30, min_address=0x100000):
        # APB CSR slice (sys domain, offsets 0x80..0xBC inside ROUTER_BASE)
        self.off = Signal(12)
        self.wdata = Signal(32)
        self.rdata = Signal(32)
        self.selected = Signal()
        self.write = Signal()
        self.commit = Signal()
        self.ok = Signal()
        self.irq = Signal()
        # Synchronized eth_xgmac PLL lock status in sys domain (default 1 for sim)
        self.xgmac_lock_sys = Signal(reset=1)

        # DDR3 arbiter port (ddr domain)
        # Every request waits for its response before the next one is issued, so at
        # most one transaction is in flight and two entries suffice. At depth 4 each
        # 321/256-bit queue took 8 block RAMs (16 PnR sites); at depth 2 they are
        # flip-flops (~1.15k in total).
        self.memory = EthernetDDRPort(name='rtr', depth=2)
        q = self.memory.requests.sink
        r = self.memory.responses.source

        # Data-plane Punt sink (eth_xgmac domain)
        self.punt_sink = stream.Endpoint(mac128_layout())
        self.punt_meta = Record(packet_meta_layout())

        # Data-plane Inject source (eth_xgmac domain, Store-and-Forward 10 Gbps burst)
        self.inject_source = stream.Endpoint(mac128_layout())
        self.inject_hdr = Signal(128)

        # Counters (sys domain)
        self.tx_frames = Signal(32)
        self.rx_frames = Signal(32)
        self.rx_drops = Signal(32)

        # ------------------------------------------------------------------
        # CDC FIFOs: eth_xgmac (78.125 MHz) <-> sys (50 MHz)
        # Must-Fix 3: ResetInserter(['sys']) explicitly driven by cdc_rst_sys,
        # which stays asserted while ~xgmac_lock_sys and for 8 sys cycles
        # after relock so Gray-code pointer synchronizers settle cleanly.
        # Never driven by software reset_cmd (prevents one-sided FIFO reset).
        # ------------------------------------------------------------------
        cdc_rst_sys = Signal()
        lock_hold_cnt = Signal(3, reset=7)
        self.sync += [
            If(~self.xgmac_lock_sys,
                lock_hold_cnt.eq(0),
            ).Elif(lock_hold_cnt != 7,
                lock_hold_cnt.eq(lock_hold_cnt + 1),
            ),
        ]
        self.comb += cdc_rst_sys.eq(~self.xgmac_lock_sys | (lock_hold_cnt != 7))

        punt_cdc = ResetInserter(['sys'])(
            ClockDomainsRenamer({'write': 'eth_xgmac', 'read': 'sys'})(
                Mac128PackedFIFO(stream.AsyncFIFO, depth=16, buffered=True)
            )
        )
        inject_cdc = ResetInserter(['sys'])(
            ClockDomainsRenamer({'write': 'sys', 'read': 'eth_xgmac'})(
                Mac128PackedFIFO(stream.AsyncFIFO, depth=16, buffered=True)
            )
        )
        self.submodules.punt_cdc = punt_cdc
        name_memory(punt_cdc, 'rtr_punt_cdc')
        name_memory(inject_cdc, 'rtr_inject_cdc')
        # 2-entry eth_xgmac FIFO between the header prepender and the CDC FIFO: the
        # punt ready (which fans back through the egress arbiter into the PacketBuffer
        # skid) then comes from a local level register instead of the AsyncFIFO's
        # cross-domain Gray-pointer compare.
        punt_q = ClockDomainsRenamer('eth_xgmac')(stream.SyncFIFO(mac128_layout(), 2))
        self.submodules.punt_q = punt_q
        self.comb += punt_q.source.connect(punt_cdc.sink)
        self.submodules.inject_cdc = inject_cdc
        self.comb += [
            punt_cdc.reset_sys.eq(cdc_rst_sys),
            inject_cdc.reset_sys.eq(cdc_rst_sys),
        ]

        # ------------------------------------------------------------------
        # eth_xgmac domain: Punt 16B Header Prepender
        # ------------------------------------------------------------------
        punt_hdr_sent = Signal()
        punt_hdr_word = Signal(128)
        self.comb += punt_hdr_word.eq(pack_dma_header(self.punt_meta))

        self.comb += [
            If(~punt_hdr_sent,
                punt_q.sink.valid.eq(self.punt_sink.valid),
                punt_q.sink.data.eq(punt_hdr_word),
                punt_q.sink.keep.eq(0xFFFF),
                punt_q.sink.first.eq(1),
                punt_q.sink.last.eq(0),
                punt_q.sink.error.eq(0),
                self.punt_sink.ready.eq(0),
            ).Else(
                punt_q.sink.valid.eq(self.punt_sink.valid),
                punt_q.sink.data.eq(self.punt_sink.data),
                punt_q.sink.keep.eq(self.punt_sink.keep),
                punt_q.sink.first.eq(0),
                punt_q.sink.last.eq(self.punt_sink.last),
                punt_q.sink.error.eq(self.punt_sink.error),
                self.punt_sink.ready.eq(punt_q.sink.ready),
            )
        ]
        self.sync.eth_xgmac += [
            If(~punt_hdr_sent,
                If(self.punt_sink.valid & punt_q.sink.ready,
                    punt_hdr_sent.eq(1),
                ),
            ).Else(
                If(self.punt_sink.valid & punt_q.sink.ready & self.punt_sink.last,
                    punt_hdr_sent.eq(0),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # eth_xgmac domain: Must-Fix 2 Store-and-Forward Inject Collector
        # Strips Beat 0 (16B router_dma_hdr) and buffers the entire Ethernet
        # payload (up to MAX_FRAME_BEATS beats) in a local BSRAM BEFORE
        # asserting inject_source.valid. This guarantees a 1400B CPU inject
        # frame holds Pipe 0 for only ~88 cycles (1.1 us) instead of ~900
        # cycles (11.5 us), preventing rx_fifo0 overflow under 10G line rate.
        # ------------------------------------------------------------------
        nbuf = self.BUF_BEATS
        idx_bits = (nbuf - 1).bit_length()
        tx_mem = Memory(128, nbuf, name='router_dma_tx_buf')
        self.specials += tx_mem
        tx_wr = tx_mem.get_port(write_capable=True, clock_domain='eth_xgmac')
        tx_rd = tx_mem.get_port(clock_domain='eth_xgmac')
        self.specials += tx_wr, tx_rd

        inj_collecting = Signal(reset=1)
        inj_got_hdr = Signal()
        inj_wr_cnt = Signal(idx_bits)
        inj_last_keep = Signal(16)
        inj_draining = Signal()
        inj_rd_idx = Signal(idx_bits)
        inj_rd_rem = Signal(idx_bits)
        inj_out_valid = Signal()
        inj_out_first = Signal()
        inj_out_last = Signal()
        inj_out_keep = Signal(16)

        inj_step = Signal()
        self.comb += [
            # Accept beats from inject_cdc only while collecting
            inject_cdc.source.ready.eq(inj_collecting),
            tx_wr.adr.eq(inj_wr_cnt),
            tx_wr.dat_w.eq(inject_cdc.source.data),
            tx_wr.we.eq(inj_collecting & inject_cdc.source.valid & inj_got_hdr & (inj_wr_cnt < MAX_FRAME_BEATS + 1)),
            # Drain side: 1-cycle synchronous BSRAM read with zero bubbles
            inj_step.eq(inj_draining & (~inj_out_valid | self.inject_source.ready)),
            tx_rd.adr.eq(Mux(inj_step, inj_rd_idx, Mux(inj_rd_idx > 0, inj_rd_idx - 1, 0))),
            self.inject_source.valid.eq(inj_out_valid),
            self.inject_source.data.eq(tx_rd.dat_r),
            self.inject_source.keep.eq(inj_out_keep),
            self.inject_source.first.eq(inj_out_first),
            self.inject_source.last.eq(inj_out_last),
            self.inject_source.error.eq(0),
        ]
        self.sync.eth_xgmac += [
            If(inj_collecting,
                If(inject_cdc.source.valid,
                    If(~inj_got_hdr,
                        If(~inject_cdc.source.last,
                            self.inject_hdr.eq(inject_cdc.source.data),
                            inj_got_hdr.eq(1),
                            inj_wr_cnt.eq(0),
                        ),
                    ).Else(
                        If(inject_cdc.source.last,
                            inj_collecting.eq(0),
                            inj_got_hdr.eq(0),
                            inj_last_keep.eq(inject_cdc.source.keep),
                            inj_draining.eq(1),
                            inj_rd_idx.eq(0),
                            inj_rd_rem.eq(inj_wr_cnt + 1),
                        ).Elif(inj_wr_cnt < MAX_FRAME_BEATS,
                            inj_wr_cnt.eq(inj_wr_cnt + 1),
                        ),
                    ),
                ),
            ).Else(
                If(self.inject_source.ready,
                    inj_out_valid.eq(0),
                ),
                If(inj_step,
                    inj_out_valid.eq(1),
                    inj_out_first.eq(inj_rd_idx == 0),
                    inj_out_last.eq(inj_rd_rem == 1),
                    inj_out_keep.eq(Mux(inj_rd_rem == 1, inj_last_keep, 0xFFFF)),
                    inj_rd_idx.eq(inj_rd_idx + 1),
                    If(inj_rd_rem == 1,
                        inj_draining.eq(0),
                    ).Else(
                        inj_rd_rem.eq(inj_rd_rem - 1),
                    ),
                ),
                If(~inj_draining & inj_out_valid & self.inject_source.ready & inj_out_last,
                    inj_collecting.eq(1),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # sys domain: RX Frame Collector (128-bit x BUF_BEATS BSRAM)
        # ------------------------------------------------------------------
        # byte counts up to the MTU, saturating 16 below the width's range
        len_bits = (self.mtu + 16).bit_length()
        enabled = Signal()
        txbase, rxbase = Signal(32), Signal(32)
        mask = Signal(8, reset=3)
        txprod, txcons, rxprod, rxcons = [Signal(32) for _ in range(4)]
        irq_pending, irq_enable, event = Signal(3), Signal(3), Signal(3)
        fault = Signal(4)

        rx_pending = Signal()
        rx_length = Signal(len_bits)
        rx_beat_idx = Signal(idx_bits)
        rx_bytes_acc = Signal(len_bits)
        rx_drop = Signal()
        rx_first = Signal(reset=1)
        rx_release = Signal()

        # The CDC FIFO output (BSRAM) is registered once before it drives the byte count,
        # the MTU compare and the rx_buf write enable. The FIFO is always drained
        # (ready=1), so the stage is a plain delay line.
        rx_src = stream.Endpoint(mac128_layout())
        self.comb += punt_cdc.source.ready.eq(1)
        self.sync += [
            rx_src.valid.eq(punt_cdc.source.valid & ~cdc_rst_sys),
            rx_src.payload.eq(punt_cdc.source.payload),
            rx_src.first.eq(punt_cdc.source.first),
            rx_src.last.eq(punt_cdc.source.last),
        ]
        # keep is unary: thermometer-to-binary byte count (see PacketParser)
        rx_keep_bytes = Signal(5)
        def _edge(i):
            return rx_src.keep[i] & ~rx_src.keep[i + 1] if i < 15 else rx_src.keep[15]
        self.comb += rx_keep_bytes.eq(Cat(*[
            reduce(or_, [_edge(i) for i in range(16) if ((i + 1) >> bit) & 1])
            for bit in range(5)
        ]))

        rx_discard = Signal()
        rx_frame_end = Signal(len_bits + 1)
        eff_enabled = Signal()
        self.comb += [
            eff_enabled.eq(enabled & ~cdc_rst_sys),
            # A frame starts on the beat marked first (the prepended header beat), not
            # on whatever follows a last: a frame cut by a CDC reset or a software
            # reset leaves orphan beats (first=0 while rx_first) that are dropped, and
            # a first beat always restarts assembly, so frames never merge.
            rx_discard.eq(Mux(rx_src.first, rx_pending | ~eff_enabled | (fault != 0), rx_drop | rx_first)),
            rx_frame_end.eq(Mux(rx_src.first, rx_keep_bytes, rx_bytes_acc + rx_keep_bytes)),
        ]

        rx_mem = Memory(128, nbuf, name='router_dma_rx_buf')
        self.specials += rx_mem
        rx_wr = rx_mem.get_port(write_capable=True)
        rx_rd = rx_mem.get_port()
        self.specials += rx_wr, rx_rd

        self.comb += [
            rx_wr.adr.eq(Mux(rx_src.first, 0, rx_beat_idx)),
            rx_wr.dat_w.eq(rx_src.data),
            rx_wr.we.eq(rx_src.valid & ~rx_discard & (rx_frame_end <= self.mtu)),
        ]

        # rx_drops has one incrementer fed by every drop source, so two drops in one
        # cycle (a cut frame and a dropped single-beat frame, or an RX drop and an FSM
        # drop) are both counted. Each frame is counted exactly once: at its last
        # (discarded/orphan/oversize/error), when a first beat cuts it open, when a
        # software reset withdraws it after it was published, or when a CDC/software
        # reset aborts it while open (drop_abort, at the reset itself so the count does
        # not wait for traffic; rx_counted then keeps its residue from counting again).
        # A last staged in the first CDC reset cycle is dropped, never published.
        drop_cut = Signal()
        drop_last = Signal()
        drop_fsm = Signal()
        drop_reset = Signal()
        drop_abort = Signal()
        rx_counted = Signal()  # the open frame was already counted by drop_abort
        old_counted = Signal()  # rx_counted applies to this beat (not a new first)
        reset_cmd = Signal()  # driven with the CSR logic below
        rx_publish = Signal()
        rx_open_after = Signal()  # a frame is still open after this cycle's beat
        self.comb += [
            rx_open_after.eq(Mux(rx_src.valid, ~rx_src.last, ~rx_first)),
            # a software reset withdraws a frame published this cycle or still pending
            drop_reset.eq(reset_cmd & (rx_publish | rx_pending)),
            old_counted.eq(rx_counted & ~rx_src.first),
            drop_cut.eq(rx_src.valid & rx_src.first & ~rx_first & ~rx_counted),
            drop_last.eq(rx_src.valid & rx_src.last &
                         (rx_discard | (rx_frame_end > self.mtu) | rx_src.error | cdc_rst_sys)),
            rx_publish.eq(rx_src.valid & rx_src.last & ~drop_last),
            # the frame left open by this cycle is aborted; count it unless it is the
            # already-counted one (a new first beat opens a fresh frame)
            drop_abort.eq((cdc_rst_sys | reset_cmd) & rx_open_after &
                          ~(rx_counted & ~(rx_src.valid & rx_src.first))),
        ]
        # The pulse sum is registered before the 32-bit add (the counter lags one
        # cycle), so the CDC-reset / lock-hold decode never reaches the carry chain.
        drop_inc = Signal(3)
        self.sync += [
            drop_inc.eq(drop_cut + (drop_last & ~old_counted) + drop_fsm + drop_reset + drop_abort),
            self.rx_drops.eq(self.rx_drops + drop_inc),
        ]
        self.sync += [
            If(rx_release, rx_pending.eq(0)),
            If(rx_src.valid,
                If(rx_src.first,
                    rx_drop.eq(rx_pending | ~eff_enabled | (fault != 0)),
                    rx_beat_idx.eq(1),
                    rx_bytes_acc.eq(rx_keep_bytes),
                ).Else(
                    If(rx_first, rx_drop.eq(1)),  # orphan beats: drop through their last
                    If(rx_beat_idx < nbuf - 1,
                        rx_beat_idx.eq(rx_beat_idx + 1),
                    ),
                    If(rx_bytes_acc < (1 << len_bits) - 16,
                        rx_bytes_acc.eq(rx_bytes_acc + rx_keep_bytes),
                    ),
                ),
                rx_first.eq(0),
                If(rx_src.first, rx_counted.eq(0)),
                If(rx_src.last,
                    rx_first.eq(1),
                    rx_counted.eq(0),
                    rx_beat_idx.eq(0),
                    rx_bytes_acc.eq(0),
                    rx_drop.eq(0),
                    If(rx_publish,
                        rx_pending.eq(1),
                        rx_length.eq(rx_frame_end),
                    ),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # sys domain: Descriptor Ring FSM (identical 32B ABI to EthernetDMA)
        # ------------------------------------------------------------------
        f = self.fsm = FSM(reset_state='IDLE')
        fsm_busy = Signal()
        self.busy = Signal()
        self.comb += [
            fsm_busy.eq(~f.ongoing('IDLE')),
            self.busy.eq(fsm_busy | rx_pending | (~rx_first & ~rx_drop)),
        ]

        # Software reset requires ~self.busy (never aborts in-flight DDR requests
        # or causes one-sided CDC resets). Only PLL unlock (cdc_rst_sys) aborts
        # TX_PUSH cleanly while simultaneously resetting both sides of the CDC.
        ok_q = Signal()  # self.ok sampled the cycle before commit (see writes below)
        irq_clear = Signal(3)
        self.comb += [
            self.irq.eq((irq_pending & irq_enable) != 0),
            # Admitted on ok_q like every other write, so it agrees with the APB
            # response (sampled the cycle before commit). Neither side can go busy
            # between that sample and the commit unnoticed: the descriptor FSM stays in
            # IDLE while any write is presented (selected spans exactly the sample and
            # commit cycles), and RX assembly resynchronizes on first.
            reset_cmd.eq(self.selected & self.commit & ok_q & self.write & (self.off == 0x80) & self.wdata[1]),
            irq_clear.eq(Mux(self.selected & self.commit & self.write & (self.off == 0xA4), self.wdata[:3], 0)),
        ]
        self.sync += irq_pending.eq((irq_pending & ~irq_clear) | event)

        ring_end_tx, ring_end_rx = Signal(33), Signal(33)
        self.comb += [
            ring_end_tx.eq(txbase + ((mask + 1) << 5)),
            ring_end_rx.eq(rxbase + ((mask + 1) << 5)),
        ]
        config_ok = (
            (mask >= 1) & ((mask & (mask + 1)) == 0)
            & (txbase >= min_address) & (rxbase >= min_address)
            & (txbase[:5] == 0) & (rxbase[:5] == 0)
            & (ring_end_tx <= ram_bytes) & (ring_end_rx <= ram_bytes)
        )

        txused, txadvance, rxused, rxadvance, rxleft = [Signal(32) for _ in range(5)]
        self.comb += [
            txused.eq(self.wdata - txcons),
            txadvance.eq(self.wdata - txprod),
            rxused.eq(rxprod - rxcons),
            rxadvance.eq(self.wdata - rxcons),
            rxleft.eq(rxprod - self.wdata),
        ]

        read_offsets = (
            0x80, 0x84, 0x88, 0x8C, 0x90, 0x94, 0x98, 0x9C,
            0xA0, 0xA4, 0xA8, 0xAC, 0xB0, 0xB4, 0xB8,
        )
        config_write = ((self.off == 0x88) | (self.off == 0x8C) | (self.off == 0x90)) & ~enabled & ~self.busy
        prod_write = (self.off == 0x94) & (txused <= (mask + 1)) & (txadvance <= (mask + 1))
        cons_write = (self.off == 0xA0) & (rxleft <= (mask + 1)) & (rxadvance <= (mask + 1))
        ctrl_write = (self.off == 0x80) & (self.wdata[2:] == 0) & Mux(
            self.wdata[1], ~self.busy, ~self.wdata[0] | (config_ok & (fault == 0) & ~cdc_rst_sys)
        )
        writable = config_write | prod_write | cons_write | ctrl_write | (self.off == 0xA4) | (self.off == 0xA8)

        raw_rdata = Signal(32)
        self.comb += [
            self.ok.eq(self.selected & Mux(self.write, writable, reduce(or_, [self.off == v for v in read_offsets]))),
            self.rdata.eq(Mux(self.selected & ~self.write, raw_rdata, 0)),
            raw_rdata.eq(0),
            Case(self.off, {
                0x80: raw_rdata.eq(enabled),
                0x84: raw_rdata.eq(self.busy | (rx_pending << 1) | ((fault != 0) << 8)),
                0x88: raw_rdata.eq(txbase),
                0x8C: raw_rdata.eq(rxbase),
                0x90: raw_rdata.eq(mask),
                0x94: raw_rdata.eq(txprod),
                0x98: raw_rdata.eq(txcons),
                0x9C: raw_rdata.eq(rxprod),
                0xA0: raw_rdata.eq(rxcons),
                0xA4: raw_rdata.eq(irq_pending),
                0xA8: raw_rdata.eq(irq_enable),
                0xAC: raw_rdata.eq(fault),
                0xB0: raw_rdata.eq(self.tx_frames),
                0xB4: raw_rdata.eq(self.rx_frames),
                0xB8: raw_rdata.eq(self.rx_drops),
            }),
        ]

        self.sync += [
            ok_q.eq(self.ok),
            If(self.selected & self.commit & ok_q & self.write,
                Case(self.off, {
                    0x80: enabled.eq(self.wdata[0] & ~self.wdata[1]),
                    0x88: txbase.eq(self.wdata),
                    0x8C: rxbase.eq(self.wdata),
                    0x90: mask.eq(self.wdata),
                    0x94: txprod.eq(self.wdata),
                    0xA0: rxcons.eq(self.wdata),
                    0xA8: irq_enable.eq(self.wdata[:3]),
                }),
            ),
            # CDC reset (PLL relock) or software reset: a frame still open after this
            # cycle's beat is put in drop-through mode rather than restarted, and is
            # counted now (drop_abort). Its residue is discarded through its last, or
            # cut by the next first beat, without counting it again (rx_counted).
            If((cdc_rst_sys | reset_cmd) & rx_open_after,
                rx_first.eq(0), rx_drop.eq(1), rx_counted.eq(1),
            ),
            If(reset_cmd,
                txprod.eq(0), txcons.eq(0), rxprod.eq(0), rxcons.eq(0),
                fault.eq(0), rx_pending.eq(0),
            ),
        ]

        # Descriptor & burst registers
        desc = Signal(256)
        chunk = Signal(256)
        descaddr = Signal(32)
        address = Signal(32)
        remaining = Signal(len_bits)
        beat_pair = Signal(idx_bits - 1)  # 32B beat index (0..mtu/32)
        tx_half = Signal()     # 0=lo128, 1=hi128
        is_rx = Signal()
        last_rx = Signal()
        desc_err = Signal()

        buf = desc[0:32]
        capacity = desc[32:64]
        declen = desc[64:96]
        flags = desc[96:128]
        buf_end = Signal(33)
        self.comb += buf_end.eq(buf + capacity)
        valid_buffer = (
            (buf >= min_address) & (buf[:5] == 0)
            & (capacity >= 32) & (capacity <= self.mtu) & (capacity[:5] == 0)
            & (buf_end <= ram_bytes)
        )
        available_rx = rxused < (mask + 1)

        # TX keep mask for final 128-bit beat (remaining in 1..16)
        tx_keep = Signal(16)
        self.comb += [
            tx_keep.eq(0xFFFF),
            If(remaining < 16,
                Case(remaining[:4], {
                    n: tx_keep.eq((1 << n) - 1) for n in range(1, 16)
                }),
            ),
        ]

        self.comb += [
            q.addr.eq(address),
            q.write.eq(0),
            q.data.eq(chunk),
            q.mask.eq(0),
            # RX memory read address: pair*2 (lo128) or pair*2+1 (hi128)
            rx_rd.adr.eq(Cat(f.ongoing('RX_LO'), beat_pair)),
            # TX inject stream (128-bit)
            inject_cdc.sink.data.eq(Mux(tx_half, chunk[128:256], chunk[0:128])),
            inject_cdc.sink.keep.eq(tx_keep),
            inject_cdc.sink.first.eq((beat_pair == 0) & ~tx_half),
            inject_cdc.sink.last.eq(remaining <= 16),
            inject_cdc.sink.error.eq(0),
        ]

        # The wide terms of the IDLE decision (32-bit ring compares and descriptor address
        # adds) are registered. They only change through this FSM's own actions or a CSR
        # write, so IDLE acts only when the previous cycle was an IDLE cycle with neither:
        # the registered values then match the live ones. Single-bit inputs stay live.
        avail_rx_q = Signal()
        tx_work_q = Signal()
        rx_da_q = Signal(32)
        tx_da_q = Signal(32)
        idle_act = Signal()
        fresh = Signal()
        self.sync += [
            avail_rx_q.eq(available_rx),
            tx_work_q.eq(txprod != txcons),
            rx_da_q.eq(rxbase + ((rxprod & mask) << 5)),
            tx_da_q.eq(txbase + ((txcons & mask) << 5)),
            fresh.eq(f.ongoing('IDLE') & ~idle_act & ~(self.selected & self.commit & self.write)),
        ]
        f.act('IDLE',
            If(~fresh | (self.selected & self.write),
            ).Elif(rx_pending & (~avail_rx_q | (fault != 0)),
                idle_act.eq(1),
                rx_release.eq(1),
                drop_fsm.eq(1),
            ).Elif(rx_pending & (last_rx == 0),
                idle_act.eq(1),
                NextValue(is_rx, 1), NextValue(last_rx, 1),
                NextValue(descaddr, rx_da_q),
                NextState('DESC_ADDR'),
            ).Elif(eff_enabled & (fault == 0) & tx_work_q,
                idle_act.eq(1),
                NextValue(is_rx, 0), NextValue(last_rx, 0),
                NextValue(descaddr, tx_da_q),
                NextState('DESC_ADDR'),
            ).Elif(rx_pending,
                idle_act.eq(1),
                NextValue(is_rx, 1), NextValue(last_rx, 1),
                NextValue(descaddr, rx_da_q),
                NextState('DESC_ADDR'),
            ),
        )
        f.act('DESC_ADDR',
            NextValue(address, descaddr),
            NextState('DESC_REQ'),
        )
        f.act('DESC_REQ',
            q.valid.eq(1),
            If(q.ready, NextState('DESC_WAIT')),
        )
        f.act('DESC_WAIT',
            r.ready.eq(1),
            If(r.valid,
                NextValue(desc, r.data),
                NextState('CHECK'),
            ),
        )
        f.act('CHECK',
            If(~flags[31],
                event.eq(4),
                NextValue(fault, 2),
                If(is_rx, rx_release.eq(1), drop_fsm.eq(1)),
                NextState('IDLE'),
            ).Else(
                NextValue(desc_err, ~valid_buffer | Mux(
                    is_rx,
                    rx_length > capacity,
                    (declen < 30) | (declen > self.mtu) | (declen > capacity),
                )),
                NextValue(address, buf),
                NextValue(remaining, Mux(is_rx, rx_length, declen)),
                NextValue(beat_pair, 0),
                NextValue(tx_half, 0),
                NextState('START'),
            ),
        )
        f.act('START',
            If(desc_err,
                event.eq(4),
                NextState('COMPLETE'),
            ).Elif(is_rx,
                NextState('RX_PRIME'),
            ).Else(
                NextState('TX_REQ'),
            ),
        )

        # TX path: read 256-bit beat from DDR -> push two 128-bit beats to inject_cdc
        f.act('TX_REQ',
            q.valid.eq(1),
            If(q.ready, NextState('TX_WAIT')),
        )
        f.act('TX_WAIT',
            r.ready.eq(1),
            If(r.valid,
                NextValue(chunk, r.data),
                NextValue(tx_half, 0),
                NextState('TX_PUSH'),
            ),
        )
        f.act('TX_PUSH',
            If(cdc_rst_sys,
                NextValue(remaining, 0),
                NextValue(fault, 3),
                event.eq(4),
                NextState('IDLE'),
            ).Else(
                inject_cdc.sink.valid.eq(1),
                If(inject_cdc.sink.ready,
                    If(remaining <= 16,
                        NextValue(remaining, 0),
                        NextState('COMPLETE'),
                    ).Elif(~tx_half,
                        NextValue(remaining, remaining - 16),
                        NextValue(tx_half, 1),
                    ).Else(
                        NextValue(remaining, remaining - 16),
                        NextValue(tx_half, 0),
                        NextValue(beat_pair, beat_pair + 1),
                        NextValue(address, address + 32),
                        NextState('TX_REQ'),
                    ),
                ),
            ),
        )

        # RX path: read lo128 then hi128 from rx_mem -> write 256-bit beat to DDR
        # In RX_PRIME: rx_rd.adr = beat_pair*2 (lo128) -> ready on next cycle in RX_LO
        f.act('RX_PRIME',
            NextState('RX_LO'),
        )
        # In RX_LO: capture lo128, and rx_rd.adr = beat_pair*2 + 1 (hi128)
        f.act('RX_LO',
            NextValue(chunk[0:128], rx_rd.dat_r),
            If(remaining <= 16,
                NextValue(chunk[128:256], 0),
                NextState('RX_WRITE'),
            ).Else(
                NextState('RX_HI'),
            ),
        )
        f.act('RX_HI',
            NextValue(chunk[128:256], rx_rd.dat_r),
            NextState('RX_WRITE'),
        )
        f.act('RX_WRITE',
            q.valid.eq(1),
            q.write.eq(1),
            If(q.ready, NextState('RX_WACK')),
        )
        f.act('RX_WACK',
            r.ready.eq(1),
            If(r.valid,
                If(remaining <= 32,
                    NextValue(remaining, 0),
                    NextState('COMPLETE'),
                ).Else(
                    NextValue(remaining, remaining - 32),
                    NextValue(beat_pair, beat_pair + 1),
                    NextValue(address, address + 32),
                    NextState('RX_PRIME'),
                ),
            ),
        )

        # Complete descriptor writeback (clears OWN31, sets DONE30, sets ERROR29 if desc_err)
        new_flags = Cat(flags[:29], desc_err, Constant(1, 1), Constant(0, 1))
        new_len = Mux(is_rx, Mux(desc_err, 0, rx_length), declen)
        f.act('COMPLETE',
            NextValue(address, descaddr),
            NextValue(chunk, Cat(desc[0:64], new_len, new_flags, desc[128:256])),
            NextState('COMP_WRITE'),
        )
        f.act('COMP_WRITE',
            q.valid.eq(1),
            q.write.eq(1),
            If(q.ready, NextState('COMP_ACK')),
        )
        f.act('COMP_ACK',
            r.ready.eq(1),
            If(r.valid,
                If(is_rx,
                    rx_release.eq(1),
                    NextValue(rxprod, rxprod + 1),
                    NextValue(self.rx_frames, self.rx_frames + 1),
                    event.eq(1),
                ).Else(
                    NextValue(txcons, txcons + 1),
                    NextValue(self.tx_frames, self.tx_frames + 1),
                    event.eq(2),
                ),
                NextState('IDLE'),
            ),
        )
