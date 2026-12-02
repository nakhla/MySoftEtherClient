"""SoftEther VPN Client GUI backend. Standard library only; no shell or privilege escalation."""
from __future__ import annotations
import csv
import io
import os
import errno
import pty
import re
import selectors
import shutil
import subprocess
import time
from dataclasses import dataclass

class VPNError(Exception):
    pass

def checked(value: str, label: str, required=True) -> str:
    if required and not value.strip():
        raise VPNError(f'{label} is required.')
    if any(ord(c) < 32 for c in value) or '"' in value:
        raise VPNError(f'{label} cannot contain control characters or double quotes.')
    return value

def table(text: str, header: str) -> list[list[str]]:
    rows = list(csv.reader(io.StringIO(text)))
    for i, row in enumerate(rows):
        if row and row[0].lstrip('\ufeff') == header:
            return [r for r in rows[i+1:] if len(r) == len(row)]
    raise VPNError('Could not read vpncmd CSV output. Set SoftEther vpncmd language to English (lang.config: en).')

@dataclass
class Profile:
    name: str
    host: str
    port: str
    hub: str
    username: str
    nic: str
    auth: str = 'standard'
    password: str = ''
    verify: bool = True
    certificate: str = ''

class Client:
    def __init__(self, executable='vpncmd', password='', timeout=15):
        self.executable = executable
        self.password = password
        self.timeout = timeout

    def run(self, command, *args, secret=None):
        for value in args:
            checked(value, 'Command argument', required=False)
        exe = shutil.which(self.executable) or self.executable
        if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
            raise VPNError('vpncmd was not found. Install the SoftEther client in Settings (or choose its folder there).')
        # Explicit argv, never shell=True. Secrets go through stdin, never argv.
        argv = [exe, 'localhost', '/CLIENT', '/CSV', '/CMD', command, *args]
        env = dict(os.environ, LC_ALL='C.UTF-8')
        # A PTY on stdout makes vpncmd flush password prompts. stdin stays a pipe,
        # so secrets are never terminal-echoed, written to disk, or put in argv.
        master, slave = pty.openpty()
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=slave,
                                 stderr=slave, env=env, bufsize=0)
        except OSError as e:
            os.close(master)
            raise VPNError(f'Cannot launch vpncmd: {e.strerror}') from None
        finally:
            os.close(slave)
        output = bytearray()
        sel = selectors.DefaultSelector()
        sel.register(master, selectors.EVENT_READ)
        deadline = time.monotonic() + self.timeout
        consumed = 0
        admin_sent = False
        try:
            while sel.get_map():
                if time.monotonic() > deadline:
                    raise VPNError('vpncmd timed out. Check the running vpnclient service and management password in Settings.')
                for key, _ in sel.select(.1):
                    try:
                        chunk = os.read(key.fileobj, 65536)
                    except OSError as e:
                        if e.errno != errno.EIO:
                            raise
                        chunk = b''
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    pending = output[consumed:].decode('utf-8', 'replace')
                    # SoftEther English password prompts. Never save or display secrets.
                    if re.search(r'(?:Password:|Confirm input:)\s*$', pending):
                        if 'Access has been denied' in pending:
                            if admin_sent or not self.password:
                                raise VPNError('Management password required or incorrect. Enter it in Settings.')
                            answer = self.password
                            admin_sent = True
                        elif secret is not None:
                            answer = secret
                        else:
                            raise VPNError('Unexpected password prompt. Check the management password in Settings.')
                        p.stdin.write((answer + '\n').encode('utf-8'))
                        p.stdin.flush()
                        consumed = len(output)
            rc = p.wait(timeout=2)
            text = output.decode('utf-8', 'replace').replace('\r', '')
            if rc != 0 or 'Error occurred.' in text:
                # Password commands must never leak echoed arguments or secrets into errors.
                if secret is not None:
                    raise VPNError(f'{command} failed (code {rc}). No password was saved by this app.')
                match = re.search(r'Error occurred\..*', text, re.S)
                reason = match.group(0).strip() if match else f'vpncmd exited with code {rc}.'
                raise VPNError(reason[:1500])
            return text
        finally:
            sel.close()
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdin.close()
            os.close(master)

    def profiles(self):
        return table(self.run('AccountList'), 'VPN Connection Setting Name')

    def nic_delete(self, name):
        checked(name, 'Adapter name')
        for row in self.profiles():
            if len(row) > 4 and row[4].lower() == name.lower():
                raise VPNError(f'Profile "{row[0]}" still uses adapter "{row[4]}". Delete or edit that profile first.')
        self.run('NicDelete', name)

    def tools_check(self):
        """Run `vpncmd /TOOLS /CMD check` (does this system support the SoftEther client?). Returns (passed, failed, text)."""
        exe = shutil.which(self.executable) or self.executable
        if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
            raise VPNError('vpncmd was not found. Install the SoftEther client in Settings (or choose its folder there).')
        try:
            r = subprocess.run([exe, '/TOOLS', '/CMD', 'check'], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=60, env=dict(os.environ, LC_ALL='C.UTF-8'))
        except subprocess.TimeoutExpired:
            raise VPNError('vpncmd check timed out.') from None
        text = (r.stdout or '') + (r.stderr or '')
        passed = len(re.findall(r'\bPass\b', text))
        failed = len(re.findall(r'\b(?:Fail|Failed)\b', text))
        return passed, failed, text

    def nics(self):
        return [r[0] for r in table(self.run('NicList'), 'Virtual Network Adapter Name')]

    def detail(self, name):
        return dict(table(self.run('AccountGet', name), 'Item'))

    def get(self, name):
        d = self.detail(name)
        auth_text = d.get('Authentication Type', '')
        auth = {'Anonymous Authentication':'anonymous',
                'Standard Password Authentication':'standard',
                'RADIUS or NT Domain Authentication':'radius'}.get(auth_text, 'preserve')
        return Profile(name, d['Destination VPN Server Host Name'],
                       d['Destination VPN Server Port Number'],
                       d['Destination VPN Server Virtual Hub Name'], d['User Name'],
                       d['Device Name Used for Connection'], auth=auth,
                       verify=d.get('Verify Server Certificate') == 'Enable')

    def save(self, p: Profile, old: Profile | None = None):
        for key in ('name', 'host', 'port', 'hub', 'username', 'nic'):
            checked(getattr(p, key), key)
        if p.name.startswith(('/', '-')):
            raise VPNError('Profile names cannot begin with / or -.')
        if ':' in p.host and not (p.host.startswith('[') and p.host.endswith(']')):
            raise VPNError('For IPv6 use brackets, for example [2001:db8::1]. Enter port separately.')
        if any(c.isspace() for c in p.host) or '/' in p.host:
            raise VPNError('Host must be a hostname or IP address, without a scheme or path.')
        if not p.port.isdigit() or not 1 <= int(p.port) <= 65535:
            raise VPNError('Port must be a number from 1 to 65535.')
        if p.auth not in ('standard', 'radius', 'anonymous', 'preserve'):
            raise VPNError('Unsupported authentication mode.')
        if p.password and any(ord(c) < 32 for c in p.password):
            raise VPNError('Password cannot contain control characters.')
        if len(p.password.encode('utf-8')) > 63:
            raise VPNError('vpncmd password prompts support up to 63 UTF-8 bytes.')
        if p.auth in ('standard', 'radius'):
            if not p.password and (old is None or old.auth != p.auth or old.username != p.username):
                raise VPNError('Enter a password for a new profile or when changing username/authentication.')
        if p.verify and old is None and not p.certificate:
            raise VPNError('Choose the trusted server certificate, or explicitly disable verification for this profile.')
        if p.certificate:
            checked(p.certificate, 'Certificate path')
            if not os.path.isfile(p.certificate):
                raise VPNError('Certificate file does not exist.')
        if old and (p.name != old.name):
            raise VPNError('Rename is not supported in this editor. Profile names are read-only when editing.')
        if old:
            current = next((r for r in self.profiles() if r[0] == old.name), None)
            if not current or current[1] != 'Offline':
                raise VPNError('Disconnect the profile before editing it.')
        created = False
        try:
            if old is None:
                self.run('AccountCreate', p.name, f'/SERVER:{p.host}:{p.port}',
                         f'/HUB:{p.hub}', f'/USERNAME:{p.username}', f'/NICNAME:{p.nic}')
                created = True
            else:
                self.run('AccountSet', p.name, f'/SERVER:{p.host}:{p.port}', f'/HUB:{p.hub}')
                if p.username != old.username:
                    self.run('AccountUsernameSet', p.name, f'/USERNAME:{p.username}')
                if p.nic != old.nic:
                    self.run('AccountNicSet', p.name, f'/NICNAME:{p.nic}')
            if p.auth == 'anonymous' and (not old or old.auth != 'anonymous'):
                self.run('AccountAnonymousSet', p.name)
            elif p.password and p.auth in ('standard', 'radius'):
                self.run('AccountPasswordSet', p.name, f'/TYPE:{p.auth}', secret=p.password)
            if p.certificate:
                self.run('AccountServerCertSet', p.name, f'/LOADCERT:{p.certificate}')
            # Existing settings retain their proxy/cert/auth options unless explicitly edited.
            self.run('AccountServerCertEnable' if p.verify else 'AccountServerCertDisable', p.name)
            actual = self.get(p.name)
            if (actual.host, actual.port, actual.hub, actual.username, actual.nic) != (p.host, str(int(p.port)), p.hub, p.username, p.nic):
                raise VPNError('Read-back verification did not match the requested profile.')
        except VPNError as e:
            if created:
                try:
                    self.run('AccountDelete', p.name)
                except VPNError:
                    raise VPNError(f'{e}\nIncomplete new profile remains. Review or delete it before connecting.') from None
                raise VPNError(f'{e}\nNew profile was removed because setup failed.') from None
            raise VPNError(f'{e}\nSome edits may already be saved. Reload the profile and review it before connecting.') from None

    def connect(self, name):
        self.run('AccountConnect', name)

    def disconnect(self, name):
        self.run('AccountDisconnect', name)

    def delete(self, name):
        current = next((r for r in self.profiles() if r[0] == name), None)
        if not current or current[1] != 'Offline':
            raise VPNError('Disconnect the profile before deleting it.')
        self.run('AccountDelete', name)
        if any(r[0] == name for r in self.profiles()):
            raise VPNError('Profile still exists after deletion. Refresh and check again.')
