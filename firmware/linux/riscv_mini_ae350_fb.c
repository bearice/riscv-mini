// SPDX-License-Identifier: GPL-2.0-only
/*
 * ae350_video fbdev driver for the Tang Mega 138K Pro (Andes AE350 SoC).
 *
 * Drives the AE350 video scanout engine (fixed modes + programmable custom
 * modes in RGB565/XRGB1555) with double-buffered frame present, and uses
 * the GFX2D accelerator for fillrect/copyarea/imageblit (fbcon text).
 */
#include <linux/atomic.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/dma-map-ops.h>
#include <linux/fb.h>
#include <linux/io.h>
#include <linux/jiffies.h>
#include <linux/log2.h>
#include <linux/math64.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/sched.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/uaccess.h>
#include <linux/workqueue.h>

#include "riscv_mini_ae350_regs.h"
#include "ae350_gfx3d_uapi.h"

#define AE350_GFX3D_MAX_CLIENTS		8u

struct ae350_gfx3d_ctx;

struct ae350_fb {
	struct device *dev;
	void __iomem *csr;	/* video engine */
	void __iomem *gfx;	/* gfx2d accelerator (may be NULL) */
	struct fb_info *info;
	u32 format;		/* AE350_FMT_* */
	u32 bpp;		/* bytes per pixel */
	u32 mode_index;
	u32 width;
	u32 height;
	u32 stride;		/* bytes per line */
	u32 frame_bytes;
	dma_addr_t dma[2];
	void *cpu[2];
	u32 active_slot;
	bool blanked;
	u32 palette[16];
	/* Blit bitmap staging: the GFX2D engine reads DDR only, so fbcon
	 * bitmaps (kernel memory) are copied here before IMAGE_BLIT. */
	u8 *scratch;
	dma_addr_t scratch_dma;
	size_t scratch_size;
	spinlock_t gfx_lock;
	/* GFX3D v2 kernel-private DMA command ring & per-fd client tracking. */
	struct mutex gfx3d_lock;
	atomic_t gfx3d_active;
	struct miscdevice gfx3d_misc;
	bool gfx3d_registered;
	u32 gfx3d_hw_version;
	void *gfx3d_cmd_cpu;	/* two halves of gfx3d_cmd_bytes / 2 */
	dma_addr_t gfx3d_cmd_dma;
	size_t gfx3d_cmd_bytes;
	u32 gfx3d_clients;
	struct ae350_gfx3d_ctx *tmem_owner;
	/*
	 * The single in-flight job (gfx3d_lock). Its command half stays
	 * untouched until completion; the next submit fills the other half
	 * while the job runs. gfx3d_active stays set for its whole life, so
	 * GFX2D users fall back to software until it is completed.
	 */
	bool g3d_inflight;
	struct ae350_gfx3d_ctx *g3d_job_ctx;
	u32 g3d_job_buf;
	bool g3d_job_mapped;	/* g3d_job_buf indexes g3d_job_ctx's mapped buffers */
	u32 g3d_job_present;
	u32 g3d_job_rect[4];	/* x, y (slot-adjusted), w, h */
	u32 g3d_job_inval_bytes;
	unsigned long g3d_job_deadline;
	struct delayed_work g3d_reap;
};

static void ae350_fb_clean(struct ae350_fb *fb, u32 slot)
{
	/* VA-type cache command: pass the CPU virtual address, not the
	 * physical dma handle. */
	ae350_cache_clean_range((u32)(uintptr_t)fb->cpu[slot], fb->frame_bytes);
}

static int ae350_present(struct ae350_fb *fb, u32 slot)
{
	u32 status = readl(fb->csr + AE350_V_STATUS);
	int ret;

	ae350_fb_clean(fb, slot);
	/* If this slot is already active, nothing to do. */
	if ((status & 1u) && ((status >> 1) & 1u) == slot)
		return 0;
	if (!(readl(fb->csr + 8) & 0x40u)) /* CAP bit6: runtime output */
		return 0;
	if (!readl(fb->csr + AE350_V_ENABLE)) {
		ret = ae350_video_enable(fb->csr, 1);
		if (ret)
			return ret;
	}
	ret = ae350_video_commit(fb->csr, 1u | (slot << 1));
	if (ret)
		return ret;
	status = readl(fb->csr + AE350_V_STATUS);
	return ((status & 3u) == (1u | (slot << 1)) &&
		readl(fb->csr + AE350_V_ACTIVE_BASE) == fb->dma[slot]) ?
		0 : -EIO;
}

static int ae350_fb_check_var(struct fb_var_screeninfo *var,
			      struct fb_info *info)
{
	struct ae350_fb *fb = info->par;

	if (!var->xres_virtual)
		var->xres_virtual = fb->width;
	if (!var->yres_virtual || var->yres_virtual == fb->height)
		var->yres_virtual = fb->height * 2;
	if (var->xres != fb->width || var->yres != fb->height ||
	    var->xres_virtual != fb->width ||
	    var->yres_virtual != fb->height * 2 ||
	    var->bits_per_pixel != fb->bpp * 8 || var->xoffset ||
	    (var->yoffset != 0 && var->yoffset != fb->height) ||
	    var->grayscale || var->nonstd)
		return -EINVAL;
	var->red = info->var.red;
	var->green = info->var.green;
	var->blue = info->var.blue;
	var->transp = info->var.transp;
	return 0;
}

static int ae350_fb_set_par(struct fb_info *info)
{
	struct ae350_fb *fb = info->par;
	u32 slot = info->var.yoffset ? 1 : 0;
	int ret;

	ret = ae350_present(fb, slot);
	if (!ret)
		fb->active_slot = slot;
	return ret;
}

static int ae350_fb_setcolreg(unsigned regno, unsigned red, unsigned green,
			      unsigned blue, unsigned transp,
			      struct fb_info *info)
{
	struct ae350_fb *fb = info->par;

	if (fb->format == AE350_FMT_INDEX8) {
		if (regno >= 256)
			return -EINVAL;
		u16 val = ((red >> 11) << 11) | ((green >> 10) << 5) | (blue >> 11);
		writel(regno, fb->csr + AE350_V_PALETTE_ADDR);
		writel(val, fb->csr + AE350_V_PALETTE_DATA);
		if (regno < 16)
			fb->palette[regno] = regno;
		return 0;
	}

	if (regno >= 16)
		return -EINVAL;
	if (fb->format == AE350_FMT_XRGB8888 || fb->format == AE350_FMT_RGB888)
		fb->palette[regno] =
			((red >> 8) << 16) | ((green >> 8) << 8) | (blue >> 8);
	else if (fb->format == AE350_FMT_XRGB1555)
		fb->palette[regno] =
			((red >> 11) << 10) | ((green >> 11) << 5) | (blue >> 11);
	else
		fb->palette[regno] =
			((red >> 11) << 11) | ((green >> 10) << 5) | (blue >> 11);
	return 0;
}

static int ae350_fb_blank(int blank, struct fb_info *info)
{
	struct ae350_fb *fb = info->par;
	int ret;

	if (blank != FB_BLANK_UNBLANK) {
		int ret = ae350_video_enable(fb->csr, 0);

		if (ret)
			return -EIO;
		fb->blanked = true;
		return 0;
	}
	ret = ae350_present(fb, fb->active_slot);
	if (!ret)
		fb->blanked = false;
	return ret;
}

static int ae350_fb_mmap(struct fb_info *info, struct vm_area_struct *vma)
{
	struct ae350_fb *fb = info->par;

	return dma_mmap_coherent(info->device, vma, fb->cpu[0], fb->dma[0],
				 fb->frame_bytes * 2);
}

static int ae350_fb_pan_display(struct fb_var_screeninfo *var,
				struct fb_info *info)
{
	struct ae350_fb *fb = info->par;
	u32 slot;
	int ret;

	if (var->xoffset != 0 || (var->yoffset != 0 && var->yoffset != fb->height))
		return -EINVAL;
	slot = var->yoffset ? 1 : 0;
	ret = ae350_present(fb, slot);
	if (!ret)
		fb->active_slot = slot;
	return ret;
}

/*
 * GFX2D-backed accel.  fbcon passes coordinates in the *virtual* screen
 * space (they include xoffset/yoffset and can span both buffers), so the
 * slot is derived from the coordinate itself: slot = y / height.
 */

static u32 ae350_phys(struct ae350_fb *fb, u32 x, u32 y)
{
	u32 slot = y >= fb->height ? 1 : 0;

	return (u32)fb->dma[slot] + (x + (y - slot * fb->height) * fb->width) * fb->bpp;
}

static void *ae350_cpu_addr(struct ae350_fb *fb, u32 x, u32 y)
{
	u32 slot = y >= fb->height ? 1 : 0;

	return (u8 *)fb->cpu[slot] + (x + (y - slot * fb->height) * fb->width) * fb->bpp;
}

static void ae350_fb_cctl_rect(struct ae350_fb *fb, u32 x, u32 y,
			       u32 width, u32 height, u32 cmd)
{
	u32 r, bytes;

	if (!width || !height || x >= fb->width || y >= fb->height * 2)
		return;
	if (x + width > fb->width)
		width = fb->width - x;
	if (y + height > fb->height * 2)
		height = fb->height * 2 - y;
	bytes = width * fb->bpp;

	/* Fast path: full-width rect within a single buffer slot is contiguous. */
	if (x == 0 && bytes == fb->stride &&
	    (y < fb->height ? (y + height <= fb->height) : true)) {
		u32 addr = (u32)(uintptr_t)ae350_cpu_addr(fb, 0, y);

		ae350_cache_cctl_range(addr, height * fb->stride, cmd);
		return;
	}

	for (r = 0; r < height; r++) {
		u32 addr = (u32)(uintptr_t)ae350_cpu_addr(fb, x, y + r);

		ae350_cache_cctl_range_nofence(addr, bytes, cmd);
	}
	asm volatile("fence" ::: "memory");
}

static inline void ae350_fb_clean_rect(struct ae350_fb *fb, u32 x, u32 y,
				       u32 width, u32 height)
{
	ae350_fb_cctl_rect(fb, x, y, width, height, 1u);
}

static inline void ae350_fb_inval_rect(struct ae350_fb *fb, u32 x, u32 y,
				       u32 width, u32 height)
{
	ae350_fb_cctl_rect(fb, x, y, width, height, 0u);
}

static void ae350_gfx_write_desc(struct ae350_fb *fb, u32 op,
				 u32 src, u32 dst, u32 src_stride, u32 dst_stride,
				 u32 width, u32 height, u32 fg, u32 bg, u32 wb)
{
	void __iomem *g = fb->gfx;

	writel(op, g + AE350_G_OP);
	writel(src, g + AE350_G_SRC_ADDR);
	writel(dst, g + AE350_G_DST_ADDR);
	writel(src_stride, g + AE350_G_SRC_STRIDE);
	writel(dst_stride, g + AE350_G_DST_STRIDE);
	writel(width, g + AE350_G_WIDTH);
	writel(height, g + AE350_G_HEIGHT);
	writel(fg, g + AE350_G_FG_COLOR);
	writel(bg, g + AE350_G_BG_COLOR);
	writel(wb, g + AE350_G_BLIT_SRC_WB);
	writel(fb->format, g + AE350_G_FORMAT);
}

static int ae350_gfx_ready(struct ae350_fb *fb)
{
	return fb->gfx && !atomic_read(&fb->gfx3d_active) &&
		(fb->format <= AE350_FMT_XRGB1555) &&
		readl(fb->gfx) == AE350_GFX2D_ID &&
		!(readl(fb->gfx + AE350_G_STATUS) & AE350_G_STATUS_BUSY);
}

static void ae350_fb_fillrect(struct fb_info *info,
			      const struct fb_fillrect *rect)
{
	struct ae350_fb *fb = info->par;
	u32 dst;
	u32 color;

	if (rect->rop == ROP_COPY && fb->gfx &&
	    rect->width && rect->height &&
	    rect->dy + rect->height <=
		(rect->dy >= fb->height ? fb->height * 2 : fb->height)) {
		unsigned long flags;
		int rc = -EBUSY;

		dst = ae350_phys(fb, rect->dx, rect->dy);
		color = rect->color < 16 ? ((u32 *)info->pseudo_palette)[rect->color] :
					   rect->color;
		spin_lock_irqsave(&fb->gfx_lock, flags);
		if (ae350_gfx_ready(fb)) {
			ae350_fb_clean_rect(fb, rect->dx, rect->dy,
					    rect->width, rect->height);
			ae350_gfx_write_desc(fb, AE350_GFX_FILL, 0, dst, 0,
					     fb->stride, rect->width, rect->height,
					     color, 0, 0);
			rc = ae350_gfx2d_run(fb->gfx);
			if (!rc)
				ae350_fb_inval_rect(fb, rect->dx, rect->dy,
						    rect->width, rect->height);
		}
		spin_unlock_irqrestore(&fb->gfx_lock, flags);
		if (!rc)
			return;
	}
	sys_fillrect(info, rect);
	ae350_fb_clean_rect(fb, rect->dx, rect->dy, rect->width, rect->height);
}

static void ae350_fb_copyarea(struct fb_info *info,
			      const struct fb_copyarea *area)
{
	struct ae350_fb *fb = info->par;
	u32 src, dst;

	if (fb->gfx && area->width && area->height &&
	    (area->sy >= fb->height) == (area->dy >= fb->height)) {
		/*
		 * When copying rightward within overlapping columns on the same
		 * scanline, hardware forward beat traversal would overwrite
		 * source beats before they are read. Fall back to software copy.
		 */
		if (area->sy == area->dy && area->sx < area->dx &&
		    area->sx + area->width > area->dx) {
			sys_copyarea(info, area);
			ae350_fb_clean_rect(fb, area->dx, area->dy,
					    area->width, area->height);
			return;
		}
		src = ae350_phys(fb, area->sx, area->sy);
		dst = ae350_phys(fb, area->dx, area->dy);
		if ((src % 32) == (dst % 32)) {
			unsigned long flags;
			int rc = -EBUSY;

			spin_lock_irqsave(&fb->gfx_lock, flags);
			if (ae350_gfx_ready(fb)) {
				ae350_fb_clean_rect(fb, area->sx, area->sy,
						    area->width, area->height);
				ae350_fb_clean_rect(fb, area->dx, area->dy,
						    area->width, area->height);
				ae350_gfx_write_desc(fb, AE350_GFX_COPY, src, dst,
						     fb->stride, fb->stride, area->width,
						     area->height, 0, 0, 0);
				rc = ae350_gfx2d_run(fb->gfx);
				if (!rc)
					ae350_fb_inval_rect(fb, area->dx, area->dy,
							    area->width, area->height);
			}
			spin_unlock_irqrestore(&fb->gfx_lock, flags);
			if (!rc)
				return;
		}
	}
	sys_copyarea(info, area);
	ae350_fb_clean_rect(fb, area->dx, area->dy, area->width, area->height);
}

static void ae350_fb_imageblit(struct fb_info *info,
			       const struct fb_image *image)
{
	struct ae350_fb *fb = info->par;
	u32 dst;
	u32 bytes_per_row;
	size_t total;
	u32 fg, bg;

	if (fb->gfx && image->depth == 1 &&
	    image->width >= 1 && image->height >= 1) {
		dst = ae350_phys(fb, image->dx, image->dy);
		bytes_per_row = (image->width + 7) / 8;
		total = (size_t)bytes_per_row * image->height;
		if (total <= fb->scratch_size && (dst % fb->bpp) == 0 &&
		    fb->format != AE350_FMT_RGB888 &&
		    image->dy + image->height <=
			(image->dy >= fb->height ? fb->height * 2 : fb->height)) {
			unsigned long flags;
			int rc = -EBUSY;

			fg = image->fg_color < 16 ? ((u32 *)info->pseudo_palette)[image->fg_color] :
						    image->fg_color;
			bg = image->bg_color < 16 ? ((u32 *)info->pseudo_palette)[image->bg_color] :
						    image->bg_color;
			spin_lock_irqsave(&fb->gfx_lock, flags);
			if (ae350_gfx_ready(fb)) {
				memcpy(fb->scratch, image->data, total);
				ae350_cache_clean_range((u32)(uintptr_t)fb->scratch, total);
				ae350_fb_clean_rect(fb, image->dx, image->dy,
						    image->width, image->height);
				ae350_gfx_write_desc(fb, AE350_GFX_BLIT,
						     (u32)fb->scratch_dma, dst,
						     bytes_per_row, fb->stride,
						     image->width, image->height,
						     fg, bg,
						     bytes_per_row);
				rc = ae350_gfx2d_run(fb->gfx);
				if (!rc)
					ae350_fb_inval_rect(fb, image->dx, image->dy,
							    image->width, image->height);
			}
			spin_unlock_irqrestore(&fb->gfx_lock, flags);
			if (!rc)
				return;
		}
	}
	sys_imageblit(info, image);
	ae350_fb_clean_rect(fb, image->dx, image->dy, image->width, image->height);
}

static int ae350_fb_sync(struct fb_info *info)
{
	struct ae350_fb *fb = info->par;

	/* VA-type cache command needs the CPU virtual address. Note the
	 * framebuffer region is vmalloc-free dma-coherent memory; the
	 * CPU pointer is the cacheable kernel mapping. */
	ae350_cache_clean_range((u32)(uintptr_t)fb->cpu[0],
				fb->frame_bytes * 2);
	return 0;
}

static ssize_t ae350_fb_write(struct fb_info *info, const char __user *buf,
			      size_t count, loff_t *ppos)
{
	struct ae350_fb *fb = info->par;
	loff_t pos = *ppos;
	ssize_t ret;

	ret = fb_sys_write(info, buf, count, ppos);
	if (ret > 0 && pos < fb->frame_bytes * 2) {
		size_t len = min_t(size_t, ret, fb->frame_bytes * 2 - pos);
		ae350_cache_clean_range((u32)(uintptr_t)fb->cpu[0] + (u32)pos, len);
	}
	return ret;
}

struct ae350_fb_blend_req {
	__u32 src_x;
	__u32 src_y;
	__u32 dst_x;
	__u32 dst_y;
	__u32 width;
	__u32 height;
	__u8 alpha;
	__u8 pad[3];
	__u32 flags;
};

struct ae350_fb_scale_req {
	__u32 src_x;
	__u32 src_y;
	__u32 src_width;
	__u32 src_height;
	__u32 dst_x;
	__u32 dst_y;
	__u32 dst_width;
	__u32 dst_height;
	__u32 u0;
	__u32 v0;
	__u32 du_dx;
	__u32 dv_dy;
	__u8 alpha;
	__u8 pad[3];
	__u32 flags;
};

#define AE350_FBIO_BLEND _IOW('A', 0x01, struct ae350_fb_blend_req)
#define AE350_FBIO_SCALE _IOW('A', 0x02, struct ae350_fb_scale_req)

static bool ae350_fb_rect_in_bounds(const struct ae350_fb *fb,
				    u32 x, u32 y, u32 w, u32 h)
{
	u32 max_y = fb->height * 2u;

	return w && h && x < fb->width && y < max_y &&
	       w <= fb->width - x && h <= max_y - y;
}

static int ae350_fb_ioctl(struct fb_info *info, unsigned int cmd,
			  unsigned long arg)
{
	struct ae350_fb *fb = info->par;
	void __user *argp = (void __user *)arg;
	unsigned long flags;

	if (!fb->gfx || fb->format == AE350_FMT_RGB888 ||
	    fb->format == AE350_FMT_INDEX8)
		return -ENODEV;

	switch (cmd) {
	case AE350_FBIO_BLEND: {
		struct ae350_fb_blend_req req;
		u32 src_phys, dst_phys;
		int rc;

		if (copy_from_user(&req, argp, sizeof(req)))
			return -EFAULT;
		if (!ae350_fb_rect_in_bounds(fb, req.src_x, req.src_y,
					     req.width, req.height) ||
		    !ae350_fb_rect_in_bounds(fb, req.dst_x, req.dst_y,
					     req.width, req.height))
			return -EINVAL;
		src_phys = ae350_phys(fb, req.src_x, req.src_y);
		dst_phys = ae350_phys(fb, req.dst_x, req.dst_y);
		spin_lock_irqsave(&fb->gfx_lock, flags);
		if (!ae350_gfx_ready(fb)) {
			spin_unlock_irqrestore(&fb->gfx_lock, flags);
			return -EBUSY;
		}
		ae350_fb_clean_rect(fb, req.src_x, req.src_y, req.width, req.height);
		ae350_fb_clean_rect(fb, req.dst_x, req.dst_y, req.width, req.height);
		rc = ae350_gfx2d_blend(fb->gfx, src_phys, fb->stride, fb->format,
				       dst_phys, fb->stride, fb->format,
				       req.width, req.height, req.alpha, req.flags);
		if (!rc)
			ae350_fb_inval_rect(fb, req.dst_x, req.dst_y, req.width, req.height);
		spin_unlock_irqrestore(&fb->gfx_lock, flags);
		if (rc)
			return rc < 0 ? rc : -EIO;
		return 0;
	}
	case AE350_FBIO_SCALE: {
		struct ae350_fb_scale_req req;
		u32 src_phys, dst_phys, du_dx, dv_dy;
		int rc;

		if (copy_from_user(&req, argp, sizeof(req)))
			return -EFAULT;
		if (!ae350_fb_rect_in_bounds(fb, req.src_x, req.src_y,
					     req.src_width, req.src_height) ||
		    !ae350_fb_rect_in_bounds(fb, req.dst_x, req.dst_y,
					     req.dst_width, req.dst_height))
			return -EINVAL;
		src_phys = ae350_phys(fb, req.src_x, req.src_y);
		dst_phys = ae350_phys(fb, req.dst_x, req.dst_y);
		du_dx = req.du_dx ? req.du_dx : ((req.src_width << 16) / req.dst_width);
		dv_dy = req.dv_dy ? req.dv_dy : ((req.src_height << 16) / req.dst_height);
		spin_lock_irqsave(&fb->gfx_lock, flags);
		if (!ae350_gfx_ready(fb)) {
			spin_unlock_irqrestore(&fb->gfx_lock, flags);
			return -EBUSY;
		}
		ae350_fb_clean_rect(fb, req.src_x, req.src_y, req.src_width, req.src_height);
		ae350_fb_clean_rect(fb, req.dst_x, req.dst_y, req.dst_width, req.dst_height);
		rc = ae350_gfx2d_scale(fb->gfx, src_phys, fb->stride,
				       req.src_width, req.src_height, fb->format,
				       dst_phys, fb->stride,
				       req.dst_width, req.dst_height, fb->format,
				       req.u0, req.v0, du_dx, dv_dy,
				       req.alpha, req.flags);
		if (!rc)
			ae350_fb_inval_rect(fb, req.dst_x, req.dst_y, req.dst_width, req.dst_height);
		spin_unlock_irqrestore(&fb->gfx_lock, flags);
		if (rc)
			return rc < 0 ? rc : -EIO;
		return 0;
	}
	default:
		return -ENOTTY;
	}
}

static const struct fb_ops ae350_fb_ops = {
	.owner = THIS_MODULE,
	.fb_check_var = ae350_fb_check_var,
	.fb_set_par = ae350_fb_set_par,
	.fb_setcolreg = ae350_fb_setcolreg,
	.fb_blank = ae350_fb_blank,
	.fb_mmap = ae350_fb_mmap,
	.fb_pan_display = ae350_fb_pan_display,
	.fb_fillrect = ae350_fb_fillrect,
	.fb_copyarea = ae350_fb_copyarea,
	.fb_imageblit = ae350_fb_imageblit,
	.fb_ioctl = ae350_fb_ioctl,
	.fb_sync = ae350_fb_sync,
	.fb_read = fb_sys_read,
	.fb_write = ae350_fb_write,
};

struct ae350_gfx3d_ctx {
	struct ae350_fb *fb;
	void *color_cpu;
	dma_addr_t color_dma;
	size_t color_bytes;
	void *z_cpu;
	dma_addr_t z_dma;
	size_t z_bytes;
	u32 tmem_shadow[AE350_GFX3D_TMEM_MAX_TEXELS];
	u32 tex_cfg;
	u32 tex_count;
	bool tex_valid;
	/* Completed but unreported job statistics (gfx3d_lock). */
	u32 done_pixels;
	u32 done_cycles;
	u32 done_jobs;
	int async_err;
	/*
	 * Mapped command buffers (AE350_GFX3D_SUBMIT_MAPPED), allocated on the
	 * first mmap. ucmd_busy: the buffer was submitted and its user pages
	 * are unmapped; the next fault waits for the job and maps them again.
	 * ucmd_vma/ucmd_mm are protected by the mm's mmap lock and gfx3d_lock.
	 */
	void *ucmd_cpu[2];
	dma_addr_t ucmd_dma[2];
	bool ucmd_busy[2];
	u32 ucmd_mapped[2];	/* bytes from the buffer start that may be mapped */
	struct vm_area_struct *ucmd_vma;
	struct mm_struct *ucmd_mm;
};

/*
 * Retire the in-flight job. With wait, poll until the engine is idle (sleeping
 * once the job has run for a while); otherwise return -EBUSY if it is still
 * running. Caller holds gfx3d_lock. Statistics and errors go to the owning
 * client; the CPU's view of the written pixels is invalidated here.
 */
static int ae350_gfx3d_complete_locked(struct ae350_fb *fb, bool wait)
{
	struct ae350_gfx3d_ctx *jc = fb->g3d_job_ctx;
	void __iomem *gfx = fb->gfx;
	unsigned long irq_flags;
	u32 st, polls = 0;
	int rc = 0;

	if (!fb->g3d_inflight)
		return 0;
	for (;;) {
		st = readl(gfx + AE350_G3D_STATUS);
		if (!(st & AE350_G3D_STATUS_BUSY))
			break;
		if (!wait)
			return -EBUSY;
		if (time_after(jiffies, fb->g3d_job_deadline)) {
			rc = -ETIMEDOUT;
			break;
		}
		cpu_relax();
		if ((++polls & 1023u) == 0u)
			cond_resched();
	}
	if (!rc && (st & AE350_G3D_STATUS_ERR_PARAM))
		rc = -EIO;
	if (rc) {
		dev_err_ratelimited(fb->dev,
			"gfx3d job err rc=%d st=%08x buf=%u px=%u cyc=%u\n",
			rc, st, fb->g3d_job_buf,
			readl(gfx + AE350_G3D_PIXELS_OUT),
			readl(gfx + AE350_G3D_CYCLES));
	}
	if (jc) {
		if (rc) {
			jc->async_err = rc;
		} else {
			jc->done_pixels += readl(gfx + AE350_G3D_PIXELS_OUT);
			jc->done_cycles += readl(gfx + AE350_G3D_CYCLES);
			jc->done_jobs++;
		}
	}
	if (fb->g3d_job_present)
		ae350_fb_inval_rect(fb, fb->g3d_job_rect[0], fb->g3d_job_rect[1],
				    fb->g3d_job_rect[2], fb->g3d_job_rect[3]);
	else if (jc && fb->g3d_job_inval_bytes)
		ae350_cache_inval_range((u32)(uintptr_t)jc->color_cpu,
					fb->g3d_job_inval_bytes);
	/*
	 * A timed-out engine is still busy: keep 2D away from it. Later
	 * submits fail its pre-launch idle check instead of overlapping it.
	 */
	fb->g3d_inflight = false;
	fb->g3d_job_ctx = NULL;
	if (rc != -ETIMEDOUT) {
		spin_lock_irqsave(&fb->gfx_lock, irq_flags);
		atomic_set(&fb->gfx3d_active, 0);
		spin_unlock_irqrestore(&fb->gfx_lock, irq_flags);
	}
	return rc;
}

/* Retires an idle in-flight job when its client stops submitting. */
static void ae350_gfx3d_reap_work(struct work_struct *work)
{
	struct ae350_fb *fb = container_of(to_delayed_work(work),
					   struct ae350_fb, g3d_reap);
	bool again;

	mutex_lock(&fb->gfx3d_lock);
	again = ae350_gfx3d_complete_locked(fb, false) == -EBUSY;
	mutex_unlock(&fb->gfx3d_lock);
	if (again)
		schedule_delayed_work(&fb->g3d_reap, 1);
}

static void ae350_gfx3d_take_stats(struct ae350_gfx3d_ctx *ctx,
				   u32 *pixels, u32 *cycles, u32 *jobs)
{
	*pixels = ctx->done_pixels;
	*cycles = ctx->done_cycles;
	if (jobs)
		*jobs = ctx->done_jobs;
	ctx->done_pixels = 0u;
	ctx->done_cycles = 0u;
	ctx->done_jobs = 0u;
}

static int ae350_gfx3d_validate_user_cmdlist(const u32 *cmd, u32 cmd_bytes,
					     u32 width, u32 height,
					     u32 *end_off_out)
{
	u32 off = 32u;
	u32 limit = 32u + cmd_bytes;
	u32 end_off = limit;

	while (off < limit) {
		const u32 *w = cmd + (off >> 2);
		u32 w0 = w[0];
		u32 op = w0 & 0xFu;

		if (op == 0u) {
			/* CMD_END: reject nonzero reserved bits, truncate prefix at off. */
			if (w0 != 0u)
				return -EINVAL;
			end_off = off;
			break;
		} else if (op == 2u) {
			/* CMD_CLEAR (32 B): check reserved bits and overflow-safe bounds. */
			u32 x = w[1] & 0xFFFu;
			u32 y = (w[1] >> 16) & 0xFFFu;
			u32 cw = w[2] & 0xFFFu;
			u32 ch = (w[2] >> 16) & 0xFFFu;

			if ((w0 & ~0x3Fu) || (w[1] & 0xF000F000u) ||
			    (w[2] & 0xF000F000u) || (w[4] & 0xFFFF0000u) ||
			    w[5] || w[6] || w[7])
				return -EINVAL;
			if (x > width || cw > width - x ||
			    y > height || ch > height - y)
				return -EINVAL;
			off += 32u;
		} else if (op == 3u) {
			/* CMD_TRAP_RGB (64 B): forbid persp/ov_tex, reserved bits, OOB y. */
			u32 flags = (w0 >> 4) & 0xFu;
			u32 y_start = (w0 >> 8) & 0xFFFu;
			u32 y_count = (w0 >> 20) & 0xFFFu;

			if (limit - off < 64u)
				return -EINVAL;
			if ((flags & ((1u << 1) | (1u << 3))) ||
			    (w[14] & 0x00FFFFC0u) || w[15] != 0u)
				return -EINVAL;
			if (y_start > height || y_count > height - y_start)
				return -EINVAL;
			off += 64u;
		} else if (op == 4u) {
			/* CMD_TRAP_TEX (128 B): check reserved bits and y bounds. */
			u32 y_start = (w0 >> 8) & 0xFFFu;
			u32 y_count = (w0 >> 20) & 0xFFFu;

			if (limit - off < 128u)
				return -EINVAL;
			if ((w[14] & 0x00FFFFC0u) || (w[15] & ~0x01FFFFFFu) ||
			    (w[25] | w[26] | w[27] | w[28] | w[29] | w[30] | w[31]))
				return -EINVAL;
			if (y_start > height || y_count > height - y_start)
				return -EINVAL;
			off += 128u;
		} else {
			/* Reject CMD_SET_TARGET, CMD_BLIT_RGB565, CMD_LOAD_TMEM, unknown. */
			return -EINVAL;
		}
	}

	*end_off_out = end_off;
	return 0;
}

static void ae350_gfx3d_load_tmem(struct ae350_fb *fb,
				  struct ae350_gfx3d_ctx *ctx)
{
	u32 i;

	if (fb->tmem_owner == ctx)
		return;
	if (ctx->tex_valid && ctx->tex_count) {
		writel(ctx->tex_cfg & 0x01FFFFFFu, fb->gfx + AE350_G3D_TEX_CFG);
		writel(0u, fb->gfx + AE350_G3D_TMEM_ADDR);
		for (i = 0; i < ctx->tex_count; i++)
			writel(ctx->tmem_shadow[i], fb->gfx + AE350_G3D_TMEM_DATA);
	} else {
		writel(0u, fb->gfx + AE350_G3D_TEX_CFG);
	}
	fb->tmem_owner = ctx;
}

static int ae350_gfx3d_open(struct inode *inode, struct file *filp)
{
	struct ae350_fb *fb = container_of(filp->private_data, struct ae350_fb,
					   gfx3d_misc);
	struct ae350_gfx3d_ctx *ctx;
	int ret;

	mutex_lock(&fb->gfx3d_lock);
	if (fb->gfx3d_clients >= AE350_GFX3D_MAX_CLIENTS) {
		mutex_unlock(&fb->gfx3d_lock);
		return -EBUSY;
	}
	fb->gfx3d_clients++;
	mutex_unlock(&fb->gfx3d_lock);

	ctx = kvzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx) {
		ret = -ENOMEM;
		goto err_slot;
	}
	ctx->fb = fb;
	ctx->color_bytes = PAGE_ALIGN(AE350_GFX3D_MAX_W * AE350_GFX3D_MAX_H * 2u);
	ctx->z_bytes = PAGE_ALIGN(AE350_GFX3D_MAX_W * AE350_GFX3D_MAX_H * 2u);
	ctx->color_cpu = dma_alloc_coherent(fb->dev, ctx->color_bytes,
					    &ctx->color_dma, GFP_KERNEL);
	ctx->z_cpu = dma_alloc_coherent(fb->dev, ctx->z_bytes,
					&ctx->z_dma, GFP_KERNEL);
	if (!ctx->color_cpu || !ctx->z_cpu ||
	    ctx->color_dma < 4096 || (ctx->color_dma & 31u) ||
	    ctx->color_dma > 0x40000000u - ctx->color_bytes ||
	    ctx->z_dma < 4096 || (ctx->z_dma & 31u) ||
	    ctx->z_dma > 0x40000000u - ctx->z_bytes) {
		ret = (!ctx->color_cpu || !ctx->z_cpu) ? -ENOMEM : -EINVAL;
		goto err_bufs;
	}

	memset(ctx->color_cpu, 0, ctx->color_bytes);
	memset(ctx->z_cpu, 0xFF, ctx->z_bytes);
	ae350_cache_clean_range((u32)(uintptr_t)ctx->color_cpu, ctx->color_bytes);
	ae350_cache_inval_range((u32)(uintptr_t)ctx->color_cpu, ctx->color_bytes);
	ae350_cache_clean_range((u32)(uintptr_t)ctx->z_cpu, ctx->z_bytes);
	ae350_cache_inval_range((u32)(uintptr_t)ctx->z_cpu, ctx->z_bytes);

	filp->private_data = ctx;
	return 0;

err_bufs:
	if (ctx->z_cpu)
		dma_free_coherent(fb->dev, ctx->z_bytes, ctx->z_cpu, ctx->z_dma);
	if (ctx->color_cpu)
		dma_free_coherent(fb->dev, ctx->color_bytes, ctx->color_cpu,
				  ctx->color_dma);
	kvfree(ctx);
err_slot:
	mutex_lock(&fb->gfx3d_lock);
	fb->gfx3d_clients--;
	mutex_unlock(&fb->gfx3d_lock);
	return ret;
}

static int ae350_gfx3d_release(struct inode *inode, struct file *filp)
{
	struct ae350_gfx3d_ctx *ctx = filp->private_data;
	struct ae350_fb *fb;
	int i;

	if (!ctx)
		return 0;
	fb = ctx->fb;
	if (!fb) {
		kvfree(ctx);
		filp->private_data = NULL;
		return 0;
	}

	mutex_lock(&fb->gfx3d_lock);
	if (fb->gfx) {
		ae350_gfx3d_complete_locked(fb, true);
		ae350_gfx3d_wait_idle(fb->gfx, 0x200000u);
	}
	if (fb->tmem_owner == ctx)
		fb->tmem_owner = NULL;
	if (fb->gfx3d_clients)
		fb->gfx3d_clients--;
	mutex_unlock(&fb->gfx3d_lock);

	if (ctx->z_cpu)
		dma_free_coherent(fb->dev, ctx->z_bytes, ctx->z_cpu, ctx->z_dma);
	if (ctx->color_cpu)
		dma_free_coherent(fb->dev, ctx->color_bytes, ctx->color_cpu,
				  ctx->color_dma);
	for (i = 0; i < 2; i++)
		if (ctx->ucmd_cpu[i])
			dma_free_coherent(fb->dev, AE350_GFX3D_UCMD_BYTES,
					  ctx->ucmd_cpu[i], ctx->ucmd_dma[i]);
	kvfree(ctx);
	filp->private_data = NULL;
	return 0;
}

/*
 * Mapped command buffers. A fault maps up to 64 KB from the faulting page
 * (lists are written front to back); if the buffer was submitted, it first
 * waits for the job that runs it, so the client never writes a list the
 * engine may still read. PTEs are installed dirty and accessed: the A25 has
 * no hardware A/D update, so a clean PTE would fault again on the first
 * store to every page.
 */
#define AE350_GFX3D_UCMD_FAULT_BYTES	(64u * 1024u)

static vm_fault_t ae350_gfx3d_ucmd_fault(struct vm_fault *vmf)
{
	struct vm_area_struct *vma = vmf->vma;
	struct ae350_gfx3d_ctx *ctx = vma->vm_private_data;
	struct ae350_fb *fb = ctx->fb;
	unsigned long buf = (vmf->address - vma->vm_start) / AE350_GFX3D_UCMD_BYTES;
	unsigned long base = vma->vm_start + buf * AE350_GFX3D_UCMD_BYTES;
	unsigned long off = (vmf->address - base) & PAGE_MASK;
	unsigned long end = min_t(unsigned long, off + AE350_GFX3D_UCMD_FAULT_BYTES,
				  AE350_GFX3D_UCMD_BYTES);
	pgprot_t prot = __pgprot(pgprot_val(vma->vm_page_prot) |
				 _PAGE_DIRTY | _PAGE_ACCESSED);
	vm_fault_t ret = VM_FAULT_NOPAGE;

	if (buf > 1)
		return VM_FAULT_SIGBUS;
	mutex_lock(&fb->gfx3d_lock);
	if (ctx->ucmd_busy[buf]) {
		if (fb->g3d_inflight && fb->g3d_job_mapped &&
		    fb->g3d_job_ctx == ctx && fb->g3d_job_buf == buf &&
		    ae350_gfx3d_complete_locked(fb, true) == -ETIMEDOUT) {
			/* The engine may still read it: keep it from the client. */
			mutex_unlock(&fb->gfx3d_lock);
			return VM_FAULT_SIGBUS;
		}
		ctx->ucmd_busy[buf] = false;
	}
	if (ctx->ucmd_mapped[buf] < end)
		ctx->ucmd_mapped[buf] = end;
	for (; off < end; off += PAGE_SIZE) {
		ret = vmf_insert_pfn_prot(vma, base + off,
					  virt_to_pfn((u8 *)ctx->ucmd_cpu[buf] + off),
					  prot);
		if (ret != VM_FAULT_NOPAGE)
			break;
	}
	mutex_unlock(&fb->gfx3d_lock);
	return ret;
}

static void ae350_gfx3d_ucmd_close(struct vm_area_struct *vma)
{
	struct ae350_gfx3d_ctx *ctx = vma->vm_private_data;

	mutex_lock(&ctx->fb->gfx3d_lock);
	if (ctx->ucmd_vma == vma) {
		ctx->ucmd_vma = NULL;
		ctx->ucmd_mm = NULL;
	}
	mutex_unlock(&ctx->fb->gfx3d_lock);
}

/* The mapping keeps its exact shape: no split, no move. */
static int ae350_gfx3d_ucmd_may_split(struct vm_area_struct *vma,
				      unsigned long addr)
{
	return -EINVAL;
}

static int ae350_gfx3d_ucmd_mremap(struct vm_area_struct *vma)
{
	return -EINVAL;
}

static const struct vm_operations_struct ae350_gfx3d_ucmd_vm_ops = {
	.fault = ae350_gfx3d_ucmd_fault,
	.close = ae350_gfx3d_ucmd_close,
	.may_split = ae350_gfx3d_ucmd_may_split,
	.mremap = ae350_gfx3d_ucmd_mremap,
};

static int ae350_gfx3d_ucmd_mmap(struct ae350_gfx3d_ctx *ctx,
				 struct vm_area_struct *vma)
{
	struct ae350_fb *fb = ctx->fb;
	int i, ret = 0;

	if (vma->vm_end - vma->vm_start != 2u * AE350_GFX3D_UCMD_BYTES ||
	    !(vma->vm_flags & VM_SHARED))
		return -EINVAL;
	mutex_lock(&fb->gfx3d_lock);
	if (ctx->ucmd_vma) {
		ret = -EBUSY;
		goto out;
	}
	for (i = 0; i < 2; i++) {
		if (ctx->ucmd_cpu[i])
			continue;
		ctx->ucmd_cpu[i] = dma_alloc_coherent(fb->dev, AE350_GFX3D_UCMD_BYTES,
						      &ctx->ucmd_dma[i], GFP_KERNEL);
		if (!ctx->ucmd_cpu[i]) {
			ret = -ENOMEM;
			goto out;
		}
		if (ctx->ucmd_dma[i] < 4096 || (ctx->ucmd_dma[i] & 31u) ||
		    ctx->ucmd_dma[i] > 0x40000000u - AE350_GFX3D_UCMD_BYTES) {
			dma_free_coherent(fb->dev, AE350_GFX3D_UCMD_BYTES,
					  ctx->ucmd_cpu[i], ctx->ucmd_dma[i]);
			ctx->ucmd_cpu[i] = NULL;
			ret = -EINVAL;
			goto out;
		}
		memset(ctx->ucmd_cpu[i], 0, AE350_GFX3D_UCMD_BYTES);
	}
	vm_flags_set(vma, VM_PFNMAP | VM_DONTEXPAND | VM_DONTDUMP | VM_DONTCOPY);
	vma->vm_ops = &ae350_gfx3d_ucmd_vm_ops;
	vma->vm_private_data = ctx;
	ctx->ucmd_vma = vma;
	ctx->ucmd_mm = vma->vm_mm;
	ctx->ucmd_busy[0] = ctx->ucmd_busy[1] = false;
	ctx->ucmd_mapped[0] = ctx->ucmd_mapped[1] = 0;
out:
	mutex_unlock(&fb->gfx3d_lock);
	return ret;
}

static int ae350_gfx3d_mmap(struct file *filp, struct vm_area_struct *vma)
{
	struct ae350_gfx3d_ctx *ctx = filp->private_data;
	struct ae350_fb *fb;
	unsigned long size;

	if (!ctx || !ctx->color_cpu)
		return -ENODEV;
	fb = ctx->fb;
	if (vma->vm_pgoff == AE350_GFX3D_UCMD_MMAP_OFFSET >> PAGE_SHIFT)
		return ae350_gfx3d_ucmd_mmap(ctx, vma);
	if (vma->vm_flags & VM_WRITE)
		return -EACCES;
	vm_flags_clear(vma, VM_MAYWRITE);
	if (vma->vm_pgoff != 0)
		return -EINVAL;
	size = vma->vm_end - vma->vm_start;
	if (!size || size > ctx->color_bytes)
		return -EINVAL;

	return dma_mmap_coherent(fb->dev, vma, ctx->color_cpu, ctx->color_dma,
				 ctx->color_bytes);
}

static long ae350_gfx3d_ioctl(struct file *filp, unsigned int cmd,
			      unsigned long arg)
{
	struct ae350_gfx3d_ctx *ctx = filp->private_data;
	struct ae350_fb *fb;
	void __user *argp = (void __user *)arg;

	if (!ctx)
		return -ENODEV;
	fb = ctx->fb;
	if (!fb->gfx || !fb->gfx3d_cmd_cpu)
		return -ENODEV;

	switch (cmd) {
	case AE350_GFX3D_IOC_INFO: {
		struct ae350_gfx3d_info info = {
			.version = AE350_GFX3D_ABI_VERSION,
			.hw_version = fb->gfx3d_hw_version,
			.max_width = AE350_GFX3D_MAX_W,
			.max_height = AE350_GFX3D_MAX_H,
			.cmd_max_bytes = AE350_GFX3D_USER_CMD_MAX_BYTES,
			.color_mmap_bytes = (u32)ctx->color_bytes,
			.tmem_texels = AE350_GFX3D_TMEM_MAX_TEXELS,
			.fb_width = fb->width,
			.fb_height = fb->height,
			.fb_format = fb->format,
		};

		if (copy_to_user(argp, &info, sizeof(info)))
			return -EFAULT;
		return 0;
	}
	case AE350_GFX3D_IOC_UPLOAD_TEX: {
		struct ae350_gfx3d_tex req;
		u16 *buf = NULL;
		u32 count = 0;
		u32 lw, lh, i, cfg;

		if (copy_from_user(&req, argp, sizeof(req)))
			return -EFAULT;
		if (req.width == 0 || req.height == 0 || req.rgb565_ptr == 0) {
			mutex_lock(&fb->gfx3d_lock);
			ctx->tex_valid = false;
			ctx->tex_cfg = 0u;
			ctx->tex_count = 0u;
			if (fb->tmem_owner == ctx)
				fb->tmem_owner = NULL;
			mutex_unlock(&fb->gfx3d_lock);
			return 0;
		}
		if ((req.rgb565_ptr >> 32) != 0)
			return -EFAULT;
		if (!is_power_of_2(req.width) || !is_power_of_2(req.height) ||
		    req.width > AE350_GFX3D_TMEM_MAX_TEXELS ||
		    req.height > AE350_GFX3D_TMEM_MAX_TEXELS)
			return -EINVAL;
		count = req.width * req.height;
		if (!count || count > AE350_GFX3D_TMEM_MAX_TEXELS)
			return -EINVAL;
		buf = kmalloc_array(count, sizeof(u16), GFP_KERNEL);
		if (!buf)
			return -ENOMEM;
		if (copy_from_user(buf, u64_to_user_ptr(req.rgb565_ptr),
				   count * sizeof(u16))) {
			kfree(buf);
			return -EFAULT;
		}
		lw = ilog2(req.width);
		lh = ilog2(req.height);
		cfg = AE350_G3D_TEX_EN |
		      (req.bilinear ? AE350_G3D_BILINEAR_EN : 0u) |
		      ((req.wrap_u & 3u) << 2) |
		      ((req.wrap_v & 3u) << 4) |
		      ((lw & 0xFu) << 7) |
		      ((lh & 0xFu) << 11);

		mutex_lock(&fb->gfx3d_lock);
		for (i = 0; i < count; i++) {
			u16 p = buf[i];
			u32 r5 = (p >> 11) & 0x1Fu;
			u32 g6 = (p >> 5) & 0x3Fu;
			u32 b5 = p & 0x1Fu;
			u32 r8 = (r5 << 3) | (r5 >> 2);
			u32 g8 = (g6 << 2) | (g6 >> 4);
			u32 b8 = (b5 << 3) | (b5 >> 2);
			ctx->tmem_shadow[i] = 0xFF000000u | (r8 << 16) | (g8 << 8) | b8;
		}
		ctx->tex_count = count;
		ctx->tex_cfg = cfg;
		ctx->tex_valid = true;
		if (fb->tmem_owner == ctx)
			fb->tmem_owner = NULL;
		mutex_unlock(&fb->gfx3d_lock);
		kfree(buf);
		return 0;
	}
	case AE350_GFX3D_IOC_SUBMIT_CMDLIST: {
		struct ae350_gfx3d_submit_cmdlist req;
		void __iomem *gfx;
		u32 *cmd_ring;
		u32 *tail;
		u32 end_off = 0, total_bytes = 0, stride_bytes;
		u32 slot = 0, buf_idx;
		u32 half_bytes = (u32)(fb->gfx3d_cmd_bytes / 2u);
		dma_addr_t cmd_dma;
		unsigned long irq_flags;
		struct mm_struct *mm = NULL;
		bool async, mapped;
		int rc = 0, prev_rc;

		if (copy_from_user(&req, argp, sizeof(req)))
			return -EFAULT;
		if (!req.width || !req.height ||
		    req.width > AE350_GFX3D_MAX_W ||
		    req.height > AE350_GFX3D_MAX_H)
			return -EINVAL;
		if (!req.cmd_bytes || (req.cmd_bytes & 31u) ||
		    req.cmd_bytes > AE350_GFX3D_USER_CMD_MAX_BYTES)
			return -EINVAL;
		if ((req.flags & ~(AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE |
				   AE350_GFX3D_SUBMIT_ASYNC |
				   AE350_GFX3D_SUBMIT_MAPPED)) ||
		    req.present_en > 1u || req.reserved != 0u)
			return -EINVAL;
		mapped = !!(req.flags & AE350_GFX3D_SUBMIT_MAPPED);
		if (mapped ? req.cmd_ptr > 1u :
		    (!req.cmd_ptr || (req.cmd_ptr >> 32) != 0))
			return mapped ? -EINVAL : -EFAULT;
		if (req.present_en == 1u) {
			if (!(req.flags & AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE))
				return -EACCES;
			if (fb->format != AE350_FMT_RGB565 ||
			    !req.present_w || !req.present_h)
				return -EINVAL;
			if (req.present_src_x > req.width ||
			    req.present_w > req.width - req.present_src_x ||
			    req.present_src_y > req.height ||
			    req.present_h > req.height - req.present_src_y)
				return -EINVAL;
			if (req.present_dst_x > fb->width ||
			    req.present_w > fb->width - req.present_dst_x ||
			    req.present_dst_y > fb->height ||
			    req.present_h > fb->height - req.present_dst_y)
				return -EINVAL;
		}
		async = !!(req.flags & AE350_GFX3D_SUBMIT_ASYNC);

		stride_bytes = ALIGN(req.width, 16u) * 2u;

		/*
		 * Hold gfx3d_lock from copy_from_user through launch: the kernel
		 * copy is what the engine reads, so there is no TOCTOU window.
		 * The half not used by the in-flight job is free to fill while
		 * that job still runs.
		 */
		if (mapped) {
			/* The mapping's mm lock first, as in the fault path. */
			mm = current->mm;
			mmap_read_lock(mm);
		}
		mutex_lock(&fb->gfx3d_lock);
		gfx = READ_ONCE(fb->gfx);
		if (mapped) {
			/*
			 * Take the buffer from the client before reading it:
			 * once its pages are unmapped (under the mmap lock, so no
			 * fault can map them back before this ioctl releases
			 * gfx3d_lock), the list cannot change after validation.
			 * The engine then runs it in place, without a copy.
			 */
			buf_idx = (u32)req.cmd_ptr;
			if (!ctx->ucmd_vma || ctx->ucmd_mm != mm) {
				rc = -EINVAL;
				goto out_unlock;
			}
			if (fb->g3d_inflight && fb->g3d_job_mapped &&
			    fb->g3d_job_ctx == ctx && fb->g3d_job_buf == buf_idx &&
			    ae350_gfx3d_complete_locked(fb, true) == -ETIMEDOUT) {
				rc = -ETIMEDOUT;
				goto out_unlock;
			}
			if (ctx->ucmd_mapped[buf_idx])
				zap_vma_ptes(ctx->ucmd_vma,
					     ctx->ucmd_vma->vm_start +
					     buf_idx * AE350_GFX3D_UCMD_BYTES,
					     ctx->ucmd_mapped[buf_idx]);
			ctx->ucmd_mapped[buf_idx] = 0;
			ctx->ucmd_busy[buf_idx] = true;
			cmd_ring = ctx->ucmd_cpu[buf_idx];
			cmd_dma = ctx->ucmd_dma[buf_idx];
		} else {
			buf_idx = (fb->g3d_inflight && !fb->g3d_job_mapped) ?
				  (fb->g3d_job_buf ^ 1u) : 0u;
			cmd_ring = (u32 *)((u8 *)fb->gfx3d_cmd_cpu + buf_idx * half_bytes);
			cmd_dma = fb->gfx3d_cmd_dma + buf_idx * half_bytes;
			if (copy_from_user((u8 *)cmd_ring + 32u,
					   u64_to_user_ptr(req.cmd_ptr),
					   req.cmd_bytes)) {
				rc = -EFAULT;
				goto out_unlock;
			}
		}
		rc = ae350_gfx3d_validate_user_cmdlist(cmd_ring, req.cmd_bytes,
						       req.width, req.height,
						       &end_off);
		if (rc)
			goto out_unlock;

		/* Kernel-owned prefix: CMD_SET_TARGET targeting this fd's private buffers. */
		cmd_ring[0] = 1u | ((req.width & 0xFFFu) << 8) |
			      ((req.height & 0xFFFu) << 20);
		cmd_ring[1] = (u32)ctx->color_dma;
		cmd_ring[2] = stride_bytes;
		cmd_ring[3] = (u32)ctx->z_dma;
		cmd_ring[4] = stride_bytes;
		cmd_ring[5] = 0x27u; /* Z_TEST | Z_WRITE | LESS | COLOR_WR */
		cmd_ring[6] = ctx->tex_valid ? (ctx->tex_cfg & 0x01FFFFFFu) : 0u;
		cmd_ring[7] = 0xFF000000u;

		/* Kernel-owned tail starting at end_off; the slot is filled after
		 * the previous job retires, since it may still flip pages. */
		tail = cmd_ring + (end_off >> 2);
		total_bytes = end_off + (req.present_en == 1u ? 64u : 32u);
		memset(tail, 0, total_bytes - end_off);
		ae350_cache_clean_range((u32)(uintptr_t)cmd_ring, end_off);

		/* Retire the previous job (overlapped with the copy above). */
		prev_rc = ae350_gfx3d_complete_locked(fb, true);
		if (prev_rc == -ETIMEDOUT) {
			rc = prev_rc;
			goto out_unlock;
		}
		if (ctx->async_err) {
			rc = ctx->async_err;
			ctx->async_err = 0;
			goto out_unlock;
		}

		if (req.present_en == 1u) {
			slot = READ_ONCE(fb->active_slot);
			tail[0] = 5u; /* CMD_BLIT_RGB565 */
			tail[1] = (u32)ctx->color_dma;
			tail[2] = stride_bytes;
			tail[3] = (u32)fb->dma[slot];
			tail[4] = fb->stride;
			tail[5] = (req.present_dst_x & 0xFFFFu) |
				  ((req.present_dst_y & 0xFFFFu) << 16);
			tail[6] = (req.present_w & 0xFFFFu) |
				  ((req.present_h & 0xFFFFu) << 16);
			tail[7] = (req.present_src_x & 0xFFFFu) |
				  ((req.present_src_y & 0xFFFFu) << 16);
		}
		ae350_cache_clean_range((u32)(uintptr_t)tail, total_bytes - end_off);
		if (req.present_en == 1u)
			ae350_fb_clean_rect(fb, req.present_dst_x,
					    req.present_dst_y + slot * fb->height,
					    req.present_w, req.present_h);

		spin_lock_irqsave(&fb->gfx_lock, irq_flags);
		atomic_set(&fb->gfx3d_active, 1);
		spin_unlock_irqrestore(&fb->gfx_lock, irq_flags);

		rc = ae350_gfx2d_wait_idle(gfx, 0x200000u);
		if (!rc)
			rc = ae350_gfx3d_wait_idle(gfx, 0x200000u);
		if (rc) {
			dev_err_ratelimited(fb->dev,
				"gfx3d pre-launch idle err rc=%d g2d_st=%08x g3d_st=%08x\n",
				rc, readl(gfx + AE350_G_STATUS),
				readl(gfx + AE350_G3D_STATUS));
			spin_lock_irqsave(&fb->gfx_lock, irq_flags);
			atomic_set(&fb->gfx3d_active, 0);
			spin_unlock_irqrestore(&fb->gfx_lock, irq_flags);
			goto out_unlock;
		}

		ae350_gfx3d_load_tmem(fb, ctx);

		fb->g3d_inflight = true;
		fb->g3d_job_ctx = ctx;
		fb->g3d_job_buf = buf_idx;
		fb->g3d_job_mapped = mapped;
		fb->g3d_job_present = req.present_en;
		fb->g3d_job_rect[0] = req.present_dst_x;
		fb->g3d_job_rect[1] = req.present_dst_y + slot * fb->height;
		fb->g3d_job_rect[2] = req.present_w;
		fb->g3d_job_rect[3] = req.present_h;
		/* Direct blit wrote to fb0; userspace does not read color_mmap. */
		fb->g3d_job_inval_bytes = req.present_en == 1u ? 0u :
					  stride_bytes * req.height;
		fb->g3d_job_deadline = jiffies + msecs_to_jiffies(2000u);

		writel((u32)cmd_dma, gfx + AE350_G3D_CMD_ADDR);
		writel(total_bytes, gfx + AE350_G3D_CMD_BYTES);
		writel(1u, gfx + AE350_G3D_CTRL);

		if (async) {
			schedule_delayed_work(&fb->g3d_reap, 1);
		} else {
			rc = ae350_gfx3d_complete_locked(fb, true);
			if (!rc && ctx->async_err)
				rc = ctx->async_err;
			ctx->async_err = 0;
		}
		if (!rc)
			ae350_gfx3d_take_stats(ctx, &req.pixels_out,
					       &req.hw_cycles, NULL);
out_unlock:
		mutex_unlock(&fb->gfx3d_lock);
		if (mm)
			mmap_read_unlock(mm);
		if (rc)
			return rc;
		if (copy_to_user(argp, &req, sizeof(req)))
			return -EFAULT;
		return 0;
	}
	case AE350_GFX3D_IOC_WAIT: {
		struct ae350_gfx3d_wait w = { 0 };
		int rc;

		mutex_lock(&fb->gfx3d_lock);
		rc = ae350_gfx3d_complete_locked(fb, true);
		if (rc == -ETIMEDOUT || rc == -EIO)
			rc = 0;	/* reported through the owner's async_err */
		if (ctx->async_err) {
			rc = ctx->async_err;
			ctx->async_err = 0;
		}
		ae350_gfx3d_take_stats(ctx, &w.pixels_out, &w.hw_cycles, &w.jobs);
		mutex_unlock(&fb->gfx3d_lock);
		if (rc)
			return rc;
		if (copy_to_user(argp, &w, sizeof(w)))
			return -EFAULT;
		return 0;
	}
	default:
		return -ENOTTY;
	}
}

static const struct file_operations ae350_gfx3d_fops = {
	.owner = THIS_MODULE,
	.open = ae350_gfx3d_open,
	.release = ae350_gfx3d_release,
	.mmap = ae350_gfx3d_mmap,
	.unlocked_ioctl = ae350_gfx3d_ioctl,
	.llseek = noop_llseek,
};

static ssize_t dma_status_show(struct device *dev,
			       struct device_attribute *attr, char *buf)
{
	struct fb_info *info = dev_get_drvdata(dev);
	struct ae350_fb *fb = info->par;

	return sysfs_emit(buf,
		"frames=%u reads=%u underflows=%u missing=%u errors=%u hpd=%08x mode=%u format=%u gfx=%s enable=%u completed=%u address_error=%u state=%u fifo_min=%u max_wait=%u\n",
		readl(fb->csr + AE350_V_FRAMES), readl(fb->csr + AE350_V_READS),
		readl(fb->csr + AE350_V_UNDERFLOWS),
		readl(fb->csr + AE350_V_MISSING),
		readl(fb->csr + AE350_V_ERRORS), readl(fb->csr + AE350_V_HPD),
		readl(fb->csr + AE350_V_MODE), readl(fb->csr + AE350_V_FORMAT),
		fb->gfx ? "yes" : "no",
		readl(fb->csr + AE350_V_ENABLE),
		readl(fb->csr + AE350_V_FRAMES),
		readl(fb->csr + AE350_V_ADDRESS_ERROR),
		readl(fb->csr + AE350_V_STATUS) &
		(AE350_V_STATUS_STOPPED | 1u),
		readl(fb->csr + AE350_V_FIFO_MIN),
		readl(fb->csr + AE350_V_MAX_WAIT));
}
static DEVICE_ATTR_RO(dma_status);

/* Order matches gfx3d_cmd.PERF_COUNTERS in the gateware. */
static const char *const ae350_g3d_perf_names[] = {
	"busy", "run_trap", "pixels", "fetch_wait", "fetch_other", "z_all",
	"z_load_wait", "z_reads", "z_writes", "z_sync_chk", "z_hits", "z_lookups",
	"clear", "tmem_blit", "barrier", "wb_stall", "raster_stall", "raster_idle",
	"rd_reads", "rd_req_wait", "rd_inflight", "wr_req_wait",
	"arb_ctrl_reads", "arb_ctrl_rd_lat", "arb_rd_busy", "arb_ctrl_stall",
	"arb_resp_cpu", "arb_resp_video", "arb_resp_gfx", "arb_cmds",
	"cpu_rd", "cpu_rd_busy", "cpu_rd_seq", "cpu_pf_hit", "cpu_wr",
	"cpu_pf_issue", "cpu_pf_wait",
	"ra_hits", "ra_prefetch",
};

static ssize_t g3d_perf_show(struct device *dev,
			     struct device_attribute *attr, char *buf)
{
	struct fb_info *info = dev_get_drvdata(dev);
	struct ae350_fb *fb = info->par;
	ssize_t n = 0;
	unsigned int i;

	if (!fb->gfx)
		return -ENODEV;
	mutex_lock(&fb->gfx3d_lock);
	/* Builds without the counters read all ones. */
	writel(0, fb->gfx + AE350_G3D_PERF);
	if (readl(fb->gfx + AE350_G3D_PERF) == 0xffffffffu) {
		mutex_unlock(&fb->gfx3d_lock);
		return sysfs_emit(buf, "disabled\n");
	}
	for (i = 0; i < ARRAY_SIZE(ae350_g3d_perf_names); i++) {
		writel(i, fb->gfx + AE350_G3D_PERF);
		n += sysfs_emit_at(buf, n, "%s%s=%u", i ? " " : "",
				   ae350_g3d_perf_names[i],
				   readl(fb->gfx + AE350_G3D_PERF));
	}
	mutex_unlock(&fb->gfx3d_lock);
	n += sysfs_emit_at(buf, n, "\n");
	return n;
}

/* Any write clears the counters (ignored by the hardware while busy). */
static ssize_t g3d_perf_store(struct device *dev,
			      struct device_attribute *attr,
			      const char *buf, size_t count)
{
	struct fb_info *info = dev_get_drvdata(dev);
	struct ae350_fb *fb = info->par;

	if (!fb->gfx)
		return -ENODEV;
	mutex_lock(&fb->gfx3d_lock);
	writel(AE350_G3D_PERF_CLEAR, fb->gfx + AE350_G3D_PERF);
	mutex_unlock(&fb->gfx3d_lock);
	return count;
}
static DEVICE_ATTR_RW(g3d_perf);

static int ae350_fb_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct resource *res;
	struct fb_info *info;
	struct ae350_fb *fb;
	struct ae350_mode_info mode;
	struct ae350_pll_result pll;
	const char *format_str = "rgb565";
	u32 custom[11];
	u32 pixel_hz;
	int ret;
	bool use_custom = false;

	if (!dev_is_dma_coherent(dev))
		return dev_err_probe(dev, -EINVAL, "video requires coherent DMA\n");
	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret)
		return ret;
	info = framebuffer_alloc(sizeof(*fb), dev);
	if (!info)
		return -ENOMEM;
	fb = info->par;
	fb->dev = dev;
	fb->info = info;
	res = platform_get_resource(pdev, IORESOURCE_MEM, 0);
	fb->csr = devm_ioremap_resource(dev, res);
	if (IS_ERR(fb->csr)) {
		ret = PTR_ERR(fb->csr);
		goto release;
	}
	if (readl(fb->csr) != AE350_VIDEO_ID) {
		ret = -ENODEV;
		goto release;
	}
	spin_lock_init(&fb->gfx_lock);
	static const u8 bpp_table[] = { 2, 3, 4, 2, 1 };
	fb->format = AE350_FMT_RGB565;
	if (!of_property_read_string(dev->of_node, "riscv-mini,format",
				     &format_str)) {
		if (!strcmp(format_str, "xrgb1555"))
			fb->format = AE350_FMT_XRGB1555;
		else if (!strcmp(format_str, "xrgb8888"))
			fb->format = AE350_FMT_XRGB8888;
		else if (!strcmp(format_str, "rgb888"))
			fb->format = AE350_FMT_RGB888;
		else if (!strcmp(format_str, "index8"))
			fb->format = AE350_FMT_INDEX8;
		else if (strcmp(format_str, "rgb565")) {
			ret = -EINVAL;
			goto release;
		}
	}
	fb->bpp = (fb->format < ARRAY_SIZE(bpp_table)) ? bpp_table[fb->format] : 2;
	fb->mode_index = 0;
	of_property_read_u32(dev->of_node, "riscv-mini,mode", &fb->mode_index);
	if (of_property_read_u32_array(dev->of_node, "riscv-mini,custom-mode",
				       custom, ARRAY_SIZE(custom)) == 0)
		use_custom = true;
	if (use_custom) {
		mode.width = custom[0];
		mode.height = custom[1];
		mode.h_front = custom[2];
		mode.h_sync = custom[3];
		mode.h_back = custom[4];
		mode.v_front = custom[5];
		mode.v_sync = custom[6];
		mode.v_back = custom[7];
		mode.refresh_millihz = custom[8];
		mode.h_positive = custom[9];
		mode.v_positive = custom[10];
		{
			u32 bpp = fb->bpp;
			if (((mode.width * bpp) & 31u) != 0) {
				ret = -EINVAL;
				goto release;
			}
		}
		pixel_hz = (u32)div_u64((u64)(mode.width + mode.h_front +
					       mode.h_sync + mode.h_back) *
				     (mode.height + mode.v_front +
				      mode.v_sync + mode.v_back) *
				     mode.refresh_millihz, 1000);
		if (!pixel_hz || pixel_hz > 74250000u ||
		    ae350_video_pll_search(pixel_hz, &pll)) {
			ret = -EINVAL;
			goto release;
		}
	} else {
		if (fb->mode_index >= readl(fb->csr + AE350_V_MODE_COUNT)) {
			ret = -EINVAL;
			goto release;
		}
	}
	/* Stop any running scanout before reconfiguring. */
	ae350_video_stop(fb->csr);
	if (use_custom)
		ret = ae350_video_set_custom_mode(fb->csr, &mode, fb->format,
						  &pll, pixel_hz);
	else
		ret = ae350_video_set_mode(fb->csr, fb->mode_index, fb->format);
	if (ret) {
		ret = -EIO;
		goto release;
	}
	if (use_custom) {
		fb->width = mode.width;
		fb->height = mode.height;
	} else {
		ae350_read_mode_info(fb->csr, fb->mode_index, &mode);
		fb->width = mode.width;
		fb->height = mode.height;
	}
	fb->stride = fb->width * fb->bpp;
	fb->frame_bytes = fb->stride * fb->height;
	/* One allocation for both buffers: mmap exposes them contiguously. */
	fb->cpu[0] = dma_alloc_coherent(dev, fb->frame_bytes * 2, &fb->dma[0],
					GFP_KERNEL);
	if (!fb->cpu[0]) {
		ret = -ENOMEM;
		goto release;
	}
	fb->dma[1] = fb->dma[0] + fb->frame_bytes;
	fb->cpu[1] = (u8 *)fb->cpu[0] + fb->frame_bytes;
	if (fb->dma[0] < 4096 || (fb->dma[0] & 31) ||
	    fb->dma[0] > 0x40000000u - fb->frame_bytes * 2) {
		ret = -EINVAL;
		goto free1;
	}
	memset(fb->cpu[0], 0, fb->frame_bytes * 2);
	fb->scratch_size = 4096;
	fb->scratch = dma_alloc_coherent(dev, fb->scratch_size, &fb->scratch_dma,
					 GFP_KERNEL);
	if (!fb->scratch) {
		ret = -ENOMEM;
		goto free1;
	}
	writel(fb->dma[0], fb->csr + AE350_V_BASE0);
	writel(fb->dma[1], fb->csr + AE350_V_BASE1);
	writel(fb->stride, fb->csr + AE350_V_STRIDE);
	ret = ae350_video_enable(fb->csr, 1);
	if (ret) {
		ret = -EIO;
		goto free1;
	}
	ret = ae350_present(fb, 0);
	if (ret) {
		ret = -EIO;
		goto free1;
	}
	fb->active_slot = 0;
	mutex_init(&fb->gfx3d_lock);
	atomic_set(&fb->gfx3d_active, 0);
	INIT_DELAYED_WORK(&fb->g3d_reap, ae350_gfx3d_reap_work);
	/* Optional second register range: GFX2D accelerator (+GFX3D engine). */
	res = platform_get_resource(pdev, IORESOURCE_MEM, 1);
	if (res) {
		fb->gfx = devm_ioremap_resource(dev, res);
		if (IS_ERR(fb->gfx))
			fb->gfx = NULL;
		else if (readl(fb->gfx) != AE350_GFX2D_ID)
			fb->gfx = NULL;
	}
	if (fb->gfx) {
		u32 g3d_st = readl(fb->gfx + AE350_G3D_STATUS);

		fb->gfx3d_hw_version = AE350_G3D_STATUS_VERSION(g3d_st);
		if (fb->gfx3d_hw_version != AE350_G3D_ABI_VERSION_HW) {
			dev_warn(dev,
				 "unexpected GFX3D HW version %u (expected %u); skipping /dev/ae350-gfx3d\n",
				 fb->gfx3d_hw_version, AE350_G3D_ABI_VERSION_HW);
		} else {
			fb->gfx3d_cmd_bytes = 2u * PAGE_ALIGN(AE350_GFX3D_CMD_MAX_BYTES);
			fb->gfx3d_cmd_cpu = dma_alloc_coherent(dev, fb->gfx3d_cmd_bytes,
							       &fb->gfx3d_cmd_dma,
							       GFP_KERNEL);
			if (!fb->gfx3d_cmd_cpu ||
			    fb->gfx3d_cmd_dma < 4096 || (fb->gfx3d_cmd_dma & 31u) ||
			    fb->gfx3d_cmd_dma > 0x40000000u - fb->gfx3d_cmd_bytes) {
				ret = !fb->gfx3d_cmd_cpu ? -ENOMEM : -EINVAL;
				goto free1;
			}
			memset(fb->gfx3d_cmd_cpu, 0, fb->gfx3d_cmd_bytes);
			ae350_cache_clean_range((u32)(uintptr_t)fb->gfx3d_cmd_cpu,
						fb->gfx3d_cmd_bytes);
			fb->gfx3d_misc.minor = MISC_DYNAMIC_MINOR;
			fb->gfx3d_misc.name = "ae350-gfx3d";
			fb->gfx3d_misc.fops = &ae350_gfx3d_fops;
			fb->gfx3d_misc.parent = dev;
			fb->gfx3d_misc.mode = 0666;
			ret = misc_register(&fb->gfx3d_misc);
			if (ret)
				goto free1;
			fb->gfx3d_registered = true;
		}
	}
	info->screen_buffer = fb->cpu[0];
	info->screen_size = fb->frame_bytes * 2;
	info->flags = FBINFO_VIRTFB;
	info->fbops = &ae350_fb_ops;
	info->pseudo_palette = fb->palette;
	strscpy(info->fix.id, "ae350-video", sizeof(info->fix.id));
	info->fix.smem_start = fb->dma[0];
	info->fix.smem_len = info->screen_size;
	info->fix.type = FB_TYPE_PACKED_PIXELS;
	info->fix.visual = (fb->format == AE350_FMT_INDEX8) ?
			   FB_VISUAL_PSEUDOCOLOR : FB_VISUAL_TRUECOLOR;
	info->fix.line_length = fb->stride;
	info->fix.ypanstep = 1;
	info->fix.ywrapstep = 0;
	info->var.xres = info->var.xres_virtual = fb->width;
	info->var.yres = fb->height;
	info->var.yres_virtual = fb->height * 2;
	info->var.bits_per_pixel = fb->bpp * 8;
	if (fb->format == AE350_FMT_INDEX8) {
		info->var.red = (struct fb_bitfield){0, 8, 0};
		info->var.green = (struct fb_bitfield){0, 8, 0};
		info->var.blue = (struct fb_bitfield){0, 8, 0};
		info->var.transp = (struct fb_bitfield){0, 0, 0};
	} else if (fb->format == AE350_FMT_XRGB1555) {
		info->var.red = (struct fb_bitfield){10, 5, 0};
		info->var.green = (struct fb_bitfield){5, 5, 0};
		info->var.blue = (struct fb_bitfield){0, 5, 0};
		info->var.transp = (struct fb_bitfield){15, 1, 0};
	} else if (fb->format == AE350_FMT_XRGB8888) {
		info->var.red = (struct fb_bitfield){16, 8, 0};
		info->var.green = (struct fb_bitfield){8, 8, 0};
		info->var.blue = (struct fb_bitfield){0, 8, 0};
		info->var.transp = (struct fb_bitfield){24, 8, 0};
	} else if (fb->format == AE350_FMT_RGB888) {
		info->var.red = (struct fb_bitfield){16, 8, 0};
		info->var.green = (struct fb_bitfield){8, 8, 0};
		info->var.blue = (struct fb_bitfield){0, 8, 0};
	} else {
		info->var.red = (struct fb_bitfield){11, 5, 0};
		info->var.green = (struct fb_bitfield){5, 6, 0};
		info->var.blue = (struct fb_bitfield){0, 5, 0};
	}
	info->var.width = info->var.height = -1;
	platform_set_drvdata(pdev, info);
	ret = register_framebuffer(info);
	if (ret)
		goto free1;
	ret = device_create_file(dev, &dev_attr_dma_status);
	if (ret) {
		unregister_framebuffer(info);
		goto free1;
	}
	if (fb->gfx && device_create_file(dev, &dev_attr_g3d_perf))
		dev_warn(dev, "g3d_perf attribute unavailable\n");
	dev_info(dev, "fb%d: %ux%u %s double-buffered at %08x%s%s\n", info->node,
		 fb->width, fb->height,
		 fb->format == AE350_FMT_INDEX8 ? "INDEX8" :
		 (fb->format == AE350_FMT_XRGB8888 ? "XRGB8888" :
		  (fb->format == AE350_FMT_RGB888 ? "RGB888" :
		   (fb->format == AE350_FMT_XRGB1555 ? "XRGB1555" : "RGB565"))),
		 (u32)fb->dma[0], fb->gfx ? " (gfx2d accel)" : "",
		 fb->gfx3d_registered ? " (/dev/ae350-gfx3d v2)" : "");
	return 0;

free1:
	if (fb->gfx3d_registered)
		misc_deregister(&fb->gfx3d_misc);
	if (fb->gfx3d_cmd_cpu)
		dma_free_coherent(dev, fb->gfx3d_cmd_bytes,
				  fb->gfx3d_cmd_cpu, fb->gfx3d_cmd_dma);
	if (fb->scratch)
		dma_free_coherent(dev, fb->scratch_size, fb->scratch,
				  fb->scratch_dma);
	if (fb->cpu[0]) {
		if (ae350_video_enable(fb->csr, 0))
			dev_err(dev, "video stop timed out on probe error\n");
		else
			dma_free_coherent(dev, fb->frame_bytes * 2, fb->cpu[0],
					  fb->dma[0]);
	}
release:
	framebuffer_release(info);
	return ret;
}

static void ae350_fb_shutdown(struct platform_device *pdev)
{
	struct fb_info *info = platform_get_drvdata(pdev);
	struct ae350_fb *fb = info ? info->par : NULL;

	if (fb && ae350_video_enable(fb->csr, 0))
		dev_err(&pdev->dev, "video stop timed out at shutdown\n");
}

static const struct of_device_id ae350_fb_of_match[] = {
	{ .compatible = "riscv-mini,ae350-video" }, { }
};
MODULE_DEVICE_TABLE(of, ae350_fb_of_match);

static struct platform_driver ae350_fb_driver = {
	.probe = ae350_fb_probe,
	.shutdown = ae350_fb_shutdown,
	.driver = { .name = "ae350-video-fb", .of_match_table = ae350_fb_of_match,
		    .suppress_bind_attrs = true },
};
module_platform_driver(ae350_fb_driver);
MODULE_LICENSE("GPL");
