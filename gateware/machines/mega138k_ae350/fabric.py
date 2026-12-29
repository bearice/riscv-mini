"""P3a fabric: SYSINFO, IRQ, DMA-service CSR, and one loopback data word.

The hard DMAC register block stays inside the macro at DMAC_BASE. This module
does not program it and does not claim that the DMAC can reach DDR or the
loopback. MUG1031 enables eight external DMA_REQ/ACK pairs and sixteen EXT_INT
inputs; it does not give the PLIC source number, so EXT_INT[0] is only the
fabric wire.

Loopback DATA is the aligned word at LOOPBACK_DATA. A write pushes and a read
pops. Any other size, address, or a push/pop that the FIFO cannot accept
returns a two-cycle ERROR and does not change the queue. The beat itself is
the AHB data phase. HWDATA is sampled there, not in the address phase: a real
master still drives the previous beat's data while the new address is accepted.

DMA_REQ[0] asks for one push and DMA_REQ[1] asks for one pop. Each request
stays high until its DMA_ACK is high, then stays low until that ACK has fallen,
and rises again only when another beat fits. ACK is counted on its rising edge
and does not move data. The hard macro launches that edge on its own clock, so
a fabric-edge sample can miss it. ack_catch holds the edge until the next
fabric clock. The retained level is synchronized before edge counting; the
raw ACK fast path is used only to withdraw REQ promptly.
"""
from functools import reduce
from operator import or_

from migen import *
from migen.fhdl.specials import Special, SPECIAL_INPUT, SPECIAL_OUTPUT
from migen.genlib.cdc import MultiReg
from litex.gen import LiteXModule
from litex.soc.interconnect.ahb import AHBInterface

from gateware.machines.mega138k_ae350.interconnect import ErrorSlave, MemInterconnect
from gateware.machines.mega138k_ae350 import address_map as amap
from gateware.machines.mega138k_ae350.peripherals.board_io import FabricBoard
from gateware.machines.mega138k_ae350.peripherals.board_sense import BoardSense
from gateware.machines.mega138k_ae350.peripherals.sysctl import SysCtl
from gateware.machines.mega138k_ae350.peripherals.audio import FabricAudio
from gateware.machines.mega138k_ae350.flash_apb import FlashRegisterAdapter
from gateware.machines.mega138k_ae350.peripherals.qspi import UserQSPI
from gateware.machines.mega138k_ae350.peripherals.ethernet import EthernetManagement


def _onehot(off, offsets):
    return reduce(or_, (off == item for item in offsets))


class _AckCatchSim(Module):
    """Simulation stand-in: a full clock of ack is already visible to the sampler."""

    def __init__(self, ack, caught):
        self.sync += caught.eq(ack)


class AckCatch(Special):
    """Hold an asynchronous ack edge until the next fabric clock."""

    def __init__(self, ack, caught):
        Special.__init__(self)
        self.ack = wrap(ack)
        self.caught = wrap(caught)

    def iter_expressions(self):
        yield self, "ack", SPECIAL_INPUT
        yield self, "caught", SPECIAL_OUTPUT

    @staticmethod
    def lower(dr):
        return _AckCatchSim(dr.ack, dr.caught)


class _GowinAckCatch(Module):
    def __init__(self, ack, caught):
        # D is 0, so the flop falls on the fabric clock once PRESET is released.
        # PRESET is level-sensitive and catches a pulse that misses that clock.
        self.specials += Instance("DFFP",
            i_CLK=ClockSignal(), i_D=0, i_PRESET=ack, o_Q=caught)


class GowinAckCatch:
    @staticmethod
    def lower(dr):
        return _GowinAckCatch(dr.ack, dr.caught)


class LoopbackFifo(LiteXModule):
    def __init__(self, bus, depth):
        if depth < 2:
            raise ValueError('loopback FIFO depth must be at least 2')
        self.bus = bus
        self.clear = Signal()
        self.clear_overflow = Signal()
        self.clear_underflow = Signal()
        self.req_enable = Signal()
        self.level = Signal(max=depth + 1)
        self.empty = Signal()
        self.full = Signal()
        self.overflow = Signal()
        self.underflow = Signal()
        self.irq_set = Signal()
        self.req_tx = Signal()
        self.req_rx = Signal()
        self.ack_tx = Signal()
        self.ack_rx = Signal()
        slots = Array(Signal(32) for _ in range(depth))
        head = Signal(max=depth)
        tail = Signal(max=depth)
        count = Signal(max=depth + 1)
        tx_hold = Signal()
        rx_hold = Signal()
        rdata_q = Signal(32)
        write_q = Signal()
        bad = Signal()
        self.comb += [
            self.level.eq(count),
            self.empty.eq(count == 0),
            self.full.eq(count == depth),
            self.req_tx.eq(self.req_enable & (count != depth) & ~self.clear & ~tx_hold & ~self.ack_tx),
            self.req_rx.eq(self.req_enable & (count != 0) & ~self.clear & ~rx_hold & ~self.ack_rx),
        ]
        fsm = FSM(reset_state='IDLE')
        self.submodules.fsm = fsm
        capture = [
            NextValue(write_q, bus.write),
            NextValue(bad, (bus.size != 2) | (bus.addr[:2] != 0) | (bus.addr != amap.LOOPBACK_DATA)),
            NextState('WORK')]
        fsm.act('IDLE', bus.readyout.eq(1), If(bus.trans[1], *capture))
        rejected = Signal()
        # Keep this net. The APB error decode is a separate cone; if synthesis
        # folds the two together, EXTS_HRESP picks up the APB comparator.
        rejected.attr.add(("syn_keep", 1))
        self.comb += rejected.eq(bad | (write_q & self.full) | (~write_q & self.empty) | self.clear)
        # resp stays at the state register. Driving it from `rejected` in this
        # wait cycle pulls the comparator onto EXTS_HRESP, and that route
        # misses the 80 MHz setup by a fraction of a nanosecond.
        fsm.act('WORK', bus.readyout.eq(0),
            If(rejected, NextState('ERR')).Else(NextState('DONE')))
        fsm.act('ERR', bus.readyout.eq(1), bus.resp.eq(1),
            If(bus.trans[1], *capture).Else(NextState('IDLE')))
        fsm.act('DONE', bus.readyout.eq(1), bus.rdata.eq(rdata_q),
            If(bus.trans[1], *capture).Else(NextState('IDLE')))
        push = fsm.ongoing('WORK') & write_q & ~rejected
        pop = fsm.ongoing('WORK') & ~write_q & ~rejected
        overflow_ev = fsm.ongoing('WORK') & write_q & ~bad & self.full & ~self.clear
        underflow_ev = fsm.ongoing('WORK') & ~write_q & ~bad & self.empty & ~self.clear
        self.sync += [
            self.irq_set.eq(0),
            If(self.clear,
                head.eq(0), tail.eq(0), count.eq(0),
                tx_hold.eq(0), rx_hold.eq(0),
                self.overflow.eq(0), self.underflow.eq(0),
            ).Else(
                tx_hold.eq(self.ack_tx),
                rx_hold.eq(self.ack_rx),
                If(push,
                    slots[tail].eq(bus.wdata),
                    tail.eq(Mux(tail == depth - 1, 0, tail + 1)),
                    count.eq(count + 1),
                    self.irq_set.eq(1),
                ).Elif(pop,
                    rdata_q.eq(slots[head]),
                    head.eq(Mux(head == depth - 1, 0, head + 1)),
                    count.eq(count - 1),
                ),
                If(overflow_ev, self.overflow.eq(1)).Elif(self.clear_overflow, self.overflow.eq(0)),
                If(underflow_ev, self.underflow.eq(1)).Elif(self.clear_underflow, self.underflow.eq(0)),
            ),
        ]


class AE350Fabric(LiteXModule):
    """Extended AHB decode plus the platform APB pages owned by P3a."""

    def __init__(self, cpu, diagnostics, io, layout, video=None, sd=None, flash=None, usb=None, ethernet=None, sfp=None, gfx2d=None,
                 router=None, with_audio=True, with_ws2812=True):
        amap = layout
        self.ethernet_management = EthernetManagement(amap.FABRIC_HZ) if ethernet is not None else None
        self.qspi = UserQSPI(amap.FABRIC_HZ, amap.USER_FLASH_BYTES)
        self.video = video
        self.gfx2d = gfx2d
        fifo_bus = AHBInterface(data_width=32, address_width=32)
        err_bus = AHBInterface(data_width=32, address_width=32)
        self.fifo = LoopbackFifo(fifo_bus, amap.LOOPBACK_DEPTH)
        self.audio = FabricAudio(clock_hz=amap.FABRIC_HZ) if with_audio else None
        self.flash = FlashRegisterAdapter(flash) if flash is not None else None
        self.err = ErrorSlave(err_bus)
        if sd is not None:
            for bit,ack in ((amap.SD_TX_REQ,sd.tx_ack),(amap.SD_RX_REQ,sd.rx_ack)):
                caught=Signal()
                self.specials += AckCatch(cpu.dma_ack[bit],caught)
                self.comb += ack.eq(caught | cpu.dma_ack[bit])
        # HSEL is the macro's decode of the 128MiB extended-AHB window.
        sd_slaves = [] if sd is None else [(amap.SD_TX_DATA,4,sd.tx_bus),(amap.SD_RX_DATA,4,sd.rx_bus)]
        audio_slaves = [] if self.audio is None else [(amap.AUDIO_DATA, 0x10000, self.audio.tx_bus), (amap.MIC_DATA, 0x10000, self.audio.rx_bus)]
        self.ic = MemInterconnect(cpu.ahb_exts, [
            *sd_slaves,
            *audio_slaves,
            (amap.LOOPBACK_DATA, 4, fifo_bus),
            (0, 1 << 32, err_bus),
        ], require_sel=True, registered=True, registered_response=True)
        self.irq_enable = Signal()
        self.irq_pending = Signal()
        self.req_enable = Signal()
        ack_q = Signal(8)
        self.ack_tx = Signal(16)
        self.ack_rx = Signal(16)
        catch_tx = Signal()
        catch_rx = Signal()
        counted_tx = Signal()
        counted_rx = Signal()
        # Keep the asynchronous fast path for withdrawing REQ, but never
        # sample raw ACK in the edge counter. The preset catcher retains a
        # short pulse; synchronize that retained level before edge detection.
        self.specials += [MultiReg(catch_tx, counted_tx), MultiReg(catch_rx, counted_rx)]
        level_tx = Signal()
        level_rx = Signal()
        self.specials += [
            AckCatch(cpu.dma_ack[0], catch_tx),
            AckCatch(cpu.dma_ack[1], catch_rx),
        ]
        if self.audio is not None:
            for bit, signal in ((amap.AUDIO_REQ, self.audio.tx_ack), (amap.MIC_REQ, self.audio.rx_ack)):
                caught = Signal()
                self.specials += AckCatch(cpu.dma_ack[bit], caught)
                self.comb += signal.eq(caught | cpu.dma_ack[bit])
        self.board = FabricBoard(io, clock_hz=io.machine.clocks.sys, with_ws2812=with_ws2812)
        self.sense = BoardSense(clock_hz=io.machine.clocks.sys)
        self.sysctl = SysCtl(clock_hz=io.machine.clocks.sys)
        wait = Signal()
        phase = Signal()
        addr_q = Signal(32)
        addr_q.attr.update({("syn_preserve", 1), ("syn_maxfan", 8)})
        wdata_q = Signal(32)
        write_q = Signal()
        strb_q = Signal(4)
        read_data_reg = Signal(32)
        error_reg = Signal()
        off = Signal(12)
        commit = Signal()
        far_wait = Signal(2)
        # Decode a local address copy at each APB endpoint.
        device_offsets = {}
        for device in ('audio', 'board', 'sense', 'sysctl', 'flash', 'video', 'sd', 'usb'):
            local = Signal(12, reset_less=True, name=device + '_local_apb_offset')
            local.attr.update({('syn_preserve', 1), ('syn_maxfan', 8)})
            self.sync += If(cpu.apb_select & ~cpu.apb_enable,
                            local.eq(cpu.apb_addr[:12]))
            device_offsets[device] = local
        self.comb += [
            cpu.apb_ready.eq(~wait),
            off.eq(addr_q[:12]),
            # One access stage admits the captured command before its single
            # commit edge. SD/Flash retain ownership until native completion.
            commit.eq(phase & wait & (far_wait == 0)),
            self.fifo.req_enable.eq(self.req_enable),
            # The pulse catcher must gate REQ as well as the counter. Otherwise
            # two CPU-clock ACK pulses can merge before the next fabric edge.
            self.fifo.ack_tx.eq(level_tx),
            self.fifo.ack_rx.eq(level_rx),
            cpu.dma_req.eq(Cat(self.fifo.req_tx, self.fifo.req_rx,
                              self.audio.tx_req if self.audio is not None else 0,
                              self.audio.rx_req if self.audio is not None else 0,
                              sd.tx_req if sd is not None else 0, sd.rx_req if sd is not None else 0, Constant(0, 2))),
            cpu.interrupt.eq(Cat(self.irq_pending & self.irq_enable, Constant(0, 1),
                                 self.audio.tx_irq if self.audio is not None else 0,
                                 self.audio.rx_irq if self.audio is not None else 0,
                                 getattr(usb, 'irq', 0), Constant(0, 2),
                                 self.board.irq, video.irq if video is not None else 0, ethernet.irq if ethernet is not None else 0,
                                 gfx2d.irq if gfx2d is not None else 0,
                                 router.irq if router is not None else 0, Constant(0, 4))),
            self.board.off.eq(device_offsets['board']),
            self.board.write.eq(write_q),
            self.board.wdata.eq(wdata_q),
            self.sense.off.eq(device_offsets['sense']),
            self.sense.write.eq(write_q),
            self.sense.wdata.eq(wdata_q),
            self.sysctl.off.eq(device_offsets['sysctl']),
            self.sysctl.write.eq(write_q),
            self.sysctl.wdata.eq(wdata_q),
            level_tx.eq(catch_tx | cpu.dma_ack[0]),
            level_rx.eq(catch_rx | cpu.dma_ack[1]),
        ]
        if self.audio is not None:
            self.comb += [
                self.audio.off.eq(device_offsets['audio']),
                self.audio.write.eq(write_q),
                self.audio.wdata.eq(wdata_q),
                self.audio.commit.eq(commit),
            ]
        sysinfo,irq,ddr,dma,ws,board,sense,sysctl,audio,mic,sd_page,video_page,gfx2d_page = [Signal() for _ in range(13)]
        self.comb += [
            signal.eq(addr_q[12:] == (base >> 12)) for signal,base in (
                (sysinfo,amap.SYSINFO_BASE),(irq,amap.IRQ_BASE),(ddr,amap.DDR_CSR_BASE),
                (dma,amap.DMA_SVC_BASE),(ws,amap.WS2812_BASE),(board,amap.IO_BASE),
                (sense,amap.SENSE_BASE),(sysctl,amap.SYSCTL_BASE),(audio,amap.AUDIO_BASE),(mic,amap.MIC_BASE),
                (sd_page,amap.SD_BASE),(video_page,amap.VIDEO_BASE),(gfx2d_page,amap.GFX2D_BASE))]
        gfx2d_ok = gfx2d.ok if gfx2d is not None else 0
        gfx2d_rdata = gfx2d.rdata if gfx2d is not None else 0
        qspi_page = Signal()
        addr_q.attr.add(("syn_maxfan", 16))
        self.comb += qspi_page.eq(addr_q[12:] == (amap.SPI_BASE >> 12))
        sd_ok = sd.ok if sd is not None else 0
        sd_rdata = sd.rdata if sd is not None else 0
        video_ok = video.ok if video is not None else 0
        video_rdata = video.rdata if video is not None else 0
        legal = Signal()
        self.comb += legal.eq((addr_q[:2] == 0) & (~write_q | (strb_q == 0xf)))
        # Far endpoints (router, SFP, Ethernet) sit across the die from the AE350
        # macro, too far for one cycle. Their command is relayed in two register
        # hops: the APB pins are captured on the addr_q edge (hop 1, next to the
        # macro) and copied again every cycle (hop 2, placed beside the device).
        # Each device also gets a local, registered copy of the commit pulse, one
        # cycle after the fabric commit: hop 2 then has a full cycle in which the
        # device can register an admit from it before commit (go = commit & admit).
        # Its read data / ok are registered beside it and sampled on that same
        # commit edge, before any read side effect lands; far accesses complete
        # FAR_WAIT cycles after the fabric commit.
        # Each far device also gets its own wdata copy at hop 2 (see private_cmd).
        FAR_WAIT = 3   # + 1 for the router's registered two-level read mux
        legal_raw = (cpu.apb_addr[:2] == 0) & (~cpu.apb_write | (cpu.apb_strb == 0xf))

        def private_cmd(name, base):
            hop1 = {
                'off': Signal(12, reset_less=True, name=name + '_apb_poff'),
                'write': Signal(reset_less=True, name=name + '_apb_pwrite'),
                'sel': Signal(name=name + '_apb_psel'),
            }
            cmd = {
                'off': Signal(12, reset_less=True, name=name + '_apb_roff'),
                'write': Signal(reset_less=True, name=name + '_apb_rwrite'),
                'sel': Signal(name=name + '_apb_rsel'),
                'commit': Signal(name=name + '_apb_rcommit'),
            }
            for sig in list(hop1.values()) + list(cmd.values()):
                sig.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
            # hop1 sel drops on the fabric commit, so the device sees `selected` for
            # exactly two cycles: the cycle its ok is sampled (the fabric commit
            # cycle) and its own commit cycle. A device can therefore tell when a
            # transaction is in flight, e.g. to hold its DMA FSM off around a reset.
            self.sync += [
                If(cpu.apb_select & ~cpu.apb_enable,
                    hop1['off'].eq(cpu.apb_addr[:12]),
                    hop1['write'].eq(cpu.apb_write),
                    hop1['sel'].eq(legal_raw & (cpu.apb_addr[12:] == (base >> 12))),
                ).Elif(commit,
                    hop1['sel'].eq(0),
                ),
                cmd['off'].eq(hop1['off']),
                cmd['write'].eq(hop1['write']),
                cmd['sel'].eq(hop1['sel']),
                cmd['commit'].eq(commit),
            ]
            # wdata_q is captured on the same edge as hop 1, so a per-device copy
            # made every cycle stays aligned with cmd['off']. Some devices check
            # write data in their registered ok, so the shared wdata_q must not
            # reach across the die to them.
            cmd['wdata'] = Signal(32, reset_less=True, name=name + '_apb_rwdata')
            cmd['wdata'].attr.update({('syn_keep', 1), ('syn_preserve', 1)})
            self.sync += cmd['wdata'].eq(wdata_q)
            return cmd

        def far_read(name, ok, rdata, cmd):
            # ok is frozen on the device's commit edge, so the response reports the
            # sample from the cycle BEFORE the device commit: the same sample the
            # devices admit a write on (registered admit / ok_q, see EthernetDMA).
            # A state-dependent ok (ring indices, busy) that changes on that edge
            # can then neither commit with PSLVERR nor skip with success.
            ok_q = Signal(name=name + '_apb_ok_q')
            ok_hold = Signal(name=name + '_apb_ok_hold')
            rdata_q = Signal(32, reset_less=True, name=name + '_apb_rdata_q')
            for sig in (ok_q, rdata_q):
                sig.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
            self.sync += [
                If(~cmd['commit'] & ~ok_hold, ok_q.eq(ok)),
                If(cpu.apb_select & ~cpu.apb_enable, ok_hold.eq(0))
                .Elif(cmd['commit'], ok_hold.eq(1)),
                rdata_q.eq(rdata),
            ]
            return ok_q, rdata_q
        eth_page = Signal()
        self.comb += eth_page.eq(addr_q[12:] == (amap.ETH_BASE >> 12))
        # Without the management port the page stays decoded and reads as zero,
        # so firmware's identity probe fails cleanly instead of faulting.
        eth_ok, eth_data = 1, 0
        if ethernet is not None:
            eth = self.ethernet_management
            eth_cmd = private_cmd('eth_mgmt', amap.ETH_BASE)
            self.comb += [
                eth.off.eq(eth_cmd['off']),eth.wdata.eq(eth_cmd['wdata']),eth.write.eq(eth_cmd['write']),
                eth.selected.eq(eth_cmd['sel'] & (eth_cmd['off']<0x10)),eth.commit.eq(eth_cmd['commit'])]
            eth_ok, eth_data = far_read('eth_mgmt', eth.ok, Mux(eth_cmd['off'] < 0x10, eth.rdata, 0), eth_cmd)
            ethdma_cmd = private_cmd('eth_dma', amap.ETH_BASE)
            self.comb += [ethernet.off.eq(ethdma_cmd['off']),ethernet.wdata.eq(ethdma_cmd['wdata']),
                ethernet.write.eq(ethdma_cmd['write']),
                ethernet.selected.eq(ethdma_cmd['sel'] & (ethdma_cmd['off']>=0x10)),
                ethernet.commit.eq(ethdma_cmd['commit'])]
            ethdma_ok, ethdma_data = far_read('eth_dma', ethernet.ok,
                                              Mux(ethdma_cmd['off'] >= 0x10, ethernet.rdata, 0), ethdma_cmd)
            eth_ok = eth_ok | ethdma_ok
            eth_data = eth_data | ethdma_data
        sfp_page = Signal()
        self.comb += sfp_page.eq(addr_q[12:] == (amap.SFP_BASE >> 12))
        if sfp is not None:
            sfp_cmd = private_cmd('sfp', amap.SFP_BASE)
            self.comb += [
                sfp.off.eq(sfp_cmd['off']), sfp.wdata.eq(sfp_cmd['wdata']), sfp.write.eq(sfp_cmd['write']),
                sfp.selected.eq(sfp_cmd['sel']), sfp.commit.eq(sfp_cmd['commit']),
            ]
            sfp_ok, sfp_data = far_read('sfp', sfp.ok, sfp.rdata, sfp_cmd)
        else:
            sfp_ok, sfp_data = 0, 0
        router_page = Signal()
        self.comb += router_page.eq(addr_q[12:] == (amap.ROUTER_BASE >> 12))
        if router is not None:
            router_cmd = private_cmd('router', amap.ROUTER_BASE)
            self.comb += [
                router.off.eq(router_cmd['off']), router.wdata.eq(router_cmd['wdata']),
                router.write.eq(router_cmd['write']),
                router.selected.eq(router_cmd['sel']), router.commit.eq(router_cmd['commit']),
            ]
            router_ok, router_data = far_read('router', router.ok, router.rdata, router_cmd)
        else:
            router_ok, router_data = 0, 0
        far_page = Signal()
        self.comb += far_page.eq((eth_page if ethernet is not None else 0) | (sfp_page if sfp is not None else 0)
                                 | (router_page if router is not None else 0))
        # Without USB its page is unmapped like any other: read 0, slave error.
        usb_page = Signal()
        if usb is not None:
            self.comb += usb_page.eq(addr_q[12:] == (amap.USB_BASE >> 12))
        if usb is not None:
            self.comb += [usb.off.eq(device_offsets['usb']), usb.wdata.eq(wdata_q), usb.write.eq(write_q),
                          usb.selected.eq(legal & usb_page), usb.commit.eq(commit)]
        usb_done = usb.complete if usb is not None else 1
        flash_page = Signal()
        self.comb += flash_page.eq(addr_q[12:] == (amap.FLASH_CTRL_BASE >> 12))
        flash_done = self.flash.complete if self.flash is not None else 1
        flash_data = self.flash.rdata if self.flash is not None else 0
        flash_error = self.flash.error if self.flash is not None else 1
        if self.flash is not None:
            self.comb += [self.flash.off.eq(device_offsets['flash']),self.flash.wdata.eq(wdata_q),self.flash.write.eq(write_q),
                          self.flash.selected.eq(legal & flash_page),self.flash.commit.eq(commit)]
        # Device entries are contiguous 32-byte records. Decode the record
        # index rather than OR-ing every individual address into error_q.
        records = (amap.LOOPBACK_EP, amap.DMAC_EP, amap.WS2812_EP, amap.IO_EP, amap.SENSE_EP, amap.AUDIO_EP,
                   amap.MIC_EP, amap.VIDEO_EP, amap.SD_EP, amap.SPI_EP, amap.I2C_EP, amap.GFX2D_EP)
        count_off = amap.SYSINFO_DEVICE_COUNT_ADDR - amap.SYSINFO_BASE
        stride_off = amap.SYSINFO_DEVICE_STRIDE_ADDR - amap.SYSINFO_BASE
        table_off = amap.SYSINFO_DEVICES_ADDR - amap.SYSINFO_BASE
        stride = amap.SYSINFO_DEVICE_BYTES
        assert len(records) == amap.DEVICE_COUNT and stride == 1 << 5 and table_off % stride == 0
        sys_ro = (_onehot(off,(0,4,8,0xc,0x10,0x14,count_off,stride_off)) |
                  ((off[5:]>=table_off//stride) & (off[5:]<table_off//stride+amap.DEVICE_COUNT)))
        irq_ro = _onehot(off, (0x00, 0x04, 0x08, 0x10, 0x20))
        dma_ro = _onehot(off, (0x00, 0x04, 0x08, 0x20, 0x24, 0x28, 0x2c))
        status = Cat(self.fifo.empty, self.fifo.full, self.fifo.overflow, self.fifo.underflow)
        sys_data, irq_data, dma_data, ddr_data = (Signal(32) for _ in range(4))
        # The DDR diagnostic words sit with their clock-crossing registers,
        # away from the fabric. A private copy of the offset captured with
        # addr_q lets their read mux start beside them.
        diag_off = Signal(12)
        diag_off.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
        self.sync += If(cpu.apb_select & ~cpu.apb_enable, diag_off.eq(cpu.apb_addr[:12]))
        if gfx2d is not None:
            gfx2d_off = Signal(12, name="gfx2d_apb_off")
            gfx2d_off.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
            self.sync += If(cpu.apb_select & ~cpu.apb_enable, gfx2d_off.eq(cpu.apb_addr[:12]))
        self.comb += [
            sys_data.eq(0), irq_data.eq(0), dma_data.eq(0), ddr_data.eq(0),
            Case(off, {
                0: sys_data.eq(amap.SYSINFO_ID), 4: sys_data.eq(amap.ABI_VERSION),
                8: sys_data.eq(amap.SYSINFO_CAP), count_off: sys_data.eq(amap.DEVICE_COUNT),
                0xc: sys_data.eq(amap.BOOT_CONTRACT_VERSION),
                0x10: sys_data.eq(amap.FABRIC_HZ),
                0x14: sys_data.eq(amap.image_abi()),
                stride_off: sys_data.eq(stride),
                **{table_off+stride*r+4*i: sys_data.eq(v) for r,record in enumerate(records) for i,v in enumerate(record)},
            }),
            Case(off, {
                0: irq_data.eq(amap.IRQ_ID),4: irq_data.eq(amap.ABI_VERSION),
                8: irq_data.eq(amap.CAP_EXT_IRQ),0x10: irq_data.eq(Cat(self.irq_pending, Constant(0, 13), getattr(usb, 'irq', 0))),
                0x14: irq_data.eq(self.irq_pending),0x18: irq_data.eq(self.irq_enable),
                0x20: irq_data.eq(1),
            }),
            Case(diag_off, {offset: ddr_data.eq(value) for offset,value in diagnostics.items()}),
            Case(off, {
                0: dma_data.eq(amap.DMA_SVC_ID),4: dma_data.eq(amap.ABI_VERSION),
                8: dma_data.eq(amap.DMA_SVC_CAP),0x0c: dma_data.eq(self.req_enable<<1),
                0x10: dma_data.eq(status),0x20: dma_data.eq(self.fifo.level),
                0x24: dma_data.eq(amap.LOOPBACK_DEPTH),0x28: dma_data.eq(amap.REQ_MAP),
                0x2c: dma_data.eq(Cat(self.ack_tx,self.ack_rx)),
            }),
        ]
        # Pages are disjoint. A balanced OR avoids the old priority chain
        # through every device before the registered APB response.
        pages = [
            (legal & eth_page & eth_ok, eth_data),
            (legal & sfp_page & sfp_ok, sfp_data),
            (legal & router_page & router_ok, router_data),
            (legal & qspi_page & self.qspi.ok, self.qspi.rdata),
            (legal & sd_page & sd_ok,sd_rdata),
            (legal & sysinfo & ~write_q & sys_ro,sys_data),
            (legal & audio & (self.audio.tx_ok if self.audio is not None else 0), self.audio.tx_rdata if self.audio is not None else 0),
            (legal & mic & (self.audio.rx_ok if self.audio is not None else 0), self.audio.rx_rdata if self.audio is not None else 0),
            (legal & video_page & video_ok,video_rdata),
            (legal & gfx2d_page & gfx2d_ok,gfx2d_rdata),
            (legal & sense & self.sense.ok,self.sense.rdata),
            (legal & sysctl & self.sysctl.ok,self.sysctl.rdata),
            (legal & ws & self.board.ws_ok,self.board.ws_rdata),
            (legal & board & self.board.io_ok,self.board.io_rdata),
            (legal & irq & ((~write_q & (irq_ro | (off==0x14) | (off==0x18))) |
                (write_q & (off==0x14)) | (write_q & (off==0x18) & (wdata_q[1:]==0))),irq_data),
            (legal & ddr & ~write_q,ddr_data),
            (legal & dma & ((~write_q & (dma_ro | (off==0x0c) | (off==0x10))) |
                (write_q & (off==0x0c) & (wdata_q[2:]==0)) |
                (write_q & (off==0x10) & ((wdata_q & ~0xc)==0))),dma_data),
        ]
        # At 50MHz decode the captured transaction directly. Only the final
        # APB response is registered; slow SD/Flash pages retain ownership.
        # For read_data, gate each device read by page and legality.
        # Excluding write qualification and wdata checks cuts LUT levels
        # and eliminates the cross-device wdata_q -> read_data_reg path.
        read_pages = [
            (legal & ~write_q & page_sel, val)
            for page_sel, val in [
                (eth_page, eth_data),
                (sfp_page, sfp_data),
                (router_page, router_data),
                (qspi_page, self.qspi.rdata),
                (sd_page, sd_rdata),
                (sysinfo, sys_data),
                (audio, self.audio.tx_rdata if self.audio is not None else 0),
                (mic, self.audio.rx_rdata if self.audio is not None else 0),
                (video_page, video_rdata),
                (gfx2d_page, gfx2d_rdata),
                (sense, self.sense.rdata),
                (sysctl, self.sysctl.rdata),
                (ws, self.board.ws_rdata),
                (board, self.board.io_rdata),
                (irq, irq_data),
                (ddr, ddr_data),
                (dma, dma_data),
            ]
        ]
        # Each gated page read is registered beside its device; the OR across
        # the chip runs in the completion cycle instead of after the decode.
        # Page validity is registered per page the same way, so a device's
        # offset decode does not also cross the chip into one error flop.
        read_regs = [Signal(32, reset_less=True) for _ in read_pages]
        valid_regs = [Signal(reset_less=True) for _ in pages]
        self.comb += [
            read_data_reg.eq(reduce(or_, read_regs)),
            error_reg.eq(~reduce(or_, valid_regs)),
        ]
        # Address and write data are held throughout an APB access. Capture
        # page results continuously so APB_PENABLE does not drive their CE pins.
        self.sync += [
            *[r.eq(Mux(v, val, 0)) for r, (v, val) in zip(read_regs, read_pages)],
            *[r.eq(v) for r, (v, _) in zip(valid_regs, pages)],
        ]
        control_q,sticky_q,w1c_q,irq_enable_q=(Signal() for _ in range(4))
        self.sync += [
            control_q.eq(legal & dma & (off==0x0c) & write_q & (wdata_q[2:]==0)),
            sticky_q.eq(legal & dma & (off==0x10) & write_q & ((wdata_q & ~0xc)==0)),
            w1c_q.eq(legal & irq & (off==0x14) & write_q & wdata_q[0]),
            irq_enable_q.eq(legal & irq & (off==0x18) & write_q & (wdata_q[1:]==0)),
        ]
        control,sticky,w1c=commit & control_q,commit & sticky_q,commit & w1c_q
        self.comb += [
            self.fifo.clear.eq(control & wdata_q[0]),
            self.fifo.clear_overflow.eq(sticky & wdata_q[2]),
            self.fifo.clear_underflow.eq(sticky & wdata_q[3]),
            self.board.ws_selected.eq(legal & ws),
            self.board.io_selected.eq(legal & board),
            self.board.commit.eq(commit),
            self.sense.selected.eq(legal & sense),
            self.sense.commit.eq(commit),
            self.sysctl.selected.eq(legal & sysctl),
            self.sysctl.commit.eq(commit),
        ]
        if self.audio is not None:
            self.comb += [
                self.audio.tx_selected.eq(legal & audio),
                self.audio.rx_selected.eq(legal & mic),
            ]
        qspi_off = Signal(12, name="qspi_apb_off")
        qspi_off.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
        self.sync += If(cpu.apb_select & ~cpu.apb_enable, qspi_off.eq(cpu.apb_addr[:12]))
        self.comb += [self.qspi.off.eq(qspi_off), self.qspi.write.eq(write_q),
                      self.qspi.wdata.eq(wdata_q), self.qspi.commit.eq(commit),
                      self.qspi.selected.eq(legal & qspi_page)]
        if sd is not None:
            self.comb += [sd.off.eq(device_offsets['sd']), sd.write.eq(write_q), sd.wdata.eq(wdata_q),
                          sd.commit.eq(commit), sd.selected.eq(legal & sd_page)]
        if video is not None:
            self.comb += [video.off.eq(device_offsets['video']), video.write.eq(write_q), video.wdata.eq(wdata_q),
                          video.commit.eq(commit), video.selected.eq(legal & video_page)]
        if gfx2d is not None:
            self.comb += [gfx2d.off.eq(gfx2d_off), gfx2d.write.eq(write_q), gfx2d.wdata.eq(wdata_q),
                          gfx2d.commit.eq(commit), gfx2d.selected.eq(legal & gfx2d_page)]
        # The APB response loads every cycle (no clock enable): the master samples
        # PRDATA/PSLVERR only in the cycle PREADY is high, which is the cycle after
        # the completion edge, so the value loaded on that edge is what it sees.
        # Without the completion decode as CE (it pulls in sd/flash/usb completion
        # from across the die), the response flops can stay beside the AE350 pins.
        self.sync += [
            cpu.apb_data.eq(Mux(sd_page & legal, sd.rdata if sd is not None else 0,
                Mux(flash_page & legal, flash_data,
                    Mux(usb_page & legal, usb.rdata if usb is not None else 0,
                        read_data_reg)))),
            cpu.apb_slverr.eq(Mux(sd_page & legal,
                                  sd.error if sd is not None else 1,
                Mux(flash_page & legal, flash_error,
                    Mux(usb_page & legal,
                        usb.error if usb is not None else 1, error_reg)))),
        ]
        self.sync += [
            If(~cpu.apb_select,
                wait.eq(0),
                phase.eq(0),
            ).Elif(~cpu.apb_enable,
                addr_q.eq(cpu.apb_addr),
                wdata_q.eq(cpu.apb_wdata),
                write_q.eq(cpu.apb_write),
                strb_q.eq(cpu.apb_strb),
                wait.eq(1),
                phase.eq(0),
                far_wait.eq(0),
            ).Elif(wait & ~phase,
                phase.eq(1),
            ).Elif(wait & legal & far_page & (far_wait != FAR_WAIT),
                far_wait.eq(far_wait + 1),
            ).Elif(wait & (~sd_page | ~legal |
                           (sd.complete if sd is not None else 1)) &
                    (~flash_page | ~legal | flash_done) &
                    (~usb_page | ~legal | usb_done),
                wait.eq(0),
                phase.eq(0),
                If(control, self.req_enable.eq(wdata_q[1])),
                If(commit & irq_enable_q,
                   self.irq_enable.eq(wdata_q[0])),
            ),
            If(self.fifo.clear,
                self.ack_tx.eq(0), self.ack_rx.eq(0),
            ).Else(
                If(counted_tx & ~ack_q[0], self.ack_tx.eq(self.ack_tx + 1)),
                If(counted_rx & ~ack_q[1], self.ack_rx.eq(self.ack_rx + 1)),
            ),
            ack_q[0].eq(counted_tx),
            ack_q[1].eq(counted_rx),
            If(self.fifo.clear, self.irq_pending.eq(0))
            .Elif(self.fifo.irq_set, self.irq_pending.eq(1))
            .Elif(w1c, self.irq_pending.eq(0)),
        ]
