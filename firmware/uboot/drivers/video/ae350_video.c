// SPDX-License-Identifier: GPL-2.0+
/*
 * 640x480 RGB565 HDMI console driver for the riscv-mini AE350 video engine.
 *
 * Register offsets match gateware/machines/mega138k_ae350/address_map.py
 * (VIDEO_REGS) and firmware/linux/riscv_mini_ae350_regs.h.
 */
#include <cpu_func.h>
#include <dm.h>
#include <mapmem.h>
#include <video.h>
#include <asm/io.h>
#include <linux/delay.h>
#include <linux/iopoll.h>

#define AE350_VIDEO_ID		0xae350501u
#define AE350_V_ID		0x00u
#define AE350_V_CAP		0x08u
#define AE350_V_CONTROL		0x0cu
#define AE350_V_STATUS		0x10u
#define AE350_V_BASE0		0x20u
#define AE350_V_BASE1		0x24u
#define AE350_V_STRIDE		0x28u
#define AE350_V_COMMIT		0x2cu
#define AE350_V_MODE_CONFIG	0x84u
#define AE350_V_MODE_STATUS	0x88u
#define AE350_V_ENABLE		0x90u

#define AE350_V_STATUS_STOPPED	BIT(4)
#define AE350_V_WIDTH		640u
#define AE350_V_HEIGHT		480u
#define AE350_V_STRIDE_BYTES	(AE350_V_WIDTH * 2u)
#define AE350_V_FRAME_BYTES	(AE350_V_STRIDE_BYTES * AE350_V_HEIGHT)

struct ae350_video_priv {
	void __iomem *csr;
};

static int ae350_video_commit(void __iomem *csr, u32 control)
{
	u32 v;
	int ret;

	ret = readl_poll_timeout(csr + AE350_V_COMMIT, v, !(v & 1u), 200000);
	if (ret)
		return ret;
	writel(control, csr + AE350_V_CONTROL);
	writel(1u, csr + AE350_V_COMMIT);
	return readl_poll_timeout(csr + AE350_V_COMMIT, v, !(v & 1u), 200000);
}

static int ae350_video_stop(struct udevice *dev)
{
	struct ae350_video_priv *priv = dev_get_priv(dev);
	u32 v;
	int ret;

	if (!priv->csr)
		return 0;
	ret = ae350_video_commit(priv->csr, 0u);
	if (ret)
		return ret;
	return readl_poll_timeout(priv->csr + AE350_V_STATUS, v,
				  (v & AE350_V_STATUS_STOPPED), 200000);
}

static int ae350_video_bind(struct udevice *dev)
{
	struct video_uc_plat *plat = dev_get_uclass_plat(dev);

	plat->size = AE350_V_FRAME_BYTES;
	plat->align = 4096;
	return 0;
}

static int ae350_video_probe(struct udevice *dev)
{
	struct ae350_video_priv *priv = dev_get_priv(dev);
	struct video_uc_plat *plat = dev_get_uclass_plat(dev);
	struct video_priv *video = dev_get_uclass_priv(dev);
	fdt_addr_t addr;
	fdt_size_t size;
	void *fb;
	u32 v;
	int ret;

	addr = dev_read_addr_size_index(dev, 0, &size);
	if (addr == FDT_ADDR_T_NONE)
		return -EINVAL;
	priv->csr = map_sysmem(addr, size);
	if (readl(priv->csr + AE350_V_ID) != AE350_VIDEO_ID)
		return -ENODEV;
	if ((plat->base & 31u) || plat->base < 0x100000u)
		return -EINVAL;

	ret = ae350_video_stop(dev);
	if (ret)
		return ret;

	if (readl(priv->csr + AE350_V_CAP) & BIT(6)) {
		writel(0u, priv->csr + AE350_V_ENABLE);
		writel(0u, priv->csr + AE350_V_MODE_CONFIG); /* 640x480 RGB565 */
		ret = readl_poll_timeout(priv->csr + AE350_V_MODE_STATUS, v,
					 !(v & 1u), 200000);
		if (ret)
			return ret;
	}

	fb = map_sysmem(plat->base, plat->size);
	memset(fb, 0, plat->size);
	flush_dcache_range(plat->base, plat->base + plat->size);

	writel(plat->base, priv->csr + AE350_V_BASE0);
	writel(plat->base, priv->csr + AE350_V_BASE1);
	writel(AE350_V_STRIDE_BYTES, priv->csr + AE350_V_STRIDE);
	if (readl(priv->csr + AE350_V_CAP) & BIT(6))
		writel(1u, priv->csr + AE350_V_ENABLE);

	ret = ae350_video_commit(priv->csr, 1u);
	if (ret)
		return ret;

	video->xsize = AE350_V_WIDTH;
	video->ysize = AE350_V_HEIGHT;
	video->bpix = VIDEO_BPP16;
	video->line_length = AE350_V_STRIDE_BYTES;
	/* AE350 L1D is write-back and non-coherent with fabric scanout DMA. */
	video_set_flush_dcache(dev, true);
	return 0;
}

static const struct udevice_id ae350_video_ids[] = {
	{ .compatible = "riscv-mini,ae350-video" },
	{ }
};

U_BOOT_DRIVER(ae350_video) = {
	.name = "ae350_video",
	.id = UCLASS_VIDEO,
	.of_match = ae350_video_ids,
	.bind = ae350_video_bind,
	.probe = ae350_video_probe,
	.remove = ae350_video_stop,
	.flags = DM_FLAG_OS_PREPARE,
	.priv_auto = sizeof(struct ae350_video_priv),
};
