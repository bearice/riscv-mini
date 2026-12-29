/*
 * User-space harness for firmware/linux/riscv_mini_ae350_router_lpm.h, driven
 * by test_router_lpm_driver.py. One command per stdin line:
 *
 *   init v4|v6
 *   add VRF PLEN ACT NH SOFT PREFIX   (PREFIX: hex integer of the key width)
 *   chg VRF PLEN ACT NH PREFIX
 *   del VRF PLEN PREFIX
 *   reset
 *
 * Every table write prints "W SUB ADDR D0 D1 D2 D3 D4" (hex), then each
 * command prints "R RET".
 */
#include <stdio.h>
#include <string.h>

#include "riscv_mini_ae350_router_lpm.h"

static int put(void *ctx, unsigned int sub, unsigned int addr, const u32 d[5])
{
	(void)ctx;
	printf("W %x %x %x %x %x %x %x\n", sub, addr, d[0], d[1], d[2], d[3], d[4]);
	return 0;
}

static int parse_addr(const char *s, unsigned int kb, struct lpm_addr *a)
{
	size_t n = strlen(s);
	unsigned int i;

	memset(a, 0, sizeof(*a));
	for (i = 0; i < n; i++) {
		char c = s[n - 1 - i];
		unsigned int v = c >= 'a' ? c - 'a' + 10 : c >= 'A' ? c - 'A' + 10 : c - '0';

		if (v > 15 || 4 * i >= kb)
			return -1;
		a->w[i / 8] |= v << (4 * (i % 8));
	}
	return 0;
}

int main(void)
{
	static struct lpm l;
	char line[256], cmd[16], pfx[64], fam[8];
	unsigned int vrf, plen, act, nh, soft;
	int ret;

	setvbuf(stdout, NULL, _IOFBF, 1 << 20);
	while (fgets(line, sizeof(line), stdin)) {
		struct lpm_addr a;

		if (sscanf(line, "%15s", cmd) != 1)
			continue;
		if (!strcmp(cmd, "init")) {
			sscanf(line, "%*s %7s", fam);
			if (l.p)
				lpm_free(&l);
			ret = lpm_init(&l, strcmp(fam, "v6") ? &lpm_params_v4 : &lpm_params_v6, put, NULL);
			if (!ret)
				ret = lpm_reset(&l);
			if (!ret)
				ret = lpm_write_config(&l, true);
		} else if (!strcmp(cmd, "reset")) {
			ret = lpm_reset(&l);
			if (!ret)
				ret = lpm_write_config(&l, true);
		} else if (!strcmp(cmd, "add")) {
			sscanf(line, "%*s %u %u %u %u %u %63s", &vrf, &plen, &act, &nh, &soft, pfx);
			ret = parse_addr(pfx, l.p->kb, &a) ? -EINVAL :
			      lpm_add(&l, vrf, &a, plen, act, nh, soft);
		} else if (!strcmp(cmd, "chg")) {
			sscanf(line, "%*s %u %u %u %u %63s", &vrf, &plen, &act, &nh, pfx);
			ret = parse_addr(pfx, l.p->kb, &a) ? -EINVAL : lpm_change(&l, vrf, &a, plen, act, nh);
		} else if (!strcmp(cmd, "del")) {
			sscanf(line, "%*s %u %u %63s", &vrf, &plen, pfx);
			ret = parse_addr(pfx, l.p->kb, &a) ? -EINVAL : lpm_del(&l, vrf, &a, plen);
		} else {
			ret = -EINVAL;
		}
		printf("R %d %u %u %u\n", ret, l.used_slots, l.n_tcam, l.stats.kicks);
		fflush(stdout);
	}
	return 0;
}
