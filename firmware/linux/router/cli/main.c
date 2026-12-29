/*
 * Junos-style CLI for the AE350 router.
 *
 *   cli              interactive session (operational and configuration mode)
 *   cli -c 'CMD'     run one operational command ("configure" is not allowed)
 *   cli --boot       apply the committed configuration at system start
 *   cli --refresh-ntp  restart ntpd if the servers DHCP offered changed
 *
 * The committed configuration lives in $CLI_CONFIG_DIR (default /config):
 * router.conf plus rollbacks rollback/1.conf..9.conf and commit.log.
 * CLI_DRY_RUN=1 prints the iproute2 batch instead of running it (host tests).
 */
#include "cli.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <regex.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

struct node *g_active, *g_cand;
struct strv g_editpath;
bool g_config_mode;
static bool g_display_set;

static char *conf_path(int rollback)
{
	return rollback ? xasprintf("%s/rollback/%d.conf", config_dir(), rollback) :
			  xasprintf("%s/router.conf", config_dir());
}

static struct node *load_file_conf(const char *path, char **err)
{
	char *text = read_file(path);
	struct node *n = conf_new();

	if (!text) {
		if (err)
			*err = xasprintf("could not read %s", path);
		conf_free(n);
		return NULL;
	}
	if (conf_load_text(n, text, err)) {
		conf_free(n);
		n = NULL;
	}
	free(text);
	return n;
}

int load_active(void)
{
	char *path = conf_path(0), *err = NULL;
	struct node *n = path_exists(path) ? load_file_conf(path, &err) : conf_new();

	if (!n) {
		fprintf(stderr, "error: %s: %s\n", path, err ? err : "unreadable");
		n = conf_new();
	}
	conf_free(g_active);
	g_active = n;
	free(path);
	free(err);
	return 0;
}

static struct node *disk_active(void)
{
	char *path = conf_path(0), *err = NULL;
	struct node *n = path_exists(path) ? load_file_conf(path, &err) : conf_new();

	free(path);
	free(err);
	return n;
}

/*
 * Another session (console, ssh) may have committed. Follow the configuration
 * on disk unless this session's candidate has changes of its own: those were
 * made against the old one, and commit refuses them.
 */
static void sync_active(void)
{
	struct node *d = disk_active();

	if (!d)
		return;
	if (!conf_equal(d, g_active) && (conf_equal(g_cand, g_active) || conf_equal(g_cand, d))) {
		conf_free(g_cand);
		g_cand = conf_dup(d);
		conf_free(g_active);
		g_active = d;
		return;
	}
	conf_free(d);
}

/*
 * A commit saves in two steps around applying: the candidate is written to
 * router.conf.tmp first, so a CONFIG partition that is full or read-only fails
 * the commit before anything changes; after a successful apply it replaces
 * router.conf atomically (a power cut leaves the old or the new one) and the
 * previous one becomes rollback 1.
 */
static char *save_stage(const char *text, char **err)
{
	char *p = conf_path(0), *tmp = xasprintf("%s.tmp", p), *hdr, ts[64];
	time_t now = time(NULL);

	mkdir(config_dir(), 0755);
	{
		char *dir = xasprintf("%s/rollback", config_dir());

		mkdir(dir, 0755);
		free(dir);
	}
	strftime(ts, sizeof(ts), "%Y-%m-%d %H:%M:%S %Z", localtime(&now));
	hdr = xasprintf("# ae350-router configuration, committed %s by root\n%s", ts, text);
	if (write_tmp(tmp, hdr)) {
		*err = xasprintf("could not write %s: %s", tmp, strerror(errno));
		free(tmp);
		tmp = NULL;
	}
	free(hdr);
	free(p);
	return tmp;
}

static int save_install(char *staged, const char *comment, char **err)
{
	char *cur = conf_path(0), *old = read_file(cur), *log, ts[64];
	time_t now = time(NULL);
	FILE *f;

	if (replace_file(staged, cur)) {
		*err = xasprintf("could not replace %s: %s", cur, strerror(errno));
		free(old);
		free(cur);
		return -1;
	}
	free(cur);
	for (int i = N_ROLLBACK - 1; i >= 2; i--) {
		char *from = conf_path(i - 1), *to = conf_path(i);

		rename(from, to);
		free(from);
		free(to);
	}
	if (old) {
		char *one = conf_path(1);

		if (write_file(one, old))
			fprintf(stderr, "warning: could not write %s: %s\n", one, strerror(errno));
		free(one);
		free(old);
	}
	strftime(ts, sizeof(ts), "%Y-%m-%d %H:%M:%S %Z", localtime(&now));
	log = xasprintf("%s/commit.log", config_dir());
	f = fopen(log, "a");
	if (f) {
		fprintf(f, "%s by root via cli%s%s\n", ts, comment ? "\t" : "", comment ? comment : "");
		fflush(f);
		fsync(fileno(f));
		fclose(f);
	}
	free(log);
	return 0;
}

/* Commits from several sessions run one at a time. */
static int open_lock(void)
{
	char *path = xasprintf("%s/.commit.lock", config_dir());
	int fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC, 0600);

	free(path);
	if (fd >= 0)
		flock(fd, LOCK_EX);
	return fd;
}

static void close_lock(int fd)
{
	if (fd >= 0)
		close(fd);
}

int do_commit(const char *comment, bool check_only, FILE *out)
{
	char *err = NULL;
	char *staged = NULL;
	int lock;

	if (commit_check(g_cand, &err)) {
		fprintf(out, "error: %s\nerror: configuration check-out failed\n", err);
		free(err);
		return -1;
	}
	if (check_only) {
		fprintf(out, "configuration check succeeds\n");
		return 0;
	}
	lock = open_lock();
	{
		struct node *d = disk_active();
		bool moved = d && !conf_equal(d, g_active);

		conf_free(d);
		if (moved) {
			fprintf(out, "error: configuration database modified: another session committed\n"
				"error: 'rollback 0' discards your changes and loads the current configuration\n");
			close_lock(lock);
			return -1;
		}
	}
	if (!conf_equal(g_active, g_cand)) {
		char *text = conf_text(g_cand);

		staged = save_stage(text, &err);
		free(text);
		if (!staged) {
			fprintf(out, "error: %s\nerror: commit failed: the configuration cannot be saved; nothing was changed\n",
				err);
			free(err);
			close_lock(lock);
			return -1;
		}
	}
	if (commit_apply(g_active, g_cand, out, &err)) {
		fprintf(out, "error: %s", err ? err : "unknown failure\n");
		if (err && err[strlen(err) - 1] != '\n')
			fputc('\n', out);
		fprintf(out, "error: commit failed: the previous configuration remains active\n");
		free(err);
		if (staged) {
			unlink(staged);
			free(staged);
		}
		close_lock(lock);
		return -1;
	}
	if (staged && save_install(staged, comment, &err)) {
		char *e2 = NULL;

		fprintf(out, "error: %s\n", err);
		if (commit_apply(g_cand, g_active, out, &e2))
			fprintf(out, "error: restoring the previous configuration failed: %s\n", e2 ? e2 : "");
		fprintf(out, "error: commit failed: the configuration cannot be saved; the previous configuration is active again\n");
		free(e2);
		free(err);
		free(staged);
		close_lock(lock);
		return -1;
	}
	free(staged);
	conf_free(g_active);
	g_active = conf_dup(g_cand);
	close_lock(lock);
	fprintf(out, "commit complete\n");
	return 0;
}

/* ------------------------------------------------------------------ pipes */

struct filter { struct strv w; };

static int split_pipes(struct strv *words, struct filter *f, int max)
{
	struct strv cmd = { 0 };
	int n = -1;

	for (int i = 0; i < words->n; i++) {
		if (!strcmp(words->v[i], "|")) {
			if (n + 1 >= max)
				break;
			memset(&f[++n], 0, sizeof(f[n]));
			continue;
		}
		sv_push(n < 0 ? &cmd : &f[n].w, words->v[i]);
	}
	sv_free(words);
	*words = cmd;
	return n + 1;
}

static const char *const pipe_cmds[][2] = {
	{ "count", "Count occurrences" },
	{ "display", "Show additional kinds of information (display set)" },
	{ "except", "Show only text that does not match a pattern" },
	{ "find", "Search for first occurrence of pattern" },
	{ "last", "Display end of output only" },
	{ "match", "Show only text that matches a pattern" },
	{ "no-more", "Don't paginate output" },
	{ "save", "Save output text to file" },
	{ "compare", "Compare configuration changes with prior version" },
	{ NULL, NULL },
};

static const char *pipe_canon(const char *w)
{
	const char *hit = NULL;
	int n = 0;

	for (int i = 0; pipe_cmds[i][0]; i++) {
		if (!strcmp(pipe_cmds[i][0], w))
			return pipe_cmds[i][0];
		if (!strncmp(pipe_cmds[i][0], w, strlen(w))) {
			hit = pipe_cmds[i][0];
			n++;
		}
	}
	return n == 1 ? hit : NULL;
}

static void apply_filters(const char *text, struct filter *f, int nf, FILE *out)
{
	char *buf = xstrdup(text);

	for (int i = 0; i < nf; i++) {
		const char *op = f[i].w.n ? pipe_canon(f[i].w.v[0]) : NULL;
		char *next = NULL, *line, *save;
		size_t len;
		FILE *m;
		int count = 0;
		regex_t re;
		bool have_re = false, found = false;

		if (!op || !strcmp(op, "no-more") || !strcmp(op, "display") || !strcmp(op, "compare"))
			continue;
		if ((!strcmp(op, "match") || !strcmp(op, "except") || !strcmp(op, "find")) && f[i].w.n > 1) {
			char *pat = xstrdup(f[i].w.v[1]);

			for (int j = 2; j < f[i].w.n; j++) {
				char *t = xasprintf("%s %s", pat, f[i].w.v[j]);

				free(pat);
				pat = t;
			}
			have_re = !regcomp(&re, pat, REG_EXTENDED | REG_NOSUB | REG_ICASE);
			free(pat);
			if (!have_re) {
				fprintf(out, "error: invalid regular expression\n");
				free(buf);
				return;
			}
		}
		if (!strcmp(op, "save")) {
			if (f[i].w.n < 2 || write_file(f[i].w.v[1], buf))
				fprintf(out, "error: could not save output\n");
			else
				fprintf(out, "Wrote %d lines of output to '%s'\n", (int)(strchr(buf, '\n') ? 1 : 0), f[i].w.v[1]);
			free(buf);
			return;
		}
		m = open_memstream(&next, &len);
		if (!strcmp(op, "last")) {
			int want = f[i].w.n > 1 ? atoi(f[i].w.v[1]) : 10, total = 0, skip;

			for (const char *p = buf; *p; p++)
				total += *p == '\n';
			skip = total > want ? total - want : 0;
			for (line = strtok_r(buf, "\n", &save); line; line = strtok_r(NULL, "\n", &save))
				if (skip-- <= 0)
					fprintf(m, "%s\n", line);
		} else {
			for (line = strtok_r(buf, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
				bool hit = have_re && !regexec(&re, line, 0, NULL, 0);

				if (!strcmp(op, "count"))
					count++;
				else if (!strcmp(op, "match") ? hit : !strcmp(op, "except") ? !hit : (found |= hit))
					fprintf(m, "%s\n", line);
			}
			if (!strcmp(op, "count"))
				fprintf(m, "Count: %d lines\n", count);
		}
		fclose(m);
		if (have_re)
			regfree(&re);
		free(buf);
		buf = next;
	}
	fputs(buf, out);
	free(buf);
}

static bool has_filter(struct filter *f, int nf, const char *name, const char *arg)
{
	for (int i = 0; i < nf; i++) {
		const char *op = f[i].w.n ? pipe_canon(f[i].w.v[0]) : NULL;

		if (op && !strcmp(op, name) && (!arg || (f[i].w.n > 1 && !strncmp(arg, f[i].w.v[1], strlen(f[i].w.v[1])))))
			return true;
	}
	return false;
}

/* ---------------------------------------------------------- configuration */

int show_configuration(FILE *out, struct node *conf, const struct strv *path)
{
	struct strv p = { 0 };
	struct node *n;
	char *err = NULL;

	for (int i = 0; i < path->n; i++)
		sv_push(&p, path->v[i]);
	n = p.n ? conf_find(conf, &p, &err) : conf;
	if (!n && err && !strncmp(err, "missing argument", 16)) {
		/* "show configuration interfaces": every entry of the list */
		char *list = p.v[--p.n];	/* conf_find canonicalized the keyword */
		struct node *parent;

		p.v[p.n] = NULL;
		free(err);
		err = NULL;
		parent = p.n ? conf_find(conf, &p, &err) : conf;
		for (struct node *k = parent ? parent->kids : NULL; k; k = k->next) {
			if (strcmp(k->s->name, list))
				continue;
			if (g_display_set) {
				char *prefix = xstrdup("");

				for (int i = 0; i < p.n; i++) {
					char *t = xasprintf("%s%s%s", prefix, i ? " " : "", p.v[i]);

					free(prefix);
					prefix = t;
				}
				{
					char *t = xasprintf("%s%s%s %s", prefix, *prefix ? " " : "", list, k->val);

					if (k->kids)
						conf_show_set(out, k, t);
					else
						fprintf(out, "set %s\n", t);
					free(t);
				}
				free(prefix);
			} else {
				fprintf(out, "%s {\n", k->val);
				conf_show(out, k, 4);
				fprintf(out, "}\n");
			}
		}
		free(list);
		sv_free(&p);
		free(err);
		return 0;
	}
	if (!n) {
		if (!p.n || (err && strcmp(err, "statement not found")))
			fprintf(out, "error: %s\n", err ? err : "not found");
		free(err);
		sv_free(&p);
		return p.n ? 0 : -1;
	}
	if (g_display_set) {
		char *prefix = xstrdup("");

		for (int i = 0; i < p.n; i++) {
			char *t = xasprintf("%s%s%s", prefix, i ? " " : "", p.v[i]);

			free(prefix);
			prefix = t;
		}
		if (n->s->t == S_LEAF || n->s->t == S_FLAG || !n->kids)
			fprintf(out, "set %s\n", prefix);
		else
			conf_show_set(out, n, prefix);
		free(prefix);
	} else if (n->s->t == S_LEAF) {
		fprintf(out, "%s %s;\n", n->s->name, n->val);
	} else if (n->s->t == S_FLAG) {
		fprintf(out, "%s;\n", n->s->name);
	} else {
		conf_show(out, n, 0);
	}
	sv_free(&p);
	free(err);
	return 0;
}

static char *edit_header(void)
{
	char *h = xstrdup("[edit");

	for (int i = 0; i < g_editpath.n; i++) {
		char *t = xasprintf("%s %s", h, g_editpath.v[i]);

		free(h);
		h = t;
	}
	{
		char *t = xasprintf("%s]", h);

		free(h);
		h = t;
	}
	return h;
}

/* Words of each hierarchy level in the edit path (a list entry is two words). */
static int level_sizes(const struct strv *path, int *sizes)
{
	const struct schema *s = &schema_root;
	int n = 0;

	for (int i = 0; i < path->n;) {
		const struct schema *k = schema_kid(s, path->v[i], NULL);

		if (!k)
			break;
		sizes[n++] = k->t == S_LIST ? 2 : 1;
		i += sizes[n - 1];
		s = k;
	}
	return n;
}

static void joined_path(struct strv *out, const struct strv *words, int from)
{
	for (int i = 0; i < g_editpath.n; i++)
		sv_push(out, g_editpath.v[i]);
	for (int i = from; i < words->n; i++)
		sv_push(out, words->v[i]);
}

static struct node *rollback_conf(int n, FILE *out)
{
	char *path = conf_path(n), *err = NULL;
	struct node *c;

	if (!n && !path_exists(path)) {
		free(path);
		return conf_dup(g_active);
	}
	c = load_file_conf(path, &err);
	if (!c)
		fprintf(out, "error: rollback %d: %s\n", n, err ? err : "not available");
	free(path);
	free(err);
	return c;
}

static int config_command(struct strv *w, struct filter *f, int nf, FILE *out, bool *leave)
{
	const char *c = w->v[0];
	char *err = NULL;
	int rc = 0;

	if (!strcmp(c, "set") || !strcmp(c, "delete")) {
		struct strv p = { 0 };

		joined_path(&p, w, 1);
		if (!strcmp(c, "set")) {
			if (w->n < 2) {
				fprintf(out, "error: incomplete statement\n");
				rc = -1;
			} else {
				struct strv q = { 0 };
				bool pw = false;

				/* plain-text-password: prompt, store only the crypt(3) string */
				for (int i = 0; i < p.n; i++)
					sv_push(&q, p.v[i]);
				if (!path_check(&q, false, NULL) && q.n && !strcmp(q.v[q.n - 1], "plain-text-password")) {
					char *hash = prompt_password(out);

					pw = true;
					if (hash) {
						free(q.v[q.n - 1]);
						q.v[q.n - 1] = xstrdup("encrypted-password");
						sv_push(&q, hash);
						free(hash);
						rc = conf_set(g_cand, &q, &err);
					}
				}
				sv_free(&q);
				if (!pw)
					rc = conf_set(g_cand, &p, &err);
			}
		} else {
			if (w->n < 2 && !g_editpath.n) {
				if (!ask_yes_no("Delete everything under this level?")) {
					sv_free(&p);
					return 0;
				}
			}
			rc = conf_delete(g_cand, &p, &err);
			if (rc && err && !strcmp(err, "statement not found")) {
				fprintf(out, "warning: statement not found\n");
				free(err);
				err = NULL;
				rc = 0;
			}
		}
		if (rc)
			fprintf(out, "error: %s\n", err ? err : "failed");
		sv_free(&p);
	} else if (!strcmp(c, "edit")) {
		struct strv p = { 0 };

		joined_path(&p, w, 1);
		if (path_check(&p, true, &err)) {
			fprintf(out, "error: %s\n", err);
			sv_free(&p);
			rc = -1;
		} else {
			sv_free(&g_editpath);
			g_editpath = p;
		}
	} else if (!strcmp(c, "up") || !strcmp(c, "top") || !strcmp(c, "exit") || !strcmp(c, "quit")) {
		int sizes[64], n = level_sizes(&g_editpath, sizes), drop = 1;

		if (!strcmp(c, "up") && w->n > 1)
			drop = atoi(w->v[1]);
		if (!strcmp(c, "top"))
			drop = n;
		if ((!strcmp(c, "exit") || !strcmp(c, "quit")) &&
		    (!n || (w->n > 1 && !strncmp("configuration-mode", w->v[1], strlen(w->v[1]))))) {
			if (!conf_equal(g_active, g_cand)) {
				fprintf(out, "The configuration has been changed but not committed\n");
				fflush(out);
				if (!ask_yes_no("Exit with uncommitted changes?"))
					return 0;
			}
			*leave = true;
			fprintf(out, "Exiting configuration mode\n");
			return 0;
		}
		for (; drop > 0 && n > 0; drop--, n--)
			for (int k = 0; k < sizes[n - 1]; k++)
				free(g_editpath.v[--g_editpath.n]);
		if (g_editpath.v)
			g_editpath.v[g_editpath.n] = NULL;
	} else if (!strcmp(c, "show")) {
		struct strv p = { 0 };

		joined_path(&p, w, 1);
		if (has_filter(f, nf, "compare", NULL)) {
			struct node *base = g_active;
			bool own = false;

			for (int i = 0; i < nf; i++)
				if (f[i].w.n > 2 && pipe_canon(f[i].w.v[0]) && !strcmp(pipe_canon(f[i].w.v[0]), "compare") &&
				    !strcmp(f[i].w.v[1], "rollback")) {
					base = rollback_conf(atoi(f[i].w.v[2]), out);
					own = true;
				}
			if (base) {
				struct strv q = { 0 };
				struct node *a, *b;
				char *ps = xstrdup("");

				for (int i = 0; i < p.n; i++)
					sv_push(&q, p.v[i]);
				a = p.n ? conf_find(base, &p, NULL) : base;
				b = q.n ? conf_find(g_cand, &q, NULL) : g_cand;
				for (int i = 0; i < q.n; i++) {
					char *t = xasprintf("%s%s%s", ps, i ? " " : "", q.v[i]);

					free(ps);
					ps = t;
				}
				if (a || b)
					conf_compare(out, a, b, ps);
				free(ps);
				sv_free(&q);
				if (own)
					conf_free(base);
			}
		} else {
			rc = show_configuration(out, g_cand, &p);
		}
		sv_free(&p);
	} else if (!strcmp(c, "commit")) {
		const char *comment = NULL;
		bool check = false, quit = false;

		for (int i = 1; i < w->n; i++) {
			if (!strcmp(w->v[i], "check"))
				check = true;
			else if (!strcmp(w->v[i], "and-quit"))
				quit = true;
			else if (!strcmp(w->v[i], "comment") && i + 1 < w->n)
				comment = w->v[++i];
			else {
				fprintf(out, "error: syntax error: %s\n", w->v[i]);
				return -1;
			}
		}
		rc = do_commit(comment, check, out);
		if (!rc && quit) {
			*leave = true;
			fprintf(out, "Exiting configuration mode\n");
		}
	} else if (!strcmp(c, "rollback")) {
		int n = w->n > 1 ? atoi(w->v[1]) : 0;
		struct node *r;

		if (n < 0 || n >= N_ROLLBACK) {
			fprintf(out, "error: rollback index must be 0..%d\n", N_ROLLBACK - 1);
			return -1;
		}
		r = rollback_conf(n, out);
		if (!r)
			return -1;
		conf_free(g_cand);
		g_cand = r;
		fprintf(out, "load complete\n");
	} else if (!strcmp(c, "load")) {
		const char *mode = w->n > 1 ? w->v[1] : "", *src = w->n > 2 ? w->v[2] : NULL;
		char *text = NULL;
		struct node *target;

		if (!src || (strcmp(mode, "merge") && strcmp(mode, "override") && strcmp(mode, "set") &&
			     strcmp(mode, "replace"))) {
			fprintf(out, "error: usage: load (merge|override|replace|set) (terminal|<filename>)\n");
			return -1;
		}
		if (!strcmp(src, "terminal")) {
			char *acc = xstrdup("");

			fprintf(out, "[Type ^D at a new line to end input]\n");
			fflush(out);
			for (;;) {
				bool eof;
				char *line = edit_line("", NULL, &eof), *t;

				if (!line)
					break;
				t = xasprintf("%s%s\n", acc, line);
				free(acc);
				free(line);
				acc = t;
				if (eof)
					break;
			}
			text = acc;
		} else {
			text = read_file(src);
			if (!text) {
				fprintf(out, "error: could not read %s\n", src);
				return -1;
			}
		}
		target = !strcmp(mode, "override") ? conf_new() : conf_dup(g_cand);
		if (conf_load_text(target, text, &err)) {
			fprintf(out, "error: %s\nerror: load failed\n", err ? err : "syntax error");
			conf_free(target);
			rc = -1;
		} else {
			conf_free(g_cand);
			g_cand = target;
			fprintf(out, "load complete\n");
		}
		free(text);
	} else if (!strcmp(c, "save")) {
		char *text = conf_text(g_cand);

		if (w->n < 2 || write_file(w->v[1], text)) {
			fprintf(out, "error: usage: save <filename>\n");
			rc = -1;
		} else {
			fprintf(out, "Wrote %s\n", w->v[1]);
		}
		free(text);
	} else if (!strcmp(c, "run")) {
		struct strv sub = { 0 };

		for (int i = 1; i < w->n; i++)
			sv_push(&sub, w->v[i]);
		rc = op_dispatch(&sub, out, g_active, true);
		if (rc == -100 || rc == -101)
			rc = 0;
		sv_free(&sub);
	} else if (!strcmp(c, "status")) {
		fprintf(out, "Users currently editing the configuration:\n  root (private candidate)\n");
	} else {
		fprintf(out, "error: unknown command: %s\n", c);
		rc = -1;
	}
	free(err);
	return rc;
}

static const char *const config_cmds[][2] = {
	{ "commit", "Commit current set of changes" },
	{ "delete", "Delete a data element" },
	{ "edit", "Edit a sub-element" },
	{ "exit", "Exit from this level" },
	{ "load", "Load configuration from ASCII file" },
	{ "quit", "Quit from this level" },
	{ "rollback", "Roll back to previous committed configuration" },
	{ "run", "Run an operational-mode command" },
	{ "save", "Save configuration to ASCII file" },
	{ "set", "Set a parameter" },
	{ "show", "Show a parameter" },
	{ "status", "Show users currently editing configuration" },
	{ "top", "Exit to top level of configuration" },
	{ "up", "Exit one level of configuration" },
	{ NULL, NULL },
};

static const char *config_canon(const char *w)
{
	const char *hit = NULL;
	int n = 0;

	for (int i = 0; config_cmds[i][0]; i++) {
		if (!strcmp(config_cmds[i][0], w))
			return config_cmds[i][0];
		if (!strncmp(config_cmds[i][0], w, strlen(w))) {
			hit = config_cmds[i][0];
			n++;
		}
	}
	return n == 1 ? hit : NULL;
}

/* ------------------------------------------------------------- completion */

static const char *placeholder(const struct schema *k)
{
	switch (k->v) {
	case V_IFD: return "<interface_name>";
	case V_IFL: return "<interface_name>";
	case V_UINT: return "<number>";
	case V_PFX4: return "<ipv4prefix>";
	case V_PFX6: return "<ipv6prefix>";
	case V_PFX: return "<ip_prefix>";
	case V_ADDR: case V_ADDR4: case V_ADDR6: return "<address>";
	case V_NH: return "<next_hop>";
	case V_RIB: return "<rib-name>";
	case V_INST: return "<name>";
	default: return "<value>";
	}
}

static void conf_complete(const struct strv *w, int from, const char *partial, struct strv *c, struct strv *h)
{
	const struct schema *s = &schema_root;
	struct node *n = g_cand;
	struct strv p = { 0 };
	const struct schema *want_val = NULL;

	joined_path(&p, w, from);
	for (int i = 0; i < p.n; i++) {
		const struct schema *k;

		if (want_val) {	/* p.v[i] is a key or value */
			if (want_val->t == S_LEAF) {	/* more statements of this level may follow */
				want_val = NULL;
				continue;
			}
			n = n ? kid_find(n, want_val->name, p.v[i]) : NULL;
			s = want_val;
			want_val = NULL;
			continue;
		}
		k = schema_kid(s, p.v[i], NULL);
		if (!k)
			goto none;
		if (k->t == S_FLAG)
			continue;
		if (k->t == S_CONT) {
			n = n ? kid_find(n, k->name, NULL) : NULL;
			s = k;
		} else {
			want_val = k;
		}
	}
	if (want_val) {
		bool any = false;

		if (want_val->t == S_LIST && n)
			for (struct node *k = n->kids; k; k = k->next)
				if (k->s == want_val && !strncmp(k->val, partial, strlen(partial))) {
					sv_push(c, k->val);
					sv_push(h, "");
					any = true;
				}
		if (want_val->v == V_IFD) {
			struct strv ph = { 0 };

			phys_names(&ph);
			sv_push(&ph, "lo0");
			for (int i = 0; i < ph.n; i++)
				if (sv_find(c, ph.v[i]) < 0 && !strncmp(ph.v[i], partial, strlen(partial))) {
					sv_push(c, ph.v[i]);
					sv_push(h, "");
				}
			sv_free(&ph);
		} else if (want_val->v == V_IFL || want_val->v == V_NH) {
			for (struct node *d = g_cand->kids; d; d = d->next)
				if (!strcmp(d->s->name, "interfaces"))
					for (struct node *u = d->kids; u; u = u->next)
						if (!strcmp(u->s->name, "unit")) {
							char *ifl = xasprintf("%s.%s", d->val, u->val);

							if (!strncmp(ifl, partial, strlen(partial)) && sv_find(c, ifl) < 0) {
								sv_push(c, ifl);
								sv_push(h, "");
							}
							free(ifl);
						}
		} else if (want_val->v == V_ENUM) {
			for (const char *const *e = want_val->enums; *e; e++)
				if (!strncmp(*e, partial, strlen(partial))) {
					sv_push(c, *e);
					sv_push(h, "");
				}
		} else if (want_val->v == V_INST && strcmp(want_val->name, "routing-instances")) {
			for (struct node *k = g_cand->kids; k; k = k->next)
				if (!strcmp(k->s->name, "routing-instances") && !strncmp(k->val, partial, strlen(partial))) {
					sv_push(c, k->val);
					sv_push(h, "");
				}
		}
		if (!*partial || !any) {
			sv_push(c, placeholder(want_val));
			sv_push(h, want_val->help);
		}
		goto none;
	}
	for (const struct schema *k = s->kids; k && k->name; k++)
		if (!strncmp(k->name, partial, strlen(partial))) {
			sv_push(c, k->name);
			sv_push(h, k->help);
		}
none:
	sv_free(&p);
}

static void complete_cb(const char *line, size_t cursor, struct strv *c, struct strv *h, char **common)
{
	struct strv w = { 0 };
	char *partial;
	size_t len = strlen(line);
	int pipe_at = -1;

	(void)cursor;
	if (tokenize(line, &w, NULL))
		return;
	if (len && line[len - 1] != ' ' && w.n) {
		partial = w.v[--w.n];
		w.v[w.n] = NULL;
	} else {
		partial = xstrdup("");
	}
	for (int i = 0; i < w.n; i++)
		if (!strcmp(w.v[i], "|"))
			pipe_at = i;
	if (pipe_at >= 0) {
		if (pipe_at == w.n - 1) {
			for (int i = 0; pipe_cmds[i][0]; i++)
				if (!strncmp(pipe_cmds[i][0], partial, strlen(partial))) {
					sv_push(c, pipe_cmds[i][0]);
					sv_push(h, pipe_cmds[i][1]);
				}
		} else if (pipe_at == w.n - 2 && !strcmp(w.v[w.n - 1], "display") && !strncmp("set", partial, strlen(partial))) {
			sv_push(c, "set");
			sv_push(h, "Show 'set' commands that create configuration");
		}
	} else if (!g_config_mode && w.n >= 2 && !strncmp("show", w.v[0], strlen(w.v[0])) &&
		   !strncmp("configuration", w.v[1], strlen(w.v[1])) && strlen(w.v[1]) >= 2) {
		conf_complete(&w, 2, partial, c, h);	/* paths of the committed configuration */
		if (!*partial) {
			sv_push(c, "|");
			sv_push(h, "Pipe through a command");
		}
	} else if (!g_config_mode) {
		op_complete(&w, partial, c, h, g_active);
	} else if (!w.n) {
		for (int i = 0; config_cmds[i][0]; i++)
			if (!strncmp(config_cmds[i][0], partial, strlen(partial))) {
				sv_push(c, config_cmds[i][0]);
				sv_push(h, config_cmds[i][1]);
			}
	} else {
		const char *cmd = config_canon(w.v[0]);

		if (cmd && (!strcmp(cmd, "set") || !strcmp(cmd, "delete") || !strcmp(cmd, "edit") || !strcmp(cmd, "show"))) {
			conf_complete(&w, 1, partial, c, h);
			if (!strcmp(cmd, "show") && !*partial) {
				sv_push(c, "|");
				sv_push(h, "Pipe through a command");
			}
		} else if (cmd && !strcmp(cmd, "run")) {
			struct strv sub = { 0 };

			for (int i = 1; i < w.n; i++)
				sv_push(&sub, w.v[i]);
			op_complete(&sub, partial, c, h, g_active);
			sv_free(&sub);
		} else if (cmd && !strcmp(cmd, "commit")) {
			static const char *const o[][2] = { { "check", "Check correctness of syntax; do not apply changes" },
							    { "and-quit", "Quit configuration mode if commit succeeds" },
							    { "comment", "Message to write to commit log" } };

			for (int i = 0; i < 3; i++)
				if (!strncmp(o[i][0], partial, strlen(partial))) {
					sv_push(c, o[i][0]);
					sv_push(h, o[i][1]);
				}
		} else if (cmd && !strcmp(cmd, "load") && w.n == 1) {
			static const char *const o[][2] = { { "merge", "Merge contents with existing configuration" },
							    { "override", "Override existing configuration" },
							    { "replace", "Merge contents (replace: tags ignored)" },
							    { "set", "Execute set of commands on existing configuration" } };

			for (int i = 0; i < 4; i++)
				if (!strncmp(o[i][0], partial, strlen(partial))) {
					sv_push(c, o[i][0]);
					sv_push(h, o[i][1]);
				}
		} else if (cmd && !strcmp(cmd, "load") && w.n == 2) {
			sv_push(c, "terminal");
			sv_push(h, "Use login terminal");
			sv_push(c, "<filename>");
			sv_push(h, "Filename (URL, local, remote, or floppy)");
		} else if (cmd && !strcmp(cmd, "exit") && w.n == 1 && !strncmp("configuration-mode", partial, strlen(partial))) {
			sv_push(c, "configuration-mode");
			sv_push(h, "Exit from configuration mode");
		}
	}
	/* common completion over real words (not <placeholders> or |) */
	{
		const char *first = NULL;
		size_t common_len = 0;
		int real = 0;

		for (int i = 0; i < c->n; i++) {
			const char *x = c->v[i];

			if (x[0] == '<' || !strcmp(x, "|"))
				continue;
			if (!first) {
				first = x;
				common_len = strlen(x);
			} else {
				size_t k = 0;

				while (k < common_len && x[k] == first[k])
					k++;
				common_len = k;
			}
			real++;
		}
		if (first && common_len >= strlen(partial)) {
			bool only = real == 1 && c->n == 1;

			*common = xasprintf("%.*s%s", (int)(common_len - strlen(partial)), first + strlen(partial),
					    only ? " " : "");
			if (!**common) {
				free(*common);
				*common = NULL;
			}
		}
	}
	free(partial);
	sv_free(&w);
}

/* -------------------------------------------------------------- main loop */

static int handle_line(const char *line, bool *quit)
{
	struct strv w = { 0 };
	struct filter f[8];
	char *err = NULL, *buf = NULL;
	size_t len;
	FILE *out;
	int nf, rc;
	bool capture;

	sync_active();
	if (tokenize(line, &w, &err)) {
		printf("error: %s\n", err);
		free(err);
		return -1;
	}
	if (!w.n)
		return 0;
	nf = split_pipes(&w, f, 8);
	if (!w.n) {
		for (int i = 0; i < nf; i++)
			sv_free(&f[i].w);
		return 0;
	}
	g_display_set = has_filter(f, nf, "display", "set");
	capture = false;
	for (int i = 0; i < nf; i++) {
		const char *op = f[i].w.n ? pipe_canon(f[i].w.v[0]) : NULL;

		if (!op) {
			printf("error: unknown pipe command '%s'\n", f[i].w.n ? f[i].w.v[0] : "");
			for (int j = 0; j < nf; j++)
				sv_free(&f[j].w);
			sv_free(&w);
			return -1;
		}
		if (strcmp(op, "no-more") && strcmp(op, "display") && strcmp(op, "compare"))
			capture = true;
	}
	out = capture ? open_memstream(&buf, &len) : stdout;
	if (g_config_mode) {
		const char *c = config_canon(w.v[0]);
		bool leave = false;

		if (!c) {
			fprintf(out, "error: unknown command: %s\n", w.v[0]);
			rc = -1;
		} else {
			free(w.v[0]);
			w.v[0] = xstrdup(c);
			rc = config_command(&w, f, nf, out, &leave);
		}
		if (leave) {
			g_config_mode = false;
			sv_free(&g_editpath);
		}
	} else {
		rc = op_dispatch(&w, out, g_active, false);
		if (rc == -101) {
			g_config_mode = true;
			fprintf(out, "Entering configuration mode\n");
			if (!conf_equal(g_active, g_cand))
				fprintf(out, "The configuration has been changed but not committed\n");
			rc = 0;
		} else if (rc == -100) {
			*quit = true;
			rc = 0;
		}
	}
	if (capture) {
		fclose(out);
		apply_filters(buf, f, nf, stdout);
		free(buf);
	}
	fflush(stdout);
	for (int i = 0; i < nf; i++)
		sv_free(&f[i].w);
	sv_free(&w);
	g_display_set = false;
	return rc;
}

static char *prompt(void)
{
	char host[65] = "";

	gethostname(host, sizeof(host) - 1);
	if (g_config_mode) {
		char *h = edit_header(), *p = xasprintf("\n%s\nroot@%s# ", h, host);

		free(h);
		return p;
	}
	return xasprintf("root@%s> ", host);
}

static int boot(void)
{
	struct node *empty = conf_new();
	char *err = NULL;
	int rc;

	if (commit_check(g_active, &err)) {
		fprintf(stderr, "cli: committed configuration fails the check: %s\n", err);
		free(err);
		conf_free(empty);
		return 1;
	}
	rc = commit_apply(empty, g_active, stdout, &err);
	if (rc)
		fprintf(stderr, "cli: applying the configuration failed: %s\n", err ? err : "");
	else
		printf("cli: configuration applied\n");
	free(err);
	conf_free(empty);
	return rc ? 1 : 0;
}

int main(int argc, char **argv)
{
	bool quit = false;
	const char *path = getenv("PATH");

	/* ssh sessions start with a user PATH: ip, ethtool and dropbear live in sbin */
	if (!path || !strstr(path, "/sbin")) {
		char *p = xasprintf("/usr/sbin:/sbin%s%s", path ? ":" : "", path ? path : "");

		setenv("PATH", p, 1);
		free(p);
	}
	mkdir(config_dir(), 0755);
	load_active();
	g_cand = conf_dup(g_active);
	if (argc > 1 && !strcmp(argv[1], "--boot"))
		return boot();
	if (argc > 1 && !strcmp(argv[1], "--refresh-ntp")) {	/* udhcpc: a lease may bring NTP servers */
		apply_ntp(g_active, g_active, stdout);
		return 0;
	}
	if (argc > 2 && !strcmp(argv[1], "--complete")) {	/* tests: what Tab/? offer for a line */
		struct strv c = { 0 }, h = { 0 };
		char *common = NULL;

		g_config_mode = argc > 3 && !strcmp(argv[3], "config");
		complete_cb(argv[2], strlen(argv[2]), &c, &h, &common);
		printf("common=[%s]\n", common ? common : "");
		for (int i = 0; i < c.n; i++)
			printf("%s\t%s\n", c.v[i], h.v[i]);
		return 0;
	}
	if (argc > 2 && !strcmp(argv[1], "-c")) {
		struct strv w = { 0 };
		char *line = NULL;

		for (int i = 2; i < argc; i++)
			sv_push(&w, argv[i]);
		for (int i = 0; i < w.n; i++) {
			char *t = xasprintf("%s%s%s", line ? line : "", line ? " " : "", w.v[i]);

			free(line);
			line = t;
		}
		sv_free(&w);
		{
			int rc = handle_line(line, &quit);

			free(line);
			return rc ? 1 : 0;
		}
	}
	signal(SIGINT, SIG_IGN);
	signal(SIGQUIT, SIG_IGN);
	signal(SIGTSTP, SIG_IGN);
	if (edit_isatty())
		printf("--- AE350 router CLI (Junos style). '?' lists commands, Tab completes.\n");
	while (!quit) {
		bool eof;
		char *p = prompt();
		char *line = edit_line(p, complete_cb, &eof);

		free(p);
		if (!line) {
			if (eof)
				break;
			continue;
		}
		if (*line)
			edit_history_add(line);
		handle_line(line, &quit);
		free(line);
	}
	return 0;
}
