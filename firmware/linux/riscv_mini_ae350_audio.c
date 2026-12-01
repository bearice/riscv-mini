// SPDX-License-Identifier: GPL-2.0
/* Two independently clocked-out PCM FIFOs on the AE350 fabric audio page. */
#include <linux/hrtimer.h>
#include <linux/io.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <sound/control.h>
#include <sound/core.h>
#include <sound/pcm.h>

#define CONTROL 0x0c
#define STATUS  0x10
#define PLAYED  0x30
#define UNDERRUN 0x34
#define RUN BIT(0)
#define MUTE BIT(1)
#define CLEAR BIT(3)

struct ae350_output {
	void __iomem *regs, *data;
	struct hrtimer timer;
	struct snd_pcm_substream *stream;
	snd_pcm_uframes_t submitted, position;
	u32 previous, notified;
	spinlock_t control_lock;
	bool running, muted;
};

static const struct snd_pcm_hardware hw = {
	.info = SNDRV_PCM_INFO_INTERLEAVED | SNDRV_PCM_INFO_MMAP |
		SNDRV_PCM_INFO_MMAP_VALID | SNDRV_PCM_INFO_NO_REWINDS | SNDRV_PCM_INFO_PAUSE,
	.formats = SNDRV_PCM_FMTBIT_S16_LE, .rates = SNDRV_PCM_RATE_48000,
	.rate_min = 48000, .rate_max = 48000, .channels_min = 2, .channels_max = 2,
	.buffer_bytes_max = 65536, .period_bytes_min = 1024,
	.period_bytes_max = 16384, .periods_min = 2, .periods_max = 16,
};

static void control(struct ae350_output *out, bool run, bool clear)
{
	unsigned long flags;

	spin_lock_irqsave(&out->control_lock, flags);
	out->running = run;
	writel((run ? RUN : 0) | (out->muted ? MUTE : 0) | (clear ? CLEAR : 0),
	       out->regs + CONTROL);
	spin_unlock_irqrestore(&out->control_lock, flags);
}

/* Called with the ALSA stream lock. Only submit committed application frames. */
static void fill(struct ae350_output *out)
{
	struct snd_pcm_runtime *r = out->stream->runtime;
	snd_pcm_uframes_t end = READ_ONCE(r->control->appl_ptr);
	u32 *pcm = (u32 *)r->dma_area;

	while (out->submitted != end && (readl(out->regs + STATUS) & 1)) {
		writel(pcm[out->submitted % r->buffer_size], out->data);
		if (++out->submitted == r->boundary)
			out->submitted = 0;
	}
}

static enum hrtimer_restart tick(struct hrtimer *timer)
{
	struct ae350_output *out = container_of(timer, struct ae350_output, timer);
	struct snd_pcm_substream *s = out->stream;
	unsigned long flags;
	u32 played;

	snd_pcm_stream_lock_irqsave(s, flags);
	if (out->running) {
		played = readl(out->regs + PLAYED);
		if (played - out->notified >= s->runtime->period_size ||
		    readl(out->regs + UNDERRUN)) {
			out->notified = played;
			snd_pcm_period_elapsed_under_stream_lock(s);
		}
		if (out->running && readl(out->regs + UNDERRUN))
			snd_pcm_stop(s, SNDRV_PCM_STATE_XRUN);
		if (out->running)
			fill(out);
	}
	if (!out->running) {
		snd_pcm_stream_unlock_irqrestore(s, flags);
		return HRTIMER_NORESTART;
	}
	hrtimer_forward_now(timer, ms_to_ktime(1));
	snd_pcm_stream_unlock_irqrestore(s, flags);
	return HRTIMER_RESTART;
}

static int pcm_open(struct snd_pcm_substream *s)
{
	struct ae350_output *out = snd_pcm_substream_chip(s);

	s->runtime->hw = hw;
	out->stream = s;
	return snd_pcm_hw_constraint_integer(s->runtime, SNDRV_PCM_HW_PARAM_PERIODS);
}

static int sync_stop(struct snd_pcm_substream *s)
{
	struct ae350_output *out = snd_pcm_substream_chip(s);

	hrtimer_cancel(&out->timer);
	return 0;
}

static int prepare(struct snd_pcm_substream *s)
{
	struct ae350_output *out = snd_pcm_substream_chip(s);

	control(out, false, true);
	out->submitted = 0;
	out->position = 0;
	out->previous = out->notified = 0;
	return 0;
}

static int trigger(struct snd_pcm_substream *s, int cmd)
{
	struct ae350_output *out = snd_pcm_substream_chip(s);

	switch (cmd) {
	case SNDRV_PCM_TRIGGER_START:
	case SNDRV_PCM_TRIGGER_PAUSE_RELEASE:
		fill(out);
		control(out, true, false);
		hrtimer_start(&out->timer, ms_to_ktime(1), HRTIMER_MODE_REL);
		return 0;
	case SNDRV_PCM_TRIGGER_STOP:
	case SNDRV_PCM_TRIGGER_PAUSE_PUSH:
		control(out, false, false);
		return 0;
	default:
		return -EINVAL;
	}
}

static snd_pcm_uframes_t pointer(struct snd_pcm_substream *s)
{
	struct ae350_output *out = snd_pcm_substream_chip(s);
	u32 count = readl(out->regs + PLAYED);
	u32 delta = count - out->previous;

	out->previous = count;
	out->position = (out->position + delta) % s->runtime->buffer_size;
	return out->position;
}

static const struct snd_pcm_ops ops = {
	.open = pcm_open, .close = sync_stop, .sync_stop = sync_stop,
	.ioctl = snd_pcm_lib_ioctl, .prepare = prepare, .trigger = trigger, .pointer = pointer,
};

static int switch_get(struct snd_kcontrol *k, struct snd_ctl_elem_value *v)
{
	struct ae350_output *out = snd_kcontrol_chip(k);

	v->value.integer.value[0] = !READ_ONCE(out->muted);
	return 0;
}

static int switch_put(struct snd_kcontrol *k, struct snd_ctl_elem_value *v)
{
	struct ae350_output *out = snd_kcontrol_chip(k);
	bool mute = !v->value.integer.value[0], changed;
	unsigned long flags;

	spin_lock_irqsave(&out->control_lock, flags);
	changed = mute != out->muted;
	out->muted = mute;
	writel((out->running ? RUN : 0) | (mute ? MUTE : 0), out->regs + CONTROL);
	spin_unlock_irqrestore(&out->control_lock, flags);
	return changed;
}

static int probe(struct platform_device *pdev)
{
	static const char * const names[] = { "PT8211", "HDMI" };
	struct snd_card *card;
	struct ae350_output *outputs;
	void __iomem *regs, *analog_data;
	int ret, i;

	regs = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(regs))
		return PTR_ERR(regs);
	analog_data = devm_platform_ioremap_resource(pdev, 1);
	if (IS_ERR(analog_data))
		return PTR_ERR(analog_data);
	ret = snd_devm_card_new(&pdev->dev, -1, "AE350", THIS_MODULE,
				2 * sizeof(*outputs), &card);
	if (ret)
		return ret;
	outputs = card->private_data;
	strscpy(card->driver, "AE350");
	strscpy(card->shortname, "AE350 audio");
	strscpy(card->longname, "AE350 PT8211 and HDMI playback");
	for (i = 0; i < ARRAY_SIZE(names); i++) {
		struct ae350_output *out = &outputs[i];
		struct snd_pcm *pcm;
		struct snd_kcontrol_new sw = {
			.iface = SNDRV_CTL_ELEM_IFACE_MIXER,
			.name = i ? "HDMI Playback Switch" : "PT8211 Playback Switch",
			.info = snd_ctl_boolean_mono_info, .get = switch_get, .put = switch_put,
		};

		out->regs = regs + i * 0x100;
		out->data = i ? out->regs + 0x48 : analog_data;
		spin_lock_init(&out->control_lock);
		hrtimer_setup(&out->timer, tick, CLOCK_MONOTONIC, HRTIMER_MODE_REL);
		control(out, false, true);
		ret = snd_pcm_new(card, names[i], i, 1, 0, &pcm);
		if (ret)
			return ret;
		pcm->private_data = out;
		strscpy(pcm->name, names[i]);
		snd_pcm_set_ops(pcm, SNDRV_PCM_STREAM_PLAYBACK, &ops);
		ret = snd_pcm_set_managed_buffer_all(pcm, SNDRV_DMA_TYPE_VMALLOC,
						     NULL, 65536, 65536);
		if (ret)
			return ret;
		ret = snd_ctl_add(card, snd_ctl_new1(&sw, out));
		if (ret)
			return ret;
	}
	return snd_card_register(card);
}

static const struct of_device_id match[] = {
	{ .compatible = "riscv-mini,ae350-dual-playback" }, {}
};

static struct platform_driver ae350_audio_driver = {
	.probe = probe,
	.driver = { .name = "ae350-audio", .of_match_table = match, .suppress_bind_attrs = true },
};
builtin_platform_driver(ae350_audio_driver);
