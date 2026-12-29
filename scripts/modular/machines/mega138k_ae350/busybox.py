"""Build the AE350 RV32IMFD (no-A) rootfs: Xfbdev + OpenGL/GLX, Tiny Core desktop, or router."""
import gzip
import hashlib
import json
import shlex
import shutil
import subprocess
import urllib.request
from pathlib import Path

from scripts.modular.storage import digest, file_hash, source_file_hash, SOURCE_HASH_FORMAT
from scripts.modular.workspace import location, working
from scripts.modular.machines.mega138k_ae350.upstream import archive

SOURCES = {
    'musl-1.2.5.tar.gz': (
        'https://musl.libc.org/releases/musl-1.2.5.tar.gz',
        'a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4',
    ),
    'busybox-1.37.0.tar.bz2': (
        'https://busybox.net/downloads/busybox-1.37.0.tar.bz2',
        '3311dff32e746499f4df0d5df04d7eb396382d7e108bb9250e7b519b837043a4',
    ),
    'zlib-1.3.1.tar.xz': (
        'https://github.com/madler/zlib/releases/download/v1.3.1/zlib-1.3.1.tar.xz',
        '38ef96b8dfe510d42707d9c781877914792541133e1870841463bfa73f883e32',
    ),
    'xorgproto-2024.1.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/proto/xorgproto-2024.1.tar.xz',
        '372225fd40815b8423547f5d890c5debc72e88b91088fbfb13158c20495ccb59',
    ),
    'xtrans-1.5.0.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/xtrans-1.5.0.tar.xz',
        '1ba4b703696bfddbf40bacf25bce4e3efb2a0088878f017a50e9884b0c8fb1bd',
    ),
    'libXau-1.0.11.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libXau-1.0.11.tar.xz',
        'f3fa3282f5570c3f6bd620244438dbfbdd580fc80f02f549587a0f8ab329bbeb',
    ),
    'libXdmcp-1.1.5.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libXdmcp-1.1.5.tar.xz',
        'd8a5222828c3adab70adf69a5583f1d32eb5ece04304f7f8392b6a353aa2228c',
    ),
    'xcb-proto-1.17.0.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/proto/xcb-proto-1.17.0.tar.xz',
        '2c1bacd2110f4799f74de6ebb714b94cf6f80fb112316b1219480fd22562148c',
    ),
    'libxcb-1.17.0.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libxcb-1.17.0.tar.xz',
        '599ebf9996710fea71622e6e184f3a8ad5b43d0e5fa8c4e407123c88a59a6d55',
    ),
    'libX11-1.8.10.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libX11-1.8.10.tar.xz',
        '2b3b3dad9347db41dca56beb7db5878f283bde1142f04d9f8e478af435dfdc53',
    ),
    'libXext-1.3.6.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libXext-1.3.6.tar.xz',
        'edb59fa23994e405fdc5b400afdf5820ae6160b94f35e3dc3da4457a16e89753',
    ),
    'libfontenc-1.1.8.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libfontenc-1.1.8.tar.xz',
        '7b02c3d405236e0d86806b1de9d6868fe60c313628b38350b032914aa4fd14c6',
    ),
    'libXfont2-2.0.7.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libXfont2-2.0.7.tar.xz',
        '8b7b82fdeba48769b69433e8e3fbb984a5f6bf368b0d5f47abeec49de3e58efb',
    ),
    'pixman-0.42.2.tar.gz': (
        'https://www.cairographics.org/releases/pixman-0.42.2.tar.gz',
        'ea1480efada2fd948bc75366f7c349e1c96d3297d09a3fe62626e38e234a625e',
    ),
    'libxkbfile-1.1.3.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/lib/libxkbfile-1.1.3.tar.xz',
        'a9b63eea997abb9ee6a8b4fbb515831c841f471af845a09de443b28003874bec',
    ),
    'libmd-1.1.0.tar.xz': (
        'https://archive.hadrons.org/software/libmd/libmd-1.1.0.tar.xz',
        '1bd6aa42275313af3141c7cf2e5b964e8b1fd488025caf2f971f43b00776b332',
    ),
    'xkbcomp-1.4.7.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/app/xkbcomp-1.4.7.tar.xz',
        '0a288114e5f44e31987042c79aecff1ffad53a8154b8ec971c24a69a80f81f77',
    ),
    'xkeyboard-config-2.35.1.tar.xz': (
        'https://xorg.freedesktop.org/archive/individual/data/xkeyboard-config/xkeyboard-config-2.35.1.tar.xz',
        '18ce50ff0c74ae6093062bce1aeab3d363913ea35162fe271f8a0ce399de85cc',
    ),
    'xorg-server-1.19.7.tar.bz2': (
        'https://xorg.freedesktop.org/archive/individual/xserver/xorg-server-1.19.7.tar.bz2',
        '7112f7128a4f5b06ceb8bba1bdc5e5c9e0fae682a42d35218bc12ba693f4c80c',
    ),
}

CORE_REV = 'dd2d15f6d8dc65517ff75fb088df0fd54d926c62'
DESKTOP_SOURCES = {
    f'Core-scripts-{CORE_REV}.tar.gz': (
        f'https://codeload.github.com/tinycorelinux/Core-scripts/tar.gz/{CORE_REV}',
        'b1f28b439df5f74cd432b4467ce1c9a7b9f69e9870b89a075c24bf32282940a2',
    ),
    'jwm-2.4.6.tar.xz': (
        'https://github.com/joewing/jwm/releases/download/v2.4.6/jwm-2.4.6.tar.xz',
        'b5871ec28317594b3fa22b83ed5524cc911d498c455eaab3ae68def195dd802d',
    ),
    'st-0.2.1.tar.gz': (
        'https://dl.suckless.org/st/st-0.2.1.tar.gz',
        '4bf5817483d3274fae9a205e692b308a5fd0cfcb55ed9f3761d2c564b4f7d897',
    ),
}

# Router profile: no X11; full iproute2, ethtool, dropbear, e2fsprogs and the Junos-style cli.
# The system is a squashfs (rootfs.squashfs, one per A/B slot); the kernel embeds only a
# small loader initramfs (loader.cpio) that mounts it under a tmpfs overlay.
ROUTER_SOURCES = {
    'libmnl-1.0.5.tar.bz2': (
        'https://www.netfilter.org/projects/libmnl/files/libmnl-1.0.5.tar.bz2',
        '274b9b919ef3152bfb3da3a13c950dd60d6e2bcd54230ffeca298d03b40d0525',
    ),
    'iproute2-6.18.0.tar.xz': (
        'https://www.kernel.org/pub/linux/utils/net/iproute2/iproute2-6.18.0.tar.xz',
        '6ba520e1975e4c50dc931eeae91ea37c198b8a173744885f8895b84325f9d456',
    ),
    'ethtool-6.15.tar.xz': (
        'https://www.kernel.org/pub/software/network/ethtool/ethtool-6.15.tar.xz',
        '9477c365114d910120aaec5336a1d16196c833d8486f7c6da67bedef57880ade',
    ),
    'dropbear-2026.95.tar.bz2': (
        'https://matt.ucc.asn.au/dropbear/releases/dropbear-2026.95.tar.bz2',
        '931b8ed5e8f5493951af656bf0e52164e7cc49a073f8942fabb580472680ad36',
    ),
    'e2fsprogs-1.47.4.tar.xz': (
        'https://www.kernel.org/pub/linux/kernel/people/tytso/e2fsprogs/v1.47.4/e2fsprogs-1.47.4.tar.xz',
        'fd5bf388cbdbe006a3d3b318d983b2948382440acc85a87f1e7d108653e8db0b',
    ),
}
BASE_SOURCES = ('musl-1.2.5.tar.gz', 'busybox-1.37.0.tar.bz2', 'zlib-1.3.1.tar.xz')
ROUTER_BINARIES = ('busybox', 'ip', 'tc', 'ss', 'bridge', 'ethtool', 'dropbearmulti', 'mke2fs', 'e2fsck',
                   'tune2fs', 'cli')
# Development boots hand the squashfs to the kernel as an initrd: it must fit os.initrd.
MAX_ROOTFS_SQUASHFS_BYTES = 64 * 1024 * 1024

MAX_INITRD_GZ_BYTES = int(5.2 * 1024 * 1024)

NIX_TOOLS = (
    'nixpkgs#pkg-config',
    'nixpkgs#gnum4',
    'nixpkgs#autoconf',
    'nixpkgs#automake',
    'nixpkgs#libtool',
    'nixpkgs#bzip2',
    'nixpkgs#xz',
    'nixpkgs#patch',
    'nixpkgs#gawk',
    'nixpkgs#gcc',
    'nixpkgs#findutils',
    'nixpkgs#gnused',
    'nixpkgs#gnugrep',
    'nixpkgs#meson',
    'nixpkgs#ninja',
    'nixpkgs#libxslt',
    'nixpkgs#perl',
    'nixpkgs#gettext',
    'nixpkgs#file',
    'nixpkgs#gzip',
    'nixpkgs#cpio',
    'nixpkgs#gnutar',
    'nixpkgs#coreutils',
)


def _ensure_sources(store, sources):
    cache = store.build / 'cache/upstream'
    cache.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in sources.items():
        path = cache / name
        if not path.exists():
            req = urllib.request.Request(url, headers={'User-Agent': 'curl/8.0'})
            with urllib.request.urlopen(req, timeout=120) as resp:
                path.write_bytes(resp.read())
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f'Source checksum mismatch for {name}: got {actual}, expected {expected}')
    return cache


def _recipe(store, sources, router=False):
    root = store.root
    files = [
        *sorted((root / 'firmware/linux/x11-gl').rglob('*')),
        *(sorted((root / 'firmware/linux/router').rglob('*')) if router else []),
        *sorted((root / 'firmware/vendor/tinygl').rglob('*')),
        root / 'firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d_setup.h',
        root / 'firmware/linux/ae350_gfx3d_uapi.h',
        root / 'firmware/linux/ae350/patches/40-up-cmpxchg-syscall.patch',
        Path(__file__).resolve(),
    ]
    return {
        **{
            str(p.relative_to(root)).replace('\\', '/'): source_file_hash(p)
            for p in files if p.is_file()
        },
        'sources': {k: v[1] for k, v in sources.items()},
        **({'profile': 'router'} if router else {}),
    }


def _build_script(store, work, out, cache, linux_src, desktop, router=False):
    port = store.root / 'firmware/linux/x11-gl'
    router_port = store.root / 'firmware/linux/router'
    tinygl = store.root / 'firmware/vendor/tinygl'
    g3d_setup_h = store.root / 'firmware/bsp/mega138k_ae350/gfx2d/ae350_gfx3d_setup.h'
    uapi_h = store.root / 'firmware/linux/ae350_gfx3d_uapi.h'

    script = f'''#!/usr/bin/env bash
set -euo pipefail

ROOT={shlex.quote(str(store.root))}
WORK={shlex.quote(str(work))}
OUT={shlex.quote(str(out))}
CACHE={shlex.quote(str(cache))}
LINUX_SRC={shlex.quote(str(linux_src))}
PORT={shlex.quote(str(port))}
TINYGL={shlex.quote(str(tinygl))}
G3D_SETUP_H={shlex.quote(str(g3d_setup_h))}
UAPI_H={shlex.quote(str(uapi_h))}
ROUTER_PORT={shlex.quote(str(router_port))}

SRC="$WORK/src"
SYSROOT="$WORK/sysroot"
ROOTFS="$WORK/rootfs"
STAMPS="$WORK/stamps"
BIN="$WORK/bin"

mkdir -p "$WORK" "$OUT" "$SRC" "$SYSROOT/include" "$SYSROOT/lib/pkgconfig" "$STAMPS" "$BIN"

export PKG_CONFIG_PATH="$SYSROOT/lib/pkgconfig:$SYSROOT/share/pkgconfig"
export PKG_CONFIG_LIBDIR="$SYSROOT/lib/pkgconfig:$SYSROOT/share/pkgconfig"
export PKG_CONFIG_SYSROOT_DIR=""
export MAKEFLAGS="-j$(nproc)"

# Symlink bare-metal binutils under target triple for autoconf --host=riscv32-unknown-linux-gnu
for tool in ar ranlib strip nm objdump readelf as ld; do
    ln -sf "$(command -v riscv-none-elf-$tool)" "$BIN/riscv32-unknown-linux-gnu-$tool"
done

cat > "$BIN/riscv32-pkg-config" <<EOF
#!/usr/bin/env bash
export PKG_CONFIG_PATH="$SYSROOT/lib/pkgconfig:$SYSROOT/share/pkgconfig"
export PKG_CONFIG_LIBDIR="$SYSROOT/lib/pkgconfig:$SYSROOT/share/pkgconfig"
unset PKG_CONFIG_SYSROOT_DIR
exec "$(command -v pkg-config)" --static "\\$@"
EOF
chmod +x "$BIN/riscv32-pkg-config"
export PKG_CONFIG="$BIN/riscv32-pkg-config"

# 0. Fresh Linux UAPI headers (includes patched __NR_riscv_up_cmpxchg = 257) + gen_init_cpio
UAPI_INC="$WORK/linux-uapi/include"
GEN_CPIO="$WORK/gen_init_cpio"
if [ ! -f "$STAMPS/linux-uapi.done" ] || ! grep -q riscv_up_cmpxchg "$UAPI_INC/asm/unistd_32.h" 2>/dev/null; then
    mkdir -p "$WORK/uapi-obj" "$WORK/linux-uapi"
    make -C "$LINUX_SRC" ARCH=riscv O="$WORK/uapi-obj" INSTALL_HDR_PATH="$WORK/linux-uapi" headers_install
    gcc -O2 "$LINUX_SRC/usr/gen_init_cpio.c" -o "$GEN_CPIO"
    touch "$STAMPS/linux-uapi.done"
fi
if [ ! -x "$GEN_CPIO" ]; then
    gcc -O2 "$LINUX_SRC/usr/gen_init_cpio.c" -o "$GEN_CPIO"
fi
cp "$G3D_SETUP_H" "$SYSROOT/include/ae350_gfx3d_setup.h"
cp "$UAPI_H" "$SYSROOT/include/ae350_gfx3d_uapi.h"

# Helper to extract once
unpack() {{
    local archive="$1"
    local dir="$2"
    if [ ! -d "$SRC/$dir" ]; then
        tar xf "$CACHE/$archive" -C "$SRC"
    fi
}}

# 1. Static musl 1.2.5 patched with syscall 257 UP CAS + libae350_atomic.a (ZERO A-extension!)
LIBGCC=$(riscv-none-elf-gcc -march=rv32imfd_zicsr_zifencei -mabi=ilp32d -print-libgcc-file-name)
# Invalidate static consumers when the libc build recipe changes.
MUSL_RECIPE="musl-1.2.5-up-cas-oldmalloc-v1"
if [ "$(cat "$STAMPS/musl.done" 2>/dev/null || true)" != "$MUSL_RECIPE" ]; then
    rm -f "$STAMPS/"*.done
    rm -rf "$SRC/musl-1.2.5"
    unpack musl-1.2.5.tar.gz musl-1.2.5
    cat > "$SRC/musl-1.2.5/arch/riscv32/atomic_arch.h" <<'EOF'
#define a_barrier a_barrier
static inline void a_barrier(void)
{{
	__asm__ __volatile__("fence rw,rw" ::: "memory");
}}

#define a_cas a_cas
static inline int a_cas(volatile int *p, int t, int s)
{{
	register int a0 __asm__("a0") = (int)p;
	register int a1 __asm__("a1") = t;
	register int a2 __asm__("a2") = s;
	register int a7 __asm__("a7") = 257;
	__asm__ __volatile__("ecall"
			     : "+r"(a0)
			     : "r"(a1), "r"(a2), "r"(a7)
			     : "memory");
	return a0;
}}
EOF
    cat > "$BIN/gcc-rv32imfd-stage1" <<'EOF'
#!/usr/bin/env bash
exec riscv-none-elf-gcc -march=rv32imfd_zicsr_zifencei -mabi=ilp32d "$@"
EOF
    chmod +x "$BIN/gcc-rv32imfd-stage1"
    pushd "$SRC/musl-1.2.5" >/dev/null
    CC="$BIN/gcc-rv32imfd-stage1" AR=riscv-none-elf-ar RANLIB=riscv-none-elf-ranlib LIBCC="$LIBGCC" \
        ./configure --target=riscv32 --prefix="$SYSROOT" --disable-shared --enable-wrapper=gcc --with-malloc=oldmalloc
    make
    make install
    popd >/dev/null
    sed -i 's/crtbeginS\\.o/crtbegin.o/; s/crtendS\\.o/crtend.o/' "$SYSROOT/lib/musl-gcc.specs"
    sed -i '/^\\*esp_link:/,$d' "$SYSROOT/lib/musl-gcc.specs"
    printf '*lib:\\n-lc -lae350_atomic\\n\\n' >> "$SYSROOT/lib/musl-gcc.specs"
    printf "%s\n" "$MUSL_RECIPE" > "$STAMPS/musl.done"
fi

# Always refresh libae350_atomic.a cleanly if its source changed
cat > "$BIN/riscv32-unknown-linux-gnu-gcc" <<EOF
#!/usr/bin/env bash
exec riscv-none-elf-gcc -march=rv32imfd_zicsr_zifencei -mabi=ilp32d -D__linux__=1 -D__unix__=1 -Wl,-m,elf32lriscv -specs "$SYSROOT/lib/musl-gcc.specs" -isystem "$UAPI_INC" -I"$SYSROOT/include" -L"$SYSROOT/lib" "\\$@"
EOF
chmod +x "$BIN/riscv32-unknown-linux-gnu-gcc"
export PATH="$BIN:$PATH"

riscv-none-elf-gcc -march=rv32imfd_zicsr_zifencei -mabi=ilp32d -O2 -Wall -Wextra -Wno-builtin-declaration-mismatch \
    -D__linux__=1 -D__unix__=1 -nostdinc -isystem "$SYSROOT/include" -isystem "$UAPI_INC" \
    -c "$PORT/libae350_atomic.c" -o "$WORK/libae350_atomic.o"
riscv-none-elf-ar rcs "$SYSROOT/lib/libae350_atomic.a" "$WORK/libae350_atomic.o"

CROSS_CC="$BIN/riscv32-unknown-linux-gnu-gcc"
CROSS_FLAGS="-O2 -D_GNU_SOURCE -Wno-error=incompatible-pointer-types -Wno-error=implicit-function-declaration -Wno-error=int-conversion"
CROSS_HOST="riscv32-unknown-linux-gnu"

build_autotools() {{
    local pkg="$1"
    local archive="$2"
    local dir="$3"
    shift 3
    if [ -f "$STAMPS/$pkg.done" ]; then
        return 0
    fi
    rm -rf "$SRC/$dir"
    unpack "$archive" "$dir"
    pushd "$SRC/$dir" >/dev/null
    if [ "$pkg" = jwm ]; then
        sed -i 's/^LDFLAGS = @LDFLAGS@$/& @LIBS@/' src/Makefile.in
    fi
    CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" RANLIB="$BIN/riscv32-unknown-linux-gnu-ranlib" \
        LD="$BIN/riscv32-unknown-linux-gnu-ld" STRIP="$BIN/riscv32-unknown-linux-gnu-strip" \
        CFLAGS="$CROSS_FLAGS -I$SYSROOT/include" LDFLAGS="-static -L$SYSROOT/lib" \
        CC_FOR_BUILD="gcc" CFLAGS_FOR_BUILD="-O2" CPPFLAGS_FOR_BUILD="" LDFLAGS_FOR_BUILD="" \
        ./configure --host="$CROSS_HOST" --prefix="$SYSROOT" --disable-shared --enable-static "$@"
    make
    make install
    popd >/dev/null
    touch "$STAMPS/$pkg.done"
}}

# 2. zlib 1.3.1
if [ ! -f "$STAMPS/zlib.done" ]; then
    rm -rf "$SRC/zlib-1.3.1"
    unpack zlib-1.3.1.tar.xz zlib-1.3.1
    pushd "$SRC/zlib-1.3.1" >/dev/null
    CHOST="$CROSS_HOST" CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" RANLIB="$BIN/riscv32-unknown-linux-gnu-ranlib" \
        CFLAGS="-O2" ./configure --prefix="$SYSROOT" --static
    make
    make install
    popd >/dev/null
    touch "$STAMPS/zlib.done"
fi

if [ {int(router)} = 0 ]; then
# 3. X11 protocols & libraries (static)
build_autotools xorgproto xorgproto-2024.1.tar.xz xorgproto-2024.1
build_autotools xtrans xtrans-1.5.0.tar.xz xtrans-1.5.0
build_autotools libXau libXau-1.0.11.tar.xz libXau-1.0.11
build_autotools libXdmcp libXdmcp-1.1.5.tar.xz libXdmcp-1.1.5
build_autotools xcb-proto xcb-proto-1.17.0.tar.xz xcb-proto-1.17.0
build_autotools libxcb libxcb-1.17.0.tar.xz libxcb-1.17.0 --disable-build-docs --disable-devel-docs
build_autotools libX11 libX11-1.8.10.tar.xz libX11-1.8.10 --enable-malloc0returnsnull --disable-specs --disable-xf86bigfont --disable-loadable-i18n --disable-ipv6
build_autotools libXext libXext-1.3.6.tar.xz libXext-1.3.6 --enable-malloc0returnsnull --disable-specs
build_autotools libfontenc libfontenc-1.1.8.tar.xz libfontenc-1.1.8
build_autotools libXfont2 libXfont2-2.0.7.tar.xz libXfont2-2.0.7 --disable-freetype --disable-devel-docs --enable-builtins --disable-bzip2
build_autotools pixman pixman-0.42.2.tar.gz pixman-0.42.2 --disable-libpng --disable-gtk --disable-openmp --disable-arm-simd --disable-arm-neon --disable-mips-dspr2 --disable-loongson-mmi --disable-vmx
build_autotools libxkbfile libxkbfile-1.1.3.tar.xz libxkbfile-1.1.3
build_autotools libmd libmd-1.1.0.tar.xz libmd-1.1.0

# 4. xkbcomp (static target binary installed to $SYSROOT/bin/xkbcomp)
build_autotools xkbcomp xkbcomp-1.4.7.tar.xz xkbcomp-1.4.7

# 5. xkeyboard-config (build host-side rules & install minimal XKB subset)
if [ ! -f "$STAMPS/xkbdata.done" ]; then
    rm -rf "$SRC/xkeyboard-config-2.35.1" "$WORK/xkb-stage" "$WORK/xkb-build"
    unpack xkeyboard-config-2.35.1.tar.xz xkeyboard-config-2.35.1
    meson setup "$WORK/xkb-build" "$SRC/xkeyboard-config-2.35.1" --prefix=/usr
    meson compile -C "$WORK/xkb-build"
    DESTDIR="$WORK/xkb-stage" meson install -C "$WORK/xkb-build"
    touch "$STAMPS/xkbdata.done"
fi

# 6. xorg-server 1.19.7 (kdrive Xfbdev static)
if [ ! -f "$STAMPS/xserver.done" ]; then
    rm -rf "$SRC/xorg-server-1.19.7"
    unpack xorg-server-1.19.7.tar.bz2 xorg-server-1.19.7
    pushd "$SRC/xorg-server-1.19.7" >/dev/null
    sed -i 's/__uid_t/uid_t/g; s/__gid_t/gid_t/g' hw/kdrive/linux/linux.c
    # kdrive 1.19.7 uses epoll InputThread and has no SIGIO handler; setting FASYNC kills Xfbdev with SIGIO (29).
    sed -i 's/FASYNC | NOBLOCK/NOBLOCK/g' hw/kdrive/src/kinput.c
    CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" RANLIB="$BIN/riscv32-unknown-linux-gnu-ranlib" \
        LD="$BIN/riscv32-unknown-linux-gnu-ld" STRIP="$BIN/riscv32-unknown-linux-gnu-strip" \
        CFLAGS="$CROSS_FLAGS -fcommon -Wno-error=array-bounds -I$SYSROOT/include" \
        LDFLAGS="-static -L$SYSROOT/lib" \
        LIBS="-lXfont2 -lfontenc -lz -lpixman-1 -lxkbfile -lXau -lXdmcp -lmd -lm" \
        ./configure --host="$CROSS_HOST" --prefix=/usr --disable-strict-compilation \
        --enable-kdrive --enable-xfbdev --enable-kdrive-evdev --enable-kdrive-kbd --enable-kdrive-mouse \
        --disable-xorg --disable-dmx --disable-xvfb --disable-xnest --disable-xquartz --disable-xwin \
        --disable-xwayland --disable-xephyr --disable-glx --disable-dri --disable-dri2 --disable-dri3 \
        --disable-glamor --disable-xinerama --disable-record --disable-screensaver --disable-xv \
        --disable-xvmc --disable-dga --disable-xf86vidmode --disable-dpms --disable-config-udev \
        --disable-config-hal --disable-systemd-logind --disable-dbus --disable-libdrm --disable-present \
        --disable-composite --disable-xcsecurity --disable-xace --disable-xselinux --disable-unit-tests \
        --disable-devel-docs --disable-docs --enable-mitshm --with-sha1=libmd \
        --with-xkb-bin-directory=/usr/bin --with-xkb-path=/usr/share/X11/xkb --with-xkb-output=/tmp \
        --with-default-font-path=built-ins --disable-shared --enable-static
    make LD_EXPORT_SYMBOLS_FLAG=""
    cp hw/kdrive/fbdev/Xfbdev "$SYSROOT/bin/Xfbdev"
    popd >/dev/null
    touch "$STAMPS/xserver.done"
fi
fi  # X11

if [ {int(router)} = 1 ]; then
# 6r. libmnl, iproute2 (every tool except arpd, which needs Berkeley DB) and ethtool
build_autotools libmnl libmnl-1.0.5.tar.bz2 libmnl-1.0.5
if [ ! -f "$STAMPS/iproute2.done" ]; then
    rm -rf "$SRC/iproute2-6.18.0" "$WORK/iproute2-stage"
    unpack iproute2-6.18.0.tar.xz iproute2-6.18.0
    pushd "$SRC/iproute2-6.18.0" >/dev/null
    CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" ./configure --libbpf_force off
    make CC="$CROSS_CC" HOSTCC=gcc AR="$BIN/riscv32-unknown-linux-gnu-ar" \
        CCOPTS="-O2 -D_GNU_SOURCE -include limits.h" SHARED_LIBS=n LDFLAGS="-static -L$SYSROOT/lib"
    make DESTDIR="$WORK/iproute2-stage" SHARED_LIBS=n install
    popd >/dev/null
    touch "$STAMPS/iproute2.done"
fi
build_autotools ethtool ethtool-6.15.tar.xz ethtool-6.15
# dropbear: server and key generator only (one multi-call binary), no zlib, no login records
if [ ! -f "$STAMPS/dropbear.done" ]; then
    rm -rf "$SRC/dropbear-2026.95"
    unpack dropbear-2026.95.tar.bz2 dropbear-2026.95
    pushd "$SRC/dropbear-2026.95" >/dev/null
    printf '%s\n' '#define DROPBEAR_X11FWD 0' '#define DROPBEAR_SVR_AGENTFWD 0' \
        '#define DEFAULT_PATH "/usr/sbin:/usr/bin:/sbin:/bin"' > localoptions.h
    CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" RANLIB="$BIN/riscv32-unknown-linux-gnu-ranlib" \
        CFLAGS="$CROSS_FLAGS" LDFLAGS="-static" \
        ./configure --host="$CROSS_HOST" --prefix=/usr --enable-static --disable-harden --disable-zlib \
        --disable-lastlog --disable-utmp --disable-utmpx --disable-wtmp --disable-wtmpx \
        --disable-loginfunc --disable-pututline --disable-pututxline
    make PROGRAMS="dropbear dropbearkey" MULTI=1 STATIC=1
    cp dropbearmulti "$SYSROOT/bin/dropbearmulti"
    popd >/dev/null
    touch "$STAMPS/dropbear.done"
fi
# e2fsprogs: mke2fs, e2fsck and tune2fs for the CONFIG and VAR partitions (bundled libblkid/libuuid).
# rv32 glibc has a 64-bit off_t but no linkable lseek64, so lseek64 is lseek.
if [ ! -f "$STAMPS/e2fsprogs.done" ]; then
    rm -rf "$SRC/e2fsprogs-1.47.4" "$WORK/e2fsprogs-build"
    unpack e2fsprogs-1.47.4.tar.xz e2fsprogs-1.47.4
    mkdir -p "$WORK/e2fsprogs-build"
    pushd "$WORK/e2fsprogs-build" >/dev/null
    CC="$CROSS_CC" AR="$BIN/riscv32-unknown-linux-gnu-ar" RANLIB="$BIN/riscv32-unknown-linux-gnu-ranlib" \
        CFLAGS="$CROSS_FLAGS -Dlseek64=lseek" LDFLAGS="-static" ac_cv_func_lseek64=yes \
        "$SRC/e2fsprogs-1.47.4/configure" --host="$CROSS_HOST" --prefix=/usr --disable-nls \
        --disable-elf-shlibs --disable-fuse2fs --disable-debugfs --disable-imager --disable-resizer \
        --disable-defrag --disable-uuidd --disable-e2initrd-helper --disable-tdb --without-pthread \
        --enable-libblkid --enable-libuuid
    make libs
    make -C misc mke2fs tune2fs
    make -C e2fsck e2fsck
    cp misc/mke2fs misc/tune2fs e2fsck/e2fsck "$SYSROOT/bin/"
    popd >/dev/null
    touch "$STAMPS/e2fsprogs.done"
fi
fi  # router

# 7. BusyBox 1.37.0 (rebuild if busybox.config changed)
BB_CFG_HASH=$(sha256sum "$PORT/busybox.config" | cut -d' ' -f1)
if [ ! -f "$STAMPS/busybox.done" ] || [ "$(cat "$STAMPS/busybox.done" 2>/dev/null || true)" != "$BB_CFG_HASH" ]; then
    rm -rf "$SRC/busybox-1.37.0"
    unpack busybox-1.37.0.tar.bz2 busybox-1.37.0
    pushd "$SRC/busybox-1.37.0" >/dev/null
    cp "$PORT/busybox.config" .config
    make oldconfig </dev/null
    make ARCH=riscv CROSS_COMPILE="$CROSS_HOST-" CC="$CROSS_CC" \
        LD="riscv-none-elf-ld -m elf32lriscv" EXTRA_CFLAGS="-isystem $UAPI_INC -I$SYSROOT/include"
    cp busybox "$SYSROOT/bin/busybox"
    cp .config "$SYSROOT/bin/busybox.config"
    popd >/dev/null
    printf '%s\\n' "$BB_CFG_HASH" > "$STAMPS/busybox.done"
fi

# 8. Assemble fresh $ROOTFS and compile ae350-gl-apps
rm -rf "$ROOTFS"
mkdir -p "$ROOTFS"
pushd "$SRC/busybox-1.37.0" >/dev/null
make ARCH=riscv CROSS_COMPILE="$CROSS_HOST-" CC="$CROSS_CC" \
    LD="riscv-none-elf-ld -m elf32lriscv" EXTRA_CFLAGS="-isystem $UAPI_INC -I$SYSROOT/include" \
    CONFIG_PREFIX="$ROOTFS" install
popd >/dev/null

mkdir -p "$ROOTFS"/{{dev,dev/pts,dev/shm,proc,sys,tmp,run,var/run,root,mnt,etc,usr/bin,usr/sbin}}
if [ {int(router)} = 1 ]; then
    # Real iproute2 replaces the BusyBox applets of the same name (remove the links, never write through them).
    for tool in "$WORK/iproute2-stage/sbin/"*; do
        name=$(basename "$tool")
        rm -f "$ROOTFS/sbin/$name" "$ROOTFS/bin/$name" "$ROOTFS/usr/bin/$name" "$ROOTFS/usr/sbin/$name"
        cp "$tool" "$ROOTFS/sbin/"
    done
    mkdir -p "$ROOTFS/usr/share/iproute2" "$ROOTFS/etc/iproute2"
    cp -a "$WORK/iproute2-stage/usr/share/iproute2/." "$ROOTFS/usr/share/iproute2/"
    rm -f "$ROOTFS/sbin/ethtool" "$ROOTFS/usr/sbin/ethtool"
    cp "$SYSROOT/sbin/ethtool" "$ROOTFS/usr/sbin/ethtool"
    cp "$SYSROOT/bin/dropbearmulti" "$ROOTFS/usr/sbin/dropbearmulti"
    ln -sf dropbearmulti "$ROOTFS/usr/sbin/dropbear"
    ln -sf dropbearmulti "$ROOTFS/usr/sbin/dropbearkey"
    for tool in mke2fs e2fsck tune2fs; do
        rm -f "$ROOTFS/sbin/$tool" "$ROOTFS/usr/sbin/$tool"
        cp "$SYSROOT/bin/$tool" "$ROOTFS/usr/sbin/$tool"
    done
    ln -sf mke2fs "$ROOTFS/usr/sbin/mkfs.ext4"
    ln -sf e2fsck "$ROOTFS/usr/sbin/fsck.ext4"
    "$CROSS_CC" -O2 -Wall -Wextra -Wno-unused-parameter -static -I"$ROUTER_PORT/cli" \
        "$ROUTER_PORT/cli/"*.c -o "$ROOTFS/usr/sbin/cli"
    mkdir -p "$ROOTFS/usr/share/udhcpc"
    cp "$PORT/rootfs/usr/share/udhcpc/default.script" "$ROOTFS/usr/share/udhcpc/"
    cp "$PORT/rootfs/etc/"{{passwd,group}} "$ROOTFS/etc/"
    cp -a "$ROUTER_PORT/rootfs/." "$ROOTFS/"
else
mkdir -p "$ROOTFS/usr/share/X11/xkb"
if [ {int(desktop)} = 1 ]; then
    tar xf "$CACHE/Core-scripts-{CORE_REV}.tar.gz" --strip-components=1 -C "$ROOTFS"
    build_autotools jwm jwm-2.4.6.tar.xz jwm-2.4.6 --disable-icons --disable-xft --disable-pango --disable-cairo --disable-rsvg --disable-xrender --disable-xmu --disable-xinerama --disable-shape --disable-nls LIBS="-lX11 -lxcb -lXau -lXdmcp -lm"
    install -m 755 "$PORT/tinycore/check-desktop" "$ROOTFS/usr/bin/check-desktop"
    cp "$SYSROOT/bin/jwm" "$ROOTFS/usr/bin/"
    # Load the desktop configuration through Tiny Core's local extension mechanism.
    mkdir -p "$WORK/jwm-config/etc" "$ROOTFS/etc/sysconfig/tcedir/optional" "$ROOTFS/usr/local/tce.installed"
    cp "$PORT/tinycore/jwmrc" "$WORK/jwm-config/etc/"
    mkdir -p "$WORK/jwm-config/usr/local/share/ae350"
    cp "$SRC/jwm-2.4.6/LICENSE" "$WORK/jwm-config/usr/local/share/ae350/jwm-license"
    mksquashfs "$WORK/jwm-config" "$ROOTFS/etc/sysconfig/tcedir/optional/jwm-config.tcz" -noappend -all-root -comp gzip -quiet
    echo jwm-config.tcz > "$ROOTFS/etc/sysconfig/tcedir/onboot.lst"
    ln -sf /proc/mounts "$ROOTFS/etc/mtab"
    # The board administrator loads local extensions from the root UART console.
    sed -i 's/^checknotroot$/if [ "$(id -u)" = 0 ]; then sudo() {{ "$@"; }}; else checknotroot; fi/' "$ROOTFS/usr/bin/tce-load"
    mkdir -p "$ROOTFS/usr/share/X11/locale"
    cp -r "$SYSROOT/share/X11/locale/"{{C,locale.alias,locale.dir}} "$ROOTFS/usr/share/X11/locale/"
    unpack st-0.2.1.tar.gz st-0.2.1
    pushd "$SRC/st-0.2.1" >/dev/null
    sed -E 's/^#define (BOLDFONT|FONT) .*/#define \\1 "fixed"/' config.def.h > config.h
    # Guard XCreateIC when XOpenIM fails and fall back to XLookupString in kpress() so st never segfaults on keypress.
    sed -i 's/xw\.xic = XCreateIC(xw\.xim,/xw.xic = xw.xim ? XCreateIC(xw.xim,/; s/XNFocusWindow, xw\.win, NULL);/XNFocusWindow, xw.win, NULL) : NULL;/' st.c
    sed -i 's/len = XmbLookupString(xw\.xic, e, buf, sizeof(buf), &ksym, &status);/len = xw.xic ? XmbLookupString(xw.xic, e, buf, sizeof(buf), \&ksym, \&status) : XLookupString(e, buf, sizeof(buf), \&ksym, NULL);/' st.c
    "$CROSS_CC" -D__linux -D_GNU_SOURCE -DVERSION='"0.2.1"' -Os -static st.c -o "$ROOTFS/usr/bin/st" -lX11 -lxcb -lXau -lXdmcp
    popd >/dev/null
fi
cp -a "$PORT/rootfs/." "$ROOTFS/"
fi
if [ {int(router)} = 0 ]; then
if [ {int(desktop)} = 1 ]; then
    echo 'tc:x:1001:50:Tiny Core:/home/tc:/bin/sh' >> "$ROOTFS/etc/passwd"
    echo 'staff:x:50:tc' >> "$ROOTFS/etc/group"
fi
cp "$SYSROOT/bin/Xfbdev" "$ROOTFS/usr/bin/Xfbdev"
ln -sf Xfbdev "$ROOTFS/usr/bin/X"
cp "$SYSROOT/bin/xkbcomp" "$ROOTFS/usr/bin/xkbcomp"

# Minimal XKB rules/keymaps for evdev + US layout
XKB_SRC="$WORK/xkb-stage/usr/share/X11/xkb"
XKB_DST="$ROOTFS/usr/share/X11/xkb"
mkdir -p "$XKB_DST"/{{rules,keycodes,types,compat,geometry,symbols}}
cp "$XKB_SRC/rules/"{{evdev,base}} "$XKB_DST/rules/" 2>/dev/null || cp "$XKB_SRC/rules/evdev" "$XKB_DST/rules/"
cp -a "$XKB_SRC/keycodes/." "$XKB_DST/keycodes/"
cp -a "$XKB_SRC/types/." "$XKB_DST/types/"
cp -a "$XKB_SRC/compat/." "$XKB_DST/compat/"
cp "$XKB_SRC/geometry/pc" "$XKB_DST/geometry/pc"
for sym in pc us inet latin srvr_ctrl keypad altwin group capslock level3 ctrl eurosign compose terminate empty shift; do
    if [ -f "$XKB_SRC/symbols/$sym" ]; then
        cp "$XKB_SRC/symbols/$sym" "$XKB_DST/symbols/$sym"
    fi
done

# Compile TinyGL + GLX multi-call binary (static)
"$CROSS_CC" -O2 -Wall -Wextra -Wno-unused-parameter -static \
    -I"$PORT" -I"$TINYGL/include" -I"$SYSROOT/include" \
    "$PORT/glx_tinygl.c" "$PORT/apps_main.c" "$TINYGL/src/"*.c \
    -o "$ROOTFS/usr/bin/ae350-gl-apps" \
    -L"$SYSROOT/lib" -lXext -lX11 -lxcb -lXau -lXdmcp -lm

for app in ae350_wm xinfo glxgears glxmesh gfx3d_v2_test; do
    ln -sf ae350-gl-apps "$ROOTFS/usr/bin/$app"
done
fi  # not router

# Strip all ELFs and run HARD ZERO-A AUDIT on every ELF inside $ROOTFS
find "$ROOTFS" -type f -executable -print0 | while IFS= read -r -d '' f; do
    if riscv-none-elf-readelf -h "$f" >/dev/null 2>&1; then
        riscv-none-elf-strip "$f"
        echo "Auditing ELF: $f"
        riscv-none-elf-readelf -h -l "$f" > "$OUT/$(basename "$f").elf.txt"
        ! grep -q INTERP "$OUT/$(basename "$f").elf.txt"
        grep -q ELF32 "$OUT/$(basename "$f").elf.txt"
        grep -q "double-float ABI" "$OUT/$(basename "$f").elf.txt"
        if riscv-none-elf-objdump -d "$f" | grep -E '\\b(lr|sc|amo)[a-z0-9.]*\\b'; then
            echo "FATAL: A-extension instruction found in $f" >&2
            exit 1
        fi
    fi
done

if [ {int(desktop)} = 1 ]; then
    cp "$ROOTFS/usr/bin/"{{jwm,st}} "$OUT/"
fi
cp "$ROOTFS/bin/busybox" "$OUT/busybox"
cp "$SYSROOT/bin/busybox.config" "$OUT/.config"
if [ {int(router)} = 1 ]; then
    for tool in ip tc ss bridge; do cp "$ROOTFS/sbin/$tool" "$OUT/$tool"; done
    cp "$ROOTFS/usr/sbin/"{{ethtool,dropbearmulti,mke2fs,e2fsck,tune2fs,cli}} "$OUT/"
    chmod 755 "$ROOTFS/init"
    chmod 600 "$ROOTFS/etc/shadow"
else
cp "$ROOTFS/usr/bin/Xfbdev" "$OUT/Xfbdev"
cp "$ROOTFS/usr/bin/xkbcomp" "$OUT/xkbcomp"
cp "$ROOTFS/usr/bin/ae350-gl-apps" "$OUT/ae350-gl-apps"
chmod 755 "$ROOTFS/init" "$ROOTFS/usr/bin/startx-ae350" "$ROOTFS/usr/bin/run-x11-gl-tests"
fi

chmod 644 "$ROOTFS/etc/passwd" "$ROOTFS/etc/group"
chmod 1777 "$ROOTFS/tmp" "$ROOTFS/dev/shm" "$ROOTFS/tmp/.X11-unix" 2>/dev/null || chmod 1777 "$ROOTFS/tmp" "$ROOTFS/dev/shm"
chmod 700 "$ROOTFS/root"

printf 'nod /dev/console 0600 0 0 c 5 1\\n' > "$WORK/devices.list"
if [ {int(router)} = 1 ]; then
    # The system: a read-only squashfs, mounted under a tmpfs overlay at boot.
    rm -f "$OUT/rootfs.squashfs"
    # Timestamps come from the build environment's SOURCE_DATE_EPOCH=0.
    SOURCE_DATE_EPOCH=0 mksquashfs "$ROOTFS" "$OUT/rootfs.squashfs" -noappend -all-root -no-xattrs \
        -comp zstd -b 128K -quiet -p '/dev/console c 600 0 0 5 1'
    # The loader the kernel embeds: BusyBox and one script that finds and mounts the squashfs.
    LOADER="$WORK/loader"
    rm -rf "$LOADER"
    mkdir -p "$LOADER"/{{bin,dev,proc,sys,boot,lower,rw,newroot}}
    cp "$ROOTFS/bin/busybox" "$LOADER/bin/busybox"
    ln -s busybox "$LOADER/bin/sh"
    cp "$ROUTER_PORT/loader/init" "$LOADER/init"
    chmod 755 "$LOADER/init"
    pushd "$LOADER" >/dev/null
    find . -print0 | LC_ALL=C sort -z | cpio --null -o -H newc --owner=0:0 --reproducible > "$OUT/loader.cpio"
    popd >/dev/null
    "$GEN_CPIO" "$WORK/devices.list" >> "$OUT/loader.cpio"
else
pushd "$ROOTFS" >/dev/null
find . -print0 | LC_ALL=C sort -z | cpio --null -o -H newc --owner=0:0 --reproducible > "$OUT/initrd.cpio"
popd >/dev/null
"$GEN_CPIO" "$WORK/devices.list" >> "$OUT/initrd.cpio"
fi
riscv-none-elf-gcc --version > "$OUT/toolchain.txt"
echo "RootFS build & zero-A audit PASS"
'''
    return script


def build(store, run, args, dry):
    work = location(store, run, 'mega138k_ae350', 'busybox')
    out = work / 'out'
    linux_src = (store.build / 'vendor/linux-6.18.64').resolve()
    desktop = getattr(args, 'tinycore', False)
    router = getattr(args, 'router', False)
    if desktop and router:
        raise ValueError('--tinycore and --router select different rootfs profiles')
    if router:
        sources = {**{k: SOURCES[k] for k in BASE_SOURCES}, **ROUTER_SOURCES}
    else:
        sources = {**SOURCES, **DESKTOP_SOURCES} if desktop else SOURCES
    recipe = _recipe(store, sources, router)
    run.result.update(work_dir=str(work), output_dir=str(out), recipe_sha256=recipe)
    if dry:
        run.finish(plan=True)
        return None
    cache = _ensure_sources(store, sources)
    out.mkdir(parents=True, exist_ok=True)
    script_path = out / 'build.sh'
    script_path.write_text(_build_script(store, work, out, cache, linux_src, desktop, router), encoding='utf-8', newline='\n')
    script_path.chmod(0o755)

    with working(store, run, 'mega138k_ae350', 'busybox', digest(recipe)) as workspace:
        cmd = [
            'nix', 'shell', '--inputs-from', str(store.root),
            *NIX_TOOLS, *(['nixpkgs#squashfsTools'] if desktop or router else []),
            *(['nixpkgs#bison', 'nixpkgs#flex'] if router else []),
            '-c', 'bash', str(script_path),
        ]
        with (run.path / 'build.log').open('w') as log:
            subprocess.run(cmd, cwd=str(store.root), check=True, stdout=log, stderr=log)

        # Router: the kernel embeds the loader; the system is rootfs.squashfs.
        cpio_name = 'loader.cpio' if router else 'initrd.cpio'
        initrd = out / cpio_name
        initrd_bytes = initrd.read_bytes()
        if initrd_bytes[:6] != b'070701':
            raise ValueError(f'Generated {cpio_name} does not start with newc magic 070701')
        squashfs = out / 'rootfs.squashfs'
        if router:
            if squashfs.read_bytes()[:4] != b'hsqs':
                raise ValueError('Generated rootfs.squashfs lacks the squashfs magic')
            if squashfs.stat().st_size > MAX_ROOTFS_SQUASHFS_BYTES:
                raise ValueError(f'rootfs.squashfs exceeds {MAX_ROOTFS_SQUASHFS_BYTES} B (os.initrd)')
        initrd_gz = out / (cpio_name + '.gz')
        with initrd_gz.open('wb') as stream:
            with gzip.GzipFile(filename='', mode='wb', fileobj=stream, mtime=0) as compressed:
                compressed.write(initrd_bytes)

        gz_size = initrd_gz.stat().st_size
        if gz_size > MAX_INITRD_GZ_BYTES:
            raise ValueError(
                f'initrd.cpio.gz ({gz_size} B) exceeds MAX_INITRD_GZ_BYTES ({MAX_INITRD_GZ_BYTES} B)'
            )

        manifest = {
            'arch': 'rv32imfd_zicsr_zifencei',
            'abi': 'ilp32d',
            'profile': 'router' if router else 'tinycore' if desktop else 'x11-gl',
            'atomics': 'syscall-257-up-cmpxchg',
            'initrd_cpio_bytes': len(initrd_bytes),
            'initrd_cpio_gz_bytes': gz_size,
            **({'rootfs_squashfs_bytes': squashfs.stat().st_size,
                'rootfs_squashfs_sha256': file_hash(squashfs)} if router else {}),
            'binaries': {
                name: {
                    'bytes': (out / name).stat().st_size,
                    'sha256': file_hash(out / name),
                }
                for name in (ROUTER_BINARIES if router else
                             ['busybox', 'Xfbdev', 'xkbcomp', 'ae350-gl-apps'] + (['jwm', 'st'] if desktop else []))
            },
            'sources': {name: meta[1] for name, meta in sources.items()},
            'source_hash_format': SOURCE_HASH_FORMAT,
        }
        (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        run.result.update(manifest)

        artifact, delivery = archive(
            store, run, args, workspace,
            {
                cpio_name: initrd,
                cpio_name + '.gz': initrd_gz,
                **({'rootfs.squashfs': squashfs} if router else {}),
                **({name: out / name for name in ROUTER_BINARIES} if router else {
                    name: out / name for name in ('busybox', 'Xfbdev', 'xkbcomp', 'ae350-gl-apps')}),
                **({name: out / name for name in ('jwm', 'st')} if desktop else {}),
                'manifest.json': out / 'manifest.json',
                '.config': out / '.config',
            },
        )
        if router:
            run.result['rootfs'] = str(delivery / 'rootfs.squashfs')
        run.finish(
            artifact=artifact,
            binary=str(delivery / cpio_name),
            sha256=file_hash(initrd),
            qualification='compiled-not-board-tested',
        )
        return artifact
