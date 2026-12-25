"""Upload an AE350 boot image to the ROM loader over UART.

Reuses the 20K client (`boot_upload.BootSession`) for the banner handshake, the
packet framing (`boot_image.packet`) and the acknowledgements, and the 20K
image rules (`boot_image.pack_image`/`unpack_image`) with the AE350 load address.
JTAG is used only to restart the ROM entry and to read where the CPU ended up.
"""
from mini_ops.mega138k_ae350.ae350 import hardware_abi

import json
import sys
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[3]),
                str(Path(__file__).resolve().parents[3] / 'scripts')]

from modular.storage import Store, file_hash
from mini_ops.common import Operation
from gateware.machines.mega138k_ae350 import address_map as amap
from mini_ops.mega138k_ae350.ae350 import candidate
from tools.boot_session import BootSession
from mini_ops.mega138k_ae350 import ae350_image


from mini_ops.mega138k_ae350.ae350_payload import resolve_payload, payload_file

# The AE350 ROM identity banner, matched through the shared 20K client.
BANNER = rb'(?:^|\n)(riscv-mini AE350 ROM [0-9a-f]+\r\nPOST [0-9a-f]+\r\n(?:DDR INIT OK|ERR DDR INIT; DLM/JTAG only)\r\nBL> )$'


def rom_copies(map_path, rom):
    """The sections the ROM copies out of its image and runs from (its hard-ILM
    loader), as (run address, bytes), from the bootloader's link map."""
    import re
    symbols = {name: int(value, 16) for value, name in
               re.findall(r'^\s+(0x[0-9a-f]+)\s+(__ilm_start|__ilm_end|__ilm_load) = ', map_path.read_text(), re.M)}
    if set(symbols) != {'__ilm_start', '__ilm_end', '__ilm_load'}:
        raise ValueError('Bootloader link map lacks the ILM copy symbols: %s' % map_path)
    offset = symbols['__ilm_load'] - amap.ROM_BASE
    size = symbols['__ilm_end'] - symbols['__ilm_start']
    if offset < 0 or offset + size > len(rom):
        raise ValueError('Bootloader ILM copy lies outside boot.bin: %s' % map_path)
    return [(symbols['__ilm_start'], rom[offset:offset + size])]


def wait_loader(session, build_id, timeout):
    text = session.fresh_banner(timeout, pattern=BANNER).decode('ascii', 'replace')
    if 'POST 600d0000' not in text or 'BL> ' not in text:
        raise RuntimeError('ROM POST/build identity mismatch: ' + text[-240:])
    return text


def installed_provider(args, store, gate_ref):
    """Explicit compatible installed firmware; no implicit board Flash update."""
    selected = store.get(gate_ref)['dependencies']['bootloader']
    receipt = getattr(args, 'bootrom_install', None)
    if receipt is None:
        return selected
    from modular.storage import read
    evidence = read(receipt)
    if not (evidence.get('passed') and evidence.get('installed') and
            evidence.get('operation') == 'ae350-bootrom'):
        raise ValueError('Select a successful bootrom installation receipt')
    provider = evidence['bootloader']
    actual = store.get(provider, recursive=True)['config']
    required = store.get(selected)['config']
    for field in ('machine', 'boot_contract_version', 'rom_base', 'dlm_base', 'dlm_bytes',
                  'payload_base', 'payload_bytes', 'payload_stack_top', 'results_base',
                  'uart_base', 'uart_clock', 'image_abi_source', 'local_memory'):
        if actual.get(field) != required.get(field):
            raise ValueError('Installed bootloader contract differs: ' + field)
    return provider


def wait_provider(session, hardware, store, provider, timeout):
    config = store.get(provider)['config']
    text = wait_loader(session, config['build_id'], timeout)
    # A receipt alone is not current-device evidence. Read every selected byte
    # while the CPU is idle at the loader, before any peripheral transfer.
    if hardware.cpu_location is not None:
        expected = (store.path(provider) / 'outputs/boot.bin').read_bytes()
        cpu = hardware.halt()
        try:
            if cpu.read_memory(config['rom_base'], len(expected)) != expected:
                raise RuntimeError('Installed bootloader readback mismatch')
        finally:
            hardware.resume()
        hardware.op.record('installed-bootloader', artifact=provider, bytes=len(expected),
                           build_id=config['build_id'], readback_matched=True)
        hardware.close_cpu()
    else:
        hardware.op.record('installed-bootloader', artifact=provider,
                           build_id=config['build_id'], banner_matched=True)
    return text


def perform_upload(args, selected=None):
    op = Operation('ae350-upload')
    print('Operation logs:', op.path, flush=True)
    hardware = None
    log = None
    if args.repeat < 1 or args.timeout <= 0:
        raise ValueError('repeat and timeout must be positive')
    if (args.self_test or args.repeat > 1) and not args.cpu_jtag_location:
        raise ValueError('self-test and repeated uploads require --cpu-jtag-location')
    try:
        root, ref, build_id = selected if selected is not None else candidate(args.build)
        store = Store()
        boot_ref = store.get(ref)['dependencies']['bootloader']
        abi = hardware_abi(store, ref)
        payload_ref, payload_root = resolve_payload(store, getattr(args, 'payload', None), expected_abi=abi)
        payload = payload_file(payload_root).read_bytes()
        image = ae350_image.build(payload, abi)
        (op.path / 'image.bin').write_bytes(image)
        op.report.update(artifact=ref, rom_build_id=build_id, payload_artifact=payload_ref,
                         requested_operation=getattr(args, 'operation', 'run'),
                         suite=getattr(args, 'suite', None),
                         payload_sha256=file_hash(payload_file(payload_root)),
                         payload_bytes=len(payload), image_bytes=len(image),
                         image_sha256=file_hash(op.path / 'image.bin'),
                         abi=hex(abi), flash_written=False)
        keep = getattr(args, 'keep_configuration', False)
        op.report['configuration_kept'] = bool(keep)
        if keep:
            # Nothing reads the running bitstream back: only its ROM is compared.
            op.report['running_configuration'] = ('kept: not reprogrammed or read back; the selected '
                                                  'gateware is assumed, only its ROM is verified')
        if args.dry_run:
            op.report.update(passed=True, dry_run=True)
            op.save()
            return op
        from mini_ops.mega138k_ae350.ae350_session import HardwareSession
        hardware = HardwareSession(op, args.port, args.cpu_jtag_location, args.location)
        hardware.open_serial()
        log = hardware.open_log('uart.log')
        session = BootSession(hardware.port, log)
        # --keep-configuration: the FPGA keeps running its configuration (for example
        # after a sysctl watchdog/software reset, whose state a reprogram would erase).
        # The hart must sit in the ROM; it is restarted by CPU JTAG after the ROM
        # readback matches the selected bootloader, and the ROM's own ABI check
        # refuses an image for other hardware. A different bitstream with the same
        # ROM and ABI is not detected (running_configuration in the receipt).
        if not keep:
            hardware.program(root / 'gateware/impl/pnr/project.fs', cable_serial=getattr(args, 'cable_serial', None))

        def restart(require_rom_idle=False):
            outputs = store.path(store.get(ref)['dependencies']['bootloader']) / 'outputs'
            rom = (outputs / 'boot.bin').read_bytes()
            hardware.restart_rom(expected_rom=rom, require_rom_idle=require_rom_idle,
                                 rom_copies=rom_copies(outputs / 'boot.map', rom) if require_rom_idle else ())

        def wait_banner():
            return wait_loader(session, build_id, args.timeout)

        try:
            # No JTAG on the success path: the port is already open, so the ROM's
            # own reset banner is captured directly. If the banner was missed during
            # programmer disconnect, restart via JTAG when available.
            try:
                if keep:
                    restart(require_rom_idle=True)
                op.record('banner', text=wait_loader(session, build_id, args.timeout))
            except (TimeoutError, RuntimeError):
                if args.cpu_jtag_location and not keep:
                    restart()
                    op.record('banner', text=wait_banner())
                else:
                    raise
            if args.self_test:
                _negative_cases(session, image, payload, args, op, restart, wait_banner)
            uploads = []
            for round_index in range(args.repeat):
                if round_index or args.self_test:
                    restart(); time.sleep(0.05); wait_banner()   # re-entry only
                result = session.upload(image, load=ae350_image.LOAD, abi=abi)
                uploads.append(result.decode('ascii', 'replace')[-40:])
            op.record('upload', phase='uploaded-and-handoff', rounds=uploads,
                      payload_bytes=len(payload), image_bytes=len(image), repeat=args.repeat)
        finally:
            log.close()


        if args.cpu_jtag_location:
            time.sleep(0.3)
            cpu = hardware.halt()
            pc = cpu.register(0x7b1)
            mcause = cpu.register(0x342)
            sr = [int.from_bytes(cpu.read_memory(amap.RESULTS_BASE + 4 * i, 4), 'little') for i in range(16)]
            running_in_payload = ae350_image.LOAD <= pc < ae350_image.LOAD + len(payload)
            op.record('cpu', pc=hex(pc), mcause=hex(mcause), results=[hex(v) for v in sr],
                      phase='executing' if (running_in_payload and mcause == 0) else 'handoff-only')
            if not (running_in_payload and mcause == 0):
                raise RuntimeError('payload did not execute: pc=%#x mcause=%#x' % (pc, mcause))
        phase = 'uploaded-executed' if args.cpu_jtag_location else 'uploaded-and-handoff'
        hardware.close()
        hardware = None
        # passed means the image executed (PC in range, mcause 0), not that a
        # payload's own checks succeeded. Suite judgments live in their operations.
        op.report.update(passed=True, phase=phase)
        op.save()
        print('PASS AE350 UART ' + phase, flush=True)
        return op
    except Exception as error:
        op.report.update(passed=False, error=str(error))
        op.save()
        raise
    finally:
        if log is not None and not log.closed:
            log.close()
        if hardware is not None:
            hardware.close()



def _negative_cases(session, image, payload, args, op, restart, wait_banner):
    """Rejection paths, each from a freshly restarted ROM (independent state)."""
    import struct
    import zlib
    from tools.boot_image import HEADER, CHUNK, packet

    cases = []

    def expect(markers, timeout=None):
        data = bytearray()
        deadline = time.monotonic() + (timeout or min(args.timeout, 20))
        while time.monotonic() < deadline:
            chunk = session.port.read(1)
            if not chunk:
                continue
            data.extend(chunk); session.note(chunk)
            for marker in markers:
                if data.endswith(marker):
                    return marker, bytes(data)
        return None, bytes(data)

    def begin(header):
        restart(); wait_banner()
        session.port.write(b'u'); session.port.flush()
        expect([b'READY HEADER\r\n'])
        session.port.write(header); session.port.flush()

    # ABI mismatch with a valid header CRC: the ROM must refuse it.
    words_abi = list(struct.unpack('<12I', image[:HEADER.size]))
    words_abi[3] ^= 0xffffffff
    words_abi[11] = zlib.crc32(struct.pack('<11I', *words_abi[:11]))
    bad_abi = bytearray(image); bad_abi[:HEADER.size] = struct.pack('<12I', *words_abi)
    begin(bytes(bad_abi[:HEADER.size]))
    marker, _ = expect([b'ERR ABI\r\n', b'READY DATA\r\n'])
    cases.append(dict(case='image_abi', expected='ERR ABI',
                      got=(marker or b'(none)').decode('ascii', 'replace')))

    bad = bytearray(image); bad[44] ^= 0xff
    begin(bytes(bad[:HEADER.size]))
    marker, _ = expect([b'ERR HEADER\r\n', b'READY DATA\r\n'])
    cases.append(dict(case='header_crc', expected='ERR HEADER',
                      got=(marker or b'(none)').decode('ascii', 'replace')))

    words = list(struct.unpack('<12I', image[:HEADER.size]))
    words[5] = words[6] = amap.DDR_CODE + amap.DDR_CODE_MAX
    words[11] = zlib.crc32(struct.pack('<11I', *words[:11]))
    bad2 = bytearray(image); bad2[:HEADER.size] = struct.pack('<12I', *words)
    begin(bytes(bad2[:HEADER.size]))
    marker, _ = expect([b'ERR RANGE\r\n', b'READY DATA\r\n'])
    cases.append(dict(case='load_range', expected='ERR RANGE',
                      got=(marker or b'(none)').decode('ascii', 'replace')))

    begin(image[:HEADER.size])
    expect([b'READY DATA\r\n'])
    session.port.write(packet(0, payload[:CHUNK])); session.port.flush()
    expect([b'K' + struct.pack('<I', 0)], 5)
    started = time.monotonic()
    marker, _ = expect([b'ERR UPLOAD\r\n'], max(60, args.timeout))
    cases.append(dict(case='truncated', expected='ERR UPLOAD',
                      got=(marker or b'(none)').decode('ascii', 'replace'),
                      seconds=round(time.monotonic() - started, 1)))

    bad3 = bytearray(image); bad3[HEADER.size + 16] ^= 0xff
    body = bytes(bad3[HEADER.size:])          # the corrupted payload must be sent
    begin(bytes(bad3[:HEADER.size]))
    marker, _ = expect([b'READY DATA\r\n'])
    if marker == b'READY DATA\r\n':
        for sequence, start in enumerate(range(0, len(body), CHUNK)):
            session.port.write(packet(sequence, body[start:start + CHUNK])); session.port.flush()
            expect([b'K' + struct.pack('<I', sequence)], 10)
        marker, _ = expect([b'ERR CRC\r\n'], max(30, args.timeout))
    cases.append(dict(case='payload_crc', expected='ERR CRC',
                      got=(marker or b'(none)').decode('ascii', 'replace')))

    op.record('negative', cases=cases)
    failures = [c for c in cases if c['expected'] not in c['got']]
    if failures:
        raise RuntimeError('Loader rejection paths failed: ' + json.dumps(failures))
