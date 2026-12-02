import os, stat, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from backend import VPNError
from system import System, normalize_folder, migrate
import privileged as h

def make(root):
    d = Path(root)/'opt'/'softether-vpnclient'/'vpnclient'
    d.mkdir(parents=True)
    for n in ('vpnclient','vpncmd'):
        (d/n).write_text('x'); (d/n).chmod(0o755)
    return d

class FakeStat:
    def __init__(s, uid=0, gid=0, mode=0o755): s.st_uid, s.st_gid, s.st_mode = uid, gid, mode

class LayoutTests(unittest.TestCase):
    def test_outer_folder_is_corrected_to_inner(self):
        with tempfile.TemporaryDirectory() as t:
            inner = make(t)
            self.assertEqual(normalize_folder(inner.parent), inner.resolve())
            self.assertEqual(normalize_folder(inner), inner.resolve())
            with self.assertRaises(VPNError): normalize_folder(Path(t))
    def test_migrates_old_vpncmd_setting(self):
        s, cmd = migrate({'vpncmd': '/opt/softether-vpnclient/vpnclient/vpncmd'})
        self.assertEqual(s['CLIENT_DIR'], '/opt/softether-vpnclient/vpnclient')
        self.assertEqual(cmd, '/opt/softether-vpnclient/vpnclient/vpncmd')
        s, cmd = migrate({'vpncmd': '/x/vpncmd', 'system': {'CLIENT_DIR': '/y'}})
        self.assertEqual((s['CLIENT_DIR'], cmd), ('/y', '/y/vpncmd'))
        self.assertEqual(migrate({}), ({}, 'vpncmd'))
    def run_check(self, fake):
        with tempfile.TemporaryDirectory() as t:
            inner = make(t)
            real = Path.stat
            def st(self, *a, **k):
                return fake(self) if str(self).startswith(str(inner.parent.parent)) or str(self)==str(Path(t)) else FakeStat()
            with patch.object(Path, 'stat', st):
                return h.trust_problems(inner/'vpnclient')[1]
    def test_his_layout_root_group_writable_is_accepted(self):
        # cp -a from a Debian home gives 775; after chown root:root it is group(root)-writable.
        self.assertEqual(self.run_check(lambda p: FakeStat(0, 0, 0o40775)), [])
    def test_user_owned_rejected(self):
        self.assertTrue(any('owned by uid 1000' in x for x in self.run_check(lambda p: FakeStat(1000, 1000, 0o40755))))
    def test_other_group_writable_rejected(self):
        self.assertTrue(any('group gid 1000' in x for x in self.run_check(lambda p: FakeStat(0, 1000, 0o40775))))
    def test_world_writable_rejected(self):
        self.assertTrue(any('everyone' in x for x in self.run_check(lambda p: FakeStat(0, 0, 0o40777))))
    def test_precheck_shows_reason_before_pkexec(self):
        with tempfile.TemporaryDirectory() as t:
            inner = make(t)   # owned by the test user, not root
            s = System({'CLIENT_DIR': str(inner)}); s.runner = lambda *a, **k: self.fail('pkexec must not run')
            if os.getuid() == 0: self.skipTest('root')
            with patch('system.shutil.which', return_value='/usr/bin/pkexec'):
                with self.assertRaisesRegex(VPNError, 'owned by uid'): s.service('start')

    def test_every_module_compiles(self):
        # app.py needs Tk to import, so the other tests alone would not notice a syntax error in it
        for f in Path(__file__).parent.glob('*.py'):
            compile(f.read_text(), str(f), 'exec')

    def test_installer_copies_every_module_the_app_needs(self):
        # install.py copies an explicit file list: a module missing from it would break installed copies
        root = Path(__file__).parent
        listed = (root / 'install.py').read_text()
        for f in root.glob('*.py'):
            if not f.name.startswith('test_') and f.name != 'install.py':
                self.assertIn("'" + f.name + "'", listed, f.name + ' is not copied by install.py')

    def test_name_version_and_credits(self):
        import meta
        root = Path(__file__).parent
        self.assertEqual((meta.APP_NAME, meta.APP_VERSION, meta.AUTHOR, meta.AUTHOR_URL),
                         ('My SoftEther Client', '1.41', 'Magdi Nakhla', 'https://github.com/nakhla'))
        self.assertTrue((root / 'README.md').read_text().startswith('# ' + meta.APP_NAME + ', ' + meta.APP_VERSION))
        self.assertTrue((root / 'CHANGELOG.md').read_text().startswith('# ' + meta.APP_VERSION))
        self.assertIn('Name=' + meta.APP_NAME, (root / 'install.py').read_text())

if __name__ == '__main__': unittest.main()
