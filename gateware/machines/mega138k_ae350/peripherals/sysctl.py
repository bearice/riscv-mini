"""System control page: a watchdog and a software system reset.

Both end in the board reset: ``request`` goes to the clock/reset generator,
which reloads the reset-key counter. Its hold resets the fabric PLL (sys, cpu:
the AE350 core and every sys peripheral), the DDR PLL (its UI clock clocks the
mem domain; the controller freezes and resumes with its calibration), the
router PLL (rtr, 10G MACs) and the HDMI PLL where built, exactly as for the
RESET key; the FPGA is not reconfigured. The CPU is released once DDR is back
(clock.DDRRelease). The generator records the cause in its
resetless input domain, and ``cause_in`` brings the last one back here for
RESET_CAUSE.

The watchdog is off after every reset. It counts milliseconds: enabling it,
writing TIMEOUT or writing the kick key reloads REMAINING from TIMEOUT, and a
REMAINING of zero with the watchdog enabled resets the system. Writes that are
out of range or carry a wrong key are bus errors and change nothing.
"""
from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350 import address_map as amap


TIMEOUT_MAX = (1 << 24) - 1


class SysCtl(LiteXModule):
    def __init__(self, clock_hz):
        self.off = Signal(12)
        self.write = Signal()
        self.wdata = Signal(32)
        self.selected = Signal()
        self.commit = Signal()
        self.rdata = Signal(32)
        self.ok = Signal()
        self.ok.attr.add(("syn_keep", 1))
        # To the reset generator: cause (held), then request two cycles later so
        # the cause has settled in the 50 MHz input domain whenever the request
        # is seen there. Both stay set until the board reset clears this page.
        self.cause = Signal(2)
        self.request = Signal()
        # From the reset generator, synchronized to sys: the last reset's cause.
        self.cause_in = Signal(2)

        tick_max = clock_hz // 1000 - 1
        prescale = Signal(max=tick_max + 1)
        tick = Signal()
        enable = Signal()
        timeout = Signal(24, reset=120_000)
        remaining = Signal(24, reset=120_000)
        admitted = Signal()
        caused = Signal()
        # REMAINING reaches zero only by counting down from one, so register
        # "about to expire" instead of comparing all 24 bits against zero.
        expired = Signal()

        wr = lambda offset: self.write & (self.off == offset)
        w_ctrl = wr(amap.SYSCTL_WDT_CTRL) & (self.wdata[1:] == 0)
        w_timeout = wr(amap.SYSCTL_WDT_TIMEOUT) & (self.wdata[24:] == 0) & (self.wdata[:24] != 0)
        w_kick = wr(amap.SYSCTL_WDT_KICK) & (self.wdata == amap.SYSCTL_KICK_KEY)
        w_reset = wr(amap.SYSCTL_RESET) & (self.wdata == amap.SYSCTL_RESET_KEY)
        reads = {
            0x00: amap.SYSCTL_ID, 0x04: amap.ABI_VERSION, 0x08: amap.SYSCTL_CAP,
            amap.SYSCTL_WDT_CTRL: enable, amap.SYSCTL_WDT_TIMEOUT: timeout,
            amap.SYSCTL_WDT_REMAINING: remaining, amap.SYSCTL_RESET_CAUSE: self.cause_in,
        }
        hit = Signal()
        go = Signal()
        self.comb += [
            tick.eq(prescale == tick_max),
            hit.eq(Cat(*[self.off == offset for offset in reads]) != 0),
            self.ok.eq((~self.write & hit) | w_ctrl | w_timeout | w_kick | w_reset),
            Case(self.off, {**{offset: self.rdata.eq(value) for offset, value in reads.items()},
                            "default": self.rdata.eq(0)}),
            go.eq(self.commit & admitted),
        ]
        self.sync += [
            admitted.eq(self.selected & self.ok & self.write),
            If(tick, prescale.eq(0)).Else(prescale.eq(prescale + 1)),
            If(go & w_ctrl,
                enable.eq(self.wdata[0]),
                remaining.eq(timeout),
            ).Elif(go & w_timeout,
                timeout.eq(self.wdata[:24]),
                remaining.eq(self.wdata[:24]),
            ).Elif(go & w_kick,
                remaining.eq(timeout),
            ).Elif(enable & tick & ~expired,
                remaining.eq(remaining - 1),
            ),
            If(go & (w_ctrl | w_timeout | w_kick),
                expired.eq(0),
            ).Elif(enable & tick & (remaining == 1),
                expired.eq(1),
            ),
            # The first cause wins; both stay set until the reset clears them.
            If(self.cause == 0,
                If(go & w_reset,
                    self.cause.eq(amap.SYSCTL_CAUSE_SOFTWARE),
                ).Elif(enable & expired,
                    self.cause.eq(amap.SYSCTL_CAUSE_WATCHDOG),
                ),
            ),
            caused.eq(self.cause != 0),
            self.request.eq(caused),
        ]
