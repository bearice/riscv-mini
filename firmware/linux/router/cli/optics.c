/* Junos-style CLI: SFP+ module inventory and optical diagnostics (SFF-8472, read with ethtool -m). */
#include "cli.h"

#include <errno.h>
#include <linux/ethtool.h>
#include <linux/sockios.h>
#include <math.h>
#include <net/if.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>

/* A0h: serial ID */
#define A0_IDENTIFIER		0
#define A0_COMPLIANCE		3	/* 10G Ethernet compliance in [7:4] */
#define A0_CABLE		8	/* SFP+ cable technology */
#define A0_VENDOR		20
#define A0_PN			40
#define A0_REV			56
#define A0_WAVELENGTH		60
#define A0_SN			68
#define A0_DATE			84
#define A0_DIAG_TYPE		92
#define A0_ENHANCED		93
#define ID_SFP			0x03
#define DIAG_DDM		0x40
#define DIAG_INTERNAL		0x20
#define DIAG_EXTERNAL		0x10
#define ENH_FLAGS		0x80	/* alarm/warning flags implemented */

/* A2h: diagnostics */
#define A2_THRESH		0	/* temp, vcc, bias, tx, rx: high alarm, low alarm, high warn, low warn */
#define A2_CAL_RX		56	/* Rx_PWR(4) .. Rx_PWR(0), IEEE 754 */
#define A2_CAL			76	/* bias, tx, temp, vcc: slope (u8.8), offset (s16) */
#define A2_VALUES		96	/* temp, vcc, bias, tx, rx */
#define A2_STATUS		110
#define A2_ALARMS		112
#define A2_WARNINGS		116

struct module {
	unsigned char a0[256], a2[256];
	bool a2_valid;
};

enum { Q_TEMP, Q_VCC, Q_BIAS, Q_TX, Q_RX, N_Q };

static int ethtool_ioctl(const char *ifname, void *cmd)
{
	struct ifreq ifr;
	int fd, rc;

	fd = socket(AF_INET, SOCK_DGRAM, 0);
	if (fd < 0)
		return -errno;
	memset(&ifr, 0, sizeof(ifr));
	snprintf(ifr.ifr_name, sizeof(ifr.ifr_name), "%s", ifname);
	ifr.ifr_data = cmd;
	rc = ioctl(fd, SIOCETHTOOL, &ifr) < 0 ? -errno : 0;
	close(fd);
	return rc;
}

static int module_read(const char *ifname, struct module *m)
{
	struct ethtool_modinfo info = { .cmd = ETHTOOL_GMODULEINFO };
	struct ethtool_eeprom *ee;
	int rc;

	rc = ethtool_ioctl(ifname, &info);
	if (rc)
		return rc;
	if (info.eeprom_len < 256)
		return -EINVAL;
	ee = xcalloc(1, sizeof(*ee) + 512);
	ee->cmd = ETHTOOL_GMODULEEEPROM;
	ee->len = info.eeprom_len >= 512 ? 512 : 256;
	rc = ethtool_ioctl(ifname, ee);
	if (!rc) {
		memcpy(m->a0, ee->data, 256);
		m->a2_valid = ee->len == 512;
		if (m->a2_valid)
			memcpy(m->a2, ee->data + 256, 256);
	}
	free(ee);
	return rc;
}

static unsigned u16be(const unsigned char *p)
{
	return p[0] << 8 | p[1];
}

static float f32be(const unsigned char *p)
{
	uint32_t u = (uint32_t)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3];
	float f;

	memcpy(&f, &u, sizeof(f));
	return f;
}

static void copy_field(char *dst, const unsigned char *src, int n)
{
	while (n > 0 && (src[n - 1] == ' ' || src[n - 1] == 0))
		n--;
	for (int i = 0; i < n; i++)
		dst[i] = src[i] >= 32 && src[i] < 127 ? src[i] : '?';
	dst[n] = 0;
}

static const char *module_type(const struct module *m)
{
	unsigned char c = m->a0[A0_COMPLIANCE];

	if (c & 0x80)
		return "SFP+-10G-ER";
	if (c & 0x40)
		return "SFP+-10G-LRM";
	if (c & 0x20)
		return "SFP+-10G-LR";
	if (c & 0x10)
		return "SFP+-10G-SR";
	if (m->a0[A0_CABLE] & 0x04)
		return "SFP+-10G-CU (passive)";
	if (m->a0[A0_CABLE] & 0x08)
		return "SFP+-10G-CU (active)";
	return "SFP+ (unknown type)";
}

/*
 * Raw A2h word (value or threshold) of quantity q in its display unit: degrees
 * C, V, mA, mW. Externally calibrated modules carry the conversion in A2h.
 */
static double scaled(const struct module *m, int q, const unsigned char *p)
{
	const unsigned char *cal = m->a2 + A2_CAL + 4 * (q == Q_BIAS ? 0 : q == Q_TX ? 1 : q == Q_TEMP ? 2 : 3);
	bool ext = m->a0[A0_DIAG_TYPE] & DIAG_EXTERNAL;
	/* not a ?: expression, which would convert the signed temperature to unsigned */
	double raw = u16be(p);

	if (q == Q_TEMP)
		raw = (int16_t)u16be(p);
	if (ext && q == Q_RX) {
		double v = 0;

		for (int i = 0; i < 5; i++)	/* Rx_PWR(4) first */
			v = v * raw + f32be(m->a2 + A2_CAL_RX + 4 * i);
		raw = v;
	} else if (ext) {
		raw = raw * (u16be(cal) / 256.0) + (int16_t)u16be(cal + 2);
	}
	switch (q) {
	case Q_TEMP: return raw / 256;
	case Q_VCC: return raw / 10000;
	case Q_BIAS: return raw * 0.002;
	default: return raw / 10000;	/* 0.1 uW -> mW */
	}
}

static void print_value(FILE *out, const char *label, int q, double v)
{
	fprintf(out, "    %-42s:  ", label);
	switch (q) {
	case Q_TEMP:
		fprintf(out, "%.0f degrees C / %.0f degrees F\n", v, v * 9 / 5 + 32);
		break;
	case Q_VCC:
		fprintf(out, "%.4f V\n", v);
		break;
	case Q_BIAS:
		fprintf(out, "%.3f mA\n", v);
		break;
	default:
		if (v > 0)
			fprintf(out, "%.4f mW / %.2f dBm\n", v, 10 * log10(v));
		else
			fprintf(out, "%.4f mW / - Inf dBm\n", v);
	}
}

static const char *const q_label[N_Q] = {
	"Module temperature", "Module voltage", "Laser bias current", "Laser output power", "Laser rx power",
};

/* Flag bits in A2h 112/113 and 116/117: high, low pairs from bit 7 of 112 down. */
static bool flag_bit(const struct module *m, int base, int q, bool high)
{
	int bit = 2 * q + (high ? 0 : 1);

	return m->a2[base + bit / 8] & (0x80 >> (bit % 8));
}

int optics_inventory(const char *ifname, char *buf, size_t n)
{
	struct module m;
	char vendor[17], pn[17], rev[5], sn[17];
	int rc = module_read(ifname, &m);

	if (rc)
		return rc;
	copy_field(vendor, m.a0 + A0_VENDOR, 16);
	copy_field(pn, m.a0 + A0_PN, 16);
	copy_field(rev, m.a0 + A0_REV, 4);
	copy_field(sn, m.a0 + A0_SN, 16);
	snprintf(buf, n, "%s, %s %s rev %s, SN %s", module_type(&m), vendor, pn, *rev ? rev : "-", sn);
	return 0;
}

int optics_show(FILE *out, const char *ifname)
{
	static const char *const sev[4] = { "high alarm", "low alarm", "high warning", "low warning" };
	static const int order[N_Q] = { Q_BIAS, Q_TX, Q_TEMP, Q_VCC, Q_RX };
	struct module m;
	char vendor[17], pn[17], sn[17], date[9];
	int rc = module_read(ifname, &m);

	fprintf(out, "Physical interface: %s\n", ifname);
	if (rc) {
		fprintf(out, "    %s\n\n", rc == -ENXIO ? "Transceiver not present (the module does not answer)" :
			rc == -EOPNOTSUPP ? "No transceiver diagnostics on this interface" : strerror(-rc));
		return rc;
	}
	copy_field(vendor, m.a0 + A0_VENDOR, 16);
	copy_field(pn, m.a0 + A0_PN, 16);
	copy_field(sn, m.a0 + A0_SN, 16);
	copy_field(date, m.a0 + A0_DATE, 8);
	fprintf(out, "    %-42s:  %s %s, SN %s, date code %.6s\n", "Module", vendor, pn, sn, date);
	fprintf(out, "    %-42s:  %s, %u nm\n", "Module type", module_type(&m), u16be(m.a0 + A0_WAVELENGTH));
	if (m.a0[A0_IDENTIFIER] != ID_SFP || !(m.a0[A0_DIAG_TYPE] & DIAG_DDM) || !m.a2_valid) {
		fprintf(out, "    Digital diagnostics not supported by the module\n\n");
		return 0;
	}
	print_value(out, "Laser bias current", Q_BIAS, scaled(&m, Q_BIAS, m.a2 + A2_VALUES + 2 * Q_BIAS));
	print_value(out, "Laser output power", Q_TX, scaled(&m, Q_TX, m.a2 + A2_VALUES + 2 * Q_TX));
	print_value(out, "Module temperature", Q_TEMP, scaled(&m, Q_TEMP, m.a2 + A2_VALUES + 2 * Q_TEMP));
	print_value(out, "Module voltage", Q_VCC, scaled(&m, Q_VCC, m.a2 + A2_VALUES + 2 * Q_VCC));
	print_value(out, "Receiver signal average optical power", Q_RX, scaled(&m, Q_RX, m.a2 + A2_VALUES + 2 * Q_RX));
	if (m.a0[A0_ENHANCED] & ENH_FLAGS) {
		for (int i = 0; i < N_Q; i++)
			for (int s = 0; s < 4; s++) {
				char label[64];

				snprintf(label, sizeof(label), "%s %s", q_label[order[i]], sev[s]);
				fprintf(out, "    %-42s:  %s\n", label,
					flag_bit(&m, s < 2 ? A2_ALARMS : A2_WARNINGS, order[i], !(s & 1)) ? "On" : "Off");
			}
	}
	fprintf(out, "    %-42s:  %s\n", "Laser transmitter fault", m.a2[A2_STATUS] & 0x04 ? "On" : "Off");
	fprintf(out, "    %-42s:  %s\n", "Receiver loss of signal", m.a2[A2_STATUS] & 0x02 ? "On" : "Off");
	fprintf(out, "    %-42s:  %s\n", "Laser disabled (TX_DISABLE)", m.a2[A2_STATUS] & 0xc0 ? "On" : "Off");
	for (int i = 0; i < N_Q; i++)
		for (int s = 0; s < 4; s++) {
			char label[64];

			snprintf(label, sizeof(label), "%s %s threshold", q_label[order[i]], sev[s]);
			print_value(out, label, order[i],
				    scaled(&m, order[i], m.a2 + A2_THRESH + 8 * order[i] + 2 * s));
		}
	fputc('\n', out);
	return 0;
}
