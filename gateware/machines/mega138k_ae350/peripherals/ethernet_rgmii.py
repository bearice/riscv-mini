"""Gigabit GW5A RGMII PHY. RTL8211 must enable both internal 2ns delays.

IO timing models the PHY's delayed RX clock and delayed TX sampling clock.
The management plane provides the independent 25MHz reference and reset.
"""
from operator import and_, or_

from migen import *
from migen.genlib.resetsync import AsyncResetSynchronizer
from litex.gen import LiteXModule, Open
from litex.build.io import DDRInput, DDROutput
from litex.soc.interconnect import stream
from liteeth.common import eth_phy_description


class AE350EthTXPipe(stream.Buffer):
    pass


class AE350RGMIITX(LiteXModule):
    """RGMII TX with a register stage beside the output DDR cells; the MAC
    converter and gap muxes otherwise route straight across the die."""
    def __init__(self, pads):
        self.sink = sink = stream.Endpoint(eth_phy_description(8))
        tx_ctl = Signal()
        tx_data = Signal(8, reset_less=True)
        self.comb += sink.ready.eq(1)
        self.sync += [tx_ctl.eq(sink.valid), tx_data.eq(sink.data)]
        for i1, i2, pad in [(tx_ctl, tx_ctl, pads.tx_ctl)] + [
                (tx_data[i], tx_data[4+i], pads.tx_data[i]) for i in range(4)]:
            oddr = Signal()
            self.specials += [
                DDROutput(clk=ClockSignal('eth_tx'), i1=i1, i2=i2, o=oddr),
                Instance('IODELAY', p_DYN_DLY_EN='FALSE', p_ADAPT_EN='FALSE',
                    p_C_STATIC_DLY=0, i_SDTAP=0, i_DLYSTEP=Constant(0, 8), i_VALUE=0,
                    i_DI=oddr, o_DF=Open(), o_DO=pad),
            ]


class AE350RGMIIRX(LiteXModule):
    def __init__(self, pads, default_taps, delay_taps, delay_load):
        self.source = source = stream.Endpoint(eth_phy_description(8))
        self.rx_er_frame_pulse = Signal()
        self.comb += source.be.eq(1)
        rx_ctl_delayf = Signal()
        rx_ctl = Signal(2)
        rx_data_delayf = Signal(4)
        rx_data = Signal(8)
        self.specials += [
            Instance('IODELAY',
                p_DYN_DLY_EN='TRUE', p_ADAPT_EN='FALSE', p_C_STATIC_DLY=default_taps,
                i_SDTAP=0, i_DLYSTEP=delay_taps[0], i_VALUE=delay_load,
                i_DI=pads.rx_ctl, o_DF=Open(), o_DO=rx_ctl_delayf),
            DDRInput(clk=ClockSignal('eth_rx'), i=rx_ctl_delayf, o1=rx_ctl[0], o2=rx_ctl[1]),
        ]
        for i in range(4):
            self.specials += [
                Instance('IODELAY',
                    p_DYN_DLY_EN='TRUE', p_ADAPT_EN='FALSE', p_C_STATIC_DLY=default_taps,
                    i_SDTAP=0, i_DLYSTEP=delay_taps[i+1], i_VALUE=delay_load,
                    i_DI=pads.rx_data[i], o_DF=Open(), o_DO=rx_data_delayf[i]),
                DDRInput(clk=ClockSignal('eth_rx'), i=rx_data_delayf[i], o1=rx_data[i], o2=rx_data[i+4]),
            ]
        rx_ctl_q = Signal(2)
        rx_data_q = Signal(8, reset_less=True)
        rx_ctl_d = Signal()
        byte_rx_er = Signal()
        frame_rx_er = Signal()
        last = Signal()
        self.sync += [
            rx_ctl_q.eq(rx_ctl),
            rx_data_q.eq(rx_data),
            rx_ctl_d.eq(rx_ctl_q[0]),
            source.valid.eq(rx_ctl_q[0]),
            source.data.eq(rx_data_q),
            byte_rx_er.eq(rx_ctl_q[0] & ~rx_ctl_q[1]),
            If(~rx_ctl_q[0],
                frame_rx_er.eq(0),
            ).Elif(~rx_ctl_q[1],
                frame_rx_er.eq(1),
            ),
            self.rx_er_frame_pulse.eq(last & frame_rx_er),
        ]
        self.comb += [
            last.eq(~rx_ctl_q[0] & rx_ctl_d),
            source.last.eq(last),
            source.error.eq(Mux(last, frame_rx_er, byte_rx_er)),
        ]


class EthernetRGMII(LiteXModule):
    dw = 8
    tx_clk_freq = 125e6
    rx_clk_freq = 125e6
    max_rx_tap = 240
    def __init__(self, platform, pads, clkin, phy_reset_n, clock_hz, rx_delay_ps=0):
        if not 0<=rx_delay_ps<=3000 or rx_delay_ps%100:
            raise ValueError("RX alignment must be 0..3000 ps in 100 ps steps")
        if clock_hz != 125000000:
            raise ValueError('RGMII packet backend currently requires gigabit/125MHz')
        self.default_rx_taps = int(round(rx_delay_ps / 12.5))
        if not 0 <= self.default_rx_taps <= self.max_rx_tap:
            raise ValueError('RX static tap out of range')
        self.rx_delay_taps = [Signal(8, reset=self.default_rx_taps) for _ in range(5)]
        self.rx_delay_load = Signal()
        init_load = Signal(reset=1)
        self.sync += init_load.eq(0)
        iodelay_value = Signal()
        self.comb += iodelay_value.eq(init_load | self.rx_delay_load)
        self.cd_eth_tx=ClockDomain('eth_tx');self.cd_eth_rx=ClockDomain('eth_rx')
        locked=Signal()
        self.comb += self.cd_eth_rx.clk.eq(pads.rx_clk)
        params=dict(p_FCLKIN='50.0',p_IDIV_SEL=1,p_FBDIV_SEL=1,p_MDIV_SEL=20,
            p_ODIV0_SEL=8,p_CLKFB_SEL='INTERNAL',p_CLK4_IN_SEL=Constant(0,2),
            p_RESET_I_EN='FALSE',p_RESET_O_EN='FALSE',p_SSC_EN='FALSE',
            i_CLKIN=clkin,i_CLKFB=0,i_RESET=ResetSignal('sys'),i_PLLPWD=0,
            i_RESET_I=0,i_RESET_O=0,o_LOCK=locked,o_CLKOUT0=self.cd_eth_tx.clk)
        for name,width in dict(FBDSEL=6,IDSEL=6,MDSEL=7,MDSEL_FRAC=3,ODSEL0_FRAC=3,
            PSSEL=3,PSDIR=1,PSPULSE=1,SSCPOL=1,SSCON=1,SSCMDSEL=7,
            SSCMDSEL_FRAC=3,ICPSEL=6,LPFRES=3,LPFCAP=2).items():
            params['i_'+name]=Constant(0,width)
        for i in range(7):params.update({'p_CLKOUT%d_EN'%i:'TRUE' if i==0 else 'FALSE',
            'i_ENCLK%d'%i:1,'i_ODSEL%d'%i:Constant(0,7)})
        self.specials += Instance('PLL',name='ae350_eth_pll',**params)
        self.locked=locked
        self.rx_clock_events=Signal(32)
        from migen.genlib.cdc import MultiReg
        divider=Signal(8);sampled=Signal();previous=Signal()
        self.sync.eth_rx += divider.eq(divider+1)
        self.specials += MultiReg(divider[7],sampled,'sys')
        self.sync += [previous.eq(sampled),If(sampled!=previous,self.rx_clock_events.eq(self.rx_clock_events+1))]
        reset=ResetSignal('sys')|~locked|~phy_reset_n
        tx_rst_meta=Signal()
        self.specials += [
            Instance('DFFP',name='ae350_eth_tx_rst_ff0',i_D=0,i_PRESET=reset,i_CLK=self.cd_eth_tx.clk,o_Q=tx_rst_meta),
            Instance('DFFP',name='ae350_eth_tx_rst_ff1',i_D=tx_rst_meta,i_PRESET=reset,i_CLK=self.cd_eth_tx.clk,o_Q=self.cd_eth_tx.rst),
        ]
        self.specials += AsyncResetSynchronizer(self.cd_eth_rx,reset)
        self.tx=ClockDomainsRenamer('eth_tx')(AE350RGMIITX(pads))
        self.rx=ClockDomainsRenamer('eth_rx')(AE350RGMIIRX(pads,self.default_rx_taps,self.rx_delay_taps,iodelay_value))
        self.sink,self.source=self.tx.sink,self.rx.source
        from migen.genlib.cdc import PulseSynchronizer
        self.phy_rx_frames,self.phy_tx_frames,self.phy_rx_er_frames=Signal(32),Signal(32),Signal(32)
        self.rx_event=PulseSynchronizer('eth_rx','sys')
        self.tx_event=PulseSynchronizer('eth_tx','sys')
        self.rx_er_event=PulseSynchronizer('eth_rx','sys')
        self.comb += [self.rx_event.i.eq(self.source.valid & self.source.last),
                      self.tx_event.i.eq(self.sink.valid & self.sink.last),
                      self.rx_er_event.i.eq(self.rx.rx_er_frame_pulse)]
        self.sync += [If(self.rx_event.o,self.phy_rx_frames.eq(self.phy_rx_frames+1)),
                      If(self.tx_event.o,self.phy_tx_frames.eq(self.phy_tx_frames+1)),
                      If(self.rx_er_event.o,self.phy_rx_er_frames.eq(self.phy_rx_er_frames+1))]
        clock_out=Signal()
        self.specials += [DDROutput(clk=ClockSignal('eth_tx'),i1=1,i2=0,o=clock_out),
            Instance('IODELAY',p_DYN_DLY_EN='FALSE',p_ADAPT_EN='FALSE',p_C_STATIC_DLY=0,
                i_SDTAP=0,i_DLYSTEP=Constant(0,8),i_VALUE=0,i_DI=clock_out,o_DF=Open(),o_DO=pads.tx_clk)]
        platform.add_period_constraint(pads.rx_clk,8,name='eth_rx_clk')
        platform.add_generated_clock_constraint(self.cd_eth_tx.clk,clkin,
            divide_by=8,multiply_by=20,pin='ae350_eth_pll/CLKOUT0')
        tx_ports='[get_ports {ethernet_management_tx_data* ethernet_management_tx_ctl ethernet_management_tx_clk}]'
        rx_ports='[get_ports {ethernet_management_rx_data* ethernet_management_rx_ctl}]'
        self.constraints=[]
        for edge in ('',' -clock_fall -add_delay'):
            for mode,value in (('max',3),('min',1)):
                self.constraints.append('set_input_delay -clock eth_rx_clk -%s %d%s %s'%(mode,value,edge,rx_ports))
            # Select opposite output transition polarities on the two report
            # capture edges. Gowin otherwise merges them into one worst arc.
            # With max_delay32/min_delay-16, the selected paths retain the
            # original absolute [0,16]ns report bounds; the other transition
            # is relaxed only to make both polarities visible in the report.
            # Actual bus acceptance remains the mandatory routed skew gate.
            for mode in ('max','min'):
                for polarity in ('rise','fall'):
                    selected=(polarity=='rise') != bool(edge)
                    value=(16 if mode=='max' else -16) if selected else 0
                    self.constraints.append('set_output_delay -clock eth_tx_clk -%s %d -%s%s -add_delay %s'
                        %(mode,value,polarity,edge.replace(' -add_delay',''),tx_ports))
        # These reporting bounds expose actual clock/data output paths.
        # The mandatory post-route gate checks Table60's +/-0.5ns TX skew
        # and45..55% duty, not an ideal zero-insertion external clock.
        # RX multicycle exceptions (setup=1, hold=0) preserve the exact 4.0ns/0.0ns
        # DDR edge relationships while promoting all 5 RX lanes (both edges) into
        # Section 3.7 alongside TX under a single global report_exceptions pair.
        self.constraints += [
            'set_max_delay -from [get_clocks {eth_tx_clk}] -to '+tx_ports+' 32',
            'set_min_delay -from [get_clocks {eth_tx_clk}] -to '+tx_ports+' -16',
            'set_multicycle_path -from '+rx_ports+' -setup -end 1',
            'set_multicycle_path -from '+rx_ports+' -hold -end 0',
            'report_timing -setup -max_paths 100 -max_common_paths 4',
            'report_exceptions -setup -max_paths 256 -max_common_paths 16',
            'report_timing -hold -max_paths 100 -max_common_paths 4',
            'report_exceptions -hold -max_paths 256 -max_common_paths 16',
        ]


def _tree(nodes, op):
    """Balanced reduction of 1-bit expressions (a flat one becomes a carry chain)."""
    nodes = list(nodes)
    while len(nodes) > 1:
        nodes = [op(nodes[i], nodes[i + 1]) if i + 1 < len(nodes) else nodes[i]
                 for i in range(0, len(nodes), 2)]
    return nodes[0]


def _or_tree(nodes):
    return _tree(nodes, or_)


def _lut_or(module, terms, name):
    """OR of 1-bit terms, two per kept chunk (one LUT4 for two XOR pairs) under
    a balanced OR. GW5A synthesis maps a wide ``==``/``!=`` to a carry-chain
    comparator; the kept chunks stop it from forming one again."""
    chunks = []
    for i in range(0, len(terms), 2):
        chunk = Signal(name='%s%d' % (name, i // 2))
        chunk.attr.add(('syn_keep', 1))
        module.comb += chunk.eq(_or_tree(terms[i:i + 2]))
        chunks.append(chunk)
    return _or_tree(chunks)


def _differ(module, a, b, name):
    """``a != b`` without a carry chain (see _lut_or)."""
    return _lut_or(module, [a[i] ^ b[i] for i in range(len(a))], name)


def _increment(module, value, name):
    """``value + 1`` in LUTs: each carry ANDs kept 4-bit group ANDs (one LUT4
    each) with at most three low bits, two LUT levels up to 16 bits, no carry
    chain."""
    n = len(value)
    groups = []
    for i in range(0, n - 4, 4):
        group = Signal(name='%s_g%d' % (name, i // 4))
        group.attr.add(('syn_keep', 1))
        module.comb += group.eq(_tree([value[j] for j in range(i, i + 4)], and_))
        groups.append(group)
    bits = []
    for i in range(n):
        terms = groups[:i // 4] + [value[j] for j in range(i // 4 * 4, i)]
        bits.append((value[i] ^ _tree(terms, and_)) if terms else ~value[i])
    return Cat(*bits)


class AE350PacketDropFIFO(LiteXModule):
    """LiteEth ``PacketDropFIFO`` with the same cycle behaviour at every port.
    Every enable starts at a flop: ``full`` and ``unread`` are registered, the
    pointers keep registered +1 neighbours, and no ``==``/``!=``/``+`` forms a
    carry chain.

    Registered state and the value it always equals:
      full       wr_ptr == rd_lim
      unread     rd_ptr != commit_ptr
      *_ptr_p1   *_ptr + 1
      rd_lim     rd_ptr - out_valid + depth
    The read base rd_ptr - out_valid, rd_ptr, commit_ptr and wr_ptr stay in that
    order at most depth apart (writes stop at full, fetches at commit_ptr). So:
    a pop (it needs out_valid) moves rd_lim to rd_lim + 1 = rd_ptr + depth (the
    MSB flip), which wr_ptr, wr_ptr + 1 after a write and commit_ptr after a
    rewind cannot equal, so a pop clears ``full``; a fetch without a pop finds
    rd_lim already at rd_ptr + depth; and a commit leaves its last word, which
    commit_ptr now passes, unread.
    """
    def __init__(self, layout, payload_depth, param_depth=4):
        self.sink = sink = stream.Endpoint(layout)
        self.source = source = stream.Endpoint(layout)
        self.discard = Signal()   # Reject the current packet.
        self.drop = Signal()      # Pulsed per packet dropped.

        addr_bits = log2_int(payload_depth)
        assert payload_depth == 2**addr_bits, 'payload_depth must be a power of two'
        param_layout = sink.description.param_layout or [('dummy', 1)]
        self.param_fifo = param_fifo = stream.SyncFIFO(
            stream.EndpointDescription(param_layout=param_layout), param_depth)
        data_bits = len(sink.payload.raw_bits())
        mem = Memory(data_bits + 2, payload_depth)
        wr_port = mem.get_port(write_capable=True)
        rd_port = mem.get_port(has_re=True)
        self.specials += mem, wr_port, rd_port

        wr_ptr = Signal(addr_bits + 1)       # Next slot to write, uncommitted words included.
        wr_ptr_p1 = Signal(addr_bits + 1, reset=1)
        commit_ptr = Signal(addr_bits + 1)   # One past the last committed word.
        commit_ptr_p1 = Signal(addr_bits + 1, reset=1)
        rd_ptr = Signal(addr_bits + 1)       # Next word to fetch out of the memory.
        rd_ptr_p1 = Signal(addr_bits + 1, reset=1)
        rd_lim = Signal(addr_bits + 1, reset=payload_depth)
        out_valid = Signal()                 # rd_port.dat_r holds a fetched word.
        full = Signal()
        unread = Signal()                    # Committed words wait to be fetched.
        overflow = Signal()                  # This packet has already lost a word.
        invalid = Signal()                   # This packet has been explicitly discarded.
        accept = Signal()
        commit = Signal()
        fetch = Signal()
        pop = Signal()
        self.full = full
        self.comb += sink.ready.eq(1)

        # Write side.
        self.comb += [
            accept.eq(sink.valid & ~overflow & ~full),
            wr_port.adr.eq(wr_ptr[:addr_bits]),
            wr_port.dat_w.eq(Cat(sink.payload.raw_bits(), sink.first, sink.last)),
            wr_port.we.eq(accept),
            commit.eq(accept & sink.last & ~invalid & ~self.discard & param_fifo.sink.ready),
            sink.connect(param_fifo.sink, keep=set([e[0] for e in param_layout])),
            param_fifo.sink.valid.eq(commit),
            param_fifo.sink.last.eq(1),
            # == sink.valid & sink.last & ~commit, flat rather than behind commit
            self.drop.eq(sink.valid & sink.last &
                         (overflow | full | invalid | self.discard | ~param_fifo.sink.ready)),
        ]
        wr_ptr_p2 = _increment(self, wr_ptr_p1, 'wr_ptr_p2')
        self.sync += [
            If(sink.valid,
                invalid.eq(invalid | self.discard),
                If(overflow | full, overflow.eq(1)),
                If(sink.last, overflow.eq(0), invalid.eq(0)),
            ),
            # Rewind on a drop: the read side never sees the packet.
            # The pointers move on drop | accept, which is sink.valid & (sink.last |
            # (~overflow & ~full)): a last word that is not accepted cannot commit, so
            # it drops. The enable is then one LUT of flops and the drop only selects.
            If(sink.valid & (sink.last | (~overflow & ~full)),
                wr_ptr.eq(Mux(self.drop, commit_ptr, wr_ptr_p1)),
                wr_ptr_p1.eq(Mux(self.drop, commit_ptr_p1, wr_ptr_p2)),
            ),
            If(commit, commit_ptr.eq(wr_ptr_p1), commit_ptr_p1.eq(wr_ptr_p2)),
        ]

        # Read side.
        self.comb += [
            pop.eq(source.valid & source.ready),
            fetch.eq(unread & (~out_valid | pop)),
            rd_port.adr.eq(rd_ptr[:addr_bits]),
            rd_port.re.eq(fetch),
            param_fifo.source.connect(source, omit={'valid', 'ready', 'first', 'last', 'dummy'}),
            source.payload.raw_bits().eq(rd_port.dat_r[:data_bits]),
            source.first.eq(rd_port.dat_r[data_bits + 0]),
            source.last.eq(rd_port.dat_r[data_bits + 1]),
            source.valid.eq(out_valid & param_fifo.source.valid),
            param_fifo.source.ready.eq(source.valid & source.last & source.ready),
        ]
        rd_ptr_p2 = _increment(self, rd_ptr_p1, 'rd_ptr_p2')
        self.sync += [
            If(fetch, rd_ptr.eq(rd_ptr_p1), rd_ptr_p1.eq(rd_ptr_p2), out_valid.eq(1)
            ).Elif(pop, out_valid.eq(0)),
            If(pop, rd_lim.eq(Cat(rd_ptr[:addr_bits], ~rd_ptr[addr_bits]))),
        ]

        # Flags for the next cycle from compares of registers.
        wr_next_at_lim = ~_differ(self, wr_ptr_p1, rd_lim, 'wr_next_at_lim')
        commit_at_lim = ~_differ(self, commit_ptr, rd_lim, 'commit_at_lim')
        rd_next_unread = _differ(self, rd_ptr_p1, commit_ptr, 'rd_next_unread')
        self.sync += [
            full.eq(~pop & Mux(self.drop, commit_at_lim, full | (accept & wr_next_at_lim))),
            unread.eq(commit | Mux(fetch, rd_next_unread, unread)),
        ]


def replace_rx_packet_drop_fifo(datapath):
    """Swap LiteEth's RX PacketDropFIFO for AE350PacketDropFIFO before the
    pipeline is finalized; the MAC's drop counter keeps reading old.drop."""
    from migen.fhdl.specials import Memory as _Memory
    from liteeth.fifo import PacketDropFIFO
    old=[p for p in datapath.pipeline if isinstance(p,PacketDropFIFO)]
    if len(old)!=1:raise ValueError('Unsupported LiteEth RX packet pipeline')
    old=old[0]
    memories=[sp for sp in old._fragment.specials if isinstance(sp,_Memory)]
    if len(memories)!=1:raise ValueError('Unsupported LiteEth RX packet FIFO storage')
    modules=[(name,module) for name,module in datapath._submodules if module is not old]
    if len(modules)!=len(datapath._submodules)-1:raise ValueError('RX FIFO module not found')
    datapath._submodules=modules
    new=ClockDomainsRenamer('eth_rx')(AE350PacketDropFIFO(old.sink.description,
        payload_depth=memories[0].depth,param_depth=old.param_fifo.depth))
    datapath.pipeline[datapath.pipeline.index(old)]=new
    datapath.submodules+=new
    datapath.comb += [new.discard.eq(old.discard),old.drop.eq(new.drop)]
    return new


class AE350EthRXPipeReady(LiteXModule):
    """``stream.PipeReady`` whose holding register loads whenever it is empty,
    so the downstream ready (the RX CDC FIFO's writable compare) drives the
    one-bit ``valid`` flop instead of the enable of every payload bit. The
    register is only read while ``valid`` is set, and both forms load it on
    the edge that sets ``valid``, so every output matches ``stream.PipeReady``
    cycle for cycle."""
    def __init__(self, layout):
        self.sink = sink = stream.Endpoint(layout)
        self.source = source = stream.Endpoint(layout)
        valid = Signal()
        sink_d = stream.Endpoint(layout)
        self.sync += [
            If(sink.valid & ~source.ready, valid.eq(1)).Elif(source.ready, valid.eq(0)),
            If(~valid, sink_d.eq(sink)),
        ]
        self.comb += [
            sink.ready.eq(~valid),
            If(valid, sink_d.connect(source, omit={'ready'})
            ).Else(sink.connect(source, omit={'ready'})),
        ]


class AE350EthRXPipe(LiteXModule):
    """``stream.Buffer(pipe_valid=True, pipe_ready=True)`` with the ready
    stage replaced by AE350EthRXPipeReady."""
    def __init__(self, layout):
        self.sink = sink = stream.Endpoint(layout)
        self.source = source = stream.Endpoint(layout)
        self.pipe_valid = stream.PipeValid(layout)
        self.pipe_ready = AE350EthRXPipeReady(layout)
        self.pipeline = stream.Pipeline(sink, self.pipe_valid, self.pipe_ready, source)


def lut_rx_cdc_writable(datapath):
    """Rewrite the RX CDC FIFO's eth_rx-side ``writable`` as LUTs. Migen's
    ``(q[-1] == c[-1]) | (q[-2] == c[-2]) | (q[:-2] != c[:-2])`` became a
    carry-chain comparator ahead of the gray counter's 16-load enable; the
    same function as XOR/XNOR chunks under a balanced OR has none."""
    from migen.fhdl.structure import _Assign
    from migen.genlib.cdc import GrayCounter, MultiReg
    from migen.genlib.fifo import AsyncFIFO
    cdcs=[p for p in datapath.pipeline if isinstance(p,stream.ClockDomainCrossing)]
    if len(cdcs)!=1:raise ValueError('Unsupported LiteEth RX CDC pipeline')
    queues=[m for _,m in cdcs[0]._submodules if isinstance(m,stream.AsyncFIFO)]
    if len(queues)!=1 or type(queues[0].fifo) is not AsyncFIFO:
        raise ValueError('Unsupported RX asynchronous FIFO layout')
    fifo=queues[0].fifo
    syncs=[sp for sp in fifo._fragment.specials if isinstance(sp,MultiReg)]
    to_write=[sp for sp in syncs if sp.odomain=='write']
    to_read=[sp for sp in syncs if sp.odomain=='read']
    if len(to_write)!=1 or len(to_read)!=1:raise ValueError('Unsupported RX FIFO pointer synchronizers')
    produce=[m for _,m in fifo._submodules if isinstance(m,GrayCounter) and m.q is to_read[0].i]
    stmts=[st for st in fifo._fragment.comb if isinstance(st,_Assign) and st.l is fifo.writable]
    if len(produce)!=1 or len(stmts)!=1:raise ValueError('Unsupported RX FIFO writable logic')
    q,c=produce[0].q,to_write[0].o
    n=len(q)
    fifo._fragment.comb.remove(stmts[0])
    fifo.comb += fifo.writable.eq(_lut_or(fifo,
        [~(q[n-1]^c[n-1]),~(q[n-2]^c[n-2])]+[q[i]^c[i] for i in range(n-2)],'ae350_eth_rx_cdc_writable'))


def add_mac_timing_buffers(mac, platform=None):
    """Keep complete TX frames in sys RAM; isolate both CDC ready paths."""
    from litex.soc.interconnect import stream
    from litex.soc.interconnect.packet import PacketFIFO
    from liteeth.common import eth_phy_description, eth_packet_fifo_depth
    dw=len(mac.sink.data)
    datapath=mac.tx_datapath
    if dw==32:
        # Formatting runs at sys50/32bits. A complete frame is retained before
        # crossing to125MHz, whose only storage is the small asynchronous FIFO
        # and word serializer. No125MHz synchronous BSRAM is required.
        old=[p for p in datapath.pipeline if isinstance(p,PacketFIFO)]
        if len(old)!=1:raise ValueError('Unsupported LiteEth TX packet pipeline')
        datapath.pipeline.remove(old[0])
        modules=[(name,module) for name,module in datapath._submodules if module is not old[0]]
        if len(modules)!=len(datapath._submodules)-1:raise ValueError('TX FIFO module not found')
        datapath._submodules=modules
        datapath.sys_packet_fifo=PacketFIFO(eth_phy_description(32),
            payload_depth=old[0].payload_fifo.depth//4,param_depth=4,buffered=True)
        cdc_indices=[i for i,p in enumerate(datapath.pipeline) if isinstance(p,stream.ClockDomainCrossing)]
        if len(cdc_indices)!=1:raise ValueError('Unsupported LiteEth TX CDC layout')
        datapath.pipeline.insert(cdc_indices[0],datapath.sys_packet_fifo)
    elif dw!=8:raise ValueError('Unsupported MAC DMA data width')
    indices=[i for i,stage in enumerate(datapath.pipeline) if isinstance(stage,stream.ClockDomainCrossing)]
    if len(indices)!=1:raise ValueError('Unsupported LiteEth TX CDC pipeline layout')
    cdc=datapath.pipeline[indices[0]]
    if dw==32:
        # Keep the small dual-clock queue in registers (the device has no SSRAM).
        # Otherwise Gowin absorbs its output register into BSRAM with a
        #125MHz read clock, reintroducing the BSRAM minimum-pulse failure.
        from migen.fhdl.structure import _Assign
        from migen.fhdl.specials import Memory
        from migen.genlib.cdc import GrayCounter, MultiReg
        from functools import reduce
        from operator import or_
        queues=[module for _,module in cdc._submodules if isinstance(module,stream.AsyncFIFO)]
        if len(queues)!=1:raise ValueError('Unsupported TX asynchronous FIFO layout')
        gray_counters=[sub for _,sub in queues[0].fifo._submodules if isinstance(sub,GrayCounter)]
        if len(gray_counters)!=2:raise ValueError('Unsupported TX FIFO gray counter layout')
        gray_counters[1].q_next_binary.attr.add(('syn_maxfan',16))
        memories=[special for special in queues[0].fifo._fragment.specials if isinstance(special,Memory)]
        if len(memories)!=1:raise ValueError('Unsupported TX FIFO storage layout')
        memories[0].name_override='ae350_eth_tx_cdc_ram'
        for sp in list(queues[0].fifo._fragment.specials):
            if isinstance(sp,MultiReg) and sp.odomain=='read':
                queues[0].fifo._fragment.specials.remove(sp)
                sync0=Signal.like(sp.i,name_override='ae350_eth_tx_cdc_sync0',reset_less=True)
                sync1=Signal.like(sp.i,name_override='ae350_eth_tx_cdc_sync1',reset_less=True)
                sync0.attr.add('no_retiming');sync1.attr.add('no_retiming')
                queues[0].fifo.sync.read += [sync0.eq(sp.i),sync1.eq(sync0)]
                queues[0].fifo.comb += sp.o.eq(sync1)
                for stmt in list(queues[0].fifo._fragment.comb):
                    if isinstance(stmt,_Assign) and stmt.l is queues[0].fifo.readable:
                        queues[0].fifo._fragment.comb.remove(stmt)
                        consume_q=stmt.r.operands[0]
                        cdc_diff=Signal.like(sp.i,name_override='ae350_eth_tx_cdc_diff')
                        cdc_diff.attr.add(('syn_keep',1))
                        queues[0].fifo.comb += [
                            cdc_diff.eq(consume_q ^ sync1),
                            queues[0].fifo.readable.eq(reduce(or_,[cdc_diff[i] for i in range(len(cdc_diff))])),
                        ]
        if platform is not None:
            # SUG550 §5.16: apply to this RAM only; retain block RAM for the
            # large sys-domain packet queues and the external-clock RX FIFO.
            platform.toolchain.additional_tcl_commands += [
                'set eth_ram_constraints [open ae350_ethernet.gsc w]',
                'puts $eth_ram_constraints {INS "ae350_eth_tx_cdc_ram" syn_ramstyle=registers}',
                'close $eth_ram_constraints',
                'add_file ae350_ethernet.gsc',
            ]
    datapath.cdc_output_buffer=ClockDomainsRenamer('eth_tx')(
        AE350EthTXPipe(cdc.source.description,pipe_valid=True,pipe_ready=True))
    datapath.pipeline.insert(indices[0]+1,datapath.cdc_output_buffer)
    replace_rx_packet_drop_fifo(mac.rx_datapath)
    lut_rx_cdc_writable(mac.rx_datapath)
    for datapath,kind,domain,ready in ((mac.tx_datapath,PacketFIFO,'sys' if dw==32 else 'eth_tx',True),
                                       (mac.rx_datapath,AE350PacketDropFIFO,'eth_rx',False)):
        indices=[i for i,stage in enumerate(datapath.pipeline) if isinstance(stage,kind)]
        if len(indices)!=1:raise ValueError('Unsupported LiteEth packet FIFO pipeline layout')
        description=datapath.pipeline[indices[0]].sink.description
        buffer=ClockDomainsRenamer(domain)(stream.Buffer(description,pipe_valid=True,pipe_ready=ready))
        datapath.packet_input_buffer=buffer
        datapath.pipeline.insert(indices[0],buffer)
        if domain=='eth_rx':
            datapath.cdc_input_buffer=ClockDomainsRenamer('eth_rx')(AE350EthRXPipe(description))
            datapath.pipeline.insert(indices[0]+2,datapath.cdc_input_buffer)
    from liteeth.mac.crc import LiteEthMACCRC32Checker
    crc_stages=[p for p in mac.rx_datapath.pipeline if isinstance(p,LiteEthMACCRC32Checker)]
    if len(crc_stages)!=1:raise ValueError('Unsupported LiteEth RX CRC pipeline layout')
    rx_crc=crc_stages[0]
    mac.rx_word_rx_er=Signal(4)
    mac.rx_fcs_rx_er=Signal(4)
    mac.rx_frame_fcs_error=Signal()
    mac.comb += [
        mac.rx_word_rx_er.eq(rx_crc.fifo.source.error & mac.source.be),
        mac.rx_fcs_rx_er.eq(rx_crc.fifo.sink.error & rx_crc.fifo.sink.be),
        mac.rx_frame_fcs_error.eq(rx_crc.error),
    ]
