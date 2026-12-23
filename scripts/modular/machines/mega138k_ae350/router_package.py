"""Bundle a router system image: ae350-router-<version>.tar for one A/B slot.

The package carries exactly what one BOOT:/slot-X directory holds; the router's
`request system software add` verifies the manifest checksums before it installs it.
Inputs are delivered files or the result.json of the build that delivered them:
the Linux Image (with the loader initramfs), the Linux DTB (OpenSBI or U-Boot
build) and the router rootfs.squashfs (busybox --router build).
"""
import hashlib
import io
import json
import subprocess
import tarfile
import time
from pathlib import Path

from scripts.modular.storage import file_hash
from scripts.modular.workspace import working, location
from scripts.modular.machines.mega138k_ae350.upstream import archive

NAME = 'ae350-router'
SLOT_FILES = ('kernel.img', 'ae350-router.dtb', 'rootfs.squashfs')
RISCV_IMAGE_MAGIC = b'RSC\x05'          # Linux RISC-V Image header, offset 0x38
SQUASHFS_MAGIC = b'hsqs'
FDT_MAGIC = b'\xd0\x0d\xfe\xed'


def resolve(path, key):
    """A delivered file, or the `key` file named by a build's result.json."""
    path = Path(path).resolve()
    if path.is_dir() and (path/'result.json').is_file():
        path = path/'result.json'
    if path.suffix == '.json':
        result = json.loads(path.read_text())
        if key == 'dtb' and key not in result and 'binary' in result:
            # The OpenSBI build delivers the Linux DTB beside fw_jump.bin.
            result[key] = str(Path(result['binary']).parent/'mega138k_ae350.dtb')
        if key not in result:
            raise ValueError('%s names no %s' % (path, key))
        path = Path(result[key]).resolve()
    if not path.is_file():
        raise ValueError('missing input ' + str(path))
    return path


def check(path, offset, magic, what):
    with path.open('rb') as f:
        f.seek(offset)
        if f.read(len(magic)) != magic:
            raise ValueError('%s is not a %s' % (path, what))


def source_version(root):
    git = lambda *a: subprocess.run(['git', '-C', str(root), *a], check=True,
                                    capture_output=True, text=True).stdout.strip()
    sha = git('rev-parse', '--short=7', 'HEAD')
    dirty = bool(git('status', '--porcelain', '--untracked-files=no'))
    now = time.gmtime()
    # An uncommitted tree can be packaged many times a day: the time tells them apart.
    return time.strftime('%Y.%m.%d', now) + '-' + sha + (time.strftime('-dirty.%H%M', now) if dirty else '')


def build(store, run, args, dry):
    missing = [o for o in ('kernel', 'dtb', 'rootfs', 'hardware_revision') if not getattr(args, o, None)]
    if missing:
        raise ValueError('router-package requires ' + ', '.join('--' + o.replace('_', '-') for o in missing))
    inputs = {'kernel.img': resolve(args.kernel, 'binary'),
              'ae350-router.dtb': resolve(args.dtb, 'dtb'),
              'rootfs.squashfs': resolve(args.rootfs, 'rootfs')}
    check(inputs['kernel.img'], 0x38, RISCV_IMAGE_MAGIC, 'RISC-V Linux Image')
    check(inputs['ae350-router.dtb'], 0, FDT_MAGIC, 'flattened device tree')
    check(inputs['rootfs.squashfs'], 0, SQUASHFS_MAGIC, 'squashfs image')
    version = args.version or source_version(store.root)
    if not version.replace('.', '').replace('-', '').replace('+', '').isalnum():
        raise ValueError('version must be [A-Za-z0-9.+-]')
    hashes = {name: file_hash(path) for name, path in inputs.items()}
    manifest = ''.join(['name=%s\n' % NAME, 'version=%s\n' % version,
                        'hardware=%s\n' % args.hardware_revision] +
                       ['%s.sha256=%s\n' % (name, hashes[name]) for name in SLOT_FILES])
    package = '%s-%s.tar' % (NAME, version)
    run.result.update(inputs={k: str(v) for k, v in inputs.items()}, input_sha256=hashes,
                      version=version, package=package)
    if dry:
        run.finish(plan=True)
        return
    work = location(store, run, 'mega138k_ae350', 'router-package')
    key = hashlib.sha256(manifest.encode()).hexdigest()
    with working(store, run, 'mega138k_ae350', 'router-package', key) as workspace:
        work.mkdir(parents=True, exist_ok=True)
        for old in work.glob(NAME + '-*.tar'):
            old.unlink()
        (work/'manifest.txt').write_text(manifest)
        # Reproducible: fixed order, owner and time; no directory entries.
        with tarfile.open(work/package, 'w', format=tarfile.USTAR_FORMAT) as tar:
            for name in (*SLOT_FILES, 'manifest.txt'):
                data = (work/'manifest.txt').read_bytes() if name == 'manifest.txt' else inputs[name].read_bytes()
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o644, 0
                tar.addfile(info, io.BytesIO(data))
        artifact, delivery = archive(store, run, args, workspace,
                                     {package: work/package, 'manifest.txt': work/'manifest.txt'})
        run.finish(artifact=artifact, binary=str(delivery/package), sha256=file_hash(work/package),
                   manifest=manifest, qualification='packaged-not-board-tested')
