"""Name, version and credits, shown in the window title and in Settings > About."""
APP_NAME = 'My SoftEther Client'
APP_VERSION = '1.41'
AUTHOR = 'Magdi Nakhla'
AUTHOR_URL = 'https://github.com/nakhla'
DESCRIPTION = ('A simple desktop app for Linux to install, set up and use the SoftEther VPN Client: '
               'manage your VPN profiles, connect with one click, and optionally route all IPv4 traffic '
               'through the VPN with automatic restore when you disconnect.')
INSTALL_STEPS = (
    'Settings > SoftEther client: click Download official 4.44 and install, then agree to the license.',
    'Click Start service in the main window.',
    'Settings > Adapters: Create adapter (the default VPN is fine).',
    'New profile: enter your server, hub, user and password.',
    'Select the profile and click Connect.',
    'Optional: Settings > Network to route all traffic through the VPN.',
)
