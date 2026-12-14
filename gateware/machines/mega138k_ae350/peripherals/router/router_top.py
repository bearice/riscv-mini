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
from migen.genlib.cdc import BusSynchronizer, MultiReg
from gateware.machines.mega138k_ae350.cdc_lean import CounterMirror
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
    L3_IPV4,
    L3_IPV6,
    MODE_BRIDGE_CROSS,
    MODE_DROP_ALL,
    MODE_L2_ARP_PUNT,
    MODE_L3_ROUTE,
    MODE_PUNT_ALL,
    PORT_CPU,
    PORT_SFP0,
    PORT_SFP1,
    PUNT_ARP_ND,
    PUNT_L3_MISS,
    PUNT_LOCAL_CPU,
    PUNT_MTU_EXCEEDED,
    PUNT_NONE,
    PUNT_PORT_DEFAULT,
    PUNT_TTL_EXPIRED,
    TABLE_L3_V4,
    TABLE_L3_V6,
    TABLE_MY_MAC,
    TABLE_NEXTHOP,
    TABLE_SCRATCH,
    TABLE_VIF,
    VLAN_OP_NONE,
    VLAN_OP_SWAP,
    packet_meta_layout,
    unpack_dma_header,
)
from gateware.machines.mega138k_ae350.peripherals.router.l3_route import (
    L3RouteTable,
    ROUTE_DROP,
    ROUTE_LOCAL_CPU,
)
from gateware.machines.mega138k_ae350.peripherals.router.nexthop_table import NexthopTable
from gateware.machines.mega138k_ae350.peripherals.router.parser import PacketParser
from gateware.machines.mega138k_ae350.peripherals.router.pkt_buffer import PacketBuffer
from gateware.machines.mega138k_ae350.peripherals.router.rewriter import PacketRewriter
from gateware.machines.mega138k_ae350.peripherals.router.router_dma import RouterDMA
from gateware.machines.mega138k_ae350.peripherals.router.vif_table import VIFTable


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
        # Lookahead source select, valid on the grant-lock cycle (1 cycle before Beat 0),
        # so the synchronous NexthopTable BSRAM MAC read is ready on Beat 0.
        self.nh_sel = Signal(max=max(2, n_sources))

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

        self.comb += self.nh_sel.eq(Mux(locked, grant, rr_grant))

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
    # Registered classification/lookup stages between parser meta and PacketBuffer commit
    POLICY_STAGES = 9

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
        #   [2:0] port0_mode (default 0 = MODE_BRIDGE_CROSS; 4 = MODE_L3_ROUTE)
        #   [6:4] port1_mode (default 0 = MODE_BRIDGE_CROSS; 4 = MODE_L3_ROUTE)
        #   [8]   arp_punt_en (punt ARP even in BRIDGE_CROSS mode)
        port_mode_sys = [Signal(3, reset=MODE_BRIDGE_CROSS) for _ in range(2)]
        arp_punt_sys = Signal(reset=0)

        # Multi-bit mode fields must change atomically (e.g. DROP_ALL 3 -> L3_ROUTE 4 must
        # never pass through BRIDGE_CROSS 0), so CTRL crosses as one handshaked word.
        port_mode_mac = [Signal(3) for _ in range(2)]
        arp_punt_mac = Signal()
        self.submodules.ctrl_cdc = ctrl_cdc = BusSynchronizer(7, 'sys', 'eth_xgmac')
        self.comb += [
            ctrl_cdc.i.eq(Cat(port_mode_sys[0], port_mode_sys[1], arp_punt_sys)),
            Cat(port_mode_mac[0], port_mode_mac[1], arp_punt_mac).eq(ctrl_cdc.o),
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
            crossing(
                [('op', 8), ('addr', 32), ('data0', 32), ('data1', 32), ('data2', 32), ('data3', 32)],
                'sys', 'eth_xgmac', name='rtr_tbl_req', depth=2,
            )
        )
        tbl_resp_cdc = ResetInserter(['sys'])(
            crossing([('status', 8), ('rdata0', 32)], 'eth_xgmac', 'sys', depth=2)
        )
        self.submodules.tbl_req_cdc = tbl_req_cdc
        self.submodules.tbl_resp_cdc = tbl_resp_cdc
        self.comb += [
            tbl_req_cdc.reset_sys.eq(tbl_cdc_rst),
            tbl_resp_cdc.reset_sys.eq(tbl_cdc_rst),
        ]

        # ------------------------------------------------------------------
        # Phase 2 Shared Lookup Tables (eth_xgmac domain, dual-pipe concurrent)
        # ------------------------------------------------------------------
        self.submodules.vif_table = vif_table = ClockDomainsRenamer('eth_xgmac')(VIFTable(n_entries=16, n_pipes=2))
        # One LPM engine shared by both pipes in alternating eth_xgmac cycles (see the
        # per-pipe policy stages below); the TCAM compares dominate Phase 2 logic.
        self.submodules.l3_route = l3_route = ClockDomainsRenamer('eth_xgmac')(L3RouteTable(n_v4=32, n_v6=16, n_pipes=1))
        self.submodules.nexthop = nexthop = ClockDomainsRenamer('eth_xgmac')(NexthopTable(n_entries=64))

        # eth_xgmac table command dispatcher (op[7:4] = table_id, op[0] = write)
        tbl_scratch = Signal(32)
        req_fire = Signal()
        req_tid = tbl_req_cdc.source.op[4:8]
        req_wr = tbl_req_cdc.source.op[0]
        # A command is applied on the first cycle it is presented (req_fire), and its
        # response (DONE) is held back TBL_RESP_DELAY cycles. Every frame whose lookup could
        # still see the pre-write table state has then committed to its PacketBuffer and is
        # counted in FENCEn.enqueued before software can observe DONE and sample the fence.
        # (+ the L3 table's own registered write stage, the slowest table to apply a write)
        TBL_RESP_DELAY = self.POLICY_STAGES + 4 + max(l3_route.WR_LATENCY, vif_table.WR_LATENCY)
        tbl_wait = Signal(max=TBL_RESP_DELAY + 1)
        tbl_resp_now = Signal()
        self.comb += [
            tbl_resp_now.eq(tbl_req_cdc.source.valid & (tbl_wait == TBL_RESP_DELAY)),
            tbl_req_cdc.source.ready.eq(tbl_resp_now & tbl_resp_cdc.sink.ready),
            req_fire.eq(tbl_req_cdc.source.valid & (tbl_wait == 0)),
            tbl_resp_cdc.sink.valid.eq(tbl_resp_now),
            tbl_resp_cdc.sink.status.eq(0),
            tbl_resp_cdc.sink.rdata0.eq(Mux(req_wr, tbl_req_cdc.source.data0, tbl_scratch)),
        ]
        # Table writes are registered once before reaching the lookup tables, so the
        # CDC FIFO read data and the v6 prefix-length decode stay off the table registers.
        # Software sees no difference: the next command crosses the CDC long after.
        self.sync.eth_xgmac += [
            # Dispatch writes to Phase 2 lookup tables
            vif_table.wr_en.eq(req_fire & req_wr & (req_tid == TABLE_VIF)),
            vif_table.wr_idx.eq(tbl_req_cdc.source.addr[:4]),
            vif_table.wr_data0.eq(tbl_req_cdc.source.data0),
            vif_table.wr_data1.eq(tbl_req_cdc.source.data1),
            vif_table.my_mac_wr_en.eq(req_fire & req_wr & (req_tid == TABLE_MY_MAC)),
            vif_table.my_mac_wr_lo.eq(tbl_req_cdc.source.data0),
            vif_table.my_mac_wr_hi.eq(tbl_req_cdc.source.data1[:16]),
            l3_route.v4_wr_en.eq(req_fire & req_wr & (req_tid == TABLE_L3_V4)),
            l3_route.v4_wr_idx.eq(tbl_req_cdc.source.addr[:5]),
            l3_route.v4_wr_prefix.eq(tbl_req_cdc.source.data0),
            l3_route.v4_wr_mask.eq(tbl_req_cdc.source.data1),
            l3_route.v4_wr_meta.eq(tbl_req_cdc.source.data2),
            l3_route.v6_wr_en.eq(req_fire & req_wr & (req_tid == TABLE_L3_V6)),
            l3_route.v6_wr_idx.eq(tbl_req_cdc.source.addr[:4]),
            l3_route.v6_wr_prefix_hi.eq(tbl_req_cdc.source.data0),
            l3_route.v6_wr_prefix_lo.eq(tbl_req_cdc.source.data1),
            l3_route.v6_wr_meta.eq(tbl_req_cdc.source.data2),
            nexthop.wr_en.eq(req_fire & req_wr & (req_tid == TABLE_NEXTHOP)),
            nexthop.wr_idx.eq(tbl_req_cdc.source.addr[:6]),
            nexthop.wr_data0.eq(tbl_req_cdc.source.data0),
            nexthop.wr_data1.eq(tbl_req_cdc.source.data1),
            nexthop.wr_data2.eq(tbl_req_cdc.source.data2),
            nexthop.wr_data3.eq(tbl_req_cdc.source.data3),
        ]
        self.sync.eth_xgmac += [
            If(tbl_req_cdc.source.valid & tbl_req_cdc.source.ready,
                tbl_wait.eq(0),
            ).Elif(tbl_req_cdc.source.valid & (tbl_wait != TBL_RESP_DELAY),
                tbl_wait.eq(tbl_wait + 1),
            ),
            If(req_fire & req_wr & (req_tid == TABLE_SCRATCH),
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

        # Shared LPM engine time slots: slot 0 serves pipe 0, slot 1 serves pipe 1.
        # A pipe's request sits in S1a for one cycle and S1b for the next, so exactly one
        # of those cycles is its slot; the result is ready for S2 two cycles after S1a.
        # Only frames of >= 2 beats claim a slot, so claims on one pipe are >= 2 cycles
        # apart. 1-beat frames (<= 16 bytes, e.g. CPU TX before XGMAC padding) still
        # commit but never use the LPM result (L3 mode sends them to the CPU).
        rt_slot = Signal()
        self.sync.eth_xgmac += rt_slot.eq(~rt_slot)
        rt_req = []   # per pipe: (s1a_valid, s1a_fields, s1b_valid, s1b_fields)
        rt_s2 = [Record([('hit', 1), ('action', 2), ('nh', 6)], name=f'rtr_p{i}_s2_rt') for i in range(2)]

        for idx in range(2):
            parser = ClockDomainsRenamer('eth_xgmac')(PacketParser(port_id=idx))
            pktbuf = ClockDomainsRenamer('eth_xgmac')(
                PacketBuffer(depth_beats=buf_depth_beats, max_frame_beats=99, meta_depth=32,
                             name_prefix=f'rtr_buf{idx}', commit_delay=self.POLICY_STAGES)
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

            # Phase 1 + Phase 2 Classification / L3 Routing Policy, pipelined over
            # POLICY_STAGES eth_xgmac cycles (PacketBuffer delays its commit to match):
            #   S1a: register parser outputs + VIF CAM result + MY_MAC compare
            #   S1b: hold for the shared IPv4/IPv6 LPM engine slot (VRF from S1)
            #   S1c: LPM engine match-vector cycle
            #   S1d: LPM engine priority-select cycle
            #   S2:  LPM result registered; nexthop metadata BSRAM read issued
            #   S2b: nexthop BSRAM output; MTU / VLAN-state / validity compares
            #   S3:  every decision input is a flop; decision registered
            #   S4:  registered decision merged into the ring metadata -> meta_in
            # Every stage shifts each cycle, so back-to-back frames never stall.
            vif_lk = vif_table.lookups[idx]
            nh_lk = nexthop.ingress[idx]

            def _reg(src, name, width=None):
                r = Signal(width if width is not None else len(src), name=f'rtr_p{idx}_{name}')
                self.sync.eth_xgmac += r.eq(src)
                return r

            # ---- S1a ----
            self.comb += [
                vif_lk.port.eq(idx),
                vif_lk.has_vlan.eq(parser.meta.has_vlan),
                vif_lk.vlan_id.eq(parser.meta.vlan_id),
            ]
            short_frame = Signal(name=f'rtr_p{idx}_short_frame')
            self.comb += short_frame.eq(parser.meta.pkt_len <= 16)
            s1_fields = [
                ('bcast_arp', (parser.meta.l3_type == L3_ARP) | parser.dst_is_bcast),
                # Group bit of the first DMAC byte (wire byte 0, bit 0): multicast incl. IPv6 ND 33:33:..
                ('mcast', parser.dst_mac[0]),
                ('mymac', parser.dst_mac == vif_table.my_mac),
                ('hdr_ok', parser.l3_hdr_ok),
                # IPv4 options and IPv6 Hop-by-Hop (incl. Jumbo Payload, whose Payload Length 0
                # defeats the length checks) are router-processed: slow path
                ('slow', parser.ipv4_opts | ((parser.meta.l3_type == L3_IPV6) & (parser.meta.l4_proto == 0))),
                ('ip_len', parser.ip_len),
                # The VIF match vector is registered from the previous cycle's parser
                # fields (see VIFTable), valid only for frames of >= 2 beats. A <= 16-byte
                # frame is punted LOCAL_CPU anyway; it reports a VIF miss.
                ('vif_hit', vif_lk.hit & ~short_frame),
                ('vif_l3', vif_lk.l3_en & ~short_frame),
                ('vif', Mux(short_frame, 0, vif_lk.vif_id)),
                ('vrf', Mux(short_frame, 0, vif_lk.vrf_id)),
                # Parser fields the decision needs, carried in flops so no BSRAM output
                # (metadata ring) sits on the decision path
                ('l3_type', parser.meta.l3_type),
                ('ttl', parser.meta.ttl),
                ('has_vlan', parser.meta.has_vlan),
                ('in_port', parser.meta.in_port),
                ('short', short_frame),
            ]
            if idx == 0:
                s1_fields.append(('cpu_port', p0_cpu_out_port_reg))
            s1 = {n: _reg(v, f's1_{n}', 1 if n in ('bcast_arp', 'mcast', 'mymac', 'hdr_ok', 'slow',
                                                   'has_vlan', 'short') else None)
                  for n, v in s1_fields}
            # Only frames of >= 2 beats claim an LPM slot (see rt_slot)
            s1_valid = _reg(parser.meta_valid & (parser.meta.pkt_len > 16), 's1_valid', 1)
            s1_req = Cat(_reg(parser.meta.l3_type, 's1_l3_type'), s1['vrf'],
                         _reg(parser.meta.dst_ip, 's1_dst_ip'), _reg(parser.dst_ip_v6_hi64, 's1_v6hi'))

            # ---- S1b / S1c: shared LPM engine slot + its 1-cycle pipeline ----
            s1b_valid = _reg(s1_valid, 's1b_valid', 1)
            s1b_req = _reg(s1_req, 's1b_req')
            rt_req.append((s1_valid, s1_req, s1b_valid, s1b_req))

            # ---- S2b / S3: small decision inputs, delayed S1a -> S1b -> S1c -> S1d -> S2 -> S2b -> S3 ----
            def _delay(src, name, n):
                for k in range(n):
                    src = _reg(src, f'{name}_d{k + 1}')
                return src
            s2b = {n: _delay(v, f's2_{n}', self.POLICY_STAGES - 4) for n, v in s1.items()}
            s3 = {n: _reg(v, f's3_{n}') for n, v in s2b.items()}
            is_arp_or_bcast = s3['bcast_arp']
            is_mcast = s3['mcast']
            is_mymac = s3['mymac']
            hdr_ok = s3['hdr_ok']
            slow_path = s3['slow']
            cpu_out_port = s3['cpu_port'] if idx == 0 else Constant(0, 2)
            vif_hit = s3['vif_hit']
            vif_l3 = s3['vif_l3']
            vif_id = s3['vif']
            vrf_id = s3['vrf']
            l3_type = s3['l3_type']
            # S2: nexthop ingress lookup from the LPM result (a synchronous BSRAM read, so
            # nh_lk.* is valid at S2b). S2b compares the BSRAM output and registers only the
            # results, so the S3 decision starts from flops.
            self.comb += nh_lk.idx.eq(rt_s2[idx].nh)
            rt_hit = _reg(_reg(rt_s2[idx].hit, 's2b_rt_hit'), 's3_rt_hit')
            rt_action = _reg(_reg(rt_s2[idx].action, 's2b_rt_action'), 's3_rt_action')
            rt_nh = _reg(_reg(rt_s2[idx].nh, 's2b_rt_nh'), 's3_rt_nh')
            nh_valid = _reg(nh_lk.valid, 's3_nh_valid')
            # Nexthop MTU is an L3 MTU: compare the declared datagram length (validated
            # against the received bytes by parser.l3_hdr_ok).
            mtu_exceeded = _reg(s2b['ip_len'] > nh_lk.mtu, 's3_mtu_exc')
            # The rewriter implements VLAN NONE (untagged in/out) and SWAP (tagged in/out) only;
            # PUSH/POP and tag-state mismatches go to the CPU slow path instead of leaking a VID.
            vlan_ok = _reg(((nh_lk.vlan_op == VLAN_OP_NONE) & ~s2b['has_vlan'])
                           | ((nh_lk.vlan_op == VLAN_OP_SWAP) & s2b['has_vlan']), 's3_vlan_ok')
            nh_out_port = _reg(nh_lk.out_port, 's3_nh_out_port')
            nh_vlan_op = _reg(nh_lk.vlan_op, 's3_nh_vlan_op')
            nh_out_vlan = _reg(nh_lk.out_vlan, 's3_nh_out_vlan')

            # Full parser metadata for the same frame (POLICY_STAGES - 1 cycles old, used at
            # S4) comes from a small block-RAM ring buffer (soc.py pins it to BSRAM) instead of
            # 257-bit register stages. The read is synchronous: the address presented one
            # cycle earlier points at the slot written POLICY_STAGES - 1 cycles before now.
            # The ring is deeper than that age so a slot is never rewritten on its read edge.
            meta_dl_depth = 16
            assert self.POLICY_STAGES - 1 < meta_dl_depth
            meta_dl = Memory(len(parser.meta.raw_bits()), meta_dl_depth, name=f'rtr_p{idx}_meta_dl')
            meta_dl_w = meta_dl.get_port(write_capable=True, clock_domain='eth_xgmac')
            meta_dl_r = meta_dl.get_port(async_read=False, clock_domain='eth_xgmac')
            self.specials += meta_dl, meta_dl_w, meta_dl_r
            meta_dl_ptr = Signal(4, name=f'rtr_p{idx}_meta_dl_ptr')
            self.sync.eth_xgmac += meta_dl_ptr.eq(meta_dl_ptr + 1)
            m = Record(packet_meta_layout())
            self.comb += [
                meta_dl_w.adr.eq(meta_dl_ptr),
                meta_dl_w.dat_w.eq(parser.meta.raw_bits()),
                meta_dl_w.we.eq(1),
                meta_dl_r.adr.eq(meta_dl_ptr - (self.POLICY_STAGES - 2)),
                m.raw_bits().eq(meta_dl_r.dat_r),
            ]

            # ---- S3: decision (all inputs are flops) ----
            policy_meta = Record(packet_meta_layout())
            peer_act = ACT_FWD_PORT1 if idx == 0 else ACT_FWD_PORT0
            is_ip = (l3_type == L3_IPV4) | (l3_type == L3_IPV6)

            act = Signal(3)
            preason = Signal(4)
            rw_op = Signal(3)
            vlan_op = Signal(2)
            out_vlan = Signal(12)
            nh_id = Signal(8)
            out_vif = Signal(8)
            out_vrf = Signal(4)
            self.comb += [
                rw_op.eq(0),
                vlan_op.eq(0),
                out_vlan.eq(0),
                nh_id.eq(0),
                out_vif.eq(Mux(vif_hit, vif_id, 0)),
                out_vrf.eq(Mux(vif_hit, vrf_id, 0)),
                If(s3['in_port'] == PORT_CPU,
                    # CPU Inject: validate out_port in {0, 1}; drop invalid ports (Should-Fix #6)
                    If(cpu_out_port == 0,
                        act.eq(ACT_FWD_PORT0),
                    ).Elif(cpu_out_port == 1,
                        act.eq(ACT_FWD_PORT1),
                    ).Else(
                        act.eq(ACT_DROP),
                    ),
                    preason.eq(PUNT_NONE),
                ).Elif(port_mode_mac[idx] == MODE_L3_ROUTE,
                    # Phase 2 Dual-Stack IPv4/IPv6 Wire-Speed L3 Routing
                    If(is_arp_or_bcast,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_ARP_ND),
                    ).Elif(is_mcast,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_LOCAL_CPU),
                    ).Elif(~is_mymac,
                        # Unicast not addressed to the router: not ours to route or punt
                        act.eq(ACT_DROP),
                        preason.eq(PUNT_NONE),
                    ).Elif(~vif_hit | ~vif_l3 | ~is_ip | s3['short'],
                        # (<= 16 bytes: no LPM slot was claimed, see rt_slot)
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_LOCAL_CPU),
                    ).Elif(~hdr_ok,
                        # Bad IP version / IHL / length / IPv4 header checksum: silently discard
                        # (RFC 1812 5.2.2)
                        act.eq(ACT_DROP),
                        preason.eq(PUNT_NONE),
                    ).Elif(slow_path,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_LOCAL_CPU),
                    ).Elif(~rt_hit,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_L3_MISS),
                    ).Elif(rt_action == ROUTE_LOCAL_CPU,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_LOCAL_CPU),
                    ).Elif(rt_action == ROUTE_DROP,
                        act.eq(ACT_DROP),
                        preason.eq(PUNT_NONE),
                    ).Elif(s3['ttl'] <= 1,
                        # Transit only: local delivery and drop routes are resolved above
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_TTL_EXPIRED),
                    ).Elif(~nh_valid,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_L3_MISS),
                    ).Elif(mtu_exceeded,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_MTU_EXCEEDED),
                    ).Elif(~vlan_ok,
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_LOCAL_CPU),
                    ).Else(
                        act.eq(Mux(nh_out_port == 0, ACT_FWD_PORT0, ACT_FWD_PORT1)),
                        preason.eq(PUNT_NONE),
                        rw_op.eq(0b111),  # L2 MAC rewrite + TTL/HopLimit-1 + VLAN op
                        vlan_op.eq(nh_vlan_op),
                        out_vlan.eq(nh_out_vlan),
                        nh_id.eq(rt_nh),
                    ),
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
                    If(arp_punt_mac & (l3_type == L3_ARP),
                        act.eq(ACT_PUNT_CPU),
                        preason.eq(PUNT_ARP_ND),
                    ).Else(
                        act.eq(peer_act),
                        preason.eq(PUNT_NONE),
                    ),
                ),
            ]
            # ---- S4: registered decision overrides the ring metadata copy -> meta_in ----
            dec = _reg(Cat(out_vif, out_vrf, act, preason, rw_op, vlan_op, out_vlan, nh_id), 's4_dec')
            self.comb += [
                policy_meta.raw_bits().eq(m.raw_bits()),
                Cat(policy_meta.vif, policy_meta.vrf, policy_meta.action, policy_meta.punt_reason,
                    policy_meta.rw_op, policy_meta.vlan_op, policy_meta.out_vlan,
                    policy_meta.nexthop_id).eq(dec),
            ]
            self.sync.eth_xgmac += pktbuf.meta_in.raw_bits().eq(policy_meta.raw_bits())

        # Shared LPM engine: in its slot a pipe presents its S1b request if one is waiting
        # (it missed its slot while in S1a), otherwise its S1a request. The engine answers
        # two cycles later (l3_route.LATENCY == 2: input register, match vectors, select).
        assert l3_route.LATENCY == 2
        rt_lk = l3_route.lookups[0]
        rt_sel = Signal(len(rt_req[0][1]))
        rt_res = Signal(9)
        self.comb += [
            rt_sel.eq(Mux(rt_slot,
                          Mux(rt_req[1][2], rt_req[1][3], rt_req[1][1]),
                          Mux(rt_req[0][2], rt_req[0][3], rt_req[0][1]))),
            Cat(rt_lk.l3_type, rt_lk.vrf_id, rt_lk.dst_ip_v4, rt_lk.dst_ip_v6_hi64).eq(rt_sel),
            rt_res.eq(Cat(rt_lk.hit, rt_lk.action, rt_lk.nexthop_id)),
        ]
        for p in range(2):
            s1a_v, _, s1b_v, _ = rt_req[p]
            mine = rt_slot if p else ~rt_slot
            # Which request the engine took for this pipe two cycles ago: one now in S1d
            # (served from S1b) or one now in S1c (served from S1a)
            got_b = Signal(name=f'rtr_p{p}_rt_got_b')
            got_a = Signal(name=f'rtr_p{p}_rt_got_a')
            got_b2 = Signal(name=f'rtr_p{p}_rt_got_b2')
            got_a2 = Signal(name=f'rtr_p{p}_rt_got_a2')
            held = Signal(9, name=f'rtr_p{p}_rt_held')
            self.sync.eth_xgmac += [
                got_b.eq(mine & s1b_v),
                got_a.eq(mine & s1a_v & ~s1b_v),
                got_b2.eq(got_b),
                got_a2.eq(got_a),
                # A result for a request now in S1c waits one cycle in `held`
                If(got_a2, held.eq(rt_res)),
                # S2 is loaded at the end of the request's S1d cycle: straight from the
                # engine if it was served from S1b, else from `held`
                rt_s2[p].raw_bits().eq(Mux(got_b2, rt_res, held)),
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

        # Egress Rewriters -> SFP0 TX / SFP1 TX (fed by NexthopTable egress MACs)
        self.rewriters = []
        for idx, arb in ((0, arb_sfp0), (1, arb_sfp1)):
            rw = ClockDomainsRenamer('eth_xgmac')(PacketRewriter())
            setattr(self.submodules, f'rewriter{idx}', rw)
            self.rewriters.append(rw)
            nh_eg = nexthop.egress[idx]
            self.comb += [
                nh_eg.idx0.eq(arb.metas[0].nexthop_id[:6]),
                nh_eg.idx1.eq(arb.metas[1].nexthop_id[:6]),
                nh_eg.sel.eq(arb.nh_sel),
                arb.source.connect(rw.sink),
                rw.meta.raw_bits().eq(arb.source_meta.raw_bits()),
                rw.new_dmac.eq(nh_eg.dmac),
                rw.new_smac.eq(nh_eg.smac),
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
        # One shared snapshot instead of a 2-stage MultiReg per counter; each value
        # read is a value the counter really held.
        mirrored = [pair for i, b in enumerate(self.pkt_bufs)
                    for pair in ((b.used_beats, buf_used_sys[i]), (b.rx_ok_frames, rx_ok_sys[i]),
                                 (b.rx_buf_drops, rx_buf_drops_sys[i]),
                                 (b.rx_err_drops, rx_err_drops_sys[i]),
                                 (b.policy_drops, pol_drops_sys[i]))]
        self.submodules.stat_mirror = stat_mirror = CounterMirror([v for v, _ in mirrored], 'eth_xgmac')
        self.comb += [dst.eq(o) for (_, dst), o in zip(mirrored, stat_mirror.o)]

        # Drain fence counters (FENCE0 0x30 / FENCE1 0x34: [15:0] enqueued, [31:16] retired).
        # Each crosses as a Gray code that steps by at most one per eth_xgmac cycle, so a
        # sys sample is always a value the counter really held. Software repoints routes,
        # waits for the table command DONE, samples `enqueued`, then waits until
        # (retired - enqueued) mod 2^16 < 2^15 on both pipes: every frame classified with
        # the old route has then left the buffer and read its egress MACs.
        def _gray_cross(binary, name):
            mirror = Signal(16, name=f'{name}_mirror')
            gray = Signal(16, name=f'{name}_gray')
            gray_sys = Signal(16, name=f'{name}_gray_sys')
            out = Signal(16, name=f'{name}_sys')
            self.sync.eth_xgmac += [
                If(mirror != binary[:16], mirror.eq(mirror + 1)),
                gray.eq(mirror ^ mirror[1:]),
            ]
            self.specials += MultiReg(gray, gray_sys, 'sys')
            bits = [gray_sys[15]]
            for b in reversed(range(15)):
                bits.insert(0, bits[0] ^ gray_sys[b])
            self.comb += out.eq(Cat(*bits))
            return out

        fence_sys = []
        for idx in range(2):
            fence_sys.append(Cat(
                _gray_cross(self.pkt_bufs[idx].rx_ok_frames, f'rtr_fence_enq{idx}'),
                _gray_cross(self.pkt_bufs[idx].frames_done, f'rtr_fence_done{idx}'),
            ))

        # ------------------------------------------------------------------
        # APB Register File (0xF80D0000)
        #   0x00..0x58: Router core CSRs & Table CDC command interface
        #   0x80..0xBC: RouterDMA CSRs (delegated)
        # ------------------------------------------------------------------
        cmd_addr = Signal(32)
        cmd_data0 = Signal(32)
        cmd_data1 = Signal(32)
        cmd_data2 = Signal(32)
        cmd_data3 = Signal(32)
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
            tbl_req_cdc.sink.data2.eq(cmd_data2),
            tbl_req_cdc.sink.data3.eq(cmd_data3),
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
            0x08: Cat(port_mode_sys[0], Constant(0, 1), port_mode_sys[1], Constant(0, 1), arp_punt_sys),
            0x0C: Cat(buf_used_sys[0], Constant(0, 5), buf_used_sys[1], Constant(0, 5)),
            0x10: rx_ok_sys[0],
            0x14: rx_buf_drops_sys[0],
            0x18: rx_err_drops_sys[0],
            0x1C: pol_drops_sys[0],
            0x20: rx_ok_sys[1],
            0x24: rx_buf_drops_sys[1],
            0x28: rx_err_drops_sys[1],
            0x2C: pol_drops_sys[1],
            0x30: fence_sys[0],
            0x34: fence_sys[1],
            0x40: cmd_op,
            0x44: cmd_addr,
            0x48: cmd_data0,
            0x4C: cmd_data1,
            0x50: Cat(cmd_busy, cmd_done, Constant(0, 6), cmd_status),
            0x54: cmd_rdata0,
            0x58: cmd_data2,
            0x5C: cmd_data3,
        }
        writable_offs = (0x08, 0x40, 0x44, 0x48, 0x4C, 0x58, 0x5C)
        core_read_hit = Signal()
        core_write_hit = Signal()
        core_ok = Signal()
        core_rdata = Signal(32)
        self.comb += [
            core_read_hit.eq(Cat(*[self.off == o for o in read_map]) != 0),
            core_write_hit.eq(Cat(*[self.off == o for o in writable_offs]) != 0),
            core_ok.eq(self.selected & (self.off < 0x80) & Mux(self.write, core_write_hit, core_read_hit)),
            self.ok.eq(Mux(self.off >= 0x80, self.dma.ok, core_ok)),
        ]
        # Read data is a two-level registered mux: the counters and command registers
        # it gathers are spread over the whole router, too far apart for one cycle.
        # Level 1 picks a word inside each 16-byte group (registered, one flop group
        # per source cluster); level 2 picks the group with the registered offset.
        # The fabric holds far reads for READ_LATENCY cycles after the offset settles.
        self.READ_LATENCY = 1
        groups = {}
        for o, v in read_map.items():
            groups.setdefault(o >> 4, {})[(o >> 2) & 3] = v
        grp_q = {}
        for g, words in groups.items():
            q = Signal(32, reset_less=True, name=f'rtr_csr_rd_g{g}')
            self.sync += Case(self.off[2:4], {**{w: q.eq(v) for w, v in words.items()}, 'default': q.eq(0)})
            grp_q[g] = q
        dma_q = Signal(32, reset_less=True, name='rtr_csr_rd_dma')
        off_q = Signal(12, reset_less=True, name='rtr_csr_rd_off')
        self.sync += [dma_q.eq(self.dma.rdata), off_q.eq(self.off)]
        self.comb += [
            Case(off_q[4:12], {**{g: core_rdata.eq(q) for g, q in grp_q.items()}, 'default': core_rdata.eq(0)}),
            self.rdata.eq(Mux(off_q >= 0x80, dma_q, core_rdata)),
        ]

        admit = Signal()
        self.sync += admit.eq(core_ok & self.write)
        go = self.commit & admit
        self.sync += [
            If(go,
                Case(self.off, {
                    0x08: [
                        port_mode_sys[0].eq(self.wdata[0:3]),
                        port_mode_sys[1].eq(self.wdata[4:7]),
                        arp_punt_sys.eq(self.wdata[8]),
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
                    0x58: cmd_data2.eq(self.wdata),
                    0x5C: cmd_data3.eq(self.wdata),
                }),
            ),
        ]
