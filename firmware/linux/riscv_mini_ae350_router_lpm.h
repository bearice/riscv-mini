/* SPDX-License-Identifier: GPL-2.0 */
/*
 * Hash LPM driver core for the riscv-mini AE350 router (one address family).
 *
 * The hardware and every constant here follow
 * gateware/machines/mega138k_ae350/peripherals/router/lpm_model.py; the design
 * is docs/platforms/mega138k_ae350/router-lookup-bsram.md and section 8 of
 * router-linux-control-plane.md. This file has no kernel dependency beyond a
 * few types, so tests/mega138k_ae350/lpm_harness.c builds it in user space and
 * test_router_lpm_driver.py checks it against lpm_model.py.
 *
 * Per family there are two hash length classes A and B (two-way cuckoo, one
 * BSRAM bank per way, `slots` per bucket), a small TCAM and (IPv6) a stash. A
 * lookup returns the longest of the class-A hit, the class-B hit and the TCAM
 * hit; at equal length the TCAM wins.
 *
 * Route set invariant (the same as lpm_model.FamilyModel): a hash entry
 * (class C, vrf, p) is present exactly when the longest installed route of
 * length <= len(C) covering p is a hash route of class C, and then holds that
 * route's action and nexthop. A route of class C therefore only ever changes
 * the <= 16 class-C entries inside its own span, which is what makes every
 * update small.
 *
 * Updates are hitless: every table command leaves each address resolving to
 * its old or its new result.
 *  - An entry changes value in place (one bucket write).
 *  - Cuckoo moves write the new position before the old one is overwritten;
 *    the hardware tolerates a key present in both ways.
 *  - A route moving to the TCAM is written there before its hash entries go;
 *    a TCAM route leaving has the entries it uncovers written first.
 *  - The TCAM is kept sorted by descending prefix length; insertion shifts
 *    from the end, deletion from the hole, so the only transient is a
 *    duplicated entry.
 * Writes for one update are computed on the shadow first and only sent when
 * the whole update fits, so a failed insertion never touches the hardware.
 */
#ifndef RISCV_MINI_AE350_ROUTER_LPM_H
#define RISCV_MINI_AE350_ROUTER_LPM_H

#ifdef __KERNEL__
#include <linux/errno.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/types.h>
#define LPM_ZALLOC(n)	kvzalloc((n), GFP_KERNEL)
#define LPM_FREE(p)	kvfree(p)
#define LPM_REALLOC(p, n, old)	lpm_krealloc((p), (n), (old))
static inline void *lpm_krealloc(void *p, size_t n, size_t old)
{
	void *q = kvzalloc(n, GFP_KERNEL);

	if (q && p)
		memcpy(q, p, old);
	if (q)
		kvfree(p);
	return q;
}
#else
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
typedef int8_t s8;
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
#define LPM_ZALLOC(n)	calloc(1, (n))
#define LPM_FREE(p)	free(p)
#define LPM_REALLOC(p, n, old)	realloc((p), (n))
#endif

#define LPM_BUCKET_BITS		9
#define LPM_BUCKETS		(1 << LPM_BUCKET_BITS)
#define LPM_VRFS		16
#define LPM_EXPAND_SHIFT	4	/* EXPAND_CAP = 16 */
#define LPM_MAX_ROUTES		4096
#define LPM_RHASH		4096
#define LPM_BFS_NODES		512
/* Soft (neighbour host) routes stop at 85% of the hash slots: real routes first. */
#define LPM_SOFT_LOAD_PCT	85
#define LPM_NOPOS		(-1000)	/* not a slot or stash position */

/* Table command sub-tables, addr[15:12] */
#define LPM_SUB_BUCKET		0
#define LPM_SUB_TCAM		1
#define LPM_SUB_STASH		2
#define LPM_SUB_CONFIG		3
#define LPM_SUB_MASK		4

/* Route actions (slot act - 1, TCAM action) */
#define LPM_ACT_FWD		0
#define LPM_ACT_LOCAL		1
#define LPM_ACT_DROP		2

#define LPM_IN_HASH		1
#define LPM_IN_TCAM		2

/* H3 hash rows (lpm_model.HASH_ROWS), LSB-first 32-bit words of the input
 * vector prefix | vrf << kb | cls << (kb + 4). */
static const u32 lpm_rows_v4[2][LPM_BUCKET_BITS][2] = {
	{
		{ 0x4ab24ca8, 0x00000013 },
		{ 0x483f5fe8, 0x0000000e },
		{ 0xd974d93c, 0x00000005 },
		{ 0x61ae8847, 0x0000000a },
		{ 0xd77a64d8, 0x00000015 },
		{ 0x963d4131, 0x0000001f },
		{ 0xca23452c, 0x0000001e },
		{ 0x2c27ce6f, 0x0000001b },
		{ 0xf68a75fc, 0x00000016 },
	},
	{
		{ 0x7a78c1bc, 0x00000002 },
		{ 0xa504eb6a, 0x0000001b },
		{ 0xad81c679, 0x0000000b },
		{ 0xaf0d7d5f, 0x00000008 },
		{ 0x4fe6ab23, 0x0000001c },
		{ 0xd4b00927, 0x0000000b },
		{ 0xbc9c15f3, 0x0000000f },
		{ 0xe70fb595, 0x00000008 },
		{ 0x4c0c708d, 0x0000000a },
	},
};
static const u32 lpm_rows_v6[2][LPM_BUCKET_BITS][5] = {
	{
		{ 0x02a14f73, 0x62226921, 0x953c7402, 0x2fd2e51e, 0x0000001b },
		{ 0x652c5b5d, 0x0a329ed2, 0xb3f9e529, 0xade22aac, 0x00000011 },
		{ 0x39a7b717, 0x16f8e53e, 0x3c31019b, 0xd788ffd6, 0x00000012 },
		{ 0x2c3a0b12, 0xaf42e6cf, 0x25fdf55b, 0x62b7be77, 0x00000005 },
		{ 0x2ed00782, 0x8524f399, 0x55e179a1, 0x973db8ca, 0x00000019 },
		{ 0xe2464c38, 0x04334a75, 0x989a93c8, 0x8515ce90, 0x00000000 },
		{ 0x32787990, 0xc272436f, 0x1b483737, 0xbc5f69c7, 0x00000012 },
		{ 0x205b06f9, 0x46dc26ad, 0x6fdc4a87, 0x24217d8b, 0x00000012 },
		{ 0xc33f5032, 0xeea0f022, 0xa3b010df, 0x16e9c854, 0x00000014 },
	},
	{
		{ 0xb0735cd8, 0x889f5921, 0xd8ff9956, 0x7659b291, 0x00000018 },
		{ 0x910bb7ff, 0x61c63543, 0xdfff160f, 0x4df47435, 0x00000019 },
		{ 0x5eb004bb, 0xd185a6a1, 0x886c9fe0, 0x9906538c, 0x0000000a },
		{ 0x757f861c, 0x1788a5a7, 0x97f74dc5, 0xb7cfbf67, 0x0000001e },
		{ 0x9015088c, 0x1ce5d5bf, 0xc2f05304, 0x53efa183, 0x00000010 },
		{ 0x48ea7135, 0x2379df35, 0x1ccac910, 0x7f126e45, 0x00000014 },
		{ 0x9dd8f53f, 0xc2042afa, 0x745df996, 0x3d853133, 0x00000004 },
		{ 0xc73b8ba6, 0x4f4e6abd, 0xa0721afa, 0xed939597, 0x00000003 },
		{ 0x9e7c547f, 0xdfca22b8, 0x569db439, 0x105358a6, 0x0000001e },
	},
};

struct lpm_addr {
	u32 w[4];	/* kb-bit integer, w[0] least significant */
};

struct lpm_params {
	unsigned int kb;	/* key bits: 32 or 128 */
	unsigned int slots;	/* slots per bucket */
	unsigned int n_tcam;
	unsigned int tcam_bits;
	unsigned int n_stash;
	unsigned int len_a, len_b;	/* default class lengths */
	unsigned int hw_words;	/* words of the hash input vector */
	const u32 *rows;	/* [2][LPM_BUCKET_BITS][hw_words] */
};

static const struct lpm_params lpm_params_v4 = {
	.kb = 32, .slots = 2, .n_tcam = 4, .tcam_bits = 32, .n_stash = 0,
	.len_a = 32, .len_b = 24, .hw_words = 2, .rows = &lpm_rows_v4[0][0][0],
};

static const struct lpm_params lpm_params_v6 = {
	.kb = 128, .slots = 1, .n_tcam = 8, .tcam_bits = 64, .n_stash = 4,
	.len_a = 128, .len_b = 64, .hw_words = 5, .rows = &lpm_rows_v6[0][0][0],
};

#define LPM_MAX_SLOTS	2
#define LPM_MAX_TCAM	8
#define LPM_MAX_STASH	4

struct lpm_route {
	struct lpm_addr pfx;
	u8 vrf, plen, act, nh;
	u8 where;	/* 0 free, LPM_IN_HASH, LPM_IN_TCAM */
	s8 cls;		/* hash class of a hash route, or of a TCAM route forced
			 * out of its class (cuckoo failure); -1 otherwise */
	u8 soft;
	int next;	/* route hash chain, or free list */
};

struct lpm_slot {
	struct lpm_addr p;
	u8 used, cls, vrf, nh, act;
};

struct lpm_op {
	u16 sub, addr;
	u32 d[5];
};

struct lpm_undo {
	int pos;	/* slot position, or -1 - stash index */
	struct lpm_slot old;
};

struct lpm_stats {
	u32 kicks;		/* cuckoo moves */
	u32 hash_fail;		/* entries that found no hash slot */
	u32 stash_used;		/* entries placed in the stash */
	u32 tcam_forced;	/* routes moved to the TCAM after a failure */
	u32 soft_refused;	/* host routes not installed */
};

struct lpm {
	const struct lpm_params *p;
	unsigned int len_a, len_b;
	bool enabled;

	struct lpm_route *routes;	/* LPM_MAX_ROUTES */
	int *rhash;			/* LPM_RHASH chain heads */
	int free_route;
	unsigned int n_routes;
	u16 (*plen_count)[129];		/* [LPM_VRFS][129] routes per length */

	struct lpm_slot *tab;		/* [2][LPM_BUCKETS][slots] */
	struct lpm_slot stash[LPM_MAX_STASH];
	int tcam[LPM_MAX_TCAM];		/* route indexes, descending length */
	unsigned int n_tcam;
	unsigned int used_slots;	/* hash slots in use */
	unsigned int n_entries;		/* hash entries incl. stash */

	struct lpm_op *ops;
	unsigned int n_ops, cap_ops;
	struct lpm_undo *undo;
	unsigned int n_undo, cap_undo;
	bool record_undo;

	/* BFS scratch */
	int *bfs_pos, *bfs_parent;
	u32 *bfs_seen;

	struct lpm_stats stats;

	int (*write)(void *ctx, unsigned int sub, unsigned int addr, const u32 d[5]);
	void *ctx;
};

/* ------------------------------------------------------------ bit helpers */

static inline void lpm_mask(const struct lpm *l, unsigned int plen, struct lpm_addr *m)
{
	unsigned int kb = l->p->kb, bit;

	memset(m, 0, sizeof(*m));
	for (bit = kb - plen; bit < kb; bit++)
		m->w[bit / 32] |= 1u << (bit % 32);
}

static inline void lpm_and(struct lpm_addr *a, const struct lpm_addr *m)
{
	int i;

	for (i = 0; i < 4; i++)
		a->w[i] &= m->w[i];
}

static inline bool lpm_addr_eq(const struct lpm_addr *a, const struct lpm_addr *b)
{
	return !memcmp(a, b, sizeof(*a));
}

static inline void lpm_masked(const struct lpm *l, const struct lpm_addr *a,
			      unsigned int plen, struct lpm_addr *out)
{
	struct lpm_addr m;

	lpm_mask(l, plen, &m);
	*out = *a;
	lpm_and(out, &m);
}

static inline bool lpm_covers(const struct lpm *l, const struct lpm_addr *pfx,
			      unsigned int plen, const struct lpm_addr *a)
{
	struct lpm_addr x;

	lpm_masked(l, a, plen, &x);
	return lpm_addr_eq(&x, pfx);
}

/* OR `n` (<= 32) bits of `val` into bit vector `v` at bit `pos`. */
static inline void lpm_bv_put(u32 *v, unsigned int pos, u32 val, unsigned int n)
{
	if (n < 32)
		val &= (1u << n) - 1;
	v[pos / 32] |= val << (pos % 32);
	if (pos % 32 && pos % 32 + n > 32)
		v[pos / 32 + 1] |= val >> (32 - pos % 32);
}

static inline void lpm_bv_put_addr(const struct lpm *l, u32 *v, unsigned int pos,
				   const struct lpm_addr *a)
{
	unsigned int i;

	for (i = 0; i < l->p->kb / 32; i++)
		lpm_bv_put(v, pos + 32 * i, a->w[i], 32);
}

static inline unsigned int lpm_parity32(u32 x)
{
	x ^= x >> 16;
	x ^= x >> 8;
	x ^= x >> 4;
	x ^= x >> 2;
	x ^= x >> 1;
	return x & 1;
}

static unsigned int lpm_bucket(const struct lpm *l, unsigned int way,
			       const struct lpm_addr *p, unsigned int vrf, unsigned int cls)
{
	const struct lpm_params *pp = l->p;
	u32 x[5] = { 0 };
	unsigned int i, j, b = 0;

	lpm_bv_put_addr(l, x, 0, p);
	lpm_bv_put(x, pp->kb, vrf, 4);
	lpm_bv_put(x, pp->kb + 4, cls, 1);
	for (i = 0; i < LPM_BUCKET_BITS; i++) {
		const u32 *row = pp->rows + (way * LPM_BUCKET_BITS + i) * pp->hw_words;
		u32 acc = 0;

		for (j = 0; j < pp->hw_words; j++)
			acc ^= x[j] & row[j];
		b |= lpm_parity32(acc) << i;
	}
	return b;
}

static inline unsigned int lpm_cls_len(const struct lpm *l, int cls)
{
	return cls ? l->len_b : l->len_a;
}

/* Class a route of length `plen` expands into, or -1 (TCAM only). */
static int lpm_hash_class(const struct lpm *l, unsigned int plen)
{
	int cls;

	for (cls = 0; cls < 2; cls++) {
		unsigned int cl = lpm_cls_len(l, cls), other = lpm_cls_len(l, !cls);
		unsigned int lo = other < cl ? other + 1 : 0;

		if (plen >= lo && plen <= cl && cl - plen <= LPM_EXPAND_SHIFT)
			return cls;
	}
	return -1;
}

/* ------------------------------------------------------------ encodings */

static inline unsigned int lpm_slot_bits(const struct lpm *l)
{
	return l->p->kb + 4 + 1 + 8 + 2;
}

static void lpm_encode_slot(const struct lpm *l, const struct lpm_slot *s, u32 *v,
			    unsigned int base)
{
	unsigned int kb = l->p->kb;

	if (!s->used)
		return;
	lpm_bv_put_addr(l, v, base, &s->p);
	lpm_bv_put(v, base + kb, s->vrf, 4);
	lpm_bv_put(v, base + kb + 4, s->cls, 1);
	lpm_bv_put(v, base + kb + 5, s->nh, 8);
	lpm_bv_put(v, base + kb + 13, s->act + 1, 2);
}

static inline struct lpm_slot *lpm_pos_slot(struct lpm *l, int pos)
{
	return pos >= 0 ? &l->tab[pos] : &l->stash[-1 - pos];
}

static inline int lpm_pos(const struct lpm *l, unsigned int way, unsigned int b, unsigned int s)
{
	return (way * LPM_BUCKETS + b) * l->p->slots + s;
}

static int lpm_op_push(struct lpm *l, unsigned int sub, unsigned int addr, const u32 d[5])
{
	struct lpm_op *op;

	if (l->n_ops == l->cap_ops) {
		unsigned int cap = l->cap_ops ? 2 * l->cap_ops : 64;
		struct lpm_op *n = LPM_REALLOC(l->ops, cap * sizeof(*n), l->cap_ops * sizeof(*n));

		if (!n)
			return -ENOMEM;
		l->ops = n;
		l->cap_ops = cap;
	}
	op = &l->ops[l->n_ops++];
	op->sub = sub;
	op->addr = addr;
	memcpy(op->d, d, sizeof(op->d));
	return 0;
}

/* Queue the write of the bucket or stash entry holding `pos`. */
static int lpm_op_pos(struct lpm *l, int pos)
{
	u32 d[5] = { 0 };

	if (pos < 0) {
		lpm_encode_slot(l, &l->stash[-1 - pos], d, 0);
		return lpm_op_push(l, LPM_SUB_STASH, -1 - pos, d);
	} else {
		unsigned int slots = l->p->slots, first = pos - pos % slots, s;
		unsigned int bucket = first / slots;	/* way * 512 + b */

		for (s = 0; s < slots; s++)
			lpm_encode_slot(l, &l->tab[first + s], d, s * lpm_slot_bits(l));
		return lpm_op_push(l, LPM_SUB_BUCKET, bucket, d);
	}
}

static void lpm_tcam_words(const struct lpm *l, const struct lpm_route *r, u32 d[5])
{
	memset(d, 0, 5 * sizeof(*d));
	if (!r)
		return;
	d[2] = 1 | (r->act << 1) | (r->vrf << 4) | ((u32)r->nh << 8) | ((u32)r->plen << 16);
	if (l->p->kb == 32) {
		d[0] = r->pfx.w[0];
		d[3] = r->plen ? ~0u << (32 - r->plen) : 0;
	} else {
		u64 m = r->plen ? ~0ull << (64 - r->plen) : 0;

		d[0] = r->pfx.w[3];
		d[1] = r->pfx.w[2];
		d[3] = m >> 32;
		d[4] = (u32)m;
	}
}

static int lpm_op_tcam(struct lpm *l, unsigned int i)
{
	u32 d[5];

	lpm_tcam_words(l, i < l->n_tcam ? &l->routes[l->tcam[i]] : NULL, d);
	return lpm_op_push(l, LPM_SUB_TCAM, i, d);
}

/* ------------------------------------------------------------ route set */

static unsigned int lpm_rhash(const struct lpm_addr *pfx, unsigned int vrf, unsigned int plen)
{
	u32 h = vrf * 0x9e3779b1u ^ plen;
	int i;

	for (i = 0; i < 4; i++) {
		h ^= pfx->w[i];
		h *= 0x85ebca6bu;
		h ^= h >> 13;
	}
	return h % LPM_RHASH;
}

static int lpm_route_find(const struct lpm *l, unsigned int vrf, const struct lpm_addr *pfx,
			  unsigned int plen)
{
	int i;

	for (i = l->rhash[lpm_rhash(pfx, vrf, plen)]; i >= 0; i = l->routes[i].next) {
		const struct lpm_route *r = &l->routes[i];

		if (r->vrf == vrf && r->plen == plen && lpm_addr_eq(&r->pfx, pfx))
			return i;
	}
	return -1;
}

static void lpm_route_link(struct lpm *l, int i)
{
	struct lpm_route *r = &l->routes[i];
	unsigned int h = lpm_rhash(&r->pfx, r->vrf, r->plen);

	r->next = l->rhash[h];
	l->rhash[h] = i;
	l->plen_count[r->vrf][r->plen]++;
}

static void lpm_route_unlink(struct lpm *l, int i)
{
	struct lpm_route *r = &l->routes[i];
	int *pp = &l->rhash[lpm_rhash(&r->pfx, r->vrf, r->plen)];

	while (*pp != i)
		pp = &l->routes[*pp].next;
	*pp = r->next;
	r->next = -1;
	l->plen_count[r->vrf][r->plen]--;
}

/* Longest installed route of length <= maxlen covering `a`, or -1. */
static int lpm_longest(const struct lpm *l, unsigned int vrf, const struct lpm_addr *a,
		       int maxlen)
{
	int len;

	for (len = maxlen; len >= 0; len--) {
		struct lpm_addr x;
		int i;

		if (!l->plen_count[vrf][len])
			continue;
		lpm_masked(l, a, len, &x);
		i = lpm_route_find(l, vrf, &x, len);
		if (i >= 0)
			return i;
	}
	return -1;
}

/* ------------------------------------------------------------ hash entries */

static int lpm_key_find(struct lpm *l, unsigned int cls, unsigned int vrf,
			const struct lpm_addr *p)
{
	unsigned int way, s;

	for (way = 0; way < 2; way++) {
		unsigned int b = lpm_bucket(l, way, p, vrf, cls);

		for (s = 0; s < l->p->slots; s++) {
			int pos = lpm_pos(l, way, b, s);
			const struct lpm_slot *e = &l->tab[pos];

			if (e->used && e->cls == cls && e->vrf == vrf && lpm_addr_eq(&e->p, p))
				return pos;
		}
	}
	for (s = 0; s < l->p->n_stash; s++) {
		const struct lpm_slot *e = &l->stash[s];

		if (e->used && e->cls == cls && e->vrf == vrf && lpm_addr_eq(&e->p, p))
			return -1 - (int)s;
	}
	return LPM_NOPOS;
}

static int lpm_undo_push(struct lpm *l, int pos)
{
	if (!l->record_undo)
		return 0;
	if (l->n_undo == l->cap_undo) {
		unsigned int cap = l->cap_undo ? 2 * l->cap_undo : 64;
		struct lpm_undo *n = LPM_REALLOC(l->undo, cap * sizeof(*n), l->cap_undo * sizeof(*n));

		if (!n)
			return -ENOMEM;
		l->undo = n;
		l->cap_undo = cap;
	}
	l->undo[l->n_undo].pos = pos;
	l->undo[l->n_undo].old = *lpm_pos_slot(l, pos);
	l->n_undo++;
	return 0;
}

/* Set slot `pos` (shadow + undo + queued write). */
static int lpm_set_pos(struct lpm *l, int pos, const struct lpm_slot *v)
{
	struct lpm_slot *e = lpm_pos_slot(l, pos);
	int ret = lpm_undo_push(l, pos);

	if (ret)
		return ret;
	if (pos >= 0)
		l->used_slots += (int)v->used - (int)e->used;
	l->n_entries += (int)v->used - (int)e->used;
	*e = *v;
	return lpm_op_pos(l, pos);
}

static void lpm_rollback(struct lpm *l, unsigned int n_ops, unsigned int n_undo)
{
	while (l->n_undo > n_undo) {
		struct lpm_undo *u = &l->undo[--l->n_undo];
		struct lpm_slot *e = lpm_pos_slot(l, u->pos);

		if (u->pos >= 0)
			l->used_slots += (int)u->old.used - (int)e->used;
		l->n_entries += (int)u->old.used - (int)e->used;
		*e = u->old;
	}
	l->n_ops = n_ops;
}

static inline bool lpm_seen(struct lpm *l, int pos)
{
	return l->bfs_seen[pos / 32] & (1u << (pos % 32));
}

static inline void lpm_see(struct lpm *l, int pos)
{
	l->bfs_seen[pos / 32] |= 1u << (pos % 32);
}

/*
 * Place a new entry: breadth-first search for the shortest cuckoo path to a
 * free slot, then shift the path from its free end back to the root, so each
 * displaced entry is in its new place before its old place is overwritten.
 */
static int lpm_place(struct lpm *l, const struct lpm_slot *v)
{
	unsigned int slots = l->p->slots, total = 2 * LPM_BUCKETS * slots;
	unsigned int head = 0, tail = 0, way, s;
	int found = -1, free_pos = -1, ret;

	for (way = 0; way < 2 && free_pos < 0; way++) {
		unsigned int b = lpm_bucket(l, way, &v->p, v->vrf, v->cls);

		for (s = 0; s < slots; s++)
			if (!l->tab[lpm_pos(l, way, b, s)].used) {
				free_pos = lpm_pos(l, way, b, s);
				break;
			}
	}
	if (free_pos >= 0)
		return lpm_set_pos(l, free_pos, v);

	memset(l->bfs_seen, 0, (total + 31) / 32 * sizeof(u32));
	for (way = 0; way < 2; way++) {
		unsigned int b = lpm_bucket(l, way, &v->p, v->vrf, v->cls);

		for (s = 0; s < slots; s++) {
			int pos = lpm_pos(l, way, b, s);

			if (lpm_seen(l, pos))
				continue;
			lpm_see(l, pos);
			l->bfs_pos[tail] = pos;
			l->bfs_parent[tail++] = -1;
		}
	}
	while (head < tail && found < 0) {
		int node = head++;
		int pos = l->bfs_pos[node];
		const struct lpm_slot *y = &l->tab[pos];
		unsigned int yway = pos / slots / LPM_BUCKETS;
		unsigned int b = lpm_bucket(l, !yway, &y->p, y->vrf, y->cls);

		for (s = 0; s < slots; s++) {
			int np = lpm_pos(l, !yway, b, s);

			if (!l->tab[np].used) {
				found = node;
				free_pos = np;
				break;
			}
			if (!lpm_seen(l, np) && tail < LPM_BFS_NODES) {
				lpm_see(l, np);
				l->bfs_pos[tail] = np;
				l->bfs_parent[tail++] = node;
			}
		}
	}
	if (found < 0) {
		l->stats.hash_fail++;
		return -ENOSPC;
	}
	/* shift: free_pos <- found <- parent ... <- root <- v */
	while (found >= 0) {
		int pos = l->bfs_pos[found];
		struct lpm_slot moved = l->tab[pos];

		ret = lpm_set_pos(l, free_pos, &moved);
		if (ret)
			return ret;
		l->stats.kicks++;
		free_pos = pos;
		found = l->bfs_parent[found];
	}
	return lpm_set_pos(l, free_pos, v);
}

static int lpm_place_stash(struct lpm *l, const struct lpm_slot *v)
{
	unsigned int s;

	for (s = 0; s < l->p->n_stash; s++)
		if (!l->stash[s].used) {
			l->stats.stash_used++;
			return lpm_set_pos(l, -1 - (int)s, v);
		}
	return -ENOSPC;
}

/*
 * Bring hash entry (cls, vrf, p) to its invariant value. `place`: 0 = an
 * absent entry may not appear (internal error), 1 = hash only, 2 = hash or stash.
 */
static int lpm_refresh_key(struct lpm *l, unsigned int cls, unsigned int vrf,
			   const struct lpm_addr *p, int place)
{
	int best = lpm_longest(l, vrf, p, lpm_cls_len(l, cls));
	const struct lpm_route *r = best >= 0 ? &l->routes[best] : NULL;
	bool want = r && r->where == LPM_IN_HASH && r->cls == (s8)cls;
	int pos = lpm_key_find(l, cls, vrf, p);
	struct lpm_slot v;
	int ret;

	memset(&v, 0, sizeof(v));
	if (want) {
		v.used = 1;
		v.p = *p;
		v.cls = cls;
		v.vrf = vrf;
		v.nh = r->nh;
		v.act = r->act;
	}
	if (pos != LPM_NOPOS) {
		const struct lpm_slot *e = lpm_pos_slot(l, pos);

		if (want && e->nh == v.nh && e->act == v.act)
			return 0;
		return lpm_set_pos(l, pos, &v);	/* in place, or cleared */
	}
	if (!want)
		return 0;
	if (!place)
		return -EINVAL;
	ret = lpm_place(l, &v);
	if (ret == -ENOSPC && place == 2)
		ret = lpm_place_stash(l, &v);
	return ret;
}

/* Refresh the class-`cls` entries inside route `r`'s span. */
static int lpm_refresh_span(struct lpm *l, const struct lpm_route *r, int cls, int place)
{
	unsigned int kb = l->p->kb, cl = lpm_cls_len(l, cls), k, n;
	int ret;

	if (cls < 0 || r->plen > cl || cl - r->plen > LPM_EXPAND_SHIFT)
		return 0;
	n = 1u << (cl - r->plen);
	for (k = 0; k < n; k++) {
		struct lpm_addr p = r->pfx;
		unsigned int bit = kb - cl;

		/* p |= k << (kb - cl); k has at most 4 bits */
		lpm_bv_put(p.w, bit, k, cl - r->plen);
		ret = lpm_refresh_key(l, cls, r->vrf, &p, place);
		if (ret)
			return ret;
	}
	return 0;
}

/* ------------------------------------------------------------ TCAM */

static int lpm_tcam_insert(struct lpm *l, int ri)
{
	unsigned int plen = l->routes[ri].plen, n = l->n_tcam, i, j;
	int ret;

	if (n >= l->p->n_tcam)
		return -ENOSPC;
	for (i = 0; i < n; i++)
		if (l->routes[l->tcam[i]].plen < plen)
			break;
	/* shift [i, n) up by one from the end: each step only duplicates */
	l->n_tcam = n + 1;
	for (j = n; j > i; j--) {
		l->tcam[j] = l->tcam[j - 1];
		ret = lpm_op_tcam(l, j);
		if (ret)
			return ret;
	}
	l->tcam[i] = ri;
	return lpm_op_tcam(l, i);
}

static int lpm_tcam_index(const struct lpm *l, int ri)
{
	unsigned int i;

	for (i = 0; i < l->n_tcam; i++)
		if (l->tcam[i] == ri)
			return i;
	return -1;
}

static int lpm_tcam_remove(struct lpm *l, int ri)
{
	int i = lpm_tcam_index(l, ri), ret;

	if (i < 0)
		return -ENOENT;
	for (; i + 1 < (int)l->n_tcam; i++) {
		l->tcam[i] = l->tcam[i + 1];
		ret = lpm_op_tcam(l, i);
		if (ret)
			return ret;
	}
	l->n_tcam--;
	return lpm_op_tcam(l, l->n_tcam);
}

/* ------------------------------------------------------------ hardware */

static int lpm_flush(struct lpm *l)
{
	unsigned int i;
	int ret = 0;

	for (i = 0; i < l->n_ops && !ret; i++)
		ret = l->write(l->ctx, l->ops[i].sub, l->ops[i].addr, l->ops[i].d);
	l->n_ops = 0;
	l->n_undo = 0;
	return ret;
}

static int lpm_write_config(struct lpm *l, bool enable)
{
	u32 d[5] = { (u32)enable | (l->len_a << 8) | (l->len_b << 16), 0, 0, 0, 0 };

	l->enabled = enable;
	return l->write(l->ctx, LPM_SUB_CONFIG, 0, d);
}

/*
 * Forget every route and write the whole family empty (BSRAM keeps its
 * contents across resets). The family is left disabled.
 */
static int lpm_reset(struct lpm *l)
{
	const u32 zero[5] = { 0 };
	unsigned int i, slots = l->p->slots;
	int ret;

	memset(l->routes, 0, LPM_MAX_ROUTES * sizeof(*l->routes));
	for (i = 0; i < LPM_MAX_ROUTES; i++)
		l->routes[i].next = i + 1 < LPM_MAX_ROUTES ? (int)i + 1 : -1;
	l->free_route = 0;
	l->n_routes = 0;
	for (i = 0; i < LPM_RHASH; i++)
		l->rhash[i] = -1;
	memset(l->plen_count, 0, LPM_VRFS * sizeof(*l->plen_count));
	memset(l->tab, 0, 2 * LPM_BUCKETS * slots * sizeof(*l->tab));
	memset(l->stash, 0, sizeof(l->stash));
	l->n_tcam = 0;
	l->used_slots = 0;
	l->n_entries = 0;
	l->n_ops = 0;
	l->n_undo = 0;

	ret = lpm_write_config(l, false);
	for (i = 0; !ret && i < 2; i++) {
		u32 d[5] = { 0 };
		struct lpm_addr m;

		lpm_mask(l, lpm_cls_len(l, i), &m);
		lpm_bv_put_addr(l, d, 0, &m);
		ret = l->write(l->ctx, LPM_SUB_MASK, i, d);
	}
	for (i = 0; !ret && i < 2 * LPM_BUCKETS; i++)
		ret = l->write(l->ctx, LPM_SUB_BUCKET, i, zero);
	for (i = 0; !ret && i < l->p->n_stash; i++)
		ret = l->write(l->ctx, LPM_SUB_STASH, i, zero);
	for (i = 0; !ret && i < l->p->n_tcam; i++)
		ret = l->write(l->ctx, LPM_SUB_TCAM, i, zero);
	return ret;
}

static void lpm_free(struct lpm *l)
{
	LPM_FREE(l->routes);
	LPM_FREE(l->rhash);
	LPM_FREE(l->plen_count);
	LPM_FREE(l->tab);
	LPM_FREE(l->ops);
	LPM_FREE(l->undo);
	LPM_FREE(l->bfs_pos);
	LPM_FREE(l->bfs_parent);
	LPM_FREE(l->bfs_seen);
	memset(l, 0, sizeof(*l));
}

static int lpm_init(struct lpm *l, const struct lpm_params *p,
		    int (*write)(void *, unsigned int, unsigned int, const u32 *), void *ctx)
{
	unsigned int total = 2 * LPM_BUCKETS * p->slots;

	memset(l, 0, sizeof(*l));
	l->p = p;
	l->len_a = p->len_a;
	l->len_b = p->len_b;
	l->write = write;
	l->ctx = ctx;
	l->routes = LPM_ZALLOC(LPM_MAX_ROUTES * sizeof(*l->routes));
	l->rhash = LPM_ZALLOC(LPM_RHASH * sizeof(*l->rhash));
	l->plen_count = LPM_ZALLOC(LPM_VRFS * sizeof(*l->plen_count));
	l->tab = LPM_ZALLOC(total * sizeof(*l->tab));
	l->bfs_pos = LPM_ZALLOC(LPM_BFS_NODES * sizeof(int));
	l->bfs_parent = LPM_ZALLOC(LPM_BFS_NODES * sizeof(int));
	l->bfs_seen = LPM_ZALLOC((total + 31) / 32 * sizeof(u32));
	if (!l->routes || !l->rhash || !l->plen_count || !l->tab || !l->bfs_pos ||
	    !l->bfs_parent || !l->bfs_seen) {
		lpm_free(l);
		return -ENOMEM;
	}
	return 0;
}

/* ------------------------------------------------------------ route API */

static inline unsigned int lpm_capacity(const struct lpm *l)
{
	return 2 * LPM_BUCKETS * l->p->slots;
}

/*
 * Add a route that is not in the set. Returns 0, -ENOSPC (soft route not
 * installed, nothing changed) or another error: -E2BIG when the TCAM is full
 * (the caller aborts the family), -EIO from the hardware.
 */
static int lpm_add(struct lpm *l, unsigned int vrf, const struct lpm_addr *pfx,
		   unsigned int plen, unsigned int act, unsigned int nh, bool soft)
{
	int cls = lpm_hash_class(l, plen), ri, ret;
	struct lpm_route *r;

	if (lpm_route_find(l, vrf, pfx, plen) >= 0)
		return -EEXIST;
	if (soft && (cls < 0 || (u64)(l->used_slots + 1) * 100 > (u64)lpm_capacity(l) * LPM_SOFT_LOAD_PCT)) {
		l->stats.soft_refused++;
		return -ENOSPC;
	}
	if (l->free_route < 0)
		return soft ? -ENOSPC : -E2BIG;
	ri = l->free_route;
	r = &l->routes[ri];
	l->free_route = r->next;
	memset(r, 0, sizeof(*r));
	r->pfx = *pfx;
	r->vrf = vrf;
	r->plen = plen;
	r->act = act;
	r->nh = nh;
	r->soft = soft;
	r->cls = cls;
	lpm_route_link(l, ri);
	l->n_routes++;

	l->n_ops = 0;
	l->n_undo = 0;
	if (cls >= 0) {
		r->where = LPM_IN_HASH;
		l->record_undo = true;
		ret = lpm_refresh_span(l, r, cls, l->p->n_stash && !soft ? 2 : 1);
		l->record_undo = false;
		if (!ret)
			return lpm_flush(l);
		lpm_rollback(l, 0, 0);
		if (ret != -ENOSPC || soft)
			goto drop;
		l->stats.tcam_forced++;
	}
	/* TCAM: written first, then the entries it now hides from the hash */
	r->where = LPM_IN_TCAM;
	if (l->n_tcam >= l->p->n_tcam || plen > l->p->tcam_bits) {
		ret = -E2BIG;
		goto drop;
	}
	ret = lpm_tcam_insert(l, ri);
	if (!ret)
		ret = lpm_refresh_span(l, r, cls, 0);
	if (ret) {
		l->n_ops = 0;	/* shadow is inconsistent: caller resets */
		return ret;
	}
	return lpm_flush(l);

drop:
	lpm_route_unlink(l, ri);
	r->where = 0;
	r->next = l->free_route;
	l->free_route = ri;
	l->n_routes--;
	return ret;
}

/* Change the action/nexthop of a route in the set. */
static int lpm_change(struct lpm *l, unsigned int vrf, const struct lpm_addr *pfx,
		      unsigned int plen, unsigned int act, unsigned int nh)
{
	int ri = lpm_route_find(l, vrf, pfx, plen), ret;
	struct lpm_route *r;

	if (ri < 0)
		return -ENOENT;
	r = &l->routes[ri];
	if (r->act == act && r->nh == nh)
		return 0;
	r->act = act;
	r->nh = nh;
	l->n_ops = 0;
	if (r->where == LPM_IN_HASH)
		ret = lpm_refresh_span(l, r, r->cls, 0);
	else
		ret = lpm_op_tcam(l, lpm_tcam_index(l, ri));
	if (ret) {
		l->n_ops = 0;
		return ret;
	}
	return lpm_flush(l);
}

/*
 * Delete a route. Returns 0, -ENOENT, -E2BIG when a TCAM route uncovers hash
 * entries that find no slot (nothing changed; the caller aborts the family)
 * or -EIO.
 */
static int lpm_del(struct lpm *l, unsigned int vrf, const struct lpm_addr *pfx,
		   unsigned int plen)
{
	int ri = lpm_route_find(l, vrf, pfx, plen), ret;
	struct lpm_route *r;

	if (ri < 0)
		return -ENOENT;
	r = &l->routes[ri];
	lpm_route_unlink(l, ri);
	l->n_ops = 0;
	l->n_undo = 0;
	if (r->where == LPM_IN_HASH) {
		ret = lpm_refresh_span(l, r, r->cls, 0);
	} else {
		/* uncovered hash entries first, then the TCAM entry */
		l->record_undo = true;
		ret = lpm_refresh_span(l, r, r->cls, l->p->n_stash ? 2 : 1);
		l->record_undo = false;
		if (ret == -ENOSPC) {
			lpm_rollback(l, 0, 0);
			lpm_route_link(l, ri);
			return -E2BIG;
		}
		if (!ret)
			ret = lpm_tcam_remove(l, ri);
	}
	r->where = 0;
	r->next = l->free_route;
	l->free_route = ri;
	l->n_routes--;
	if (ret) {
		l->n_ops = 0;
		return ret;
	}
	return lpm_flush(l);
}

/* Where a route sits: LPM_IN_HASH, LPM_IN_TCAM or 0 (not in the set). */
static inline int lpm_where(const struct lpm *l, unsigned int vrf, const struct lpm_addr *pfx,
		     unsigned int plen)
{
	int ri = lpm_route_find(l, vrf, pfx, plen);

	return ri < 0 ? 0 : l->routes[ri].where;
}

#endif /* RISCV_MINI_AE350_ROUTER_LPM_H */
