/* HDMI capture fixture: 1 kHz left, 500 Hz right, alternating one second
 * of tone and one second of mute. Both channels stop after 90 seconds. */
#include "ae350_address_map.h"
#include "ae350_audio.h"
#include "ae350_video.h"

#define BLOCK 96u
static uint32_t pcm[BLOCK];

static void uart_text(const char *text) {
    volatile uint32_t *uart = (volatile uint32_t *)(uintptr_t)AE350_UART_BASE;
    while (*text) {
        while (!(uart[0x34 / 4] & 0x20u)) {}
        uart[0x20 / 4] = (uint8_t)*text++;
    }
}

static void uart_hex(uint32_t value) {
    for (int shift = 28; shift >= 0; shift -= 4) {
        char digit[2] = {"0123456789abcdef"[(value >> shift) & 15], 0};
        uart_text(digit);
    }
}

int main(void) {
    __asm__ volatile("csrw 0x7cc, 23\ncsrs 0x7ca, 3" ::: "memory");
    if (hdmi_tx_init() || ae350_video_enable(1)) {
        uart_text("HDMI AUDIO INIT FAILED\r\n");
        return 1;
    }
    for (unsigned i = 0; i < BLOCK; ++i) {
        uint32_t l = i % 48 < 24 ? 0x1800u : 0xe800u;
        uint32_t r = i < 48 ? 0x1000u : 0xf000u;
        pcm[i] = l | (r << 16);
    }
    unsigned pos = 0, elapsed = 0, seconds = 0;
    for (unsigned i = 0; i < 4; ++i) {
        unsigned n;
        if (hdmi_tx_write(pcm, BLOCK, &n))
            return 2;
    }
    hdmi_tx_start(0);
    uart_text("HDMI AUDIO START\r\n");
    while (seconds < 90) {
        unsigned n;
        hdmi_tx_write(pcm + pos, BLOCK - pos, &n);
        pos = (pos + n) % BLOCK;
        elapsed += n;
        if (elapsed >= 48000) {
            elapsed -= 48000;
            hdmi_tx_mute(++seconds & 1u);
            uart_text(seconds & 1u ? "M" : "T");
        }
    }
    volatile uint32_t *regs = (volatile uint32_t *)(uintptr_t)(AE350_AUDIO_BASE + 0x100);
    uint32_t played = regs[AUDIO_PLAYED / 4];
    uint32_t underruns = regs[AUDIO_UNDERRUN / 4];
    hdmi_tx_stop();
    uart_text("\r\nHDMI AUDIO DONE played=");
    uart_hex(played);
    uart_text(" underruns=");
    uart_hex(underruns);
    uart_text(played >= 90u * 48000u - 512u && !underruns ? " PASS\r\n" : " FAIL\r\n");
    for (;;) __asm__ volatile("wfi");
}
