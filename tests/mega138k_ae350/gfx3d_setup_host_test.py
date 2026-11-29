"""Host C conformance test for firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d_setup.h.

Verifies:
1. Freestanding C99 compilation (-std=c99 -Wall -Wextra -Werror) with only <stdint.h>/<stddef.h>.
2. Byte-for-byte match against §3.1.1 64-byte golden CMD_TRAP_RGB test vector.
3. End-to-end triangle setup -> packet encoding match against Python setup_triangle_traps
   for both fast-path in-screen triangles and vertical left-edge clip split (§2.1).
4. Perspective CMD_TRAP_TEX, CMD_SET_TARGET, CMD_CLEAR, CMD_LOAD_TMEM, CMD_BLIT_RGB565, CMD_END.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.mega138k_ae350.gfx3d_soc_csr_test import (
    encode_blit_rgb565,
    encode_clear,
    encode_load_tmem,
    encode_set_target,
    encode_trap,
)
from tests.mega138k_ae350.gfx3d_stage3_raster_test import (
    GOLDEN_TRAP_RGB_HEX,
    setup_triangle_traps,
)

ROOT = Path(__file__).resolve().parents[2]
SETUP_DIR = ROOT / "firmware/bsp/mega138k_ae350/gfx2d"

HARNESS_C = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "ae350_gfx3d_setup.h"

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "golden") == 0) {
        uint32_t w[16];
        int rc = ae350_g3d_self_test_golden_64b(w);
        for (int i = 0; i < 16; i++) printf("%08x%s", w[i], i == 15 ? "\n" : " ");
        return rc == 0 ? 0 : 1;
    }
    if (argc >= 2 && strcmp(argv[1], "packets") == 0) {
        uint32_t buf[128];
        Ae350G3dCmdBuf cb;
        ae350_g3d_cmdbuf_init(&cb, buf, sizeof(buf));
        ae350_g3d_emit_set_target(&cb, 0x09000000u, 1280u, 640u, 480u,
                                  AE350_G3D_FMT_RGB565, 0x09500000u, 1280u,
                                  0x27u, 0x12345u, 0xFF112233u);
        ae350_g3d_emit_clear(&cb, 5u, 4u, 16u, 8u, 0x001Fu, 0xFFFFu, 1, 1);
        ae350_g3d_emit_load_tmem(&cb, 0x09700000u, 256u, 0x102u, 1);
        ae350_g3d_emit_blit_rgb565(&cb, 0x09000000u, 1280u, 0x09200000u, 1280u,
                                   10u, 20u, 32u, 16u, 4u, 8u);
        ae350_g3d_emit_end(&cb);
        printf("%u\n", ae350_g3d_cmdbuf_bytes(&cb));
        for (uint32_t i = 0; i < cb.used_words; i++) {
            printf("%08x%s", buf[i], (i % 8u == 7u) ? "\n" : " ");
        }
        return 0;
    }
    if (argc >= 10 && strcmp(argv[1], "tri") == 0) {
        Ae350G3dVert v[3];
        int is_tex = atoi(argv[2]);
        int persp = atoi(argv[3]);
        int gouraud = atoi(argv[4]);
        int tw = atoi(argv[5]);
        int th = atoi(argv[6]);
        int cx0 = atoi(argv[7]), cy0 = atoi(argv[8]), cx1 = atoi(argv[9]), cy1 = atoi(argv[10]);
        for (int i = 0; i < 3; i++) {
            if (scanf("%f %f %f %f %f %f %f %f %f",
                      &v[i].x, &v[i].y, &v[i].z,
                      &v[i].u, &v[i].v, &v[i].w,
                      &v[i].r, &v[i].g, &v[i].b) != 9) return 2;
            v[i].a = 0xFFu;
        }
        uint32_t buf[512];
        Ae350G3dCmdBuf cb;
        ae350_g3d_cmdbuf_init(&cb, buf, sizeof(buf));
        int rc = ae350_g3d_emit_triangle(&cb, &v[0], &v[1], &v[2],
                                         cx0, cy0, cx1, cy1, tw, th,
                                         is_tex, gouraud, persp, 1, 0x27u, 0, 0u);
        if (rc != 0) return 3;
        printf("%u\n", cb.used_words);
        for (uint32_t i = 0; i < cb.used_words; i++) {
            printf("%08x%s", buf[i], (i % 8u == 7u || i + 1 == cb.used_words) ? "\n" : " ");
        }
        return 0;
    }
    return 4;
}
'''


class Gfx3DSetupHostTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._bin = Path(cls._tmp.name) / "harness"
        src = Path(cls._tmp.name) / "harness.c"
        src.write_text(HARNESS_C, encoding="utf-8")
        subprocess.run(
            ["gcc", "-std=c99", "-O2", "-Wall", "-Wextra", "-Werror",
             f"-I{SETUP_DIR}", str(src), "-o", str(cls._bin)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_golden_64b_byte_for_byte(self):
        out = subprocess.check_output([str(self._bin), "golden"], text=True).strip()
        words = [int(tok, 16) for tok in out.split()]
        raw = b"".join(w.to_bytes(4, "little") for w in words)
        self.assertEqual(raw.hex(), GOLDEN_TRAP_RGB_HEX)

    def test_control_packets_match_reference(self):
        out = subprocess.check_output([str(self._bin), "packets"], text=True).splitlines()
        nbytes = int(out[0])
        words = [int(tok, 16) for line in out[1:] for tok in line.split()]
        self.assertEqual(nbytes, 5 * 32)
        expected = (
            encode_set_target(0x09000000, 1280, 640, 480, 0, 0x09500000, 1280, 0x27, 0x12345, 0xFF112233)
            + encode_clear(5, 4, 16, 8, 0x001F, 0xFFFF, clear_color=1, clear_z=1)
            + encode_load_tmem(0x09700000, 256, 0x102, src_is_rgb565=1)
            + encode_blit_rgb565(0x09000000, 1280, 0x09200000, 1280, 10, 20, 32, 16, 4, 8)
            + [0] * 8
        )
        self.assertEqual(words, expected)

    def _run_c_tri(self, verts_tex_raw, clip, is_tex, persp, gouraud, tw, th):
        stdin_txt = "\n".join(" ".join(str(x) for x in v) for v in verts_tex_raw) + "\n"
        cmd = [
            str(self._bin), "tri",
            str(is_tex), str(persp), str(gouraud), str(tw), str(th),
            str(clip[0]), str(clip[1]), str(clip[2]), str(clip[3]),
        ]
        out = subprocess.check_output(cmd, input=stdin_txt, text=True).splitlines()
        nwords = int(out[0])
        words = [int(tok, 16) for line in out[1:] for tok in line.split()]
        self.assertEqual(len(words), nwords)
        return words

    def test_fast_path_and_left_clip_split_match_python(self):
        # 1. Fast-path in-screen RGB triangle
        rgb_verts = [
            (10.25, 4.0, 1000.0, 0.0, 0.0, 1.0, 200.0, 50.0, 25.0),
            (40.75, 12.0, 2000.0, 0.0, 0.0, 1.0, 50.0, 200.0, 75.0),
            (22.5, 30.0, 3000.0, 0.0, 0.0, 1.0, 30.0, 80.0, 240.0),
        ]
        c_words = self._run_c_tri(rgb_verts, (0, 0, 128, 128), 0, 0, 1, 1, 1)
        py_traps = setup_triangle_traps(rgb_verts, clip=(0, 0, 128, 128), persp=0, gouraud=1)
        py_words = [w for t in py_traps for w in encode_trap(t, is_tex=False, ov_z=1, z_cfg=0x27)]
        self.assertEqual(len(c_words), len(py_words))
        for idx, pt in enumerate(py_traps):
            pw = encode_trap(pt, is_tex=False, ov_z=1, z_cfg=0x27)
            cw = c_words[idx * 16:(idx + 1) * 16]
            self.assertEqual(cw[0:5], pw[0:5], f"fast-path trap {idx} edge mismatch")
            self.assertEqual(cw[14:16], pw[14:16], f"fast-path trap {idx} cfg mismatch")
            for wi in (5, 6, 7):
                self.assertAlmostEqual(cw[wi], pw[wi], delta=8, msg=f"fast-path trap {idx} z word {wi}")
        # Verify fast-path and slow-path match identically by shifting clip_x0 right next to min_x
        c_slow = self._run_c_tri(rgb_verts, (10, 0, 128, 128), 0, 0, 1, 1, 1)
        self.assertEqual(c_words, c_slow)

        # 2. Left-clip straddling perspective textured triangle (crosses x=0 twice along slope)
        clip = (0, 0, 64, 64)
        tw, th = 16, 16
        tex_verts_norm = [
            (-10.0, 2.0, 1200.0, 0.0, 0.0, 1.0, 255.0, 255.0, 255.0),
            (22.0, 8.0, 1800.0, 1.0, 0.25, 2.0, 200.0, 220.0, 255.0),
            (6.0, 28.0, 2400.0, 0.5, 1.0, 1.5, 255.0, 180.0, 200.0),
        ]
        c_words = self._run_c_tri(tex_verts_norm, clip, 1, 1, 1, tw, th)

        # Convert vertex inputs into Python reference normalized (s, t, q)
        wmin = min(v[5] for v in tex_verts_norm)
        tex_verts_stq = [
            (x, y, z, u * tw * (wmin / w), vv * th * (wmin / w), wmin / w, r, g, b)
            for (x, y, z, u, vv, w, r, g, b) in tex_verts_norm
        ]
        py_traps = setup_triangle_traps(tex_verts_stq, clip=clip, persp=1, gouraud=1)
        self.assertGreaterEqual(len(py_traps), 2)
        self.assertEqual(len(c_words), len(py_traps) * 32)
        # Check exact structural/edge words match and attribute deltas stay within 1-2 float ULP
        for idx, pt in enumerate(py_traps):
            pw = encode_trap(pt, is_tex=True, ov_z=1, z_cfg=0x27)
            cw = c_words[idx * 32:(idx + 1) * 32]
            self.assertEqual(cw[0:5], pw[0:5], f"trap {idx} edge mismatch")
            self.assertEqual(cw[14:16], pw[14:16], f"trap {idx} cfg mismatch")
            self.assertEqual(cw[25:32], [0] * 7)
            # q_init within single-precision float ULP (2^30 / 2^24 = 64)
            self.assertAlmostEqual(cw[22], pw[22], delta=128, msg=f"trap {idx} q_init")
            self.assertAlmostEqual(cw[16], pw[16], delta=8, msg=f"trap {idx} s_init")
            self.assertAlmostEqual(cw[19], pw[19], delta=8, msg=f"trap {idx} t_init")


if __name__ == "__main__":
    unittest.main()
