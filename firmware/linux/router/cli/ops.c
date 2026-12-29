/* Junos-style CLI: operational mode commands. */
#include "cli.h"
#include "nl.h"

#include <arpa/inet.h>
#include <linux/neighbour.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <stdlib.h>
#include <string.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

#define DEBUGFS "/sys/kernel/debug/ae350-router"
/* riscv_mini_ae350_sysctl: the only watchdog, also the restart handler */
#define SYSCTL_CAUSE "/sys/class/watchdog/watchdog0/reset_cause"
#ifndef IFF_LOWER_UP
#define IFF_LOWER_UP 0x10000
#endif
#define OPER_UP 6	/* IF_OPER_UP */

enum { P_NONE, P_IFACE, P_HOST, P_DEST, P_REST, P_INST, P_PATH };

struct opt {
	const char *name, *help, *arg;	/* arg: value placeholder, NULL for a flag */
};

struct ctx {
	FILE *out;
	struct node *active;
	const char *pos;
	struct strv on, ov, rest;
};

struct opcmd {
	const char *path, *help, *pos;
	int poskind;
	const struct opt *opts;
	int (*fn)(struct ctx *c);
};

static const char *opt(const struct ctx *c, const char *name)
{
	int i = sv_find(&c->on, name);

	return i < 0 ? NULL : c->ov.v[i];
}

static const char *fam_name(int fam)
{
	return fam == AF_INET ? "inet" : "inet6";
}

static char *mac_str(const unsigned char *m, char *buf)
{
	sprintf(buf, "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
	return buf;
}

/* --------------------------------------------------------------- interfaces */

static bool hidden_link(const struct link *k)
{
	static const char *const fallback[] = { "tunl0", "gre0", "gretap0", "erspan0", "ip_vti0", "ip6_vti0",
						"sit0", "ip6tnl0", "ip6gre0", NULL };

	for (const char *const *f = fallback; *f; f++)
		if (!strcmp(k->name, *f))
			return true;
	return false;
}

struct ifrow {
	char phys[24], ifl[24];
	struct link *k;		/* NULL for a pseudo physical row (gr0, lo0 of instances) */
	struct link *pk;	/* physical device when the logical row is a child */
};

static bool link_up(const struct link *k)
{
	return k && (k->flags & IFF_UP) && ((k->flags & IFF_LOWER_UP) || k->oper == OPER_UP);
}

static bool tagged(const struct node *conf, const char *phys)
{
	struct node *d = kid_find(conf, "interfaces", phys);

	return d && flag(d, "vlan-tagging");
}

/* A tagged port without a native-vlan-id unit carries no logical interface of its own. */
static bool bare_port(const struct node *conf, const char *phys)
{
	struct node *d = kid_find(conf, "interfaces", phys);

	if (!d || !flag(d, "vlan-tagging"))
		return false;
	for (struct node *u = d->kids; u; u = u->next)
		if (!strcmp(u->s->name, "unit") && unit_native(d, u))
			return false;
	return true;
}

/* Rows in display order: each physical interface followed by its logical units. */
static int collect_rows(const struct links *l, const struct node *conf, struct ifrow **out)
{
	struct ifrow *r = xcalloc(2 * l->n + 2, sizeof(*r));
	int n = 0;

	for (int i = 0; i < l->n; i++) {
		struct link *k = &l->v[i];
		char *ifl;

		if (hidden_link(k) || (!strcmp(k->kind, "vrf") && !k->naddr))
			continue;
		ifl = dev_to_ifl(conf, k->name);
		snprintf(r[n].ifl, sizeof(r[n].ifl), "%s", ifl);
		snprintf(r[n].phys, sizeof(r[n].phys), "%.*s", (int)strcspn(ifl, "."), ifl);
		free(ifl);
		r[n].k = k;
		if (!strcmp(k->kind, "vlan"))
			r[n].pk = link_by_index(l, k->link);
		n++;
	}
	/* sort by physical name, then logical name */
	for (int i = 1; i < n; i++)
		for (int j = i; j > 0; j--) {
			int c = natcmp(r[j - 1].phys, r[j].phys);

			if (c < 0 || (!c && natcmp(r[j - 1].ifl, r[j].ifl) <= 0))
				break;
			struct ifrow t = r[j - 1];

			r[j - 1] = r[j];
			r[j] = t;
		}
	*out = r;
	return n;
}

static struct link *phys_link(const struct links *l, const char *phys)
{
	if (!strcmp(phys, "lo0"))
		return link_by_name(l, "lo");
	return link_by_name(l, phys);
}

static void addr_line(FILE *f, const struct addr *a, char *buf, size_t n)
{
	char s[INET6_ADDRSTRLEN];

	(void)f;
	snprintf(buf, n, "%s/%d", fmt_addr(a->fam, a->a, s, sizeof(s)), a->plen);
}

static bool match_name(const char *want, const struct ifrow *r)
{
	size_t n;

	if (!want)
		return true;
	n = strlen(want);
	if (want[n - 1] == '*')	/* xe* */
		return !strncmp(r->phys, want, n - 1) || !strncmp(r->ifl, want, n - 1);
	return !strcmp(want, r->phys) || !strcmp(want, r->ifl);
}

static void show_terse(struct ctx *c, const struct links *l, struct ifrow *r, int n)
{
	const char *last = "";
	bool any = false;

	fprintf(c->out, "%-23s %-5s %-4s %-8s %-21s %s\n", "Interface", "Admin", "Link", "Proto", "Local", "Remote");
	for (int i = 0; i < n; i++) {
		struct link *pk = phys_link(l, r[i].phys);
		bool same = r[i].k == pk;	/* the logical unit is the port itself */

		if (!match_name(c->pos, &r[i]) && !(c->pos && !strcmp(c->pos, r[i].phys)))
			continue;
		any = true;
		if (strcmp(last, r[i].phys)) {
			struct link *p = pk ? pk : r[i].k;
			bool pseudo = !pk;

			fprintf(c->out, "%-23s %-5s %s\n", r[i].phys, pseudo || (p->flags & IFF_UP) ? "up" : "down",
				pseudo || link_up(p) ? "up" : "down");
			last = r[i].phys;
		}
		if (same && bare_port(c->active, r[i].phys))
			continue;	/* tagged port without a native VLAN unit */
		{
			struct link *k = r[i].k;
			const char *admin = k->flags & IFF_UP ? "up" : "down", *ln = link_up(k) ? "up" : "down";
			int printed = 0;
			char a[64];

			for (int fam = AF_INET; fam; fam = fam == AF_INET ? AF_INET6 : 0) {
				bool first = true;

				for (int j = 0; j < k->naddr; j++) {
					if (k->addr[j].fam != fam)
						continue;
					addr_line(c->out, &k->addr[j], a, sizeof(a));
					if (!printed)
						fprintf(c->out, "%-23s %-5s %-4s %-8s %s\n", r[i].ifl, admin, ln, fam_name(fam), a);
					else
						fprintf(c->out, "%-35s%-9s%s\n", "", first ? fam_name(fam) : "", a);
					first = false;
					printed++;
				}
			}
			if (!printed)
				fprintf(c->out, "%-23s %-5s %s\n", r[i].ifl, admin, ln);
		}
	}
	if (c->pos && !any)
		fprintf(c->out, "error: device %s not found\n", c->pos);
}

static void speed_str(const char *dev, char *buf, size_t n)
{
	char path[96], *s;

	snprintf(path, sizeof(path), "/sys/class/net/%s/speed", dev);
	s = read_file(path);
	if (s && atoi(s) > 0)
		snprintf(buf, n, atoi(s) >= 1000 ? "%dGbps" : "%dmbps", atoi(s) >= 1000 ? atoi(s) / 1000 : atoi(s));
	else
		snprintf(buf, n, "Unspecified");
	free(s);
}

static void show_stats(FILE *f, const struct link *k, int ind, bool detail)
{
	if (!detail) {
		fprintf(f, "%*sInput packets : %llu\n%*sOutput packets: %llu\n", ind, "",
			(unsigned long long)k->st.rx_packets, ind, "", (unsigned long long)k->st.tx_packets);
		return;
	}
	fprintf(f, "%*sTraffic statistics:\n", ind, "");
	fprintf(f, "%*s Input  bytes  : %20llu\n", ind, "", (unsigned long long)k->st.rx_bytes);
	fprintf(f, "%*s Output bytes  : %20llu\n", ind, "", (unsigned long long)k->st.tx_bytes);
	fprintf(f, "%*s Input  packets: %20llu\n", ind, "", (unsigned long long)k->st.rx_packets);
	fprintf(f, "%*s Output packets: %20llu\n", ind, "", (unsigned long long)k->st.tx_packets);
	fprintf(f, "%*sInput errors:\n%*s Errors: %llu, Drops: %llu, Framing errors: %llu, Runts: %llu, FIFO errors: %llu\n",
		ind, "", ind, "", (unsigned long long)k->st.rx_errors, (unsigned long long)k->st.rx_dropped,
		(unsigned long long)k->st.rx_frame_errors, (unsigned long long)k->st.rx_length_errors,
		(unsigned long long)k->st.rx_fifo_errors);
	fprintf(f, "%*sOutput errors:\n%*s Carrier transitions: %llu, Errors: %llu, Drops: %llu, FIFO errors: %llu\n",
		ind, "", ind, "", (unsigned long long)k->st.tx_carrier_errors, (unsigned long long)k->st.tx_errors,
		(unsigned long long)k->st.tx_dropped, (unsigned long long)k->st.tx_fifo_errors);
}

static void show_logical(struct ctx *c, const struct links *l, const struct ifrow *r, bool detail)
{
	struct link *k = r->k, *m = k->master ? link_by_index(l, k->master) : NULL;
	char a[64], s[INET6_ADDRSTRLEN];

	fprintf(c->out, "  Logical interface %s (Index %d)\n", r->ifl, k->index);
	fprintf(c->out, "    Flags: %s", k->flags & IFF_UP ? "Up" : "Down");
	if (k->vlan)
		fprintf(c->out, " VLAN-Tag [ 0x8100.%u ]", k->vlan);
	if (*k->kind && strcmp(k->kind, "vlan") && strcmp(k->kind, "vrf"))
		fprintf(c->out, " Encapsulation: %s", k->kind);
	fputc('\n', c->out);
	if (*k->alias && strcmp(r->ifl + strlen(r->phys), ".0"))
		fprintf(c->out, "    Description: %s\n", k->alias);
	if (m)
		fprintf(c->out, "    Routing instance: %s\n", m->name);
	show_stats(c->out, k, 4, false);
	(void)detail;
	for (int fam = AF_INET; fam; fam = fam == AF_INET ? AF_INET6 : 0) {
		bool first = true;

		for (int j = 0; j < k->naddr; j++) {
			const struct addr *x = &k->addr[j];

			if (x->fam != fam)
				continue;
			if (first)
				fprintf(c->out, "    Protocol %s, MTU: %u\n      Addresses\n", fam_name(fam), k->mtu);
			first = false;
			{
				unsigned char net[16];
				int bytes = fam == AF_INET ? 4 : 16;

				memcpy(net, x->a, bytes);
				for (int b = 0; b < bytes; b++) {
					int keep = x->plen - 8 * b;

					net[b] &= keep >= 8 ? 0xff : keep <= 0 ? 0 : (unsigned char)(0xff << (8 - keep));
				}
				fmt_addr(fam, net, a, sizeof(a));
				fprintf(c->out, "        Destination: %s/%d, Local: %s", a, x->plen,
					fmt_addr(fam, x->a, s, sizeof(s)));
				if (x->has_brd)
					fprintf(c->out, ", Broadcast: %s", fmt_addr(AF_INET, x->brd, s, sizeof(s)));
				fputc('\n', c->out);
			}
		}
	}
}

static void show_physical(struct ctx *c, const struct links *l, struct ifrow *r, int n, int at, int level)
{
	const char *phys = r[at].phys;
	struct link *p = phys_link(l, phys);
	char sp[24], mac[20], perm[20];

	if (p) {
		fprintf(c->out, "Physical interface: %s, %s, Physical link is %s\n", phys,
			p->flags & IFF_UP ? "Enabled" : "Administratively down", link_up(p) ? "Up" : "Down");
		fprintf(c->out, "  Interface index: %d\n", p->index);
		if (*p->alias)
			fprintf(c->out, "  Description: %s\n", p->alias);
		speed_str(p->name, sp, sizeof(sp));
		fprintf(c->out, "  Link-level type: %s, MTU: %u, Speed: %s\n",
			!strcmp(p->name, "lo") ? "Loopback" : "Ethernet",
			p->mtu + (!strcmp(p->name, "lo") ? 0 : 14 + (tagged(c->active, phys) ? 4 : 0)), sp);
		if (p->has_mac)
			fprintf(c->out, "  Current address: %s, Hardware address: %s\n", mac_str(p->mac, mac),
				mac_str(p->has_perm ? p->perm : p->mac, perm));
		show_stats(c->out, p, 2, level > 0);
		if (level > 1 && strcmp(p->name, "lo")) {
			char *argv[] = { "ethtool", "-S", p->name, NULL };

			fprintf(c->out, "  Hardware statistics (ethtool -S):\n");
			fflush(c->out);
			run_argv(argv, c->out, NULL);
		}
	} else {
		fprintf(c->out, "Physical interface: %s, Enabled, Physical link is Up\n", phys);
		fprintf(c->out, "  Interface type: %s\n", !strncmp(phys, "gr", 2) ? "GRE" : !strncmp(phys, "ip", 2) ? "IP-over-IP" : "Software-Pseudo");
	}
	for (int i = at; i < n && !strcmp(r[i].phys, phys); i++) {
		if (r[i].k == p && bare_port(c->active, phys))
			continue;
		if (c->pos && strcmp(c->pos, phys) && strcmp(c->pos, r[i].ifl))
			continue;
		show_logical(c, l, &r[i], level > 0);
	}
	fputc('\n', c->out);
}

static int cmd_show_interfaces(struct ctx *c)
{
	struct links l;
	struct ifrow *r;
	int n, found = 0;

	links_load(&l);
	n = collect_rows(&l, c->active, &r);
	if (opt(c, "terse") || opt(c, "brief")) {
		show_terse(c, &l, r, n);
	} else if (opt(c, "descriptions")) {
		fprintf(c->out, "%-16s%-6s%-5s%s\n", "Interface", "Admin", "Link", "Description");
		for (int i = 0; i < n; i++)
			if (*r[i].k->alias && match_name(c->pos, &r[i]))
				fprintf(c->out, "%-16s%-6s%-5s%s\n", r[i].ifl + 0, r[i].k->flags & IFF_UP ? "up" : "down",
					link_up(r[i].k) ? "up" : "down", r[i].k->alias);
	} else {
		int level = opt(c, "extensive") ? 2 : opt(c, "detail") ? 1 : 0;

		for (int i = 0; i < n; i++) {
			if (i && !strcmp(r[i].phys, r[i - 1].phys))
				continue;
			if (c->pos) {
				bool hit = false;

				for (int j = i; j < n && !strcmp(r[j].phys, r[i].phys); j++)
					hit |= match_name(c->pos, &r[j]);
				if (!hit)
					continue;
			}
			found++;
			show_physical(c, &l, r, n, i, level);
		}
		if (c->pos && !found)
			fprintf(c->out, "error: device %s not found\n", c->pos);
	}
	free(r);
	links_free(&l);
	return 0;
}

static int cmd_optics(struct ctx *c)
{
	struct strv names = { 0 };
	int shown = 0;

	phys_names(&names);
	for (int i = 0; i < names.n; i++) {
		size_t len = strlen(names.v[i]);

		/* every port by default; xe0 and its units (xe0.30) select one */
		if (c->pos ? strncmp(c->pos, names.v[i], len) || (c->pos[len] && c->pos[len] != '.')
			   : strncmp(names.v[i], "xe", 2))
			continue;
		optics_show(c->out, names.v[i]);
		shown++;
	}
	if (c->pos && !shown)
		fprintf(c->out, "error: device %s not found\n", c->pos);
	sv_free(&names);
	return 0;
}

/* ------------------------------------------------------------------ routes */

static const char *table_name(const struct node *conf, const struct links *l, unsigned table, int fam,
			      char *buf, size_t n)
{
	const char *inst = table == 254 || table == 255 ? NULL : table_instance(conf, table);

	if (!inst && table != 254 && table != 255)
		for (int i = 0; i < l->n; i++)
			if (!strcmp(l->v[i].kind, "vrf") && l->v[i].vrf_table == table)
				inst = l->v[i].name;
	if (table == 254 || table == 255 || inst)
		snprintf(buf, n, "%s%s%s", inst ? inst : "", inst ? "." : "", fam == AF_INET ? "inet.0" : "inet6.0");
	else
		snprintf(buf, n, "table%u.%s", table, fam == AF_INET ? "inet.0" : "inet6.0");
	return buf;
}

static bool route_shown(const struct route *r)
{
	if (r->table == 255 || r->type == RTN_LOCAL)
		return r->type == RTN_LOCAL;
	if (r->type == RTN_BROADCAST || r->type == RTN_MULTICAST || r->type == RTN_ANYCAST)
		return false;
	if (r->fam == AF_INET6 && r->dst[0] == 0xff)
		return false;
	return r->table != 253 || true;
}

static const char *proto_name(const struct route *r, int *pref)
{
	*pref = 0;
	if (r->type == RTN_LOCAL)
		return "Local";
	if (r->proto == RTPROT_KERNEL)
		return "Direct";
	*pref = 5;
	if (r->proto == RTPROT_STATIC || r->proto == RTPROT_BOOT)
		return "Static";
	if (r->proto == RTPROT_RA) {
		*pref = 12;
		return "Access-internal";
	}
	if (r->proto == 16) {	/* RTPROT_DHCP */
		*pref = 12;
		return "Access-internal";
	}
	return "Static";
}

static int route_cmp(const void *a, const void *b)
{
	const struct route *x = a, *y = b;
	int c;

	if (x->fam != y->fam)
		return x->fam == AF_INET ? -1 : 1;
	c = memcmp(x->dst, y->dst, x->fam == AF_INET ? 4 : 16);
	if (c)
		return c;
	if (x->plen != y->plen)
		return x->plen - y->plen;
	if (x->type != y->type)
		return x->type == RTN_LOCAL ? 1 : -1;
	return (int)x->metric - (int)y->metric;
}

static bool covers(const unsigned char *net, int plen, const unsigned char *a)
{
	int full = plen / 8, rem = plen % 8;

	if (memcmp(net, a, full))
		return false;
	return !rem || !((net[full] ^ a[full]) & (0xff << (8 - rem)));
}

static const char *ifl_of(const struct ctx *c, const struct links *l, int oif, char *buf, size_t n)
{
	struct link *k = link_by_index(l, oif);
	char *ifl;

	if (!k)
		return "?";
	ifl = dev_to_ifl(c->active, k->name);
	snprintf(buf, n, "%s", ifl);
	free(ifl);
	return buf;
}

static void hw_flags(char *buf, size_t n, unsigned flags)
{
	snprintf(buf, n, "%s", flags & 0x20000000 ? "offload-failed" : flags & RTM_F_OFFLOAD ? "offload" :
			       flags & RTM_F_TRAP ? "trap" : "-");
}

static int cmd_show_route(struct ctx *c, int mode)	/* 0 routes, 1 summary, 2 forwarding-table */
{
	struct routes rt;
	struct links l;
	unsigned char want[16];
	int wplen = -1, wfam = 0;
	const char *table = opt(c, "table");
	bool exact = opt(c, "exact") != NULL;

	if (c->pos) {
		if (addr_family(c->pos)) {
			wfam = addr_family(c->pos) == 4 ? AF_INET : AF_INET6;
			inet_pton(wfam, c->pos, want);
		} else if (prefix_family(c->pos)) {
			wfam = prefix_family(c->pos) == 4 ? AF_INET : AF_INET6;
			parse_prefix(c->pos, 0, want, &wplen);
		} else {
			fprintf(c->out, "error: invalid destination '%s'\n", c->pos);
			return -1;
		}
	}
	routes_load(&rt);
	links_load(&l);
	qsort(rt.v, rt.n, sizeof(*rt.v), route_cmp);
	/* longest match for a bare address: keep only the best covering length per table */
	for (int pass = 0; pass < 2; pass++) {
		struct strv names = { 0 };

		for (int i = 0; i < rt.n; i++) {
			char tn[48];

			if (!route_shown(&rt.v[i]))
				continue;
			table_name(c->active, &l, rt.v[i].table, rt.v[i].fam, tn, sizeof(tn));
			if (sv_find(&names, tn) < 0)
				sv_push(&names, tn);
		}
		if (pass == 0) {
			/* sort table names: inet.0, inet6.0, then instances */
			for (int i = 1; i < names.n; i++)
				for (int j = i; j > 0 && natcmp(names.v[j - 1], names.v[j]) > 0; j--) {
					char *t = names.v[j - 1];

					names.v[j - 1] = names.v[j];
					names.v[j] = t;
				}
		}
		if (pass == 1) {
			sv_free(&names);
			break;
		}
		for (int t = 0; t < names.n; t++) {
			int total = 0, best = -1, counts[4] = { 0 };
			const char *pn[4] = { "Direct", "Local", "Static", "Access-internal" };

			if (table && strncmp(names.v[t], table, strlen(table)))
				continue;
			for (int i = 0; i < rt.n; i++) {
				struct route *r = &rt.v[i];
				char tn[48];

				if (!route_shown(r) || strcmp(table_name(c->active, &l, r->table, r->fam, tn, sizeof(tn)), names.v[t]))
					continue;
				total++;
				if (wfam && r->fam == wfam && wplen < 0 && covers(r->dst, r->plen, want) && r->plen > best)
					best = r->plen;
				{
					int pref;
					const char *p = proto_name(r, &pref);

					for (int k = 0; k < 4; k++)
						if (!strcmp(p, pn[k]))
							counts[k]++;
				}
			}
			if (mode == 1) {
				fprintf(c->out, "%s: %d destinations, %d routes (%d active, 0 holddown, 0 hidden)\n",
					names.v[t], total, total, total);
				for (int k = 0; k < 4; k++)
					if (counts[k])
						fprintf(c->out, "%20s: %6d routes, %6d active\n", pn[k], counts[k], counts[k]);
				fputc('\n', c->out);
				continue;
			}
			if (wfam && wplen < 0 && best < 0)
				continue;
			if (mode == 2) {
				fprintf(c->out, "Routing table: %s\n", names.v[t]);
				fprintf(c->out, "%-27s %-6s %-25s %-13s %s\n", "Destination", "Type", "Next hop", "Interface",
					"Hardware");
			} else {
				fprintf(c->out, "\n%s: %d destinations, %d routes (%d active, 0 holddown, 0 hidden)\n",
					names.v[t], total, total, total);
				fprintf(c->out, "+ = Active Route, - = Last Active, * = Both\n\n");
			}
			for (int i = 0; i < rt.n; i++) {
				struct route *r = &rt.v[i];
				char tn[48], d[64], s[INET6_ADDRSTRLEN], ifb[24], hw[20];
				int pref;
				const char *pname;

				if (!route_shown(r) || strcmp(table_name(c->active, &l, r->table, r->fam, tn, sizeof(tn)), names.v[t]))
					continue;
				if (wfam) {
					if (r->fam != wfam)
						continue;
					if (wplen < 0 && (r->plen != best || !covers(r->dst, r->plen, want)))
						continue;
					if (wplen >= 0 && (exact ? r->plen != wplen || memcmp(r->dst, want, r->fam == AF_INET ? 4 : 16)
								 : r->plen < wplen || !covers(want, wplen, r->dst)))
						continue;
				}
				snprintf(d, sizeof(d), "%s/%d", fmt_addr(r->fam, r->dst, s, sizeof(s)), r->plen);
				pname = proto_name(r, &pref);
				hw_flags(hw, sizeof(hw), r->flags | (r->nnh ? r->nh[0].flags : 0));
				if (mode == 2) {
					const char *type = r->type == RTN_LOCAL ? "local" : r->type == RTN_BLACKHOLE ? "dscd" :
							   r->type == RTN_UNREACHABLE || r->type == RTN_PROHIBIT ? "rjct" :
							   r->nnh && r->nh[0].has_gw ? "user" : "intf";

					fprintf(c->out, "%-27s %-6s %-25s %-13s %s\n", d, type,
						r->nnh && r->nh[0].has_gw ? fmt_addr(r->fam, r->nh[0].gw, s, sizeof(s)) : "",
						r->nnh && r->nh[0].oif ? ifl_of(c, &l, r->nh[0].oif, ifb, sizeof(ifb)) : "", hw);
					for (int k = 1; k < r->nnh; k++)
						fprintf(c->out, "%-27s %-6s %-25s %s\n", "", "",
							r->nh[k].has_gw ? fmt_addr(r->fam, r->nh[k].gw, s, sizeof(s)) : "",
							r->nh[k].oif ? ifl_of(c, &l, r->nh[k].oif, ifb, sizeof(ifb)) : "");
					continue;
				}
				fprintf(c->out, "%-18s *[%s/%d]", d, pname, pref);
				if (r->metric && r->type != RTN_LOCAL && !(r->fam == AF_INET6 && (r->metric == 256 || r->metric == 1024)))
					fprintf(c->out, ", metric %u", r->metric);
				if (strcmp(hw, "-"))
					fprintf(c->out, ", hardware %s", hw);
				fputc('\n', c->out);
				if (r->type == RTN_BLACKHOLE)
					fprintf(c->out, "%22sDiscard\n", "");
				else if (r->type == RTN_UNREACHABLE || r->type == RTN_PROHIBIT)
					fprintf(c->out, "%22sReject\n", "");
				else if (r->type == RTN_LOCAL)
					fprintf(c->out, "%22sLocal via %s\n", "", ifl_of(c, &l, r->nh[0].oif, ifb, sizeof(ifb)));
				else
					for (int k = 0; k < r->nnh; k++) {
						if (r->nh[k].has_gw)
							fprintf(c->out, "%20s>  to %s via %s\n", "",
								fmt_addr(r->fam, r->nh[k].gw, s, sizeof(s)),
								ifl_of(c, &l, r->nh[k].oif, ifb, sizeof(ifb)));
						else
							fprintf(c->out, "%20s>  via %s\n", "", ifl_of(c, &l, r->nh[k].oif, ifb, sizeof(ifb)));
					}
			}
			if (mode == 2)
				fputc('\n', c->out);
		}
		sv_free(&names);
	}
	routes_free(&rt);
	links_free(&l);
	return 0;
}

static int cmd_route(struct ctx *c) { return cmd_show_route(c, 0); }
static int cmd_route_summary(struct ctx *c) { return cmd_show_route(c, 1); }
static int cmd_route_fwd(struct ctx *c) { return cmd_show_route(c, 2); }

static int cmd_route_instance(struct ctx *c)
{
	struct links l;

	links_load(&l);
	fprintf(c->out, "%-20s%-18s%-10s%s\n", "Instance", "Type", "Table", "Interfaces");
	fprintf(c->out, "%-20s%-18s%-10s", "master", "forwarding", "254");
	for (int i = 0; i < l.n; i++) {
		struct link *k = &l.v[i];
		char *ifl;

		if (hidden_link(k) || k->master || !strcmp(k->kind, "vrf") || !strcmp(k->name, "lo"))
			continue;
		ifl = dev_to_ifl(c->active, k->name);
		fprintf(c->out, " %s", ifl);
		free(ifl);
	}
	fputc('\n', c->out);
	for (int i = 0; i < l.n; i++) {
		struct link *v = &l.v[i];
		struct node *ri = kid_find(c->active, "routing-instances", v->name);

		if (strcmp(v->kind, "vrf"))
			continue;
		fprintf(c->out, "%-20s%-18s%-10u", v->name, ri && leaf(ri, "instance-type") ? leaf(ri, "instance-type") : "vrf",
			v->vrf_table);
		for (int j = 0; j < l.n; j++)
			if (l.v[j].master == v->index) {
				char *ifl = dev_to_ifl(c->active, l.v[j].name);

				fprintf(c->out, " %s", ifl);
				free(ifl);
			}
		fputc('\n', c->out);
	}
	links_free(&l);
	return 0;
}

/* -------------------------------------------------------------- neighbours */

static const char *nud_name(unsigned s)
{
	return s & NUD_REACHABLE ? "reachable" : s & NUD_STALE ? "stale" : s & NUD_DELAY ? "delay" :
	       s & NUD_PROBE ? "probe" : s & NUD_INCOMPLETE ? "incomplete" : s & NUD_FAILED ? "unreachable" :
	       s & NUD_PERMANENT ? "permanent" : s & NUD_NOARP ? "noarp" : "none";
}

static int show_neigh(struct ctx *c, int fam)
{
	struct neighs s;
	struct links l;
	int total = 0;
	const char *want_if = opt(c, "interface");

	neighs_load(&s, fam);
	links_load(&l);
	if (fam == AF_INET)
		fprintf(c->out, "%-17s %-15s %-25s %-19s %s\n", "MAC Address", "Address", "Name", "Interface", "Flags");
	else
		fprintf(c->out, "%-39s %-18s %-11s %-7s %-4s %s\n", "IPv6 Address", "Linklayer Address", "State", "Age",
			"Rtr", "Interface");
	for (int i = 0; i < s.n; i++) {
		struct neigh *n = &s.v[i];
		char a[INET6_ADDRSTRLEN], mac[20], ifb[24];

		if (!n->has_mac || (n->state & (NUD_NOARP | NUD_INCOMPLETE | NUD_FAILED)))
			continue;
		ifl_of(c, &l, n->ifindex, ifb, sizeof(ifb));
		if (want_if && strcmp(want_if, ifb))
			continue;
		if (c->pos && strcmp(c->pos, fmt_addr(fam, n->dst, a, sizeof(a))))
			continue;
		total++;
		fmt_addr(fam, n->dst, a, sizeof(a));
		if (fam == AF_INET)
			fprintf(c->out, "%-17s %-15s %-25s %-19s %s\n", mac_str(n->mac, mac), a, a, ifb,
				n->state & NUD_PERMANENT ? "permanent" : "none");
		else
			fprintf(c->out, "%-39s %-18s %-11s %-7u %-4s %s\n", a, mac_str(n->mac, mac), nud_name(n->state),
				n->updated, n->flags & NTF_ROUTER ? "yes" : "no", ifb);
	}
	fprintf(c->out, "Total entries: %d\n", total);
	neighs_free(&s);
	links_free(&l);
	return 0;
}

static int cmd_arp(struct ctx *c) { return show_neigh(c, AF_INET); }
static int cmd_nd(struct ctx *c) { return show_neigh(c, AF_INET6); }

static int cmd_clear_arp(struct ctx *c, const char *fam)
{
	char dev[32];
	const char *host = opt(c, "hostname"), *ifl = opt(c, "interface");
	char *argv[10];
	int n = 0;

	argv[n++] = "ip";
	argv[n++] = (char *)fam;
	argv[n++] = "neigh";
	argv[n++] = "flush";
	if (host) {
		argv[n++] = "to";
		argv[n++] = (char *)host;
	}
	if (ifl) {
		if (!ifl_to_dev(c->active, ifl, dev, sizeof(dev)))
			snprintf(dev, sizeof(dev), "%s", ifl);
		argv[n++] = "dev";
		argv[n++] = dev;
	}
	if (!host && !ifl)
		argv[n++] = "all";
	argv[n] = NULL;
	return run_argv(argv, c->out, NULL);
}

static int cmd_clear_arp4(struct ctx *c) { return cmd_clear_arp(c, "-4"); }
static int cmd_clear_nd(struct ctx *c) { return cmd_clear_arp(c, "-6"); }

/* ------------------------------------------------------------------ system */

static int cmd_version(struct ctx *c)
{
	struct utsname u;
	char host[65] = "";
	char *model = read_file("/proc/device-tree/model");

	uname(&u);
	gethostname(host, sizeof(host) - 1);
	fprintf(c->out, "Hostname: %s\nModel: %s\n", host, model ? model : "AE350 router");
	fprintf(c->out, "Kernel: %s %s %s\n", u.sysname, u.release, u.version);
	{
		char *slot = read_file("/run/system/slot"), *man = NULL, *ver = NULL;

		if (slot)
			slot[strcspn(slot, "\n")] = 0;
		if (slot && strncmp(slot, "slot-", 5)) {
			fprintf(c->out, "Software: development image (loaded as the initrd)\n");
		} else if (slot) {
			char *path = xasprintf("/boot/%s/manifest.txt", slot);

			man = read_file(path);
			free(path);
			if (man && (ver = strstr(man, "version=")))
				ver[8 + strcspn(ver + 8, "\n")] = 0;
			fprintf(c->out, "Software: ae350-router %s (%s)\n", ver ? ver + 8 : "unknown", slot);
		}
		free(slot);
		free(man);
	}
	{
		char *cause = read_file(SYSCTL_CAUSE);

		if (cause) {
			cause[strcspn(cause, "\n")] = 0;
			fprintf(c->out, "Last reset: %s\n", cause);
			free(cause);
		}
	}
	fprintf(c->out, "Router CLI [ae350-cli 1.0]\n");
	{
		char *argv[] = { "ip", "-V", NULL };

		run_argv(argv, c->out, NULL);
	}
	free(model);
	return 0;
}

static int cmd_uptime(struct ctx *c)
{
	char *up = read_file("/proc/uptime"), *load = read_file("/proc/loadavg");
	time_t now = time(NULL);
	long secs = up ? atol(up) : 0;
	char buf[64];

	strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S %Z", localtime(&now));
	fprintf(c->out, "Current time: %s\n", buf);
	now -= secs;
	strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S %Z", localtime(&now));
	fprintf(c->out, "System booted: %s (%ldd %02ld:%02ld:%02ld ago)\n", buf, secs / 86400, secs / 3600 % 24,
		secs / 60 % 60, secs % 60);
	if (load) {
		double a, b, d;

		if (sscanf(load, "%lf %lf %lf", &a, &b, &d) == 3)
			fprintf(c->out, "load averages: %.2f, %.2f, %.2f\n", a, b, d);
	}
	free(up);
	free(load);
	return 0;
}

static int run_simple(struct ctx *c, const char *a0, const char *a1, const char *a2)
{
	char *argv[] = { (char *)a0, (char *)a1, (char *)a2, NULL };

	return run_argv(argv, c->out, NULL);
}

static int cmd_processes(struct ctx *c) { return run_simple(c, "top", "-b", "-n1"); }
static int cmd_storage(struct ctx *c)
{
	run_simple(c, "ae350-storage", "show", NULL);
	fputc('\n', c->out);
	return run_simple(c, "df", "-h", NULL);
}

/* ------------------------------------------------------- software, storage */

static int cmd_sw_show(struct ctx *c) { return run_simple(c, "ae350-software", "show", NULL); }

static int cmd_sw_add(struct ctx *c)
{
	if (!c->pos) {
		fprintf(c->out, "error: package required (http://host/file.tar, tftp://host/file.tar or a path)\n");
		return -1;
	}
	return run_simple(c, "ae350-software", "add", c->pos);
}

static int cmd_sw_rollback(struct ctx *c) { return run_simple(c, "ae350-software", "rollback", NULL); }

static int cmd_bootloader(struct ctx *c)
{
	if (!c->pos) {
		fprintf(c->out, "error: boot.bin required (http://, tftp:// or a path)\n");
		return -1;
	}
	if (!ask_yes_no("Replace the boot loader (OpenSBI + U-Boot) on BOOT?"))
		return 0;
	return run_simple(c, "ae350-software", "boot-loader", c->pos);
}

static int cmd_storage_init(struct ctx *c)
{
	if (!ask_yes_no("Erase the SD card and create the BOOT, CONFIG and VAR partitions?"))
		return 0;
	return run_simple(c, "ae350-storage", "initialize", "--yes");
}

/* The fabric system control page is the restart handler (riscv_mini_ae350_sysctl);
 * otherwise OpenSBI offers system reset (SBI SRST) only with a reset device. */
static bool can_reset(void)
{
	char *log = NULL, *argv[] = { "dmesg", NULL };
	size_t len;
	FILE *f;
	bool ok;

	if (access(SYSCTL_CAUSE, R_OK) == 0)
		return true;
	f = open_memstream(&log, &len);
	run_argv(argv, f, NULL);
	fclose(f);
	ok = log && strstr(log, "SBI SRST extension detected");
	free(log);
	return ok;
}

static int cmd_reboot(struct ctx *c)
{
	if (!dry_run() && !can_reset()) {
		fprintf(c->out, "error: this board has no system reset device yet: power-cycle it\n");
		return -1;
	}
	if (!ask_yes_no("Reboot the system?"))
		return 0;
	fprintf(c->out, "Rebooting\n");
	fflush(c->out);
	if (dry_run())
		return 0;
	sync();
	{
		char *argv[] = { "reboot", "-f", NULL };

		return run_argv(argv, c->out, NULL);
	}
}
static int cmd_log(struct ctx *c) { return run_simple(c, "dmesg", NULL, NULL); }

static int cmd_memory(struct ctx *c)
{
	char *m = read_file("/proc/meminfo");

	if (m) {
		char *line, *save;
		int n = 0;

		for (line = strtok_r(m, "\n", &save); line && n < 8; line = strtok_r(NULL, "\n", &save), n++)
			fprintf(c->out, "%s\n", line);
	}
	free(m);
	return 0;
}

static int cmd_commits(struct ctx *c)
{
	char *path = xasprintf("%s/commit.log", config_dir()), *log = read_file(path);
	struct strv lines = { 0 };

	if (log) {
		char *line, *save;

		for (line = strtok_r(log, "\n", &save); line; line = strtok_r(NULL, "\n", &save))
			sv_push(&lines, line);
	}
	for (int i = lines.n - 1, k = 0; i >= 0 && k < N_ROLLBACK; i--, k++) {
		char *tab = strchr(lines.v[i], '\t');

		if (tab)
			*tab++ = 0;
		fprintf(c->out, "%-4d%s\n", k, lines.v[i]);
		if (tab)
			fprintf(c->out, "    %s\n", tab);
	}
	if (!lines.n)
		fprintf(c->out, "No commit history\n");
	sv_free(&lines);
	free(log);
	free(path);
	return 0;
}

/* ------------------------------------------------------------------ ntp */

static char *status_field(const char *st, const char *key)
{
	size_t n = strlen(key);

	for (const char *p = st; p && *p; p = strchr(p, '\n') ? strchr(p, '\n') + 1 : NULL)
		if (!strncmp(p, key, n) && p[n] == '=')
			return strndup(p + n + 1, strcspn(p + n + 1, "\n"));
	return NULL;
}

static void put_time(FILE *f, const char *label, time_t t)
{
	char buf[64];

	strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S %Z", localtime(&t));
	fprintf(f, "%s%s\n", label, buf);
}

static int cmd_ntp_status(struct ctx *c)
{
	const struct node *ntp = kid_find(kid_find(c->active, "system", NULL), "ntp", NULL);
	char *servers = ntp_running_servers(), *st = read_file("/var/run/ntp.status");
	char *ev = status_field(st, "event"), *stratum = status_field(st, "stratum");
	char *offset = status_field(st, "offset"), *drift = status_field(st, "freq_drift_ppm");
	char *poll = status_field(st, "poll_interval"), *when = status_field(st, "time");
	bool synced = ev && strcmp(ev, "unsync") && stratum && atoi(stratum) < 16;

	put_time(c->out, "System time:  ", time(NULL));
	if (!ntp)
		fprintf(c->out, "NTP:          not configured (set system ntp server <address>)\n");
	else if (!servers)
		fprintf(c->out, "NTP:          no server (none configured and DHCP offered none)\n");
	else
		fprintf(c->out, "NTP servers:  %s\n", servers);
	if (servers) {
		fprintf(c->out, "Status:       %s\n", synced ? "synchronized" : "not synchronized yet");
		if (stratum)
			fprintf(c->out, "Stratum:      %s\n", stratum);
		if (offset)
			fprintf(c->out, "Offset:       %s s\n", offset);
		if (drift)
			fprintf(c->out, "Frequency:    %s ppm\n", drift);
		if (poll)
			fprintf(c->out, "Poll:         %s s\n", poll);
		if (when)
			put_time(c->out, "Last update:  ", (time_t)atoll(when));
	}
	free(servers);
	free(st);
	free(ev);
	free(stratum);
	free(offset);
	free(drift);
	free(poll);
	free(when);
	return 0;
}

static int cmd_ntp_assoc(struct ctx *c)
{
	char *servers = ntp_running_servers(), *st = read_file("/var/run/ntp.status"), *save = NULL;
	char *stratum = status_field(st, "stratum"), *offset = status_field(st, "offset");
	char *poll = status_field(st, "poll_interval");

	if (!servers) {
		fprintf(c->out, "ntpd is not running\n");
	} else {
		/* BusyBox ntpd reports only the peer it follows: show those figures on every server */
		fprintf(c->out, "%-39s %-3s %-5s %s\n", "remote", "st", "poll", "offset (s)");
		for (char *t = strtok_r(servers, " ", &save); t; t = strtok_r(NULL, " ", &save))
			fprintf(c->out, "%-39s %-3s %-5s %s\n", t, stratum ? stratum : "-", poll ? poll : "-",
				offset ? offset : "-");
	}
	free(servers);
	free(st);
	free(stratum);
	free(offset);
	free(poll);
	return 0;
}

/* "set date ntp [server]": one-shot synchronization (ntpd -q), 30 s at most */
static int cmd_set_date_ntp(struct ctx *c)
{
	char *servers = c->pos ? xstrdup(c->pos) : ntp_running_servers(), *save = NULL;
	struct strv argv = { 0 };
	int rc;

	if (!servers || !*servers) {
		fprintf(c->out, "error: no NTP server: give one, or configure system ntp\n");
		free(servers);
		return -1;
	}
	sv_push(&argv, "timeout");
	sv_push(&argv, "30");
	sv_push(&argv, "ntpd");
	sv_push(&argv, "-n");
	sv_push(&argv, "-q");
	for (char *t = strtok_r(servers, " ", &save); t; t = strtok_r(NULL, " ", &save)) {
		sv_push(&argv, "-p");
		sv_push(&argv, t);
	}
	rc = run_argv(argv.v, c->out, NULL);
	if (rc)
		fprintf(c->out, "error: no answer from the NTP server\n");
	else
		put_time(c->out, "", time(NULL));
	sv_free(&argv);
	free(servers);
	return rc ? -1 : 0;
}

static int cmd_hardware(struct ctx *c)
{
	char *model = read_file("/proc/device-tree/model");
	struct links l;

	links_load(&l);
	fprintf(c->out, "Hardware inventory:\n%-20s%-20s%s\n", "Item", "Address", "Description");
	fprintf(c->out, "%-20s%-20s%s\n", "Chassis", "", model ? model : "AE350 router");
	fprintf(c->out, "%-20s%-20s%s\n", "Routing Engine", "", "AndesCore AE350 RV32 (Linux control plane)");
	fprintf(c->out, "%-20s%-20s%s\n", "PFE", "", "FPGA hash-LPM router (2x SFP+ 10G)");
	for (int i = 0; i < l.n; i++) {
		char mac[20];
		const char *d = !strncmp(l.v[i].name, "xe", 2) ? "10GBASE-R SFP+" :
				!strcmp(l.v[i].name, "fxp0") ? "1000BASE-T RGMII (management)" : NULL;

		if (d)
			fprintf(c->out, "%-20s%-20s%s\n", l.v[i].name, l.v[i].has_mac ? mac_str(l.v[i].mac, mac) : "", d);
		if (d && !strncmp(l.v[i].name, "xe", 2)) {
			char xcvr[160], item[24];

			snprintf(item, sizeof(item), "  Xcvr %s", l.v[i].name + 2);
			if (optics_inventory(l.v[i].name, xcvr, sizeof(xcvr)))
				snprintf(xcvr, sizeof(xcvr), "not present");
			fprintf(c->out, "%-20s%-20s%s\n", item, "", xcvr);
		}
	}
	links_free(&l);
	free(model);
	return 0;
}

/* --------------------------------------------------------------------- PFE */

static int cmd_pfe_traffic(struct ctx *c)
{
	char *s = read_file(DEBUGFS "/state");
	char *line, *save;

	if (!s) {
		fprintf(c->out, "error: router PFE state unavailable (%s)\n", DEBUGFS "/state");
		return -1;
	}
	fprintf(c->out, "Packet Forwarding Engine traffic statistics:\n");
	for (line = strtok_r(s, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
		if (!strncmp(line, "punts:", 6)) {
			char *w, *s2;

			fprintf(c->out, "  Packets punted to the Routing Engine:%s\n", line[6] ? "" : " none");
			strtok_r(line, " ", &s2);
			while ((w = strtok_r(NULL, " ", &s2))) {
				char *v = strtok_r(NULL, " ", &s2);

				fprintf(c->out, "    %-28s%12s\n", w, v ? v : "");
			}
		} else if (!strncmp(line, "hw:", 3) || !strncmp(line, "tunnel rx", 9) || !strncmp(line, "IPv", 3) ||
			   !strncmp(line, "nexthops", 8)) {
			fprintf(c->out, "  %s\n", line);
		} else if (!*line || !strncmp(line, "VRF", 3)) {
			break;
		}
	}
	free(s);
	return 0;
}

static int cmd_pfe_state(struct ctx *c)
{
	char *s = read_file(DEBUGFS "/state");

	if (!s) {
		fprintf(c->out, "error: router PFE state unavailable\n");
		return -1;
	}
	fputs(s, c->out);
	free(s);
	return 0;
}

static int cmd_pfe_reload(struct ctx *c)
{
	if (dry_run() || !write_kfile(DEBUGFS "/control", "reload\n")) {
		fprintf(c->out, "PFE tables reloaded from the kernel FIB\n");
		return 0;
	}
	fprintf(c->out, "error: cannot write %s/control\n", DEBUGFS);
	return -1;
}

/* ------------------------------------------------------------------- tools */

static const char *inst_dev(const struct ctx *c, const char *ri)
{
	if (!ri)
		return NULL;
	if (!kid_find(c->active, "routing-instances", ri))
		fprintf(c->out, "warning: routing instance %s is not configured\n", ri);
	return ri;	/* the VRF device carries the instance name */
}

static int cmd_ping(struct ctx *c)
{
	char *argv[24];
	int n = 0;
	const char *ri = inst_dev(c, opt(c, "routing-instance")), *src = opt(c, "source");
	const char *count = opt(c, "count");

	if (!c->pos) {
		fprintf(c->out, "error: missing host\n");
		return -1;
	}
	argv[n++] = "ping";
	if (opt(c, "inet"))
		argv[n++] = "-4";
	if (opt(c, "inet6") || (addr_family(c->pos) == 6))
		argv[n++] = "-6";
	if (opt(c, "rapid") && !count)
		count = "5";
	if (count) {
		argv[n++] = "-c";
		argv[n++] = (char *)count;
	}
	if (opt(c, "rapid"))
		argv[n++] = "-A";
	if (opt(c, "size")) {
		argv[n++] = "-s";
		argv[n++] = (char *)opt(c, "size");
	}
	if (opt(c, "interval")) {
		argv[n++] = "-i";
		argv[n++] = (char *)opt(c, "interval");
	}
	if (opt(c, "ttl")) {
		argv[n++] = "-t";
		argv[n++] = (char *)opt(c, "ttl");
	}
	if (opt(c, "wait")) {
		argv[n++] = "-W";
		argv[n++] = (char *)opt(c, "wait");
	}
	if (ri || src) {
		if (ri && src)
			fprintf(c->out, "warning: source is ignored with routing-instance\n");
		argv[n++] = "-I";
		argv[n++] = (char *)(ri ? ri : src);
	}
	argv[n++] = (char *)c->pos;
	argv[n] = NULL;
	return run_argv(argv, c->out, NULL);
}

static int cmd_traceroute(struct ctx *c)
{
	char *argv[16];
	int n = 0;
	const char *ri = inst_dev(c, opt(c, "routing-instance"));

	if (!c->pos) {
		fprintf(c->out, "error: missing host\n");
		return -1;
	}
	argv[n++] = (opt(c, "inet6") || addr_family(c->pos) == 6) ? "traceroute6" : "traceroute";
	argv[n++] = "-n";
	if (opt(c, "ttl")) {
		argv[n++] = "-m";
		argv[n++] = (char *)opt(c, "ttl");
	}
	if (opt(c, "source")) {
		argv[n++] = "-s";
		argv[n++] = (char *)opt(c, "source");
	}
	if (ri) {
		argv[n++] = "-i";
		argv[n++] = (char *)ri;
	}
	argv[n++] = (char *)c->pos;
	argv[n] = NULL;
	return run_argv(argv, c->out, NULL);
}

static int cmd_shell(struct ctx *c)
{
	char host[65] = "", *ps1;
	char *argv[] = { "/bin/sh", NULL };

	gethostname(host, sizeof(host) - 1);
	ps1 = xasprintf("PS1=root@%s:\\w # ", host);
	putenv(ps1);
	(void)c;
	return run_argv(argv, stdout, NULL);
}

static int cmd_file_list(struct ctx *c)
{
	char *argv[] = { "ls", "-l", "--color=never", (char *)(c->pos ? c->pos : config_dir()), NULL };

	return run_argv(argv, c->out, NULL);
}

static int cmd_file_show(struct ctx *c)
{
	char *s;

	if (!c->pos) {
		fprintf(c->out, "error: missing file name\n");
		return -1;
	}
	s = read_file(c->pos);
	if (!s) {
		fprintf(c->out, "error: could not read %s\n", c->pos);
		return -1;
	}
	fputs(s, c->out);
	free(s);
	return 0;
}

static int cmd_show_config(struct ctx *c)
{
	return show_configuration(c->out, c->active, &c->rest);
}

static int cmd_exit(struct ctx *c)
{
	(void)c;
	return -100;
}

static int cmd_configure(struct ctx *c)
{
	(void)c;
	return -101;
}

/* ------------------------------------------------------------------- table */

static const struct opt o_ifs[] = {
	{ "terse", "Display terse output", NULL },
	{ "brief", "Display brief output", NULL },
	{ "detail", "Display detailed output", NULL },
	{ "extensive", "Display extensive output (with hardware counters)", NULL },
	{ "descriptions", "Display interface description strings", NULL },
	{ NULL, NULL, NULL }
};
static const struct opt o_route[] = {
	{ "table", "Name of routing table", "<table-name>" },
	{ "exact", "Show exactly matching routes", NULL },
	{ NULL, NULL, NULL }
};
static const struct opt o_arp[] = {
	{ "no-resolve", "Don't attempt to print addresses symbolically", NULL },
	{ "interface", "Name of interface", "<interface-name>" },
	{ NULL, NULL, NULL }
};
static const struct opt o_clear[] = {
	{ "hostname", "Clear the entry for this address", "<address>" },
	{ "interface", "Name of interface", "<interface-name>" },
	{ NULL, NULL, NULL }
};
static const struct opt o_ping[] = {
	{ "count", "Number of ping requests to send", "<count>" },
	{ "size", "Size of request packets", "<bytes>" },
	{ "interval", "Delay between ping requests (seconds)", "<seconds>" },
	{ "rapid", "Send requests rapidly (default count of 5)", NULL },
	{ "routing-instance", "Routing instance for ping attempt", "<routing-instance>" },
	{ "source", "Source address of echo request", "<source>" },
	{ "ttl", "IP time-to-live value", "<ttl>" },
	{ "wait", "Delay after sending last packet (seconds)", "<seconds>" },
	{ "inet", "Force ping to IPv4 destination", NULL },
	{ "inet6", "Force ping to IPv6 destination", NULL },
	{ NULL, NULL, NULL }
};
static const struct opt o_trace[] = {
	{ "routing-instance", "Name of routing instance for traceroute attempt", "<routing-instance>" },
	{ "source", "Source address to use in outgoing traceroute packets", "<source>" },
	{ "ttl", "Maximum time-to-live value", "<ttl>" },
	{ "inet", "Force traceroute to IPv4 destination", NULL },
	{ "inet6", "Force traceroute to IPv6 destination", NULL },
	{ NULL, NULL, NULL }
};
static const struct opt o_conf[] = {
	{ "private", "Work in private database (always private here)", NULL },
	{ "exclusive", "Obtain exclusive lock (always private here)", NULL },
	{ NULL, NULL, NULL }
};

static const struct opcmd cmds[] = {
	{ "clear", "Clear information in the system", NULL, 0, NULL, NULL },
	{ "clear arp", "Clear address resolution information", NULL, 0, o_clear, cmd_clear_arp4 },
	{ "clear ipv6", "Clear IP version 6 information", NULL, 0, NULL, NULL },
	{ "clear ipv6 neighbors", "Clear IPv6 neighbor cache", NULL, 0, o_clear, cmd_clear_nd },
	{ "configure", "Manipulate software configuration information", NULL, 0, o_conf, cmd_configure },
	{ "exit", "Exit the management session", NULL, 0, NULL, cmd_exit },
	{ "file", "Perform file operations", NULL, 0, NULL, NULL },
	{ "file list", "List file information", "<path>", P_PATH, NULL, cmd_file_list },
	{ "file show", "Show file contents", "<filename>", P_PATH, NULL, cmd_file_show },
	{ "ping", "Ping remote target", "<host>", P_HOST, o_ping, cmd_ping },
	{ "quit", "Exit the management session", NULL, 0, NULL, cmd_exit },
	{ "request", "Make system-level requests", NULL, 0, NULL, NULL },
	{ "request pfe", "Packet Forwarding Engine requests", NULL, 0, NULL, NULL },
	{ "request pfe reload", "Leave abort mode: reload the hardware tables from the kernel", NULL, 0, NULL, cmd_pfe_reload },
	{ "request system", "System requests", NULL, 0, NULL, NULL },
	{ "request system boot-loader", "Boot loader (OpenSBI + U-Boot, BOOT:/boot.bin)", NULL, 0, NULL, NULL },
	{ "request system boot-loader install", "Install a boot.bin", "<file>", P_PATH, NULL, cmd_bootloader },
	{ "request system reboot", "Reboot the system", NULL, 0, NULL, cmd_reboot },
	{ "request system software", "System software (A/B image slots)", NULL, 0, NULL, NULL },
	{ "request system software add", "Install an ae350-router package into the spare slot", "<package>", P_PATH, NULL, cmd_sw_add },
	{ "request system software rollback", "Make the other slot active from the next start", NULL, 0, NULL, cmd_sw_rollback },
	{ "request system storage", "SD card storage", NULL, 0, NULL, NULL },
	{ "request system storage initialize", "Erase the SD card: create BOOT, CONFIG and VAR", NULL, 0, NULL, cmd_storage_init },
	{ "set", "Set CLI properties, date/time", NULL, 0, NULL, NULL },
	{ "set date", "Set system date and time", NULL, 0, NULL, NULL },
	{ "set date ntp", "Set system date and time using NTP servers", "<server>", P_HOST, NULL, cmd_set_date_ntp },
	{ "show", "Show system information", NULL, 0, NULL, NULL },
	{ "show arp", "Show system Address Resolution Protocol table entries", "<address>", P_DEST, o_arp, cmd_arp },
	{ "show chassis", "Show chassis information", NULL, 0, NULL, NULL },
	{ "show chassis hardware", "Show installed hardware components", NULL, 0, NULL, cmd_hardware },
	{ "show configuration", "Show current configuration", "<path>", P_REST, NULL, cmd_show_config },
	{ "show interfaces", "Show interface information", "<interface-name>", P_IFACE, o_ifs, cmd_show_interfaces },
	{ "show interfaces diagnostics", "Show interface diagnostics information", NULL, 0, NULL, NULL },
	{ "show interfaces diagnostics optics", "Show SFP+ transceiver optical diagnostics", "<interface-name>", P_IFACE, NULL, cmd_optics },
	{ "show ipv6", "Show IP version 6 information", NULL, 0, NULL, NULL },
	{ "show ipv6 neighbors", "Show IPv6 neighbor cache", "<address>", P_DEST, o_arp, cmd_nd },
	{ "show log", "Show contents of log files", NULL, 0, NULL, NULL },
	{ "show log messages", "Show kernel messages", NULL, 0, NULL, cmd_log },
	{ "show ntp", "Show Network Time Protocol information", NULL, 0, NULL, NULL },
	{ "show ntp associations", "Show NTP servers", NULL, 0, NULL, cmd_ntp_assoc },
	{ "show ntp status", "Show NTP synchronization state", NULL, 0, NULL, cmd_ntp_status },
	{ "show pfe", "Show Packet Forwarding Engine information", NULL, 0, NULL, NULL },
	{ "show pfe state", "Show hardware tables (VIFs, next hops, tunnels, routes)", NULL, 0, NULL, cmd_pfe_state },
	{ "show pfe statistics", "Show Packet Forwarding Engine statistics", NULL, 0, NULL, NULL },
	{ "show pfe statistics traffic", "Show punt and drop counters", NULL, 0, NULL, cmd_pfe_traffic },
	{ "show route", "Show routing table information", "<destination>", P_DEST, o_route, cmd_route },
	{ "show route forwarding-table", "Show forwarding table with hardware state", "<destination>", P_DEST, o_route, cmd_route_fwd },
	{ "show route instance", "Show routing instances", NULL, 0, NULL, cmd_route_instance },
	{ "show route summary", "Show route summary", NULL, 0, o_route, cmd_route_summary },
	{ "show system", "Show system information", NULL, 0, NULL, NULL },
	{ "show system commit", "Show pending commit and commit history", NULL, 0, NULL, cmd_commits },
	{ "show system memory", "Show system memory usage", NULL, 0, NULL, cmd_memory },
	{ "show system processes", "Show system process table", NULL, 0, NULL, cmd_processes },
	{ "show system software", "Show the installed system images (A/B slots)", NULL, 0, NULL, cmd_sw_show },
	{ "show system storage", "Show SD card partitions and file systems", NULL, 0, NULL, cmd_storage },
	{ "show system uptime", "Show time since system and processes started", NULL, 0, NULL, cmd_uptime },
	{ "show version", "Show software process revision levels", NULL, 0, NULL, cmd_version },
	{ "start", "Start shell", NULL, 0, NULL, NULL },
	{ "start shell", "Start a Linux shell (exit returns to the CLI)", NULL, 0, NULL, cmd_shell },
	{ "traceroute", "Trace route to remote host", "<host>", P_HOST, o_trace, cmd_traceroute },
	{ NULL, NULL, NULL, 0, NULL, NULL }
};

static int path_words(const char *path)
{
	int n = 1;

	for (; *path; path++)
		n += *path == ' ';
	return n;
}

static const char *path_word(const char *path, int i, char *buf, size_t n)
{
	while (i--) {
		path = strchr(path, ' ');
		if (!path)
			return NULL;
		path++;
	}
	snprintf(buf, n, "%.*s", (int)strcspn(path, " "), path);
	return buf;
}

/* Match words against the command tree. Returns the command reached and the words consumed. */
static const struct opcmd *match_cmd(const struct strv *w, int *used, char **err)
{
	const struct opcmd *cur = NULL;
	int depth = 0;
	char canon[8][32];

	for (; depth < w->n && depth < 8; depth++) {
		const struct opcmd *hit = NULL;
		int nhit = 0;

		for (const struct opcmd *k = cmds; k->path; k++) {
			char wb[32];
			bool prefix_ok = true;

			if (path_words(k->path) != depth + 1)
				continue;
			for (int i = 0; i < depth && prefix_ok; i++)
				prefix_ok = !strcmp(path_word(k->path, i, wb, sizeof(wb)), canon[i]);
			if (!prefix_ok)
				continue;
			path_word(k->path, depth, wb, sizeof(wb));
			if (!strcmp(wb, w->v[depth])) {
				hit = k;
				nhit = 1;
				break;
			}
			if (!strncmp(wb, w->v[depth], strlen(w->v[depth]))) {
				hit = k;
				nhit++;
			}
		}
		if (nhit > 1) {
			if (err)
				*err = xasprintf("'%s' is ambiguous", w->v[depth]);
			return NULL;
		}
		if (!hit)
			break;
		path_word(hit->path, depth, canon[depth], sizeof(canon[depth]));
		cur = hit;
	}
	*used = depth;
	return cur;
}

static void list_kids(const char *prefix_path, const char *partial, struct strv *c, struct strv *h)
{
	int depth = prefix_path ? path_words(prefix_path) : 0;

	for (const struct opcmd *k = cmds; k->path; k++) {
		char wb[32];

		if (path_words(k->path) != depth + 1)
			continue;
		if (prefix_path && (strncmp(k->path, prefix_path, strlen(prefix_path)) || k->path[strlen(prefix_path)] != ' '))
			continue;
		path_word(k->path, depth, wb, sizeof(wb));
		if (!strncmp(wb, partial, strlen(partial))) {
			sv_push(c, wb);
			sv_push(h, k->help);
		}
	}
}

void phys_names(struct strv *out)
{
	struct links l;

	links_load(&l);
	for (int i = 0; i < l.n; i++)
		if (!*l.v[i].kind && strcmp(l.v[i].name, "lo"))
			sv_push(out, l.v[i].name);
	links_free(&l);
}

void ifl_names(const struct node *conf, struct strv *out)
{
	struct links l;

	links_load(&l);
	for (int i = 0; i < l.n; i++) {
		char *ifl;

		if (hidden_link(&l.v[i]) || !strcmp(l.v[i].kind, "vrf"))
			continue;
		ifl = dev_to_ifl(conf, l.v[i].name);
		if (sv_find(out, ifl) < 0)
			sv_push(out, ifl);
		ifl[strcspn(ifl, ".")] = 0;
		if (sv_find(out, ifl) < 0)
			sv_push(out, ifl);
		free(ifl);
	}
	links_free(&l);
}

void op_complete(const struct strv *w, const char *partial, struct strv *c, struct strv *h, const struct node *active)
{
	int used;
	const struct opcmd *cmd = match_cmd(w, &used, NULL);
	bool has_pos = false;

	if (used < w->n && cmd && !cmd->fn)
		return;
	if (!cmd || (used == w->n && !cmd->fn) || (used == w->n && cmd->fn && used == path_words(cmd->path) && false)) {
		list_kids(cmd ? cmd->path : NULL, partial, c, h);
		return;
	}
	if (used == w->n)	/* subcommands of a runnable command (show route summary) */
		list_kids(cmd->path, partial, c, h);
	if (!cmd->fn)
		return;
	/* options and the positional argument */
	if (used < w->n) {
		const char *last = w->v[w->n - 1];

		for (const struct opt *o = cmd->opts; o && o->name; o++)
			if (!strcmp(o->name, last) && o->arg) {
				if (!strcmp(o->name, "routing-instance")) {
					for (struct node *k = active->kids; k; k = k->next)
						if (!strcmp(k->s->name, "routing-instances") && !strncmp(k->val, partial, strlen(partial))) {
							sv_push(c, k->val);
							sv_push(h, "");
						}
				} else if (!strcmp(o->name, "interface")) {
					struct strv names = { 0 };

					ifl_names(active, &names);
					for (int i = 0; i < names.n; i++)
						if (strchr(names.v[i], '.') && !strncmp(names.v[i], partial, strlen(partial))) {
							sv_push(c, names.v[i]);
							sv_push(h, "");
						}
					sv_free(&names);
				}
				if (!c->n) {
					sv_push(c, o->arg);
					sv_push(h, o->help);
				}
				return;
			}
		for (int i = used; i < w->n; i++) {
			bool is_opt = false;

			for (const struct opt *o = cmd->opts; o && o->name; o++)
				if (!strcmp(o->name, w->v[i])) {
					is_opt = true;
					i += o->arg != NULL;
				}
			if (!is_opt)
				has_pos = true;
		}
	}
	if (cmd->poskind == P_REST)
		return;
	for (const struct opt *o = cmd->opts; o && o->name; o++)
		if (!strncmp(o->name, partial, strlen(partial)) && sv_find(w, o->name) < 0) {
			sv_push(c, o->name);
			sv_push(h, o->help);
		}
	if (cmd->pos && !has_pos) {
		if (cmd->poskind == P_IFACE) {
			struct strv names = { 0 };

			ifl_names(active, &names);
			for (int i = 0; i < names.n; i++)
				if (!strncmp(names.v[i], partial, strlen(partial))) {
					sv_push(c, names.v[i]);
					sv_push(h, "");
				}
			sv_free(&names);
		} else if (!*partial) {
			sv_push(c, cmd->pos);
			sv_push(h, "");
		}
	}
	if (!*partial && used == w->n && cmd->fn) {
		sv_push(c, "|");
		sv_push(h, "Pipe through a command");
	}
}

int op_dispatch(struct strv *w, FILE *out, struct node *active, bool in_config)
{
	int used, rc;
	char *err = NULL;
	const struct opcmd *cmd = match_cmd(w, &used, &err);
	struct ctx c = { .out = out, .active = active };

	(void)in_config;
	if (!cmd || !cmd->fn) {
		if (err)
			fprintf(out, "error: %s\n", err);
		else if (cmd)
			fprintf(out, "error: incomplete command: '%s'\n", cmd->path);
		else
			fprintf(out, "error: unknown command: '%s'\n", w->n ? w->v[0] : "");
		free(err);
		return -1;
	}
	for (int i = used; i < w->n; i++) {
		const struct opt *hit = NULL;
		int nhit = 0;

		if (cmd->poskind == P_REST) {
			sv_push(&c.rest, w->v[i]);
			continue;
		}
		for (const struct opt *o = cmd->opts; o && o->name; o++) {
			if (!strcmp(o->name, w->v[i])) {
				hit = o;
				nhit = 1;
				break;
			}
			if (!strncmp(o->name, w->v[i], strlen(w->v[i]))) {
				hit = o;
				nhit++;
			}
		}
		if (nhit == 1 && !(cmd->pos && !c.pos && nhit && strcmp(hit->name, w->v[i]) && cmd->poskind == P_IFACE &&
				    strchr(w->v[i], '.'))) {
			sv_push(&c.on, hit->name);
			if (hit->arg) {
				if (i + 1 >= w->n) {
					fprintf(out, "error: missing argument for '%s'\n", hit->name);
					goto fail;
				}
				sv_push(&c.ov, w->v[++i]);
			} else {
				sv_push(&c.ov, "");
			}
		} else if (cmd->pos && !c.pos) {
			c.pos = w->v[i];
		} else {
			fprintf(out, "error: syntax error: '%s'\n", w->v[i]);
			goto fail;
		}
	}
	rc = cmd->fn(&c);
	sv_free(&c.on);
	sv_free(&c.ov);
	sv_free(&c.rest);
	return rc;
fail:
	sv_free(&c.on);
	sv_free(&c.ov);
	sv_free(&c.rest);
	return -1;
}
