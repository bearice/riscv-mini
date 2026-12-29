"""End-to-end Migen integration tests for Phase 2 Dual-Stack L3 Routing.

Verifies via APB table CDC (0x40..5C) -> RouterTop (MODE_L3_ROUTE):
1. VLAN-tagged IPv4 L3 routing: VIF match -> LPM /24 hit -> Nexthop DMAC/SMAC
   rewrite + VLAN VID swap + TTL-1 + RFC 1624 checksum verification.
2. IPv6 /64 L3 routing: VIF match -> IPv6 LPM /64 hit -> Nexthop DMAC/SMAC
   rewrite + HopLimit-1.
3. Slow-path Punt checks via RouterDMA into mock DDR3:
   - TTL == 1 -> PUNT_TTL_EXPIRED (4), never forwarded
   - Oversized (> Nexthop MTU) -> PUNT_MTU_EXCEEDED (8)
   - L3 route miss -> PUNT_L3_MISS (5)
   - Untagged ingress to a VLAN-SWAP nexthop -> PUNT_LOCAL_CPU (3)
4. Unicast not addressed to MY_MAC and a bad IPv4 header checksum are dropped;
   L3 length == nexthop MTU is forwarded; distinct per-nexthop MACs reach egress;
   tagged IPv6 with DstIP[79:64] across the beat boundary hits its /64 route;
   truncated IPv4 (Total Length > received) is dropped; TTL=1 to a local route is
   delivered locally; IPv6 Hop-by-Hop (Jumbo Payload) is punted; the drain fence
   (0x30) settles to enqueued == retired.
5. Both pipes routing concurrently with mixed lengths share the LPM engine correctly.
"""
import struct
import unittest

from migen import *
from migen.fhdl.specials import Memory
from migen.sim import passive, run_simulation

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    MODE_L3_ROUTE,
    PUNT_L3_MISS,
    PUNT_LOCAL_CPU,
    PUNT_MTU_EXCEEDED,
    PUNT_TTL_EXPIRED,
    TABLE_L3_V4,
    TABLE_L3_V6,
    TABLE_MY_MAC,
    TABLE_NEXTHOP,
    TABLE_VIF,
)
from gateware.machines.mega138k_ae350.peripherals.router.layout import ROUTE_FWD_NH, ROUTE_LOCAL_CPU
from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import RouteShadow
from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop
from tests.mega138k_ae350.test_router_phase1 import (
    _beats_to_bytes,
    _build_ipv4_pkt,
    _build_ipv6_udp_pkt,
    _bytes_to_beats,
    _ip_checksum,
    _sim,
)


class TestRouterPhase2(unittest.TestCase):
    def test_l3_ipv4_ipv6_routing_and_punts(self):
        dut = RouterTop(ram_bytes=1 << 24, min_address=0x100000, buf_depth_beats=256, max_frame_beats=99)
        ddr_mem = {}

        def ddr_put_bytes(addr, data: bytes):
            padded = data + b'\x00' * ((-len(data)) % 32)
            for off in range(0, len(padded), 32):
                ddr_mem[addr + off] = int.from_bytes(padded[off:off + 32], 'little')

        def ddr_get_bytes(addr, length):
            out = bytearray()
            for off in range(0, length, 32):
                out += ddr_mem.get(addr + off, 0).to_bytes(32, 'little')
            return bytes(out[:length])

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

        def tbl_raw(table_id, idx, d0, d1=0, d2=0, d3=0, d4=0):
            yield from apb_write(0x44, idx)
            yield from apb_write(0x48, d0)
            yield from apb_write(0x4C, d1)
            yield from apb_write(0x58, d2)
            yield from apb_write(0x5C, d3)
            yield from apb_write(0x6C, d4)
            yield from apb_write(0x40, (table_id << 4) | 1)
            for _ in range(40):
                st = yield from apb_read(0x50)
                if st & 2:
                    break
            self.assertTrue(st & 2, f'Table {table_id} write did not complete')
            self.assertEqual((st >> 8) & 0xFF, 0)

        lpm_shadow = RouteShadow()

        def tbl_write(table_id, idx, d0, d1=0, d2=0, d3=0):
            # Old TCAM-style route writes go through the hash LPM route-set driver
            if table_id in (TABLE_L3_V4, TABLE_L3_V6):
                for sub, i, d in lpm_shadow.legacy_write(table_id == TABLE_L3_V6, idx, d0, d1, d2):
                    yield from tbl_raw(table_id, (sub << 12) | i, *d)
                return
            yield from tbl_raw(table_id, idx, d0, d1, d2, d3)

        done = [False]
        tx_queues = [[], []]
        tx_captured = [[], []]

        def send_sfp(port, frame):
            tx_queues[port].append(frame)
            yield

        @passive
        def sfp_driver(port):
            ep = dut.sfp_rx[port]
            while not done[0]:
                if tx_queues[port]:
                    frame = tx_queues[port].pop(0)
                    for word, keep, first, last in _bytes_to_beats(frame):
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
            while not done[0]:
                yield ep.ready.eq(1)
                yield
                if (yield ep.valid):
                    cur.append(((yield ep.data), (yield ep.keep)))
                    if (yield ep.last):
                        tx_captured[port].append(_beats_to_bytes(cur))
                        cur = []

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

        router_mac = b'\x02\xaa\xbb\xcc\xdd\x01'
        nh_dmac = b'\xde\xad\xbe\xef\x11\x22'
        # Nexthop 2 uses distinct MACs so a wrong egress lookahead index is visible
        nh2_dmac = b'\x0a\x0b\x0c\x0d\x0e\x0f'
        nh2_smac = b'\x02\xaa\xbb\xcc\xdd\x03'
        nh_smac = b'\x02\xaa\xbb\xcc\xdd\x02'

        def main_gen():
            # 1. Program MY_MAC
            my_lo = int.from_bytes(router_mac[0:4], 'little')
            my_hi = int.from_bytes(router_mac[4:6], 'little')
            yield from tbl_write(TABLE_MY_MAC, 0, my_lo, my_hi)

            # 2. Program VIF 0: port=0, tagged VID=10, vif=1, vrf=0, l3_en=1, mtu=1518
            vif0_d0 = 1 | (0 << 1) | (1 << 2) | (10 << 4) | (1 << 16) | (0 << 24) | (1 << 28)
            yield from tbl_write(TABLE_VIF, 0, vif0_d0, 1518)
            # VIF 1: port=0, untagged, vif=2, vrf=0, l3_en=1, mtu=1518
            vif1_d0 = 1 | (0 << 1) | (0 << 2) | (0 << 4) | (2 << 16) | (0 << 24) | (1 << 28)
            yield from tbl_write(TABLE_VIF, 1, vif1_d0, 1518)
            # Output interfaces on SFP1: VIF 4 tagged VID 20 with L3 MTU 128 (to test the MTU
            # punt too), VIF 5 untagged with MTU 1500
            yield from tbl_write(TABLE_VIF, 4, 1 | (1 << 1) | (1 << 2) | (20 << 4) | (4 << 16) | (1 << 28), 128)
            yield from tbl_write(TABLE_VIF, 5, 1 | (1 << 1) | (5 << 16) | (1 << 28), 1500)

            # 3. Program Nexthop 1: out VIF 4 (SFP1, VLAN 20, MTU 128)
            nh_d0 = int.from_bytes(nh_dmac[0:4], 'little')
            nh_d1 = int.from_bytes(nh_dmac[4:6] + nh_smac[0:2], 'little')
            nh_d2 = int.from_bytes(nh_smac[2:6], 'little')
            nh1_d3 = 1 | (4 << 1)
            yield from tbl_write(TABLE_NEXTHOP, 1, nh_d0, nh_d1, nh_d2, nh1_d3)
            # Nexthop 2: out VIF 5 (SFP1 untagged, MTU 1500)
            nh2_d3 = 1 | (5 << 1)
            yield from tbl_write(TABLE_NEXTHOP, 2, int.from_bytes(nh2_dmac[0:4], 'little'),
                                 int.from_bytes(nh2_dmac[4:6] + nh2_smac[0:2], 'little'),
                                 int.from_bytes(nh2_smac[2:6], 'little'), nh2_d3)

            # 4. Program IPv4 /24 route: 10.20.30.0/24 (vrf=0) -> Nexthop 1
            v4_meta = 1 | (ROUTE_FWD_NH << 1) | (0 << 4) | (1 << 8)
            yield from tbl_write(TABLE_L3_V4, 1, 0x0A141E00, 0xFFFFFF00, v4_meta)
            # 10.20.30.99/32 -> local CPU at a lower (higher-priority) index than the /24
            yield from tbl_write(TABLE_L3_V4, 0, 0x0A141E63, 0xFFFFFFFF, 1 | (ROUTE_LOCAL_CPU << 1))

            # 5. Program IPv6 /64 route: 2001:0db8:0000:0000::/64 (vrf=0) -> Nexthop 2
            v6_meta = 1 | (ROUTE_FWD_NH << 1) | (0 << 4) | (2 << 8) | (64 << 16)
            yield from tbl_write(TABLE_L3_V6, 0, 0x20010DB8, 0x00000000, v6_meta)
            # 2001:0db8:abcd:1234::/64 (vrf=0) -> Nexthop 1 (tagged IPv6, nonzero DstIP[79:64])
            v6b_meta = 1 | (ROUTE_FWD_NH << 1) | (0 << 4) | (1 << 8) | (64 << 16)
            yield from tbl_write(TABLE_L3_V6, 1, 0x20010DB8, 0xABCD1234, v6b_meta)
            # 10.20.31.0/24 -> Nexthop 2 (untagged output: tagged ingress pops)
            yield from tbl_write(TABLE_L3_V4, 3, 0x0A141F00, 0xFFFFFF00, 1 | (ROUTE_FWD_NH << 1) | (2 << 8))

            # 6. Enable RouterDMA RX ring (8 descriptors) for Punt verification
            tx_ring, rx_ring = 0x100000, 0x101000
            for i in range(8):
                ddr_put_bytes(rx_ring + 32 * i, make_desc(0x102000 + 0x800 * i, 1600, 0, 1 << 31))
            yield from apb_write(0x88, tx_ring)
            yield from apb_write(0x8C, rx_ring)
            yield from apb_write(0x90, 7)
            yield from apb_write(0x80, 1)

            # 7. Switch Port 0 to MODE_L3_ROUTE (4)
            yield from apb_write(0x08, MODE_L3_ROUTE)
            for _ in range(6):
                yield

            # --- Case A: IPv4 VLAN 10 -> routed to SFP1 with VLAN 20, new MACs, TTL 64->63, valid csum ---
            pkt_v4 = _build_ipv4_pkt(dmac=router_mac, vlan=0x400A, dst_ip=0x0A141E28, ttl=64, payload=b'L3_V4_OK')
            yield from send_sfp(0, pkt_v4)

            # --- Case B: IPv6 untagged -> routed to SFP1 with new MACs, HopLimit 64->63 ---
            pkt_v6 = _build_ipv6_udp_pkt(dmac=router_mac, hop_limit=64, payload=b'L3_V6_OK')
            yield from send_sfp(0, pkt_v6)

            # --- Case C: IPv4 TTL=1 -> must Punt (PUNT_TTL_EXPIRED) ---
            pkt_ttl1 = _build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E28, ttl=1, payload=b'TTL_EXP')
            yield from send_sfp(0, pkt_ttl1)
            for _ in range(150):
                if (yield from apb_read(0x9C)) >= 1:
                    break
                yield

            # --- Case D: IPv4 > Nexthop MTU (128) -> must Punt (PUNT_MTU_EXCEEDED) ---
            pkt_big = _build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E28, ttl=64, payload=b'M' * 120)
            yield from send_sfp(0, pkt_big)
            for _ in range(200):
                if (yield from apb_read(0x9C)) >= 2:
                    break
                yield

            # --- Case E: IPv4 route miss -> must Punt (PUNT_L3_MISS) ---
            pkt_miss = _build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x08080808, ttl=64, payload=b'MISS')
            yield from send_sfp(0, pkt_miss)
            for _ in range(150):
                if (yield from apb_read(0x9C)) >= 3 and len(tx_captured[1]) >= 2:
                    break
                yield

            # --- Case F: untagged ingress routed to the tagged VIF 4 -> VLAN 20 pushed (PCP 0) ---
            pkt_vmis = _build_ipv4_pkt(dmac=router_mac, dst_ip=0x0A141E28, ttl=64, payload=b'VLAN_PUSH')
            yield from send_sfp(0, pkt_vmis)
            for _ in range(150):
                if len(tx_captured[1]) >= 3:
                    break
                yield

            # --- Case G: unicast not addressed to MY_MAC -> dropped (policy drop), never punted ---
            drops0 = yield from apb_read(0x1C)
            pkt_nmac = _build_ipv4_pkt(dmac=b'\x02\x00\x00\x00\x00\x99', vlan=0x000A,
                                       dst_ip=0x0A141E28, ttl=64, payload=b'NOT_MY_MAC')
            yield from send_sfp(0, pkt_nmac)
            # Bad IPv4 header checksum -> silently dropped (policy drop), never punted
            pkt_bad = bytearray(_build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E28, ttl=64,
                                                payload=b'BAD_CSUM'))
            pkt_bad[28] ^= 0x5A
            yield from send_sfp(0, bytes(pkt_bad))

            # --- Case H: L3 length exactly == nexthop MTU (128) -> forwarded (MTU is an L3 MTU) ---
            pkt_mtu_eq = _build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E28, ttl=64,
                                         payload=b'E' * 88)
            self.assertEqual(len(pkt_mtu_eq) - 18, 128)
            yield from send_sfp(0, pkt_mtu_eq)
            for _ in range(200):
                if len(tx_captured[1]) >= 4 and (yield from apb_read(0x1C)) >= drops0 + 2:
                    break
                yield

            # --- Case I: tagged IPv6 whose DstIP[79:64] straddles beats 2/3 -> /64 route -> NH1 ---
            dst6 = bytes.fromhex('20010db8abcd12340000000000000009')
            l4 = struct.pack('!HHHH', 1, 2, 8 + 6, 0) + b'TAG_V6'
            ip6 = struct.pack('!IHBB', 0x60000000, len(l4), 17, 64) + bytes(15) + b'\x01' + dst6
            pkt_v6t = router_mac + b'\x66\x77\x88\x99\xaa\xbb' + struct.pack('!HHH', 0x8100, 10, 0x86DD) + ip6 + l4
            yield from send_sfp(0, pkt_v6t)
            for _ in range(200):
                if len(tx_captured[1]) >= 5:
                    break
                yield
            # --- Case P: tagged IPv4 routed to the untagged VIF 5 -> VLAN popped ---
            pkt_pop = _build_ipv4_pkt(dmac=router_mac, vlan=0x600A, dst_ip=0x0A141F07, ttl=64,
                                      payload=b'VLAN_POP' * 3)
            yield from send_sfp(0, pkt_pop)
            for _ in range(200):
                if len(tx_captured[1]) >= 6:
                    break
                yield
            # --- Case J: truncated IPv4 (Total Length > received bytes, valid checksum) -> dropped ---
            pkt_tr = bytearray(_build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E28, ttl=64,
                                               payload=b'TRUNCATED'))
            struct.pack_into('!H', pkt_tr, 20, 1500)
            struct.pack_into('!H', pkt_tr, 28, 0)
            struct.pack_into('!H', pkt_tr, 28, _ip_checksum(bytes(pkt_tr[18:38])))
            yield from send_sfp(0, bytes(pkt_tr))
            # --- Case K: TTL=1 to a LOCAL_CPU route -> local delivery (PUNT_LOCAL_CPU), not TTL expired ---
            pkt_loc = _build_ipv4_pkt(dmac=router_mac, vlan=0x000A, dst_ip=0x0A141E63, ttl=1, payload=b'LOCAL_TTL1')
            yield from send_sfp(0, pkt_loc)
            # RouterDMA stages one punt at a time (a punt arriving while one is pending is
            # counted in RX_DROPS), so let the local punt land before the next one.
            for _ in range(300):
                if (yield from apb_read(0x9C)) >= 4:
                    break
                yield
            # --- Case L: untagged IPv6 Hop-by-Hop Jumbo Payload (Payload Length 0, declared 65536)
            # must not be forwarded on the length checks: punted PUNT_LOCAL_CPU ---
            hbh = bytes([17, 0, 0xC2, 4]) + struct.pack('!I', 65536)
            ip6j = (struct.pack('!IHBB', 0x60000000, 0, 0, 64) + bytes(15) + b'\x01'
                    + bytes.fromhex('20010db8000000000000000000000007'))
            pkt_jumbo = router_mac + b'\x66\x77\x88\x99\xaa\xbb' + b'\x86\xdd' + ip6j + hbh + b'JUMBO_HBH'
            yield from send_sfp(0, pkt_jumbo)
            for _ in range(400):
                if (yield from apb_read(0x9C)) >= 5 and (yield from apb_read(0x1C)) >= drops0 + 3:
                    break
                yield
            self.assertEqual((yield from apb_read(0x1C)), drops0 + 3)
            self.assertEqual((yield from apb_read(0x9C)), 5)

            # Drain fence: pipe 0 enqueued == retired once idle, and matches its RX OK count
            fence0 = yield from apb_read(0x30)
            self.assertEqual(fence0 & 0xFFFF, fence0 >> 16)
            self.assertEqual(fence0 & 0xFFFF, (yield from apb_read(0x10)) & 0xFFFF)

            # Verify routed frames on SFP1
            self.assertEqual(len(tx_captured[1]), 6)
            out_v6t = tx_captured[1][4]
            self.assertEqual(out_v6t[0:12], nh_dmac + nh_smac)
            self.assertEqual(struct.unpack('!H', out_v6t[14:16])[0], 20)
            self.assertEqual(out_v6t[25], 63)
            self.assertEqual(out_v6t[26:], pkt_v6t[26:])
            self.assertEqual(len(tx_captured[1][3]), len(pkt_mtu_eq))
            self.assertEqual(tx_captured[1][3][26], 63)
            # Case F: VLAN 20 pushed after the MACs, the rest shifted by 4 bytes
            out_push = tx_captured[1][2]
            self.assertEqual(len(out_push), len(pkt_vmis) + 4)
            self.assertEqual(out_push[0:12], nh_dmac + nh_smac)
            self.assertEqual(out_push[12:16], bytes.fromhex('81000014'))
            self.assertEqual(out_push[16:18], b'\x08\x00')
            self.assertEqual(out_push[26], 63)
            self.assertEqual(_ip_checksum(out_push[18:38]), 0)
            self.assertEqual(out_push[38:], pkt_vmis[34:])
            # Case P: tag removed
            out_pop = tx_captured[1][5]
            self.assertEqual(len(out_pop), len(pkt_pop) - 4)
            self.assertEqual(out_pop[0:12], nh2_dmac + nh2_smac)
            self.assertEqual(out_pop[12:14], b'\x08\x00')
            self.assertEqual(out_pop[22], 63)
            self.assertEqual(_ip_checksum(out_pop[14:34]), 0)
            self.assertEqual(out_pop[34:], pkt_pop[38:])
            out_v4 = tx_captured[1][0]
            self.assertEqual(out_v4[0:6], nh_dmac)
            self.assertEqual(out_v4[6:12], nh_smac)
            self.assertEqual(struct.unpack('!H', out_v4[14:16])[0], 0x4014)  # PCP=2 preserved, VID=20
            self.assertEqual(out_v4[26], 63)  # TTL decremented
            self.assertEqual(_ip_checksum(out_v4[18:38]), 0)

            out_v6 = tx_captured[1][1]
            self.assertEqual(out_v6[0:6], nh2_dmac)
            self.assertEqual(out_v6[6:12], nh2_smac)
            self.assertEqual(out_v6[21], 63)  # HopLimit decremented

            # Verify the slow-path punts in the DDR3 RX ring
            reasons = []
            for i in range(5):
                w0 = struct.unpack('<I', ddr_get_bytes(0x102000 + 0x800 * i, 4))[0]
                reasons.append((w0 >> 8) & 0xF)
            self.assertEqual(reasons, [PUNT_TTL_EXPIRED, PUNT_MTU_EXCEEDED, PUNT_L3_MISS, PUNT_LOCAL_CPU,
                                       PUNT_LOCAL_CPU])

            # --- Case M: both pipes routing concurrently through the shared LPM engine ---
            # Pipe 1 (untagged VIF, vrf 0): 10.99.0.0/16 -> NH3 (out SFP0, distinct MACs).
            # Pipe 0 (untagged VIF): 2001:db8::/64 -> NH2 (out SFP1). Mixed lengths shift the
            # commit cycles across both slot parities.
            nh3_dmac = b'\x0e\x33\x33\x33\x33\x01'
            nh3_smac = b'\x02\xaa\xbb\xcc\xdd\x04'
            vif2_d0 = 1 | (1 << 1) | (0 << 2) | (3 << 16) | (0 << 24) | (1 << 28)
            yield from tbl_write(TABLE_VIF, 2, vif2_d0, 1518)
            yield from tbl_write(TABLE_NEXTHOP, 3, int.from_bytes(nh3_dmac[0:4], 'little'),
                                 int.from_bytes(nh3_dmac[4:6] + nh3_smac[0:2], 'little'),
                                 int.from_bytes(nh3_smac[2:6], 'little'),
                                 1 | (1 << 1))   # out VIF 1: SFP0 untagged
            yield from tbl_write(TABLE_L3_V4, 2, 0x0A630000, 0xFFFF0000, 1 | (ROUTE_FWD_NH << 1) | (3 << 8))
            yield from apb_write(0x08, MODE_L3_ROUTE | (MODE_L3_ROUTE << 4))
            for _ in range(40):
                yield
            base0, base1 = len(tx_captured[0]), len(tx_captured[1])
            sent0, sent1 = [], []
            for n in range(8):
                p1 = _build_ipv4_pkt(dmac=router_mac, dst_ip=0x0A630000 | n, ttl=64,
                                     payload=bytes([0x50 + n]) * (6 + 13 * n))
                p0 = _build_ipv6_udp_pkt(dmac=router_mac, hop_limit=64, payload=bytes([0x60 + n]) * (5 + 11 * n))
                sent1.append(p1)
                sent0.append(p0)
                tx_queues[1].append(p1)
                tx_queues[0].append(p0)
            for _ in range(1500):
                if len(tx_captured[0]) >= base0 + 8 and len(tx_captured[1]) >= base1 + 8:
                    break
                yield
            got0 = tx_captured[0][base0:]   # pipe 1 -> SFP0
            got1 = tx_captured[1][base1:]   # pipe 0 -> SFP1
            self.assertEqual(len(got0), 8)
            self.assertEqual(len(got1), 8)
            for g, p in zip(got0, sent1):
                self.assertEqual(g[0:12], nh3_dmac + nh3_smac)
                self.assertEqual(g[22], 63)
                self.assertEqual(_ip_checksum(g[14:34]), 0)
                self.assertEqual(g[34:], p[34:])
            for g, p in zip(got1, sent0):
                self.assertEqual(g[0:12], nh2_dmac + nh2_smac)
                self.assertEqual(g[21], 63)
                self.assertEqual(g[22:], p[22:])

            done[0] = True

        _sim(
            dut,
            {
                'sys': main_gen(),
                'ddr': ddr_responder(),
                'eth_xgmac': [sfp_driver(0), sfp_driver(1), sfp_capture(0), sfp_capture(1)],
            },
            clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13},
        )


class TestLPMTcam(unittest.TestCase):
    """The hash LPM's small TCAM (routes the hash classes cannot hold) keeps the old
    TCAM's write rule: a row rewritten on the match edge answers with its old content."""

    @staticmethod
    def _dut():
        from gateware.machines.mega138k_ae350.peripherals.router.hash_lpm import HashLPM
        return HashLPM()

    @staticmethod
    def _cmd(dut, sub, idx, data):
        yield dut.wr_en.eq(1)
        yield dut.wr_v6.eq(0)
        yield dut.wr_addr.eq((sub << 12) | idx)
        yield dut.wr_data.eq(sum(w << (32 * k) for k, w in enumerate(data)))
        yield
        yield dut.wr_en.eq(0)

    def _tcam(self, dut, idx, pfx, plen, meta):
        from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import SUB_TCAM, prefix_mask
        yield from self._cmd(dut, SUB_TCAM, idx, [pfx, 0, meta | (plen << 16), prefix_mask(32, plen)])

    def _enable(self, dut):
        from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import SUB_CONFIG, config_data0
        yield from self._cmd(dut, SUB_CONFIG, 0, [config_data0(1, 32, 24)])

    def test_write_coincident_with_lookup_never_tears(self):
        """A row rewritten on the match-capture edge must not pair its old match with
        its new action/nexthop."""
        from gateware.machines.mega138k_ae350.peripherals.router.layout import L3_IPV4, ROUTE_DROP
        dut = self._dut()
        lk = dut.lookups[0]
        seen = []

        def gen():
            yield from self._enable(dut)
            yield from self._tcam(dut, 0, 0x0A000000, 8, 1 | (ROUTE_DROP << 1))     # 10/8 -> DROP
            yield lk.l3_type.eq(L3_IPV4)
            yield lk.vrf_id.eq(0)
            yield lk.dst_ip_v4.eq(0x0A010101)
            for _ in range(dut.LATENCY + 2):
                yield
            seen.append(((yield lk.hit), (yield lk.action), (yield lk.nexthop_id)))
            # Rewrite row 0 to 192.168.0.0/16 -> FWD NH9 while 10.1.1.1 keeps being looked up
            yield from self._tcam(dut, 0, 0xC0A80000, 16, 1 | (ROUTE_FWD_NH << 1) | (9 << 8))
            for _ in range(dut.LATENCY + dut.WR_LATENCY + 4):
                seen.append(((yield lk.hit), (yield lk.action), (yield lk.nexthop_id)))
                yield

        run_simulation(dut, gen())
        self.assertEqual(seen[0], (1, ROUTE_DROP, 0))
        for sample in seen[1:]:
            self.assertTrue(sample == (1, ROUTE_DROP, 0) or sample[0] == 0, sample)
        self.assertEqual(seen[-1][0], 0)   # 10.1.1.1 no longer matches the new row

    def test_rewrite_of_winning_row_never_exposes_lower_priority_route(self):
        """Rewriting a specific DROP row identically must not let a lower-priority
        default FWD route answer for one lookup."""
        from gateware.machines.mega138k_ae350.peripherals.router.layout import L3_IPV4, ROUTE_DROP
        dut = self._dut()
        lk = dut.lookups[0]
        seen = []

        def gen():
            yield from self._enable(dut)
            yield from self._tcam(dut, 1, 0, 0, 1 | (ROUTE_FWD_NH << 1) | (7 << 8))           # default -> NH7
            yield from self._tcam(dut, 0, 0x0A000000, 8, 1 | (ROUTE_DROP << 1))               # 10/8 -> DROP
            yield lk.l3_type.eq(L3_IPV4)
            yield lk.dst_ip_v4.eq(0x0A010101)
            for _ in range(dut.LATENCY + 2):
                yield
            yield from self._tcam(dut, 0, 0x0A000000, 8, 1 | (ROUTE_DROP << 1))
            for _ in range(dut.LATENCY + dut.WR_LATENCY + 4):
                seen.append(((yield lk.hit), (yield lk.action), (yield lk.nexthop_id)))
                yield

        run_simulation(dut, gen())
        self.assertEqual(seen, [(1, ROUTE_DROP, 0)] * len(seen))


if __name__ == '__main__':
    unittest.main()
