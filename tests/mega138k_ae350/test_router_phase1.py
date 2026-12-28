"""Unit and end-to-end Migen simulations for Phase 1 Dual-10G Router RTL.

Covers:
1. PacketParser (Eth II, 802.1Q, ARP, IPv4 TCP/UDP/VXLAN, IPv6 UDP, broadcast)
2. PacketBuffer (Store-and-Forward atomic bad-FCS rollback, ACT_DROP, zero-bubble stream)
3. PacketRewriter (DMAC/SMAC rewrite, VLAN swap, IPv4 TTL-1 + RFC 1624 csum, IPv6 HopLimit-1)
4. RouterTop full multi-clock integration (sys + ddr + eth_xgmac):
   - APB CSR + formal sd_cdc.crossing() table command CDC
   - Dual-port wire-speed bridge with bad-FCS abort
   - RouterDMA Punt (16B header prepend -> DDR3 RX ring + PLIC IRQ)
   - RouterDMA Inject (DDR3 TX ring -> 16B header strip -> DIRECT_TX & PIPELINE_INJECT)
"""
import struct
import unittest

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import passive, run_simulation


def _sim(dut, *args, **kwargs):
    """Run Migen simulation, patching write-only Memory ports for pinned MemoryToArray."""
    fragment = dut.get_fragment()
    for special in fragment.specials:
        if isinstance(special, Memory):
            for port in special.ports:
                if port.dat_r is None:
                    port.dat_r = Signal(special.width)
    run_simulation(fragment, *args, **kwargs)

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    ACT_DROP,
    ACT_FWD_PORT1,
    DMA_FLAG_DIRECT_TX,
    L3_ARP,
    L3_IPV4,
    L3_IPV6,
    MODE_BRIDGE_CROSS,
    MODE_L2_ARP_PUNT,
    PUNT_ARP_ND,
    TUN_NONE,
    VLAN_OP_SWAP,
)
from gateware.machines.mega138k_ae350.peripherals.router.parser import PacketParser
from gateware.machines.mega138k_ae350.peripherals.router.pkt_buffer import PacketBuffer
from gateware.machines.mega138k_ae350.peripherals.router.rewriter import PacketRewriter
from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop


def _ip_checksum(hdr: bytes) -> int:
    s = 0
    for i in range(0, len(hdr), 2):
        s += (hdr[i] << 8) | hdr[i + 1]
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def _build_ipv4_pkt(
    dmac=b'\x00\x11\x22\x33\x44\x55',
    smac=b'\x66\x77\x88\x99\xaa\xbb',
    vlan=None,
    src_ip=0xC0A80102,
    dst_ip=0x0A000001,
    proto=6,
    ttl=64,
    sport=12345,
    dport=443,
    tcp_flags=0x12,
    payload=b'HELLO_ROUTER_10G!',
):
    eth = bytearray(dmac + smac)
    if vlan is not None:
        eth += struct.pack('!HH', 0x8100, vlan & 0xFFFF)
    eth += struct.pack('!H', 0x0800)

    if proto == 6:
        l4 = struct.pack('!HHIIBBHHH', sport, dport, 1, 2, 0x50, tcp_flags, 4096, 0, 0) + payload
    else:
        l4 = struct.pack('!HHHH', sport, dport, 8 + len(payload), 0) + payload

    total_len = 20 + len(l4)
    ip_hdr = bytearray(struct.pack('!BBHHHBBHII', 0x45, 0, total_len, 0x1234, 0, ttl, proto, 0, src_ip, dst_ip))
    csum = _ip_checksum(bytes(ip_hdr))
    struct.pack_into('!H', ip_hdr, 10, csum)
    return bytes(eth + ip_hdr + l4)


def _build_ipv6_udp_pkt(
    dmac=b'\x00\x11\x22\x33\x44\x55',
    smac=b'\x66\x77\x88\x99\xaa\xbb',
    hop_limit=64,
    sport=51820,
    dport=4789,
    payload=b'IPV6_VXLAN_TEST',
):
    eth = dmac + smac + struct.pack('!H', 0x86DD)
    l4 = struct.pack('!HHHH', sport, dport, 8 + len(payload), 0) + payload
    src6 = bytes.fromhex('20010db8000000000000000000000001')
    dst6 = bytes.fromhex('20010db8000000000000000000000002')
    ip6 = struct.pack('!IHBB', 0x60000000, len(l4), 17, hop_limit) + src6 + dst6
    return eth + ip6 + l4


def _build_arp_bcast():
    eth = b'\xff\xff\xff\xff\xff\xff' + b'\xaa\xbb\xcc\xdd\xee\xff' + struct.pack('!H', 0x0806)
    arp = struct.pack('!HHBBH6s4s6s4s', 1, 0x0800, 6, 4, 1,
                      b'\xaa\xbb\xcc\xdd\xee\xff', b'\xc0\xa8\x01\x01',
                      b'\x00' * 6, b'\xc0\xa8\x01\xfe')
    return eth + arp + b'\x00' * 18


def _bytes_to_beats(frame: bytes):
    beats = []
    n = len(frame)
    for off in range(0, n, 16):
        chunk = frame[off:off + 16]
        keep = (1 << len(chunk)) - 1
        word = int.from_bytes(chunk.ljust(16, b'\x00'), 'little')
        beats.append((word, keep, off == 0, off + 16 >= n))
    return beats


def _beats_to_bytes(beats):
    out = bytearray()
    for word, keep in beats:
        raw = word.to_bytes(16, 'little')
        for i in range(16):
            if (keep >> i) & 1:
                out.append(raw[i])
    return bytes(out)


class TestRouterPhase1(unittest.TestCase):
    def test_parser_all_protocols(self):
        dut = PacketParser(port_id=0)
        v4_tcp = _build_ipv4_pkt(proto=6, ttl=64, sport=12345, dport=443, tcp_flags=0x12)
        v4_vlan_vxlan = _build_ipv4_pkt(vlan=0x2123, proto=17, ttl=55, sport=50000, dport=4789)
        v6_vxlan = _build_ipv6_udp_pkt(hop_limit=42, sport=51820, dport=4789)
        arp = _build_arp_bcast()
        frames = [v4_tcp, v4_vlan_vxlan, v6_vxlan, arp]
        results = []

        def gen():
            yield dut.snoop_ready.eq(1)
            for frame in frames:
                for word, keep, first, last in _bytes_to_beats(frame):
                    yield dut.snoop_valid.eq(1)
                    yield dut.snoop_data.eq(word)
                    yield dut.snoop_keep.eq(keep)
                    yield dut.snoop_last.eq(int(last))
                    yield
                    if (yield dut.meta_valid):
                        results.append((
                            (yield dut.meta.pkt_len),
                            (yield dut.meta.has_vlan),
                            (yield dut.meta.vlan_id),
                            (yield dut.meta.l3_type),
                            (yield dut.meta.l4_proto),
                            (yield dut.flow.ttl),
                            (yield dut.flow.src_ip),
                            (yield dut.flow.dst_ip),
                            (yield dut.flow.src_port),
                            (yield dut.flow.dst_port),
                            (yield dut.meta.tcp_flags),
                            (yield dut.meta.tunnel_type),
                            (yield dut.dst_is_bcast),
                            (yield dut.meta.flow_hash),
                        ))
                yield dut.snoop_valid.eq(0)
                yield dut.snoop_last.eq(0)
            # frames are back-to-back; drain the last meta (PacketParser.LATENCY cycles late)
            for _ in range(PacketParser.LATENCY + 1):
                yield
                if (yield dut.meta_valid):
                    results.append((
                        (yield dut.meta.pkt_len),
                        (yield dut.meta.has_vlan),
                        (yield dut.meta.vlan_id),
                        (yield dut.meta.l3_type),
                        (yield dut.meta.l4_proto),
                        (yield dut.flow.ttl),
                        (yield dut.flow.src_ip),
                        (yield dut.flow.dst_ip),
                        (yield dut.flow.src_port),
                        (yield dut.flow.dst_port),
                        (yield dut.meta.tcp_flags),
                        (yield dut.meta.tunnel_type),
                        (yield dut.dst_is_bcast),
                        (yield dut.meta.flow_hash),
                    ))

        run_simulation(dut, gen())
        self.assertEqual(len(results), 4)

        # 0: IPv4 TCP
        r0 = results[0]
        self.assertEqual(r0[0], len(v4_tcp))
        self.assertEqual(r0[1], 0)
        self.assertEqual(r0[3], L3_IPV4)
        self.assertEqual(r0[4], 6)
        self.assertEqual(r0[5], 64)
        self.assertEqual(r0[6], 0xC0A80102)
        self.assertEqual(r0[7], 0x0A000001)
        self.assertEqual(r0[8], 12345)
        self.assertEqual(r0[9], 443)
        self.assertEqual(r0[10], 0x12)
        self.assertNotEqual(r0[13], 0)

        # 1: VLAN-tagged IPv4 VXLAN
        r1 = results[1]
        self.assertEqual(r1[0], len(v4_vlan_vxlan))
        self.assertEqual(r1[1], 1)
        self.assertEqual(r1[2], 0x123)
        self.assertEqual(r1[3], L3_IPV4)
        self.assertEqual(r1[4], 17)
        self.assertEqual(r1[5], 55)
        self.assertEqual(r1[8], 50000)
        self.assertEqual(r1[9], 4789)
        self.assertEqual(r1[11], TUN_NONE)   # UDP 4789 is plain UDP (no VXLAN)

        # 2: IPv6 VXLAN
        r2 = results[2]
        self.assertEqual(r2[0], len(v6_vxlan))
        self.assertEqual(r2[3], L3_IPV6)
        self.assertEqual(r2[4], 17)
        self.assertEqual(r2[5], 42)
        self.assertEqual(r2[8], 51820)
        self.assertEqual(r2[9], 4789)
        self.assertEqual(r2[11], TUN_NONE)

        # 3: Broadcast ARP
        r3 = results[3]
        self.assertEqual(r3[3], L3_ARP)
        self.assertEqual(r3[12], 1)

    def test_parser_ipv6_full_destination(self):
        """hi64 + mid32 + flow.dst_ip give the whole 128-bit IPv6 destination, tagged or not."""
        dst6 = bytes.fromhex('20010db8a1b2c3d4e5f60718293a4b5c')
        l4 = struct.pack('!HHHH', 1000, 2000, 8 + 4, 0) + b'ABCD'
        ip6 = struct.pack('!IHBB', 0x60000000, len(l4), 17, 64) + bytes(range(16)) + dst6
        mac = b'\x00\x11\x22\x33\x44\x55\x66\x77\x88\x99\xaa\xbb'
        frames = [mac + struct.pack('!H', 0x86DD) + ip6 + l4,
                  mac + struct.pack('!HHH', 0x8100, 7, 0x86DD) + ip6 + l4]
        want = int.from_bytes(dst6, 'big')
        got = []
        dut = PacketParser(port_id=0)

        def gen():
            yield dut.snoop_ready.eq(1)
            for frame in frames:
                for word, keep, first, last in _bytes_to_beats(frame):
                    yield dut.snoop_valid.eq(1)
                    yield dut.snoop_data.eq(word)
                    yield dut.snoop_keep.eq(keep)
                    yield dut.snoop_last.eq(int(last))
                    yield
                    if (yield dut.meta_valid):
                        got.append(((yield dut.dst_ip_v6_hi64) << 64) | ((yield dut.dst_ip_v6_mid32) << 32)
                                   | (yield dut.flow.dst_ip))
                yield dut.snoop_valid.eq(0)
                yield dut.snoop_last.eq(0)
            for _ in range(PacketParser.LATENCY + 1):
                yield
                if (yield dut.meta_valid):
                    got.append(((yield dut.dst_ip_v6_hi64) << 64) | ((yield dut.dst_ip_v6_mid32) << 32)
                               | (yield dut.flow.dst_ip))

        run_simulation(dut, gen())
        self.assertEqual([hex(g) for g in got], [hex(want)] * 2)

    def test_pkt_buffer_abort_and_drop(self):
        dut = PacketBuffer(depth_beats=256, max_frame_beats=104, meta_depth=16)
        f_good1 = _build_ipv4_pkt(payload=b'GOOD_FRAME_ONE_1234567890')
        f_bad = _build_ipv4_pkt(payload=b'BAD_FCS_MUST_BE_ABORTED!')
        f_drop = _build_ipv4_pkt(payload=b'POLICY_DROP_FRAME')
        f_good2 = _build_ipv4_pkt(payload=b'GOOD_FRAME_TWO_ABCDEFGHIJKLMNOP')
        # 1-beat frame (e.g. minimum CPU TX: 14-byte header, XGMAC pads on egress) must commit
        f_tiny = bytes(range(0xA0, 0xAE))

        received = []
        done = [False]

        def tx_gen():
            plan = [
                (f_good1, 0, ACT_FWD_PORT1),
                (f_bad, 1, ACT_FWD_PORT1),
                (f_drop, 0, ACT_DROP),
                (f_good2, 0, ACT_FWD_PORT1),
                (f_tiny, 0, ACT_FWD_PORT1),
            ]
            for frame, err, act in plan:
                for word, keep, first, last in _bytes_to_beats(frame):
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(word)
                    yield dut.sink.keep.eq(keep)
                    yield dut.sink.first.eq(int(first))
                    yield dut.sink.last.eq(int(last))
                    yield dut.sink.error.eq(int(err if last else 0))
                    yield
                yield dut.sink.valid.eq(0)
                yield dut.sink.last.eq(0)
                yield dut.sink.error.eq(0)
                # Metadata arrives 1 cycle after last (matching PacketParser)
                yield dut.meta_in.action.eq(act)
                yield
                yield
            for _ in range(80):
                yield
            done[0] = True

        def rx_gen():
            cur = []
            while not done[0]:
                yield dut.source.ready.eq(1)
                yield
                if (yield dut.source.valid):
                    cur.append(((yield dut.source.data), (yield dut.source.keep)))
                    if (yield dut.source.last):
                        received.append(_beats_to_bytes(cur))
                        cur = []

        _sim(dut, [tx_gen(), rx_gen()])
        self.assertEqual(received, [f_good1, f_good2, f_tiny])

    def test_pkt_buffer_back_to_back_full_no_overwrite(self):
        """Must-Fix 1 regression: 0-gap back-to-back SOP when buffer is full must drop, not overwrite."""
        # Also with RouterTop.COMMIT_DELAY (beats charged at commit, push delayed).
        for delay in (0, RouterTop.COMMIT_DELAY):
            with self.subTest(commit_delay=delay):
                self._back_to_back_full_no_overwrite(delay)

    def _back_to_back_full_no_overwrite(self, commit_delay):
        dut = PacketBuffer(depth_beats=256, max_frame_beats=99, meta_depth=16, commit_delay=commit_delay)
        # 96-beat frames (1536B each): 2 frames = 192 beats fit, free=64 < 99 so 3rd MUST drop.
        f0 = bytes((i & 0xFF) for i in range(1536))
        f1 = bytes(((i + 0x55) & 0xFF) for i in range(1536))
        f2 = bytes(((i + 0xAA) & 0xFF) for i in range(1536))
        received = []
        done = [False]

        def tx_gen():
            yield dut.meta_in.action.eq(ACT_FWD_PORT1)
            # Send 3 frames with ZERO idle cycles between last and next SOP while egress is stalled!
            for frame in (f0, f1, f2):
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
            for _ in range(300):
                yield
            self.assertEqual((yield dut.rx_buf_drops), 1)
            done[0] = True

        def rx_gen():
            # Keep egress stalled during all 3 ingress frames (288 cycles), then drain
            yield dut.source.ready.eq(0)
            for _ in range(310):
                yield
            cur = []
            while not done[0]:
                yield dut.source.ready.eq(1)
                yield
                if (yield dut.source.valid):
                    cur.append(((yield dut.source.data), (yield dut.source.keep)))
                    if (yield dut.source.last):
                        received.append(_beats_to_bytes(cur))
                        cur = []

        _sim(dut, [tx_gen(), rx_gen()])
        self.assertEqual(received, [f0, f1])

    def test_inject_store_and_forward_and_pll_unlock(self):
        """Must-Fix 2 & 3 regression: 1400B inject holds Pipe0 <= 95 cycles; PLL unlock/relock recovers cleanly."""
        dut = ResetInserter(['eth_xgmac'])(RouterTop(ram_bytes=1 << 24, min_address=0x100000, buf_depth_beats=256, max_frame_beats=99))
        ddr_mem = {}

        def ddr_put_bytes(addr, data: bytes):
            padded = data + b'\x00' * ((-len(data)) % 32)
            for off in range(0, len(padded), 32):
                ddr_mem[addr + off] = int.from_bytes(padded[off:off + 32], 'little')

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
            for _ in range(dut.READ_LATENCY):   # registered two-level read mux
                yield
            val = (yield dut.rdata)
            yield dut.selected.eq(0); yield
            return val

        done = [False]
        inj_hold_cycles = [0]
        tx_captured = []

        @passive
        def ddr_responder():
            ui = dut.memory.ui
            yield ui.cmd_ready.eq(1); yield ui.wr_data_rdy.eq(1)
            while not done[0]:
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

        @passive
        def xgmac_monitor():
            ep = dut.sfp_tx[1]
            cur = []
            measuring = False
            while not done[0]:
                yield ep.ready.eq(1)
                yield
                if (yield dut.dma.inject_source.valid):
                    measuring = True
                if measuring:
                    inj_hold_cycles[0] += 1
                    if (yield dut.dma.inject_source.valid) and (yield dut.dma.inject_source.ready) and (yield dut.dma.inject_source.last):
                        measuring = False
                if (yield ep.valid):
                    cur.append(((yield ep.data), (yield ep.keep)))
                    if (yield ep.last):
                        tx_captured.append(_beats_to_bytes(cur))
                        cur = []

        big_frame = _build_ipv4_pkt(payload=b'X' * 1346)  # ~1400B frame (88 beats)

        def main_gen():
            tx_ring, rx_ring, tx_buf = 0x100000, 0x101000, 0x103000
            hdr = struct.pack('<IIII', (1 << 2) | (DMA_FLAG_DIRECT_TX << 4), 0, 0, 0)
            ddr_put_bytes(tx_buf, hdr + big_frame)
            ddr_put_bytes(tx_ring, make_desc(tx_buf, 1600, len(hdr) + len(big_frame), 1 << 31))

            yield from apb_write(0x88, tx_ring)
            yield from apb_write(0x8C, rx_ring)
            yield from apb_write(0x90, 3)
            yield from apb_write(0x80, 1)
            yield from apb_write(0x94, 1)  # trigger 1400B inject

            for _ in range(1200):
                if tx_captured:
                    break
                yield
            self.assertEqual(tx_captured, [big_frame])
            # Must-Fix 2: Store-and-Forward collector blasts 88 beats in <= 95 cycles (~1.2 us)
            self.assertLessEqual(inj_hold_cycles[0], 95, f'Inject held Pipe0 for {inj_hold_cycles[0]} cycles')

            # Must-Fix 3: Drop xgmac_locked (and assert eth_xgmac reset, matching real hardware
            # AsyncResetSynchronizer) -> CDC reset_sys MUST assert & table cmd returns 0xFF
            yield dut.xgmac_locked.eq(0)
            yield dut.reset_eth_xgmac.eq(1)
            for _ in range(6):
                yield
            self.assertEqual((yield dut.dma.inject_cdc.reset_sys), 1)
            self.assertEqual((yield dut.dma.punt_cdc.reset_sys), 1)
            self.assertEqual((yield dut.tbl_req_cdc.reset_sys), 1)
            yield from apb_write(0x40, 0x01)
            for _ in range(20):
                st = yield from apb_read(0x50)
                if st & 2:
                    break
            self.assertTrue(st & 2, 'Table CDC command hung on xgmac_locked=0')
            self.assertEqual((st >> 8) & 0xFF, 0xFF)

            # Relock xgmac_locked (and release eth_xgmac reset) -> reset_sys releases after
            # 8-cycle stretch; subsequent inject must arrive cleanly with zero phantom beats.
            yield dut.reset_eth_xgmac.eq(0)
            yield dut.xgmac_locked.eq(1)
            for _ in range(16):
                yield
            self.assertEqual((yield dut.dma.inject_cdc.reset_sys), 0)
            after_frame = _build_ipv4_pkt(payload=b'AFTER_PLL_RELOCK_CLEAN')
            tx_buf2 = 0x104000
            ddr_put_bytes(tx_buf2, hdr + after_frame)
            ddr_put_bytes(tx_ring + 32, make_desc(tx_buf2, 1600, len(hdr) + len(after_frame), 1 << 31))
            yield from apb_write(0x94, 2)
            for _ in range(200):
                if len(tx_captured) >= 2:
                    break
                yield
            self.assertEqual(tx_captured, [big_frame, after_frame])
            done[0] = True

        _sim(
            dut,
            {'sys': main_gen(), 'ddr': ddr_responder(), 'eth_xgmac': xgmac_monitor()},
            clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13},
        )

    def test_dma_reset_races_queued_tx(self):
        """A software reset presented right after a TX doorbell must not let the
        descriptor FSM launch between the reset's ok sample and its commit: either the
        reset is rejected (busy) or the DMA is idle with empty rings afterwards."""
        launched = []
        for gap in range(6):
            with self.subTest(gap=gap):
                launched.append(self._dma_reset_race(gap))
        # The sweep must include alignments where the reset is rejected because the
        # FSM already launched, i.e. it really exercises the race window.
        self.assertIn(False, launched)

    def _dma_reset_race(self, gap):
        dut = RouterTop(ram_bytes=1 << 24, min_address=0x100000, buf_depth_beats=256, max_frame_beats=99)
        res = {}

        def apb_write(off, val):
            # Fabric timing: selected for the ok-sample cycle and the commit cycle.
            yield dut.off.eq(off); yield dut.wdata.eq(val); yield dut.write.eq(1)
            yield dut.selected.eq(1); yield dut.commit.eq(0); yield
            ok = (yield dut.ok)
            yield dut.commit.eq(1); yield
            yield dut.selected.eq(0); yield dut.commit.eq(0); yield dut.write.eq(0)
            return ok

        @passive
        def ddr_idle():
            ui = dut.memory.ui
            yield ui.cmd_ready.eq(0)
            while True:
                yield

        def main_gen():
            for _ in range(32):                    # let the xgmac lock-hold stretch expire
                yield
            for off, val in ((0x88, 0x100000), (0x8C, 0x101000), (0x90, 3), (0x80, 1)):
                self.assertEqual((yield from apb_write(off, val)), 1, hex(off))
            yield
            self.assertEqual((yield from apb_write(0x94, 1)), 1)   # doorbell: one TX queued
            for _ in range(gap):
                yield
            ok = yield from apb_write(0x80, 2)     # software reset
            for _ in range(4):
                yield
            res.update(ok=ok, busy=(yield dut.dma.busy), idle=(yield idle))

        idle = dut.dma.fsm.ongoing('IDLE')
        _sim(dut, {'sys': main_gen(), 'ddr': ddr_idle()}, clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13})
        if res["ok"]:
            self.assertTrue(res['idle'] and not res['busy'],
                            f'reset accepted but DMA left busy (gap={gap}): {res}')
        else:
            self.assertTrue(res['busy'], f'reset rejected while DMA idle (gap={gap}): {res}')
        return res['ok']

    def test_dma_rx_drop_count_on_reset(self):
        """A punt frame aborted by a CDC (lock loss) or software reset is counted in
        rx_drops at the reset, exactly once: its residue (through its last) adds
        nothing, and a later complete discarded frame counts once more."""
        for mode in ('cdc', 'sw'):
            with self.subTest(mode=mode):
                self.assertEqual(self._dma_rx_drop_count(mode), [1, 1, 2])

    def _dma_rx_drop_count(self, mode):
        from gateware.machines.mega138k_ae350.peripherals.router.router_dma import RouterDMA
        dut = RouterDMA(ram_bytes=1 << 24, min_address=0x100000)
        counts = []
        state = {'phase': 0}

        def send(n, last):
            for i in range(n):
                yield dut.punt_sink.valid.eq(1)
                yield dut.punt_sink.data.eq(0x1000 + i)
                yield dut.punt_sink.keep.eq(0xffff)
                yield dut.punt_sink.last.eq(last and i == n - 1)
                yield
                while not (yield dut.punt_sink.ready):
                    yield
            yield dut.punt_sink.valid.eq(0); yield dut.punt_sink.last.eq(0)

        def xgmac_gen():
            yield from send(3, False)            # open frame (DMA disabled: discarded)
            state['phase'] = 1
            while state['phase'] != 2:
                yield
            yield from send(2, True)             # residue through its last
            for _ in range(40):
                yield
            state['phase'] = 3
            while state['phase'] != 4:
                yield
            yield from send(3, True)             # a complete (discarded) frame
            for _ in range(40):
                yield
            state['phase'] = 5

        def sys_gen():
            for _ in range(32):                  # lock-hold stretch
                yield
            while state['phase'] != 1:
                yield
            for _ in range(30):                  # beats cross the CDC FIFO
                yield
            if mode == 'cdc':
                yield dut.xgmac_lock_sys.eq(0)
                for _ in range(4):
                    yield
                counts.append((yield dut.rx_drops))
                yield dut.xgmac_lock_sys.eq(1)
                for _ in range(16):
                    yield
            else:
                yield dut.off.eq(0x80); yield dut.wdata.eq(2); yield dut.write.eq(1)
                yield dut.selected.eq(1); yield
                self.assertEqual((yield dut.ok), 1)
                yield dut.commit.eq(1); yield
                yield dut.selected.eq(0); yield dut.commit.eq(0); yield dut.write.eq(0)
                yield
                yield                                # rx_drops lags its pulses by a cycle
                counts.append((yield dut.rx_drops))
            state['phase'] = 2
            while state['phase'] != 3:
                yield
            counts.append((yield dut.rx_drops))
            state['phase'] = 4
            while state['phase'] != 5:
                yield
            for _ in range(20):
                yield
            counts.append((yield dut.rx_drops))

        _sim(dut, {'sys': sys_gen(), 'eth_xgmac': xgmac_gen()},
             clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13})
        return counts

    def test_rewriter_mac_ttl_vlan_csum(self):
        new_dmac = b'\xde\xad\xbe\xef\x00\x01'
        new_smac = b'\xca\xfe\xba\xbe\x00\x02'
        v4_tag = _build_ipv4_pkt(vlan=0x200A, ttl=64)
        v6 = _build_ipv6_udp_pkt(hop_limit=32)

        def run_one(frame, has_vlan, l3_type, rw_op, vlan_op=0, out_vlan=0):
            dut = PacketRewriter()
            out = []
            done = [False]

            def src():
                yield dut.new_dmac.eq(int.from_bytes(new_dmac, 'little'))
                yield dut.new_smac.eq(int.from_bytes(new_smac, 'little'))
                yield dut.meta.has_vlan.eq(has_vlan)
                yield dut.meta.l3_type.eq(l3_type)
                yield dut.meta.rw_op.eq(rw_op)
                yield dut.meta.vlan_op.eq(vlan_op)
                yield dut.meta.out_vlan.eq(out_vlan)
                for word, keep, first, last in _bytes_to_beats(frame):
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(word)
                    yield dut.sink.keep.eq(keep)
                    yield dut.sink.first.eq(int(first))
                    yield dut.sink.last.eq(int(last))
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
                for _ in range(10):
                    yield
                done[0] = True

            def snk():
                while not done[0]:
                    yield dut.source.ready.eq(1)
                    yield
                    if (yield dut.source.valid):
                        out.append(((yield dut.source.data), (yield dut.source.keep)))

            run_simulation(dut, [src(), snk()])
            return _beats_to_bytes(out)

        got_v4 = run_one(v4_tag, 1, L3_IPV4, 0b111, VLAN_OP_SWAP, 0x321)
        self.assertEqual(got_v4[0:6], new_dmac)
        self.assertEqual(got_v4[6:12], new_smac)
        self.assertEqual(struct.unpack('!H', got_v4[14:16])[0], 0x2321)  # PCP preserved, VID swapped
        self.assertEqual(got_v4[26], 63)  # TTL decremented
        self.assertEqual(_ip_checksum(got_v4[18:38]), 0)  # RFC 1624 checksum valid!

        got_v6 = run_one(v6, 0, L3_IPV6, 0b010)
        self.assertEqual(got_v6[21], 31)  # HopLimit decremented

    def test_router_top_bridge_punt_inject_and_cdc(self):
        dut = RouterTop(ram_bytes=1 << 24, min_address=0x100000, buf_depth_beats=256, max_frame_beats=99)
        # Mock DDR3 256-bit word memory (key = 32B-aligned byte address)
        ddr_mem = {}

        def ddr_put_bytes(addr, data: bytes):
            assert addr % 32 == 0
            padded = data + b'\x00' * ((-len(data)) % 32)
            for off in range(0, len(padded), 32):
                ddr_mem[addr + off] = int.from_bytes(padded[off:off + 32], 'little')

        def ddr_get_bytes(addr, length):
            assert addr % 32 == 0
            out = bytearray()
            for off in range(0, length, 32):
                w = ddr_mem.get(addr + off, 0)
                out += w.to_bytes(32, 'little')
            return bytes(out[:length])

        def make_desc(buf_addr, capacity, length, flags):
            return struct.pack('<IIII', buf_addr, capacity, length, flags) + b'\x00' * 16

        def apb_write(off, val):
            yield dut.off.eq(off)
            yield dut.wdata.eq(val)
            yield dut.write.eq(1)
            yield dut.selected.eq(1)
            yield dut.commit.eq(0)
            yield
            self.assertEqual((yield dut.ok), 1, f'APB write rejected at 0x{off:x}')
            yield dut.commit.eq(1)
            yield
            yield dut.selected.eq(0)
            yield dut.commit.eq(0)
            yield dut.write.eq(0)
            yield

        def apb_read(off):
            yield dut.off.eq(off)
            yield dut.write.eq(0)
            yield dut.selected.eq(1)
            yield dut.commit.eq(0)
            yield
            self.assertEqual((yield dut.ok), 1, f'APB read rejected at 0x{off:x}')
            for _ in range(dut.READ_LATENCY):   # registered two-level read mux
                yield
            val = (yield dut.rdata)
            yield dut.selected.eq(0)
            yield
            return val

        tx_queues = [[], []]

        def send_sfp(port, frame, error=0):
            tx_queues[port].append((frame, error))
            yield

        @passive
        def sfp_driver(port):
            ep = dut.sfp_rx[port]
            while not done[0]:
                if tx_queues[port]:
                    frame, error = tx_queues[port].pop(0)
                    for word, keep, first, last in _bytes_to_beats(frame):
                        yield ep.valid.eq(1)
                        yield ep.data.eq(word)
                        yield ep.keep.eq(keep)
                        yield ep.first.eq(int(first))
                        yield ep.last.eq(int(last))
                        yield ep.error.eq(int(error if last else 0))
                        yield
                        while not (yield ep.ready):
                            yield
                    yield ep.valid.eq(0)
                    yield ep.last.eq(0)
                    yield ep.error.eq(0)
                yield

        # Mock DDR UI responder (runs in ddr domain)
        done = [False]

        @passive
        def ddr_responder():
            ui = dut.memory.ui
            yield ui.cmd_ready.eq(1)
            yield ui.wr_data_rdy.eq(1)
            while not done[0]:
                yield ui.rd_data_valid.eq(0)
                if (yield ui.cmd_en):
                    addr = (yield ui.addr) << 2
                    cmd = (yield ui.cmd)
                    if cmd == 0:  # write
                        if (yield ui.wr_data_en):
                            ddr_mem[addr] = (yield ui.wr_data)
                    else:  # read
                        val = ddr_mem.get(addr, 0)
                        yield
                        yield ui.rd_data.eq(val)
                        yield ui.rd_data_valid.eq(1)
                yield

        tx_captured = [[], []]

        @passive
        def sfp_capture(port):
            ep = dut.sfp_tx[port]
            cur = []
            while not done[0]:
                yield ep.ready.eq(1)
                yield
                if (yield ep.valid):
                    cur.append(((yield ep.data), (yield ep.keep)))
                    if (yield ep.last):
                        tx_captured[port].append(_beats_to_bytes(cur))
                        cur = []

        f_p0_to_p1 = _build_ipv4_pkt(payload=b'SFP0_TO_SFP1_WIRE_SPEED')
        f_p1_to_p0 = _build_ipv4_pkt(payload=b'SFP1_TO_SFP0_WIRE_SPEED')
        f_arp = _build_arp_bcast()
        f_inj_direct = _build_ipv4_pkt(payload=b'CPU_DIRECT_TX_TO_SFP1')
        f_inj_pipe = _build_ipv4_pkt(payload=b'CPU_PIPE_INJECT_TO_SFP1')

        def main_gen():
            # 1. Check ID & CAPS
            rid = yield from apb_read(0x00)
            self.assertEqual(rid, RouterTop.ID_VALUE)
            caps = yield from apb_read(0x04)
            self.assertEqual(caps, RouterTop.CAPS_VALUE)

            # 2. Test M4 APB <-> eth_xgmac Table Command CDC
            yield from apb_write(0x44, 0x00000010)
            yield from apb_write(0x48, 0xCAFEBABE)
            yield from apb_write(0x40, 0x01)  # op[0]=1 write scratchpad
            for _ in range(30):
                st = yield from apb_read(0x50)
                if st & 2:
                    break
            self.assertTrue(st & 2, 'Table CDC command did not complete')
            rdata0 = yield from apb_read(0x54)
            self.assertEqual(rdata0, 0xCAFEBABE)

            # 3. Default MODE_BRIDGE_CROSS: SFP0 -> SFP1 and SFP1 -> SFP0
            yield from send_sfp(0, f_p0_to_p1)
            yield from send_sfp(1, f_p1_to_p0)
            for _ in range(40):
                yield
            self.assertEqual(tx_captured[1], [f_p0_to_p1])
            self.assertEqual(tx_captured[0], [f_p1_to_p0])

            # 4. Configure RouterDMA rings in mock DDR3
            tx_ring = 0x100000
            rx_ring = 0x101000
            rx_buf0 = 0x102000
            tx_buf0 = 0x103000
            tx_buf1 = 0x104000

            ddr_put_bytes(rx_ring, make_desc(rx_buf0, 1600, 0, 1 << 31))
            # TX desc 0: DIRECT_TX to SFP1 (out_port=1, flags=DMA_FLAG_DIRECT_TX)
            hdr0 = struct.pack('<IIII', (1 << 2) | (DMA_FLAG_DIRECT_TX << 4), 0, 0, 0)
            ddr_put_bytes(tx_buf0, hdr0 + f_inj_direct)
            ddr_put_bytes(tx_ring, make_desc(tx_buf0, 1600, len(hdr0) + len(f_inj_direct), 1 << 31))
            # TX desc 1: PIPELINE_INJECT to SFP1 (out_port=1, flags=0)
            hdr1 = struct.pack('<IIII', (1 << 2), 0, 0, 0)
            ddr_put_bytes(tx_buf1, hdr1 + f_inj_pipe)
            ddr_put_bytes(tx_ring + 32, make_desc(tx_buf1, 1600, len(hdr1) + len(f_inj_pipe), 1 << 31))

            yield from apb_write(0x88, tx_ring)
            yield from apb_write(0x8C, rx_ring)
            yield from apb_write(0x90, 3)  # mask=3 -> 4 descriptors
            yield from apb_write(0xA8, 0x7)  # enable RX/TX/FAULT IRQs
            yield from apb_write(0x80, 1)  # enable RouterDMA

            # 5. Switch Port 0 to MODE_L2_ARP_PUNT and send ARP frame -> must Punt to DDR3!
            yield from apb_write(0x08, MODE_L2_ARP_PUNT)
            for _ in range(6):
                yield
            yield from send_sfp(0, f_arp)
            for _ in range(120):
                if (yield dut.irq):
                    break
                yield
            self.assertEqual((yield dut.irq), 1, 'Expected RX Punt IRQ from RouterDMA')
            irq_st = yield from apb_read(0xA4)
            self.assertTrue(irq_st & 1, f'Expected RX IRQ bit 0, got 0x{irq_st:x}')
            yield from apb_write(0xA4, irq_st)  # W1C

            # Verify RX descriptor & DDR3 payload (16B router_dma_hdr + ARP frame)
            rx_desc = ddr_get_bytes(rx_ring, 16)
            _, _, rx_len, rx_flags = struct.unpack('<IIII', rx_desc)
            self.assertEqual(rx_flags & (1 << 31), 0)  # OWN cleared
            self.assertNotEqual(rx_flags & (1 << 30), 0)  # DONE set
            self.assertEqual(rx_len, 16 + len(f_arp))
            rx_data = ddr_get_bytes(rx_buf0, rx_len)
            w0, w1, w2, w3 = struct.unpack('<IIII', rx_data[:16])
            self.assertEqual(w0 & 0x3, 0)  # in_port = SFP0
            self.assertEqual((w0 >> 8) & 0xF, PUNT_ARP_ND)
            self.assertEqual((w0 >> 12) & 0x7, L3_ARP)
            self.assertEqual((w0 >> 16) & 0xFFF, len(f_arp))
            self.assertEqual(rx_data[16:], f_arp)

            # 6. Trigger TX Inject (both DIRECT_TX and PIPELINE_INJECT -> SFP1 TX)
            yield from apb_write(0x94, 2)  # txprod = 2
            for _ in range(200):
                if len(tx_captured[1]) >= 3:
                    break
                yield
            self.assertEqual(tx_captured[1][1], f_inj_direct)
            self.assertEqual(tx_captured[1][2], f_inj_pipe)
            tx_cons = yield from apb_read(0x98)
            self.assertEqual(tx_cons, 2)

            done[0] = True

        clocks = {
            'sys': 20,        # 50 MHz
            'ddr': 10,        # 100 MHz
            'eth_xgmac': 13,  # ~77 MHz
        }
        _sim(
            dut,
            {
                'sys': main_gen(),
                'ddr': ddr_responder(),
                'eth_xgmac': [sfp_driver(0), sfp_driver(1), sfp_capture(0), sfp_capture(1)],
            },
            clocks=clocks,
        )


if __name__ == '__main__':
    unittest.main()
