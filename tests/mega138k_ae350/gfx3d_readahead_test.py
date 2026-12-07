"""GFX3D read-ahead: every engine read returns what a serial engine would see.

A randomized engine announces streams and walks them sequentially. It mixes
in direct reads, writes (some inside a stream's prefetched range) and
restarts. The port model has random backpressure and returns reads in order
after a random latency. Each read must return the memory value at the time
the engine issued it.
"""
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from migen.sim import passive, run_simulation
from gateware.machines.mega138k_ae350.peripherals.gfx3d_readahead import Gfx3DReadAhead


def value(blk, version):
    return (blk << 32) | (version << 8) | 0xA5


class Gfx3DReadAheadTest(unittest.TestCase):
    def _run(self, seed, ops=600):
        dut = Gfx3DReadAhead()
        rng = random.Random(seed)
        mem = {}
        stats = {"hits": 0, "prefetch": 0, "reads": 0, "max_fly": 0, "port_reads": 0}
        done = []

        @passive
        def port():
            # Each cycle: sample this cycle's handshake, then drive the next.
            queue = []  # (ready_cycle, data), in issue order
            cycle = 0
            free = False
            while True:
                if free and (yield dut.p_cmd_en):
                    blk = yield dut.p_blk
                    if (yield dut.p_cmd):
                        lat = rng.randint(4, 24)
                        queue.append((max(cycle + lat, queue[-1][0] + 1 if queue else 0),
                                      mem.get(blk, value(blk, 0))))
                        stats["max_fly"] = max(stats["max_fly"], len(queue))
                    else:
                        mem[blk] = yield dut.p_wdata
                stats["hits"] += (yield dut.ev_hit)
                stats["prefetch"] += (yield dut.ev_prefetch)
                free = rng.random() < 0.7
                yield dut.p_free.eq(free)
                yield dut.p_rd_valid.eq(0)
                if queue and queue[0][0] <= cycle and rng.random() < 0.8:
                    _, data = queue.pop(0)
                    yield dut.p_rd_data.eq(data)
                    yield dut.p_rd_valid.eq(1)
                yield
                cycle += 1

        def request(cmd, blk, wdata=0):
            yield dut.e_cmd_en.eq(1)
            yield dut.e_cmd.eq(cmd)
            yield dut.e_blk.eq(blk)
            yield dut.e_wdata.eq(wdata)
            yield
            while not (yield dut.e_ready):
                yield
            yield dut.e_cmd_en.eq(0)
            yield

        def read(blk):
            # The engine's view: all of its earlier writes are visible.
            expect = engine_view.get(blk, value(blk, 0))
            yield from request(1, blk)
            for _ in range(2000):
                if (yield dut.e_rd_valid):
                    break
                yield
            else:
                self.fail(f"read of {blk:#x} never returned")
            got = yield dut.e_rd_data
            self.assertEqual(got, expect, f"seed {seed} blk {blk:#x}")
            stats["reads"] += 1
            yield

        def write(blk):
            nonlocal version
            version += 1
            engine_view[blk] = value(blk, version)
            yield from request(0, blk, value(blk, version))

        def hint(which, blk, cnt):
            sig = (dut.hint_a, dut.hint_a_blk, dut.hint_a_cnt) if which == "a" else \
                  (dut.hint_b, dut.hint_b_blk, dut.hint_b_cnt)
            yield sig[0].eq(1); yield sig[1].eq(blk); yield sig[2].eq(cnt)
            yield
            yield sig[0].eq(0)

        engine_view = {}
        version = 0

        def engine():
            yield dut.enable.eq(1)
            yield
            a_base = 0x1000
            a_pos, a_end = a_base, a_base + 200
            # Odd seeds announce a count beyond the 16-bit stream counter.
            yield from hint("a", a_base, 200 if seed % 2 else 1 << 20)
            b_pos = b_end = 0
            for _ in range(ops):
                r = rng.random()
                if r < 0.35 and a_pos < a_end:
                    yield from read(a_pos); a_pos += 1
                elif r < 0.6 and b_pos < b_end:
                    yield from read(b_pos); b_pos += 1
                elif r < 0.68:
                    # New B stream (blit row / TMEM), sometimes overestimated.
                    b_pos = rng.choice([0x2000, 0x2003, 0x3000 + rng.randint(0, 40)])
                    n = rng.randint(1, 12)
                    b_end = b_pos + n
                    yield from hint("b", b_pos, n + rng.randint(0, 2))
                elif r < 0.8:
                    # Write, often just ahead of a stream's head.
                    base = rng.choice([a_pos, b_pos, 0x5000])
                    yield from write(base + rng.randint(0, 5))
                elif r < 0.9:
                    yield from read(rng.choice([0x5000, a_pos + 2, b_pos + 1]) + rng.randint(0, 3))
                else:
                    for _ in range(rng.randint(1, 30)):
                        yield
            yield dut.enable.eq(0)
            for _ in range(400):
                if not (yield dut.busy):
                    break
                yield
            else:
                self.fail("read-ahead did not drain")
            done.append(True)

        run_simulation(dut, [port(), engine()])
        self.assertTrue(done)
        return stats

    def test_random_streams(self):
        total = {"hits": 0, "prefetch": 0, "reads": 0, "max_fly": 0}
        for seed in range(6):
            st = self._run(seed)
            for k in ("hits", "prefetch", "reads"):
                total[k] += st[k]
            total["max_fly"] = max(total["max_fly"], st["max_fly"])
        print("PASS GFX3D read-ahead:", total, flush=True)
        self.assertGreater(total["hits"], total["reads"] // 4)
        self.assertGreaterEqual(total["max_fly"], 4)


if __name__ == "__main__":
    unittest.main()
