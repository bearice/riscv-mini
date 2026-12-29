/* Junos-style CLI: strings, tokens, addresses, processes, files. */
#include "cli.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

void *xcalloc(size_t n, size_t sz)
{
	void *p = calloc(n ? n : 1, sz ? sz : 1);

	if (!p) {
		perror("calloc");
		exit(1);
	}
	return p;
}

char *xstrdup(const char *s)
{
	char *p = strdup(s ? s : "");

	if (!p) {
		perror("strdup");
		exit(1);
	}
	return p;
}

char *xasprintf(const char *fmt, ...)
{
	va_list ap;
	char *p;

	va_start(ap, fmt);
	if (vasprintf(&p, fmt, ap) < 0) {
		perror("vasprintf");
		exit(1);
	}
	va_end(ap);
	return p;
}

void sv_push(struct strv *s, const char *x)
{
	if (s->n + 1 >= s->cap) {
		s->cap = s->cap ? s->cap * 2 : 8;
		s->v = realloc(s->v, s->cap * sizeof(*s->v));
		if (!s->v) {
			perror("realloc");
			exit(1);
		}
	}
	s->v[s->n++] = xstrdup(x);
	s->v[s->n] = NULL;
}

void sv_pushf(struct strv *s, const char *fmt, ...)
{
	va_list ap;
	char *p;

	va_start(ap, fmt);
	if (vasprintf(&p, fmt, ap) < 0)
		exit(1);
	va_end(ap);
	sv_push(s, p);
	free(p);
}

void sv_free(struct strv *s)
{
	for (int i = 0; i < s->n; i++)
		free(s->v[i]);
	free(s->v);
	s->v = NULL;
	s->n = s->cap = 0;
}

int sv_find(const struct strv *s, const char *x)
{
	for (int i = 0; i < s->n; i++)
		if (!strcmp(s->v[i], x))
			return i;
	return -1;
}

/* Words, "quoted strings" (backslash escapes inside) and a bare | as its own word. */
int tokenize(const char *p, struct strv *out, char **err)
{
	char buf[1024];

	for (;;) {
		size_t n = 0;

		while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')
			p++;
		if (!*p)
			return 0;
		if (*p == '|') {
			sv_push(out, "|");
			p++;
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
			if (*p != '"') {
				if (err)
					*err = xstrdup("unterminated quoted string");
				return -1;
			}
			p++;
		} else {
			while (*p && *p != ' ' && *p != '\t' && *p != '\n' && *p != '\r' && *p != '|') {
				if (n < sizeof(buf) - 1)
					buf[n++] = *p;
				p++;
			}
		}
		buf[n] = 0;
		sv_push(out, buf);
	}
}

/* Natural order: digit runs compare numerically (xe2 < xe10, unit 9 < unit 10). */
int natcmp(const char *a, const char *b)
{
	while (*a && *b) {
		if (isdigit((unsigned char)*a) && isdigit((unsigned char)*b)) {
			unsigned long x = strtoul(a, (char **)&a, 10), y = strtoul(b, (char **)&b, 10);

			if (x != y)
				return x < y ? -1 : 1;
			continue;
		}
		if (*a != *b)
			return (unsigned char)*a - (unsigned char)*b;
		a++;
		b++;
	}
	return (unsigned char)*a - (unsigned char)*b;
}

int addr_family(const char *s)
{
	unsigned char b[16];

	if (strchr(s, '/'))
		return 0;
	if (inet_pton(AF_INET, s, b) == 1)
		return 4;
	if (inet_pton(AF_INET6, s, b) == 1)
		return 6;
	return 0;
}

bool parse_prefix(const char *s, int fam, unsigned char *addr, int *plen)
{
	char buf[64];
	const char *slash = strchr(s, '/');
	long long len;
	int f;

	if (!slash || (size_t)(slash - s) >= sizeof(buf))
		return false;
	memcpy(buf, s, slash - s);
	buf[slash - s] = 0;
	if (inet_pton(AF_INET, buf, addr) == 1)
		f = 4;
	else if (inet_pton(AF_INET6, buf, addr) == 1)
		f = 6;
	else
		return false;
	if (fam && fam != f)
		return false;
	if (!parse_uint(slash + 1, 0, f == 4 ? 32 : 128, &len))
		return false;
	*plen = (int)len;
	return true;
}

int prefix_family(const char *s)
{
	unsigned char a[16];
	int len;

	if (parse_prefix(s, 4, a, &len))
		return 4;
	if (parse_prefix(s, 6, a, &len))
		return 6;
	return 0;
}

bool parse_uint(const char *s, long long min, long long max, long long *out)
{
	char *end;
	long long v;

	if (!*s || !isdigit((unsigned char)*s))
		return false;
	errno = 0;
	v = strtoll(s, &end, 10);
	if (errno || *end || v < min || v > max)
		return false;
	if (out)
		*out = v;
	return true;
}

/* Run a program; its stdout goes to out (pass stdout to inherit), stderr is captured into *errout. */
int run_argv(char *const argv[], FILE *out, char **errout)
{
	int opipe[2] = { -1, -1 }, epipe[2] = { -1, -1 }, status = 0;
	bool capture = out && out != stdout;
	void (*oldint)(int), (*oldquit)(int);
	pid_t pid;

	fflush(stdout);
	if (out)
		fflush(out);
	if ((capture && pipe(opipe)) || (errout && pipe(epipe)))
		return -1;
	oldint = signal(SIGINT, SIG_IGN);
	oldquit = signal(SIGQUIT, SIG_IGN);
	pid = fork();
	if (pid == 0) {
		signal(SIGINT, SIG_DFL);
		signal(SIGQUIT, SIG_DFL);
		if (capture) {
			dup2(opipe[1], 1);
			close(opipe[0]);
			close(opipe[1]);
		}
		if (errout) {
			dup2(epipe[1], 2);
			close(epipe[0]);
			close(epipe[1]);
		}
		execvp(argv[0], argv);
		fprintf(stderr, "%s: %s\n", argv[0], strerror(errno));
		_exit(127);
	}
	if (capture)
		close(opipe[1]);
	if (errout)
		close(epipe[1]);
	if (pid > 0) {
		char buf[4096];
		size_t elen = 0;
		char *ebuf = NULL;
		ssize_t r;

		/* Drain stdout first, then stderr (commands here write little to stderr). */
		if (capture)
			while ((r = read(opipe[0], buf, sizeof(buf))) > 0)
				fwrite(buf, 1, r, out);
		if (errout) {
			while ((r = read(epipe[0], buf, sizeof(buf))) > 0) {
				ebuf = realloc(ebuf, elen + r + 1);
				memcpy(ebuf + elen, buf, r);
				elen += r;
			}
			if (ebuf)
				ebuf[elen] = 0;
			*errout = ebuf;
		}
		while (waitpid(pid, &status, 0) < 0 && errno == EINTR)
			;
	}
	if (capture)
		close(opipe[0]);
	if (errout)
		close(epipe[0]);
	signal(SIGINT, oldint);
	signal(SIGQUIT, oldquit);
	if (pid < 0)
		return -1;
	if (WIFSIGNALED(status))
		return 128 + WTERMSIG(status);
	return WEXITSTATUS(status);
}

int run_shell(const char *cmd, FILE *out)
{
	char *argv[] = { "/bin/sh", "-c", (char *)cmd, NULL };

	return run_argv(argv, out, NULL);
}

const char *config_dir(void)
{
	const char *d = getenv("CLI_CONFIG_DIR");

	return d && *d ? d : CONFIG_DIR_DEFAULT;
}

bool dry_run(void)
{
	const char *d = getenv("CLI_DRY_RUN");

	return d && *d && strcmp(d, "0");
}

char *read_file(const char *path)
{
	FILE *f = fopen(path, "r");
	char *buf = NULL;
	size_t len = 0, cap = 0, r;

	if (!f)
		return NULL;
	do {
		if (len + 4096 + 1 > cap) {
			cap = cap ? cap * 2 : 8192;
			buf = realloc(buf, cap);
		}
		r = fread(buf + len, 1, cap - len - 1, f);
		len += r;
	} while (r > 0);
	fclose(f);
	buf[len] = 0;
	return buf;
}

/* Write into an existing kernel file (/proc/sys, sysfs, debugfs): no temporary file. */
int write_kfile(const char *path, const char *data)
{
	int fd = open(path, O_WRONLY | O_CLOEXEC);
	size_t len = strlen(data);
	int rc = -1;

	if (fd >= 0) {
		rc = write(fd, data, len) == (ssize_t)len ? 0 : -1;
		close(fd);
	}
	return rc;
}

/* Write a file durably without renaming it (errno kept on failure). */
int write_tmp(const char *tmp, const char *data)
{
	FILE *f = fopen(tmp, "w");
	int rc, e = 0;

	if (!f)
		return -1;
	rc = fputs(data, f) < 0 ? -1 : 0;
	if (fflush(f) || fsync(fileno(f)))
		rc = -1;
	if (rc)
		e = errno;
	if (fclose(f) && !rc) {
		rc = -1;
		e = errno;
	}
	if (rc) {
		unlink(tmp);
		errno = e;
	}
	return rc;
}

/* Rename tmp over path and make the rename itself durable (errno kept on failure). */
int replace_file(const char *tmp, const char *path)
{
	char *dir, *slash;

	if (rename(tmp, path)) {
		int e = errno;

		unlink(tmp);
		errno = e;
		return -1;
	}
	dir = xstrdup(path);
	slash = strrchr(dir, '/');
	if (slash) {
		int fd;

		*slash = 0;
		fd = open(*dir ? dir : "/", O_RDONLY | O_DIRECTORY);
		if (fd >= 0) {
			fsync(fd);
			close(fd);
		}
	}
	free(dir);
	return 0;
}

/* Durable replace: the configuration may live on the SD card and power can go at any time. */
int write_file(const char *path, const char *data)
{
	char *tmp = xasprintf("%s.tmp", path);
	int rc = write_tmp(tmp, data);

	if (!rc)
		rc = replace_file(tmp, path);
	free(tmp);
	return rc;
}

/* Whether pid runs the named program (/proc/<pid>/comm). */
bool proc_is(pid_t pid, const char *comm)
{
	char path[48], *c;
	bool yes;

	if (pid <= 0)
		return false;
	snprintf(path, sizeof(path), "/proc/%d/comm", (int)pid);
	c = read_file(path);
	yes = c && !strncmp(c, comm, strlen(comm)) && (c[strlen(comm)] == '\n' || !c[strlen(comm)]);
	free(c);
	return yes;
}

bool path_exists(const char *path)
{
	struct stat st;

	return !stat(path, &st);
}
