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
from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    pack_dma_header,
    packet_meta_layout,
    unpack_dma_header,
)


class RouterDMA(LiteXModule):
    """DDR3 descriptor-ring DMA bridging eth_xgmac (128b) <-> ddr (256b)."""

    mtu = 1600  # 16B router_dma_hdr + up to 1584B (99 beats) Ethernet/VLAN frame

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
        self.memory = EthernetDDRPort()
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
                stream.AsyncFIFO(mac128_layout(), depth=16, buffered=True)
            )
        )
        inject_cdc = ResetInserter(['sys'])(
            ClockDomainsRenamer({'write': 'sys', 'read': 'eth_xgmac'})(
                stream.AsyncFIFO(mac128_layout(), depth=16, buffered=True)
            )
        )
        self.submodules.punt_cdc = punt_cdc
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
                punt_cdc.sink.valid.eq(self.punt_sink.valid),
                punt_cdc.sink.data.eq(punt_hdr_word),
                punt_cdc.sink.keep.eq(0xFFFF),
                punt_cdc.sink.first.eq(1),
                punt_cdc.sink.last.eq(0),
                punt_cdc.sink.error.eq(0),
                self.punt_sink.ready.eq(0),
            ).Else(
                punt_cdc.sink.valid.eq(self.punt_sink.valid),
                punt_cdc.sink.data.eq(self.punt_sink.data),
                punt_cdc.sink.keep.eq(self.punt_sink.keep),
                punt_cdc.sink.first.eq(0),
                punt_cdc.sink.last.eq(self.punt_sink.last),
                punt_cdc.sink.error.eq(self.punt_sink.error),
                self.punt_sink.ready.eq(punt_cdc.sink.ready),
            )
        ]
        self.sync.eth_xgmac += [
            If(~punt_hdr_sent,
                If(self.punt_sink.valid & punt_cdc.sink.ready,
                    punt_hdr_sent.eq(1),
                ),
            ).Else(
                If(self.punt_sink.valid & punt_cdc.sink.ready & self.punt_sink.last,
                    punt_hdr_sent.eq(0),
                ),
            ),
        ]

        # ------------------------------------------------------------------
        # eth_xgmac domain: Must-Fix 2 Store-and-Forward Inject Collector
        # Strips Beat 0 (16B router_dma_hdr) and buffers the entire Ethernet
        # payload (up to 99 beats = 1584B) in a local 2 KiB BSRAM BEFORE
        # asserting inject_source.valid. This guarantees a 1400B CPU inject
        # frame holds Pipe 0 for only ~88 cycles (1.1 us) instead of ~900
        # cycles (11.5 us), preventing rx_fifo0 overflow under 10G line rate.
        # ------------------------------------------------------------------
        tx_mem = Memory(128, 128, name='router_dma_tx_buf')
        self.specials += tx_mem
        tx_wr = tx_mem.get_port(write_capable=True, clock_domain='eth_xgmac')
        tx_rd = tx_mem.get_port(clock_domain='eth_xgmac')
        self.specials += tx_wr, tx_rd

        inj_collecting = Signal(reset=1)
        inj_got_hdr = Signal()
        inj_wr_cnt = Signal(7)
        inj_last_keep = Signal(16)
        inj_draining = Signal()
        inj_rd_idx = Signal(7)
        inj_rd_rem = Signal(7)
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
            tx_wr.we.eq(inj_collecting & inject_cdc.source.valid & inj_got_hdr & (inj_wr_cnt < 100)),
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
                        ).Elif(inj_wr_cnt < 99,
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
        # sys domain: RX Frame Collector (128-bit x 128 = 2 KiB BSRAM)
        # ------------------------------------------------------------------
        enabled = Signal()
        txbase, rxbase = Signal(32), Signal(32)
        mask = Signal(8, reset=3)
        txprod, txcons, rxprod, rxcons = [Signal(32) for _ in range(4)]
        irq_pending, irq_enable, event = Signal(3), Signal(3), Signal(3)
        fault = Signal(4)

        rx_pending = Signal()
        rx_length = Signal(11)
        rx_beat_idx = Signal(7)
        rx_bytes_acc = Signal(11)
        rx_drop = Signal()
        rx_first = Signal(reset=1)
        rx_release = Signal()

        rx_src = punt_cdc.source
        rx_keep_nibs = [Signal(3) for _ in range(4)]
        rx_keep_bytes = Signal(5)
        for k in range(4):
            self.comb += rx_keep_nibs[k].eq(
                rx_src.keep[4 * k + 0] + rx_src.keep[4 * k + 1]
                + rx_src.keep[4 * k + 2] + rx_src.keep[4 * k + 3]
            )
        self.comb += rx_keep_bytes.eq((rx_keep_nibs[0] + rx_keep_nibs[1]) + (rx_keep_nibs[2] + rx_keep_nibs[3]))

        rx_discard = Signal()
        rx_frame_end = Signal(12)
        eff_enabled = Signal()
        self.comb += [
            eff_enabled.eq(enabled & ~cdc_rst_sys),
            rx_src.ready.eq(1),
            rx_discard.eq(Mux(rx_first, rx_pending | ~eff_enabled | (fault != 0), rx_drop)),
            rx_frame_end.eq(Mux(rx_first, rx_keep_bytes, rx_bytes_acc + rx_keep_bytes)),
        ]

        rx_mem = Memory(128, 128, name='router_dma_rx_buf')
        self.specials += rx_mem
        rx_wr = rx_mem.get_port(write_capable=True)
        rx_rd = rx_mem.get_port()
        self.specials += rx_wr, rx_rd

        self.comb += [
            rx_wr.adr.eq(Mux(rx_first, 0, rx_beat_idx)),
            rx_wr.dat_w.eq(rx_src.data),
            rx_wr.we.eq(rx_src.valid & ~rx_discard & (rx_frame_end <= self.mtu)),
        ]

        self.sync += [
            If(rx_release, rx_pending.eq(0)),
            If(rx_src.valid,
                If(rx_first,
                    rx_drop.eq(rx_pending | ~eff_enabled | (fault != 0)),
                    rx_beat_idx.eq(1),
                    rx_bytes_acc.eq(rx_keep_bytes),
                ).Else(
                    If(rx_beat_idx < 127,
                        rx_beat_idx.eq(rx_beat_idx + 1),
                    ),
                    If(rx_bytes_acc < 2032,
                        rx_bytes_acc.eq(rx_bytes_acc + rx_keep_bytes),
                    ),
                ),
                rx_first.eq(0),
                If(rx_src.last,
                    rx_first.eq(1),
                    rx_beat_idx.eq(0),
                    rx_bytes_acc.eq(0),
                    rx_drop.eq(0),
                    If(rx_discard | (rx_frame_end > self.mtu) | rx_src.error,
                        self.rx_drops.eq(self.rx_drops + 1),
                    ).Else(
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
        reset_cmd = Signal()
        irq_clear = Signal(3)
        self.comb += [
            self.irq.eq((irq_pending & irq_enable) != 0),
            reset_cmd.eq(self.selected & self.commit & self.write & (self.off == 0x80) & self.wdata[1] & ~self.busy),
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

        ok_q = Signal()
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
            If(reset_cmd,
                txprod.eq(0), txcons.eq(0), rxprod.eq(0), rxcons.eq(0),
                fault.eq(0), rx_first.eq(1), rx_beat_idx.eq(0),
                rx_bytes_acc.eq(0), rx_drop.eq(0), rx_pending.eq(0),
            ),
        ]

        # Descriptor & burst registers
        desc = Signal(256)
        chunk = Signal(256)
        descaddr = Signal(32)
        address = Signal(32)
        remaining = Signal(11)
        beat_pair = Signal(6)  # 32B beat index (0..50)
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

        f.act('IDLE',
            If(rx_pending & (~available_rx | (fault != 0)),
                rx_release.eq(1),
                NextValue(self.rx_drops, self.rx_drops + 1),
            ).Elif(rx_pending & (last_rx == 0),
                NextValue(is_rx, 1), NextValue(last_rx, 1),
                NextValue(descaddr, rxbase + ((rxprod & mask) << 5)),
                NextState('DESC_ADDR'),
            ).Elif(eff_enabled & (fault == 0) & (txprod != txcons),
                NextValue(is_rx, 0), NextValue(last_rx, 0),
                NextValue(descaddr, txbase + ((txcons & mask) << 5)),
                NextState('DESC_ADDR'),
            ).Elif(rx_pending,
                NextValue(is_rx, 1), NextValue(last_rx, 1),
                NextValue(descaddr, rxbase + ((rxprod & mask) << 5)),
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
                If(is_rx, rx_release.eq(1), NextValue(self.rx_drops, self.rx_drops + 1)),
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
