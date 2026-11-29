#pragma once
#include <stdint.h>
#include "ae350_address_map.h"
#include "ae350_gfx3d_setup.h"

#define AE350_GFX3D_REG(off) (*(volatile uint32_t *)(uintptr_t)(AE350_GFX2D_BASE + (off)))

/* ABI v2 APB CSRs (+0x160..+0x194 inside GFX2D register window) */
#define AE350_G3D_CTRL        AE350_GFX3D_REG(0x160u)
#define AE350_G3D_STATUS      AE350_GFX3D_REG(0x164u)
#define AE350_G3D_FB_ADDR     AE350_GFX3D_REG(0x168u)
#define AE350_G3D_FB_STRIDE   AE350_GFX3D_REG(0x16Cu)
#define AE350_G3D_TEX_CFG     AE350_GFX3D_REG(0x170u)
#define AE350_G3D_BG_COLOR    AE350_GFX3D_REG(0x174u)
#define AE350_G3D_Z_CFG       AE350_GFX3D_REG(0x178u)
#define AE350_G3D_ZBUF_ADDR   AE350_GFX3D_REG(0x17Cu)
#define AE350_G3D_TMEM_ADDR   AE350_GFX3D_REG(0x180u)
#define AE350_G3D_TMEM_DATA   AE350_GFX3D_REG(0x184u)
#define AE350_G3D_PIXELS_OUT  AE350_GFX3D_REG(0x188u)
#define AE350_G3D_CMD_ADDR    AE350_GFX3D_REG(0x18Cu)
#define AE350_G3D_CMD_BYTES   AE350_GFX3D_REG(0x190u)
#define AE350_G3D_CYCLES      AE350_GFX3D_REG(0x194u)

#define AE350_G3D_STATUS_BUSY       (1u << 0)
#define AE350_G3D_STATUS_DONE       (1u << 1)
#define AE350_G3D_STATUS_ERR_PARAM  (1u << 2)
#define AE350_G3D_STATUS_VERSION(s) (((s) >> 8) & 0xFFu)

void     ae350_gfx3d_init(void);
int      ae350_gfx3d_wait(uint32_t timeout);
uint32_t ae350_gfx3d_version(void);
uint32_t ae350_gfx3d_pixels_out(void);
uint32_t ae350_gfx3d_cycles(void);
void     ae350_gfx3d_set_target(uint32_t fb_addr, uint32_t stride_bytes, uint32_t zbuf_addr);
int      ae350_gfx3d_upload_tex_rgb565(const uint16_t *tex, int w, int h,
                                       int bilinear, uint32_t wrap_u, uint32_t wrap_v);
int      ae350_gfx3d_submit_cmdlist(uint32_t cmd_addr, uint32_t cmd_bytes, uint32_t timeout);
