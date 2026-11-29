#include "ae350_gfx3d.h"
#include "ae350_gfx2d.h"
#include "ae350_dma.h"

static uint32_t ilog2_pow2(int v) {
    uint32_t s = 0u;
    if (v <= 0 || (v & (v - 1)) != 0) return 0xFFFFFFFFu;
    while (v > 1) {
        v >>= 1;
        s++;
    }
    return s;
}

static int wait_gfx2d_idle(uint32_t timeout) {
    unsigned st = 0u;
    while (timeout--) {
        if (ae350_gfx2d_status(&st) != AE350_GFX2D_OK) return -1;
        if (!(st & GFX2D_STATUS_BUSY)) return 0;
    }
    return -1;
}

static int wait_gfx3d_idle(uint32_t timeout) {
    while (timeout--) {
        if (!(AE350_G3D_STATUS & AE350_G3D_STATUS_BUSY)) return 0;
    }
    return -1;
}

int ae350_gfx3d_wait(uint32_t timeout) {
    while (timeout--) {
        uint32_t st = AE350_G3D_STATUS;
        if (!(st & AE350_G3D_STATUS_BUSY)) {
            return (st & AE350_G3D_STATUS_ERR_PARAM) ? -2 : 0;
        }
    }
    return -1;
}

uint32_t ae350_gfx3d_version(void) {
    return AE350_G3D_STATUS_VERSION(AE350_G3D_STATUS);
}

uint32_t ae350_gfx3d_pixels_out(void) {
    return AE350_G3D_PIXELS_OUT;
}

uint32_t ae350_gfx3d_cycles(void) {
    return AE350_G3D_CYCLES;
}

void ae350_gfx3d_init(void) {
    ae350_gfx3d_wait(0x100000u);
    AE350_G3D_BG_COLOR = 0xFF000000u;
    __asm__ volatile("fence rw,rw" ::: "memory");
}

void ae350_gfx3d_set_target(uint32_t fb_addr, uint32_t stride_bytes, uint32_t zbuf_addr) {
    ae350_gfx3d_wait(0x100000u);
    AE350_G3D_FB_ADDR   = fb_addr;
    AE350_G3D_FB_STRIDE = stride_bytes;
    AE350_G3D_ZBUF_ADDR = zbuf_addr;
    __asm__ volatile("fence rw,rw" ::: "memory");
}

int ae350_gfx3d_upload_tex_rgb565(const uint16_t *tex, int w, int h,
                                  int bilinear, uint32_t wrap_u, uint32_t wrap_v) {
    uint32_t log2w = ilog2_pow2(w);
    uint32_t log2h = ilog2_pow2(h);
    uint32_t n;
    if (!tex || log2w == 0xFFFFFFFFu || log2h == 0xFFFFFFFFu) return -1;
    n = (uint32_t)w * (uint32_t)h;
    if (n == 0u || n > 4096u) return -1;

    if (wait_gfx3d_idle(0x100000u) != 0) return -1;
    AE350_G3D_TEX_CFG = ae350_g3d_make_tex_cfg(
        1u, (bilinear != 0) ? 1u : 0u, wrap_u, wrap_v, 0u, log2w, log2h, 0u);
    AE350_G3D_TMEM_ADDR = 0u;
    __asm__ volatile("fence rw,rw" ::: "memory");
    for (uint32_t i = 0u; i < n; i++) {
        uint16_t px = tex[i];
        uint32_t r5 = (px >> 11) & 0x1Fu;
        uint32_t g6 = (px >> 5) & 0x3Fu;
        uint32_t b5 = px & 0x1Fu;
        uint32_t r8 = (r5 << 3) | (r5 >> 2);
        uint32_t g8 = (g6 << 2) | (g6 >> 4);
        uint32_t b8 = (b5 << 3) | (b5 >> 2);
        AE350_G3D_TMEM_DATA = 0xFF000000u | (r8 << 16) | (g8 << 8) | b8;
    }
    __asm__ volatile("fence rw,rw" ::: "memory");
    return 0;
}

int ae350_gfx3d_submit_cmdlist(uint32_t cmd_addr, uint32_t cmd_bytes, uint32_t timeout) {
    if (cmd_bytes == 0u || (cmd_addr & 31u) != 0u || (cmd_bytes & 31u) != 0u) {
        return -2;
    }
    if (wait_gfx2d_idle(0x100000u) != 0) return -1;
    if (wait_gfx3d_idle(0x100000u) != 0) return -1;
    if (ae350_dma_sync_for_device(cmd_addr, cmd_bytes) != AE350_DMA_OK) return -3;
    AE350_G3D_CMD_ADDR  = cmd_addr;
    AE350_G3D_CMD_BYTES = cmd_bytes;
    __asm__ volatile("fence rw,rw" ::: "memory");
    AE350_G3D_CTRL = 1u;
    __asm__ volatile("fence rw,rw" ::: "memory");
    return ae350_gfx3d_wait(timeout);
}
