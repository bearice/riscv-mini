"""Boot AE350 Linux through the running BIOS; never programs or resets the board."""
import hashlib
import ipaddress
import json
import re
import struct
import subprocess
import time
import zlib
from types import SimpleNamespace

from scripts.mini_ops.common import Operation
from scripts.mini_ops.primer20k_vexriscv.linux import server

# Boot file names in the SD root and on the TFTP server: BIOS `boot sd` loads
# fw_payload.bin, whose U-Boot `sdboot` loads the Image and the Linux DTB.
KERNEL, DTB = 'Image', 'mega138k_ae350.dtb'
INITRD = 'rootfs.squashfs'
FW_JUMP, FW_PAYLOAD = 'fw_jump.bin', 'fw_payload.bin'
SD_BOOT = 'boot.bin'  # OpenSBI+U-Boot on the router's BOOT partition (BIOS falls back to fw_payload.bin)
UBOOT_PROMPT = b'ae350# '
ROUTER_PROMPT = b'root@ae350> '  # Junos-style cli of the router rootfs (busybox --router)
ROM_BANNER = b'riscv-mini AE350 ROM '  # first line after any whole-board reset
# riscv_mini_ae350_sysctl probe line: timeout, armed by the boot loader, cause of the last reset
SYSCTL_PROBE = re.compile(rb'watchdog ([0-9]+)s( \(running\))?, system restart; last reset: ([a-z-]+)')
ROUTER_WATCHDOG_SECONDS = 30  # router rootfs init: watchdog -T 30 -t 5
FAILURES = (b'Kernel panic', b'Oops:', b'TFTP FAIL', b'LINUX SELFTEST FAIL', b'ERR NET STOP', b'ERR ADDR',
            b'FETCH FAIL', b'FETCH SD WRITE FAIL', b'SD CREATE FAIL', b'SD unavailable', b'LOAD FAIL',
            b'BOOT SD FAIL', b'FLASH FAIL', b'FLASH INSTALL REJECTED',
            b'Unhandled exception', b'** Unable to read file', b"Failed to load '", b'Bad Linux RISCV Image magic',
            b'Retry count exceeded', b'TFTP error', b'### ERROR ###', b'ERR TRAP', b'ERR DDR INIT')
BIOS_LOAD = re.compile(r'LOAD OK (\S+) bytes=([0-9]+) crc=([0-9a-f]{8})')
UBOOT_CRC = re.compile(r'CRC32 for ([0-9a-f]{8}) \.\.\. ([0-9a-f]{8}) ==> ([0-9a-f]{8})')
USERSPACE = (b'riscv-mini Linux init pid=1', b'SELFTEST mmap/mprotect/munmap PASS',
             b'SELFTEST fork/exec/wait PASS', b'SELFTEST timer/nanosleep PASS', b'LINUX USERSPACE PASS')


class Console:
    """BIOS/Linux UART dialogue; every byte is logged and failure markers abort."""

    def __init__(self, port, log, timeout):
        self.port, self.log, self.timeout = port, log, timeout

    def check_failures(self, data):
        """Raise on a failure marker, with the rest of its line (diagnostic fields
        such as the BIOS `SD unavailable err=...`) read, logged and quoted."""
        for failure in FAILURES:
            at = data.find(failure)
            if at < 0:
                continue
            deadline = time.monotonic()+.5
            while b'\n' not in data[at:] and time.monotonic() < deadline:
                chunk = self.port.read(self.port.in_waiting or 1)
                data.extend(chunk)
                self.log.write(chunk)
            self.log.flush()
            line = bytes(data[at:]).split(b'\n')[0].strip()
            raise RuntimeError('Boot failed: '+line.decode(errors='replace'))

    def send(self, command):
        self.port.write((command+'\r').encode())
        self.port.flush()

    def until(self, marker, echo=b'', timeout=None):
        """Return output up to marker; with echo, only a marker after the command's echo counts."""
        data = bytearray()
        deadline = time.monotonic()+(timeout or self.timeout)
        while time.monotonic() < deadline:
            chunk = self.port.read(self.port.in_waiting or 1)
            data.extend(chunk)
            self.log.write(chunk)
            self.log.flush()
            self.check_failures(data)
            start = data.find(echo)
            if start >= 0 and marker in data[start+len(echo):]:
                return bytes(data[start:])
        raise TimeoutError('Waiting for '+repr(marker)+'; see '+str(self.log.name))

    def command(self, text, marker=b'\n> ', timeout=None):
        self.send(text)
        return self.until(marker, text.encode(), timeout)

    def prompt(self):
        """Output left over from an earlier session (banner prompts, a late
        TFTP timeout) must not be taken as replies to these commands."""
        time.sleep(.5)
        self.port.reset_input_buffer()
        self.command('')

    def network(self, board_ip, host_ip):
        if b'BOARD IP SET OK' not in self.command('set ip '+board_ip):
            raise RuntimeError('BIOS rejected board address '+board_ip)
        self.command('set server '+host_ip)

    def uboot(self, text, marker=UBOOT_PROMPT):
        return self.command(text, marker)

    def quiet(self, seconds, marker):
        """Read the UART for the given time; the marker must not appear in it."""
        data = bytearray()
        deadline = time.monotonic()+seconds
        while time.monotonic() < deadline:
            chunk = self.port.read(self.port.in_waiting or 1)
            data.extend(chunk)
            self.log.write(chunk)
            self.log.flush()
            self.check_failures(data)
            if marker in data:
                raise RuntimeError('Unexpected %r within %d s; see %s' % (marker, seconds, self.log.name))
        return bytes(data)

    def userspace(self, op, boot, layout, uboot=False):
        """Judge an OpenSBI(+U-Boot)+Linux boot transcript ending at the shell prompt."""
        op.record('opensbi_layout', **check_banner(boot.decode(errors='replace'), layout, uboot))
        if any(marker not in boot for marker in USERSPACE):
            raise RuntimeError('Missing Linux userspace selftest evidence')
        replies = {}
        for command in ('uname', 'cpu', 'mem', 'uptime', 'test'):
            self.send(command)
            replies[command] = self.until(b'linux-mini> ').decode(errors='replace')
        if 'LINUX USERSPACE PASS' not in replies['test']:
            raise RuntimeError('Repeated userspace selftest did not pass')
        op.record('linux_shell', passed=True, output=boot.decode(errors='replace'), commands=replies)


def opensbi_image(path, layout):
    """fw_jump fits os.sbi; a FW_PAYLOAD image carries U-Boot at os.uboot, beyond it."""
    if path.stat().st_size > layout.OS_SBI_BYTES:
        return FW_PAYLOAD, layout.OS_SBI_BYTES + layout.OS_UBOOT_BYTES
    return FW_JUMP, layout.OS_SBI_BYTES


def loaded(text, layout):
    """Files a boot transcript loaded: BIOS `LOAD OK name bytes=N crc=X`, and the
    U-Boot `crc32` that follows each load at a contract address."""
    names = {layout.OS_KERNEL_BASE: KERNEL, layout.OS_DTB_BASE: DTB}
    found = {name: dict(bytes=int(size), crc32=crc) for name, size, crc in BIOS_LOAD.findall(text)}
    for start, end, crc in UBOOT_CRC.findall(text):
        if int(start, 16) in names:
            found[names[int(start, 16)]] = dict(bytes=int(end, 16)-int(start, 16)+1, crc32=crc)
    return found


def check_loaded(text, layout, files):
    """Every named host input must appear in the transcript with its length and CRC32."""
    found = loaded(text.decode(errors='replace'), layout)
    expected = {name: dict(bytes=len(data), crc32='%08x' % zlib.crc32(data)) for name, data in files}
    for name, value in expected.items():
        if found.get(name) != value:
            raise RuntimeError('Loaded boot file differs from the host input: '+name)
    return expected


def router_check(op, console, boot):
    """Router rootfs: boot-time commit applied, then a few cli commands answer."""
    if b'ae350-router init' not in boot or b'cli: configuration applied' not in boot:
        raise RuntimeError('Router init or boot-time configuration commit missing; see the UART log')
    replies = {}
    for command, marker in (('show version', 'Router CLI'), ('show interfaces terse', 'xe1'),
                            ('show pfe statistics traffic', 'Packet Forwarding Engine'),
                            ('file show /usr/share/iproute2/rt_tables', 'main')):
        console.send(command)
        replies[command] = console.until(ROUTER_PROMPT, echo=command.encode()).decode(errors='replace')
        if marker not in replies[command]:
            raise RuntimeError('Router cli: %r lacks %r' % (command, marker))
    op.record('linux_router_cli', passed=True, boot=boot.decode(errors='replace'), commands=replies)


def router_shell(console, command, marker, timeout=30):
    """Run one command in `start shell` and return its output up to marker.

    The echo of each command holds the unexpanded $((6*7)); only the shell's output says 42.
    The cli may flush typed-ahead input when it hands the tty to sh: repeat until sh answers."""
    console.send('start shell')
    for attempt in range(10):
        console.send('echo WDT_SHELL_$((6*7))')
        try:
            console.until(b'WDT_SHELL_42', timeout=3)
            break
        except TimeoutError:
            if attempt == 9:
                raise
    console.send(command)
    return console.until(marker, timeout=timeout)


def reset_registers(location, sudo=False):
    """RESET_CAUSE and calib_cycles read by CPU JTAG; a running hart is halted
    only for the two reads."""
    import json
    import os
    from pathlib import Path
    from gateware.machines.mega138k_ae350 import address_map as amap
    from scripts.mini_ops.mega138k_ae350.ae350_jtag import CPUJTAG
    from scripts.tools.build_records import ROOT
    tools = json.loads((ROOT / '.tools.local.json').read_text(encoding='utf-8'))
    library = 'ftd2xx.dll' if os.name == 'nt' else 'libftd2xx.so'
    cpu = CPUJTAG(location, Path(tools['programmer']).with_name(library), sudo=sudo)
    try:
        halted = cpu.is_halted()
        if not halted:
            cpu.halt()
        cause = int.from_bytes(cpu.read_memory(amap.SYSCTL_BASE + amap.SYSCTL_RESET_CAUSE, 4), 'little')
        cycles = int.from_bytes(cpu.read_memory(amap.CALIB_CYCLES_ADDR, 4), 'little')
        if not halted:
            cpu.resume()
    finally:
        cpu.close(resume=False)
    return cause, cycles


def watchdog_check(op, console, boot, mode, jtag=None):
    """Router rootfs on the fabric system control page (riscv_mini_ae350_sysctl).

    The driver must have probed, and `show version` must report the cause it read.
    alive:  the hardware watchdog is active and its daemon runs; then no reset for
            150 s, past the 120 s a boot loader arms and the 30 s user space timeout,
            and the cli still answers (kernel, then the daemon, keep it alive).
    reboot: `request system reboot` resets the board through the restart handler
            within 20 s. A later reset would be the 30 s watchdog rescuing a
            restart handler that did nothing (the daemon's last ping is at most 5 s old).
    expire: after a sync, kill -9 of the watchdog daemon closes /dev/watchdog without
            the magic character; the kernel pings once more ("watchdog did not stop!")
            and the hardware resets the board 30 s later: not before 20 s, not after 50 s.
    After a reset the ROM must report a good POST (DDR included) and DDR INIT OK.
    With CPU JTAG (``jtag`` = (location, sudo)) the reset cause register must
    then name the reset (software, watchdog) and calib_cycles must not be 0: 0
    means the CPU was released on a stale DDR status, which the ROM POST does
    not see. Without it, read them with `board jtag`."""
    probe = SYSCTL_PROBE.search(boot)
    if not probe:
        raise RuntimeError('Watchdog driver (riscv-mini,ae350-sysctl) did not probe; see the UART log')
    console.send('show version')
    version = console.until(ROUTER_PROMPT, echo=b'show version')
    shown = re.search(rb'Last reset: ([a-z-]+)', version)
    if not shown or shown.group(1) != probe.group(3):
        raise RuntimeError('cli `show version` does not report the probed last reset cause')
    result = dict(mode=mode, timeout_seconds=int(probe.group(1)), running_at_probe=bool(probe.group(2)),
                  last_reset=probe.group(3).decode(), version=version.decode(errors='replace'))
    if mode == 'alive':
        state = router_shell(console, 'cat /sys/class/watchdog/watchdog0/state; '
                             'pidof watchdog >/dev/null && echo WDT_DAEMON_$((6*7)); exit',
                             ROUTER_PROMPT)
        if b'WDT_DAEMON_42' not in state or not re.search(rb'(?m)^active\r?$', state):
            raise RuntimeError('alive needs an active hardware watchdog and its daemon; see the UART log')
        result['watchdog_state'] = 'active'
        hold = 150
        console.quiet(hold, ROM_BANNER)
        console.send('show version')
        console.until(ROUTER_PROMPT, echo=b'show version', timeout=30)
        result['held_seconds'] = hold
    elif mode == 'reboot':
        console.send('request system reboot')
        console.until(b'[yes,no]', echo=b'request system reboot', timeout=30)
        console.send('yes')
        start = time.monotonic()
        limit = ROUTER_WATCHDOG_SECONDS - 10
        try:
            seen = console.until(ROM_BANNER, echo=b'Rebooting', timeout=limit)
        except TimeoutError:
            raise RuntimeError('No reset within %d s of the reboot: the restart handler did not reset the '
                               'board (a later reset would be the watchdog); see %s' % (limit, console.log.name))
        result['reset_after_seconds'] = round(time.monotonic()-start, 1)
    elif mode == 'expire':
        # The CONFIG and VAR partitions are mounted read-write: write them back before the hard reset.
        router_shell(console, 'sync; kill -9 $(pidof watchdog) && echo WDT_KILLED_$((6*7))', b'WDT_KILLED_42')
        start = time.monotonic()
        early = ROUTER_WATCHDOG_SECONDS - 10
        console.quiet(early, ROM_BANNER)
        seen = console.until(ROM_BANNER, timeout=ROUTER_WATCHDOG_SECONDS + 20 - early)
        result['reset_after_seconds'] = round(time.monotonic()-start, 1)
    else:
        raise ValueError('Unknown watchdog test '+mode)
    if mode != 'alive':
        # The ROM prints its POST verdict (DDR word test included) after the banner, then its
        # prompt. A DDR trap before the banner already ended the wait (FAILURES: ERR TRAP).
        tail = bytearray(seen[seen.find(ROM_BANNER):])
        if b'BL> ' not in tail:
            tail.extend(console.until(b'BL> ', timeout=10))
        if b'POST 600d0000' not in tail or b'DDR INIT OK' not in tail:
            raise RuntimeError('ROM POST after the reset is not good: %r' % bytes(tail[:200]))
        result['rom_post'] = 'POST 600d0000, DDR INIT OK'
        if jtag:
            from gateware.machines.mega138k_ae350 import address_map as amap
            cause, cycles = reset_registers(*jtag)
            expected = amap.SYSCTL_CAUSE_SOFTWARE if mode == 'reboot' else amap.SYSCTL_CAUSE_WATCHDOG
            result.update(reset_cause=cause, calib_cycles=cycles)
            if cause != expected:
                raise RuntimeError('RESET_CAUSE is %d after the %s reset, expected %d' % (cause, mode, expected))
            if not cycles:
                raise RuntimeError('calib_cycles is 0 after the reset: the CPU left reset on a stale DDR status')
        # What the ROM does next (user-flash BIOS or its loader) is kept as evidence.
        deadline = time.monotonic()+8
        while time.monotonic() < deadline:
            chunk = console.port.read(console.port.in_waiting or 1)
            tail.extend(chunk)
            console.log.write(chunk)
        console.log.flush()
        result['after_reset'] = tail.decode(errors='replace')
    op.record('watchdog', passed=True, **result)


def check_banner(text, layout, uboot=False):
    """The running OpenSBI must report the addresses of the address contract."""
    fields = {}
    for line in text.splitlines():
        key, _, value = line.partition(':')
        fields[key.strip()] = value.strip()
    try:
        base = int(fields['Firmware Base'], 0)
        size = int(fields['Firmware Size'].split()[0]) * 1024
        found = dict(firmware_base=base, firmware_bytes=size,
                     next_address=int(fields['Domain0 Next Address'], 0),
                     next_arg1=int(fields['Domain0 Next Arg1'], 0))
    except (KeyError, ValueError, IndexError) as error:
        raise RuntimeError('OpenSBI banner lacks layout fields') from error
    if base != layout.OS_SBI_BASE or base + size > layout.OS_SBI_BASE + layout.OS_SBI_BYTES:
        raise RuntimeError('OpenSBI runtime region differs from os.sbi')
    if uboot:
        if found['next_address'] != layout.OS_UBOOT_BASE or found['next_arg1'] != layout.OS_FIRMWARE_FDT_BASE:
            raise RuntimeError('OpenSBI next stage differs from os.uboot/os.firmware-fdt')
    elif found['next_address'] != layout.OS_KERNEL_BASE or found['next_arg1'] != layout.OS_DTB_BASE:
        raise RuntimeError('OpenSBI next stage differs from os.kernel/os.dtb')
    return found


def board_address(host_ip, board_ip=None):
    """The board must sit in the host NIC's subnet: the BIOS link-local default is only
    reachable through dhcpcd's IPv4LL route, which is dropped on every carrier loss
    (each FPGA reprogram) and restored about 10 s after link-up."""
    listing = json.loads(subprocess.run(['ip', '-j', '-4', 'addr', 'show'], check=True,
                                        capture_output=True, text=True).stdout)
    networks = [ipaddress.ip_interface('%s/%d' % (a['local'], a['prefixlen'])).network
                for link in listing for a in link.get('addr_info', []) if a.get('local') == host_ip]
    if not networks:
        raise ValueError('--host-ip %s is not configured on any local interface' % host_ip)
    network, host = networks[0], ipaddress.ip_address(host_ip)
    board = ipaddress.ip_address(board_ip) if board_ip else network.network_address+20
    if not board_ip and board == host:
        board += 1
    if board not in network or board in (host, network.network_address, network.broadcast_address):
        raise ValueError('Board address %s is not a free host address in %s' % (board, network))
    return str(board)


def perform(args):
    op = Operation('ae350-linux')
    try:
        if not args.dtb:
            raise ValueError('AE350 requires --dtb')
        if not args.port or not args.build or args.timeout <= 0:
            raise ValueError('Explicit --port, --build and positive --timeout required')
        from scripts.mini_ops.mega138k_ae350.ae350 import candidate
        _, ref, boot_id = candidate(args.build)
        op.report['selected_build'] = dict(artifact=ref, boot_id=boot_id)
        from gateware.description import resolve_machine
        from gateware.machines.mega138k_ae350.address_map import AddressMap
        layout = AddressMap(resolve_machine('mega138k_ae350'))
        layout.require()
        op.report['software_layout'] = layout.software_layout()
        if getattr(args, 'watchdog_test', None) and not getattr(args, 'router_test', False):
            raise ValueError('--watchdog-test drives the router cli: add --router-test')
        if getattr(args, 'console_command', None) and (getattr(args, 'watchdog_test', None) or
                                                      getattr(args, 'router_test', False)):
            raise ValueError('--console-command talks to a running X11 shell; it cannot be combined '
                             'with --router-test or --watchdog-test')
        if getattr(args, 'console_command', None):
            import serial
            op.report['kernel_sha256'] = hashlib.sha256(args.kernel.read_bytes()).hexdigest()
            if args.dry_run:
                op.record('dry_run', hardware_access=False, commands=args.console_command)
                return
            with serial.Serial(args.port, 115200, timeout=.1) as port, (op.path/'linux-uart.log').open('wb') as log:
                console = Console(port, log, args.timeout)
                console.send('')
                console.until(b'ae350-x11# ')
                for command in args.console_command:
                    console.send(command + r'; printf "\nMINI_COMMAND_DONE_%d\n" "$?"')
                    reply = console.until(b'ae350-x11# ')
                    match = re.search(rb'\r\nMINI_COMMAND_DONE_([0-9]+)\r\n', reply)
                    status = match.group(1) if match else b'unknown'
                    op.record('console_command', command=command, output=reply.decode(errors='replace'), status=status.decode(errors='replace').strip())
                    if status.strip() != b'0':
                        raise RuntimeError('Linux console command failed')
            op.report['passed'] = True
            return
        board_ip = board_address(args.host_ip, getattr(args, 'board_ip', None))
        op.report['network'] = dict(host_ip=args.host_ip, board_ip=board_ip)
        firmware, firmware_bytes = opensbi_image(args.os_image, layout)
        uboot = firmware == FW_PAYLOAD
        sd_install = getattr(args, 'sd_install', False)
        sd_boot = getattr(args, 'sd_boot', False)
        if sd_boot and (not uboot or sd_install or args.initrd or getattr(args, 'uboot_command', None)):
            raise ValueError('--sd-boot starts BOOT:/boot.bin (an OpenSBI+U-Boot image) as it is; no installs, initrd or U-Boot commands')
        if sd_boot:
            firmware = SD_BOOT
        if sd_install and not uboot:
            raise ValueError('BIOS `boot sd` starts the OpenSBI+U-Boot fw_payload.bin; --sd-install needs that image')
        uboot_load = (getattr(args, 'uboot_load', None) or 'sd') if uboot else None
        uboot_commands = getattr(args, 'uboot_command', None) or []
        if uboot_commands and not uboot:
            raise ValueError('--uboot-command needs the OpenSBI+U-Boot fw_payload.bin')
        op.report['boot_chain'] = dict(opensbi=firmware, uboot_load=uboot_load)
        kernel = (args.kernel, KERNEL, layout.OS_KERNEL_BASE, layout.OS_KERNEL_BYTES)
        sbi = (args.os_image, firmware, layout.OS_SBI_BASE, firmware_bytes)
        dtb_path = args.dtb
        initrd = None
        if args.initrd:
            # The router's system image: the BIOS loads it into os.initrd and the DTB names the range.
            if uboot or sd_install:
                raise ValueError('--initrd is loaded by the BIOS: use fw_jump.bin without --sd-install')
            size = args.initrd.stat().st_size
            if not size or size > layout.OS_INITRD_BYTES:
                raise ValueError('--initrd is empty or larger than os.initrd')
            dtb_path = op.path/DTB
            dtb_path.write_bytes(args.dtb.read_bytes())
            for name, value in (('linux,initrd-start', layout.OS_INITRD_BASE),
                                ('linux,initrd-end', layout.OS_INITRD_BASE + size)):
                subprocess.run(['fdtput', '-t', 'x', str(dtb_path), '/chosen', name, '%x' % value], check=True)
            initrd = (args.initrd, INITRD, layout.OS_INITRD_BASE, layout.OS_INITRD_BYTES)
        dtb_file = (dtb_path, DTB, layout.OS_DTB_BASE, layout.OS_DTB_BYTES)
        files = [kernel, sbi, dtb_file] + ([initrd] if initrd else [])
        # U-Boot loads the Image and DTB itself; the BIOS only starts the firmware.
        bios_files = [sbi] if uboot else files
        uboot_files = [kernel, dtb_file] if uboot else []
        image = args.kernel.read_bytes()
        if len(image) < 64 or image[48:56] != b'RISCV\0\0\0':
            raise ValueError('Invalid RISC-V Linux Image')
        footprint = struct.unpack_from('<Q', image, 16)[0]
        if footprint < len(image) or footprint > layout.OS_KERNEL_BYTES:
            raise ValueError('Kernel footprint exceeds the os.kernel range')
        dtb = dtb_path.read_bytes()
        if len(dtb) < 40 or dtb[:4] != b'\xd0\x0d\xfe\xed' or struct.unpack_from('>I', dtb, 4)[0] != len(dtb):
            raise ValueError('Invalid DTB')
        for path, name, address, size in files:
            data = path.read_bytes()
            if not data or len(data) > size:
                raise ValueError('Empty input or larger than its contract range: '+name)
            op.record('input', file=str(path.resolve()), address=hex(address), size=len(data),
                      sha256=hashlib.sha256(data).hexdigest())
        if args.dry_run:
            op.record('dry_run', hardware_access=False)
            return
        import serial
        with serial.Serial(args.port, 115200, timeout=.1) as port, (op.path/'linux-uart.log').open('wb') as log:
            console = Console(port, log, args.timeout)
            console.prompt()
            console.network(board_ip, args.host_ip)
            board = SimpleNamespace(op=op)
            if sd_boot:
                start = 'boot sd'
            elif sd_install:
                # Replaces only the three boot files in the SD root; earlier sizes are kept as evidence.
                for path, name, _, _ in files:
                    old = console.command('size '+name).decode(errors='replace')
                    replaced = 'SIZE FAIL' not in old
                    if replaced and b'FILE OK' not in console.command('rm '+name):
                        raise RuntimeError('Cannot replace SD file '+name)
                    with server(board, args, path, name):
                        if ('FETCH SAVED '+name).encode() not in console.command('fetch '+name):
                            raise RuntimeError('SD install failed: '+name)
                    op.record('sd_install', file=name, replaced=replaced, previous=old.splitlines()[1:2])
                start = 'boot sd'
            else:
                for path, name, address, _ in bios_files:
                    with server(board, args, path, name):
                        reply = console.command('tftp %08x %s' % (address, name))
                        if b'TFTP OK' not in reply or ('Bytes transferred = %d' % path.stat().st_size).encode() not in reply:
                            raise RuntimeError('TFTP length mismatch: '+name)
                    if ('==> %08x' % zlib.crc32(path.read_bytes())).encode() not in console.command('crc32 %08x %x' % (address, path.stat().st_size)).lower():
                        raise RuntimeError('CRC mismatch: '+name)
                    op.record('transfer', file=name, crc_verified=True)
                start = 'boot opensbi'
            shell = (ROUTER_PROMPT if getattr(args, 'router_test', False) else
                     b'ae350-x11# ' if (getattr(args, 'x11_test', False) or getattr(args, 'desktop_test', False))
                     else b'linux-mini> ')
            if uboot_load == 'net' or uboot_commands:
                # Stop the SD autoboot; U-Boot fetches each file from a single-file TFTP server.
                boot = console.command(start, b'Hit any key to stop autoboot')
                console.send('')
                boot += console.until(UBOOT_PROMPT)
                for text in uboot_commands:
                    reply = console.uboot(text)
                    op.record('uboot_command', command=text, output=reply.decode(errors='replace'))
                    boot += reply
                if uboot_load == 'sd':
                    boot += console.uboot('run sdboot', shell)
                else:
                    boot += console.uboot('setenv ipaddr %s; setenv serverip %s' % (board_ip, args.host_ip))
                    for path, name, address, _ in uboot_files:
                        with server(board, args, path, name):
                            reply = console.uboot('tftpboot %08x %s' % (address, name))
                        if ('Bytes transferred = %d ' % path.stat().st_size).encode() not in reply:
                            raise RuntimeError('U-Boot TFTP length mismatch: '+name)
                        boot += reply+console.uboot('crc32 %08x ${filesize}' % address)
                    boot += console.uboot('booti ${kernel_addr_r} - ${fdt_addr_r}', shell)
            else:
                boot = console.command(start, shell)
            loads = check_loaded(boot, layout, [(name, path.read_bytes()) for path, name, _, _ in
                                                (files if sd_install or sd_boot else uboot_files)])
            if sd_install or sd_boot:
                op.report['sd_files'] = loads
            elif loads:
                op.record('uboot_load', source=uboot_load, files=loads)
            if getattr(args, 'desktop_test', False):
                op.record('opensbi_layout', **check_banner(boot.decode(errors='replace'), layout, uboot))
                console.send(r'check-desktop; printf "\nDESKTOP_CHECK_DONE\n"')
                reply = console.until(b'\r\nDESKTOP_CHECK_DONE\r\n')
                if b'TINYCORE_DESKTOP_PASS' not in reply:
                    raise RuntimeError('Tiny Core desktop check failed; see linux-uart.log')
                op.record('tinycore_desktop', passed=True, output=reply.decode(errors='replace'))
                op.report['passed'] = True
                return
            if getattr(args, 'router_test', False):
                op.record('opensbi_layout', **check_banner(boot.decode(errors='replace'), layout, uboot))
                router_check(op, console, boot)
                if getattr(args, 'watchdog_test', None):
                    location = getattr(args, 'cpu_jtag_location', None)
                    watchdog_check(op, console, boot, args.watchdog_test,
                                   (location, getattr(args, 'sudo', False)) if location else None)
                op.report['passed'] = True
                return
            if getattr(args, 'x11_test', False):
                op.record('opensbi_layout', **check_banner(boot.decode(errors='replace'), layout, uboot))
                if b'ae350-tinyx-linux init' not in boot:
                    raise RuntimeError('Missing AE350 TinyX init banner')
                console.send('/usr/bin/run-x11-gl-tests')
                x11_out = console.until(b'ae350-x11# ', echo=b'/usr/bin/run-x11-gl-tests',
                                        timeout=args.timeout).decode(errors='replace')
                required = (
                    'XINFO PASS',
                    'GLXGEARS PASS backend=SW-TinyGL',
                    'GLXGEARS PASS backend=HW-AE350-GFX3D',
                    'GLXMESH PASS backend=SW-TinyGL',
                    'GLXMESH PASS backend=HW-AE350-GFX3D',
                    'AE350_X11_GL_ALL_PASS',
                )
                missing = [m for m in required if m not in x11_out]
                if missing:
                    raise RuntimeError('X11/OpenGL verification missing markers: ' + ', '.join(missing))
                op.record('linux_x11_gl', passed=True, boot=boot.decode(errors='replace'),
                          output=x11_out)
                op.report['passed'] = True
                return
            console.userspace(op, boot, layout, uboot)
            if getattr(args, 'usb_readonly', False):
                if args.devices:
                    raise ValueError('--usb-readonly cannot be combined with --devices')
                replies = {}
                for command in ('usb-readonly', 'irqs', 'dmesg'):
                    console.send(command)
                    replies[command] = console.until(b'linux-mini> ').decode(errors='replace')
                passed = 'SELFTEST USB-storage read-only PASS' in replies['usb-readonly']
                op.record('linux_usb_readonly', passed=passed, media_written=False, commands=replies)
                if not passed:
                    raise RuntimeError('Read-only USB storage selftest did not pass')
            if args.devices:
                # Enabled device nodes only; the USB disk tail is saved, rewritten and restored.
                # The kernel log keeps the driver probe and USB topology as evidence.
                devices = {}
                for command in ('usb', 'dmesg'):
                    console.send(command)
                    devices[command] = console.until(b'linux-mini> ').decode(errors='replace')
                if 'SELFTEST USB-storage read/write/restore PASS' not in devices['usb']:
                    raise RuntimeError('USB storage selftest did not pass')
                op.record('linux_devices', passed=True, commands=devices)

            op.report['passed'] = True
    except Exception as error:
        op.report['error'] = str(error)
        raise
    finally:
        op.save()
        print('Operation logs:', op.path)
