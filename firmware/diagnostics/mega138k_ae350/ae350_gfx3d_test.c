/* AE350 GFX3D v2 DMA command-list board self-test.
 * Exercises:
 *   - CSR VERSION == 2 and ERR_PARAM rejection on unaligned/zero CMD_BYTES
 *   - T0: Golden 64B CMD_TRAP_RGB self-test + RGB565 & XRGB8888 rendering
 *   - T1: CMD_LOAD_TMEM (16x16 RGB565) + perspective CMD_TRAP_TEX left-clip split
 *   - T2: Single-submission Clear Barrier (tri A -> partial clear -> tri B)
 *   - T3: CMD_BLIT_RGB565 unaligned copy + sentinel preservation
 * Writes compact status to AE350_RESULTS_BASE and prints detailed status to UART.
 */
#include <stdint.h>
#include "ae350_address_map.h"
#include "ae350_dma.h"
#include "ae350_gfx2d.h"
#include "ae350_gfx3d.h"

#define RES          ((volatile uint32_t *)(uintptr_t)AE350_RESULTS_BASE)
#define UART_THR_REG (*(volatile uint32_t *)(uintptr_t)(AE350_UART_BASE + 0x20u))
#define UART_LSR_REG (*(volatile uint32_t *)(uintptr_t)(AE350_UART_BASE + 0x34u))

#define FB565_ADDR   AE350_DIAG_VIDEO_FB0
#define FB32_ADDR    (AE350_DIAG_VIDEO_FB0 + 0x00100000u)
#define ZBUF_ADDR    AE350_DIAG_VIDEO_FB1
#define BLIT_ADDR    (AE350_DIAG_VIDEO_FB1 + 0x00100000u)
#define TEX_ADDR     (AE350_DIAG_VIDEO_FB1 + 0x00200000u)
#define CMD_ADDR     (AE350_DIAG_VIDEO_FB1 + 0x00300000u)
#define CMD_CAP      0x00080000u

static void uart_putc(char c) {
    while ((UART_LSR_REG & 0x20u) == 0u) {}
    UART_THR_REG = (uint32_t)(uint8_t)c;
}

static void uart_puts(const char *s) {
    while (*s) {
        if (*s == '\n') uart_putc('\r');
        uart_putc(*s++);
    }
}

static void uart_drain(void) {
    while ((UART_LSR_REG & 0x40u) == 0u) {}
}

static void uart_put_hex(uint32_t v) {
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = 28; i >= 0; i -= 4) {
        uart_putc(hex[(v >> i) & 0xFu]);
    }
}

static void uart_put_dec(uint32_t v) {
    char buf[12];
    int n = 0;
    if (v == 0u) {
        uart_putc('0');
        return;
    }
    while (v > 0u) {
        buf[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    while (n > 0) uart_putc(buf[--n]);
}

static uint64_t rd_cycle64(void) {
    uint32_t hi0, lo, hi1;
    do {
        __asm__ volatile("csrr %0, 0xc80" : "=r"(hi0));
        __asm__ volatile("csrr %0, 0xc00" : "=r"(lo));
        __asm__ volatile("csrr %0, 0xc80" : "=r"(hi1));
    } while (hi0 != hi1);
    return ((uint64_t)hi1 << 32) | lo;
}

static uint16_t rgb888_to_565(uint32_t r, uint32_t g, uint32_t b) {
    return (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
}

__attribute__((noreturn)) void trap_report(
    unsigned cause, unsigned pc, unsigned value, unsigned ra, unsigned sp) {
    RES[11] = 0x80000000u | cause;
    RES[12] = pc;
    RES[13] = value;
    RES[14] = ra;
    RES[15] = sp;
    uart_puts("\nGFX3D_V2_BOARD_TEST TRAP cause=");
    uart_put_hex(cause);
    uart_puts(" pc=");
    uart_put_hex(pc);
    uart_puts("\n");
    uart_drain();
    for (;;) __asm__ volatile("wfi");
}

static void fill_golden_raw(Ae350G3dTrapRaw *t, uint8_t z_cfg) {
    t->is_tex = 0u;
    t->gouraud_en = 1u;
    t->persp_en = 0u;
    t->ov_z_cfg = 1u;
    t->ov_tex_cfg = 0u;
    t->alpha_const = 0xFFu;
    t->z_cfg = z_cfg;
    t->tex_cfg = 0u;
    t->y_start = 10u;
    t->y_count = 4u;
    t->xL_start = (int32_t)0x0010FFFFu;
    t->dxL_dy   = (int32_t)0xFFFF8000u;
    t->xR_start = (int32_t)0x0013FFFFu;
    t->dxR_dy   = (int32_t)0x00004000u;
    t->z_init   = 0x03E80000u;
    t->dz_dx    = (int32_t)(16 * 65536);
    t->dz_step0 = (int32_t)(-24 * 65536);
    t->r_init   = 200 * 2048; t->g_init   = 100 * 2048; t->b_init   = 50 * 2048;
    t->dr_dx    = -4 * 2048;  t->dg_dx    = 5 * 1024;   t->db_dx    = 1 * 2048;
    t->dr_step0 = 6 * 2048;   t->dg_step0 = -4 * 2048;  t->db_step0 = 2 * 2048;
    t->s_init = t->ds_dx = t->ds_step0 = 0;
    t->t_init = t->dt_dx = t->dt_step0 = 0;
    t->q_init = 0x40000000u; t->dq_dx = t->dq_step0 = 0;
}

static uint32_t g_fail_mask = 0u;
static uint32_t g_first_tag = 0u;
static uint32_t g_first_exp = 0u;
static uint32_t g_first_got = 0u;

static void record_fail(uint32_t bit, uint32_t tag, uint32_t exp, uint32_t got) {
    g_fail_mask |= (1u << bit);
    if (g_first_tag == 0u) {
        g_first_tag = tag;
        g_first_exp = exp;
        g_first_got = got;
    }
}

static void print_summary(
    uint32_t ver, uint32_t err_ok, uint32_t t0_pix, uint32_t t0_cyc,
    uint32_t t1_pix, uint32_t t2_cyc, uint32_t t3_cyc) {
    uart_puts("GFX3D_V2 ver="); uart_put_dec(ver);
    uart_puts(" err_param="); uart_put_dec(err_ok);
    uart_puts(" t0_pix="); uart_put_dec(t0_pix);
    uart_puts(" t0_cyc="); uart_put_dec(t0_cyc);
    uart_puts(" t1_pix="); uart_put_dec(t1_pix);
    uart_puts(" t2_cyc="); uart_put_dec(t2_cyc);
    uart_puts(" t3_cyc="); uart_put_dec(t3_cyc);
    uart_puts(" fails="); uart_put_hex(g_fail_mask);
    uart_puts("\n");
    if (g_fail_mask == 0u) {
        uart_puts("GFX3D_V2_BOARD_TEST PASS\n");
    } else {
        uart_puts("GFX3D_V2_BOARD_TEST FAIL tag="); uart_put_hex(g_first_tag);
        uart_puts(" exp="); uart_put_hex(g_first_exp);
        uart_puts(" got="); uart_put_hex(g_first_got);
        uart_puts("\n");
    }
    uart_drain();
}

int main(void) {
    __asm__ volatile("csrw 0x7cc,%0\ncsrs 0x7ca,%1" :: "r"(23), "r"(3) : "memory");
    ae350_dma_sync_for_cpu(FB565_ADDR, 128u * 32u);
    ae350_dma_sync_for_cpu(FB32_ADDR, 256u * 32u);
    ae350_dma_sync_for_cpu(ZBUF_ADDR, 128u * 16u);
    for (unsigned i = 0; i < 16u; i++) RES[i] = 0u;
    RES[0] = 0xC3900000u;

    ae350_gfx2d_probe();
    ae350_gfx3d_init();

    Ae350G3dCmdBuf cb;
    uint32_t ver = ae350_gfx3d_version();
    if (ver != AE350_G3D_ABI_VERSION) {
        record_fail(0u, 0x0100u, AE350_G3D_ABI_VERSION, ver);
    }

    /* Hardware ERR_PARAM check: unaligned CMD_BYTES=16 submitted straight to CSRs */
    uint32_t err_ok = 0u;
    {
        ae350_gfx3d_wait(0x100000u);
        AE350_G3D_CMD_ADDR = CMD_ADDR;
        AE350_G3D_CMD_BYTES = 16u;
        __asm__ volatile("fence rw,rw" ::: "memory");
        AE350_G3D_CTRL = 1u;
        int rc = ae350_gfx3d_wait(0x100000u);
        if (rc == -2) {
            err_ok = 1u;
        } else {
            record_fail(1u, 0x0200u, (uint32_t)-2, (uint32_t)rc);
        }
    }

    /* T0: Golden 64B self-test + RGB565 & XRGB8888 rendering */
    uint32_t t0_pix = 0u, t0_cyc = 0u;
    {
        int gok = ae350_g3d_self_test_golden_64b(0);
        if (gok != 0) {
            record_fail(2u, 0x0300u, 0u, (uint32_t)gok);
        }

        Ae350G3dTrapRaw trap;
        fill_golden_raw(&trap, AE350_G3D_COLOR_WRITE_EN);

        /* T0a: RGB565 (64x32, stride=128) */
        ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)CMD_ADDR, CMD_CAP);
        ae350_g3d_emit_set_target(&cb, FB565_ADDR, 128u, 64u, 32u, AE350_G3D_FMT_RGB565,
                                  0u, 0u, AE350_G3D_COLOR_WRITE_EN, 0u, 0xFF000000u);
        ae350_g3d_emit_clear(&cb, 0u, 0u, 64u, 32u, 0u, 0xFFFFu, 1, 0);
        ae350_g3d_emit_trap_raw(&cb, &trap);
        ae350_g3d_emit_end(&cb);

        int rc = ae350_gfx3d_submit_cmdlist(CMD_ADDR, ae350_g3d_cmdbuf_bytes(&cb), 0x400000u);
        if (rc != 0) {
            record_fail(2u, 0x0301u, 0u, (uint32_t)rc);
        } else {
            t0_pix = ae350_gfx3d_pixels_out();
            t0_cyc = ae350_gfx3d_cycles();
            if (t0_pix != 21u) record_fail(2u, 0x0302u, 21u, t0_pix);
            if (t0_cyc == 0u)  record_fail(2u, 0x0303u, 1u, 0u);

            ae350_dma_sync_for_cpu(FB565_ADDR, 128u * 32u);
            volatile const uint16_t *fb16 = (volatile const uint16_t *)(uintptr_t)FB565_ADDR;
            uint16_t p16_10 = fb16[10u * 64u + 16u];
            uint16_t p15_12 = fb16[12u * 64u + 15u];
            uint16_t p15_13 = fb16[13u * 64u + 15u];
            uint16_t p14_13 = fb16[13u * 64u + 14u];
            if (p16_10 != rgb888_to_565(200u, 100u, 50u)) {
                record_fail(2u, 0x0310u, rgb888_to_565(200u, 100u, 50u), p16_10);
            }
            if (p15_12 != rgb888_to_565(208u, 95u, 55u)) {
                record_fail(2u, 0x0311u, rgb888_to_565(208u, 95u, 55u), p15_12);
            }
            if (p15_13 != rgb888_to_565(210u, 93u, 58u)) {
                record_fail(2u, 0x0312u, rgb888_to_565(210u, 93u, 58u), p15_13);
            }
            if (p14_13 != 0u) {
                record_fail(2u, 0x0313u, 0u, p14_13);
            }
        }

        /* T0b: XRGB8888 (64x32, stride=256) */
        ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)CMD_ADDR, CMD_CAP);
        ae350_g3d_emit_set_target(&cb, FB32_ADDR, 256u, 64u, 32u, AE350_G3D_FMT_XRGB8888,
                                  0u, 0u, AE350_G3D_COLOR_WRITE_EN, 0u, 0xFF000000u);
        ae350_g3d_emit_clear(&cb, 0u, 0u, 64u, 32u, 0u, 0xFFFFu, 1, 0);
        ae350_g3d_emit_trap_raw(&cb, &trap);
        ae350_g3d_emit_end(&cb);

        rc = ae350_gfx3d_submit_cmdlist(CMD_ADDR, ae350_g3d_cmdbuf_bytes(&cb), 0x400000u);
        if (rc != 0) {
            record_fail(2u, 0x0320u, 0u, (uint32_t)rc);
        } else {
            ae350_dma_sync_for_cpu(FB32_ADDR, 256u * 32u);
            volatile const uint32_t *fb32 = (volatile const uint32_t *)(uintptr_t)FB32_ADDR;
            uint32_t q16_10 = fb32[10u * 64u + 16u];
            uint32_t q15_13 = fb32[13u * 64u + 15u];
            if (q16_10 != 0xFFC86432u) record_fail(2u, 0x0321u, 0xFFC86432u, q16_10);
            if (q15_13 != 0xFFD25D3Au) record_fail(2u, 0x0322u, 0xFFD25D3Au, q15_13);
        }
    }

    /* T1: CMD_LOAD_TMEM (16x16 RGB565) + perspective CMD_TRAP_TEX crossing clip_x0=0 */
    uint32_t t1_pix = 0u;
    {
        volatile uint16_t *tex16 = (volatile uint16_t *)(uintptr_t)TEX_ADDR;
        for (uint32_t y = 0u; y < 16u; y++) {
            for (uint32_t x = 0u; x < 16u; x++) {
                tex16[y * 16u + x] = (((x >> 2) ^ (y >> 2)) & 1u) ? 0xF800u : 0x07E0u;
            }
        }
        ae350_dma_sync_for_device(TEX_ADDR, 16u * 16u * 2u);

        uint32_t tex_cfg = ae350_g3d_make_tex_cfg(
            1u, 1u, AE350_G3D_WRAP_REPEAT, AE350_G3D_WRAP_REPEAT, 0u, 4u, 4u, 0u);
        Ae350G3dVert v0 = { -8.0f,  4.0f, 1000.0f, 255.0f, 255.0f, 255.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert v1 = { 24.0f,  4.0f, 1000.0f, 255.0f, 255.0f, 255.0f, 1.0f, 0.0f, 2.0f, 0xFFu };
        Ae350G3dVert v2 = { 12.0f, 24.0f, 1000.0f, 255.0f, 255.0f, 255.0f, 0.5f, 1.0f, 1.5f, 0xFFu };

        ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)CMD_ADDR, CMD_CAP);
        ae350_g3d_emit_set_target(&cb, FB565_ADDR, 128u, 64u, 32u, AE350_G3D_FMT_RGB565,
                                  0u, 0u, AE350_G3D_COLOR_WRITE_EN, 0u, 0xFF000000u);
        ae350_g3d_emit_clear(&cb, 0u, 0u, 64u, 32u, 0x1234u, 0xFFFFu, 1, 0);
        ae350_g3d_emit_load_tmem(&cb, TEX_ADDR, 256u, tex_cfg, 1);
        uint32_t before_words = cb.used_words;
        ae350_g3d_emit_triangle(&cb, &v0, &v1, &v2, 0, 0, 64, 32, 16, 16,
                                1, 0, 1, 0, AE350_G3D_COLOR_WRITE_EN, 0, 0u);
        uint32_t traps_emitted = (cb.used_words - before_words) / 32u;
        ae350_g3d_emit_end(&cb);

        if (traps_emitted < 2u) {
            record_fail(3u, 0x0400u, 2u, traps_emitted);
        }
        int rc = ae350_gfx3d_submit_cmdlist(CMD_ADDR, ae350_g3d_cmdbuf_bytes(&cb), 0x400000u);
        if (rc != 0) {
            record_fail(3u, 0x0401u, 0u, (uint32_t)rc);
        } else {
            t1_pix = ae350_gfx3d_pixels_out();
            ae350_dma_sync_for_cpu(FB565_ADDR, 128u * 32u);
            volatile const uint16_t *fb16 = (volatile const uint16_t *)(uintptr_t)FB565_ADDR;
            if (t1_pix < 100u) record_fail(3u, 0x0402u, 100u, t1_pix);
            /* Row 5 covers x in [0..23]: x=0 and x=10 must be textured, row 2 & 26 must stay sentinel 0x1234 */
            if (fb16[5u * 64u + 0u] == 0x1234u)  record_fail(3u, 0x0403u, 1u, 0x1234u);
            if (fb16[5u * 64u + 10u] == 0x1234u) record_fail(3u, 0x0404u, 1u, 0x1234u);
            if (fb16[2u * 64u + 5u] != 0x1234u)  record_fail(3u, 0x0405u, 0x1234u, fb16[2u * 64u + 5u]);
            if (fb16[26u * 64u + 12u] != 0x1234u) record_fail(3u, 0x0406u, 0x1234u, fb16[26u * 64u + 12u]);
        }
    }

    /* T2: Single-submission Clear Barrier crossing 16-pixel Z block boundary */
    uint32_t t2_cyc = 0u;
    {
        uint8_t z_cfg = (uint8_t)(AE350_G3D_Z_TEST_EN | AE350_G3D_Z_WRITE_EN
                                  | AE350_G3D_Z_FUNC_LESS | AE350_G3D_COLOR_WRITE_EN);
        Ae350G3dVert a0 = {  2.0f, 4.0f, (float)0x4000, 255.0f, 0.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert a1 = { 24.0f, 4.0f, (float)0x4000, 255.0f, 0.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert a2 = {  2.0f, 8.0f, (float)0x4000, 255.0f, 0.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert a3 = { 24.0f, 8.0f, (float)0x4000, 255.0f, 0.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };

        Ae350G3dVert b0 = {  2.0f, 4.0f, (float)0x8000, 0.0f, 255.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert b1 = { 24.0f, 4.0f, (float)0x8000, 0.0f, 255.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert b2 = {  2.0f, 8.0f, (float)0x8000, 0.0f, 255.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };
        Ae350G3dVert b3 = { 24.0f, 8.0f, (float)0x8000, 0.0f, 255.0f, 0.0f, 0.0f, 0.0f, 1.0f, 0xFFu };

        ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)CMD_ADDR, CMD_CAP);
        ae350_g3d_emit_set_target(&cb, FB565_ADDR, 128u, 64u, 16u, AE350_G3D_FMT_RGB565,
                                  ZBUF_ADDR, 128u, z_cfg, 0u, 0xFF000000u);
        ae350_g3d_emit_clear(&cb, 0u, 0u, 64u, 16u, 0x0000u, 0xFFFFu, 1, 1);
        ae350_g3d_emit_triangle(&cb, &a0, &a1, &a2, 0, 0, 64, 16, 1, 1, 0, 0, 0, 0, z_cfg, 0, 0u);
        ae350_g3d_emit_triangle(&cb, &a1, &a3, &a2, 0, 0, 64, 16, 1, 1, 0, 0, 0, 0, z_cfg, 0, 0u);
        ae350_g3d_emit_clear(&cb, 5u, 4u, 16u, 4u, 0x001Fu, 0xFFFFu, 1, 1);
        ae350_g3d_emit_triangle(&cb, &b0, &b1, &b2, 0, 0, 64, 16, 1, 1, 0, 0, 0, 0, z_cfg, 0, 0u);
        ae350_g3d_emit_triangle(&cb, &b1, &b3, &b2, 0, 0, 64, 16, 1, 1, 0, 0, 0, 0, z_cfg, 0, 0u);
        ae350_g3d_emit_end(&cb);

        int rc = ae350_gfx3d_submit_cmdlist(CMD_ADDR, ae350_g3d_cmdbuf_bytes(&cb), 0x400000u);
        if (rc != 0) {
            record_fail(4u, 0x0500u, 0u, (uint32_t)rc);
        } else {
            t2_cyc = ae350_gfx3d_cycles();
            ae350_dma_sync_for_cpu(FB565_ADDR, 128u * 16u);
            ae350_dma_sync_for_cpu(ZBUF_ADDR, 128u * 16u);
            volatile const uint16_t *fb16 = (volatile const uint16_t *)(uintptr_t)FB565_ADDR;
            volatile const uint16_t *zb16 = (volatile const uint16_t *)(uintptr_t)ZBUF_ADDR;
            for (uint32_t py = 4u; py < 8u; py++) {
                for (uint32_t px = 2u; px < 24u; px++) {
                    uint16_t got_c = fb16[py * 64u + px];
                    uint16_t got_z = zb16[py * 64u + px];
                    uint16_t exp_c = (px >= 5u && px < 21u) ? 0x07E0u : 0xF800u;
                    uint16_t exp_z = (px >= 5u && px < 21u) ? 0x8000u : 0x4000u;
                    if (got_c != exp_c) {
                        record_fail(4u, 0x0510u | ((py & 0xFu) << 4) | (px & 0xFFu), exp_c, got_c);
                    }
                    if (got_z != exp_z) {
                        record_fail(4u, 0x0520u | ((py & 0xFu) << 4) | (px & 0xFFu), exp_z, got_z);
                    }
                }
            }
        }
    }

    /* T3: CMD_BLIT_RGB565 across unaligned offsets + sentinel integrity */
    uint32_t t3_cyc = 0u;
    {
        volatile uint16_t *src = (volatile uint16_t *)(uintptr_t)FB565_ADDR;
        volatile uint16_t *dst = (volatile uint16_t *)(uintptr_t)BLIT_ADDR;
        for (uint32_t yy = 0u; yy < 6u; yy++) {
            for (uint32_t xx = 0u; xx < 64u; xx++) {
                src[yy * 64u + xx] = (uint16_t)(0x1000u + yy * 64u + xx);
                dst[yy * 64u + xx] = 0xBEEFu;
            }
        }
        ae350_dma_sync_for_device(FB565_ADDR, 128u * 6u);
        ae350_dma_sync_for_device(BLIT_ADDR, 128u * 6u);

        ae350_g3d_cmdbuf_init(&cb, (void *)(uintptr_t)CMD_ADDR, CMD_CAP);
        ae350_g3d_emit_blit_rgb565(&cb, FB565_ADDR, 128u, BLIT_ADDR, 128u, 4u, 0u, 10u, 1u, 4u, 0u);
        ae350_g3d_emit_blit_rgb565(&cb, FB565_ADDR, 128u, BLIT_ADDR, 128u, 2u, 1u, 18u, 2u, 12u, 1u);
        ae350_g3d_emit_blit_rgb565(&cb, FB565_ADDR, 128u, BLIT_ADDR, 128u, 12u, 3u, 19u, 2u, 2u, 3u);
        ae350_g3d_emit_end(&cb);

        int rc = ae350_gfx3d_submit_cmdlist(CMD_ADDR, ae350_g3d_cmdbuf_bytes(&cb), 0x400000u);
        if (rc != 0) {
            record_fail(5u, 0x0600u, 0u, (uint32_t)rc);
        } else {
            t3_cyc = ae350_gfx3d_cycles();
            ae350_dma_sync_for_cpu(BLIT_ADDR, 128u * 6u);
            static const struct { uint16_t sx, sy, dx, dy, bw, bh; } cases[3] = {
                {  4u, 0u,  4u, 0u, 10u, 1u },
                { 12u, 1u,  2u, 1u, 18u, 2u },
                {  2u, 3u, 12u, 3u, 19u, 2u },
            };
            for (unsigned ci = 0u; ci < 3u; ci++) {
                for (uint16_t r = 0u; r < cases[ci].bh; r++) {
                    for (uint16_t c = 0u; c < cases[ci].bw; c++) {
                        uint16_t exp = (uint16_t)(0x1000u + (cases[ci].sy + r) * 64u + (cases[ci].sx + c));
                        uint16_t got = dst[(cases[ci].dy + r) * 64u + (cases[ci].dx + c)];
                        if (got != exp) record_fail(5u, 0x0610u + ci, exp, got);
                    }
                    uint16_t left = dst[(cases[ci].dy + r) * 64u + (cases[ci].dx - 1u)];
                    uint16_t right = dst[(cases[ci].dy + r) * 64u + (cases[ci].dx + cases[ci].bw)];
                    if (left != 0xBEEFu)  record_fail(5u, 0x0620u + ci, 0xBEEFu, left);
                    if (right != 0xBEEFu) record_fail(5u, 0x0630u + ci, 0xBEEFu, right);
                }
            }
        }
    }

    RES[1] = g_fail_mask;
    RES[2] = ver;
    RES[3] = err_ok;
    RES[4] = t0_pix;
    RES[5] = t0_cyc;
    RES[6] = t1_pix;
    RES[7] = t2_cyc;
    RES[8] = t3_cyc;
    RES[9] = g_first_tag;
    RES[10] = g_first_exp;
    RES[11] = g_first_got;
    RES[0] = (g_fail_mask == 0u) ? 0xC3900002u : (0xC390F000u | g_fail_mask);
    __asm__ volatile("fence rw,rw" ::: "memory");

    print_summary(ver, err_ok, t0_pix, t0_cyc, t1_pix, t2_cyc, t3_cyc);
    /* Repeat summary at ~1.5s and ~3.5s so passive UART status observers attached post-handoff catch it reliably. */
    uint64_t t_wait = rd_cycle64();
    while ((rd_cycle64() - t_wait) < 1200000000ULL) {}
    print_summary(ver, err_ok, t0_pix, t0_cyc, t1_pix, t2_cyc, t3_cyc);
    while ((rd_cycle64() - t_wait) < 2800000000ULL) {}
    print_summary(ver, err_ok, t0_pix, t0_cyc, t1_pix, t2_cyc, t3_cyc);

    for (;;) __asm__ volatile("wfi");
}
