"""The router and the 10G MAC path must not use asynchronous-read Memory ports.

GW5AST has no distributed RAM. GowinSynthesis merged an asynchronous-read 1-bit Memory
that shared a FIFO storage's write port into the storage block RAM and retimed its read
one cycle early, so an entry written into an empty FIFO and read in the next cycle came
out stale on the board (PacketBuffer descriptor FIFO, Dec 2026). Simulation models a true
asynchronous read and cannot show it, so this checks the structure instead: keep such
state in flip-flops (a Signal list with a read multiplexer).

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python -m unittest tests/mega138k_ae350/test_no_async_ram.py
"""
import unittest

from migen import Memory

from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop
from gateware.machines.mega138k_ae350.peripherals.router.pkt_buffer import PacketBuffer
from gateware.machines.mega138k_ae350.peripherals.router.layout import MAX_FRAME_BEATS


# Standalone first-word-fall-through stream.SyncFIFOs (their own write port, no block RAM
# to merge into), in the design since before r70 and proven with board traffic.
ALLOWED = {'dma.punt_q.fifo', 'tun.queue.side_fifo.fifo'}


def async_read_memories(module):
    """Submodule paths of the Memory objects in ``module`` with an asynchronous read port,
    except the allowed ones."""
    module.get_fragment()
    found = []

    seen = set()

    def walk(m, path):
        # children first: a parent fragment also lists its submodules' specials, so a
        # Memory is reported at the deepest module that holds it
        for name, sub in m._submodules:
            walk(sub, f'{path}.{name}' if path else name)
        for special in m._fragment.specials:
            if (isinstance(special, Memory) and id(special) not in seen
                    and any(p.async_read for p in special.ports)):
                seen.add(id(special))
                found.append(path)
    walk(module, '')
    return sorted(set(found) - ALLOWED)


class TestNoAsyncRAM(unittest.TestCase):
    def test_packet_buffer(self):
        dut = PacketBuffer(depth_beats=2048, max_frame_beats=MAX_FRAME_BEATS, meta_depth=32, commit_delay=13)
        self.assertEqual(async_read_memories(dut), [])

    def test_router_top(self):
        self.assertEqual(async_read_memories(RouterTop(ram_bytes=1 << 24)), [])


if __name__ == '__main__':
    unittest.main()
