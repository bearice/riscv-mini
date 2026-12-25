"""riscv-mini task entry point. Start here; commands own sequencing and checks."""
import argparse
import sys
import subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"scripts"))


def parser():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--sudo', action='store_true', default=False,
                   help='Use sudo only for privileged operations (TFTP port 69, USB permissions)')
    sub=p.add_subparsers(dest='command',required=True)
    from scripts.modular.cli import add_commands
    add_commands(sub)
    board=sub.add_parser('board',help='Observe, recover, run, update or verify the board')
    board.add_argument('--sudo', action='store_true', default=argparse.SUPPRESS,
                       help='Use sudo only for privileged operations')
    operations=board.add_subparsers(dest='operation',required=True)
    from scripts.modular.machines import MACHINES
    for name,description in [
        ('status','Passively observe UART; silence is unknown, no reset'),
        ('debug-scan','Read the AE350 board JTAG chain using OpenOCD; no programming'),
        ('recover','SRAM load selected gateware, enter loader and query Flash header'),
        ('repair-xip','Restore selected XIP boot region, then SRAM load and exact readback; writes Flash'),
        ('run','SRAM gateware + UART application to DDR; no Flash writes'),
        ('update','Write selected persistent configuration and verify machine-specific Flash boot'),
        ('verify','Check firmware, boot protocol, exact Flash contents or external cold boot'),
        ('jtag-test','AE350 memory: inspect boot ROM identity, local memories and autonomous POST'),
        ('ddr-suite','AE350 memory: upload DDR diagnostics over UART and observe results'),
        ('dma-suite','AE350 DMA: upload the DMA suite and judge its result contract'),
        ('bus-suite','AE350 board SPI Flash and TWI mux read-only connectivity'),
        ('usb-suite','AE350 USB FS receiver enumeration and HID report observation'),
        ('ethernet-suite','AE350 RTL8211 PHY identification and link observation'),
        ('bootrom','AE350 prepare boot firmware; --install writes its image in the Flash firmware region'),
        ('bios-install','AE350 running BIOS writes a BIOS image to the U7 user-flash boot slot and reads it back'),
        ('sd-suite','AE350 native SD: read-only DMAC and sector CRC checks'),
        ('p7-suite','AE350 FatFs file or BIOS/application acceptance'),
        ('io-suite','AE350 board I/O: upload the I/O suite and judge its digital contract'),
        ('audio-suite','AE350 audio: real-time playback/capture without debugger pauses'),
        ('video-suite','AE350 HDMI: SRAM test card and USB video capture'),
        ('ae350-upload','AE350 memory: autonomous ROM POST then UART image upload and execution'),
        ('jtag','AE350 CPU JTAG debug: status, halt, resume, step, memory/reg access'),
        ('linux','Boot a Linux Image via BIOS/OpenSBI/U-Boot TFTP and verify userspace')]:
        op=operations.add_parser(name,help=description,description=description)
        op.add_argument('--sudo', action='store_true', default=argparse.SUPPRESS,
                        help='Use sudo only for privileged operations')
        op.add_argument('--machine', choices=MACHINES,
                        default='mega138k_ae350' if name in ('jtag', 'jtag-test', 'ddr-suite', 'ae350-upload', 'dma-suite', 'io-suite', 'audio-suite', 'video-suite', 'sd-suite', 'bus-suite', 'bootrom', 'bios-install', 'p7-suite', 'usb-suite', 'ethernet-suite') else 'primer20k_vexriscv')
        op.add_argument('--port',default='COM4')
        if name=='status':
            op.add_argument('--seconds',type=float,default=2)
            continue
        if name=='jtag':
            import os
            op.add_argument('--cpu-jtag-location', default='serial:FactoryAIOT ProA' if os.name != 'nt' else None,
                            help='CPU JTAG location (e.g. serial:FactoryAIOT ProA or Windows index)')
            from scripts.mini_ops.mega138k_ae350.ae350_jtag import SCRIPT_HELP
            op.formatter_class = argparse.RawDescriptionHelpFormatter
            op.epilog = SCRIPT_HELP
            op.add_argument('--script', metavar='FILE', help="run a JTAG script file ('-' reads stdin)")
            op.add_argument('--exec', action='append', metavar='COMMANDS',
                            help="run inline script commands separated by ';' (repeatable, after --script)")
            op.add_argument('--halt', action='store_true', help='halt the CPU')
            op.add_argument('--resume', action='store_true', help='resume the CPU')
            op.add_argument('--step', action='store_true', help='single step one instruction')
            op.add_argument('--reset', action='store_true', help='restart CPU execution at ROM entry (0x80000000)')
            op.add_argument('--restart', type=lambda x: int(x, 0), help='restart CPU at specified address')
            op.add_argument('--pc', action='store_true', help='read current PC')
            op.add_argument('--set-pc', type=lambda x: int(x, 0), help='set PC to address')
            op.add_argument('--read-word', type=lambda x: int(x, 0), help='read 32-bit word at address')
            op.add_argument('--write-word', nargs=2, type=lambda x: int(x, 0), metavar=('ADDR', 'VAL'), help='write 32-bit word VAL to ADDR')
            op.add_argument('--read-mem', nargs=2, type=lambda x: int(x, 0), metavar=('ADDR', 'LEN'), help='read LEN bytes starting at ADDR')
            op.add_argument('--read-reg', help='read register (name like pc, sp, a0, mstatus, mepc or hex number)')
            op.add_argument('--write-reg', nargs=2, metavar=('REG', 'VAL'), help='write VAL to REG (name or hex number)')
            continue
        op.add_argument('--build',default='current',help='Catalog ID/reference or artifact directory; default qualified current')
        op.add_argument('--location',default=None,help='Gowin cable location override; default scans the connected JTAG cable before programming')
        if name in ('run', 'recover', 'verify'):
            op.add_argument('--cpu-jtag-location',
                            help='AE350 independent D2XX JTAG location; verify ROM and restart entry after SRAM programming')
            if getattr(op, 'machine_default', None) is None:
                pass
        if name in ('run', 'verify', 'recover'):
            # AE350 memory named request options (ignored by the 20K path).
            op.add_argument('--payload', help='AE350 payload build result; explicit payload build result required')
            op.add_argument('--repeat', type=int, default=1,
                            help='upload the image this many times, restarting the ROM between rounds')
            op.add_argument('--self-test', action='store_true',
                            help='also exercise the loader rejection paths')
            if name == 'run':
                op.add_argument('--keep-configuration', action='store_true',
                                help='AE350: do not program SRAM; the CPU must sit in the ROM (e.g. after a sysctl reset); restart the ROM of the running configuration by CPU JTAG (ROM readback must match) and upload. The running bitstream itself is not verified')
        if name == 'jtag-test':
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--repeat', type=int, default=1,
                            help='repeat SRAM configuration and autonomous calibration/POST')
        if name == 'ae350-upload':
            op.add_argument('--payload', help='AE350 payload build result; explicit payload build result required')
            op.add_argument('--cable-serial')
            op.add_argument('--cpu-jtag-location', default=None)
            op.add_argument('--timeout', type=int, default=30)
            op.add_argument('--self-test', action='store_true',
                            help='also exercise the loader rejection paths before the good upload')
            op.add_argument('--repeat', type=int, default=1,
                            help='upload the image this many times, restarting the ROM between rounds')
        if name == 'dma-suite':
            op.add_argument('--payload', required=True, help='AE350 DMA suite payload build result')
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--cable-serial')
            op.add_argument('--bootrom-install', type=Path)
            op.add_argument('--poll-interval', type=float, default=0.25,
                            help='seconds between completion polls; every poll halts the CPU')
            op.add_argument('--timeout', type=int, default=90,
                            help='wall-clock budget until the suite completion word (1..3600 s)')
        if name in ('bus-suite', 'sd-suite', 'p7-suite', 'audio-suite'):
            op.add_argument('--bootrom-install', type=Path, help='Explicit compatible installed bootloader receipt; recheck full device bytes')
        if name == 'p7-suite':
            op.add_argument('--payload', required=True)
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--timeout', type=int, default=900)
            op.add_argument('--filesystem-result', type=Path, help='Passing dedicated-file suite receipt for BIOS command checks')
            op.add_argument('--bios', action='store_true', help='interactive BIOS and GW-BASIC acceptance instead of filesystem suite')
        if name == 'ethernet-suite':
            op.add_argument('--packets', action='store_true', help='also qualify raw-wire ARP/ICMP/UDP on the direct interface')
            op.add_argument('--interface', help='explicit direct Ethernet peer interface for packet tests')
            op.add_argument('--rx-delay-sweep', action='store_true', help='run dynamic GW5A IODELAY coarse/fine RX tap sweep before qualification')
            op.add_argument('--per-lane-sweep', action='store_true', help='also sweep each of the 5 RX lanes individually around the common center')
            op.add_argument('--sustained-frames', type=int, default=0, help='run sustained full-length (1472B payload) UDP echo burst at selected tap')
            op.add_argument('--reconnect-check', action='store_true', help='verify carrier drop/recovery and link reconnect packet resumption')
            op.add_argument('--stress-duration', type=int, default=0, help='run continuous bidirectional stress load for N seconds (e.g. 1800 for 30 mins)')
        if name in ('usb-suite', 'ethernet-suite'):
            op.add_argument('--cable-serial')
            op.add_argument('--payload', required=True)
            op.add_argument('--cpu-jtag-location', default=None)
            op.add_argument('--bootrom-install', type=Path)
            op.add_argument('--timeout', type=int, default=80)
        if name == 'bus-suite':
            op.add_argument('--payload', required=True)
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--timeout', type=int, default=60)
        if name == 'bootrom':
            op.add_argument('--install', action='store_true', help='explicitly write only U4 boot slot at 0x600000, then verify and SRAM boot')
            op.add_argument('--cable-serial', help='FPGA FT2232 serial; required for installation')
            op.add_argument('--bootloader', help='Optional standalone AE350 bootloader build result to install with the selected gateware')
        if name == 'bios-install':
            op.add_argument('--payload', required=True, help='AE350 BIOS payload build result')
            op.add_argument('--host-ip', default='169.254.25.153')
            op.add_argument('--board-ip', help='AE350 BIOS address; default .20 (or .21) of the subnet --host-ip has on its NIC')
            op.add_argument('--tftp-python', default=sys.executable, help='Firewall-allowed Python to run the read-only TFTP server')
            op.add_argument('--timeout', type=int, default=120)
            op.add_argument('--replace-other', action='store_true', help='overwrite a boot slot that holds non-image data')
        if name == 'sd-suite':
            op.add_argument('--benchmark', action='store_true', help='read throughput payload; no debugger pauses until UART completion')
            op.add_argument('--payload', required=True)
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--poll-interval', type=float, default=0.25)
            op.add_argument('--timeout', type=int, default=60)
            op.add_argument('--expected-sector-crc', type=lambda x:int(x,0), help='CRC32 of card LBA0 from an independent host reference')
        if name == 'io-suite':
            op.add_argument('--payload', required=True, help='AE350 I/O suite payload build result')
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--cable-serial')
            op.add_argument('--bootrom-install', type=Path)
            op.add_argument('--poll-interval', type=float, default=0.25,
                            help='seconds between completion polls; every poll halts the CPU')
            op.add_argument('--timeout', type=int, default=60,
                            help='wall-clock budget until the suite completion word (1..3600 s)')
        if name == 'audio-suite':
            op.add_argument('--readback', type=Path, help='Read completed results from a prior operation without programming or UART upload')
            op.add_argument('--sd-stress', action='store_true', help='Require file CRC evidence from an AE350_SD_STRESS payload')
            op.add_argument('--qualify-routes', action='store_true', help='judge the gated DMA routing diagnostic payload')
            op.add_argument('--payload', required=True, help='AE350 audio suite payload result')
            op.add_argument('--cpu-jtag-location', required=True,
                            help='Windows location or serial:<FTDI interface serial> on Linux')
            op.add_argument('--soak-seconds', type=int, default=5,
                            help='minimum playback duration required by the result contract')
            op.add_argument('--timeout', type=int, default=120,
                            help='UART completion deadline, including warmup (1..4000 s)')
            op.add_argument('--capture-device', help='explicit host line input; hw:0,0 on Linux')
            op.add_argument('--video-capture-device', help='also verify HDMI panels on this V4L2 video node')
        if name == 'video-suite':
            op.add_argument('--capture-device', required=True, help='Linux V4L2 video node, for example /dev/video0')
            op.add_argument('--soak-seconds', type=int, default=10, help='test-card observation duration (1..3600 s)')
            op.add_argument('--payload', help='optional RGB565/TTY diagnostic payload build result')
            op.add_argument('--cpu-jtag-location', help='required to judge a loaded video payload after capture')
            op.add_argument('--pattern', choices=('panels', 'console'), default='panels')
            op.add_argument('--expected-frame', type=Path, help='console: renderer-generated raw 640x480 RGB565 frame')
        if name == 'ddr-suite':
            op.add_argument('--cable-serial')
            op.add_argument('--bootrom-install', type=Path)
            op.add_argument('--payload', help='AE350 payload build result; explicit payload build result required')
            op.add_argument('--cpu-jtag-location', required=True)
            op.add_argument('--seed', type=int, default=0x12345678)
            op.add_argument('--region-kb', type=int, default=1024)
            op.add_argument('--flags', type=lambda x: int(x, 0), default=0,
                            help='payload flag bits: 1=capacity/alias test, 2=traversal')
            op.add_argument('--poll-interval', type=float, default=0.15,
                            help='seconds between status polls; every poll pauses the CPU')
            op.add_argument('--stress-seconds', type=int, default=0,
                            help='stress duration handed to the payload (0 = payload default)')
            op.add_argument('--traversal-mb', type=int, default=0,
                            help='traversal window in MiB (0 = the configured DDR window, excluding the live payload)')
            op.add_argument('--timeout', type=int, default=600,
                            help='Overall wall-clock budget for the payload (1..3600 s)')
        op.add_argument('--dry-run',action='store_true',help='Validate selected artifacts and show intent; no hardware access')
        if name=='linux':
            op.add_argument('--console-command', action='append', default=[], help='AE350: execute a shell command on the already running Linux UART console, without rebooting')
            op.add_argument('--dtb',type=Path,help='AE350 flattened device tree')
            op.add_argument('--os-image',type=Path,required=True,help='20K: matching OpenSBI/U-Boot OSB1 image. AE350: OpenSBI fw_jump.bin (BIOS loads Image and DTB) or OpenSBI+U-Boot fw_payload.bin (U-Boot loads them); --sd-install needs fw_payload.bin')
            op.add_argument('--kernel',type=Path,required=True,help='Uncompressed RV32 Linux Image with embedded /init')
            op.add_argument('--initrd',type=Path,help='External initrd: 20K BusyBox initrd.cpio.gz (verifies the shell); AE350 router rootfs.squashfs')
            op.add_argument('--host-ip',default='169.254.25.153')
            op.add_argument('--board-ip',help='AE350 BIOS address; default .20 (or .21) of the subnet --host-ip has on its NIC')
            op.add_argument('--tftp-python',default=sys.executable,help='Firewall-allowed Python to run the existing read-only TFTP server')
            op.add_argument('--timeout',type=int,default=180)
            op.add_argument('--devices',action='store_true',help='Also verify native Linux device drivers. 20K: SD/Flash reads and UDP echo. AE350: USB disk reads plus a saved/rewritten/restored 256 KiB tail')
            op.add_argument('--usb-readonly',action='store_true',help='AE350: read USB disk first MiB twice and collect driver/IRQ evidence; no media writes')
            op.add_argument('--sd-install',action='store_true',help='AE350: replace Image/fw_payload.bin/mega138k_ae350.dtb in the SD root, then `boot sd`: the BIOS starts fw_payload.bin and U-Boot loads Image and the DTB')
            op.add_argument('--sd-boot',action='store_true',help='AE350: transfer nothing, BIOS `boot sd`: BOOT:/boot.bin (--os-image) starts and U-Boot boots the active A/B slot; the loaded boot.bin, kernel.img and DTB must match --os-image/--kernel/--dtb')
            op.add_argument('--uboot-load',choices=('sd','net'),default='sd',help='AE350 with fw_payload.bin: U-Boot loads Image and the DTB from the SD card (`run sdboot`) or over TFTP from --host-ip')
            op.add_argument('--uboot-command',action='append',default=[],metavar='COMMAND',help='AE350 with fw_payload.bin: stop autoboot and run this U-Boot command before loading; repeatable, output kept in the receipt')
            graphics = op.add_mutually_exclusive_group()
            graphics.add_argument('--desktop-test', action='store_true', help='AE350: verify Tiny Core, desktop extension, JWM and terminal PTY')
            graphics.add_argument('--x11-test',action='store_true',help='AE350: boot graphical BusyBox/Xfbdev rootfs and run automated X11 + OpenGL SW/HW verification')
            graphics.add_argument('--router-test', action='store_true', help='AE350: boot the router rootfs (build busybox --router) and check the Junos-style cli, iproute2 and the PFE state')
            op.add_argument('--watchdog-test', choices=('alive', 'reboot', 'expire'), help='AE350 with --router-test: the sysctl driver probed and the cli shows the last reset; then alive: watchdog active and its daemon running, no reset for 150 s; reboot: `request system reboot` resets the board within 20 s; expire: killing the watchdog daemon resets the board after its 30 s timeout. After a reset the ROM POST must be good; with --cpu-jtag-location the reset cause and a non-zero calib_cycles are checked too')
            op.add_argument('--cpu-jtag-location', default=None, help='AE350 with --watchdog-test reboot/expire: CPU JTAG cable that reads RESET_CAUSE and calib_cycles after the reset')
        if name == 'build' and 'gateware' in (getattr(op, 'choices', {}) or {}):
            pass
        if name in ('run','update','verify'):
            op.add_argument('--image',type=Path,help='Compatible app.img override; default selected build image')
        if name=='update':
            op.add_argument('--cable-serial', help='AE350 FPGA FT2232 serial for bounded Flash update')
            op.add_argument('--bootrom-install', type=Path, help='AE350 successful matching bootrom installation result.json')
            op.add_argument('--method',choices=('auto','programmer'),default='programmer',
                            help='20K: auto uses DDR SPI, programmer uses direct op8/op31. AE350: programmer writes bounded configuration blocks with readback after a verified bootrom install')
        if name=='verify':
            op.add_argument('--desktop-test', action='store_true', help='AE350 autoboot: verify the Tiny Core graphical session')
            op.add_argument('--router-test', action='store_true', help='AE350 autoboot: the SD card holds the router (BOOT:/boot.bin and A/B slots); check its cli')
            op.add_argument('--reload-from-flash', action='store_true', help='AE350 autoboot: reload persistent FPGA configuration instead of loading SRAM')
            op.add_argument('--suite',choices=('firmware','boot','loader','flash','spi','cold','autoboot'),default='firmware')
            op.add_argument('--cable-serial',help='AE350 autoboot: FPGA FT2232 serial for SRAM programming')
            op.add_argument('--sd-install-result',type=Path,help='AE350 autoboot: board linux --sd-install receipt the loaded SD files must match')
            op.add_argument('--soak-seconds',type=int,default=0)
            op.add_argument('--timeout',type=int,default=300,help='External cold-boot observation timeout')
            op.add_argument('--mic',action='store_true',help='Firmware suite: test connected microphones')
    sub.add_parser('doctor',help='Check host dependencies and configured toolchain; no board access')
    sub.add_parser('guide',help='Print the task guide and location of specialized operations')
    return p


def main(argv=None):
    p=parser()
    argv=sys.argv[1:] if argv is None else argv
    if not argv:
        p.print_help();return
    args=p.parse_args(argv)
    if getattr(args, 'sudo', False):
        import os
        os.environ['MINI_SUDO'] = '1'
    if args.command=='board':
        if getattr(args, 'cpu_jtag_location', None) is not None and args.machine != 'mega138k_ae350':
            p.error('--cpu-jtag-location requires --machine mega138k_ae350')
        if args.operation=='status' and not 0<args.seconds<=30:p.error('--seconds must be in (0,30]')
        if args.operation=='verify':
            if not 0<=args.soak_seconds<=300:p.error('--soak-seconds must be in 0..300')
            if not 1<=args.timeout<=3600:p.error('--timeout must be in 1..3600')
            if args.image and args.suite in ('boot','spi','cold'):p.error('--image is supported by firmware/flash verification only')
            if args.mic and args.suite!='firmware':p.error('--mic requires --suite firmware')
        from scripts.modular.machines import operation as machine_operation
        perform = machine_operation(args.machine, args.operation)
        try:perform(args)
        except (ValueError,RuntimeError,OSError,KeyError,TimeoutError,subprocess.SubprocessError) as error:
            p.exit(1,str(error)+'\n')
    elif args.command=='doctor':
        from scripts.tools.doctor import main as doctor_main
        doctor_main()
    elif args.command=='guide':
        print((Path(__file__).parent/'README.md').read_text(encoding='utf-8'))
    else:
        from scripts.modular.cli import perform
        code=perform(args,p)
        if code:raise SystemExit(code)



if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8',errors='replace')
    main()
