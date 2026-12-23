/* Junos-style CLI: rtnetlink snapshots. */
#ifndef AE350_CLI_NL_H
#define AE350_CLI_NL_H

#include <linux/if_link.h>
#include <stdbool.h>
#include <stddef.h>

#define MAX_ADDRS 16
#define MAX_NH 8

struct addr {
	int fam, plen;
	unsigned char a[16], brd[4];
	bool has_brd;
};

struct link {
	int index, master, link;
	unsigned flags, mtu, vrf_table, type;
	unsigned char oper;
	unsigned short vlan;
	char name[24], kind[16], alias[128];
	unsigned char mac[6], perm[6];
	bool has_mac, has_perm;
	struct rtnl_link_stats64 st;
	struct addr addr[MAX_ADDRS];
	int naddr;
};

struct links { struct link *v; int n, cap; };

struct rnh {
	int oif;
	unsigned flags;
	unsigned char gw[16];
	bool has_gw;
};

struct route {
	int fam, plen;
	unsigned char dst[16];
	unsigned char type, proto, scope;
	unsigned flags, table, metric;
	struct rnh nh[MAX_NH];
	int nnh;
};

struct routes { struct route *v; int n, cap; };

struct neigh {
	int fam, ifindex;
	unsigned state, flags, updated;
	unsigned char dst[16], mac[6];
	bool has_mac;
};

struct neighs { struct neigh *v; int n, cap; };

void links_load(struct links *l);
void links_free(struct links *l);
struct link *link_by_index(const struct links *l, int index);
struct link *link_by_name(const struct links *l, const char *name);
void routes_load(struct routes *r);
void routes_free(struct routes *r);
void neighs_load(struct neighs *s, int fam);
void neighs_free(struct neighs *s);
char *fmt_addr(int fam, const unsigned char *a, char *buf, size_t n);

#endif
