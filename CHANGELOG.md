# 1.41

- Renamed to My SoftEther Client (window title, header, application menu entry). Config and cache folders keep their old names, so existing settings carry over.
- New Settings > About tab, after Network: name, version, short description, quick start, creator and link (https://github.com/nakhla, opens in your browser).
- Name, version and credits now live in one place (meta.py). install.py copies it; a new test fails if any module is missing from the installer's file list, or if the README/CHANGELOG/menu entry disagree with the version.

# 1.4.0

The app now installs the SoftEther client itself, and all settings are in one place.

- Settings is now one dialog with three tabs: SoftEther client, Adapters, Network. The separate Service / Network button and dialog are gone; their options moved into Settings.
- New installer (Settings > SoftEther client): Download official 4.44 build 9807 (x86-64, pinned SHA-256) or Install from file. The package is unpacked as your normal user with a hardened extractor (no absolute paths, `..`, links, devices), the license is shown and must be accepted, the precompiled parts are linked into vpnclient/vpncmd (needs gcc and make, takes seconds; the tarball ships no ready programs), and only the final copy runs as root.
- The helper installs to /opt/softether-vpnclient/vpnclient, root-owned, no group/other write, no setuid; only vpnclient, vpncmd and .install.sh are executable (the tarball ships everything as 0777). It opens the staging folder by file descriptor with O_NOFOLLOW, refuses symlinks, setuid files, wrong owner and non-ELF programs, rolls back if /opt is not safe, and refuses to overwrite an existing install.
- Repair permissions, and Uninstall (stops the service, removes the folder and its profiles; refused while network changes are active).
- Whole-tree safety: the install folder is checked as a whole, not just the vpnclient file. Start/Stop service refuse to run as root if any file in it is user-owned, group/other-writable or setuid, and the SoftEther tab shows "unsafe" with a Repair button. Found by sabotage testing against the real service.
- Tested against the real official 4.41 and 4.44 packages: download, extract, link, install, start service, management access, SoftEther's own check (6 passed), sabotage, repair and uninstall with the service running.
- Tests: 90, including hostile archives and staging folders. A new test compiles every module, because app.py cannot be imported without Tk and a syntax error in it was previously invisible to the tests.

# 1.3.0

Setup and settings simplified: no scripts and no vpn_config needed.

- Removed the useless settings: ACCOUNT_NAME, VPN_HOST_IPv4, NIC_NAME, LOCAL_GATEWAY and the Import vpn_config button. They were unused since 1.2.4 (server, adapter and gateway come from the profile and the live route table). Service / Network now has only the SoftEther folder (with a Browse button) and the automation switch. Old settings files keep working; legacy keys are ignored.
- Local gateway: when no normal default route is left (routes already replaced), it is read from the pinned route to the profile's server instead of a configured value.
- Settings is now Setup and maintenance: adapter list with Create adapter and Delete selected (NicDelete; refused while a profile uses it), and Check setup (pkexec, dhclient, iproute2, folder ownership, service reachability, `vpncmd /TOOLS /CMD check`). This replaces setup-client.sh and remove-client.sh, except `make`, which needs you to accept the SoftEther license in a terminal: picking an unbuilt folder shows the exact command.
- Restore network with no saved journal needs the profile selected (to find the server and adapter).
- Fixed: closing a nested dialog (Setup check) made the app forget the Settings dialog was still open.
- Tests: 71.

# 1.2.5

- Status refresh is adaptive instead of every 4 s: 20 s when idle, 2 s while a profile is Connecting, no polling while minimized, immediate refresh when the window regains focus. The table is redrawn only when the data changed (no flicker, selection kept).

# 1.2.4

- Fixed: routes were only set for the one profile named in vpn_config; every other profile connected but was not routed. Automation now applies to ALL profiles when enabled. The server IP and adapter come from the profile being connected, and the local gateway from the live default route (so it also follows Wi-Fi/LAN changes). ACCOUNT_NAME, VPN_HOST_IPv4 and LOCAL_GATEWAY in Settings are now optional (LOCAL_GATEWAY is only a fallback). Disconnect/Restore clean-up uses the selected profile too.
- Tests: 69; includes three profiles with different servers/adapters, tried one after another on the real helper in the lab.

# 1.2.3

Route setup after a successful connection, tested against a real Linux kernel, ISC dhclient and a DHCP server in network namespaces (not just fakes).

- Fixed: the helper could leave the machine with NO default route. It flushed the VPN adapter before checking that a physical default route existed, so after a terminal vpn-connect.sh session it failed with "Expected one IPv4 default route" and nothing left to fall back on. The physical route is now found first (rebuilt from LOCAL_GATEWAY if a script already removed it, like vpn-disconnect.sh does) and nothing is changed until it is known to be restorable.
- Fixed: verification caused false rollbacks, which looked like "routes were never set". It used one target (1.1.1.1), one attempt, and required identical exit IPs. It now tries four targets (1.1.1.1, 1.0.0.1, 8.8.8.8:53, 9.9.9.9:443) over 3 rounds, checks the kernel really picks the VPN adapter for internet addresses, and treats different exit IPs as a note (VPN Gate servers often have several). A tunnel that passes nothing still rolls back with the original route restored.
- Fixed: adapter names are case-insensitive. SoftEther's default adapter is "VPN" and its Linux device is vpn_vpn; the old check rejected the profile as a NIC mismatch.
- DHCP is retried (3 tries of 25 s) because the first reply through a brand-new tunnel is often late.
- Leftover dhclient processes on the VPN adapter (vpn-connect.sh starts two and never stops them) are stopped before setup. A matching leftover server /32 route is adopted instead of refused.
- Command output now goes to temp files, not pipes, so a daemonizing dhclient can never keep the helper waiting.
- A failed route setup no longer disconnects the VPN session. The message says so; use the new Set routes button to retry on the connected session, or Disconnect.
- New Set routes button: applies DHCP/routes to an already Connected profile (retry, or a session started elsewhere).
- Disconnect and Restore network now also clean up when there is no journal (routes made by the old scripts, a crash): remove the VPN default route, the server pin and stale DHCP, and rebuild the default route from LOCAL_GATEWAY. Disconnect asks first when it sees VPN routes still set.
- A profile other than ACCOUNT_NAME now connects normally instead of erroring when automation is enabled.
- Tests: 68 (was 53), including regressions for every item above.

# 1.2.2

- Connect now verifies itself. After the routes are set, the helper checks the route table shows exactly one default route, via the VPN adapter, plus the pinned route to the VPN server. It then makes a real HTTP request to 1.1.1.1 (no DNS) bound to the VPN adapter and a second normal request, and both must succeed and show the same exit IP. If any check fails, the original route is restored from the journal and the message names the failed check.
- Restore network / Disconnect now verifies restoration: one default route with the original gateway, device and metric, no pinned server route, no VPN default left. If anything differs, the message lists exactly what, and the journal is kept so Restore can be retried. On success it says restoration was verified.
- Leftover default routes on the vpn_* adapter (for example from the manual scripts) no longer trigger "Expected one IPv4 default route". The lease is released and the adapter flushed first, and only defaults on other adapters still refuse.
- v1.2.1 lease release/flush and gateway fallback unchanged. Safety checks unchanged.
- Tests: 53 (was 46). Route handling is tested with a stateful fake of ip/dhclient; real traffic is not verified in the build environment.

# 1.2.1

- Fixed: full-tunnel setup failed when the VPN adapter already held a DHCP lease from earlier runs. dhclient only renewed it and never installed routes, so the app rolled back. Now the app releases the old lease, deletes the app's lease file and flushes stale IPv4 on the VPN adapter before dhclient, so a real new lease is obtained.
- Added fallback: if DHCP still gives no default route, the gateway is read from the lease (option routers, else the DHCP server address) and the default route is installed via it (metric 50). The server-pinned route, journal and rollback are unchanged. If no gateway can be read, setup stops with a clear error and restores your original route.
- Changed: the check that refused to start when the VPN adapter already had an IPv4 address is removed; that adapter (vpn_*) is now cleaned instead. Other adapters are never touched.
- 4 new tests. Live traffic not verifiable in the build environment.

# 1.2.0

- Fixed: the root-ownership check rejected a normal /opt install. A folder copied with cp -a from a Debian home keeps mode 775, and the check refused any group-write bit even when the group is root. Now group-write is accepted only when the group is root (gid 0); user-owned, other-group-writable and world-writable items are still rejected. Safety property otherwise unchanged.
- The rejection message now names the exact folder/file and reason, and gives the one-time fix: sudo chown -R root:root DIR && sudo chmod -R go-w DIR. The check also runs before the authorization dialog.
- One SoftEther folder setting (Service / Network). vpnclient and vpncmd paths derive from it. The separate vpncmd entry is gone from Settings. Old saved vpncmd settings migrate automatically to the folder. --vpncmd still overrides for one run.
- If the folder given holds a vpnclient/ subfolder (e.g. /opt/softether-vpnclient), the inner folder is used automatically.
- 7 new tests (42 total, all earlier tests unchanged).
- Not re-verified against a live SoftEther in this build environment (none installed); backend code is unchanged from 1.1.0.

# 1.1.0

- Added explicit Start/Stop service actions, with separate desktop administrator authorization.
- Added Service/Network settings and safe literal vpn_config import.
- Added opt-in IPv4 DHCP/full-tunnel routing after Connected, restricted to the configured profile.
- Added original-route journal, failure rollback, Restore network and restore-before-disconnect.
- Added warnings for shared service impact, active network changes, IPv6 and unsupported network setups.
- GUI and installer remain unprivileged. No sudo or stored OS passwords.
- Retained all original 16 tests; added 19 new tests.

Privileged desktop actions and real VPN traffic still require verification on the user's Linux machine.
