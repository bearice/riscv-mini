/*
 * Junos-style CLI: system root-authentication, services ssh and ntp.
 *
 * root-authentication becomes /etc/shadow (the crypted password, "*" when
 * none) and /root/.ssh/authorized_keys. services ssh runs dropbear with an
 * Ed25519 host key generated on first use and kept next to the configuration
 * (on the SD card when /config is persistent); root's login shell is the cli,
 * so an ssh session lands at the operational prompt. ntp runs BusyBox ntpd on
 * the configured servers, or on those DHCP offered when none are configured;
 * its -S hook records the synchronization state for "show ntp status".
 */
#include "cli.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#ifdef CLI_NO_CRYPT	/* host test builds: no libcrypt in the toolchain */
static char *test_crypt(const char *key, const char *salt)
{
	(void)key;
	return xasprintf("%stest-hash", salt);	/* leaks; tests only */
}
#define crypt test_crypt
#else
#include <crypt.h>
#endif

#define SHADOW		"/etc/shadow"
#define SSH_DIR		"/root/.ssh"
#define AUTH_KEYS	SSH_DIR "/authorized_keys"
#define HOSTKEY_NAME	"ssh/host_ed25519_key"
#define DROPBEAR_PID	"/var/run/dropbear.pid"
#define NTP_ARGS	"/var/run/ntpd.args"		/* servers the running ntpd was started with */
#define NTP_DHCP	"/var/run/dhcp-ntp-servers"	/* written by the udhcpc script */
#define NTP_HOOK	"/usr/sbin/ntp-event"

static const char *const key_kinds[][2] = {
	{ "ssh-ed25519", "ssh-ed25519 " },
	{ "ssh-rsa", "ssh-rsa " },
	{ "ssh-ecdsa", "ecdsa-sha2-nistp" },
};

static const struct node *sub(const struct node *conf, const char *a, const char *b)
{
	const struct node *n = kid_find(kid_find(conf, "system", NULL), a, NULL);

	return b ? kid_find(n, b, NULL) : n;
}

static bool sub_equal(const struct node *a, const struct node *b)
{
	if (!a || !b)
		return !a && !b;
	return conf_equal(a, b);
}

int check_ntp(const struct node *conf, char **err);

int check_system(const struct node *conf, char **err)
{
	const struct node *ra = sub(conf, "root-authentication", NULL);
	const char *pw = leaf(ra, "encrypted-password");

	if (flag(ra, "plain-text-password")) {
		*err = xstrdup("system root-authentication: plain-text-password is entered at the prompt; configure encrypted-password instead");
		return -1;
	}
	if (pw && (pw[0] != '$' || strlen(pw) < 4 || strchr(pw, ':'))) {
		*err = xstrdup("system root-authentication encrypted-password: not a crypt(3) string ($id$salt$hash)");
		return -1;
	}
	for (struct node *k = ra ? ra->kids : NULL; k; k = k->next)
		for (size_t i = 0; i < sizeof(key_kinds) / sizeof(key_kinds[0]); i++)
			if (!strcmp(k->s->name, key_kinds[i][0]) &&
			    (strncmp(k->val, key_kinds[i][1], strlen(key_kinds[i][1])) || !strchr(k->val, ' '))) {
				*err = xasprintf("system root-authentication %s: the key must start with \"%s\" (the public key line, in quotes)",
						 key_kinds[i][0], key_kinds[i][1]);
				return -1;
			}
	return check_ntp(conf, err);
}

static void write_secret(const char *path, const char *data, FILE *out)
{
	char *tmp = xasprintf("%s.tmp", path);
	int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0600);
	size_t len = strlen(data);

	if (fd < 0 || write(fd, data, len) != (ssize_t)len || fsync(fd) || close(fd) || rename(tmp, path))
		fprintf(out, "warning: cannot write %s: %s\n", path, strerror(errno));
	free(tmp);
}

static void apply_auth(const struct node *old, const struct node *new, FILE *out)
{
	const struct node *o = sub(old, "root-authentication", NULL), *n = sub(new, "root-authentication", NULL);
	const char *pw = leaf(n, "encrypted-password");
	char *shadow, *keys = NULL;
	size_t kl;
	FILE *f;
	int nkeys = 0;

	if (sub_equal(o, n) && old->kids)
		return;
	shadow = xasprintf("root:%s:0:0:99999:7:::\n", pw ? pw : "*");
	f = open_memstream(&keys, &kl);
	for (struct node *k = n ? n->kids : NULL; k; k = k->next)
		if (!strncmp(k->s->name, "ssh-", 4)) {
			fprintf(f, "%s\n", k->val);
			nkeys++;
		}
	fclose(f);
	if (dry_run()) {
		fprintf(out, "root password: %s, authorized keys: %d\n", pw ? "set" : "none", nkeys);
	} else {
		write_secret(SHADOW, shadow, out);
		mkdir(SSH_DIR, 0700);
		write_secret(AUTH_KEYS, keys, out);
	}
	free(shadow);
	free(keys);
}

static pid_t dropbear_pid(void)
{
	char *s = read_file(DROPBEAR_PID);
	pid_t pid = s ? (pid_t)atoi(s) : 0;

	free(s);
	return pid > 0 && !kill(pid, 0) ? pid : 0;
}

static void apply_ssh(const struct node *old, const struct node *new, FILE *out)
{
	const struct node *o = sub(old, "services", "ssh"), *n = sub(new, "services", "ssh");
	const char *login = leaf(n, "root-login"), *port = leaf(n, "port");
	pid_t pid = dry_run() ? 0 : dropbear_pid();
	char *hostkey = xasprintf("%s/" HOSTKEY_NAME, config_dir());
	char *argv[12];
	int i = 0;

	if ((!o && !n) || (sub_equal(o, n) && old->kids && (pid || dry_run()))) {
		free(hostkey);
		return;
	}
	if (dry_run()) {
		if (o && old->kids)
			fprintf(out, "stop dropbear\n");
	} else if (pid) {
		kill(pid, SIGTERM);	/* the listener only: open sessions stay */
		for (int t = 0; t < 50 && !kill(pid, 0); t++)
			usleep(20000);
		unlink(DROPBEAR_PID);
	}
	if (!n) {
		free(hostkey);
		return;
	}
	if (!dry_run() && !path_exists(hostkey)) {
		char *gen[] = { "dropbearkey", "-t", "ed25519", "-f", hostkey, NULL };
		char *e = NULL, *dir = xasprintf("%s/ssh", config_dir());
		FILE *null = fopen("/dev/null", "w");

		mkdir(dir, 0700);
		free(dir);
		if (run_argv(gen, null ? null : stdout, &e))
			fprintf(out, "warning: dropbearkey: %s\n", e ? e : "failed");
		if (null)
			fclose(null);
		free(e);
	}
	argv[i++] = "dropbear";
	argv[i++] = "-r";
	argv[i++] = hostkey;
	argv[i++] = "-P";
	argv[i++] = DROPBEAR_PID;
	argv[i++] = "-p";
	argv[i++] = (char *)(port ? port : "22");
	if (login && !strcmp(login, "deny-password"))
		argv[i++] = "-s";	/* public keys only */
	else if (login && !strcmp(login, "deny"))
		argv[i++] = "-w";
	argv[i] = NULL;
	if (dry_run()) {
		for (int j = 0; j < i; j++)
			fprintf(out, "%s%s", j ? " " : "", argv[j]);
		fputc('\n', out);
	} else {
		char *e = NULL;

		if (run_argv(argv, stdout, &e))
			fprintf(out, "warning: dropbear did not start: %s\n", e ? e : "");
		free(e);
	}
	free(hostkey);
}

/* ------------------------------------------------------------------ ntp */

static bool host_ok(const char *v)
{
	if (!*v || strlen(v) > 253)
		return false;
	for (; *v; v++)
		if (!isalnum((unsigned char)*v) && !strchr(".-:", *v))
			return false;
	return true;
}

int check_ntp(const struct node *conf, char **err)
{
	const struct node *ntp = sub(conf, "ntp", NULL);

	for (struct node *k = ntp ? ntp->kids : NULL; k; k = k->next)
		if (!strcmp(k->s->name, "server") && !host_ok(k->val)) {
			*err = xasprintf("system ntp server %s: not an address or host name", k->val);
			return -1;
		}
	return 0;
}

/* Servers ntpd should use: the configured ones, else DHCP's; NULL when ntp is not configured. */
static char *ntp_servers(const struct node *conf, bool with_dhcp)
{
	const struct node *ntp = sub(conf, "ntp", NULL);
	char *buf = NULL;
	size_t len;
	FILE *f;
	bool any = false;

	if (!ntp)
		return NULL;
	f = open_memstream(&buf, &len);
	for (struct node *k = ntp->kids; k; k = k->next)
		if (!strcmp(k->s->name, "server")) {
			fprintf(f, "%s%s", any ? " " : "", k->val);
			any = true;
		}
	if (!any && with_dhcp) {
		char *d = read_file(NTP_DHCP), *save = NULL;

		for (char *t = d ? strtok_r(d, " \t\n", &save) : NULL; t; t = strtok_r(NULL, " \t\n", &save))
			if (host_ok(t)) {
				fprintf(f, "%s%s", any ? " " : "", t);
				any = true;
			}
		free(d);
	}
	fclose(f);
	return buf;
}

/* pid of a running daemon by its command name */
static pid_t find_proc(const char *comm)
{
	DIR *d = opendir("/proc");
	struct dirent *e;
	pid_t pid = 0;

	while (d && !pid && (e = readdir(d))) {
		char path[300], *c;

		if (!isdigit((unsigned char)e->d_name[0]))
			continue;
		snprintf(path, sizeof(path), "/proc/%s/comm", e->d_name);
		c = read_file(path);
		if (c && !strcmp(c, comm))
			pid = (pid_t)atoi(e->d_name);
		free(c);
	}
	if (d)
		closedir(d);
	return pid;
}

static void stop_ntpd(void)
{
	pid_t pid = find_proc("ntpd\n");

	if (pid) {
		kill(pid, SIGTERM);
		for (int t = 0; t < 50 && !kill(pid, 0); t++)
			usleep(20000);
	}
	unlink(NTP_ARGS);
}

/*
 * (Re)start ntpd when the servers it should use differ from those it runs with.
 * Also run from the udhcpc script ("cli --refresh-ntp") when a lease brings servers.
 */
void apply_ntp(const struct node *old, const struct node *new, FILE *out)
{
	char *want = ntp_servers(new, !dry_run()), *have;

	if (dry_run()) {
		char *was = ntp_servers(old, false);

		if (old->kids && ((!was && !want) || (was && want && !strcmp(was, want)))) {
			free(was);
			free(want);
			return;
		}
		if (was && old->kids)
			fprintf(out, "stop ntpd\n");
		if (want && *want)
			fprintf(out, "ntpd -p %s\n", want);
		else if (want)
			fprintf(out, "ntp: no servers configured; waiting for DHCP\n");
		free(was);
		free(want);
		return;
	}
	have = read_file(NTP_ARGS);
	if (want && *want && have && !strcmp(have, want) && find_proc("ntpd\n")) {
		free(want);
		free(have);
		return;
	}
	stop_ntpd();
	unlink("/var/run/ntp.status");
	if (want && *want) {
		struct strv argv = { 0 };
		char *copy = xstrdup(want), *save = NULL, *e = NULL;

		sv_push(&argv, "ntpd");
		sv_push(&argv, "-S");
		sv_push(&argv, NTP_HOOK);
		for (char *t = strtok_r(copy, " ", &save); t; t = strtok_r(NULL, " ", &save)) {
			sv_push(&argv, "-p");
			sv_push(&argv, t);
		}
		if (run_argv(argv.v, stdout, &e))
			fprintf(out, "warning: ntpd did not start: %s\n", e ? e : "");
		else
			write_file(NTP_ARGS, want);
		free(e);
		free(copy);
		sv_free(&argv);
	}
	free(want);
	free(have);
}

/* For "show ntp": configured or DHCP servers and whether ntpd runs. */
char *ntp_running_servers(void)
{
	return find_proc("ntpd\n") ? read_file(NTP_ARGS) : NULL;
}

void apply_services(const struct node *old, const struct node *new, FILE *out)
{
	apply_auth(old, new, out);
	apply_ssh(old, new, out);
	apply_ntp(old, new, out);
}

/* "set system root-authentication plain-text-password": prompt twice, store crypt(3) SHA-512. */
char *prompt_password(FILE *out)
{
	static const char b64[] = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";
	char pw[2][256];
	char salt[3 + 16 + 2];
	struct termios t0, t1;
	bool tty = isatty(0) && !tcgetattr(0, &t0);
	unsigned char rnd[16];
	const char *hash;
	int fd;

	for (int i = 0; i < 2; i++) {
		fprintf(out, i ? "Retype new password: " : "New password: ");
		fflush(out);
		if (tty) {
			t1 = t0;
			t1.c_lflag &= ~ECHO;
			t1.c_lflag |= ICANON;
			t1.c_iflag |= ICRNL;
			tcsetattr(0, TCSAFLUSH, &t1);
		}
		if (!fgets(pw[i], sizeof(pw[i]), stdin))
			pw[i][0] = 0;
		if (tty) {
			tcsetattr(0, TCSAFLUSH, &t0);
			fputc('\n', out);
		}
		pw[i][strcspn(pw[i], "\r\n")] = 0;
	}
	if (strcmp(pw[0], pw[1])) {
		fprintf(out, "error: passwords do not match\n");
		return NULL;
	}
	if (strlen(pw[0]) < 6) {
		fprintf(out, "error: minimum password length is 6\n");
		return NULL;
	}
	fd = open("/dev/urandom", O_RDONLY);
	if (fd < 0 || read(fd, rnd, sizeof(rnd)) != (ssize_t)sizeof(rnd)) {
		fprintf(out, "error: no randomness for the salt\n");
		if (fd >= 0)
			close(fd);
		return NULL;
	}
	close(fd);
	memcpy(salt, "$6$", 3);
	for (int i = 0; i < 16; i++)
		salt[3 + i] = b64[rnd[i] & 63];
	salt[19] = '$';
	salt[20] = 0;
	hash = crypt(pw[0], salt);
	memset(pw, 0, sizeof(pw));
	if (!hash || hash[0] != '$') {
		fprintf(out, "error: crypt failed\n");
		return NULL;
	}
	return xstrdup(hash);
}
