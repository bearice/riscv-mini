/* Junos-style CLI: line editor with history, Tab completion and ? help. */
#include "cli.h"

#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>

#define HIST_MAX 100

static char *hist[HIST_MAX];
static int nhist;

bool edit_isatty(void)
{
	return isatty(0) && isatty(1);
}

void edit_history_add(const char *line)
{
	if (!*line || (nhist && !strcmp(hist[nhist - 1], line)))
		return;
	if (nhist == HIST_MAX) {
		free(hist[0]);
		memmove(hist, hist + 1, (HIST_MAX - 1) * sizeof(*hist));
		nhist--;
	}
	hist[nhist++] = xstrdup(line);
}

static void out(const char *s, size_t n)
{
	while (n) {
		ssize_t w = write(1, s, n);

		if (w <= 0)
			return;
		s += w;
		n -= w;
	}
}

static void outs(const char *s)
{
	out(s, strlen(s));
}

static void redraw(const char *prompt, const char *buf, size_t len, size_t pos)
{
	outs("\r");
	outs(prompt);
	out(buf, len);
	outs("\x1b[K");
	for (size_t i = pos; i < len; i++)
		outs("\b");
}

static void show_list(const struct strv *c, const struct strv *h)
{
	size_t w = 0;

	for (int i = 0; i < c->n; i++)
		if (strlen(c->v[i]) > w)
			w = strlen(c->v[i]);
	outs("\r\nPossible completions:\r\n");
	for (int i = 0; i < c->n; i++) {
		char *line = xasprintf("  %-*s %s\r\n", (int)(w < 20 ? 20 : w), c->v[i],
				       h && i < h->n ? h->v[i] : "");
		outs(line);
		free(line);
	}
}

static char *plain_line(const char *prompt, bool *eof)
{
	char buf[4096];
	size_t n;

	fputs(prompt, stdout);
	fflush(stdout);
	if (!fgets(buf, sizeof(buf), stdin)) {
		*eof = true;
		return NULL;
	}
	n = strlen(buf);
	while (n && (buf[n - 1] == '\n' || buf[n - 1] == '\r'))
		buf[--n] = 0;
	return xstrdup(buf);
}

char *edit_line(const char *prompt, complete_fn cb, bool *eof)
{
	struct termios old, raw;
	char buf[4096];
	size_t len = 0, pos = 0;
	int hpos = nhist;
	char *saved = NULL;
	unsigned char prev = 0;

	*eof = false;
	if (!edit_isatty())
		return plain_line(prompt, eof);
	fflush(stdout);
	tcgetattr(0, &old);
	raw = old;
	raw.c_lflag &= ~(ICANON | ECHO | ISIG | IEXTEN);
	raw.c_iflag &= ~(ICRNL | IXON);
	raw.c_cc[VMIN] = 1;
	raw.c_cc[VTIME] = 0;
	tcsetattr(0, TCSAFLUSH, &raw);
	outs(prompt);
	for (;;) {
		unsigned char c;

		if (read(0, &c, 1) != 1) {
			*eof = true;
			break;
		}
		if (c == '\n' && prev == '\r') {	/* CR LF from a terminal program: one Enter */
			prev = 0;
			continue;
		}
		prev = c;
		if (c == '\r' || c == '\n') {
			outs("\r\n");
			break;
		}
		if (c == 3) {	/* ^C: drop the line */
			outs("^C\r\n");
			len = 0;
			break;
		}
		if (c == 4) {	/* ^D: end of input on an empty line */
			if (!len) {
				outs("\r\n");
				*eof = true;
				break;
			}
			if (pos < len) {
				memmove(buf + pos, buf + pos + 1, len - pos - 1);
				len--;
			}
		} else if ((c == 127 || c == 8) && pos && pos == len) {	/* cheap on a serial line */
			pos--;
			len--;
			outs("\b \b");
			continue;
		} else if (c == 127 || c == 8) {
			if (pos) {
				memmove(buf + pos - 1, buf + pos, len - pos);
				pos--;
				len--;
			}
		} else if (c == 1) {
			pos = 0;
		} else if (c == 5) {
			pos = len;
		} else if (c == 2) {
			if (pos)
				pos--;
		} else if (c == 6) {
			if (pos < len)
				pos++;
		} else if (c == 11) {
			len = pos;
		} else if (c == 21) {
			memmove(buf, buf + pos, len - pos);
			len -= pos;
			pos = 0;
		} else if (c == 23) {	/* ^W: previous word */
			size_t s = pos;

			while (s && buf[s - 1] == ' ')
				s--;
			while (s && buf[s - 1] != ' ')
				s--;
			memmove(buf + s, buf + pos, len - pos);
			len -= pos - s;
			pos = s;
		} else if (c == 12) {
			outs("\x1b[H\x1b[2J");
		} else if (c == 27) {
			unsigned char seq[3];

			if (read(0, seq, 1) != 1 || (seq[0] != '[' && seq[0] != 'O') || read(0, seq + 1, 1) != 1)
				continue;
			if (seq[1] >= '0' && seq[1] <= '9') {
				if (read(0, seq + 2, 1) != 1)
					continue;
				if (seq[1] == '3' && seq[2] == '~' && pos < len) {
					memmove(buf + pos, buf + pos + 1, len - pos - 1);
					len--;
				}
			} else if (seq[1] == 'A' || seq[1] == 'B') {
				int to = hpos + (seq[1] == 'A' ? -1 : 1);

				if (to < 0 || to > nhist)
					continue;
				if (hpos == nhist) {
					free(saved);
					saved = xcalloc(1, len + 1);
					memcpy(saved, buf, len);
				}
				hpos = to;
				{
					const char *src = hpos == nhist ? (saved ? saved : "") : hist[hpos];

					len = strlen(src);
					if (len >= sizeof(buf))
						len = sizeof(buf) - 1;
					memcpy(buf, src, len);
					pos = len;
				}
			} else if (seq[1] == 'C') {
				if (pos < len)
					pos++;
			} else if (seq[1] == 'D') {
				if (pos)
					pos--;
			} else if (seq[1] == 'H') {
				pos = 0;
			} else if (seq[1] == 'F') {
				pos = len;
			}
		} else if ((c == '\t' || c == '?') && cb) {
			struct strv cands = { 0 }, helps = { 0 };
			char *common = NULL;

			buf[len] = 0;
			{
				char *upto = xcalloc(1, pos + 1);

				memcpy(upto, buf, pos);
				cb(upto, pos, &cands, &helps, &common);
				free(upto);
			}
			if (c == '\t' && common && *common && len + strlen(common) < sizeof(buf) - 1) {
				size_t add = strlen(common);

				memmove(buf + pos + add, buf + pos, len - pos);
				memcpy(buf + pos, common, add);
				len += add;
				pos += add;
			} else if (cands.n) {
				show_list(&cands, &helps);
			} else if (c == '?') {
				outs("\r\nNo valid completions\r\n");
			}
			free(common);
			sv_free(&cands);
			sv_free(&helps);
		} else if (c >= 32 && c < 127 && len < sizeof(buf) - 1 && pos == len) {
			buf[pos++] = c;
			len++;
			out((char *)&c, 1);
			continue;
		} else if (c >= 32 && c < 127 && len < sizeof(buf) - 1) {
			memmove(buf + pos + 1, buf + pos, len - pos);
			buf[pos++] = c;
			len++;
		}
		redraw(prompt, buf, len, pos);
	}
	tcsetattr(0, TCSAFLUSH, &old);
	free(saved);
	if (*eof && !len)
		return NULL;
	buf[len] = 0;
	return xstrdup(buf);
}

bool ask_yes_no(const char *q)
{
	for (;;) {
		bool eof;
		char *prompt = xasprintf("%s [yes,no] (no) ", q);
		char *a = edit_line(prompt, NULL, &eof);
		bool yes = a && (!strcmp(a, "yes") || !strcmp(a, "y")), no = !a || !*a || !strcmp(a, "no") || !strcmp(a, "n");

		free(prompt);
		free(a);
		if (yes || no || eof)
			return yes;
	}
}
