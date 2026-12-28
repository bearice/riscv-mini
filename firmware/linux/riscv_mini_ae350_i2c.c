// SPDX-License-Identifier: GPL-2.0
/*
 * AE350 native ATCIIC100 I2C master and the Dock TWI mux for riscv-mini
 * mega138k_ae350 (docs/platforms/mega138k_ae350/management.md).
 *
 * riscv-mini,ae350-i2c: the hard ATCIIC100 on SYS_TWI (K25/K26), polled.
 * Every i2c_msg is one controller transaction (START, address, data, and a
 * STOP after the last message); messages in one transfer are joined by
 * repeated STARTs. The controller holds SCL while its 4-byte FIFO is full on
 * receive or empty on transmit, so the FIFO is served from a sleeping loop.
 *
 * riscv-mini,ae350-twi-mux: two 74HC4051 on the Dock switch SCL/SDA to one
 * of eight branches, selected by AE350 GPIO bits 20-22 (select value bit0 =
 * N19). Branch 0 is SFP0 (xe0), branch 1 SFP1 (xe1). Each child node
 * i2c@<branch> becomes an adapter.
 */
#include <linux/bits.h>
#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/i2c-mux.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/jiffies.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>

#define IIC_ID			0x00
#define IIC_CFG			0x10
#define IIC_INTEN		0x14
#define IIC_STATUS		0x18
#define IIC_ADDR		0x1c
#define IIC_DATA		0x20
#define IIC_CTRL		0x24
#define IIC_CMD			0x28
#define IIC_SETUP		0x2c

#define IIC_ID_PRODUCT		0x2021u		/* ID[31:12] */

#define ST_FIFO_EMPTY		BIT(0)
#define ST_FIFO_FULL		BIT(1)
#define ST_ADDRHIT		BIT(3)
#define ST_ARB_LOSE		BIT(4)
#define ST_CMPL			BIT(9)
#define ST_ACK			BIT(10)
#define ST_BUSY			BIT(11)
#define ST_SCL			BIT(13)
#define ST_SDA			BIT(14)
#define ST_W1C			0x3f8u

#define CTRL_START		BIT(12)
#define CTRL_ADDR		BIT(11)
#define CTRL_DATA		BIT(10)
#define CTRL_STOP		BIT(9)
#define CTRL_READ		BIT(8)
#define CTRL_MAX_COUNT		255u		/* [7:0]; 0 would mean 256 */

#define CMD_ISSUE		1
#define CMD_CLEAR_FIFO		4
#define CMD_RESET		5

#define SETUP_ENABLE		BIT(0)
#define SETUP_MASTER		BIT(2)

/* AE350 hard GPIO */
#define GPIO_DATA_OUT		0x24
#define GPIO_DIR		0x28
#define GPIO_DOUT_CLEAR		0x2c
#define GPIO_DOUT_SET		0x30

#define MUX_BRANCHES		8

struct ae_i2c {
	struct device *dev;
	void __iomem *regs;
	struct i2c_adapter adap;
	u32 setup;
};

static u32 iic_read(struct ae_i2c *i2c, unsigned int reg)
{
	return readl(i2c->regs + reg);
}

static void iic_write(struct ae_i2c *i2c, unsigned int reg, u32 val)
{
	writel(val, i2c->regs + reg);
}

static void ae_i2c_reset(struct ae_i2c *i2c)
{
	iic_write(i2c, IIC_CMD, CMD_RESET);
	udelay(10);
	iic_write(i2c, IIC_INTEN, 0);
	iic_write(i2c, IIC_SETUP, i2c->setup);
	iic_write(i2c, IIC_STATUS, ST_W1C);
}

/* Wait for the bus to go idle after a STOP. */
static int ae_i2c_wait_idle(struct ae_i2c *i2c)
{
	u32 st;

	return readl_poll_timeout(i2c->regs + IIC_STATUS, st, !(st & ST_BUSY), 20, 5000);
}

/*
 * After a failed transaction: close it with a lone STOP phase when the bus is
 * still held, and reset the controller when that does not free it.
 */
static void ae_i2c_recover(struct ae_i2c *i2c)
{
	if (!(iic_read(i2c, IIC_STATUS) & ST_BUSY))
		return;
	iic_write(i2c, IIC_CMD, CMD_CLEAR_FIFO);
	iic_write(i2c, IIC_STATUS, ST_W1C);
	iic_write(i2c, IIC_CTRL, CTRL_STOP);
	iic_write(i2c, IIC_CMD, CMD_ISSUE);
	if (ae_i2c_wait_idle(i2c)) {
		dev_warn(i2c->dev, "bus stuck busy (status %#x): controller reset\n",
			 iic_read(i2c, IIC_STATUS));
		ae_i2c_reset(i2c);
	}
}

/*
 * One controller transaction. A NACKed address completes with ADDRHIT clear,
 * and the controller still sends the STOP when one was requested; without one
 * the bus stays held (BUSY) until ae_i2c_recover() closes it.
 */
static int ae_i2c_msg(struct ae_i2c *i2c, struct i2c_msg *msg, bool stop)
{
	bool rd = msg->flags & I2C_M_RD;
	unsigned int pos = 0, len = msg->len;
	/* 10 bit times per byte at >= 50 kHz, plus scheduling slack */
	unsigned long deadline = jiffies + msecs_to_jiffies(50 + len / 2);
	u32 st;

	iic_write(i2c, IIC_CMD, CMD_CLEAR_FIFO);
	iic_write(i2c, IIC_STATUS, ST_W1C);
	iic_write(i2c, IIC_ADDR, msg->addr);
	iic_write(i2c, IIC_CTRL, CTRL_START | CTRL_ADDR | (len ? CTRL_DATA : 0) |
		  (stop ? CTRL_STOP : 0) | (rd ? CTRL_READ : 0) | len);
	if (!rd)
		while (pos < len && !(iic_read(i2c, IIC_STATUS) & ST_FIFO_FULL))
			iic_write(i2c, IIC_DATA, msg->buf[pos++]);
	iic_write(i2c, IIC_CMD, CMD_ISSUE);

	for (;;) {
		bool progress = false;

		st = iic_read(i2c, IIC_STATUS);
		if (st & ST_ARB_LOSE)
			return -EAGAIN;
		if (rd) {
			while (pos < len && !(st & ST_FIFO_EMPTY)) {
				msg->buf[pos++] = iic_read(i2c, IIC_DATA);
				st = iic_read(i2c, IIC_STATUS);
				progress = true;
			}
		} else {
			while (pos < len && !(st & ST_FIFO_FULL)) {
				iic_write(i2c, IIC_DATA, msg->buf[pos++]);
				st = iic_read(i2c, IIC_STATUS);
				progress = true;
			}
		}
		/*
		 * Master mode: ADDRHIT (sticky) means the target ACKed its address.
		 * ACK only reflects the latest bit, which the master NACKs at the end
		 * of a read.
		 */
		if (st & ST_CMPL) {
			if (!(st & ST_ADDRHIT))
				return -ENXIO;
			if (!rd && len && !(st & ST_ACK))
				return -EIO;	/* a data byte was NACKed */
			/* a read may still have bytes in the FIFO */
			if (pos == len) {
				if (stop && ae_i2c_wait_idle(i2c))
					return -ETIMEDOUT;
				return 0;
			}
		}
		if (time_after(jiffies, deadline))
			return -ETIMEDOUT;
		if (!progress)
			usleep_range(60, 120);
	}
}

static int ae_i2c_xfer(struct i2c_adapter *adap, struct i2c_msg *msgs, int num)
{
	struct ae_i2c *i2c = i2c_get_adapdata(adap);
	int i, ret = 0;

	if (iic_read(i2c, IIC_STATUS) & ST_BUSY)
		ae_i2c_recover(i2c);
	for (i = 0; i < num; i++) {
		if (msgs[i].flags & (I2C_M_TEN | I2C_M_RECV_LEN | I2C_M_NOSTART))
			ret = -EOPNOTSUPP;
		else
			ret = ae_i2c_msg(i2c, &msgs[i], i == num - 1);
		if (ret)
			break;
	}
	if (ret) {
		if (ret != -ENXIO)
			dev_dbg(i2c->dev, "addr %#x msg %d: %d (status %#x)\n",
				msgs[i].addr, i, ret, iic_read(i2c, IIC_STATUS));
		ae_i2c_recover(i2c);
		return ret;
	}
	return num;
}

static u32 ae_i2c_func(struct i2c_adapter *adap)
{
	return I2C_FUNC_I2C | I2C_FUNC_SMBUS_EMUL;
}

static const struct i2c_algorithm ae_i2c_algo = {
	.master_xfer	= ae_i2c_xfer,
	.functionality	= ae_i2c_func,
};

/* A zero-length read would let an ACKing target drive SDA into the STOP. */
static const struct i2c_adapter_quirks ae_i2c_quirks = {
	.flags		= I2C_AQ_NO_ZERO_LEN_READ,
	.max_read_len	= CTRL_MAX_COUNT,
	.max_write_len	= CTRL_MAX_COUNT,
};

static int ae_i2c_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	unsigned int high, setup, spike, hold;
	u32 pclk, bus = I2C_MAX_STANDARD_MODE_FREQ;
	struct ae_i2c *i2c;
	u32 id;

	i2c = devm_kzalloc(dev, sizeof(*i2c), GFP_KERNEL);
	if (!i2c)
		return -ENOMEM;
	i2c->dev = dev;
	i2c->regs = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(i2c->regs))
		return PTR_ERR(i2c->regs);
	if (of_property_read_u32(dev->of_node, "riscv-mini,pclk-frequency", &pclk) ||
	    !pclk || pclk >= 1000000000)
		return dev_err_probe(dev, -EINVAL, "missing or bad riscv-mini,pclk-frequency\n");
	of_property_read_u32(dev->of_node, "clock-frequency", &bus);
	if (!bus || bus > I2C_MAX_FAST_MODE_FREQ)
		return dev_err_probe(dev, -EINVAL, "unsupported clock-frequency %u\n", bus);
	id = iic_read(i2c, IIC_ID);
	if (id >> 12 != IIC_ID_PRODUCT)
		return dev_err_probe(dev, -ENODEV, "unexpected ATCIIC100 id %#x\n", id);

	/*
	 * SCL high (and, with the 1:1 ratio, low) of half a bus period; data
	 * setup 250 ns, spike filter 50 ns, data hold 300 ns, as the BSP. The
	 * filter and hold stages lengthen the period: the bus runs a little
	 * slower than clock-frequency, never faster.
	 */
	high = DIV_ROUND_UP(pclk, 2 * bus);
	setup = DIV_ROUND_UP(pclk, 4000000);
	spike = DIV_ROUND_UP(pclk, 20000000);
	hold = DIV_ROUND_UP(3 * pclk, 10000000);	/* pclk < 1 GHz: fits u32 */
	if (high > 511 || setup > 31 || spike > 7 || hold > 31)
		return dev_err_probe(dev, -EINVAL, "pclk %u Hz out of the timing range\n", pclk);
	i2c->setup = setup << 24 | spike << 21 | hold << 16 | high << 4 | SETUP_MASTER | SETUP_ENABLE;
	ae_i2c_reset(i2c);

	i2c->adap.owner = THIS_MODULE;
	i2c->adap.algo = &ae_i2c_algo;
	i2c->adap.quirks = &ae_i2c_quirks;
	i2c->adap.dev.parent = dev;
	i2c->adap.dev.of_node = dev->of_node;
	i2c->adap.timeout = HZ;
	strscpy(i2c->adap.name, "AE350 ATCIIC100", sizeof(i2c->adap.name));
	i2c_set_adapdata(&i2c->adap, i2c);
	platform_set_drvdata(pdev, i2c);
	dev_info(dev, "ATCIIC100 id %#x, FIFO cfg %#x, SCL <= %u Hz\n", id,
		 iic_read(i2c, IIC_CFG), bus);
	return devm_i2c_add_adapter(dev, &i2c->adap);
}

static void ae_i2c_remove(struct platform_device *pdev)
{
	struct ae_i2c *i2c = platform_get_drvdata(pdev);

	/* devm removes the adapter after this; the controller is idle by then */
	iic_write(i2c, IIC_INTEN, 0);
}

static const struct of_device_id ae_i2c_of_match[] = {
	{ .compatible = "riscv-mini,ae350-i2c" },
	{ }
};
MODULE_DEVICE_TABLE(of, ae_i2c_of_match);

static struct platform_driver ae_i2c_driver = {
	.probe		= ae_i2c_probe,
	.remove		= ae_i2c_remove,
	.driver		= {
		.name		= "ae350-i2c",
		.of_match_table	= ae_i2c_of_match,
	},
};

/* ---------------------------------------------------------------- TWI mux */

struct ae_twi_mux {
	void __iomem *gpio;
	u32 mask;
	unsigned int shift;
	struct i2c_mux_core *muxc;
};

/* Called with the parent bus locked: no transaction is in flight. */
static int ae_twi_mux_select(struct i2c_mux_core *muxc, u32 chan)
{
	struct ae_twi_mux *mux = i2c_mux_priv(muxc);
	u32 want = (chan << mux->shift) & mux->mask;

	if ((readl(mux->gpio + GPIO_DATA_OUT) & mux->mask) == want)
		return 0;
	/* DoutClear/DoutSet touch only these bits; the bus is idle (high). */
	writel(mux->mask & ~want, mux->gpio + GPIO_DOUT_CLEAR);
	writel(want, mux->gpio + GPIO_DOUT_SET);
	if ((readl(mux->gpio + GPIO_DATA_OUT) & mux->mask) != want)
		return -EIO;
	udelay(2);
	return 0;
}

static int ae_twi_mux_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct device_node *parent_np, *child;
	struct i2c_adapter *parent;
	struct ae_twi_mux *mux;
	struct resource *res;
	struct i2c_mux_core *muxc;
	u32 shift, reg;
	int ret;

	if (of_property_read_u32(dev->of_node, "riscv-mini,select-shift", &shift) || shift > 29)
		return dev_err_probe(dev, -EINVAL, "missing or bad riscv-mini,select-shift\n");
	parent_np = of_parse_phandle(dev->of_node, "i2c-parent", 0);
	if (!parent_np)
		return dev_err_probe(dev, -ENODEV, "missing i2c-parent\n");
	parent = of_get_i2c_adapter_by_node(parent_np);
	of_node_put(parent_np);
	if (!parent)
		return -EPROBE_DEFER;

	muxc = i2c_mux_alloc(parent, dev, MUX_BRANCHES, sizeof(*mux), 0, ae_twi_mux_select, NULL);
	if (!muxc) {
		ret = -ENOMEM;
		goto err_put;
	}
	mux = i2c_mux_priv(muxc);
	mux->muxc = muxc;
	mux->shift = shift;
	mux->mask = (MUX_BRANCHES - 1) << shift;
	/*
	 * The GPIO block also carries the LEDs and keys: map it without claiming
	 * the region, and touch only the select bits (DoutClear/DoutSet).
	 */
	res = platform_get_resource(pdev, IORESOURCE_MEM, 0);
	if (!res) {
		ret = -EINVAL;
		goto err_put;
	}
	mux->gpio = devm_ioremap(dev, res->start, resource_size(res));
	if (!mux->gpio) {
		ret = -ENOMEM;
		goto err_put;
	}
	writel(readl(mux->gpio + GPIO_DIR) | mux->mask, mux->gpio + GPIO_DIR);
	platform_set_drvdata(pdev, mux);

	for_each_available_child_of_node(dev->of_node, child) {
		if (of_property_read_u32(child, "reg", &reg) || reg >= MUX_BRANCHES)
			continue;
		ret = i2c_mux_add_adapter(muxc, 0, reg);
		if (ret) {
			of_node_put(child);
			goto err_del;
		}
	}
	dev_info(dev, "TWI mux on %s, select GPIO bits %u-%u\n", dev_name(&parent->dev),
		 shift, shift + 2);
	return 0;

err_del:
	i2c_mux_del_adapters(muxc);
err_put:
	i2c_put_adapter(parent);
	return ret;
}

static void ae_twi_mux_remove(struct platform_device *pdev)
{
	struct ae_twi_mux *mux = platform_get_drvdata(pdev);

	i2c_mux_del_adapters(mux->muxc);
	i2c_put_adapter(mux->muxc->parent);
}

static const struct of_device_id ae_twi_mux_of_match[] = {
	{ .compatible = "riscv-mini,ae350-twi-mux" },
	{ }
};
MODULE_DEVICE_TABLE(of, ae_twi_mux_of_match);

static struct platform_driver ae_twi_mux_driver = {
	.probe		= ae_twi_mux_probe,
	.remove		= ae_twi_mux_remove,
	.driver		= {
		.name		= "ae350-twi-mux",
		.of_match_table	= ae_twi_mux_of_match,
	},
};

static struct platform_driver *const ae_i2c_drivers[] = {
	&ae_i2c_driver,
	&ae_twi_mux_driver,
};

static int __init ae_i2c_init(void)
{
	return platform_register_drivers(ae_i2c_drivers, ARRAY_SIZE(ae_i2c_drivers));
}
module_init(ae_i2c_init);

static void __exit ae_i2c_exit(void)
{
	platform_unregister_drivers(ae_i2c_drivers, ARRAY_SIZE(ae_i2c_drivers));
}
module_exit(ae_i2c_exit);

MODULE_DESCRIPTION("riscv-mini AE350 ATCIIC100 I2C master and Dock TWI mux");
MODULE_LICENSE("GPL");
