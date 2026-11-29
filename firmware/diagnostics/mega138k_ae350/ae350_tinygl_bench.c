/* AE350 TinyGL GFX3D v2 DMA CmdList Benchmark & HDMI Demo.
 *
 * Renders a 1000-triangle perspective-textured Gouraud Z-buffered grid mesh in
 * native RGB565 using single-submission per-frame DMA CmdLists:
 *   1. 320x240 RGB565 offscreen -> optional 2D bilinear 2x scale to 640x480 HDMI
 *   2. 640x480 RGB565 direct -> 640x480 HDMI page flip
 *
 * Writes summary words at AE350_RESULTS_BASE and prints detailed timings to UART.
 */
#include <stdint.h>
#include "ae350_address_map.h"
#include "ae350_dma.h"
#include "ae350_video.h"
#include "ae350_gfx2d.h"
#include "ae350_gfx3d.h"
#include "GL/gl.h"
#include "zbuffer.h"
#include "zgl.h"

#define CPU_HZ        800000000ULL
#define BENCH_FRAMES  16
#define GRID_COLS     20
#define GRID_ROWS     25
#define TEX_SIZE      64

#define BUF_320       (AE350_DIAG_VIDEO_FB1 + 0x00200000u)
#define BUF_Z         (AE350_DIAG_VIDEO_FB1 + 0x00300000u)
#define CMD_BUF_ADDR  (AE350_DIAG_VIDEO_FB1 + 0x00400000u)
#define CMD_BUF_BYTES 0x00080000u
#define TEX_BUF_ADDR  (AE350_DIAG_VIDEO_FB1 + 0x00480000u)

static volatile uint32_t *out = (volatile uint32_t *)(uintptr_t)AE350_RESULTS_BASE;
#define UART_THR_REG (*(volatile uint32_t *)(uintptr_t)(AE350_UART_BASE + 0x20u))
#define UART_LSR_REG (*(volatile uint32_t *)(uintptr_t)(AE350_UART_BASE + 0x34u))
#define UART_RBR_REG (*(volatile uint32_t *)(uintptr_t)(AE350_UART_BASE + 0x20u))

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

static void uart_put_dec(uint64_t v) {
    char buf[24];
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

static void uart_put_hex(uint32_t v) {
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = 28; i >= 0; i -= 4) uart_putc(hex[(v >> i) & 0xFu]);
}

__attribute__((noreturn)) void trap_report(
    unsigned cause, unsigned pc, unsigned value, unsigned ra, unsigned sp) {
    out[12] = 0x80000000u | cause;
    out[13] = pc;
    out[14] = value;
    out[15] = ra;
    (void)sp;
    uart_puts("\nTRAP cause="); uart_put_hex(cause);
    uart_puts(" pc="); uart_put_hex(pc);
    uart_puts(" val="); uart_put_hex(value);
    uart_puts("\n");
    uart_drain();
    for (;;) __asm__ volatile("wfi");
}

static uint16_t g_tex[TEX_SIZE * TEX_SIZE] __attribute__((aligned(32)));

typedef struct {
    float x, y, z;
    float nx, ny, nz;
    float u, v;
} MeshVert;

static MeshVert g_mesh[(GRID_ROWS + 1) * (GRID_COLS + 1)];

static void build_texture(void) {
    for (int y = 0; y < TEX_SIZE; y++) {
        for (int x = 0; x < TEX_SIZE; x++) {
            int cx = (x >> 3) & 1;
            int cy = (y >> 3) & 1;
            uint32_t r, g, b;
            if (cx ^ cy) {
                r = 40u + (uint32_t)x * 3u;
                g = 120u + (uint32_t)y * 2u;
                b = 220u;
            } else {
                r = 220u;
                g = 80u + (uint32_t)x * 2u;
                b = 60u + (uint32_t)y * 2u;
            }
            if ((x & 7) == 0 || (y & 7) == 0) {
                r = 250u; g = 250u; b = 250u;
            }
            g_tex[y * TEX_SIZE + x] = (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
        }
    }
    ae350_dma_sync_for_device((uint32_t)(uintptr_t)g_tex, (uint32_t)sizeof(g_tex));
}

static void build_mesh(void) {
    for (int iy = 0; iy <= GRID_ROWS; iy++) {
        float v = (float)iy / (float)GRID_ROWS;
        float theta = (v - 0.5f) * 3.1415926f;
        float ct = tgl_cosf(theta);
        float st = tgl_sinf(theta);
        for (int ix = 0; ix <= GRID_COLS; ix++) {
            float u = (float)ix / (float)GRID_COLS;
            float phi = u * 6.2831852f;
            float cp = tgl_cosf(phi);
            float sp = tgl_sinf(phi);
            MeshVert *mv = &g_mesh[iy * (GRID_COLS + 1) + ix];
            float ripple = 1.0f + 0.14f * tgl_sinf(phi * 3.0f) * tgl_cosf(theta * 2.0f);
            mv->nx = ct * cp;
            mv->ny = st;
            mv->nz = ct * sp;
            mv->x = 1.25f * ripple * mv->nx;
            mv->y = 1.25f * ripple * mv->ny;
            mv->z = 1.25f * ripple * mv->nz;
            mv->u = u * 3.0f;
            mv->v = v * 2.0f;
        }
    }
}

static void draw_mesh(float angle_deg) {
    glMatrixMode(GL_MODELVIEW);
    glLoadIdentity();
    glTranslatef(0.0f, 0.0f, -3.5f);
    glRotatef(angle_deg * 0.7f, 1.0f, 0.0f, 0.0f);
    glRotatef(angle_deg, 0.0f, 1.0f, 0.0f);

    for (int iy = 0; iy < GRID_ROWS; iy++) {
        glBegin(GL_TRIANGLE_STRIP);
        for (int ix = 0; ix <= GRID_COLS; ix++) {
            const MeshVert *a = &g_mesh[iy * (GRID_COLS + 1) + ix];
            const MeshVert *b = &g_mesh[(iy + 1) * (GRID_COLS + 1) + ix];
            glNormal3f(a->nx, a->ny, a->nz);
            glTexCoord2f(a->u, a->v);
            glVertex3f(a->x, a->y, a->z);
            glNormal3f(b->nx, b->ny, b->nz);
            glTexCoord2f(b->u, b->v);
            glVertex3f(b->x, b->y, b->z);
        }
        glEnd();
    }
}

/* Per-frame GFX3D v2 DMA command-list recorder */
static Ae350G3dCmdBuf g_cb = { 0 };
static uint32_t g_frame_tex_cfg = 0u;
static uint16_t g_pending_texels = 0u;
static int      g_tex_dirty = 0;

static void gfx3d_begin_frame(uint32_t fb_addr, int w, int h, uint32_t zbuf_addr, uint8_t z_cfg) {
    uint32_t stride = ((uint32_t)w * 2u + 31u) & ~31u;
    ae350_g3d_cmdbuf_init(&g_cb, (void *)(uintptr_t)CMD_BUF_ADDR, CMD_BUF_BYTES);
    ae350_g3d_emit_set_target(
        &g_cb, fb_addr, stride, (uint16_t)w, (uint16_t)h, AE350_G3D_FMT_RGB565,
        zbuf_addr, stride, z_cfg, g_frame_tex_cfg, 0xFF000000u);
    if (g_tex_dirty) {
        ae350_g3d_emit_load_tmem(&g_cb, TEX_BUF_ADDR, g_pending_texels, g_frame_tex_cfg, 1);
        g_tex_dirty = 0;
    }
}

static void gfx3d_hw_clear(
    void *user, uint16_t color, int w, int h, uint16_t *pbuf, uint16_t *zbuf) {
    (void)user;
    ae350_g3d_emit_clear(&g_cb, 0u, 0u, (uint16_t)w, (uint16_t)h,
                         (uint32_t)color, 0xFFFFu, pbuf != 0, zbuf != 0);
}

static uint32_t ilog2_int(int v) {
    uint32_t s = 0u;
    while (v > 1) {
        v >>= 1;
        s++;
    }
    return s;
}

static void gfx3d_hw_set_tex(ZBuffer *zb, const uint16_t *tex, int w, int h) {
    (void)zb;
    if (!tex || w <= 0 || h <= 0 || w * h > 4096) return;
    uint32_t n = (uint32_t)w * (uint32_t)h;
    volatile uint16_t *dst = (volatile uint16_t *)(uintptr_t)TEX_BUF_ADDR;
    for (uint32_t i = 0u; i < n; i++) {
        dst[i] = tex[i];
    }
    ae350_dma_sync_for_device(TEX_BUF_ADDR, n * 2u);
    g_frame_tex_cfg = ae350_g3d_make_tex_cfg(
        1u, 1u, AE350_G3D_WRAP_REPEAT, AE350_G3D_WRAP_REPEAT, 0u,
        ilog2_int(w), ilog2_int(h), 0u);
    g_pending_texels = (uint16_t)n;
    g_tex_dirty = 1;
    if (g_cb.words != 0) {
        ae350_g3d_emit_load_tmem(&g_cb, TEX_BUF_ADDR, g_pending_texels, g_frame_tex_cfg, 1);
        g_tex_dirty = 0;
    }
}

static void gfx3d_hw_draw_tri(
    ZBuffer *zb, const ZBufferPoint *p0, const ZBufferPoint *p1, const ZBufferPoint *p2,
    int xmin, int ymin, int xmax, int ymax, int use_tex, int smooth) {
    Ae350G3dVert v0, v1, v2;
    const float inv256 = 1.0f / 256.0f;
    uint8_t z_cfg = (uint8_t)((zb->depth_test ? AE350_G3D_Z_TEST_EN : 0u)
                              | (zb->depth_write ? AE350_G3D_Z_WRITE_EN : 0u)
                              | AE350_G3D_Z_FUNC_LESS
                              | AE350_G3D_COLOR_WRITE_EN);

    v0.x = p0->sx; v0.y = p0->sy; v0.z = p0->fz;
    v0.r = (float)p0->r * inv256; v0.g = (float)p0->g * inv256; v0.b = (float)p0->b * inv256;
    v0.u = p0->u; v0.v = p0->v; v0.w = p0->w; v0.a = 0xFFu;

    v1.x = p1->sx; v1.y = p1->sy; v1.z = p1->fz;
    v1.r = (float)p1->r * inv256; v1.g = (float)p1->g * inv256; v1.b = (float)p1->b * inv256;
    v1.u = p1->u; v1.v = p1->v; v1.w = p1->w; v1.a = 0xFFu;

    v2.x = p2->sx; v2.y = p2->sy; v2.z = p2->fz;
    v2.r = (float)p2->r * inv256; v2.g = (float)p2->g * inv256; v2.b = (float)p2->b * inv256;
    v2.u = p2->u; v2.v = p2->v; v2.w = p2->w; v2.a = 0xFFu;

    if (!smooth) {
        v0.r = v2.r; v0.g = v2.g; v0.b = v2.b;
        v1.r = v2.r; v1.g = v2.g; v1.b = v2.b;
    }

    ae350_g3d_emit_triangle(
        &g_cb, &v0, &v1, &v2,
        xmin, ymin, xmax + 1, ymax + 1,
        use_tex ? zb->tex_w : 1, use_tex ? zb->tex_h : 1,
        use_tex, smooth, use_tex,
        0, z_cfg, 0, g_frame_tex_cfg);
}

static void setup_gl(ZBuffer *zb, int w, int h) {
    glInit(zb);
    glSetClearHook(gfx3d_hw_clear, 0);
    glViewport(0, 0, w, h);
    glMatrixMode(GL_PROJECTION);
    glLoadIdentity();
    float aspect = (float)w / (float)h;
    glFrustum(-0.6f * aspect, 0.6f * aspect, -0.6f, 0.6f, 1.5f, 12.0f);

    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    glEnable(GL_CULL_FACE);
    glCullFace(GL_BACK);
    glShadeModel(GL_SMOOTH);

    glEnable(GL_LIGHTING);
    glEnable(GL_LIGHT0);
    {
        float pos[4]  = { 3.0f, 4.0f, 5.0f, 0.0f };
        float diff[4] = { 0.85f, 0.85f, 0.80f, 1.0f };
        float amb[4]  = { 0.20f, 0.22f, 0.28f, 1.0f };
        float zero[4] = { 0.0f, 0.0f, 0.0f, 1.0f };
        glLightfv(GL_LIGHT0, GL_POSITION, pos);
        glLightfv(GL_LIGHT0, GL_DIFFUSE, diff);
        glLightfv(GL_LIGHT0, GL_AMBIENT, amb);
        glLightfv(GL_LIGHT0, GL_SPECULAR, zero);
    }
    glEnable(GL_COLOR_MATERIAL);
    glColor4f(1.0f, 1.0f, 1.0f, 1.0f);

    glEnable(GL_TEXTURE_2D);
    glBindTexture(GL_TEXTURE_2D, 1);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB, TEX_SIZE, TEX_SIZE, 0, GL_RGB, GL_UNSIGNED_SHORT_5_6_5, g_tex);
    glTexEnvi(GL_TEXTURE_ENV, GL_TEXTURE_ENV_MODE, GL_MODULATE);
    glClearColor(0.06f, 0.09f, 0.16f, 1.0f);
}

typedef struct {
    uint32_t fps_x100;
    uint32_t vsync_fps_x100;
    uint32_t avg_ren_cyc;
    uint32_t avg_tot_cyc;
    uint32_t avg_vtx_clip_cyc;
    uint32_t avg_setup_cyc;
    uint32_t avg_wait_cyc;
    uint32_t avg_present_cyc;
    uint32_t avg_hw_cyc;
    uint32_t cmd_bytes;
    uint32_t pixels_out;
    uint32_t tris_submitted;
    uint32_t tris_drawn;
} BenchRes;

static BenchRes run_bench(int w, int h, uint32_t offscreen_fb, int gfx2d_ok, int scale_2x) {
    ZBuffer *zb = ZB_open(w, h, (uint16_t *)(uintptr_t)offscreen_fb, (uint16_t *)(uintptr_t)BUF_Z);
    ZB_setHwBackend(zb, gfx3d_hw_draw_tri, gfx3d_hw_set_tex);
    g_tex_dirty = 0;
    g_cb.words = 0;
    setup_gl(zb, w, h);

    uint64_t sum_ren = 0u, sum_tot = 0u, sum_vtx_clip = 0u, sum_setup = 0u;
    uint64_t sum_wait = 0u, sum_pres = 0u, sum_hw = 0u;
    uint32_t last_tris_sub = 0u, last_tris_drawn = 0u;
    uint32_t last_cmd_bytes = 0u, last_pixels = 0u;
    unsigned slot = 0u;

    uint8_t default_z_cfg = (uint8_t)(AE350_G3D_Z_TEST_EN | AE350_G3D_Z_WRITE_EN
                                      | AE350_G3D_Z_FUNC_LESS | AE350_G3D_COLOR_WRITE_EN);

    for (int f = 0; f < BENCH_FRAMES; f++) {
        uint32_t target_fb = offscreen_fb;
        if (!scale_2x) {
            void *p = ae350_video_frame_data(slot);
            if (p) target_fb = (uint32_t)(uintptr_t)p;
            ZB_setTarget(zb, (uint16_t *)(uintptr_t)target_fb);
        }

        glResetStats();
        uint64_t t0 = tgl_rdcycle();

        gfx3d_begin_frame(target_fb, w, h, BUF_Z, default_z_cfg);
        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
        draw_mesh((float)f * 11.0f);
        ae350_g3d_emit_end(&g_cb);
        last_cmd_bytes = ae350_g3d_cmdbuf_bytes(&g_cb);

        uint64_t ts0 = tgl_rdcycle();
        ae350_gfx3d_submit_cmdlist(CMD_BUF_ADDR, last_cmd_bytes, 0x4000000u);
        uint64_t ts1 = tgl_rdcycle();
        g_cb.words = 0;

        last_pixels = ae350_gfx3d_pixels_out();
        sum_hw += ae350_gfx3d_cycles();

        uint64_t tp0 = ts1;
        if (scale_2x) {
            if (gfx2d_ok) {
                void *hdmi = ae350_video_frame_data(slot);
                if (hdmi) {
                    ae350_gfx2d_scale(
                        offscreen_fb, (uint32_t)w * 2u, (uint32_t)w, (uint32_t)h,
                        AE350_GFX2D_FMT_RGB565,
                        (uint32_t)(uintptr_t)hdmi, 1280u, 640u, 480u,
                        AE350_GFX2D_FMT_RGB565,
                        0u, 0u, 32768u, 32768u, 0xFFu, AE350_GFX2D_FLAG_BILINEAR);
                    ae350_gfx2d_wait(0x100000u);
                    ae350_video_present(slot);
                    slot ^= 1u;
                }
            }
        } else {
            ae350_video_present(slot);
            slot ^= 1u;
        }
        uint64_t t1 = tgl_rdcycle();

        TinyGLStats st;
        glGetStats(&st);
        sum_ren      += (ts1 - t0);
        sum_tot      += (t1 - t0);
        sum_vtx_clip += (st.cycles_vertex + st.cycles_clip);
        sum_setup    += st.cycles_raster;
        sum_wait     += (ts1 - ts0);
        sum_pres     += (t1 - tp0);
        last_tris_sub   = st.tris_submitted;
        last_tris_drawn = st.tris_drawn;
    }

    glClose();
    ZB_close(zb);

    BenchRes r;
    r.avg_ren_cyc      = (uint32_t)(sum_ren / BENCH_FRAMES);
    r.avg_tot_cyc      = (uint32_t)(sum_tot / BENCH_FRAMES);
    r.avg_vtx_clip_cyc = (uint32_t)(sum_vtx_clip / BENCH_FRAMES);
    r.avg_setup_cyc    = (uint32_t)(sum_setup / BENCH_FRAMES);
    r.avg_wait_cyc     = (uint32_t)(sum_wait / BENCH_FRAMES);
    r.avg_present_cyc  = (uint32_t)(sum_pres / BENCH_FRAMES);
    r.avg_hw_cyc       = (uint32_t)(sum_hw / BENCH_FRAMES);
    r.fps_x100         = r.avg_ren_cyc ? (uint32_t)((CPU_HZ * 100ULL) / r.avg_ren_cyc) : 0u;
    r.vsync_fps_x100   = r.avg_tot_cyc ? (uint32_t)((CPU_HZ * 100ULL) / r.avg_tot_cyc) : 0u;
    r.cmd_bytes        = last_cmd_bytes;
    r.pixels_out       = last_pixels;
    r.tris_submitted   = last_tris_sub;
    r.tris_drawn       = last_tris_drawn;
    return r;
}

static void print_res(const char *tag, const BenchRes *r) {
    uart_puts(tag);
    uart_puts(": fps="); uart_put_dec(r->fps_x100 / 100u);
    uart_putc('.');
    uint32_t frac = r->fps_x100 % 100u;
    if (frac < 10u) uart_putc('0');
    uart_put_dec(frac);
    uart_puts(" vsync_fps="); uart_put_dec(r->vsync_fps_x100 / 100u);
    uart_putc('.');
    uint32_t vfrac = r->vsync_fps_x100 % 100u;
    if (vfrac < 10u) uart_putc('0');
    uart_put_dec(vfrac);
    uart_puts(" ren_cyc="); uart_put_dec(r->avg_ren_cyc);
    uart_puts(" tot_cyc="); uart_put_dec(r->avg_tot_cyc);
    uart_puts(" vtx="); uart_put_dec(r->avg_vtx_clip_cyc);
    uart_puts(" setup="); uart_put_dec(r->avg_setup_cyc);
    uart_puts(" wait="); uart_put_dec(r->avg_wait_cyc);
    uart_puts(" pres="); uart_put_dec(r->avg_present_cyc);
    uart_puts(" hw100m="); uart_put_dec(r->avg_hw_cyc);
    uart_puts(" pix="); uart_put_dec(r->pixels_out);
    uart_puts(" cmdB="); uart_put_dec(r->cmd_bytes);
    uart_puts(" tris="); uart_put_dec(r->tris_drawn);
    uart_putc('/'); uart_put_dec(r->tris_submitted);
    uart_puts("\n");
    uart_drain();
}

int main(void) {
    __asm__ volatile("csrw 0x7cc,%0\ncsrs 0x7ca,%1" :: "r"(23), "r"(3) : "memory");
    for (unsigned i = 0u; i < 16u; i++) out[i] = 0u;
    out[0] = 0xC3900000u;

    build_texture();
    build_mesh();

    ae350_dma_sync_for_cpu(AE350_DIAG_VIDEO_FB0, 1280u * 480u);
    ae350_dma_sync_for_cpu(AE350_DIAG_VIDEO_FB1, 1280u * 480u);
    ae350_dma_sync_for_cpu(BUF_320, 640u * 240u);
    ae350_dma_sync_for_cpu(BUF_Z, 1280u * 480u);

    ae350_video_set_mode(0u, AE350_VIDEO_RGB565);
    ae350_video_init_buffers((void *)(uintptr_t)AE350_DIAG_VIDEO_FB0,
                             (void *)(uintptr_t)AE350_DIAG_VIDEO_FB1, 1280u);

    int gfx2d_ok = (ae350_gfx2d_probe() == AE350_GFX2D_OK) ? 1 : 0;
    ae350_gfx3d_init();

    uart_puts("AE350 TINYGL GFX3D v"); uart_put_dec(ae350_gfx3d_version());
    uart_puts(" gfx2d="); uart_put_dec((uint32_t)gfx2d_ok);
    uart_puts("\n");

    BenchRes r320 = run_bench(320, 240, BUF_320, gfx2d_ok, 1);
    BenchRes r640 = run_bench(640, 480, AE350_DIAG_VIDEO_FB0, gfx2d_ok, 0);

    out[1]  = (uint32_t)gfx2d_ok;
    out[2]  = r320.fps_x100;
    out[3]  = r320.avg_ren_cyc;
    out[4]  = r320.avg_vtx_clip_cyc;
    out[5]  = r320.avg_setup_cyc;
    out[6]  = r640.fps_x100;
    out[7]  = r640.avg_ren_cyc;
    out[8]  = r640.avg_vtx_clip_cyc;
    out[9]  = r640.avg_setup_cyc;
    out[10] = r640.tris_submitted;
    out[11] = r640.tris_drawn;
    out[12] = r640.avg_wait_cyc;
    out[13] = r640.avg_hw_cyc;
    out[14] = r640.pixels_out;
    out[15] = r640.cmd_bytes;
    out[0]  = 0xC3900001u;
    __asm__ volatile("fence rw,rw" ::: "memory");

    print_res("320x240", &r320);
    print_res("640x480", &r640);
    uart_puts("BENCH DONE\n");
    uart_drain();

    /* Continuous 640x480 HDMI demo + re-print summary at ~1.5s and ~3.5s for passive UART observers */
    {
        ZBuffer *zb = ZB_open(640, 480, (uint16_t *)(uintptr_t)AE350_DIAG_VIDEO_FB0,
                              (uint16_t *)(uintptr_t)BUF_Z);
        ZB_setHwBackend(zb, gfx3d_hw_draw_tri, gfx3d_hw_set_tex);
        g_tex_dirty = 0;
        g_cb.words = 0;
        setup_gl(zb, 640, 480);
        uint8_t z_cfg = (uint8_t)(AE350_G3D_Z_TEST_EN | AE350_G3D_Z_WRITE_EN
                                  | AE350_G3D_Z_FUNC_LESS | AE350_G3D_COLOR_WRITE_EN);
        unsigned slot = 0u;
        float ang = 0.0f;
        uint64_t t_boot_done = tgl_rdcycle();
        int reprinted = 0;

        for (;;) {
            void *p = ae350_video_frame_data(slot);
            uint32_t dst = p ? (uint32_t)(uintptr_t)p : AE350_DIAG_VIDEO_FB0;
            ZB_setTarget(zb, (uint16_t *)(uintptr_t)dst);
            gfx3d_begin_frame(dst, 640, 480, BUF_Z, z_cfg);
            glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
            draw_mesh(ang);
            ae350_g3d_emit_end(&g_cb);
            ae350_gfx3d_submit_cmdlist(CMD_BUF_ADDR, ae350_g3d_cmdbuf_bytes(&g_cb), 0x4000000u);
            g_cb.words = 0;
            if (p) {
                ae350_video_present(slot);
                slot ^= 1u;
            }
            ang += 2.0f;
            if (ang >= 360.0f) ang -= 360.0f;

            uint64_t dt = tgl_rdcycle() - t_boot_done;
            if ((reprinted == 0 && dt > 1200000000ULL) ||
                (reprinted == 1 && dt > 2800000000ULL)) {
                reprinted++;
                print_res("320x240", &r320);
                print_res("640x480", &r640);
                uart_puts("BENCH DONE\n");
                uart_drain();
            }
        }
    }
}
