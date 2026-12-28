"""Jumbo frames through the router (production buffer sizes).

The router carries frames up to MAX_FRAME_BEATS beats (9232 bytes without FCS: a
9216-byte frame plus a pushed 802.1Q tag): parser lengths, PacketBuffer limit and
admission, L3 forwarding and the VIF MTU, punt to the CPU and CPU inject through
RouterDMA.

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/test_router_jumbo.py
"""
import os
import struct
import sys
import unittest

from migen import *
from migen.sim import passive

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    ACT_FWD_PORT1,
    DMA_FLAG_DIRECT_TX,
    L3_IPV4,
    L3_IPV6,
    MAX_FRAME_BEATS,
    MAX_FRAME_BYTES,
    MODE_L3_ROUTE,
    PUNT_MTU_EXCEEDED,
    ROUTE_FWD_NH,
    TABLE_L3_V4,
    TABLE_L3_V6,
    TABLE_MY_MAC,
    TABLE_NEXTHOP,
    TABLE_VIF,
)
from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import RouteShadow
from gateware.machines.mega138k_ae350.peripherals.router.parser import PacketParser
from gateware.machines.mega138k_ae350.peripherals.router.pkt_buffer import PacketBuffer
from gateware.machines.mega138k_ae350.peripherals.router.router_dma import RouterDMA
from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop
from tests.mega138k_ae350.test_router_phase1 import (
    _beats_to_bytes,
    _build_ipv4_pkt,
    _build_ipv6_udp_pkt,
    _bytes_to_beats,
    _ip_checksum,
    _sim,
)

def _log(msg):
    if os.environ.get('JUMBO_TRACE'):
        print(msg, file=sys.stderr, flush=True)


ROUTER_MAC = b'\x02\xaa\xbb\xcc\xdd\x01'
NH_DMAC = b'\xde\xad\xbe\xef\x11\x22'
NH_SMAC = b'\x02\xaa\xbb\xcc\xdd\x02'


def v4_frame(ip_len, dst=0x0A140101, vlan=None, fill=0x30):
    """IPv4 UDP frame to the router MAC whose IP datagram is ``ip_len`` bytes."""
    payload = bytes((fill + i) & 0xFF for i in range(ip_len - 28))
    f = _build_ipv4_pkt(dmac=ROUTER_MAC, vlan=vlan, dst_ip=dst, proto=17, ttl=64, payload=payload)
    assert len(f) == ip_len + (18 if vlan is not None else 14)
    return f


def expect_routed(f):
    """IPv4 frame after the router: nexthop MACs, untagged, TTL - 1, checksum updated."""
    off = 18 if f[12:14] == b'\x81\x00' else 14
    out = bytearray(NH_DMAC + NH_SMAC + b'\x08\x00' + f[off:])
    out[22] -= 1
    out[24:26] = b'\0\0'
    struct.pack_into('!H', out, 24, _ip_checksum(bytes(out[14:34])))
    return bytes(out)


class TestRouterJumbo(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(MAX_FRAME_BYTES, 9232)
        self.assertGreaterEqual(MAX_FRAME_BYTES, 9216 + 4)
        self.assertEqual(RouterDMA.mtu, 16 + MAX_FRAME_BYTES)
        self.assertEqual(RouterDMA.mtu % 32, 0)
        self.assertEqual(RouterTop.ID_VALUE, 0xAE350D02)

    def test_parser_jumbo_lengths(self):
        """pkt_len and the L3 length check hold for jumbo frames, tagged or not."""
        frames = [v4_frame(9000), v4_frame(9000, vlan=0x000A), v4_frame(MAX_FRAME_BYTES - 18, vlan=7),
                  _build_ipv6_udp_pkt(payload=b'J' * (9000 - 48))]
        got = []
        dut = PacketParser(port_id=0)

        def sample():
            if (yield dut.meta_valid):
                got.append(((yield dut.meta.pkt_len), (yield dut.meta.l3_type), (yield dut.l3_hdr_ok),
                            (yield dut.ip_len)))

        def gen():
            yield dut.snoop_ready.eq(1)
            for frame in frames:
                for word, keep, first, last in _bytes_to_beats(frame):
                    yield dut.snoop_valid.eq(1)
                    yield dut.snoop_data.eq(word)
                    yield dut.snoop_keep.eq(keep)
                    yield dut.snoop_last.eq(int(last))
                    yield
                    yield from sample()
                yield dut.snoop_valid.eq(0)
                yield dut.snoop_last.eq(0)
            for _ in range(PacketParser.LATENCY + 1):
                yield
                yield from sample()

        run_simulation(dut, gen())
        self.assertEqual(got, [(9014, L3_IPV4, 1, 9000), (9018, L3_IPV4, 1, 9000),
                               (MAX_FRAME_BYTES, L3_IPV4, 1, MAX_FRAME_BYTES - 18),
                               (9014, L3_IPV6, 1, 9000)])

    def test_pkt_buffer_jumbo(self):
        """Production PacketBuffer (2048 beats): a maximum frame passes intact and one beat
        more is dropped whole; back-to-back maximum frames at line rate all pass; with the
        egress stalled three 9014-byte frames are stored and the fourth is dropped for room,
        never overwriting; afterwards traffic flows again."""
        dut = PacketBuffer(depth_beats=2048, max_frame_beats=MAX_FRAME_BEATS, meta_depth=32,
                           commit_delay=RouterTop.COMMIT_DELAY)
        f_max = bytes((i * 7) & 0xFF for i in range(MAX_FRAME_BYTES))
        f_over = bytes((i * 5) & 0xFF for i in range(MAX_FRAME_BYTES + 1))
        f_max2 = bytes((i * 11) & 0xFF for i in range(MAX_FRAME_BYTES))
        f_j = [bytes((i + k) & 0xFF for i in range(9014)) for k in range(4)]
        f_small = bytes(range(64))
        received = []
        stall = [False]
        done = [False]
        counters = {}

        def send(frame):
            for word, keep, first, last in _bytes_to_beats(frame):
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq(word)
                yield dut.sink.keep.eq(keep)
                yield dut.sink.first.eq(int(first))
                yield dut.sink.last.eq(int(last))
                yield dut.sink.error.eq(0)
                yield
            yield dut.sink.valid.eq(0)
            yield dut.sink.last.eq(0)
            yield   # one idle cycle: the ingress arbiter's frame gap

        def wait(n):
            for _ in range(n):
                yield

        def tx_gen():
            yield dut.meta_in.action.eq(ACT_FWD_PORT1)
            yield from send(f_max)
            yield from send(f_over)
            yield from send(f_max2)
            yield from send(f_small)
            yield from wait(1500)
            # egress stalled: three fit, the fourth (back to back) is dropped for room
            stall[0] = True
            yield
            for f in f_j:
                yield from send(f)
            yield from wait(50)
            stall[0] = False
            yield from wait(2000)
            yield from send(f_small)
            yield from wait(100)
            for name in ('rx_ok_frames', 'rx_buf_drops', 'rx_err_drops'):
                counters[name] = (yield getattr(dut, name))
            done[0] = True

        def rx_gen():
            cur = []
            while not done[0]:
                yield dut.source.ready.eq(0 if stall[0] else 1)
                yield
                if (yield dut.source.valid) and (yield dut.source.ready):
                    cur.append(((yield dut.source.data), (yield dut.source.keep)))
                    if (yield dut.source.last):
                        received.append(_beats_to_bytes(cur))
                        cur = []

        _sim(dut, [tx_gen(), rx_gen()])
        want = [f_max, f_max2, f_small] + f_j[:3] + [f_small]
        self.assertEqual([len(r) for r in received], [len(w) for w in want])
        self.assertEqual(received, want)
        self.assertEqual(counters, {'rx_ok_frames': 7, 'rx_buf_drops': 1, 'rx_err_drops': 1})

    def test_router_jumbo_route_punt_inject(self):
        """RouterTop with production buffers and RouterDMA: a 9000-byte datagram is routed
        within the VIF MTU and punted (MTU exceeded) above it, the punted frame arrives
        whole in a 9248-byte RX buffer with its length in the header, and the CPU injects a
        maximum frame; a TX descriptor longer than the MTU completes with an error."""
        dut = RouterTop(ram_bytes=1 << 24, min_address=0x100000)
        ddr_mem = {}
        done = [False]
        tx_captured = [[], []]

        def ddr_put_bytes(addr, data):
            padded = data + b'\x00' * ((-len(data)) % 32)
            for off in range(0, len(padded), 32):
                ddr_mem[addr + off] = int.from_bytes(padded[off:off + 32], 'little')

        def ddr_get_bytes(addr, length):
            out = b''
            for off in range(0, (length + 31) // 32 * 32, 32):
                out += ddr_mem.get(addr + off, 0).to_bytes(32, 'little')
            return out[:length]

        def make_desc(buf_addr, capacity, length, flags):
            return struct.pack('<IIII', buf_addr, capacity, length, flags) + b'\x00' * 16

        def apb_write(off, val):
            yield dut.off.eq(off); yield dut.wdata.eq(val); yield dut.write.eq(1)
            yield dut.selected.eq(1); yield dut.commit.eq(0); yield
            self.assertEqual((yield dut.ok), 1, f'APB write rejected at 0x{off:x}')
            yield dut.commit.eq(1); yield
            yield dut.selected.eq(0); yield dut.commit.eq(0); yield dut.write.eq(0); yield

        def apb_read(off):
            yield dut.off.eq(off); yield dut.write.eq(0)
            yield dut.selected.eq(1); yield dut.commit.eq(0); yield
            self.assertEqual((yield dut.ok), 1, f'APB read rejected at 0x{off:x}')
            for _ in range(dut.READ_LATENCY):
                yield
            val = (yield dut.rdata)
            yield dut.selected.eq(0); yield
            return val

        def tbl_raw(table_id, idx, d0, d1=0, d2=0, d3=0, d4=0):
            for off, v in ((0x44, idx), (0x48, d0), (0x4C, d1), (0x58, d2), (0x5C, d3), (0x6C, d4)):
                yield from apb_write(off, v)
            yield from apb_write(0x40, (table_id << 4) | 1)
            for _ in range(40):
                st = yield from apb_read(0x50)
                if st & 2:
                    break
            self.assertTrue(st & 2, f'Table {table_id} write did not complete')

        shadow = RouteShadow()

        def tbl_write(table_id, idx, d0, d1=0, d2=0, d3=0):
            if table_id in (TABLE_L3_V4, TABLE_L3_V6):
                for sub, i, d in shadow.legacy_write(table_id == TABLE_L3_V6, idx, d0, d1, d2):
                    yield from tbl_raw(table_id, (sub << 12) | i, *d)
                return
            yield from tbl_raw(table_id, idx, d0, d1, d2, d3)

        @passive
        def ddr_responder():
            ui = dut.memory.ui
            yield ui.cmd_ready.eq(1); yield ui.wr_data_rdy.eq(1)
            while True:
                yield ui.rd_data_valid.eq(0)
                if (yield ui.cmd_en):
                    addr = (yield ui.addr) << 2
                    if (yield ui.cmd) == 0:
                        if (yield ui.wr_data_en):
                            ddr_mem[addr] = (yield ui.wr_data)
                    else:
                        val = ddr_mem.get(addr, 0)
                        yield
                        yield ui.rd_data.eq(val); yield ui.rd_data_valid.eq(1)
                yield

        sfp_queue = []

        @passive
        def sfp_driver():
            ep = dut.sfp_rx[0]
            while True:
                if sfp_queue:
                    for word, keep, first, last in _bytes_to_beats(sfp_queue.pop(0)):
                        yield ep.valid.eq(1); yield ep.data.eq(word); yield ep.keep.eq(keep)
                        yield ep.first.eq(int(first)); yield ep.last.eq(int(last)); yield ep.error.eq(0)
                        yield
                        while not (yield ep.ready):
                            yield
                    yield ep.valid.eq(0); yield ep.last.eq(0)
                yield

        @passive
        def sfp_capture(port):
            ep = dut.sfp_tx[port]
            cur = []
            while True:
                yield ep.ready.eq(1)
                yield
                if (yield ep.valid):
                    cur.append(((yield ep.data), (yield ep.keep)))
                    if (yield ep.last):
                        tx_captured[port].append(_beats_to_bytes(cur))
                        cur = []

        def wait(cond, cycles, what):
            for n in range(cycles):
                if (yield from cond()):
                    return
                if n % 500 == 0:
                    _log(f'{what}: {n} cycles, tx {[len(c) for c in tx_captured]}')
                yield
            self.fail(f'timeout: {what}')

        def main_gen():
            yield from tbl_write(TABLE_MY_MAC, 0, int.from_bytes(ROUTER_MAC[0:4], 'little'),
                                 int.from_bytes(ROUTER_MAC[4:6], 'little'))
            # VIF 0: SFP0 untagged -> vif 1; VIF 1: SFP0 VLAN 10 -> vif 2 (vrf 0, L3)
            yield from tbl_write(TABLE_VIF, 0, 1 | (1 << 16) | (1 << 28), 1500)
            yield from tbl_write(TABLE_VIF, 1, 1 | (1 << 2) | (10 << 4) | (2 << 16) | (1 << 28), 1500)
            # VIF 3: SFP1 untagged (output of nexthop 3), L3 MTU 9000
            yield from tbl_write(TABLE_VIF, 3, 1 | (1 << 1) | (3 << 16) | (1 << 28), 9000)
            yield from tbl_write(TABLE_NEXTHOP, 3, int.from_bytes(NH_DMAC[0:4], 'little'),
                                 int.from_bytes(NH_DMAC[4:6] + NH_SMAC[0:2], 'little'),
                                 int.from_bytes(NH_SMAC[2:6], 'little'), 1 | (3 << 1))
            yield from tbl_write(TABLE_L3_V4, 0, 0x0A140000, 0xFFFF0000, 1 | (ROUTE_FWD_NH << 1) | (3 << 8))

            tx_ring, rx_ring = 0x100000, 0x101000
            rx_bufs = [0x110000 + 0x4000 * i for i in range(4)]
            for i, b in enumerate(rx_bufs):
                ddr_put_bytes(rx_ring + 32 * i, make_desc(b, RouterDMA.mtu, 0, 1 << 31))
            yield from apb_write(0x88, tx_ring)
            yield from apb_write(0x8C, rx_ring)
            yield from apb_write(0x90, 3)
            yield from apb_write(0x80, 1)
            yield from apb_write(0x08, MODE_L3_ROUTE)

            _log('tables done')
            # 1. routed: 9000-byte datagrams untagged and tagged (the tag is popped)
            f1, f2 = v4_frame(9000), v4_frame(9000, vlan=10, fill=0x41)
            sfp_queue.extend([f1, f2])

            def n_tx1():
                return len(tx_captured[1]) >= 2
                yield
            yield from wait(n_tx1, 4000, 'routed jumbo frames')
            self.assertEqual(tx_captured[1][0].hex(), expect_routed(f1).hex())
            self.assertEqual(tx_captured[1][1].hex(), expect_routed(f2).hex())

            _log('routed ok')
            # 2. above the VIF MTU: punted (MTU exceeded) with the whole frame
            yield from tbl_write(TABLE_VIF, 3, 1 | (1 << 1) | (3 << 16) | (1 << 28), 8999)
            sfp_queue.append(f1)

            def rx_done():
                return (yield from apb_read(0x9C)) >= 1
            yield from wait(rx_done, 8000, 'punted jumbo frame')
            d = ddr_get_bytes(rx_ring, 32)
            buf, cap, length, flags = struct.unpack('<IIII', d[:16])
            self.assertEqual((flags >> 29) & 7, 0b010, hex(flags))   # done, no error, not owned
            self.assertEqual(length, 16 + len(f1))
            data = ddr_get_bytes(buf, length)
            w0 = int.from_bytes(data[0:4], 'little')
            self.assertEqual(w0 & 3, 0)                              # in_port SFP0
            self.assertEqual((w0 >> 8) & 0xF, PUNT_MTU_EXCEEDED)
            self.assertEqual((w0 >> 16) & 0x3FFF, len(f1))           # pkt_len (14 bits)
            self.assertEqual(data[16:].hex(), f1.hex())
            self.assertEqual(len(tx_captured[1]), 2)

            _log('punt ok')
            # 3. CPU inject of a maximum frame (direct TX out SFP1), then a too-long descriptor
            f_max = bytes((i * 3) & 0xFF for i in range(MAX_FRAME_BYTES))
            hdr = struct.pack('<IIII', (1 << 2) | (DMA_FLAG_DIRECT_TX << 4), 0, 0, 0)
            ddr_put_bytes(0x120000, hdr + f_max)
            ddr_put_bytes(tx_ring, make_desc(0x120000, RouterDMA.mtu, 16 + len(f_max), 1 << 31))
            ddr_put_bytes(0x128000, hdr + f_max + b'!')
            ddr_put_bytes(tx_ring + 32, make_desc(0x128000, RouterDMA.mtu + 32, 16 + len(f_max) + 1, 1 << 31))
            yield from apb_write(0x94, 2)

            def tx_done():
                return (yield from apb_read(0x98)) >= 2
            yield from wait(tx_done, 12000, 'inject completions')
            for _ in range(800):
                yield
            self.assertEqual(len(tx_captured[1]), 3)
            self.assertEqual(tx_captured[1][2].hex(), f_max.hex())
            f0 = struct.unpack('<IIII', ddr_get_bytes(tx_ring, 16))[3]
            f1_ = struct.unpack('<IIII', ddr_get_bytes(tx_ring + 32, 16))[3]
            self.assertEqual((f0 >> 29) & 7, 0b010, hex(f0))
            self.assertEqual((f1_ >> 29) & 7, 0b011, hex(f1_))       # done with error
            self.assertEqual(len(tx_captured[0]), 0)
            done[0] = True

        _sim(
            dut,
            {'sys': [main_gen()], 'ddr': [ddr_responder()],
             'eth_xgmac': [sfp_driver(), sfp_capture(0), sfp_capture(1)]},
            clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13},
        )


if __name__ == '__main__':
    unittest.main()
