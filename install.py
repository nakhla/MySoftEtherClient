#!/usr/bin/env python3
"""Install for the current desktop user. No sudo and no system files changed."""
from pathlib import Path
import os
import shutil
import sys

SOURCE = Path(__file__).resolve().parent
DATA = Path(os.environ.get('XDG_DATA_HOME', str(Path.home()/'.local/share')))
DEST = DATA/'softether-gui'
BIN = Path.home()/'.local/bin'

def quote(value):
    # Freedesktop Exec escaping, not shell syntax. Percent is a desktop field code.
    return '"' + str(value).replace('\\','\\\\').replace('"','\\"').replace('`','\\`').replace('$','\\$').replace('%','%%') + '"'

if '--uninstall' in sys.argv:
    if DEST.resolve() == SOURCE:
        print('Run uninstall from the original extracted folder, not the installed copy.')
        raise SystemExit(1)
    shutil.rmtree(DEST, ignore_errors=True)
    (DATA/'applications/softether-gui.desktop').unlink(missing_ok=True)
    (BIN/'softether-gui').unlink(missing_ok=True)
    print('App removed. SoftEther profiles and settings were left untouched.')
    raise SystemExit(0)

DEST.mkdir(parents=True,exist_ok=True)
for name in ('app.py','backend.py','system.py','privileged.py','meta.py','run.sh','README.md','CHANGELOG.md','LICENSE','icon.svg'):
    src = SOURCE/name
    if src.resolve() != (DEST/name).resolve():
        shutil.copy2(src, DEST/name)
(DEST/'run.sh').chmod(0o755)
BIN.mkdir(parents=True,exist_ok=True)
launcher = BIN/'softether-gui'
if launcher.exists() or launcher.is_symlink():
    if not launcher.is_symlink() or launcher.resolve() != (DEST/'run.sh').resolve():
        print(f'Refusing to overwrite an existing file: {launcher}')
        raise SystemExit(1)
    launcher.unlink()
launcher.symlink_to(DEST/'run.sh')
apps = DATA/'applications'
apps.mkdir(parents=True,exist_ok=True)
(apps/'softether-gui.desktop').write_text('\n'.join([
    '[Desktop Entry]', 'Type=Application', 'Name=My SoftEther Client',
    'Comment=Manage local SoftEther VPN connection profiles',
    'Exec='+quote(DEST/'run.sh'), 'Icon='+str(DEST/'icon.svg'),
    'Terminal=false', 'Categories=Network;', 'StartupNotify=true', ''
]))
print(f'Installed to {DEST}')
print('Open My SoftEther Client from your application menu, or run:')
print(launcher)
