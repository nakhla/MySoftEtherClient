#!/usr/bin/env python3
"""One explicitly authorized privileged operation. Never install setuid/sudoers rules."""
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

class Failure(Exception):
    pass


def command(argv, allow=False, timeout=35):
    # Output goes to temp files, not pipes: dhclient forks a daemon that could inherit a pipe
    # and keep subprocess.run waiting for EOF until the timeout.
    with tempfile.TemporaryFile('w+') as out, tempfile.TemporaryFile('w+') as err:
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=timeout,
                               env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LC_ALL':'C'})
        except subprocess.TimeoutExpired:
            raise Failure(f'{argv[0]} timed out. Recovery may be required.') from None
        out.seek(0); err.seek(0)
        r = subprocess.CompletedProcess(argv, r.returncode, out.read(), err.read())
    if r.returncode and not allow:
        raise Failure((r.stderr or r.stdout or f'{argv[0]} failed').strip()[:1200])
    return r


def tool(name):
    for folder in ('/usr/sbin','/usr/bin','/sbin','/bin'):
        p = Path(folder)/name
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    raise Failure(f'{name} is not installed. No network changes made.')


def trust_problems(path):
    """Return (resolved_path, problems). Safe means: every item from the file up to / is
    owned by root and not writable by group (unless the group is root, gid 0) or others."""
    p = Path(path).resolve(strict=True)
    problems = []
    for item in (p, *p.parents):
        s = item.stat()
        if s.st_uid != 0:
            problems.append(f'{item} is owned by uid {s.st_uid}, not root')
        if s.st_mode & stat.S_IWOTH:
            problems.append(f'{item} is writable by everyone')
        if s.st_mode & stat.S_IWGRP and s.st_gid != 0:
            problems.append(f'{item} is writable by group gid {s.st_gid}')
    return p, problems


def trusted_binary(path):
    p, problems = trust_problems(path)
    if not p.is_absolute() or p.name != 'vpnclient' or not p.is_file():
        raise Failure('Expected the vpnclient executable file.')
    if problems:
        folder = p.parent
        raise Failure('Privileged service control needs vpnclient and every parent folder to be root-owned and not writable by non-root users.\n'
                      + '\n'.join(problems[:6])
                      + f'\nFix once in a terminal: sudo chown -R root:root {folder} && sudo chmod -R go-w {folder}\nThe GUI stays unprivileged.')
    return str(p)


def defaults(ip, ignore_dev=None):
    rows = json.loads(command([ip,'-j','-4','route','show','default']).stdout)
    if ignore_dev:
        rows = [r for r in rows if r.get('dev') != ignore_dev]
    if len(rows) != 1:
        raise Failure('Expected one IPv4 default route. Multiple defaults/policy routing require administrator setup.')
    r = rows[0]
    if not r.get('gateway') or not r.get('dev') or any(k in r for k in ('multipath','nexthops','nhid')):
        raise Failure('Only a simple gateway default route is supported.')
    ipaddress.IPv4Address(r['gateway'])
    if not re.fullmatch(r'[A-Za-z0-9_.:@-]{1,15}', r['dev']):
        raise Failure('Unsupported network device name.')
    if r.get('flags'):
        raise Failure('Special route flags require administrator setup.')
    argv = ['default','via',r['gateway'],'dev',r['dev']]
    if 'metric' in r:
        argv += ['metric',str(int(r['metric']))]
    if 'prefsrc' in r:
        argv += ['src',str(ipaddress.IPv4Address(r['prefsrc']))]
    if 'protocol' in r:
        proto = str(r['protocol'])
        if not re.fullmatch(r'[A-Za-z0-9_-]+',proto):
            raise Failure('Unsupported route protocol.')
        argv += ['proto',proto]
    return r, argv


DEVICE = re.compile(r'[A-Za-z0-9_.:@-]{1,15}')


def local_default(ip, iface, gateway):
    """Return (route, argv, rebuilt) for the physical default route, found BEFORE anything is changed.
    Normally that is the single default route not on the VPN adapter. If there is none (an earlier
    terminal script already removed it) it is rebuilt from LOCAL_GATEWAY, exactly like vpn-disconnect.sh
    does, provided the gateway is directly reachable on a non-VPN adapter."""
    rows = json.loads(command([ip,'-j','-4','route','show','default']).stdout)
    if any(r.get('dev') != iface for r in rows):
        route, argv = defaults(ip, iface)
        return route, argv, False
    got = json.loads(command([ip,'-j','-4','route','get',gateway]).stdout)
    dev = got[0].get('dev') if got else None
    if not dev or dev == iface or got[0].get('gateway') or not DEVICE.fullmatch(dev):
        raise Failure('There is no local default route and LOCAL_GATEWAY '+gateway+' is not directly reachable on a non-VPN adapter. Connect your normal network first.')
    return {'gateway':gateway,'dev':dev}, ['default','via',gateway,'dev',dev], True


def kill_stale_dhclients(iface):
    """Stop leftover dhclient processes on the VPN adapter, e.g. the two that vpn-connect.sh starts and
    never stops. Only processes named dhclient whose last argument is exactly this adapter."""
    mine, victims = os.getpid(), []
    for name in os.listdir('/proc'):
        if not name.isdigit() or int(name) == mine:
            continue
        try:
            argv = [a.decode('utf-8','replace') for a in Path('/proc/'+name+'/cmdline').read_bytes().split(b'\0') if a]
        except OSError:
            continue
        if argv and os.path.basename(argv[0]) == 'dhclient' and argv[-1] == iface:
            victims.append(int(name))
    for pid in victims:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(20):
        if not any(Path('/proc/'+str(p)+'/cmdline').exists() and Path('/proc/'+str(p)+'/cmdline').read_bytes() for p in victims):
            return victims
        time.sleep(.1)
    for pid in victims:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return victims


def acquire_lease(dhclient, s, iface, attempts=3):
    """One bounded DHCP acquisition per try. A tunnel that just reached Connected can need a moment
    before its first DHCP reply arrives, so a failed try is repeated instead of rolling everything back."""
    last = None
    for n in range(attempts):
        try:
            command([dhclient,'-4','-1','-pf',s['pid'],'-lf',s['lease'],iface], timeout=25)
            return
        except Failure as e:
            last = e
            kill_stale_dhclients(iface)
            if n + 1 < attempts:
                time.sleep(2)
    raise Failure('DHCP on '+iface+' failed after '+str(attempts)+' tries: '+str(last))


def save(path, state):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd,'w') as f:
        json.dump(state,f)
    os.replace(tmp,path)


def lease_gateway(lease_file, iface=None):
    """Return a VPN gateway from the newest lease: option routers, else DHCP server id."""
    try:
        text = Path(lease_file).read_text()
    except OSError:
        return None
    blocks = re.findall(r'lease\s*\{(.*?)\n\s*\}', text, re.S)
    for b in reversed(blocks):
        for key in ('routers','dhcp-server-identifier'):
            m = re.search(r'option\s+'+key+r'\s+(\d+\.\d+\.\d+\.\d+)', b)
            if m:
                try:
                    return str(ipaddress.IPv4Address(m.group(1)))
                except ValueError:
                    pass
    return None


def fresh_dhcp(ip, dhclient, s, iface):
    """Release any old lease and flush stale IPv4 so dhclient does a real BOUND."""
    for argv in ([dhclient,'-4','-r','-pf',s['pid'],'-lf',s['lease'],iface],):
        try:
            command(argv,timeout=20)
        except Exception:
            pass
    try:
        Path(s['lease']).unlink()
    except OSError:
        pass
    command([ip,'-4','addr','flush','dev',iface])


# (host, port, answers an IP-echo). The first that works through the tunnel is enough, so one
# blocked address (some VPN servers filter 1.1.1.1) does not look like a broken tunnel.
TARGETS = (('1.1.1.1',80,True),('1.0.0.1',80,True),('8.8.8.8',53,False),('9.9.9.9',443,False))


def probe(iface=None, timeout=6, host='1.1.1.1', port=80, echo=True):
    """TCP connect (no DNS) to one target, bound to the adapter when iface is given. With echo=True also
    does a plain HTTP GET and returns the public IP the endpoint saw; otherwise returns ''."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        if iface:
            s.setsockopt(socket.SOL_SOCKET, 25, iface.encode()+b'\0')  # SO_BINDTODEVICE (root only)
        s.connect((host,port))
        if not echo:
            return ''
        s.sendall(('GET /cdn-cgi/trace HTTP/1.0\r\nHost: '+host+'\r\nConnection: close\r\n\r\n').encode())
        data = b''
        while len(data) < 8192:
            b = s.recv(2048)
            if not b:break
            data += b
    finally:
        s.close()
    m = re.search(rb'^ip=(\d+\.\d+\.\d+\.\d+)\s*$', data, re.M)
    if not m:
        raise Failure('no IP-echo answer')
    return m.group(1).decode()


def reachable(iface=None, rounds=3, pause=2):
    """Try every target, up to `rounds` times (the first packets through a new tunnel are often lost).
    Returns the exit IP seen ('' if the target does not echo it). Raises Failure listing what was tried."""
    errors = []
    for n in range(rounds):
        for host, port, echo in TARGETS:
            try:
                return probe(iface, 3, host=host, port=port, echo=echo)
            except Exception as e:
                errors.append(host+':'+str(port)+' '+(str(e) or type(e).__name__))
        if n + 1 < rounds:
            time.sleep(pause)
    raise Failure('; '.join(errors[-len(TARGETS):]))


def verify_connected(ip, s):
    """Exactly one default route via the VPN adapter, pinned server /32, the kernel choosing the adapter
    for internet addresses, and real traffic through it."""
    iface = s['iface']
    rows = json.loads(command([ip,'-j','-4','route','show','default']).stdout)
    if len(rows) != 1 or rows[0].get('dev') != iface:
        found = ', '.join(str(r.get('gateway','?'))+' dev '+str(r.get('dev','?')) for r in rows) or 'none'
        raise Failure('Check failed: route table does not show exactly one default route via '+iface+' (found: '+found+').')
    pin = json.loads(command([ip,'-j','-4','route','show','exact',s['server']+'/32']).stdout)
    if not any(r.get('gateway')==s['gateway'] and r.get('dev')==s['local_dev'] for r in pin):
        raise Failure('Check failed: pinned route to the VPN server '+s['server']+'/32 via '+s['gateway']+' is missing.')
    chosen = json.loads(command([ip,'-j','-4','route','get',TARGETS[0][0]]).stdout)
    if not chosen or chosen[0].get('dev') != iface:
        raise Failure('Check failed: the kernel does not send internet traffic out through '+iface+' (policy routing or another route wins).')
    time.sleep(1)
    try:
        via = reachable(iface)
    except Exception as e:
        raise Failure('Check failed: no traffic passes through the VPN adapter (tried '+str(e)+').') from None
    try:
        plain = reachable()
    except Exception as e:
        raise Failure('Check failed: normal traffic does not get out through the new default route ('+str(e)+').') from None
    note = ''
    if via and plain and plain != via:
        # Not an error: the route table and the kernel's route choice above already prove the path.
        # Load-balanced VPN servers (VPN Gate) commonly exit from several addresses.
        note = 'exit IPs differ between probes (adapter '+via+', normal '+plain+'), usual for VPN servers with several exit addresses'
    return (via or plain or 'unknown')+(' - note: '+note if note else '')


def verify_restored(ip, s):
    """List differences between the route table and the journaled original."""
    diffs = []
    orig = s['default']
    gw, dev = orig[2], orig[4]
    rows = json.loads(command([ip,'-j','-4','route','show','default']).stdout)
    if len(rows) != 1 or rows[0].get('gateway') != gw or rows[0].get('dev') != dev:
        now = ', '.join(str(r.get('gateway','-'))+' dev '+str(r.get('dev','-')) for r in rows) or 'none'
        diffs.append('default routes now: '+now+'; expected only '+gw+' dev '+dev)
    elif 'metric' in orig and int(rows[0].get('metric',0)) != int(orig[orig.index('metric')+1]):
        diffs.append('default metric is '+str(rows[0].get('metric',0))+', expected '+orig[orig.index('metric')+1])
    if json.loads(command([ip,'-j','-4','route','show','exact',s['server']+'/32']).stdout):
        diffs.append('pinned route '+s['server']+'/32 is still present')
    return diffs


def restore(path, ip, dhclient):
    if not path.exists():
        return 'No pending network setup.'
    s = json.loads(path.read_text())
    # Retain the journal on any failed recovery, so the user can retry.
    errors = []
    def attempt(argv):
        try:
            command(argv)
        except Exception as e:
            errors.append(str(e))
    # Re-establish the physical gateway before releasing the VPN DHCP lease.
    attempt([ip,'-4','route','replace',*s['default']])
    attempt([dhclient,'-4','-r','-pf',s['pid'],'-lf',s['lease'],s['iface']])
    # Release normally removes DHCP routes; remove any remaining VPN default only.
    rows = json.loads(command([ip,'-j','-4','route','show','default','dev',s['iface']]).stdout)
    for r in rows:
        a = [ip,'-4','route','del','default','dev',s['iface']]
        if r.get('gateway'):a += ['via',r['gateway']]
        if 'metric' in r:a += ['metric',str(r['metric'])]
        attempt(a)
    if s.get('host_added'):
        existing = json.loads(command([ip,'-j','-4','route','show','exact',s['server']+'/32']).stdout)
        matching = [r for r in existing if r.get('gateway') == s['gateway'] and r.get('dev') == s['local_dev']]
        before = len(errors)
        if matching:
            attempt([ip,'-4','route','del',s['server']+'/32','via',s['gateway'],'dev',s['local_dev']])
        if len(errors) == before:
            s['host_added'] = False
            save(path,s)
    attempt([ip,'-4','route','replace',*s['default']])
    if errors:
        raise Failure('Network recovery incomplete. Keep this app open and retry Restore network.\n'+'\n'.join(errors))
    try:
        diffs = verify_restored(ip, s)
    except Exception as e:
        diffs = ['could not read the route table: '+str(e)]
    if diffs:
        raise Failure('Restoration NOT verified. Still different from the original: '+'; '.join(diffs)+'. Keep this app open and retry Restore network.')
    path.unlink()
    return 'Restoration verified: route table matches the original (one default via '+s['default'][2]+' dev '+s['default'][4]+', no pinned server route); VPN DHCP lease released.'


def reconcile(ip, dhclient, iface, server, gateway):
    """No journal exists, but routes may still be set (vpn-connect.sh, a lost journal, a crashed app).
    Do what vpn-disconnect.sh does, and only that: stop DHCP on the VPN adapter, drop default routes on
    that adapter, drop the server /32 via LOCAL_GATEWAY, and put the default route back if none is left."""
    errors = []
    def attempt(argv):
        try:
            command(argv)
        except Exception as e:
            errors.append(str(e))
    kill_stale_dhclients(iface)
    attempt([ip,'-4','addr','flush','dev',iface])
    for r in json.loads(command([ip,'-j','-4','route','show','default','dev',iface]).stdout):
        a = [ip,'-4','route','del','default','dev',iface]
        if r.get('gateway'):a += ['via',r['gateway']]
        if 'metric' in r:a += ['metric',str(r['metric'])]
        attempt(a)
    pins = json.loads(command([ip,'-j','-4','route','show','exact',server+'/32']).stdout)
    for r in pins:
        if r.get('gateway') == gateway and r.get('dev') != iface:
            attempt([ip,'-4','route','del',server+'/32','via',gateway,'dev',r['dev']])
    if not json.loads(command([ip,'-j','-4','route','show','default']).stdout):
        got = json.loads(command([ip,'-j','-4','route','get',gateway]).stdout)
        dev = got[0].get('dev') if got else None
        if not dev or dev == iface or got[0].get('gateway') or not DEVICE.fullmatch(dev):
            errors.append('No default route is left and '+gateway+' is not directly reachable on a non-VPN adapter.')
        else:
            attempt([ip,'-4','route','add','default','via',gateway,'dev',dev])
    if errors:
        raise Failure('Cleanup incomplete:\n'+'\n'.join(errors))
    rows = json.loads(command([ip,'-j','-4','route','show','default']).stdout)
    if len(rows) != 1 or rows[0].get('dev') == iface:
        raise Failure('Cleanup NOT verified: default routes now: '+(', '.join(str(r.get('gateway','-'))+' dev '+str(r.get('dev','-')) for r in rows) or 'none'))
    return 'Network cleaned up without a journal: no VPN default route or server pin left; default via '+str(rows[0].get('gateway'))+' dev '+rows[0]['dev']+'.'


INSTALL_ROOT = Path('/opt/softether-vpnclient')
REQUIRED_FILES = ('vpnclient', 'vpncmd', 'hamcore.se2')
MAX_FILES, MAX_BYTES, MAX_DEPTH = 500, 200 * 1024 * 1024, 6


def copy_tree(src_fd, dst_fd, depth, stats):
    """Copy a directory by file descriptor, as root, from a folder the desktop user controls.
    Only regular files and directories are accepted: no symlinks, devices or setuid/setgid bits. Everything is
    opened relative to descriptors with O_NOFOLLOW, so the user swapping paths during the copy changes nothing.
    New files are root-owned (we run as root) with mode 0644, or 0755 if the source was executable."""
    with os.scandir(src_fd) as it:
        names = [e.name for e in it]
    for name in names:
        st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            if depth >= MAX_DEPTH:
                raise Failure('The folder to install is nested too deeply.')
            stats['files'] += 1
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=src_fd)
            try:
                os.mkdir(name, 0o755, dir_fd=dst_fd)
                out = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dst_fd)
                try:
                    copy_tree(child, out, depth + 1, stats)
                finally:
                    os.close(out)
            finally:
                os.close(child)
        elif stat.S_ISREG(st.st_mode):
            if st.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise Failure(name + ' has a setuid/setgid/sticky bit. Refusing to install it.')
            stats['files'] += 1
            if stats['files'] > MAX_FILES:
                raise Failure('The folder to install has too many files.')
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise Failure(name + ' changed while copying.')
                out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o755 if st.st_mode & 0o111 else 0o644, dir_fd=dst_fd)
                try:
                    while True:
                        chunk = os.read(fd, 1 << 20)
                        if not chunk:
                            break
                        stats['bytes'] += len(chunk)
                        if stats['bytes'] > MAX_BYTES:
                            raise Failure('The folder to install is too large.')
                        os.write(out, chunk)
                    os.fchmod(out, 0o755 if st.st_mode & 0o111 else 0o644)
                finally:
                    os.close(out)
            finally:
                os.close(fd)
        else:
            raise Failure(name + ' is not a regular file or folder (symlinks and devices are refused).')


def tree_problems(root):
    """Everything in the install folder is loaded or run by a root service, so all of it must be root-owned,
    not writable by group/others, and free of setuid/setgid bits (symlinks themselves are skipped)."""
    problems = []
    root = Path(root)
    items = [root]
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        items += [Path(dirpath) / n for n in dirnames + filenames]
    for item in items:
        st = os.lstat(item)
        if stat.S_ISLNK(st.st_mode):
            continue
        if st.st_uid != 0:
            problems.append(f'{item} is owned by uid {st.st_uid}, not root')
        if st.st_mode & 0o022:
            problems.append(f'{item} is writable by group or others')
        if st.st_mode & (stat.S_ISUID | stat.S_ISGID):
            problems.append(f'{item} has a setuid/setgid bit')
    return problems


def install_client(staging, uid):
    """Install a built SoftEther client folder as /opt/softether-vpnclient/vpnclient, root-owned and not
    writable by anyone else, which is exactly what service control requires."""
    if os.path.lexists(INSTALL_ROOT):
        raise Failure(str(INSTALL_ROOT) + ' already exists. Uninstall it first, or use Repair permissions.')
    if not Path(staging).is_absolute() or any(ord(c) < 32 for c in staging):
        raise Failure('Invalid staging folder.')
    try:
        root_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise Failure('Cannot open the staging folder: ' + e.strerror) from None
    tmp = INSTALL_ROOT.parent / ('.softether-vpnclient.new.' + str(os.getpid()))
    try:
        if os.fstat(root_fd).st_uid != uid:
            raise Failure('The staging folder is not owned by the desktop user.')
        old_umask = os.umask(0o022)
        try:
            os.mkdir(tmp, 0o755)
            os.mkdir(tmp / 'vpnclient', 0o755)
            dst_fd = os.open(tmp / 'vpnclient', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                copy_tree(root_fd, dst_fd, 0, {'files': 0, 'bytes': 0})
            finally:
                os.close(dst_fd)
        finally:
            os.umask(old_umask)
        for name in REQUIRED_FILES:
            f = tmp / 'vpnclient' / name
            if not f.is_file() or f.is_symlink():
                raise Failure('The folder to install is missing ' + name + '. Build SoftEther first.')
        for name in ('vpnclient', 'vpncmd'):
            f = tmp / 'vpnclient' / name
            with open(f, 'rb') as h:
                if h.read(4) != b'\x7fELF':
                    raise Failure(name + ' is not a compiled program. Build SoftEther first.')
            f.chmod(0o755)
        for dirpath, dirnames, filenames in os.walk(tmp / 'vpnclient'):
            for name in filenames:   # tarballs ship everything as 0777: only the programs stay executable
                is_program = Path(dirpath) == tmp / 'vpnclient' and name in ('vpnclient', 'vpncmd', '.install.sh')
                os.chmod(Path(dirpath) / name, 0o755 if is_program else 0o644)
        os.rename(tmp, INSTALL_ROOT)
        problems = trust_problems(INSTALL_ROOT / 'vpnclient' / 'vpnclient')[1] + tree_problems(INSTALL_ROOT)
        if problems:
            shutil.rmtree(INSTALL_ROOT, ignore_errors=True)
            raise Failure('Installed, but the location is not safe for service control, so it was removed again:\n' + '\n'.join(problems[:6]))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    finally:
        os.close(root_fd)
    return 'Installed ' + str(INSTALL_ROOT / 'vpnclient') + ' (owned by root, not writable by others).'


def client_running():
    """Is a vpnclient from the install folder running?"""
    for name in os.listdir('/proc'):
        if name.isdigit():
            try:
                if os.readlink('/proc/' + name + '/exe').startswith(str(INSTALL_ROOT) + '/'):
                    return True
            except OSError:
                pass
    return False


def fix_client():
    """Repair ownership and modes of the install folder: root-owned, no group/other write, no setuid bits."""
    if INSTALL_ROOT.is_symlink() or not INSTALL_ROOT.is_dir():
        raise Failure(str(INSTALL_ROOT) + ' is not an installed folder.')
    paths = [INSTALL_ROOT]
    for dirpath, dirnames, filenames in os.walk(INSTALL_ROOT, followlinks=False):
        paths += [Path(dirpath) / n for n in dirnames + filenames]
    for p in paths:
        st = os.lstat(p)
        os.lchown(p, 0, 0)
        if not stat.S_ISLNK(st.st_mode):
            os.chmod(p, stat.S_IMODE(st.st_mode) & ~0o7022)
    problems = trust_problems(INSTALL_ROOT / 'vpnclient' / 'vpnclient')[1] + tree_problems(INSTALL_ROOT)
    if problems:
        raise Failure('Permissions inside the folder were fixed, but the location is still not safe:\n' + '\n'.join(problems[:6]))
    return 'Permissions fixed: everything in ' + str(INSTALL_ROOT) + ' is owned by root and not writable by others.'


def remove_client():
    """Uninstall: delete the fixed install folder (this also deletes the profiles stored in it)."""
    st = os.lstat(INSTALL_ROOT) if os.path.lexists(INSTALL_ROOT) else None
    if st is None:
        return 'Nothing to remove: ' + str(INSTALL_ROOT) + ' does not exist.'
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
        raise Failure(str(INSTALL_ROOT) + ' is not a root-owned folder. Refusing to delete it.')
    if list(Path('/run').glob('softether-gui-*.json')):
        raise Failure('Restore network before uninstalling.')
    if client_running():
        try:  # like remove-client.sh: stop the service first, but only run it as root if its location is trusted
            command([trusted_binary(str(INSTALL_ROOT / 'vpnclient' / 'vpnclient')), 'stop'], allow=True, timeout=30)
        except Failure:
            pass
        for _ in range(20):
            if not client_running():
                break
            time.sleep(.25)
        if client_running():
            raise Failure('The SoftEther client service is still running and could not be stopped. Use Stop service first.')
    shutil.rmtree(INSTALL_ROOT)
    return 'Removed ' + str(INSTALL_ROOT) + ', including the profiles stored there.'


def main(argv):
    if os.geteuid() != 0:
        raise Failure('Run this helper only through the GUI authorization action.')
    if len(argv)<2 or not argv[1].isdigit():
        raise Failure('Invalid operation arguments.')
    op, uid, *args = argv
    uid = int(uid)
    if uid <= 0 or (os.environ.get('PKEXEC_UID') and int(os.environ['PKEXEC_UID']) != uid):
        raise Failure('Invalid desktop user identity.')
    state = Path(f'/run/softether-gui-{uid}.json')
    if op in ('service-start','service-stop'):
        if len(args)!=1:raise Failure('Expected service executable.')
        if op == 'service-stop' and list(Path('/run').glob('softether-gui-*.json')):
            raise Failure('Restore network before stopping the service.')
        binary = trusted_binary(args[0])
        if str(binary).startswith(str(INSTALL_ROOT) + '/'):
            bad = tree_problems(INSTALL_ROOT)
            if bad:
                raise Failure('The install folder contains unsafe files, so the service will not be run as root:\n' + '\n'.join(bad[:6]) + '\nUse Settings > Repair permissions.')
        command([binary,op.split('-')[1]],timeout=30)
        print('Service command completed. Refresh to verify management access.')
        return
    if op == 'install-client':
        if len(args) != 1:raise Failure('Expected the staging folder.')
        print(install_client(args[0], uid)); return
    if op == 'fix-client':
        print(fix_client()); return
    if op == 'remove-client':
        print(remove_client()); return
    if op not in ('network-up','network-down'):
        raise Failure('Unknown operation.')
    ip, dhclient = tool('ip'),tool('dhclient')
    # Host-wide lock prevents concurrent helpers/users from changing default routes.
    fd = os.open(Path('/run/softether-gui-network.lock'),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if op == 'network-down':
            if state.exists():
                if args and len(args)!=3:raise Failure('Unexpected arguments.')
                print(restore(state,ip,dhclient))
                return
            if not args:
                print('No pending network setup.')
                return
            if len(args)!=3:raise Failure('Expected adapter, server IPv4 and local gateway.')
            iface,server,gateway = args
            if not re.fullmatch(r'vpn_[a-z0-9_]{1,11}',iface):raise Failure('Invalid VPN adapter.')
            ipaddress.IPv4Address(server); ipaddress.IPv4Address(gateway)
            if list(Path('/run').glob('softether-gui-*.json')):
                raise Failure('Another user has a network journal. Restore that setup first.')
            print(reconcile(ip,dhclient,iface,server,gateway))
            return
        if len(args)!=3:raise Failure('Expected adapter, server IPv4 and local gateway.')
        iface,server,gateway = args
        if not re.fullmatch(r'vpn_[a-z0-9_]{1,11}',iface):raise Failure('Invalid VPN adapter.')
        ipaddress.IPv4Address(server); ipaddress.IPv4Address(gateway)
        if list(Path('/run').glob('softether-gui-*.json')):
            raise Failure('A network journal already exists. Restore the previous setup first (possibly from another user).')
        # Do not operate on an absent adapter or an unexpected gateway.
        command([ip,'link','show','dev',iface])
        # Find the physical route FIRST. Nothing is flushed, stopped or changed until we know it can be restored.
        route, default, rebuilt = local_default(ip, iface, gateway)
        if route['gateway'] != gateway or route['dev'] == iface:
            raise Failure('LOCAL_GATEWAY does not match the current physical default route.')
        pins = json.loads(command([ip,'-j','-4','route','show','exact',server+'/32']).stdout)
        # A pin identical to the one we would add (left by vpn-connect.sh) is adopted, so Restore removes it.
        adopt = len(pins) == 1 and pins[0].get('gateway') == gateway and pins[0].get('dev') == route['dev']
        if pins and not adopt:
            raise Failure('A host route for this server already exists and differs from the expected one. Use administrator network setup instead of overwriting it.')
        stale = kill_stale_dhclients(iface)
        fresh_dhcp(ip, dhclient, dict(pid=f'/run/softether-gui-{uid}.pid',lease=f'/run/softether-gui-{uid}.leases'), iface)
        s = dict(default=default,iface=iface,server=server,gateway=gateway,local_dev=route['dev'],
                 pid=f'/run/softether-gui-{uid}.pid',lease=f'/run/softether-gui-{uid}.leases',host_added=adopt)
        save(state,s)
        try:
            if stale:print('Stopped '+str(len(stale))+' leftover dhclient process(es) on '+iface+'.')
            if rebuilt:print('No local default route was present (left by an earlier script?); using '+gateway+' on '+route['dev']+' as the original.')
            if adopt:print('Reusing the existing route to '+server+'/32 via '+gateway+'.')
            else:
                # Pin the control connection BEFORE DHCP can alter the default route.
                command([ip,'-4','route','add',server+'/32','via',gateway,'dev',route['dev']])
                s['host_added']=True; save(state,s)
            acquire_lease(dhclient,s,iface)
            vpn_defaults=json.loads(command([ip,'-j','-4','route','show','default','dev',iface]).stdout)
            if not vpn_defaults:
                gw = lease_gateway(s['lease'],iface)
                if not gw or gw == gateway:
                    raise Failure('DHCP did not install a VPN default route and no VPN gateway could be read from the DHCP lease. Refusing to remove your working local default.')
                command([ip,'-4','route','replace','default','via',gw,'dev',iface,'metric','50'])
                vpn_defaults=json.loads(command([ip,'-j','-4','route','show','default','dev',iface]).stdout)
                if not vpn_defaults:
                    raise Failure('DHCP gave no default route and the fallback route via '+gw+' could not be installed. Refusing to remove your working local default.')
                print('DHCP gave no default route; installed fallback via '+gw+' from the lease.')
            # Same full-tunnel flow as the supplied script, with a recovery journal.
            current=json.loads(command([ip,'-j','-4','route','show','default','dev',route['dev']]).stdout)
            for r in current:
                if r.get('gateway')==gateway:
                    a=[ip,'-4','route','del','default','via',gateway,'dev',route['dev']]
                    if 'metric' in r:a+=['metric',str(r['metric'])]
                    command(a)
            chosen = json.loads(command([ip,'-j','-4','route','get',server]).stdout)
            if not chosen or chosen[0].get('dev') != route['dev']:
                raise Failure('Server control route no longer uses the original local adapter.')
            if not json.loads(command([ip,'-j','-4','route','show','default','dev',iface]).stdout):
                raise Failure('VPN default route disappeared after setup.')
            seen = verify_connected(ip, s)
            print('Verified: one default route via '+iface+', server pinned, and real traffic passes through the tunnel (exit IP '+seen+'). DNS is not checked.')
        except Exception as e:
            try:
                restore(state,ip,dhclient)
            except Exception as recovery:
                raise Failure(f'{e}\n{recovery}') from None
            raise Failure(f'{e}\nOriginal IPv4 route restored.') from None

if __name__=='__main__':
    try:
        main(sys.argv[1:])
    except Exception as e:
        print(str(e),file=sys.stderr)
        sys.exit(1)
