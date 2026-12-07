"""CPU DDR port next-block prefetch: every read returns the current memory.

DDR3AHB with ``prefetch=True`` against an in-order DDR model that accepts
several reads and returns each after a random latency, with the data it held
when the read was accepted. Random sequential streams (cache line fills) mix
with random reads, CPU writes near the streams, and writes by another master
that update memory while the CPU is idle and then pulse the arbiter's write
snoop. A prefetch already in flight or buffered for such a block must not be
returned afterwards.

Run: python tests/mega138k_ae350/test_ddr3_prefetch.py   (exit code 0 = pass)
"""
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from migen import *
from migen.sim import run_simulation, passive
from litex.soc.interconnect.ahb import AHBInterface
from litex.gen import LiteXModule
from gateware.machines.mega138k_ae350.ddr3_ahb import DDR3AHB, DDR3UI
from test_ddr3_ahb import StubFIFO, ahb

BASE = 0x2000


class DUT(LiteXModule):
    def __init__(self, prefetch):
        self.bus = AHBInterface(data_width=64, address_width=32)
        self.ui = DDR3UI()
        self.ready = Signal(reset=1)
        self.ddr = DDR3AHB(self.bus, self.ui, ready_i=self.ready, base=BASE, size=1 << 20,
                           response_timeout=4000, ui_timeout=2000, fifo_cls=StubFIFO,
                           prefetch=prefetch)


def word(mem, off):
    return (mem.get(off >> 5, 0) >> (32 * ((off >> 2) & 7))) & 0xffffffff


def run(seed, prefetch=True, ops=500):
    rng = random.Random(seed)
    dut = DUT(prefetch)
    ui = dut.ui
    eng = dut.ddr.ui
    mem = {}                          # block -> 256-bit line
    stats = {"reads": 0, "max_fly": 0}
    fails = []

    @passive
    def ddr():
        queue = []                    # (ready_cycle, data) in issue order
        cycle = 0
        ready = 1
        yield ui.cmd_ready.eq(1)
        yield ui.wr_data_rdy.eq(1)
        while True:
            if ready and (yield ui.cmd_en):
                blk = (yield ui.addr) >> 3
                if (yield ui.cmd) == 0:
                    data = yield ui.wr_data
                    mask = yield ui.wr_data_mask
                    line = mem.get(blk, 0)
                    for b in range(32):
                        if not (mask >> b) & 1:
                            line = (line & ~(0xff << 8 * b)) | (((data >> 8 * b) & 0xff) << 8 * b)
                    mem[blk] = line
                else:
                    lat = rng.randint(8, 40)
                    queue.append((max(cycle + lat, queue[-1][0] + 1 if queue else 0), mem.get(blk, 0)))
                    stats["max_fly"] = max(stats["max_fly"], len(queue))
            yield ui.rd_data_valid.eq(0)
            if queue and queue[0][0] <= cycle:
                yield ui.rd_data.eq(queue.pop(0)[1])
                yield ui.rd_data_valid.eq(1)
            ready = 1 if rng.random() < 0.7 else 0
            yield ui.cmd_ready.eq(ready)
            yield
            cycle += 1

    def read(off):
        expect = word(mem, off)
        r, d = yield from ahb(dut.bus, False, BASE + off, timeout=4000)
        stats["reads"] += 1
        if r != 0 or (d & 0xffffffff) != expect:
            fails.append((seed, hex(off), r, hex(d & 0xffffffff), hex(expect)))

    def write(off, value):
        r, _ = yield from ahb(dut.bus, True, BASE + off, value, timeout=4000)
        if r != 0:
            fails.append((seed, "write", hex(off), r))

    def other_master_write(blk):
        # The arbiter publishes the write one cycle after accepting it.
        mem[blk] = rng.getrandbits(256)
        yield
        yield eng.snoop_valid.eq(1)
        yield eng.snoop_blk.eq(blk)
        yield
        yield eng.snoop_valid.eq(0)
        for _ in range(3):
            yield

    def tb():
        for blk in range(80):
            mem[blk] = rng.getrandbits(256)
        pos = 0
        for _ in range(ops):
            r = rng.random()
            if r < 0.45:
                # Cache line fill of the next block of the current stream.
                yield from read(pos * 32 + 8 * rng.randint(0, 3))
                pos = pos + 1 if pos < 70 else rng.randint(0, 20)
            elif r < 0.55:
                pos = rng.randint(0, 70)
            elif r < 0.65:
                yield from read(rng.randint(0, 79) * 32 + 8 * rng.randint(0, 3))
            elif r < 0.78:
                yield from write(rng.choice([pos, pos + 1, pos - 1, rng.randint(0, 79)]) % 80 * 32
                                 + 8 * rng.randint(0, 3), rng.getrandbits(32))
            elif r < 0.9:
                yield from other_master_write(rng.choice([pos, pos + 1, rng.randint(0, 79)]) % 80)
            else:
                for _ in range(rng.randint(1, 60)):
                    yield
        for _ in range(8):
            yield
        # Debug counters: cpu_rd, ..., cpu_pf_hit (3), ..., cpu_pf_issue (5).
        stats["hits"] = yield eng.perf[3]
        stats["issued"] = yield eng.perf[5]

    run_simulation(dut, {"sys": tb(), "ddr": ddr()}, clocks={"sys": 10, "ddr": 10})
    return fails, stats


def main():
    fails = []
    total = {"reads": 0, "max_fly": 0, "hits": 0, "issued": 0}
    for seed in range(6):
        f, st = run(seed)
        fails += f
        for k in ("reads", "hits", "issued"):
            total[k] += st[k]
        total["max_fly"] = max(total["max_fly"], st["max_fly"])
    f, st = run(100, prefetch=False, ops=200)
    fails += f
    print("reads", total["reads"], "prefetch hits", total["hits"], "issued", total["issued"],
          "max reads in flight", total["max_fly"])
    for f in fails[:10]:
        print("FAIL", f)
    ok = not fails and total["max_fly"] >= 2 and total["hits"] > total["reads"] // 10
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
