"""AE350 DDR system with the Gowin DDR3 hard memory interface.

Topology
--------
* SDK configuration Flash XIP, hard ILM/DLM and zero-based DDR; no work SRAM.
* Independent 64-bit data AHB runs on the 256-bit DDR user-interface clock
  (100 MHz for 400 MHz CK), so the data port needs no clock crossing.
* CPU reset release uses synchronized calibration status and a bounded
  fabric watchdog. The data bus has no clock without the DDR interface, so
  a DDR PLL or calibration failure is not survivable.
* Diagnostics cross through a coherent request/acknowledge snapshot.

Board pins and machine clocks are resolved from the shared JSON contracts.
"""
import os
from pathlib import Path

from migen import *
from migen.fhdl.specials import Tristate
from migen.genlib.resetsync import AsyncResetSynchronizer
from gateware import stable_names
from migen.genlib.cdc import MultiReg, BusSynchronizer
from gateware.machines.mega138k_ae350.cdc_lean import LeanBusSynchronizer
from litex.gen import LiteXModule, Open
from litex.build.generic_platform import Pins, IOStandard, Subsignal, Misc
from litex.build.gowin.common import gowin_special_overrides
from litex.build.gowin.platform import GowinPlatform
from litex.soc.interconnect.ahb import AHBInterface

from gateware.machines.mega138k_ae350.cpu import NativeAE350
from gateware.machines.mega138k_ae350.interconnect import MemInterconnect, ErrorSlave
from gateware.machines.mega138k_ae350.fabric import AE350Fabric, AckCatch, GowinAckCatch
from gateware.machines.mega138k_ae350.peripherals.board_sense import TempAdc, GowinTempAdc

gowin_special_overrides[AckCatch] = GowinAckCatch
gowin_special_overrides[TempAdc] = GowinTempAdc
from gateware.gowin_platform import create_platform
from gateware.machines.mega138k_ae350.ports import bind_ports
from gateware.machines.mega138k_ae350.address_map import AddressMap
from gateware.machines.mega138k_ae350.clock import ClockReset, DDRRelease, PLLStatusSynchronizer

# Forwarding-engine clock (``rtr``). 85 MHz gives ingress line rate for every frame
# length >= 60 B with the arbiter's 1-cycle frame gap (6 / 5.5625 * 78.125 MHz).
ROUTER_HZ = 85_000_000
from gateware.machines.mega138k_ae350.ddr3_ahb import DDR3UI, DDR3AHB, SameClockFIFO, REQ_WIDTH, RESP_WIDTH
from gateware.machines.mega138k_ae350.video_memory import DDRMemoryArbiter
from gateware.machines.mega138k_ae350.peripherals.video import FabricVideo
from gateware.devices.video.hdmi.audio import HDMIAudio
from gateware.devices.video.hdmi.phy import GowinHDMIPHY
from gateware.machines.mega138k_ae350.peripherals.sd import FabricSD
from gateware.machines.mega138k_ae350.sd_cdc import SDClockCrossing
from gateware.devices.gpio.activity import ActivityFlash

DDR3_CTRL = ('cs_n','ras_n','cas_n','we_n','cke','odt','reset_n')



class GowinDDR3(LiteXModule):
    """Gowin_PLL_DDR3 + DDR3_Memory_Interface_Top with an ``ddr`` clock domain."""
    def __init__(self, platform, pads, *, controller_module, pll_module, pll_initialization=False, pll_reset=0):
        ui = DDR3UI()
        self.ui = ui
        self.clk_out = Signal()
        self.pll_lock = Signal()
        # Keep the vendor lock expression on the synchronizer's data path.
        # Factoring PLL_INIT state into a synchronous RESET pin bypasses the
        # explicitly constrained first-stage data input of the lock receiver.
        self.pll_lock.attr.add(('syn_keep', 1))
        self.init_calib_complete = Signal()

        clk50 = platform.lookup_request('clk50')
        clk_ref = Signal(name_override='ddr3_clk_ref')
        memory_clk = Signal(name_override='ddr3_memory_clk')
        pll_stop = Signal()
        # Vendor Gowin_PLL_DDR3: 50 MHz in, CLKOUT0 50 MHz (IP reference clock),
        # CLKOUT2 = the DDR clock of the selected IP point. ``pll_reset`` is the
        # board reset hold: a watchdog/software/key reset stops the DDR clocks
        # and restarts the PLL_INIT search. The controller (synchronous reset,
        # rst_n low only while its clocks are stopped) freezes and resumes with
        # its previous calibration when the PLL relocks; clock.DDRRelease holds
        # the CPU until then. The controller's rst_n with the memory clock
        # running instead did not reliably recover from a reset taken during
        # DDR traffic (about half failed).
        self.specials += Instance(pll_module, name='ddr3_pll',
            i_clkin=clk50, i_reset=pll_reset,
            i_enclk0=1, i_enclk2=pll_stop,
            o_clkout0=clk_ref, o_clkout2=memory_clk, o_lock=self.pll_lock,
            **({'i_init_clk': clk50} if pll_initialization else {}))
        pll_path = 'ddr3_pll/u_pll/PLL_inst' if pll_initialization else 'ddr3_pll/PLL_inst'
        platform.toolchain.additional_cst_commands.append('INS_LOC "%s" PLL_L[0];' % pll_path)

        self.specials += Instance(controller_module, name='ddr3',
            # Clocks / reset / calibration.
            i_clk             = clk_ref,
            i_memory_clk      = memory_clk,
            i_pll_lock        = self.pll_lock,
            o_pll_stop        = pll_stop,
            i_rst_n           = ~ResetSignal('sys'),
            o_clk_out         = self.clk_out,
            o_ddr_rst         = Open(),
            o_init_calib_complete = self.init_calib_complete,
            # User interface.
            o_cmd_ready       = ui.cmd_ready,
            i_cmd             = ui.cmd,
            i_cmd_en          = ui.cmd_en,
            i_addr            = ui.addr,
            o_wr_data_rdy     = ui.wr_data_rdy,
            i_wr_data         = ui.wr_data,
            i_wr_data_en      = ui.wr_data_en,
            i_wr_data_end     = ui.wr_data_end,
            i_wr_data_mask    = ui.wr_data_mask,
            o_rd_data         = ui.rd_data,
            o_rd_data_valid   = ui.rd_data_valid,
            o_rd_data_end     = Open(),
            i_sr_req          = 0,
            i_ref_req         = 0,
            o_sr_ack          = Open(),
            o_ref_ack         = Open(),
            i_burst           = ui.burst,
            # DDR3 pins.
            o_O_ddr_addr      = Cat(pads['addr']),
            o_O_ddr_ba        = Cat(pads['ba']),
            o_O_ddr_cs_n      = pads['cs_n'],
            o_O_ddr_ras_n     = pads['ras_n'],
            o_O_ddr_cas_n     = pads['cas_n'],
            o_O_ddr_we_n      = pads['we_n'],
            o_O_ddr_clk       = pads['ck'],
            o_O_ddr_clk_n     = pads['ck_n'],
            o_O_ddr_cke       = pads['cke'],
            o_O_ddr_odt       = pads['odt'],
            o_O_ddr_reset_n   = pads['reset_n'],
            o_O_ddr_dqm       = Cat(pads['dm']),
            io_IO_ddr_dq      = Cat(pads['dq']),
            io_IO_ddr_dqs     = Cat(pads['dqs']),
            io_IO_ddr_dqs_n   = Cat(pads['dqs_n']),
        )
        platform.toolchain.additional_cst_commands.extend([
            'INS_LOC "ddr3/gw3_top/u_ddr_phy_top/u_dll" DDRDLLM_BL;',
            'INS_LOC "ddr3/gw3_top/u_ddr_phy_top/fclkdiv" LEFTSIDE[4];',
        ])


class DDRSoC(LiteXModule):
    def __init__(self, machine=None, soc_sources_dir=None, implementation_options=None):
        config = machine
        if config is None:
            raise ValueError('DDRSoC requires an explicitly resolved machine')
        # Deterministic Verilog names (see gateware/stable_names.py): explicit names are
        # tracked from here on; the rest are derived from the module tree at emission.
        stable_names.track_explicit_names()
        missing = {'cpu', 'ddr3', 'ddr_pll'} - config.artifacts.keys()
        if missing:
            raise ValueError('DDRSoC requires generated IP artifacts: ' + ', '.join(sorted(missing)))
        self.ddr_ck_hz = config.ip['ddr3'].parameters['Memory_Clock'] * 1000000
        ae350_map = self.address_map = AddressMap(config)
        ae350_map.require()
        board = config.board
        resources = board.resources
        io_map = self.io = bind_ports(config)
        dual_purpose = dict(use_cpu_as_gpio=1, use_mspi_as_gpio=1, use_sspi_as_gpio=1,
                            use_done_as_gpio=1, use_ready_as_gpio=1)
        platform = create_platform(io_map, 'clk50', dict(**dual_purpose, timing_driven=1,
            **config.rtl.implementation_options()))
        root = Path(__file__).resolve().parents[3]
        for name in ('ddr3', 'ddr_pll'):
            artifact = config.artifacts[name]
            directory = root / artifact['directory']
            for filename in sorted(artifact['files']):
                source = directory / filename
                if source.suffix.lower() in ('.v', '.sv', '.vhd', '.vhdl'):
                    platform.add_source(str(source))
                    platform.add_verilog_include_path(str(source.parent))
            platform.add_verilog_include_path(str(directory))
            platform.add_verilog_include_path(str((directory / artifact['primary']).parent))
        # Keep each release flop local to its serializer. The selected sites
        # are machine inputs, not a recovery/removal timing exception.
        for lane,site in enumerate(config.rtl.hdmi_reset_sites or ()):
            platform.toolchain.additional_cst_commands.append(
                'INS_LOC "hdmi_lane_resetn_ff%d_0" %s;'%(lane,site))
        # SUG1220: the 80/100 MHz fabric paths close by tens of picoseconds.
        options = dict(config.rtl.implementation_options())
        if implementation_options is not None and implementation_options != options:
            raise ValueError('Implementation options must come from machine.json')
        platform.toolchain.options.update(**dual_purpose, timing_driven=1, **options)
        platform.default_clk_name = 'clk50'
        platform.default_clk_period = 1e9 / board.input_clock_hz
        self.platform = platform
        stable_names.install(self, platform)

        pads = {
            'addr':    [platform.request('ddr3_addr', i) for i in range(15)],
            'ba':      [platform.request('ddr3_ba', i) for i in range(3)],
            'dm':      [platform.request('ddr3_dm', i) for i in range(4)],
            'dq':      [platform.request('ddr3_dq', i) for i in range(32)],
            'dqs':     [platform.request(f'ddr3_dqs{i}') for i in range(4)],
            'dqs_n':   [platform.request(f'ddr3_dqs{i}_n') for i in range(4)],
            'ck':      platform.request('ddr3_ck'),
            'ck_n':    platform.request('ddr3_ck_n'),
        }
        for name in DDR3_CTRL:
            pads[name] = platform.request(f'ddr3_{name}')
        # Stable primitive port names; LiteX emits the physical constraints.
        pads['ck'].name_override = 'ddr3_ck'
        pads['ck_n'].name_override = 'ddr3_ck_n'
        for index in range(4):
            pads['dqs'][index].name_override = 'ddr3_dqs%d' % index
            pads['dqs_n'][index].name_override = 'ddr3_dqs%d_n' % index

        self.crg = ClockReset(platform, fabric_hz=ae350_map.FABRIC_HZ,
            input_hz=board.input_clock_hz, cpu_hz=config.clocks.cpu,
            pixel_hz=config.clocks.video, reset_active_low=resources['core_reset'].signals['reset'].active_low,
            router_hz=ROUTER_HZ if ae350_map.SFP_PRESENT else None)
        self.cpu = NativeAE350(wrapper=True, data_domain='mem', vendor_flash=True, module=config.artifacts['cpu']['module'])
        self.cpu.connect_boot_flash(platform.request('boot_flash'))
        self.ddr = GowinDDR3(platform, pads, controller_module=config.artifacts['ddr3']['module'],
                             pll_module=config.artifacts['ddr_pll']['module'],
                             pll_initialization=any(Path(name).name.lower() == 'pll_init.v'
                                 for name in config.artifacts['ddr_pll']['files']),
                             pll_reset=self.crg.system_reset.hold)

        # DDR UI clock domain and its asynchronous reset.
        self.cd_ddr = ClockDomain('ddr')
        self.cd_ddr.rst.attr.add(('syn_maxfan', 64))
        self.comb += self.cd_ddr.clk.eq(self.ddr.clk_out)
        # Kept asynchronous-assert net: STA exempts it by net so PnR replicas
        # of the synchronizer's output flop do not need per-instance names.
        ddr_reset_async = Signal(name='ddr_reset_async')
        ddr_reset_async.attr.add(('syn_keep', 1))
        self.comb += ddr_reset_async.eq(~self.ddr.pll_lock | ResetSignal('sys'))
        self.specials += AsyncResetSynchronizer(self.cd_ddr, ddr_reset_async)
        self.async_reset_nets = [ddr_reset_async, *(self.crg.hdmi_pll.async_reset_nets if self.crg.hdmi_pll is not None else [])]
        # The CPU data port, its interconnect and SD share the UI clock.
        if ae350_map.DATA_HZ * 4 != self.ddr_ck_hz:
            raise ValueError('clocks.data_memory_bus must equal the DDR UI clock (CK/4)')
        self.cd_mem = ClockDomain('mem')
        self.comb += [self.cd_mem.clk.eq(self.ddr.clk_out), self.cd_mem.rst.eq(self.cd_ddr.rst)]
        calib_sys = Signal()
        self.lock_status = PLLStatusSynchronizer(self.ddr.pll_lock)
        lock_sys = self.lock_status.o
        self.specials += MultiReg(self.ddr.init_calib_complete, calib_sys, 'sys')
        calib_mem = Signal()
        self.specials += MultiReg(self.ddr.init_calib_complete, calib_mem, 'mem')

        # Calibration watchdog and CPU release in the always-running sys domain:
        # the DDR interface must have been seen down since this sys reset and
        # be back (lock and calibration) for a settle time.
        self.ddr_release = DDRRelease(calib_sys, lock_sys, ae350_map.FABRIC_HZ // 4)
        self.calib_timeout = calib_timeout = self.ddr_release.timeout
        self.calib_cycles = calib_cycles = self.ddr_release.cycles
        cpu_hold = self.ddr_release.cpu_hold
        self.comb += self.cpu.reset.eq(cpu_hold)

        # Liveness of the DDR UI clock, sampled from the ddr domain.
        alive = Signal(16)
        self.sync.ddr += alive.eq(alive + 1)
        alive_sys = Signal()
        self.specials += MultiReg(alive[10], alive_sys, 'sys')

        self.comb += [self.cpu.ahb_rom.sel.eq(1), self.cpu.ahb_ram.sel.eq(1)]

        ddr_bus = AHBInterface(data_width=64, address_width=32)
        err_bus = AHBInterface(data_width=64, address_width=32)

        # The hard macro resolves ILM/DLM internally. This port owns only DDR.
        end_memory_burst=Signal()
        self.sync.mem += end_memory_burst.eq(self.cpu.ahb_ram.readyout & (self.cpu.ahb_ram.trans==0))
        cpu_ui = DDR3UI()
        # Debug performance counters (GFX3D perf window) only in profiling
        # builds: machine JSON rtl.gfx3d_perf_counters.
        perf = config.rtl.gfx3d_perf_counters
        self.ddr_port = ClockDomainsRenamer({'sys': 'mem'})(DDR3AHB(ddr_bus, cpu_ui,
                                perf=perf, prefetch=True,
                                ready_i=calib_mem,
                                accepted_i=ddr_bus.trans[1],
                                end_burst_i=end_memory_burst,
                                lookahead=self.cpu.ahb_ram,
                                base=ae350_map.DDR_BASE, size=ae350_map.DDR_SIZE,
                                fifo_cls=SameClockFIFO))
        self.err = ClockDomainsRenamer({'sys': 'mem'})(ErrorSlave(err_bus))
        # One interconnect, one address-acceptance rule for every slave: the
        # address, direction and selected slave are captured together at the
        # acceptance edge, and the response mux uses that captured slave.
        self.ic = ClockDomainsRenamer({'sys': 'mem'})(MemInterconnect(self.cpu.ahb_ram, [
            (ae350_map.DDR_BASE, ae350_map.DDR_SIZE, ddr_bus),
            (0, 1 << 32, err_bus),
        ], registered=True, registered_response=True))
        self.submodules += self.ddr_port, self.err, self.ic

        # Status is on the platform APB extension, not in boot memory.
        self.status = status = Signal(32)
        error_sys = Signal()
        self.specials += MultiReg(self.ddr_port.error_sticky, error_sys, 'sys')
        self.comb += status.eq(Cat(
            lock_sys,                     # [0]
            calib_sys,                    # [1]
            calib_timeout,                 # [2]
            alive_sys,                     # [3]
            error_sys,                    # [4]
            cpu_hold,                      # [5]
            Constant(0, 2),                # [7:6]
            Constant(0x02, 8),             # [15:8] status format version
            Constant(0, 16),               # [31:16]
        ))
        # Transfer one coherent, held diagnostic snapshot through a request /
        # acknowledge handshake. MultiReg on each live counter bit is unsafe.
        # Only the exported words cross; the full recorder stays in DDR.
        # The packed handshake counters (word 7: DDR_CSR+0x3c, and the halves the
        # image ABI exports at +0x14/+0x18) always cross. The trace words 0..6
        # (DDR_CSR+0x20..+0x38) exist only with DDR3AHB(trace_recorder=True);
        # otherwise they read 0.
        counters = Cat(self.ddr_port.rec_w_n, self.ddr_port.rec_r_n)
        if self.ddr_port.trace_recorder:
            recorder = [self.ddr_port.rec_w, self.ddr_port.rec_w_mask,
                        self.ddr_port.rec_w_data[:32], self.ddr_port.rec_r,
                        self.ddr_port.rec_r_sel[:32], self.ddr_port.rec_r_blk[:32],
                        self.ddr_port.rec_r_blk[32:64], counters]
            self.recorder_cdc = LeanBusSynchronizer(256, 'ddr', 'sys')
            self.comb += self.recorder_cdc.i.eq(Cat(*recorder))
            snapshot = [self.recorder_cdc.o[i*32:(i+1)*32] for i in range(8)]
        else:
            self.recorder_cdc = LeanBusSynchronizer(32, 'ddr', 'sys')
            self.comb += self.recorder_cdc.i.eq(counters)
            snapshot = [Constant(0, 32)] * 7 + [self.recorder_cdc.o]
        # 112 bits are the existing diagnostic words. The next two 32-bit
        # words are mem-domain counters at 0x44 and 0x48, outside the image ABI.
        self.data_cdc = LeanBusSynchronizer(176, 'mem', 'sys')
        self.comb += self.data_cdc.i.eq(Cat(self.ddr_port.debug, self.ddr_port.debug_hi,
                                          self.ddr_port.last_control,
                                          self.ddr_port.write_control, self.ddr_port.read_control,
                                          self.ddr_port.n_rline_hit, self.ddr_port.n_wait_cycles))
        # Platform CSR and the extended-AHB loopback. DDR diagnostics stay at
        # their P2 offsets; writes to that page still return an error.
        registers = {0: status, 4: calib_cycles, 8: self.data_cdc.o[:32],
            12: self.data_cdc.o[32:64], 16: self.data_cdc.o[64:80],
            20: snapshot[7][:16], 24: snapshot[7][16:32],
            28: self.data_cdc.o[80:96], 64: self.data_cdc.o[96:112],
            0x44: self.data_cdc.o[112:144], 0x48: self.data_cdc.o[144:176],
            **{32 + 4*i: word for i, word in enumerate(snapshot)}}
        # Not self.platform: that attribute is the Gowin board platform.
        video = None
        if ae350_map.VIDEO_PRESENT:
            video = FabricVideo(runtime=True, hpd_supported=True,
                                hpd_debounce_cycles=ae350_map.FABRIC_HZ//500)
            self.async_reset_nets.append(video.pipeline_reset)
            self.comb += video.hpd_input.eq(platform.request('hdmi_hpd'))
        self.sd_native = ClockDomainsRenamer('mem')(FabricSD(platform.request('sdcard'),platform.device,ae350_map.DATA_HZ,ae350_map.DDR_SIZE))
        self.sd = SDClockCrossing(self.sd_native)
        self.usb_clock = None
        self.usb = None
        self.usb_registers = None
        if ae350_map.USB_PRESENT:
            from gateware.machines.mega138k_ae350.peripherals.usb import SoftUSBHost, USBRegisterBridge, USBClock
            self.usb_clock = USBClock(platform, platform.lookup_request('clk50'), ResetSignal('sys'), config.clocks.usb)
            from gateware.machines.mega138k_ae350.peripherals.usb_ohci import OHCIHost
            self.usb = OHCIHost(platform)
            self.usb_registers = USBRegisterBridge(self.usb.bus, config.clocks.usb, identity=0xae350c02)
            self.specials += MultiReg(Cat(self.usb.rx_dp, self.usb.rx_dn, self.usb.tx_oe, self.usb_clock.locked),
                                      self.usb_registers.raw_status, 'sys')
            self.usb_registers.irq = Signal(name="usb_irq_sync_q")
            usb_irq_meta = Signal(name="usb_irq_sync_meta")
            usb_irq_meta.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            self.usb_registers.irq.attr.update({("syn_preserve", 1), ("syn_keep", 1)})
            self.sync.sys += [
                usb_irq_meta.eq(self.usb.interrupt),
                self.usb_registers.irq.eq(usb_irq_meta),
            ]
            usb_pads = platform.request('soft_usb')
            for name, output in (('tx_dp', self.usb.tx_dp),
                                 ('tx_dn', self.usb.tx_dn)):
                self.specials += Tristate(getattr(usb_pads, name), output, self.usb.tx_oe)
            for name in ('pullup', 'term_dp', 'term_dn', 'ref_dp', 'ref_dn'):
                self.specials += Tristate(getattr(usb_pads, name), 0, 0)
            self.comb += [
                self.usb.rx_dp.eq(usb_pads.rx_dp),
                self.usb.rx_dn.eq(usb_pads.rx_dn),
            ]
        self.ethernet_dma = None
        if ae350_map.ETH_PRESENT:
            from gateware.machines.mega138k_ae350.peripherals.ethernet_dma import EthernetDMA
            self.ethernet_dma = EthernetDMA(default_rx_taps=int(round(config.rtl.ethernet_rx_delay_ps / 12.5)))
        self.sfp = None
        self.router = None
        if ae350_map.SFP_PRESENT:
            from gateware.machines.mega138k_ae350.peripherals.ethernet_sfp_10g import EthernetSFP10G
            from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop
            # The forwarding engine runs in its own ``rtr`` clock, decoupled from the
            # 78.125 MHz MAC by the SFP subsystem's dual-clock frame FIFOs.
            self.sfp = EthernetSFP10G(platform, platform.request('sfp0'), platform.request('sfp1'),
                                      client_domain='rtr', client_locked=self.crg.router_pll.locked,
                                      rx_monitor=config.rtl.sfp_rx_monitor)
            self.async_reset_nets.extend(self.sfp.async_reset_nets)
            self.specials += AsyncResetSynchronizer(self.crg.cd_rtr, self.sfp.reset_async)
            self.router = ClockDomainsRenamer({'eth_xgmac': 'rtr'})(RouterTop(ram_bytes=ae350_map.DDR_SIZE))
        self.gfx2d = None
        if ae350_map.GFX2D_PRESENT:
            from gateware.machines.mega138k_ae350.peripherals.gfx2d import Gfx2D
            self.gfx2d = Gfx2D(ddr_size=ae350_map.DDR_SIZE, shader=ae350_map.GFX2D_SHADER,
                               perf=perf)
        self.ext = AE350Fabric(self.cpu, registers, io_map, ae350_map, video=video, sd=self.sd,
                               flash=self.cpu.flash_apb, usb=self.usb_registers, ethernet=self.ethernet_dma,
                               sfp=self.sfp, gfx2d=self.gfx2d, router=self.router,
                               with_audio=bool(ae350_map.AUDIO_PRESENT),
                               with_ws2812=bool(ae350_map.WS2812_PRESENT))
        self.video_arbiter = arbiter = ClockDomainsRenamer('ddr')(
            DDRMemoryArbiter(self.ddr.ui, cpu_ui,
                             video.ui if video is not None else None,
                             self.ethernet_dma.memory.ui if self.ethernet_dma is not None else None,
                             self.usb.dma.memory.ui if self.usb is not None else None,
                             gfx2d=self.gfx2d.ui if self.gfx2d is not None else None,
                             router=self.router.memory.ui if self.router is not None else None,
                             video_priority=video is not None,
                             gfx_reads=8 if self.gfx2d is not None else 1,
                             cpu_reads=2, perf=perf))
        self.comb += [arbiter.cpu_pending.eq(self.ddr_port.ui_pending_ddr),
                      self.ddr_port.ui.snoop_valid.eq(arbiter.wr_snoop),
                      self.ddr_port.ui.snoop_blk.eq(arbiter.wr_snoop_blk)]
        if self.ethernet_dma is not None:
            self.comb += arbiter.network_pending.eq(self.ethernet_dma.memory.pending)
        if self.router is not None:
            self.comb += arbiter.router_pending.eq(self.router.memory.pending)
        if self.usb is not None:
            self.comb += arbiter.usb_pending.eq(self.usb.dma.memory.pending)
        if self.gfx2d is not None:
            self.comb += [arbiter.perf_clear.eq(self.gfx2d.perf_clear_ddr),
                          self.ddr_port.ui.perf_clear.eq(self.gfx2d.perf_clear_ddr)]
            ext_perf = list(arbiter.perf) + list(self.ddr_port.ui.perf)
            assert len(ext_perf) == len(self.gfx2d.ext_perf)
            self.comb += [d.eq(s) for d, s in zip(self.gfx2d.ext_perf, ext_perf)]
        if video is not None:
            self.comb += [self.crg.hdmi_pll.mode.eq(video.mode),
                          self.crg.hdmi_pll.cus_idiv.eq(video.cus_pll[0:2]),
                          self.crg.hdmi_pll.cus_m8.eq(video.cus_pll[2:12]),
                          self.crg.hdmi_pll.cus_pixel_div.eq(video.cus_pll[12:19]),
                          self.crg.hdmi_pll.cus_serial_div.eq(video.cus_pll[19:26]),
                          self.crg.video_clock_reset.eq(video.clock_reset),
                          video.clock_locked.eq(self.crg.hdmi_pll.locked),
                          arbiter.video_pending.eq(video.reader.pending | video.reader.reserve_next |
                                                   video.reader.wants_next),
                          video.cpu_commands.eq(arbiter.cpu_commands),
                          video.video_commands.eq(arbiter.video_commands),
                          video.max_wait.eq(arbiter.max_video_wait),
                          video.memory_fault.eq(arbiter.unexpected_response),
                          video.reset.eq(ResetSignal('sys') | ~self.ddr.init_calib_complete |
                                         ~self.ddr.pll_lock | ~self.crg.hdmi_pll.locked)]
            hdmi_audio_if = self.ext.audio.hdmi if self.ext.audio is not None else None
            self.submodules.hdmi_audio = HDMIAudio(hdmi_audio_if, video.pixels) if hdmi_audio_if is not None else None
            self.hdmi_phy = phy = GowinHDMIPHY(
                ClockSignal('hdmi_pix'), ClockSignal('hdmi_5x'), ClockSignal('hdmi_reset'),
                platform.request('hdmi_clk_p'), platform.request('hdmi_clk_n'),
                Cat(*[platform.request('hdmi_data_p', i) for i in range(3)]),
                Cat(*[platform.request('hdmi_data_n', i) for i in range(3)]), self.hdmi_audio)
            self.comb += [phy.resetn.eq(~ResetSignal('sys') & ~video.mode_busy & video.video_enable),
                         phy.locked.eq(self.crg.hdmi_pll.locked), phy.rgb.eq(video.pixels.rgb),
                         phy.de.eq(video.pixels.de), phy.hsync.eq(video.pixels.hsync),
                         phy.vsync.eq(video.pixels.vsync)]
        if ae350_map.AUDIO_PRESENT:
            tx_pad = platform.request('audio')
            rx_pad = platform.request('microphone')
            for name in ('bck', 'ws', 'din', 'pa_en'):
                self.comb += getattr(tx_pad, name).eq(getattr(self.ext.audio.tx_pads, name))
            for name in ('bck', 'lr', 'ws'):
                self.comb += getattr(rx_pad, name).eq(getattr(self.ext.audio.rx_pads, name))
            self.comb += self.ext.audio.rx_pads.data.eq(rx_pad.data)
        self.comb += self.cpu.gpio_in.eq(self.ext.board.gpio_pin)
        for led in io_map.leds():
            pad = platform.request('user_led', led['index'])
            driven = 0 if led['active_low'] else 1
            self.specials += Tristate(pad, driven, self.ext.board.leds[led['index']])
        for button in io_map.buttons():
            pad = platform.request('user_button', button['index'])
            level = ~pad if button['active_low'] else pad
            self.comb += self.ext.board.button_async[button['index']].eq(level)
        if ae350_map.WS2812_PRESENT:
            self.comb += platform.request('ws2812').eq(self.ext.board.ws_pad)

        serial = platform.request('serial')
        self.cpu.cpu_params.update(i_UART2_RXD=serial.rx, o_UART2_TXD=serial.tx,
                                   i_RTC_CLK=self.crg.rtc)
        # Both lines idle high; a start bit or data zero on either is activity.
        flash_cycles = ae350_map.FABRIC_HZ // 25
        for device, activity in (('uart_activity_led', ~serial.rx | ~serial.tx),
                                 ('sd_activity_led', self.sd_native.busy)):
            ref = getattr(config.devices, device)
            if ref:
                indicator = ActivityFlash(activity, flash_cycles)
                self.submodules += indicator
                # Configuration pins need an explicit idle level once
                # released as GPIO; do not rely on their Hi-Z bias.
                level = ~indicator.on if resources[ref].signals['pad'].active_low else indicator.on
                self.specials += Tristate(platform.request(device), level, 1)
        # The configured AE350 subsystem hardens UART2/PIT/GPIO/RTC internally
        # (see gateware/vendor/gowin_gw5ast/ae350_soc/riscv_ae350_config.v), so there is no
        # fabric UART implementation or port-level peripheral clock enable.
        # Only the sources the configured subsystem actually needs: the
        # embedded SPI-flash/DDR3 paths stay out (their DDR3 IP would collide
        # with the standalone 400 MHz IP instance and they are not enabled).
        soc_sources = (config.artifacts['cpu']['primary'], 'riscv_ae350_soc.v', 'riscv_ae350_flash.v')
        soc_sources_dir = Path(soc_sources_dir) if soc_sources_dir is not None else root / config.artifacts['cpu']['directory']
        for name in soc_sources:
            platform.add_source(str(soc_sources_dir / name))
        platform.add_verilog_include_path(str(soc_sources_dir))
        self.cpu.connect_jtag(platform.request('cpu_jtag'))
        self.cpu.connect_management(platform.request('system_i2c'))
        self.ethernet_phy = None
        self.ethernet_mac = None
        if self.ethernet_dma is not None:
            eth_pads = platform.request('ethernet_management')
            eth = self.ext.ethernet_management
            self.comb += [eth_pads.reset_n.eq(eth.reset_n),eth_pads.mdc.eq(eth.mdc),
                          eth_pads.refclk.eq(eth.refclk)]
            self.specials += Tristate(eth_pads.mdio, 0, eth.mdio_low, eth.mdio_i)
            from gateware.machines.mega138k_ae350.peripherals.ethernet_rgmii import EthernetRGMII, add_mac_timing_buffers
            from liteeth.mac.core import LiteEthMACCore
            self.ethernet_phy = EthernetRGMII(platform,eth_pads,platform.lookup_request('clk50'),
                                             eth.reset_n,config.clocks.ethernet_tx,config.rtl.ethernet_rx_delay_ps)
            self.ethernet_mac = ResetInserter(['sys'])(LiteEthMACCore(self.ethernet_phy,32,with_sys_datapath=True,with_store_and_forward=True,tx_cdc_depth=8))
            self.comb += self.ethernet_mac.reset_sys.eq(~eth.reset_n)
            add_mac_timing_buffers(self.ethernet_mac,platform)
        else:
            # add_mac_timing_buffers creates the GSC file the rules below append to.
            platform.toolchain.additional_tcl_commands += [
                'close [open ae350_ethernet.gsc w]',
                'add_file ae350_ethernet.gsc',
            ]
        # GowinSynthesis reads only the last added GSC file, which is the
        # Ethernet one, so every synthesis rule is appended to it.
        # SUG550 §5.17: Gowin otherwise packs the GFX2D FSM state decode into
        # synchronous pROMs whose clock-to-out misses ddr_ui_clk. The design
        # has no intentional ROMs, so keep every ROM in logic.
        # Synchronous one-entry DDR backing RAMs otherwise become hundreds of
        # FF clock enables. Keep the two same-clock queues in block RAM.
        platform.toolchain.additional_tcl_commands += [
            'set syn_constraints [open ae350_ethernet.gsc a]',
            'puts $syn_constraints {GLOBAL syn_romstyle=logic}',
            *['puts $syn_constraints {INS "ae350_ddr_fifo_%d" syn_ramstyle=block_ram}' % width
              for width in (REQ_WIDTH, RESP_WIDTH)],
            *([
                'puts $syn_constraints {INS "g3d_sb_mem" syn_ramstyle=block_ram}',
                *['puts $syn_constraints {INS "g3d_zlb_m%d" syn_ramstyle=block_ram}' % j
                  for j in range(4)],
                'puts $syn_constraints {INS "f3d_sb6_mem" syn_ramstyle=block_ram}',
                'puts $syn_constraints {INS "g3d_recip_lut" syn_romstyle=block_rom}',
            ] if self.gfx2d is not None else []),
            # Router policy metadata delay rings and nexthop ingress tables: keep them out
            # of the congested fabric
            *([
                'puts $syn_constraints {INS "%s" syn_ramstyle=block_ram}' % name
                for name in ('rtr_p0_meta_dl', 'rtr_p1_meta_dl', 'rtr_nh_meta0',
                             # hash LPM banks (one per family and cuckoo way)
                             'rtr_lpm_v4_w0', 'rtr_lpm_v4_w1', 'rtr_lpm_v6_w0', 'rtr_lpm_v6_w1')
            ] if self.router is not None else []),
            # Router DMA DDR queues hold one transaction: two-entry register files
            # instead of 32 block-RAM sites for 4-deep, 321/256-bit queues.
            *([
                'puts $syn_constraints {INS "%s" syn_ramstyle=registers}' % name
                for name in ('rtr_ddr_req', 'rtr_ddr_resp')
            ] if self.router is not None else []),
            # Likewise the RGMII EthernetDMA's two-entry DDR queues
            *([
                'puts $syn_constraints {INS "%s" syn_ramstyle=registers}' % name
                for name in ('eth_ddr_req', 'eth_ddr_resp')
            ] if self.ethernet_dma is not None else []),
            # The 64-entry SD read FIFO: one block RAM instead of ~900 flip-flops
            # plus a 64:1 read multiplexer (GW5AST has no distributed RAM).
            'puts $syn_constraints {INS "ae350_sd_rd_fifo" syn_ramstyle=block_ram}',
            'close $syn_constraints',
        ]
        # Onboard RGMII management PHY is dedicated to EthernetDMA as the OS management port.
        if self.ethernet_dma is not None:
            self.comb += [
                self.ethernet_dma.sink.connect(self.ethernet_mac.sink),
                self.ethernet_mac.source.connect(self.ethernet_dma.source),
            ]
        # Attach dual-10G hardware router pipeline to SFP0/SFP1 XGMAC128 streams.
        if self.sfp is not None and self.router is not None:
            # The engine (rtr) is reset with either PLL unlocked (see EthernetSFP10G).
            self.comb += self.router.xgmac_locked.eq(self.sfp.pll_lock & self.crg.router_pll.locked)
            for idx in range(2):
                self.comb += [
                    self.sfp.ext_rx[idx].connect(self.router.sfp_rx[idx]),
                    self.router.sfp_tx[idx].connect(self.sfp.ext_tx[idx]),
                ]
        if self.ethernet_dma is not None:
            self.comb += [
                self.ethernet_dma.rx_clock_events.eq(self.ethernet_phy.rx_clock_events),
                self.ethernet_dma.phy_rx_frames.eq(self.ethernet_phy.phy_rx_frames),
                self.ethernet_dma.phy_tx_frames.eq(self.ethernet_phy.phy_tx_frames),
                self.ethernet_dma.phy_rx_er_frames.eq(self.ethernet_phy.phy_rx_er_frames),
                self.ethernet_dma.mac_crc_errors.eq(self.ethernet_mac.rx_datapath.crc_errors.status),
                self.ethernet_dma.mac_rx_drops.eq(self.ethernet_mac.rx_datapath.drops.status),
                self.ethernet_dma.mac_preamble_errors.eq(self.ethernet_mac.rx_datapath.preamble_errors.status),
                self.ethernet_dma.rx_word_rx_er.eq(self.ethernet_mac.rx_word_rx_er),
                self.ethernet_dma.rx_fcs_rx_er.eq(self.ethernet_mac.rx_fcs_rx_er),
                self.ethernet_dma.rx_frame_fcs_error.eq(self.ethernet_mac.rx_frame_fcs_error),
                *[self.ethernet_phy.rx_delay_taps[i].eq(self.ethernet_dma.rx_delay_taps[i]) for i in range(5)],
                self.ethernet_phy.rx_delay_load.eq(self.ethernet_dma.rx_delay_load)]
            phy_status_rgmii = Signal(2)
            self.specials += MultiReg(Cat(self.ethernet_phy.locked,eth.reset_n), phy_status_rgmii, 'sys')
            self.comb += self.ethernet_dma.phy_status.eq(phy_status_rgmii)
        user_flash = platform.request('user_flash')
        self.comb += [user_flash.cs_n.eq(self.ext.qspi.cs_n), user_flash.clk.eq(self.ext.qspi.clk)]
        for bit, name in enumerate(('mosi', 'miso', 'wp_n', 'hold_n')):
            self.specials += Tristate(getattr(user_flash, name), self.ext.qspi.dq_o[bit],
                                      self.ext.qspi.dq_oe[bit], self.ext.qspi.dq_i[bit])
        # Mux selection always has a defined output (reset channel 0).
        self.comb += platform.request('twi_mux_sel').eq(self.cpu.gpio_out[ae350_map.TWI_MUX_GPIO_SHIFT:ae350_map.TWI_MUX_GPIO_SHIFT+3])
        platform.add_period_constraint(platform.lookup_request('cpu_jtag').tck, 10000)
        self.specials += Tristate(platform.request('fan_pwm'), 0, self.ext.sense.pull)
        self.comb += self.ext.sense.tach.eq(platform.request('fan_tach'))
        # Watchdog and software reset hold the board reset; the cause comes back.
        reset_request = self.crg.system_reset
        self.comb += [reset_request.cause.eq(self.ext.sysctl.cause),
                      reset_request.request.eq(self.ext.sysctl.request),
                      self.ext.sysctl.cause_in.eq(reset_request.last_sys)]

        # Extra timing constraints the LiteX backend cannot express:
        # the DDR user clock and memory clock are unrelated to the fabric clocks.
        toolchain = platform.toolchain
        _orig_sdc = toolchain.build_timing_constraints

        def build_timing_constraints(vns):
            name, ext = _orig_sdc(vns)
            extra = [
                *(['create_generated_clock -name eth_ref_clk -source [get_ports {clk50}] -divide_by 2 [get_ports {ethernet_management_refclk}]']
                  if self.ethernet_phy is not None else []),
                # PLL LOCK is asynchronous even when its initialization FSM
                # uses clk50. Only the metastability catcher is exempt; the
                # second stage and every status consumer remain timed.
                'set_false_path -to [get_pins {%s}]' % self.lock_status.first_stage_pin,
                # System reset request/cause between sys and the resetless clk50
                # input domain: only the catcher stage is exempt.
                *['set_false_path -to [get_pins {%s}]' % pin
                  for pin in self.crg.system_reset.first_stage_pins],
                # Asynchronous reset assertion into 2-FF synchronizers; their
                # synchronous release (D chain) remains timed.
                'set_false_path -through [get_nets {%s}]' % ' '.join(
                    vns.get_name(s) for s in self.async_reset_nets),
                *self.crg.pll.extra_constraints,
                *self.crg.hdmi_clock_constraints,
                *(self.ethernet_phy.constraints if self.ethernet_phy is not None else []),
                *(self.sfp.constraints if self.sfp is not None else []),
                *(self.crg.router_pll.constraints if self.crg.router_pll is not None else []),
                # SDK example/Flash defines the slave/input/pad clocks
                # separately. Bound them by the fastest source (AHB/APB sys)
                # rather than reusing its example's 50-MHz period. Only these
                # SDK mode clocks and sys are mutually exclusive; the rest of
                # our bus/DDR timing groups stay unchanged.
                'create_clock -name sdk_flash_slave_clk -period %g [get_nets {%s/u_RiscV_AE350_SOC/u_riscv_ae350_flash_top/u_gwspiflash/u_spi_spiif/spi_w_clk_slv_20}]'
                    % (1e9 / ae350_map.FABRIC_HZ, self.cpu.module),
                'create_clock -name sdk_flash_pad_clk -period %g [get_ports {boot_flash_clk}]'
                    % (1e9 / ae350_map.FABRIC_HZ),
                'set_clock_groups -exclusive -group [get_clocks {sdk_flash_slave_clk}] '
                '-group [get_clocks {sdk_flash_pad_clk}] -group [get_clocks {sys_clk}]',
                'create_clock -name ddr_ui_clk -period %.4f -waveform {0 %.4f} [get_pins {ddr3/gw3_top/u_ddr_phy_top/fclkdiv/CLKOUT}]'
                    % (4000.0 / (self.ddr_ck_hz / 1e6), 2000.0 / (self.ddr_ck_hz / 1e6)),
                'create_clock -name ddr_memory_clk -period %.4f -waveform {0 %.4f} [get_nets {ddr3_memory_clk}]'
                    % (1000.0 / (self.ddr_ck_hz / 1e6), 500.0 / (self.ddr_ck_hz / 1e6)),
                'create_clock -name ddr_clk_ref -period 20 -waveform {0 10} [get_nets {ddr3_clk_ref}]',
                'set_clock_groups -asynchronous '
                '-group [get_clocks {sys_clk}] -group [get_clocks {cpu_clk}] ' +
                ('-group [get_clocks {usb_clk}] ' if self.usb is not None else '') +
                ('-group [get_clocks {eth_tx_clk}] -group [get_clocks {eth_rx_clk}] '
                 if self.ethernet_phy is not None else '') +
                (('-group [get_clocks {%s}] ' % self.crg.hdmi_pll.clock_names) if self.crg.hdmi_pll is not None else '') +
                '-group [get_clocks {ddr_ui_clk}] -group [get_clocks {ddr_memory_clk}] '
                '-group [get_clocks {ddr_clk_ref}]' +
                (' -group [get_clocks {xgmii_clk xgmac_clk}] -group [get_clocks {rtr_clk}] -group [get_clocks {serdes0_tx_clk}] -group [get_clocks {serdes0_rx_clk}] -group [get_clocks {serdes1_tx_clk}] -group [get_clocks {serdes1_rx_clk}]'
                 if self.sfp is not None else ''),
                # The global top-100 list is dominated by ddr_ui_clk; keep the
                # APB/fabric domain's worst paths visible as well.
                *(['report_timing -setup -from_clock [get_clocks {eth_tx_clk}] '
                   '-to_clock [get_clocks {eth_tx_clk}] -max_paths 100 -max_common_paths 1']
                  if self.ethernet_phy is not None else []),
                'report_timing -setup -max_paths 1000 -max_common_paths 1',
                'report_timing -setup -from_clock [get_clocks {sys_clk}] '
                '-to_clock [get_clocks {sys_clk}] -max_paths 50 -max_common_paths 2',
                # One path per endpoint so wide buses do not hide the other
                # ddr_ui_clk logic families.
                'report_timing -setup -from_clock [get_clocks {ddr_ui_clk}] '
                '-to_clock [get_clocks {ddr_ui_clk}] -max_paths 800 -max_common_paths 1',
            ]
            with open(name, 'a') as f:
                f.write('\n' + '\n'.join(extra) + '\n')
            return name, ext

        toolchain.build_timing_constraints = build_timing_constraints
