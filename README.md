# My SoftEther Client, 1.41

A small Python/Tkinter desktop app to install, set up and use the SoftEther VPN Client on Linux. Profiles stay in SoftEther. Python 3.10+, no pip dependencies. The GUI and installer run as your normal user; service and network actions ask for administrator authorization through pkexec/polkit.

![App Screenshot](https://i.imgur.com/IfDsrwW.png)
![App_Settings Screenshot](https://i.imgur.com/0LJST5N.png)

By Magdi Nakhla, https://github.com/nakhla

## Run or upgrade

Extract this ZIP into a new folder, then run:

```sh
sh run.sh
```

Requirements: Python 3.10+, Tkinter (python3-tk on Debian/Ubuntu), and SoftEther VPN Client including vpnclient, vpncmd and hamcore.se2. Keep the SoftEther files together. Optional privileged actions additionally need /usr/bin/python3, pkexec/polkit, a desktop polkit authentication agent, iproute2 and ISC dhclient. Distributions without dhclient need administrator network configuration; no NetworkManager fallback is implemented.

Optional per-user menu installation, also used to upgrade an existing installation:

```sh
python3 install.py
```

Then launch My SoftEther Client from your application menu or ~/.local/bin/softether-gui. No administrator permission is requested by this installer. Uninstall from the extracted source folder with `python3 install.py --uninstall`. SoftEther profiles and GUI settings are retained.

## First-time setup

Every option lives in **Settings**, with three tabs (**SoftEther client**, **Adapters**, **Network**).

1. Open **Settings > SoftEther client** and click **Download official 4.44 and install** (or **Install from file...** with a `softether-vpnclient-...-linux-...tar.gz` you downloaded, for other CPUs).
2. Read and agree to the SoftEther license (it is required by SoftEther before use), then approve the administrator dialog. The app puts the client in `/opt/softether-vpnclient/vpnclient`, owned by root, not writable by anyone else, with no setuid files. That is exactly what Start/Stop service and the routing need.
3. Click **Start service** in the main window.
4. **Adapters** tab: **Create adapter** if the list is empty (`VPN` becomes the Linux device `vpn_vpn`).
5. **New profile**: server, port, hub, username, password, adapter.
6. Optional full tunnel: **Network** tab, enable **After Connect: set up DHCP and full-tunnel IPv4 routes**. It is OFF by default because it changes the default route for all users. It then applies to every profile; the server, adapter and gateway are detected automatically each time.
7. **Connect**. Only after SoftEther reports Connected does the app ask for administrator authorization for DHCP/routes. Keep the app open while using this mode.
8. **Disconnect** restores networking first, then disconnects. **Restore network** does only the restore.
9. **Check setup** (bottom of Settings) reports what is missing: pkexec, dhclient, iproute2, folder ownership, service reachability and SoftEther's own system check.

What the installer does and does not do:
- The official package contains no ready `vpnclient`/`vpncmd` programs, only precompiled parts. Installing links them once (a second or two, no source compilation), which needs `gcc` and `make`; the app tells you if they are missing (`sudo apt install build-essential`).
- The download is the official GitHub release, checked against a pinned SHA-256 that was taken from that release asset. If it does not match, the file is deleted and nothing is installed. Extraction happens as your normal user and refuses absolute paths, `..`, links and devices.
- Only the final copy runs as root. The helper opens your staging folder by file descriptor, refuses symlinks and setuid files, checks that `vpnclient` and `vpncmd` are real programs, copies into a root-owned temporary folder and renames it into `/opt`. If `/opt` itself is writable by others, the install is rolled back.
- **Repair permissions** re-applies root ownership and removes group/other write and setuid bits. Start/Stop service refuse to run as root while any file in the install folder is unsafe, and the SoftEther tab shows when that happens.
- **Uninstall...** stops the service and removes `/opt/softether-vpnclient`, including every profile stored in it. It is refused while network changes are active.
- Already have SoftEther somewhere else? Set it under **Existing folder** in the SoftEther client tab. Start/Stop service then require that folder to be root-owned.

## Removing things

**Delete** removes a profile. **Settings > Adapters > Delete selected** removes a virtual adapter (refused while a profile uses it). **Settings > SoftEther client > Uninstall...** removes the client and its profiles. **Stop service** stops the local client. Restore network first if routes are active.

Settings are saved in `~/.config/softether-gui/` (only the SoftEther folder and the automation switch).

For safety, automated routing supports one simple IPv4 default route, a profile whose server resolves to exactly one IPv4 address, a clean adapter without another DHCP client, and no different existing host route for that server. Multiple default routes, policy routing, multi-address/dynamic VPN servers and adapters managed by another DHCP client need administrator setup instead. Do not add passwordless sudo rules, setuid this app, or run the GUI as root. If your administrator already manages the service with systemd, keep using that setup.

### What network automation does

IPv4 full-tunnel setup, step by step:

- Wait for Connected, up to 45 seconds. No DHCP while the VPN is still connecting. If route setup fails, the VPN session stays connected: use **Set routes** to retry or **Disconnect**.
- Validate the selected profile, adapter, server IP and current gateway.
- Find the original physical IPv4 default route before changing anything and save it in a root-owned recovery journal under /run. Leftover dhclient processes on the VPN adapter are stopped, and an identical leftover server route is reused.
- Add the VPN server's /32 route through the original gateway BEFORE running DHCP, so the control connection stays reachable.
- Run bounded IPv4 dhclient acquisition on the VPN adapter (up to 3 tries), with separate PID/lease files.
- Only remove the physical IPv4 default route after DHCP has installed a VPN default route.
- On failure, attempt to restore the physical default, release the VPN lease and remove the added server route. Report incomplete recovery and retain the journal for retry.
- After the routes are set it checks the route table, that the kernel sends internet traffic via the VPN adapter, and that a TCP connection succeeds through it (four targets, retried). Different exit IPs are reported as a note, not an error.
- Disconnect/Restore network reverses these changes. If there is no journal (for example after a crash) they remove the VPN default route and server pin and rebuild the default route. Only one network setup across local app users is allowed at a time.

DNS is handled by your system's dhclient hooks and is not independently verified. No sysctl or ip_forward setting is changed. **IPv6 is unchanged and may use your normal internet connection. This is not a privacy leak-prevention tool or a kill switch.** A dropped session is not automatically recovered. Closing the app does not restore networking or stop the session; it warns if recovery is pending. Reopen it and use Restore network. A crash can leave changes active until recovery or reboot. Journals are under /run and do not survive reboot. NetworkManager or other network services can change routes concurrently; use this mode only on the simple setup described above.

## Profile management

Settings holds adapter management, **Check setup**, and the optional local vpnclient management password. The latter is kept only in memory until the app closes, not written to settings. It is different from your VPN account password.

Create, edit and delete offline profiles; Connect/Disconnect; adaptive status refresh (20 s idle, 2 s while connecting, paused when minimized); Status details. Profile names are read-only on editing. A blank password on editing preserves the old one. Changing username/authentication requires a password. Standard, RADIUS and anonymous authentication are supported. Existing certificate/smart-card authentication can be preserved but not configured by this form. Existing advanced settings are retained unless edited explicitly.

Keep server certificate verification enabled and get the trusted server certificate from your VPN administrator. Do not turn verification off merely to bypass an unexpected certificate change. New verified profiles require a certificate file.

Passwords go to vpncmd through stdin, not process arguments or temporary files. The UI masks them; Python strings cannot guarantee secure memory erasure. Tested vpncmd password prompts support up to 63 UTF-8 bytes. Profiles are shared in the local service, not private per Linux user. Use a management password and follow local access policy.

**Connected means SoftEther session state, not proof of DHCP/DNS/routes or successful data traffic.** English vpncmd output is required; use its English lang.config setting as documented by SoftEther.

## Troubleshooting

- No administrator dialog / authorization failed: install/configure polkit and your desktop authentication agent. Cancellation makes the operation fail without silently escalating through another route. There is no sudo fallback and no OS password entry field in this app.
- Service starts but remains unavailable: check the selected installation/path, its lang.config, port/listener, and management password. Do not repeatedly stop/start a working shared service.
- DHCP missing or adapter already addressed: have your admin install ISC dhclient or choose your existing network manager instead. Leave optional automation OFF with an externally managed adapter.
- "Cannot determine your local IPv4 gateway": there must be exactly one normal default route. Connect to your normal network first.
- Network recovery incomplete: keep the session/app open, retry Restore network, and preserve the full error for your admin. The journal is deliberately retained. Do not delete it merely to bypass the warning.
- Creating a virtual adapter fails: the background service may lack TAP/kernel capabilities. A usable Linux TAP adapter still requires administrator setup.

## Tests and status

```sh
python3 -m unittest -v
```

90 automated tests cover profile validation and CRUD, password transport, privilege argv, DHCP ordering, rollback, and journal retention and recovery. Route/DHCP tests use command doubles; version 1.2.3 was also exercised in Linux network namespaces with ISC dhclient and dnsmasq (clean connect/restore, lost journal, slow DHCP, blocked traffic).

Profile management was checked against real SoftEther 4.41 and 4.44 (English), Linux x86-64. Connect, full-tunnel routes and restore were tested on a real machine by the author and work.

Still not covered: DNS recovery and IPv6 are not verified, and there is no kill switch. This is an unsigned source release, not a certified production VPN client.

## العربية المختصرة

- فك الضغط وشغّل `sh run.sh`. للتثبيت أو التحديث للمستخدم الحالي: `python3 install.py`.
- الواجهة تفضل بحساب المستخدم العادي. لا تشغّلها بـ sudo. صلاحيات الأدمن مطلوبة فقط عند تشغيل/إيقاف الخدمة أو تغيير الشبكة، من نافذة النظام.
- أول مرة: افتح Settings ثم SoftEther client واضغط Download official 4.44 and install، وافق على الرخصة، ووافق على نافذة صلاحيات المدير. التطبيق يثبّت العميل في `/opt/softether-vpnclient` بملكية root وصلاحيات آمنة. كل الإعدادات في Settings فقط.
- من تبويب Adapters: Create adapter / Delete selected. Check setup يفحص النظام. Uninstall يزيل العميل. New profile ينشئ الاتصال.
- اضغط Start service إذا الخدمة غير متاحة. لو SoftEther موجود داخل مجلد المستخدم، يلزم تثبيت إداري آمن له أولًا لاستخدام زر تشغيل الخدمة.
- إعداد DHCP والمسارات اختياري ومقفول افتراضيًا. فعّله من Settings ثم تبويب Network. يعمل لكل البروفايلات، والسيرفر والبوابة والمحول بتتحدد تلقائيًا.
- استخدم Disconnect أو Restore network لاسترجاع الشبكة قبل إغلاق التطبيق.
- IPv6 لا يتغير، ولا يوجد kill switch. حالة Connected لا تعني أن مرور البيانات أو DNS تم اختباره.
- اتجرّب على SoftEther حقيقي وعلى جهاز فعلي: الاتصال وإعداد المسارات والاسترجاع شغالين.

## Sources

https://www.softether.org/4-docs/1-manual/6._Command_Line_Management_Utility_Manual/6.5_VPN_Client_Management_Command_Reference
https://github.com/SoftEtherVPN/SoftEtherVPN_Stable/releases/tag/v4.44-9807-rtm
https://www.freedesktop.org/software/polkit/docs/latest/pkexec.1.html
https://manpages.debian.org/bookworm/isc-dhcp-client/dhclient.8.en.html
https://man7.org/linux/man-pages/man8/ip-route.8.html

Independent GUI, not an official SoftEther project. SoftEther is not bundled. MIT license.
