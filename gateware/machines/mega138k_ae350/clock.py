"""AE350 platform clock and reset generation."""
from migen import ClockDomain, Constant, Signal, If, Instance
from migen.genlib.resetsync import AsyncResetSynchronizer
from litex.gen import LiteXModule
from gateware.machines.mega138k_ae350.video_clock import VideoPLL
from gateware.machines.mega138k_ae350 import address_map as amap


class PLLStatusSynchronizer(LiteXModule):
    """Two resetless stages for the vendor's asynchronous lock indication."""
    first_stage_pin = 'ddr_pll_lock_meta_s*/D'

    def __init__(self, lock):
        self.meta = Signal(name_override='ddr_pll_lock_meta', reset_less=True)
        self.o = Signal(name_override='ddr_pll_lock_sync', reset_less=True)
        for stage in (self.meta, self.o):
            stage.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
        self.sync += [self.meta.eq(lock), self.o.eq(self.meta)]


class DDRRelease(LiteXModule):
    """CPU reset release in the sys domain, after the DDR interface has come back.

    A board reset holds the DDR PLL. Its PLL_INIT keeps the lock low for its
    whole search, milliseconds after the fabric PLL has relocked and sys has
    left reset. The controller's rst_n (~sys reset) is low only while its
    clocks are stopped, and the controller resets synchronously. So it is not
    re-initialised: it freezes, keeps reporting calibration complete, and
    resumes with its previous calibration when the PLL relocks. Measured on
    the board: calib_cycles 0 after a warm reset when the CPU was released on
    the level alone. Resetting the controller with its clocks running instead
    broke DDR in about half the resets taken during traffic.

    The CPU is therefore released only after the interface was seen down
    (PLL lock or calibration low) since this sys reset, then up (lock and
    calibration) for ``settle_cycles`` without a break. The settle time covers
    the DRAM DLL relock after its clock restarts (512 tCK). At configuration
    the synchronized status starts low, so a cold start takes the same path.
    A bounded watchdog (``timeout_cycles``) releases the CPU anyway, and
    ``timeout`` (status bit 2) tells the ROM DDR is unusable. ``cycles``
    counts sys cycles until the release. The release is sticky.
    """

    def __init__(self, calib, lock, timeout_cycles, settle_cycles=5000):
        self.cpu_hold = Signal(reset=1)
        self.timeout = Signal()
        self.cycles = Signal(32)
        self.restarted = Signal()
        up = Signal()
        ready = Signal()
        settle = Signal(max=settle_cycles + 1)
        wait = Signal(max=timeout_cycles + 1)
        latched = Signal()
        self.comb += [up.eq(calib & lock & self.restarted),
                      ready.eq(up & (settle == settle_cycles))]
        self.sync += [
            If(~calib | ~lock, self.restarted.eq(1)),
            If(~up,
                settle.eq(0),
            ).Elif(settle != settle_cycles,
                settle.eq(settle + 1),
            ),
            If(~ready,
                If(wait != timeout_cycles,
                    wait.eq(wait + 1),
                ).Else(
                    self.timeout.eq(1),
                ),
            ).Elif(~latched,
                self.cycles.eq(wait),
                latched.eq(1),
            ),
            If(ready | self.timeout, self.cpu_hold.eq(0)),
        ]


class SystemResetRequest(LiteXModule):
    """Board reset generator in the resetless input domain, shared by the RESET
    key and the sysctl page (watchdog expiry, software reset).

    ``hold`` keeps the fabric and DDR PLLs, and the router and HDMI PLLs where
    built, in reset: from
    configuration, while the key is down, and for 65535 input cycles (about
    1.3 ms at 50 MHz) after a key release or a software request. ``last``
    records why, and survives the reset: 0 power-on, otherwise the
    SYSCTL_CAUSE_* value.

    ``hold`` is a register of the input domain, never the raw pad: a pad
    glitch shorter than one input cycle must not reach a PLL reset (the DDR
    PLL's PLL_INIT clears asynchronously on its reset) while the counter and
    the cause never saw it. Every reset is therefore a full, recorded hold;
    the key acts through its two-flop synchronizer, three input cycles late.
    A key line that is already down when the configuration starts (the
    board's reset network can still be charging) is part of the power-on
    reset. The key is recorded as the cause only once the power-on hold has
    run out with the line released, so chatter on a slow power-on edge stays
    a power-on reset.

    The software request comes from sys flops that are cleared only by sys's own
    synchronous reset, and sys has no clock while its PLL is held. The request is
    therefore still high when the hold ends, so the generator fires on its edge:
    ``armed`` drops when a request starts a reset and comes back only after the
    synchronized request has been seen low, i.e. once sys runs again and its
    reset has cleared the sysctl page. A level trigger would reload the hold the
    first cycle after release and never let the PLL relock.

    The cause leads the request by two sys cycles and stays put until the reset
    clears both, so it has settled in the input domain whenever the request is
    seen. The first stage of each crossing is exempt from timing
    (``first_stage_pins``).
    """
    first_stage_pins = ('sysreset_request_meta*/D', 'sysreset_cause_meta*/D', 'sysreset_last_meta*/D',
                        'sysreset_key_meta*/D')
    HOLD_CYCLES = 65535

    def __init__(self, hold_cycles=HOLD_CYCLES):
        # sys side
        self.request = Signal()
        self.cause = Signal(2)
        self.last_sys = Signal(2)
        # input side
        self.reset_key = Signal()
        # Configured asserted: the PLLs are held from configuration.
        self.hold = Signal(reset=1)
        self.request_in = Signal(name_override='sysreset_request_sync', reset_less=True)
        self.cause_in = Signal(2, name_override='sysreset_cause_sync', reset_less=True)
        self.last = Signal(2)
        self.armed = Signal(reset=1)
        self.key_released = Signal()
        # Configured as "down": the line counts as released only once it is sampled so.
        key_meta = Signal(name_override='sysreset_key_meta', reset_less=True, reset=1)
        key = Signal(name_override='sysreset_key_sync', reset_less=True, reset=1)
        self.count = Signal(max=hold_cycles + 1, reset=hold_cycles)
        request_meta = Signal(name_override='sysreset_request_meta', reset_less=True)
        cause_meta = Signal(2, name_override='sysreset_cause_meta', reset_less=True)
        last_meta = Signal(2, name_override='sysreset_last_meta', reset_less=True)
        last_sync = Signal(2, name_override='sysreset_last_sync', reset_less=True)
        for stage in (request_meta, cause_meta, last_meta, self.request_in, self.cause_in, last_sync,
                      key_meta, key):
            stage.attr.update({('syn_keep', 1), ('syn_preserve', 1)})
        self.sync.input += [request_meta.eq(self.request), self.request_in.eq(request_meta),
                            cause_meta.eq(self.cause), self.cause_in.eq(cause_meta),
                            key_meta.eq(self.reset_key), key.eq(key_meta)]
        self.sync += [last_meta.eq(self.last), last_sync.eq(last_meta)]
        self.comb += self.last_sys.eq(last_sync)
        fire = self.request_in & self.armed & (self.count == 0)
        self.sync.input += [
            self.hold.eq(key | fire | (self.count != 0)),
            If(~key & (self.count == 0), self.key_released.eq(1)),
            If(key,
                self.count.eq(hold_cycles),
                If(self.key_released, self.last.eq(amap.SYSCTL_CAUSE_KEY)),
            ).Elif(fire,
                self.count.eq(hold_cycles),
                self.last.eq(self.cause_in),
            ).Elif(self.count != 0,
                self.count.eq(self.count - 1),
            ),
            If(fire, self.armed.eq(0)).Elif(~self.request_in, self.armed.eq(1)),
        ]


class FabricPLL(LiteXModule):
    """800MHz VCO for the machine's fabric/core/data clocks (Gowin UG306).

    The data output uses +50ps falling-edge trim. Its generated clock has the
    matching duty cycle; minimum high AND low pulses are still checked by STA.
    This local primitive adapter exposes the static trim absent from GW5APLL.
    """
    def __init__(self, platform, clkin, outputs, input_hz):
        self.reset = Signal()
        self.locked = Signal()
        self.clocks = []
        self.extra_constraints = []
        multiply = round(800e6 / input_hz)
        if not 1 <= multiply <= 128 or input_hz * multiply != 800e6:
            raise ValueError('fabric PLL input must produce its 800MHz VCO with an integer multiplier')
        params = dict(p_FCLKIN=str(input_hz / 1e6), p_IDIV_SEL=1, p_FBDIV_SEL=1, p_MDIV_SEL=multiply,
                      p_CLKFB_SEL='INTERNAL', p_CLK4_IN_SEL=Constant(0, 2),
                      p_RESET_I_EN='FALSE', p_RESET_O_EN='FALSE', p_SSC_EN='FALSE',
                      i_CLKIN=clkin, i_CLKFB=0, i_RESET=self.reset,
                      i_PLLPWD=0, i_RESET_I=0, i_RESET_O=0, o_LOCK=self.locked)
        inputs = dict(FBDSEL=6, IDSEL=6, MDSEL=7, MDSEL_FRAC=3, ODSEL0_FRAC=3,
                      PSSEL=3, PSDIR=1, PSPULSE=1, SSCPOL=1, SSCON=1,
                      SSCMDSEL=7, SSCMDSEL_FRAC=3, ICPSEL=6, LPFRES=3, LPFCAP=2)
        params.update({'i_' + name: Constant(0, width) for name, width in inputs.items()})
        for index in range(7):
            params.update({'p_CLKOUT%d_EN' % index: 'TRUE' if index < len(outputs) else 'FALSE',
                           'i_ENCLK%d' % index: 1, 'i_ODSEL%d' % index: Constant(0, 7)})
        for index in range(4):
            params.update({'i_DT%d' % index: Constant(0, 4),
                           'p_CLKOUT%d_DT_DIR' % index: 1,
                           'p_CLKOUT%d_DT_STEP' % index: 1 if index == 2 else 0})
        for index, (cd, frequency) in enumerate(outputs):
            divide = round(800e6 / frequency)
            if not 1 <= divide <= 128 or 800e6 / divide != frequency:
                raise ValueError('fabric PLL frequency must divide its 800MHz VCO exactly')
            clock = Signal(name='fabric_pll_clkout%d' % index)
            self.clocks.append(clock)
            params['p_ODIV%d_SEL' % index] = divide
            params['o_CLKOUT%d' % index] = clock
            self.comb += cd.clk.eq(clock)
            # Preserve the existing output-reset contract: sys/mem release
            # through LOCK, rather than a raw clk50 counter into PRESET.
            self.specials += AsyncResetSynchronizer(cd,
                ~self.locked | (self.reset if index == 1 else 0))
            if index == 2:
                duty = 50 + 0.05 / (1e9 / frequency) * 100
                self.extra_constraints.append(
                    'create_generated_clock -name mem_clk -source [get_ports {clk50}] '
                    '-divide_by %d -multiply_by %d -duty_cycle %g [get_pins {ae350_pll/CLKOUT2}]'
                    % (divide, multiply, duty))
            else:
                platform.add_generated_clock_constraint(cd.clk, clkin, divide_by=divide,
                    multiply_by=multiply, pin='ae350_pll/CLKOUT%d' % index)
        self.specials += Instance('PLL', name='ae350_pll', **params)



class RouterPLL(LiteXModule):
    """Separate PLL for the forwarding engine (``rtr`` domain), off the 50 MHz input.

    The engine is decoupled from the 78.125 MHz MAC clock by dual-clock frame FIFOs,
    so its clock only has to exceed the per-frame cycle budget. Integer dividers:
    VCO = input * M in [800, 1400] MHz, output = VCO / D.
    """
    def __init__(self, platform, clkin, cd, frequency, input_hz=50e6):
        self.locked = Signal()
        # The system reset (RESET key, watchdog, software) also restarts the
        # router PLL: losing its lock resets the rtr and 10G MAC domains.
        self.reset = Signal()
        best = None
        for m in range(1, 129):
            vco = input_hz * m
            if not 800e6 <= vco <= 1400e6:
                continue
            for d in range(1, 129):
                if vco == frequency * d:
                    best = (m, d)
                    break
            if best:
                break
        if best is None:
            raise ValueError('router PLL cannot make %g Hz from %g Hz with integer dividers'
                             % (frequency, input_hz))
        multiply, divide = best
        params = dict(p_FCLKIN=str(input_hz / 1e6), p_IDIV_SEL=1, p_FBDIV_SEL=1, p_MDIV_SEL=multiply,
                      p_CLKFB_SEL='INTERNAL', p_CLK4_IN_SEL=Constant(0, 2),
                      p_RESET_I_EN='FALSE', p_RESET_O_EN='FALSE', p_SSC_EN='FALSE',
                      i_CLKIN=clkin, i_CLKFB=0, i_RESET=self.reset,
                      i_PLLPWD=0, i_RESET_I=0, i_RESET_O=0, o_LOCK=self.locked)
        inputs = dict(FBDSEL=6, IDSEL=6, MDSEL=7, MDSEL_FRAC=3, ODSEL0_FRAC=3,
                      PSSEL=3, PSDIR=1, PSPULSE=1, SSCPOL=1, SSCON=1,
                      SSCMDSEL=7, SSCMDSEL_FRAC=3, ICPSEL=6, LPFRES=3, LPFCAP=2)
        params.update({'i_' + name: Constant(0, width) for name, width in inputs.items()})
        for index in range(7):
            params.update({'p_CLKOUT%d_EN' % index: 'TRUE' if index == 0 else 'FALSE',
                           'i_ENCLK%d' % index: 1, 'i_ODSEL%d' % index: Constant(0, 7)})
        for index in range(4):
            params.update({'i_DT%d' % index: Constant(0, 4),
                           'p_CLKOUT%d_DT_DIR' % index: 1,
                           'p_CLKOUT%d_DT_STEP' % index: 0})
        clock = Signal(name='router_pll_clkout0')
        clock.attr.add(('syn_keep', 1))
        params['p_ODIV0_SEL'] = divide
        params['o_CLKOUT0'] = clock
        self.comb += cd.clk.eq(clock)
        self.specials += Instance('PLL', name='ae350_rtr_pll', **params)
        platform.add_platform_command('CLOCK_LOC "{clock}" BUFG = CLK;', clock=clock)
        self.clock_name = 'rtr_clk'
        self.constraints = [
            'create_generated_clock -name rtr_clk -source [get_ports {clk50}] '
            '-multiply_by %d -divide_by %d [get_pins {ae350_rtr_pll/CLKOUT0}]' % (multiply, divide),
        ]

class ClockReset(LiteXModule):
    def __init__(self, platform, fabric_hz=100e6, data_hz=None, input_hz=50e6, cpu_hz=800e6, pixel_hz=25.175e6, reset_active_low=False, router_hz=None):
        self.cd_sys = ClockDomain('sys')
        self.cd_cpu = ClockDomain('cpu')
        self.cd_input = ClockDomain('input')
        if pixel_hz is not None:
            self.cd_hdmi_pix = ClockDomain('hdmi_pix')
            self.cd_hdmi_5x = ClockDomain('hdmi_5x')
            self.cd_hdmi_reset = ClockDomain('hdmi_reset', reset_less=True)
        clk = platform.request('clk50')
        platform.add_period_constraint(clk, 1e9 / input_hz)
        reset_pad = platform.request('reset_key')
        reset_key = ~reset_pad if reset_active_low else reset_pad
        self.comb += self.cd_input.clk.eq(clk)
        # The RESET key and the sysctl page (watchdog, software reset) share one
        # hold; the cause survives the reset in the resetless input domain. The
        # SoC also holds the DDR PLL with it (GowinDDR3 pll_reset).
        self.system_reset = SystemResetRequest()
        self.comb += self.system_reset.reset_key.eq(reset_key)
        outputs = [(self.cd_sys, fabric_hz), (self.cd_cpu, cpu_hz)]
        if data_hz is not None:
            self.cd_mem = ClockDomain('mem')
            outputs.append((self.cd_mem, data_hz))
        # CORE_CLK stays on CLKOUT1, the dedicated PLL_R[0] path.
        self.pll = pll = FabricPLL(platform, clk, outputs, input_hz)
        self.comb += pll.reset.eq(self.system_reset.hold)
        platform.toolchain.additional_cst_commands.append('INS_LOC "ae350_pll" PLL_R[0];')
        # Keep the fabric/BSRAM clock on the dedicated global clock network.
        fabric_clock = pll.clocks[0]
        fabric_clock.attr.add(('syn_keep', 1))
        platform.add_platform_command('CLOCK_LOC "{clock}" BUFG = CLK;', clock=fabric_clock)
        if data_hz is not None:
            data_clock = pll.clocks[2]
            data_clock.attr.add(('syn_keep', 1))
            platform.add_platform_command('CLOCK_LOC "{clock}" BUFG = CLK;', clock=data_clock)

        if pixel_hz is not None:
            from gateware.machines.mega138k_ae350.video_modes import MODES
            if int(pixel_hz) != MODES[0].pixel_hz:
                raise ValueError('AE350 boot video clock must match runtime mode zero')
            self.hdmi_pll = hdmi_pll = VideoPLL(clk,
                (self.cd_hdmi_pix,self.cd_hdmi_5x,self.cd_hdmi_reset),input_hz)
            self.video_clock_reset = Signal()
            self.comb += hdmi_pll.reset.eq(self.system_reset.hold | self.video_clock_reset)
            self.hdmi_clock_constraints = hdmi_pll.constraints
        else:
            self.hdmi_pll = None
            self.video_clock_reset = Signal()
            self.hdmi_clock_constraints = []
        if router_hz is not None:
            # Clock only; its reset is owned by the SFP subsystem, which ties it to
            # the MAC PLL lock as well (both sides of the frame FIFOs reset together).
            self.cd_rtr = ClockDomain('rtr')
            self.router_pll = RouterPLL(platform, clk, self.cd_rtr, router_hz, input_hz)
            self.comb += self.router_pll.reset.eq(self.system_reset.hold)
        else:
            self.router_pll = None
        self.rtc = Signal()
        phase = Signal(32)
        self.sync.input += phase.eq(phase + round(32768 * 2**32 / input_hz))
        # Give RTC a real clock source net. A combinational alias to phase[31]
        # is removed by Gowin synthesis and leaves an invalid SDC clock object.
        self.specials += Instance('DFF', name='rtc_buffer', i_CLK=clk, i_D=phase[31], o_Q=self.rtc)
        platform.add_period_constraint(self.rtc, 1e9 / 32768)
