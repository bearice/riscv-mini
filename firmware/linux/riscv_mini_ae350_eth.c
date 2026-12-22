// SPDX-License-Identifier: GPL-2.0
/*
 * Gigabit RGMII Ethernet driver for riscv-mini mega138k_ae350.
 * Uses DDR descriptor rings (32-byte descriptors = 1 L1D cache line each)
 * with Linux non-coherent DMA cache maintenance and bit-banged MDIO to RTL8211F.
 */
#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/etherdevice.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/mii.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/of.h>
#include <linux/of_net.h>
#include <linux/platform_device.h>
#include <linux/skbuff.h>
#include <linux/spinlock.h>
#include <linux/timer.h>

#define MGMT_ID		0x00
#define MGMT_MDIO	0x04
#define MGMT_MDIO_IN	0x08
#define PKT_ID		0x10
#define PKT_CTRL	0x80
#define PKT_STATUS	0x84
#define PKT_TX_RING	0x88
#define PKT_RX_RING	0x8c
#define PKT_MASK	0x90
#define PKT_TX_PROD	0x94
#define PKT_TX_DONE	0x98
#define PKT_RX_PROD	0x9c
#define PKT_RX_CONS	0xa0
#define PKT_IRQ_PENDING	0xa4
#define PKT_IRQ_ENABLE	0xa8
#define PKT_FAULT	0xac

#define MGMT_ID_VALUE	0xae350e01u
#define PKT_ID_VALUE	0xae350e03u
#define CTRL_RUN	1u
#define CTRL_RESET	2u
#define STATUS_ACTIVE	3u
#define IRQ_TX		BIT(0)
#define IRQ_RX		BIT(1)
#define IRQ_FAULT	BIT(2)
#define IRQ_ALL		7u

#define MDIO_RUN	BIT(0)
#define MDIO_MDC	BIT(1)
#define MDIO_LOW	BIT(2)

#define DESC_OWN	BIT(31)
#define DESC_DONE	BIT(30)
#define DESC_ERROR	BIT(29)

#define RTL8211F_ID	0x001cc916u
#define RTL_PAGE	31
#define RTL_PAGE_MII	0xd08
#define RTL_TX_DELAY	0x11
#define RTL_RX_DELAY	0x15
#define RTL_TX_2NS	BIT(8)
#define RTL_RX_2NS	BIT(3)

#define RING		32u
#define FRAME		1536u
#define MAX_FRAME	1530u
#define MIN_FRAME	60u

struct ae350_desc {
	u32 buffer;
	u32 capacity;
	u32 length;
	u32 flags;
	u32 cookie;
	u32 reserved[3];
} __aligned(32);

struct ae350_eth {
	struct net_device *ndev;
	struct device *dev;
	void __iomem *regs;
	int irq;
	unsigned int phy;

	struct ae350_desc *tx;
	struct ae350_desc *rx;
	dma_addr_t tx_dma;
	dma_addr_t rx_dma;

	u8 *tx_bufs;
	u8 *rx_bufs;
	dma_addr_t tx_bufs_dma;
	dma_addr_t rx_bufs_dma;

	u32 tx_prod;
	u32 tx_cons;
	u32 rx_cons;

	spinlock_t tx_lock;
	spinlock_t mdio_lock;
	struct napi_struct napi;
	struct timer_list link_timer;
	bool running;
};

static inline u32 eth_read(struct ae350_eth *priv, unsigned int reg)
{
	return readl(priv->regs + reg);
}

static inline void eth_write(struct ae350_eth *priv, unsigned int reg, u32 val)
{
	writel(val, priv->regs + reg);
}

static inline void sync_desc_to_dev(struct ae350_eth *priv, dma_addr_t base,
				    unsigned int slot)
{
	dma_sync_single_for_device(priv->dev, base + slot * sizeof(struct ae350_desc),
				   sizeof(struct ae350_desc), DMA_TO_DEVICE);
}

static inline void sync_desc_to_cpu(struct ae350_eth *priv, dma_addr_t base,
				    unsigned int slot)
{
	dma_sync_single_for_cpu(priv->dev, base + slot * sizeof(struct ae350_desc),
				sizeof(struct ae350_desc), DMA_FROM_DEVICE);
}

/* Flush AHB write buffer by cleaning then invalidating and reading flags back. */
static int publish_desc(struct ae350_eth *priv, struct ae350_desc *desc,
			dma_addr_t base, unsigned int slot)
{
	wmb();
	sync_desc_to_dev(priv, base, slot);
	sync_desc_to_cpu(priv, base, slot);
	if (!(READ_ONCE(desc->flags) & DESC_OWN))
		return -EIO;
	wmb();
	return 0;
}

static unsigned int mdio_bit(struct ae350_eth *priv, unsigned int val)
{
	u32 ctrl = MDIO_RUN | (val ? 0 : MDIO_LOW);
	unsigned int in;

	eth_write(priv, MGMT_MDIO, ctrl);
	udelay(1);
	eth_write(priv, MGMT_MDIO, ctrl | MDIO_MDC);
	udelay(1);
	in = eth_read(priv, MGMT_MDIO_IN) & 1u;
	eth_write(priv, MGMT_MDIO, ctrl);
	return in;
}

static void mdio_send(struct ae350_eth *priv, u32 val, unsigned int bits)
{
	while (bits--)
		mdio_bit(priv, (val >> bits) & 1u);
}

static int mdio_read(struct ae350_eth *priv, unsigned int phy,
		     unsigned int reg, u16 *val)
{
	unsigned long flags;
	unsigned int ack, data = 0;
	int i;

	spin_lock_irqsave(&priv->mdio_lock, flags);
	mdio_send(priv, ~0u, 32);
	mdio_send(priv, (6u << 10) | (phy << 5) | reg, 14);
	ack = mdio_bit(priv, 1);
	for (i = 0; i < 16; i++)
		data = (data << 1) | mdio_bit(priv, 1);
	mdio_bit(priv, 1);
	spin_unlock_irqrestore(&priv->mdio_lock, flags);
	*val = data;
	return ack ? -EIO : 0;
}

static void mdio_write(struct ae350_eth *priv, unsigned int phy,
		       unsigned int reg, u16 val)
{
	unsigned long flags;

	spin_lock_irqsave(&priv->mdio_lock, flags);
	mdio_send(priv, ~0u, 32);
	mdio_send(priv, (5u << 28) | (phy << 23) | (reg << 18) | (2u << 16) | val, 32);
	mdio_bit(priv, 1);
	spin_unlock_irqrestore(&priv->mdio_lock, flags);
}

static int phy_id(struct ae350_eth *priv, unsigned int phy, u32 *id)
{
	u16 hi, lo;

	if (mdio_read(priv, phy, MII_PHYSID1, &hi) ||
	    mdio_read(priv, phy, MII_PHYSID2, &lo))
		return -EIO;
	*id = ((u32)hi << 16) | lo;
	return 0;
}

static int phy_delays(struct ae350_eth *priv, bool program)
{
	unsigned int phy = priv->phy;
	u16 page, sel, tx, rx;
	int ret = 0;

	if (mdio_read(priv, phy, RTL_PAGE, &page) || page == 0xffff)
		return -EIO;
	mdio_write(priv, phy, RTL_PAGE, RTL_PAGE_MII);
	if (mdio_read(priv, phy, RTL_PAGE, &sel) || sel != RTL_PAGE_MII) {
		mdio_write(priv, phy, RTL_PAGE, page);
		return -EIO;
	}
	if (mdio_read(priv, phy, RTL_TX_DELAY, &tx) ||
	    mdio_read(priv, phy, RTL_RX_DELAY, &rx))
		ret = -EIO;
	if (!ret && program) {
		mdio_write(priv, phy, RTL_TX_DELAY, tx | RTL_TX_2NS);
		mdio_write(priv, phy, RTL_RX_DELAY, rx | RTL_RX_2NS);
		if (mdio_read(priv, phy, RTL_TX_DELAY, &tx) ||
		    mdio_read(priv, phy, RTL_RX_DELAY, &rx))
			ret = -EIO;
	}
	mdio_write(priv, phy, RTL_PAGE, page);
	if (!ret && (!(tx & RTL_TX_2NS) || !(rx & RTL_RX_2NS)))
		ret = -EIO;
	return ret;
}

static bool phy_link_up(struct ae350_eth *priv)
{
	u16 bmsr = 0;

	mdio_read(priv, priv->phy, MII_BMSR, &bmsr);
	if (mdio_read(priv, priv->phy, MII_BMSR, &bmsr))
		return false;
	return (bmsr & (BMSR_LSTATUS | BMSR_ANEGCOMPLETE)) ==
	       (BMSR_LSTATUS | BMSR_ANEGCOMPLETE);
}

static int phy_configure(struct ae350_eth *priv)
{
	unsigned int phy = priv->phy;
	u16 val;
	int ret, i;

	if (!phy_delays(priv, false) && phy_link_up(priv))
		return 0;

	ret = phy_delays(priv, true);
	if (ret)
		return ret;
	mdio_write(priv, phy, MII_BMCR, BMCR_RESET);
	for (i = 0; i < 50; i++) {
		if (mdio_read(priv, phy, MII_BMCR, &val))
			return -EIO;
		if (!(val & BMCR_RESET))
			break;
		msleep(10);
	}
	if (val & BMCR_RESET)
		return -ETIMEDOUT;
	ret = phy_delays(priv, false);
	if (ret)
		return ret;
	if (mdio_read(priv, phy, MII_ADVERTISE, &val))
		return -EIO;
	mdio_write(priv, phy, MII_ADVERTISE,
		   (val & ~ADVERTISE_ALL & ~ADVERTISE_PAUSE_CAP & ~ADVERTISE_PAUSE_ASYM) |
		   ADVERTISE_CSMA);
	if (mdio_read(priv, phy, MII_CTRL1000, &val))
		return -EIO;
	mdio_write(priv, phy, MII_CTRL1000,
		   (val & ~ADVERTISE_1000HALF) | ADVERTISE_1000FULL);
	mdio_write(priv, phy, MII_BMCR, BMCR_ANENABLE | BMCR_ANRESTART);
	return 0;
}

static int eth_dma_stop(struct ae350_eth *priv)
{
	u32 status;

	eth_write(priv, PKT_IRQ_ENABLE, 0);
	eth_write(priv, PKT_CTRL, 0);
	return readl_poll_timeout_atomic(priv->regs + PKT_STATUS, status,
					 !(status & STATUS_ACTIVE), 10, 100000);
}

static int eth_dma_start(struct ae350_eth *priv)
{
	unsigned int i;
	int ret;

	ret = eth_dma_stop(priv);
	if (ret)
		return ret;
	priv->tx_prod = 0;
	priv->tx_cons = 0;
	priv->rx_cons = 0;

	eth_write(priv, PKT_CTRL, CTRL_RESET);
	eth_write(priv, PKT_IRQ_ENABLE, 0);
	eth_write(priv, PKT_IRQ_PENDING, IRQ_ALL);

	memset(priv->tx, 0, RING * sizeof(*priv->tx));
	memset(priv->rx, 0, RING * sizeof(*priv->rx));
	for (i = 0; i < RING; i++) {
		priv->tx[i].buffer = (u32)(priv->tx_bufs_dma + i * FRAME);
		priv->tx[i].capacity = FRAME;
		priv->tx[i].cookie = i;
		priv->rx[i].buffer = (u32)(priv->rx_bufs_dma + i * FRAME);
		priv->rx[i].capacity = FRAME;
		priv->rx[i].flags = DESC_OWN;
		priv->rx[i].cookie = i;
	}
	dma_sync_single_for_device(priv->dev, priv->tx_bufs_dma, RING * FRAME, DMA_TO_DEVICE);
	dma_sync_single_for_device(priv->dev, priv->rx_bufs_dma, RING * FRAME, DMA_FROM_DEVICE);
	dma_sync_single_for_device(priv->dev, priv->tx_dma, RING * sizeof(*priv->tx), DMA_TO_DEVICE);
	for (i = 0; i < RING; i++) {
		ret = publish_desc(priv, &priv->rx[i], priv->rx_dma, i);
		if (ret)
			return ret;
	}

	eth_write(priv, PKT_TX_RING, (u32)priv->tx_dma);
	eth_write(priv, PKT_RX_RING, (u32)priv->rx_dma);
	eth_write(priv, PKT_MASK, RING - 1);
	wmb();
	eth_write(priv, PKT_CTRL, CTRL_RUN);
	eth_write(priv, PKT_IRQ_ENABLE, IRQ_RX | IRQ_TX | IRQ_FAULT);
	return 0;
}

static void ae350_eth_reclaim_tx(struct ae350_eth *priv)
{
	unsigned long flags;
	u32 done;

	spin_lock_irqsave(&priv->tx_lock, flags);
	done = eth_read(priv, PKT_TX_DONE);
	while (priv->tx_cons != done) {
		unsigned int slot = priv->tx_cons & (RING - 1);

		sync_desc_to_cpu(priv, priv->tx_dma, slot);
		if (priv->tx[slot].flags & DESC_ERROR)
			priv->ndev->stats.tx_errors++;
		else
			priv->ndev->stats.tx_packets++;
		priv->tx_cons++;
	}
	if (netif_queue_stopped(priv->ndev) && (priv->tx_prod - priv->tx_cons) < RING - 2)
		netif_wake_queue(priv->ndev);
	spin_unlock_irqrestore(&priv->tx_lock, flags);
}

static int ae350_eth_poll(struct napi_struct *napi, int budget)
{
	struct ae350_eth *priv = container_of(napi, struct ae350_eth, napi);
	struct net_device *ndev = priv->ndev;
	int work = 0;

	ae350_eth_reclaim_tx(priv);

	while (work < budget) {
		u32 prod = eth_read(priv, PKT_RX_PROD);
		unsigned int slot;
		struct ae350_desc *desc;
		struct sk_buff *skb;
		u32 len, dflags;

		if (priv->rx_cons == prod)
			break;
		slot = priv->rx_cons & (RING - 1);
		desc = &priv->rx[slot];
		sync_desc_to_cpu(priv, priv->rx_dma, slot);
		dflags = READ_ONCE(desc->flags);
		len = READ_ONCE(desc->length);

		if ((dflags & (DESC_OWN | DESC_DONE | DESC_ERROR)) == DESC_DONE &&
		    len >= 14 && len <= MAX_FRAME) {
			dma_sync_single_for_cpu(priv->dev, priv->rx_bufs_dma + slot * FRAME,
						len, DMA_FROM_DEVICE);
			skb = napi_alloc_skb(napi, len);
			if (skb) {
				skb_put_data(skb, priv->rx_bufs + slot * FRAME, len);
				skb->protocol = eth_type_trans(skb, ndev);
				napi_gro_receive(napi, skb);
				ndev->stats.rx_packets++;
				ndev->stats.rx_bytes += len;
			} else {
				ndev->stats.rx_dropped++;
			}
		} else {
			ndev->stats.rx_errors++;
		}

		desc->length = 0;
		desc->flags = DESC_OWN;
		dma_sync_single_for_device(priv->dev, priv->rx_bufs_dma + slot * FRAME,
					   FRAME, DMA_FROM_DEVICE);
		publish_desc(priv, desc, priv->rx_dma, slot);
		priv->rx_cons++;
		eth_write(priv, PKT_RX_CONS, priv->rx_cons);
		work++;
	}

	if (work < budget) {
		napi_complete_done(napi, work);
		eth_write(priv, PKT_IRQ_PENDING, IRQ_ALL);
		eth_write(priv, PKT_IRQ_ENABLE, IRQ_RX | IRQ_TX | IRQ_FAULT);
		if (priv->rx_cons != eth_read(priv, PKT_RX_PROD))
			napi_schedule(napi);
	}
	return work;
}

static irqreturn_t ae350_eth_irq(int irq, void *dev_id)
{
	struct ae350_eth *priv = dev_id;
	u32 pend = eth_read(priv, PKT_IRQ_PENDING);

	if (!pend)
		return IRQ_NONE;
	eth_write(priv, PKT_IRQ_ENABLE, 0);
	eth_write(priv, PKT_IRQ_PENDING, pend);
	napi_schedule(&priv->napi);
	return IRQ_HANDLED;
}

static void ae350_eth_link_timer(struct timer_list *t)
{
	struct ae350_eth *priv = timer_container_of(priv, t, link_timer);
	bool up;

	if (!priv->running)
		return;
	up = phy_link_up(priv);
	if (up && !netif_carrier_ok(priv->ndev)) {
		netif_carrier_on(priv->ndev);
		netdev_info(priv->ndev, "link up (1000BASE-T full duplex)\n");
	} else if (!up && netif_carrier_ok(priv->ndev)) {
		netif_carrier_off(priv->ndev);
		netdev_info(priv->ndev, "link down\n");
	}
	/* Safety net: kick NAPI if RX frames arrived without an IRQ edge. */
	if (priv->rx_cons != eth_read(priv, PKT_RX_PROD))
		napi_schedule(&priv->napi);
	mod_timer(&priv->link_timer, jiffies + msecs_to_jiffies(200));
}

static netdev_tx_t ae350_eth_xmit(struct sk_buff *skb, struct net_device *ndev)
{
	struct ae350_eth *priv = netdev_priv(ndev);
	unsigned long flags;
	unsigned int slot;
	struct ae350_desc *desc;
	u8 *buf;
	unsigned int len;

	if (skb->len > MAX_FRAME) {
		dev_kfree_skb_any(skb);
		ndev->stats.tx_dropped++;
		return NETDEV_TX_OK;
	}

	ae350_eth_reclaim_tx(priv);

	spin_lock_irqsave(&priv->tx_lock, flags);
	if ((priv->tx_prod - priv->tx_cons) >= RING - 1) {
		netif_stop_queue(ndev);
		spin_unlock_irqrestore(&priv->tx_lock, flags);
		return NETDEV_TX_BUSY;
	}

	slot = priv->tx_prod & (RING - 1);
	desc = &priv->tx[slot];
	buf = priv->tx_bufs + slot * FRAME;
	len = skb->len;
	skb_copy_from_linear_data(skb, buf, len);
	if (len < MIN_FRAME) {
		memset(buf + len, 0, MIN_FRAME - len);
		len = MIN_FRAME;
	}
	dma_sync_single_for_device(priv->dev, priv->tx_bufs_dma + slot * FRAME,
				   len, DMA_TO_DEVICE);
	desc->length = len;
	desc->flags = DESC_OWN;
	if (publish_desc(priv, desc, priv->tx_dma, slot)) {
		ndev->stats.tx_errors++;
		spin_unlock_irqrestore(&priv->tx_lock, flags);
		dev_kfree_skb_any(skb);
		return NETDEV_TX_OK;
	}
	priv->tx_prod++;
	eth_write(priv, PKT_TX_PROD, priv->tx_prod);
	ndev->stats.tx_bytes += skb->len;
	if ((priv->tx_prod - priv->tx_cons) >= RING - 1)
		netif_stop_queue(ndev);
	spin_unlock_irqrestore(&priv->tx_lock, flags);

	dev_consume_skb_any(skb);
	return NETDEV_TX_OK;
}

static int ae350_eth_open(struct net_device *ndev)
{
	struct ae350_eth *priv = netdev_priv(ndev);
	int ret;

	ret = phy_configure(priv);
	if (ret)
		netdev_warn(ndev, "PHY init warning: %d\n", ret);

	ret = eth_dma_start(priv);
	if (ret)
		return ret;

	priv->running = true;
	napi_enable(&priv->napi);
	if (phy_link_up(priv))
		netif_carrier_on(ndev);
	else
		netif_carrier_off(ndev);
	netif_start_queue(ndev);
	mod_timer(&priv->link_timer, jiffies + msecs_to_jiffies(200));
	return 0;
}

static int ae350_eth_stop(struct net_device *ndev)
{
	struct ae350_eth *priv = netdev_priv(ndev);

	priv->running = false;
	timer_delete_sync(&priv->link_timer);
	netif_stop_queue(ndev);
	netif_carrier_off(ndev);
	napi_disable(&priv->napi);
	eth_dma_stop(priv);
	return 0;
}

static const struct net_device_ops ae350_eth_netdev_ops = {
	.ndo_open		= ae350_eth_open,
	.ndo_stop		= ae350_eth_stop,
	.ndo_start_xmit		= ae350_eth_xmit,
	.ndo_set_mac_address	= eth_mac_addr,
	.ndo_validate_addr	= eth_validate_addr,
};

static int ae350_eth_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct net_device *ndev;
	struct ae350_eth *priv;
	unsigned int i;
	u32 id;
	int ret;

	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret)
		return ret;

	ndev = devm_alloc_etherdev(dev, sizeof(*priv));
	if (!ndev)
		return -ENOMEM;
	SET_NETDEV_DEV(ndev, dev);
	/* Junos-style name for the onboard management port; the SFP+ router
	 * ports are xe-0_0_0 and xe-0_0_1 (riscv_mini_ae350_router.c). */
	strscpy(ndev->name, "fxp0", IFNAMSIZ);
	priv = netdev_priv(ndev);
	priv->ndev = ndev;
	priv->dev = dev;
	spin_lock_init(&priv->tx_lock);
	spin_lock_init(&priv->mdio_lock);
	timer_setup(&priv->link_timer, ae350_eth_link_timer, 0);

	priv->regs = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(priv->regs))
		return PTR_ERR(priv->regs);

	if (eth_read(priv, MGMT_ID) != MGMT_ID_VALUE ||
	    eth_read(priv, PKT_ID) != PKT_ID_VALUE)
		return -ENODEV;

	/* Release PHY reset if needed, without disturbing an already-running PHY. */
	if (!(eth_read(priv, MGMT_MDIO) & MDIO_RUN)) {
		eth_write(priv, MGMT_MDIO, 0);
		msleep(20);
		eth_write(priv, MGMT_MDIO, MDIO_RUN);
		msleep(100);
	}
	for (i = 1; i <= 32; i++) {
		priv->phy = i & 31;
		if (!phy_id(priv, priv->phy, &id) && id == RTL8211F_ID)
			break;
	}
	if (i > 32) {
		dev_err(dev, "no RTL8211F found on MDIO\n");
		return -ENODEV;
	}

	priv->tx = kmalloc_array(RING, sizeof(*priv->tx), GFP_KERNEL);
	priv->rx = kmalloc_array(RING, sizeof(*priv->rx), GFP_KERNEL);
	priv->tx_bufs = kmalloc(RING * FRAME, GFP_KERNEL);
	priv->rx_bufs = kmalloc(RING * FRAME, GFP_KERNEL);
	if (!priv->tx || !priv->rx || !priv->tx_bufs || !priv->rx_bufs) {
		ret = -ENOMEM;
		goto err_free;
	}
	priv->tx_dma = dma_map_single(dev, priv->tx, RING * sizeof(*priv->tx), DMA_BIDIRECTIONAL);
	priv->rx_dma = dma_map_single(dev, priv->rx, RING * sizeof(*priv->rx), DMA_BIDIRECTIONAL);
	priv->tx_bufs_dma = dma_map_single(dev, priv->tx_bufs, RING * FRAME, DMA_TO_DEVICE);
	priv->rx_bufs_dma = dma_map_single(dev, priv->rx_bufs, RING * FRAME, DMA_FROM_DEVICE);
	if (dma_mapping_error(dev, priv->tx_dma) || dma_mapping_error(dev, priv->rx_dma) ||
	    dma_mapping_error(dev, priv->tx_bufs_dma) || dma_mapping_error(dev, priv->rx_bufs_dma)) {
		ret = -ENOMEM;
		goto err_unmap;
	}

	ret = of_get_ethdev_address(dev->of_node, ndev);
	if (ret)
		eth_hw_addr_random(ndev);

	ndev->netdev_ops = &ae350_eth_netdev_ops;
	netif_napi_add(ndev, &priv->napi, ae350_eth_poll);

	priv->irq = platform_get_irq(pdev, 0);
	if (priv->irq > 0) {
		ret = devm_request_irq(dev, priv->irq, ae350_eth_irq, 0,
				       "ae350-eth", priv);
		if (ret)
			goto err_napi;
	}

	platform_set_drvdata(pdev, priv);
	ret = register_netdev(ndev);
	if (ret)
		goto err_napi;

	dev_info(dev, "AE350 RGMII Ethernet ready (PHY addr=%u, irq=%d, MAC=%pM)\n",
		 priv->phy, priv->irq, ndev->dev_addr);
	return 0;

err_napi:
	netif_napi_del(&priv->napi);
err_unmap:
	if (priv->rx_bufs_dma && !dma_mapping_error(dev, priv->rx_bufs_dma))
		dma_unmap_single(dev, priv->rx_bufs_dma, RING * FRAME, DMA_FROM_DEVICE);
	if (priv->tx_bufs_dma && !dma_mapping_error(dev, priv->tx_bufs_dma))
		dma_unmap_single(dev, priv->tx_bufs_dma, RING * FRAME, DMA_TO_DEVICE);
	if (priv->rx_dma && !dma_mapping_error(dev, priv->rx_dma))
		dma_unmap_single(dev, priv->rx_dma, RING * sizeof(*priv->rx), DMA_BIDIRECTIONAL);
	if (priv->tx_dma && !dma_mapping_error(dev, priv->tx_dma))
		dma_unmap_single(dev, priv->tx_dma, RING * sizeof(*priv->tx), DMA_BIDIRECTIONAL);
err_free:
	kfree(priv->rx_bufs);
	kfree(priv->tx_bufs);
	kfree(priv->rx);
	kfree(priv->tx);
	return ret;
}

static void ae350_eth_remove(struct platform_device *pdev)
{
	struct ae350_eth *priv = platform_get_drvdata(pdev);

	unregister_netdev(priv->ndev);
	netif_napi_del(&priv->napi);
	dma_unmap_single(priv->dev, priv->rx_bufs_dma, RING * FRAME, DMA_FROM_DEVICE);
	dma_unmap_single(priv->dev, priv->tx_bufs_dma, RING * FRAME, DMA_TO_DEVICE);
	dma_unmap_single(priv->dev, priv->rx_dma, RING * sizeof(*priv->rx), DMA_BIDIRECTIONAL);
	dma_unmap_single(priv->dev, priv->tx_dma, RING * sizeof(*priv->tx), DMA_BIDIRECTIONAL);
	kfree(priv->rx_bufs);
	kfree(priv->tx_bufs);
	kfree(priv->rx);
	kfree(priv->tx);
}

static const struct of_device_id ae350_eth_of_match[] = {
	{ .compatible = "riscv-mini,ae350-eth" },
	{ }
};
MODULE_DEVICE_TABLE(of, ae350_eth_of_match);

static struct platform_driver ae350_eth_driver = {
	.probe		= ae350_eth_probe,
	.remove		= ae350_eth_remove,
	.driver		= {
		.name		= "ae350-eth",
		.of_match_table	= ae350_eth_of_match,
	},
};
module_platform_driver(ae350_eth_driver);

MODULE_DESCRIPTION("riscv-mini AE350 RGMII Ethernet driver");
MODULE_LICENSE("GPL");
