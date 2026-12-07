/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
#ifndef _AE350_GFX3D_UAPI_H
#define _AE350_GFX3D_UAPI_H

#include <linux/ioctl.h>
#include <linux/types.h>

#define AE350_GFX3D_ABI_VERSION          2u
#define AE350_GFX3D_MAX_W                640u
#define AE350_GFX3D_MAX_H                480u
#define AE350_GFX3D_TMEM_MAX_TEXELS      4096u
#define AE350_GFX3D_CMD_MAX_BYTES        (512u * 1024u)
/* Reserve 32 B prefix (CMD_SET_TARGET) + up to 64 B tail (CMD_BLIT_RGB565 + CMD_END). */
#define AE350_GFX3D_USER_CMD_MAX_BYTES   (AE350_GFX3D_CMD_MAX_BYTES - 96u)

/* Submit flags */
#define AE350_GFX3D_SUBMIT_DIRECT_EXCLUSIVE (1u << 0)
/*
 * Return once the job is launched instead of after it completes. The kernel
 * copies the command list before returning, so the caller may reuse its
 * buffer at once. At most one job is in flight; the next submit (from any
 * client) first completes it. pixels_out/hw_cycles report the jobs of this
 * client that completed since its previous report, so an async submit reports
 * the job before it. AE350_GFX3D_IOC_WAIT completes the in-flight job; call it
 * before reading the color mmap or any pixels a direct present produced.
 * Kernels without async support reject this flag with -EINVAL.
 */
#define AE350_GFX3D_SUBMIT_ASYNC            (1u << 1)
/*
 * MAPPED: the command list is in one of the client's two mapped command
 * buffers instead of a user pointer; cmd_ptr is the buffer index (0 or 1).
 * mmap(AE350_GFX3D_UCMD_MMAP_OFFSET, 2 * AE350_GFX3D_UCMD_BYTES, MAP_SHARED)
 * maps both buffers back to back. The client writes its commands from byte
 * 32 of a buffer; bytes [0, 32) and the bytes after the list belong to the
 * kernel. Submitting a buffer takes it from the client: the kernel validates
 * and runs the list in place, and the client's next access to that buffer
 * waits until the job has finished.
 */
#define AE350_GFX3D_SUBMIT_MAPPED           (1u << 2)
#define AE350_GFX3D_UCMD_BYTES           AE350_GFX3D_CMD_MAX_BYTES
#define AE350_GFX3D_UCMD_MMAP_OFFSET     0x10000000u

struct ae350_gfx3d_info {
	__u32 version;
	__u32 hw_version;
	__u32 max_width;
	__u32 max_height;
	__u32 cmd_max_bytes;
	__u32 color_mmap_bytes;
	__u32 tmem_texels;
	__u32 fb_width;
	__u32 fb_height;
	__u32 fb_format;
};

struct ae350_gfx3d_tex {
	__u32 width;
	__u32 height;
	__u32 bilinear;
	__u32 wrap_u;
	__u32 wrap_v;
	__u32 pad;
	__u64 rgb565_ptr;
};

struct ae350_gfx3d_submit_cmdlist {
	__u32 width;
	__u32 height;
	__u32 cmd_bytes;
	__u32 flags;
	__u64 cmd_ptr;
	__u32 present_en;
	__u32 present_src_x;
	__u32 present_src_y;
	__u32 present_dst_x;
	__u32 present_dst_y;
	__u32 present_w;
	__u32 present_h;
	__u32 pixels_out;
	__u32 hw_cycles;
	__u32 reserved;
};

/* Completes the in-flight job; reports this client's unreported completions. */
struct ae350_gfx3d_wait {
	__u32 pixels_out;
	__u32 hw_cycles;
	__u32 jobs;
	__u32 reserved;
};

#define AE350_GFX3D_IOC_INFO           _IOR('G', 0x01, struct ae350_gfx3d_info)
#define AE350_GFX3D_IOC_UPLOAD_TEX     _IOW('G', 0x03, struct ae350_gfx3d_tex)
#define AE350_GFX3D_IOC_SUBMIT_CMDLIST _IOWR('G', 0x06, struct ae350_gfx3d_submit_cmdlist)
#define AE350_GFX3D_IOC_WAIT           _IOR('G', 0x07, struct ae350_gfx3d_wait)

#endif /* _AE350_GFX3D_UAPI_H */
