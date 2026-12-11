"""Top-Level Dual-10G Wire-Speed Hardware Router (Phase 1 Skeleton).

Architecture (all data-plane logic in existing 78.125 MHz ``eth_xgmac`` domain;
zero new global clock domains):
- 2 symmetric 128-bit Ingress Pipes (SFP0 + CPU PIPELINE_INJECT, SFP1):
  ``PacketParser`` -> Phase 1 Classification Policy -> 16 KiB ``PacketBuffer``
  (store-and-forward with atomic bad-FCS abort & non-blocking SOP tail drop).
- 2x3 Frame-Locked Crossbar:
  [PktBuf0, PktBuf1, CPU DIRECT_TX] -> [SFP0 Rewriter, SFP1 Rewriter, RouterDMA Punt].
- DDR3 ``RouterDMA`` (reusing ``EthernetDDRPort`` on ``DDRMemoryArbiter`` port 6)
  with 16-byte DSA-style metadata header and PLIC IRQ (``EXT_INT_ROUTER = 11``).
- Formal ``sd_cdc.crossing()`` APB (``sys`` 50 MHz) <-> ``eth_xgmac`` (78.125 MHz)
  atomic table command channel ready for Phase 2-4 lookup tables.
"""
from migen import *
from migen.genlib.cdc import MultiReg
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.sd_cdc import crossing
from gateware.machines.mega138k_ae350.peripherals.xgmac128 import mac128_layout
from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    ACT_DROP,
    ACT_FWD_PORT0,
    ACT_FWD_PORT1,
    ACT_PUNT_CPU,
    L3_ARP,
    MODE_BRIDGE_CROSS,
    MODE_DROP_ALL,
    MODE_L2_ARP_PUNT,
    MODE_PUNT_ALL,
    PORT_CPU,
    PORT_SFP0,
    PORT_SFP1,
    PUNT_ARP_ND,
    PUNT_NONE,
    PUNT_PORT_DEFAULT,
    packet_meta_layout,
    unpack_dma_header,
)
from gateware.machines.mega138k_ae350.peripherals.router.parser import PacketParser
from gateware.machines.mega138k_ae350.peripherals.router.pkt_buffer import PacketBuffer
from gateware.machines.mega138k_ae350.peripherals.router.rewriter import PacketRewriter
from gateware.machines.mega138k_ae350.peripherals.router.router_dma import RouterDMA


class _FrameArbiter(LiteXModule):
    """Frame-locked round-robin arbiter for N 128-bit packet streams + sideband meta.

    Once a source is granted, the grant is locked until ``valid & ready & last``
    so beats from different frames never interleave.
    """

    def __init__(self, n_sources):
        self.sinks = [stream.Endpoint(mac128_layout()) for _ in range(n_sources)]
        self.metas = [Record(packet_meta_layout()) for _ in range(n_sources)]
        self.reqs = [Signal() for _ in range(n_sources)]  # gated valid per source

        self.source = stream.Endpoint(mac128_layout())
        self.source_meta = Record(packet_meta_layout())

        locked = Signal()
        grant = Signal(max=max(2, n_sources))
        last_grant = Signal(max=max(2, n_sources))

        # Round-robin next-grant selection when not locked
        rr_grant = Signal(max=max(2, n_sources))
        rr_valid = Signal()
        cases = {}
        for prev in range(n_sources):
            order = [(prev + 1 + k) % n_sources for k in range(n_sources)]
            expr_g = Constant(0, max(1, (n_sources - 1).bit_length()))
            expr_v = Constant(0, 1)
            for idx in reversed(order):
                expr_g = Mux(self.reqs[idx], idx, expr_g)
                expr_v = Mux(self.reqs[idx], 1, expr_v)
            cases[prev] = [rr_grant.eq(expr_g), rr_valid.eq(expr_v)]
        self.comb += Case(last_grant, cases)

        # Registered grant: eliminates combinational cross-port req -> ready path.
        # Adds 1 cycle of inter-frame arbitration latency (absorbed by 10G IFG).
        out_cases = {}
        for i in range(n_sources):
            out_cases[i] = [
                self.source.valid.eq(self.reqs[i]),
                self.source.data.eq(self.sinks[i].data),
                self.source.keep.eq(self.sinks[i].keep),
                self.source.first.eq(self.sinks[i].first),
                self.source.last.eq(self.sinks[i].last),
                self.source.error.eq(self.sinks[i].error),
                self.source_meta.raw_bits().eq(self.metas[i].raw_bits()),
            ]
        self.comb += [
            If(locked,
                Case(grant, out_cases),
            ).Else(
                self.source.valid.eq(0),
            ),
        ]
        for i in range(n_sources):
            self.comb += self.sinks[i].ready.eq(locked & (grant == i) & self.source.ready)

        fire = Signal()
        self.comb += fire.eq(self.source.valid & self.source.ready)
        self.sync += [
            If(~locked,
                If(rr_valid,
                    grant.eq(rr_grant),
                    locked.eq(1),
                ),
            ).Else(
                If(fire & self.source.last,
                    locked.eq(0),
                    last_grant.eq(grant),
                ),
            ),
        ]


class RouterTop(LiteXModule):
    """Dual-10G hardware router top-level integrating Parser, PktBuf, Crossbar, Rewriter & RouterDMA."""

    ID_VALUE = 0xAE350D01  # Router v1 (Phase 1 skeleton + DDR3 RouterDMA)
    # Caps: [7:0]=ports(2), [15:8]=pktbuf_kb(8), [23:16]=dma_hdr_bytes(16), [24]=dma_present(1)
    CAPS_VALUE = (1 << 24) | (16 << 16) | (8 << 8) | 2

    def __init__(self, ram_bytes=1 << 30, min_address=0x100000, buf_depth_beats=512):
        # APB CSR interface (50 MHz sys domain, ROUTER_BASE = 0xF80D0000)
        self.off = Signal(12)
        self.wdata = Signal(32)
        self.rdata = Signal(32)
        self.selected = Signal()
        self.write = Signal()
        self.commit = Signal()
        self.ok = Signal()
        self.irq = Signal()

        # Dual 10G MAC 128-bit AXI-Stream interfaces (78.125 MHz eth_xgmac domain)
        self.sfp_rx = [stream.Endpoint(mac128_layout()) for _ in range(2)]
        self.sfp_tx = [stream.Endpoint(mac128_layout()) for _ in range(2)]
        # Raw Xge_pll lock input (synchronized into sys domain for CDC safety)
        self.xgmac_locked = Signal(reset=1)
        xgmac_lock_sys = Signal(reset=1)
        self.specials += MultiReg(self.xgmac_locked, xgmac_lock_sys, 'sys')

        # ------------------------------------------------------------------
        # DDR3 Slow-Path DMA (reuses EthernetDDRPort -> DDRMemoryArbiter)
        # ------------------------------------------------------------------
        self.submodules.dma = RouterDMA(ram_bytes=ram_bytes, min_address=min_address)
        self.memory = self.dma.memory
        self.comb += [
            self.irq.eq(self.dma.irq),
            self.dma.xgmac_lock_sys.eq(xgmac_lock_sys),
        ]

        # ------------------------------------------------------------------
        # APB Control Registers (sys domain) + CDC to eth_xgmac
        # ------------------------------------------------------------------
        # CTRL (0x08):
        #   [1:0] port0_mode (default 0 = MODE_BRIDGE_CROSS)
        #   [3:2] port1_mode (default 0 = MODE_BRIDGE_CROSS)
        #   [4]   arp_punt_en (punt ARP even in BRIDGE_CROSS mode)
        port_mode_sys = [Signal(2, reset=MODE_BRIDGE_CROSS) for _ in range(2)]
        arp_punt_sys = Signal(reset=0)

        port_mode_mac = [Signal(2) for _ in range(2)]
        arp_punt_mac = Signal()
        self.specials += [
            MultiReg(port_mode_sys[0], port_mode_mac[0], 'eth_xgmac'),
            MultiReg(port_mode_sys[1], port_mode_mac[1], 'eth_xgmac'),
            MultiReg(arp_punt_sys, arp_punt_mac, 'eth_xgmac'),
        ]

        # ------------------------------------------------------------------
        # M4 + Must-Fix 3: Formal APB (sys) <-> eth_xgmac Table Command CDC
        # ResetInserter(['sys']) held while ~xgmac_lock_sys + 8 sys cycles
        # after relock so Gray-code pointers settle cleanly on both sides.
        # ------------------------------------------------------------------
        tbl_cdc_rst = Signal()
        tbl_lock_hold = Signal(3, reset=7)
        self.sync += [
            If(~xgmac_lock_sys,
                tbl_lock_hold.eq(0),
            ).Elif(tbl_lock_hold != 7,
                tbl_lock_hold.eq(tbl_lock_hold + 1),
            ),
        ]
        self.comb += tbl_cdc_rst.eq(~xgmac_lock_sys | (tbl_lock_hold != 7))

        tbl_req_cdc = ResetInserter(['sys'])(
            crossing([('op', 8), ('addr', 32), ('data0', 32), ('data1', 32)], 'sys', 'eth_xgmac')
        )
        tbl_resp_cdc = ResetInserter(['sys'])(
            crossing([('status', 8), ('rdata0', 32)], 'eth_xgmac', 'sys')
        )
        self.submodules.tbl_req_cdc = tbl_req_cdc
        self.submodules.tbl_resp_cdc = tbl_resp_cdc
        self.comb += [
            tbl_req_cdc.reset_sys.eq(tbl_cdc_rst),
            tbl_resp_cdc.reset_sys.eq(tbl_cdc_rst),
        ]

        # Phase 1 eth_xgmac table command responder (scratchpad echo; Phase 2-4 attaches real tables)
        tbl_scratch = Signal(32)
        self.comb += [
            tbl_req_cdc.source.ready.eq(tbl_resp_cdc.sink.ready),
            tbl_resp_cdc.sink.valid.eq(tbl_req_cdc.source.valid),
            tbl_resp_cdc.sink.status.eq(0),
            tbl_resp_cdc.sink.rdata0.eq(Mux(tbl_req_cdc.source.op[0], tbl_req_cdc.source.data0, tbl_scratch)),
        ]
        self.sync.eth_xgmac += [
            If(tbl_req_cdc.source.valid & tbl_req_cdc.source.ready & tbl_req_cdc.source.op[0],
                tbl_scratch.eq(tbl_req_cdc.source.data0),
            ),
        ]

        # ------------------------------------------------------------------
        # eth_xgmac domain: CPU Inject (both DIRECT_TX and PIPELINE_INJECT)
        # enters Pipe 0 -> PktBuf0 for Store-and-Forward underrun protection
        # against 50 MHz DDR3 read gaps before 78.125 MHz XGMAC128TX.
        # ------------------------------------------------------------------
        inj_fields = unpack_dma_header(self.dma.inject_hdr)
        inj_out_port = inj_fields['out_port']

        # Pipe 0 Ingress Arbiter: SFP0 RX vs CPU Inject, followed by
        # a strictly registered PipeValid stage so RouterDMA -> p0_arb never
        # drives Parser0 / PktBuf0 BSRAM addresses combinationally.
        p0_arb = ClockDomainsRenamer('eth_xgmac')(_FrameArbiter(2))
        p0_reg = ClockDomainsRenamer('eth_xgmac')(stream.PipeValid(mac128_layout()))
        self.submodules.p0_arb = p0_arb
        self.submodules.p0_reg = p0_reg
        self.comb += [
            self.sfp_rx[0].connect(p0_arb.sinks[0]),
            p0_arb.reqs[0].eq(self.sfp_rx[0].valid),
            self.dma.inject_source.connect(p0_arb.sinks[1]),
            p0_arb.reqs[1].eq(self.dma.inject_source.valid),
            p0_arb.source.connect(p0_reg.sink),
        ]
        # Track whether Pipe 0's registered beat came from CPU Inject + latch out_port
        p0_from_cpu_reg = Signal()
        p0_cpu_out_port_reg = Signal(2)
        self.sync.eth_xgmac += [
            If(p0_arb.source.valid & p0_reg.sink.ready,
                p0_from_cpu_reg.eq(self.dma.inject_source.valid & self.dma.inject_source.ready),
                If(self.dma.inject_source.valid & self.dma.inject_source.ready & self.dma.inject_source.first,
                    p0_cpu_out_port_reg.eq(inj_out_port),
                ),
            ),
        ]

        # Pipe 1 registered ingress stage (cuts EthernetSFP10G rx_fifo1 -> Parser1 path)
        p1_reg = ClockDomainsRenamer('eth_xgmac')(stream.PipeValid(mac128_layout()))
        self.submodules.p1_reg = p1_reg
        self.comb += self.sfp_rx[1].connect(p1_reg.sink)

        # ------------------------------------------------------------------
        # eth_xgmac domain: Dual Symmetric Ingress Pipes (Parser + Policy + PktBuf)
        # ------------------------------------------------------------------
        self.parsers = []
        self.pkt_bufs = []
        pipe_streams = [p0_reg.source, p1_reg.source]

        for idx in range(2):
            parser = ClockDomainsRenamer('eth_xgmac')(PacketParser(port_id=idx))
            pktbuf = ClockDomainsRenamer('eth_xgmac')(
                PacketBuffer(depth_beats=buf_depth_beats, max_frame_beats=99, meta_depth=32, name_prefix=f'rtr_buf{idx}')
            )
            setattr(self.submodules, f'parser{idx}', parser)
            setattr(self.submodules, f'pktbuf{idx}', pktbuf)
            self.parsers.append(parser)
            self.pkt_bufs.append(pktbuf)

            src = pipe_streams[idx]
            self.comb += [
                src.connect(pktbuf.sink),
                parser.snoop_valid.eq(src.valid),
                parser.snoop_ready.eq(pktbuf.sink.ready),
                parser.snoop_last.eq(src.last),
                parser.snoop_data.eq(src.data),
                parser.snoop_keep.eq(src.keep),
            ]
            if idx == 0:
                self.comb += parser.in_port_override.eq(Mux(p0_from_cpu_reg, PORT_CPU, PORT_SFP0))
            else:
                self.comb += parser.in_port_override.eq(PORT_SFP1)

            # Phase 1 Classification / Forwarding Policy (combinational on registered parser.meta)
            policy_meta = Record(packet_meta_layout())
            peer_act = ACT_FWD_PORT1 if idx == 0 else ACT_FWD_PORT0
            is_arp_or_bcast = (parser.meta.l3_type == L3_ARP) | parser.dst_is_bcast

            # Copy all parsed fields first, then override action & punt_reason
            self.comb += [
                policy_meta.raw_bits().eq(parser.meta.raw_bits()),
                pktbuf.meta_in.raw_bits().eq(policy_meta.raw_bits()),
            ]

            act = Signal(3)
            preason = Signal(4)
            self.comb += [
                If(parser.meta.in_port == PORT_CPU,
                    # CPU Inject: validate out_port in {0, 1}; drop invalid ports (Should-Fix #6)
                    If(p0_cpu_out_port_reg == 0,
                        act.eq(ACT_FWD_PORT0),
                    ).Elif(p0_cpu_out_port_reg == 1,
                        act.eq(ACT_FWD_PORT1),
                    ).Else(
                        act.eq(ACT_DROP),
                    ),
                    preason.eq(PUNT_NONE),
                ).Elif(port_mode_mac[idx] == MODE_PUNT_ALL,
                    act.eq(ACT_PUNT_CPU),
                    preason.eq(PUNT_PORT_DEFAULT),
                ).Elif(port_mode_mac[idx] == MODE_L2_ARP_PUNT,
                    If(is_arp_or_bcast,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_ARP_ND),
                    ).Else(
                        act.eq(peer_act),
                        preason.eq(PUNT_NONE),
                    ),
                ).Elif(port_mode_mac[idx] == MODE_DROP_ALL,
                    act.eq(ACT_DROP),
                    preason.eq(PUNT_NONE),
                ).Else(
                    # MODE_BRIDGE_CROSS (default)
                    If(arp_punt_mac & (parser.meta.l3_type == L3_ARP),
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_ARP_ND),
                    ).Else(
                        act.eq(peer_act),
                        preason.eq(PUNT_NONE),
                    ),
                ),
                policy_meta.action.eq(act),
                policy_meta.punt_reason.eq(preason),
            ]

        # ------------------------------------------------------------------
        # eth_xgmac domain: Pure 2x3 Frame-Locked Crossbar + Dual Rewriters
        #   Sources: PktBuf0, PktBuf1
        #   Sinks:   SFP0 TX (Rewriter0), SFP1 TX (Rewriter1), RouterDMA Punt
        # ------------------------------------------------------------------
        arb_sfp0 = ClockDomainsRenamer('eth_xgmac')(_FrameArbiter(2))
        arb_sfp1 = ClockDomainsRenamer('eth_xgmac')(_FrameArbiter(2))
        arb_punt = ClockDomainsRenamer('eth_xgmac')(_FrameArbiter(2))
        self.submodules.arb_sfp0 = arb_sfp0
        self.submodules.arb_sfp1 = arb_sfp1
        self.submodules.arb_punt = arb_punt

        # Connect PktBuf0 & PktBuf1 to the 3 egress arbiters
        for p in range(2):
            buf_src = self.pkt_bufs[p].source
            buf_meta = self.pkt_bufs[p].source_meta
            for arb, target_act in ((arb_sfp0, ACT_FWD_PORT0), (arb_sfp1, ACT_FWD_PORT1), (arb_punt, ACT_PUNT_CPU)):
                self.comb += [
                    arb.reqs[p].eq(buf_src.valid & (buf_meta.action == target_act)),
                    arb.sinks[p].valid.eq(buf_src.valid & (buf_meta.action == target_act)),
                    arb.sinks[p].data.eq(buf_src.data),
                    arb.sinks[p].keep.eq(buf_src.keep),
                    arb.sinks[p].first.eq(buf_src.first),
                    arb.sinks[p].last.eq(buf_src.last),
                    arb.sinks[p].error.eq(buf_src.error),
                    arb.metas[p].raw_bits().eq(buf_meta.raw_bits()),
                ]
            self.comb += buf_src.ready.eq(
                Mux(buf_meta.action == ACT_FWD_PORT0, arb_sfp0.sinks[p].ready,
                    Mux(buf_meta.action == ACT_FWD_PORT1, arb_sfp1.sinks[p].ready,
                        Mux(buf_meta.action == ACT_PUNT_CPU, arb_punt.sinks[p].ready, 1)))
            )

        # Egress Rewriters -> SFP0 TX / SFP1 TX
        self.rewriters = []
        for idx, arb in ((0, arb_sfp0), (1, arb_sfp1)):
            rw = ClockDomainsRenamer('eth_xgmac')(PacketRewriter())
            setattr(self.submodules, f'rewriter{idx}', rw)
            self.rewriters.append(rw)
            self.comb += [
                arb.source.connect(rw.sink),
                rw.meta.raw_bits().eq(arb.source_meta.raw_bits()),
                rw.new_dmac.eq(0),
                rw.new_smac.eq(0),
                rw.source.connect(self.sfp_tx[idx]),
            ]

        # Punt Egress -> RouterDMA
        self.comb += [
            arb_punt.source.connect(self.dma.punt_sink),
            self.dma.punt_meta.raw_bits().eq(arb_punt.source_meta.raw_bits()),
        ]

        # ------------------------------------------------------------------
        # Status & Counter CDC to 50 MHz sys domain
        # ------------------------------------------------------------------
        buf_used_sys = [Signal(11) for _ in range(2)]
        rx_ok_sys = [Signal(32) for _ in range(2)]
        rx_buf_drops_sys = [Signal(32) for _ in range(2)]
        rx_err_drops_sys = [Signal(32) for _ in range(2)]
        pol_drops_sys = [Signal(32) for _ in range(2)]
        for idx in range(2):
            self.specials += [
                MultiReg(self.pkt_bufs[idx].used_beats, buf_used_sys[idx], 'sys'),
                MultiReg(self.pkt_bufs[idx].rx_ok_frames, rx_ok_sys[idx], 'sys'),
                MultiReg(self.pkt_bufs[idx].rx_buf_drops, rx_buf_drops_sys[idx], 'sys'),
                MultiReg(self.pkt_bufs[idx].rx_err_drops, rx_err_drops_sys[idx], 'sys'),
                MultiReg(self.pkt_bufs[idx].policy_drops, pol_drops_sys[idx], 'sys'),
            ]

        # ------------------------------------------------------------------
        # APB Register File (0xF80D0000)
        #   0x00..0x58: Router core CSRs & Table CDC command interface
        #   0x80..0xBC: RouterDMA CSRs (delegated)
        # ------------------------------------------------------------------
        cmd_addr = Signal(32)
        cmd_data0 = Signal(32)
        cmd_data1 = Signal(32)
        cmd_op = Signal(8)
        cmd_busy = Signal()
        cmd_done = Signal()
        cmd_status = Signal(8)
        cmd_rdata0 = Signal(32)
        cmd_trigger = Signal()
        cmd_timeout = Signal(10)  # 1024 sys cycles (~20 us) timeout if eth_xgmac stopped

        self.comb += [
            tbl_req_cdc.sink.valid.eq(cmd_trigger),
            tbl_req_cdc.sink.op.eq(cmd_op),
            tbl_req_cdc.sink.addr.eq(cmd_addr),
            tbl_req_cdc.sink.data0.eq(cmd_data0),
            tbl_req_cdc.sink.data1.eq(cmd_data1),
            tbl_resp_cdc.source.ready.eq(1),
        ]
        self.sync += [
            If(cmd_trigger & tbl_req_cdc.sink.ready,
                cmd_trigger.eq(0),
            ),
            If(tbl_resp_cdc.source.valid,
                cmd_busy.eq(0),
                cmd_done.eq(1),
                cmd_trigger.eq(0),
                cmd_timeout.eq(0),
                cmd_status.eq(tbl_resp_cdc.source.status),
                cmd_rdata0.eq(tbl_resp_cdc.source.rdata0),
            ).Elif(cmd_busy,
                If(~xgmac_lock_sys | (cmd_timeout == 0x3FF),
                    cmd_busy.eq(0),
                    cmd_done.eq(1),
                    cmd_trigger.eq(0),
                    cmd_timeout.eq(0),
                    cmd_status.eq(0xFF),  # TIMEOUT / PLL unlocked
                ).Else(
                    cmd_timeout.eq(cmd_timeout + 1),
                ),
            ),
        ]

        # Delegate 0x80..0xBC to self.dma
        dma_sel = Signal()
        self.comb += [
            dma_sel.eq(self.selected & (self.off >= 0x80)),
            self.dma.off.eq(self.off),
            self.dma.wdata.eq(self.wdata),
            self.dma.write.eq(self.write),
            self.dma.selected.eq(dma_sel),
            self.dma.commit.eq(self.commit),
        ]

        read_map = {
            0x00: Constant(self.ID_VALUE, 32),
            0x04: Constant(self.CAPS_VALUE, 32),
            0x08: Cat(port_mode_sys[0], port_mode_sys[1], arp_punt_sys),
            0x0C: Cat(buf_used_sys[0], Constant(0, 5), buf_used_sys[1], Constant(0, 5)),
            0x10: rx_ok_sys[0],
            0x14: rx_buf_drops_sys[0],
            0x18: rx_err_drops_sys[0],
            0x1C: pol_drops_sys[0],
            0x20: rx_ok_sys[1],
            0x24: rx_buf_drops_sys[1],
            0x28: rx_err_drops_sys[1],
            0x2C: pol_drops_sys[1],
            0x40: cmd_op,
            0x44: cmd_addr,
            0x48: cmd_data0,
            0x4C: cmd_data1,
            0x50: Cat(cmd_busy, cmd_done, Constant(0, 6), cmd_status),
            0x54: cmd_rdata0,
        }
        writable_offs = (0x08, 0x40, 0x44, 0x48, 0x4C)
        core_read_hit = Signal()
        core_write_hit = Signal()
        core_ok = Signal()
        core_rdata = Signal(32)
        self.comb += [
            core_read_hit.eq(Cat(*[self.off == o for o in read_map]) != 0),
            core_write_hit.eq(Cat(*[self.off == o for o in writable_offs]) != 0),
            core_ok.eq(self.selected & (self.off < 0x80) & Mux(self.write, core_write_hit, core_read_hit)),
            Case(self.off, {
                **{o: core_rdata.eq(v) for o, v in read_map.items()},
                'default': core_rdata.eq(0),
            }),
            self.ok.eq(Mux(self.off >= 0x80, self.dma.ok, core_ok)),
            self.rdata.eq(Mux(self.off >= 0x80, self.dma.rdata, core_rdata)),
        ]

        admit = Signal()
        self.sync += admit.eq(core_ok & self.write)
        go = self.commit & admit
        self.sync += [
            If(go,
                Case(self.off, {
                    0x08: [
                        port_mode_sys[0].eq(self.wdata[0:2]),
                        port_mode_sys[1].eq(self.wdata[2:4]),
                        arp_punt_sys.eq(self.wdata[4]),
                    ],
                    0x40: [
                        If(~cmd_busy,
                            cmd_op.eq(self.wdata[0:8]),
                            cmd_busy.eq(1),
                            cmd_done.eq(0),
                            cmd_timeout.eq(0),
                            cmd_trigger.eq(1),
                        ),
                    ],
                    0x44: cmd_addr.eq(self.wdata),
                    0x48: cmd_data0.eq(self.wdata),
                    0x4C: cmd_data1.eq(self.wdata),
                }),
            ),
        ]
