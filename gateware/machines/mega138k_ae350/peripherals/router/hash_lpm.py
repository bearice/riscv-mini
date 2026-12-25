"""Hash LPM in block RAM (replaces the flip-flop TCAM of ``l3_route.py``).

Design: docs/platforms/mega138k_ae350/router-lookup-bsram.md. Shared constants,
encodings and the reference driver: ``lpm_model.py``.

Per family (IPv4, IPv6): two run-time length classes A and B, each probed in a
two-way cuckoo hash (one SDP block-RAM bank per way, both classes in the same
banks), a small TCAM with per-entry prefix length, and (IPv6) a stash. The result
is the longest of the class-A hit, class-B hit and TCAM hit (equal: TCAM).

One request per cycle at most, from the shared policy pipeline: port 0 in even
cycles, port 1 in odd cycles, and a port's requests are >= 4 cycles apart (frames
of >= 3 beats plus the ingress arbiter's frame gap). Each request probes class A
2 cycles after it is registered and class B 2 cycles later, on the same cycle
parity, so one probe pipeline (mask, hash, block-RAM read, compare) serves both
classes and both ports, and every bank's read port is used at most once a cycle:

  c     request presented (lookup inputs, combinational)
  c+1   K: request registered                      | A probe P0: mask
  c+2   A P1: H3 bucket index, stash chunk compare
  c+3   A P2: block-RAM address, stash merge | B P0: mask (K delayed by 2)
  c+4   A P3: block-RAM data    | B P1
  c+5   A P4: compare           | B P2
  c+6   A result                | B P3
  c+7                           | B P4
  c+8   B result; merged with A (delayed 2) and the TCAM (combinational output)

LATENCY = 8: the outputs belong to the request presented 8 cycles earlier.
"""
from functools import reduce
from operator import and_, or_, xor

from migen import *
from litex.gen import LiteXModule

from gateware.machines.mega138k_ae350.peripherals.router.layout import L3_IPV4, L3_IPV6
from gateware.machines.mega138k_ae350.peripherals.router.lpm_model import (
    BUCKET_BITS, N_BUCKETS, VRF_BITS, NH_BITS, FAMILIES, HASH_ROWS,
    SUB_BUCKET, SUB_TCAM, SUB_STASH, SUB_CONFIG, SUB_MASK, slot_bits,
)


def _eq(a, b):
    x = a ^ b
    return ~reduce(or_, [x[k] for k in range(len(x))])


def _is_zero(x):
    return ~reduce(or_, [x[k] for k in range(len(x))])


def _parity(bits):
    return reduce(xor, bits) if bits else Constant(0, 1)


class _Family(LiteXModule):
    """One address family's tables and probe pipeline."""

    def __init__(self, fam, wr, k_valid, k_vrf, k_key, wr_family_sel, wr_in, wr_in_family_sel):
        p = FAMILIES[fam]
        kb = p['kb']
        slots = p['slots']
        n_tcam = p['n_tcam']
        tb = p['tcam_bits']
        n_stash = p['n_stash']
        sw = slot_bits(kb)
        bw = sw * slots
        hw = kb + VRF_BITS + 1

        # ---- configuration (written through the table command, see lpm_model) ----
        self.enable = Signal()
        len_a = Signal(8)
        len_b = Signal(8)
        # Class masks are written by the driver (SUB_MASK), not decoded from the
        # lengths: a per-bit length decode would cost ~2 LUTs per key bit.
        mask_a = Signal(kb)
        mask_b = Signal(kb)
        a_longer = Signal()
        # Register-table row enables: decoded from the unregistered HashLPM write inputs
        # (``wr_in``) and registered on the same edge as ``wr``, so each table
        # register's CE is a dedicated flop (WR_LATENCY unchanged).
        in_sel = wr_in['en'] & wr_in_family_sel
        in_sub = wr_in['sub']
        in_idx = wr_in['idx']

        def _pre_we(expr, name):
            r = Signal(name=f'rtr_lpm_{fam}_{name}')
            r.attr.add(('syn_preserve', 1))
            self.sync += r.eq(expr)
            return r
        cfg_we = _pre_we(in_sel & (in_sub == SUB_CONFIG), 'cfg_we')
        msk_we_a = _pre_we(in_sel & (in_sub == SUB_MASK) & ~in_idx[0], 'msk_we_a')
        msk_we_b = _pre_we(in_sel & (in_sub == SUB_MASK) & in_idx[0], 'msk_we_b')
        self.sync += [
            If(cfg_we,
                self.enable.eq(wr.data[0]),
                len_a.eq(wr.data[8:16]),
                len_b.eq(wr.data[16:24]),
            ),
            If(msk_we_a, mask_a.eq(wr.data[:kb])),
            If(msk_we_b, mask_b.eq(wr.data[:kb])),
            a_longer.eq(len_a > len_b),
        ]

        # ---- request delay for class B ----
        k1_valid, k2_valid = Signal(), Signal()
        k1_vrf, k2_vrf = Signal(VRF_BITS), Signal(VRF_BITS)
        k1_key, k2_key = Signal(kb), Signal(kb)
        self.sync += [
            k1_valid.eq(k_valid), k2_valid.eq(k1_valid),
            k1_vrf.eq(k_vrf), k2_vrf.eq(k1_vrf),
            k1_key.eq(k_key), k2_key.eq(k1_key),
        ]

        # ---- P0: pick the probe (B when the request 2 cycles older is real) and mask ----
        p1_cls = Signal()
        p1_vrf = Signal(VRF_BITS)
        p1_key = Signal(kb)
        sel_b = k2_valid
        self.sync += [
            p1_cls.eq(sel_b),
            p1_vrf.eq(Mux(sel_b, k2_vrf, k_vrf)),
            p1_key.eq(Mux(sel_b, k2_key & mask_b, k_key & mask_a)),
        ]

        # ---- P1: bucket index per way (H3) ----
        hin = Cat(p1_key, p1_vrf, p1_cls)
        assert len(hin) == hw
        p2_idx = [Signal(BUCKET_BITS, name=f'rtr_lpm_{fam}_idx{w}') for w in range(2)]
        for w in range(2):
            rows = HASH_ROWS[fam][w]
            self.sync += p2_idx[w].eq(Cat(*[
                _parity([hin[b] for b in range(hw) if (rows[i] >> b) & 1]) for i in range(BUCKET_BITS)
            ]))
        p2_tag = Signal(hw)
        self.sync += p2_tag.eq(hin)

        # stash (IPv6): compared against the masked key in two steps, result carried to P4.
        # P1 registers per-entry chunk equalities (<= 17 bits each) together with a
        # snapshot of the entry's valid flag and result (a row rewritten on that edge
        # answers old, as before); P2 ANDs the chunks and selects the result.
        p3_stash_hit = Signal()
        p3_stash_res = Signal(NH_BITS + 2)
        if n_stash:
            st = [Signal(sw, name=f'rtr_lpm_{fam}_stash{i}') for i in range(n_stash)]
            st_we = [_pre_we(in_sel & (in_sub == SUB_STASH) & (in_idx[:2] == i), f'st_we{i}')
                     for i in range(n_stash)]
            for i in range(n_stash):
                self.sync += If(st_we[i], st[i].eq(wr.data[:sw]))
            n_chunks = 8
            bounds = [hw * c // n_chunks for c in range(n_chunks + 1)]
            st_hits = []
            st_res = []
            for i in range(n_stash):
                ceq = Signal(n_chunks, name=f'rtr_lpm_{fam}_st_ceq{i}')
                sv = Signal(name=f'rtr_lpm_{fam}_st_v{i}')
                sres = Signal(NH_BITS + 2, name=f'rtr_lpm_{fam}_st_res{i}')
                self.sync += [
                    ceq.eq(Cat(*[_eq(st[i][bounds[c]:bounds[c + 1]], hin[bounds[c]:bounds[c + 1]])
                                 for c in range(n_chunks)])),
                    sv.eq(st[i][sw - 2:sw] != 0),
                    sres.eq(st[i][hw:sw]),
                ]
                h = Signal()
                self.comb += h.eq(sv & reduce(and_, [ceq[c] for c in range(n_chunks)]))
                st_hits.append(h)
                st_res.append(Mux(h, sres, 0))
            self.sync += [
                p3_stash_hit.eq(reduce(or_, st_hits)),
                p3_stash_res.eq(reduce(or_, st_res)),
            ]

        # ---- P2: block-RAM read (one SDP bank per way); P3: data registered ----
        p3_tag = Signal(hw)
        self.sync += p3_tag.eq(p2_tag)
        p4_bucket = []
        for w in range(2):
            mem = Memory(bw, N_BUCKETS, name=f'rtr_lpm_{fam}_w{w}')
            wp = mem.get_port(write_capable=True)
            rp = mem.get_port(has_re=True)
            self.specials += mem, wp, rp
            # write address/enable/data registered next to the bank
            we = Signal(name=f'rtr_lpm_{fam}_w{w}_we')
            wa = Signal(BUCKET_BITS, name=f'rtr_lpm_{fam}_w{w}_wa')
            wd = Signal(bw)
            for r in (we, wa):
                r.attr.add(('syn_preserve', 1))
            self.sync += [
                we.eq(wr.en & wr_family_sel & (wr.sub == SUB_BUCKET) & (wr.idx[9] == w)),
                wa.eq(wr.idx[:BUCKET_BITS]),
                wd.eq(wr.data[:bw]),
            ]
            # Same-address read and write on one edge is not allowed (UG300): skip the
            # read and return the word being written.
            collide = Signal()
            bypass = Signal()
            wd_q = Signal(bw)
            data = Signal(bw, name=f'rtr_lpm_{fam}_w{w}_q')
            self.comb += [
                wp.adr.eq(wa), wp.dat_w.eq(wd), wp.we.eq(we),
                collide.eq(we & _eq(wa, p2_idx[w])),
                rp.adr.eq(p2_idx[w]),
                rp.re.eq(~collide),
            ]
            self.sync += [
                bypass.eq(collide), wd_q.eq(wd),
                data.eq(Mux(bypass, wd_q, rp.dat_r)),
            ]
            p4_bucket.append(data)
        p4_tag = Signal(hw)
        p4_stash_hit = Signal()
        p4_stash_res = Signal(NH_BITS + 2)
        self.sync += [p4_tag.eq(p3_tag), p4_stash_hit.eq(p3_stash_hit), p4_stash_res.eq(p3_stash_res)]

        # ---- P4: compare every slot of both ways (and the stash result) ----
        hit_terms = []
        res_terms = []
        for w in range(2):
            for s in range(slots):
                word = p4_bucket[w][s * sw:(s + 1) * sw]
                h = Signal()
                self.comb += h.eq((word[sw - 2:sw] != 0) & _eq(word[:hw], p4_tag))
                hit_terms.append(h)
                res_terms.append(Mux(h, word[hw:sw], 0))
        hit_terms.append(p4_stash_hit)
        res_terms.append(Mux(p4_stash_hit, p4_stash_res, 0))
        # a key is in at most one place, or (mid-move) in two places with equal content,
        # so OR-ing the hit results is exact
        p5_hit = Signal()
        p5_res = Signal(NH_BITS + 2)   # nh | act (internal 1..3)
        self.sync += [
            p5_hit.eq(reduce(or_, hit_terms)),
            p5_res.eq(reduce(or_, res_terms)),
        ]
        # class A result waits for class B (same request, 2 cycles later)
        a_hit = Signal()
        a_res = Signal(NH_BITS + 2)
        a_hit_d = Signal()
        a_res_d = Signal(NH_BITS + 2)
        self.sync += [a_hit_d.eq(p5_hit), a_res_d.eq(p5_res), a_hit.eq(a_hit_d), a_res.eq(a_res_d)]

        # ---- TCAM: matched on K (c+1), priority-selected at c+2, carried to c+8 ----
        t_valid = [Signal() for _ in range(n_tcam)]
        t_pfx = [Signal(tb) for _ in range(n_tcam)]
        t_msk = [Signal(tb) for _ in range(n_tcam)]
        t_vrf = [Signal(VRF_BITS) for _ in range(n_tcam)]
        t_res = [Signal(NH_BITS + 2) for _ in range(n_tcam)]
        t_len = [Signal(8) for _ in range(n_tcam)]
        t_we = [_pre_we(in_sel & (in_sub == SUB_TCAM) & (in_idx[:3] == i), f't_we{i}')
                for i in range(n_tcam)]
        wr_len = wr.data[64 + 16:64 + 24]
        wr_pfx = Cat(wr.data[32:64], wr.data[0:32]) if tb == 64 else wr.data[0:32]
        wr_msk = Cat(wr.data[128:160], wr.data[96:128]) if tb == 64 else wr.data[96:128]
        for i in range(n_tcam):
            self.sync += If(t_we[i],
                t_valid[i].eq(wr.data[64]),
                t_pfx[i].eq(wr_pfx),
                t_msk[i].eq(wr_msk),
                t_vrf[i].eq(wr.data[64 + 4:64 + 8]),
                # route action a (0..2) -> internal a + 1, as in the hash slots
                t_res[i].eq(Cat(wr.data[64 + 8:64 + 16], wr.data[64 + 1:64 + 3] + 1)),
                t_len[i].eq(wr_len),
            )
        k_top = k_key[kb - tb:kb]
        tm = Signal(n_tcam)
        t_pay = [Signal(NH_BITS + 2 + 8) for _ in range(n_tcam)]
        self.sync += [
            tm.eq(Cat(*[t_valid[i] & _eq(t_vrf[i], k_vrf) & _is_zero((k_top ^ t_pfx[i]) & t_msk[i])
                        for i in range(n_tcam)])),
            # payload snapshotted with the match (a row rewritten on that edge answers old)
            *[t_pay[i].eq(Cat(t_res[i], t_len[i])) for i in range(n_tcam)],
        ]
        sel = t_pay[n_tcam - 1]
        for i in reversed(range(n_tcam - 1)):
            sel = Mux(tm[i], t_pay[i], sel)
        t_hit = Signal()
        t_sel = Signal(NH_BITS + 2 + 8)
        self.sync += [t_hit.eq(tm != 0), t_sel.eq(sel)]   # c+3
        for k in range(5):                                # -> c+8
            h, s_ = Signal(), Signal(len(t_sel))
            self.sync += [h.eq(t_hit), s_.eq(t_sel)]
            t_prev = t_sel                                # t_sel in the next cycle
            t_hit, t_sel = h, s_

        # The TCAM length compares against both class lengths, registered on the edge
        # that loads t_sel, len_a and len_b, so each flop equals the compare of their
        # current values (reset 1: all three reset to 0, and 0 >= 0). The merge then
        # selects a compare result instead of comparing against a muxed length.
        len_a_next = Mux(cfg_we, wr.data[8:16], len_a)
        len_b_next = Mux(cfg_we, wr.data[16:24], len_b)
        t_ge_a = Signal(reset=1, name=f'rtr_lpm_{fam}_t_ge_a')   # t_sel len >= len_a
        t_ge_b = Signal(reset=1, name=f'rtr_lpm_{fam}_t_ge_b')   # t_sel len >= len_b
        self.sync += [
            t_ge_a.eq(t_prev[NH_BITS + 2:] >= len_a_next),
            t_ge_b.eq(t_prev[NH_BITS + 2:] >= len_b_next),
        ]

        # ---- merge (c+8, combinational) ----
        b_hit, b_res = p5_hit, p5_res
        use_a = a_hit & (~b_hit | a_longer)
        h_hit = a_hit | b_hit
        h_res = Mux(use_a, a_res, b_res)
        use_t = t_hit & (~h_hit | Mux(use_a, t_ge_a, t_ge_b))
        self.hit = Signal()
        self.res = Signal(NH_BITS + 2)
        self.comb += [
            self.hit.eq(self.enable & (use_t | h_hit)),
            self.res.eq(Mux(use_t, t_sel[:NH_BITS + 2], h_res)),
        ]


class HashLPM(LiteXModule):
    """Block-RAM hash LPM for IPv4 and IPv6 (one request per cycle).

    Write port (table command, registered once here): ``wr_en``, ``wr_v6``,
    ``wr_addr`` (sub-table in [15:12], see lpm_model), ``wr_data`` (160 bits).
    """
    LATENCY = 8
    WR_LATENCY = 2

    def __init__(self):
        self.wr_en = Signal()
        self.wr_v6 = Signal()
        self.wr_addr = Signal(16)
        self.wr_data = Signal(160)

        wr = Record([('en', 1), ('v6', 1), ('sub', 4), ('idx', 12), ('data', 160)])
        for r in (wr.en,):
            r.attr.add(('syn_preserve', 1))
        self.sync += [
            wr.en.eq(self.wr_en), wr.v6.eq(self.wr_v6),
            wr.sub.eq(self.wr_addr[12:16]), wr.idx.eq(self.wr_addr[:12]),
            wr.data.eq(self.wr_data),
        ]

        lk = Record([
            ('valid', 1),
            ('l3_type', 3),
            ('vrf_id', 4),
            ('dst_ip_v4', 32),
            ('dst_ip_v6', 128),
            ('hit', 1),
            ('action', 2),
            ('nexthop_id', 8),
        ])
        self.lookups = [lk]

        k_valid = Signal()
        k_v4 = Signal()
        k_v6 = Signal()
        k_vrf = Signal(VRF_BITS)
        k_dst4 = Signal(32)
        k_dst6 = Signal(128)
        self.sync += [
            k_valid.eq(lk.valid),
            k_v4.eq(lk.l3_type == L3_IPV4),
            k_v6.eq(lk.l3_type == L3_IPV6),
            k_vrf.eq(lk.vrf_id),
            k_dst4.eq(lk.dst_ip_v4),
            k_dst6.eq(lk.dst_ip_v6),
        ]
        wr_in = dict(en=self.wr_en, sub=self.wr_addr[12:16], idx=self.wr_addr[:12])
        self.submodules.v4 = v4 = _Family('v4', wr, k_valid, k_vrf, k_dst4, ~wr.v6, wr_in, ~self.wr_v6)
        self.submodules.v6 = v6 = _Family('v6', wr, k_valid, k_vrf, k_dst6, wr.v6, wr_in, self.wr_v6)

        # family of the request 7 cycles after K (c+8)
        f4, f6 = k_v4, k_v6
        for _ in range(7):
            n4, n6 = Signal(), Signal()
            self.sync += [n4.eq(f4), n6.eq(f6)]
            f4, f6 = n4, n6
        res = Signal(NH_BITS + 2)
        self.comb += [
            If(f4,
                lk.hit.eq(v4.hit), res.eq(v4.res),
            ).Elif(f6,
                lk.hit.eq(v6.hit), res.eq(v6.res),
            ),
            lk.nexthop_id.eq(res[:NH_BITS]),
            lk.action.eq(res[NH_BITS:] - 1),
        ]
