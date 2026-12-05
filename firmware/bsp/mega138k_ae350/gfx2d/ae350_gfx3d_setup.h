/* Freestanding GFX3D v2 setup & 32-byte aligned DMA command packer.
 * Shared identically by bare-metal firmware, Linux userspace (glx_tinygl),
 * and host C conformance tests. Requires only <stdint.h> and <stddef.h>.
 */
#ifndef AE350_GFX3D_SETUP_H
#define AE350_GFX3D_SETUP_H

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define AE350_G3D_ABI_VERSION          2u
#define AE350_G3D_CMD_ALIGN            32u

/* Packet opcodes (W0[3:0]) */
#define AE350_G3D_CMD_END              0u
#define AE350_G3D_CMD_SET_TARGET       1u
#define AE350_G3D_CMD_CLEAR            2u
#define AE350_G3D_CMD_TRAP_RGB         3u
#define AE350_G3D_CMD_TRAP_TEX         4u
#define AE350_G3D_CMD_BLIT_RGB565      5u
#define AE350_G3D_CMD_LOAD_TMEM        6u

/* Framebuffer color formats (CMD_SET_TARGET W0[5:4]) */
#define AE350_G3D_FMT_RGB565           0u
#define AE350_G3D_FMT_XRGB8888         1u

/* Trap flags (packed into W0[7:4] via (flags << 4)) */
#define AE350_G3D_TRAP_GOURAUD         (1u << 0)
#define AE350_G3D_TRAP_PERSP           (1u << 1)
#define AE350_G3D_TRAP_OV_Z            (1u << 2)
#define AE350_G3D_TRAP_OV_TEX          (1u << 3)

/* Clear flags (W0[5:4]) */
#define AE350_G3D_CLR_COLOR            (1u << 4)
#define AE350_G3D_CLR_Z                (1u << 5)

/* LOAD_TMEM flags (W0[4]) */
#define AE350_G3D_TMEM_SRC_RGB565      (1u << 4)

/* 25-bit TEX_CFG field definitions */
#define AE350_G3D_TEX_EN               (1u << 0)
#define AE350_G3D_TEX_BILINEAR         (1u << 1)
#define AE350_G3D_WRAP_REPEAT          0u
#define AE350_G3D_WRAP_CLAMP           1u
#define AE350_G3D_WRAP_BORDER          2u
#define AE350_G3D_TEX_WRAP_U_SHIFT     2u
#define AE350_G3D_TEX_WRAP_V_SHIFT     4u
#define AE350_G3D_TEX_BORDER_KILL      (1u << 6)
#define AE350_G3D_TEX_LOG2W_SHIFT      7u
#define AE350_G3D_TEX_LOG2H_SHIFT      11u
#define AE350_G3D_TEX_BASE_SHIFT       15u

/* 6-bit Z_CFG field definitions */
#define AE350_G3D_Z_TEST_EN            (1u << 0)
#define AE350_G3D_Z_WRITE_EN           (1u << 1)
#define AE350_G3D_Z_FUNC_NEVER         (0u << 2)
#define AE350_G3D_Z_FUNC_LESS          (1u << 2)
#define AE350_G3D_Z_FUNC_EQUAL         (2u << 2)
#define AE350_G3D_Z_FUNC_LEQUAL        (3u << 2)
#define AE350_G3D_Z_FUNC_GREATER       (4u << 2)
#define AE350_G3D_Z_FUNC_NOTEQUAL      (5u << 2)
#define AE350_G3D_Z_FUNC_GEQUAL        (6u << 2)
#define AE350_G3D_Z_FUNC_ALWAYS        (7u << 2)
#define AE350_G3D_COLOR_WRITE_EN       (1u << 5)

typedef struct {
    uint32_t *words;
    uint32_t  used_words;
    uint32_t  cap_words;
} Ae350G3dCmdBuf;

typedef struct {
    float   x, y, z;   /* screen pixels (x, y); depth z in [0, 65535] */
    float   r, g, b;   /* color channels in [0, 255] */
    float   u, v, w;   /* texture coords u,v (multiplied by tex_w,tex_h); clip w */
    uint8_t a;
} Ae350G3dVert;

typedef struct {
    uint8_t  is_tex;
    uint8_t  gouraud_en;
    uint8_t  persp_en;
    uint8_t  ov_z_cfg;
    uint8_t  ov_tex_cfg;
    uint8_t  alpha_const;
    uint8_t  z_cfg;
    uint16_t y_start;
    uint16_t y_count;
    uint32_t tex_cfg;
    int32_t  xL_start, dxL_dy;
    int32_t  xR_start, dxR_dy;
    uint32_t z_init;
    int32_t  dz_dx, dz_step0;
    int32_t  r_init, dr_dx, dr_step0;
    int32_t  g_init, dg_dx, dg_step0;
    int32_t  b_init, db_dx, db_step0;
    int32_t  s_init, ds_dx, ds_step0;
    int32_t  t_init, dt_dx, dt_step0;
    uint32_t q_init;
    int32_t  dq_dx, dq_step0;
} Ae350G3dTrapRaw;

static inline uint32_t ae350_g3d_make_tex_cfg(
    uint32_t tex_en, uint32_t bilinear,
    uint32_t wrap_u, uint32_t wrap_v, uint32_t border_kill,
    uint32_t log2_w, uint32_t log2_h, uint32_t tmem_base) {
    return ((tex_en & 1u) << 0)
         | ((bilinear & 1u) << 1)
         | ((wrap_u & 3u) << AE350_G3D_TEX_WRAP_U_SHIFT)
         | ((wrap_v & 3u) << AE350_G3D_TEX_WRAP_V_SHIFT)
         | ((border_kill & 1u) << 6)
         | ((log2_w & 0xFu) << AE350_G3D_TEX_LOG2W_SHIFT)
         | ((log2_h & 0xFu) << AE350_G3D_TEX_LOG2H_SHIFT)
         | ((tmem_base & 0x3FFu) << AE350_G3D_TEX_BASE_SHIFT);
}

static inline void ae350_g3d_cmdbuf_init(Ae350G3dCmdBuf *b, void *buf, uint32_t cap_bytes) {
    b->words = (uint32_t *)buf;
    b->used_words = 0u;
    b->cap_words = (cap_bytes / 4u) & ~7u;
}

static inline uint32_t ae350_g3d_cmdbuf_bytes(const Ae350G3dCmdBuf *b) {
    return b->used_words * 4u;
}

static inline uint32_t *ae350_g3d_cmdbuf_alloc(Ae350G3dCmdBuf *b, uint32_t words) {
    if (!b->words || b->used_words > b->cap_words || words > b->cap_words - b->used_words) {
        return (uint32_t *)0;
    }
    uint32_t *dst = b->words + b->used_words;
    b->used_words += words;
    return dst;
}

/* Portable exact 2's complement arithmetic shift right by 16: floor(x / 65536). */
static inline int32_t ae350_g3d_asr16(int32_t x) {
    uint32_t u = (uint32_t)x >> 16;
    if (x < 0) {
        u |= 0xFFFF0000u;
    }
    return (int32_t)u;
}

static inline int32_t ae350_g3d_ceil_int(float x) {
    int32_t i = (int32_t)x;
    return ((float)i < x) ? (i + 1) : i;
}

/* Freestanding round-half-to-even matching Python int(round(x)) for fixed-point setup. */
static inline int32_t ae350_g3d_round_i32(double x) {
#if defined(__riscv) && defined(__riscv_flen) && (__riscv_flen >= 64)
    int32_t r;
    __asm__ ("fcvt.w.d %0, %1, rne" : "=r"(r) : "f"(x));
    return r;
#else
    if (x >= 2147483647.0) return 2147483647;
    if (x <= -2147483648.0) return (-2147483647 - 1);
    if (x >= 0.0) {
        int32_t f = (int32_t)x;
        double frac = x - (double)f;
        if (frac > 0.5 || (frac == 0.5 && (f & 1))) f++;
        return f;
    } else {
        int32_t f = (int32_t)x;
        double frac = (double)f - x;
        if (frac > 0.5 || (frac == 0.5 && (f & 1))) f--;
        return f;
    }
#endif
}

static inline uint32_t ae350_g3d_round_u32(double x) {
#if defined(__riscv) && defined(__riscv_flen) && (__riscv_flen >= 64)
    uint32_t r;
    __asm__ ("fcvt.wu.d %0, %1, rne" : "=r"(r) : "f"(x));
    return r;
#else
    if (x <= 0.0) return 0u;
    if (x >= 4294967295.0) return 0xFFFFFFFFu;
    uint32_t f = (uint32_t)x;
    double frac = x - (double)f;
    if (frac > 0.5 || (frac == 0.5 && (f & 1u))) f++;
    return f;
#endif
}

static inline void ae350_g3d_pack_rgb_q10_11(
    int32_t r_q, int32_t g_q, int32_t b_q,
    uint32_t *lo_out, uint32_t *hi_out) {
    uint32_t b21 = (uint32_t)b_q & 0x1FFFFFu;
    uint32_t g21 = (uint32_t)g_q & 0x1FFFFFu;
    uint32_t r21 = (uint32_t)r_q & 0x1FFFFFu;
    *lo_out = b21 | ((g21 & 0x7FFu) << 21);
    *hi_out = ((g21 >> 11) & 0x3FFu) | (r21 << 10);
}

static inline int ae350_g3d_emit_end(Ae350G3dCmdBuf *b) {
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, 8u);
    if (!w) return -1;
    for (uint32_t i = 0; i < 8u; i++) w[i] = 0u;
    return 0;
}

static inline int ae350_g3d_emit_set_target(
    Ae350G3dCmdBuf *b,
    uint32_t fb_addr, uint32_t fb_stride_bytes,
    uint16_t fb_w, uint16_t fb_h, uint8_t fb_fmt,
    uint32_t zbuf_addr, uint32_t zbuf_stride_bytes,
    uint8_t z_cfg, uint32_t tex_cfg, uint32_t bg_color) {
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, 8u);
    if (!w) return -1;
    w[0] = AE350_G3D_CMD_SET_TARGET
         | (((uint32_t)fb_fmt & 3u) << 4)
         | (((uint32_t)fb_w & 0xFFFu) << 8)
         | (((uint32_t)fb_h & 0xFFFu) << 20);
    w[1] = fb_addr;
    w[2] = fb_stride_bytes;
    w[3] = zbuf_addr;
    w[4] = zbuf_stride_bytes;
    w[5] = (uint32_t)z_cfg & 0x3Fu;
    w[6] = tex_cfg & 0x1FFFFFFu;
    w[7] = bg_color;
    return 0;
}

static inline int ae350_g3d_emit_clear(
    Ae350G3dCmdBuf *b,
    uint16_t x, uint16_t y, uint16_t w_px, uint16_t h_px,
    uint32_t color_val, uint16_t z_val,
    int clear_color, int clear_z) {
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, 8u);
    if (!w) return -1;
    w[0] = AE350_G3D_CMD_CLEAR
         | (clear_color ? AE350_G3D_CLR_COLOR : 0u)
         | (clear_z ? AE350_G3D_CLR_Z : 0u);
    w[1] = ((uint32_t)x & 0xFFFu) | (((uint32_t)y & 0xFFFu) << 16);
    w[2] = ((uint32_t)w_px & 0xFFFu) | (((uint32_t)h_px & 0xFFFu) << 16);
    w[3] = color_val;
    w[4] = (uint32_t)z_val & 0xFFFFu;
    w[5] = 0u;
    w[6] = 0u;
    w[7] = 0u;
    return 0;
}

static inline int ae350_g3d_emit_blit_rgb565(
    Ae350G3dCmdBuf *b,
    uint32_t src_addr, uint32_t src_stride_bytes,
    uint32_t dst_addr, uint32_t dst_stride_bytes,
    uint16_t dst_x, uint16_t dst_y,
    uint16_t w_px, uint16_t h_px,
    uint16_t src_x, uint16_t src_y) {
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, 8u);
    if (!w) return -1;
    w[0] = AE350_G3D_CMD_BLIT_RGB565;
    w[1] = src_addr;
    w[2] = src_stride_bytes;
    w[3] = dst_addr;
    w[4] = dst_stride_bytes;
    w[5] = (uint32_t)dst_x | ((uint32_t)dst_y << 16);
    w[6] = (uint32_t)w_px | ((uint32_t)h_px << 16);
    w[7] = (uint32_t)src_x | ((uint32_t)src_y << 16);
    return 0;
}

static inline int ae350_g3d_emit_load_tmem(
    Ae350G3dCmdBuf *b,
    uint32_t src_addr, uint16_t texel_count, uint32_t tex_cfg, int src_is_rgb565) {
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, 8u);
    if (!w) return -1;
    w[0] = AE350_G3D_CMD_LOAD_TMEM | (src_is_rgb565 ? AE350_G3D_TMEM_SRC_RGB565 : 0u);
    w[1] = src_addr;
    w[2] = (uint32_t)texel_count;
    w[3] = tex_cfg & 0x1FFFFFFu;
    w[4] = 0u;
    w[5] = 0u;
    w[6] = 0u;
    w[7] = 0u;
    return 0;
}

static inline int ae350_g3d_emit_trap_raw(Ae350G3dCmdBuf *b, const Ae350G3dTrapRaw *t) {
    uint32_t nwords = t->is_tex ? 32u : 16u;
    uint32_t *w = ae350_g3d_cmdbuf_alloc(b, nwords);
    if (!w) return -1;
    uint32_t op = t->is_tex ? AE350_G3D_CMD_TRAP_TEX : AE350_G3D_CMD_TRAP_RGB;
    uint32_t flags = (t->gouraud_en ? AE350_G3D_TRAP_GOURAUD : 0u)
                   | ((t->is_tex && t->persp_en) ? AE350_G3D_TRAP_PERSP : 0u)
                   | (t->ov_z_cfg ? AE350_G3D_TRAP_OV_Z : 0u)
                   | ((t->is_tex && t->ov_tex_cfg) ? AE350_G3D_TRAP_OV_TEX : 0u);
    w[0] = op
         | (flags << 4)
         | (((uint32_t)t->y_start & 0xFFFu) << 8)
         | (((uint32_t)t->y_count & 0xFFFu) << 20);
    w[1] = (uint32_t)t->xL_start;
    w[2] = (uint32_t)t->dxL_dy;
    w[3] = (uint32_t)t->xR_start;
    w[4] = (uint32_t)t->dxR_dy;
    w[5] = t->z_init;
    w[6] = (uint32_t)t->dz_dx;
    w[7] = (uint32_t)t->dz_step0;
    ae350_g3d_pack_rgb_q10_11(t->r_init, t->g_init, t->b_init, &w[8], &w[9]);
    ae350_g3d_pack_rgb_q10_11(t->dr_dx, t->dg_dx, t->db_dx, &w[10], &w[11]);
    ae350_g3d_pack_rgb_q10_11(t->dr_step0, t->dg_step0, t->db_step0, &w[12], &w[13]);
    w[14] = ((uint32_t)t->z_cfg & 0x3Fu) | ((uint32_t)t->alpha_const << 24);
    w[15] = t->is_tex ? (t->tex_cfg & 0x1FFFFFFu) : 0u;
    if (t->is_tex) {
        w[16] = (uint32_t)t->s_init;
        w[17] = (uint32_t)t->ds_dx;
        w[18] = (uint32_t)t->ds_step0;
        w[19] = (uint32_t)t->t_init;
        w[20] = (uint32_t)t->dt_dx;
        w[21] = (uint32_t)t->dt_step0;
        w[22] = t->q_init;
        w[23] = (uint32_t)t->dq_dx;
        w[24] = (uint32_t)t->dq_step0;
        for (uint32_t i = 25u; i < 32u; i++) w[i] = 0u;
    }
    return 0;
}

typedef struct {
    float x0, y0, z0, r0, g0, b0, s0, t0, q0;
    float dzx, dzy, drx, dry, dgx, dgy, dbx, dby;
    float dsx, dsy, dtx, dty, dqx, dqy;
    int32_t dz_dx_i;
    uint32_t rgb_dx_lo, rgb_dx_hi;
    uint32_t rgb_flat_lo, rgb_flat_hi;
    int32_t ds_dx_i, dt_dx_i, dq_dx_i;
    uint32_t w0_base, w14, w15;
    int clip_x0, clip_y0, clip_x1, clip_y1;
    int is_tex, gouraud_en;
} Ae350G3dSetupCtx_;

static inline int ae350_g3d_emit_seg_(
    Ae350G3dCmdBuf *b, const Ae350G3dSetupCtx_ *c,
    int32_t y_start, int32_t y_end,
    float xa_l, float dxl, float xa_r, float dxr, float y_ref,
    int clamped_left) {
    uint32_t nwords = c->is_tex ? 32u : 16u;
    uint32_t *w;
    double yc;
    int32_t xL_start, dxL_dy, xR_start, dxR_dy;
    int32_t k, x_anchor;
    double dx_a, dy_a, fk;

    if (y_end < y_start) return 0;

    w = ae350_g3d_cmdbuf_alloc(b, nwords);
    if (!w) return -1;

    yc = (double)y_start + 0.5;
    if (clamped_left) {
        xL_start = (int32_t)(((uint32_t)c->clip_x0 << 16) + 0xFFFFu);
        dxL_dy = 0;
        k = 0;
        x_anchor = c->clip_x0;
    } else {
        double xl_v = (double)xa_l + (yc - (double)y_ref) * (double)dxl - 0.5;
        dxL_dy = ae350_g3d_round_i32((double)dxl * 65536.0);
        xL_start = ae350_g3d_round_i32(xl_v * 65536.0) + 0xFFFF;
        k = ae350_g3d_asr16(dxL_dy);
        x_anchor = ae350_g3d_asr16(xL_start);
    }

    {
        double xr_v = (double)xa_r + (yc - (double)y_ref) * (double)dxr - 0.5;
        dxR_dy = ae350_g3d_round_i32((double)dxr * 65536.0);
        xR_start = ae350_g3d_round_i32(xr_v * 65536.0) - 1;
    }

    dx_a = ((double)x_anchor + 0.5) - (double)c->x0;
    dy_a = yc - (double)c->y0;
    fk = (double)k;

    w[0] = c->w0_base
         | (((uint32_t)y_start & 0xFFFu) << 8)
         | (((uint32_t)(y_end - y_start + 1) & 0xFFFu) << 20);
    w[1] = (uint32_t)xL_start;
    w[2] = (uint32_t)dxL_dy;
    w[3] = (uint32_t)xR_start;
    w[4] = (uint32_t)dxR_dy;
    w[5] = ae350_g3d_round_u32(((double)c->z0 + dx_a * c->dzx + dy_a * c->dzy) * 65536.0);
    w[6] = (uint32_t)c->dz_dx_i;
    w[7] = (uint32_t)ae350_g3d_round_i32(((double)c->dzy + fk * (double)c->dzx) * 65536.0);

    if (c->gouraud_en) {
        int32_t r_init   = ae350_g3d_round_i32(((double)c->r0 + dx_a * c->drx + dy_a * c->dry) * 2048.0);
        int32_t g_init   = ae350_g3d_round_i32(((double)c->g0 + dx_a * c->dgx + dy_a * c->dgy) * 2048.0);
        int32_t b_init   = ae350_g3d_round_i32(((double)c->b0 + dx_a * c->dbx + dy_a * c->dby) * 2048.0);
        int32_t dr_step0 = ae350_g3d_round_i32(((double)c->dry + fk * (double)c->drx) * 2048.0);
        int32_t dg_step0 = ae350_g3d_round_i32(((double)c->dgy + fk * (double)c->dgx) * 2048.0);
        int32_t db_step0 = ae350_g3d_round_i32(((double)c->dby + fk * (double)c->dbx) * 2048.0);
        ae350_g3d_pack_rgb_q10_11(r_init, g_init, b_init, &w[8], &w[9]);
        w[10] = c->rgb_dx_lo;
        w[11] = c->rgb_dx_hi;
        ae350_g3d_pack_rgb_q10_11(dr_step0, dg_step0, db_step0, &w[12], &w[13]);
    } else {
        w[8]  = c->rgb_flat_lo;
        w[9]  = c->rgb_flat_hi;
        w[10] = 0u;
        w[11] = 0u;
        w[12] = 0u;
        w[13] = 0u;
    }

    w[14] = c->w14;
    w[15] = c->w15;

    if (c->is_tex) {
        w[16] = (uint32_t)ae350_g3d_round_i32(((double)c->s0 + dx_a * c->dsx + dy_a * c->dsy) * 1048576.0);
        w[17] = (uint32_t)c->ds_dx_i;
        w[18] = (uint32_t)ae350_g3d_round_i32(((double)c->dsy + fk * (double)c->dsx) * 1048576.0);
        w[19] = (uint32_t)ae350_g3d_round_i32(((double)c->t0 + dx_a * c->dtx + dy_a * c->dty) * 1048576.0);
        w[20] = (uint32_t)c->dt_dx_i;
        w[21] = (uint32_t)ae350_g3d_round_i32(((double)c->dty + fk * (double)c->dtx) * 1048576.0);
        w[22] = ae350_g3d_round_u32(((double)c->q0 + dx_a * c->dqx + dy_a * c->dqy) * 1073741824.0);
        w[23] = (uint32_t)c->dq_dx_i;
        w[24] = (uint32_t)ae350_g3d_round_i32(((double)c->dqy + fk * (double)c->dqx) * 1073741824.0);
        w[25] = 0u; w[26] = 0u; w[27] = 0u; w[28] = 0u;
        w[29] = 0u; w[30] = 0u; w[31] = 0u;
    }
    return 0;
}

static inline int ae350_g3d_emit_span_clipped_(
    Ae350G3dCmdBuf *b, const Ae350G3dSetupCtx_ *c,
    int32_t ys, int32_t ye,
    float ya, float xal, float dxl, float xar, float dxr,
    int fast_path) {
    if (ye < ys) return 0;

    if (fast_path) {
        return ae350_g3d_emit_seg_(b, c, ys, ye, xal, dxl, xar, dxr, ya, 0);
    }

    int32_t dxl_i = ae350_g3d_round_i32((double)dxl * 65536.0);
    int32_t dxr_i = ae350_g3d_round_i32((double)dxr * 65536.0);
    int32_t xL_run = ae350_g3d_round_i32(((double)xal + ((double)ys + 0.5 - (double)ya) * (double)dxl - 0.5) * 65536.0) + 0xFFFF;
    int32_t xR_run = ae350_g3d_round_i32(((double)xar + ((double)ys + 0.5 - (double)ya) * (double)dxr - 0.5) * 65536.0) - 1;

    int32_t seg_start = -1;
    int seg_mode = 0;
    for (int32_t y = ys; y <= ye; y++) {
        int32_t xf = ae350_g3d_asr16(xL_run);
        int32_t xl = ae350_g3d_asr16(xR_run);
        int32_t eff_xf = (xf < c->clip_x0) ? c->clip_x0 : xf;
        int32_t eff_xl = (xl > c->clip_x1 - 1) ? (c->clip_x1 - 1) : xl;
        if (eff_xl < eff_xf) {
            if (seg_start >= 0) {
                if (ae350_g3d_emit_seg_(b, c, seg_start, y - 1, xal, dxl, xar, dxr, ya, seg_mode)) return -1;
                seg_start = -1;
            }
        } else {
            int mode = (xf < c->clip_x0) ? 1 : 0;
            if (seg_start >= 0 && mode != seg_mode) {
                if (ae350_g3d_emit_seg_(b, c, seg_start, y - 1, xal, dxl, xar, dxr, ya, seg_mode)) return -1;
                seg_start = -1;
            }
            if (seg_start < 0) {
                seg_start = y;
                seg_mode = mode;
            }
        }
        xL_run += dxl_i;
        xR_run += dxr_i;
    }
    if (seg_start >= 0) {
        if (ae350_g3d_emit_seg_(b, c, seg_start, ye, xal, dxl, xar, dxr, ya, seg_mode)) return -1;
    }
    return 0;
}

static inline int ae350_g3d_emit_triangle(
    Ae350G3dCmdBuf *b,
    const Ae350G3dVert *v0_in, const Ae350G3dVert *v1_in, const Ae350G3dVert *v2_in,
    int clip_x0, int clip_y0, int clip_x1, int clip_y1,
    int tex_w, int tex_h,
    int is_tex, int gouraud_en, int persp_en,
    int ov_z_cfg, uint8_t z_cfg,
    int ov_tex_cfg, uint32_t tex_cfg) {
    if (clip_x0 < 0) clip_x0 = 0;
    if (clip_y0 < 0) clip_y0 = 0;
    if (clip_x1 <= clip_x0 || clip_y1 <= clip_y0) return 0;

    const Ae350G3dVert *p0 = v0_in, *p1 = v1_in, *p2 = v2_in, *tmp;
    if (p1->y < p0->y) { tmp = p0; p0 = p1; p1 = tmp; }
    if (p2->y < p0->y) { tmp = p0; p0 = p2; p2 = tmp; }
    if (p2->y < p1->y) { tmp = p1; p1 = p2; p2 = tmp; }

    float dx1 = p1->x - p0->x, dy1 = p1->y - p0->y;
    float dx2 = p2->x - p0->x, dy2 = p2->y - p0->y;
    float area = dx1 * dy2 - dx2 * dy1;
    if (area > -1e-7f && area < 1e-7f) return 0;

    float min_x = p0->x;
    if (p1->x < min_x) min_x = p1->x;
    if (p2->x < min_x) min_x = p2->x;
    float max_x = p0->x;
    if (p1->x > max_x) max_x = p1->x;
    if (p2->x > max_x) max_x = p2->x;
    if (max_x < (float)clip_x0 - 1.0f || min_x > (float)clip_x1 + 1.0f) return 0;
    if (p2->y <= (float)clip_y0 + 0.5f || p0->y > (float)clip_y1 - 0.5f) return 0;

    float dy02 = p2->y - p0->y;
    if (dy02 <= 1e-6f) return 0;

    int32_t ys_top = ae350_g3d_ceil_int(p0->y - 0.5f);
    int32_t y_mid_ceil = ae350_g3d_ceil_int(p1->y - 0.5f);
    int32_t ye_bot = ae350_g3d_ceil_int(p2->y - 0.5f) - 1;
    int32_t ys_all = (ys_top < clip_y0) ? clip_y0 : ys_top;
    int32_t ye_all = (ye_bot > clip_y1 - 1) ? (clip_y1 - 1) : ye_bot;
    if (ye_all < ys_all) return 0;

    Ae350G3dSetupCtx_ ctx;
    float inv_a = 1.0f / area;
    int persp = (is_tex && persp_en) ? 1 : 0;
    uint32_t op = is_tex ? AE350_G3D_CMD_TRAP_TEX : AE350_G3D_CMD_TRAP_RGB;
    uint32_t flags = (gouraud_en ? AE350_G3D_TRAP_GOURAUD : 0u)
                   | (persp ? AE350_G3D_TRAP_PERSP : 0u)
                   | (ov_z_cfg ? AE350_G3D_TRAP_OV_Z : 0u)
                   | ((is_tex && ov_tex_cfg) ? AE350_G3D_TRAP_OV_TEX : 0u);

    ctx.clip_x0 = clip_x0;
    ctx.clip_y0 = clip_y0;
    ctx.clip_x1 = clip_x1;
    ctx.clip_y1 = clip_y1;
    ctx.is_tex = is_tex;
    ctx.gouraud_en = gouraud_en;
    ctx.w0_base = op | (flags << 4);
    ctx.w14 = ((uint32_t)z_cfg & 0x3Fu) | ((uint32_t)v2_in->a << 24);
    ctx.w15 = is_tex ? (tex_cfg & 0x1FFFFFFu) : 0u;
    ctx.x0 = p0->x;
    ctx.y0 = p0->y;
    ctx.z0 = p0->z;

    {
        float dz1 = p1->z - p0->z, dz2 = p2->z - p0->z;
        ctx.dzx = (dz1 * dy2 - dz2 * dy1) * inv_a;
        ctx.dzy = (dx1 * dz2 - dx2 * dz1) * inv_a;
        ctx.dz_dx_i = ae350_g3d_round_i32((double)ctx.dzx * 65536.0);
    }

    if (gouraud_en) {
        float dr1 = p1->r - p0->r, dr2 = p2->r - p0->r;
        float dg1 = p1->g - p0->g, dg2 = p2->g - p0->g;
        float db1 = p1->b - p0->b, db2 = p2->b - p0->b;
        ctx.r0 = p0->r; ctx.g0 = p0->g; ctx.b0 = p0->b;
        ctx.drx = (dr1 * dy2 - dr2 * dy1) * inv_a;
        ctx.dry = (dx1 * dr2 - dx2 * dr1) * inv_a;
        ctx.dgx = (dg1 * dy2 - dg2 * dy1) * inv_a;
        ctx.dgy = (dx1 * dg2 - dx2 * dg1) * inv_a;
        ctx.dbx = (db1 * dy2 - db2 * dy1) * inv_a;
        ctx.dby = (dx1 * db2 - dx2 * db1) * inv_a;
        ae350_g3d_pack_rgb_q10_11(
            ae350_g3d_round_i32((double)ctx.drx * 2048.0),
            ae350_g3d_round_i32((double)ctx.dgx * 2048.0),
            ae350_g3d_round_i32((double)ctx.dbx * 2048.0),
            &ctx.rgb_dx_lo, &ctx.rgb_dx_hi);
    } else {
        ae350_g3d_pack_rgb_q10_11(
            ae350_g3d_round_i32((double)v2_in->r * 2048.0),
            ae350_g3d_round_i32((double)v2_in->g * 2048.0),
            ae350_g3d_round_i32((double)v2_in->b * 2048.0),
            &ctx.rgb_flat_lo, &ctx.rgb_flat_hi);
    }

    if (is_tex) {
        float tw = (float)tex_w, th = (float)tex_h;
        float q0 = 1.0f, q1 = 1.0f, q2 = 1.0f;
        if (persp) {
            float w0 = (p0->w > 1e-6f) ? p0->w : 1e-6f;
            float w1 = (p1->w > 1e-6f) ? p1->w : 1e-6f;
            float w2 = (p2->w > 1e-6f) ? p2->w : 1e-6f;
            float wmin = w0;
            if (w1 < wmin) wmin = w1;
            if (w2 < wmin) wmin = w2;
            q0 = (w0 == wmin) ? 1.0f : (wmin / w0);
            q1 = (w1 == wmin) ? 1.0f : (wmin / w1);
            q2 = (w2 == wmin) ? 1.0f : (wmin / w2);
        }
        float s0 = p0->u * tw * q0, s1 = p1->u * tw * q1, s2 = p2->u * tw * q2;
        float t0 = p0->v * th * q0, t1 = p1->v * th * q1, t2 = p2->v * th * q2;
        ctx.s0 = s0; ctx.t0 = t0; ctx.q0 = q0;
        {
            float ds1 = s1 - s0, ds2 = s2 - s0;
            float dt1 = t1 - t0, dt2 = t2 - t0;
            ctx.dsx = (ds1 * dy2 - ds2 * dy1) * inv_a;
            ctx.dsy = (dx1 * ds2 - dx2 * ds1) * inv_a;
            ctx.dtx = (dt1 * dy2 - dt2 * dy1) * inv_a;
            ctx.dty = (dx1 * dt2 - dx2 * dt1) * inv_a;
            ctx.ds_dx_i = ae350_g3d_round_i32((double)ctx.dsx * 1048576.0);
            ctx.dt_dx_i = ae350_g3d_round_i32((double)ctx.dtx * 1048576.0);
            if (persp) {
                float dq1 = q1 - q0, dq2 = q2 - q0;
                ctx.dqx = (dq1 * dy2 - dq2 * dy1) * inv_a;
                ctx.dqy = (dx1 * dq2 - dx2 * dq1) * inv_a;
                ctx.dq_dx_i = ae350_g3d_round_i32((double)ctx.dqx * 1073741824.0);
            } else {
                ctx.dqx = 0.0f;
                ctx.dqy = 0.0f;
                ctx.dq_dx_i = 0;
            }
        }
    }

    int fast_path = (min_x >= (float)clip_x0 + 0.51f) ? 1 : 0;
    float dx02 = (p2->x - p0->x) / dy02;
    float x_mid = p0->x + (p1->y - p0->y) * dx02;
    int left_is_mid = (p1->x < x_mid) ? 1 : 0;

    if (p1->y - p0->y > 1e-6f) {
        int32_t ye_top = (y_mid_ceil - 1 > clip_y1 - 1) ? (clip_y1 - 1) : (y_mid_ceil - 1);
        if (ye_top >= ys_all) {
            float dx01 = (p1->x - p0->x) / (p1->y - p0->y);
            float dxl = left_is_mid ? dx01 : dx02;
            float dxr = left_is_mid ? dx02 : dx01;
            if (ae350_g3d_emit_span_clipped_(b, &ctx, ys_all, ye_top, p0->y, p0->x, dxl, p0->x, dxr, fast_path)) {
                return -1;
            }
        }
    }
    if (p2->y - p1->y > 1e-6f) {
        int32_t ys_bot = (y_mid_ceil < clip_y0) ? clip_y0 : y_mid_ceil;
        if (ye_all >= ys_bot) {
            float dx12 = (p2->x - p1->x) / (p2->y - p1->y);
            float xal = left_is_mid ? p1->x : x_mid;
            float dxl = left_is_mid ? dx12 : dx02;
            float xar = left_is_mid ? x_mid : p1->x;
            float dxr = left_is_mid ? dx02 : dx12;
            if (ae350_g3d_emit_span_clipped_(b, &ctx, ys_bot, ye_all, p1->y, xal, dxl, xar, dxr, fast_path)) {
                return -1;
            }
        }
    }
    return 0;
}

/* Golden 64-byte CMD_TRAP_RGB self-test (§3.1.1). Returns 0 on pass, else (word_idx + 1). */
static inline int ae350_g3d_self_test_golden_64b(uint32_t *out16) {
    static const uint32_t golden[16] = {
        0x00400A53u, 0x0010FFFFu, 0xFFFF8000u, 0x0013FFFFu,
        0x00004000u, 0x03E80000u, 0x00100000u, 0xFFE80000u,
        0x00019000u, 0x19000064u, 0x80000800u, 0x7F800002u,
        0x00001000u, 0x00C003FCu, 0xFF000027u, 0x00000000u,
    };
    uint32_t buf[16];
    Ae350G3dCmdBuf cb;
    Ae350G3dTrapRaw t;

    ae350_g3d_cmdbuf_init(&cb, buf, sizeof(buf));
    t.is_tex = 0u;
    t.gouraud_en = 1u;
    t.persp_en = 0u;
    t.ov_z_cfg = 1u;
    t.ov_tex_cfg = 0u;
    t.alpha_const = 0xFFu;
    t.z_cfg = (uint8_t)(AE350_G3D_Z_TEST_EN | AE350_G3D_Z_WRITE_EN
                        | AE350_G3D_Z_FUNC_LESS | AE350_G3D_COLOR_WRITE_EN);
    t.tex_cfg = 0u;
    t.y_start = 10u;
    t.y_count = 4u;
    t.xL_start = (int32_t)0x0010FFFFu;
    t.dxL_dy   = (int32_t)0xFFFF8000u;
    t.xR_start = (int32_t)0x0013FFFFu;
    t.dxR_dy   = (int32_t)0x00004000u;
    t.z_init   = 0x03E80000u;
    t.dz_dx    = (int32_t)(16 * 65536);
    t.dz_step0 = (int32_t)(-24 * 65536);
    t.r_init   = 200 * 2048; t.g_init   = 100 * 2048; t.b_init   = 50 * 2048;
    t.dr_dx    = -4 * 2048;  t.dg_dx    = 5 * 1024;   t.db_dx    = 1 * 2048;
    t.dr_step0 = 6 * 2048;   t.dg_step0 = -4 * 2048;  t.db_step0 = 2 * 2048;
    t.s_init = t.ds_dx = t.ds_step0 = 0;
    t.t_init = t.dt_dx = t.dt_step0 = 0;
    t.q_init = 0x40000000u; t.dq_dx = t.dq_step0 = 0;

    if (ae350_g3d_emit_trap_raw(&cb, &t) != 0) return -1;
    if (out16) {
        for (uint32_t i = 0; i < 16u; i++) out16[i] = buf[i];
    }
    for (uint32_t i = 0; i < 16u; i++) {
        if (buf[i] != golden[i]) return (int)(i + 1u);
    }
    return 0;
}

#ifdef __cplusplus
}
#endif

#endif /* AE350_GFX3D_SETUP_H */
