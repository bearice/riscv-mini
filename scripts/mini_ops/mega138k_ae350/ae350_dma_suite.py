"""Run the AE350 DMA suite and judge its result contract.

Upload's own passed flag is not consulted. Completion is polled from the
payload stage word; a timeout or a failed contract exits nonzero.
"""
from mini_ops.mega138k_ae350.ae350 import hardware_abi

import time

from modular.storage import Store, file_hash
from mini_ops.mega138k_ae350.ae350 import candidate
from mini_ops.common import Operation
from mini_ops.mega138k_ae350.ae350_payload import resolve_payload, payload_file
from mini_ops.mega138k_ae350.ae350_dma_contract import DONE, WORDS, judge, observe
from gateware.machines.mega138k_ae350 import address_map as amap


def perform(args):
    op = Operation('ae350-dma-suite')
    print('Operation logs:', op.path, flush=True)
    hardware = None
    if not (args.poll_interval > 0 and 0 < args.timeout <= 3600):
        raise ValueError('Invalid DMA suite polling budget')
    try:
        root, ref, build_id = candidate(args.build)
        store = Store()
        manifest = store.get(ref)
        boot = store.get(manifest['dependencies']['bootloader'])
        abi = hardware_abi(store, ref)
        payload_ref, payload_root = resolve_payload(store, getattr(args, 'payload', None), expected_abi=abi)
        payload = payload_file(payload_root).read_bytes()
        from mini_ops.mega138k_ae350 import ae350_image
        image = ae350_image.build(payload, abi)
        (op.path / 'image.bin').write_bytes(image)
        fs = root / 'gateware/impl/pnr/project.fs'
        # The handshake case fills the loopback FIFO: take its depth from the
        # selected hardware's machine description (16 before it was an option).
        from modular.machines.mega138k_ae350.ae350 import machine_for_cpu
        loopback_depth = machine_for_cpu(store, manifest['dependencies']['cpu']).rtl.loopback_depth
        op.report.update(artifact=ref, fs_sha256=file_hash(fs), rom_build_id=build_id,
                         payload_artifact=payload_ref, payload_sha256=file_hash(payload_file(payload_root)),
                         payload_bytes=len(payload), flash_written=False,
                         qualification='DMA-suite-over-UART; upload success is not this result')
        if args.dry_run:
            op.report.update(passed=True, dry_run=True)
            op.save()
            return op
        from mini_ops.mega138k_ae350.ae350_session import HardwareSession
        from tools.boot_session import BootSession
        from mini_ops.mega138k_ae350.ae350_upload import installed_provider, wait_provider
        provider = installed_provider(args, store, ref)
        hardware = HardwareSession(op, port=args.port, cpu_jtag_location=args.cpu_jtag_location,
                                   location=args.location)
        session = BootSession(hardware.open_serial(), hardware.open_log('uart.log'))
        hardware.program(fs, cable_serial=getattr(args, 'cable_serial', None))
        op.record('banner', text=wait_provider(session, hardware, store, provider, min(args.timeout, 30)))
        session.upload(image, load=ae350_image.LOAD, abi=abi)
        cpu = hardware.open_cpu()
        started = time.monotonic()
        deadline = started + args.timeout
        polls = []
        stage = 0
        while True:
            time.sleep(args.poll_interval)
            cpu.halt()
            stage = int.from_bytes(cpu.read_memory(amap.RESULTS_BASE, 4), 'little')
            polls.append({'t': round(time.monotonic() - started, 2), 'stage': hex(stage)})
            if stage == DONE or time.monotonic() >= deadline:
                break
            cpu.resume()
        raw = cpu.read_memory(amap.RESULTS_BASE, WORDS * 4)
        words = [int.from_bytes(raw[i:i + 4], 'little') for i in range(0, len(raw), 4)]
        pc = cpu.register(0x7b1)
        mcause = cpu.register(0x342)
        failures = judge(words, pc, mcause, amap.DDR_CODE, len(payload), loopback_depth)
        op.record('results', stage=hex(stage), polls=polls[:40],
                  pc=hex(pc), mcause=hex(mcause), **observe(words))
        op.record('assertions', failures=failures, passed=not failures)
        if failures:
            raise RuntimeError('DMA suite failed: ' + '; '.join(failures))
        hardware.close()
        hardware = None
        op.report.update(passed=True, phase='dma-suite')
        op.save()
        print('PASS DMA suite', flush=True)
        return op
    except Exception as error:
        op.report.update(passed=False, error=str(error))
        op.save()
        raise
    finally:
        if hardware is not None:
            hardware.close()
