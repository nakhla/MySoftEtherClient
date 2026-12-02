import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock
from backend import Client, Profile, VPNError
from system import System
import privileged as h

SETTINGS=dict(CLIENT_DIR='/opt/vpnclient',network_enabled=True)

class SystemTests(unittest.TestCase):
    def test_disabled_has_no_escalation(self):
        c=Mock(); s=System({}); s.privileged=Mock()
        self.assertFalse(s.connect(c,'Work')); c.connect.assert_called_once_with('Work'); s.privileged.assert_not_called()


    def client(self):
        c=Mock();c.get.return_value=Profile('Work','203.0.113.9','443','hub','user','vpn')
        c.profiles.return_value=[['Work','Connected']]
        return c
    def runner(self,gw='192.168.1.1',dev='eth0'):
        rows=[dict(dst='default',gateway=gw,dev=dev)] if gw else []
        return Mock(return_value=subprocess.CompletedProcess([],0,json.dumps(rows),''))
    def profile_client(self,nic='VPN',host='203.0.113.9'):
        c=Mock();c.get.return_value=Profile('P',host,'443','hub','user',nic);c.profiles.return_value=[['P','Connected']];return c
    @patch('system.time.sleep')
    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_connect_waits_for_session(self,_,__):
        c=self.client();s=System(SETTINGS,runner=self.runner());s.privileged=Mock()
        self.assertTrue(s.connect(c,'Work'))
        s.privileged.assert_called_once_with('network-up','vpn_vpn','203.0.113.9','192.168.1.1')
    @patch('system.time.sleep')
    def test_every_profile_is_routed_with_its_own_server_and_adapter(self,_):
        # Regression: routes were only set for the profile named in vpn_config; 2nd/3rd profiles connected unrouted.
        s=System(SETTINGS,runner=self.runner());s.privileged=Mock()
        for name,nic,host in (('Work','VPN','203.0.113.9'),('Second','VPN2','198.51.100.7'),('Third','vpn','192.0.2.55')):
            c=self.profile_client(nic,host);c.profiles.return_value=[[name,'Connected']]
            with patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',(host,443))]):
                self.assertTrue(s.automates(name));self.assertTrue(s.connect(c,name))
        self.assertEqual([x.args for x in s.privileged.call_args_list],[
            ('network-up','vpn_vpn','203.0.113.9','192.168.1.1'),
            ('network-up','vpn_vpn2','198.51.100.7','192.168.1.1'),
            ('network-up','vpn_vpn','192.0.2.55','192.168.1.1')])
    def test_gateway_follows_current_route_not_stale_config(self):
        self.assertEqual(System(SETTINGS,runner=self.runner('10.0.0.1','wlan0')).local_gateway(),'10.0.0.1')
        # vpn_* defaults are ignored; no physical default -> configured fallback
        with self.assertRaises(VPNError):System(SETTINGS,runner=self.runner('10.9.9.9','vpn_vpn')).local_gateway()
        with self.assertRaises(VPNError):System({},runner=self.runner(None)).local_gateway()
        # no physical default left (default already replaced): use the pinned route to this server
        pin=Mock(return_value=subprocess.CompletedProcess([],0,json.dumps([dict(dst='default',gateway='10.0.0.9',dev='vpn_vpn'),dict(dst='203.0.113.9',gateway='192.168.1.1',dev='eth0')]),''))
        self.assertEqual(System(SETTINGS,runner=pin).local_gateway('203.0.113.9'),'192.168.1.1')
    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443)),(2,1,6,'',('203.0.113.10',443))])
    def test_multi_address_server_before_mutation(self,_):
        c=self.client()
        with self.assertRaises(VPNError):System(SETTINGS,runner=self.runner()).connect(c,'Work')
        c.connect.assert_not_called()
    def test_automation_off_is_plain_connect_for_any_profile(self):
        c=Mock();s=System(dict(SETTINGS,network_enabled=False));s.privileged=Mock()
        self.assertFalse(s.connect(c,'Other'));c.connect.assert_called_once_with('Other');s.privileged.assert_not_called()
    @patch('system.time.sleep')
    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_apply_routes_on_existing_session(self,_,__):
        c=self.client();s=System(SETTINGS,runner=self.runner());s.privileged=Mock()
        self.assertTrue(s.apply_routes(c,'Work'));c.connect.assert_not_called()
        s.privileged.assert_called_once_with('network-up','vpn_vpn','203.0.113.9','192.168.1.1')
        with self.assertRaises(VPNError):System(dict(SETTINGS,network_enabled=False)).apply_routes(c,'Work')


    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_failed_network_keeps_session_for_retry(self,_):
        c=self.client();s=System(SETTINGS);s.privileged=Mock(side_effect=VPNError('denied'))
        with self.assertRaisesRegex(VPNError,'(?s)denied.*left connected'):s.connect(c,'Work')
        c.disconnect.assert_not_called()

    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_adapter_name_case_is_ignored(self,_):
        # SoftEther's default adapter is "VPN"; its Linux device is vpn_vpn.
        c=self.client();c.get.return_value=Profile('Work','203.0.113.9','443','hub','user','VPN')
        s=System(SETTINGS,runner=self.runner());s.privileged=Mock();self.assertTrue(s.connect(c,'Work'))
        s.privileged.assert_called_once_with('network-up','vpn_vpn','203.0.113.9','192.168.1.1')
    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_restore_uses_profile_values_so_leftovers_are_cleaned(self,_):
        s=System(SETTINGS,runner=self.runner());s.privileged=Mock();s.restore(self.client(),'Work')
        s.privileged.assert_called_once_with('network-down','vpn_vpn','203.0.113.9','192.168.1.1')
        s=System(SETTINGS);s.privileged=Mock();s.restore();s.privileged.assert_called_once_with('network-down')
    def test_network_dirty_detects_vpn_default_or_pin(self):
        rows=lambda *r:Mock(return_value=subprocess.CompletedProcess([],0,json.dumps(list(r)),''))
        eth=dict(dst='default',gateway='192.168.1.1',dev='eth0')
        c=self.client()
        self.assertFalse(System(SETTINGS,runner=rows(eth)).network_dirty(c,'Work'))
        self.assertTrue(System(SETTINGS,runner=rows(dict(dst='default',gateway='10.0.0.1',dev='vpn_vpn'))).network_dirty(c,'Work'))
        self.assertTrue(System(SETTINGS,runner=rows(eth,dict(dst='203.0.113.9',gateway='192.168.1.1',dev='eth0'))).network_dirty(c,'Work'))
        self.assertFalse(System({},runner=rows(dict(dst='default',dev='vpn_vpn'))).network_dirty(c,'Work'))  # automation off
    @patch('system.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.9',443))])
    def test_offline_never_runs_dhcp(self,_):
        c=self.client();c.profiles.return_value=[['Work','Offline']];s=System(SETTINGS);s.privileged=Mock()
        with self.assertRaises(VPNError):s.connect(c,'Work')
        s.privileged.assert_not_called()
    @patch('system.shutil.which',return_value='/usr/bin/pkexec')
    def test_privilege_argv_no_shell(self,_):
        run=Mock(return_value=subprocess.CompletedProcess([],0,'done',''))
        s=System(runner=run);self.assertEqual(s.privileged('network-down'),'done')
        args,kwargs=run.call_args
        self.assertEqual(args[0][:3],['/usr/bin/pkexec','/usr/bin/python3','-I'])
        self.assertNotIn('shell',kwargs)
    @patch('system.shutil.which',return_value=None)
    def test_missing_polkit_no_sudo_fallback(self,_):
        with self.assertRaisesRegex(VPNError,'pkexec'):System().privileged('network-down')
    def test_untrusted_service_binary_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'vpnclient';p.touch()
            with self.assertRaises(h.Failure):h.trusted_binary(str(p))
    def test_default_snapshot(self):
        row=dict(gateway='192.168.1.1',dev='eth0',metric=100,protocol='dhcp',flags=[])
        with patch.object(h,'command',return_value=Mock(stdout=json.dumps([row]))):
            _,a=h.defaults('/sbin/ip')
        self.assertEqual(a,['default','via','192.168.1.1','dev','eth0','metric','100','proto','dhcp'])
    def test_multiple_defaults_rejected(self):
        with patch.object(h,'command',return_value=Mock(stdout='[{},{}]')):
            with self.assertRaises(h.Failure):h.defaults('/sbin/ip')
    def test_restore_retains_journal_if_failed(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json';h.save(p,dict(default=['default','via','192.168.1.1','dev','eth0'],iface='vpn_vpn',server='203.0.113.9',gateway='192.168.1.1',local_dev='eth0',pid='/run/x.pid',lease='/run/x.lease',host_added=True))
            def cmd(a,*args,**kw):
                if '-r' in a:raise h.Failure('DHCP release failed')
                return Mock(stdout='[]')
            with patch.object(h,'command',side_effect=cmd):
                with self.assertRaisesRegex(h.Failure,'recovery incomplete'):h.restore(p,'ip','dhclient')
            self.assertTrue(p.exists())
    def test_restore_success_clears_journal(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json';h.save(p,dict(default=['default','via','192.168.1.1','dev','eth0'],iface='vpn_vpn',server='203.0.113.9',gateway='192.168.1.1',local_dev='eth0',pid='/run/x.pid',lease='/run/x.lease',host_added=True))
            def rt(a,*x,**k):
                return Mock(stdout=json.dumps([dict(gateway='192.168.1.1',dev='eth0')] if a[-1]=='default' else []))
            with patch.object(h,'command',side_effect=rt) as cmd:
                h.restore(p,'ip','dhclient')
                self.assertIn('replace',cmd.call_args_list[0].args[0])
            self.assertFalse(p.exists())


    def test_legacy_vpn_config_keys_are_dropped(self):
        from system import migrate
        s,_=migrate({'system':dict(CLIENT_DIR='/x',ACCOUNT_NAME='a',NIC_NAME='vpn',VPN_HOST_IPv4='1.2.3.4',LOCAL_GATEWAY='1.1.1.1',network_enabled=True)})
        self.assertEqual(s,dict(CLIENT_DIR='/x',network_enabled=True))
    def test_unbuilt_folder_shows_make_command(self):
        from system import normalize_folder
        with tempfile.TemporaryDirectory() as d:
            (Path(d)/'Makefile').write_text('all:')
            with self.assertRaisesRegex(VPNError,'not the vpnclient/vpncmd programs.*Download and install'):normalize_folder(d)
    def test_nic_delete_refuses_adapter_in_use(self):
        c=Client();c.profiles=Mock(return_value=[['Work','Offline','h:443','hub','VPN']]);c.run=Mock()
        with self.assertRaisesRegex(VPNError,'still uses'):c.nic_delete('vpn')
        c.run.assert_not_called()
        c.profiles.return_value=[];c.nic_delete('VPN');c.run.assert_called_once_with('NicDelete','VPN')
    def test_tools_check_counts_results(self):
        with tempfile.TemporaryDirectory() as d:
            exe=Path(d)/'vpncmd';exe.write_text('#!/bin/sh\necho "Kernel check ... Pass"\necho "TUN/TAP ... Fail"\necho "Memory ... Pass"\n');exe.chmod(0o755)
            self.assertEqual(Client(str(exe)).tools_check()[:2],(2,1))
    def test_prerequisites_report_hints(self):
        rows=System({'CLIENT_DIR':'/nonexistent'}).prerequisites()
        self.assertTrue(any('SoftEther folder' in l and not ok and 'Settings' in h_ for l,ok,h_ in rows))

class InstallerTests(unittest.TestCase):
    def setUp(self):
        import os, tarfile, io, hashlib
        self.d=tempfile.mkdtemp();self.addCleanup(__import__('shutil').rmtree,self.d,True)
        p=patch.dict(os.environ,{'XDG_CACHE_HOME':self.d});p.start();self.addCleanup(p.stop)
    def tar(self,members,top='vpnclient'):
        import tarfile,io
        path=Path(self.d)/'pkg.tar.gz'
        with tarfile.open(path,'w:gz') as t:
            for name,data,kind in members:
                i=tarfile.TarInfo(name);i.mode=0o777
                if kind=='dir':i.type=tarfile.DIRTYPE;t.addfile(i)
                elif kind=='sym':i.type=tarfile.SYMTYPE;i.linkname='/etc/passwd';t.addfile(i)
                else:i.size=len(data);t.addfile(i,io.BytesIO(data))
        return str(path)
    def good(self,extra=(),kind='Client'):
        return self.tar([('vpnclient','','dir'),('vpnclient/Makefile',f'# SoftEther VPN {kind} (Ver 4.41)\nCC=gcc\n'.encode(),'f'),
                         ('vpnclient/hamcore.se2',b'x','f'),('vpnclient/ReadMeFirst_License.txt',b'LICENSE TEXT','f'),*extra])
    def test_prepare_extracts_safely_and_returns_license(self):
        stage,inner,lic=System({}).prepare_client(self.good())
        self.assertEqual(lic,'LICENSE TEXT');self.assertTrue(inner.endswith('/vpnclient'))
        self.assertEqual(__import__('os').stat(inner+'/Makefile').st_mode&0o022,0)  # tarball said 0777: never group/other writable
    def test_prepare_rejects_hostile_archives_and_cleans_up(self):
        for bad in ([('../escape',b'x','f')],[('/abs/path',b'x','f')],[('vpnclient/link',b'','sym')]):
            with self.assertRaisesRegex(VPNError,'Unsafe entry'):System({}).prepare_client(self.good(bad))
        stages=[p for p in (Path(self.d)/'softether-gui').glob('stage-*')]
        self.assertEqual(stages,[])
        self.assertFalse((Path(self.d).parent/'escape').exists())
    def test_prepare_rejects_server_package_and_garbage(self):
        with self.assertRaisesRegex(VPNError,'not the SoftEther VPN CLIENT'):System({}).prepare_client(self.good(kind='Server'))
        junk=Path(self.d)/'junk.tar.gz';junk.write_bytes(b'not a tarball')
        with self.assertRaisesRegex(VPNError,'Cannot read the package'):System({}).prepare_client(str(junk))
    def test_download_checks_sha256_and_deletes_bad_file(self):
        import io,hashlib,system
        payload=b'payload'
        class R(io.BytesIO):
            def __enter__(s):return s
            def __exit__(s,*a):pass
        with patch('system.platform.machine',return_value='x86_64'),patch('system.urllib.request.urlopen',side_effect=lambda *a,**k:R(payload)):
            with self.assertRaisesRegex(VPNError,'SHA-256'):System({}).download_client()
            self.assertEqual(list((Path(self.d)/'softether-gui').glob('*.tar.gz')),[])
            with patch.object(system,'CLIENT_SHA256',hashlib.sha256(payload).hexdigest()):
                self.assertTrue(System({}).download_client().endswith('.tar.gz'))
        with patch('system.platform.machine',return_value='aarch64'):
            with self.assertRaisesRegex(VPNError,'x86-64 only'):System({}).download_client()
    def test_build_reports_missing_tools_and_failures(self):
        with patch('system.shutil.which',return_value=None):
            with self.assertRaisesRegex(VPNError,'build-essential'):System({}).build_client(self.d)
        fail=Mock(return_value=subprocess.CompletedProcess([],2,'','gcc: error: boom'))
        with patch('system.shutil.which',return_value='/usr/bin/x'):
            with self.assertRaisesRegex(VPNError,'boom'):System({},runner=fail).build_client(self.d)
            Path(self.d,'vpnclient').write_text('x');Path(self.d,'vpncmd').write_text('x')
            System({},runner=Mock(return_value=subprocess.CompletedProcess([],0,'','')) ).build_client(self.d)
    def test_install_uses_helper_and_records_folder(self):
        s=System({});s.privileged=Mock(return_value='Installed.\n');self.assertEqual(s.install_client('/stage/vpnclient'),'Installed.')
        s.privileged.assert_called_once_with('install-client','/stage/vpnclient');self.assertEqual(s.settings['CLIENT_DIR'],'/opt/softether-vpnclient/vpnclient')
        s.privileged=Mock(return_value='x');s.repair_client();s.privileged.assert_called_with('fix-client')
        s.uninstall_client();s.privileged.assert_called_with('remove-client')
    def test_client_state(self):
        import system
        root=Path(self.d)/'opt';(root/'vpnclient').mkdir(parents=True)
        with patch.object(system,'INSTALL_DIR',str(root/'vpnclient')),patch.object(system,'INSTALL_ROOT',str(root)):
            self.assertEqual(System({}).client_state(),('missing',[]))
            (root/'vpnclient'/'vpnclient').write_text('x')
            with patch('privileged.trust_problems',return_value=(None,[])),patch('privileged.tree_problems',return_value=[]):
                self.assertEqual(System({}).client_state(),('ok',[]))
            with patch('privileged.trust_problems',return_value=(None,[])),patch('privileged.tree_problems',return_value=['x is writable by group or others']):
                self.assertEqual(System({}).client_state()[0],'unsafe')

if __name__=='__main__':unittest.main()
