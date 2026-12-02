"""Unprivileged service/network orchestration. No shell evaluation of config."""
import ipaddress
import hashlib
import json
import os
import platform
import tarfile
import tempfile
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from backend import VPNError

SETTING_KEYS = ('CLIENT_DIR', 'network_enabled')

INSTALL_ROOT = '/opt/softether-vpnclient'
INSTALL_DIR = INSTALL_ROOT + '/vpnclient'   # folder that holds vpnclient, vpncmd and hamcore.se2
# Official SoftEther VPN Client 4.44 build 9807 for Linux x86-64. The SHA-256 below is of the GitHub release
# asset as downloaded when this version of the app was made; a mismatch means "do not use this file".
CLIENT_URL = ('https://github.com/SoftEtherVPN/SoftEtherVPN_Stable/releases/download/v4.44-9807-rtm/'
              'softether-vpnclient-v4.44-9807-rtm-2025.04.16-linux-x64-64bit.tar.gz')
CLIENT_SHA256 = 'ec18be1da49dfe6f4e05dfded46206de20a353055de0338a921eaf9a8a7c6fc6'
CLIENT_MAX_BYTES = 60 * 1024 * 1024

def normalize_folder(value):
    """Accept the real client folder, or its parent when that holds a vpnclient/ subfolder."""
    folder = Path(str(value)).expanduser()
    if not folder.is_absolute():
        raise VPNError('The SoftEther folder must be an absolute path.')
    if not (folder/'vpnclient').is_file() and (folder/'vpnclient'/'vpnclient').is_file():
        folder = folder/'vpnclient'
    if not (folder/'vpnclient').is_file() or not (folder/'vpncmd').is_file():
        if (folder/'Makefile').is_file():
            raise VPNError(f'This folder has the SoftEther package but not the vpnclient/vpncmd programs yet. Use Settings > SoftEther client > Download and install (or Install from file) to set it up.')
        raise VPNError('Choose the folder that directly contains the vpnclient and vpncmd files.')
    return folder.resolve()


def migrate(saved):
    """Return (system_settings, vpncmd_path) from saved JSON, including the old 'vpncmd' entry."""
    system = {k: v for k, v in (saved.get('system') or {}).items() if k in SETTING_KEYS}  # legacy vpn_config keys are ignored
    if not system.get('CLIENT_DIR') and saved.get('vpncmd'):
        old = Path(str(saved['vpncmd'])).expanduser()
        if old.is_absolute() and old.name == 'vpncmd':
            system['CLIENT_DIR'] = str(old.parent)
    folder = system.get('CLIENT_DIR')
    return system, (str(Path(folder)/'vpncmd') if folder else 'vpncmd')


class System:
    def __init__(self, settings=None, runner=None):
        self.settings = settings if settings is not None else {}
        self.runner = runner or subprocess.run

    def privileged(self, operation, *args):
        # pkexec owns its authentication dialog. The GUI never collects an OS password.
        pkexec = shutil.which('pkexec')
        if not pkexec:
            raise VPNError('pkexec is required for this optional action. Ask your admin to install polkit and a desktop authentication agent. Do not run the GUI as root.')
        helper = str(Path(__file__).resolve().with_name('privileged.py'))
        python = '/usr/bin/python3'
        try:
            r = self.runner([pkexec, python, '-I', helper, operation, str(os.getuid()), *args],
                            text=True, capture_output=True, timeout=360,
                            env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin', 'DISPLAY':os.environ.get('DISPLAY',''),
                                 'XAUTHORITY':os.environ.get('XAUTHORITY','')})
        except subprocess.TimeoutExpired:
            raise VPNError('Privileged action timed out. Use Restore network to check for pending recovery before retrying.') from None
        if r.returncode:
            raise VPNError((r.stderr or r.stdout or 'Authorization cancelled or action failed.').strip()[:2500])
        return r.stdout

    def service(self, action):
        path = Path(self.settings.get('CLIENT_DIR','')) / 'vpnclient'
        if not path.is_absolute() or not path.is_file():
            raise VPNError('Install the SoftEther client in Settings first (or choose an existing folder there).')
        # Same unprivileged check the helper makes, so the exact reason is shown before any password dialog.
        import privileged
        try:
            _, problems = privileged.trust_problems(path)
        except OSError as e:
            raise VPNError(f'Cannot inspect {path}: {e.strerror}') from None
        if problems:
            folder = path.resolve().parent
            raise VPNError('Service control needs the SoftEther folder to be root-owned and not writable by non-root users:\n'
                           + '\n'.join(problems[:6])
                           + f'\nUse Settings > Repair permissions (or install the client from there)')
        return self.privileged('service-' + action, str(path.resolve()))

    def automates(self, name):
        """Connect sets DHCP + routes for EVERY profile when network automation is enabled. The server
        IP, adapter and gateway are taken from the profile and the live route table, not from vpn_config."""
        return bool(self.settings.get('network_enabled'))

    def _ip(self):
        return next((str(Path(d)/'ip') for d in ('/usr/sbin','/usr/bin','/sbin','/bin') if os.access(Path(d)/'ip', os.X_OK)), None)

    def _rows(self):
        ip = self._ip()
        if not ip:
            return []
        try:
            r = self.runner([ip, '-j', '-4', 'route', 'show'], text=True, capture_output=True, timeout=5)
            return json.loads(r.stdout or '[]')
        except Exception:
            return []

    def local_gateway(self, server=None):
        """Gateway of the current physical default route (follows Wi-Fi/LAN changes). If there is none, for
        example routes set earlier and the default already replaced, use the gateway of the pinned
        route to this profile's server."""
        rows = self._rows()
        found = {x.get('gateway') for x in rows
                 if x.get('dst') == 'default' and x.get('gateway') and not str(x.get('dev', '')).startswith('vpn_')}
        if len(found) != 1 and server:
            found = {x.get('gateway') for x in rows if x.get('dst') in (server, server + '/32')
                     and x.get('gateway') and not str(x.get('dev', '')).startswith('vpn_')}
        if len(found) != 1:
            raise VPNError('Cannot determine your local IPv4 gateway: there must be exactly one normal (non-VPN) default route. Connect to your normal network first.')
        gateway = found.pop()
        try:
            ip = ipaddress.IPv4Address(gateway)
            if ip.is_unspecified or ip.is_multicast or ip.is_loopback:
                raise ValueError()
        except ValueError:
            raise VPNError('The local gateway address is not usable for routing.') from None
        return gateway

    def _target(self, client, name):
        """(adapter device, server IPv4) of a profile; no gateway needed."""
        p = client.get(name)
        if not re.fullmatch(r'[A-Za-z0-9_]{1,11}', p.nic):
            raise VPNError(f'Adapter name "{p.nic}" is not usable for automatic routing (1-11 letters, digits or underscores).')
        iface = 'vpn_' + p.nic.lower()  # SoftEther's Linux device name is lower case: adapter "VPN" is vpn_vpn
        try:
            addresses = {x[4][0] for x in socket.getaddrinfo(p.host.strip('[]'), int(p.port), socket.AF_INET)}
        except OSError as e:
            raise VPNError(f'Cannot resolve VPN server for route safety: {e}') from None
        if len(addresses) != 1:
            raise VPNError('The profile server must resolve to exactly one IPv4 address for automatic routing. Multi-address or dynamic servers need administrator network setup.')
        server = addresses.pop()
        ip = ipaddress.IPv4Address(server)
        if ip.is_unspecified or ip.is_multicast or ip.is_loopback:
            raise VPNError('The profile server address is not usable for routing.')
        return iface, server

    def _checked(self, client, name):
        iface, server = self._target(client, name)
        return iface, server, self.local_gateway(server)

    def _routes(self, client, name, iface, server, gateway):
        """Wait for Connected, give the tunnel a moment, then set DHCP + routes. The VPN session is
        left connected if this fails, so it can be retried with Set routes or disconnected."""
        until = time.monotonic() + 45
        while time.monotonic() < until:
            row = next((r for r in client.profiles() if r[0] == name), None)
            if row and row[1] == 'Connected':
                time.sleep(2)
                try:
                    self.privileged('network-up', iface, server, gateway)
                except VPNError as e:
                    raise VPNError(f'The VPN session is connected, but the routes were NOT applied:\n{e}\n\nThe session was left connected. Use Set routes to retry, or Disconnect.') from None
                return True
            if not row or row[1] == 'Offline':
                raise VPNError('VPN went offline before DHCP. See Status details.')
            time.sleep(1)
        raise VPNError('VPN did not reach Connected within 45 seconds. Network settings were not changed. The session was left running: check Status details, then Set routes or Disconnect.')

    def connect(self, client, name):
        if not self.automates(name):
            # Plain SoftEther connect: automation is off, so no DHCP and no route changes.
            client.connect(name)
            return False
        iface, server, gateway = self._checked(client, name)
        client.connect(name)
        return self._routes(client, name, iface, server, gateway)

    def apply_routes(self, client, name):
        """Set DHCP + routes for a profile that is already connected (retry after a failure, or a session
        started some other way)."""
        if not self.automates(name):
            raise VPNError('Network automation is not enabled. Enable it in Settings > Network.')
        iface, server, gateway = self._checked(client, name)
        return self._routes(client, name, iface, server, gateway)

    def restore_args(self, client=None, name=None):
        """Adapter, server and gateway for cleanup when no journal exists, taken from the profile.
        Empty means journal-only restore."""
        if client is not None and name and self.settings.get('network_enabled'):
            try:
                return list(self._checked(client, name))
            except Exception:
                pass
        return []

    def restore(self, client=None, name=None):
        """Undo the network changes: from the journal if there is one, otherwise whatever the terminal
        scripts (or a lost journal) left on the VPN adapter."""
        return self.privileged('network-down', *self.restore_args(client, name))

    def network_dirty(self, client=None, name=None):
        """Unprivileged check: is a default route still on the VPN adapter, or the server /32 still pinned?"""
        if client is None or not name or not self.settings.get('network_enabled'):
            return False
        try:
            iface, server = self._target(client, name)
        except Exception:
            return False
        return any((x.get('dst') == 'default' and x.get('dev') == iface) or
                   (x.get('dst') in (server, server + '/32') and x.get('dev') != iface) for x in self._rows())

    def prerequisites(self):
        """Unprivileged checks for the optional full-tunnel automation: [(label, ok, hint)]."""
        out = []
        def has(label, names, hint, dirs=('/usr/sbin','/usr/bin','/sbin','/bin')):
            ok = any(os.access(Path(d)/n, os.X_OK) for d in dirs for n in names)
            out.append((label, ok, '' if ok else hint))
        has('ip (iproute2)', ('ip',), 'Install iproute2.')
        has('dhclient (isc-dhcp-client)', ('dhclient',), 'Install isc-dhcp-client.')
        has('pkexec (polkit)', ('pkexec',), 'Install polkit and a desktop authentication agent.', ('/usr/bin','/bin'))
        out.append(('/usr/bin/python3 for the privileged helper', os.access('/usr/bin/python3', os.X_OK), 'Install the distribution python3.'))
        path = Path(self.settings.get('CLIENT_DIR', '')) / 'vpnclient'
        if path.is_file():
            import privileged
            try:
                problems = privileged.trust_problems(path)[1]
            except OSError as e:
                problems = [str(e)]
            hint = 'Use Settings > Repair permissions (or install the client from there).'
            out.append(('SoftEther folder is root-owned (needed for Start/Stop service and automation)', not problems, '' if not problems else hint))
        else:
            out.append(('SoftEther folder is set and built', False, 'Install it from Settings.'))
        return out

    # ---- installing, repairing and removing the SoftEther client under /opt ----------------------
    @staticmethod
    def cache_dir():
        base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'softether-gui'
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        return base

    def client_state(self):
        """('missing'|'ok'|'unsafe', details) for /opt/softether-vpnclient. Unprivileged."""
        binary = Path(INSTALL_DIR) / 'vpnclient'
        if not binary.is_file():
            return 'missing', []
        import privileged
        try:
            problems = privileged.trust_problems(binary)[1] + privileged.tree_problems(INSTALL_ROOT)
        except OSError as e:
            return 'unsafe', [str(e)]
        return ('unsafe', problems) if problems else ('ok', [])

    def download_client(self):
        """Download the official x86-64 client into the cache and verify its pinned SHA-256."""
        if platform.machine().lower() not in ('x86_64', 'amd64'):
            raise VPNError('The built-in download is for x86-64 only. Download the matching package for your CPU from the SoftEther releases page and choose the file instead.')
        dest = self.cache_dir() / CLIENT_URL.rsplit('/', 1)[1]
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(CLIENT_URL, timeout=60) as r, open(dest, 'wb') as out:
                size = 0
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > CLIENT_MAX_BYTES:
                        raise VPNError('The download is larger than expected. Refusing it.')
                    digest.update(chunk)
                    out.write(chunk)
        except OSError as e:
            dest.unlink(missing_ok=True)
            raise VPNError(f'Download failed: {e}') from None
        except VPNError:
            dest.unlink(missing_ok=True)
            raise
        if digest.hexdigest() != CLIENT_SHA256:
            dest.unlink(missing_ok=True)
            raise VPNError('The downloaded file does not match the expected SHA-256 checksum, so it was deleted. Download the package yourself and choose the file instead.')
        return str(dest)

    def prepare_client(self, tarball):
        """Safely unpack a SoftEther VPN *Client* tarball as the normal user. Returns (stage_root, inner, license).
        Only plain files and folders are extracted: no absolute paths, '..', links or devices."""
        stage = Path(tempfile.mkdtemp(prefix='stage-', dir=self.cache_dir()))
        try:
            total = 0
            with tarfile.open(tarball, 'r:*') as tar:
                members = tar.getmembers()
                if not members or len(members) > 2000:
                    raise VPNError('This does not look like a SoftEther client package.')
                for m in members:
                    parts = Path(m.name).parts
                    if Path(m.name).is_absolute() or '..' in parts or not (m.isfile() or m.isdir()):
                        raise VPNError(f'Unsafe entry in the package: {m.name}')
                    total += m.size
                    if total > 300 * 1024 * 1024:
                        raise VPNError('The package is larger than expected.')
                for m in members:
                    target = stage.joinpath(*Path(m.name).parts)
                    if m.isdir():
                        target.mkdir(parents=True, exist_ok=True, mode=0o755)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                    with tar.extractfile(m) as src, open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755 if m.mode & 0o111 else 0o644), 'wb') as out:
                        shutil.copyfileobj(src, out)
            candidates = [stage] + [d for d in stage.iterdir() if d.is_dir()]
            inner = next((d for d in candidates if (d / 'Makefile').is_file() and (d / 'hamcore.se2').is_file()), None)
            if inner is None:
                raise VPNError('No SoftEther Makefile and hamcore.se2 found in the package.')
            head = (inner / 'Makefile').read_text(errors='replace')[:400]
            if 'VPN Client' not in head:
                raise VPNError('This is not the SoftEther VPN CLIENT package (it looks like the Server or Bridge). Choose the vpnclient package.')
            lic = inner / 'ReadMeFirst_License.txt'
            if not lic.is_file():
                raise VPNError('The package has no ReadMeFirst_License.txt.')
            return str(stage), str(inner), lic.read_text(errors='replace')
        except BaseException as e:
            shutil.rmtree(stage, ignore_errors=True)
            if isinstance(e, (tarfile.TarError, OSError, EOFError)):
                raise VPNError(f'Cannot read the package: {e}') from None
            raise

    def build_client(self, inner):
        """The package ships precompiled objects, not programs: `make` only links them into vpnclient and vpncmd
        (a second or two, no source compilation). The caller has shown the license and the user agreed."""
        missing = [t for t in ('make', 'gcc') if not shutil.which(t)]
        if missing:
            raise VPNError('The SoftEther package must be linked into programs once, which needs: ' + ', '.join(missing) + '. Install them first, for example: sudo apt install build-essential')
        try:
            r = self.runner(['make', 'main'], cwd=inner, text=True, capture_output=True, timeout=300,
                            env={'PATH': '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', 'LC_ALL': 'C'})
        except subprocess.TimeoutExpired:
            raise VPNError('Linking the SoftEther programs timed out.') from None
        if r.returncode or not (Path(inner) / 'vpnclient').is_file() or not (Path(inner) / 'vpncmd').is_file():
            raise VPNError('Preparing the SoftEther programs failed:\n' + ((r.stderr or '') + (r.stdout or ''))[-1500:])

    def install_client(self, inner):
        out = self.privileged('install-client', str(inner))
        self.settings['CLIENT_DIR'] = INSTALL_DIR
        return out.strip()

    def repair_client(self):
        return self.privileged('fix-client').strip()

    def uninstall_client(self):
        return self.privileged('remove-client').strip()
