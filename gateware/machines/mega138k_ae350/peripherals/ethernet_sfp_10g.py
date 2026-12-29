"""Dual 10GBASE-R SFP+ Subsystem for Tang Mega 138K Pro.

Both SFP0 (Quad 1 Lane 0) and SFP1 (Quad 1 Lane 1) run 10GBASE-R (10.3125 Gbps)
through the Gowin GTR12 SerDes and 64b/66b PCS, then immediately widen through
a thin synchronous 2:1 gearbox (156.25 MHz -> 78.125 MHz) into two symmetric
128-bit XGMAC128 cores.

Exposes:
- Independent 128-bit AXI-Stream RX/TX interfaces for SFP0 and SFP1 in the
  78.125 MHz ``eth_xgmac`` domain (ready for the hardware forwarding pipeline).
- Built-in per-port loopback and port0<->port1 L2 wire-speed cross-forward mode
  selectable via APB CSRs at 0xF80B0000.
- Full PCS status (block_lock, pcs_status, hi_ber, LOS, BER counters) and
  per-port MAC counters (RX/TX frames, bytes, CRC errors).
"""
from pathlib import Path

from migen import *
from migen.genlib.cdc import MultiReg
from gateware.machines.mega138k_ae350.cdc_lean import CounterMirror
from migen.genlib.resetsync import AsyncResetSynchronizer
from litex.gen import LiteXModule
from litex.soc.interconnect import stream

from gateware.machines.mega138k_ae350.peripherals.xgmac128 import (
    XGMAC128,
    XGMAC128RxFrameFIFO, XGMAC128TxFrameFIFO,
    XGMAC128RxFrameFIFOAsync, XGMAC128TxFrameFIFOAsync,
    XGMIIGearbox64to128, XGMIIRxMonitor,
    mac128_layout,
)
from gateware.machines.mega138k_ae350.peripherals.router.layout import MAX_FRAME_BEATS

# RX/TX frame FIFO depth: room for a maximum frame plus a backlog of smaller ones
FRAME_FIFO_BEATS = 1024
assert MAX_FRAME_BEATS < FRAME_FIFO_BEATS - 8
# RX admission reserve: a frame starts only with this many beats free, so frames up to it
# are never truncated. It is below FRAME_FIFO_BEATS - MAX_FRAME_BEATS so the next frame
# is admitted while a whole maximum frame waits to be handed over (store-and-forward); a
# longer frame can then be truncated, and so dropped, only while the engine is stalled.
RX_RESERVE_BEATS = 256
assert RX_RESERVE_BEATS <= FRAME_FIFO_BEATS - 2 - MAX_FRAME_BEATS - 64


def add_sfp_sources(platform):
    """Add Gowin SerDes, dual-10GBASE-R PCS, and 156.25/78.125 MHz PLL sources."""
    root = Path(__file__).resolve().parents[4]
    vendor_dir = root / 'gateware/vendor/gowin_gw5ast'
    sources = [
        vendor_dir / 'sfp_pll_156m/gowin_pll.v',
        vendor_dir / 'sfp_serdes/serdes.v',
        vendor_dir / 'sfp_serdes/ten_giga_serial_ethernet/ten_giga_serial_ethernet.v',
    ]
    for src in sources:
        platform.add_source(str(src))
    platform.add_verilog_include_path(str(vendor_dir / 'sfp_serdes'))
    platform.add_verilog_include_path(str(vendor_dir / 'sfp_serdes/ten_giga_serial_ethernet'))
    platform.add_verilog_include_path(str(vendor_dir / 'sfp_pll_156m'))

    csr_file = vendor_dir / 'sfp_serdes/serdes.csr'
    if hasattr(platform, 'toolchain'):
        if hasattr(platform.toolchain, 'additional_tcl_commands'):
            platform.toolchain.additional_tcl_commands.extend([
                f'add_file "{csr_file}"',
                f'set_csr "{csr_file}"',
                'set_option -serdesRetiming 1',
            ])
        if hasattr(platform.toolchain, 'additional_cst_commands'):
            platform.toolchain.additional_cst_commands.extend([
                'INS_LOC "Xge_pll/PLL_inst" PLL_L[1];',
            ])


class EthernetSFP10G(LiteXModule):
    """Dual 10GBASE-R SFP+ controller using 128-bit XGMAC128 at 78.125 MHz."""

    ID_VALUE = 0xAE350F02  # v2: Dual 10GBASE-R + 128-bit XGMAC128

    def __init__(self, platform, sfp0_pads, sfp1_pads, client_domain='eth_xgmac', client_locked=None,
                 rx_monitor=True):
        """``client_domain``: clock domain of ``ext_rx`` / ``ext_tx``. When it is not
        ``eth_xgmac``, the RX/TX frame FIFOs become dual-clock frame stores and the
        loopback / cross-forward muxes run in the client domain; ``client_locked`` is
        the client clock's PLL lock and holds both domains in reset with the MAC PLL.
        ``rx_monitor`` builds the XGMII character counters (+0x40/+0x80); without
        them those words read as zero and global status bit 8 is clear."""
        # APB CSR interface (50 MHz sys domain)
        self.off = Signal(12)
        self.wdata = Signal(32)
        self.rdata = Signal(32)
        self.selected = Signal()
        self.write = Signal()
        self.commit = Signal()
        self.ok = Signal()
        self.irq = Signal()

        add_sfp_sources(platform)

        # Timing constraints:
        # - xgmii_clk (156.25 MHz) and xgmac_clk (78.125 MHz) are phase-aligned
        #   outputs of Xge_pll (same asynchronous clock group in soc.py).
        # - serdes0/1 tx/rx clocks are 161.13 MHz PCS fabric clocks (6.173 ns).
        self.constraints = [
            'create_clock -name xgmii_clk -period 6.400 -waveform {0 3.200} [get_pins {Xge_pll/PLL_inst/CLKOUT0}]',
            'create_clock -name xgmac_clk -period 12.800 -waveform {0 6.400} [get_pins {Xge_pll/PLL_inst/CLKOUT1}]',
            'create_clock -name serdes0_tx_clk -period 6.173 -waveform {0 3.087} [get_nets {u_sfp_serdes/q1_lane0_fabric_tx_clk}]',
            'create_clock -name serdes0_rx_clk -period 6.173 -waveform {0 3.087} [get_nets {u_sfp_serdes/q1_lane0_fabric_rx_clk}]',
            'create_clock -name serdes1_tx_clk -period 6.173 -waveform {0 3.087} [get_nets {u_sfp_serdes/q1_lane1_fabric_tx_clk}]',
            'create_clock -name serdes1_rx_clk -period 6.173 -waveform {0 3.087} [get_nets {u_sfp_serdes/q1_lane1_fabric_rx_clk}]',
            # XGMIIGearbox64to128 loads rx_pair_lo/hi only on the xgmii edges that
            # coincide with an xgmac edge, so rx128 samples them a full xgmac period
            # (2 xgmii periods) later. STA ignores the load enable and checks the
            # in-between xgmii edge (6.4 ns); move the launch back one xgmii period.
            'set_multicycle_path -from [get_regs {sfp_gb*_rx_pair_*}] -to [get_regs {sfp_gb*_rx128_*}] -setup -start 2',
            'set_multicycle_path -from [get_regs {sfp_gb*_rx_pair_*}] -to [get_regs {sfp_gb*_rx128_*}] -hold -start 1',
        ]

        # ---------------------------------------------------------------------
        # Clocks & Resets
        # ---------------------------------------------------------------------
        serdes_refclk = Signal()
        xge_clk = Signal()
        xgmac_clk = Signal()
        self.pll_lock = xge_clk_lock = Signal()

        self.specials += Instance('Xge_pll',
            i_clkin=serdes_refclk,
            o_clkout0=xge_clk,
            o_clkout1=xgmac_clk,
            o_lock=xge_clk_lock,
        )
        # Global clock buffers; the net names resolve at Verilog emission.
        for clock in (xge_clk, xgmac_clk):
            platform.add_platform_command('CLOCK_LOC "{clock}" BUFG = CLK;', clock=clock)

        self.clock_domains.cd_eth_xgmii = ClockDomain('eth_xgmii')
        self.clock_domains.cd_eth_xgmac = ClockDomain('eth_xgmac')
        xge_reset_async = Signal(name='xge_reset_async')
        xge_reset_async.attr.add(('syn_keep', 1))
        self.comb += [
            xge_reset_async.eq(~xge_clk_lock | (~client_locked if client_locked is not None else 0)),
            self.cd_eth_xgmii.clk.eq(xge_clk),
            self.cd_eth_xgmac.clk.eq(xgmac_clk),
        ]
        self.specials += [
            AsyncResetSynchronizer(self.cd_eth_xgmii, xge_reset_async),
            AsyncResetSynchronizer(self.cd_eth_xgmac, xge_reset_async),
        ]
        self.async_reset_nets = [xge_reset_async]
        # Shared with the client domain's reset synchronizer (owned by the SoC).
        self.reset_async = xge_reset_async

        # ---------------------------------------------------------------------
        # Per-Port Control Registers (sys domain)
        # ---------------------------------------------------------------------
        # Control bits:
        #   bit 0: tx_disable
        #   bit 1: signal_detect override
        #   bit 2: local MAC loopback (RX -> TX on same port)
        #   bit 3: clear BER / errored block stats (self-clearing pulse)
        # Global control (0x08):
        #   bit 0: cross_forward (SFP0 RX <-> SFP1 TX wire-speed L2 bridge)
        #   bit 1: pcs_rst (active-high software reset for both 10G PCS/MACs after MS5351 init)
        ctrl = [Signal(4, reset=0) for _ in range(2)]
        # Default cross_forward=0 so traffic enters the RouterTop pipeline
        # (which itself defaults to wire-speed SFP0 <-> SFP1 forwarding).
        # Setting 0xF80B0008 bit 0 enables direct MAC-to-MAC bypass for A/B debug.
        cross_forward = Signal(reset=0)
        pcs_rst = Signal(reset=0)
        pcs_rstn = Signal()
        self.comb += pcs_rstn.eq(xge_clk_lock & ~pcs_rst)

        los_sync = [Signal() for _ in range(2)]
        sig_det = [Signal() for _ in range(2)]
        for idx, pads in enumerate((sfp0_pads, sfp1_pads)):
            self.specials += MultiReg(pads.los, los_sync[idx], 'sys')
            self.comb += [
                sig_det[idx].eq(Mux(ctrl[idx][1], 1, ~los_sync[idx])),
                pads.tx_disable.eq(ctrl[idx][0]),
            ]

        # ---------------------------------------------------------------------
        # Dual 10GBASE-R SerDes + PCS (Quad 1 Lane 0 & Lane 1)
        # ---------------------------------------------------------------------
        xgmii_txd = [Signal(64) for _ in range(2)]
        xgmii_txc = [Signal(8) for _ in range(2)]
        xgmii_rxd = [Signal(64) for _ in range(2)]
        xgmii_rxc = [Signal(8) for _ in range(2)]

        block_lock = [Signal() for _ in range(2)]
        hi_ber = [Signal() for _ in range(2)]
        pcs_status = [Signal() for _ in range(2)]
        ber_count = [Signal(6) for _ in range(2)]
        errored_block_count = [Signal(7) for _ in range(2)]
        debug_vector = [Signal(16) for _ in range(2)]

        self.specials += Instance('SerDes_Top',
            name='u_sfp_serdes',
            # Channel 0 (Lane 0 / SFP0 10GBASE-R)
            o_Ten_Giga_Serial_Ethernet_Top_ref_clk_o=serdes_refclk,
            o_Ten_Giga_Serial_Ethernet_Top_clk_out0_o=Signal(),
            o_Ten_Giga_Serial_Ethernet_Top_clk_out1_o=Signal(),
            i_Ten_Giga_Serial_Ethernet_Top_rx_rstn_i=pcs_rstn,
            i_Ten_Giga_Serial_Ethernet_Top_tx_rstn_i=pcs_rstn,
            i_Ten_Giga_Serial_Ethernet_Top_signal_detect_i=sig_det[0],
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_rx_clk_i=xge_clk,
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_tx_clk_i=xge_clk,
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_rx_clk_ready_i=xge_clk_lock,
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_tx_clk_ready_i=xge_clk_lock,
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_txc_i=xgmii_txc[0],
            i_Ten_Giga_Serial_Ethernet_Top_xgmii_txd_i=xgmii_txd[0],
            o_Ten_Giga_Serial_Ethernet_Top_xgmii_rxc_o=xgmii_rxc[0],
            o_Ten_Giga_Serial_Ethernet_Top_xgmii_rxd_o=xgmii_rxd[0],
            o_Ten_Giga_Serial_Ethernet_Top_block_lock_o=block_lock[0],
            o_Ten_Giga_Serial_Ethernet_Top_hi_ber_o=hi_ber[0],
            o_Ten_Giga_Serial_Ethernet_Top_pcs_status_o=pcs_status[0],
            o_Ten_Giga_Serial_Ethernet_Top_ber_count_o=ber_count[0],
            o_Ten_Giga_Serial_Ethernet_Top_errored_block_count_o=errored_block_count[0],
            o_Ten_Giga_Serial_Ethernet_Top_debug_vector_o=debug_vector[0],
            i_Ten_Giga_Serial_Ethernet_Top_clear_ber_count_i=ctrl[0][3],
            i_Ten_Giga_Serial_Ethernet_Top_clear_errored_block_count_i=ctrl[0][3],
            # Channel 1 (Lane 1 / SFP1 10GBASE-R)
            i_sfp1_rx_rstn_i=pcs_rstn,
            i_sfp1_tx_rstn_i=pcs_rstn,
            i_sfp1_signal_detect_i=sig_det[1],
            i_sfp1_xgmii_rx_clk_i=xge_clk,
            i_sfp1_xgmii_tx_clk_i=xge_clk,
            i_sfp1_xgmii_rx_clk_ready_i=xge_clk_lock,
            i_sfp1_xgmii_tx_clk_ready_i=xge_clk_lock,
            i_sfp1_xgmii_txc_i=xgmii_txc[1],
            i_sfp1_xgmii_txd_i=xgmii_txd[1],
            o_sfp1_xgmii_rxc_o=xgmii_rxc[1],
            o_sfp1_xgmii_rxd_o=xgmii_rxd[1],
            o_sfp1_block_lock_o=block_lock[1],
            o_sfp1_hi_ber_o=hi_ber[1],
            o_sfp1_pcs_status_o=pcs_status[1],
            o_sfp1_ber_count_o=ber_count[1],
            o_sfp1_errored_block_count_o=errored_block_count[1],
            o_sfp1_debug_vector_o=debug_vector[1],
            i_sfp1_clear_ber_count_i=ctrl[1][3],
            i_sfp1_clear_errored_block_count_i=ctrl[1][3],
        )

        # ---------------------------------------------------------------------
        # Dual 64<->128 Gearboxes + Dual 128-bit XGMAC128 (78.125 MHz)
        # ---------------------------------------------------------------------
        self.gearboxes = []
        self.macs = []
        self.tx_fifos = []
        self.rx_fifos = []
        self.rx_monitors = []
        loopback_mac = [Signal() for _ in range(2)]
        # The synchronized mode bits select the 128-bit RX/TX muxes (fanout ~300).
        # They are quasi-static, so one more register with a fanout cap lets
        # synthesis replicate them next to the muxes.
        cross_fwd_sync = Signal()
        cd_client = client_domain
        is_async = cd_client != 'eth_xgmac'
        self.specials += MultiReg(cross_forward, cross_fwd_sync, cd_client)
        cross_fwd_mac = Signal()
        cross_fwd_mac.attr.add(('syn_maxfan', 16))
        getattr(self.sync, cd_client).__iadd__(cross_fwd_mac.eq(cross_fwd_sync))

        # External 128-bit AXI-Stream hooks for future router pipeline
        self.ext_tx = [stream.Endpoint(mac128_layout()) for _ in range(2)]
        self.ext_rx = [stream.Endpoint(mac128_layout()) for _ in range(2)]

        for idx in range(2):
            gb = XGMIIGearbox64to128(xgmii_domain='eth_xgmii', mac_domain='eth_xgmac')
            mac = ClockDomainsRenamer('eth_xgmac')(XGMAC128())
            # The MAC RX cannot be stalled, but its consumers can (the router's
            # frame-locked ingress arbiter, CPU inject, a full peer TX FIFO).
            # 1024-beat x 128-bit = 16 KiB per-port elastic buffer with per-frame
            # admission, then a strictly registered PipeValid stage (no
            # combinational bypass) to cut the BSRAM DO path cleanly (admission:
            # RX_RESERVE_BEATS). 1024 beats at this width take the same BSRAM as
            # 512 (1024 x 18 columns instead of 512 x 36).
            if is_async:
                rx_fifo = XGMAC128RxFrameFIFOAsync(depth=FRAME_FIFO_BEATS, reserve=RX_RESERVE_BEATS,
                                                   wdomain='eth_xgmac', rdomain=cd_client)
            else:
                rx_fifo = ClockDomainsRenamer('eth_xgmac')(
                    XGMAC128RxFrameFIFO(depth=FRAME_FIFO_BEATS, reserve=RX_RESERVE_BEATS))
            # PipeValid + PipeReady: the consumer's ready (the router's ingress arbiter
            # lock) ends at a flop instead of running into the FIFO's read enable
            rx_buf = ClockDomainsRenamer(cd_client)(
                stream.Buffer(mac128_layout(), pipe_valid=True, pipe_ready=True)
            )
            # XGMII cannot pause inside a frame: every TX source (router, loopback,
            # cut-through cross_forward) goes through a frame store-and-forward FIFO
            # that holds a whole maximum frame
            if is_async:
                tx_fifo = XGMAC128TxFrameFIFOAsync(depth=FRAME_FIFO_BEATS, wdomain=cd_client, rdomain='eth_xgmac')
            else:
                tx_fifo = ClockDomainsRenamer('eth_xgmac')(XGMAC128TxFrameFIFO(depth=FRAME_FIFO_BEATS))
            # Registered stage so the FIFO's BSRAM output does not feed the MAC TX
            # keep popcount / padding decode directly
            tx_buf = ClockDomainsRenamer('eth_xgmac')(stream.PipeValid(mac128_layout()))
            setattr(self.submodules, f'tx_buf{idx}', tx_buf)
            setattr(self.submodules, f'gb{idx}', gb)
            setattr(self.submodules, f'mac{idx}', mac)
            setattr(self.submodules, f'tx_fifo{idx}', tx_fifo)
            self.tx_fifos.append(tx_fifo)
            setattr(self.submodules, f'rx_fifo{idx}', rx_fifo)
            setattr(self.submodules, f'rx_buf{idx}', rx_buf)
            self.gearboxes.append(gb)
            self.macs.append(mac)
            self.rx_fifos.append(rx_buf)
            # Character-level counters between the gearbox and the MAC: a frame whose
            # /S/ is lost never reaches the MAC's own counters. Debug only.
            if rx_monitor:
                mon = ClockDomainsRenamer('eth_xgmac')(XGMIIRxMonitor())
                setattr(self.submodules, f'rx_mon{idx}', mon)
                self.rx_monitors.append(mon)
                self.comb += [mon.rxd.eq(gb.rx128_d), mon.rxc.eq(gb.rx128_c),
                              mon.drop.eq(rx_fifo.dropped | rx_fifo.truncated)]

            loopback_sync = Signal()
            self.specials += MultiReg(ctrl[idx][2], loopback_sync, cd_client)
            loopback_mac[idx].attr.add(('syn_maxfan', 16))
            getattr(self.sync, cd_client).__iadd__(loopback_mac[idx].eq(loopback_sync))

            self.comb += [
                gb.rx64_d.eq(xgmii_rxd[idx]),
                gb.rx64_c.eq(xgmii_rxc[idx]),
                xgmii_txd[idx].eq(gb.tx64_d),
                xgmii_txc[idx].eq(gb.tx64_c),
                mac.xgmii_rxd.eq(gb.rx128_d),
                mac.xgmii_rxc.eq(gb.rx128_c),
                gb.tx128_d.eq(mac.xgmii_txd),
                gb.tx128_c.eq(mac.xgmii_txc),
                mac.source.connect(rx_fifo.sink),
                rx_fifo.source.connect(rx_buf.sink),
                tx_fifo.source.connect(tx_buf.sink),
                tx_buf.source.connect(mac.sink),
            ]

        # Wire-speed TX mux per port:
        #   - local loopback -> own rx_fifo
        #   - cross_forward  -> peer rx_fifo (SFP0 <-> SFP1 L2 bridge)
        #   - default        -> external router pipeline hook (ext_tx / ext_rx)
        for idx in range(2):
            peer = 1 - idx
            own_src = self.rx_fifos[idx].source
            peer_src = self.rx_fifos[peer].source
            tx_sink = self.tx_fifos[idx].sink
            ext_in = self.ext_tx[idx]
            ext_out = self.ext_rx[idx]

            # Expose buffered RX stream externally when not consumed by loopback/cross_fwd
            self.comb += [
                ext_out.valid.eq(own_src.valid & ~loopback_mac[idx] & ~cross_fwd_mac),
                ext_out.data.eq(own_src.data),
                ext_out.keep.eq(own_src.keep),
                ext_out.last.eq(own_src.last),
                ext_out.error.eq(own_src.error),
                own_src.ready.eq(
                    Mux(loopback_mac[idx], self.tx_fifos[idx].sink.ready,
                        Mux(cross_fwd_mac, self.tx_fifos[peer].sink.ready,
                            ext_out.ready))
                ),
            ]

            self.comb += [
                If(loopback_mac[idx],
                    tx_sink.valid.eq(own_src.valid),
                    tx_sink.data.eq(own_src.data),
                    tx_sink.keep.eq(own_src.keep),
                    tx_sink.last.eq(own_src.last),
                    tx_sink.error.eq(own_src.error),
                    ext_in.ready.eq(0),
                ).Elif(cross_fwd_mac,
                    tx_sink.valid.eq(peer_src.valid),
                    tx_sink.data.eq(peer_src.data),
                    tx_sink.keep.eq(peer_src.keep),
                    tx_sink.last.eq(peer_src.last),
                    tx_sink.error.eq(peer_src.error),
                    ext_in.ready.eq(0),
                ).Else(
                    tx_sink.valid.eq(ext_in.valid),
                    tx_sink.data.eq(ext_in.data),
                    tx_sink.keep.eq(ext_in.keep),
                    tx_sink.last.eq(ext_in.last),
                    tx_sink.error.eq(ext_in.error),
                    ext_in.ready.eq(tx_sink.ready),
                )
            ]

        # ---------------------------------------------------------------------
        # Status Synchronization to 50 MHz sys domain
        # ---------------------------------------------------------------------
        pll_lock_sys = Signal()
        self.specials += MultiReg(xge_clk_lock, pll_lock_sys, 'sys')

        pcs_stat_sys = [Signal(3) for _ in range(2)]
        rx_frames_sys = [Signal(32) for _ in range(2)]
        rx_bytes_sys = [Signal(32) for _ in range(2)]
        rx_crc_err_sys = [Signal(32) for _ in range(2)]
        tx_frames_sys = [Signal(32) for _ in range(2)]
        tx_bytes_sys = [Signal(32) for _ in range(2)]
        ber_sys = [Signal(6) for _ in range(2)]
        err_blk_sys = [Signal(7) for _ in range(2)]
        dbg_sys = [Signal(16) for _ in range(2)]

        for idx in range(2):
            self.specials += [
                MultiReg(Cat(block_lock[idx], pcs_status[idx], hi_ber[idx]), pcs_stat_sys[idx], 'sys'),
                MultiReg(ber_count[idx], ber_sys[idx], 'sys'),
                MultiReg(errored_block_count[idx], err_blk_sys[idx], 'sys'),
                MultiReg(debug_vector[idx], dbg_sys[idx], 'sys'),
            ]

        # MAC statistics: one shared snapshot instead of a 2-stage MultiReg per
        # counter; each value read is a value the counter really held.
        # Without the RX monitors their words read as constant zero (no mirror slots).
        mon_sys = [[Signal(32) for _ in range(2)] for _ in range(5)]
        stat_sys = [rx_frames_sys, rx_bytes_sys, rx_crc_err_sys, tx_frames_sys, tx_bytes_sys]
        stat_src = [[m.rx.rx_frames, m.rx.rx_bytes, m.rx.rx_crc_errors, m.tx.tx_frames, m.tx.tx_bytes]
                    for m in self.macs]
        if rx_monitor:
            stat_sys += mon_sys
            for src, mon in zip(stat_src, self.rx_monitors):
                src += [mon.starts, mon.terms, mon.err_beats, mon.seq_beats, mon.fifo_drops]
        n_stat = len(stat_sys)
        self.submodules.stat_mirror = stat_mirror = CounterMirror(
            [stat_src[idx][k] for idx in range(2) for k in range(n_stat)], 'eth_xgmac')
        for idx in range(2):
            for k in range(n_stat):
                self.comb += stat_sys[k][idx].eq(stat_mirror.o[idx * n_stat + k])

        # ---------------------------------------------------------------------
        # APB Register Map (0xF80B0000)
        #   0x00: ID (0xAE350F02)
        #   0x04: Global status [0]=pll_lock, [8]=RX character counters built
        #   0x08: Global control [0]=cross_forward
        #   Port 0 base = 0x20, Port 1 base = 0x60:
        #     +0x00: port_ctrl [0]=tx_disable, [1]=sig_det_ovr, [2]=loopback, [3]=clear_ber
        #     +0x04: port_status [0]=block_lock, [1]=pcs_status, [2]=hi_ber, [3]=los
        #     +0x08: ber_count[5:0] | (errored_block_count[6:0] << 8) | (debug_vector[15:0] << 16)
        #     +0x0C: rx_frames
        #     +0x10: rx_bytes
        #     +0x14: rx_crc_errors
        #     +0x18: tx_frames
        #     +0x1C: tx_bytes
        #   RX character counters (XGMIIRxMonitor, only with rx_monitor; zero
        #   otherwise), port 0 at 0x40, port 1 at 0x80:
        #     +0x00: /S/ starts   +0x04: /T/ terms   +0x08: beats with /E/
        #     +0x0C: beats with a sequence ordered set (link fault)
        #     +0x10: frames dropped or truncated by the RX frame FIFO
        # ---------------------------------------------------------------------
        read_map = {
            0x00: Constant(self.ID_VALUE, 32),
            0x04: Cat(pll_lock_sys, Constant(0, 7), Constant(int(rx_monitor), 1)),
            0x08: Cat(cross_forward, pcs_rst),
        }
        for idx, base in ((0, 0x20), (1, 0x60)):
            read_map[base + 0x00] = ctrl[idx]
            read_map[base + 0x04] = Cat(pcs_stat_sys[idx], los_sync[idx])
            read_map[base + 0x08] = Cat(ber_sys[idx], Constant(0, 2), err_blk_sys[idx], Constant(0, 1), dbg_sys[idx])
            read_map[base + 0x0C] = rx_frames_sys[idx]
            read_map[base + 0x10] = rx_bytes_sys[idx]
            read_map[base + 0x14] = rx_crc_err_sys[idx]
            read_map[base + 0x18] = tx_frames_sys[idx]
            read_map[base + 0x1C] = tx_bytes_sys[idx]
        for idx, base in ((0, 0x40), (1, 0x80)):
            for k in range(5):
                read_map[base + 4 * k] = mon_sys[k][idx] if rx_monitor else Constant(0, 32)

        writable_offs = (0x08, 0x20, 0x60)
        read_hit = Signal()
        write_hit = Signal()
        self.comb += [
            read_hit.eq(Cat(*[self.off == o for o in read_map]) != 0),
            write_hit.eq(Cat(*[self.off == o for o in writable_offs]) != 0),
            self.ok.eq((~self.write & read_hit) | (self.write & write_hit)),
        ]
        # Registered two-level read mux (as in RouterTop): the status words sit beside
        # two MAC/PCS lanes, too far from the far-APB relay for one cycle. Level 1 picks
        # a word inside each 32-byte group (registered, one flop group per lane cluster);
        # level 2 picks the group with the registered offset. The fabric's FAR_WAIT
        # already allows one cycle after the offset settles (READ_LATENCY).
        self.READ_LATENCY = 1
        groups = {}
        for o, v in read_map.items():
            groups.setdefault(o >> 5, {})[(o >> 2) & 7] = v
        grp_q = {}
        for g, words in groups.items():
            q = Signal(32, reset_less=True, name=f'sfp_csr_rd_g{g}')
            self.sync += Case(self.off[2:5], {**{w: q.eq(v) for w, v in words.items()}, 'default': q.eq(0)})
            grp_q[g] = q
        off_q = Signal(12, reset_less=True, name='sfp_csr_rd_off')
        self.sync += off_q.eq(self.off)
        self.comb += Case(off_q[5:12], {**{g: self.rdata.eq(q) for g, q in grp_q.items()},
                                        'default': self.rdata.eq(0)})

        admit = Signal()
        self.sync += admit.eq(self.selected & self.ok & self.write)
        go = self.commit & admit
        self.sync += [
            # Self-clearing BER clear pulse
            ctrl[0][3].eq(0),
            ctrl[1][3].eq(0),
            If(go,
                Case(self.off, {
                    0x08: [
                        cross_forward.eq(self.wdata[0]),
                        pcs_rst.eq(self.wdata[1]),
                    ],
                    0x20: ctrl[0].eq(self.wdata[:4]),
                    0x60: ctrl[1].eq(self.wdata[:4]),
                }),
            ),
        ]
