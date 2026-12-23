"""router-package: inputs from files or build results, manifest checksums, tar layout."""
import contextlib
import hashlib
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from scripts.modular.machines.mega138k_ae350 import router_package as rp


class Run:
    def __init__(self):
        self.result, self.finished = {}, None

    def finish(self, **values):
        self.finished = values


def inputs(folder):
    image = bytearray(0x100)
    image[0x38:0x3c] = rp.RISCV_IMAGE_MAGIC
    files = {'Image': bytes(image), 'linux.dtb': rp.FDT_MAGIC + b'\0' * 60,
             'rootfs.squashfs': rp.SQUASHFS_MAGIC + b'\0' * 60}
    for name, data in files.items():
        (folder / name).write_bytes(data)
    (folder / 'linux.json').write_text(json.dumps({'binary': str(folder / 'Image')}))
    (folder / 'busybox.json').write_text(json.dumps({'rootfs': str(folder / 'rootfs.squashfs')}))
    # An OpenSBI result names fw_jump.bin; its DTB is delivered beside it.
    (folder / 'sbi').mkdir()
    (folder / 'sbi/mega138k_ae350.dtb').write_bytes(files['linux.dtb'])
    (folder / 'opensbi.json').write_text(json.dumps({'binary': str(folder / 'sbi/fw_jump.bin')}))
    return files


class RouterPackageTests(unittest.TestCase):
    def test_inputs_resolve_from_results_and_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            inputs(folder)
            self.assertEqual(rp.resolve(folder / 'linux.json', 'binary'), folder / 'Image')
            self.assertEqual(rp.resolve(folder / 'opensbi.json', 'dtb'), folder / 'sbi/mega138k_ae350.dtb')
            self.assertEqual(rp.resolve(folder / 'linux.dtb', 'dtb'), folder / 'linux.dtb')
            with self.assertRaises(ValueError):
                rp.resolve(folder / 'busybox.json', 'binary')

    def test_wrong_file_kinds_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            inputs(folder)
            with self.assertRaises(ValueError):
                rp.check(folder / 'rootfs.squashfs', 0x38, rp.RISCV_IMAGE_MAGIC, 'RISC-V Linux Image')
            rp.check(folder / 'Image', 0x38, rp.RISCV_IMAGE_MAGIC, 'RISC-V Linux Image')

    def test_package_holds_one_slot_with_checksummed_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            files = inputs(folder)
            work = folder / 'work'
            published = {}

            def archive(store, run, args, workspace, delivered):
                published.update({name: path.read_bytes() for name, path in delivered.items()})
                return 'artifact', work

            args = SimpleNamespace(kernel=folder / 'linux.json', dtb=folder / 'opensbi.json',
                                   rootfs=folder / 'busybox.json', hardware_revision='r70',
                                   version='2026.12.23-abc1234', target='router-package', output_dir=None)
            run = Run()
            with mock.patch.object(rp, 'location', return_value=work), \
                 mock.patch.object(rp, 'working', return_value=contextlib.nullcontext(object())), \
                 mock.patch.object(rp, 'archive', side_effect=archive):
                rp.build(SimpleNamespace(root=ROOT), run, args, dry=False)
            package = 'ae350-router-2026.12.23-abc1234.tar'
            self.assertEqual(set(published), {package, 'manifest.txt'})
            manifest = published['manifest.txt'].decode()
            self.assertIn('name=ae350-router\nversion=2026.12.23-abc1234\nhardware=r70\n', manifest)
            for name, source in (('kernel.img', 'Image'), ('ae350-router.dtb', 'linux.dtb'),
                                 ('rootfs.squashfs', 'rootfs.squashfs')):
                self.assertIn('%s.sha256=%s\n' % (name, hashlib.sha256(files[source]).hexdigest()), manifest)
            with tarfile.open(work / package) as tar:
                self.assertEqual(tar.getnames(), ['kernel.img', 'ae350-router.dtb', 'rootfs.squashfs', 'manifest.txt'])
                self.assertTrue(all(m.mtime == 0 and m.uid == 0 for m in tar.getmembers()))
                self.assertEqual(tar.extractfile('kernel.img').read(), files['Image'])

    def test_missing_inputs_are_named(self):
        args = SimpleNamespace(kernel=None, dtb=None, rootfs=Path('x'), hardware_revision=None, version=None)
        with self.assertRaisesRegex(ValueError, '--kernel, --dtb, --hardware-revision'):
            rp.build(SimpleNamespace(root=ROOT), Run(), args, dry=True)


if __name__ == '__main__':
    unittest.main()
