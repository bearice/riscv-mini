/* Junos-style CLI: rtnetlink dumps of links, addresses, routes and neighbours. */
#include "nl.h"

#include <arpa/inet.h>
#include <linux/if_link.h>
#include <linux/neighbour.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

typedef void (*nl_cb)(struct nlmsghdr *h, void *arg);

static int nl_dump(int type, int family, nl_cb cb, void *arg)
{
	struct {
		struct nlmsghdr h;
		union {
			struct ifinfomsg i;
			struct rtmsg r;
			struct ndmsg n;
			struct ifaddrmsg a;
		} u;
	} req;
	struct sockaddr_nl sa = { .nl_family = AF_NETLINK };
	int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_ROUTE);
	static char buf[32768];
	bool done = false;

	if (fd < 0)
		return -1;
	memset(&req, 0, sizeof(req));
	/* the family header the kernel parses for this dump, no trailing bytes */
	req.h.nlmsg_len = NLMSG_LENGTH(type == RTM_GETLINK ? sizeof(struct ifinfomsg) :
				       type == RTM_GETADDR ? sizeof(struct ifaddrmsg) :
				       type == RTM_GETNEIGH ? sizeof(struct ndmsg) : sizeof(struct rtmsg));
	req.h.nlmsg_type = type;
	req.h.nlmsg_flags = NLM_F_REQUEST | NLM_F_DUMP;
	req.h.nlmsg_seq = 1;
	req.u.r.rtm_family = family;	/* first byte of every header is the family */
	if (sendto(fd, &req, req.h.nlmsg_len, 0, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
		close(fd);
		return -1;
	}
	while (!done) {
		ssize_t n = recv(fd, buf, sizeof(buf), 0);
		struct nlmsghdr *h;

		if (n <= 0)
			break;
		for (h = (struct nlmsghdr *)buf; NLMSG_OK(h, (size_t)n); h = NLMSG_NEXT(h, n)) {
			if (h->nlmsg_type == NLMSG_DONE || h->nlmsg_type == NLMSG_ERROR) {
				done = true;
				break;
			}
			cb(h, arg);
		}
	}
	close(fd);
	return 0;
}

static void parse_attrs(struct rtattr **tb, int max, struct rtattr *rta, int len)
{
	memset(tb, 0, sizeof(*tb) * (max + 1));
	for (; RTA_OK(rta, len); rta = RTA_NEXT(rta, len))
		if (rta->rta_type <= max)
			tb[rta->rta_type] = rta;
}

/* ----------------------------------------------------------------- links */

static void link_cb(struct nlmsghdr *h, void *arg)
{
	struct links *l = arg;
	struct ifinfomsg *ifi = NLMSG_DATA(h);
	struct rtattr *tb[IFLA_MAX + 1];
	struct link *k;

	if (h->nlmsg_type != RTM_NEWLINK)
		return;
	parse_attrs(tb, IFLA_MAX, IFLA_RTA(ifi), IFLA_PAYLOAD(h));
	if (!tb[IFLA_IFNAME])
		return;
	if (l->n == l->cap) {
		l->cap = l->cap ? 2 * l->cap : 16;
		l->v = realloc(l->v, l->cap * sizeof(*l->v));
	}
	k = &l->v[l->n++];
	memset(k, 0, sizeof(*k));
	k->index = ifi->ifi_index;
	k->flags = ifi->ifi_flags;
	k->type = ifi->ifi_type;
	snprintf(k->name, sizeof(k->name), "%s", (char *)RTA_DATA(tb[IFLA_IFNAME]));
	if (tb[IFLA_MTU])
		k->mtu = *(unsigned *)RTA_DATA(tb[IFLA_MTU]);
	if (tb[IFLA_OPERSTATE])
		k->oper = *(unsigned char *)RTA_DATA(tb[IFLA_OPERSTATE]);
	if (tb[IFLA_MASTER])
		k->master = *(int *)RTA_DATA(tb[IFLA_MASTER]);
	if (tb[IFLA_LINK])
		k->link = *(int *)RTA_DATA(tb[IFLA_LINK]);
	if (tb[IFLA_ADDRESS] && RTA_PAYLOAD(tb[IFLA_ADDRESS]) == 6) {
		memcpy(k->mac, RTA_DATA(tb[IFLA_ADDRESS]), 6);
		k->has_mac = true;
	}
	if (tb[IFLA_PERM_ADDRESS] && RTA_PAYLOAD(tb[IFLA_PERM_ADDRESS]) == 6) {
		memcpy(k->perm, RTA_DATA(tb[IFLA_PERM_ADDRESS]), 6);
		k->has_perm = true;
	}
	if (tb[IFLA_IFALIAS])
		snprintf(k->alias, sizeof(k->alias), "%.*s", (int)RTA_PAYLOAD(tb[IFLA_IFALIAS]),
			 (char *)RTA_DATA(tb[IFLA_IFALIAS]));
	if (tb[IFLA_STATS64] && RTA_PAYLOAD(tb[IFLA_STATS64]) >= sizeof(struct rtnl_link_stats64))
		memcpy(&k->st, RTA_DATA(tb[IFLA_STATS64]), sizeof(k->st));
	if (tb[IFLA_LINKINFO]) {
		struct rtattr *li[IFLA_INFO_MAX + 1];

		parse_attrs(li, IFLA_INFO_MAX, RTA_DATA(tb[IFLA_LINKINFO]), RTA_PAYLOAD(tb[IFLA_LINKINFO]));
		if (li[IFLA_INFO_KIND])
			snprintf(k->kind, sizeof(k->kind), "%s", (char *)RTA_DATA(li[IFLA_INFO_KIND]));
		if (li[IFLA_INFO_DATA] && !strcmp(k->kind, "vlan")) {
			struct rtattr *vd[IFLA_VLAN_MAX + 1];

			parse_attrs(vd, IFLA_VLAN_MAX, RTA_DATA(li[IFLA_INFO_DATA]), RTA_PAYLOAD(li[IFLA_INFO_DATA]));
			if (vd[IFLA_VLAN_ID])
				k->vlan = *(unsigned short *)RTA_DATA(vd[IFLA_VLAN_ID]);
		}
		if (li[IFLA_INFO_DATA] && !strcmp(k->kind, "vrf")) {
			struct rtattr *vd[IFLA_VRF_MAX + 1];

			parse_attrs(vd, IFLA_VRF_MAX, RTA_DATA(li[IFLA_INFO_DATA]), RTA_PAYLOAD(li[IFLA_INFO_DATA]));
			if (vd[IFLA_VRF_TABLE])
				k->vrf_table = *(unsigned *)RTA_DATA(vd[IFLA_VRF_TABLE]);
		}
	}
}

static void addr_cb(struct nlmsghdr *h, void *arg)
{
	struct links *l = arg;
	struct ifaddrmsg *ifa = NLMSG_DATA(h);
	struct rtattr *tb[IFA_MAX + 1];
	struct link *k = link_by_index(l, ifa->ifa_index);
	struct rtattr *a;
	struct addr *x;

	if (h->nlmsg_type != RTM_NEWADDR || !k)
		return;
	parse_attrs(tb, IFA_MAX, IFA_RTA(ifa), IFA_PAYLOAD(h));
	a = tb[IFA_LOCAL] ? tb[IFA_LOCAL] : tb[IFA_ADDRESS];
	if (!a || k->naddr >= MAX_ADDRS)
		return;
	x = &k->addr[k->naddr++];
	x->fam = ifa->ifa_family;
	x->plen = ifa->ifa_prefixlen;
	memcpy(x->a, RTA_DATA(a), ifa->ifa_family == AF_INET ? 4 : 16);
	if (tb[IFA_BROADCAST])
		memcpy(x->brd, RTA_DATA(tb[IFA_BROADCAST]), 4);
	x->has_brd = tb[IFA_BROADCAST] != NULL;
}

void links_load(struct links *l)
{
	memset(l, 0, sizeof(*l));
	nl_dump(RTM_GETLINK, AF_UNSPEC, link_cb, l);
	nl_dump(RTM_GETADDR, AF_UNSPEC, addr_cb, l);
}

void links_free(struct links *l)
{
	free(l->v);
	memset(l, 0, sizeof(*l));
}

struct link *link_by_index(const struct links *l, int index)
{
	for (int i = 0; i < l->n; i++)
		if (l->v[i].index == index)
			return &l->v[i];
	return NULL;
}

struct link *link_by_name(const struct links *l, const char *name)
{
	for (int i = 0; i < l->n; i++)
		if (!strcmp(l->v[i].name, name))
			return &l->v[i];
	return NULL;
}

/* ---------------------------------------------------------------- routes */

static void route_cb(struct nlmsghdr *h, void *arg)
{
	struct routes *r = arg;
	struct rtmsg *rtm = NLMSG_DATA(h);
	struct rtattr *tb[RTA_MAX + 1];
	struct route *x;
	int alen = rtm->rtm_family == AF_INET ? 4 : 16;

	if (h->nlmsg_type != RTM_NEWROUTE || (rtm->rtm_family != AF_INET && rtm->rtm_family != AF_INET6))
		return;
	parse_attrs(tb, RTA_MAX, RTM_RTA(rtm), RTM_PAYLOAD(h));
	if (r->n == r->cap) {
		r->cap = r->cap ? 2 * r->cap : 64;
		r->v = realloc(r->v, r->cap * sizeof(*r->v));
	}
	x = &r->v[r->n++];
	memset(x, 0, sizeof(*x));
	x->fam = rtm->rtm_family;
	x->plen = rtm->rtm_dst_len;
	x->type = rtm->rtm_type;
	x->proto = rtm->rtm_protocol;
	x->scope = rtm->rtm_scope;
	x->flags = rtm->rtm_flags;
	x->table = tb[RTA_TABLE] ? *(unsigned *)RTA_DATA(tb[RTA_TABLE]) : rtm->rtm_table;
	if (tb[RTA_DST])
		memcpy(x->dst, RTA_DATA(tb[RTA_DST]), alen);
	if (tb[RTA_PRIORITY])
		x->metric = *(unsigned *)RTA_DATA(tb[RTA_PRIORITY]);
	if (tb[RTA_OIF] || tb[RTA_GATEWAY]) {
		x->nh[0].oif = tb[RTA_OIF] ? *(int *)RTA_DATA(tb[RTA_OIF]) : 0;
		if (tb[RTA_GATEWAY]) {
			memcpy(x->nh[0].gw, RTA_DATA(tb[RTA_GATEWAY]), alen);
			x->nh[0].has_gw = true;
		}
		x->nh[0].flags = rtm->rtm_flags;
		x->nnh = 1;
	}
	if (tb[RTA_MULTIPATH]) {
		struct rtnexthop *nh = RTA_DATA(tb[RTA_MULTIPATH]);
		int len = RTA_PAYLOAD(tb[RTA_MULTIPATH]);

		x->nnh = 0;
		while (len >= (int)sizeof(*nh) && nh->rtnh_len <= len && x->nnh < MAX_NH) {
			struct rtattr *nt[RTA_MAX + 1];
			struct rnh *n = &x->nh[x->nnh++];

			n->oif = nh->rtnh_ifindex;
			n->flags = nh->rtnh_flags;
			parse_attrs(nt, RTA_MAX, RTNH_DATA(nh), nh->rtnh_len - sizeof(*nh));
			if (nt[RTA_GATEWAY]) {
				memcpy(n->gw, RTA_DATA(nt[RTA_GATEWAY]), alen);
				n->has_gw = true;
			}
			len -= RTNH_ALIGN(nh->rtnh_len);
			nh = RTNH_NEXT(nh);
		}
	}
}

void routes_load(struct routes *r)
{
	memset(r, 0, sizeof(*r));
	nl_dump(RTM_GETROUTE, AF_INET, route_cb, r);
	nl_dump(RTM_GETROUTE, AF_INET6, route_cb, r);
}

void routes_free(struct routes *r)
{
	free(r->v);
	memset(r, 0, sizeof(*r));
}

/* ------------------------------------------------------------- neighbours */

static void neigh_cb(struct nlmsghdr *h, void *arg)
{
	struct neighs *s = arg;
	struct ndmsg *nd = NLMSG_DATA(h);
	struct rtattr *tb[NDA_MAX + 1];
	struct neigh *x;

	if (h->nlmsg_type != RTM_NEWNEIGH || (nd->ndm_family != AF_INET && nd->ndm_family != AF_INET6))
		return;
	parse_attrs(tb, NDA_MAX, (struct rtattr *)((char *)nd + NLMSG_ALIGN(sizeof(*nd))),
		    h->nlmsg_len - NLMSG_LENGTH(sizeof(*nd)));
	if (!tb[NDA_DST])
		return;
	if (s->n == s->cap) {
		s->cap = s->cap ? 2 * s->cap : 32;
		s->v = realloc(s->v, s->cap * sizeof(*s->v));
	}
	x = &s->v[s->n++];
	memset(x, 0, sizeof(*x));
	x->fam = nd->ndm_family;
	x->ifindex = nd->ndm_ifindex;
	x->state = nd->ndm_state;
	x->flags = nd->ndm_flags;
	memcpy(x->dst, RTA_DATA(tb[NDA_DST]), nd->ndm_family == AF_INET ? 4 : 16);
	if (tb[NDA_LLADDR] && RTA_PAYLOAD(tb[NDA_LLADDR]) == 6) {
		memcpy(x->mac, RTA_DATA(tb[NDA_LLADDR]), 6);
		x->has_mac = true;
	}
	if (tb[NDA_CACHEINFO]) {
		struct nda_cacheinfo *ci = RTA_DATA(tb[NDA_CACHEINFO]);

		x->updated = ci->ndm_updated / 100;	/* centiseconds */
	}
}

void neighs_load(struct neighs *s, int fam)
{
	memset(s, 0, sizeof(*s));
	nl_dump(RTM_GETNEIGH, fam, neigh_cb, s);
}

void neighs_free(struct neighs *s)
{
	free(s->v);
	memset(s, 0, sizeof(*s));
}

char *fmt_addr(int fam, const unsigned char *a, char *buf, size_t n)
{
	inet_ntop(fam, a, buf, n);
	return buf;
}
