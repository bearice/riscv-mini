"""End-to-end RouterTop simulation of P1 tunnel VIFs (VXLAN termination).

SFP0 receives VXLAN to the router's own address (IPv4/IPv6 outer, untagged and
VLAN-tagged). The L3 lookup resolves LOCAL, the (VRF, VNI) table maps it to a
tunnel id, the frame is decapsulated by the tunnel engine and recirculated into
pipe 1, where (PORT_RECIRC, tun_id) selects the tunnel VIF and VRF 1 routes the
inner packet to SFP1 with nexthop MACs and TTL-1.

IPIP/GRE termination (TABLE_TUN) and encapsulation into IPIP/GRE/VXLAN over
IPv4/IPv6 (encap nexthops + TABLE_ENCAP templates, the outer frame routed on
recirculation) are covered by test_ipip_gre_termination / test_encapsulation.

Also checked:
- an unknown VNI and a VXLAN frame with vxlan_en clear are not decapsulated;
- a VLAN-tagged inner frame is dropped by the pipeline on recirculation;
- trailing bytes after the outer IP datagram keep the frame off the tunnel path;
- pipe 1 decides recirculated frames by L3 rules even in its default bridge mode;
- the tunnel fences (0x3C, 0x60) settle to granted == consumed, published == sent.

Run: PYTHONPATH=tests/mega138k_ae350:. .venv/bin/python tests/mega138k_ae350/test_router_tunnel.py
"""
import struct
import unittest

from migen import *
from migen.sim import passive

from gateware.machines.mega138k_ae350.peripherals.router.layout import (
    MODE_L3_ROUTE,
    TABLE_L3_V4,
    TABLE_L3_V6,
    TABLE_MY_MAC,
    TABLE_NEXTHOP,
    TABLE_VIF,
    TABLE_ENCAP,
    TABLE_TUN,
    TABLE_VNI,
    VLAN_OP_NONE,
)
from gateware.machines.mega138k_ae350.peripherals.router.l3_route import ROUTE_FWD_NH, ROUTE_LOCAL_CPU
from gateware.machines.mega138k_ae350.peripherals.router.router_top import RouterTop
from tests.mega138k_ae350.test_router_phase1 import (
    _beats_to_bytes,
    _build_ipv4_pkt,
    _bytes_to_beats,
    _ip_checksum,
    _sim,
)

ROUTER_MAC = b'\x02\xaa\xbb\xcc\xdd\x01'
NH_DMAC = b'\xde\xad\xbe\xef\x11\x22'
NH_SMAC = b'\x02\xaa\xbb\xcc\xdd\x02'
OUTER_V4 = 0x0A000001                       # router's outer IPv4 address
OUTER_V6 = bytes.fromhex('20010db8000000010000000000000001')
VNI = 0x123456
TUN = 5
DEBUG = False

from tunnel_pkts import (  # noqa: E402
    KIND_GRE, KIND_IPIP, KIND_VXLAN, csum, encap_expected, eth, inner_ip, ip_ttl_dec, outer_frame,
    template, template_meta, template_words,
)

PEER_MAC = b'\x66\x77\x88\x99\xaa\xbb'
REMOTE_V4 = 0x0A000099
REMOTE_V6 = bytes.fromhex('20010db8000000020000000000000009')
UL_DMAC = b'\xde\xad\xbe\xef\x33\x44'
UL_SMAC = b'\x02\xaa\xbb\xcc\xdd\x03'
UL_V4 = 0x0A1E0001                          # underlay peer 10.30.0.1
UL_V6 = bytes.fromhex('20010db8003000000000000000000001')
UL_TUN = 6
GRE_KEY = 0xABCD1234
INNER_V6_DST = bytes.fromhex('fd000000000000010000000000000009')   # vrf 1 route
ENC_TEMPLATES = [(KIND_IPIP, False, None), (KIND_IPIP, True, None), (KIND_GRE, False, GRE_KEY),
                 (KIND_GRE, True, None), (KIND_VXLAN, False, None), (KIND_VXLAN, True, None)]


def enc_hdr(kind, v6, key):
    return template(kind, v6, ROUTER_MAC, b'\x02\x00\x00\x00\x00\x99', OUTER_V6 if v6 else OUTER_V4,
                    UL_V6 if v6 else UL_V4, ttl=65, key=key, vni=0x00ABCD,
                    inner_dmac=b'\x52\x54\x00\xbb\x00\x01', inner_smac=b'\x52\x54\x00\xbb\x00\x02')


def expect_l3_decap(inner):
    """Inner IP datagram of an IPIP/GRE frame after decapsulation and routing to nexthop 3."""
    et = b'\x86\xdd' if inner[0] >> 4 == 6 else b'\x08\x00'
    return NH_DMAC + NH_SMAC + et + ip_ttl_dec(inner)


def expect_encap(kind, v6, key, frame, l3_off, got):
    """Encapsulated frame after the underlay route (nexthop 4: MACs, outer TTL - 1)."""
    iv6 = frame[l3_off] >> 4 == 6
    rewritten = frame[:l3_off] + ip_ttl_dec(frame[l3_off:])
    e = bytearray(encap_expected(kind, v6, enc_hdr(kind, v6, key), rewritten, l3_off, 0, iv6))
    e[0:12] = UL_DMAC + UL_SMAC
    if v6:
        e[21] -= 1
    else:
        e[22] -= 1
        e[24:26] = b'\0\0'
        struct.pack_into('!H', e, 24, csum(bytes(e[14:34])))
    if kind == KIND_VXLAN:
        # source port from the flow hash: take it from the frame, check its range
        l4 = 54 if v6 else 34
        sport = got[l4:l4 + 2] if len(got) >= l4 + 2 else b'\0\0'
        e[l4:l4 + 2] = sport
        assert sport[0] >= 0xC0, sport.hex()
    return bytes(e)


def tun_cam_write(tbl_write, entry, src, gre, v6, key, tun, vrf=0):
    from gateware.machines.mega138k_ae350.peripherals.router.tun_cam import fold_v6
    yield from tbl_write(TABLE_TUN, entry,
                         1 | (int(gre) << 1) | (int(v6) << 2) | (int(key is not None) << 3)
                         | (vrf << 4) | (tun << 8), key or 0, fold_v6(src) if v6 else src)


def vxlan(inner, vni=VNI, v6=False, vlan=None, trailer=b'', flags=0x08):
    eth = ROUTER_MAC + b'\x66\x77\x88\x99\xaa\xbb'
    if vlan is not None:
        eth += struct.pack('!HH', 0x8100, vlan)
    vx = struct.pack('!BBHI', flags, 0, 0, vni << 8) + inner
    udp = struct.pack('!HHHH', 49152, 4789, 8 + len(vx), 0) + vx
    if v6:
        src6 = bytes.fromhex('20010db8000000020000000000000009')
        ip = struct.pack('!IHBB', 0x60000000, len(udp), 17, 64) + src6 + OUTER_V6
        return eth + struct.pack('!H', 0x86DD) + ip + udp + trailer
    ip = bytearray(struct.pack('!BBHHHBBHII', 0x45, 0, 20 + len(udp), 1, 0, 64, 17, 0, 0x0A000099, OUTER_V4))
    struct.pack_into('!H', ip, 10, _ip_checksum(bytes(ip)))
    return eth + struct.pack('!H', 0x0800) + bytes(ip) + udp + trailer


def inner_v4(payload, dst=0xC0A83209, vlan=None):
    return _build_ipv4_pkt(dmac=ROUTER_MAC, smac=b'\x52\x54\x00\x00\x00\x07', vlan=vlan,
                           src_ip=0xAC100005, dst_ip=dst, proto=17, ttl=64, sport=1000, dport=2000,
                           payload=payload)


def expect_routed(inner):
    """Inner IPv4 frame after the router: nexthop MACs, TTL-1, checksum updated."""
    f = bytearray(NH_DMAC + NH_SMAC + inner[12:])
    f[22] -= 1
    f[24:26] = b'\0\0'
    struct.pack_into('!H', f, 24, _ip_checksum(bytes(f[14:34])))
    return bytes(f)


class TestRouterTunnel(unittest.TestCase):
    def _bench(self, scenario, buf_depth_beats=256):
        """Common setup (tables below), then ``scenario(h)`` with the bench helpers in h."""
        dut = RouterTop(ram_bytes=1 << 24, min_address=0x100000, buf_depth_beats=buf_depth_beats)
        done = [False]
        ifg = [0]   # idle eth_xgmac cycles after each driven frame
        tx_queues = [[], []]
        tx_captured = [[], []]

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

        def tbl_write(table_id, idx, d0, d1=0, d2=0, d3=0):
            yield from apb_write(0x44, idx)
            yield from apb_write(0x48, d0)
            yield from apb_write(0x4C, d1)
            yield from apb_write(0x58, d2)
            yield from apb_write(0x5C, d3)
            yield from apb_write(0x40, (table_id << 4) | 1)
            for _ in range(40):
                st = yield from apb_read(0x50)
                if st & 2:
                    break
            self.assertTrue(st & 2, f'Table {table_id} write did not complete')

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
                    for _ in range(ifg[0]):
                        yield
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

        def diag():
            names = {
                'granted': dut.tun_granted, 'q_drops': dut.tun_q_drops,
                'eng_in': dut.tun.frames_in, 'committed': dut.tun.committed, 'sent': dut.tun.sent,
                'inner_drop': dut.tun.drop_inner,
            }
            for i, b in enumerate(dut.pkt_bufs):
                names.update({f'b{i}_ok': b.rx_ok_frames, f'b{i}_done': b.frames_done,
                              f'b{i}_pol': b.policy_drops, f'b{i}_bufdrop': b.rx_buf_drops,
                              f'b{i}_err': b.rx_err_drops})
            out = {}
            for k, sig in names.items():
                out[k] = (yield sig)
            return out

        @passive
        def desc_monitor(p):
            from gateware.machines.mega138k_ae350.peripherals.router.layout import packet_meta_layout
            b = dut.pkt_bufs[p]
            fifo = b.meta_fifo.sink
            layout = packet_meta_layout()
            while True:
                yield
                if (yield fifo.valid) and DEBUG:
                    raw = yield fifo.meta_raw
                    off = 0
                    f = {}
                    for name, w in layout:
                        f[name] = (raw >> off) & ((1 << w) - 1)
                        off += w
                    print(f'pipe{p} desc beats={(yield fifo.beat_count)}',
                          {k: f[k] for k in ('in_port', 'pkt_len', 'l3_type', 'action', 'punt_reason',
                                             'vif', 'vrf', 'tun_id', 'tunnel_type', 'dst_port', 'recirc_cnt')})

        def wait_tx(port, n, cycles=600):
            for _ in range(cycles):
                if len(tx_captured[port]) >= n:
                    return
                yield
            d = yield from diag()
            self.fail(f'SFP{port} TX: {len(tx_captured[port])} frames, expected {n}; {d}')

        def main_gen():
            yield from tbl_write(TABLE_MY_MAC, 0, int.from_bytes(ROUTER_MAC[0:4], 'little'),
                                 int.from_bytes(ROUTER_MAC[4:6], 'little'))
            # VIF 0: SFP0 untagged -> vif 1, vrf 0; VIF 1: SFP0 VLAN 10 -> vif 2, vrf 0
            yield from tbl_write(TABLE_VIF, 0, 1 | (1 << 16) | (1 << 28), 1518)
            yield from tbl_write(TABLE_VIF, 1, 1 | (1 << 2) | (10 << 4) | (2 << 16) | (1 << 28), 1518)
            # VIF 2: tunnel (port 3: data0[1] | data0[3]) tun_id 5 -> vif 7, vrf 1
            yield from tbl_write(TABLE_VIF, 2, 1 | (1 << 1) | (1 << 3) | (1 << 2) | (TUN << 4)
                                 | (7 << 16) | (1 << 24) | (1 << 28), 1518)
            # VNI table: (vrf 0, VNI) -> tun 5
            yield from tbl_write(TABLE_VNI, 0, 1 | (0 << 4) | (TUN << 8), VNI)
            # Outer addresses are local in vrf 0
            yield from tbl_write(TABLE_L3_V4, 0, OUTER_V4, 0xFFFFFFFF, 1 | (ROUTE_LOCAL_CPU << 1))
            yield from tbl_write(TABLE_L3_V6, 0, int.from_bytes(OUTER_V6[0:4], 'big'),
                                 int.from_bytes(OUTER_V6[4:8], 'big'),
                                 1 | (ROUTE_LOCAL_CPU << 1) | (64 << 16))
            # Inner: 192.168.50.0/24 in vrf 1 -> nexthop 3 (SFP1, no VLAN)
            yield from tbl_write(TABLE_NEXTHOP, 3, int.from_bytes(NH_DMAC[0:4], 'little'),
                                 int.from_bytes(NH_DMAC[4:6] + NH_SMAC[0:2], 'little'),
                                 int.from_bytes(NH_SMAC[2:6], 'little'),
                                 1 | (1 << 1) | (VLAN_OP_NONE << 2) | (1500 << 16))
            yield from tbl_write(TABLE_L3_V4, 1, 0xC0A83200, 0xFFFFFF00,
                                 1 | (ROUTE_FWD_NH << 1) | (1 << 4) | (3 << 8))
            # Transit (non-tunnel) route in vrf 0: 10.20.0.0/16 -> nexthop 3
            yield from tbl_write(TABLE_L3_V4, 2, 0x0A140000, 0xFFFF0000,
                                 1 | (ROUTE_FWD_NH << 1) | (0 << 4) | (3 << 8))
            # VIF 3: SFP1 untagged -> vif 3, vrf 0 (used once pipe 1 is put in L3 mode)
            yield from tbl_write(TABLE_VIF, 3, 1 | (1 << 1) | (3 << 16) | (1 << 28), 1518)
            # Pipe 0 routes; pipe 1 stays in its default bridge mode
            yield from apb_write(0x08, MODE_L3_ROUTE)

            h = type('Bench', (), {})()
            h.dut, h.apb_write, h.apb_read, h.tbl_write = dut, apb_write, apb_read, tbl_write
            h.tx_queues, h.tx_captured, h.wait_tx, h.diag = tx_queues, tx_captured, wait_tx, diag
            h.ifg = ifg
            yield from scenario(h)
            done[0] = True

        _sim(
            dut,
            # SFP streams and their monitors run in the stream's own clock domain
            {'sys': [main_gen()],
             'eth_xgmac': [sfp_driver(0), sfp_driver(1), sfp_capture(0), sfp_capture(1),
                           desc_monitor(0), desc_monitor(1)]},
            clocks={'sys': 20, 'ddr': 10, 'eth_xgmac': 13},
        )


    def test_vxlan_termination(self):
        self._bench(self._scn_termination)

    def _scn_termination(self, h):
        # vxlan_en clear: terminating VXLAN is punted, never decapsulated
        yield from h.apb_write(0x38, 256 << 16)
        h.tx_queues[0].append(vxlan(inner_v4(b'DISABLED')))
        for _ in range(300):
            yield
        self.assertEqual(len(h.tx_captured[1]), 0)

        yield from h.apb_write(0x38, 1 | (256 << 16))
        self.assertEqual((yield from h.apb_read(0x38)), 1 | (256 << 16))

        expected = []
        cases = [
            vxlan(inner_v4(b'V4_UNTAGGED')),
            vxlan(inner_v4(b'V4_TAGGED' * 3), vlan=10),
            vxlan(inner_v4(b'V6_OUTER' * 9), v6=True),
            vxlan(inner_v4(b'V6_TAGGED' * 50), v6=True, vlan=10),
        ]
        for i, c in enumerate(cases):
            h.tx_queues[0].append(c)
            inner = c[c.index(b'\x52\x54\x00\x00\x00\x07') - 6:]
            expected.append(expect_routed(inner))
            yield from h.wait_tx(1, i + 1)
        for k, (g, e) in enumerate(zip(h.tx_captured[1], expected)):
            self.assertEqual(g.hex(), e.hex(), f'case {k}')

        # back-to-back burst of mixed outer formats
        burst = [vxlan(inner_v4(bytes([65 + k]) * (20 + 37 * k)), v6=bool(k & 1),
                       vlan=10 if k & 2 else None) for k in range(8)]
        for c in burst:
            h.tx_queues[0].append(c)
            expected.append(expect_routed(c[c.index(b'\x52\x54\x00\x00\x00\x07') - 6:]))
        yield from h.wait_tx(1, len(expected), cycles=2500)
        for k, (g, e) in enumerate(zip(h.tx_captured[1], expected)):
            self.assertEqual(g.hex(), e.hex(), f'frame {k}')

        # negatives: unknown VNI, trailing bytes, VXLAN I flag clear -> not decapsulated;
        # tagged inner -> decapsulated, then dropped by the pipeline on recirculation
        n_ok = len(h.tx_captured[1])
        h.tx_queues[0].append(vxlan(inner_v4(b'BAD_VNI'), vni=0x654321))
        h.tx_queues[0].append(vxlan(inner_v4(b'TRAILER'), trailer=b'\xee' * 6))
        h.tx_queues[0].append(vxlan(inner_v4(b'NO_I_FLAG'), flags=0))
        h.tx_queues[0].append(vxlan(inner_v4(b'INNER_TAG', vlan=0x0005)))
        for _ in range(800):
            yield
        self.assertEqual(len(h.tx_captured[1]), n_ok)
        self.assertEqual((yield from h.apb_read(0x68)), 0, 'engine drops')
        self.assertEqual((yield from h.apb_read(0x64)), 0, 'tunnel queue drops')

        # fences settle
        f1 = yield from h.apb_read(0x3C)
        f2 = yield from h.apb_read(0x60)
        n_tun = len(expected) + 1
        self.assertEqual(f1 & 0xFFFF, n_tun)
        self.assertEqual(f1 >> 16, n_tun)
        # the tagged inner frame is recirculated too (the pipeline drops it afterwards)
        self.assertEqual(f2 & 0xFFFF, len(expected) + 1)
        self.assertEqual(f2 >> 16, len(expected) + 1)
        self.assertEqual(len(h.tx_captured[0]), 0)


    def test_queue_full_drops_tunnel_not_transit(self):
        # production PacketBuffer depth: admission keeps room for a 99-beat frame, so 256
        # beats leave under four of these 41-beat frames of headroom
        self._bench(self._scn_queue_full, buf_depth_beats=512)

    def _scn_queue_full(self, h):
        """A slow recirculation fills the tunnel queue: tunnel frames are dropped at the
        reservation (both pipes reserving concurrently), transit frames on the same pipe
        keep flowing with no buffer drops, and once drained every granted frame comes out
        exactly once."""
        # both pipes route; recirculation at 4/256 beat per cycle (about 160 Mb/s)
        yield from h.apb_write(0x08, MODE_L3_ROUTE | (MODE_L3_ROUTE << 4))
        yield from h.apb_write(0x38, 1 | (4 << 16))
        # ~80% of line rate (41-beat frames + 10 idle cycles): a pipe at a hard 100% with
        # zero inter-frame gap cannot absorb any egress contention, tunnels or not
        h.ifg[0] = 10
        n_tun, n_transit = 0, 0
        transit_frames = []
        # Line-rate tunnel traffic on SFP0 (the WAN side), sparse tunnel frames on SFP1 so
        # both pipes still reserve concurrently. (Line-rate tunnel traffic on both ports at
        # once is 20 Gb/s offered to the one 10 Gb/s arb_tun copy path: while the queue
        # still has room each pipe drains tunnel frames at ~5 Gb/s and can overflow.)
        for k in range(24):
            for port in ((0, 1) if k % 4 == 0 else (0,)):
                h.tx_queues[port].append(vxlan(inner_v4(bytes([48 + k % 40]) * 560)))
                n_tun += 1
            if k % 2 == 0:
                f = _build_ipv4_pkt(dmac=ROUTER_MAC, dst_ip=0x0A140100 + k, proto=17, ttl=64,
                                    payload=b'TRANSIT%02d' % k)
                h.tx_queues[0].append(f)
                transit_frames.append(expect_routed(f))
                n_transit += 1
        is_transit = lambda fr: fr[30:32] == b'\x0a\x14'
        # transit frames must all leave long before the slow recirculation could drain
        for _ in range(4000):
            if sum(map(is_transit, h.tx_captured[1])) >= n_transit:
                break
            yield
        got_transit = [fr for fr in h.tx_captured[1] if is_transit(fr)]
        if len(got_transit) != n_transit:
            d = yield from h.diag()
            order = ''.join('T' if is_transit(fr) else 'v' for fr in h.tx_captured[1])
            self.fail(f'transit {len(got_transit)}/{n_transit} order={order} {d}')
        self.assertEqual([g.hex() for g in got_transit], [e.hex() for e in transit_frames])
        q_drops = yield from h.apb_read(0x64)
        self.assertGreater(q_drops, 0, 'tunnel queue never filled')
        # drain at full rate
        yield from h.apb_write(0x38, 1 | (256 << 16))
        for _ in range(6000):
            n_out = len(h.tx_captured[1]) - n_transit
            if n_out + (yield h.dut.tun_q_drops) >= n_tun:
                break
            yield
        d = yield from h.diag()
        n_out = len(h.tx_captured[1]) - n_transit
        self.assertEqual((yield from h.apb_read(0x64)), d['q_drops'], 'CSR drop counter')
        self.assertEqual(n_out + d['q_drops'], n_tun, d)
        self.assertEqual(d['granted'], n_out, d)
        self.assertEqual(d['eng_in'], n_out, d)
        self.assertEqual(d['committed'], n_out, d)
        self.assertEqual(d['sent'], n_out, d)
        self.assertEqual(d['b0_bufdrop'], 0, d)   # tunnel overload never costs pipe 0 frames
        self.assertEqual(d['b1_bufdrop'], 0, d)
        exp_inner = expect_routed(inner_v4(b'0' * 560))
        for fr in h.tx_captured[1]:
            if not is_transit(fr):
                self.assertEqual(len(fr), len(exp_inner))
                self.assertEqual(fr[:34].hex(), exp_inner[:34].hex())

    def test_ipip_gre_termination(self):
        self._bench(self._scn_l3_termination)

    def _scn_l3_termination(self, h):
        tw = h.tbl_write
        yield from tun_cam_write(tw, 0, REMOTE_V4, gre=False, v6=False, key=None, tun=TUN)
        yield from tun_cam_write(tw, 1, REMOTE_V4, gre=True, v6=False, key=GRE_KEY, tun=TUN)
        yield from tun_cam_write(tw, 2, REMOTE_V6, gre=True, v6=True, key=None, tun=TUN)
        yield from tun_cam_write(tw, 3, REMOTE_V6, gre=False, v6=True, key=None, tun=TUN)
        # inner IPv6 route in vrf 1 -> nexthop 3
        yield from tw(TABLE_L3_V6, 1, int.from_bytes(INNER_V6_DST[0:4], 'big'),
                      int.from_bytes(INNER_V6_DST[4:8], 'big'),
                      1 | (ROUTE_FWD_NH << 1) | (1 << 4) | (3 << 8) | (64 << 16))

        def frame(kind, v6, iv6, vlan=None, key=None, src=None, n=40, seed=0):
            inner = inner_ip(iv6, n_payload=n, dst6=INNER_V6_DST, seed=seed)
            f = outer_frame(kind, inner, ROUTER_MAC, PEER_MAC, src or (REMOTE_V6 if v6 else REMOTE_V4),
                            OUTER_V6 if v6 else OUTER_V4, v6=v6, vlan=vlan, key=key, inner_v6=iv6)
            return f, inner

        # l3tun_en clear: not decapsulated
        yield from h.apb_write(0x38, 256 << 16)
        h.tx_queues[0].append(frame(KIND_IPIP, False, False)[0])
        for _ in range(300):
            yield
        self.assertEqual(len(h.tx_captured[1]), 0)
        yield from h.apb_write(0x38, 2 | (256 << 16))

        expected = []
        k = 0
        for v6 in (False, True):
            for vlan in (None, 10):
                for kind in (KIND_IPIP, KIND_GRE):
                    for iv6 in (False, True):
                        key = GRE_KEY if kind == KIND_GRE and not v6 else None
                        f, inner = frame(kind, v6, iv6, vlan=vlan, key=key, n=1 + 61 * k, seed=k)
                        h.tx_queues[0].append(f)
                        expected.append(expect_l3_decap(inner))
                        k += 1
        # minimum-size outer frame (padded): 20-byte inner header only
        tiny = inner_ip(False, n_payload=0)[:20]
        tiny = tiny[:2] + b'\x00\x14' + tiny[4:10] + b'\0\0' + tiny[12:]
        tiny = tiny[:10] + struct.pack('!H', csum(tiny)) + tiny[12:]
        f = outer_frame(KIND_IPIP, tiny, ROUTER_MAC, PEER_MAC, REMOTE_V4, OUTER_V4)
        h.tx_queues[0].append(f + b'\0' * (60 - len(f)))
        expected.append(expect_l3_decap(tiny) + b'\0' * (60 - len(f)))
        yield from h.wait_tx(1, len(expected), cycles=4000)
        for i, (g, e) in enumerate(zip(h.tx_captured[1], expected)):
            self.assertEqual(g.hex(), e.hex(), f'frame {i}')

        # negatives: unknown remote, wrong key, key missing, GRE key on a keyless tunnel
        n_ok = len(h.tx_captured[1])
        h.tx_queues[0].append(frame(KIND_IPIP, False, False, src=0x0A000098)[0])
        h.tx_queues[0].append(frame(KIND_GRE, False, False, key=GRE_KEY + 1)[0])
        h.tx_queues[0].append(frame(KIND_GRE, False, False)[0])
        h.tx_queues[0].append(frame(KIND_GRE, True, False, key=1)[0])
        for _ in range(800):
            yield
        self.assertEqual(len(h.tx_captured[1]), n_ok)
        self.assertEqual((yield from h.apb_read(0x64)), 0, 'tunnel queue drops')
        self.assertEqual((yield from h.apb_read(0x68)), 0, 'engine drops')
        f1 = yield from h.apb_read(0x3C)
        self.assertEqual(f1 & 0xFFFF, len(expected))
        self.assertEqual(f1 >> 16, len(expected))

    def test_encapsulation(self):
        self._bench(self._scn_encap)

    def _scn_encap(self, h):
        tw = h.tbl_write
        # templates 0..5 and their encap nexthops 8..13
        for t, (kind, v6, key) in enumerate(ENC_TEMPLATES):
            hdr = enc_hdr(kind, v6, key)
            for wi, word in enumerate(template_words(hdr)):
                yield from tw(TABLE_ENCAP, t * 8 + wi, word & 0xFFFFFFFF, (word >> 32) & 0xFFFFFFFF,
                              (word >> 64) & 0xFFFFFFFF, word >> 96)
            yield from tw(TABLE_ENCAP, t * 8 + 7, template_meta(kind, v6, hdr, UL_TUN))
            yield from tw(TABLE_NEXTHOP, 8 + t, 0, 0, 0, 1 | (1400 << 16) | (1 << 28) | (t << 29))
            # inner routes in vrf 0: 172.31.t.0/24 -> nexthop 8+t; fd00:31:t::/64 likewise
            yield from tw(TABLE_L3_V4, 3 + t, 0xAC1F0000 | (t << 8), 0xFFFFFF00,
                          1 | (ROUTE_FWD_NH << 1) | (0 << 4) | ((8 + t) << 8))
            yield from tw(TABLE_L3_V6, 2 + t, 0xFD000031, t << 16,
                          1 | (ROUTE_FWD_NH << 1) | (0 << 4) | ((8 + t) << 8) | (64 << 16))
        # underlay: recirculated outer frames (PORT_RECIRC, tun 6) -> vif 8, vrf 2;
        # 10.30.0.0/16 and 2001:db8:30::/64 -> nexthop 4 (SFP1)
        yield from tw(TABLE_VIF, 4, 1 | (1 << 1) | (1 << 3) | (1 << 2) | (UL_TUN << 4)
                      | (8 << 16) | (2 << 24) | (1 << 28), 1518)
        yield from tw(TABLE_NEXTHOP, 4, int.from_bytes(UL_DMAC[0:4], 'little'),
                      int.from_bytes(UL_DMAC[4:6] + UL_SMAC[0:2], 'little'),
                      int.from_bytes(UL_SMAC[2:6], 'little'),
                      1 | (1 << 1) | (VLAN_OP_NONE << 2) | (1600 << 16))
        yield from tw(TABLE_L3_V4, 9, 0x0A1E0000, 0xFFFF0000, 1 | (ROUTE_FWD_NH << 1) | (2 << 4) | (4 << 8))
        yield from tw(TABLE_L3_V6, 8, int.from_bytes(UL_V6[0:4], 'big'), int.from_bytes(UL_V6[4:8], 'big'),
                      1 | (ROUTE_FWD_NH << 1) | (2 << 4) | (4 << 8) | (64 << 16))
        # decapsulated IPIP traffic (vrf 1) into template 0: decap -> encap chain
        yield from tun_cam_write(tw, 0, REMOTE_V4, gre=False, v6=False, key=None, tun=TUN)
        yield from tw(TABLE_L3_V4, 10, 0xAC1F0000, 0xFFFFFF00, 1 | (ROUTE_FWD_NH << 1) | (1 << 4) | (8 << 8))

        def inner_frame(t, iv6, vlan, n, seed):
            dst4 = 0xAC1F0005 | (t << 8)
            dst6 = bytes.fromhex('fd000031%04x0000' % t) + bytes(7) + b'\x05'
            ip = inner_ip(iv6, ttl=30 + t, n_payload=n, dst4=dst4, dst6=dst6, seed=seed)
            return eth(ROUTER_MAC, PEER_MAC, 0x86DD if iv6 else 0x0800, vlan) + ip

        # encap_en clear: encap nexthops punt
        yield from h.apb_write(0x38, 256 << 16)
        h.tx_queues[0].append(inner_frame(0, False, None, 20, 0))
        for _ in range(300):
            yield
        self.assertEqual(len(h.tx_captured[1]), 0)
        yield from h.apb_write(0x38, 2 | 4 | (256 << 16))

        sent = []
        k = 0
        for t, (kind, v6, key) in enumerate(ENC_TEMPLATES):
            for iv6 in (False, True):
                for vlan in (None, 10):
                    f = inner_frame(t, iv6, vlan, 3 + 97 * (k % 13), k)
                    h.tx_queues[0].append(f)
                    sent.append((kind, v6, key, f, 18 if vlan else 14))
                    k += 1
        # decap -> encap: IPIP from the remote, inner 172.31.0.0/24 in vrf 1 -> template 0
        inner = inner_ip(False, ttl=40, n_payload=33, dst4=0xAC1F0007)
        h.tx_queues[0].append(outer_frame(KIND_IPIP, inner, ROUTER_MAC, PEER_MAC, REMOTE_V4, OUTER_V4))
        sent.append((KIND_IPIP, False, None, eth(ROUTER_MAC, PEER_MAC, 0x0800) + inner, 14))
        yield from h.wait_tx(1, len(sent), cycles=6000)
        for i, ((kind, v6, key, f, l3_off), g) in enumerate(zip(sent, h.tx_captured[1])):
            e = expect_encap(kind, v6, key, f, l3_off, g)
            self.assertEqual(g.hex(), e.hex(), f'frame {i} kind {kind} v6 {v6}')
        self.assertEqual((yield from h.apb_read(0x64)), 0, 'tunnel queue drops')
        self.assertEqual((yield from h.apb_read(0x68)), 0, 'engine drops')
        self.assertEqual(len(h.tx_captured[0]), 0)


if __name__ == '__main__':
    unittest.main()
