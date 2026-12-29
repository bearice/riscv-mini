// SPDX-License-Identifier: GPL-2.0
/*
 * Dual SFP+ 10G hardware router for riscv-mini mega138k_ae350.
 *
 * Design: docs/platforms/mega138k_ae350/router-linux-control-plane.md.
 *
 * NIC (C1). Two netdevs, xe0 and xe1 (the onboard RGMII management port is
 * fxp0), share one RouterDMA: a TX and an RX descriptor ring in DDR (32-byte
 * descriptors, the EthernetDMA ABI) and one NAPI context. Every frame crossing
 * the ring carries a 16-byte router header: punted frames name their ingress
 * port, VIF, tunnel and punt reason; injected frames name their egress port
 * and bypass lookup and rewrite.
 *
 * Forwarding offload (C2-C4). The kernel is the only source of truth; the
 * hardware tables cache what of its FIB, neighbours and interfaces they can
 * express, and everything else is punted and forwarded in software.
 *  - VIF: every L3 netdev the hardware can represent (a port, an 802.1Q
 *    subinterface xe1.30, an IPIP/GRE/ip6tnl/ip6gre tunnel) gets one VIF
 *    entry. The set is reconciled against the netdevs on every netdev event.
 *  - Routes: FIB notifications are kept as records per (table, prefix). Each
 *    maps to a key of the hash LPM (riscv_mini_ae350_router_lpm.h); when
 *    several records map to one key (local/main table, IPv6 prefixes the LPM
 *    can only trap at /64, neighbour host routes) the key resolves by
 *    priority. Routes the hardware cannot forward point at the CPU trap.
 *  - Nexthops: one per (VIF, neighbour), shared and reference counted; valid
 *    while the neighbour is NUD_VALID. Resolved neighbours in a connected
 *    subnet also get host routes. A keepalive keeps in-use neighbours fresh,
 *    since hardware-forwarded traffic does not.
 *  - VRF: l3mdev tables map to hardware VRFs 1..15 (main/local = 0).
 *  - Tunnels: offloadable tunnels get a tunnel CAM entry, an encapsulation
 *    template, a tunnel VIF and a nexthop that is valid while the outer
 *    route resolves in hardware. The CAM cannot tell tunnels apart by local
 *    endpoint (nor IPv6 remotes beyond a fold): a tunnel that another up
 *    tunnel could receive packets for stays in software.
 *  - A route the LPM cannot hold puts its family in abort: the family is
 *    disabled (everything punts) until a reload through debugfs. A reload
 *    or a hardware recovery keeps the family aborted while a policy rule or
 *    a route in table default is still there.
 * Indexes the hardware may still reference (VIF, nexthop, template, tunnel)
 * are reused only after a drain fence.
 *
 * Locking: RTNL, then l3_lock (all L3 state), then cmd_lock (table command
 * interface). Netdev events run synchronously; FIB and neighbour events are
 * queued to an ordered workqueue that takes RTNL.
 */
#include <linux/bitops.h>
#include <linux/debugfs.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/etherdevice.h>
#include <linux/ethtool.h>
#include <linux/hashtable.h>
#include <linux/i2c.h>
#include <linux/if_vlan.h>
#include <linux/inetdevice.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/jhash.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/of.h>
#include <linux/of_net.h>
#include <linux/platform_device.h>
#include <linux/seq_file.h>
#include <linux/skbuff.h>
#include <linux/spinlock.h>
#include <linux/timer.h>
#include <linux/unaligned.h>
#include <linux/workqueue.h>
#include <net/addrconf.h>
#include <net/arp.h>
#include <net/fib_notifier.h>
#include <net/fib_rules.h>
#include <net/ip6_fib.h>
#include <net/ip.h>
#include <net/ip6_tunnel.h>
#include <net/ip_fib.h>
#include <net/ip_tunnels.h>
#include <net/ipv6.h>
#include <net/l3mdev.h>
#include <net/ndisc.h>
#include <net/neighbour.h>
#include <net/netevent.h>
#include <net/nexthop.h>

#include "riscv_mini_ae350_router_lpm.h"

/* Router core CSRs (gateware/.../router/router_top.py) */
#define RTR_ID			0x00
#define RTR_PORT_MODE		0x08	/* [2:0] port 0, [6:4] port 1, [8] ARP punt */
#define RTR_RX_OK(p)		(0x10 + 0x10 * (p))
#define RTR_RX_BUF_DROPS(p)	(0x14 + 0x10 * (p))
#define RTR_RX_ERR_DROPS(p)	(0x18 + 0x10 * (p))
#define RTR_POL_DROPS(p)	(0x1c + 0x10 * (p))
#define RTR_FENCE(p)		(0x30 + 4 * (p))	/* [15:0] enqueued, [31:16] retired */
#define RTR_TUN_CTRL		0x38	/* [1] l3tun_en, [2] encap_en, [24:16] recirc rate */
#define RTR_TUN_FENCE		0x3c
#define RTR_CMD_OP		0x40	/* [7:4] table, [0] write */
#define RTR_CMD_ADDR		0x44
#define RTR_CMD_DATA0		0x48
#define RTR_CMD_DATA1		0x4c
#define RTR_CMD_STATUS		0x50	/* [0] busy, [1] done, [15:8] status */
#define RTR_CMD_DATA2		0x58
#define RTR_CMD_DATA3		0x5c
#define RTR_TUN_FENCE2		0x60
#define RTR_TUN_Q_DROPS		0x64
#define RTR_TUN_INNER_DROPS	0x68
#define RTR_CMD_DATA4		0x6c

#define RTR_ID_VALUE		0xae350d02u	/* v2: jumbo frames */
#define CMD_BUSY		BIT(0)
#define CMD_DONE		BIT(1)

#define MODE_PUNT_ALL		1
#define MODE_DROP_ALL		3
#define MODE_L3_ROUTE		4

#define TUN_L3TUN_EN		BIT(1)
#define TUN_ENCAP_EN		BIT(2)

/* Table ids (router/layout.py) */
#define TABLE_VIF		1
#define TABLE_L3_V4		2
#define TABLE_L3_V6		3
#define TABLE_NEXTHOP		4
#define TABLE_MY_MAC		5
#define TABLE_TUN		7
#define TABLE_ENCAP		8

#define N_VIF			16
#define VIF_TRAP		15	/* CPU trap VIF (port 2) */
#define N_NEXTHOP		256
#define NH_TRAP			0	/* -> VIF_TRAP: every route through it punts */
#define NH_HOST_RESERVE		32	/* host routes leave this many for gateways */
#define N_TUN_CAM		8
#define N_TMPL			8
#define N_TUN_ID		16	/* tun_id 1..15; 0 = none */
#define N_HWVRF			16

#define PORT_CPU		2
#define PORT_RECIRC		3

#define TUN_KIND_IPIP		0
#define TUN_KIND_GRE		1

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

/* 16-byte RouterDMA header */
#define HDR_LEN			16
#define HDR_IN_PORT(w0)		((w0) & 3)
#define HDR_OUT_PORT(p)		((u32)(p) << 2)
#define HDR_DIRECT_TX		BIT(4)
#define HDR_PUNT_REASON(w0)	(((w0) >> 8) & 0xf)
#define HDR_TUN_ID(w1)		(((w1) >> 12) & 0xf)
#define N_PUNT_REASONS		16

#define N_PORTS			2
#define RING			64u
/*
 * Buffer capacity: a multiple of 32 bytes, at most RouterDMA.mtu (the header plus
 * the longest frame the router carries, 577 beats: a 9216-byte frame and a tag).
 */
#define SLOT			9248u
#define MAX_FRAME		(SLOT - HDR_LEN)	/* 9232, Ethernet header + payload, no FCS */
#define MIN_FRAME		60u
#define VIF_MAX_MTU		16383	/* 14-bit VIF MTU field */

#define KEEPALIVE_MS		5000

static unsigned int recirc_rate = 51;
module_param(recirc_rate, uint, 0444);
MODULE_PARM_DESC(recirc_rate, "Tunnel recirculation rate, 1/256 beat per cycle (256 = unlimited)");

static unsigned int v6_len_b = 64;
module_param(v6_len_b, uint, 0444);
MODULE_PARM_DESC(v6_len_b, "IPv6 LPM class B prefix length (default 64; /56 for /56 deployments)");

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
	bool force_punt;	/* an upper needs unicast for other MACs */
	bool l3_offload;	/* ethtool private flag */
	struct device_node *sfp_i2c;	/* module EEPROM bus, or NULL */
};

enum { FAM4, FAM6, N_FAM };

struct rtr_fam {
	struct lpm lpm;
	struct rtr *r;
	unsigned int table;
	bool aborted;
	char abort_reason[64];
};

enum vif_kind { VIF_PORT, VIF_VLAN, VIF_TUNNEL, VIF_UNDERLAY };

struct rtr_tun;

struct rtr_vif {
	struct list_head list;
	struct net_device *dev;		/* NULL for an underlay VIF */
	netdevice_tracker tracker;
	int ifindex;
	enum vif_kind kind;
	int idx;			/* table entry; vif_id = idx + 1 */
	u8 port;
	bool tagged;
	u16 vid;			/* VLAN id, or tun_id on port 3 */
	u8 vrf;
	bool l3_en;
	u16 mtu;
	u8 tmpl;
	struct rtr_tun *tun;		/* VIF_TUNNEL */
	unsigned int refs;		/* VIF_UNDERLAY: tunnels using it */
	bool seen;			/* reconcile scratch */
};

/* Adjacency: (output VIF, neighbour), or a tunnel's encapsulation nexthop. */
struct rtr_nh {
	struct list_head list;
	struct rtr_vif *vif;
	u8 fam;				/* AF_INET, AF_INET6; 0 = tunnel nexthop */
	u8 addr[16];
	int idx;			/* hardware entry, -1 when none */
	unsigned int refs;		/* routes (and the tunnel) using it */
	bool host;			/* host route wanted */
	bool host_hw;			/* host route installed */
	struct neighbour *n;		/* held */
	u8 mac[ETH_ALEN];
	bool valid;			/* neighbour NUD_VALID, or tunnel encap ok */
};

enum route_kind { RK_SKIP, RK_TRAP, RK_LOCAL, RK_DROP, RK_NH };

/* Effective kernel route of one (family, table, prefix, length). */
struct rtr_route {
	struct hlist_node id_node;
	struct hlist_node lk_node;
	struct list_head list;
	u8 fam;
	u8 plen;
	u8 type;			/* RTN_* */
	u32 tb;
	u8 pfx[16];
	bool multipath;
	bool special;			/* TOS / source-specific / v6 gateway: trap */
	int oif;
	u8 gw_fam;
	u8 gw[16];
	struct fib_info *fi;		/* held, for the offload flags */
	dscp_t dscp;
	struct fib6_info *f6i;		/* held */

	enum route_kind kind;
	struct rtr_nh *nh;		/* RK_NH */
	bool linked;			/* on its LPM key */
	u8 vrf;
	u8 prio;			/* 3 v6 trap, 2 local table, 1 other */
	struct lpm_addr lk_pfx;
	u8 lk_plen;
	bool fl_offload, fl_trap, fl_failed;
};

struct rtr_tun_desc {
	u8 kind;			/* TUN_KIND_* */
	bool v6;
	bool keyp;
	u32 key;			/* host order */
	u8 local[16], remote[16];
	u8 ttl;				/* outer TTL / hop limit on the wire */
	u8 tos;
	bool df;
	__be32 flowinfo;
	u8 uvrf;
	u8 vrf;
	u16 mtu;
	bool l3_en;
};

struct rtr_tun {
	struct rtr_tun_desc d;
	struct rtr_vif *vif;		/* tunnel VIF */
	struct rtr_vif *uvif;		/* underlay VIF (shared per underlay VRF) */
	struct rtr_nh *nh;		/* encapsulation nexthop */
	int tun_id, cam, tmpl;
	unsigned int lh;		/* template length */
	u8 hdr[64];
};

struct rtr_stats {
	u64 rx_tun;			/* decapsulated frames delivered to tunnels */
	u64 rx_tun_discards;		/* recirculated punts with no tunnel */
	u64 fence_timeouts;
	u64 hw_errors;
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

	/* ---- L3 offload state, under l3_lock ---- */
	struct mutex l3_lock;
	bool nic_only;		/* offload unavailable: ports punt everything */
	struct workqueue_struct *wq;
	struct delayed_work keepalive;
	bool l3_ready;
	struct rtr_fam fam[N_FAM];
	struct list_head vifs;
	struct rtr_vif *vif_at[N_VIF];
	struct list_head nhs;
	unsigned long nh_used[BITS_TO_LONGS(N_NEXTHOP)];
	unsigned int nh_free;
	DECLARE_HASHTABLE(rt_id, 10);
	DECLARE_HASHTABLE(rt_lk, 10);
	struct list_head routes;
	unsigned int n_routes;
	u16 len_cnt[N_FAM][129];	/* records per prefix length, all tables */
	u32 vrf_tb[N_HWVRF];
	unsigned int vrf_refs[N_HWVRF];
	struct rtr_tun *tuns[N_TUN_ID];
	struct net_device __rcu *tun_dev[N_TUN_ID];	/* RX dispatch */
	unsigned long tun_id_used, cam_used, tmpl_used;
	u32 tun_ctrl;
	/* indexes freed but maybe still referenced by frames in flight */
	unsigned long pend_vif, pend_tun_id, pend_cam, pend_tmpl;
	unsigned long pend_nh[BITS_TO_LONGS(N_NEXTHOP)];
	bool pending;
	/* tunnels kept in software as ambiguous, reported once (reconcile scratch) */
	int tun_note[N_TUN_ID];
	unsigned long tun_note_seen;
	struct rtr_stats stats;

	struct notifier_block netdev_nb;
	struct notifier_block fib_nb;
	struct notifier_block netevent_nb;
	bool netdev_nb_on, fib_nb_on, netevent_nb_on;
	struct dentry *debugfs;
};

static const struct lpm_params *rtr_lpm_params(int fam)
{
	return fam == FAM4 ? &lpm_params_v4 : &lpm_params_v6;
}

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

/* One table write from the L3 code; failures are counted, not fatal. */
static int rtr_tw(struct rtr *r, unsigned int table, u32 addr, const u32 d[5])
{
	int ret;

	mutex_lock(&r->cmd_lock);
	ret = rtr_table_write(r, table, addr, d);
	mutex_unlock(&r->cmd_lock);
	if (ret) {
		r->stats.hw_errors++;
		dev_err_ratelimited(r->dev, "table %u write %#x failed: %d\n", table, addr, ret);
	}
	return ret;
}

static int rtr_lpm_write(void *ctx, unsigned int sub, unsigned int addr, const u32 *d)
{
	struct rtr_fam *f = ctx;

	return rtr_tw(f->r, f->table, (sub << 12) | addr, d);
}

static int rtr_write_my_mac(struct rtr *r)
{
	u32 d[5] = { get_unaligned_le32(r->station_mac), get_unaligned_le16(r->station_mac + 4) };

	return rtr_tw(r, TABLE_MY_MAC, 0, d);
}

/*
 * Clear every forwarding table (block RAM keeps its contents across FPGA
 * resets) and install the station MAC. The LPM families end empty and
 * disabled, the tunnel engine off.
 */
static int rtr_tables_reset(struct rtr *r)
{
	const u32 zero[5] = { };
	unsigned int i;
	int ret = 0;

	rtr_write(r, RTR_TUN_CTRL, 0);
	mutex_lock(&r->cmd_lock);
	for (i = 0; !ret && i < N_VIF; i++)
		ret = rtr_table_write(r, TABLE_VIF, i, zero);
	for (i = 0; !ret && i < N_NEXTHOP; i++)
		ret = rtr_table_write(r, TABLE_NEXTHOP, i, zero);
	for (i = 0; !ret && i < N_TUN_CAM; i++)
		ret = rtr_table_write(r, TABLE_TUN, i, zero);
	for (i = 0; !ret && i < N_TMPL; i++)
		ret = rtr_table_write(r, TABLE_ENCAP, i * 8 + 7, zero);
	mutex_unlock(&r->cmd_lock);
	for (i = 0; !ret && i < N_FAM; i++)
		ret = lpm_reset(&r->fam[i].lpm);
	if (!ret)
		ret = rtr_write_my_mac(r);
	return ret;
}

/* ---------------------------------------------------------------- fence */

static bool rtr_fence_wait(struct rtr *r, unsigned int reg)
{
	u32 v = rtr_read(r, reg);
	u16 target = v & 0xffff;
	int ret;

	ret = readl_poll_timeout(r->regs + reg, v, (u16)((v >> 16) - target) < 0x8000, 5, 200000);
	if (ret)
		r->stats.fence_timeouts++;
	return !ret;
}

/*
 * Drain fence (tunnel plan Q5): both packet buffers, the tunnel queue, the
 * engine output, then the buffers again. A frame recirculates at most twice,
 * so the tunnel part runs twice. A stalled egress (link down) keeps a fence
 * open: give up after a timeout, those frames are not leaving anyway.
 */
static void rtr_fence(struct rtr *r)
{
	unsigned int round, p;

	for (round = 0; round < 2; round++) {
		for (p = 0; p < N_PORTS; p++)
			rtr_fence_wait(r, RTR_FENCE(p));
		rtr_fence_wait(r, RTR_TUN_FENCE);
		rtr_fence_wait(r, RTR_TUN_FENCE2);
	}
	for (p = 0; p < N_PORTS; p++)
		rtr_fence_wait(r, RTR_FENCE(p));
}

/* Release indexes freed since the last fence. */
static void rtr_release_pending(struct rtr *r)
{
	unsigned int i;

	if (!r->pending)
		return;
	rtr_fence(r);
	for (i = 0; i < N_NEXTHOP; i++)
		if (test_and_clear_bit(i, r->pend_nh)) {
			clear_bit(i, r->nh_used);
			r->nh_free++;
		}
	r->tun_id_used &= ~r->pend_tun_id;
	r->cam_used &= ~r->pend_cam;
	r->tmpl_used &= ~r->pend_tmpl;
	r->pend_tun_id = r->pend_cam = r->pend_tmpl = 0;
	for (i = 0; i < N_VIF; i++)
		if (r->pend_vif & BIT(i))
			r->vif_at[i] = NULL;
	r->pend_vif = 0;
	r->pending = false;
}

/* ---------------------------------------------------------------- port mode */

static unsigned int rtr_port_mode(struct rtr_port *p)
{
	struct net_device *ndev = p->ndev;

	if (!p->up)
		return MODE_DROP_ALL;
	/*
	 * L3_ROUTE drops unicast for any MAC but the shared station MAC, so a port
	 * that must receive other unicast (bridge/bond member, macvlan, extra
	 * unicast addresses, changed MAC) punts everything and works in software.
	 * Promiscuous mode alone (tcpdump) does not: it sees punted traffic only.
	 */
	if (p->rtr->nic_only || p->force_punt || !netdev_uc_empty(ndev) ||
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

/*
 * A frame punted from the recirculation port: the inner datagram of a
 * hardware-decapsulated tunnel packet behind a 14-byte Ethernet header the
 * engine synthesized (outer MACs, inner EtherType). It arrives on the tunnel
 * netdev the kernel would have decapsulated it to.
 */
static void rtr_rx_tunnel(struct rtr *r, const u8 *frame, u32 len, unsigned int tun_id)
{
	struct net_device *tdev;
	struct sk_buff *skb;

	rcu_read_lock();
	tdev = rcu_dereference(r->tun_dev[tun_id]);
	if (!tdev || len <= ETH_HLEN) {
		r->stats.rx_tun_discards++;
		goto out;
	}
	skb = napi_alloc_skb(&r->napi, len - ETH_HLEN);
	if (!skb) {
		tdev->stats.rx_dropped++;
		goto out;
	}
	skb_put_data(skb, frame + ETH_HLEN, len - ETH_HLEN);
	skb->protocol = get_unaligned((__be16 *)(frame + 12));
	skb->dev = tdev;
	skb->pkt_type = PACKET_HOST;
	skb_reset_mac_header(skb);
	skb_reset_network_header(skb);
	dev_sw_netstats_rx_add(tdev, skb->len);
	r->stats.rx_tun++;
	netif_receive_skb(skb);
out:
	rcu_read_unlock();
}

static void rtr_rx_one(struct rtr *r, unsigned int slot, u32 len)
{
	const u8 *buf = r->rx_bufs + slot * SLOT;
	u32 hdr = get_unaligned_le32(buf);
	unsigned int in_port = HDR_IN_PORT(hdr);
	struct net_device *ndev;
	struct sk_buff *skb;

	r->punts[HDR_PUNT_REASON(hdr)]++;
	len -= HDR_LEN;
	if (in_port == PORT_RECIRC) {
		rtr_rx_tunnel(r, buf + HDR_LEN, len, HDR_TUN_ID(get_unaligned_le32(buf + 4)));
		return;
	}
	if (in_port >= N_PORTS || !r->ports[in_port]->up) {
		r->rx_discards++;
		return;
	}
	ndev = r->ports[in_port]->ndev;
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
		u32 len, dflags, synced;

		if (r->rx_cons == prod)
			break;
		slot = r->rx_cons & (RING - 1);
		desc = &r->rx[slot];
		sync_desc_to_cpu(r, r->rx_dma, slot);
		dflags = READ_ONCE(desc->flags);
		len = READ_ONCE(desc->length);

		synced = 0;
		if ((dflags & (DESC_OWN | DESC_DONE | DESC_ERROR)) == DESC_DONE &&
		    len >= HDR_LEN + ETH_HLEN && len <= SLOT) {
			dma_sync_single_for_cpu(r->dev, r->rx_bufs_dma + slot * SLOT,
						len, DMA_FROM_DEVICE);
			synced = len;
			rtr_rx_one(r, slot, len);
		} else {
			r->rx_discards++;
		}

		desc->length = 0;
		desc->flags = DESC_OWN;
		/*
		 * Hand back only what the CPU read: it never writes these buffers, and the
		 * next frame's bytes are invalidated by the sync_for_cpu above, so a small
		 * frame does not pay a whole 9 KiB slot of cache maintenance.
		 */
		if (synced)
			dma_sync_single_for_device(r->dev, r->rx_bufs_dma + slot * SLOT,
						   synced, DMA_FROM_DEVICE);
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

/* ================================================================ L3 offload */

static inline bool rtr_is_port(struct rtr *r, const struct net_device *dev)
{
	return dev == r->ports[0]->ndev || dev == r->ports[1]->ndev;
}

static struct rtr_port *rtr_port_of(struct rtr *r, const struct net_device *dev)
{
	unsigned int i;

	for (i = 0; i < N_PORTS; i++)
		if (r->ports[i]->ndev == dev)
			return r->ports[i];
	return NULL;
}

static inline unsigned int fam_alen(int fam)
{
	return fam == FAM4 ? 4 : 16;
}

static inline unsigned int fam_bits(int fam)
{
	return fam == FAM4 ? 32 : 128;
}

static inline int fam_of_af(int af)
{
	return af == AF_INET ? FAM4 : FAM6;
}

static inline int af_of_fam(int fam)
{
	return fam == FAM4 ? AF_INET : AF_INET6;
}

/* Network-order address -> LPM key integer. */
static void rtr_lpm_addr(int fam, const u8 *a, struct lpm_addr *out)
{
	memset(out, 0, sizeof(*out));
	if (fam == FAM4) {
		out->w[0] = get_unaligned_be32(a);
	} else {
		out->w[3] = get_unaligned_be32(a);
		out->w[2] = get_unaligned_be32(a + 4);
		out->w[1] = get_unaligned_be32(a + 8);
		out->w[0] = get_unaligned_be32(a + 12);
	}
}

static void rtr_mask_addr(int fam, const u8 *a, unsigned int plen, u8 *out)
{
	unsigned int n = fam_alen(fam), i;

	for (i = 0; i < n; i++) {
		int bits = (int)plen - 8 * (int)i;

		out[i] = bits >= 8 ? a[i] : bits <= 0 ? 0 : a[i] & (0xff << (8 - bits));
	}
}

static bool rtr_covers(int fam, const u8 *pfx, unsigned int plen, const u8 *a)
{
	u8 m[16];

	rtr_mask_addr(fam, a, plen, m);
	return !memcmp(m, pfx, fam_alen(fam));
}

/* ---------------------------------------------------------------- VRF map */

static int rtr_tb_vrf(struct rtr *r, u32 tb)
{
	unsigned int i;

	if (tb == RT_TABLE_MAIN || tb == RT_TABLE_LOCAL)
		return 0;
	for (i = 1; i < N_HWVRF; i++)
		if (r->vrf_refs[i] && r->vrf_tb[i] == tb)
			return i;
	return -1;
}

/* Hardware VRF of a netdev: its l3mdev master's table. -1 when none is free. */
static int rtr_dev_vrf(struct rtr *r, struct net_device *dev, bool alloc)
{
	u32 tb = netif_is_l3_slave(dev) || netif_is_l3_master(dev) ? l3mdev_fib_table(dev) : 0;
	int v;
	unsigned int i;

	if (!tb || tb == RT_TABLE_MAIN)
		return 0;
	v = rtr_tb_vrf(r, tb);
	if (v >= 0 || !alloc)
		return v;
	for (i = 1; i < N_HWVRF; i++)
		if (!r->vrf_refs[i]) {
			r->vrf_tb[i] = tb;
			return i;
		}
	return -1;
}

static void rtr_vrf_routes_changed(struct rtr *r);

static void rtr_vrf_get(struct rtr *r, unsigned int vrf)
{
	if (vrf && !r->vrf_refs[vrf]++)
		rtr_vrf_routes_changed(r);	/* a table became mapped */
}

static void rtr_vrf_put(struct rtr *r, unsigned int vrf)
{
	if (vrf && !--r->vrf_refs[vrf])
		rtr_vrf_routes_changed(r);
}

/* ---------------------------------------------------------------- VIF */

static void rtr_vif_hw(struct rtr *r, int idx, const struct rtr_vif *v)
{
	u32 d[5] = { };

	if (v) {
		d[0] = 1 | ((v->port & 1) << 1) | ((u32)v->tagged << 2) | ((v->port >> 1) << 3) |
		       ((u32)(v->vid & 0xfff) << 4) | ((u32)(idx + 1) << 16) |
		       ((u32)v->vrf << 24) | ((u32)v->l3_en << 28);
		d[1] = min_t(u32, v->mtu, VIF_MAX_MTU) | ((u32)v->tmpl << 16);
	}
	rtr_tw(r, TABLE_VIF, idx, d);
}

static void rtr_trap_hw(struct rtr *r)
{
	/* VIF 15: port 2 (CPU), a VLAN key no frame carries; nexthop 0 -> it */
	u32 v[5] = { 1 | BIT(2) | BIT(3) | (0xfff << 4) | ((u32)(VIF_TRAP + 1) << 16),
		     VIF_MAX_MTU };
	u32 n[5] = { 0, (u32)get_unaligned_le16(r->station_mac) << 16,
		     get_unaligned_le32(r->station_mac + 2), 1 | (VIF_TRAP << 1) };

	rtr_tw(r, TABLE_VIF, VIF_TRAP, v);
	rtr_tw(r, TABLE_NEXTHOP, NH_TRAP, n);
	set_bit(NH_TRAP, r->nh_used);
}

static struct rtr_vif *rtr_vif_by_dev(struct rtr *r, const struct net_device *dev)
{
	struct rtr_vif *v;

	list_for_each_entry(v, &r->vifs, list)
		if (v->dev == dev)
			return v;
	return NULL;
}

static struct rtr_vif *rtr_vif_by_ifindex(struct rtr *r, int ifindex)
{
	struct rtr_vif *v;

	if (!ifindex)
		return NULL;
	list_for_each_entry(v, &r->vifs, list)
		if (v->dev && v->ifindex == ifindex)
			return v;
	return NULL;
}

static int rtr_vif_alloc_idx(struct rtr *r)
{
	unsigned int i;

	for (i = 0; i < VIF_TRAP; i++)
		if (!r->vif_at[i])
			return i;
	return -1;
}

static struct rtr_vif *rtr_vif_create(struct rtr *r, const struct rtr_vif *tmpl)
{
	struct rtr_vif *v;
	int idx = rtr_vif_alloc_idx(r);

	if (idx < 0) {
		dev_warn_ratelimited(r->dev, "VIF table full: %s stays in software\n",
				     tmpl->dev ? netdev_name(tmpl->dev) : "underlay");
		return NULL;
	}
	v = kzalloc(sizeof(*v), GFP_KERNEL);
	if (!v)
		return NULL;
	*v = *tmpl;
	INIT_LIST_HEAD(&v->list);
	v->idx = idx;
	v->seen = true;		/* created during a reconcile pass: wanted */
	if (v->dev)
		netdev_hold(v->dev, &v->tracker, GFP_KERNEL);
	r->vif_at[idx] = v;
	rtr_vrf_get(r, v->vrf);
	list_add_tail(&v->list, &r->vifs);
	rtr_vif_hw(r, idx, v);
	return v;
}

/* Unlink and invalidate a VIF; its index is reused after the next fence. */
static void rtr_vif_free(struct rtr *r, struct rtr_vif *v)
{
	list_del(&v->list);
	rtr_vif_hw(r, v->idx, NULL);
	r->pend_vif |= BIT(v->idx);
	r->pending = true;
	if (v->dev)
		netdev_put(v->dev, &v->tracker);
	rtr_vrf_put(r, v->vrf);
	kfree(v);
}

/* ---------------------------------------------------------------- nexthops */

static void rtr_nh_hw(struct rtr *r, struct rtr_nh *nh)
{
	const u8 *s = r->station_mac;
	u32 d[5];

	if (nh->idx < 0)
		return;
	d[0] = get_unaligned_le32(nh->mac);
	d[1] = get_unaligned_le16(nh->mac + 4) | ((u32)get_unaligned_le16(s) << 16);
	d[2] = get_unaligned_le32(s + 2);
	d[3] = (u32)nh->valid | ((u32)nh->vif->idx << 1);
	d[4] = 0;
	rtr_tw(r, TABLE_NEXTHOP, nh->idx, d);
}

static bool rtr_nh_alloc_idx(struct rtr *r, struct rtr_nh *nh, unsigned int reserve)
{
	unsigned int i;

	if (nh->idx >= 0)
		return true;
	if (r->nh_free <= reserve)
		return false;
	for (i = 1; i < N_NEXTHOP; i++)
		if (!test_bit(i, r->nh_used) && !test_bit(i, r->pend_nh)) {
			set_bit(i, r->nh_used);
			r->nh_free--;
			nh->idx = i;
			rtr_nh_hw(r, nh);
			return true;
		}
	return false;
}

static void rtr_nh_release_idx(struct rtr *r, struct rtr_nh *nh)
{
	if (nh->idx < 0)
		return;
	nh->valid = false;
	rtr_nh_hw(r, nh);
	set_bit(nh->idx, r->pend_nh);
	r->pending = true;
	nh->idx = -1;
}

static struct rtr_nh *rtr_nh_find(struct rtr *r, const struct rtr_vif *vif, int af, const u8 *addr)
{
	struct rtr_nh *nh;

	list_for_each_entry(nh, &r->nhs, list)
		if (nh->vif == vif && nh->fam == af &&
		    (!af || !memcmp(nh->addr, addr, af == AF_INET ? 4 : 16)))
			return nh;
	return NULL;
}

static void rtr_nh_read_neigh(struct rtr_nh *nh)
{
	struct neighbour *n = nh->n;

	if (!n) {
		nh->valid = false;
		return;
	}
	read_lock_bh(&n->lock);
	nh->valid = (n->nud_state & NUD_VALID) && !n->dead;
	memcpy(nh->mac, n->ha, ETH_ALEN);
	read_unlock_bh(&n->lock);
}

static struct rtr_nh *rtr_nh_create(struct rtr *r, struct rtr_vif *vif, int af, const u8 *addr)
{
	struct rtr_nh *nh = kzalloc(sizeof(*nh), GFP_KERNEL);

	if (!nh)
		return NULL;
	nh->vif = vif;
	nh->fam = af;
	nh->idx = -1;
	if (af) {
		memcpy(nh->addr, addr, af == AF_INET ? 4 : 16);
		nh->n = neigh_lookup(af == AF_INET ? &arp_tbl : &nd_tbl, addr, vif->dev);
		rtr_nh_read_neigh(nh);
	}
	list_add_tail(&nh->list, &r->nhs);
	return nh;
}

/* fe80::/10 is per link: never forwarded, and ambiguous across links in one VRF */
static bool rtr_nh_link_local(const struct rtr_nh *nh)
{
	return nh->fam == AF_INET6 && nh->addr[0] == 0xfe && (nh->addr[1] & 0xc0) == 0x80;
}

/* Free an adjacency nobody uses and the kernel no longer resolves. */
static void rtr_nh_maybe_free(struct rtr *r, struct rtr_nh *nh)
{
	if (nh->refs || nh->host_hw)
		return;
	rtr_nh_release_idx(r, nh);
	if (nh->fam && nh->n && !nh->n->dead && (nh->n->nud_state & NUD_VALID) && !nh->vif->tun &&
	    !rtr_nh_link_local(nh))
		return;		/* keep: a candidate host route */
	list_del(&nh->list);
	if (nh->n)
		neigh_release(nh->n);
	kfree(nh);
}

/* Reference the adjacency (vif, gateway) for a route; NULL: use the trap. */
static struct rtr_nh *rtr_nh_get(struct rtr *r, struct rtr_vif *vif, int af, const u8 *addr)
{
	struct rtr_nh *nh = rtr_nh_find(r, vif, af, addr);

	if (!nh)
		nh = rtr_nh_create(r, vif, af, addr);
	if (!nh)
		return NULL;
	if (!rtr_nh_alloc_idx(r, nh, 0)) {
		rtr_nh_maybe_free(r, nh);
		return NULL;
	}
	nh->refs++;
	return nh;
}

static void rtr_nh_put(struct rtr *r, struct rtr_nh *nh)
{
	if (!nh)
		return;
	nh->refs--;
	rtr_nh_maybe_free(r, nh);
}

/* ---------------------------------------------------------------- routes */

static u32 rtr_rt_id_hash(int fam, u32 tb, const u8 *pfx, unsigned int plen)
{
	return jhash(pfx, fam_alen(fam), (tb << 8) ^ (plen << 1) ^ fam);
}

static u32 rtr_rt_lk_hash(int fam, unsigned int vrf, const struct lpm_addr *pfx, unsigned int plen)
{
	return jhash2(pfx->w, 4, (vrf << 8) ^ (plen << 1) ^ fam);
}

static struct rtr_route *rtr_route_find(struct rtr *r, int fam, u32 tb, const u8 *pfx,
					unsigned int plen)
{
	struct rtr_route *rt;

	hash_for_each_possible(r->rt_id, rt, id_node, rtr_rt_id_hash(fam, tb, pfx, plen))
		if (rt->fam == fam && rt->tb == tb && rt->plen == plen &&
		    !memcmp(rt->pfx, pfx, fam_alen(fam)))
			return rt;
	return NULL;
}

/*
 * Longest route record covering `a` in hardware VRF `vrf`, as the kernel
 * would look it up with the default rules: for VRF 0 the local table first,
 * then main.
 */
static struct rtr_route *rtr_route_longest(struct rtr *r, int fam, unsigned int vrf, const u8 *a)
{
	u32 tbs[2];
	unsigned int n = 0, t;
	int len;

	if (vrf) {
		tbs[n++] = r->vrf_tb[vrf];
	} else {
		tbs[n++] = RT_TABLE_LOCAL;
		tbs[n++] = RT_TABLE_MAIN;
	}
	for (t = 0; t < n; t++)
		for (len = fam_bits(fam); len >= 0; len--) {
			struct rtr_route *rt;
			u8 m[16];

			if (!r->len_cnt[fam][len])
				continue;
			rtr_mask_addr(fam, a, len, m);
			rt = rtr_route_find(r, fam, tbs[t], m, len);
			if (rt)
				return rt;
		}
	return NULL;
}

/* A route the LPM cannot hold at its own length: an IPv6 /65..123. */
static bool rtr_route_long_trap(struct rtr *r, const struct rtr_route *rt)
{
	const struct lpm *l = &r->fam[rt->fam].lpm;

	return rt->fam == FAM6 && rt->plen > l->p->tcam_bits && lpm_hash_class(l, rt->plen) < 0;
}

struct rtr_lval {
	bool present;
	u8 act, nh;
	bool soft;
	struct rtr_route *winner;
	struct rtr_nh *host;
};

static void rtr_route_value(const struct rtr_route *rt, struct rtr_lval *v)
{
	v->present = true;
	v->soft = false;
	v->nh = NH_TRAP;
	v->act = LPM_ACT_FWD;
	if (rt->prio == 3)
		return;
	switch (rt->kind) {
	case RK_LOCAL:
		v->act = LPM_ACT_LOCAL;
		break;
	case RK_DROP:
		v->act = LPM_ACT_DROP;
		break;
	case RK_NH:
		if (rt->nh && rt->nh->idx > 0)
			v->nh = rt->nh->idx;
		break;
	default:
		break;
	}
}

static void rtr_lkey_resolve(struct rtr *r, int fam, unsigned int vrf,
			     const struct lpm_addr *pfx, unsigned int plen, struct rtr_lval *v)
{
	struct rtr_route *rt, *best = NULL;
	struct rtr_nh *nh;

	memset(v, 0, sizeof(*v));
	hash_for_each_possible(r->rt_lk, rt, lk_node, rtr_rt_lk_hash(fam, vrf, pfx, plen))
		if (rt->fam == fam && rt->vrf == vrf && rt->lk_plen == plen &&
		    lpm_addr_eq(&rt->lk_pfx, pfx) && (!best || rt->prio > best->prio))
			best = rt;
	if (best) {
		rtr_route_value(best, v);
		v->winner = best;
		return;
	}
	if (plen != fam_bits(fam))
		return;
	list_for_each_entry(nh, &r->nhs, list) {
		struct lpm_addr a;

		if (!nh->host || nh->fam != af_of_fam(fam) || nh->vif->vrf != vrf || nh->idx < 0)
			continue;
		rtr_lpm_addr(fam, nh->addr, &a);
		if (lpm_addr_eq(&a, pfx)) {
			v->present = true;
			v->soft = true;
			v->act = LPM_ACT_FWD;
			v->nh = nh->idx;
			v->host = nh;
			return;
		}
	}
}

static void rtr_route_flags(struct rtr *r, struct rtr_route *rt, bool offload, bool trap,
			    bool failed)
{
	if (rt->fl_offload == offload && rt->fl_trap == trap && rt->fl_failed == failed)
		return;
	rt->fl_offload = offload;
	rt->fl_trap = trap;
	rt->fl_failed = failed;
	if (rt->fam == FAM4 && rt->fi) {
		struct fib_rt_info fri = {
			.fi = rt->fi,
			.tb_id = rt->tb,
			.dst = get_unaligned((__be32 *)rt->pfx),
			.dst_len = rt->plen,
			.dscp = rt->dscp,
			.type = rt->type,
			.offload = offload,
			.trap = trap,
			.offload_failed = failed,
		};

		fib_alias_hw_flags_set(&init_net, &fri);
	} else if (rt->fam == FAM6 && rt->f6i) {
		fib6_info_hw_flags_set(&init_net, rt->f6i, offload, trap, failed);
	}
}

static void rtr_fam_abort(struct rtr *r, int fam, const char *why);

/* Bring LPM key (fam, vrf, pfx, plen) to what the records resolve to. */
static void rtr_lkey_sync(struct rtr *r, int fam, unsigned int vrf,
			  const struct lpm_addr *pfx, unsigned int plen)
{
	struct rtr_fam *f = &r->fam[fam];
	struct lpm *l = &f->lpm;
	struct rtr_lval want;
	struct rtr_route *rt;
	bool installed = false;
	int ri, ret = 0;

	rtr_lkey_resolve(r, fam, vrf, pfx, plen, &want);
	if (!f->aborted) {
		ri = lpm_route_find(l, vrf, pfx, plen);
		if (!want.present) {
			if (ri >= 0)
				ret = lpm_del(l, vrf, pfx, plen);
		} else if (ri < 0) {
			ret = lpm_add(l, vrf, pfx, plen, want.act, want.nh, want.soft);
			if (ret == -ENOSPC && want.soft)
				ret = 0;	/* host route not installed: the subnet trap covers it */
		} else {
			if (l->routes[ri].soft != want.soft) {
				/* a real route took over a host route's key, or back */
				ret = lpm_del(l, vrf, pfx, plen);
				if (!ret)
					ret = lpm_add(l, vrf, pfx, plen, want.act, want.nh, want.soft);
				if (ret == -ENOSPC && want.soft)
					ret = 0;
			} else {
				ret = lpm_change(l, vrf, pfx, plen, want.act, want.nh);
			}
		}
		if (ret == -E2BIG || ret == -ENOSPC) {
			rtr_fam_abort(r, fam, "LPM full");
			return;
		} else if (ret) {
			rtr_fam_abort(r, fam, "LPM update failed");
			return;
		}
		installed = want.present && lpm_route_find(l, vrf, pfx, plen) >= 0;
	}

	if (want.host)
		want.host->host_hw = installed;
	hash_for_each_possible(r->rt_lk, rt, lk_node, rtr_rt_lk_hash(fam, vrf, pfx, plen)) {
		bool win, trap;

		if (rt->fam != fam || rt->vrf != vrf || rt->lk_plen != plen || !lpm_addr_eq(&rt->lk_pfx, pfx))
			continue;
		win = installed && want.winner &&
		      (rt == want.winner || (rt->prio == 3 && want.winner->prio == 3));
		trap = want.act == LPM_ACT_LOCAL || (want.act == LPM_ACT_FWD && want.nh == NH_TRAP);
		rtr_route_flags(r, rt, win && !trap, win && trap, f->aborted);
	}
}

static void rtr_route_unlink(struct rtr *r, struct rtr_route *rt)
{
	if (!rt->linked)
		return;
	hash_del(&rt->lk_node);
	rt->linked = false;
	rtr_lkey_sync(r, rt->fam, rt->vrf, &rt->lk_pfx, rt->lk_plen);
	rtr_route_flags(r, rt, false, false, r->fam[rt->fam].aborted);
}

static bool rtr_addr_loopback(int fam, const u8 *a)
{
	if (fam == FAM4)
		return a[0] == 127;
	return ipv6_addr_loopback((const struct in6_addr *)a);
}

/*
 * Recompute what a record installs (kind, nexthop, LPM key) from the current
 * VIFs and VRF map, and apply it. A new nexthop is referenced before the key
 * changes, the old one released after.
 */
static void rtr_route_resolve(struct rtr *r, struct rtr_route *rt)
{
	struct rtr_nh *old_nh = rt->nh, *nh = NULL;
	enum route_kind kind;
	int vrf = rtr_tb_vrf(r, rt->tb);
	struct lpm_addr pfx;
	unsigned int plen = rt->plen;
	u8 prio;
	bool link;

	switch (rt->type) {
	case RTN_LOCAL:
		kind = rtr_addr_loopback(rt->fam, rt->pfx) ? RK_SKIP : RK_LOCAL;
		break;
	case RTN_BLACKHOLE:
		kind = RK_DROP;
		break;
	case RTN_BROADCAST:
	case RTN_MULTICAST:
	case RTN_ANYCAST:
		kind = RK_SKIP;
		break;
	case RTN_UNICAST: {
		struct rtr_vif *vif = rt->multipath || rt->special ? NULL :
				      rtr_vif_by_ifindex(r, rt->oif);

		kind = RK_TRAP;
		if (vif && vif->kind == VIF_TUNNEL && vif->tun && vif->tun->nh) {
			nh = vif->tun->nh;
			nh->refs++;
			kind = RK_NH;
		} else if (vif && rt->gw_fam == af_of_fam(rt->fam) &&
			   (vif->kind == VIF_PORT || vif->kind == VIF_VLAN)) {
			nh = rtr_nh_get(r, vif, rt->gw_fam, rt->gw);
			if (nh)
				kind = RK_NH;
		}
		break;
	}
	default:
		kind = RK_TRAP;		/* unreachable, prohibit, throw, ...: the kernel answers */
		break;
	}

	rtr_lpm_addr(rt->fam, rt->pfx, &pfx);
	prio = rt->tb == RT_TABLE_LOCAL ? 2 : 1;
	if (kind != RK_SKIP && rtr_route_long_trap(r, rt)) {
		const struct lpm *l = &r->fam[FAM6].lpm;
		struct lpm_addr m;

		plen = l->len_b;
		lpm_mask(l, plen, &m);
		lpm_and(&pfx, &m);
		prio = 3;
	}
	link = kind != RK_SKIP && vrf >= 0;

	if (rt->linked && (!link || rt->vrf != vrf || rt->lk_plen != plen ||
			   !lpm_addr_eq(&rt->lk_pfx, &pfx)))
		rtr_route_unlink(r, rt);
	rt->kind = kind;
	rt->nh = nh;
	rt->prio = prio;
	if (link) {
		if (!rt->linked) {
			rt->vrf = vrf;
			rt->lk_pfx = pfx;
			rt->lk_plen = plen;
			hash_add(r->rt_lk, &rt->lk_node, rtr_rt_lk_hash(rt->fam, vrf, &pfx, plen));
			rt->linked = true;
		}
		rtr_lkey_sync(r, rt->fam, rt->vrf, &rt->lk_pfx, rt->lk_plen);
	}
	rtr_nh_put(r, old_nh);
}

static void rtr_host_update(struct rtr *r, struct rtr_nh *nh);

/* Neighbours whose host-route eligibility a change of (vrf, pfx/plen) may flip. */
static void rtr_hosts_under(struct rtr *r, int fam, int vrf, const u8 *pfx, unsigned int plen)
{
	struct rtr_nh *nh, *tmp;

	list_for_each_entry_safe(nh, tmp, &r->nhs, list)
		if (nh->fam == af_of_fam(fam) && (vrf < 0 || nh->vif->vrf == vrf) &&
		    rtr_covers(fam, pfx, plen, nh->addr))
			rtr_host_update(r, nh);
}

static void rtr_tuns_refresh(struct rtr *r);

static void rtr_route_free(struct rtr *r, struct rtr_route *rt)
{
	rtr_route_unlink(r, rt);
	rtr_nh_put(r, rt->nh);
	rt->nh = NULL;
	hash_del(&rt->id_node);
	list_del(&rt->list);
	r->len_cnt[rt->fam][rt->plen]--;
	r->n_routes--;
	if (rt->fi)
		fib_info_put(rt->fi);
	if (rt->f6i)
		fib6_info_release(rt->f6i);
	kfree(rt);
}

/* Re-resolve every record (VIFs or the VRF map changed). */
static void rtr_routes_refresh(struct rtr *r)
{
	struct rtr_route *rt;
	struct rtr_nh *nh, *tmp;

	list_for_each_entry(rt, &r->routes, list)
		rtr_route_resolve(r, rt);
	list_for_each_entry_safe(nh, tmp, &r->nhs, list)
		if (nh->fam)
			rtr_host_update(r, nh);
	rtr_tuns_refresh(r);
}

static void rtr_vrf_routes_changed(struct rtr *r)
{
	/* deferred: called while a VIF is half set up; the reconcile refreshes */
	r->pending = true;
}

/* ---------------------------------------------------------------- host routes */

static bool rtr_host_eligible(struct rtr *r, struct rtr_nh *nh)
{
	int fam = fam_of_af(nh->fam);
	struct rtr_route *best;

	if (!nh->valid || !nh->vif->dev || (nh->vif->kind != VIF_PORT && nh->vif->kind != VIF_VLAN) ||
	    rtr_nh_link_local(nh))
		return false;
	if (r->fam[fam].aborted)
		return false;
	best = rtr_route_longest(r, fam, nh->vif->vrf, nh->addr);
	/* only inside a connected subnet on this interface that nothing longer splits */
	return best && best->type == RTN_UNICAST && !best->gw_fam && !best->multipath &&
	       !best->special && best->oif == nh->vif->ifindex && best->plen < fam_bits(fam);
}

static void rtr_host_update(struct rtr *r, struct rtr_nh *nh)
{
	int fam = fam_of_af(nh->fam);
	bool want = rtr_host_eligible(r, nh);
	struct lpm_addr a;

	if (want && !nh->host && !rtr_nh_alloc_idx(r, nh, NH_HOST_RESERVE))
		want = false;
	if (want == nh->host && want == nh->host_hw) {
		rtr_nh_maybe_free(r, nh);
		return;
	}
	nh->host = want;
	rtr_lpm_addr(fam, nh->addr, &a);
	rtr_lkey_sync(r, fam, nh->vif->vrf, &a, fam_bits(fam));
	if (!nh->host)
		nh->host_hw = false;
	rtr_nh_maybe_free(r, nh);
}

/* ---------------------------------------------------------------- abort */

static void rtr_fam_abort(struct rtr *r, int fam, const char *why)
{
	struct rtr_fam *f = &r->fam[fam];
	struct rtr_route *rt;
	struct rtr_nh *nh;

	if (f->aborted)
		return;
	f->aborted = true;
	strscpy(f->abort_reason, why, sizeof(f->abort_reason));
	dev_err(r->dev, "IPv%c forwarding offload aborted (%s): all IPv%c traffic is forwarded in software; write 'reload' to debugfs ae350-router/control to retry\n",
		fam == FAM4 ? '4' : '6', why, fam == FAM4 ? '4' : '6');
	lpm_reset(&f->lpm);	/* empty and disabled: every lookup punts */
	list_for_each_entry(nh, &r->nhs, list)
		if (nh->fam == af_of_fam(fam)) {
			nh->host = false;
			nh->host_hw = false;
		}
	list_for_each_entry(rt, &r->routes, list)
		if (rt->fam == fam)
			rtr_route_flags(r, rt, false, false, true);
}

/*
 * What hardware lookup cannot follow and no event will report again: a
 * policy rule (other than the defaults and the l3mdev rule) or a route in
 * table default. NULL when the family may be offloaded.
 */
static const char *rtr_fam_blocker(struct rtr *r, int fam)
{
	struct fib_rules_ops *ops = NULL;
	struct rtr_route *rt;
	struct fib_rule *rule;
	const char *why = NULL;

	ASSERT_RTNL();
#ifdef CONFIG_IP_MULTIPLE_TABLES
	if (fam == FAM4)
		ops = init_net.ipv4.rules_ops;
#endif
#ifdef CONFIG_IPV6_MULTIPLE_TABLES
	if (fam == FAM6)
		ops = init_net.ipv6.fib6_rules_ops;
#endif
	if (ops) {
		rcu_read_lock();
		list_for_each_entry_rcu(rule, &ops->rules_list, list)
			if (!rule->l3mdev &&
			    !(fam == FAM4 ? fib4_rule_default(rule) : fib6_rule_default(rule))) {
				why = "policy routing rule";
				break;
			}
		rcu_read_unlock();
	}
	if (why)
		return why;
	list_for_each_entry(rt, &r->routes, list)
		if (rt->fam == fam && rt->tb == RT_TABLE_DEFAULT)
			return "route in table default";
	return NULL;
}

/* Rewrite a family from the records: after a reload or a hardware reset. */
static void rtr_fam_reload(struct rtr *r, int fam)
{
	struct rtr_fam *f = &r->fam[fam];
	const char *why = rtr_fam_blocker(r, fam);
	struct rtr_route *rt;
	struct rtr_nh *nh, *tmp;

	f->aborted = false;
	if (why) {
		/* still there: abort again, which also empties a reset LPM */
		rtr_fam_abort(r, fam, why);
		return;
	}
	f->abort_reason[0] = 0;
	if (lpm_reset(&f->lpm) || lpm_write_config(&f->lpm, true)) {
		rtr_fam_abort(r, fam, "hardware");
		return;
	}
	list_for_each_entry(nh, &r->nhs, list)
		if (nh->fam == af_of_fam(fam))
			nh->host = nh->host_hw = false;
	/* real routes first, host routes take what is left */
	list_for_each_entry(rt, &r->routes, list)
		if (rt->fam == fam && rt->linked && !f->aborted)
			rtr_lkey_sync(r, fam, rt->vrf, &rt->lk_pfx, rt->lk_plen);
	list_for_each_entry_safe(nh, tmp, &r->nhs, list)
		if (nh->fam == af_of_fam(fam) && !f->aborted)
			rtr_host_update(r, nh);
}

/* ---------------------------------------------------------------- tunnels */

static u16 rtr_csum16(const u8 *p, unsigned int n)
{
	u32 s = 0;
	unsigned int i;

	for (i = 0; i + 1 < n; i += 2)
		s += (p[i] << 8) | p[i + 1];
	while (s >> 16)
		s = (s & 0xffff) + (s >> 16);
	return ~s & 0xffff;
}

/* Template header: outer Ethernet + IPv4/IPv6 + GRE (tunnel.py, tunnel_pkts.template). */
static void rtr_tun_build(struct rtr *r, struct rtr_tun *t)
{
	u8 *h = t->hdr;
	unsigned int n = 0;

	memset(h, 0, sizeof(t->hdr));
	memcpy(h, r->station_mac, ETH_ALEN);
	memcpy(h + 6, r->station_mac, ETH_ALEN);
	put_unaligned_be16(t->d.v6 ? ETH_P_IPV6 : ETH_P_IP, h + 12);
	n = 14;
	if (t->d.v6) {
		put_unaligned_be32(0x60000000 | (be32_to_cpu(t->d.flowinfo) & 0x0fffffff), h + n);
		/* payload length filled per packet */
		h[n + 6] = t->d.kind == TUN_KIND_GRE ? IPPROTO_GRE : 0;
		h[n + 7] = t->d.ttl + 1;	/* the egress rewriter decrements it once */
		memcpy(h + n + 8, t->d.local, 16);
		memcpy(h + n + 24, t->d.remote, 16);
		n += 40;
	} else {
		h[n] = 0x45;
		h[n + 1] = t->d.tos;
		put_unaligned_be16(t->d.df ? IP_DF : 0, h + n + 6);
		h[n + 8] = t->d.ttl + 1;
		h[n + 9] = t->d.kind == TUN_KIND_GRE ? IPPROTO_GRE : 0;
		memcpy(h + n + 12, t->d.local, 4);
		memcpy(h + n + 16, t->d.remote, 4);
		put_unaligned_be16(rtr_csum16(h + n, 20), h + n + 10);
		n += 20;
	}
	if (t->d.kind == TUN_KIND_GRE) {
		put_unaligned_be16(t->d.keyp ? 0x2000 : 0, h + n);
		n += 4;
		if (t->d.keyp) {
			put_unaligned_be32(t->d.key, h + n);
			n += 4;
		}
	}
	t->lh = n;
}

static void rtr_tun_hw_tmpl(struct rtr *r, struct rtr_tun *t, bool valid)
{
	u32 d[5] = { };
	unsigned int w, i;

	if (valid) {
		for (w = 0; w < 4; w++) {
			for (i = 0; i < 4; i++)
				d[i] = get_unaligned_le32(t->hdr + 16 * w + 4 * i);
			d[4] = 0;
			rtr_tw(r, TABLE_ENCAP, t->tmpl * 8 + w, d);
		}
		memset(d, 0, sizeof(d));
		d[0] = 1 | (t->d.kind << 1) | ((u32)t->d.v6 << 3) | ((u32)t->uvif->vid << 4) |
		       (t->lh << 8) | ((u32)(t->d.v6 ? 0 : get_unaligned_be16(t->hdr + 24)) << 16);
	}
	rtr_tw(r, TABLE_ENCAP, t->tmpl * 8 + 7, d);
}

static u32 rtr_fold(const u8 *a, bool v6)
{
	if (!v6)
		return get_unaligned_be32(a);
	return get_unaligned_be32(a) ^ get_unaligned_be32(a + 4) ^
	       get_unaligned_be32(a + 8) ^ get_unaligned_be32(a + 12);
}

static void rtr_tun_hw_cam(struct rtr *r, struct rtr_tun *t, bool valid)
{
	u32 d[5] = { };

	if (valid) {
		d[0] = 1 | (t->d.kind << 1) | ((u32)t->d.v6 << 2) | ((u32)t->d.keyp << 3) |
		       ((u32)t->d.uvrf << 4) | ((u32)t->tun_id << 8);
		d[1] = t->d.keyp ? t->d.key : 0;
		d[2] = rtr_fold(t->d.remote, t->d.v6);
	}
	rtr_tw(r, TABLE_TUN, t->cam, d);
}

static void rtr_tun_ctrl(struct rtr *r)
{
	bool any = false;
	unsigned int i;
	u32 v;

	for (i = 0; i < N_TUN_ID; i++)
		any |= r->tuns[i] != NULL;
	v = (any ? TUN_L3TUN_EN | TUN_ENCAP_EN : 0) | (min(recirc_rate, 256u) << 16);
	if (v != r->tun_ctrl) {
		r->tun_ctrl = v;
		rtr_write(r, RTR_TUN_CTRL, v);
	}
}

/*
 * Read an offloadable tunnel's parameters, or return false (the tunnel then
 * works in software: outer packets punt, routes through it trap).
 */
static bool rtr_tun_desc(struct rtr *r, struct net_device *dev, struct rtr_tun_desc *d)
{
	const char *kind = dev->rtnl_link_ops ? dev->rtnl_link_ops->kind : NULL;
	int link, vrf;

	memset(d, 0, sizeof(*d));
	if (!kind || !netif_running(dev) || dev_net(dev) != &init_net)
		return false;
	if (!strcmp(kind, "ipip") || !strcmp(kind, "gre")) {
		struct ip_tunnel *t = netdev_priv(dev);
		const struct ip_tunnel_parm_kern *p = &t->parms;

		if (t->collect_md || !p->iph.saddr || !p->iph.daddr || !p->iph.ttl ||
		    (p->iph.tos & 1) || p->iph.ttl == 255)
			return false;
		d->kind = kind[0] == 'g' ? TUN_KIND_GRE : TUN_KIND_IPIP;
		if (d->kind == TUN_KIND_GRE) {
			if (test_bit(IP_TUNNEL_CSUM_BIT, p->o_flags) || test_bit(IP_TUNNEL_SEQ_BIT, p->o_flags) ||
			    test_bit(IP_TUNNEL_CSUM_BIT, p->i_flags) || test_bit(IP_TUNNEL_SEQ_BIT, p->i_flags))
				return false;
			d->keyp = test_bit(IP_TUNNEL_KEY_BIT, p->o_flags);
			if (d->keyp != test_bit(IP_TUNNEL_KEY_BIT, p->i_flags) ||
			    (d->keyp && p->i_key != p->o_key))
				return false;
			d->key = be32_to_cpu(p->o_key);
		}
		memcpy(d->local, &p->iph.saddr, 4);
		memcpy(d->remote, &p->iph.daddr, 4);
		d->ttl = p->iph.ttl;
		d->tos = p->iph.tos;
		d->df = p->iph.frag_off & htons(IP_DF);
		link = p->link;
	} else if (!strcmp(kind, "ip6tnl") || !strcmp(kind, "ip6gre")) {
		struct ip6_tnl *t = netdev_priv(dev);
		const struct __ip6_tnl_parm *p = &t->parms;

		if (p->collect_md || ipv6_addr_any(&p->laddr) || ipv6_addr_any(&p->raddr) ||
		    !p->hop_limit || p->hop_limit == 255 || !(p->flags & IP6_TNL_F_IGN_ENCAP_LIMIT) ||
		    (p->flags & (IP6_TNL_F_USE_ORIG_TCLASS | IP6_TNL_F_USE_ORIG_FLOWLABEL)))
			return false;
		d->v6 = true;
		d->kind = kind[3] == 'g' ? TUN_KIND_GRE : TUN_KIND_IPIP;
		if (d->kind == TUN_KIND_GRE) {
			if (test_bit(IP_TUNNEL_CSUM_BIT, p->o_flags) || test_bit(IP_TUNNEL_SEQ_BIT, p->o_flags) ||
			    test_bit(IP_TUNNEL_CSUM_BIT, p->i_flags) || test_bit(IP_TUNNEL_SEQ_BIT, p->i_flags))
				return false;
			d->keyp = test_bit(IP_TUNNEL_KEY_BIT, p->o_flags);
			if (d->keyp != test_bit(IP_TUNNEL_KEY_BIT, p->i_flags) ||
			    (d->keyp && p->i_key != p->o_key))
				return false;
			d->key = be32_to_cpu(p->o_key);
		}
		memcpy(d->local, &p->laddr, 16);
		memcpy(d->remote, &p->raddr, 16);
		d->ttl = p->hop_limit;
		d->flowinfo = p->flowinfo;
		link = p->link;
	} else {
		return false;
	}
	if (link) {
		struct net_device *ldev = __dev_get_by_index(&init_net, link);

		vrf = ldev ? rtr_dev_vrf(r, ldev, false) : -1;
	} else {
		vrf = 0;
	}
	if (vrf < 0)
		return false;
	d->uvrf = vrf;
	vrf = rtr_dev_vrf(r, dev, true);
	if (vrf < 0)
		return false;
	d->vrf = vrf;
	d->mtu = min_t(unsigned int, dev->mtu, VIF_MAX_MTU);
	return true;
}

static struct rtr_vif *rtr_uvif_get(struct rtr *r, unsigned int uvrf)
{
	struct rtr_vif *v, tmpl = { };
	unsigned int id;

	list_for_each_entry(v, &r->vifs, list)
		if (v->kind == VIF_UNDERLAY && v->vrf == uvrf) {
			v->refs++;
			return v;
		}
	for (id = 1; id < N_TUN_ID; id++)
		if (!(r->tun_id_used & BIT(id)) && !(r->pend_tun_id & BIT(id)))
			break;
	if (id == N_TUN_ID)
		return NULL;
	tmpl.kind = VIF_UNDERLAY;
	tmpl.port = PORT_RECIRC;
	tmpl.tagged = true;
	tmpl.vid = id;
	tmpl.vrf = uvrf;
	tmpl.l3_en = true;
	tmpl.mtu = VIF_MAX_MTU;
	v = rtr_vif_create(r, &tmpl);
	if (!v)
		return NULL;
	r->tun_id_used |= BIT(id);
	v->refs = 1;
	return v;
}

static void rtr_uvif_put(struct rtr *r, struct rtr_vif *v)
{
	if (!v || --v->refs)
		return;
	r->pend_tun_id |= BIT(v->vid);
	rtr_vif_free(r, v);
}

/* Prerequisites of hardware encapsulation (design section 6). */
static bool rtr_tun_encap_ok(struct rtr *r, struct rtr_tun *t)
{
	int fam = t->d.v6 ? FAM6 : FAM4;
	struct lpm *l = &r->fam[fam].lpm;
	struct lpm_addr a;
	struct rtr_nh *nh;
	int ri;

	if (r->fam[fam].aborted || !t->vif)
		return false;
	rtr_lpm_addr(fam, t->d.remote, &a);
	ri = lpm_longest(l, t->d.uvrf, &a, fam_bits(fam));
	if (ri < 0 || l->routes[ri].act != LPM_ACT_FWD || l->routes[ri].nh == NH_TRAP)
		return false;
	list_for_each_entry(nh, &r->nhs, list) {
		if (nh->idx != l->routes[ri].nh)
			continue;
		/* outer must route out of a real port, fit its MTU and the engine frame */
		return nh->valid && nh->fam && t->d.mtu + t->lh - ETH_HLEN <= nh->vif->mtu &&
		       t->d.mtu + t->lh <= MAX_FRAME;
	}
	return false;
}

static void rtr_tuns_refresh(struct rtr *r)
{
	unsigned int i;

	for (i = 0; i < N_TUN_ID; i++) {
		struct rtr_tun *t = r->tuns[i];
		bool ok;

		if (!t || !t->nh)
			continue;
		ok = rtr_tun_encap_ok(r, t);
		if (ok != t->nh->valid) {
			t->nh->valid = ok;
			rtr_nh_hw(r, t->nh);
		}
	}
}

/*
 * The tunnel CAM matches kind, outer family, key, underlay VRF and a fold of
 * the remote, not the local endpoint: an entry also takes packets the kernel
 * would deliver to another tunnel with the same remote (or an IPv6 remote of
 * the same fold) and a different local address. Offload a tunnel only when no
 * other up tunnel of its kind could receive such packets. Wildcards (remote
 * any, the fallback devices, external/collect_md) of the kind take whatever
 * no exact tunnel matches, so any of them blocks. The underlay VRF is not
 * compared: the kernel's lookup falls back across links.
 */
static bool rtr_tun_rx_ambiguous(struct net_device *dev, const struct rtr_tun_desc *d)
{
	struct net_device *x;

	for_each_netdev(&init_net, x) {
		const char *kind = x->rtnl_link_ops ? x->rtnl_link_ops->kind : NULL;
		u8 remote[16] = { };
		bool v6, gre, md, keyp = false;
		u32 key = 0;

		if (x == dev || !kind || !(x->flags & IFF_UP))
			continue;
		if (!strcmp(kind, "ipip") || !strcmp(kind, "sit") || !strcmp(kind, "gre")) {
			const struct ip_tunnel *t = netdev_priv(x);

			v6 = false;
			gre = kind[0] == 'g';
			md = t->collect_md;
			memcpy(remote, &t->parms.iph.daddr, 4);
			if (gre) {
				keyp = test_bit(IP_TUNNEL_KEY_BIT, t->parms.i_flags);
				key = be32_to_cpu(t->parms.i_key);
			}
		} else if (!strcmp(kind, "ip6tnl") || !strcmp(kind, "ip6gre")) {
			const struct ip6_tnl *t = netdev_priv(x);

			v6 = true;
			gre = kind[3] == 'g';
			md = t->parms.collect_md;
			memcpy(remote, &t->parms.raddr, 16);
			if (gre) {
				keyp = test_bit(IP_TUNNEL_KEY_BIT, t->parms.i_flags);
				key = be32_to_cpu(t->parms.i_key);
			}
		} else {
			continue;	/* gretap, erspan, ...: other GRE protocol types */
		}
		if (v6 != d->v6 || gre != (d->kind == TUN_KIND_GRE))
			continue;
		if (md || !memchr_inv(remote, 0, v6 ? 16 : 4))
			return true;
		if (keyp == d->keyp && (!keyp || key == d->key) && rtr_fold(remote, v6) == rtr_fold(d->remote, v6))
			return true;
	}
	return false;
}

/* Say once (per tunnel, while it stays ambiguous) why it is not offloaded. */
static void rtr_tun_note(struct rtr *r, struct net_device *dev)
{
	int i, empty = -1;

	for (i = 0; i < N_TUN_ID; i++) {
		if (r->tun_note[i] == dev->ifindex) {
			r->tun_note_seen |= BIT(i);
			return;
		}
		if (!r->tun_note[i] && empty < 0)
			empty = i;
	}
	if (empty >= 0) {
		r->tun_note[empty] = dev->ifindex;
		r->tun_note_seen |= BIT(empty);
	}
	netdev_info(dev, "another tunnel could receive its packets (the tunnel CAM matches no local endpoint): not offloaded\n");
}

static void rtr_tun_destroy(struct rtr *r, struct rtr_tun *t)
{
	struct rtr_vif *v = t->vif;

	/* decapsulation off first, then the routes, then the encapsulation path */
	rtr_tun_hw_cam(r, t, false);
	r->tuns[t->tun_id] = NULL;
	RCU_INIT_POINTER(r->tun_dev[t->tun_id], NULL);
	if (v)
		v->tun = NULL;
	rtr_routes_refresh(r);	/* routes through the tunnel go back to the trap */
	if (t->nh) {
		t->nh->refs--;
		rtr_nh_maybe_free(r, t->nh);
	}
	if (v)
		rtr_vif_free(r, v);
	rtr_tun_hw_tmpl(r, t, false);
	rtr_uvif_put(r, t->uvif);
	r->pend_tun_id |= BIT(t->tun_id);
	r->pend_cam |= BIT(t->cam);
	r->pend_tmpl |= BIT(t->tmpl);
	r->pending = true;
	kfree(t);
	rtr_tun_ctrl(r);
}

static int rtr_free_bit(unsigned long used, unsigned long pend, unsigned int first, unsigned int n)
{
	unsigned int i;

	for (i = first; i < n; i++)
		if (!(used & BIT(i)) && !(pend & BIT(i)))
			return i;
	return -1;
}

static void rtr_tun_create(struct rtr *r, struct net_device *dev, const struct rtr_tun_desc *d)
{
	struct rtr_vif tmpl = { };
	struct rtr_tun *t;
	int id, cam, tm;

	id = rtr_free_bit(r->tun_id_used, r->pend_tun_id, 1, N_TUN_ID);
	cam = rtr_free_bit(r->cam_used, r->pend_cam, 0, N_TUN_CAM);
	tm = rtr_free_bit(r->tmpl_used, r->pend_tmpl, 0, N_TMPL);
	if (id < 0 || cam < 0 || tm < 0) {
		netdev_info(dev, "no tunnel resources left: not offloaded\n");
		return;
	}
	t = kzalloc(sizeof(*t), GFP_KERNEL);
	if (!t)
		return;
	t->d = *d;
	t->tun_id = id;
	t->cam = cam;
	t->tmpl = tm;
	r->tun_id_used |= BIT(id);
	t->uvif = rtr_uvif_get(r, d->uvrf);
	if (!t->uvif) {
		r->tun_id_used &= ~BIT(id);
		kfree(t);
		netdev_info(dev, "no underlay VIF: not offloaded\n");
		return;
	}
	r->cam_used |= BIT(cam);
	r->tmpl_used |= BIT(tm);
	rtr_tun_build(r, t);
	rtr_tun_hw_tmpl(r, t, true);

	tmpl.dev = dev;
	tmpl.ifindex = dev->ifindex;
	tmpl.kind = VIF_TUNNEL;
	tmpl.port = PORT_RECIRC;
	tmpl.tagged = true;
	tmpl.vid = id;
	tmpl.vrf = d->vrf;
	tmpl.l3_en = d->l3_en;
	tmpl.mtu = d->mtu;
	tmpl.tmpl = tm;
	t->vif = rtr_vif_create(r, &tmpl);
	if (!t->vif) {
		rtr_tun_hw_tmpl(r, t, false);
		rtr_uvif_put(r, t->uvif);
		r->tun_id_used &= ~BIT(id);
		r->cam_used &= ~BIT(cam);
		r->tmpl_used &= ~BIT(tm);
		kfree(t);
		return;
	}
	t->vif->tun = t;
	t->nh = rtr_nh_create(r, t->vif, 0, NULL);
	if (t->nh) {
		t->nh->refs = 1;
		if (!rtr_nh_alloc_idx(r, t->nh, 0)) {
			t->nh->refs = 0;
			rtr_nh_maybe_free(r, t->nh);
			t->nh = NULL;
		}
	}
	r->tuns[id] = t;
	rcu_assign_pointer(r->tun_dev[id], dev);
	rtr_tun_hw_cam(r, t, true);
	rtr_tun_ctrl(r);
	netdev_info(dev, "offloaded: tun_id %d, template %d (%u bytes), underlay vrf %u\n",
		    id, tm, t->lh, d->uvrf);
}

/* ---------------------------------------------------------------- reconcile */

/*
 * A VIF's one l3_en bit routes both families: set it only when the kernel
 * forwards both on the device, so a family with forwarding off (or IPv6
 * disabled) is never routed in hardware. A difference punts both families.
 */
static bool rtr_dev_forwarding(struct net_device *dev)
{
	struct in_device *in4 = __in_dev_get_rtnl(dev);
	struct inet6_dev *in6 = __in6_dev_get(dev);

	return in4 && IN_DEV_FORWARD(in4) && in6 && !READ_ONCE(in6->cnf.disable_ipv6) &&
	       READ_ONCE(in6->cnf.forwarding);
}

/* An upper of a port that needs unicast for MACs other than the station's. */
static bool rtr_upper_needs_punt(struct rtr *r, struct net_device *upper)
{
	struct net_device *master;

	if (netif_is_macvlan(upper))
		return true;
	if (netif_is_l3_master(upper))
		return false;
	if (!is_vlan_dev(upper))
		return true;	/* bridge, bond, team, ... */
	if (!ether_addr_equal(upper->dev_addr, r->station_mac))
		return true;
	master = netdev_master_upper_dev_get(upper);
	return master && !netif_is_l3_master(master);
}

/* What VIF a port or VLAN netdev should have; false: none. */
static bool rtr_vif_desc(struct rtr *r, struct net_device *dev, struct rtr_vif *v)
{
	struct net_device *master, *real = dev;
	struct rtr_port *p;
	int vrf;

	memset(v, 0, sizeof(*v));
	if (is_vlan_dev(dev)) {
		if (vlan_dev_vlan_proto(dev) != htons(ETH_P_8021Q))
			return false;
		real = vlan_dev_real_dev(dev);
		if (!ether_addr_equal(dev->dev_addr, r->station_mac))
			return false;
	}
	p = rtr_port_of(r, real);
	if (!p || !netif_running(dev) || !netif_running(real) || p->force_punt)
		return false;
	master = netdev_master_upper_dev_get(dev);
	if (master && !netif_is_l3_master(master))
		return false;
	vrf = rtr_dev_vrf(r, dev, true);
	if (vrf < 0)
		return false;
	v->dev = dev;
	v->ifindex = dev->ifindex;
	v->kind = dev == real ? VIF_PORT : VIF_VLAN;
	v->port = p->index;
	v->tagged = dev != real;
	v->vid = dev != real ? vlan_dev_vlan_id(dev) : 0;
	v->vrf = vrf;
	v->l3_en = p->l3_offload && rtr_dev_forwarding(dev);
	v->mtu = min_t(unsigned int, dev->mtu, VIF_MAX_MTU);
	return true;
}

static void rtr_vif_destroy(struct rtr *r, struct rtr_vif *v)
{
	struct rtr_nh *nh, *tmp;

	if (v->tun) {
		rtr_tun_destroy(r, v->tun);	/* frees v */
		return;
	}
	/* routes and host routes leave the VIF before its nexthops and entry go */
	v->ifindex = -1;
	rtr_routes_refresh(r);
	list_for_each_entry_safe(nh, tmp, &r->nhs, list) {
		if (nh->vif != v)
			continue;
		if (nh->host) {
			struct lpm_addr a;
			int fam = fam_of_af(nh->fam);

			nh->host = false;
			rtr_lpm_addr(fam, nh->addr, &a);
			rtr_lkey_sync(r, fam, v->vrf, &a, fam_bits(fam));
			nh->host_hw = false;
		}
		WARN_ON(nh->refs);
		rtr_nh_release_idx(r, nh);
		list_del(&nh->list);
		if (nh->n)
			neigh_release(nh->n);
		kfree(nh);
	}
	rtr_vif_free(r, v);
}

/*
 * Reconcile the VIFs (ports, VLANs, tunnels) and port modes with the
 * netdevs. Level-triggered: called after every relevant netdev event and
 * periodically, since forwarding sysctls change without an event.
 */
static void rtr_reconcile(struct rtr *r)
{
	bool changed = false, destroyed = false;
	struct net_device *dev;
	unsigned int i, pass = 0;
	struct rtr_vif *v;

	ASSERT_RTNL();
	lockdep_assert_held(&r->l3_lock);
	if (!r->l3_ready)
		return;
	r->tun_note_seen = 0;
restart:
	destroyed = false;

	for (i = 0; i < N_PORTS; i++) {
		struct rtr_port *p = r->ports[i];
		struct net_device *upper, *master = netdev_master_upper_dev_get(p->ndev);
		struct list_head *iter;
		bool punt = master && !netif_is_l3_master(master);

		netdev_for_each_upper_dev_rcu(p->ndev, upper, iter)
			punt |= upper != master && rtr_upper_needs_punt(r, upper);
		p->force_punt = punt;
	}
	rtr_update_modes(r);

	list_for_each_entry(v, &r->vifs, list)
		v->seen = v->kind == VIF_UNDERLAY;
	for_each_netdev(&init_net, dev) {
		struct rtr_vif want;
		struct rtr_tun_desc td;

		v = rtr_vif_by_dev(r, dev);
		if (v && v->kind == VIF_TUNNEL) {
			struct rtr_tun *t = v->tun;

			if (rtr_tun_desc(r, dev, &td) && !rtr_tun_rx_ambiguous(dev, &td)) {
				td.l3_en = rtr_dev_forwarding(dev);
				if (td.mtu == t->d.mtu && td.l3_en == t->d.l3_en &&
				    !memcmp(&td, &t->d, offsetof(struct rtr_tun_desc, mtu))) {
					v->seen = true;
					continue;
				}
				if (!memcmp(&td, &t->d, offsetof(struct rtr_tun_desc, mtu))) {
					t->d.mtu = v->mtu = td.mtu;
					t->d.l3_en = v->l3_en = td.l3_en;
					rtr_vif_hw(r, v->idx, v);
					v->seen = true;
					changed = true;
					continue;
				}
			}
			continue;	/* gone or changed: destroyed below */
		}
		if (!v && rtr_tun_desc(r, dev, &td)) {
			if (rtr_tun_rx_ambiguous(dev, &td)) {
				rtr_tun_note(r, dev);
				continue;
			}
			td.l3_en = rtr_dev_forwarding(dev);
			rtr_tun_create(r, dev, &td);
			v = rtr_vif_by_dev(r, dev);
			if (v)
				v->seen = true;
			changed = true;
			continue;
		}
		if (!rtr_vif_desc(r, dev, &want)) {
			continue;
		}
		if (v && (v->kind != want.kind || v->port != want.port || v->tagged != want.tagged ||
			  v->vid != want.vid || v->vrf != want.vrf)) {
			rtr_vif_destroy(r, v);
			v = NULL;
		}
		if (!v) {
			v = rtr_vif_create(r, &want);
			changed = true;
		} else if (v->l3_en != want.l3_en || v->mtu != want.mtu) {
			v->l3_en = want.l3_en;
			v->mtu = want.mtu;
			rtr_vif_hw(r, v->idx, v);
			changed = true;
		}
		if (v)
			v->seen = true;
	}
again:
	/* destroying a tunnel may free its underlay VIF too: restart each time */
	list_for_each_entry(v, &r->vifs, list)
		if (!v->seen && v->kind != VIF_UNDERLAY) {	/* underlay: refcounted by tunnels */
			rtr_vif_destroy(r, v);
			changed = destroyed = true;
			goto again;
		}
	if (changed || r->pending)
		rtr_routes_refresh(r);
	rtr_release_pending(r);
	/* a changed tunnel or VLAN was destroyed above: create its replacement */
	if (destroyed && pass++ == 0)
		goto restart;
	for (i = 0; i < N_TUN_ID; i++)
		if (!(r->tun_note_seen & BIT(i)))
			r->tun_note[i] = 0;	/* offloaded, gone or unambiguous now */
}

/* ---------------------------------------------------------------- events */

struct rtr_work {
	struct work_struct work;
	struct rtr *r;
	unsigned long event;
	int fam;
	union {
		struct fib_entry_notifier_info fen;
		struct {
			struct fib6_info *rt;
			bool multipath;
		} f6;
		struct neighbour *n;
	};
	bool rule_bad;
};

static void rtr_fib4_record(struct rtr *r, struct rtr_route *rt, const struct fib_entry_notifier_info *fen)
{
	struct fib_info *fi = fen->fi;
	struct fib_nh_common *nhc = fib_info_nhc(fi, 0);

	rt->type = fen->type;
	rt->dscp = fen->dscp;
	rt->multipath = fib_info_num_path(fi) > 1;
	rt->special = inet_dscp_to_dsfield(fen->dscp) || fi->fib_nh_is_v6;
	rt->oif = nhc && nhc->nhc_dev ? nhc->nhc_dev->ifindex : 0;
	rt->gw_fam = 0;
	if (nhc && nhc->nhc_gw_family == AF_INET) {
		rt->gw_fam = AF_INET;
		memcpy(rt->gw, &nhc->nhc_gw.ipv4, 4);
	}
	if (rt->fi)
		fib_info_put(rt->fi);
	rt->fi = fi;
	fib_info_hold(fi);
}

static void rtr_fib6_record(struct rtr_route *rt, struct fib6_info *f6, bool multipath)
{
	struct fib6_nh *nh = f6->nh ? nexthop_fib6_nh(f6->nh) : f6->fib6_nh;

	rt->type = f6->fib6_type;
	rt->multipath = multipath || f6->fib6_nsiblings || (f6->nh && nexthop_is_multipath(f6->nh));
	rt->special = f6->fib6_src.plen != 0;
	rt->oif = nh && nh->fib_nh_dev ? nh->fib_nh_dev->ifindex : 0;
	rt->gw_fam = 0;
	if (nh && nh->fib_nh_gw_family == AF_INET6) {
		rt->gw_fam = AF_INET6;
		memcpy(rt->gw, &nh->fib_nh_gw6, 16);
	}
	if (rt->f6i)
		fib6_info_release(rt->f6i);
	rt->f6i = f6;
	fib6_info_hold(f6);
}

static struct rtr_route *rtr_route_upsert(struct rtr *r, int fam, u32 tb, const u8 *pfx,
					  unsigned int plen)
{
	struct rtr_route *rt = rtr_route_find(r, fam, tb, pfx, plen);

	if (rt)
		return rt;
	rt = kzalloc(sizeof(*rt), GFP_KERNEL);
	if (!rt)
		return NULL;
	rt->fam = fam;
	rt->tb = tb;
	rt->plen = plen;
	memcpy(rt->pfx, pfx, fam_alen(fam));
	hash_add(r->rt_id, &rt->id_node, rtr_rt_id_hash(fam, tb, pfx, plen));
	list_add_tail(&rt->list, &r->routes);
	r->len_cnt[fam][plen]++;
	r->n_routes++;
	return rt;
}

static void rtr_route_event(struct rtr *r, int fam, u32 tb, const u8 *pfx, unsigned int plen,
			    unsigned long event, struct rtr_work *w)
{
	struct rtr_route *rt;
	int vrf = rtr_tb_vrf(r, tb);

	if (event == FIB_EVENT_ENTRY_DEL) {
		rt = rtr_route_find(r, fam, tb, pfx, plen);
		if (!rt)
			return;
		if (fam == FAM6 && rt->f6i != w->f6.rt)
			return;		/* not the route we hold (a replaced sibling) */
		rtr_route_free(r, rt);
	} else {
		rt = rtr_route_upsert(r, fam, tb, pfx, plen);
		if (!rt) {
			rtr_fam_abort(r, fam, "out of memory");
			return;
		}
		if (fam == FAM4)
			rtr_fib4_record(r, rt, &w->fen);
		else
			rtr_fib6_record(rt, w->f6.rt, w->f6.multipath || event == FIB_EVENT_ENTRY_APPEND);
		rtr_route_resolve(r, rt);
		if (tb == RT_TABLE_DEFAULT) {
			/*
			 * Consulted after main: a merged VRF 0 would let it beat shorter
			 * main routes. Recorded (not linked) so a reload sees it is there.
			 */
			rtr_fam_abort(r, fam, "route in table default");
			return;
		}
	}
	if (vrf >= 0)
		rtr_hosts_under(r, fam, vrf, pfx, plen);
	rtr_tuns_refresh(r);
}

static void rtr_fib_work(struct work_struct *work)
{
	struct rtr_work *w = container_of(work, struct rtr_work, work);
	struct rtr *r = w->r;

	rtnl_lock();
	mutex_lock(&r->l3_lock);
	if (!r->l3_ready)
		goto out;
	switch (w->event) {
	case FIB_EVENT_RULE_ADD:
		if (w->rule_bad)
			rtr_fam_abort(r, w->fam, "policy routing rule");
		break;
	case FIB_EVENT_ENTRY_REPLACE:
	case FIB_EVENT_ENTRY_APPEND:
	case FIB_EVENT_ENTRY_DEL:
		if (w->fam == FAM4) {
			__be32 dst = htonl(w->fen.dst);

			rtr_route_event(r, FAM4, w->fen.tb_id, (u8 *)&dst, w->fen.dst_len, w->event, w);
		} else {
			struct fib6_info *f6 = w->f6.rt;

			rtr_route_event(r, FAM6, f6->fib6_table->tb6_id, (u8 *)&f6->fib6_dst.addr,
					f6->fib6_dst.plen, w->event, w);
		}
		break;
	}
	rtr_release_pending(r);
out:
	mutex_unlock(&r->l3_lock);
	rtnl_unlock();
	if (w->fam == FAM4 && w->event != FIB_EVENT_RULE_ADD && w->event != FIB_EVENT_RULE_DEL)
		fib_info_put(w->fen.fi);
	if (w->fam == FAM6 && w->f6.rt)
		fib6_info_release(w->f6.rt);
	kfree(w);
}

static int rtr_fib_event(struct notifier_block *nb, unsigned long event, void *ptr)
{
	struct rtr *r = container_of(nb, struct rtr, fib_nb);
	struct fib_notifier_info *info = ptr;
	struct rtr_work *w;

	if (info->family != AF_INET && info->family != AF_INET6)
		return NOTIFY_DONE;
	switch (event) {
	case FIB_EVENT_RULE_ADD:
	case FIB_EVENT_RULE_DEL:
	case FIB_EVENT_ENTRY_REPLACE:
	case FIB_EVENT_ENTRY_APPEND:
	case FIB_EVENT_ENTRY_DEL:
		break;
	default:
		return NOTIFY_DONE;
	}
	if (info->family == AF_INET && event == FIB_EVENT_ENTRY_APPEND)
		return NOTIFY_DONE;
	w = kzalloc(sizeof(*w), GFP_ATOMIC);
	if (!w)
		return NOTIFY_BAD;
	INIT_WORK(&w->work, rtr_fib_work);
	w->r = r;
	w->event = event;
	w->fam = fam_of_af(info->family);
	if (event == FIB_EVENT_RULE_ADD || event == FIB_EVENT_RULE_DEL) {
		struct fib_rule *rule = container_of(info, struct fib_rule_notifier_info, info)->rule;

		w->rule_bad = !rule->l3mdev &&
			      !(info->family == AF_INET ? fib4_rule_default(rule) : fib6_rule_default(rule));
	} else if (info->family == AF_INET) {
		w->fen = *container_of(info, struct fib_entry_notifier_info, info);
		fib_info_hold(w->fen.fi);
	} else {
		struct fib6_entry_notifier_info *fen6 =
			container_of(info, struct fib6_entry_notifier_info, info);

		w->f6.rt = fen6->rt;
		w->f6.multipath = fen6->nsiblings > 0;
		fib6_info_hold(fen6->rt);
	}
	queue_work(r->wq, &w->work);
	return NOTIFY_DONE;
}

static void rtr_fib_dump_flush(struct notifier_block *nb)
{
	/* a retried dump repeats REPLACE events: records are upserted, nothing to undo */
}

static void rtr_neigh_work(struct work_struct *work)
{
	struct rtr_work *w = container_of(work, struct rtr_work, work);
	struct rtr *r = w->r;
	struct neighbour *n = w->n;
	struct rtr_vif *vif;
	struct rtr_nh *nh;
	int af = n->tbl->family;

	rtnl_lock();
	mutex_lock(&r->l3_lock);
	if (!r->l3_ready)
		goto out;
	vif = rtr_vif_by_dev(r, n->dev);
	if (!vif || vif->ifindex < 0)
		goto out;
	nh = rtr_nh_find(r, vif, af, n->primary_key);
	if (!nh) {
		bool valid;

		read_lock_bh(&n->lock);
		valid = (n->nud_state & NUD_VALID) && !n->dead;
		read_unlock_bh(&n->lock);
		if (!valid)
			goto out;
		nh = rtr_nh_create(r, vif, af, n->primary_key);
		if (!nh)
			goto out;
	}
	if (nh->n != n && !n->dead) {
		if (nh->n)
			neigh_release(nh->n);
		neigh_hold(n);
		nh->n = n;
	}
	if (nh->n == n) {
		u8 old_mac[ETH_ALEN];
		bool old_valid = nh->valid;

		memcpy(old_mac, nh->mac, ETH_ALEN);
		rtr_nh_read_neigh(nh);
		if (n->dead) {
			nh->valid = false;
			neigh_release(nh->n);
			nh->n = NULL;
		}
		if (nh->valid != old_valid || !ether_addr_equal(old_mac, nh->mac))
			rtr_nh_hw(r, nh);	/* in place: MAC and valid in one command */
	}
	rtr_host_update(r, nh);		/* may free nh */
	rtr_tuns_refresh(r);
	rtr_release_pending(r);
out:
	mutex_unlock(&r->l3_lock);
	rtnl_unlock();
	neigh_release(n);
	kfree(w);
}

static bool rtr_dev_ours(struct rtr *r, struct net_device *dev)
{
	if (is_vlan_dev(dev))
		dev = vlan_dev_real_dev(dev);
	return rtr_is_port(r, dev);
}

static int rtr_netevent(struct notifier_block *nb, unsigned long event, void *ptr)
{
	struct rtr *r = container_of(nb, struct rtr, netevent_nb);
	struct neighbour *n = ptr;
	struct rtr_work *w;

	if (event != NETEVENT_NEIGH_UPDATE)
		return NOTIFY_DONE;
	if (n->tbl != &arp_tbl && n->tbl != &nd_tbl)
		return NOTIFY_DONE;
	if (!rtr_dev_ours(r, n->dev))
		return NOTIFY_DONE;
	w = kzalloc(sizeof(*w), GFP_ATOMIC);
	if (!w)
		return NOTIFY_DONE;
	INIT_WORK(&w->work, rtr_neigh_work);
	w->r = r;
	w->n = n;
	neigh_hold(n);
	queue_work(r->wq, &w->work);
	return NOTIFY_DONE;
}

static int rtr_netdev_event(struct notifier_block *nb, unsigned long event, void *ptr)
{
	struct rtr *r = container_of(nb, struct rtr, netdev_nb);
	struct net_device *dev = netdev_notifier_info_to_dev(ptr);

	if (dev_net(dev) != &init_net)
		return NOTIFY_DONE;
	switch (event) {
	case NETDEV_REGISTER:
	case NETDEV_UP:
	case NETDEV_DOWN:
	case NETDEV_CHANGE:
	case NETDEV_CHANGEMTU:
	case NETDEV_CHANGEADDR:
	case NETDEV_CHANGEUPPER:
	case NETDEV_UNREGISTER:
		mutex_lock(&r->l3_lock);
		rtr_reconcile(r);
		mutex_unlock(&r->l3_lock);
		break;
	}
	return NOTIFY_DONE;
}

/*
 * Hardware-forwarded traffic does not refresh kernel neighbours: ask the
 * kernel to confirm every neighbour a valid nexthop or host route uses, and
 * pick up forwarding sysctl changes (they raise no netdev event).
 */
static void rtr_keepalive(struct work_struct *work)
{
	struct rtr *r = container_of(to_delayed_work(work), struct rtr, keepalive);
	struct rtr_nh *nh;

	rtnl_lock();
	mutex_lock(&r->l3_lock);
	if (r->l3_ready) {
		list_for_each_entry(nh, &r->nhs, list)
			if (nh->n && nh->idx > 0 && (nh->refs || nh->host_hw))
				neigh_event_send(nh->n, NULL);
		rtr_reconcile(r);
	}
	mutex_unlock(&r->l3_lock);
	rtnl_unlock();
	queue_delayed_work(r->wq, &r->keepalive, msecs_to_jiffies(KEEPALIVE_MS));
}

/* ---------------------------------------------------------------- recovery */

/* Rewrite every table from the shadow state after a hardware reset. */
static void rtr_l3_replay(struct rtr *r)
{
	struct rtr_vif *v;
	struct rtr_nh *nh;
	unsigned int i;

	rtr_trap_hw(r);
	list_for_each_entry(v, &r->vifs, list)
		rtr_vif_hw(r, v->idx, v);
	list_for_each_entry(nh, &r->nhs, list)
		rtr_nh_hw(r, nh);
	for (i = 0; i < N_TUN_ID; i++)
		if (r->tuns[i]) {
			rtr_tun_hw_tmpl(r, r->tuns[i], true);
			rtr_tun_hw_cam(r, r->tuns[i], true);
		}
	r->tun_ctrl = ~0u;
	rtr_tun_ctrl(r);
	for (i = 0; i < N_FAM; i++)
		rtr_fam_reload(r, i);
}

/*
 * A RouterDMA fault (bad descriptor, or the engine PLL losing lock mid-frame)
 * stops the rings until a reset. Rewrite the tables too: a PLL relock resets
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
	if (!ret && !r->nic_only) {
		mutex_lock(&r->l3_lock);
		ret = rtr_tables_reset(r);
		if (!ret)
			rtr_l3_replay(r);
		mutex_unlock(&r->l3_lock);
	}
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

/* ---------------------------------------------------------------- debugfs */

static const char *const vif_kind_name[] = { "port", "vlan", "tunnel", "underlay" };

static void rtr_seq_addr(struct seq_file *s, int fam, const u8 *a)
{
	if (fam == FAM4)
		seq_printf(s, "%pI4", a);
	else
		seq_printf(s, "%pI6c", a);
}

static const char *const rtr_punt_names[N_PUNT_REASONS] = {
	"none", "port_default", "arp_nd", "local_cpu", "ttl_expired", "l3_miss",
	"flow_miss", "acl_punt", "mtu_exceeded",
};

static int rtr_state_show(struct seq_file *s, void *unused)
{
	struct rtr *r = s->private;
	struct rtr_route *rt;
	struct rtr_vif *v;
	struct rtr_nh *nh;
	unsigned int i;

	mutex_lock(&r->l3_lock);
	for (i = 0; i < N_FAM; i++) {
		struct rtr_fam *f = &r->fam[i];
		struct lpm *l = &f->lpm;

		seq_printf(s, "IPv%c: %s%s%s, classes /%u /%u, hash %u/%u slots (%u entries, stash %u), TCAM %u/%u, LPM routes %u\n",
			   i == FAM4 ? '4' : '6', f->aborted ? "ABORTED (" : "enabled",
			   f->aborted ? f->abort_reason : "", f->aborted ? ")" : "",
			   l->len_a, l->len_b, l->used_slots, lpm_capacity(l), l->n_entries,
			   l->stats.stash_used, l->n_tcam, l->p->n_tcam, l->n_routes);
		seq_printf(s, "  cuckoo moves %u, hash failures %u, forced to TCAM %u, host routes refused %u\n",
			   l->stats.kicks, l->stats.hash_fail, l->stats.tcam_forced, l->stats.soft_refused);
	}
	seq_printf(s, "nexthops free %u, route records %u, fence timeouts %llu, table errors %llu\n",
		   r->nh_free, r->n_routes, r->stats.fence_timeouts, r->stats.hw_errors);
	seq_printf(s, "tunnel rx %llu, tunnel rx discards %llu, TUN_CTRL %#x\n",
		   r->stats.rx_tun, r->stats.rx_tun_discards, r->tun_ctrl);
	seq_puts(s, "hw:");
	for (i = 0; i < N_PORTS; i++)
		seq_printf(s, " port%u mode %u", i, rtr_read(r, RTR_PORT_MODE) >> (4 * i) & 0x7);
	seq_printf(s, ", tunnel queue drops %u, tunnel inner drops %u, fences %#x/%#x/%#x/%#x\n",
		   rtr_read(r, RTR_TUN_Q_DROPS), rtr_read(r, RTR_TUN_INNER_DROPS),
		   rtr_read(r, RTR_FENCE(0)), rtr_read(r, RTR_FENCE(1)), rtr_read(r, RTR_TUN_FENCE),
		   rtr_read(r, RTR_TUN_FENCE2));
	seq_puts(s, "punts:");
	for (i = 0; i < N_PUNT_REASONS; i++)
		if (READ_ONCE(r->punts[i]))
			seq_printf(s, " %s %llu", rtr_punt_names[i] ? rtr_punt_names[i] : "?",
				   READ_ONCE(r->punts[i]));
	seq_putc(s, '\n');
	seq_puts(s, "\nVRF: 0 = main/local");
	for (i = 1; i < N_HWVRF; i++)
		if (r->vrf_refs[i])
			seq_printf(s, ", %u = table %u", i, r->vrf_tb[i]);
	seq_puts(s, "\n\nVIF idx kind     dev              port tag vid  vrf l3 mtu  tmpl\n");
	seq_printf(s, "    %2u  trap     -                2    -   -    -   -  %u\n", VIF_TRAP, VIF_MAX_MTU);
	list_for_each_entry(v, &r->vifs, list)
		seq_printf(s, "    %2d  %-8s %-16s %u    %u   %-4u %-3u %u  %-4u %u\n", v->idx,
			   vif_kind_name[v->kind], v->dev ? netdev_name(v->dev) : "-", v->port,
			   v->tagged, v->vid, v->vrf, v->l3_en, v->mtu, v->tmpl);
	seq_puts(s, "\nNH  idx vif address                                  mac               valid refs host\n");
	list_for_each_entry(nh, &r->nhs, list) {
		seq_printf(s, "    %3d %2d  ", nh->idx, nh->vif->idx);
		if (nh->fam)
			rtr_seq_addr(s, fam_of_af(nh->fam), nh->addr);
		else
			seq_puts(s, "(tunnel)");
		seq_printf(s, "  %pM %u %u %u/%u\n", nh->mac, nh->valid, nh->refs, nh->host, nh->host_hw);
	}
	seq_puts(s, "\nTUN id cam tmpl dev              kind  remote\n");
	for (i = 0; i < N_TUN_ID; i++) {
		struct rtr_tun *t = r->tuns[i];

		if (!t)
			continue;
		seq_printf(s, "    %2d %d   %d    %-16s %s%s%s ", t->tun_id, t->cam, t->tmpl,
			   t->vif && t->vif->dev ? netdev_name(t->vif->dev) : "-",
			   t->d.kind == TUN_KIND_GRE ? "gre" : "ipip", t->d.v6 ? "6" : "",
			   t->d.keyp ? "+key" : "");
		rtr_seq_addr(s, t->d.v6 ? FAM6 : FAM4, t->d.remote);
		seq_printf(s, " encap %s\n", t->nh && t->nh->valid ? "hw" : "sw");
	}
	seq_puts(s, "\nROUTE table prefix -> kind nh vrf flags\n");
	list_for_each_entry(rt, &r->routes, list) {
		static const char *const kn[] = { "skip", "trap", "local", "drop", "nh" };

		seq_printf(s, "    %u ", rt->tb);
		rtr_seq_addr(s, rt->fam, rt->pfx);
		seq_printf(s, "/%u -> %s", rt->plen, kn[rt->kind]);
		if (rt->nh)
			seq_printf(s, " %d", rt->nh->idx);
		if (rt->linked)
			seq_printf(s, " vrf %u%s", rt->vrf, rt->prio == 3 ? " (/64 trap)" : "");
		else
			seq_puts(s, " (not installed)");
		seq_printf(s, "%s%s%s\n", rt->fl_offload ? " offload" : "", rt->fl_trap ? " trap" : "",
			   rt->fl_failed ? " failed" : "");
	}
	mutex_unlock(&r->l3_lock);
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(rtr_state);

static ssize_t rtr_control_write(struct file *file, const char __user *ubuf, size_t len,
				 loff_t *ppos)
{
	struct rtr *r = file->private_data;
	char buf[16] = { };
	unsigned int i;

	if (copy_from_user(buf, ubuf, min(len, sizeof(buf) - 1)))
		return -EFAULT;
	if (strncmp(buf, "reload", 6))
		return -EINVAL;
	rtnl_lock();
	mutex_lock(&r->l3_lock);
	for (i = 0; i < N_FAM; i++)
		rtr_fam_reload(r, i);
	rtr_tuns_refresh(r);
	rtr_release_pending(r);
	mutex_unlock(&r->l3_lock);
	rtnl_unlock();
	return len;
}

static const struct file_operations rtr_control_fops = {
	.owner = THIS_MODULE,
	.open = simple_open,
	.write = rtr_control_write,
};

/* ---------------------------------------------------------------- ethtool */

static const char rtr_priv_flags[][ETH_GSTRING_LEN] = { "l3-offload" };

#define RTR_N_PORT_STATS	4
#define RTR_N_GLOBAL_STATS	9

static int rtr_get_sset_count(struct net_device *ndev, int sset)
{
	if (sset == ETH_SS_STATS)
		return RTR_N_PORT_STATS + RTR_N_GLOBAL_STATS + N_PUNT_REASONS;
	if (sset == ETH_SS_PRIV_FLAGS)
		return ARRAY_SIZE(rtr_priv_flags);
	return -EOPNOTSUPP;
}

static void rtr_get_strings(struct net_device *ndev, u32 sset, u8 *data)
{
	static const char *const port_names[RTR_N_PORT_STATS] = {
		"hw_rx_frames", "hw_rx_buffer_drops", "hw_rx_error_drops", "hw_policy_drops",
	};
	static const char *const global_names[RTR_N_GLOBAL_STATS] = {
		"dma_tx_frames", "dma_rx_frames", "dma_rx_drops", "tun_queue_drops",
		"tun_inner_drops", "tun_rx_frames", "tun_rx_discards", "rx_discards",
		"fence_timeouts",
	};
	unsigned int i;

	if (sset == ETH_SS_PRIV_FLAGS) {
		memcpy(data, rtr_priv_flags, sizeof(rtr_priv_flags));
		return;
	}
	if (sset != ETH_SS_STATS)
		return;
	for (i = 0; i < RTR_N_PORT_STATS; i++)
		ethtool_puts(&data, port_names[i]);
	for (i = 0; i < RTR_N_GLOBAL_STATS; i++)
		ethtool_puts(&data, global_names[i]);
	for (i = 0; i < N_PUNT_REASONS; i++)
		if (rtr_punt_names[i])
			ethtool_sprintf(&data, "punt_%s", rtr_punt_names[i]);
		else
			ethtool_sprintf(&data, "punt_reason%u", i);
}

static void rtr_get_ethtool_stats(struct net_device *ndev, struct ethtool_stats *stats, u64 *data)
{
	struct rtr_port *p = netdev_priv(ndev);
	struct rtr *r = p->rtr;
	unsigned int i = 0, k;

	data[i++] = rtr_read(r, RTR_RX_OK(p->index));
	data[i++] = rtr_read(r, RTR_RX_BUF_DROPS(p->index));
	data[i++] = rtr_read(r, RTR_RX_ERR_DROPS(p->index));
	data[i++] = rtr_read(r, RTR_POL_DROPS(p->index));
	data[i++] = rtr_read(r, DMA_TX_FRAMES);
	data[i++] = rtr_read(r, DMA_RX_FRAMES);
	data[i++] = rtr_read(r, DMA_RX_DROPS);
	data[i++] = rtr_read(r, RTR_TUN_Q_DROPS);
	data[i++] = rtr_read(r, RTR_TUN_INNER_DROPS);
	data[i++] = r->stats.rx_tun;
	data[i++] = r->stats.rx_tun_discards;
	data[i++] = r->rx_discards;
	data[i++] = r->stats.fence_timeouts;
	for (k = 0; k < N_PUNT_REASONS; k++)
		data[i++] = r->punts[k];
}

static u32 rtr_get_priv_flags(struct net_device *ndev)
{
	struct rtr_port *p = netdev_priv(ndev);

	return p->l3_offload ? 1 : 0;
}

static int rtr_set_priv_flags(struct net_device *ndev, u32 flags)
{
	struct rtr_port *p = netdev_priv(ndev);
	struct rtr *r = p->rtr;

	p->l3_offload = flags & 1;
	mutex_lock(&r->l3_lock);
	rtr_reconcile(r);	/* l3_en of the port's VIFs */
	mutex_unlock(&r->l3_lock);
	return 0;
}

static int rtr_get_link_ksettings(struct net_device *ndev, struct ethtool_link_ksettings *ks)
{
	ethtool_link_ksettings_zero_link_mode(ks, supported);
	ethtool_link_ksettings_add_link_mode(ks, supported, 10000baseSR_Full);
	ethtool_link_ksettings_zero_link_mode(ks, advertising);
	ks->base.speed = netif_carrier_ok(ndev) ? SPEED_10000 : SPEED_UNKNOWN;
	ks->base.duplex = netif_carrier_ok(ndev) ? DUPLEX_FULL : DUPLEX_UNKNOWN;
	ks->base.port = PORT_FIBRE;
	ks->base.autoneg = AUTONEG_DISABLE;
	return 0;
}

static void rtr_get_drvinfo(struct net_device *ndev, struct ethtool_drvinfo *info)
{
	strscpy(info->driver, "ae350-router", sizeof(info->driver));
	strscpy(info->bus_info, dev_name(ndev->dev.parent), sizeof(info->bus_info));
	info->n_priv_flags = ARRAY_SIZE(rtr_priv_flags);
}

/* ------------------------------------------------------------ SFP module */

/*
 * SFF-8472 module memory on the cage's TWI branch (riscv-mini,sfp-i2c): the
 * A0h ID EEPROM at 0x50 and the A2h diagnostics at 0x51. There is no module
 * presence pin; an empty cage NACKs (-ENXIO).
 */
#define SFP_I2C_A0		0x50
#define SFP_I2C_A2		0x51
#define SFP_DIAGMON		92
#define SFP_DIAGMON_ADDRMODE	BIT(2)	/* A2h needs an address change: not A2 */
#define SFP_SFF8472_COMPLIANCE	94
/* Bytes per read: some modules misbehave on longer ones (as drivers/net/phy/sfp.c). */
#define SFP_READ_CHUNK		16u

static int rtr_sfp_read(struct rtr_port *p, bool a2, unsigned int offset, u8 *buf, unsigned int len)
{
	u16 addr = a2 ? SFP_I2C_A2 : SFP_I2C_A0;
	struct i2c_adapter *adap;
	int ret = 0;

	if (!p->sfp_i2c)
		return -EOPNOTSUPP;
	adap = of_get_i2c_adapter_by_node(p->sfp_i2c);
	if (!adap)
		return -ENODEV;
	while (len) {
		unsigned int n = min_t(unsigned int, len, SFP_READ_CHUNK);
		u8 pointer = offset;
		struct i2c_msg msgs[2] = {
			{ .addr = addr, .len = 1, .buf = &pointer },
			{ .addr = addr, .flags = I2C_M_RD, .len = n, .buf = buf },
		};

		ret = i2c_transfer(adap, msgs, ARRAY_SIZE(msgs));
		if (ret != ARRAY_SIZE(msgs)) {
			ret = ret < 0 ? ret : -EIO;
			break;
		}
		ret = 0;
		offset += n;
		buf += n;
		len -= n;
	}
	i2c_put_adapter(adap);
	return ret;
}

static int rtr_get_module_info(struct net_device *ndev, struct ethtool_modinfo *modinfo)
{
	struct rtr_port *p = netdev_priv(ndev);
	u8 ext[3];	/* diagnostic monitoring type .. SFF-8472 compliance */
	int ret;

	ret = rtr_sfp_read(p, false, SFP_DIAGMON, ext, sizeof(ext));
	if (ret)
		return ret;
	if (ext[SFP_SFF8472_COMPLIANCE - SFP_DIAGMON] && !(ext[0] & SFP_DIAGMON_ADDRMODE)) {
		modinfo->type = ETH_MODULE_SFF_8472;
		modinfo->eeprom_len = ETH_MODULE_SFF_8472_LEN;
	} else {
		modinfo->type = ETH_MODULE_SFF_8079;
		modinfo->eeprom_len = ETH_MODULE_SFF_8079_LEN;
	}
	return 0;
}

/* Offsets 0-255 are A0h, 256-511 A2h. */
static int rtr_get_module_eeprom(struct net_device *ndev, struct ethtool_eeprom *ee, u8 *data)
{
	struct rtr_port *p = netdev_priv(ndev);
	unsigned int first = ee->offset, last = ee->offset + ee->len, n;
	int ret;

	if (!ee->len || last > ETH_MODULE_SFF_8472_LEN)
		return -EINVAL;
	if (first < ETH_MODULE_SFF_8079_LEN) {
		n = min_t(unsigned int, last, ETH_MODULE_SFF_8079_LEN) - first;
		ret = rtr_sfp_read(p, false, first, data, n);
		if (ret)
			return ret;
		first += n;
		data += n;
	}
	if (first < last)
		return rtr_sfp_read(p, true, first - ETH_MODULE_SFF_8079_LEN, data, last - first);
	return 0;
}

static const struct ethtool_ops rtr_ethtool_ops = {
	.get_drvinfo		= rtr_get_drvinfo,
	.get_link		= ethtool_op_get_link,
	.get_link_ksettings	= rtr_get_link_ksettings,
	.get_sset_count		= rtr_get_sset_count,
	.get_strings		= rtr_get_strings,
	.get_ethtool_stats	= rtr_get_ethtool_stats,
	.get_priv_flags		= rtr_get_priv_flags,
	.set_priv_flags		= rtr_set_priv_flags,
	.get_module_info	= rtr_get_module_info,
	.get_module_eeprom	= rtr_get_module_eeprom,
};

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

/*
 * The hardware has one station MAC: changing either port's MAC changes both,
 * the MY_MAC register, every nexthop's source MAC and the tunnel templates.
 */
static int rtr_set_mac_address(struct net_device *ndev, void *addr)
{
	struct rtr_port *p = netdev_priv(ndev);
	struct rtr *r = p->rtr;
	struct sockaddr *sa = addr;
	struct rtr_nh *nh;
	unsigned int i;

	if (!is_valid_ether_addr(sa->sa_data))
		return -EADDRNOTAVAIL;
	mutex_lock(&r->l3_lock);
	ether_addr_copy(r->station_mac, sa->sa_data);
	for (i = 0; i < N_PORTS; i++)
		eth_hw_addr_set(r->ports[i]->ndev, r->station_mac);
	rtr_write_my_mac(r);
	rtr_trap_hw(r);
	list_for_each_entry(nh, &r->nhs, list)
		rtr_nh_hw(r, nh);
	/* templates carry the MAC: rebuild the tunnels */
	for (i = 0; i < N_TUN_ID; i++)
		if (r->tuns[i])
			rtr_tun_destroy(r, r->tuns[i]);
	rtr_release_pending(r);
	rtr_reconcile(r);
	mutex_unlock(&r->l3_lock);
	for (i = 0; i < N_PORTS; i++)
		if (r->ports[i]->ndev != ndev)
			call_netdevice_notifiers(NETDEV_CHANGEADDR, r->ports[i]->ndev);
	rtr_update_modes(r);
	return 0;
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

static void rtr_put_node(void *np)
{
	of_node_put(np);
}

static int rtr_add_port(struct rtr *r, unsigned int index)
{
	struct net_device *ndev;
	struct rtr_port *p;
	int ret;

	ndev = devm_alloc_etherdev(r->dev, sizeof(*p));
	if (!ndev)
		return -ENOMEM;
	SET_NETDEV_DEV(ndev, r->dev);
	snprintf(ndev->name, IFNAMSIZ, "xe%u", index);
	p = netdev_priv(ndev);
	p->rtr = r;
	p->ndev = ndev;
	p->index = index;
	p->l3_offload = true;
	ndev->netdev_ops = &rtr_netdev_ops;
	ndev->ethtool_ops = &rtr_ethtool_ops;
	ndev->min_mtu = ETH_MIN_MTU;
	/* Leave room for one 802.1Q tag on VLAN subinterfaces. */
	ndev->max_mtu = MAX_FRAME - ETH_HLEN - VLAN_HLEN;
	eth_hw_addr_set(ndev, r->station_mac);
	/* Resolved to an adapter per access: the router never waits for I2C. */
	p->sfp_i2c = of_parse_phandle(r->dev->of_node, "riscv-mini,sfp-i2c", index);
	if (p->sfp_i2c) {
		ret = devm_add_action_or_reset(r->dev, rtr_put_node, p->sfp_i2c);
		if (ret)
			return ret;
	}
	r->ports[index] = p;
	return 0;
}

static void rtr_l3_free(struct rtr *r)
{
	struct rtr_route *rt, *rtmp;
	struct rtr_nh *nh, *ntmp;
	struct rtr_vif *v, *vtmp;
	unsigned int i;

	for (i = 0; i < N_TUN_ID; i++)
		if (r->tuns[i]) {
			RCU_INIT_POINTER(r->tun_dev[i], NULL);
			kfree(r->tuns[i]);
			r->tuns[i] = NULL;
		}
	list_for_each_entry_safe(rt, rtmp, &r->routes, list) {
		hash_del(&rt->id_node);
		if (rt->linked)
			hash_del(&rt->lk_node);
		list_del(&rt->list);
		if (rt->fi)
			fib_info_put(rt->fi);
		if (rt->f6i)
			fib6_info_release(rt->f6i);
		kfree(rt);
	}
	list_for_each_entry_safe(nh, ntmp, &r->nhs, list) {
		list_del(&nh->list);
		if (nh->n)
			neigh_release(nh->n);
		kfree(nh);
	}
	list_for_each_entry_safe(v, vtmp, &r->vifs, list) {
		list_del(&v->list);
		if (v->dev)
			netdev_put(v->dev, &v->tracker);
		kfree(v);
	}
	for (i = 0; i < N_FAM; i++)
		lpm_free(&r->fam[i].lpm);
}

static void rtr_l3_stop(struct rtr *r)
{
	if (r->netevent_nb_on)
		unregister_netevent_notifier(&r->netevent_nb);
	if (r->fib_nb_on)
		unregister_fib_notifier(&init_net, &r->fib_nb);
	if (r->netdev_nb_on)
		unregister_netdevice_notifier(&r->netdev_nb);
	r->netevent_nb_on = r->fib_nb_on = r->netdev_nb_on = false;
	if (r->wq) {
		cancel_delayed_work_sync(&r->keepalive);
		flush_workqueue(r->wq);
		destroy_workqueue(r->wq);
		r->wq = NULL;
	}
	debugfs_remove_recursive(r->debugfs);
	rtnl_lock();
	mutex_lock(&r->l3_lock);
	r->l3_ready = false;
	rtr_l3_free(r);
	mutex_unlock(&r->l3_lock);
	rtnl_unlock();
}

/* Before the ports register: shadow state, every table empty, the trap. */
static int rtr_l3_init(struct rtr *r)
{
	unsigned int i;
	int ret;

	INIT_LIST_HEAD(&r->vifs);
	INIT_LIST_HEAD(&r->nhs);
	INIT_LIST_HEAD(&r->routes);
	hash_init(r->rt_id);
	hash_init(r->rt_lk);
	r->nh_free = N_NEXTHOP - 1;
	for (i = 0; i < N_FAM; i++) {
		r->fam[i].r = r;
		r->fam[i].table = i == FAM4 ? TABLE_L3_V4 : TABLE_L3_V6;
		ret = lpm_init(&r->fam[i].lpm, rtr_lpm_params(i), rtr_lpm_write, &r->fam[i]);
		if (ret)
			return ret;
	}
	if (v6_len_b >= 1 && v6_len_b <= 64)
		r->fam[FAM6].lpm.len_b = v6_len_b;

	ret = rtr_tables_reset(r);
	if (ret)
		return ret;
	mutex_lock(&r->l3_lock);
	rtr_trap_hw(r);
	r->tun_ctrl = ~0u;
	rtr_tun_ctrl(r);
	for (i = 0; i < N_FAM && !ret; i++)
		ret = lpm_write_config(&r->fam[i].lpm, true);
	mutex_unlock(&r->l3_lock);
	return ret;
}

/* After the ports register: event sources. */
static int rtr_l3_start(struct rtr *r)
{
	int ret;

	r->l3_ready = true;
	r->wq = alloc_ordered_workqueue("ae350-router", 0);
	if (!r->wq)
		return -ENOMEM;
	INIT_DELAYED_WORK(&r->keepalive, rtr_keepalive);

	r->debugfs = debugfs_create_dir("ae350-router", NULL);
	debugfs_create_file("state", 0444, r->debugfs, r, &rtr_state_fops);
	debugfs_create_file("control", 0200, r->debugfs, r, &rtr_control_fops);

	r->netdev_nb.notifier_call = rtr_netdev_event;
	ret = register_netdevice_notifier(&r->netdev_nb);
	if (ret)
		return ret;
	r->netdev_nb_on = true;
	r->netevent_nb.notifier_call = rtr_netevent;
	ret = register_netevent_notifier(&r->netevent_nb);
	if (ret)
		return ret;
	r->netevent_nb_on = true;
	r->fib_nb.notifier_call = rtr_fib_event;
	ret = register_fib_notifier(&init_net, &r->fib_nb, rtr_fib_dump_flush, NULL);
	if (ret)
		return ret;
	r->fib_nb_on = true;
	queue_delayed_work(r->wq, &r->keepalive, msecs_to_jiffies(KEEPALIVE_MS));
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
	mutex_init(&r->l3_lock);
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
	ret = rtr_l3_init(r);
	if (ret) {
		/* the C1 NIC still works: no VIF, ports punt everything */
		dev_err(dev, "forwarding tables unavailable (%d): ports work as NICs\n", ret);
		r->nic_only = true;
		for (i = 0; i < N_FAM; i++)
			lpm_free(&r->fam[i].lpm);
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

	if (!r->nic_only) {
		ret = rtr_l3_start(r);
		if (ret) {
			dev_err(dev, "forwarding offload unavailable (%d): ports work as NICs\n", ret);
			rtr_l3_stop(r);
			r->nic_only = true;
			rtr_update_modes(r);
		}
	}

	dev_info(dev, "AE350 dual SFP+ router: xe0/xe1, irq %d, station MAC %pM\n",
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
	if (!r->nic_only)
		for (i = 0; i < N_FAM; i++)
			lpm_free(&r->fam[i].lpm);
	return ret;
}

static void rtr_remove(struct platform_device *pdev)
{
	struct rtr *r = platform_get_drvdata(pdev);
	unsigned int i;

	if (!r->nic_only)
		rtr_l3_stop(r);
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
