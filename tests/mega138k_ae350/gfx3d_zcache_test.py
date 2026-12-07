"""GFX3D Z row cache: eviction, parked-row hits and barrier write-back.

Overlapping constant-Z triangles cover a 48-row target, so rows sharing a
cache slot (y mod z_rows) evict each other and the closing barrier writes back
several dirty slots.  The reference is independent of the Z path: each
triangle's coverage comes from a Z-disabled render, and the depth composite
(Z_LESS) is computed in Python.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from migen.sim import passive, run_simulation
from gateware.machines.mega138k_ae350 import address_map as amap
from gateware.machines.mega138k_ae350.peripherals.gfx2d import Gfx2D
from gateware.machines.mega138k_ae350.peripherals.gfx3d_cmd import PERF_COUNTERS
from tests.mega138k_ae350.gfx3d_soc_csr_test import (
    encode_set_target, encode_clear, encode_trap, encode_end, rgb888_to_565)
from tests.mega138k_ae350.gfx3d_stage3_raster_test import setup_triangle_traps

W, H = 48, 48
STRIDE = 96          # 48 px * 2 bytes, 32-byte aligned
CMD, FB, ZB = 0x02000, 0x10000, 0x30000
Z_LESS = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 5)
COLOR_ONLY = 1 << 5

# (vertices, z, rgb); distinct Z so the composite has no ties.
TRIS = [
    (((2, 1), (40, 6), (10, 46)), 0x6000, (255, 0, 0)),
    (((30, 2), (46, 40), (4, 22)), 0x4000, (0, 255, 0)),
    (((6, 10), (44, 14), (20, 47)), 0x5000, (0, 0, 255)),
    (((20, 3), (28, 3), (24, 9)), 0x3000, (255, 255, 0)),    # revisits evicted top rows
    (((1, 30), (47, 33), (12, 44)), 0x5800, (255, 0, 255)),
]


def traps_for(verts, z, rgb):
    r, g, b = rgb
    out = []
    pts = [(x, y, z, 0, 0, 1, r, g, b) for (x, y) in verts]
    for t in setup_triangle_traps(pts, clip=(0, 0, W, H), gouraud=0):
        out.append(encode_trap(t))
    return out


class _H:
    pass


class Gfx3DZCacheTest(unittest.TestCase):
    def _bench(self, body, perf=True):
        """Run ``body(h)`` (a generator) against a Gfx2D + DDR model."""
        dut = Gfx2D(ddr_size=1 << 20, perf=perf)
        mem = {}
        trace = []

        def write_cmdlist(lists):
            words = [w for wl in lists for w in wl]
            for i in range(0, len(words), 8):
                mem[CMD + i * 4] = sum((words[i + j] & 0xFFFFFFFF) << (32 * j) for j in range(8))
            return len(words) * 4

        def rd16(base, x, y):
            p = base + y * STRIDE + x * 2
            return (mem.get(p & ~31, 0) >> (8 * (p & 31))) & 0xFFFF

        def apb(off, val=None):
            yield dut.selected.eq(1)
            yield dut.write.eq(val is not None)
            yield dut.off.eq(off)
            if val is not None:
                yield dut.wdata.eq(val)
            yield dut.commit.eq(0)
            yield
            if val is not None:
                yield dut.commit.eq(1)
                yield
                yield dut.commit.eq(0)
            r = yield dut.rdata
            yield dut.selected.eq(0)
            yield dut.write.eq(0)
            return r

        @passive
        def ddr():
            # Reads queue and return in order 13 cycles after acceptance;
            # the data is the memory at acceptance.
            yield dut.ui.cmd_ready.eq(1)
            yield dut.ui.wr_data_rdy.eq(1)
            queue = []
            cycle = 0
            while True:
                en = yield dut.ui.cmd_en
                cmd = yield dut.ui.cmd
                if en and cmd == 0 and (yield dut.ui.wr_data_en):
                    a = (yield dut.ui.addr) << 2
                    d = yield dut.ui.wr_data
                    m = yield dut.ui.wr_data_mask
                    trace.append(("W", a))
                    beat = mem.get(a, 0)
                    for b in range(32):
                        if not (m >> b) & 1:
                            beat = (beat & ~(0xFF << 8 * b)) | (((d >> 8 * b) & 0xFF) << 8 * b)
                    mem[a] = beat
                elif en and cmd == 1:
                    a = (yield dut.ui.addr) << 2
                    trace.append(("R", a))
                    queue.append((max(cycle + 12, queue[-1][0] + 1 if queue else 0), mem.get(a, 0)))
                if queue and queue[0][0] <= cycle:
                    yield dut.ui.rd_data.eq(queue.pop(0)[1])
                    yield dut.ui.rd_data_valid.eq(1)
                else:
                    yield dut.ui.rd_data_valid.eq(0)
                yield
                cycle += 1

        def run(lists, tag):
            reg = amap.GFX3D_REGS
            n = write_cmdlist(lists)
            yield from apb(reg["CMD_ADDR"], CMD)
            yield from apb(reg["CMD_BYTES"], n)
            yield from apb(reg["CTRL"], 1)
            for i in range(20000):
                st = yield from apb(reg["STATUS"])
                if not st & 1:
                    break
            else:
                self.fail(f"GFX3D timed out ({tag})")
            print(f"  {tag}: status 0x{st:x} after {i} polls", flush=True)
            self.assertEqual(st & 0x7, 0x2, f"status 0x{st:x}")

        h = _H()
        h.run, h.rd16, h.apb, h.trace, h.mem = run, rd16, apb, trace, mem
        run_simulation(dut, {"sys": body(h), "ddr": ddr()}, clocks={"sys": 20, "ddr": 10})

    def test_multi_row_cache_matches_composite(self):
        def cpu(h):
            run, rd16, trace = h.run, h.rd16, h.trace
            cover = []
            for verts, z, rgb in TRIS:
                yield from run([
                    encode_set_target(FB, STRIDE, W, H, 0, 0, 0, COLOR_ONLY),
                    encode_clear(0, 0, W, H, 0x0000, 0xFFFF, clear_color=1, clear_z=0),
                    *traps_for(verts, z, rgb),
                    encode_end(),
                ], f"cover {len(cover)}")
                cover.append({(x, y) for y in range(H) for x in range(W) if rd16(FB, x, y)})
                self.assertTrue(cover[-1], "triangle covers no pixels")
            # Rows >= z_rows apart must actually be drawn in one submission.
            ys = {y for c in cover for (_, y) in c}
            self.assertGreater(max(ys) - min(ys), 32)

            trace.clear()
            yield from run([
                encode_set_target(FB, STRIDE, W, H, 0, ZB, STRIDE, Z_LESS),
                encode_clear(0, 0, W, H, 0x0000, 0xFFFF, clear_color=1, clear_z=1),
                *[w for verts, z, rgb in TRIS for w in traps_for(verts, z, rgb)],
                # Redraw the first triangle: equal Z fails Z_LESS everywhere.
                *traps_for(*TRIS[0]),
                encode_end(),
            ], "z composite")
            bad = []
            for y in range(H):
                for x in range(W):
                    best = None
                    for (verts, z, rgb), c in zip(TRIS, cover):
                        if (x, y) in c and (best is None or z < best[0]):
                            best = (z, rgb888_to_565(*rgb))
                    ez, ec = best if best else (0xFFFF, 0)
                    gz, gc = rd16(ZB, x, y), rd16(FB, x, y)
                    if (gz, gc) != (ez, ec):
                        bad.append(((x, y), hex(gz), hex(ez), hex(gc), hex(ec)))
            self.assertEqual(bad[:6], [], f"{len(bad)} mismatching pixels")
            zr = [a for op, a in trace if op == "R" and ZB <= a < ZB + H * STRIDE]
            print(f"PASS GFX3D Z cache: {len(zr)} Z block reads, {len(set(zr))} distinct")

        self._bench(cpu)

    def test_perf_counters(self):
        reg = amap.GFX3D_REGS
        perf_off = reg["CYCLES"] + 4

        def counters(h):
            out = {}
            for k, name in enumerate(PERF_COUNTERS):
                yield from h.apb(perf_off, k)
                out[name] = yield from h.apb(perf_off)
            return out

        def cpu(h):
            yield from h.apb(perf_off, 1 << 31)          # clear
            # Two rows, so the second triangle finds both still cached even
            # with the smallest (2-row) cache.
            quad = [((4, 2), (20, 2), (20, 4)), ((4, 2), (20, 4), (4, 4))]
            h.trace.clear()
            yield from h.run([
                encode_set_target(FB, STRIDE, W, H, 0, ZB, STRIDE, Z_LESS),
                encode_clear(0, 0, 32, 16, 0x0000, 0xFFFF, clear_color=1, clear_z=1),
                *[w for v in quad for w in traps_for(v, 0x4000, (0, 255, 0))],
                encode_end(),
            ], "perf")
            c = yield from counters(h)
            pix = yield from h.apb(reg["PIXELS_OUT"])
            cyc = yield from h.apb(reg["CYCLES"])
            zrd = [a for op, a in h.trace if op == "R" and ZB <= a < ZB + H * STRIDE]
            zwr = [a for op, a in h.trace if op == "W" and ZB <= a < ZB + H * STRIDE]
            print("  perf", c, "PIXELS_OUT", pix, "CYCLES", cyc,
                  "trace Z reads/writes", len(zrd), len(zwr), flush=True)
            self.assertEqual(c["pixels"], pix)
            self.assertLessEqual(abs(c["busy"] - cyc), 4)
            # Each engine Z read is a direct port read or a consumed next-row
            # prefetch; unused prefetches add port reads.
            self.assertLessEqual(c["z_reads"], len(zrd))
            self.assertGreater(c["z_reads"], 0)
            reads = [a for op, a in h.trace if op == "R"]
            # Engine reads; the read-ahead also prefetches, so the port sees
            # at least as many. A read waits at most one model latency plus
            # the request and response stages.
            self.assertGreater(c["rd_reads"], 0)
            self.assertLessEqual(c["rd_reads"], len(reads))
            self.assertLessEqual(c["rd_inflight"], 18 * c["rd_reads"])
            # Clear writes Z directly; the rest are Z flushes.
            self.assertLessEqual(c["z_writes"], len(zwr))
            self.assertGreater(c["z_writes"], 0)
            self.assertGreater(c["z_hits"], 0)          # second triangle reuses rows
            self.assertLessEqual(c["z_hits"], c["z_lookups"])
            self.assertGreater(c["run_trap"], c["pixels"])
            # Command beats after the first come from the read-ahead.
            self.assertGreater(c["ra_hits"], 0)
            self.assertLessEqual(c["ra_hits"], c["rd_reads"])
            self.assertGreaterEqual(c["ra_prefetch"], c["ra_hits"])
            parts = sum(c[n] for n in ("run_trap", "fetch_wait", "fetch_other", "z_all",
                                       "clear", "tmem_blit", "barrier"))
            self.assertLessEqual(parts, c["busy"] + 2)
            # Counters accumulate across submissions until cleared.
            yield from h.run([encode_end()], "perf2")
            c2 = yield from counters(h)
            self.assertGreater(c2["busy"], c["busy"])
            self.assertEqual(c2["pixels"], c["pixels"])
            yield from h.apb(perf_off, 1 << 31)
            yield from h.run([encode_end()], "perf3")
            c3 = yield from counters(h)
            self.assertLess(c3["busy"], c2["busy"] - c["busy"] + 8)
            self.assertEqual(c3["pixels"], 0)
            print("PASS GFX3D perf counters", flush=True)

        self._bench(cpu)


    def test_perf_disabled(self):
        """Without the counters the perf window reads all ones."""
        perf_off = amap.GFX3D_REGS["CYCLES"] + 4

        def cpu(h):
            for k in (0, 5, len(PERF_COUNTERS) - 1):
                yield from h.apb(perf_off, k)
                self.assertEqual((yield from h.apb(perf_off)), 0xFFFFFFFF)
            yield from h.run([encode_end()], "no perf")
            self.assertEqual((yield from h.apb(perf_off)), 0xFFFFFFFF)

        self._bench(cpu, perf=False)


if __name__ == "__main__":
    unittest.main()
