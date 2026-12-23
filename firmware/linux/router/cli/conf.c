/* Junos-style CLI: configuration schema, tree, display, compare, load. */
#include "cli.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <stdlib.h>
#include <string.h>

/* ------------------------------------------------------------------ schema */

static const char *const inst_types[] = { "virtual-router", "vrf", NULL };

#define END { NULL, 0, 0, NULL, NULL, NULL, 0, 0, 0 }

static const struct schema s_route[] = {
	{ "next-hop", S_LIST, V_NH, "Next hop to destination (address or logical interface)", NULL, NULL, 0, 0, SF_LEAFLIST },
	{ "discard", S_FLAG, V_NONE, "Drop packets to destination; send no ICMP unreachables", NULL, NULL, 0, 0, 0 },
	{ "reject", S_FLAG, V_NONE, "Drop packets to destination; send ICMP unreachables", NULL, NULL, 0, 0, 0 },
	{ "preference", S_LEAF, V_UINT, "Preference value (route metric)", NULL, NULL, 0, 4294967295LL, 0 },
	END
};
static const struct schema s_static[] = {
	{ "route", S_LIST, V_PFX, "Static route", s_route, NULL, 0, 0, 0 },
	END
};
static const struct schema s_rib[] = {
	{ "static", S_CONT, V_NONE, "Static routes", s_static, NULL, 0, 0, 0 },
	END
};
static const struct schema s_ro[] = {
	{ "static", S_CONT, V_NONE, "Static routes", s_static, NULL, 0, 0, 0 },
	{ "rib", S_LIST, V_RIB, "Routing table options (inet6.0)", s_rib, NULL, 0, 0, 0 },
	END
};
static const struct schema s_inet[] = {
	{ "address", S_LIST, V_PFX4, "Interface address/destination prefix", NULL, NULL, 0, 0, 0 },
	{ "mtu", S_LEAF, V_UINT, "Protocol family maximum transmission unit", NULL, NULL, 68, 9000, 0 },
	END
};
static const struct schema s_inet6[] = {
	{ "address", S_LIST, V_PFX6, "Interface address or destination prefix", NULL, NULL, 0, 0, 0 },
	END
};
static const struct schema s_family[] = {
	{ "inet", S_CONT, V_NONE, "IPv4 parameters", s_inet, NULL, 0, 0, SF_PRESENCE },
	{ "inet6", S_CONT, V_NONE, "IPv6 protocol parameters", s_inet6, NULL, 0, 0, SF_PRESENCE },
	END
};
static const struct schema s_tun_ri[] = {
	{ "destination", S_LEAF, V_INST, "Routing instance in which the tunnel destination is reached", NULL, NULL, 0, 0, 0 },
	END
};
static const struct schema s_tunnel[] = {
	{ "source", S_LEAF, V_ADDR, "Tunnel source address", NULL, NULL, 0, 0, 0 },
	{ "destination", S_LEAF, V_ADDR, "Tunnel remote destination", NULL, NULL, 0, 0, 0 },
	{ "key", S_LEAF, V_UINT, "GRE key (gr interfaces only)", NULL, NULL, 0, 4294967295LL, 0 },
	{ "ttl", S_LEAF, V_UINT, "Time to live (default 64)", NULL, NULL, 1, 254, 0 },
	{ "routing-instance", S_CONT, V_NONE, "Routing instance of the tunnel underlay", s_tun_ri, NULL, 0, 0, 0 },
	END
};
static const struct schema s_unit[] = {
	{ "description", S_LEAF, V_STR, "Text description of interface", NULL, NULL, 0, 0, 0 },
	{ "disable", S_FLAG, V_NONE, "Disable this logical interface", NULL, NULL, 0, 0, 0 },
	{ "vlan-id", S_LEAF, V_UINT, "Virtual LAN identifier value for 802.1q VLAN tags", NULL, NULL, 1, 4094, 0 },
	{ "tunnel", S_CONT, V_NONE, "Tunnel parameters (gr and ip interfaces)", s_tunnel, NULL, 0, 0, SF_PRESENCE },
	{ "family", S_CONT, V_NONE, "Protocol family", s_family, NULL, 0, 0, 0 },
	END
};
static const struct schema s_ifd[] = {
	{ "description", S_LEAF, V_STR, "Text description of interface", NULL, NULL, 0, 0, 0 },
	{ "disable", S_FLAG, V_NONE, "Disable this interface", NULL, NULL, 0, 0, 0 },
	{ "mtu", S_LEAF, V_UINT, "Maximum transmission unit packet size (media MTU, with the 14-byte Ethernet header)", NULL, NULL, 256, 9216, 0 },
	{ "vlan-tagging", S_FLAG, V_NONE, "802.1q VLAN tagging support", NULL, NULL, 0, 0, 0 },
	{ "native-vlan-id", S_LEAF, V_UINT, "Untagged frames belong to the unit with this vlan-id", NULL, NULL, 1, 4094, 0 },
	{ "unit", S_LIST, V_UINT, "Logical interface", s_unit, NULL, 0, 16384, 0 },
	END
};
static const struct schema s_ri[] = {
	{ "description", S_LEAF, V_STR, "Text description of routing instance", NULL, NULL, 0, 0, 0 },
	{ "instance-type", S_LEAF, V_ENUM, "Type of routing instance", NULL, inst_types, 0, 0, 0 },
	{ "interface", S_LIST, V_IFL, "Interface name for this routing instance", NULL, NULL, 0, 0, 0 },
	{ "routing-options", S_CONT, V_NONE, "Protocol-independent routing option configuration", s_ro, NULL, 0, 0, 0 },
	END
};
static const char *const root_login[] = { "allow", "deny", "deny-password", NULL };

static const struct schema s_rootauth[] = {
	{ "encrypted-password", S_LEAF, V_STR, "Crypted password string", NULL, NULL, 0, 0, 0 },
	{ "plain-text-password", S_FLAG, V_NONE, "Prompt for plain text password (stored encrypted)", NULL, NULL, 0, 0, 0 },
	{ "ssh-ecdsa", S_LIST, V_STR, "Secure shell (ssh) ECDSA public key string", NULL, NULL, 0, 0, 0 },
	{ "ssh-ed25519", S_LIST, V_STR, "Secure shell (ssh) Ed25519 public key string", NULL, NULL, 0, 0, 0 },
	{ "ssh-rsa", S_LIST, V_STR, "Secure shell (ssh) RSA public key string", NULL, NULL, 0, 0, 0 },
	END
};
static const struct schema s_ssh[] = {
	{ "port", S_LEAF, V_UINT, "Port number to accept incoming connections (default 22)", NULL, NULL, 1, 65535, 0 },
	{ "root-login", S_LEAF, V_ENUM, "Configure root access via SSH (default allow)", NULL, root_login, 0, 0, 0 },
	END
};
static const struct schema s_services[] = {
	{ "ssh", S_CONT, V_NONE, "Allow ssh access", s_ssh, NULL, 0, 0, SF_PRESENCE },
	END
};
static const struct schema s_ntp[] = {
	{ "server", S_LIST, V_STR, "Configure NTP server (address or host name; none: use DHCP's)", NULL, NULL, 0, 0, 0 },
	END
};
static const struct schema s_system[] = {
	{ "host-name", S_LEAF, V_STR, "Hostname for this router", NULL, NULL, 0, 0, 0 },
	{ "domain-name", S_LEAF, V_STR, "Domain name for this router", NULL, NULL, 0, 0, 0 },
	{ "name-server", S_LIST, V_ADDR, "DNS name servers", NULL, NULL, 0, 0, 0 },
	{ "root-authentication", S_CONT, V_NONE, "Authentication methods for the root user", s_rootauth, NULL, 0, 0, 0 },
	{ "services", S_CONT, V_NONE, "System services", s_services, NULL, 0, 0, 0 },
	{ "ntp", S_CONT, V_NONE, "Network Time Protocol services", s_ntp, NULL, 0, 0, SF_PRESENCE },
	END
};
static const struct schema s_root[] = {
	{ "system", S_CONT, V_NONE, "System parameters", s_system, NULL, 0, 0, 0 },
	{ "interfaces", S_LIST, V_IFD, "Interface configuration", s_ifd, NULL, 0, 0, SF_BARE },
	{ "routing-options", S_CONT, V_NONE, "Protocol-independent routing option configuration", s_ro, NULL, 0, 0, 0 },
	{ "routing-instances", S_LIST, V_INST, "Routing instance configuration", s_ri, NULL, 0, 0, SF_BARE },
	END
};
const struct schema schema_root = { "", S_CONT, V_NONE, "", s_root, NULL, 0, 0, SF_PRESENCE };

const struct schema *schema_kid(const struct schema *s, const char *tok, bool *ambiguous)
{
	const struct schema *hit = NULL;
	size_t len = strlen(tok);
	int n = 0;

	if (ambiguous)
		*ambiguous = false;
	if (!s->kids || !len)
		return NULL;
	for (const struct schema *k = s->kids; k->name; k++) {
		if (!strcmp(k->name, tok))
			return k;
		if (!strncmp(k->name, tok, len)) {
			hit = k;
			n++;
		}
	}
	if (n > 1) {
		if (ambiguous)
			*ambiguous = true;
		return NULL;
	}
	return hit;
}

static bool name_ok(const char *v, size_t max, bool dash)
{
	size_t n = strlen(v);

	if (!n || n > max || !isalpha((unsigned char)v[0]))
		return false;
	for (; *v; v++)
		if (!isalnum((unsigned char)*v) && *v != '_' && !(dash && *v == '-'))
			return false;
	return true;
}

static bool ifd_ok(const char *v)
{
	size_t n = strlen(v), i = 0;

	if (n > 10)
		return false;
	while (i < n && islower((unsigned char)v[i]))
		i++;
	if (!i || i == n)
		return false;
	while (i < n && isdigit((unsigned char)v[i]))
		i++;
	return i == n;
}

static bool ifl_ok(const char *v)
{
	char buf[32];
	const char *dot = strchr(v, '.');

	if (!dot || (size_t)(dot - v) >= sizeof(buf))
		return false;
	memcpy(buf, v, dot - v);
	buf[dot - v] = 0;
	return ifd_ok(buf) && parse_uint(dot + 1, 0, 16384, NULL);
}

static bool rib_ok(const char *v)
{
	size_t n = strlen(v);
	const char *suffix = NULL;

	if (n >= 6 && !strcmp(v + n - 6, "inet.0"))
		suffix = v + n - 6;
	else if (n >= 7 && !strcmp(v + n - 7, "inet6.0"))
		suffix = v + n - 7;
	if (!suffix)
		return false;
	if (suffix == v)
		return true;
	if (suffix[-1] != '.')
		return false;
	{
		char inst[32];
		size_t l = suffix - 1 - v;

		if (l >= sizeof(inst))
			return false;
		memcpy(inst, v, l);
		inst[l] = 0;
		return name_ok(inst, 15, true);
	}
}

bool value_valid(const struct schema *s, const char *v, char **err)
{
	bool ok = true;
	const char *what = "value";

	switch (s->v) {
	case V_STR:
		ok = strlen(v) < 256 && !strchr(v, '\n');
		break;
	case V_UINT:
		ok = parse_uint(v, s->min, s->max, NULL);
		if (!ok && err) {
			*err = xasprintf("%s: value '%s' is not a number in range %lld..%lld", s->name, v, s->min, s->max);
			return false;
		}
		break;
	case V_IFD:
		ok = ifd_ok(v);
		what = "interface name";
		break;
	case V_IFL:
		ok = ifl_ok(v);
		what = "logical interface name (for example xe0.0)";
		break;
	case V_PFX4:
		ok = prefix_family(v) == 4;
		what = "IPv4 address/prefix-length";
		break;
	case V_PFX6:
		ok = prefix_family(v) == 6;
		what = "IPv6 address/prefix-length";
		break;
	case V_PFX:
		ok = prefix_family(v) != 0;
		what = "prefix (address/length)";
		break;
	case V_ADDR:
		ok = addr_family(v) != 0;
		what = "IP address";
		break;
	case V_ADDR4:
		ok = addr_family(v) == 4;
		what = "IPv4 address";
		break;
	case V_ADDR6:
		ok = addr_family(v) == 6;
		what = "IPv6 address";
		break;
	case V_NH:
		ok = addr_family(v) != 0 || ifl_ok(v);
		what = "next hop (IP address or logical interface)";
		break;
	case V_ENUM: {
		int n = 0;

		for (const char *const *e = s->enums; *e; e++)
			if (!strncmp(*e, v, strlen(v)))
				n++;
		ok = *v && n == 1;
		break;
	}
	case V_RIB:
		ok = rib_ok(v);
		what = "routing table name (inet6.0 or <instance>.inet6.0)";
		break;
	case V_INST:
		ok = name_ok(v, 15, true);
		what = "routing instance name (letter first, at most 15 characters)";
		break;
	default:
		break;
	}
	if (!ok && err)
		*err = xasprintf("%s: invalid %s: '%s'", s->name, what, v);
	return ok;
}

/* Canonical text: masked route prefixes, compressed IPv6, full enum names. */
static char *value_canon(const struct schema *s, const char *v)
{
	unsigned char a[16];
	char buf[INET6_ADDRSTRLEN + 8];
	int plen, fam;

	switch (s->v) {
	case V_PFX4:
	case V_PFX6:
	case V_PFX:
		fam = prefix_family(v);
		parse_prefix(v, fam, a, &plen);
		if (s->v == V_PFX) {	/* route destination: clear host bits */
			int bytes = fam == 4 ? 4 : 16;

			for (int i = 0; i < bytes; i++) {
				int keep = plen - 8 * i;

				a[i] &= keep >= 8 ? 0xff : keep <= 0 ? 0 : (unsigned char)(0xff << (8 - keep));
			}
		}
		inet_ntop(fam == 4 ? AF_INET : AF_INET6, a, buf, sizeof(buf));
		return xasprintf("%s/%d", buf, plen);
	case V_ADDR:
	case V_ADDR4:
	case V_ADDR6:
	case V_NH:
		fam = addr_family(v);
		if (!fam)
			break;
		inet_pton(fam == 4 ? AF_INET : AF_INET6, v, a);
		inet_ntop(fam == 4 ? AF_INET : AF_INET6, a, buf, sizeof(buf));
		return xstrdup(buf);
	case V_ENUM:
		for (const char *const *e = s->enums; *e; e++)
			if (!strncmp(*e, v, strlen(v)))
				return xstrdup(*e);
		break;
	case V_UINT:
		return xasprintf("%lld", strtoll(v, NULL, 10));
	default:
		break;
	}
	return xstrdup(v);
}

/* -------------------------------------------------------------------- tree */

struct node *conf_new(void)
{
	struct node *n = xcalloc(1, sizeof(*n));

	n->s = &schema_root;
	return n;
}

void conf_free(struct node *n)
{
	while (n && n->kids) {
		struct node *k = n->kids;

		n->kids = k->next;
		conf_free(k);
	}
	if (n) {
		free(n->val);
		free(n);
	}
}

static int kid_order(const struct node *parent, const struct node *a, const struct node *b)
{
	long ia = a->s - parent->s->kids, ib = b->s - parent->s->kids;

	if (ia != ib)
		return ia < ib ? -1 : 1;
	if (a->s->t == S_LIST)
		return natcmp(a->val, b->val);
	return 0;
}

static void insert_sorted(struct node *parent, struct node *n)
{
	struct node **pp = &parent->kids;

	while (*pp && kid_order(parent, *pp, n) <= 0)
		pp = &(*pp)->next;
	n->next = *pp;
	*pp = n;
	n->parent = parent;
}

static struct node *node_new(const struct schema *s, const char *val)
{
	struct node *n = xcalloc(1, sizeof(*n));

	n->s = s;
	n->val = val ? xstrdup(val) : NULL;
	return n;
}

struct node *conf_dup(const struct node *n)
{
	struct node *c = node_new(n->s, n->val), **tail = &c->kids;

	for (const struct node *k = n->kids; k; k = k->next) {
		*tail = conf_dup(k);
		(*tail)->parent = c;
		tail = &(*tail)->next;
	}
	return c;
}

bool conf_equal(const struct node *a, const struct node *b)
{
	char *x = conf_text(a), *y = conf_text(b);
	bool eq = !strcmp(x, y);

	free(x);
	free(y);
	return eq;
}

struct node *kid_find(const struct node *n, const char *name, const char *key)
{
	if (!n)
		return NULL;
	for (struct node *k = n->kids; k; k = k->next)
		if (!strcmp(k->s->name, name) && (!key || (k->val && !strcmp(k->val, key))))
			return k;
	return NULL;
}

const char *leaf(const struct node *n, const char *name)
{
	struct node *k = kid_find(n, name, NULL);

	return k ? k->val : NULL;
}

bool flag(const struct node *n, const char *name)
{
	return kid_find(n, name, NULL) != NULL;
}

static struct node *find_schema_kid(struct node *n, const struct schema *s, const char *key)
{
	for (struct node *k = n->kids; k; k = k->next)
		if (k->s == s && (s->t != S_LIST || !key || !strcmp(k->val, key)))
			return k;
	return NULL;
}

static char *expecting(const struct schema *s)
{
	char buf[512] = "";
	size_t n = 0;

	for (const struct schema *k = s->kids; k && k->name; k++)
		n += snprintf(buf + n, n < sizeof(buf) ? sizeof(buf) - n : 0, "%s%s", n ? ", " : "", k->name);
	return xasprintf("syntax error, expecting one of: %s", buf);
}

/*
 * Walk path from root. mode 0: find; 1: create (set); 2: validate only (no tree).
 * On success *out is the node reached (NULL in mode 2) and *consumed the tokens used;
 * a leaf/flag terminates the walk.
 */
static int walk(struct node *root, const struct strv *path, int mode, struct node **out,
		const struct schema **sout, char **err)
{
	struct node *cur = root;
	const struct schema *cs = &schema_root;
	int i = 0;

	while (i < path->n) {
		bool amb;
		const char *tok = path->v[i];
		const struct schema *k = schema_kid(cs, tok, &amb);
		struct node *n = NULL;
		char *canon = NULL;

		if (!k) {
			if (err)
				*err = amb ? xasprintf("'%s' is ambiguous", tok) :
				       cs->kids ? expecting(cs) : xasprintf("syntax error: '%s'", tok);
			return -1;
		}
		free(path->v[i]);
		path->v[i] = xstrdup(k->name);
		if (k->t == S_LIST || k->t == S_LEAF) {
			if (i + 1 >= path->n) {
				if (k->t == S_LEAF && mode == 0) {	/* delete/show a leaf without value */
					n = cur ? find_schema_kid(cur, k, NULL) : NULL;
					if (!n && mode != 2) {
						if (err)
							*err = xstrdup("statement not found");
						return -1;
					}
					*out = n;
					if (sout)
						*sout = k;
					return 0;
				}
				if (err)
					*err = xasprintf("missing argument for '%s'", k->name);
				return -1;
			}
			if (!value_valid(k, path->v[i + 1], err))
				return -1;
			canon = value_canon(k, path->v[i + 1]);
			free(path->v[i + 1]);
			path->v[i + 1] = xstrdup(canon);
		}
		/* set: further statements of the same level may follow a leaf (unit 5 vlan-id 5 family inet) */
		if ((k->t == S_LEAF || k->t == S_FLAG) && mode == 0) {
			int used = k->t == S_LEAF ? 2 : 1;

			if (i + used < path->n) {
				if (err)
					*err = xasprintf("syntax error: unexpected '%s' after '%s'", path->v[i + used], k->name);
				free(canon);
				return -1;
			}
		}
		if (mode != 2) {
			n = find_schema_kid(cur, k, canon);
			if (k->t == S_LEAF && n && mode == 0 && strcmp(n->val, canon))
				n = NULL;
			if (!n && mode == 1) {
				n = node_new(k, canon);
				insert_sorted(cur, n);
			} else if (n && k->t == S_LEAF && mode == 1) {
				free(n->val);
				n->val = xstrdup(canon);
			}
			if (!n) {
				if (err)
					*err = xstrdup("statement not found");
				free(canon);
				return -1;
			}
		}
		free(canon);
		i += k->t == S_LIST || k->t == S_LEAF ? 2 : 1;
		if ((k->t == S_LEAF || k->t == S_FLAG || (k->t == S_LIST && !k->kids)) && i < path->n && mode != 0)
			continue;	/* stay at this level */
		cur = n;
		cs = k;
	}
	*out = cur;
	if (sout)
		*sout = cs;
	return 0;
}

int conf_set(struct node *root, const struct strv *path, char **err)
{
	struct node *n;

	return walk(root, path, 1, &n, NULL, err);
}

struct node *conf_find(struct node *root, const struct strv *path, char **err)
{
	struct node *n = NULL;

	if (walk(root, path, 0, &n, NULL, err))
		return NULL;
	return n;
}

int path_check(const struct strv *path, bool want_level, char **err)
{
	const struct schema *s;
	struct node *n;

	if (walk(NULL, path, 2, &n, &s, err))
		return -1;
	if (want_level && (s->t == S_LEAF || s->t == S_FLAG || (s->t == S_LIST && !s->kids))) {
		if (err)
			*err = xasprintf("'%s' is not a hierarchy level", s->name);
		return -1;
	}
	return 0;
}

static void unlink_node(struct node *n)
{
	struct node **pp = &n->parent->kids;

	while (*pp != n)
		pp = &(*pp)->next;
	*pp = n->next;
	n->next = NULL;
}

static void prune(struct node *root, struct node *p);

int conf_delete(struct node *root, const struct strv *path, char **err)
{
	struct node *n = conf_find(root, path, err), *p;

	if (!n && *err && !strncmp(*err, "missing argument", 16) && path->n) {
		/* "delete ... next-hop": every entry of the list */
		struct strv parent = { 0 };
		const char *list = path->v[path->n - 1];
		int removed = 0;

		for (int i = 0; i < path->n - 1; i++)
			sv_push(&parent, path->v[i]);
		free(*err);
		*err = NULL;
		p = parent.n ? conf_find(root, &parent, err) : root;
		sv_free(&parent);
		if (!p)
			return -1;
		for (struct node **pp = &p->kids; *pp;) {
			struct node *k = *pp;

			if (k->s->t == S_LIST && !strcmp(k->s->name, list)) {
				*pp = k->next;
				conf_free(k);
				removed++;
			} else {
				pp = &k->next;
			}
		}
		if (!removed) {
			*err = xstrdup("statement not found");
			return -1;
		}
		prune(root, p);
		return 0;
	}
	if (!n)
		return -1;
	if (n == root) {
		while (root->kids) {
			struct node *k = root->kids;

			root->kids = k->next;
			conf_free(k);
		}
		return 0;
	}
	p = n->parent;
	unlink_node(n);
	conf_free(n);
	prune(root, p);
	return 0;
}

/* Junos drops a non-presence container once it has nothing left. */
static void prune(struct node *root, struct node *p)
{
	while (p != root && p->s->t == S_CONT && !(p->s->flags & SF_PRESENCE) && !p->kids) {
		struct node *pp = p->parent;

		unlink_node(p);
		conf_free(p);
		p = pp;
	}
}

/* ----------------------------------------------------------------- display */

static void put_value(FILE *f, const char *v)
{
	bool quote = !*v;

	for (const char *p = v; *p; p++)
		if (strchr(" \t;{}[]\"#|'$", *p))
			quote = true;
	if (!quote) {
		fputs(v, f);
		return;
	}
	fputc('"', f);
	for (const char *p = v; *p; p++) {
		if (*p == '"' || *p == '\\')
			fputc('\\', f);
		fputc(*p, f);
	}
	fputc('"', f);
}

static void show_one(FILE *f, const struct node *n, int ind, bool bare);

void conf_show(FILE *f, const struct node *n, int ind)
{
	for (const struct node *k = n->kids; k;) {
		const struct schema *s = k->s;

		if (s->t == S_LIST && (s->flags & SF_BARE)) {
			fprintf(f, "%*s%s {\n", ind, "", s->name);
			for (; k && k->s == s; k = k->next)
				show_one(f, k, ind + 4, true);
			fprintf(f, "%*s}\n", ind, "");
			continue;
		}
		if (s->t == S_LIST && (s->flags & SF_LEAFLIST) && k->next && k->next->s == s) {
			fprintf(f, "%*s%s [ ", ind, "", s->name);
			for (; k && k->s == s; k = k->next) {
				put_value(f, k->val);
				fputc(' ', f);
			}
			fputs("];\n", f);
			continue;
		}
		show_one(f, k, ind, false);
		k = k->next;
	}
}

static void show_one(FILE *f, const struct node *n, int ind, bool bare)
{
	fprintf(f, "%*s", ind, "");
	if (!bare)
		fputs(n->s->name, f);
	if (n->val) {
		if (!bare)
			fputc(' ', f);
		put_value(f, n->val);
	}
	if (n->kids) {
		fputs(" {\n", f);
		conf_show(f, n, ind + 4);
		fprintf(f, "%*s}\n", ind, "");
	} else {
		fputs(";\n", f);
	}
}

static char *word_path(const char *prefix, const struct node *k)
{
	char *v = NULL, *p;
	size_t len;
	FILE *f;

	if (k->val) {
		f = open_memstream(&v, &len);
		put_value(f, k->val);
		fclose(f);
	}
	p = xasprintf("%s%s%s%s%s", prefix, *prefix ? " " : "", k->s->name, v ? " " : "", v ? v : "");
	free(v);
	return p;
}

void conf_show_set(FILE *f, const struct node *n, const char *prefix)
{
	for (const struct node *k = n->kids; k; k = k->next) {
		char *p = word_path(prefix, k);

		if (k->kids)
			conf_show_set(f, k, p);
		else
			fprintf(f, "set %s\n", p);
		free(p);
	}
}

char *conf_text(const struct node *root)
{
	char *buf = NULL;
	size_t len;
	FILE *f = open_memstream(&buf, &len);

	conf_show(f, root, 0);
	fclose(f);
	return buf;
}

/* ----------------------------------------------------------------- compare */

static void emit_sub(FILE *f, const struct node *n, char sign, int ind)
{
	char *buf = NULL, *line, *save;
	size_t len;
	FILE *m = open_memstream(&buf, &len);
	const struct node *k = n;

	/* render n alone (with a bare list it is shown under its parent header) */
	if (k->s->t == S_LIST && (k->s->flags & SF_BARE))
		show_one(m, k, ind, true);
	else
		show_one(m, k, ind, false);
	fclose(m);
	for (line = strtok_r(buf, "\n", &save); line; line = strtok_r(NULL, "\n", &save))
		fprintf(f, "%c%s\n", sign, line[0] ? line + 1 : line);
	free(buf);
}

static char *last_header;

/* Print "[edit path]" before the first change under a new path; bare lists add their keyword. */
static void header(FILE *f, const char *path, const struct node *n)
{
	char *h = n->s->t == S_LIST && (n->s->flags & SF_BARE) ?
		  xasprintf("%s%s%s", path, *path ? " " : "", n->s->name) : xstrdup(path);

	if (last_header && !strcmp(last_header, h)) {
		free(h);
		return;
	}
	fprintf(f, "[edit%s%s]\n", *h ? " " : "", h);
	free(last_header);
	last_header = h;
}

static int pair_order(const struct node *parent, const struct node *a, const struct node *b)
{
	return kid_order(parent, a, b);
}

static void compare_level(FILE *f, const struct node *a, const struct node *b, const char *path)
{
	const struct node *x = a ? a->kids : NULL, *y = b ? b->kids : NULL;
	const struct node *par = a ? a : b;

	while (x || y) {
		int c = !x ? 1 : !y ? -1 : pair_order(par, x, y);

		if (c < 0) {
			header(f, path, x);
			emit_sub(f, x, '-', 4);
			x = x->next;
		} else if (c > 0) {
			header(f, path, y);
			emit_sub(f, y, '+', 4);
			y = y->next;
		} else {
			if (x->s->t == S_LEAF) {
				if (strcmp(x->val, y->val)) {
					header(f, path, x);
					emit_sub(f, x, '-', 4);
					emit_sub(f, y, '+', 4);
				}
			} else if (x->s->t != S_FLAG) {
				char *p = word_path(path, x);

				compare_level(f, x, y, p);
				free(p);
			}
			x = x->next;
			y = y->next;
		}
	}
}

void conf_compare(FILE *f, const struct node *old, const struct node *new, const char *path)
{
	free(last_header);
	last_header = NULL;
	compare_level(f, old, new, path);
}

/* -------------------------------------------------------------------- load */

/* Curly syntax tokens: words, "strings", and { } ; [ ] as separate tokens; # comments. */
static int curly_tokens(const char *p, struct strv *out, char **err)
{
	char buf[1024];

	for (;;) {
		size_t n = 0;

		while (*p && isspace((unsigned char)*p))
			p++;
		if (!*p)
			return 0;
		if (*p == '#') {
			while (*p && *p != '\n')
				p++;
			continue;
		}
		if (p[0] == '/' && p[1] == '*') {
			const char *e = strstr(p + 2, "*/");

			p = e ? e + 2 : p + strlen(p);
			continue;
		}
		if (strchr("{};[]", *p)) {
			buf[0] = *p++;
			buf[1] = 0;
			sv_push(out, buf);
			continue;
		}
		if (*p == '"') {
			p++;
			while (*p && *p != '"') {
				if (*p == '\\' && p[1])
					p++;
				if (n < sizeof(buf) - 1)
					buf[n++] = *p;
				p++;
			}
			if (!*p) {
				*err = xstrdup("unterminated quoted string");
				return -1;
			}
			p++;
		} else {
			while (*p && !isspace((unsigned char)*p) && !strchr("{};[]\"", *p)) {
				if (n < sizeof(buf) - 1)
					buf[n++] = *p;
				p++;
			}
		}
		buf[n] = 0;
		sv_push(out, buf);
	}
}

static int set_joined(struct node *root, struct strv *prefix, struct strv *stmt, const char *extra, char **err)
{
	struct strv path = { 0 };
	int rc;

	for (int i = 0; i < prefix->n; i++)
		sv_push(&path, prefix->v[i]);
	for (int i = 0; i < stmt->n; i++)
		if (strcmp(stmt->v[i], "replace:"))
			sv_push(&path, stmt->v[i]);
	if (extra)
		sv_push(&path, extra);
	rc = conf_set(root, &path, err);
	sv_free(&path);
	return rc;
}

/* "interfaces {" opens a bare list: the keys follow inside the braces. */
static bool opens_bare_list(const struct strv *prefix, const struct strv *stmt)
{
	const struct schema *s = &schema_root, *want = NULL;
	int n = prefix->n + stmt->n;

	for (int i = 0; i < n; i++) {
		const char *tok = i < prefix->n ? prefix->v[i] : stmt->v[i - prefix->n];
		const struct schema *k;

		if (want) {
			s = want;
			want = NULL;
			continue;
		}
		k = schema_kid(s, tok, NULL);
		if (!k)
			return false;
		if (k->t == S_CONT)
			s = k;
		else if (k->t == S_LIST)
			want = k;
		else
			return false;
	}
	return want && (want->flags & SF_BARE);
}

static int load_curly(struct node *root, const char *text, char **err)
{
	struct strv t = { 0 }, prefix = { 0 }, stmt = { 0 };
	int depth[64], sp = 0, rc = -1;

	if (curly_tokens(text, &t, err))
		return -1;
	for (int i = 0; i < t.n; i++) {
		const char *tok = t.v[i];

		if (!strcmp(tok, "{")) {
			if (!stmt.n || sp >= 64)
				goto bad;
			if (!opens_bare_list(&prefix, &stmt) && set_joined(root, &prefix, &stmt, NULL, err))
				goto out;
			depth[sp++] = prefix.n;
			for (int j = 0; j < stmt.n; j++)
				if (strcmp(stmt.v[j], "replace:"))
					sv_push(&prefix, stmt.v[j]);
			sv_free(&stmt);
		} else if (!strcmp(tok, "}")) {
			if (stmt.n || !sp)
				goto bad;
			sp--;
			while (prefix.n > depth[sp])
				free(prefix.v[--prefix.n]);
			prefix.v[prefix.n] = NULL;
		} else if (!strcmp(tok, ";")) {
			if (stmt.n && set_joined(root, &prefix, &stmt, NULL, err))
				goto out;
			sv_free(&stmt);
		} else if (!strcmp(tok, "[")) {
			for (i++; i < t.n && strcmp(t.v[i], "]"); i++)
				if (set_joined(root, &prefix, &stmt, t.v[i], err))
					goto out;
			if (i + 1 >= t.n || strcmp(t.v[i + 1], ";"))
				goto bad;
			i++;
			sv_free(&stmt);
		} else if (!strcmp(tok, "inactive:")) {
			*err = xstrdup("inactive: statements are not supported");
			goto out;
		} else {
			sv_push(&stmt, tok);
		}
	}
	if (sp || stmt.n)
		goto bad;
	rc = 0;
	goto out;
bad:
	if (!*err)
		*err = xstrdup("syntax error in configuration text (unbalanced braces or missing ';')");
out:
	sv_free(&t);
	sv_free(&prefix);
	sv_free(&stmt);
	return rc;
}

static int load_set(struct node *root, const char *text, char **err)
{
	char *copy = xstrdup(text), *line, *save;
	int lineno = 0, rc = 0;

	for (line = strtok_r(copy, "\n", &save); line && !rc; line = strtok_r(NULL, "\n", &save)) {
		struct strv w = { 0 }, path = { 0 };
		char *e = NULL;

		lineno++;
		if (tokenize(line, &w, &e)) {
			rc = -1;
		} else if (w.n && w.v[0][0] != '#') {
			for (int i = 1; i < w.n; i++)
				sv_push(&path, w.v[i]);
			if (!strcmp(w.v[0], "set"))
				rc = conf_set(root, &path, &e);
			else if (!strcmp(w.v[0], "delete"))
				rc = conf_delete(root, &path, &e);
			else {
				e = xasprintf("expected set or delete, got '%s'", w.v[0]);
				rc = -1;
			}
		}
		if (rc) {
			*err = xasprintf("line %d: %s", lineno, e ? e : "error");
			free(e);
		}
		sv_free(&w);
		sv_free(&path);
	}
	free(copy);
	return rc;
}

int conf_load_text(struct node *root, const char *text, char **err)
{
	const char *p = text;

	*err = NULL;
	for (;;) {
		while (*p && isspace((unsigned char)*p))
			p++;
		if (*p != '#')
			break;
		while (*p && *p != '\n')
			p++;
	}
	if ((!strncmp(p, "set ", 4) || !strncmp(p, "delete ", 7)))
		return load_set(root, text, err);
	return load_curly(root, text, err);
}
