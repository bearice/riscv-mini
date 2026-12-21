"""Hash LPM: shared constants, hash functions, entry encodings and a reference driver.

The hardware (``hash_lpm.py``) and software (the Linux driver, tests) must agree on
everything here. See docs/platforms/mega138k_ae350/router-lookup-bsram.md.

Per address family there are two hash length classes (A and B, set at run time),
each a two-way cuckoo table with ``slots`` entries per bucket, plus a small TCAM
and (IPv6 only) a stash. A lookup probes class A and class B and takes the longest
of the class hits and the TCAM hit (equal length: TCAM wins).

Key of a hash entry: (masked prefix, vrf, class). Hash input vector, LSB first:
``prefix (KB bits) | vrf (4) | cls (1)``. Each way's bucket index is an H3 hash:
bit i is the parity of (input & ROW[way][i]).

Slot word, LSB first: ``prefix (KB) | vrf (4) | cls (1) | nh (8) | act (2)``.
``act`` is the internal action: 0 = empty slot, 1/2/3 = route action 0/1/2
(FWD / LOCAL / DROP). An all-zero word (block-RAM power-up content) is empty.
"""
import random

BUCKET_BITS = 9
N_BUCKETS = 1 << BUCKET_BITS
VRF_BITS = 4
NH_BITS = 8

FAMILIES = {
    # key bits, slots per bucket, TCAM entries, TCAM key bits, stash entries,
    # default class lengths (A, B)
    'v4': dict(kb=32, slots=2, n_tcam=4, tcam_bits=32, n_stash=0, len_a=32, len_b=24),
    'v6': dict(kb=128, slots=1, n_tcam=8, tcam_bits=64, n_stash=4, len_a=128, len_b=64),
}

EXPAND_CAP = 16


def slot_bits(kb):
    return kb + VRF_BITS + 1 + NH_BITS + 2


def _rank(vectors):
    """GF(2) rank of a list of ints."""
    basis = []
    for v in vectors:
        for b in basis:
            v = min(v, v ^ b)
        if v:
            basis.append(v)
    return len(basis)


def _make_rows(width, seed):
    """BUCKET_BITS random rows over ``width`` input bits such that every window of
    8 consecutive input bits (where route expansions vary) maps injectively.

    Built column by column: each new column (its 9-bit image) is drawn outside the
    span of the previous 7 columns, which makes every sliding window of 8 columns
    linearly independent."""
    rnd = random.Random(seed)
    cols = []
    for c in range(width):
        prev = cols[max(0, c - 7):c]
        span = {0}
        for v in prev:
            span |= {x ^ v for x in span}
        while True:
            v = rnd.getrandbits(BUCKET_BITS)
            if v not in span:
                break
        cols.append(v)
    return [sum(((cols[c] >> i) & 1) << c for c in range(width)) for i in range(BUCKET_BITS)]


HASH_ROWS = {
    fam: [_make_rows(p['kb'] + VRF_BITS + 1, seed=0x4C504D00 + 16 * n + way) for way in range(2)]
    for n, (fam, p) in enumerate(FAMILIES.items())
}


def hash_input(fam, prefix, vrf, cls):
    kb = FAMILIES[fam]['kb']
    return prefix | (vrf << kb) | (cls << (kb + VRF_BITS))


def bucket_index(fam, way, prefix, vrf, cls):
    x = hash_input(fam, prefix, vrf, cls)
    return sum((bin(x & row).count('1') & 1) << i for i, row in enumerate(HASH_ROWS[fam][way]))


def prefix_mask(kb, plen):
    return ((1 << plen) - 1) << (kb - plen)


def encode_slot(fam, prefix, vrf, cls, nh, action):
    kb = FAMILIES[fam]['kb']
    return (prefix | (vrf << kb) | (cls << (kb + 4)) | (nh << (kb + 5)) | ((action + 1) << (kb + 13)))


def encode_bucket(fam, slots):
    """``slots``: list of slot words (0 = empty) -> bucket word."""
    w = slot_bits(FAMILIES[fam]['kb'])
    return sum(s << (w * i) for i, s in enumerate(slots))


def tcam_data2(valid, action, vrf, nh, plen):
    return int(valid) | (action << 1) | (vrf << 4) | (nh << 8) | (plen << 16)


def config_data0(enable, len_a, len_b):
    return int(enable) | (len_a << 8) | (len_b << 16)


# Table command sub-addresses (addr[15:12]) under TABLE_L3_V4 / TABLE_L3_V6
SUB_BUCKET = 0   # addr[9] = way, addr[8:0] = bucket; data0.. = bucket word
SUB_TCAM = 1     # addr[2:0] = entry; data2 = tcam_data2; prefix and mask (top-aligned):
                 #   IPv4: data0 = prefix, data3 = mask
                 #   IPv6: data0/data1 = prefix[63:32]/[31:0], data3/data4 = mask[63:32]/[31:0]
SUB_STASH = 2    # addr[1:0] = entry; data0.. = slot word (v6 only)
SUB_CONFIG = 3   # data0 = config_data0 (enable, class lengths)
SUB_MASK = 4     # addr[0] = class; data0.. = class prefix mask (KB bits, prefix_mask());
                 # written together with the class lengths while the family is disabled


def words(value, n):
    return [(value >> (32 * i)) & 0xFFFFFFFF for i in range(n)]


class TableFull(Exception):
    pass


class FamilyModel:
    """Reference driver for one family: full rebuild from a route set.

    ``routes``: {(vrf, prefix, plen): (action, nh)}; prefix is the full-width address
    with the host bits zero. Produces the hardware tables (buckets, TCAM, stash) that
    satisfy the expansion invariant: a hash entry (class C, p) holds the longest route
    of length <= len(C) covering p, and is not installed when that route is not a hash
    route (so the lookup falls to the TCAM).
    """

    def __init__(self, fam, len_a=None, len_b=None, cap=EXPAND_CAP, max_kicks=64, seed=1):
        p = FAMILIES[fam]
        self.fam = fam
        self.kb = p['kb']
        self.slots = p['slots']
        self.n_tcam = p['n_tcam']
        self.tcam_bits = p['tcam_bits']
        self.n_stash = p['n_stash']
        self.len_a = p['len_a'] if len_a is None else len_a
        self.len_b = p['len_b'] if len_b is None else len_b
        self.cap = cap
        self.max_kicks = max_kicks
        self.rnd = random.Random(seed)

    def cls_len(self, cls):
        return self.len_a if cls == 0 else self.len_b

    def _hash_class(self, plen):
        """Class a route of length ``plen`` expands into, or None (TCAM)."""
        for cls in (0, 1):
            cl = self.cls_len(cls)
            other = self.cls_len(1 - cls)
            # class C takes lengths in (other, C] when other < C, else [0, C]
            lo = other + 1 if other < cl else 0
            if lo <= plen <= cl and (1 << (cl - plen)) <= self.cap:
                return cls
        return None

    def build(self, routes, force_tcam=()):
        tcam_routes = set(force_tcam)
        while True:
            try:
                return self._build(routes, tcam_routes)
            except _MoveToTcam as e:
                tcam_routes.add(e.route)

    def _build(self, routes, tcam_routes):
        hash_route = {}
        for r in routes:
            cls = None if r in tcam_routes else self._hash_class(r[2])
            if cls is None:
                tcam_routes.add(r)
            else:
                hash_route[r] = cls
        if len(tcam_routes) > self.n_tcam:
            raise TableFull('TCAM')
        for r in tcam_routes:
            if r[2] > self.tcam_bits:
                raise TableFull('prefix longer than the TCAM key')

        # candidate entries and their invariant value
        cands = {}
        for (vrf, pfx, plen), cls in hash_route.items():
            cl = self.cls_len(cls)
            for k in range(1 << (cl - plen)):
                p = pfx | (k << (self.kb - cl))
                cands[(cls, vrf, p)] = None
        entries = {}
        owner = {}
        for (cls, vrf, p) in cands:
            best = self._longest(routes, vrf, p, self.cls_len(cls))
            if best is None or best in tcam_routes:
                continue
            entries[(cls, vrf, p)] = routes[best]
            owner[(cls, vrf, p)] = best

        # cuckoo placement
        table = [[[None] * self.slots for _ in range(N_BUCKETS)] for _ in range(2)]
        stash = []
        for key in sorted(entries, key=lambda k: (k[0], k[1], k[2])):
            left = self._insert(table, key)
            if left is not None:
                if len(stash) < self.n_stash:
                    stash.append(left)
                else:
                    raise _MoveToTcam(owner[left])

        tcam = sorted(tcam_routes, key=lambda r: -r[2])
        return Tables(self, table, stash, tcam, entries, routes)

    def _insert(self, table, key):
        cur = key
        for _ in range(self.max_kicks):
            cls, vrf, p = cur
            for way in (0, 1):
                b = table[way][bucket_index(self.fam, way, p, vrf, cls)]
                for s in range(self.slots):
                    if b[s] is None:
                        b[s] = cur
                        return None
            way = self.rnd.randrange(2)
            s = self.rnd.randrange(self.slots)
            b = table[way][bucket_index(self.fam, way, p, vrf, cls)]
            b[s], cur = cur, b[s]
        return cur

    def _longest(self, routes, vrf, addr, max_len):
        best = None
        for r in routes:
            if r[0] != vrf or r[2] > max_len:
                continue
            if (addr & prefix_mask(self.kb, r[2])) == r[1]:
                if best is None or r[2] > best[2]:
                    best = r
        return best

    def lookup(self, routes, vrf, addr):
        """Reference longest-prefix match: (action, nh) or None."""
        best = self._longest(routes, vrf, addr, self.kb)
        return None if best is None else routes[best]


class _MoveToTcam(Exception):
    def __init__(self, route):
        self.route = route


class Tables:
    def __init__(self, model, table, stash, tcam, entries, routes):
        self.model = model
        self.table = table
        self.stash = stash
        self.tcam = tcam
        self.entries = entries
        self.routes = routes

    def slot_word(self, key):
        if key is None:
            return 0
        cls, vrf, p = key
        act, nh = self.entries[key]
        return encode_slot(self.model.fam, p, vrf, cls, nh, act)

    def commands(self, enable=True):
        """Table writes (sub, index, data words) that install these tables."""
        m = self.model
        n_words = 5
        out = [(SUB_CONFIG, 0, [config_data0(0, m.len_a, m.len_b)])]
        for cls in (0, 1):
            out.append((SUB_MASK, cls, words(prefix_mask(m.kb, m.cls_len(cls)), n_words)))
        for way in range(2):
            for b in range(N_BUCKETS):
                word = encode_bucket(m.fam, [self.slot_word(k) for k in self.table[way][b]])
                if word:
                    out.append((SUB_BUCKET, (way << 9) | b, words(word, n_words)))
        for i in range(m.n_stash):
            word = self.slot_word(self.stash[i]) if i < len(self.stash) else 0
            out.append((SUB_STASH, i, words(word, n_words)))
        for i in range(m.n_tcam):
            if i < len(self.tcam):
                vrf, pfx, plen = self.tcam[i]
                act, nh = self.routes[self.tcam[i]]
                msk = prefix_mask(m.tcam_bits, plen)
                if m.fam == 'v6':
                    hi = pfx >> 64
                    d = [hi >> 32, hi & 0xFFFFFFFF, tcam_data2(1, act, vrf, nh, plen),
                         msk >> 32, msk & 0xFFFFFFFF]
                else:
                    d = [pfx, 0, tcam_data2(1, act, vrf, nh, plen), msk, 0]
            else:
                d = [0, 0, 0, 0, 0]
            out.append((SUB_TCAM, i, d))
        if enable:
            out.append((SUB_CONFIG, 0, [config_data0(1, m.len_a, m.len_b)]))
        return out

    def hw_lookup(self, vrf, addr, enabled=True):
        """What the hardware returns for (vrf, addr): (action, nh) or None."""
        m = self.model
        if not enabled:
            return None
        best = None   # (len, rank, value); rank: hash 0, TCAM 1 (wins ties)
        for cls in (0, 1):
            cl = m.cls_len(cls)
            key = (cls, vrf, addr & prefix_mask(m.kb, cl))
            found = any(key in self.table[way][bucket_index(m.fam, way, key[2], vrf, cls)]
                        for way in (0, 1)) or key in self.stash
            if found:
                cand = (cl, 0, self.entries[key])
                best = cand if best is None or cand[:2] > best[:2] else best
        for r in self.tcam:
            tvrf, pfx, plen = r
            if tvrf == vrf and (addr & prefix_mask(m.kb, plen)) == pfx:
                cand = (plen, 1, self.routes[r])
                best = cand if best is None or cand[:2] > best[:2] else best
                break
        return None if best is None else best[2]


class RouteShadow:
    """Route-set driver: keeps the routes of both families, rebuilds the tables with
    FamilyModel and returns the table writes that changed since the last sync.

    ``legacy_write`` accepts the old TCAM-style route command (entry index, prefix,
    mask, meta word) so existing tests and tools can keep their route programming:
      IPv4: d0 = prefix, d1 = mask, d2 = valid[0] | action[2:1] | vrf[7:4] | nh[15:8]
      IPv6: d0/d1 = prefix[127:96]/[95:64], d2 = same | prefix_len[22:16] (<= 64)
    The entry index only names the route (rewriting an index replaces it; valid = 0
    deletes it). Writes are not ordered for hitless updates (tests program tables
    before sending traffic).
    """

    def __init__(self):
        self.models = {fam: FamilyModel(fam) for fam in FAMILIES}
        self.named = {fam: {} for fam in FAMILIES}     # name -> (route key, value)
        self.last = {fam: None for fam in FAMILIES}

    def set(self, fam, name, vrf, prefix, plen, action, nh):
        self.named[fam][name] = ((vrf, prefix & prefix_mask(FAMILIES[fam]['kb'], plen), plen), (action, nh))

    def delete(self, fam, name):
        self.named[fam].pop(name, None)

    def legacy_write(self, v6, idx, d0, d1, d2):
        fam = 'v6' if v6 else 'v4'
        if not d2 & 1:
            self.delete(fam, idx)
        elif v6:
            self.set(fam, idx, (d2 >> 4) & 0xF, ((d0 << 32) | d1) << 64, (d2 >> 16) & 0x7F,
                     (d2 >> 1) & 3, (d2 >> 8) & 0xFF)
        else:
            self.set(fam, idx, (d2 >> 4) & 0xF, d0, bin(d1).count('1'), (d2 >> 1) & 3, (d2 >> 8) & 0xFF)
        return self.sync(fam)

    def sync(self, fam):
        routes = dict(self.named[fam].values())
        tables = self.models[fam].build(routes)
        new = _command_map(tables)
        old = self.last[fam]
        self.last[fam] = new
        out = []
        if old is None:
            return [(sub, idx, d) for (sub, idx), d in new.items()]
        for key, d in new.items():
            if old.get(key) != d:
                out.append((key[0], key[1], d))
        for key in old:
            if key not in new:
                out.append((key[0], key[1], [0] * 5))
        return out


def _command_map(tables):
    cmds = {}
    for sub, idx, d in tables.commands(enable=False):
        cmds[(sub, idx)] = list(d) + [0] * (5 - len(d))
    cmds[(SUB_CONFIG, 0)] = [config_data0(1, tables.model.len_a, tables.model.len_b), 0, 0, 0, 0]
    return cmds
