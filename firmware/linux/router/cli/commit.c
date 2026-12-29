/*
 * Junos-style CLI: validate a candidate and turn the difference between two
 * configurations into iproute2 commands.
 *
 * Each configuration compiles to a list of objects. An object is one
 * idempotent "ip" command (its key), the command that undoes it, the device
 * it acts on and an optional slot: a newer object in the same slot overwrites
 * the older one, so the older one is not undone first. Commit undoes objects
 * that disappeared (reverse phase order), then applies the objects that are
 * new plus every object that depends on a device that was created, removed,
 * moved between routing instances or changed admin state (kernel side effects
 * flush their addresses and routes).
 */
#include "cli.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

enum { PH_VRF = 10, PH_LINK = 20, PH_MASTER = 30, PH_MTU = 35, PH_ALIAS = 36, PH_STATE = 40, PH_ADDR = 50,
       PH_ROUTE = 60 };

struct obj {
	int phase;
	char *key;		/* ip command that establishes the object */
	char *undo;		/* ip command that removes it (NULL: nothing) */
	char *dev;		/* device it acts on */
	char *creates;		/* device it creates (phases VRF/LINK) */
	char *slot;		/* overwrite identity */
	unsigned table;		/* routes: table id */
};

struct objs { struct obj *v; int n, cap; };

static void add_obj(struct objs *o, int phase, const char *dev, const char *creates, const char *slot,
		    unsigned table, char *key, char *undo)
{
	struct obj *x;

	if (o->n == o->cap) {
		o->cap = o->cap ? o->cap * 2 : 32;
		o->v = realloc(o->v, o->cap * sizeof(*o->v));
	}
	x = &o->v[o->n++];
	x->phase = phase;
	x->key = key;
	x->undo = undo;
	x->dev = xstrdup(dev);
	x->creates = creates ? xstrdup(creates) : NULL;
	x->slot = slot ? xstrdup(slot) : NULL;
	x->table = table;
}

static void free_objs(struct objs *o)
{
	for (int i = 0; i < o->n; i++) {
		free(o->v[i].key);
		free(o->v[i].undo);
		free(o->v[i].dev);
		free(o->v[i].creates);
		free(o->v[i].slot);
	}
	free(o->v);
}

/* ------------------------------------------------------------ name mapping */

static bool is_tunnel_ifd(const char *ifd)
{
	return (!strncmp(ifd, "gr", 2) || !strncmp(ifd, "ip", 2)) && ifd[2] >= '0' && ifd[2] <= '9';
}

static bool is_virtual_ifd(const char *ifd)
{
	return !strcmp(ifd, "lo0") || is_tunnel_ifd(ifd);
}

/* The unit that carries untagged frames of a tagged port (native-vlan-id) uses the port itself. */
bool unit_native(const struct node *d, const struct node *u)
{
	const char *nv = leaf(d, "native-vlan-id"), *vid = leaf(u, "vlan-id");

	return nv && flag(d, "vlan-tagging") && vid && !strcmp(nv, vid);
}

static struct node *ri_list(const struct node *conf, const char *name)
{
	return kid_find(conf, "routing-instances", name);
}

/* Routing instance that holds ifl, or NULL for the master instance. */
static const char *ifl_instance(const struct node *conf, const char *ifl)
{
	for (struct node *k = conf->kids; k; k = k->next)
		if (!strcmp(k->s->name, "routing-instances") && kid_find(k, "interface", ifl))
			return k->val;
	return NULL;
}

const char *ifl_to_dev(const struct node *conf, const char *ifl, char *buf, size_t n)
{
	const char *dot = strrchr(ifl, '.');
	char ifd[32];
	long long unit;
	struct node *d;

	if (!dot || (size_t)(dot - ifl) >= sizeof(ifd) || !parse_uint(dot + 1, 0, 16384, &unit))
		return NULL;
	memcpy(ifd, ifl, dot - ifl);
	ifd[dot - ifl] = 0;
	if (!strcmp(ifd, "lo0")) {
		const char *ri;

		if (!unit)
			return "lo";
		ri = ifl_instance(conf, ifl);
		if (!ri)
			return NULL;
		snprintf(buf, n, "%s", ri);	/* the VRF device is the instance loopback */
		return buf;
	}
	d = kid_find(conf, "interfaces", ifd);
	if (d && flag(d, "vlan-tagging") && unit_native(d, kid_find(d, "unit", dot + 1))) {
		snprintf(buf, n, "%s", ifd);
		return buf;
	}
	if (is_tunnel_ifd(ifd) || (d && flag(d, "vlan-tagging"))) {
		snprintf(buf, n, "%s", ifl);
		return buf;
	}
	if (unit)
		return NULL;
	snprintf(buf, n, "%s", ifd);
	return buf;
}

char *dev_to_ifl(const struct node *conf, const char *dev)
{
	if (!strcmp(dev, "lo"))
		return xstrdup("lo0.0");
	if (ri_list(conf, dev)) {
		struct node *ri = ri_list(conf, dev);

		for (struct node *k = ri->kids; k; k = k->next)
			if (!strcmp(k->s->name, "interface") && !strncmp(k->val, "lo0.", 4))
				return xstrdup(k->val);
		return xstrdup(dev);
	}
	if (strchr(dev, '.'))
		return xstrdup(dev);
	{
		struct node *d = kid_find(conf, "interfaces", dev);

		for (struct node *u = d ? d->kids : NULL; u; u = u->next)
			if (!strcmp(u->s->name, "unit") && unit_native(d, u))
				return xasprintf("%s.%s", dev, u->val);
	}
	return xasprintf("%s.0", dev);
}

static unsigned fnv(const char *s)
{
	unsigned h = 2166136261u;

	for (; *s; s++)
		h = (h ^ (unsigned char)*s) * 16777619u;
	return h;
}

/* Kernel table of a routing instance: a stable hash of the name, probed in name order. */
unsigned instance_table(const struct node *conf, const char *inst)
{
	unsigned used[64];
	int n = 0;

	if (!inst)
		return 254;
	for (struct node *k = conf->kids; k; k = k->next) {
		unsigned t;
		bool clash;

		if (strcmp(k->s->name, "routing-instances"))
			continue;
		t = 1000 + fnv(k->val) % 50000;
		do {
			clash = false;
			for (int i = 0; i < n; i++)
				if (used[i] == t) {
					clash = true;
					t = t == 50999 ? 1000 : t + 1;
				}
		} while (clash);
		if (!strcmp(k->val, inst))
			return t;
		if (n < 64)
			used[n++] = t;
	}
	return 0;
}

const char *table_instance(const struct node *conf, unsigned table)
{
	for (struct node *k = conf->kids; k; k = k->next)
		if (!strcmp(k->s->name, "routing-instances") && instance_table(conf, k->val) == table)
			return k->val;
	return NULL;
}

/* -------------------------------------------------------------- validation */

static bool phys_exists(const char *ifd)
{
	const char *list = getenv("CLI_PHYS");
	char path[96];

	if (list) {	/* host tests: the board's interfaces */
		size_t n = strlen(ifd);

		for (const char *p = list; (p = strstr(p, ifd)); p += n)
			if ((p == list || p[-1] == ' ') && (!p[n] || p[n] == ' '))
				return true;
		return false;
	}
	snprintf(path, sizeof(path), "/sys/class/net/%s", ifd);
	return path_exists(path);
}

static int check_static(const struct node *conf, const struct node *st, const char *inst, int fam_only,
			char **err)
{
	for (struct node *r = st ? st->kids : NULL; r; r = r->next) {
		int fam = prefix_family(r->val), kinds = 0, hops = 0;

		if (fam_only && fam != fam_only) {
			*err = xasprintf("route %s: %s routes belong in %s", r->val, fam == 4 ? "IPv4" : "IPv6",
					 fam == 4 ? "the static hierarchy" : "rib inet6.0");
			return -1;
		}
		kinds = !!kid_find(r, "next-hop", NULL) + flag(r, "discard") + flag(r, "reject");
		if (kinds != 1) {
			*err = xasprintf("route %s: configure exactly one of next-hop, discard or reject", r->val);
			return -1;
		}
		/* no ECMP: the hardware has no multipath next hop, the route would leave the fast path */
		for (struct node *nh = r->kids; nh; nh = nh->next)
			hops += !strcmp(nh->s->name, "next-hop");
		if (hops > 1) {
			*err = xasprintf("route %s: %d next hops configured, only one is supported (no ECMP); delete the others",
					 r->val, hops);
			return -1;
		}
		for (struct node *nh = r->kids; nh; nh = nh->next) {
			int nf;

			if (strcmp(nh->s->name, "next-hop"))
				continue;
			nf = addr_family(nh->val);
			if (nf && nf != fam) {
				*err = xasprintf("route %s: next-hop %s is not an IPv%d address", r->val, nh->val, fam);
				return -1;
			}
			if (!nf) {
				char buf[32];
				const char *ri = ifl_instance(conf, nh->val);

				if (!ifl_to_dev(conf, nh->val, buf, sizeof(buf))) {
					*err = xasprintf("route %s: next-hop %s is not a configured logical interface",
							 r->val, nh->val);
					return -1;
				}
				if ((ri && (!inst || strcmp(ri, inst))) || (!ri && inst)) {
					*err = xasprintf("route %s: next-hop %s is in another routing instance", r->val,
							 nh->val);
					return -1;
				}
			}
		}
	}
	return 0;
}

static int check_ro(const struct node *conf, const struct node *ro, const char *inst, char **err)
{
	if (!ro)
		return 0;
	if (check_static(conf, kid_find(ro, "static", NULL), inst, 0, err))
		return -1;
	for (struct node *rib = ro->kids; rib; rib = rib->next) {
		char want4[40], want6[40];

		if (strcmp(rib->s->name, "rib"))
			continue;
		snprintf(want4, sizeof(want4), "%s%sinet.0", inst ? inst : "", inst ? "." : "");
		snprintf(want6, sizeof(want6), "%s%sinet6.0", inst ? inst : "", inst ? "." : "");
		if (strcmp(rib->val, want4) && strcmp(rib->val, want6)) {
			*err = xasprintf("rib %s: expected %s here", rib->val, want6);
			return -1;
		}
		if (check_static(conf, kid_find(rib, "static", NULL), inst, strcmp(rib->val, want4) ? 6 : 4, err))
			return -1;
	}
	return 0;
}

int commit_check(const struct node *c, char **err)
{
	static const char *const reserved[] = { "lo", "default", "master", "inet", "inet6", "all", NULL };

	if (check_system(c, err))
		return -1;

	for (struct node *d = c->kids; d; d = d->next) {
		bool virt, tun;

		if (strcmp(d->s->name, "interfaces"))
			continue;
		virt = is_virtual_ifd(d->val);
		tun = is_tunnel_ifd(d->val);
		if (!virt && !phys_exists(d->val)) {
			*err = xasprintf("interfaces %s: no such interface (the ports are fxp0, xe0 and xe1; tunnels are gr<N> and ip<N>; loopback is lo0)",
					 d->val);
			return -1;
		}
		if (virt && (leaf(d, "mtu") || flag(d, "vlan-tagging"))) {
			*err = xasprintf("interfaces %s: mtu and vlan-tagging apply to physical interfaces only", d->val);
			return -1;
		}
		if (leaf(d, "native-vlan-id") && !flag(d, "vlan-tagging")) {
			*err = xasprintf("interfaces %s: native-vlan-id requires vlan-tagging", d->val);
			return -1;
		}
		for (struct node *u = d->kids; u; u = u->next) {
			char ifl[48];
			const char *vid = leaf(u, "vlan-id");
			struct node *t = kid_find(u, "tunnel", NULL);

			if (strcmp(u->s->name, "unit"))
				continue;
			snprintf(ifl, sizeof(ifl), "%s.%s", d->val, u->val);
			if (strlen(ifl) > 15) {
				*err = xasprintf("interfaces %s unit %s: logical interface name too long", d->val, u->val);
				return -1;
			}
			if (!virt && !flag(d, "vlan-tagging") && strcmp(u->val, "0")) {
				*err = xasprintf("interfaces %s unit %s: only unit 0 is valid without vlan-tagging", d->val,
						 u->val);
				return -1;
			}
			if (vid && !flag(d, "vlan-tagging")) {
				*err = xasprintf("interfaces %s unit %s: vlan-id requires vlan-tagging on %s", d->val, u->val,
						 d->val);
				return -1;
			}
			if (flag(d, "vlan-tagging") && !vid && !strcmp(u->val, "0")) {
				*err = xasprintf("interfaces %s unit 0: vlan-id is required with vlan-tagging", d->val);
				return -1;
			}
			for (struct node *u2 = u->next; vid && u2; u2 = u2->next) {
				const char *v2 = leaf(u2, "vlan-id");

				if (!strcmp(u2->s->name, "unit") && v2 && !strcmp(v2, vid)) {
					*err = xasprintf("interfaces %s: units %s and %s use the same vlan-id %s", d->val,
							 u->val, u2->val, vid);
					return -1;
				}
			}
			if (tun != !!t) {
				*err = xasprintf(tun ? "interfaces %s unit %s: tunnel source and destination are required"
						     : "interfaces %s unit %s: tunnel applies to gr and ip interfaces only",
						 d->val, u->val);
				return -1;
			}
			if (t) {
				const char *src = leaf(t, "source"), *dst = leaf(t, "destination");
				struct node *tri = kid_find(t, "routing-instance", NULL);
				const char *uri = tri ? leaf(tri, "destination") : NULL;

				if (!src || !dst || addr_family(src) != addr_family(dst)) {
					*err = xasprintf("interfaces %s unit %s: tunnel source and destination must be addresses of one family",
							 d->val, u->val);
					return -1;
				}
				if (leaf(t, "key") && strncmp(d->val, "gr", 2)) {
					*err = xasprintf("interfaces %s unit %s: key applies to gr (GRE) tunnels only", d->val,
							 u->val);
					return -1;
				}
				if (uri && !ri_list(c, uri)) {
					*err = xasprintf("interfaces %s unit %s: routing instance %s is not configured", d->val,
							 u->val, uri);
					return -1;
				}
			}
			if (!strcmp(d->val, "lo0") && strcmp(u->val, "0") && !ifl_instance(c, ifl)) {
				*err = xasprintf("interfaces lo0 unit %s: a non-zero loopback unit must belong to a routing instance",
						 u->val);
				return -1;
			}
		}
	}
	for (struct node *ri = c->kids; ri; ri = ri->next) {
		if (strcmp(ri->s->name, "routing-instances"))
			continue;
		for (const char *const *r = reserved; *r; r++)
			if (!strcmp(ri->val, *r)) {
				*err = xasprintf("routing-instances %s: reserved name", ri->val);
				return -1;
			}
		if (kid_find(c, "interfaces", ri->val) || phys_exists(ri->val) || strchr(ri->val, '.')) {
			*err = xasprintf("routing-instances %s: name clashes with an interface", ri->val);
			return -1;
		}
		for (struct node *i = ri->kids; i; i = i->next) {
			char ifd[32];
			const char *dot;
			struct node *d;
			int owners = 0;

			if (strcmp(i->s->name, "interface"))
				continue;
			dot = strrchr(i->val, '.');
			snprintf(ifd, sizeof(ifd), "%.*s", (int)(dot - i->val), i->val);
			d = kid_find(c, "interfaces", ifd);
			if (!d || !kid_find(d, "unit", dot + 1)) {
				*err = xasprintf("routing-instances %s: interface %s is not configured", ri->val, i->val);
				return -1;
			}
			if (!strcmp(i->val, "lo0.0")) {
				*err = xasprintf("routing-instances %s: lo0.0 belongs to the master instance", ri->val);
				return -1;
			}
			for (struct node *r2 = c->kids; r2; r2 = r2->next)
				if (!strcmp(r2->s->name, "routing-instances") && kid_find(r2, "interface", i->val))
					owners++;
			if (owners > 1) {
				*err = xasprintf("interface %s is in more than one routing instance", i->val);
				return -1;
			}
			if (!strncmp(i->val, "lo0.", 4)) {
				for (struct node *j = ri->kids; j != i; j = j->next)
					if (!strcmp(j->s->name, "interface") && !strncmp(j->val, "lo0.", 4)) {
						*err = xasprintf("routing-instances %s: only one loopback unit per instance",
								 ri->val);
						return -1;
					}
			}
		}
		if (check_ro(c, kid_find(ri, "routing-options", NULL), ri->val, err))
			return -1;
	}
	return check_ro(c, kid_find(c, "routing-options", NULL), NULL, err);
}

/* ------------------------------------------------------------- compilation */

static char *quoted(const char *s)
{
	char *out = xcalloc(1, 2 * strlen(s) + 3), *p = out;

	*p++ = '"';
	for (; *s; s++) {
		if (*s == '"' || *s == '\\')
			*p++ = '\\';
		*p++ = *s;
	}
	*p++ = '"';
	return out;
}

static void compile_routes(const struct node *c, const struct node *st, const char *inst, struct objs *o)
{
	unsigned table = instance_table(c, inst);

	for (struct node *r = st ? st->kids : NULL; r; r = r->next) {
		const char *pref = leaf(r, "preference");
		const struct node *k = kid_find(r, "next-hop", NULL);	/* at most one: check_static */
		char metric[32] = "", slot[160], buf[32], *nh = NULL;
		const char *dev = inst ? inst : "";

		if (pref)
			snprintf(metric, sizeof(metric), " metric %s", pref);
		if (k) {
			const char *d = addr_family(k->val) ? NULL : ifl_to_dev(c, k->val, buf, sizeof(buf));

			if (d)
				dev = d;
			nh = xasprintf(" %s %s", d ? "dev" : "via", d ? d : k->val);
		}
		snprintf(slot, sizeof(slot), "route %u %s%s", table, r->val, metric);
		add_obj(o, PH_ROUTE, dev, NULL, slot, table,
			xasprintf("route replace %s%s table %u proto static%s%s",
				  flag(r, "discard") ? "blackhole " : flag(r, "reject") ? "unreachable " : "", r->val,
				  table, metric, nh ? nh : ""),
			xasprintf("route del %s table %u%s", r->val, table, metric));
		free(nh);
	}
}

static void compile_ro(const struct node *c, const struct node *ro, const char *inst, struct objs *o)
{
	if (!ro)
		return;
	compile_routes(c, kid_find(ro, "static", NULL), inst, o);
	for (struct node *rib = ro->kids; rib; rib = rib->next)
		if (!strcmp(rib->s->name, "rib"))
			compile_routes(c, kid_find(rib, "static", NULL), inst, o);
}

static void compile(const struct node *c, struct objs *o)
{
	for (struct node *ri = c->kids; ri; ri = ri->next) {
		if (strcmp(ri->s->name, "routing-instances"))
			continue;
		add_obj(o, PH_VRF, ri->val, ri->val, NULL, 0,
			xasprintf("link add %s type vrf table %u", ri->val, instance_table(c, ri->val)),
			xasprintf("link del %s", ri->val));
		add_obj(o, PH_STATE, ri->val, NULL, NULL, 0, xasprintf("link set dev %s up", ri->val), NULL);
	}
	for (struct node *d = c->kids; d; d = d->next) {
		bool phys, tun;
		const char *mtu, *desc;

		if (strcmp(d->s->name, "interfaces"))
			continue;
		phys = !is_virtual_ifd(d->val);
		tun = is_tunnel_ifd(d->val);
		mtu = leaf(d, "mtu");
		desc = leaf(d, "description");
		if (phys) {
			char slot[48];

			snprintf(slot, sizeof(slot), "state %s", d->val);
			if (flag(d, "disable"))
				add_obj(o, PH_STATE, d->val, NULL, slot, 0, xasprintf("link set dev %s down", d->val),
					xasprintf("link set dev %s up", d->val));
			else
				add_obj(o, PH_STATE, d->val, NULL, slot, 0, xasprintf("link set dev %s up", d->val), NULL);
			if (mtu) {
				/* media MTU (Junos) to IP MTU; VLAN units lose the 4-byte tag too */
				long m = atol(mtu) - 14 - (flag(d, "vlan-tagging") ? 4 : 0);

				snprintf(slot, sizeof(slot), "mtu %s", d->val);
				add_obj(o, PH_MTU, d->val, NULL, slot, 0, xasprintf("link set dev %s mtu %ld", d->val, m),
					xasprintf("link set dev %s mtu 1500", d->val));
			}
			if (desc) {
				char *q = quoted(desc);

				snprintf(slot, sizeof(slot), "alias %s", d->val);
				add_obj(o, PH_ALIAS, d->val, NULL, slot, 0, xasprintf("link set dev %s alias %s", d->val, q),
					xasprintf("link set dev %s alias \"\"", d->val));
				free(q);
			}
		}
		for (struct node *u = d->kids; u; u = u->next) {
			char devbuf[32], ifl[48], slot[64];
			const char *dev, *inst, *umtu = NULL;
			struct node *t = kid_find(u, "tunnel", NULL), *fam;
			bool own;	/* the unit has its own Linux device */

			if (strcmp(u->s->name, "unit"))
				continue;
			snprintf(ifl, sizeof(ifl), "%s.%s", d->val, u->val);
			dev = ifl_to_dev(c, ifl, devbuf, sizeof(devbuf));
			if (!dev)
				continue;
			inst = ifl_instance(c, ifl);
			own = tun || (phys && flag(d, "vlan-tagging") && !unit_native(d, u));
			if (own && t) {
				const char *src = leaf(t, "source"), *dst = leaf(t, "destination"), *key = leaf(t, "key");
				const char *ttl = leaf(t, "ttl");
				struct node *tri = kid_find(t, "routing-instance", NULL);
				const char *uri = tri ? leaf(tri, "destination") : NULL;
				bool v6 = addr_family(src) == 6, gre = !strncmp(d->val, "gr", 2);
				char extra[64] = "";

				if (gre && key)
					snprintf(extra, sizeof(extra), " key %s", key);
				add_obj(o, PH_LINK, uri ? uri : "", dev, NULL, 0,
					xasprintf("link add %s type %s%s local %s remote %s ttl %s%s%s%s%s", dev,
						  gre ? (v6 ? "ip6gre" : "gre") : (v6 ? "ip6tnl" : "ipip"),
						  !gre && v6 ? " mode any" : "", src, dst, ttl ? ttl : "64", extra,
						  v6 ? " encaplimit none" : "", uri ? " dev " : "", uri ? uri : ""),
					xasprintf("link del %s", dev));
			} else if (own) {
				const char *vid = leaf(u, "vlan-id");

				add_obj(o, PH_LINK, d->val, dev, NULL, 0,
					xasprintf("link add link %s name %s type vlan id %s", d->val, dev, vid ? vid : u->val),
					xasprintf("link del %s", dev));
			}
			if (strcmp(d->val, "lo0") || !strcmp(u->val, "0")) {
				snprintf(slot, sizeof(slot), "master %s", dev);
				if (inst)
					add_obj(o, PH_MASTER, dev, NULL, slot, 0, xasprintf("link set dev %s master %s", dev, inst),
						xasprintf("link set dev %s nomaster", dev));
				if (own) {
					snprintf(slot, sizeof(slot), "state %s", dev);
					/* a tunnel's interface has no device: its disable applies to every unit */
					if (flag(u, "disable") || (tun && flag(d, "disable")))
						add_obj(o, PH_STATE, dev, NULL, slot, 0, xasprintf("link set dev %s down", dev),
							NULL);
					else
						add_obj(o, PH_STATE, dev, NULL, slot, 0, xasprintf("link set dev %s up", dev),
							NULL);
				} else if (phys && flag(u, "disable") && !flag(d, "disable")) {
					/* unit 0 without tagging shares the port: disabling it disables the port */
					snprintf(slot, sizeof(slot), "state %s", dev);
					for (int i = 0; i < o->n; i++)
						if (o->v[i].slot && !strcmp(o->v[i].slot, slot)) {
							free(o->v[i].key);
							free(o->v[i].undo);
							o->v[i].key = xasprintf("link set dev %s down", dev);
							o->v[i].undo = xasprintf("link set dev %s up", dev);
						}
				}
				if (own && leaf(u, "description")) {
					char *q = quoted(leaf(u, "description"));

					snprintf(slot, sizeof(slot), "alias %s", dev);
					add_obj(o, PH_ALIAS, dev, NULL, slot, 0, xasprintf("link set dev %s alias %s", dev, q),
						xasprintf("link set dev %s alias \"\"", dev));
					free(q);
				}
			}
			fam = kid_find(u, "family", NULL);
			if (fam && kid_find(fam, "inet", NULL))
				umtu = leaf(kid_find(fam, "inet", NULL), "mtu");
			if (umtu) {
				snprintf(slot, sizeof(slot), "mtu %s", dev);
				for (int i = 0; i < o->n; i++)	/* family mtu wins over the port's media MTU */
					if (o->v[i].slot && !strcmp(o->v[i].slot, slot))
						o->v[i].phase = -1;
				add_obj(o, PH_MTU, dev, NULL, slot, 0, xasprintf("link set dev %s mtu %s", dev, umtu),
					phys && !own ? xasprintf("link set dev %s mtu 1500", dev) : NULL);
			}
			for (struct node *f = fam ? fam->kids : NULL; f; f = f->next)
				for (struct node *a = f->kids; a; a = a->next)
					if (!strcmp(a->s->name, "address"))
						add_obj(o, PH_ADDR, dev, NULL, NULL, 0,
							xasprintf("addr replace %s dev %s", a->val, dev),
							xasprintf("addr del %s dev %s", a->val, dev));
		}
	}
	/* drop objects superseded above (phase -1) */
	for (int i = 0; i < o->n; i++)
		if (o->v[i].phase < 0) {
			free(o->v[i].key);
			free(o->v[i].undo);
			free(o->v[i].dev);
			free(o->v[i].creates);
			free(o->v[i].slot);
			o->v[i--] = o->v[--o->n];
		}
	compile_ro(c, kid_find(c, "routing-options", NULL), NULL, o);
	for (struct node *ri = c->kids; ri; ri = ri->next)
		if (!strcmp(ri->s->name, "routing-instances"))
			compile_ro(c, kid_find(ri, "routing-options", NULL), ri->val, o);
}

static int find_key(const struct objs *o, const char *key)
{
	for (int i = 0; i < o->n; i++)
		if (!strcmp(o->v[i].key, key))
			return i;
	return -1;
}

static bool has_slot(const struct objs *o, const char *slot)
{
	for (int i = 0; slot && i < o->n; i++)
		if (o->v[i].slot && !strcmp(o->v[i].slot, slot))
			return true;
	return false;
}

static int cmp_phase(const void *a, const void *b)
{
	const struct obj *x = *(struct obj *const *)a, *y = *(struct obj *const *)b;

	if (x->phase != y->phase)
		return x->phase - y->phase;
	return x < y ? -1 : x > y;
}

/* Run lines through "ip -batch"; on failure *err holds iproute2's message. */
enum { STRICT, QUIET, WARN };	/* stop at the first error; ignore errors; report them as warnings */

static int ip_batch(const struct strv *lines, int mode, FILE *out, char **err)
{
	char path[] = "/tmp/cli-batch-XXXXXX";
	char *argv[] = { "ip", "-batch", path, NULL, NULL };
	bool force = mode != STRICT;
	char *e = NULL;
	int fd, rc;
	FILE *f;

	if (!lines->n)
		return 0;
	if (dry_run()) {
		for (int i = 0; i < lines->n; i++)
			fprintf(out, "ip %s\n", lines->v[i]);
		return 0;
	}
	fd = mkstemp(path);
	if (fd < 0)
		return -1;
	f = fdopen(fd, "w");
	for (int i = 0; i < lines->n; i++)
		fprintf(f, "%s\n", lines->v[i]);
	fclose(f);
	if (force) {	/* keep going past errors */
		argv[1] = "-force";
		argv[2] = "-batch";
		argv[3] = path;
	}
	rc = run_argv(argv, NULL, &e);
	unlink(path);
	if (rc && !force) {
		*err = e && *e ? e : xstrdup("ip -batch failed");
		if (e && *e)
			e = NULL;
	} else if (rc && mode == WARN && e) {	/* "<message>" then "Command failed <file>:<line>" */
		char *line, *save, *msg = "";

		for (line = strtok_r(e, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
			char *colon = strrchr(line, ':');
			int n = colon ? atoi(colon + 1) : 0;

			if (strncmp(line, "Command failed", 14)) {
				msg = line;
				continue;
			}
			if (n >= 1 && n <= lines->n)
				fprintf(out, "warning: not installed (%s): ip %s\n",
					!strncmp(msg, "Error: ", 7) ? msg + 7 : msg, lines->v[n - 1]);
		}
	}
	free(e);
	return force ? 0 : rc;
}

static unsigned dev_table(const struct node *c, const char *dev)
{
	char *ifl = dev_to_ifl(c, dev);
	const char *inst = ifl_instance(c, ifl);
	unsigned t;

	if (!inst && ri_list(c, dev))
		inst = dev;
	t = instance_table(c, inst);
	free(ifl);
	return t;
}

static void apply_system(const struct node *old, const struct node *new, FILE *out)
{
	const struct node *os = kid_find(old, "system", NULL), *ns = kid_find(new, "system", NULL);
	const char *host = leaf(ns, "host-name");
	char *a = NULL, *b = NULL;
	size_t al, bl;
	FILE *fa = open_memstream(&a, &al), *fb = open_memstream(&b, &bl);

	if (host && (!leaf(os, "host-name") || strcmp(host, leaf(os, "host-name")) || !old->kids)) {
		if (dry_run())
			fprintf(out, "hostname %s\n", host);
		else if (sethostname(host, strlen(host)))
			fprintf(out, "warning: sethostname: %s\n", strerror(errno));
	}
	for (int i = 0; i < 2; i++) {
		const struct node *s = i ? ns : os;
		FILE *f = i ? fb : fa;

		if (leaf(s, "domain-name"))
			fprintf(f, "search %s\n", leaf(s, "domain-name"));
		for (struct node *k = s ? s->kids : NULL; k; k = k->next)
			if (!strcmp(k->s->name, "name-server"))
				fprintf(f, "nameserver %s\n", k->val);
	}
	fclose(fa);
	fclose(fb);
	if (strcmp(a, b) && *b) {	/* empty: leave a DHCP-written resolv.conf alone */
		if (dry_run())
			fprintf(out, "resolv.conf:\n%s", b);
		else if (write_file("/etc/resolv.conf", b))
			fprintf(out, "warning: cannot write /etc/resolv.conf\n");
	}
	free(a);
	free(b);
	apply_services(old, new, out);
}

static bool dev_exists(const char *dev, const struct objs *old, const struct strv *deleted)
{
	char path[96];

	if (dry_run()) {
		for (int i = 0; i < old->n; i++)
			if (old->v[i].creates && !strcmp(old->v[i].creates, dev))
				return sv_find(deleted, dev) < 0;
		return false;
	}
	snprintf(path, sizeof(path), "/sys/class/net/%s", dev);
	return path_exists(path);
}

/*
 * Management port: /init runs DHCP on fxp0 unless the configuration has it.
 * A commit that takes fxp0 over stops the client (and with it any lease hook
 * that could still run), then drops what the lease or the fallback address
 * installed; one that gives fxp0 back starts the client again.
 */
#define MGMT_IF		"fxp0"
#define MGMT_DHCP_PID	"/var/run/udhcpc.fxp0.pid"
#define MGMT_OWNED	"/var/run/fxp0.configured"	/* the udhcpc script leaves fxp0 alone */

static bool owns_mgmt(const struct node *c)
{
	return kid_find(c, "interfaces", MGMT_IF) != NULL;
}

static void mgmt_run(FILE *out, char *const argv[])
{
	char *e = NULL;

	if (run_argv(argv, NULL, &e) && e && *e)
		fprintf(out, "warning: %s: %s", argv[0], e);
	free(e);
}

static void mgmt_dhcp_stop(FILE *out)
{
	char *s;
	pid_t pid;
	int fd;

	if (dry_run()) {
		fprintf(out, "stop udhcpc on " MGMT_IF "\n");
		return;
	}
	fd = open(MGMT_OWNED, O_WRONLY | O_CREAT | O_CLOEXEC, 0644);	/* first: a lease hook from now on exits */
	if (fd >= 0)
		close(fd);
	s = read_file(MGMT_DHCP_PID);
	pid = s ? (pid_t)atoi(s) : 0;
	free(s);
	if (proc_is(pid, "udhcpc")) {
		/* it runs its script synchronously: once it is gone no hook is left running */
		kill(pid, SIGTERM);
		for (int t = 0; t < 150 && !kill(pid, 0); t++)
			usleep(20000);
		if (!kill(pid, 0))
			kill(pid, SIGKILL);
	}
	unlink(MGMT_DHCP_PID);
	if (path_exists("/sys/class/net/" MGMT_IF)) {
		char *flush_addr[] = { "ip", "-4", "addr", "flush", "dev", MGMT_IF, NULL };
		char *flush_rt[] = { "ip", "-4", "route", "flush", "dev", MGMT_IF, "proto", "boot", NULL };

		mgmt_run(out, flush_addr);	/* lease or fallback address */
		mgmt_run(out, flush_rt);	/* default routes the script added */
	}
}

static void mgmt_dhcp_start(FILE *out)
{
	char *s;
	pid_t pid;

	if (dry_run()) {
		fprintf(out, "start udhcpc on " MGMT_IF "\n");
		return;
	}
	unlink(MGMT_OWNED);
	if (!path_exists("/sys/class/net/" MGMT_IF))
		return;
	s = read_file(MGMT_DHCP_PID);
	pid = s ? (pid_t)atoi(s) : 0;
	free(s);
	if (proc_is(pid, "udhcpc"))
		return;
	{
		char *up[] = { "ip", "link", "set", MGMT_IF, "up", NULL };

		mgmt_run(out, up);
	}
	/* detached (own session, reparented to init): it outlives this cli and its terminal */
	pid = fork();
	if (pid == 0) {
		if (fork() == 0) {
			int fd = open("/tmp/udhcpc.log", O_WRONLY | O_CREAT | O_APPEND, 0644);
			int nul = open("/dev/null", O_RDONLY);
			sigset_t none;

			setsid();
			if (nul >= 0)
				dup2(nul, 0);
			if (fd >= 0) {
				dup2(fd, 1);
				dup2(fd, 2);
			}
			for (int i = 3; i < 1024; i++)
				close(i);
			for (int sig = 1; sig < NSIG; sig++)
				signal(sig, SIG_DFL);
			sigemptyset(&none);
			sigprocmask(SIG_SETMASK, &none, NULL);
			execlp("udhcpc", "udhcpc", "-i", MGMT_IF, "-s", "/usr/share/udhcpc/default.script", "-b", "-t", "3",
			       "-T", "2", "-A", "15", "-O", "ntpsrv", "-p", MGMT_DHCP_PID, (char *)NULL);
			_exit(127);
		}
		_exit(0);
	}
	if (pid > 0)
		waitpid(pid, NULL, 0);
	else
		fprintf(out, "warning: cannot start udhcpc on " MGMT_IF ": %s\n", strerror(errno));
}

static int sync_conf(const struct node *old, const struct node *new, FILE *out, char **err)
{
	struct objs o = { 0 }, n = { 0 };
	struct strv deleted = { 0 }, affected = { 0 }, undo = { 0 }, apply = { 0 }, recreate = { 0 }, routes = { 0 };
	struct obj **order;
	unsigned tables[256];
	int nt = 0, rc;

	compile(old, &o);
	compile(new, &n);
	/* removed objects; devices they delete and devices whose membership or state changes */
	for (int i = 0; i < o.n; i++)
		if (find_key(&n, o.v[i].key) < 0) {
			if (o.v[i].creates)
				sv_push(&deleted, o.v[i].creates);
			if (o.v[i].creates || o.v[i].phase == PH_MASTER || o.v[i].phase == PH_STATE)
				sv_push(&affected, o.v[i].creates ? o.v[i].creates : o.v[i].dev);
		}
	for (int i = 0; i < n.n; i++)
		if (find_key(&o, n.v[i].key) < 0 &&
		    (n.v[i].creates || n.v[i].phase == PH_MASTER || n.v[i].phase == PH_STATE))
			sv_push(&affected, n.v[i].creates ? n.v[i].creates : n.v[i].dev);
	/* a recreated device takes its dependants (tunnels over a VRF, VLANs over a port) with it */
	for (bool grew = true; grew;) {
		grew = false;
		for (int i = 0; i < n.n; i++)
			if (n.v[i].creates && sv_find(&affected, n.v[i].creates) < 0 && sv_find(&affected, n.v[i].dev) >= 0 &&
			    sv_find(&deleted, n.v[i].dev) >= 0) {
				sv_push(&deleted, n.v[i].creates);
				sv_push(&affected, n.v[i].creates);
				sv_push(&recreate, n.v[i].creates);	/* tunnels outlive their underlay VRF */
				grew = true;
			}
	}
	for (int i = 0; i < affected.n && nt < 256; i++) {
		tables[nt++] = dev_table(old, affected.v[i]);
		if (nt < 256)
			tables[nt++] = dev_table(new, affected.v[i]);
	}

	order = xcalloc(o.n + n.n + 1, sizeof(*order));
	{
		int k = 0;

		for (int i = 0; i < o.n; i++) {
			struct obj *x = &o.v[i];

			if (find_key(&n, x->key) >= 0 || !x->undo)
				continue;
			if (x->slot && has_slot(&n, x->slot))	/* overwritten by its replacement */
				continue;
			if (!x->creates && sv_find(&deleted, x->dev) >= 0)	/* goes away with its device */
				continue;
			order[k++] = x;
		}
		qsort(order, k, sizeof(*order), cmp_phase);
		for (int i = k - 1; i >= 0; i--)
			sv_push(&undo, order[i]->undo);
		for (int i = 0; i < recreate.n; i++)
			sv_pushf(&undo, "link del %s", recreate.v[i]);
		/* a device to create that already exists (left over from an earlier run): replace it */
		for (int i = 0; i < n.n; i++)
			if (n.v[i].creates && find_key(&o, n.v[i].key) < 0 && sv_find(&deleted, n.v[i].creates) < 0 &&
			    dev_exists(n.v[i].creates, &o, &deleted))
				sv_pushf(&undo, "link del %s", n.v[i].creates);

		k = 0;
		for (int i = 0; i < n.n; i++) {
			struct obj *x = &n.v[i];
			bool is_new = find_key(&o, x->key) < 0;
			bool dep = sv_find(&affected, x->dev) >= 0;

			if (x->phase == PH_ROUTE)
				for (int t = 0; t < nt && !dep; t++)
					dep = tables[t] == x->table;
			if (x->creates) {
				if (!is_new && sv_find(&deleted, x->creates) < 0)
					continue;
			} else if (!is_new && !dep) {
				continue;
			}
			order[k++] = x;
		}
		qsort(order, k, sizeof(*order), cmp_phase);
		for (int i = 0; i < k; i++)
			sv_push(order[i]->phase == PH_ROUTE ? &routes : &apply, order[i]->key);
	}
	free(order);

	if (owns_mgmt(new) && !owns_mgmt(old))
		mgmt_dhcp_stop(out);
	ip_batch(&undo, QUIET, out, NULL);
	rc = ip_batch(&apply, STRICT, out, err);
	/* A static route whose next hop does not resolve (interface down) stays configured but
	 * inactive, as on Junos: warn and go on. */
	if (!rc)
		ip_batch(&routes, WARN, out, NULL);
	if (!rc)
		apply_system(old, new, out);
	if (!rc && owns_mgmt(old) && !owns_mgmt(new))
		mgmt_dhcp_start(out);	/* after the undo took the configured addresses off */
	if (!dry_run()) {
		write_kfile("/proc/sys/net/ipv4/ip_forward", "1\n");
		write_kfile("/proc/sys/net/ipv6/conf/all/forwarding", "1\n");
	}
	free_objs(&o);
	free_objs(&n);
	sv_free(&deleted);
	sv_free(&affected);
	sv_free(&undo);
	sv_free(&apply);
	sv_free(&recreate);
	sv_free(&routes);
	return rc;
}

int commit_apply(const struct node *old, const struct node *new, FILE *out, char **err)
{
	int rc = sync_conf(old, new, out, err);

	if (rc) {
		char *e2 = NULL;

		/* put the previous configuration back */
		if (sync_conf(new, old, out, &e2))
			fprintf(out, "warning: restoring the previous configuration also failed: %s\n", e2 ? e2 : "");
		free(e2);
	}
	return rc;
}
