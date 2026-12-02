import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from backend import Client, Profile, VPNError, table

class Stub(Client):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.saved = None
        self.fail_command = None
    def run(self, command, *args, secret=None):
        self.calls.append((command,args,secret))
        if command == self.fail_command:
            raise VPNError('simulated failure')
        return ''
    def get(self, name):
        return self.saved
    def profiles(self):
        return [[self.saved.name,'Offline','','','']] if self.saved else []

class BackendTests(unittest.TestCase):
    def setUp(self):
        self.c = Stub()
        self.p = Profile('Work VPN','vpn.example.com','443','HUB','alice','vpn',password='test-only',verify=False)
        self.c.saved = self.p
    def test_csv_preamble_and_quoted_comma(self):
        self.assertEqual(table('Connected.\n\nVPN Connection Setting Name,Status\n"Work, UK",Offline\n','VPN Connection Setting Name'),[['Work, UK','Offline']])
    def test_empty_csv(self):
        self.assertEqual(table('Item,Value\n','Item'),[])
    def test_localization_failure_is_clear(self):
        with self.assertRaisesRegex(VPNError,'English'):
            table('項目,値\n','Item')
    def test_create_password_is_not_argv(self):
        self.c.save(self.p)
        call = next(c for c in self.c.calls if c[0] == 'AccountPasswordSet')
        self.assertNotIn('test-only',' '.join(call[1]))
        self.assertEqual(call[2],'test-only')
    def test_new_password_required(self):
        with self.assertRaisesRegex(VPNError,'Enter a password'):
            self.c.save(replace(self.p,password=''))
        self.assertEqual(self.c.calls,[])
    def test_cert_required_by_default(self):
        with self.assertRaisesRegex(VPNError,'trusted server certificate'):
            self.c.save(replace(self.p,verify=True))
    def test_validation_before_mutation(self):
        for p in [replace(self.p,port='0'),replace(self.p,port='65536'),replace(self.p,host='https://vpn.example.com'),replace(self.p,name='/bad'),replace(self.p,hub='bad\ncommand'),replace(self.p,name='bad"name')]:
            with self.assertRaises(VPNError):
                self.c.save(p)
        self.assertEqual(self.c.calls,[])
    def test_edit_blank_password_preserves(self):
        p = replace(self.p,password='')
        self.c.saved = p
        self.c.save(p,self.p)
        self.assertFalse(any(c[0]=='AccountPasswordSet' for c in self.c.calls))
    def test_username_change_needs_new_password(self):
        with self.assertRaisesRegex(VPNError,'changing username'):
            self.c.save(replace(self.p,username='bob',password=''),self.p)
    def test_active_edit_rejected(self):
        with patch.object(self.c,'profiles',return_value=[[self.p.name,'Connected']]):
            with self.assertRaisesRegex(VPNError,'Disconnect'):
                self.c.save(self.p,self.p)
    def test_active_delete_rejected(self):
        with patch.object(self.c,'profiles',return_value=[[self.p.name,'Connecting']]):
            with self.assertRaisesRegex(VPNError,'Disconnect'):
                self.c.delete(self.p.name)
    def test_new_failure_rolls_back(self):
        self.c.fail_command = 'AccountPasswordSet'
        with self.assertRaisesRegex(VPNError,'removed'):
            self.c.save(self.p)
        self.assertEqual(self.c.calls[-1][0],'AccountDelete')
    def test_edit_failure_warns_partial(self):
        self.c.fail_command = 'AccountSet'
        with self.assertRaisesRegex(VPNError,'Some edits'):
            self.c.save(self.p,self.p)
    def test_missing_executable(self):
        with self.assertRaisesRegex(VPNError,'not found'):
            Client('/no/such/vpncmd').profiles()
    def test_subprocess_timeout(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder)/'wait'
            exe.write_text('#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n')
            exe.chmod(0o700)
            with self.assertRaisesRegex(VPNError,'timed out'):
                Client(str(exe),timeout=.15).profiles()
    def test_secret_is_absent_from_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder)/'fail'
            exe.write_text('#!/usr/bin/env python3\nprint("test-only Error occurred.")\nraise SystemExit(2)\n')
            exe.chmod(0o700)
            with self.assertRaises(VPNError) as caught:
                Client(str(exe)).run('AccountPasswordSet','Work',secret='test-only')
            self.assertNotIn('test-only',str(caught.exception))

if __name__ == '__main__':
    unittest.main()
