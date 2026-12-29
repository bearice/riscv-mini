"""Host tests of the router's Junos-style cli (firmware/linux/router/cli).

The cli is built for the host and run with CLI_DRY_RUN=1: a commit prints the
iproute2 batch instead of running it, so each test checks the commands one
configuration change produces. CLI_PHYS names the board's ports.
Run inside `nix develop` (host cc).
"""
from pathlib import Path
import os
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / 'firmware/linux/router/cli'


class Cli:
    def __init__(self, binary, confdir):
        self.binary, self.confdir = binary, confdir
        self.env = dict(os.environ, CLI_CONFIG_DIR=str(confdir), CLI_DRY_RUN='1', CLI_PHYS='xe0 xe1 fxp0')

    def session(self, *lines):
        out = subprocess.run([str(self.binary)], input='\n'.join(lines) + '\n', capture_output=True,
                             text=True, env=self.env, timeout=30)
        return out.stdout

    def configure(self, *lines):
        return self.session('configure', *lines, 'exit', 'yes')

    def op(self, *words):
        return subprocess.run([str(self.binary), '-c', *words], capture_output=True, text=True,
                              env=self.env, timeout=30).stdout

    def complete(self, line, mode=''):
        out = subprocess.run([str(self.binary), '--complete', line, mode], capture_output=True, text=True,
                             env=self.env, timeout=30).stdout.splitlines()
        return out[0][len('common=['):-1], [l.split('\t')[0] for l in out[1:]]


def ip_lines(text):
    return [l.split('# ', 1)[-1] for l in text.splitlines() if l.split('# ', 1)[-1].startswith('ip ')]


BASE = (
    'set system host-name r1',
    'set interfaces xe0 unit 0 family inet address 10.1.0.1/24',
    'set interfaces xe0 unit 0 family inet6 address 2001:DB8:1::1/64',
    'set interfaces xe1 vlan-tagging native-vlan-id 1',
    'set interfaces xe1 unit 0 vlan-id 1 family inet address 10.2.0.1/24',
    'set interfaces xe1 unit 20 vlan-id 20 family inet address 10.20.0.1/24',
    'set interfaces xe1 unit 31 vlan-id 31 family inet address 10.2.0.1/24',
    'set interfaces gr0 unit 1 tunnel source 10.1.0.1 destination 10.1.0.2 key 7',
    'set interfaces gr0 unit 1 family inet address 172.31.2.1/30',
    'set interfaces ip0 unit 1 tunnel source 2001:db8:1::1 destination 2001:db8:1::2',
    'set interfaces lo0 unit 5 family inet address 192.0.2.5/32',
    'set routing-options static route 10.99.0.9/20 next-hop 10.1.0.2',
    'set routing-options static route 10.5.0.0/16 discard',
    'set routing-options rib inet6.0 static route 2001:db8:99::/48 next-hop 2001:db8:1::2',
    'set routing-instances red instance-type virtual-router interface xe1.31 interface lo0.5',
    'set routing-instances red routing-options static route 10.50.0.0/24 next-hop 10.2.0.2',
)


class RouterCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls.tmp.name) / 'cli'
        subprocess.run(['cc', '-std=gnu11', '-O1', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-DCLI_NO_CRYPT',
                        '-o', str(cls.binary), *sorted(str(p) for p in SRC.glob('*.c')), '-lm'], check=True)

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cli = Cli(self.binary, Path(self.dir.name) / 'config')

    def tearDown(self):
        self.dir.cleanup()

    def commit_base(self):
        out = self.cli.configure(*BASE, 'commit')
        self.assertIn('commit complete', out)
        return ip_lines(out)

    def test_ssh_and_root_authentication(self):
        key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOZ8 user@host'
        out = self.cli.configure('set system services ssh root-login deny-password',
                                 f'set system root-authentication ssh-ed25519 "{key}"',
                                 'set system root-authentication plain-text-password', 'secret12', 'secret12',
                                 'show system root-authentication', 'commit')
        self.assertIn('root password: set, authorized keys: 1', out)
        # the host key lives next to the configuration (the SD card when it is persistent)
        self.assertIn(f'dropbear -r {self.cli.confdir}/ssh/host_ed25519_key -P /var/run/dropbear.pid -p 22 -s', out)
        self.assertRegex(out, r'encrypted-password "\$6\$[./0-9A-Za-z]{16}\$')  # only the crypt string is kept
        self.assertNotIn('plain-text-password;', out)
        out = self.cli.configure('set system services ssh port 2222', 'commit')
        self.assertIn('stop dropbear', out)
        self.assertIn('-p 2222 -s', out)
        self.assertNotIn('root password', out)  # unchanged authentication is not rewritten
        out = self.cli.configure('set system root-authentication plain-text-password', 'secret12', 'other123')
        self.assertIn('error: passwords do not match', out)
        out = self.cli.configure('set system root-authentication ssh-rsa "ssh-ed25519 AAAA x"', 'commit check')
        self.assertIn('the key must start with "ssh-rsa "', out)
        out = self.cli.configure('delete system services', 'commit')
        self.assertIn('stop dropbear', out)
        self.assertNotIn('dropbear -r', out)

    def test_ntp(self):
        out = self.cli.configure('set system ntp', 'commit')
        self.assertIn('ntp: no servers configured; waiting for DHCP', out)
        out = self.cli.configure('set system ntp server 192.168.1.1 server pool.ntp.org', 'commit')
        self.assertIn('ntpd -p 192.168.1.1 pool.ntp.org', out)
        self.assertNotIn('ntpd -p', self.cli.configure('set system host-name r2', 'commit'))  # unrelated change
        out = self.cli.configure('set system ntp server "bad name"', 'commit check')
        self.assertIn('not an address or host name', out)
        out = self.cli.configure('delete system ntp', 'commit')
        self.assertIn('stop ntpd', out)
        self.assertIn('not configured', self.cli.op('show', 'ntp', 'status'))

    def test_rollback_files_survive_rotation(self):
        self.commit_base()
        for name in ('r2', 'r3'):
            self.cli.configure(f'set system host-name {name}', 'commit')
        conf = self.cli.confdir
        self.assertIn('host-name r3;', (conf / 'router.conf').read_text())
        self.assertIn('host-name r2;', (conf / 'rollback/1.conf').read_text())
        self.assertIn('host-name r1;', (conf / 'rollback/2.conf').read_text())
        self.assertFalse(list(conf.glob('*.tmp')))

    def test_concurrent_sessions(self):
        self.commit_base()
        a = subprocess.Popen([str(self.cli.binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, env=self.cli.env)
        a.stdin.write('configure\nset system host-name from-a\n')
        a.stdin.flush()
        time.sleep(0.5)  # session A has its candidate before B commits
        self.assertIn('commit complete', self.cli.configure('set system host-name from-b', 'commit'))
        out, _ = a.communicate('commit\nrollback 0\nshow system host-name\nexit\nshow configuration system\n',
                               timeout=30)
        self.assertIn('error: configuration database modified', out)
        self.assertIn('host-name from-b;', out)  # rollback 0 picks up the other session's commit

    def test_initial_commit(self):
        ip = self.commit_base()
        table = [l for l in ip if l.startswith('ip link add red type vrf table ')][0].split()[-1]
        for want in (
            'ip link add gr0.1 type gre local 10.1.0.1 remote 10.1.0.2 ttl 64 key 7',
            'ip link add ip0.1 type ip6tnl mode any local 2001:db8:1::1 remote 2001:db8:1::2 ttl 64 encaplimit none',
            'ip link add link xe1 name xe1.20 type vlan id 20',
            'ip link set dev xe1.31 master red',
            'ip addr replace 2001:db8:1::1/64 dev xe0',
            'ip addr replace 10.2.0.1/24 dev xe1',  # native VLAN unit: the port itself
            'ip addr replace 192.0.2.5/32 dev red',  # instance loopback: the VRF device
            'ip route replace 10.99.0.0/20 table 254 proto static via 10.1.0.2',
            'ip route replace blackhole 10.5.0.0/16 table 254 proto static',
            f'ip route replace 10.50.0.0/24 table {table} proto static via 10.2.0.2',
        ):
            self.assertIn(want, ip)
        self.assertNotIn('ip link add link xe1 name xe1.0 type vlan id 1', ip)
        # creation precedes use: the VRF, then links, then addresses, then routes
        self.assertLess(ip.index(f'ip link add red type vrf table {table}'), ip.index('ip link set dev xe1.31 master red'))
        self.assertLess(ip.index('ip addr replace 10.2.0.1/24 dev xe1.31'),
                        ip.index(f'ip route replace 10.50.0.0/24 table {table} proto static via 10.2.0.2'))

    def test_incremental_commit(self):
        self.commit_base()
        ip = ip_lines(self.cli.configure(
            'set interfaces gr0 unit 1 tunnel key 9',
            'delete interfaces xe1 unit 20',
            'delete routing-options static route 10.99.0.0/20 next-hop',
            'set routing-options static route 10.99.0.0/20 next-hop 10.1.0.3',
            'set routing-options static route 10.98.0.0/16 next-hop 10.1.0.2',
            'set interfaces xe0 mtu 9014',
            'commit'))
        self.assertIn('ip link del gr0.1', ip)
        self.assertIn('ip link add gr0.1 type gre local 10.1.0.1 remote 10.1.0.2 ttl 64 key 9', ip)
        self.assertIn('ip addr replace 172.31.2.1/30 dev gr0.1', ip)  # the new tunnel gets its address back
        self.assertIn('ip link del xe1.20', ip)
        self.assertNotIn('ip addr del 10.20.0.1/24 dev xe1.20', ip)  # goes away with its device
        self.assertIn('ip route replace 10.99.0.0/20 table 254 proto static via 10.1.0.3', ip)
        self.assertFalse([l for l in ip if l.startswith('ip route del 10.99.0.0/20')])  # replaced in place
        self.assertIn('ip route replace 10.98.0.0/16 table 254 proto static via 10.1.0.2', ip)
        self.assertIn('ip link set dev xe0 mtu 9000', ip)  # media MTU minus the Ethernet header
        self.assertNotIn('ip link add link xe1 name xe1.31 type vlan id 31', ip)  # untouched units stay

    def test_multiple_next_hops_rejected(self):
        # no ECMP: the hardware forwards to one next hop per route
        self.commit_base()
        for prefix, hops in (('static route 10.9.0.0/16', [f'10.1.0.{i}' for i in range(2, 41)]),
                             ('rib inet6.0 static route 2001:db8:9::/48', ['2001:db8:1::2', '2001:db8:1::3'])):
            lines = [f'set routing-options {prefix} next-hop {h}' for h in hops]
            out = self.cli.configure(*lines, 'commit')
            self.assertIn(f'{len(hops)} next hops configured, only one is supported', out)
            self.assertNotIn('commit complete', out)
            self.assertEqual(ip_lines(out), [])
        out = self.cli.configure(lines[0], 'commit')
        self.assertIn('commit complete', out)

    def test_tunnel_interface_disable(self):
        self.commit_base()
        ip = ip_lines(self.cli.configure('set interfaces gr0 disable', 'commit'))
        self.assertIn('ip link set dev gr0.1 down', ip)
        ip = ip_lines(self.cli.configure('delete interfaces gr0 disable', 'commit'))
        self.assertIn('ip link set dev gr0.1 up', ip)

    def test_unsaved_commit_fails(self):
        self.commit_base()
        tmp = self.cli.confdir / 'router.conf.tmp'
        tmp.mkdir()  # the configuration cannot be written
        out = self.cli.configure('set system host-name r9', 'commit')
        self.assertIn('error: commit failed: the configuration cannot be saved; nothing was changed', out)
        self.assertNotIn('commit complete', out)
        self.assertNotIn('hostname r9', out)  # nothing applied
        self.assertIn('host-name r1;', (self.cli.confdir / 'router.conf').read_text())
        tmp.rmdir()
        out = self.cli.configure('set system host-name r9', 'commit')
        self.assertIn('commit complete', out)
        self.assertIn('host-name r9;', (self.cli.confdir / 'router.conf').read_text())
        self.assertFalse(list(self.cli.confdir.glob('*.tmp')))

    def test_management_port_dhcp_handoff(self):
        out = self.cli.configure('set interfaces fxp0 unit 0 family inet address 192.168.1.20/24', 'commit')
        self.assertIn('stop udhcpc on fxp0', out)
        self.assertLess(out.index('stop udhcpc on fxp0'), out.index('ip addr replace 192.168.1.20/24 dev fxp0'))
        out = self.cli.configure('set interfaces fxp0 description mgmt', 'commit')
        self.assertNotIn('udhcpc', out)  # fxp0 stays configured
        out = self.cli.configure('delete interfaces fxp0', 'commit')
        self.assertIn('start udhcpc on fxp0', out)
        self.assertLess(out.index('ip addr del 192.168.1.20/24 dev fxp0'), out.index('start udhcpc on fxp0'))

    def test_delete_instance(self):
        self.commit_base()
        ip = ip_lines(self.cli.configure('delete routing-instances red', 'delete interfaces lo0', 'commit'))
        self.assertIn('ip link set dev xe1.31 nomaster', ip)
        self.assertIn('ip link del red', ip)
        self.assertLess(ip.index('ip link set dev xe1.31 nomaster'), ip.index('ip link del red'))
        self.assertIn('ip addr replace 10.2.0.1/24 dev xe1.31', ip)  # re-added after leaving the VRF

    def test_rollback_and_compare(self):
        self.commit_base()
        self.cli.configure('set interfaces xe0 description "uplink port"', 'commit')
        out = self.cli.configure('rollback 1', 'show | compare')
        self.assertIn('[edit interfaces xe0]\n-   description "uplink port";', out)
        ip = ip_lines(self.cli.configure('rollback 1', 'commit'))
        self.assertIn('ip link set dev xe0 alias ""', ip)
        self.assertIn('0   ', self.cli.op('show', 'system', 'commit'))

    def test_saved_configuration_round_trip(self):
        self.commit_base()
        saved = (Path(self.dir.name) / 'config/router.conf').read_text()
        self.assertIn('interfaces {\n    gr0 {', saved)
        sets = self.cli.op('show', 'configuration', '|', 'display', 'set')
        set_file = Path(self.dir.name) / 'c.set'
        set_file.write_text(sets)
        out = self.cli.configure(f'load override {set_file}', 'show | compare')
        self.assertIn('load complete', out)
        diff = [l for l in out.split('load complete', 1)[1].splitlines() if l[:1] in '+-' and l]
        self.assertEqual(diff, [])  # identical configuration
        out = self.cli.configure(f'load override {Path(self.dir.name) / "config/router.conf"}', 'commit')
        self.assertEqual(ip_lines(out), [])

    def test_commit_check_errors(self):
        for lines, error in (
            (('set interfaces xe0 unit 5 family inet address 10.0.0.1/24',), 'only unit 0 is valid'),
            (('set interfaces xe0 vlan-tagging', 'set interfaces xe0 unit 5 vlan-id 9',
              'set interfaces xe0 unit 6 vlan-id 9'), 'the same vlan-id 9'),
            (('set routing-options static route 10.0.0.0/8 next-hop 10.1.0.2 discard',), 'exactly one of'),
            (('set routing-instances blue interface xe1.7',), 'not configured'),
            (('set interfaces xe9 unit 0',), 'no such interface'),
            (('set interfaces gr0 unit 1 family inet address 10.0.0.1/30',), 'tunnel source and destination'),
            (('set routing-options rib inet6.0 static route 10.0.0.0/8 next-hop 10.1.0.2',), 'IPv4 routes belong in'),
        ):
            out = self.cli.configure(*lines, 'commit check')
            self.assertIn(error, out, lines)
            self.assertIn('configuration check-out failed', out)

    def test_syntax(self):
        out = self.cli.configure('set interfaces xe0 unit 0 family inet address 10.1.0.300/24',
                                 'set int xe0 unit 0 fam inet6 add 2001:db8::1/64',
                                 'edit interfaces xe0 unit 0', 'show', 'up 2', 'show')
        self.assertIn('invalid IPv4 address/prefix-length', out)
        self.assertIn('[edit interfaces xe0 unit 0]', out)
        self.assertIn('address 2001:db8::1/64;', out)

    def test_completion(self):
        self.assertEqual(self.cli.complete('sh')[0], 'ow ')
        common, cands = self.cli.complete('show route ')
        self.assertIn('summary', cands)
        self.assertIn('forwarding-table', cands)
        common, cands = self.cli.complete('set int', 'config')
        self.assertEqual(common, 'erfaces ')
        common, cands = self.cli.complete('set routing-instances r instance-type ', 'config')
        self.assertEqual(cands[:2], ['virtual-router', 'vrf'])
        common, cands = self.cli.complete('set interfaces xe1 unit 20 vlan-id 20 fa', 'config')
        self.assertEqual(common, 'mily ')


if __name__ == '__main__':
    unittest.main()
