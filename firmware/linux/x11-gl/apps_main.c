/*
 * Multi-call X11 + OpenGL/GLX applications for AE350 graphical Linux rootfs:
 *   ae350_wm   - minimalist reparenting window manager + TinyCore slate backdrop
 *   xinfo      - X11 display/visual/XShm probe + XPutImage/XGetImage self-check
 *   glxgears   - 3-gear OpenGL/GLX benchmark with SW-TinyGL and HW-GFX3D support
 *   glxmesh    - 1,000-triangle textured Gouraud 3D mesh OpenGL/GLX benchmark
 */
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/XShm.h>

#include "GL/gl.h"
#include "GL/glx.h"
#include "ae350_gfx3d_setup.h"
#include "ae350_gfx3d_uapi.h"

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static uint64_t now_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
}

static unsigned long alloc_rgb_pixel(Display *dpy, int scr,
				     unsigned r8, unsigned g8, unsigned b8)
{
	XColor c;
	Colormap cmap = DefaultColormap(dpy, scr);

	memset(&c, 0, sizeof(c));
	c.red = (unsigned short)(r8 * 257u);
	c.green = (unsigned short)(g8 * 257u);
	c.blue = (unsigned short)(b8 * 257u);
	c.flags = DoRed | DoGreen | DoBlue;
	if (XAllocColor(dpy, cmap, &c))
		return c.pixel;
	return BlackPixel(dpy, scr);
}

/* Verify window framebuffer pixels via XGetImage: returns distinct-color count
 * (capped at 64) and writes FNV-1a checksum to *out_crc. */
static int verify_window_pixels(Display *dpy, Window win, int w, int h,
				uint32_t *out_crc)
{
	XImage *img = XGetImage(dpy, win, 0, 0, (unsigned)w, (unsigned)h,
				AllPlanes, ZPixmap);
	unsigned long seen[64];
	int nseen = 0;
	uint32_t hval = 2166136261u;
	int y, x;

	if (!img) {
		*out_crc = 0u;
		return 0;
	}
	for (y = 0; y < h; y += 2) {
		for (x = 0; x < w; x += 2) {
			unsigned long px = XGetPixel(img, x, y);
			int i, found = 0;

			hval ^= (uint32_t)px;
			hval *= 16777619u;
			for (i = 0; i < nseen; i++) {
				if (seen[i] == px) {
					found = 1;
					break;
				}
			}
			if (!found && nseen < 64)
				seen[nseen++] = px;
		}
	}
	XDestroyImage(img);
	*out_crc = hval;
	return nseen;
}

/* =========================== ae350_wm =========================== */

#define WM_TITLE_H 18
#define WM_BORDER  2
#define WM_MAX_CLIENTS 32

typedef struct {
	Window client;
	Window frame;
	int x, y, w, h;
	char title[64];
} WmClient;

static WmClient g_clients[WM_MAX_CLIENTS];
static volatile int g_wm_conflict = 0;

static int wm_err_handler(Display *dpy, XErrorEvent *ev)
{
	(void)dpy;
	if (ev->error_code == BadAccess)
		g_wm_conflict = 1;
	return 0;
}

static WmClient *wm_find_by_frame(Window f)
{
	for (int i = 0; i < WM_MAX_CLIENTS; i++)
		if (g_clients[i].frame == f && f != None)
			return &g_clients[i];
	return NULL;
}

static WmClient *wm_find_by_client(Window c)
{
	for (int i = 0; i < WM_MAX_CLIENTS; i++)
		if (g_clients[i].client == c && c != None)
			return &g_clients[i];
	return NULL;
}

static void wm_draw_frame(Display *dpy, GC gc, unsigned long fg_bar,
			  unsigned long fg_txt, const WmClient *wc)
{
	XSetForeground(dpy, gc, fg_bar);
	XFillRectangle(dpy, wc->frame, gc, 0, 0,
		       (unsigned)wc->w, WM_TITLE_H);
	XSetForeground(dpy, gc, fg_txt);
	XDrawString(dpy, wc->frame, gc, 6, 13,
		    wc->title, (int)strlen(wc->title));
}

static int run_wm(void)
{
	Display *dpy = XOpenDisplay(NULL);
	int scr;
	Window root;
	GC gc;
	unsigned long bg_desk, bg_frame, fg_bar, fg_txt;
	int cascade = 24;

	if (!dpy) {
		fprintf(stderr, "ae350_wm: cannot open DISPLAY\n");
		return 1;
	}
	scr = DefaultScreen(dpy);
	root = RootWindow(dpy, scr);
	XSetErrorHandler(wm_err_handler);
	XSelectInput(dpy, root, SubstructureRedirectMask | SubstructureNotifyMask | ExposureMask);
	XSync(dpy, False);
	if (g_wm_conflict) {
		fprintf(stderr, "ae350_wm: another WM is active\n");
		return 1;
	}

	bg_desk = alloc_rgb_pixel(dpy, scr, 0x22, 0x38, 0x4D);
	bg_frame = alloc_rgb_pixel(dpy, scr, 0x18, 0x26, 0x35);
	fg_bar = alloc_rgb_pixel(dpy, scr, 0x3A, 0x6E, 0xA5);
	fg_txt = WhitePixel(dpy, scr);
	XSetWindowBackground(dpy, root, bg_desk);
	XClearWindow(dpy, root);
	gc = XCreateGC(dpy, root, 0, NULL);

	printf("AE350_WM READY screen=%dx%d depth=%d\n",
	       DisplayWidth(dpy, scr), DisplayHeight(dpy, scr),
	       DefaultDepth(dpy, scr));
	fflush(stdout);

	for (;;) {
		XEvent ev;
		XNextEvent(dpy, &ev);
		if (ev.type == MapRequest) {
			Window c = ev.xmaprequest.window;
			XWindowAttributes attr;
			WmClient *slot = NULL;
			char *name = NULL;

			if (!XGetWindowAttributes(dpy, c, &attr))
				continue;
			if (attr.override_redirect) {
				XMapWindow(dpy, c);
				continue;
			}
			for (int i = 0; i < WM_MAX_CLIENTS; i++) {
				if (g_clients[i].client == None) {
					slot = &g_clients[i];
					break;
				}
			}
			if (!slot) {
				XMapWindow(dpy, c);
				continue;
			}
			int x = attr.x > 0 ? attr.x : cascade;
			int y = attr.y > 0 ? attr.y : cascade;
			cascade = (cascade + 24) % 96 + 16;
			slot->client = c;
			slot->x = x;
			slot->y = y;
			slot->w = attr.width > 16 ? attr.width : 300;
			slot->h = attr.height > 16 ? attr.height : 240;
			if (XFetchName(dpy, c, &name) && name) {
				snprintf(slot->title, sizeof(slot->title), "%s", name);
				XFree(name);
			} else {
				snprintf(slot->title, sizeof(slot->title), "AE350 App");
			}
			slot->frame = XCreateSimpleWindow(
				dpy, root, x, y,
				(unsigned)slot->w, (unsigned)(slot->h + WM_TITLE_H),
				WM_BORDER, fg_bar, bg_frame);
			XSelectInput(dpy, slot->frame,
				     SubstructureRedirectMask | SubstructureNotifyMask | ExposureMask);
			XAddToSaveSet(dpy, c);
			XReparentWindow(dpy, c, slot->frame, 0, WM_TITLE_H);
			XMapWindow(dpy, c);
			XMapWindow(dpy, slot->frame);
			wm_draw_frame(dpy, gc, fg_bar, fg_txt, slot);
		} else if (ev.type == ConfigureRequest) {
			XConfigureRequestEvent *cr = &ev.xconfigurerequest;
			WmClient *wc = wm_find_by_client(cr->window);
			XWindowChanges ch;
			ch.x = cr->x; ch.y = cr->y;
			ch.width = cr->width; ch.height = cr->height;
			ch.border_width = cr->border_width;
			ch.sibling = cr->above; ch.stack_mode = cr->detail;
			if (wc) {
				if (cr->value_mask & CWWidth) wc->w = cr->width;
				if (cr->value_mask & CWHeight) wc->h = cr->height;
				XResizeWindow(dpy, wc->frame, (unsigned)wc->w,
					      (unsigned)(wc->h + WM_TITLE_H));
				XResizeWindow(dpy, wc->client, (unsigned)wc->w,
					      (unsigned)wc->h);
				wm_draw_frame(dpy, gc, fg_bar, fg_txt, wc);
			} else {
				XConfigureWindow(dpy, cr->window, (unsigned)cr->value_mask, &ch);
			}
		} else if (ev.type == Expose) {
			WmClient *wc = wm_find_by_frame(ev.xexpose.window);
			if (wc)
				wm_draw_frame(dpy, gc, fg_bar, fg_txt, wc);
		} else if (ev.type == UnmapNotify || ev.type == DestroyNotify) {
			Window w = (ev.type == UnmapNotify) ? ev.xunmap.window : ev.xdestroywindow.window;
			WmClient *wc = wm_find_by_client(w);
			if (wc) {
				if (wc->frame != None)
					XDestroyWindow(dpy, wc->frame);
				memset(wc, 0, sizeof(*wc));
			}
		}
	}
}

/* =========================== xinfo =========================== */

static int run_xinfo(void)
{
	Display *dpy = XOpenDisplay(NULL);
	int scr, next = 0, i;
	char **exts;
	Window root, win;
	GC gc;
	uint32_t crc = 0;
	int colors;
	XVisualInfo *vi;
	int glx_attrs[] = { GLX_RGBA, GLX_DOUBLEBUFFER, GLX_DEPTH_SIZE, 16, None };

	if (!dpy) {
		fprintf(stderr, "xinfo: cannot open DISPLAY\n");
		return 1;
	}
	scr = DefaultScreen(dpy);
	root = RootWindow(dpy, scr);
	printf("Display: %s\n", DisplayString(dpy));
	printf("Vendor: %s (release %d)\n", ServerVendor(dpy), VendorRelease(dpy));
	printf("Screen0: %dx%d depth=%d root_visual=0x%lx shm=%d\n",
	       DisplayWidth(dpy, scr), DisplayHeight(dpy, scr),
	       DefaultDepth(dpy, scr),
	       (unsigned long)DefaultVisual(dpy, scr)->visualid,
	       XShmQueryExtension(dpy) ? 1 : 0);

	exts = XListExtensions(dpy, &next);
	printf("Extensions (%d):", next);
	for (i = 0; i < next && i < 12; i++)
		printf(" %s", exts[i]);
	printf("%s\n", next > 12 ? " ..." : "");
	if (exts)
		XFreeExtensionList(exts);

	vi = glXChooseVisual(dpy, scr, glx_attrs);
	if (!vi) {
		fprintf(stderr, "xinfo: glXChooseVisual failed\n");
		XCloseDisplay(dpy);
		return 1;
	}
	printf("GLX visual 0x%lx depth=%d masks=%lx/%lx/%lx\n",
	       (unsigned long)vi->visualid, vi->depth,
	       vi->red_mask, vi->green_mask, vi->blue_mask);
	XFree(vi);

	win = XCreateSimpleWindow(dpy, root, 32, 32, 160, 120, 2,
				  WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XStoreName(dpy, win, "xinfo probe");
	XMapRaised(dpy, win);
	XSync(dpy, False);
	usleep(50000);

	gc = XCreateGC(dpy, win, 0, NULL);
	XSetForeground(dpy, gc, alloc_rgb_pixel(dpy, scr, 240, 40, 40));
	XFillRectangle(dpy, win, gc, 0, 0, 54, 120);
	XSetForeground(dpy, gc, alloc_rgb_pixel(dpy, scr, 40, 240, 40));
	XFillRectangle(dpy, win, gc, 54, 0, 53, 120);
	XSetForeground(dpy, gc, alloc_rgb_pixel(dpy, scr, 40, 80, 240));
	XFillRectangle(dpy, win, gc, 107, 0, 53, 120);
	XSetForeground(dpy, gc, WhitePixel(dpy, scr));
	XDrawString(dpy, win, gc, 20, 64, "AE350 X11 OK", 12);
	XSync(dpy, False);

	colors = verify_window_pixels(dpy, win, 160, 120, &crc);
	XFreeGC(dpy, gc);
	XDestroyWindow(dpy, win);
	XCloseDisplay(dpy);
	if (colors < 3 || crc == 0u) {
		fprintf(stderr, "xinfo: pixel verification failed (colors=%d crc=%08x)\n",
			colors, crc);
		return 1;
	}
	printf("XINFO PASS colors=%d crc=%08x\n", colors, crc);
	return 0;
}

/* =========================== glxgears =========================== */

static void draw_gear(GLfloat inner_radius, GLfloat outer_radius, GLfloat width,
		      GLint teeth, GLfloat tooth_depth)
{
	GLint i;
	GLfloat r0 = inner_radius;
	GLfloat r1 = outer_radius - tooth_depth / 2.0f;
	GLfloat r2 = outer_radius + tooth_depth / 2.0f;
	GLfloat da = 2.0f * (GLfloat)M_PI / (GLfloat)teeth / 4.0f;
	GLfloat angle;

	glShadeModel(GL_FLAT);
	glNormal3f(0.0f, 0.0f, 1.0f);
	glBegin(GL_QUAD_STRIP);
	for (i = 0; i <= teeth; i++) {
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glVertex3f(r0 * cosf(angle), r0 * sinf(angle), width * 0.5f);
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), width * 0.5f);
		if (i < teeth) {
			glVertex3f(r0 * cosf(angle), r0 * sinf(angle), width * 0.5f);
			glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), width * 0.5f);
		}
	}
	glEnd();

	glBegin(GL_QUADS);
	for (i = 0; i < teeth; i++) {
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), width * 0.5f);
		glVertex3f(r2 * cosf(angle + da), r2 * sinf(angle + da), width * 0.5f);
		glVertex3f(r2 * cosf(angle + 2 * da), r2 * sinf(angle + 2 * da), width * 0.5f);
		glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), width * 0.5f);
	}
	glEnd();

	glNormal3f(0.0f, 0.0f, -1.0f);
	glBegin(GL_QUAD_STRIP);
	for (i = 0; i <= teeth; i++) {
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), -width * 0.5f);
		glVertex3f(r0 * cosf(angle), r0 * sinf(angle), -width * 0.5f);
		if (i < teeth) {
			glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), -width * 0.5f);
			glVertex3f(r0 * cosf(angle), r0 * sinf(angle), -width * 0.5f);
		}
	}
	glEnd();

	glBegin(GL_QUADS);
	for (i = 0; i < teeth; i++) {
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), -width * 0.5f);
		glVertex3f(r2 * cosf(angle + 2 * da), r2 * sinf(angle + 2 * da), -width * 0.5f);
		glVertex3f(r2 * cosf(angle + da), r2 * sinf(angle + da), -width * 0.5f);
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), -width * 0.5f);
	}
	glEnd();

	glBegin(GL_QUAD_STRIP);
	for (i = 0; i < teeth; i++) {
		GLfloat u, v, len;
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), width * 0.5f);
		glVertex3f(r1 * cosf(angle), r1 * sinf(angle), -width * 0.5f);
		u = r2 * cosf(angle + da) - r1 * cosf(angle);
		v = r2 * sinf(angle + da) - r1 * sinf(angle);
		len = sqrtf(u * u + v * v);
		u /= len; v /= len;
		glNormal3f(v, -u, 0.0f);
		glVertex3f(r2 * cosf(angle + da), r2 * sinf(angle + da), width * 0.5f);
		glVertex3f(r2 * cosf(angle + da), r2 * sinf(angle + da), -width * 0.5f);
		glNormal3f(cosf(angle), sinf(angle), 0.0f);
		glVertex3f(r2 * cosf(angle + 2 * da), r2 * sinf(angle + 2 * da), width * 0.5f);
		glVertex3f(r2 * cosf(angle + 2 * da), r2 * sinf(angle + 2 * da), -width * 0.5f);
		u = r1 * cosf(angle + 3 * da) - r2 * cosf(angle + 2 * da);
		v = r1 * sinf(angle + 3 * da) - r2 * sinf(angle + 2 * da);
		glNormal3f(v, -u, 0.0f);
		glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), width * 0.5f);
		glVertex3f(r1 * cosf(angle + 3 * da), r1 * sinf(angle + 3 * da), -width * 0.5f);
		glNormal3f(cosf(angle), sinf(angle), 0.0f);
	}
	glVertex3f(r1 * cosf(0), r1 * sinf(0), width * 0.5f);
	glVertex3f(r1 * cosf(0), r1 * sinf(0), -width * 0.5f);
	glEnd();

	glShadeModel(GL_SMOOTH);
	glBegin(GL_QUAD_STRIP);
	for (i = 0; i <= teeth; i++) {
		angle = (GLfloat)i * 2.0f * (GLfloat)M_PI / (GLfloat)teeth;
		glNormal3f(-cosf(angle), -sinf(angle), 0.0f);
		glVertex3f(r0 * cosf(angle), r0 * sinf(angle), -width * 0.5f);
		glVertex3f(r0 * cosf(angle), r0 * sinf(angle), width * 0.5f);
	}
	glEnd();
}

static int run_glxgears(int argc, char **argv)
{
	int frames = 30, w = 300, h = 300;
	Display *dpy;
	int scr;
	XVisualInfo *vi;
	Window win;
	GLXContext ctx;
	int attrs[] = { GLX_RGBA, GLX_DOUBLEBUFFER, GLX_DEPTH_SIZE, 16, None };
	static const GLfloat light_pos[4] = { 5.0f, 5.0f, 10.0f, 0.0f };
	static const GLfloat red[4]   = { 0.85f, 0.15f, 0.10f, 1.0f };
	static const GLfloat green[4] = { 0.15f, 0.85f, 0.25f, 1.0f };
	static const GLfloat blue[4]  = { 0.20f, 0.35f, 0.95f, 1.0f };
	GLfloat angle = 0.0f;
	uint64_t t0;
	int f;

	for (int i = 1; i < argc; i++) {
		if (strcmp(argv[i], "--frames") == 0 && i + 1 < argc)
			frames = atoi(argv[++i]);
		else if (strcmp(argv[i], "--size") == 0 && i + 1 < argc)
			sscanf(argv[++i], "%dx%d", &w, &h);
	}

	dpy = XOpenDisplay(NULL);
	if (!dpy) {
		fprintf(stderr, "glxgears: cannot open DISPLAY\n");
		return 1;
	}
	scr = DefaultScreen(dpy);
	vi = glXChooseVisual(dpy, scr, attrs);
	if (!vi) {
		fprintf(stderr, "glxgears: no suitable GLX visual\n");
		return 1;
	}
	win = XCreateSimpleWindow(dpy, RootWindow(dpy, scr), 40, 40,
				  (unsigned)w, (unsigned)h, 2,
				  WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XStoreName(dpy, win, "glxgears (TinyGL)");
	XMapRaised(dpy, win);
	XSync(dpy, False);

	ctx = glXCreateContext(dpy, vi, NULL, True);
	XFree(vi);
	if (!ctx || !glXMakeCurrent(dpy, win, ctx)) {
		fprintf(stderr, "glxgears: glXMakeCurrent failed\n");
		return 1;
	}

	glViewport(0, 0, w, h);
	glMatrixMode(GL_PROJECTION);
	glLoadIdentity();
	GLfloat ar = (GLfloat)h / (GLfloat)w;
	glFrustum(-1.0, 1.0, -ar, ar, 5.0, 60.0);
	glMatrixMode(GL_MODELVIEW);
	glLoadIdentity();
	glTranslatef(0.0f, 0.0f, -40.0f);

	glClearColor(0.04f, 0.06f, 0.12f, 1.0f);
	glEnable(GL_CULL_FACE);
	glEnable(GL_LIGHTING);
	glEnable(GL_LIGHT0);
	glEnable(GL_DEPTH_TEST);
	glEnable(GL_NORMALIZE);
	glLightfv(GL_LIGHT0, GL_POSITION, light_pos);

	t0 = now_ms();
	for (f = 0; frames == 0 || f < frames; f++) {
		angle = (GLfloat)f * 3.0f;
		glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);

		glPushMatrix();
		glRotatef(20.0f, 1.0f, 0.0f, 0.0f);
		glRotatef(30.0f, 0.0f, 1.0f, 0.0f);

		glPushMatrix();
		glTranslatef(-3.0f, -2.0f, 0.0f);
		glRotatef(angle, 0.0f, 0.0f, 1.0f);
		glMaterialfv(GL_FRONT, GL_AMBIENT_AND_DIFFUSE, red);
		draw_gear(1.0f, 4.0f, 1.0f, 20, 0.7f);
		glPopMatrix();

		glPushMatrix();
		glTranslatef(3.1f, -2.0f, 0.0f);
		glRotatef(-2.0f * angle - 9.0f, 0.0f, 0.0f, 1.0f);
		glMaterialfv(GL_FRONT, GL_AMBIENT_AND_DIFFUSE, green);
		draw_gear(0.5f, 2.0f, 2.0f, 10, 0.7f);
		glPopMatrix();

		glPushMatrix();
		glTranslatef(-3.1f, 4.2f, 0.0f);
		glRotatef(-2.0f * angle - 25.0f, 0.0f, 0.0f, 1.0f);
		glMaterialfv(GL_FRONT, GL_AMBIENT_AND_DIFFUSE, blue);
		draw_gear(1.3f, 2.0f, 0.5f, 10, 0.7f);
		glPopMatrix();

		glPopMatrix();
		glXSwapBuffers(dpy, win);
	}

	/* Async GFX3D: the timed frames include the last one's completion. */
	glFinish();
	uint64_t dt = now_ms() - t0;
	if (dt == 0) dt = 1;
	double fps = (double)f * 1000.0 / (double)dt;
	uint32_t crc = 0;
	int colors = verify_window_pixels(dpy, win, w, h, &crc);
	const char *backend = ae350_glx_backend_name();
	unsigned long hw_px = ae350_glx_last_pixels_out();
	unsigned long hw_cyc = ae350_glx_last_hw_cycles();

	glXMakeCurrent(dpy, 0, NULL);
	glXDestroyContext(dpy, ctx);
	XDestroyWindow(dpy, win);
	XCloseDisplay(dpy);

	if (colors < 8 || crc == 0u) {
		fprintf(stderr, "glxgears: rendered frame looks blank (colors=%d crc=%08x)\n",
			colors, crc);
		return 1;
	}
	printf("GLXGEARS PASS backend=%s frames=%d elapsed_ms=%llu fps=%.2f crc=%08x colors=%d hw_pixels=%lu hw_cycles=%lu\n",
	       backend, f, (unsigned long long)dt, fps, crc, colors, hw_px, hw_cyc);
	return 0;
}

/* =========================== glxmesh =========================== */

#define MESH_COLS 20
#define MESH_ROWS 25

typedef struct {
	float x, y, z;
	float nx, ny, nz;
	float u, v;
} MeshVert;

static MeshVert g_mesh[(MESH_ROWS + 1) * (MESH_COLS + 1)];
static uint16_t g_tex[64 * 64];

static void build_mesh_texture(void)
{
	for (int y = 0; y < 64; y++) {
		for (int x = 0; x < 64; x++) {
			int chk = ((x >> 3) ^ (y >> 3)) & 1;
			int r = chk ? (24 + (x >> 3)) : (8 + (y >> 3));
			int g = chk ? (48 + (y >> 2)) : (20 + (x >> 2));
			int b = chk ? 31 : (12 + ((x + y) >> 3));
			if (r > 31) r = 31;
			if (g > 63) g = 63;
			if (b > 31) b = 31;
			g_tex[y * 64 + x] = (uint16_t)((r << 11) | (g << 5) | b);
		}
	}
}

static void build_wave_mesh(void)
{
	for (int j = 0; j <= MESH_ROWS; j++) {
		float v = (float)j / (float)MESH_ROWS;
		float y = (v - 0.5f) * 3.0f;
		for (int i = 0; i <= MESH_COLS; i++) {
			float u = (float)i / (float)MESH_COLS;
			float x = (u - 0.5f) * 3.6f;
			float r = sqrtf(x * x + y * y);
			float z = 0.42f * cosf(r * 2.5f) * expf(-0.18f * r * r);
			float dr = -0.42f * (2.5f * sinf(r * 2.5f) + 0.36f * r * cosf(r * 2.5f)) *
				   expf(-0.18f * r * r);
			float dzdx = (r > 1e-4f) ? (dr * x / r) : 0.0f;
			float dzdy = (r > 1e-4f) ? (dr * y / r) : 0.0f;
			float nx = -dzdx, ny = -dzdy, nz = 1.0f;
			float inv = 1.0f / sqrtf(nx * nx + ny * ny + nz * nz);
			MeshVert *mv = &g_mesh[j * (MESH_COLS + 1) + i];
			mv->x = x; mv->y = y; mv->z = z;
			mv->nx = nx * inv; mv->ny = ny * inv; mv->nz = nz * inv;
			mv->u = u * 2.0f; mv->v = v * 2.0f;
		}
	}
}

static int run_glxmesh(int argc, char **argv)
{
	int frames = 20, w = 320, h = 240;
	Display *dpy;
	int scr;
	XVisualInfo *vi;
	Window win;
	GLXContext ctx;
	int attrs[] = { GLX_RGBA, GLX_DOUBLEBUFFER, GLX_DEPTH_SIZE, 16, None };
	static const GLfloat light_pos[4] = { 1.5f, 2.0f, 3.0f, 0.0f };
	static const GLfloat white[4]     = { 0.95f, 0.95f, 0.95f, 1.0f };
	GLuint tex_id = 0;
	uint64_t t0;
	int f;

	for (int i = 1; i < argc; i++) {
		if (strcmp(argv[i], "--frames") == 0 && i + 1 < argc)
			frames = atoi(argv[++i]);
		else if (strcmp(argv[i], "--size") == 0 && i + 1 < argc)
			sscanf(argv[++i], "%dx%d", &w, &h);
	}

	build_mesh_texture();
	build_wave_mesh();

	dpy = XOpenDisplay(NULL);
	if (!dpy) {
		fprintf(stderr, "glxmesh: cannot open DISPLAY\n");
		return 1;
	}
	scr = DefaultScreen(dpy);
	vi = glXChooseVisual(dpy, scr, attrs);
	if (!vi) {
		fprintf(stderr, "glxmesh: no suitable GLX visual\n");
		return 1;
	}
	win = XCreateSimpleWindow(dpy, RootWindow(dpy, scr), 80, 70,
				  (unsigned)w, (unsigned)h, 2,
				  WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XStoreName(dpy, win, "glxmesh 1K-tri (TinyGL)");
	XMapRaised(dpy, win);
	XSync(dpy, False);

	ctx = glXCreateContext(dpy, vi, NULL, True);
	XFree(vi);
	if (!ctx || !glXMakeCurrent(dpy, win, ctx)) {
		fprintf(stderr, "glxmesh: glXMakeCurrent failed\n");
		return 1;
	}

	glViewport(0, 0, w, h);
	glMatrixMode(GL_PROJECTION);
	glLoadIdentity();
	gluPerspective(45.0, (double)w / (double)h, 0.5, 20.0);
	glMatrixMode(GL_MODELVIEW);
	glClearColor(0.08f, 0.12f, 0.20f, 1.0f);
	glEnable(GL_DEPTH_TEST);
	glEnable(GL_LIGHTING);
	glEnable(GL_LIGHT0);
	glLightfv(GL_LIGHT0, GL_POSITION, light_pos);
	glMaterialfv(GL_FRONT, GL_DIFFUSE, white);
	glShadeModel(GL_SMOOTH);
	glEnable(GL_TEXTURE_2D);
	glGenTextures(1, &tex_id);
	glBindTexture(GL_TEXTURE_2D, tex_id);
	glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB, 64, 64, 0,
		     GL_RGB, GL_UNSIGNED_SHORT_5_6_5, g_tex);
	glTexEnvi(GL_TEXTURE_ENV, GL_TEXTURE_ENV_MODE, GL_MODULATE);

	t0 = now_ms();
	for (f = 0; frames == 0 || f < frames; f++) {
		glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
		glLoadIdentity();
		glTranslatef(0.0f, 0.0f, -4.4f);
		glRotatef(38.0f, 1.0f, 0.0f, 0.0f);
		glRotatef((GLfloat)f * 4.5f, 0.0f, 0.0f, 1.0f);

		glBegin(GL_TRIANGLES);
		for (int j = 0; j < MESH_ROWS; j++) {
			for (int i = 0; i < MESH_COLS; i++) {
				const MeshVert *v00 = &g_mesh[j * (MESH_COLS + 1) + i];
				const MeshVert *v10 = &g_mesh[j * (MESH_COLS + 1) + i + 1];
				const MeshVert *v01 = &g_mesh[(j + 1) * (MESH_COLS + 1) + i];
				const MeshVert *v11 = &g_mesh[(j + 1) * (MESH_COLS + 1) + i + 1];

				glTexCoord2f(v00->u, v00->v); glNormal3f(v00->nx, v00->ny, v00->nz); glVertex3f(v00->x, v00->y, v00->z);
				glTexCoord2f(v10->u, v10->v); glNormal3f(v10->nx, v10->ny, v10->nz); glVertex3f(v10->x, v10->y, v10->z);
				glTexCoord2f(v11->u, v11->v); glNormal3f(v11->nx, v11->ny, v11->nz); glVertex3f(v11->x, v11->y, v11->z);

				glTexCoord2f(v00->u, v00->v); glNormal3f(v00->nx, v00->ny, v00->nz); glVertex3f(v00->x, v00->y, v00->z);
				glTexCoord2f(v11->u, v11->v); glNormal3f(v11->nx, v11->ny, v11->nz); glVertex3f(v11->x, v11->y, v11->z);
				glTexCoord2f(v01->u, v01->v); glNormal3f(v01->nx, v01->ny, v01->nz); glVertex3f(v01->x, v01->y, v01->z);
			}
		}
		glEnd();
		glXSwapBuffers(dpy, win);
	}

	/* Async GFX3D: the timed frames include the last one's completion. */
	glFinish();
	uint64_t dt = now_ms() - t0;
	if (dt == 0) dt = 1;
	double fps = (double)f * 1000.0 / (double)dt;
	uint32_t crc = 0;
	int colors = verify_window_pixels(dpy, win, w, h, &crc);
	const char *backend = ae350_glx_backend_name();
	unsigned long hw_px = ae350_glx_last_pixels_out();
	unsigned long hw_cyc = ae350_glx_last_hw_cycles();

	glXMakeCurrent(dpy, 0, NULL);
	glXDestroyContext(dpy, ctx);
	XDestroyWindow(dpy, win);
	XCloseDisplay(dpy);

	if (colors < 8 || crc == 0u) {
		fprintf(stderr, "glxmesh: rendered frame looks blank (colors=%d crc=%08x)\n",
			colors, crc);
		return 1;
	}
	printf("GLXMESH PASS backend=%s tris=1000 frames=%d elapsed_ms=%llu fps=%.2f crc=%08x colors=%d hw_pixels=%lu hw_cycles=%lu\n",
	       backend, f, (unsigned long long)dt, fps, crc, colors, hw_px, hw_cyc);
	return 0;
}

/* =========================== gfx3d_v2_test =========================== */

static int v2_submit_raw(int fd, uint32_t w, uint32_t h, const void *buf,
			 uint32_t bytes, uint32_t flags, uint32_t present_en,
			 uint32_t sx, uint32_t sy, uint32_t dx, uint32_t dy,
			 uint32_t pw, uint32_t ph,
			 struct ae350_gfx3d_submit_cmdlist *out)
{
	struct ae350_gfx3d_submit_cmdlist req;

	memset(&req, 0, sizeof(req));
	req.width = w;
	req.height = h;
	req.cmd_bytes = bytes;
	req.flags = flags;
	req.cmd_ptr = (uint64_t)(uintptr_t)buf;
	req.present_en = present_en;
	req.present_src_x = sx;
	req.present_src_y = sy;
	req.present_dst_x = dx;
	req.present_dst_y = dy;
	req.present_w = pw;
	req.present_h = ph;
	if (ioctl(fd, AE350_GFX3D_IOC_SUBMIT_CMDLIST, &req) != 0)
		return -errno;
	if (out)
		*out = req;
	return 0;
}

static uint32_t v2_crc_rect_rgb565(const uint16_t *base, uint32_t w, uint32_t h,
				     uint32_t stride_px, uint16_t *min_px,
				     uint16_t *max_px)
{
	uint32_t hval = 2166136261u;
	uint16_t lo = 0xFFFFu, hi = 0u;
	uint32_t y, x;

	for (y = 0; y < h; y++) {
		const uint16_t *row = base + y * stride_px;
		for (x = 0; x < w; x++) {
			uint16_t px = row[x];
			if (px < lo) lo = px;
			if (px > hi) hi = px;
			hval ^= (uint32_t)px;
			hval *= 16777619u;
		}
	}
	if (min_px) *min_px = lo;
	if (max_px) *max_px = hi;
	return hval;
}

static void v2_wait_mapped(Display *dpy, Window root, Window win)
{
	uint64_t deadline = now_ms() + 1000ULL;

	while (now_ms() < deadline) {
		XWindowAttributes attr;
		Window r = None, parent = None, *children = NULL;
		unsigned int nchild = 0u;

		XSync(dpy, False);
		if (XQueryTree(dpy, win, &r, &parent, &children, &nchild)) {
			if (children)
				XFree(children);
			if (parent != None && parent != root &&
			    XGetWindowAttributes(dpy, win, &attr) &&
			    attr.map_state == IsViewable) {
				usleep(40000);
				XSync(dpy, False);
				return;
			}
		}
		usleep(10000);
	}
	XSync(dpy, False);
}

static int v2_verify_rect_pixels(Display *dpy, Drawable d, int rx, int ry,
				 int w, int h, uint32_t *out_crc)
{
	XImage *img = XGetImage(dpy, d, rx, ry, (unsigned)w, (unsigned)h,
				AllPlanes, ZPixmap);
	unsigned long seen[64];
	int nseen = 0;
	uint32_t hval = 2166136261u;
	int y, x;

	if (!img) {
		*out_crc = 0u;
		return 0;
	}
	for (y = 0; y < h; y += 2) {
		for (x = 0; x < w; x += 2) {
			unsigned long px = XGetPixel(img, x, y);
			int i, found = 0;

			hval ^= (uint32_t)px;
			hval *= 16777619u;
			for (i = 0; i < nseen; i++) {
				if (seen[i] == px) {
					found = 1;
					break;
				}
			}
			if (!found && nseen < 64)
				seen[nseen++] = px;
		}
	}
	XDestroyImage(img);
	*out_crc = hval;
	return nseen;
}

static int test_v2_security(void)
{
	int fd, fb_fd, i, rc;
	struct ae350_gfx3d_info info;
	void *m0 = MAP_FAILED, *m1 = MAP_FAILED;
	uint8_t *probe = MAP_FAILED;
	size_t shift = 0;
	uint32_t cmd[256];
	Ae350G3dCmdBuf cb;
	uint16_t lo = 0, hi = 0;
	int extra_fds[8];

	fd = open("/dev/ae350-gfx3d", O_RDWR);
	if (fd < 0) {
		fprintf(stderr, "SEC FAIL: open failed (%d)\n", errno);
		return 1;
	}
	if (ioctl(fd, AE350_GFX3D_IOC_INFO, &info) != 0 ||
	    info.version != AE350_GFX3D_ABI_VERSION ||
	    info.hw_version != 2u ||
	    info.max_width != 640u || info.max_height != 480u ||
	    info.cmd_max_bytes != AE350_GFX3D_USER_CMD_MAX_BYTES ||
	    info.color_mmap_bytes < 640u * 480u * 2u) {
		fprintf(stderr, "SEC FAIL: invalid IOC_INFO ver=%u hw=%u cmd=%u mmap=%u\n",
			info.version, info.hw_version, info.cmd_max_bytes,
			info.color_mmap_bytes);
		close(fd);
		return 1;
	}

	/* mmap negative checks */
	if (mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0) != MAP_FAILED ||
	    errno != EACCES) {
		fprintf(stderr, "SEC FAIL: writable mmap was not rejected EACCES\n");
		close(fd);
		return 1;
	}
	if (mmap(NULL, 4096, PROT_READ, MAP_SHARED, fd, 4096) != MAP_FAILED ||
	    errno != EINVAL) {
		fprintf(stderr, "SEC FAIL: nonzero offset mmap not rejected EINVAL\n");
		close(fd);
		return 1;
	}
	if (mmap(NULL, info.color_mmap_bytes + 4096u, PROT_READ, MAP_SHARED, fd, 0) != MAP_FAILED ||
	    errno != EINVAL) {
		fprintf(stderr, "SEC FAIL: oversized mmap not rejected EINVAL\n");
		close(fd);
		return 1;
	}

	m0 = mmap(NULL, info.color_mmap_bytes, PROT_READ, MAP_SHARED, fd, 0);
	if (m0 == MAP_FAILED) {
		fprintf(stderr, "SEC FAIL: read-only mmap failed (%d)\n", errno);
		close(fd);
		return 1;
	}
	if (mprotect(m0, 4096, PROT_READ | PROT_WRITE) == 0 || errno != EACCES) {
		fprintf(stderr, "SEC FAIL: mprotect RW succeeded or wrong errno (%d)\n", errno);
		munmap(m0, info.color_mmap_bytes);
		close(fd);
		return 1;
	}

	/* Create opposite bit-12 4K-aligned mapping to test L1D invalidation cleanly. */
	probe = (uint8_t *)mmap(NULL, info.color_mmap_bytes + 4096u,
				PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (probe == MAP_FAILED) {
		fprintf(stderr, "SEC FAIL: probe mmap failed\n");
		munmap(m0, info.color_mmap_bytes);
		close(fd);
		return 1;
	}
	shift = ((((uintptr_t)probe ^ (uintptr_t)m0) >> 12) & 1u) ? 0u : 4096u;
	m1 = mmap(probe + shift, info.color_mmap_bytes, PROT_READ,
		  MAP_SHARED | MAP_FIXED, fd, 0);
	if (m1 == MAP_FAILED) {
		fprintf(stderr, "SEC FAIL: fixed opposite-parity mmap failed (%d)\n", errno);
		munmap(probe, info.color_mmap_bytes + 4096u);
		munmap(m0, info.color_mmap_bytes);
		close(fd);
		return 1;
	}
	if (shift == 0u)
		munmap(probe + info.color_mmap_bytes, 4096u);
	else
		munmap(probe, 4096u);

	/* Frame 1: Red 0xF800 -> check both m0 and m1 */
	ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
	ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0xF800u, 0xFFFFu, 1, 1);
	if (v2_submit_raw(fd, 32, 32, cmd, ae350_g3d_cmdbuf_bytes(&cb),
			  0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
		fprintf(stderr, "SEC FAIL: Frame 1 Red submit failed\n");
		goto sec_err;
	}
	v2_crc_rect_rgb565((const uint16_t *)m0, 32, 32, 32, &lo, &hi);
	if (lo != 0xF800u || hi != 0xF800u) {
		fprintf(stderr, "SEC FAIL: Frame 1 m0 stale lo=%04x hi=%04x\n", lo, hi);
		goto sec_err;
	}
	v2_crc_rect_rgb565((const uint16_t *)m1, 32, 32, 32, &lo, &hi);
	if (lo != 0xF800u || hi != 0xF800u) {
		fprintf(stderr, "SEC FAIL: Frame 1 m1 stale lo=%04x hi=%04x\n", lo, hi);
		goto sec_err;
	}

	/* Frame 2: Green 0x07E0 -> check both m0 and m1 (catches VIPT alias) */
	ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
	ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0x07E0u, 0xFFFFu, 1, 1);
	if (v2_submit_raw(fd, 32, 32, cmd, ae350_g3d_cmdbuf_bytes(&cb),
			  0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
		fprintf(stderr, "SEC FAIL: Frame 2 Green submit failed\n");
		goto sec_err;
	}
	v2_crc_rect_rgb565((const uint16_t *)m0, 32, 32, 32, &lo, &hi);
	if (lo != 0x07E0u || hi != 0x07E0u) {
		fprintf(stderr, "SEC FAIL: Frame 2 m0 stale lo=%04x hi=%04x\n", lo, hi);
		goto sec_err;
	}
	v2_crc_rect_rgb565((const uint16_t *)m1, 32, 32, 32, &lo, &hi);
	if (lo != 0x07E0u || hi != 0x07E0u) {
		fprintf(stderr, "SEC FAIL: Frame 2 m1 stale lo=%04x hi=%04x\n", lo, hi);
		goto sec_err;
	}

	/* Negative opcode, length, truncation, reserved bit, bounds checks */
	{
		static const uint32_t bad_ops[4] = { 1u, 5u, 6u, 7u };
		for (i = 0; i < 4; i++) {
			memset(cmd, 0, 64);
			cmd[0] = bad_ops[i];
			if (v2_submit_raw(fd, 32, 32, cmd, 32, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
				fprintf(stderr, "SEC FAIL: opcode %u not rejected\n", bad_ops[i]);
				goto sec_err;
			}
		}
	}
	if (v2_submit_raw(fd, 32, 32, cmd, 0, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, 16, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, info.cmd_max_bytes + 32u,
			  0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: cmd_bytes validation failed\n");
		goto sec_err;
	}

	/* Truncated CMD_TRAP_RGB (32B) and CMD_TRAP_TEX (64B) */
	memset(cmd, 0, 128);
	cmd[0] = AE350_G3D_CMD_TRAP_RGB | (4u << 20);
	if (v2_submit_raw(fd, 32, 32, cmd, 32, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: truncated TRAP_RGB not rejected\n");
		goto sec_err;
	}
	cmd[0] = AE350_G3D_CMD_TRAP_TEX | (4u << 20);
	if (v2_submit_raw(fd, 32, 32, cmd, 64, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: truncated TRAP_TEX not rejected\n");
		goto sec_err;
	}

	/* TRAP_RGB forbidden persp/ov_tex/w15/OOB y */
	memset(cmd, 0, 64);
	cmd[0] = AE350_G3D_CMD_TRAP_RGB | ((AE350_G3D_TRAP_PERSP) << 4) | (1u << 20);
	if (v2_submit_raw(fd, 32, 32, cmd, 64, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: TRAP_RGB persp_en not rejected\n");
		goto sec_err;
	}
	cmd[0] = AE350_G3D_CMD_TRAP_RGB | (1u << 20);
	cmd[15] = 1u;
	if (v2_submit_raw(fd, 32, 32, cmd, 64, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: TRAP_RGB W15!=0 not rejected\n");
		goto sec_err;
	}
	cmd[15] = 0u;
	cmd[0] = AE350_G3D_CMD_TRAP_RGB | (30u << 8) | (4u << 20);
	if (v2_submit_raw(fd, 32, 32, cmd, 64, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: TRAP_RGB y_start+y_count OOB not rejected\n");
		goto sec_err;
	}

	/* OOB CMD_CLEAR and reserved bits */
	ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
	ae350_g3d_emit_clear(&cb, 24, 0, 16, 16, 0xFFFFu, 0xFFFFu, 1, 0);
	if (v2_submit_raw(fd, 32, 32, cmd, 32, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: OOB CMD_CLEAR not rejected\n");
		goto sec_err;
	}
	cmd[0] = AE350_G3D_CMD_CLEAR | (1u << 6);
	cmd[1] = 0; cmd[2] = (1u << 16) | 1u;
	if (v2_submit_raw(fd, 32, 32, cmd, 32, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: CMD_CLEAR reserved bit not rejected\n");
		goto sec_err;
	}

	/* Direct BLIT auth, src/dst bounds & overflow checks */
	ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
	ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0x001Fu, 0xFFFFu, 1, 1);
	if (v2_submit_raw(fd, 32, 32, cmd, 32, 0, 1, 0, 0, 0, 0, 32, 32, NULL) != -EACCES) {
		fprintf(stderr, "SEC FAIL: unflagged present_en not rejected EACCES\n");
		goto sec_err;
	}
	if (v2_submit_raw(fd, 32, 32, cmd, 32, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
			  1, 0, 0, 0, 0, 0, 32, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, 32, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
			  1, 16, 0, 0, 0, 32, 32, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, 32, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
			  1, 0xFFFFFFFFu, 0, 0, 0, 16, 16, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, 32, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
			  1, 0, 0, info.fb_width - 8u, 0, 16, 16, NULL) != -EINVAL ||
	    v2_submit_raw(fd, 32, 32, cmd, 32, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
			  1, 0, 0, 0, 0xFFFFFFFFu, 16, 16, NULL) != -EINVAL) {
		fprintf(stderr, "SEC FAIL: direct BLIT bounds/overflow not rejected EINVAL\n");
		goto sec_err;
	}

	/* Early user CMD_END truncation (offscreen): blue before END, red & illegal_op after */
	ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
	ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0x001Fu, 0xFFFFu, 1, 1);
	ae350_g3d_emit_end(&cb);
	ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0xF800u, 0xFFFFu, 1, 1);
	cmd[24] = 7u; /* illegal op after END */
	if (v2_submit_raw(fd, 32, 32, cmd, 128, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
		fprintf(stderr, "SEC FAIL: early CMD_END truncation submit failed\n");
		goto sec_err;
	}
	v2_crc_rect_rgb565((const uint16_t *)m0, 32, 32, 32, &lo, &hi);
	if (lo != 0x001Fu || hi != 0x001Fu) {
		fprintf(stderr, "SEC FAIL: early CMD_END did not truncate trailing red clear\n");
		goto sec_err;
	}

	/* Early user CMD_END + kernel BLIT tail verification on /dev/fb0 */
	if (info.fb_format == 0u && info.fb_width >= 64u && info.fb_height >= 48u) {
		uint32_t dx = (info.fb_width - 48u) & ~15u;
		uint32_t dy = info.fb_height - 40u;

		ae350_g3d_cmdbuf_init(&cb, cmd, sizeof(cmd));
		ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0xFFE0u, 0xFFFFu, 1, 1);
		ae350_g3d_emit_end(&cb);
		cmd[16] = 7u; /* illegal op after END */
		if (v2_submit_raw(fd, 32, 32, cmd, 96, AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE,
				  1, 0, 0, dx, dy, 32, 32, NULL) != 0) {
			fprintf(stderr, "SEC FAIL: early CMD_END + BLIT tail failed\n");
			goto sec_err;
		}
		fb_fd = open("/dev/fb0", O_RDONLY);
		if (fb_fd >= 0) {
			uint16_t rowbuf[32];
			for (uint32_t r = 0; r < 32u; r++) {
				off_t off = (off_t)(((dy + r) * info.fb_width + dx) * 2u);
				if (pread(fb_fd, rowbuf, sizeof(rowbuf), off) != (ssize_t)sizeof(rowbuf)) {
					fprintf(stderr, "SEC FAIL: /dev/fb0 pread failed\n");
					close(fb_fd);
					goto sec_err;
				}
				for (uint32_t c = 0; c < 32u; c++) {
					if (rowbuf[c] != 0xFFE0u) {
						fprintf(stderr, "SEC FAIL: BLIT tail mismatch got=%04x exp=FFE0\n",
							rowbuf[c]);
						close(fb_fd);
						goto sec_err;
					}
				}
			}
			close(fb_fd);
		}
	}

	/* Zero-TOCTOU shared-page race check */
	{
		volatile uint32_t *sh = (volatile uint32_t *)mmap(
			NULL, 4096, PROT_READ | PROT_WRITE,
			MAP_SHARED | MAP_ANONYMOUS, -1, 0);
		uint32_t w0_good, w0_bad;
		pid_t pid;

		if (sh == MAP_FAILED) {
			fprintf(stderr, "SEC FAIL: TOCTOU shared mmap failed\n");
			goto sec_err;
		}
		ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)sh, 4096);
		ae350_g3d_emit_clear(&cb, 0, 0, 32, 32, 0x07FFu, 0xFFFFu, 1, 1);
		w0_good = sh[0];
		w0_bad = (w0_good & ~0xFu) | 1u;
		sh[16] = 0u;
		pid = fork();
		if (pid < 0) {
			munmap((void *)sh, 4096);
			goto sec_err;
		}
		if (pid == 0) {
			uint32_t iter = 0u;
			while (!sh[16]) {
				sh[0] = (iter & 1u) ? w0_bad : w0_good;
				__asm__ volatile("" ::: "memory");
				iter++;
			}
			_exit(0);
		}
		for (i = 0; i < 60; i++) {
			rc = v2_submit_raw(fd, 32, 32, (const void *)(uintptr_t)sh,
					   32, 0, 0, 0, 0, 0, 0, 0, 0, NULL);
			if (rc != 0 && rc != -EINVAL) {
				uint32_t sh0 = sh[0];
				sh[16] = 1u;
				waitpid(pid, NULL, 0);
				munmap((void *)sh, 4096);
				fprintf(stderr, "SEC FAIL: TOCTOU unexpected rc=%d iter=%d sh0=%08x\n", rc, i, sh0);
				goto sec_err;
			}
		}
		sh[16] = 1u;
		waitpid(pid, NULL, 0);
		sh[0] = w0_good;
		if (v2_submit_raw(fd, 32, 32, (const void *)(uintptr_t)sh,
				  32, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
			munmap((void *)sh, 4096);
			fprintf(stderr, "SEC FAIL: post-TOCTOU submit failed\n");
			goto sec_err;
		}
		v2_crc_rect_rgb565((const uint16_t *)m0, 32, 32, 32, &lo, &hi);
		munmap((void *)sh, 4096);
		if (lo != 0x07FFu || hi != 0x07FFu) {
			fprintf(stderr, "SEC FAIL: post-TOCTOU pixel mismatch lo=%04x hi=%04x\n", lo, hi);
			goto sec_err;
		}
	}

	/* Client cap check (1 already open + 7 more = 8; 9th -> -EBUSY) */
	for (i = 0; i < 8; i++) extra_fds[i] = -1;
	for (i = 0; i < 7; i++) {
		extra_fds[i] = open("/dev/ae350-gfx3d", O_RDWR);
		if (extra_fds[i] < 0) {
			fprintf(stderr, "SEC FAIL: client %d open failed (%d)\n", i + 2, errno);
			for (int j = 0; j < i; j++) close(extra_fds[j]);
			goto sec_err;
		}
	}
	extra_fds[7] = open("/dev/ae350-gfx3d", O_RDWR);
	if (extra_fds[7] >= 0 || errno != EBUSY) {
		fprintf(stderr, "SEC FAIL: 9th client not rejected EBUSY (fd=%d err=%d)\n",
			extra_fds[7], errno);
		if (extra_fds[7] >= 0) close(extra_fds[7]);
		for (int j = 0; j < 7; j++) close(extra_fds[j]);
		goto sec_err;
	}
	for (i = 0; i < 7; i++) close(extra_fds[i]);

	munmap(m1, info.color_mmap_bytes);
	munmap(m0, info.color_mmap_bytes);
	close(fd);
	printf("GFX3D_V2_SEC PASS\n");
	return 0;

sec_err:
	if (m1 != MAP_FAILED) munmap(m1, info.color_mmap_bytes);
	if (m0 != MAP_FAILED) munmap(m0, info.color_mmap_bytes);
	close(fd);
	return 1;
}

static uint32_t v2_build_tex_quad_cmd(uint32_t *buf, uint32_t cap_bytes,
				      uint32_t clear_rgb565, uint32_t tex_cfg)
{
	Ae350G3dCmdBuf cb;
	Ae350G3dVert v0 = { -2.0f,  -2.0f, 0.5f, 255.0f, 255.0f, 255.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
	Ae350G3dVert v1 = { 140.0f, -2.0f, 0.5f, 255.0f, 255.0f, 255.0f, 1.0f, 0.0f, 1.0f, 0xFFu };
	Ae350G3dVert v2 = { -2.0f, 140.0f, 0.5f, 255.0f, 255.0f, 255.0f, 0.0f, 1.0f, 1.0f, 0xFFu };

	ae350_g3d_cmdbuf_init(&cb, buf, cap_bytes);
	ae350_g3d_emit_clear(&cb, 0, 0, 64, 64, clear_rgb565, 0xFFFFu, 1, 1);
	ae350_g3d_emit_triangle(
		&cb, &v0, &v1, &v2, 0, 0, 64, 64, 16, 16,
		1, 0, 0,
		1, AE350_G3D_Z_FUNC_ALWAYS | AE350_G3D_COLOR_WRITE_EN,
		1, tex_cfg);
	return ae350_g3d_cmdbuf_bytes(&cb);
}

static int v2_setup_solid_tex_client(int fd, uint16_t color565, uint32_t *tex_cfg_out)
{
	uint16_t tex[16 * 16];
	struct ae350_gfx3d_tex req;

	for (int i = 0; i < 16 * 16; i++) tex[i] = color565;
	memset(&req, 0, sizeof(req));
	req.width = 16u;
	req.height = 16u;
	req.bilinear = 0u;
	req.wrap_u = AE350_G3D_WRAP_REPEAT;
	req.wrap_v = AE350_G3D_WRAP_REPEAT;
	req.rgb565_ptr = (uint64_t)(uintptr_t)tex;
	if (ioctl(fd, AE350_GFX3D_IOC_UPLOAD_TEX, &req) != 0)
		return -1;
	*tex_cfg_out = ae350_g3d_make_tex_cfg(
		1u, 0u, AE350_G3D_WRAP_REPEAT, AE350_G3D_WRAP_REPEAT, 0u, 4u, 4u, 0u);
	return 0;
}

static int test_v2_isolation(void)
{
	int fd_a = -1, fd_b = -1, status = 0;
	struct ae350_gfx3d_info info_a, info_b;
	const uint16_t *map_a = MAP_FAILED, *map_b = MAP_FAILED;
	uint32_t cmd_a[512], cmd_b[512], bytes_a, bytes_b, tcfg_a, tcfg_b;
	uint32_t exp_crc_a = 0u, exp_crc_b = 0u;
	pid_t pid;

	fd_a = open("/dev/ae350-gfx3d", O_RDWR);
	fd_b = open("/dev/ae350-gfx3d", O_RDWR);
	if (fd_a < 0 || fd_b < 0 ||
	    ioctl(fd_a, AE350_GFX3D_IOC_INFO, &info_a) != 0 ||
	    ioctl(fd_b, AE350_GFX3D_IOC_INFO, &info_b) != 0) {
		fprintf(stderr, "ISOLATION FAIL: open/info\n");
		goto err;
	}
	map_a = (const uint16_t *)mmap(NULL, info_a.color_mmap_bytes, PROT_READ,
				       MAP_SHARED, fd_a, 0);
	map_b = (const uint16_t *)mmap(NULL, info_b.color_mmap_bytes, PROT_READ,
				       MAP_SHARED, fd_b, 0);
	if (map_a == MAP_FAILED || map_b == MAP_FAILED) {
		fprintf(stderr, "ISOLATION FAIL: mmap\n");
		goto err;
	}
	if (v2_setup_solid_tex_client(fd_a, 0xF800u, &tcfg_a) != 0 ||
	    v2_setup_solid_tex_client(fd_b, 0x07FFu, &tcfg_b) != 0) {
		fprintf(stderr, "ISOLATION FAIL: upload_tex\n");
		goto err;
	}
	bytes_a = v2_build_tex_quad_cmd(cmd_a, sizeof(cmd_a), 0x0000u, tcfg_a);
	bytes_b = v2_build_tex_quad_cmd(cmd_b, sizeof(cmd_b), 0x0000u, tcfg_b);

	for (int r = 0; r < 8; r++) {
		uint16_t lo, hi;
		uint32_t crc;
		if (v2_submit_raw(fd_a, 64, 64, cmd_a, bytes_a, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0 ||
		    v2_submit_raw(fd_b, 64, 64, cmd_b, bytes_b, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
			fprintf(stderr, "ISOLATION FAIL: submit round %d\n", r);
			goto err;
		}
		/* Read A AFTER B completed: B must never touch A's color or TMEM. */
		crc = v2_crc_rect_rgb565(map_a, 64, 64, 64, &lo, &hi);
		if (lo != 0xF800u || hi != 0xF800u || (exp_crc_a && crc != exp_crc_a)) {
			fprintf(stderr, "ISOLATION FAIL: A clobbered r=%d lo=%04x hi=%04x\n", r, lo, hi);
			goto err;
		}
		exp_crc_a = crc;
		crc = v2_crc_rect_rgb565(map_b, 64, 64, 64, &lo, &hi);
		if (lo != 0x07FFu || hi != 0x07FFu || (exp_crc_b && crc != exp_crc_b)) {
			fprintf(stderr, "ISOLATION FAIL: B clobbered r=%d lo=%04x hi=%04x\n", r, lo, hi);
			goto err;
		}
		exp_crc_b = crc;
	}
	munmap((void *)map_b, info_b.color_mmap_bytes);
	close(fd_b);
	fd_b = -1;
	map_b = MAP_FAILED;

	/* Two-process concurrent isolation */
	pid = fork();
	if (pid < 0)
		goto err;
	if (pid == 0) {
		int cfd = open("/dev/ae350-gfx3d", O_RDWR);
		struct ae350_gfx3d_info cinfo;
		const uint16_t *cmap;
		uint32_t ccmd[512], cbytes, ctcfg;

		if (cfd < 0 || ioctl(cfd, AE350_GFX3D_IOC_INFO, &cinfo) != 0)
			_exit(1);
		cmap = (const uint16_t *)mmap(NULL, cinfo.color_mmap_bytes, PROT_READ,
					      MAP_SHARED, cfd, 0);
		if (cmap == MAP_FAILED)
			_exit(2);
		if (v2_setup_solid_tex_client(cfd, 0x07E0u, &ctcfg) != 0)
			_exit(3);
		cbytes = v2_build_tex_quad_cmd(ccmd, sizeof(ccmd), 0x001Fu, ctcfg);
		for (int r = 0; r < 16; r++) {
			uint16_t lo, hi;
			if (v2_submit_raw(cfd, 64, 64, ccmd, cbytes, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0)
				_exit(4);
			v2_crc_rect_rgb565(cmap, 64, 64, 64, &lo, &hi);
			if (lo != 0x07E0u || hi != 0x07E0u)
				_exit(5);
		}
		munmap((void *)cmap, cinfo.color_mmap_bytes);
		close(cfd);
		_exit(0);
	}
	for (int r = 0; r < 16; r++) {
		uint16_t lo, hi;
		uint32_t crc;
		if (v2_submit_raw(fd_a, 64, 64, cmd_a, bytes_a, 0, 0, 0, 0, 0, 0, 0, 0, NULL) != 0) {
			waitpid(pid, NULL, 0);
			goto err;
		}
		crc = v2_crc_rect_rgb565(map_a, 64, 64, 64, &lo, &hi);
		if (lo != 0xF800u || hi != 0xF800u || crc != exp_crc_a) {
			waitpid(pid, NULL, 0);
			fprintf(stderr, "ISOLATION FAIL: concurrent parent mismatch r=%d\n", r);
			goto err;
		}
	}
	if (waitpid(pid, &status, 0) < 0 || !WIFEXITED(status) || WEXITSTATUS(status) != 0) {
		fprintf(stderr, "ISOLATION FAIL: child failed status=%d\n", status);
		goto err;
	}
	munmap((void *)map_a, info_a.color_mmap_bytes);
	close(fd_a);
	printf("GFX3D_V2_ISOLATION PASS crc_a=%08x crc_b=%08x\n", exp_crc_a, exp_crc_b);
	return 0;

err:
	if (map_b != MAP_FAILED) munmap((void *)map_b, info_b.color_mmap_bytes);
	if (map_a != MAP_FAILED) munmap((void *)map_a, info_a.color_mmap_bytes);
	if (fd_b >= 0) close(fd_b);
	if (fd_a >= 0) close(fd_a);
	return 1;
}

static int test_v2_overlap_and_direct(void)
{
	Display *dpy = XOpenDisplay(NULL);
	int scr;
	Window root, win_bg, win_fg, win_dir, child;
	XVisualInfo *vi;
	GLXContext ctx;
	GC fg_gc;
	int attrs[] = { GLX_RGBA, GLX_DOUBLEBUFFER, GLX_DEPTH_SIZE, 16, None };
	uint32_t fg_crc_before = 0u, fg_crc_after = 0u, dir_crc = 0u;
	int fg_cols = 0, dir_cols = 0, rx = 0, ry = 0;

	if (!dpy) {
		fprintf(stderr, "OVERLAP/DIRECT FAIL: cannot open DISPLAY\n");
		return 1;
	}
	scr = DefaultScreen(dpy);
	root = RootWindow(dpy, scr);
	vi = glXChooseVisual(dpy, scr, attrs);
	if (!vi) {
		fprintf(stderr, "OVERLAP/DIRECT FAIL: no GLX visual\n");
		XCloseDisplay(dpy);
		return 1;
	}

	/* 1. Default x11 presentation respects overlapping foreground window */
	setenv("AE350_GFX3D", "1", 1);
	setenv("AE350_GL_PRESENT", "x11", 1);

	win_bg = XCreateSimpleWindow(dpy, root, 60, 60, 200, 160, 0,
				     WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XSelectInput(dpy, win_bg, StructureNotifyMask);
	XStoreName(dpy, win_bg, "gfx3d_v2_bg");
	XMapWindow(dpy, win_bg);
	v2_wait_mapped(dpy, root, win_bg);

	win_fg = XCreateSimpleWindow(dpy, root, 100, 90, 120, 100, 0,
				     WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XSelectInput(dpy, win_fg, StructureNotifyMask);
	XStoreName(dpy, win_fg, "gfx3d_v2_fg");
	XMapRaised(dpy, win_fg);
	v2_wait_mapped(dpy, root, win_fg);

	int fg_rx = 0, fg_ry = 0;
	if (!XTranslateCoordinates(dpy, win_fg, root, 0, 0, &fg_rx, &fg_ry, &child)) {
		fprintf(stderr, "OVERLAP FAIL: translate fg coords\n");
		XDestroyWindow(dpy, win_fg);
		XDestroyWindow(dpy, win_bg);
		XFree(vi);
		XCloseDisplay(dpy);
		return 1;
	}

	fg_gc = XCreateGC(dpy, win_fg, 0, NULL);
	XSetForeground(dpy, fg_gc, alloc_rgb_pixel(dpy, scr, 255, 0, 255));
	XFillRectangle(dpy, win_fg, fg_gc, 0, 0, 120, 100);
	XSync(dpy, False);
	usleep(20000);

	fg_cols = v2_verify_rect_pixels(dpy, root, fg_rx, fg_ry, 120, 100, &fg_crc_before);
	if (fg_cols != 1) {
		fprintf(stderr, "OVERLAP FAIL: initial win_fg colors=%d (exp 1, rx=%d ry=%d)\n",
			fg_cols, fg_rx, fg_ry);
		XFreeGC(dpy, fg_gc);
		XDestroyWindow(dpy, win_fg);
		XDestroyWindow(dpy, win_bg);
		XFree(vi);
		XCloseDisplay(dpy);
		return 1;
	}

	ctx = glXCreateContext(dpy, vi, NULL, True);
	if (!ctx || !glXMakeCurrent(dpy, win_bg, ctx) ||
	    strcmp(ae350_glx_backend_name(), "HW-AE350-GFX3D") != 0) {
		fprintf(stderr, "OVERLAP FAIL: HW GLX context failed (%s)\n",
			ae350_glx_backend_name());
		if (ctx) glXDestroyContext(dpy, ctx);
		XFreeGC(dpy, fg_gc);
		XDestroyWindow(dpy, win_fg);
		XDestroyWindow(dpy, win_bg);
		XFree(vi);
		XCloseDisplay(dpy);
		return 1;
	}
	glViewport(0, 0, 200, 160);
	glMatrixMode(GL_PROJECTION); glLoadIdentity();
	glMatrixMode(GL_MODELVIEW); glLoadIdentity();
	glDisable(GL_LIGHTING); glDisable(GL_TEXTURE_2D); glDisable(GL_DEPTH_TEST);
	glShadeModel(GL_SMOOTH);

	for (int f = 0; f < 10; f++) {
		glClearColor(0.1f, 0.7f, 0.2f, 1.0f);
		glClear(GL_COLOR_BUFFER_BIT);
		glBegin(GL_TRIANGLES);
		glColor3f(1.0f, 0.0f, 0.0f); glVertex3f(-0.9f, -0.9f, 0.0f);
		glColor3f(0.0f, 0.0f, 1.0f); glVertex3f( 0.9f, -0.9f, 0.0f);
		glColor3f(1.0f, 1.0f, 0.0f); glVertex3f( 0.0f,  0.9f, 0.0f);
		glEnd();
		glXSwapBuffers(dpy, win_bg);
	}
	XSync(dpy, False);

	glFinish();
	fg_cols = v2_verify_rect_pixels(dpy, root, fg_rx, fg_ry, 120, 100, &fg_crc_after);
	glXMakeCurrent(dpy, 0, NULL);
	glXDestroyContext(dpy, ctx);
	XFreeGC(dpy, fg_gc);
	XDestroyWindow(dpy, win_fg);
	XDestroyWindow(dpy, win_bg);
	XSync(dpy, False);

	if (fg_cols != 1 || fg_crc_after != fg_crc_before) {
		fprintf(stderr, "OVERLAP FAIL: fg corrupted colors=%d crc=%08x exp=%08x\n",
			fg_cols, fg_crc_after, fg_crc_before);
		XFree(vi);
		XCloseDisplay(dpy);
		return 1;
	}
	printf("GFX3D_V2_OVERLAP PASS crc=%08x\n", fg_crc_after);

	/* 2. Exclusive direct blit path */
	setenv("AE350_GL_PRESENT", "direct", 1);
	win_dir = XCreateSimpleWindow(dpy, root, 400, 280, 160, 120, 0,
				      WhitePixel(dpy, scr), BlackPixel(dpy, scr));
	XSelectInput(dpy, win_dir, StructureNotifyMask);
	XStoreName(dpy, win_dir, "gfx3d_v2_direct");
	XMapRaised(dpy, win_dir);
	v2_wait_mapped(dpy, root, win_dir);

	if (!XTranslateCoordinates(dpy, win_dir, root, 0, 0, &rx, &ry, &child) ||
	    rx < 0 || ry < 0 || rx + 160 > DisplayWidth(dpy, scr) ||
	    ry + 120 > DisplayHeight(dpy, scr)) {
		fprintf(stderr, "DIRECT FAIL: bad coords rx=%d ry=%d\n", rx, ry);
		XDestroyWindow(dpy, win_dir);
		XFree(vi);
		XCloseDisplay(dpy);
		return 1;
	}

	ctx = glXCreateContext(dpy, vi, NULL, True);
	XFree(vi);
	if (!ctx || !glXMakeCurrent(dpy, win_dir, ctx) ||
	    strcmp(ae350_glx_backend_name(), "HW-AE350-GFX3D") != 0) {
		fprintf(stderr, "DIRECT FAIL: HW GLX context failed\n");
		if (ctx) glXDestroyContext(dpy, ctx);
		XDestroyWindow(dpy, win_dir);
		XCloseDisplay(dpy);
		return 1;
	}
	glViewport(0, 0, 160, 120);
	glMatrixMode(GL_PROJECTION); glLoadIdentity();
	glMatrixMode(GL_MODELVIEW); glLoadIdentity();
	glDisable(GL_LIGHTING); glDisable(GL_TEXTURE_2D); glDisable(GL_DEPTH_TEST);
	glShadeModel(GL_SMOOTH);

	for (int f = 0; f < 10; f++) {
		glClearColor(0.05f, 0.10f, 0.35f, 1.0f);
		glClear(GL_COLOR_BUFFER_BIT);
		glBegin(GL_TRIANGLES);
		glColor3f(1.0f, 0.1f, 0.1f); glVertex3f(-0.9f, -0.9f, 0.0f);
		glColor3f(0.1f, 1.0f, 0.1f); glVertex3f( 0.9f, -0.9f, 0.0f);
		glColor3f(1.0f, 1.0f, 0.1f); glVertex3f( 0.0f,  0.9f, 0.0f);
		glEnd();
		glXSwapBuffers(dpy, win_dir);
	}
	unsigned long px_out = ae350_glx_last_pixels_out();
	glFinish();
	dir_cols = v2_verify_rect_pixels(dpy, root, rx, ry, 160, 120, &dir_crc);

	glXMakeCurrent(dpy, 0, NULL);
	glXDestroyContext(dpy, ctx);
	XDestroyWindow(dpy, win_dir);
	XCloseDisplay(dpy);

	if (px_out == 0ul || dir_cols < 4 || dir_crc == 0u) {
		fprintf(stderr, "DIRECT FAIL: px_out=%lu cols=%d crc=%08x\n",
			px_out, dir_cols, dir_crc);
		return 1;
	}
	printf("GFX3D_V2_DIRECT PASS px=%lu colors=%d crc=%08x\n",
	       px_out, dir_cols, dir_crc);
	return 0;
}

static int run_gfx3d_v2_test(void)
{
	if (test_v2_security() != 0)
		return 1;
	if (test_v2_isolation() != 0)
		return 1;
	if (test_v2_overlap_and_direct() != 0)
		return 1;
	return 0;
}

static const char *base_name(const char *s)
{
	const char *p = strrchr(s, '/');
	return p ? p + 1 : s;
}

int main(int argc, char **argv)
{
	const char *name = argc > 0 ? base_name(argv[0]) : "ae350-gl-apps";

	if (strcmp(name, "ae350_wm") == 0)
		return run_wm();
	if (strcmp(name, "xinfo") == 0)
		return run_xinfo();
	if (strcmp(name, "glxgears") == 0)
		return run_glxgears(argc, argv);
	if (strcmp(name, "glxmesh") == 0)
		return run_glxmesh(argc, argv);
	if (strcmp(name, "gfx3d_v2_test") == 0)
		return run_gfx3d_v2_test();
	if (argc >= 2) {
		if (strcmp(argv[1], "wm") == 0)
			return run_wm();
		if (strcmp(argv[1], "xinfo") == 0)
			return run_xinfo();
		if (strcmp(argv[1], "glxgears") == 0)
			return run_glxgears(argc - 1, argv + 1);
		if (strcmp(argv[1], "glxmesh") == 0)
			return run_glxmesh(argc - 1, argv + 1);
		if (strcmp(argv[1], "gfx3d_v2_test") == 0)
			return run_gfx3d_v2_test();
	}
	fprintf(stderr, "Usage: ae350_wm | xinfo | glxgears [--frames N] | glxmesh [--frames N] | gfx3d_v2_test\n");
	return 1;
}
