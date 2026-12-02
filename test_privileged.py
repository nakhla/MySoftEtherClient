import json
from pathlib import Path as RealPath
import tempfile
import unittest
from unittest.mock import Mock, patch
import privileged as h

SERVER='203.0.113.9'
LEASE='lease {\n  interface "vpn_vpn";\n  fixed-address 10.244.151.163;\n  option dhcp-server-identifier 10.244.254.254;\n}'

class Net:
    """Stateful fake of ip/dhclient so route tables can be verified."""
    def __init__(self, dhcp_route=True, lease=LEASE, stale_addr=False, extra_defaults=(), restore_breaks=False, local_default=True, pins=()):
        self.defaults=([{'dev':'eth0','gateway':'192.168.1.1','flags':[]}] if local_default else [])+list(extra_defaults)
        self.pins=list(pins);self.calls=[];self.dhcp_route=dhcp_route;self.lease=lease
        self.stale_addr=stale_addr;self.restore_breaks=restore_breaks;self.lease_path=None
    def dev(self,a):return a[a.index('dev')+1] if 'dev' in a else None
    def __call__(self,a,**kw):
        self.calls.append(a);out=[]
        if a[0]=='dhclient':
            if '-1' in a:
                if self.lease:self.lease_path.write_text(self.lease)
                if self.dhcp_route:self.defaults.append({'dev':'vpn_vpn','gateway':'10.244.254.254'})
            elif '-r' in a:
                self.defaults=[r for r in self.defaults if r['dev']!='vpn_vpn']
        elif a[:4]==['ip','-j','-4','addr']:
            out=[{'addr_info':[{'local':'10.244.151.163'}]}] if self.stale_addr else []
        elif a[:5]==['ip','-j','-4','route','get']:
            target=a[5]
            # the VPN server and the gateway are always reached on the physical adapter; internet addresses follow the default route
            if target in (SERVER,'192.168.1.1') or not self.defaults:out=[{'dev':'eth0'}]
            else:out=[{'dev':min(self.defaults,key=lambda r:r.get('metric',0))['dev']}]
        elif a[:5]==['ip','-j','-4','route','show'] and a[5]=='exact':
            out=[r for r in self.pins]
        elif a[:5]==['ip','-j','-4','route','show'] and a[5]=='default':
            d=self.dev(a);out=[r for r in self.defaults if d is None or r['dev']==d]
        elif a[:3]==['ip','-4','route']:
            op=a[3]
            if op=='add' and a[4].endswith('/32'):self.pins.append({'gateway':a[6],'dev':a[8]})
            elif op=='add' and a[4]=='default':self.defaults.append({'dev':a[a.index('dev')+1],'gateway':a[a.index('via')+1]})
            elif op=='del' and a[4].endswith('/32'):self.pins=[]
            elif op=='del' and a[4]=='default':
                d=self.dev(a);g=a[a.index('via')+1] if 'via' in a else None
                self.defaults=[r for r in self.defaults if not((d is None or r['dev']==d) and (g is None or r['gateway']==g))]
            elif op=='replace' and a[4]=='default':
                d=a[a.index('dev')+1];g=a[a.index('via')+1]
                self.defaults=[r for r in self.defaults if r['dev']!=d]
                if not (self.restore_breaks and d=='eth0' and len(self.calls)>0 and self.restoring):
                    self.defaults.append({'dev':d,'gateway':g})
        return Mock(stdout=json.dumps(out))
    restoring=False
    killed=None
    def kill(self,iface):
        self.calls.append(['kill-stale-dhclients',iface]);return list(self.killed or [])

class HelperTests(unittest.TestCase):
    def run_net(self, net, ops=('network-up',), probes=None):
        with tempfile.TemporaryDirectory() as d:
            def path(p):
                p=str(p)
                if p=='/run':return RealPath(d)
                if p.startswith('/run/'):return RealPath(d)/p[5:]
                return RealPath(p)
            net.lease_path=path('/run/softether-gui-1000.leases')
            probes=probes or (lambda iface=None,timeout=6,**kw:'219.100.37.244')
            errs=[]
            with patch.object(h,'Path',side_effect=path),patch.object(h.os,'geteuid',return_value=0),patch.object(h,'tool',side_effect=lambda x:x),patch.object(h,'command',side_effect=net),patch.object(h,'probe',side_effect=probes),patch.object(h,'kill_stale_dhclients',side_effect=net.kill),patch.object(h.time,'sleep'),patch.dict(h.os.environ,{'PKEXEC_UID':'1000'}):
                for op in ops:
                    net.restoring = (op=='network-down')
                    try:
                        h.main([op,'1000','vpn_vpn',SERVER,'192.168.1.1'] if op=='network-up' else [op,'1000'])
                        errs.append(None)
                    except h.Failure as e:errs.append(str(e))
            return errs,path('/run/softether-gui-1000.json').exists()

    def test_dhcp_failure_rolls_back(self):
        net=Net();orig=net
        real=net.__call__
        def boom(a,**kw):
            if a[0]=='dhclient' and '-1' in a:raise h.Failure('DHCP failed')
            return real(a,**kw)
        with tempfile.TemporaryDirectory() as d:
            pass
        n2=Net();n2.__class__=type('N',(Net,),{'__call__':lambda self,a,**kw:boom(a,**kw)})
        n2.__dict__.update(net.__dict__)
        n2.__class__.__call__=lambda self,a,**kw:(_ for _ in ()).throw(h.Failure('DHCP failed')) if a[0]=='dhclient' and '-1' in a else Net.__call__(self,a,**kw)
        errs,journal=self.run_net(n2)
        self.assertIn('Original IPv4 route restored',errs[0]);self.assertFalse(journal)

    def test_setup_order_and_disconnect_restore(self):
        net=Net()
        errs,journal=self.run_net(net,('network-up',))
        self.assertEqual(errs,[None]);self.assertTrue(journal)
        c=net.calls
        pin=next(i for i,a in enumerate(c) if a[:4]==['ip','-4','route','add'])
        dhcp=next(i for i,a in enumerate(c) if a[0]=='dhclient' and '-1' in a)
        delete=next(i for i,a in enumerate(c) if a[:5]==['ip','-4','route','del','default'])
        self.assertLess(pin,dhcp);self.assertLess(dhcp,delete)
        self.assertEqual(net.defaults,[{'dev':'vpn_vpn','gateway':'10.244.254.254'}])

    def test_connect_then_restore_verified(self):
        net=Net()
        errs,journal=self.run_net(net,('network-up','network-down'))
        self.assertEqual(errs,[None,None]);self.assertFalse(journal)
        self.assertEqual(net.defaults,[{'dev':'eth0','gateway':'192.168.1.1'}]);self.assertEqual(net.pins,[])

    def test_stale_lease_released_and_flushed_before_dhclient(self):
        net=Net(stale_addr=True)
        errs,_=self.run_net(net);self.assertEqual(errs,[None])
        c=net.calls
        rel=next(i for i,a in enumerate(c) if a[0]=='dhclient' and '-r' in a)
        fl=next(i for i,a in enumerate(c) if a[:4]==['ip','-4','addr','flush'])
        d=next(i for i,a in enumerate(c) if a[0]=='dhclient' and '-1' in a)
        self.assertLess(rel,d);self.assertLess(fl,d)

    def test_fallback_default_route_from_dhcp_server(self):
        net=Net(dhcp_route=False)
        errs,_=self.run_net(net);self.assertEqual(errs,[None])
        self.assertIn(['ip','-4','route','replace','default','via','10.244.254.254','dev','vpn_vpn','metric','50'],net.calls)

    def test_no_gateway_fails_and_rolls_back(self):
        net=Net(dhcp_route=False,lease='')
        errs,journal=self.run_net(net)
        self.assertIn('no VPN gateway',errs[0]);self.assertIn('Original IPv4 route restored',errs[0]);self.assertFalse(journal)
        self.assertFalse(any(a[:5]==['ip','-4','route','replace','default'] and 'vpn_vpn' in a for a in net.calls))

    def test_lease_gateway_prefers_routers(self):
        with tempfile.NamedTemporaryFile('w',suffix='.l',delete=False) as f:
            f.write('lease {\n option routers 10.244.0.1;\n option dhcp-server-identifier 10.244.254.254;\n}')
        self.assertEqual(h.lease_gateway(f.name),'10.244.0.1')

    def test_traffic_probe_failure_rolls_back_and_names_check(self):
        def p(iface=None,timeout=6,**kw):
            if iface:raise OSError('timed out')
            return '1.2.3.4'
        net=Net();errs,journal=self.run_net(net,probes=p)
        self.assertIn('no traffic passes through the VPN adapter',errs[0]);self.assertIn('Original IPv4 route restored',errs[0])
        self.assertFalse(journal);self.assertEqual(net.defaults,[{'dev':'eth0','gateway':'192.168.1.1'}])

    def test_exit_ip_mismatch_is_only_a_note(self):
        # VPN Gate servers often exit from several addresses; the route table and kernel route choice already prove the path.
        net=Net();errs,journal=self.run_net(net,probes=lambda iface=None,timeout=6,**kw:'9.9.9.9' if iface else '156.192.229.17')
        self.assertEqual(errs,[None]);self.assertTrue(journal)
        self.assertEqual(net.defaults,[{'dev':'vpn_vpn','gateway':'10.244.254.254'}])

    def test_route_table_check_failure_named(self):
        net=Net();net.defaults.append({'dev':'wlan9','gateway':'10.9.9.9'})
        net.defaults=[net.defaults[0]]  # reset; simulate local default not removable
        real=Net.__call__
        def nodel(self,a,**kw):
            if a[:5]==['ip','-4','route','del','default'] and 'eth0' in a:return Mock(stdout='[]')
            return real(self,a,**kw)
        with patch.object(Net,'__call__',nodel):
            errs,journal=self.run_net(net)
        self.assertIn('exactly one default route',errs[0])

    def test_leftover_vpn_default_does_not_block(self):
        net=Net(extra_defaults=[{'dev':'vpn_vpn','gateway':'10.244.254.254'}])
        errs,_=self.run_net(net);self.assertEqual(errs,[None])

    def test_other_adapter_extra_default_still_refused(self):
        net=Net(extra_defaults=[{'dev':'wlan9','gateway':'10.9.9.9'}])
        errs,journal=self.run_net(net);self.assertIn('Expected one IPv4 default',errs[0]);self.assertFalse(journal)

    def test_restore_mismatch_not_verified_and_journal_kept(self):
        net=Net(restore_breaks=True)
        errs,journal=self.run_net(net,('network-up','network-down'))
        self.assertIsNone(errs[0]);self.assertIn('Restoration NOT verified',errs[1]);self.assertTrue(journal)

    # ---- regression tests for the 1.2.3 fixes -------------------------------------------------
    def test_missing_local_default_is_rebuilt_from_gateway_not_stranded(self):
        # vpn-connect.sh already removed the physical default: previously the helper flushed the VPN
        # adapter first, then refused, leaving the machine with NO default route.
        net=Net(local_default=False,extra_defaults=[{'dev':'vpn_vpn','gateway':'10.244.254.254'}],pins=[{'gateway':'192.168.1.1','dev':'eth0'}])
        errs,journal=self.run_net(net,('network-up','network-down'))
        self.assertEqual(errs,[None,None]);self.assertFalse(journal)
        self.assertEqual(net.defaults,[{'dev':'eth0','gateway':'192.168.1.1'}]);self.assertEqual(net.pins,[])

    def test_nothing_is_changed_when_no_physical_route_can_be_found(self):
        net=Net(local_default=False,extra_defaults=[{'dev':'vpn_vpn','gateway':'10.244.254.254'}])
        real=Net.__call__
        def vpn_get(self,a,**kw):
            if a[:5]==['ip','-j','-4','route','get']:return Mock(stdout='[{"dev":"vpn_vpn"}]')
            return real(self,a,**kw)
        with patch.object(Net,'__call__',vpn_get):
            errs,journal=self.run_net(net)
        self.assertIn('not directly reachable',errs[0]);self.assertFalse(journal)
        # fail BEFORE any destructive step: no flush, no DHCP, no stale-process kill
        self.assertFalse(any(a[:4]==['ip','-4','addr','flush'] or a[0] in ('dhclient','kill-stale-dhclients') for a in net.calls))
        self.assertEqual(net.defaults,[{'dev':'vpn_vpn','gateway':'10.244.254.254'}])

    def test_identical_leftover_server_pin_is_adopted_and_removed_by_restore(self):
        net=Net(pins=[{'gateway':'192.168.1.1','dev':'eth0'}])
        errs,_=self.run_net(net,('network-up','network-down'))
        self.assertEqual(errs,[None,None]);self.assertEqual(net.pins,[])
        self.assertFalse(any(a[:4]==['ip','-4','route','add'] and a[4].endswith('/32') for a in net.calls))

    def test_different_server_route_still_refused(self):
        net=Net(pins=[{'gateway':'10.0.0.1','dev':'wlan9'}])
        errs,journal=self.run_net(net);self.assertIn('already exists',errs[0]);self.assertFalse(journal)

    def test_leftover_dhclients_stopped_before_flush(self):
        net=Net();net.killed=[111,222]
        errs,_=self.run_net(net);self.assertEqual(errs,[None])
        c=net.calls
        k=next(i for i,a in enumerate(c) if a[0]=='kill-stale-dhclients')
        fl=next(i for i,a in enumerate(c) if a[:4]==['ip','-4','addr','flush'])
        self.assertLess(k,fl)

    def test_probe_falls_through_blocked_targets_and_retries(self):
        seen=[]
        def p(iface=None,timeout=6,host='1.1.1.1',port=80,echo=True):
            seen.append(host)
            if host in ('1.1.1.1','1.0.0.1'):raise OSError('blocked')
            return ''
        with patch.object(h,'probe',side_effect=p),patch.object(h.time,'sleep'):
            self.assertEqual(h.reachable('vpn_vpn'),'')
        self.assertEqual(seen,['1.1.1.1','1.0.0.1','8.8.8.8'])
        n={'x':0}
        def flaky(iface=None,timeout=6,host='1.1.1.1',port=80,echo=True):
            n['x']+=1
            if n['x']<6:raise OSError('lost')
            return '5.6.7.8'
        with patch.object(h,'probe',side_effect=flaky),patch.object(h.time,'sleep'):
            self.assertEqual(h.reachable('vpn_vpn'),'5.6.7.8')

    def test_dhcp_retried_before_giving_up(self):
        net=Net();tries={'n':0}
        real=Net.__call__
        def slow(self,a,**kw):
            if a[0]=='dhclient' and '-1' in a:
                tries['n']+=1
                if tries['n']<3:raise h.Failure('dhclient timed out')
            return real(self,a,**kw)
        with patch.object(Net,'__call__',slow):
            errs,_=self.run_net(net)
        self.assertEqual(errs,[None]);self.assertEqual(tries['n'],3)

    def test_kernel_not_choosing_vpn_adapter_is_named(self):
        net=Net();real=Net.__call__
        def policy(self,a,**kw):
            if a[:6]==['ip','-j','-4','route','get','1.1.1.1']:return Mock(stdout='[{"dev":"eth0"}]')
            return real(self,a,**kw)
        with patch.object(Net,'__call__',policy):
            errs,journal=self.run_net(net)
        self.assertIn('kernel does not send',errs[0]);self.assertFalse(journal)

    def run_down(self,net,args):
        with tempfile.TemporaryDirectory() as d:
            def path(p):
                p=str(p)
                if p=='/run':return RealPath(d)
                if p.startswith('/run/'):return RealPath(d)/p[5:]
                return RealPath(p)
            with patch.object(h,'Path',side_effect=path),patch.object(h.os,'geteuid',return_value=0),patch.object(h,'tool',side_effect=lambda x:x),patch.object(h,'command',side_effect=net),patch.object(h,'kill_stale_dhclients',side_effect=net.kill),patch.object(h.time,'sleep'),patch.dict(h.os.environ,{'PKEXEC_UID':'1000'}):
                import io,contextlib
                out=io.StringIO()
                with contextlib.redirect_stdout(out):
                    h.main(['network-down','1000',*args])
                return out.getvalue()

    def test_reconcile_without_journal_undoes_script_routes(self):
        net=Net(local_default=False,extra_defaults=[{'dev':'vpn_vpn','gateway':'10.244.254.254'}],pins=[{'gateway':'192.168.1.1','dev':'eth0'}])
        msg=self.run_down(net,['vpn_vpn',SERVER,'192.168.1.1'])
        self.assertIn('cleaned up',msg)
        self.assertEqual(net.defaults,[{'dev':'eth0','gateway':'192.168.1.1'}]);self.assertEqual(net.pins,[])
        self.assertIn(['kill-stale-dhclients','vpn_vpn'],net.calls)

    def test_down_without_journal_or_args_is_a_noop(self):
        net=Net();self.assertIn('No pending',self.run_down(net,[]));self.assertEqual(net.calls,[])

    def test_command_does_not_hang_on_daemonizing_child(self):
        # dhclient forks a daemon that inherits stdout; a pipe would keep subprocess.run waiting for EOF.
        import time
        t=time.monotonic()
        r=h.command(['/bin/sh','-c','sleep 3 & echo started'],timeout=10)
        self.assertLess(time.monotonic()-t,2.5);self.assertEqual(r.stdout.strip(),'started')


# ---- installer: the helper copies a folder the desktop user controls, as root ------------------------
import os, shutil as _shutil, stat as _stat
_ORIG_TREE_PROBLEMS = h.tree_problems

class InstallTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.addCleanup(_shutil.rmtree, self.d, True)
        self.root = RealPath(self.d)/'opt'/'softether-vpnclient'; self.root.parent.mkdir()
        self.stage = RealPath(self.d)/'stage'; self.stage.mkdir()
        for p in (patch.object(h,'INSTALL_ROOT',self.root), patch.object(h,'tree_problems',return_value=[]),
                  patch.object(h,'trust_problems',return_value=(None,[]))):
            p.start(); self.addCleanup(p.stop)
    def good(self):
        for n in ('vpnclient','vpncmd'):(self.stage/n).write_bytes(b'\x7fELF....');(self.stage/n).chmod(0o777)
        (self.stage/'hamcore.se2').write_bytes(b'data');(self.stage/'hamcore.se2').chmod(0o777)
        (self.stage/'sub').mkdir();(self.stage/'sub'/'readme.txt').write_text('hi')
    def install(self, uid=None):
        return h.install_client(str(self.stage), os.getuid() if uid is None else uid)
    def leftovers(self):
        return [p.name for p in self.root.parent.iterdir() if p.name != 'softether-vpnclient']

    def test_installs_with_safe_modes(self):
        self.good();self.install();c=self.root/'vpnclient'
        self.assertEqual(_stat.S_IMODE((c/'vpnclient').stat().st_mode),0o755)
        self.assertEqual(_stat.S_IMODE((c/'hamcore.se2').stat().st_mode),0o644)   # tarball ships 0777
        self.assertEqual((c/'sub'/'readme.txt').read_text(),'hi');self.assertEqual(self.leftovers(),[])
    def test_refuses_symlink(self):
        self.good();(self.stage/'evil').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(h.Failure,'symlinks'):
            self.install()
        self.assertFalse(self.root.exists());self.assertEqual(self.leftovers(),[])
    def test_refuses_setuid(self):
        self.good();(self.stage/'sub'/'x').write_text('x');(self.stage/'sub'/'x').chmod(0o4755)
        with self.assertRaisesRegex(h.Failure,'setuid'):
            self.install()
        self.assertFalse(self.root.exists())
    def test_refuses_staging_owned_by_someone_else(self):
        self.good()
        with self.assertRaisesRegex(h.Failure,'not owned by the desktop user'):
            self.install(os.getuid()+1)
        self.assertFalse(self.root.exists())
    def test_refuses_unbuilt_or_incomplete_folder(self):
        self.good();(self.stage/'vpncmd').write_text('#!/bin/sh')
        with self.assertRaisesRegex(h.Failure,'not a compiled program'):
            self.install()
        (self.stage/'vpncmd').write_bytes(b'\x7fELF');(self.stage/'hamcore.se2').unlink()
        with self.assertRaisesRegex(h.Failure,'missing hamcore.se2'):
            self.install()
        self.assertFalse(self.root.exists());self.assertEqual(self.leftovers(),[])
    def test_refuses_to_overwrite_existing_install(self):
        self.good();self.root.mkdir()
        with self.assertRaisesRegex(h.Failure,'already exists'):
            self.install()
    def test_unsafe_location_is_rolled_back(self):
        self.good()
        with patch.object(h,'trust_problems',return_value=(None,['/opt is writable by everyone'])):
            with self.assertRaisesRegex(h.Failure,'not safe for service control'):self.install()
        self.assertFalse(self.root.exists())
    def test_depth_limit(self):
        self.good();p=self.stage
        for i in range(h.MAX_DEPTH+2):p=p/'d';p.mkdir()
        with self.assertRaisesRegex(h.Failure,'nested too deeply'):
            self.install()
    def test_tree_problems_flags_what_a_root_service_must_not_load(self):
        self.good();(self.stage/'hamcore.se2').chmod(0o666);(self.stage/'sub'/'readme.txt').chmod(0o4755)
        msgs=' | '.join(_ORIG_TREE_PROBLEMS(self.stage))
        self.assertIn('writable by group or others',msgs);self.assertIn('setuid',msgs)
        if os.getuid()!=0:self.assertIn('not root',msgs)
    def test_fix_clears_write_and_setuid_bits(self):
        self.good();self.root.mkdir();_shutil.copytree(self.stage,self.root/'vpnclient')
        (self.root/'vpnclient'/'hamcore.se2').chmod(0o4777)
        with patch.object(h.os,'lchown'):h.fix_client()
        self.assertEqual(_stat.S_IMODE((self.root/'vpnclient'/'hamcore.se2').stat().st_mode),0o755)
    def test_remove_refuses_foreign_owned_folder_and_noops_when_missing(self):
        self.assertIn('Nothing to remove',h.remove_client())
        self.root.mkdir()
        if os.getuid()!=0:
            with self.assertRaisesRegex(h.Failure,'not a root-owned folder'):
                h.remove_client()
            self.assertTrue(self.root.exists())

if __name__=='__main__':unittest.main()
