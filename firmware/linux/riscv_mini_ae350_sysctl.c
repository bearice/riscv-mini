// SPDX-License-Identifier: GPL-2.0
/*
 * riscv-mini AE350 system control page: watchdog and system restart.
 *
 * Both reset the whole board the way the RESET key does: the fabric PLL
 * (AE350 core, every fabric peripheral), the DDR PLL (the DDR controller
 * freezes and resumes; the CPU waits until DDR is back) and the router PLL
 * are held in reset; the FPGA keeps its configuration. The watchdog counts
 * milliseconds and is off after every reset. U-Boot may arm it before it
 * starts the kernel; a running watchdog is then kept alive by the watchdog
 * core until user space opens /dev/watchdog (WATCHDOG_HANDLE_BOOT_ENABLED,
 * bounded by WATCHDOG_OPEN_TIMEOUT).
 *
 * The restart op is the system restart handler, so reboot(2) resets the
 * board without an SBI reset device. The cause of the last reset is in
 * /sys/class/watchdog/watchdogN/reset_cause; a watchdog reset also sets
 * WDIOF_CARDRESET in bootstatus.
 */
#include <linux/delay.h>
#include <linux/io.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/watchdog.h>

#define SYSCTL_ID		0x00
#define SYSCTL_CAP		0x08
#define SYSCTL_WDT_CTRL		0x10
#define SYSCTL_WDT_TIMEOUT	0x14
#define SYSCTL_WDT_KICK		0x18
#define SYSCTL_WDT_REMAINING	0x1c
#define SYSCTL_RESET		0x20
#define SYSCTL_RESET_CAUSE	0x24

#define SYSCTL_ID_VALUE		0xae350704
#define SYSCTL_CAP_WATCHDOG	BIT(0)
#define SYSCTL_CAP_RESET	BIT(1)
#define SYSCTL_KICK_KEY		0x6b69636b
#define SYSCTL_RESET_KEY	0x72737421
#define SYSCTL_TIMEOUT_MAX_MS	0xffffff

#define DEFAULT_TIMEOUT		30

static bool nowayout = WATCHDOG_NOWAYOUT;
module_param(nowayout, bool, 0);
MODULE_PARM_DESC(nowayout, "Watchdog cannot be stopped once started");

static unsigned int timeout;
module_param(timeout, uint, 0);
MODULE_PARM_DESC(timeout, "Watchdog timeout in seconds (default from the device tree, else 30)");

static const char *const causes[] = { "power-on", "reset-key", "watchdog", "software" };

struct ae350_sysctl {
	void __iomem *base;
	struct watchdog_device wdd;
	u32 cause;
};

static void sysctl_set_timeout_ms(struct ae350_sysctl *sc, unsigned int seconds)
{
	writel(min_t(u32, seconds * 1000u, SYSCTL_TIMEOUT_MAX_MS), sc->base + SYSCTL_WDT_TIMEOUT);
}

static int sysctl_wdt_start(struct watchdog_device *wdd)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	sysctl_set_timeout_ms(sc, wdd->timeout);
	writel(1, sc->base + SYSCTL_WDT_CTRL);
	return 0;
}

static int sysctl_wdt_stop(struct watchdog_device *wdd)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	writel(0, sc->base + SYSCTL_WDT_CTRL);
	return 0;
}

static int sysctl_wdt_ping(struct watchdog_device *wdd)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	writel(SYSCTL_KICK_KEY, sc->base + SYSCTL_WDT_KICK);
	return 0;
}

static int sysctl_wdt_set_timeout(struct watchdog_device *wdd, unsigned int t)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	wdd->timeout = t;
	/* A TIMEOUT write also reloads the counter. */
	sysctl_set_timeout_ms(sc, t);
	return 0;
}

static unsigned int sysctl_wdt_get_timeleft(struct watchdog_device *wdd)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	return readl(sc->base + SYSCTL_WDT_REMAINING) / 1000;
}

static int sysctl_restart(struct watchdog_device *wdd, unsigned long action, void *data)
{
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	writel(SYSCTL_RESET_KEY, sc->base + SYSCTL_RESET);
	/* The reset generator holds the PLLs within microseconds. */
	mdelay(100);
	return 0;
}

static const struct watchdog_info sysctl_wdt_info = {
	.identity = "riscv-mini AE350 sysctl watchdog",
	.options = WDIOF_SETTIMEOUT | WDIOF_KEEPALIVEPING | WDIOF_MAGICCLOSE | WDIOF_CARDRESET,
};

static const struct watchdog_ops sysctl_wdt_ops = {
	.owner = THIS_MODULE,
	.start = sysctl_wdt_start,
	.stop = sysctl_wdt_stop,
	.ping = sysctl_wdt_ping,
	.set_timeout = sysctl_wdt_set_timeout,
	.get_timeleft = sysctl_wdt_get_timeleft,
	.restart = sysctl_restart,
};

static ssize_t reset_cause_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct watchdog_device *wdd = dev_get_drvdata(dev);
	struct ae350_sysctl *sc = watchdog_get_drvdata(wdd);

	return sysfs_emit(buf, "%s\n", causes[sc->cause & 3]);
}
static DEVICE_ATTR_RO(reset_cause);

static struct attribute *sysctl_wdt_attrs[] = {
	&dev_attr_reset_cause.attr,
	NULL,
};
ATTRIBUTE_GROUPS(sysctl_wdt);

static int ae350_sysctl_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct ae350_sysctl *sc;
	u32 id, cap;
	int ret;

	sc = devm_kzalloc(dev, sizeof(*sc), GFP_KERNEL);
	if (!sc)
		return -ENOMEM;
	sc->base = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(sc->base))
		return PTR_ERR(sc->base);
	id = readl(sc->base + SYSCTL_ID);
	cap = readl(sc->base + SYSCTL_CAP);
	if (id != SYSCTL_ID_VALUE || (cap & (SYSCTL_CAP_WATCHDOG | SYSCTL_CAP_RESET)) !=
	    (SYSCTL_CAP_WATCHDOG | SYSCTL_CAP_RESET)) {
		dev_err(dev, "no system control page (id %08x cap %x)\n", id, cap);
		return -ENODEV;
	}
	sc->cause = readl(sc->base + SYSCTL_RESET_CAUSE) & 3;

	sc->wdd.info = &sysctl_wdt_info;
	sc->wdd.ops = &sysctl_wdt_ops;
	sc->wdd.parent = dev;
	sc->wdd.groups = sysctl_wdt_groups;
	sc->wdd.min_timeout = 1;
	sc->wdd.max_hw_heartbeat_ms = SYSCTL_TIMEOUT_MAX_MS;
	sc->wdd.timeout = DEFAULT_TIMEOUT;
	sc->wdd.bootstatus = sc->cause == 2 ? WDIOF_CARDRESET : 0;
	watchdog_set_drvdata(&sc->wdd, sc);
	watchdog_init_timeout(&sc->wdd, timeout, dev);
	watchdog_set_nowayout(&sc->wdd, nowayout);
	/*
	 * The only whole-board reset: it must win over SBI SRST (192), which on
	 * this SoC could at most reset the CPU while fabric DMA and DDR run on.
	 */
	watchdog_set_restart_priority(&sc->wdd, 255);
	/*
	 * No watchdog_stop_on_reboot(): every reset clears the watchdog anyway,
	 * and keeping it running covers a hang in device_shutdown() between the
	 * reboot notifiers and the restart handler.
	 */
	watchdog_stop_on_unregister(&sc->wdd);

	if (readl(sc->base + SYSCTL_WDT_CTRL) & 1) {
		/* Armed by the boot loader: keep its timeout and keep it alive. */
		u32 ms = readl(sc->base + SYSCTL_WDT_TIMEOUT);

		sc->wdd.timeout = max_t(u32, ms / 1000, 1);
		set_bit(WDOG_HW_RUNNING, &sc->wdd.status);
		sysctl_wdt_ping(&sc->wdd);
	}

	ret = devm_watchdog_register_device(dev, &sc->wdd);
	if (ret)
		return ret;
	platform_set_drvdata(pdev, sc);
	dev_info(dev, "watchdog %us%s, system restart; last reset: %s\n", sc->wdd.timeout,
		 test_bit(WDOG_HW_RUNNING, &sc->wdd.status) ? " (running)" : "", causes[sc->cause]);
	return 0;
}

static const struct of_device_id ae350_sysctl_of_match[] = {
	{ .compatible = "riscv-mini,ae350-sysctl" },
	{ }
};
MODULE_DEVICE_TABLE(of, ae350_sysctl_of_match);

static struct platform_driver ae350_sysctl_driver = {
	.probe = ae350_sysctl_probe,
	.driver = {
		.name = "riscv-mini-ae350-sysctl",
		.of_match_table = ae350_sysctl_of_match,
	},
};
module_platform_driver(ae350_sysctl_driver);

MODULE_DESCRIPTION("riscv-mini AE350 system control: watchdog and restart");
MODULE_LICENSE("GPL");
