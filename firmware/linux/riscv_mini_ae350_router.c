// SPDX-License-Identifier: GPL-2.0
/*
 * Dual SFP+ 10G hardware router for riscv-mini mega138k_ae350: control-plane NIC.
 *
 * Stage C1 of docs/platforms/mega138k_ae350/router-linux-control-plane.md.
 * Two netdevs, xe-0_0_0 and xe-0_0_1, share one RouterDMA: a TX and an RX descriptor
 * ring in DDR (32-byte descriptors, the EthernetDMA ABI) and one NAPI context.
 * Every frame crossing the ring carries a 16-byte router header: punted frames
 * name their ingress port and punt reason, injected frames name their egress
 * port and bypass lookup and rewrite.
 *
 * At probe the driver clears every forwarding table (block RAM keeps its
 * contents across FPGA resets), installs the shared station MAC and installs
 * no VIF. In L3_ROUTE mode the pipeline then punts broadcast, multicast and
 * frames for the station MAC and drops other unicast, which is exactly a NIC.
 * Forwarding offload (VIF, FIB, neighbours, tunnels) arrives in later stages.
 *
 * Interface names follow Junos (xe-FPC/PIC/port, the onboard RGMII port is
 * fxp0) with '/' written as '_', which Linux does not allow in a name, the
 * same mapping Junos Evolved uses for its Linux netdevs. VLAN subinterfaces
 * then read like Junos units: xe-0_0_1.30.
 */
#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/etherdevice.h>
#include <linux/if_vlan.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/of.h>
#include <linux/of_net.h>
#include <linux/platform_device.h>
#include <linux/skbuff.h>
#include <linux/spinlock.h>
#include <linux/timer.h>
#include <linux/unaligned.h>
#include <linux/workqueue.h>

/* Router core CSRs (gateware/.../router/router_top.py) */
#define RTR_ID			0x00
#define RTR_PORT_MODE		0x08	/* [2:0] port 0, [6:4] port 1, [8] ARP punt */
#define RTR_TUN_CTRL		0x38	/* [1] l3tun_en, [2] encap_en, [24:16] recirc rate */
#define RTR_CMD_OP		0x40	/* [7:4] table, [0] write */
#define RTR_CMD_ADDR		0x44
#define RTR_CMD_DATA0		0x48
#define RTR_CMD_DATA1		0x4c
#define RTR_CMD_STATUS		0x50	/* [0] busy, [1] done, [15:8] status */
#define RTR_CMD_DATA2		0x58
#define RTR_CMD_DATA3		0x5c
#define RTR_CMD_DATA4		0x6c

#define RTR_ID_VALUE		0xae350d01u
#define CMD_BUSY		BIT(0)
#define CMD_DONE		BIT(1)

#define MODE_PUNT_ALL		1
#define MODE_DROP_ALL		3
#define MODE_L3_ROUTE		4

/* Table ids (router/layout.py) */
#define TABLE_VIF		1
#define TABLE_L3_V4		2
#define TABLE_L3_V6		3
#define TABLE_NEXTHOP		4
#define TABLE_MY_MAC		5
#define TABLE_TUN		7

#define N_VIF			16
#define N_NEXTHOP		256
#define N_TUN			8

/* Hash LPM sub-tables, addr[15:12] (router/lpm_model.py) */
#define LPM_SUB_BUCKET		0
#define LPM_SUB_TCAM		1
#define LPM_SUB_STASH		2
#define LPM_SUB_CONFIG		3
#define LPM_SUB_MASK		4
#define LPM_BUCKETS		512

/* RouterDMA CSRs (router/router_dma.py) */
#define DMA_CTRL		0x80	/* [0] run, [1] reset */
#define DMA_STATUS		0x84	/* [0] busy, [1] rx pending, [8] fault */
#define DMA_TX_RING		0x88
#define DMA_RX_RING		0x8c
#define DMA_MASK		0x90
#define DMA_TX_PROD		0x94
#define DMA_TX_DONE		0x98
#define DMA_RX_PROD		0x9c
#define DMA_RX_CONS		0xa0
#define DMA_IRQ_PENDING		0xa4
#define DMA_IRQ_ENABLE		0xa8
#define DMA_FAULT		0xac
#define DMA_TX_FRAMES		0xb0
#define DMA_RX_FRAMES		0xb4
#define DMA_RX_DROPS		0xb8

#define CTRL_RUN		BIT(0)
#define CTRL_RESET		BIT(1)
#define STATUS_BUSY		BIT(0)
#define IRQ_RX			BIT(0)
#define IRQ_TX			BIT(1)
#define IRQ_FAULT		BIT(2)
#define IRQ_ALL			7u

/* SFP controller CSRs (ethernet_sfp_10g.py) */
#define SFP_ID			0x00
#define SFP_STATUS		0x04	/* [0] PLL lock */
#define SFP_PORT_STATUS(p)	(0x24 + 0x40 * (p))	/* [0] block lock, [1] PCS up */
#define SFP_ID_VALUE		0xae350f02u
#define SFP_LINK_UP		3u

#define DESC_OWN		BIT(31)
#define DESC_DONE		BIT(30)
#define DESC_ERROR		BIT(29)

/* 16-byte RouterDMA header, word 0 */
#define HDR_LEN			16
#define HDR_IN_PORT(w)		((w) & 3)
#define HDR_OUT_PORT(p)		((u32)(p) << 2)
#define HDR_DIRECT_TX		BIT(4)
#define HDR_PUNT_REASON(w)	(((w) >> 8) & 0xf)
#define N_PUNT_REASONS		16

#define N_PORTS			2
#define RING			64u
/* Buffer capacity: a multiple of 32 bytes, at most RouterDMA.mtu (header + 99 beats). */
#define SLOT			1600u
#define MAX_FRAME		(SLOT - HDR_LEN)	/* 1584, Ethernet header + payload, no FCS */
#define MIN_FRAME		60u

struct rtr_desc {
	u32 buffer;
	u32 capacity;
	u32 length;
	u32 flags;
	u32 cookie;
	u32 reserved[3];
} __aligned(32);

struct rtr;

struct rtr_port {
	struct rtr *rtr;
	struct net_device *ndev;
	unsigned int index;
	bool up;
};

struct rtr {
	struct device *dev;
	void __iomem *regs;
	void __iomem *sfp;
	int irq;
	u8 station_mac[ETH_ALEN];
	struct rtr_port *ports[N_PORTS];
	struct net_device *napi_dev;
	struct napi_struct napi;

	struct rtr_desc *tx;
	struct rtr_desc *rx;
	dma_addr_t tx_dma;
	dma_addr_t rx_dma;
	u8 *tx_bufs;
	u8 *rx_bufs;
	dma_addr_t tx_bufs_dma;
	dma_addr_t rx_bufs_dma;
	u32 tx_prod;
	u32 tx_cons;
	u32 rx_cons;

	spinlock_t tx_lock;	/* TX ring, shared by both netdevs */
	spinlock_t mode_lock;	/* RTR_PORT_MODE read-modify-write */
	struct mutex cmd_lock;	/* table command interface */
	struct timer_list link_timer;
	struct work_struct recover_work;
	bool dma_running;
	u64 punts[N_PUNT_REASONS];
	u64 rx_discards;	/* bad descriptor, non-port ingress or port down */
};

static inline u32 rtr_read(struct rtr *r, unsigned int reg)
{
	return readl(r->regs + reg);
}

static inline void rtr_write(struct rtr *r, unsigned int reg, u32 val)
{
	writel(val, r->regs + reg);
}

static inline u32 sfp_read(struct rtr *r, unsigned int reg)
{
	return readl(r->sfp + reg);
}

/* ---------------------------------------------------------------- tables */

static int rtr_table_write(struct rtr *r, unsigned int table, u32 addr, const u32 d[5])
{
	u32 status;
	int ret;

	lockdep_assert_held(&r->cmd_lock);
	ret = readl_poll_timeout(r->regs + RTR_CMD_STATUS, status, !(status & CMD_BUSY), 0, 1000);
	if (ret)
		return ret;
	rtr_write(r, RTR_CMD_ADDR, addr);
	rtr_write(r, RTR_CMD_DATA0, d[0]);
	rtr_write(r, RTR_CMD_DATA1, d[1]);
	rtr_write(r, RTR_CMD_DATA2, d[2]);
	rtr_write(r, RTR_CMD_DATA3, d[3]);
	rtr_write(r, RTR_CMD_DATA4, d[4]);
	rtr_write(r, RTR_CMD_OP, (table << 4) | 1);
	ret = readl_poll_timeout(r->regs + RTR_CMD_STATUS, status,
				 (status & (CMD_BUSY | CMD_DONE)) == CMD_DONE, 0, 1000);
	if (ret)
		return ret;
	/* 0xff: the engine clock is unlocked or the command timed out */
	return (status >> 8) & 0xff ? -EIO : 0;
}

/* Prefix mask of an LPM class as five little-endian words (lpm_model.prefix_mask). */
static void lpm_mask_words(unsigned int key_bits, unsigned int plen, u32 w[5])
{
	unsigned int bit;

	memset(w, 0, 5 * sizeof(*w));
	for (bit = key_bits - plen; bit < key_bits; bit++)
		w[bit / 32] |= BIT(bit % 32);
}

static int lpm_clear(struct rtr *r, unsigned int table, unsigned int key_bits,
		     unsigned int len_a, unsigned int len_b, unsigned int n_tcam,
		     unsigned int n_stash)
{
	const u32 zero[5] = { };
	u32 d[5] = { };
	unsigned int i;
	int ret;

	/* Family disabled first: every lookup misses while the tables are rewritten. */
	d[0] = (len_a << 8) | (len_b << 16);
	ret = rtr_table_write(r, table, LPM_SUB_CONFIG << 12, d);
	for (i = 0; !ret && i < 2; i++) {
		lpm_mask_words(key_bits, i ? len_b : len_a, d);
		ret = rtr_table_write(r, table, (LPM_SUB_MASK << 12) | i, d);
	}
	for (i = 0; !ret && i < 2 * LPM_BUCKETS; i++)
		ret = rtr_table_write(r, table, (LPM_SUB_BUCKET << 12) | i, zero);
	for (i = 0; !ret && i < n_stash; i++)
		ret = rtr_table_write(r, table, (LPM_SUB_STASH << 12) | i, zero);
	for (i = 0; !ret && i < n_tcam; i++)
		ret = rtr_table_write(r, table, (LPM_SUB_TCAM << 12) | i, zero);
	return ret;
}

/*
 * Clear every forwarding table and install the station MAC. The family enables
 * stay off: with no VIF and no route, frames for the station MAC are punted
 * before any route lookup.
 */
static int rtr_tables_reset(struct rtr *r)
{
	const u32 zero[5] = { };
	u32 d[5] = { };
	unsigned int i;
	int ret = 0;

	mutex_lock(&r->cmd_lock);
	rtr_write(r, RTR_TUN_CTRL, 0);
	for (i = 0; !ret && i < N_VIF; i++)
		ret = rtr_table_write(r, TABLE_VIF, i, zero);
	for (i = 0; !ret && i < N_NEXTHOP; i++)
		ret = rtr_table_write(r, TABLE_NEXTHOP, i, zero);
	for (i = 0; !ret && i < N_TUN; i++)
		ret = rtr_table_write(r, TABLE_TUN, i, zero);
	if (!ret)
		ret = lpm_clear(r, TABLE_L3_V4, 32, 32, 24, 4, 0);
	if (!ret)
		ret = lpm_clear(r, TABLE_L3_V6, 128, 128, 64, 8, 4);
	if (!ret) {
		d[0] = get_unaligned_le32(r->station_mac);
		d[1] = get_unaligned_le16(r->station_mac + 4);
		ret = rtr_table_write(r, TABLE_MY_MAC, 0, d);
	}
	mutex_unlock(&r->cmd_lock);
	return ret;
}

/* ---------------------------------------------------------------- port mode */

static unsigned int rtr_port_mode(struct rtr_port *p)
{
	struct net_device *ndev = p->ndev;

	if (!p->up)
		return MODE_DROP_ALL;
	/*
	 * L3_ROUTE drops unicast for any MAC but the shared station MAC, so a port
	 * that must receive other unicast (promiscuous, extra unicast addresses,
	 * changed MAC) punts everything instead and works in software.
	 */
	if ((ndev->flags & IFF_PROMISC) || !netdev_uc_empty(ndev) ||
	    !ether_addr_equal(ndev->dev_addr, p->rtr->station_mac))
		return MODE_PUNT_ALL;
	return MODE_L3_ROUTE;
}

static void rtr_update_modes(struct rtr *r)
{
	unsigned long flags;
	u32 val = 0;
	unsigned int i;

	spin_lock_irqsave(&r->mode_lock, flags);
	for (i = 0; i < N_PORTS; i++)
		val |= rtr_port_mode(r->ports[i]) << (4 * i);
	rtr_write(r, RTR_PORT_MODE, val);
	spin_unlock_irqrestore(&r->mode_lock, flags);
}

/* ---------------------------------------------------------------- RouterDMA */

static inline void sync_desc_to_dev(struct rtr *r, dma_addr_t base, unsigned int slot)
{
	dma_sync_single_for_device(r->dev, base + slot * sizeof(struct rtr_desc),
				   sizeof(struct rtr_desc), DMA_TO_DEVICE);
}

static inline void sync_desc_to_cpu(struct rtr *r, dma_addr_t base, unsigned int slot)
{
	dma_sync_single_for_cpu(r->dev, base + slot * sizeof(struct rtr_desc),
				sizeof(struct rtr_desc), DMA_FROM_DEVICE);
}

/* Clean, then invalidate and read the flags back, so the descriptor is in DDR. */
static int publish_desc(struct rtr *r, struct rtr_desc *desc, dma_addr_t base,
			unsigned int slot)
{
	wmb();
	sync_desc_to_dev(r, base, slot);
	sync_desc_to_cpu(r, base, slot);
	if (!(READ_ONCE(desc->flags) & DESC_OWN))
		return -EIO;
	wmb();
	return 0;
}

static int rtr_dma_stop(struct rtr *r)
{
	u32 status;

	rtr_write(r, DMA_IRQ_ENABLE, 0);
	rtr_write(r, DMA_CTRL, 0);
	return readl_poll_timeout_atomic(r->regs + DMA_STATUS, status,
					 !(status & STATUS_BUSY), 10, 100000);
}

static int rtr_dma_start(struct rtr *r)
{
	unsigned int i;
	int ret;

	ret = rtr_dma_stop(r);
	if (ret)
		return ret;
	r->tx_prod = 0;
	r->tx_cons = 0;
	r->rx_cons = 0;
	/* Reset clears the ring indices and a latched fault. */
	rtr_write(r, DMA_CTRL, CTRL_RESET);
	rtr_write(r, DMA_IRQ_PENDING, IRQ_ALL);

	memset(r->tx, 0, RING * sizeof(*r->tx));
	memset(r->rx, 0, RING * sizeof(*r->rx));
	for (i = 0; i < RING; i++) {
		r->tx[i].buffer = (u32)(r->tx_bufs_dma + i * SLOT);
		r->tx[i].capacity = SLOT;
		r->tx[i].cookie = i;
		r->rx[i].buffer = (u32)(r->rx_bufs_dma + i * SLOT);
		r->rx[i].capacity = SLOT;
		r->rx[i].flags = DESC_OWN;
		r->rx[i].cookie = i;
	}
	dma_sync_single_for_device(r->dev, r->tx_bufs_dma, RING * SLOT, DMA_TO_DEVICE);
	dma_sync_single_for_device(r->dev, r->rx_bufs_dma, RING * SLOT, DMA_FROM_DEVICE);
	dma_sync_single_for_device(r->dev, r->tx_dma, RING * sizeof(*r->tx), DMA_TO_DEVICE);
	for (i = 0; i < RING; i++) {
		ret = publish_desc(r, &r->rx[i], r->rx_dma, i);
		if (ret)
			return ret;
	}

	rtr_write(r, DMA_TX_RING, (u32)r->tx_dma);
	rtr_write(r, DMA_RX_RING, (u32)r->rx_dma);
	rtr_write(r, DMA_MASK, RING - 1);
	wmb();
	rtr_write(r, DMA_CTRL, CTRL_RUN);
	if (!(rtr_read(r, DMA_CTRL) & CTRL_RUN))
		return -EIO;	/* refused: bad ring config, fault or engine PLL unlocked */
	rtr_write(r, DMA_IRQ_ENABLE, IRQ_ALL);
	return 0;
}

static void rtr_wake_queues(struct rtr *r)
{
	unsigned int i;

	for (i = 0; i < N_PORTS; i++)
		if (r->ports[i]->up && netif_queue_stopped(r->ports[i]->ndev))
			netif_wake_queue(r->ports[i]->ndev);
}

static void rtr_stop_queues(struct rtr *r)
{
	unsigned int i;

	for (i = 0; i < N_PORTS; i++)
		netif_stop_queue(r->ports[i]->ndev);
}

static void rtr_reclaim_tx(struct rtr *r)
{
	unsigned long flags;
	u32 done;

	spin_lock_irqsave(&r->tx_lock, flags);
	done = rtr_read(r, DMA_TX_DONE);
	while (r->tx_cons != done) {
		unsigned int slot = r->tx_cons & (RING - 1);
		struct rtr_desc *desc = &r->tx[slot];
		struct net_device *ndev;
		u32 hdr;

		sync_desc_to_cpu(r, r->tx_dma, slot);
		/* The egress port is in the header the CPU wrote; it is not DMA'd back. */
		hdr = get_unaligned_le32(r->tx_bufs + slot * SLOT);
		ndev = r->ports[(hdr >> 2) & 1]->ndev;
		if (desc->flags & DESC_ERROR) {
			ndev->stats.tx_errors++;
		} else {
			ndev->stats.tx_packets++;
			ndev->stats.tx_bytes += desc->length - HDR_LEN;
		}
		r->tx_cons++;
	}
	if (r->tx_prod - r->tx_cons < RING - 2)
		rtr_wake_queues(r);
	spin_unlock_irqrestore(&r->tx_lock, flags);
}

static void rtr_rx_one(struct rtr *r, unsigned int slot, u32 len)
{
	const u8 *buf = r->rx_bufs + slot * SLOT;
	u32 hdr = get_unaligned_le32(buf);
	unsigned int in_port = HDR_IN_PORT(hdr);
	struct net_device *ndev;
	struct sk_buff *skb;

	r->punts[HDR_PUNT_REASON(hdr)]++;
	/* CPU (2) and recirculation (3) punts appear only with tunnel offload (C4). */
	if (in_port >= N_PORTS || !r->ports[in_port]->up) {
		r->rx_discards++;
		return;
	}
	ndev = r->ports[in_port]->ndev;
	len -= HDR_LEN;
	skb = napi_alloc_skb(&r->napi, len);
	if (!skb) {
		ndev->stats.rx_dropped++;
		return;
	}
	skb_put_data(skb, buf + HDR_LEN, len);
	skb->protocol = eth_type_trans(skb, ndev);
	ndev->stats.rx_packets++;
	ndev->stats.rx_bytes += len;
	napi_gro_receive(&r->napi, skb);
}

static int rtr_poll(struct napi_struct *napi, int budget)
{
	struct rtr *r = container_of(napi, struct rtr, napi);
	int work = 0;

	rtr_reclaim_tx(r);

	while (work < budget) {
		u32 prod = rtr_read(r, DMA_RX_PROD);
		struct rtr_desc *desc;
		unsigned int slot;
		u32 len, dflags;

		if (r->rx_cons == prod)
			break;
		slot = r->rx_cons & (RING - 1);
		desc = &r->rx[slot];
		sync_desc_to_cpu(r, r->rx_dma, slot);
		dflags = READ_ONCE(desc->flags);
		len = READ_ONCE(desc->length);

		if ((dflags & (DESC_OWN | DESC_DONE | DESC_ERROR)) == DESC_DONE &&
		    len >= HDR_LEN + ETH_HLEN && len <= SLOT) {
			dma_sync_single_for_cpu(r->dev, r->rx_bufs_dma + slot * SLOT,
						len, DMA_FROM_DEVICE);
			rtr_rx_one(r, slot, len);
		} else {
			r->rx_discards++;
		}

		desc->length = 0;
		desc->flags = DESC_OWN;
		dma_sync_single_for_device(r->dev, r->rx_bufs_dma + slot * SLOT,
					   SLOT, DMA_FROM_DEVICE);
		publish_desc(r, desc, r->rx_dma, slot);
		r->rx_cons++;
		rtr_write(r, DMA_RX_CONS, r->rx_cons);
		work++;
	}

	if (work < budget) {
		napi_complete_done(napi, work);
		rtr_write(r, DMA_IRQ_PENDING, IRQ_RX | IRQ_TX);
		rtr_write(r, DMA_IRQ_ENABLE, IRQ_ALL);
		if (r->rx_cons != rtr_read(r, DMA_RX_PROD))
			napi_schedule(napi);
	}
	return work;
}

static irqreturn_t rtr_irq(int irq, void *dev_id)
{
	struct rtr *r = dev_id;
	u32 pend = rtr_read(r, DMA_IRQ_PENDING);

	if (!pend)
		return IRQ_NONE;
	rtr_write(r, DMA_IRQ_ENABLE, 0);
	rtr_write(r, DMA_IRQ_PENDING, pend);
	if (pend & IRQ_FAULT)
		schedule_work(&r->recover_work);
	else
		napi_schedule(&r->napi);
	return IRQ_HANDLED;
}

/*
 * A RouterDMA fault (bad descriptor, or the engine PLL losing lock mid-frame)
 * stops the rings until a reset. Re-clear the tables too: a PLL relock resets
 * the router logic while block RAM keeps whatever it held.
 */
static void rtr_recover(struct work_struct *work)
{
	struct rtr *r = container_of(work, struct rtr, recover_work);
	u32 fault = rtr_read(r, DMA_FAULT);
	u32 status;
	int ret;

	dev_warn(r->dev, "RouterDMA fault %u, restarting\n", fault);
	rtnl_lock();
	rtr_stop_queues(r);
	napi_disable(&r->napi);
	r->dma_running = false;
	/* RouterDMA refuses to run and table commands fail while the engine PLL is unlocked. */
	ret = readl_poll_timeout(r->sfp + SFP_STATUS, status, status & 1, 1000, 5000000);
	if (!ret)
		ret = rtr_dma_start(r);
	if (!ret)
		ret = rtr_tables_reset(r);
	if (!ret)
		rtr_update_modes(r);
	r->dma_running = !ret;
	napi_enable(&r->napi);
	if (ret)
		dev_err(r->dev, "recovery failed: %d\n", ret);
	else
		rtr_wake_queues(r);
	rtnl_unlock();
}

static void rtr_link_timer(struct timer_list *t)
{
	struct rtr *r = timer_container_of(r, t, link_timer);
	bool pll = sfp_read(r, SFP_STATUS) & 1;
	unsigned int i;

	for (i = 0; i < N_PORTS; i++) {
		struct rtr_port *p = r->ports[i];
		bool up = p->up && pll &&
			  (sfp_read(r, SFP_PORT_STATUS(i)) & SFP_LINK_UP) == SFP_LINK_UP;

		if (up && !netif_carrier_ok(p->ndev)) {
			netif_carrier_on(p->ndev);
			netdev_info(p->ndev, "link up (10GBASE-R)\n");
		} else if (!up && netif_carrier_ok(p->ndev)) {
			netif_carrier_off(p->ndev);
			netdev_info(p->ndev, "link down\n");
		}
	}
	/* Safety net: kick NAPI if RX frames arrived without an interrupt edge. */
	if (r->dma_running && r->rx_cons != rtr_read(r, DMA_RX_PROD))
		napi_schedule(&r->napi);
	mod_timer(&r->link_timer, jiffies + msecs_to_jiffies(200));
}

/* ---------------------------------------------------------------- netdev */

static netdev_tx_t rtr_xmit(struct sk_buff *skb, struct net_device *ndev)
{
	struct rtr_port *p = netdev_priv(ndev);
	struct rtr *r = p->rtr;
	struct rtr_desc *desc;
	unsigned long flags;
	unsigned int slot, len;
	u8 *buf;

	if (skb->len > MAX_FRAME || !r->dma_running) {
		dev_kfree_skb_any(skb);
		ndev->stats.tx_dropped++;
		return NETDEV_TX_OK;
	}

	rtr_reclaim_tx(r);

	spin_lock_irqsave(&r->tx_lock, flags);
	if (r->tx_prod - r->tx_cons >= RING - 1) {
		rtr_stop_queues(r);
		spin_unlock_irqrestore(&r->tx_lock, flags);
		return NETDEV_TX_BUSY;
	}

	slot = r->tx_prod & (RING - 1);
	desc = &r->tx[slot];
	buf = r->tx_bufs + slot * SLOT;
	memset(buf, 0, HDR_LEN);
	put_unaligned_le32(HDR_OUT_PORT(p->index) | HDR_DIRECT_TX, buf);
	len = skb->len;
	skb_copy_bits(skb, 0, buf + HDR_LEN, len);
	if (len < MIN_FRAME) {
		memset(buf + HDR_LEN + len, 0, MIN_FRAME - len);
		len = MIN_FRAME;
	}
	dma_sync_single_for_device(r->dev, r->tx_bufs_dma + slot * SLOT,
				   HDR_LEN + len, DMA_TO_DEVICE);
	desc->length = HDR_LEN + len;
	desc->flags = DESC_OWN;
	if (publish_desc(r, desc, r->tx_dma, slot)) {
		ndev->stats.tx_errors++;
		spin_unlock_irqrestore(&r->tx_lock, flags);
		dev_kfree_skb_any(skb);
		return NETDEV_TX_OK;
	}
	r->tx_prod++;
	rtr_write(r, DMA_TX_PROD, r->tx_prod);
	if (r->tx_prod - r->tx_cons >= RING - 1)
		rtr_stop_queues(r);
	spin_unlock_irqrestore(&r->tx_lock, flags);

	dev_consume_skb_any(skb);
	return NETDEV_TX_OK;
}

static int rtr_open(struct net_device *ndev)
{
	struct rtr_port *p = netdev_priv(ndev);

	p->up = true;
	netif_carrier_off(ndev);
	rtr_update_modes(p->rtr);
	netif_start_queue(ndev);
	return 0;
}

static int rtr_stop(struct net_device *ndev)
{
	struct rtr_port *p = netdev_priv(ndev);

	netif_stop_queue(ndev);
	p->up = false;
	rtr_update_modes(p->rtr);
	netif_carrier_off(ndev);
	return 0;
}

static void rtr_set_rx_mode(struct net_device *ndev)
{
	struct rtr_port *p = netdev_priv(ndev);

	rtr_update_modes(p->rtr);
}

static int rtr_set_mac_address(struct net_device *ndev, void *addr)
{
	struct rtr_port *p = netdev_priv(ndev);
	int ret = eth_mac_addr(ndev, addr);

	if (!ret)
		rtr_update_modes(p->rtr);
	return ret;
}

static const struct net_device_ops rtr_netdev_ops = {
	.ndo_open		= rtr_open,
	.ndo_stop		= rtr_stop,
	.ndo_start_xmit		= rtr_xmit,
	.ndo_set_rx_mode	= rtr_set_rx_mode,
	.ndo_set_mac_address	= rtr_set_mac_address,
	.ndo_validate_addr	= eth_validate_addr,
};

/* ---------------------------------------------------------------- probe */

static void rtr_free_rings(struct rtr *r)
{
	struct device *dev = r->dev;

	if (r->rx_bufs_dma && !dma_mapping_error(dev, r->rx_bufs_dma))
		dma_unmap_single(dev, r->rx_bufs_dma, RING * SLOT, DMA_FROM_DEVICE);
	if (r->tx_bufs_dma && !dma_mapping_error(dev, r->tx_bufs_dma))
		dma_unmap_single(dev, r->tx_bufs_dma, RING * SLOT, DMA_TO_DEVICE);
	if (r->rx_dma && !dma_mapping_error(dev, r->rx_dma))
		dma_unmap_single(dev, r->rx_dma, RING * sizeof(*r->rx), DMA_BIDIRECTIONAL);
	if (r->tx_dma && !dma_mapping_error(dev, r->tx_dma))
		dma_unmap_single(dev, r->tx_dma, RING * sizeof(*r->tx), DMA_BIDIRECTIONAL);
	kfree(r->rx_bufs);
	kfree(r->tx_bufs);
	kfree(r->rx);
	kfree(r->tx);
}

static int rtr_alloc_rings(struct rtr *r)
{
	struct device *dev = r->dev;

	r->tx = kmalloc_array(RING, sizeof(*r->tx), GFP_KERNEL);
	r->rx = kmalloc_array(RING, sizeof(*r->rx), GFP_KERNEL);
	r->tx_bufs = kmalloc(RING * SLOT, GFP_KERNEL);
	r->rx_bufs = kmalloc(RING * SLOT, GFP_KERNEL);
	if (!r->tx || !r->rx || !r->tx_bufs || !r->rx_bufs)
		return -ENOMEM;
	r->tx_dma = dma_map_single(dev, r->tx, RING * sizeof(*r->tx), DMA_BIDIRECTIONAL);
	r->rx_dma = dma_map_single(dev, r->rx, RING * sizeof(*r->rx), DMA_BIDIRECTIONAL);
	r->tx_bufs_dma = dma_map_single(dev, r->tx_bufs, RING * SLOT, DMA_TO_DEVICE);
	r->rx_bufs_dma = dma_map_single(dev, r->rx_bufs, RING * SLOT, DMA_FROM_DEVICE);
	if (dma_mapping_error(dev, r->tx_dma) || dma_mapping_error(dev, r->rx_dma) ||
	    dma_mapping_error(dev, r->tx_bufs_dma) || dma_mapping_error(dev, r->rx_bufs_dma))
		return -ENOMEM;
	return 0;
}

static int rtr_add_port(struct rtr *r, unsigned int index)
{
	struct net_device *ndev;
	struct rtr_port *p;

	ndev = devm_alloc_etherdev(r->dev, sizeof(*p));
	if (!ndev)
		return -ENOMEM;
	SET_NETDEV_DEV(ndev, r->dev);
	snprintf(ndev->name, IFNAMSIZ, "xe-0_0_%u", index);
	p = netdev_priv(ndev);
	p->rtr = r;
	p->ndev = ndev;
	p->index = index;
	ndev->netdev_ops = &rtr_netdev_ops;
	ndev->min_mtu = ETH_MIN_MTU;
	/* Leave room for one 802.1Q tag on VLAN subinterfaces. */
	ndev->max_mtu = MAX_FRAME - ETH_HLEN - VLAN_HLEN;
	eth_hw_addr_set(ndev, r->station_mac);
	r->ports[index] = p;
	return 0;
}

static int rtr_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	unsigned int i;
	struct rtr *r;
	u32 status;
	int ret;

	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret)
		return ret;
	r = devm_kzalloc(dev, sizeof(*r), GFP_KERNEL);
	if (!r)
		return -ENOMEM;
	r->dev = dev;
	spin_lock_init(&r->tx_lock);
	spin_lock_init(&r->mode_lock);
	mutex_init(&r->cmd_lock);
	timer_setup(&r->link_timer, rtr_link_timer, 0);
	INIT_WORK(&r->recover_work, rtr_recover);

	r->regs = devm_platform_ioremap_resource_byname(pdev, "router");
	if (IS_ERR(r->regs))
		return PTR_ERR(r->regs);
	r->sfp = devm_platform_ioremap_resource_byname(pdev, "sfp");
	if (IS_ERR(r->sfp))
		return PTR_ERR(r->sfp);
	if (rtr_read(r, RTR_ID) != RTR_ID_VALUE || sfp_read(r, SFP_ID) != SFP_ID_VALUE)
		return -ENODEV;

	/* Table commands run in the engine clock domain: wait for the SFP PLL. */
	ret = readl_poll_timeout(r->sfp + SFP_STATUS, status, status & 1, 1000, 1000000);
	if (ret) {
		dev_err(dev, "SFP PLL not locked\n");
		return ret;
	}

	if (of_get_mac_address(dev->of_node, r->station_mac))
		eth_random_addr(r->station_mac);

	for (i = 0; i < N_PORTS; i++) {
		ret = rtr_add_port(r, i);
		if (ret)
			return ret;
	}

	/* Both ports drop everything until the tables are known to be empty. */
	rtr_update_modes(r);
	ret = rtr_tables_reset(r);
	if (ret) {
		dev_err(dev, "table reset failed: %d\n", ret);
		return ret;
	}

	ret = rtr_alloc_rings(r);
	if (ret)
		goto err_rings;

	r->napi_dev = alloc_netdev_dummy(0);
	if (!r->napi_dev) {
		ret = -ENOMEM;
		goto err_rings;
	}
	netif_napi_add(r->napi_dev, &r->napi, rtr_poll);

	r->irq = platform_get_irq(pdev, 0);
	if (r->irq < 0) {
		ret = r->irq;
		goto err_napi;
	}
	ret = devm_request_irq(dev, r->irq, rtr_irq, 0, "ae350-router", r);
	if (ret)
		goto err_napi;

	ret = rtr_dma_start(r);
	if (ret) {
		dev_err(dev, "RouterDMA start failed: %d\n", ret);
		goto err_napi;
	}
	r->dma_running = true;
	napi_enable(&r->napi);
	platform_set_drvdata(pdev, r);

	for (i = 0; i < N_PORTS; i++) {
		ret = register_netdev(r->ports[i]->ndev);
		if (ret) {
			while (i--)
				unregister_netdev(r->ports[i]->ndev);
			goto err_dma;
		}
	}
	mod_timer(&r->link_timer, jiffies + msecs_to_jiffies(200));

	dev_info(dev, "AE350 dual SFP+ router: xe-0_0_0/xe-0_0_1, irq %d, station MAC %pM\n",
		 r->irq, r->station_mac);
	return 0;

err_dma:
	napi_disable(&r->napi);
	r->dma_running = false;
	rtr_dma_stop(r);
	devm_free_irq(dev, r->irq, r);
err_napi:
	netif_napi_del(&r->napi);
	free_netdev(r->napi_dev);
err_rings:
	rtr_free_rings(r);
	return ret;
}

static void rtr_remove(struct platform_device *pdev)
{
	struct rtr *r = platform_get_drvdata(pdev);
	unsigned int i;

	for (i = 0; i < N_PORTS; i++)
		unregister_netdev(r->ports[i]->ndev);
	timer_delete_sync(&r->link_timer);
	rtr_update_modes(r);	/* both ports are down: DROP_ALL */
	cancel_work_sync(&r->recover_work);
	napi_disable(&r->napi);
	r->dma_running = false;
	rtr_dma_stop(r);
	devm_free_irq(r->dev, r->irq, r);
	netif_napi_del(&r->napi);
	free_netdev(r->napi_dev);
	rtr_free_rings(r);
}

static const struct of_device_id rtr_of_match[] = {
	{ .compatible = "riscv-mini,ae350-router" },
	{ }
};
MODULE_DEVICE_TABLE(of, rtr_of_match);

static struct platform_driver rtr_driver = {
	.probe		= rtr_probe,
	.remove		= rtr_remove,
	.driver		= {
		.name		= "ae350-router",
		.of_match_table	= rtr_of_match,
	},
};
module_platform_driver(rtr_driver);

MODULE_DESCRIPTION("riscv-mini AE350 dual SFP+ 10G router");
MODULE_LICENSE("GPL");
