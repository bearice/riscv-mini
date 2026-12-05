// SPDX-License-Identifier: GPL-2.0
/*
 * SD host driver for riscv-mini mega138k_ae350.
 * Native LiteSDCard command core ("core") + hard ATCDMAC300 ("dmas") moving
 * block data between the TX/RX FIFO words ("tx", "rx") and a 4 KiB bounce
 * buffer using standard Linux non-coherent DMA cache maintenance.
 */
#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/mmc/host.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/platform_device.h>
#include <linux/scatterlist.h>
#include <linux/slab.h>
#include <linux/workqueue.h>

#define SD_CTRL		0x0c
#define SD_SOURCE_HZ	0x20
#define SD_CD		0x40
#define SD_DIV		0x44
#define SD_WIDTH	0x48
#define SD_INIT		0x4c
#define SD_CMD_TO	0x50
#define SD_DATA_TO	0x54
#define SD_ARG		0x80
#define SD_CMD		0x84
#define SD_SEND		0x88
#define SD_RESP		0x8c	/* four words, most significant first */
#define SD_CMD_EVENT	0x9c
#define SD_DATA_EVENT	0xa0
#define SD_BLK_LEN	0xa4
#define SD_BLK_CNT	0xa8

#define CTRL_RESET	BIT(0)
#define CTRL_DMA	BIT(1)
#define CD_ABSENT	BIT(0)
#define EVENT_DONE	BIT(0)
#define EVENT_TIMEOUT	BIT(1)
#define EVENT_CRC_ERR	(BIT(2) | BIT(3))

#define RESP_NONE	0
#define RESP_SHORT	1
#define RESP_LONG	2
#define RESP_BUSY	3
#define RESP_CRC	4
#define DATA_READ	32
#define DATA_WRITE	64

#define DMAC_ABORT	0x24
#define DMAC_STATUS	0x30	/* error[7:0] abort[15:8] tc[23:16], W1C */
#define DMAC_BUSY	0x34
#define DMAC_CH(n)	(0x40 + (n) * 0x20)
#define CH_CTRL		0x00
#define CH_SIZE		0x04
#define CH_SRC		0x08
#define CH_SRC_HI	0x0c
#define CH_DST		0x10
#define CH_DST_HI	0x14
#define CH_LLP		0x18
#define CH_LLP_HI	0x1c

#define CH_ENABLE	BIT(0)
#define CH_IRQ_MASKS	(BIT(1) | BIT(2) | BIT(3))
#define CH_WORDS	((2u << 21) | (2u << 18))
#define CH_SRC_FIXED	(2u << 14)
#define CH_DST_FIXED	(2u << 12)
#define CH_DST_HS	BIT(16)
#define CH_SRC_HS	BIT(17)
#define CH_DST_REQ(s)	((u32)(s) << 4)
#define CH_SRC_REQ(s)	((u32)(s) << 8)

#define DEFAULT_HZ	25000000u
#define IDENT_HZ	400000u
#define MAX_BLOCKS	8u
#define BOUNCE_BYTES	(MAX_BLOCKS * 512u)
#define TIMEOUT_US	1000000u

struct ae350_sd {
	struct mmc_host *host;
	struct device *dev;
	void __iomem *regs;
	void __iomem *dmac;
	phys_addr_t tx_fifo;
	phys_addr_t rx_fifo;
	unsigned int channel;
	unsigned int tx_select;
	unsigned int rx_select;
	unsigned int source_hz;
	unsigned int clock_hz;
	unsigned char power_mode;
	void *bounce;
	dma_addr_t bounce_dma;
	bool dma_owned;
	struct work_struct work;
	struct mmc_request *mrq;
};

static inline u32 sd_read(struct ae350_sd *s, unsigned int reg)
{
	return readl(s->regs + reg);
}

static inline void sd_write(struct ae350_sd *s, unsigned int reg, u32 val)
{
	writel(val, s->regs + reg);
}

static inline void __iomem *ch_reg(struct ae350_sd *s, unsigned int reg)
{
	return s->dmac + DMAC_CH(s->channel) + reg;
}

static inline bool sd_present(struct ae350_sd *s)
{
	return !(sd_read(s, SD_CD) & CD_ABSENT);
}

static int sd_dma_stop(struct ae350_sd *s)
{
	u32 bit = BIT(s->channel);
	u32 busy;
	int ret;

	sd_write(s, SD_CTRL, 0);
	if (!s->dma_owned)
		return 0;
	if (readl(s->dmac + DMAC_BUSY) & bit)
		writel(bit, s->dmac + DMAC_ABORT);
	writel(readl(ch_reg(s, CH_CTRL)) & ~CH_ENABLE, ch_reg(s, CH_CTRL));
	ret = readl_poll_timeout(s->dmac + DMAC_BUSY, busy, !(busy & bit),
				 10, TIMEOUT_US);
	if (ret)
		return ret;
	writel(bit * 0x10101u, s->dmac + DMAC_STATUS);
	s->dma_owned = false;
	return 0;
}

static void sd_controller_reset(struct ae350_sd *s)
{
	sd_dma_stop(s);
	sd_write(s, SD_CTRL, CTRL_RESET);
	usleep_range(1000, 1500);
	sd_write(s, SD_CTRL, 0);
	usleep_range(1000, 1500);
}

static int sd_dma_start(struct ae350_sd *s, bool write, unsigned int bytes)
{
	u32 bit = BIT(s->channel);
	u32 ctrl = CH_WORDS | CH_IRQ_MASKS;

	if (readl(s->dmac + DMAC_BUSY) & bit)
		return -EBUSY;
	dma_sync_single_for_device(s->dev, s->bounce_dma, bytes,
				   write ? DMA_TO_DEVICE : DMA_FROM_DEVICE);
	if (write)
		ctrl |= CH_DST_FIXED | CH_DST_HS | CH_DST_REQ(s->tx_select);
	else
		ctrl |= CH_SRC_FIXED | CH_SRC_HS | CH_SRC_REQ(s->rx_select);
	writel(bit * 0x10101u, s->dmac + DMAC_STATUS);
	writel(0, ch_reg(s, CH_CTRL));
	writel(bytes / 4, ch_reg(s, CH_SIZE));
	writel(write ? (u32)s->bounce_dma : (u32)s->rx_fifo, ch_reg(s, CH_SRC));
	writel(0, ch_reg(s, CH_SRC_HI));
	writel(write ? (u32)s->tx_fifo : (u32)s->bounce_dma, ch_reg(s, CH_DST));
	writel(0, ch_reg(s, CH_DST_HI));
	writel(0, ch_reg(s, CH_LLP));
	writel(0, ch_reg(s, CH_LLP_HI));
	writel(ctrl | CH_ENABLE, ch_reg(s, CH_CTRL));
	s->dma_owned = true;
	sd_write(s, SD_CTRL, CTRL_DMA);
	return 0;
}

static int sd_dma_finish(struct ae350_sd *s, bool write, unsigned int bytes)
{
	u32 bit = BIT(s->channel);
	u32 status = 0;
	u32 busy;
	int ret;

	ret = readl_poll_timeout(s->dmac + DMAC_BUSY, busy,
				 ((status = readl(s->dmac + DMAC_STATUS)) & (bit | (bit << 8))) ||
				 !(busy & bit),
				 5, TIMEOUT_US);
	if (status & (bit | (bit << 8)))
		return -EIO;
	if (ret || !(status & (bit << 16)))
		return -ETIMEDOUT;
	sd_write(s, SD_CTRL, 0);
	writel(bit * 0x10101u, s->dmac + DMAC_STATUS);
	s->dma_owned = false;
	if (!write)
		dma_sync_single_for_cpu(s->dev, s->bounce_dma, bytes,
					DMA_FROM_DEVICE);
	return 0;
}

static int sd_wait_event(struct ae350_sd *s, unsigned int reg)
{
	u32 event;
	int ret;

	ret = readl_poll_timeout(s->regs + reg, event,
				 (event & EVENT_DONE) || !sd_present(s),
				 5, TIMEOUT_US);
	if (!sd_present(s))
		return -ENOMEDIUM;
	if (ret)
		return -ETIMEDOUT;
	if (event & EVENT_TIMEOUT)
		return -ETIMEDOUT;
	if (event & EVENT_CRC_ERR)
		return -EILSEQ;
	return 0;
}

static unsigned int sd_resp_flags(unsigned int type, bool has_data)
{
	unsigned int flags = RESP_NONE;

	if (type & MMC_RSP_136)
		flags = RESP_LONG;
	else if ((type & MMC_RSP_BUSY) && !has_data)
		flags = RESP_BUSY;
	else if (type & MMC_RSP_PRESENT)
		flags = RESP_SHORT;
	if (type & MMC_RSP_CRC)
		flags |= RESP_CRC;
	return flags;
}

static void sd_exec_cmd(struct ae350_sd *s, struct mmc_command *cmd,
			struct mmc_data *data)
{
	unsigned int flags = sd_resp_flags(cmd->flags, data != NULL);
	unsigned int bytes = 0;
	bool write = false;
	int ret, i;

	if (!sd_present(s)) {
		cmd->error = -ENOMEDIUM;
		return;
	}
	if (data) {
		bytes = data->blksz * data->blocks;
		if (!bytes || bytes > BOUNCE_BYTES || (bytes & 3)) {
			cmd->error = -EINVAL;
			data->error = -EINVAL;
			return;
		}
		write = (data->flags & MMC_DATA_WRITE) != 0;
		flags |= write ? DATA_WRITE : DATA_READ;
		if (write && sg_copy_to_buffer(data->sg, data->sg_len,
					       s->bounce, bytes) != bytes) {
			cmd->error = -EINVAL;
			data->error = -EINVAL;
			return;
		}
		sd_write(s, SD_BLK_LEN, data->blksz);
		sd_write(s, SD_BLK_CNT, data->blocks);
		ret = sd_dma_start(s, write, bytes);
		if (ret) {
			cmd->error = ret;
			data->error = ret;
			return;
		}
	}

	sd_write(s, SD_ARG, cmd->arg);
	sd_write(s, SD_CMD, (cmd->opcode << 8) | flags);
	sd_write(s, SD_SEND, 1);
	ret = sd_wait_event(s, SD_CMD_EVENT);
	if (ret) {
		cmd->error = ret;
		goto fail;
	}

	if (cmd->flags & MMC_RSP_136) {
		for (i = 0; i < 4; i++)
			cmd->resp[i] = sd_read(s, SD_RESP + 4 * i);
	} else if (cmd->flags & MMC_RSP_PRESENT) {
		cmd->resp[0] = sd_read(s, SD_RESP + 12);
	}

	if (data) {
		ret = sd_wait_event(s, SD_DATA_EVENT);
		if (!ret)
			ret = sd_dma_finish(s, write, bytes);
		if (ret) {
			data->error = ret;
			goto fail;
		}
		if (!write && sg_copy_from_buffer(data->sg, data->sg_len,
						  s->bounce, bytes) != bytes) {
			data->error = -EIO;
			return;
		}
		data->bytes_xfered = bytes;
	}
	return;

fail:
	if (data && sd_dma_stop(s))
		sd_controller_reset(s);
}

static void ae350_sd_work(struct work_struct *work)
{
	struct ae350_sd *s = container_of(work, struct ae350_sd, work);
	struct mmc_request *mrq = s->mrq;

	sd_exec_cmd(s, mrq->cmd, mrq->data);
	if (mrq->stop)
		sd_exec_cmd(s, mrq->stop, NULL);
	s->mrq = NULL;
	mmc_request_done(s->host, mrq);
}

static void ae350_sd_request(struct mmc_host *host, struct mmc_request *mrq)
{
	struct ae350_sd *s = mmc_priv(host);

	s->mrq = mrq;
	schedule_work(&s->work);
}

static void ae350_sd_set_ios(struct mmc_host *host, struct mmc_ios *ios)
{
	struct ae350_sd *s = mmc_priv(host);
	unsigned int hz, divider;

	if (ios->power_mode == MMC_POWER_UP && s->power_mode != MMC_POWER_UP) {
		sd_controller_reset(s);
		sd_write(s, SD_DIV, DIV_ROUND_UP(s->source_hz, IDENT_HZ));
		sd_write(s, SD_WIDTH, 0);
		sd_write(s, SD_CMD_TO, s->source_hz / 4);
		sd_write(s, SD_DATA_TO, s->source_hz / 2);
		s->clock_hz = IDENT_HZ;
		sd_write(s, SD_INIT, 1);
		usleep_range(2000, 3000);
	}
	s->power_mode = ios->power_mode;

	if (ios->clock) {
		hz = clamp(ios->clock, host->f_min, host->f_max);
		if (hz != s->clock_hz) {
			divider = clamp(DIV_ROUND_UP(s->source_hz, hz), 2u, 511u);
			sd_write(s, SD_DIV, divider);
			s->clock_hz = hz;
			usleep_range(1000, 1500);
		}
	}
	sd_write(s, SD_WIDTH, ios->bus_width == MMC_BUS_WIDTH_4 ? 1 : 0);
}

static int ae350_sd_get_cd(struct mmc_host *host)
{
	return sd_present(mmc_priv(host));
}

static const struct mmc_host_ops ae350_sd_ops = {
	.request	= ae350_sd_request,
	.set_ios	= ae350_sd_set_ios,
	.get_cd		= ae350_sd_get_cd,
};

static int ae350_sd_parse_dma(struct device_node *np, const char *name,
			      struct device_node **dmac_np,
			      unsigned int *channel, unsigned int *select)
{
	struct of_phandle_args args;
	int index = of_property_match_string(np, "dma-names", name);
	int ret;

	if (index < 0)
		return -EINVAL;
	ret = of_parse_phandle_with_args(np, "dmas", "#dma-cells", index, &args);
	if (ret)
		return ret;
	if (args.args_count != 2) {
		of_node_put(args.np);
		return -EINVAL;
	}
	*dmac_np = args.np;
	*channel = args.args[0];
	*select = args.args[1];
	return 0;
}

static int ae350_sd_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct device_node *np = dev->of_node;
	struct device_node *tx_dmac = NULL, *rx_dmac = NULL;
	struct resource *tx_res, *rx_res;
	struct mmc_host *host;
	struct ae350_sd *s;
	unsigned int tx_ch, rx_ch;
	int ret;

	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret)
		return ret;

	host = mmc_alloc_host(sizeof(*s), dev);
	if (!host)
		return -ENOMEM;
	s = mmc_priv(host);
	s->host = host;
	s->dev = dev;
	INIT_WORK(&s->work, ae350_sd_work);

	s->regs = devm_platform_ioremap_resource_byname(pdev, "core");
	if (IS_ERR(s->regs)) {
		ret = PTR_ERR(s->regs);
		goto err_host;
	}
	tx_res = platform_get_resource_byname(pdev, IORESOURCE_MEM, "tx");
	rx_res = platform_get_resource_byname(pdev, IORESOURCE_MEM, "rx");
	if (!tx_res || !rx_res) {
		ret = -EINVAL;
		goto err_host;
	}
	s->tx_fifo = tx_res->start;
	s->rx_fifo = rx_res->start;

	ret = ae350_sd_parse_dma(np, "tx", &tx_dmac, &tx_ch, &s->tx_select);
	if (ret)
		goto err_host;
	ret = ae350_sd_parse_dma(np, "rx", &rx_dmac, &rx_ch, &s->rx_select);
	if (ret) {
		of_node_put(tx_dmac);
		goto err_host;
	}
	if (tx_dmac != rx_dmac || tx_ch != rx_ch || tx_ch > 7) {
		of_node_put(tx_dmac);
		of_node_put(rx_dmac);
		ret = -EINVAL;
		goto err_host;
	}
	s->dmac = of_iomap(tx_dmac, 0);
	of_node_put(tx_dmac);
	of_node_put(rx_dmac);
	if (!s->dmac) {
		ret = -ENOMEM;
		goto err_host;
	}
	s->channel = tx_ch;

	s->source_hz = sd_read(s, SD_SOURCE_HZ);
	if (s->source_hz < 2 * IDENT_HZ) {
		ret = -ENODEV;
		goto err_dmac;
	}

	s->bounce = kmalloc(BOUNCE_BYTES, GFP_KERNEL);
	if (!s->bounce) {
		ret = -ENOMEM;
		goto err_dmac;
	}
	s->bounce_dma = dma_map_single(dev, s->bounce, BOUNCE_BYTES,
				       DMA_BIDIRECTIONAL);
	if (dma_mapping_error(dev, s->bounce_dma)) {
		ret = -ENOMEM;
		goto err_bounce;
	}

	host->ops = &ae350_sd_ops;
	host->ocr_avail = MMC_VDD_32_33 | MMC_VDD_33_34;
	host->caps = MMC_CAP_4_BIT_DATA;
	host->f_min = IDENT_HZ;
	host->f_max = min(DEFAULT_HZ, s->source_hz / 2);
	host->max_segs = 1;
	host->max_seg_size = BOUNCE_BYTES;
	host->max_req_size = BOUNCE_BYTES;
	host->max_blk_size = 512;
	host->max_blk_count = MAX_BLOCKS;

	platform_set_drvdata(pdev, s);
	ret = mmc_add_host(host);
	if (ret)
		goto err_dma;

	dev_info(dev, "AE350 SD host ready (source=%u Hz, max=%u Hz, dmac ch%u)\n",
		 s->source_hz, host->f_max, s->channel);
	return 0;

err_dma:
	dma_unmap_single(dev, s->bounce_dma, BOUNCE_BYTES, DMA_BIDIRECTIONAL);
err_bounce:
	kfree(s->bounce);
err_dmac:
	iounmap(s->dmac);
err_host:
	mmc_free_host(host);
	return ret;
}

static void ae350_sd_remove(struct platform_device *pdev)
{
	struct ae350_sd *s = platform_get_drvdata(pdev);

	mmc_remove_host(s->host);
	flush_work(&s->work);
	sd_dma_stop(s);
	dma_unmap_single(s->dev, s->bounce_dma, BOUNCE_BYTES, DMA_BIDIRECTIONAL);
	kfree(s->bounce);
	iounmap(s->dmac);
	mmc_free_host(s->host);
}

static const struct of_device_id ae350_sd_of_match[] = {
	{ .compatible = "riscv-mini,ae350-sd" },
	{ }
};
MODULE_DEVICE_TABLE(of, ae350_sd_of_match);

static struct platform_driver ae350_sd_driver = {
	.probe		= ae350_sd_probe,
	.remove		= ae350_sd_remove,
	.driver		= {
		.name		= "ae350-sd",
		.of_match_table	= ae350_sd_of_match,
	},
};
module_platform_driver(ae350_sd_driver);

MODULE_DESCRIPTION("riscv-mini AE350 native SD host driver");
MODULE_LICENSE("GPL");
