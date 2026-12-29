"""AE350PacketDropFIFO is cycle-exact against LiteEth PacketDropFIFO, and
add_mac_timing_buffers swaps it into the RX pipeline with the drop counter
still wired.

Run: python tests/mega138k_ae350/eth_packet_drop_fifo_test.py
"""
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from migen import Module, Signal
from migen.fhdl.specials import Memory
from migen.sim import run_simulation
from litex.soc.interconnect import stream
from liteeth.common import eth_phy_description
from liteeth.fifo import PacketDropFIFO

from gateware.machines.mega138k_ae350.peripherals.ethernet_rgmii import AE350PacketDropFIFO

checks = 0
failures = []


def check(name, ok, detail=''):
    global checks
    checks += 1
    if not ok:
        failures.append('%s %s' % (name, detail))
        print('FAIL', name, detail)


class Pair(Module):
    def __init__(self, depth):
        lay = eth_phy_description(32)
        self.submodules.a = a = PacketDropFIFO(lay, depth)
        self.submodules.b = b = AE350PacketDropFIFO(lay, depth)
        self.sink = stream.Endpoint(lay)
        self.ready = Signal()
        self.discard = Signal()
        for f in (a, b):
            self.comb += [self.sink.connect(f.sink, omit={'ready'}),
                          f.source.ready.eq(self.ready), f.discard.eq(self.discard)]


def run(seed, depth, cycles):
    rnd = random.Random(seed)
    dut = Pair(depth)
    errs = []
    stats = dict(drops=0, out=0, full=0)

    def gen():
        pkt_left = 0
        for cyc in range(cycles):
            if pkt_left == 0:
                pkt_left = rnd.choice([1, 2, 3, depth - 1, depth, depth + 1, rnd.randint(1, 2 * depth)])
            v = rnd.random() < rnd.choice([0.3, 0.9, 1.0])
            yield dut.sink.valid.eq(v)
            yield dut.sink.data.eq(rnd.getrandbits(32))
            yield dut.sink.be.eq(rnd.getrandbits(4))
            yield dut.sink.error.eq(rnd.getrandbits(4))
            yield dut.sink.last.eq(pkt_left == 1)
            yield dut.discard.eq(rnd.random() < 0.01)
            phase = (cyc // 500) % 3
            yield dut.ready.eq(rnd.random() < (0.05, 0.5, 1.0)[phase])
            yield
            if v:
                pkt_left -= 1
            for sig in ('valid', 'data', 'be', 'error', 'first', 'last'):
                x = yield getattr(dut.a.source, sig)
                y = yield getattr(dut.b.source, sig)
                if x != y:
                    errs.append((cyc, sig, x, y))
            for sig in ('drop',):
                x = yield getattr(dut.a, sig)
                y = yield getattr(dut.b, sig)
                if x != y:
                    errs.append((cyc, sig, x, y))
            if not (yield dut.b.sink.ready):
                errs.append((cyc, 'sink.ready', 1, 0))
            stats['drops'] += yield dut.a.drop
            stats['out'] += (yield dut.a.source.valid) & (yield dut.ready)
            stats['full'] += yield dut.b.full

    frag = dut.get_fragment()
    for m in frag.specials:
        if isinstance(m, Memory):
            for port in m.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(m.width)
    run_simulation(frag, gen())
    return errs, stats


for depth, seeds, cycles in ((4, range(6), 6000), (8, range(6), 6000), (16, range(6), 6000), (512, range(2), 12000)):
    for seed in seeds:
        errs, st = run(seed, depth, cycles)
        check('lockstep depth %d seed %d' % (depth, seed), not errs, str(errs[:3]))
        # The comparison is only meaningful if the FIFO filled, dropped and drained.
        if depth <= 16:
            check('coverage depth %d seed %d' % (depth, seed),
                  st['drops'] > 0 and st['out'] > 0 and st['full'] > 0, str(st))
        print('depth', depth, 'seed', seed, 'mismatches', len(errs), st)

# Integration: the RX datapath of a LiteEth MAC carries the AE350 FIFO, and the
# MAC's drop counter is fed from it.
from liteeth.mac.core import LiteEthMACCore
from migen.fhdl.structure import _Assign
from gateware.machines.mega138k_ae350.peripherals.ethernet_rgmii import add_mac_timing_buffers


class _PHY(Module):
    dw = 8
    tx_clk_freq = 125e6
    rx_clk_freq = 125e6

    def __init__(self):
        self.sink = stream.Endpoint(eth_phy_description(8))
        self.source = stream.Endpoint(eth_phy_description(8))


mac = LiteEthMACCore(_PHY(), 32, with_sys_datapath=True, with_store_and_forward=True, eth_mtu=128, tx_cdc_depth=8)
add_mac_timing_buffers(mac)
rx = mac.rx_datapath
fifos = [p for p in rx.pipeline if isinstance(p, AE350PacketDropFIFO)]
check('rx pipeline has one AE350PacketDropFIFO', len(fifos) == 1)
check('rx pipeline has no LiteEth PacketDropFIFO', not any(isinstance(p, PacketDropFIFO) for p in rx.pipeline))
check('old FIFO removed from submodules', not any(isinstance(m, PacketDropFIFO) for _, m in rx._submodules))
check('new FIFO is a submodule', any(m is fifos[0] for _, m in rx._submodules))
drives = [st for st in rx._fragment.comb if isinstance(st, _Assign) and st.r is fifos[0].drop]
check('drop counter fed from the new FIFO', len(drives) == 1)
frag = mac.get_fragment()
check('elaborates', frag is not None)

print('RESULT', 'FAIL' if failures else 'PASS', checks, 'checks')
sys.exit(1 if failures else 0)
