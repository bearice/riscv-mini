/*
 * Minimal GLX 1.4 implementation binding TinyGL to X11 (Xfbdev) with two
 * selectable rasterization backends:
 *   AE350_GFX3D=0 -> SW-TinyGL (CPU RGB565 ZBuffer -> XShm/XPutImage)
 *   AE350_GFX3D=1 -> HW-AE350-GFX3D v2 (DMA CmdList + per-fd read-only mmap / direct blit)
 */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/ipc.h>
#include <sys/mman.h>
#include <sys/shm.h>
#include <time.h>
#include <unistd.h>

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/XShm.h>

#include "GL/gl.h"
#include "GL/glx.h"
#include "zbuffer.h"
#include "zgl.h"
#include "ae350_gfx3d_setup.h"
#include "ae350_gfx3d_uapi.h"

#define AE350_PRESENT_X11      0
#define AE350_PRESENT_DIRECT   1
#define AE350_PRESENT_X11_COPY 2

struct __GLXcontextRec {
	Display *dpy;
	int screen;
	Visual *visual;
	int depth;
	int width;
	int height;
	GLXDrawable drawable;
	GC gc;
	XImage *ximg;
	XShmSegmentInfo shminfo;
	Bool use_shm;
	uint16_t *sw_pbuf;
	uint16_t *sw_zbuf;
	ZBuffer *zb;
	int hw_mode;
	int present_mode;
	int gfx_fd;
	const uint16_t *color_mmap;
	size_t color_mmap_bytes;
	uint32_t *cmd_staging;
	uint32_t cmd_cap_bytes;
	/* Mapped command buffers (AE350_GFX3D_SUBMIT_MAPPED): the list is built
	 * in place and submitted without a kernel copy. NULL: use cmd_staging. */
	uint8_t *ucmd;
	uint32_t ucmd_cur;
	Ae350G3dCmdBuf cb;
	uint32_t fb_width;
	uint32_t fb_height;
	uint32_t fb_format;
	uint32_t tex_cfg_cached;
	unsigned long last_pixels_out;
	unsigned long last_hw_cycles;
	int submit_err_logged;
	int async_ok;		/* kernel accepts AE350_GFX3D_SUBMIT_ASYNC */
	int job_pending;	/* an async job of ours may still be running */
	Display *mon_dpy;
	Window mon_drawable;
	Window mon_top;
	int cached_rx;
	int cached_ry;
	int cached_coords_ok;
	int cached_unobstructed;
	int mon_dirty;
	int profile_en;
	uint64_t prof_setup_us;
	uint64_t prof_ioctl_us;
	uint64_t prof_xcheck_us;
	uint64_t prof_copy_us;
	uint64_t prof_tris;
	uint64_t prof_cmd_bytes;
	uint32_t prof_submits;
	uint32_t prof_direct_hits;
	uint32_t prof_copy_hits;
};

static inline uint64_t prof_now_us(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000ull + (uint64_t)ts.tv_nsec / 1000ull;
}

static GLXContext g_cur_ctx = NULL;
extern void (*tgl_finish_hook)(void);
static void hw_finish_hook(void);
static volatile int g_xerr_seen = 0;

static int shm_err_handler(Display *dpy, XErrorEvent *ev)
{
	(void)dpy;
	(void)ev;
	g_xerr_seen = 1;
	return 0;
}

static uint32_t ilog2_u32(int v)
{
	uint32_t r = 0u;

	while (v > 1) {
		v >>= 1;
		r++;
	}
	return r;
}

static inline float clamp_rgb_255(int v_q8_8)
{
	float f = (float)v_q8_8 * (1.0f / 256.0f);

	if (f < 0.0f)
		return 0.0f;
	if (f > 255.0f)
		return 255.0f;
	return f;
}

static uint32_t rgb565_to_xrgb8888(uint16_t p)
{
	uint32_t r5 = (p >> 11) & 0x1Fu;
	uint32_t g6 = (p >> 5) & 0x3Fu;
	uint32_t b5 = p & 0x1Fu;
	uint32_t r8 = (r5 << 3) | (r5 >> 2);
	uint32_t g8 = (g6 << 2) | (g6 >> 4);
	uint32_t b8 = (b5 << 3) | (b5 >> 2);

	return 0xFF000000u | (r8 << 16) | (g8 << 8) | b8;
}

/*
 * Completes our in-flight async job (if any). Must precede any CPU readback of
 * the color mmap and any X request that reads pixels a direct present wrote.
 */
static void hw_wait(GLXContext ctx)
{
	struct ae350_gfx3d_wait w;

	if (!ctx || !ctx->hw_mode || ctx->gfx_fd < 0 || !ctx->job_pending)
		return;
	memset(&w, 0, sizeof(w));
	if (ioctl(ctx->gfx_fd, AE350_GFX3D_IOC_WAIT, &w) == 0) {
		ctx->last_pixels_out += w.pixels_out;
		ctx->last_hw_cycles += w.hw_cycles;
	} else if (ctx->submit_err_logged < 3) {
		fprintf(stderr, "ae350_glx: GFX3D async job failed errno=%d\n", errno);
		ctx->submit_err_logged++;
	}
	ctx->job_pending = 0;
}

/* sync: return only after the job completed (the caller reads its output). */
static int hw_submit_cmdlist(GLXContext ctx, int present_direct, int dst_x, int dst_y,
			     int sync)
{
	struct ae350_gfx3d_submit_cmdlist sub;
	uint32_t bytes;
	int async;

	if (!ctx || !ctx->hw_mode || ctx->gfx_fd < 0 || !ctx->cmd_staging)
		return 0;
	bytes = ae350_g3d_cmdbuf_bytes(&ctx->cb);
	if (bytes == 0u) {
		if (!present_direct)
			return 0;
		if (ae350_g3d_emit_end(&ctx->cb) != 0)
			return -1;
		bytes = ae350_g3d_cmdbuf_bytes(&ctx->cb);
	}
	memset(&sub, 0, sizeof(sub));
	sub.width = (uint32_t)ctx->width;
	sub.height = (uint32_t)ctx->height;
	sub.cmd_bytes = bytes;
	sub.cmd_ptr = (uint64_t)(uintptr_t)ctx->cmd_staging;
	if (ctx->ucmd) {
		sub.flags |= AE350_GFX3D_SUBMIT_MAPPED;
		sub.cmd_ptr = ctx->ucmd_cur;
	}
	if (present_direct) {
		sub.flags |= AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE;
		sub.present_en = 1u;
		sub.present_src_x = 0u;
		sub.present_src_y = 0u;
		sub.present_dst_x = (uint32_t)dst_x;
		sub.present_dst_y = (uint32_t)dst_y;
		sub.present_w = (uint32_t)ctx->width;
		sub.present_h = (uint32_t)ctx->height;
	}
	async = ctx->async_ok && !sync;
	if (async)
		sub.flags |= AE350_GFX3D_SUBMIT_ASYNC;
	{
		uint64_t t0 = ctx->profile_en ? prof_now_us() : 0;
		int rc = ioctl(ctx->gfx_fd, AE350_GFX3D_IOC_SUBMIT_CMDLIST, &sub);
		if (rc != 0 && async && errno == EINVAL) {
			/* Kernel without async submit: stay synchronous. */
			ctx->async_ok = 0;
			async = 0;
			sub.flags &= ~AE350_GFX3D_SUBMIT_ASYNC;
			rc = ioctl(ctx->gfx_fd, AE350_GFX3D_IOC_SUBMIT_CMDLIST, &sub);
		}
		if (ctx->profile_en) {
			ctx->prof_ioctl_us += prof_now_us() - t0;
			ctx->prof_cmd_bytes += bytes;
			ctx->prof_submits++;
		}
		if (rc == 0) {
			ctx->last_pixels_out += sub.pixels_out;
			ctx->last_hw_cycles += sub.hw_cycles;
			ctx->job_pending = async;
			ctx->cb.used_words = 0u;
			if (ctx->ucmd) {
				/* The kernel owns the submitted buffer until its
				 * job is done; build the next list in the other. */
				ctx->ucmd_cur ^= 1u;
				ctx->cb.words = (uint32_t *)(ctx->ucmd +
					ctx->ucmd_cur * AE350_GFX3D_UCMD_BYTES + 32u);
			}
			return 0;
		}
	}
	ctx->job_pending = 0;
	{
		int err = errno;
		if (ctx->submit_err_logged < 3) {
			fprintf(stderr, "ae350_glx: SUBMIT_CMDLIST failed errno=%d bytes=%u w=%d h=%d direct=%d\n",
				err, bytes, ctx->width, ctx->height, present_direct);
			ctx->submit_err_logged++;
		}
	}
	ctx->cb.used_words = 0u;
	return -1;
}

static void hw_ensure_space(GLXContext ctx, uint32_t min_words)
{
	if (!ctx || !ctx->cmd_staging)
		return;
	if (ctx->cb.cap_words - ctx->cb.used_words < min_words)
		hw_submit_cmdlist(ctx, 0, 0, 0, 0);
}

static void hw_clear_hook(void *user, uint16_t color, int w, int h,
			  uint16_t *pbuf, uint16_t *zbuf)
{
	GLXContext ctx = (GLXContext)user;

	if (!ctx || !ctx->hw_mode || ctx->gfx_fd < 0)
		return;
	hw_ensure_space(ctx, 16u);
	ae350_g3d_emit_clear(&ctx->cb, 0u, 0u, (uint16_t)w, (uint16_t)h,
			     (uint32_t)color, 0xFFFFu,
			     pbuf != NULL, zbuf != NULL);
}

static void hw_set_tex(ZBuffer *zb, const uint16_t *tex, int w, int h)
{
	GLXContext ctx = g_cur_ctx;
	struct ae350_gfx3d_tex req;

	(void)zb;
	if (!ctx || !ctx->hw_mode || ctx->gfx_fd < 0)
		return;
	if (ctx->cb.used_words > 0u)
		hw_submit_cmdlist(ctx, 0, 0, 0, 0);
	memset(&req, 0, sizeof(req));
	if (!tex || w <= 0 || h <= 0) {
		ctx->tex_cfg_cached = 0u;
		ioctl(ctx->gfx_fd, AE350_GFX3D_IOC_UPLOAD_TEX, &req);
		return;
	}
	req.width = (uint32_t)w;
	req.height = (uint32_t)h;
	req.bilinear = 1u;
	req.wrap_u = AE350_G3D_WRAP_REPEAT;
	req.wrap_v = AE350_G3D_WRAP_REPEAT;
	req.rgb565_ptr = (uint64_t)(uintptr_t)tex;
	if (ioctl(ctx->gfx_fd, AE350_GFX3D_IOC_UPLOAD_TEX, &req) == 0) {
		ctx->tex_cfg_cached = ae350_g3d_make_tex_cfg(
			1u, 1u, AE350_G3D_WRAP_REPEAT, AE350_G3D_WRAP_REPEAT, 0u,
			ilog2_u32(w), ilog2_u32(h), 0u);
	}
}

static void hw_draw_tri(ZBuffer *zb, const ZBufferPoint *p0,
			const ZBufferPoint *p1, const ZBufferPoint *p2,
			int xmin, int ymin, int xmax, int ymax,
			int use_tex, int smooth)
{
	GLXContext ctx = g_cur_ctx;
	Ae350G3dVert v0, v1, v2;
	uint8_t z_cfg;
	uint64_t t0 = 0;

	if (!ctx || !ctx->hw_mode || ctx->gfx_fd < 0)
		return;
	if (ctx->profile_en) {
		t0 = prof_now_us();
		ctx->prof_tris++;
	}
	hw_ensure_space(ctx, 256u);

	v0.x = p0->sx; v0.y = p0->sy; v0.z = p0->fz;
	v1.x = p1->sx; v1.y = p1->sy; v1.z = p1->fz;
	v2.x = p2->sx; v2.y = p2->sy; v2.z = p2->fz;
	if (use_tex) {
		v0.u = p0->u;  v0.v = p0->v;  v0.w = p0->w;
		v1.u = p1->u;  v1.v = p1->v;  v1.w = p1->w;
		v2.u = p2->u;  v2.v = p2->v;  v2.w = p2->w;
	}
	v2.a = 0xFFu;

	if (use_tex && zb->tex_env_replace) {
		v0.r = v0.g = v0.b = 255.0f;
		v1.r = v1.g = v1.b = 255.0f;
		v2.r = v2.g = v2.b = 255.0f;
	} else if (smooth) {
		v0.r = clamp_rgb_255(p0->r);
		v0.g = clamp_rgb_255(p0->g);
		v0.b = clamp_rgb_255(p0->b);
		v1.r = clamp_rgb_255(p1->r);
		v1.g = clamp_rgb_255(p1->g);
		v1.b = clamp_rgb_255(p1->b);
		v2.r = clamp_rgb_255(p2->r);
		v2.g = clamp_rgb_255(p2->g);
		v2.b = clamp_rgb_255(p2->b);
	} else {
		float fr = clamp_rgb_255(p2->r);
		float fg = clamp_rgb_255(p2->g);
		float fb = clamp_rgb_255(p2->b);
		v0.r = v1.r = v2.r = fr;
		v0.g = v1.g = v2.g = fg;
		v0.b = v1.b = v2.b = fb;
	}

	z_cfg = (uint8_t)((zb->depth_test ? (AE350_G3D_Z_TEST_EN | AE350_G3D_Z_FUNC_LESS)
					  : AE350_G3D_Z_FUNC_ALWAYS) |
			  (zb->depth_write ? AE350_G3D_Z_WRITE_EN : 0u) |
			  AE350_G3D_COLOR_WRITE_EN);

	{
		int cx0 = xmin < 0 ? 0 : xmin;
		int cy0 = ymin < 0 ? 0 : ymin;
		int cx1 = xmax + 1 > ctx->width ? ctx->width : xmax + 1;
		int cy1 = ymax + 1 > ctx->height ? ctx->height : ymax + 1;

		ae350_g3d_emit_triangle(
			&ctx->cb, &v0, &v1, &v2,
			cx0, cy0, cx1, cy1,
			use_tex ? zb->tex_w : 1, use_tex ? zb->tex_h : 1,
			use_tex, smooth, use_tex,
			1, z_cfg,
			use_tex ? 1 : 0, use_tex ? ctx->tex_cfg_cached : 0u);
	}
	if (ctx->profile_en)
		ctx->prof_setup_us += prof_now_us() - t0;
}

static void release_surface(GLXContext ctx)
{
	if (!ctx)
		return;
	if (ctx->cb.used_words > 0u)
		hw_submit_cmdlist(ctx, 0, 0, 0, 0);
	hw_wait(ctx);
	if (ctx->zb) {
		ZB_close(ctx->zb);
		ctx->zb = NULL;
	}
	if (ctx->use_shm && ctx->dpy && ctx->ximg) {
		XShmDetach(ctx->dpy, &ctx->shminfo);
		XSync(ctx->dpy, False);
		shmdt(ctx->shminfo.shmaddr);
		shmctl(ctx->shminfo.shmid, IPC_RMID, NULL);
		ctx->ximg->data = NULL;
		XDestroyImage(ctx->ximg);
		ctx->use_shm = False;
		ctx->ximg = NULL;
	} else if (ctx->ximg) {
		XDestroyImage(ctx->ximg); /* frees ximg->data */
		ctx->ximg = NULL;
	}
	free(ctx->sw_pbuf);
	ctx->sw_pbuf = NULL;
	free(ctx->sw_zbuf);
	ctx->sw_zbuf = NULL;
	if (ctx->gc && ctx->dpy) {
		XFreeGC(ctx->dpy, ctx->gc);
		ctx->gc = NULL;
	}
	ctx->width = 0;
	ctx->height = 0;
}

static Bool ensure_surface(GLXContext ctx, Display *dpy, GLXDrawable drawable,
			   int w, int h)
{
	if (ctx->ximg && ctx->width == w && ctx->height == h && ctx->drawable == drawable)
		return True;
	release_surface(ctx);
	ctx->dpy = dpy;
	ctx->drawable = drawable;
	ctx->width = w;
	ctx->height = h;
	ctx->gc = XCreateGC(dpy, drawable, 0, NULL);

	if (XShmQueryExtension(dpy)) {
		XImage *img = XShmCreateImage(dpy, ctx->visual, (unsigned)ctx->depth,
					      ZPixmap, NULL, &ctx->shminfo,
					      (unsigned)w, (unsigned)h);
		if (img) {
			size_t sz = (size_t)img->bytes_per_line * (size_t)img->height;
			int shmid = shmget(IPC_PRIVATE, sz, IPC_CREAT | 0666);
			if (shmid >= 0) {
				void *addr = shmat(shmid, NULL, 0);
				if (addr != (void *)-1) {
					XErrorHandler old_err;
					ctx->shminfo.shmid = shmid;
					ctx->shminfo.shmaddr = (char *)addr;
					ctx->shminfo.readOnly = False;
					img->data = (char *)addr;
					XSync(dpy, False);
					g_xerr_seen = 0;
					old_err = XSetErrorHandler(shm_err_handler);
					XShmAttach(dpy, &ctx->shminfo);
					XSync(dpy, False);
					XSetErrorHandler(old_err);
					if (!g_xerr_seen) {
						ctx->ximg = img;
						ctx->use_shm = True;
					} else {
						shmdt(addr);
						shmctl(shmid, IPC_RMID, NULL);
						img->data = NULL;
						XDestroyImage(img);
					}
				} else {
					shmctl(shmid, IPC_RMID, NULL);
					XDestroyImage(img);
				}
			} else {
				XDestroyImage(img);
			}
		}
	}

	if (!ctx->ximg) {
		size_t stride = ((size_t)w * 2u + 3u) & ~(size_t)3u;
		char *buf = (char *)calloc(stride, (size_t)h);
		if (!buf)
			return False;
		ctx->ximg = XCreateImage(dpy, ctx->visual, (unsigned)ctx->depth,
					 ZPixmap, 0, buf, (unsigned)w,
					 (unsigned)h, 16, (int)stride);
		if (!ctx->ximg) {
			free(buf);
			return False;
		}
		ctx->use_shm = False;
	}

	if (ctx->ximg->bits_per_pixel != 16 ||
	    ctx->ximg->bytes_per_line != w * 2) {
		ctx->sw_pbuf = (uint16_t *)calloc((size_t)w * (size_t)h, sizeof(uint16_t));
		if (!ctx->sw_pbuf)
			return False;
	}
	ctx->sw_zbuf = (uint16_t *)malloc((size_t)w * (size_t)h * sizeof(uint16_t));
	if (!ctx->sw_zbuf)
		return False;

	uint16_t *render_pbuf = ctx->sw_pbuf ? ctx->sw_pbuf : (uint16_t *)ctx->ximg->data;
	ctx->zb = ZB_open(w, h, render_pbuf, ctx->sw_zbuf);
	glInit(ctx->zb);
	if (ctx->hw_mode) {
		glSetClearHook(hw_clear_hook, ctx);
		ZB_setHwBackend(ctx->zb, hw_draw_tri, hw_set_tex);
	}
	return True;
}

Bool glXQueryVersion(Display *dpy, int *major, int *minor)
{
	(void)dpy;
	if (major) *major = 1;
	if (minor) *minor = 4;
	return True;
}

const char *glXQueryExtensionsString(Display *dpy, int screen)
{
	(void)dpy;
	(void)screen;
	return "";
}

XVisualInfo *glXChooseVisual(Display *dpy, int screen, int *attribList)
{
	XVisualInfo tmpl;
	int n = 0;

	(void)attribList;
	memset(&tmpl, 0, sizeof(tmpl));
	tmpl.screen = screen;
	tmpl.depth = DefaultDepth(dpy, screen);
	tmpl.class = TrueColor;
	return XGetVisualInfo(dpy, VisualScreenMask | VisualDepthMask | VisualClassMask,
			      &tmpl, &n);
}

GLXContext glXCreateContext(Display *dpy, XVisualInfo *vis,
			    GLXContext shareList, Bool direct)
{
	struct __GLXcontextRec *ctx;
	const char *env = getenv("AE350_GFX3D");
	const char *pres_env = getenv("AE350_GL_PRESENT");
	int want_hw = 1;

	(void)shareList;
	(void)direct;
	if (!dpy || !vis)
		return NULL;
	ctx = (struct __GLXcontextRec *)calloc(1, sizeof(*ctx));
	if (!ctx)
		return NULL;
	ctx->dpy = dpy;
	ctx->screen = vis->screen;
	ctx->visual = vis->visual;
	ctx->depth = vis->depth;
	ctx->gfx_fd = -1;
	{
		const char *prof_env = getenv("AE350_GL_PROFILE");
		ctx->profile_en = (prof_env && strcmp(prof_env, "1") == 0) ? 1 : 0;
	}
	if (pres_env && strcmp(pres_env, "direct") == 0)
		ctx->present_mode = AE350_PRESENT_DIRECT;
	else if (pres_env && (strcmp(pres_env, "x11-copy") == 0 || strcmp(pres_env, "copy") == 0))
		ctx->present_mode = AE350_PRESENT_X11_COPY;
	else
		ctx->present_mode = AE350_PRESENT_X11;

	if (env && strcmp(env, "0") == 0)
		want_hw = 0;
	if (want_hw) {
		int fd = open("/dev/ae350-gfx3d", O_RDWR);
		if (fd >= 0) {
			struct ae350_gfx3d_info info;
			if (ioctl(fd, AE350_GFX3D_IOC_INFO, &info) == 0 &&
			    info.version == AE350_GFX3D_ABI_VERSION &&
			    info.hw_version == 2u &&
			    info.color_mmap_bytes >= (AE350_GFX3D_MAX_W * AE350_GFX3D_MAX_H * 2u) &&
			    info.cmd_max_bytes >= 32u) {
				void *cm = mmap(NULL, info.color_mmap_bytes, PROT_READ,
						MAP_SHARED, fd, 0);
				uint32_t *st = (uint32_t *)malloc(info.cmd_max_bytes);
				if (cm != MAP_FAILED && st) {
					ctx->gfx_fd = fd;
					ctx->color_mmap = (const uint16_t *)cm;
					ctx->color_mmap_bytes = info.color_mmap_bytes;
					ctx->cmd_staging = st;
					ctx->cmd_cap_bytes = info.cmd_max_bytes;
					ae350_g3d_cmdbuf_init(&ctx->cb, st, info.cmd_max_bytes);
					{
						/* AE350_GL_MAPPED=0 keeps the copying submit. */
						const char *me = getenv("AE350_GL_MAPPED");
						void *um = (me && strcmp(me, "0") == 0) ? MAP_FAILED :
							mmap(NULL, 2u * AE350_GFX3D_UCMD_BYTES,
							     PROT_READ | PROT_WRITE, MAP_SHARED, fd,
							     AE350_GFX3D_UCMD_MMAP_OFFSET);
						if (um != MAP_FAILED) {
							ctx->ucmd = (uint8_t *)um;
							ctx->ucmd_cur = 0u;
							ae350_g3d_cmdbuf_init(&ctx->cb, ctx->ucmd + 32u,
									      info.cmd_max_bytes);
						}
					}
					ctx->fb_width = info.fb_width;
					ctx->fb_height = info.fb_height;
					ctx->fb_format = info.fb_format;
					ctx->hw_mode = 1;
					{
						const char *as = getenv("AE350_GL_ASYNC");
						ctx->async_ok = !(as && strcmp(as, "0") == 0);
					}
					tgl_finish_hook = hw_finish_hook;
				} else {
					if (cm != MAP_FAILED)
						munmap(cm, info.color_mmap_bytes);
					free(st);
					close(fd);
				}
			} else {
				close(fd);
			}
		}
	}
	if (ctx->hw_mode)
		ctx->mon_dpy = XOpenDisplay(DisplayString(dpy));
	ctx->mon_dirty = 1;
	return ctx;
}

void glXDestroyContext(Display *dpy, GLXContext ctx)
{
	(void)dpy;
	if (!ctx)
		return;
	if (ctx->profile_en) {
		fprintf(stderr,
			"AE350_GL_PROFILE tris=%llu submits=%u cmd_bytes=%llu "
			"setup_ms=%.2f ioctl_ms=%.2f xcheck_ms=%.2f copy_ms=%.2f "
			"direct=%u copy=%u\n",
			(unsigned long long)ctx->prof_tris,
			ctx->prof_submits,
			(unsigned long long)ctx->prof_cmd_bytes,
			(double)ctx->prof_setup_us / 1000.0,
			(double)ctx->prof_ioctl_us / 1000.0,
			(double)ctx->prof_xcheck_us / 1000.0,
			(double)ctx->prof_copy_us / 1000.0,
			ctx->prof_direct_hits,
			ctx->prof_copy_hits);
	}
	if (g_cur_ctx == ctx)
		g_cur_ctx = NULL;
	release_surface(ctx);
	if (ctx->color_mmap && ctx->color_mmap != MAP_FAILED) {
		munmap((void *)ctx->color_mmap, ctx->color_mmap_bytes);
		ctx->color_mmap = NULL;
	}
	free(ctx->cmd_staging);
	ctx->cmd_staging = NULL;
	if (ctx->ucmd) {
		munmap(ctx->ucmd, 2u * AE350_GFX3D_UCMD_BYTES);
		ctx->ucmd = NULL;
	}
	if (ctx->mon_dpy) {
		XCloseDisplay(ctx->mon_dpy);
		ctx->mon_dpy = NULL;
	}
	if (ctx->gfx_fd >= 0)
		close(ctx->gfx_fd);
	free(ctx);
}

Bool glXMakeCurrent(Display *dpy, GLXDrawable drawable, GLXContext ctx)
{
	Window root;
	int x, y;
	unsigned int w = 0, h = 0, border = 0, depth = 0;

	if (g_cur_ctx && g_cur_ctx != ctx) {
		if (g_cur_ctx->cb.used_words > 0u)
			hw_submit_cmdlist(g_cur_ctx, 0, 0, 0, 0);
		hw_wait(g_cur_ctx);
	}
	if (!ctx || !dpy || !drawable) {
		g_cur_ctx = NULL;
		return True;
	}
	if (!XGetGeometry(dpy, drawable, &root, &x, &y, &w, &h, &border, &depth))
		return False;
	if (ctx->hw_mode && (w > AE350_GFX3D_MAX_W || h > AE350_GFX3D_MAX_H))
		ctx->hw_mode = 0;
	g_cur_ctx = ctx;
	return ensure_surface(ctx, dpy, drawable, (int)w, (int)h);
}

static void convert_pbuf_to_ximg(XImage *img, const uint16_t *pbuf, int w, int h)
{
	int x, y;

	for (y = 0; y < h; y++) {
		const uint16_t *src = pbuf + y * w;
		for (x = 0; x < w; x++) {
			uint16_t c = src[x];
			unsigned long px = c;
			if (img->bits_per_pixel >= 24)
				px = rgb565_to_xrgb8888(c);
			XPutPixel(img, x, y, px);
		}
	}
}

static void copy_hw_color_to_surface(GLXContext ctx)
{
	size_t src_stride_px = ((size_t)ctx->width + 15u) & ~(size_t)15u;
	size_t src_stride_bytes = src_stride_px * sizeof(uint16_t);
	size_t row_bytes = (size_t)ctx->width * sizeof(uint16_t);
	const uint8_t *src = (const uint8_t *)ctx->color_mmap;

	if (!ctx->sw_pbuf &&
	    src_stride_bytes == (size_t)ctx->ximg->bytes_per_line &&
	    row_bytes == src_stride_bytes) {
		memcpy(ctx->ximg->data, src, row_bytes * (size_t)ctx->height);
		return;
	}
	if (!ctx->sw_pbuf) {
		int y;
		uint8_t *dst = (uint8_t *)ctx->ximg->data;
		for (y = 0; y < ctx->height; y++) {
			memcpy(dst + (size_t)y * (size_t)ctx->ximg->bytes_per_line,
			       src + (size_t)y * src_stride_bytes,
			       row_bytes);
		}
		return;
	}
	{
		int y;
		uint8_t *dst = (uint8_t *)ctx->sw_pbuf;
		for (y = 0; y < ctx->height; y++) {
			memcpy(dst + (size_t)y * row_bytes,
			       src + (size_t)y * src_stride_bytes,
			       row_bytes);
		}
		convert_pbuf_to_ximg(ctx->ximg, ctx->sw_pbuf, ctx->width, ctx->height);
	}
}

static Window find_top_ancestor(Display *dpy, Window root, Window w)
{
	Window cur = w, r = None, parent = None;
	Window *children = NULL;
	unsigned int nchildren = 0;

	if (!XQueryTree(dpy, cur, &r, &parent, &children, &nchildren))
		return None;
	if (children)
		XFree(children);
	while (parent != None && parent != root) {
		cur = parent;
		children = NULL;
		nchildren = 0;
		if (!XQueryTree(dpy, cur, &r, &parent, &children, &nchildren))
			return None;
		if (children)
			XFree(children);
	}
	return (parent == root) ? cur : None;
}

static int drawable_is_unobstructed(Display *dpy, Window root,
				      GLXDrawable drawable,
				      int rx, int ry, int w, int h,
				      Window *top_out)
{
	Window cur = (Window)drawable;
	Window top = None;
	Window r = None, parent = None;
	Window *children = NULL;
	unsigned int nchildren = 0;
	XWindowAttributes attr;
	int rx2 = rx + w, ry2 = ry + h;
	unsigned int i;
	int found_top = 0;

	if (top_out)
		*top_out = None;
	/* Drawable itself must be viewable and have no viewable child overlays. */
	if (!XGetWindowAttributes(dpy, cur, &attr) || attr.map_state != IsViewable)
		return 0;
	if (!XQueryTree(dpy, cur, &r, &parent, &children, &nchildren))
		return 0;
	for (i = 0; i < nchildren; i++) {
		XWindowAttributes ca;
		if (XGetWindowAttributes(dpy, children[i], &ca) &&
		    ca.map_state == IsViewable) {
			XFree(children);
			return 0;
		}
	}
	if (children)
		XFree(children);

	/* Walk up to top-level ancestor directly under root (handles reparenting WMs). */
	while (parent != None && parent != root) {
		cur = parent;
		children = NULL;
		nchildren = 0;
		if (!XQueryTree(dpy, cur, &r, &parent, &children, &nchildren))
			return 0;
		if (children)
			XFree(children);
	}
	if (parent != root)
		return 0;
	top = cur;
	if (top_out)
		*top_out = top;

	/* Check all top-level windows stacked above 'top' for bounding-box overlap. */
	children = NULL;
	nchildren = 0;
	if (!XQueryTree(dpy, root, &r, &parent, &children, &nchildren))
		return 0;
	for (i = 0; i < nchildren; i++) {
		if (!found_top) {
			if (children[i] == top)
				found_top = 1;
			continue;
		}
		if (XGetWindowAttributes(dpy, children[i], &attr) &&
		    attr.map_state == IsViewable) {
			int wx0 = attr.x;
			int wy0 = attr.y;
			int wx1 = wx0 + attr.width + 2 * attr.border_width;
			int wy1 = wy0 + attr.height + 2 * attr.border_width;
			if (wx0 < rx2 && wx1 > rx && wy0 < ry2 && wy1 > ry) {
				XFree(children);
				return 0;
			}
		}
	}
	if (children)
		XFree(children);
	return found_top;
}

static void mon_refresh_present_state(GLXContext ctx, Display *dpy,
				      GLXDrawable drawable)
{
	Display *md = ctx->mon_dpy ? ctx->mon_dpy : dpy;
	Window root = RootWindow(md, ctx->screen);
	Window child = None;
	Window top = None;
	int rx = 0, ry = 0;

	ctx->cached_coords_ok = 0;
	ctx->cached_unobstructed = 0;
	if (XTranslateCoordinates(md, (Window)drawable, root,
				  0, 0, &rx, &ry, &child) &&
	    rx >= 0 && ry >= 0 &&
	    (uint32_t)rx + (uint32_t)ctx->width <= ctx->fb_width &&
	    (uint32_t)ry + (uint32_t)ctx->height <= ctx->fb_height) {
		ctx->cached_rx = rx;
		ctx->cached_ry = ry;
		ctx->cached_coords_ok = 1;
		if (ctx->present_mode == AE350_PRESENT_DIRECT) {
			ctx->cached_unobstructed = 1;
			top = find_top_ancestor(md, root, (Window)drawable);
		} else {
			ctx->cached_unobstructed = drawable_is_unobstructed(
				md, root, drawable, rx, ry,
				ctx->width, ctx->height, &top);
		}
	} else {
		top = find_top_ancestor(md, root, (Window)drawable);
	}

	if (ctx->mon_dpy) {
		if (ctx->mon_drawable != (Window)drawable) {
			XSelectInput(ctx->mon_dpy, (Window)drawable,
				     VisibilityChangeMask | StructureNotifyMask);
			ctx->mon_drawable = (Window)drawable;
		}
		if (top != None && top != (Window)drawable && top != ctx->mon_top) {
			XSelectInput(ctx->mon_dpy, top, StructureNotifyMask);
			ctx->mon_top = top;
		}
		XFlush(ctx->mon_dpy);
	}
	ctx->mon_dirty = 0;
}

static void mon_poll_present_state(GLXContext ctx, Display *dpy,
				   GLXDrawable drawable)
{
	int need_refresh = ctx->mon_dirty || (ctx->mon_drawable != (Window)drawable);

	if (!ctx->mon_dpy) {
		mon_refresh_present_state(ctx, dpy, drawable);
		return;
	}
	if (!need_refresh) {
		while (XEventsQueued(ctx->mon_dpy, QueuedAfterReading) > 0) {
			XEvent ev;
			XNextEvent(ctx->mon_dpy, &ev);
			if (ev.type == VisibilityNotify &&
			    ev.xvisibility.window == ctx->mon_drawable) {
				if (ctx->present_mode != AE350_PRESENT_DIRECT) {
					ctx->cached_unobstructed =
						(ev.xvisibility.state == VisibilityUnobscured) ? 1 : 0;
				}
			} else if (ev.type == ConfigureNotify ||
				   ev.type == ReparentNotify ||
				   ev.type == MapNotify ||
				   ev.type == UnmapNotify ||
				   ev.type == GravityNotify) {
				need_refresh = 1;
			}
		}
	}
	if (need_refresh)
		mon_refresh_present_state(ctx, dpy, drawable);
}

void glXSwapBuffers(Display *dpy, GLXDrawable drawable)
{
	GLXContext ctx = g_cur_ctx;

	if (!ctx || !ctx->ximg)
		return;
	if (ctx->hw_mode && ctx->gfx_fd >= 0 && ctx->color_mmap) {
		if (ctx->present_mode != AE350_PRESENT_X11_COPY &&
		    ctx->fb_format == 0u) {
			uint64_t tx0 = ctx->profile_en ? prof_now_us() : 0;
			mon_poll_present_state(ctx, dpy, drawable);
			if (ctx->profile_en)
				ctx->prof_xcheck_us += prof_now_us() - tx0;
			if (ctx->cached_coords_ok && ctx->cached_unobstructed &&
			    hw_submit_cmdlist(ctx, 1, ctx->cached_rx, ctx->cached_ry, 0) == 0) {
				if (ctx->profile_en)
					ctx->prof_direct_hits++;
				return;
			}
		}
		/* The CPU copies the color buffer next: completes synchronously. */
		hw_submit_cmdlist(ctx, 0, 0, 0, 1);
		hw_wait(ctx);
		{
			uint64_t tc0 = ctx->profile_en ? prof_now_us() : 0;
			copy_hw_color_to_surface(ctx);
			if (ctx->use_shm) {
				XShmPutImage(dpy, drawable, ctx->gc, ctx->ximg, 0, 0, 0, 0,
					     (unsigned)ctx->width, (unsigned)ctx->height, False);
			} else {
				XPutImage(dpy, drawable, ctx->gc, ctx->ximg, 0, 0, 0, 0,
					  (unsigned)ctx->width, (unsigned)ctx->height);
			}
			XSync(dpy, False);
			if (ctx->profile_en) {
				ctx->prof_copy_us += prof_now_us() - tc0;
				ctx->prof_copy_hits++;
			}
		}
		return;
	} else if (ctx->sw_pbuf) {
		convert_pbuf_to_ximg(ctx->ximg, ctx->sw_pbuf, ctx->width, ctx->height);
	}

	if (ctx->use_shm) {
		XShmPutImage(dpy, drawable, ctx->gc, ctx->ximg, 0, 0, 0, 0,
			     (unsigned)ctx->width, (unsigned)ctx->height, False);
	} else {
		XPutImage(dpy, drawable, ctx->gc, ctx->ximg, 0, 0, 0, 0,
			  (unsigned)ctx->width, (unsigned)ctx->height);
	}
	XSync(dpy, False);
}

void glXWaitGL(void)
{
	hw_submit_cmdlist(g_cur_ctx, 0, 0, 0, 0);
	hw_wait(g_cur_ctx);
}

static void hw_finish_hook(void)
{
	glXWaitGL();
}
void glXWaitX(void) {}
GLXContext glXGetCurrentContext(void) { return g_cur_ctx; }
GLXDrawable glXGetCurrentDrawable(void) { return g_cur_ctx ? g_cur_ctx->drawable : 0; }

const char *ae350_glx_backend_name(void)
{
	if (!g_cur_ctx)
		return "none";
	return g_cur_ctx->hw_mode ? "HW-AE350-GFX3D" : "SW-TinyGL";
}

unsigned long ae350_glx_last_pixels_out(void)
{
	return g_cur_ctx ? g_cur_ctx->last_pixels_out : 0ul;
}

unsigned long ae350_glx_last_hw_cycles(void)
{
	return g_cur_ctx ? g_cur_ctx->last_hw_cycles : 0ul;
}
