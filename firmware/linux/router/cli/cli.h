/* Junos-style CLI for the AE350 router: shared declarations. */
#ifndef AE350_CLI_H
#define AE350_CLI_H

#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <sys/types.h>

#define CONFIG_DIR_DEFAULT "/config"
#define N_ROLLBACK 10

/* ---- util.c ---- */
struct strv { char **v; int n, cap; };
void sv_push(struct strv *s, const char *x);
void sv_pushf(struct strv *s, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
void sv_free(struct strv *s);
int sv_find(const struct strv *s, const char *x);
char *xstrdup(const char *s);
char *xasprintf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void *xcalloc(size_t n, size_t sz);
int tokenize(const char *line, struct strv *out, char **err);	/* splits words, "quoted" strings, | */
int natcmp(const char *a, const char *b);
bool parse_prefix(const char *s, int fam, unsigned char *addr, int *plen);	/* fam 0: either */
int addr_family(const char *s);		/* 4, 6 or 0 (address, no length) */
int prefix_family(const char *s);	/* 4, 6 or 0 (address/len) */
bool parse_uint(const char *s, long long min, long long max, long long *out);
int run_argv(char *const argv[], FILE *out, char **errout);	/* waits; returns exit status */
int run_shell(const char *cmd, FILE *out);
const char *config_dir(void);
bool dry_run(void);
char *read_file(const char *path);
int write_file(const char *path, const char *data);	/* durable replace via a temporary file */
int write_tmp(const char *tmp, const char *data);	/* write_file's first half: no rename */
int replace_file(const char *tmp, const char *path);	/* its second half: durable rename */
bool proc_is(pid_t pid, const char *comm);	/* /proc/<pid>/comm is comm */
int write_kfile(const char *path, const char *data);	/* /proc/sys, sysfs, debugfs */
bool path_exists(const char *path);

/* ---- conf.c: schema and configuration tree ---- */
enum stype { S_CONT, S_LIST, S_LEAF, S_FLAG };
enum vtype { V_NONE, V_STR, V_UINT, V_IFD, V_IFL, V_PFX4, V_PFX6, V_PFX, V_ADDR, V_ADDR4, V_ADDR6,
	     V_NH, V_ENUM, V_RIB, V_INST };

#define SF_PRESENCE 1	/* container stays when empty */
#define SF_BARE 2	/* list displayed as "key {" instead of "keyword key {" */
#define SF_LEAFLIST 4	/* list without children shown as keyword [ a b ]; */

struct schema {
	const char *name;
	enum stype t;
	enum vtype v;
	const char *help;
	const struct schema *kids;	/* array terminated by name == NULL */
	const char *const *enums;
	long long min, max;
	unsigned flags;
};

struct node {
	const struct schema *s;
	char *val;		/* list key or leaf value */
	struct node *kids, *next, *parent;
};

extern const struct schema schema_root;

struct node *conf_new(void);
void conf_free(struct node *n);
struct node *conf_dup(const struct node *n);
bool conf_equal(const struct node *a, const struct node *b);
const struct schema *schema_kid(const struct schema *s, const char *tok, bool *ambiguous);
bool value_valid(const struct schema *s, const char *v, char **err);
/* Edit path: tokens from the root to a container or list entry. */
int conf_set(struct node *root, const struct strv *path, char **err);
int conf_delete(struct node *root, const struct strv *path, char **err);
struct node *conf_find(struct node *root, const struct strv *path, char **err);
int path_check(const struct strv *path, bool want_level, char **err);	/* canonicalize keywords */
void conf_show(FILE *f, const struct node *n, int indent);		/* children of n, curly */
void conf_show_set(FILE *f, const struct node *n, const char *prefix);	/* children of n, set lines */
void conf_compare(FILE *f, const struct node *old, const struct node *new, const char *path);
int conf_load_text(struct node *root, const char *text, char **err);	/* curly or set format */
char *conf_text(const struct node *root);
struct node *kid_find(const struct node *n, const char *name, const char *key);
const char *leaf(const struct node *n, const char *name);
bool flag(const struct node *n, const char *name);

/* ---- commit.c ---- */
int commit_check(const struct node *cand, char **err);
int commit_apply(const struct node *old, const struct node *new, FILE *out, char **err);
const char *ifl_to_dev(const struct node *conf, const char *ifl, char *buf, size_t n);
bool unit_native(const struct node *d, const struct node *u);	/* untagged unit of a tagged port */
char *dev_to_ifl(const struct node *conf, const char *dev);	/* malloc'd Junos logical name */
unsigned instance_table(const struct node *conf, const char *inst);
const char *table_instance(const struct node *conf, unsigned table);

/* ---- system.c ---- */
int check_system(const struct node *conf, char **err);
void apply_services(const struct node *old, const struct node *new, FILE *out);
char *prompt_password(FILE *out);
void apply_ntp(const struct node *old, const struct node *new, FILE *out);
char *ntp_running_servers(void);	/* malloc'd, NULL when ntpd is not running */	/* malloc'd crypt(3) string, NULL on mismatch */

/* ---- ops.c ---- */
int op_dispatch(struct strv *words, FILE *out, struct node *active, bool in_config);
void op_complete(const struct strv *words, const char *partial, struct strv *cands, struct strv *helps,
		 const struct node *active);
void phys_names(struct strv *out);
void ifl_names(const struct node *conf, struct strv *out);

/* ---- optics.c: SFP+ module EEPROM/diagnostics through ethtool -m (SFF-8472) ---- */
int optics_show(FILE *out, const char *ifname);			/* show interfaces diagnostics optics */
int optics_inventory(const char *ifname, char *buf, size_t n);	/* one-line module description */

/* ---- edit.c ---- */
typedef void (*complete_fn)(const char *line, size_t cursor, struct strv *cands, struct strv *helps,
			    char **common);
char *edit_line(const char *prompt, complete_fn cb, bool *eof);
void edit_history_add(const char *line);
bool edit_isatty(void);
bool ask_yes_no(const char *q);

/* ---- main.c ---- */
int show_configuration(FILE *out, struct node *conf, const struct strv *path);
extern struct node *g_active, *g_cand;
extern struct strv g_editpath;
extern bool g_config_mode;
int load_active(void);
int do_commit(const char *comment, bool check_only, FILE *out);

#endif
