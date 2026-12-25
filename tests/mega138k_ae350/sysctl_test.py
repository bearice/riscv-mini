"""System control page: watchdog countdown, keys and the reset request.

Run: python tests/mega138k_ae350/sysctl_test.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests' / 'mega138k_ae350'))

from migen import Signal
from migen.fhdl.specials import Memory
from migen.sim import run_simulation

from gateware.description import resolve_machine
from gateware.io import IOBindings
from gateware.machines.mega138k_ae350.address_map import AddressMap
from gateware.machines.mega138k_ae350.fabric import AE350Fabric
from gateware.machines.mega138k_ae350.peripherals.sysctl import SysCtl
from gateware.machines.mega138k_ae350.clock import DDRRelease, SystemResetRequest
from migen.fhdl.tools import list_signals, list_targets
from migen import Module, ClockDomain, If, CEInserter, ResetInserter, ClockDomainsRenamer
from test_ae350_platform import Cpu, apb

io_map = IOBindings(resolve_machine('mega138k_ae350'))
amap = AddressMap(io_map.machine)
B = amap.SYSCTL_BASE


def check(failures, name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name + ((' ' + str(detail)) if detail != '' else ''))
    if not cond:
        failures.append(name)


def access(dut, offset, value=None):
    """The fabric's near-page protocol: admit on ok, act on the next commit."""
    write = value is not None
    yield dut.off.eq(offset)
    yield dut.write.eq(write)
    yield dut.wdata.eq(value or 0)
    yield dut.selected.eq(1)
    yield
    ok, data = (yield dut.ok), (yield dut.rdata)
    yield dut.commit.eq(1)
    yield
    yield dut.commit.eq(0)
    yield dut.selected.eq(0)
    yield
    return ok, data


def countdown(failures):
    # 4 kHz: one millisecond tick every four cycles.
    dut = SysCtl(clock_hz=4000)

    def tb():
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_TIMEOUT, 5)
        ok2, _ = yield from access(dut, amap.SYSCTL_WDT_CTRL, 1)
        check(failures, 'timeout and enable accepted', ok and ok2)
        for _ in range(12):
            yield
        _, left = yield from access(dut, amap.SYSCTL_WDT_REMAINING)
        check(failures, 'counts milliseconds', 1 <= left <= 3, left)
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_KICK, amap.SYSCTL_KICK_KEY)
        _, left = yield from access(dut, amap.SYSCTL_WDT_REMAINING)
        check(failures, 'kick reloads', ok and left >= 4, left)
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_KICK, 0x12345678)
        check(failures, 'wrong kick key is an error', not ok)
        check(failures, 'no request while counting', (yield dut.request) == 0)
        for _ in range(40):
            yield
        check(failures, 'expiry requests a watchdog reset',
              (yield dut.request) == 1 and (yield dut.cause) == amap.SYSCTL_CAUSE_WATCHDOG,
              ((yield dut.request), (yield dut.cause)))

    run_simulation(dut, tb())

    dut = SysCtl(clock_hz=4000)

    def disabled():
        for _ in range(400):
            yield
        check(failures, 'off after reset', (yield dut.request) == 0)
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_TIMEOUT, 2)
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_CTRL, 1)
        ok, _ = yield from access(dut, amap.SYSCTL_WDT_CTRL, 0)
        for _ in range(40):
            yield
        check(failures, 'disable stops it', (yield dut.request) == 0)
        ok, _ = yield from access(dut, amap.SYSCTL_RESET, amap.SYSCTL_RESET_KEY - 1)
        check(failures, 'wrong reset key is an error', not ok and (yield dut.request) == 0)
        ok, _ = yield from access(dut, amap.SYSCTL_RESET, amap.SYSCTL_RESET_KEY)
        check(failures, 'cause leads the request',
              (yield dut.cause) == amap.SYSCTL_CAUSE_SOFTWARE and (yield dut.request) == 0)
        yield
        yield
        check(failures, 'reset key requests a software reset',
              ok and (yield dut.request) == 1 and (yield dut.cause) == amap.SYSCTL_CAUSE_SOFTWARE)

    run_simulation(dut, disabled())


def page(failures):
    cpu = Cpu()
    dut = AE350Fabric(cpu, {0: Signal(32, reset=1), 4: Signal(32)}, io=io_map, layout=amap)

    def tb():
        err, value, _ = yield from apb(cpu, False, B)
        check(failures, 'sysctl id', err == 0 and value == amap.SYSCTL_ID, hex(value))
        err, value, _ = yield from apb(cpu, False, B + 0x08)
        check(failures, 'sysctl capabilities', err == 0 and value == amap.SYSCTL_CAP, value)
        err, value, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_CTRL)
        check(failures, 'watchdog off after reset', err == 0 and value == 0, value)
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_TIMEOUT, 0)
        _, value, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_TIMEOUT)
        check(failures, 'zero timeout rejected', err == 1 and value == 120000, (err, value))
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_TIMEOUT, 1 << 24)
        check(failures, 'timeout above 24 bits rejected', err == 1)
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_TIMEOUT, 30000)
        _, value, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_TIMEOUT)
        _, left, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_REMAINING)
        check(failures, 'timeout stored and reloaded', err == 0 and value == 30000 and left == 30000, (value, left))
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_CTRL, 2)
        check(failures, 'reserved control bit rejected', err == 1)
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_CTRL, 1)
        _, value, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_CTRL)
        check(failures, 'watchdog enabled', err == 0 and value == 1)
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_WDT_KICK, amap.SYSCTL_KICK_KEY)
        check(failures, 'kick accepted', err == 0)
        err, value, _ = yield from apb(cpu, False, B + amap.SYSCTL_RESET_CAUSE)
        check(failures, 'cause reads the generator', err == 0 and value == 0, value)
        err, _, _ = yield from apb(cpu, False, B + amap.SYSCTL_WDT_KICK)
        check(failures, 'kick is write-only', err == 1)
        check(failures, 'no request yet', (yield dut.sysctl.request) == 0)
        err, _, _ = yield from apb(cpu, True, B + amap.SYSCTL_RESET, amap.SYSCTL_RESET_KEY)
        yield
        check(failures, 'reset request through the page',
              err == 0 and (yield dut.sysctl.request) == 1 and (yield dut.sysctl.cause) == amap.SYSCTL_CAUSE_SOFTWARE)

    fragment = dut.get_fragment()
    for memory in fragment.specials:
        if isinstance(memory, Memory):
            for port in memory.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(memory.width)
    run_simulation(fragment, tb())


class ResetLoop(Module):
    """SysCtl + the reset generator, with sys modelled as the PLL output it is:
    no sys edges while the hold is on, ``relock`` input cycles before the clock
    returns after release, then ``rst_cycles`` sys cycles of synchronous reset
    (the AsyncResetSynchronizer behind ~LOCK)."""
    def __init__(self, hold=40, relock=25, rst_cycles=4, key_at_configuration=False):
        self.clock_domains.cd_sys = ClockDomain('sys')
        self.clock_domains.cd_input = ClockDomain('input', reset_less=True)
        self.gen = gen = SystemResetRequest(hold_cycles=hold)
        self.submodules.gen = gen
        # The key line as the pad delivers it; it can already be down at configuration.
        self.reset_key = Signal(reset=int(key_at_configuration))
        self.comb += gen.reset_key.eq(self.reset_key)
        # PLL model, in the input domain: running = clock present, rst = sys reset.
        self.running = running = Signal()
        self.sys_rst = sys_rst = Signal(reset=1)
        lock_count = Signal(max=relock + 1, reset=relock)
        rst_count = Signal(max=rst_cycles + 1, reset=rst_cycles)
        self.sync.input += [
            If(gen.hold, running.eq(0), lock_count.eq(relock), sys_rst.eq(1)
            ).Elif(lock_count != 0, lock_count.eq(lock_count - 1)
            ).Else(running.eq(1)),
        ]
        # 4 kHz page clock: a 1 ms watchdog tick every four sys cycles.
        page = SysCtl(clock_hz=4000)
        self.page = page
        self.submodules.page = CEInserter()(ResetInserter()(page))
        self.comb += [page.ce.eq(running), page.reset.eq(sys_rst | ~running)]
        self.sync += If(running & (rst_count != 0), rst_count.eq(rst_count - 1))
        self.sync.input += If(gen.hold, rst_count.eq(rst_cycles)
                              ).Elif(running & (rst_count == 0), sys_rst.eq(0))
        self.comb += [gen.request.eq(page.request), gen.cause.eq(page.cause),
                      page.cause_in.eq(gen.last_sys)]


def roundtrip(failures):
    dut = ResetLoop()

    def wait_up(limit=2000):
        for n in range(limit):
            if not (yield dut.gen.hold) and not (yield dut.sys_rst) and (yield dut.running):
                return n
            yield
        return None

    def stays_up(cycles=600):
        for _ in range(cycles):
            if (yield dut.gen.hold):
                return False
            yield
        return True

    def tb():
        n = yield from wait_up()
        check(failures, 'power-on hold ends', n is not None, n)
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'power-on cause', cause == amap.SYSCTL_CAUSE_POWER_ON, cause)
        # Software reset: the board must come back once, not hold forever.
        yield from access(dut.page, amap.SYSCTL_RESET, amap.SYSCTL_RESET_KEY)
        for _ in range(20):
            yield
        check(failures, 'software reset holds the PLLs', (yield dut.gen.hold) == 1)
        n = yield from wait_up()
        check(failures, 'board comes back after a software reset', n is not None, n)
        check(failures, 'no reset loop after a software reset', (yield from stays_up()))
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'software cause survives the reset', cause == amap.SYSCTL_CAUSE_SOFTWARE, cause)
        check(failures, 'page cleared by the reset', (yield dut.page.request) == 0 and (yield dut.page.cause) == 0)
        # Watchdog expiry: 3 ms timeout, never kicked.
        yield from access(dut.page, amap.SYSCTL_WDT_TIMEOUT, 3)
        yield from access(dut.page, amap.SYSCTL_WDT_CTRL, 1)
        for _ in range(200):
            if (yield dut.gen.hold):
                break
            yield
        check(failures, 'watchdog expiry resets the board', (yield dut.gen.hold) == 1)
        n = yield from wait_up()
        check(failures, 'board comes back after a watchdog reset', n is not None, n)
        check(failures, 'no reset loop after a watchdog reset', (yield from stays_up()))
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        _, ctrl = yield from access(dut.page, amap.SYSCTL_WDT_CTRL)
        check(failures, 'watchdog cause, watchdog off again', cause == amap.SYSCTL_CAUSE_WATCHDOG and ctrl == 0,
              (cause, ctrl))
        # RESET key: hold while pressed, cause KEY, comes back.
        yield dut.reset_key.eq(1)
        for _ in range(30):
            yield
        check(failures, 'key holds the PLLs', (yield dut.gen.hold) == 1)
        yield dut.reset_key.eq(0)
        n = yield from wait_up()
        check(failures, 'board comes back after the key', n is not None and (yield from stays_up()), n)
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'key cause', cause == amap.SYSCTL_CAUSE_KEY, cause)
        # Key pressed during a software-reset hold: still exactly one recovery.
        yield from access(dut.page, amap.SYSCTL_RESET, amap.SYSCTL_RESET_KEY)
        for _ in range(15):
            yield
        yield dut.reset_key.eq(1)
        for _ in range(10):
            yield
        yield dut.reset_key.eq(0)
        n = yield from wait_up()
        check(failures, 'key during a software reset still recovers', n is not None and (yield from stays_up()), n)

    # Unrelated periods: sys 10, input 7 (the two 50 MHz clocks are not in phase).
    run_simulation(dut, tb(), clocks={'sys': 10, 'input': 7})


def configuration_key(failures):
    """The reset network can still hold the key line down when the configuration
    starts: that is the power-on reset, not a key press. A later press is the key."""
    dut = ResetLoop(key_at_configuration=True)

    def wait_up(limit=2000):
        for n in range(limit):
            if not (yield dut.gen.hold) and not (yield dut.sys_rst) and (yield dut.running):
                return n
            yield
        return None

    def tb():
        for _ in range(60):
            yield
        check(failures, 'key line down from configuration holds the PLLs', (yield dut.gen.hold) == 1)
        yield dut.reset_key.eq(0)
        n = yield from wait_up()
        check(failures, 'board comes up after the key line rises', n is not None, n)
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'key line down at configuration is the power-on cause',
              cause == amap.SYSCTL_CAUSE_POWER_ON, cause)
        yield dut.reset_key.eq(1)
        for _ in range(30):
            yield
        yield dut.reset_key.eq(0)
        n = yield from wait_up()
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'a press after the line was released is the key',
              n is not None and cause == amap.SYSCTL_CAUSE_KEY, (n, cause))
        # A one-input-cycle press is sampled by the synchronizer: a full,
        # recorded hold, and the board comes back. (A pulse between two input
        # edges cannot be simulated here; hold_is_registered covers it.)
        yield dut.reset_key.eq(1)
        yield
        yield dut.reset_key.eq(0)
        started = None
        for k in range(10):
            if (yield dut.gen.hold):
                started = k
                break
            yield
        check(failures, 'a one-cycle key press starts a hold', started is not None, started)
        n = yield from wait_up()
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'board comes back after a one-cycle key press, cause key',
              n is not None and n > 30 and cause == amap.SYSCTL_CAUSE_KEY, (n, cause))

    run_simulation(dut, tb(), clocks={'sys': 10, 'input': 7})


def hold_is_registered(failures):
    """A pad glitch between two input edges must not reach a PLL reset unseen
    by the counter and the cause: ``hold`` is a register of the input domain,
    and the raw pad is read only by the synchronizer's first stage."""
    gen = SystemResetRequest(hold_cycles=40)
    f = gen.get_fragment()
    comb = list_targets(f.comb)
    registered = list_targets(f.sync.get('input', []))
    check(failures, 'hold is an input-domain register',
          any(t is gen.hold for t in registered) and not any(t is gen.hold for t in comb))
    readers = set()
    for statement in f.comb + f.sync.get('input', []) + f.sync.get('sys', []):
        if any(sig is gen.reset_key for sig in list_signals(statement)):
            readers |= {getattr(t, 'name_override', None) or repr(t) for t in list_targets(statement)}
    check(failures, 'the key pad is read only by its first synchronizer stage',
          readers == {'sysreset_key_meta'}, readers)


def power_on_chatter(failures):
    """A slow, noisy power-on edge (released, asserted again, released) is still
    the power-on reset: the key is armed only after the power-on hold has run
    out with the line released."""
    dut = ResetLoop(key_at_configuration=True)

    def wait_up(limit=2000):
        for n in range(limit):
            if not (yield dut.gen.hold) and not (yield dut.sys_rst) and (yield dut.running):
                return n
            yield
        return None

    def tb():
        for _ in range(10):
            yield
        for level, cycles in ((0, 21), (1, 14), (0, 7), (1, 7), (0, 1)):
            yield dut.reset_key.eq(level)
            for _ in range(cycles):
                yield
        n = yield from wait_up()
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'chatter on the power-on edge is the power-on cause',
              n is not None and cause == amap.SYSCTL_CAUSE_POWER_ON, (n, cause))
        yield dut.reset_key.eq(1)
        for _ in range(30):
            yield
        yield dut.reset_key.eq(0)
        n = yield from wait_up()
        _, cause = yield from access(dut.page, amap.SYSCTL_RESET_CAUSE)
        check(failures, 'a press after power-on is still the key',
              n is not None and cause == amap.SYSCTL_CAUSE_KEY, (n, cause))

    run_simulation(dut, tb(), clocks={'sys': 10, 'input': 7})


class ReleaseBench(Module):
    def __init__(self, timeout, settle):
        self.calib = Signal()
        self.lock = Signal()
        self.submodules.rel = ResetInserter()(DDRRelease(self.calib, self.lock, timeout, settle))


def ddr_release(failures):
    """The CPU leaves reset only after the DDR interface was seen down since this
    sys reset and has been back (lock and calibration) for the settle time; the
    release is sticky."""
    SETTLE = 8

    def run(stimulus):
        dut = ReleaseBench(timeout=200, settle=SETTLE)
        out = {}
        run_simulation(dut, stimulus(dut, out))
        return out

    def ticks(n):
        for _ in range(n):
            yield

    def released_within(dut, limit):
        for n in range(limit):
            if not (yield dut.rel.cpu_hold):
                return n
            yield
        return None

    def dip_after_release(dut, out):
        # A later lock or calibration dip must not reset the CPU again.
        yield dut.calib.eq(0)
        yield dut.lock.eq(0)
        yield from ticks(5)
        out['hold_after_dip'] = (yield dut.rel.cpu_hold)
        out['cycles_after_dip'] = (yield dut.rel.cycles)
        yield dut.calib.eq(1)
        yield dut.lock.eq(1)

    def cold(dut, out):
        yield from ticks(30)
        out['held'] = (yield dut.rel.cpu_hold)
        yield dut.lock.eq(1)
        yield from ticks(10)
        yield dut.calib.eq(1)
        out['released_after_up'] = yield from released_within(dut, 40)
        out['timeout'] = (yield dut.rel.timeout)
        out['cycles'] = (yield dut.rel.cycles)
        yield from dip_after_release(dut, out)

    r = run(cold)
    check(failures, 'cold start: held until lock, calibration and the settle time',
          r['held'] == 1 and r['released_after_up'] is not None and SETTLE <= r['released_after_up'] <= SETTLE + 3, r)
    check(failures, 'cold start: release cycles counted, no timeout',
          r['timeout'] == 0 and 40 + SETTLE <= r['cycles'] <= 44 + SETTLE, r)
    check(failures, 'cold start: the release is sticky',
          r['hold_after_dip'] == 0 and r['cycles_after_dip'] == r['cycles'], r)

    def warm(dut, out, calib_drops):
        # Calibrated and released, then a board reset while lock and calibration
        # still read 1 (a controller frozen by its stopped clocks).
        yield dut.lock.eq(1)
        yield dut.calib.eq(1)
        yield from ticks(30)
        yield dut.rel.reset.eq(1)
        yield from ticks(3)
        yield dut.rel.reset.eq(0)
        yield from ticks(20)
        out['stale'] = (yield dut.rel.cpu_hold)
        yield dut.lock.eq(0)          # PLL_INIT search
        if calib_drops:
            yield dut.calib.eq(0)     # a controller that does re-initialise
        yield from ticks(15)
        yield dut.lock.eq(1)
        yield from ticks(SETTLE - 2)
        out['settling'] = (yield dut.rel.cpu_hold)
        if calib_drops:
            yield from ticks(15)
            out['calibrating'] = (yield dut.rel.cpu_hold)
            yield dut.calib.eq(1)
        out['released_after_up'] = yield from released_within(dut, 40)
        out['cycles'] = (yield dut.rel.cycles)
        out['timeout'] = (yield dut.rel.timeout)
        yield from dip_after_release(dut, out)

    for calib_drops in (False, True):
        name = 'warm reset (calibration %s)' % ('re-run' if calib_drops else 'kept')
        r = run(lambda dut, out: warm(dut, out, calib_drops))
        check(failures, name + ': a stale level does not release the CPU', r['stale'] == 1, r)
        check(failures, name + ': held through the lock search and the settle time', r['settling'] == 1, r)
        if calib_drops:
            check(failures, name + ': held while calibrating', r['calibrating'] == 1, r)
        check(failures, name + ': released after the settle time, sticky',
              r['released_after_up'] is not None and r['timeout'] == 0 and r['cycles'] > 0 and
              r['hold_after_dip'] == 0, r)

    def never(dut, out):
        yield from ticks(250)
        out['hold'] = (yield dut.rel.cpu_hold)
        out['timeout'] = (yield dut.rel.timeout)

    r = run(never)
    check(failures, 'no calibration: the watchdog releases the CPU and reports it',
          r['hold'] == 0 and r['timeout'] == 1, r)

    def chatter(dut, out):
        # Lock that bounces during the settle time restarts it.
        yield dut.calib.eq(1)
        yield dut.lock.eq(1)
        for _ in range(4):
            yield from ticks(SETTLE - 3)
            yield dut.lock.eq(0)
            yield
            yield dut.lock.eq(1)
        out['held'] = (yield dut.rel.cpu_hold)
        out['released_after_up'] = yield from released_within(dut, 40)

    r = run(chatter)
    check(failures, 'a lock that bounces restarts the settle time',
          r['held'] == 1 and r['released_after_up'] is not None, r)


def main():
    failures = []
    check(failures, 'address map', amap.check() == [], amap.check())
    countdown(failures)
    page(failures)
    roundtrip(failures)
    configuration_key(failures)
    hold_is_registered(failures)
    power_on_chatter(failures)
    ddr_release(failures)
    print('RESULT', 'PASS' if not failures else 'FAIL: ' + ','.join(failures))
    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())
