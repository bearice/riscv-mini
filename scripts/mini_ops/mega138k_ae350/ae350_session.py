"""Board session for the AE350: one owner for programmer, serial and CPU JTAG.

The session makes the lifecycle explicit: opening the serial port and the debug
module, programming the FPGA, halting/resuming the core, and closing everything
while recording cleanup failures instead of hiding them.
"""
import json
import subprocess
import time
import os
import re
from pathlib import Path

import sys
sys.path[:0] = [str(Path(__file__).resolve().parents[3]), str(Path(__file__).resolve().parents[3] / 'scripts')]
from scripts.tools.build_records import ROOT
from tools.boot_session import programmer_succeeded
from tools.programmer_cable import resolve_location


class SessionError(RuntimeError):
    pass


class HardwareSession:
    def __init__(self, op, port='COM9', cpu_jtag_location=None, location=None, dry_run=False, sudo=False):
        self.op = op
        self.sudo = sudo or getattr(op, 'sudo', False) or (os.environ.get('MINI_SUDO') == '1')
        self.tools = json.loads((ROOT / '.tools.local.json').read_text(encoding='utf-8'))
        self.port_name = port
        self.cpu_location = cpu_jtag_location
        self.location = location
        self.dry_run = dry_run
        self.port = None
        self._cpu = None
        self.cleanup_errors = []
        self.programmed = None
        self._lock = None
        self._logs = []
        self._loader_sudo = False
        self.op.report['session'] = dict(port=port, cpu_jtag_location=cpu_jtag_location, dry_run=dry_run)

    # -- devices ---------------------------------------------------------
    def _acquire(self):
        if self._lock is None:
            from modular.storage import workspace_lock
            lock = workspace_lock(ROOT / 'build/work/hardware/mega138k_ae350')
            lock.__enter__()
            self._lock = lock

    def open_log(self, name):
        log = (self.op.path / name).open('wb')
        self._logs.append(log)
        return log

    def open_serial(self):
        if self.dry_run or self.port is not None:
            return self.port
        import serial
        self._acquire()
        self.port = serial.Serial(self.port_name, 115200, timeout=0.2)
        self.op.report['session']['serial_opened'] = True
        self.op.save()
        return self.port

    def open_cpu(self):
        if self.dry_run:
            return None
        if self._cpu is None:
            from mini_ops.mega138k_ae350.ae350_jtag import CPUJTAG
            if self.cpu_location is None:
                raise SessionError('this operation needs --cpu-jtag-location')
            self._acquire()
            library = 'ftd2xx.dll' if os.name == 'nt' else 'libftd2xx.so'
            self._cpu = CPUJTAG(self.cpu_location,
                                Path(self.tools['programmer']).with_name(library),
                                sudo=self.sudo)
        return self._cpu

    def halt(self):
        cpu = self.open_cpu()
        cpu.halt()
        return cpu

    def resume(self):
        if self._cpu is not None:
            self._cpu.resume()

    def close_cpu(self):
        """Release an already-running CPU transport before a long UART run."""
        if self._cpu is not None:
            self._cpu.close(resume=False)
            self._cpu=None

    def restart_rom(self, entry=None, expected_rom=None, require_rom_idle=False, rom_copies=()):
        """Restart the ROM entry in M-mode. With require_rom_idle the hart must be
        halted in M-mode inside the ROM image or one of the sections the ROM runs
        from a copy (``rom_copies``: (run address, bytes), the hard-ILM loader),
        whose readback must match: the ROM loader or its trap halt. A running OS
        would keep its DMA engines writing DDR under the ROM and the uploaded
        payload. This shows where the hart is, not that the board was reset."""
        from gateware.machines.mega138k_ae350.address_map import ROM_BASE
        entry = ROM_BASE if entry is None else entry
        cpu = self.halt()
        pc = cpu.register(0x7b1)
        dcsr = cpu.register(0x7b0)
        if require_rom_idle:
            regions = [(entry, expected_rom or b'')] + list(rom_copies)
            inside = [(base, data) for base, data in regions if base <= pc < base + len(data)]
            if not inside or (dcsr & 3) != 3:
                raise SessionError('CPU is not idle in the ROM (pc=%#x, privilege %d); --keep-configuration '
                                   'restarts only a hart idle in the ROM, e.g. after a reset while U7 holds no '
                                   'BIOS for the running ABI' % (pc, dcsr & 3))
            base, data = inside[0]
            if base != entry and cpu.read_memory(base, len(data)) != data:
                raise SessionError('Code at pc=%#x is not the selected ROM\'s copy' % pc)
        if expected_rom is not None:
            if cpu.read_memory(entry, len(expected_rom)) != expected_rom:
                raise SessionError('ROM readback differs from the selected bootloader')
            self.op.record('restart-rom-match', bytes=len(expected_rom))
        self.op.record('restart-rom', halted_pc=hex(pc), halted_privilege=dcsr & 3)
        # Resume in M-mode with MPRV clear, wherever the hart was halted.
        cpu.register(0x7b0, (dcsr & ~3) | 3)
        cpu.register(0x300, cpu.register(0x300) & ~(1 << 17))
        cpu.register(0x7b1, entry)
        self.resume()

    def read_word(self, address):
        return int.from_bytes(self.halt().read_memory(address, 4), 'little')

    # -- programming -----------------------------------------------------
    def loader_command(self, cable_serial=None):
        serial = cable_serial or self.tools.get('fpga_cable_serial')
        if not serial:
            raise SessionError('openFPGALoader requires an explicit FPGA cable serial')
        command = [self.tools['openfpgaloader'], '-c', self.tools.get('fpga_cable', 'ft2232'),
                   '--ftdi-serial', serial, '--ftdi-channel', str(self.tools.get('fpga_channel', 0))]
        if self.tools.get('fpga_frequency'):
            command += ['--freq', str(self.tools['fpga_frequency'])]
        return command

    def check_fpga(self, cable_serial):
        self._acquire()
        base = self.loader_command(cable_serial)
        from mini_ops.mega138k_ae350.ae350_jtag import ensure_usb_device_access
        ensure_usb_device_access(cable_serial or self.tools.get('fpga_cable_serial'), sudo=self.sudo)
        detected = subprocess.run([*base, '--detect'], capture_output=True, text=True, timeout=30)
        output = detected.stdout + detected.stderr
        (self.op.path / 'fpga-detect.log').write_text(output)
        if (detected.returncode or not re.search(r'\b0x0*1081b\b', output, re.I)) and self.sudo and os.name != 'nt':
            detected_sudo = subprocess.run(['sudo', '-n', *base, '--detect'], capture_output=True, text=True, timeout=30)
            output_sudo = detected_sudo.stdout + detected_sudo.stderr
            if not detected_sudo.returncode and re.search(r'\b0x0*1081b\b', output_sudo, re.I):
                self._loader_sudo = True
                (self.op.path / 'fpga-detect.log').write_text(output_sudo)
                return base
        if detected.returncode or not re.search(r'\b0x0*1081b\b', output, re.I):
            raise SessionError('Serial-selected cable does not report the AE350 FPGA target')
        return base

    def program(self, fs, cable_serial=None):
        if self.dry_run:
            return True
        self._acquire()
        backend = self.tools.get('fpga_programmer', 'auto')
        if backend not in ('auto', 'gowin', 'openfpgaloader'):
            raise SessionError('fpga_programmer must be auto, gowin or openfpgaloader')
        if backend == 'openfpgaloader' or (backend == 'auto' and (cable_serial or self.tools.get('fpga_cable_serial'))):
            # Keep Flash and SRAM operations on libusb when a serial-selected
            # Flash operation has just reattached the kernel FTDI driver.
            base = self.check_fpga(cable_serial)
            command = [*base, '--write-sram', str(fs)]
            if getattr(self, '_loader_sudo', False):
                command = ['sudo', '-n', *command]
            result = subprocess.run(command, capture_output=True, text=True, timeout=180)
            (self.op.path / 'sram.log').write_text(result.stdout + result.stderr)
            output = result.stdout + result.stderr
            ok = result.returncode == 0 and not re.search(r'\berror\s*:|\bfailed\b|\bFAIL\b', output, re.I)
            self.op.record('sram', command=command, programmer_passed=ok, transport='openfpgaloader')
            if not ok:
                raise SessionError('SRAM programming failed; inspect sram.log')
            self.programmed = Path(fs)
            return True
        location = resolve_location(self.tools['programmer'], self.location,
                                    identity=0x0001081B, log_path=self.op.path / 'cables.log')
        command = [self.tools['programmer'], '--location', location, '--device', 'GW5AST-138B',
                   '--frequency', '2MHz', '--operation_index', '2', '--fsFile', str(fs)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        (self.op.path / 'sram.log').write_text(result.stdout + result.stderr, encoding='utf-8')
        ok = programmer_succeeded(result)
        self.op.record('sram', command=command, programmer_passed=ok)
        if not ok:
            raise SessionError('SRAM programming failed; inspect sram.log')
        self.programmed = Path(fs)
        return ok

    # -- teardown --------------------------------------------------------
    def close(self, fail=True):
        for log in self._logs:
            try:
                log.close()
            except Exception as error:
                self.cleanup_errors.append('log: %s' % error)
        self._logs.clear()
        if self._cpu is not None:
            try:
                self._cpu.close(resume=True)
                self.op.report['session']['cpu_final_state'] = 'running'
            except Exception as error:
                self.cleanup_errors.append('cpu: %s' % error)
            self._cpu = None
        if self.port is not None:
            try:
                self.port.close()
            except Exception as error:
                self.cleanup_errors.append('serial: %s' % error)
            self.port = None
        if self._lock is not None:
            try:
                self._lock.__exit__(None, None, None)
            except Exception as error:
                self.cleanup_errors.append('lock: %s' % error)
            self._lock = None
        if self.cleanup_errors:
            self.op.record('cleanup', errors=self.cleanup_errors, passed=False)
            self.op.report['passed'] = False
        self.op.report['session']['cleanup_errors'] = self.cleanup_errors
        self.op.save()
        if fail and self.cleanup_errors:
            raise SessionError('hardware cleanup failed: ' + '; '.join(self.cleanup_errors))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close(fail=exc[0] is None)
        return False
