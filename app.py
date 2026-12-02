#!/usr/bin/env python3
"""A small, unprivileged Linux GUI for the local SoftEther VPN Client."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import threading
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from backend import Client, Profile, VPNError
from system import normalize_folder, migrate, System, INSTALL_DIR
import meta
import webbrowser
import time

FAST_MS, IDLE_MS = 2000, 20000  # poll while a session is Connecting / when everything is stable

CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home()/'.config'))) / 'softether-gui' / 'settings.json'

class App(tk.Tk):
    def __init__(self, client=None):
        super().__init__()
        self.title(meta.APP_NAME)
        self.geometry('1050x670')
        self.minsize(850, 560)
        self.client = client or Client()
        self.events = queue.Queue()
        self.busy = False
        self.available = False
        self.dialog = None
        self.protocol('WM_DELETE_WINDOW', self.close)
        settings = {}
        try:
            settings = json.loads(CONFIG.read_text())
        except (OSError, ValueError):
            pass
        system_settings, self.client.executable = migrate(settings)
        if not system_settings.get('CLIENT_DIR') and (Path(INSTALL_DIR)/'vpncmd').is_file():
            system_settings['CLIENT_DIR'] = INSTALL_DIR
            self.client.executable = INSTALL_DIR + '/vpncmd'
        self.system = System(system_settings)
        self.journal = Path(f'/run/softether-gui-{os.getuid()}.json')
        style = ttk.Style(self)
        style.theme_use('clam')
        style.configure('Treeview', rowheight=32, font=('Sans', 10))
        style.configure('Treeview.Heading', font=('Sans', 10, 'bold'))
        style.configure('Title.TLabel', font=('Sans', 22, 'bold'))
        style.configure('Sub.TLabel', foreground='#536477')
        outer = ttk.Frame(self, padding=24)
        outer.pack(fill='both', expand=True)
        header = ttk.Frame(outer)
        header.pack(fill='x')
        ttk.Label(header, text=meta.APP_NAME, style='Title.TLabel').pack(side='left')
        self.settings_button = ttk.Button(header, text='Settings', command=self.settings)
        self.settings_button.pack(side='right')
        ttk.Label(outer, text='Your VPN profiles  /  Local SoftEther service', style='Sub.TLabel').pack(anchor='w', pady=(5,20))
        servicebar = ttk.Frame(outer)
        servicebar.pack(fill='x', pady=(0,12))
        self.system_buttons = []
        for label, action in [('Start service', lambda: self.service_action('start')),
                              ('Stop service', lambda: self.service_action('stop')),
                              ('Restore network', self.restore_network)]:
            b = ttk.Button(servicebar, text=label, command=action)
            b.pack(side='left', padx=(0,8))
            self.system_buttons.append(b)
        toolbar = ttk.Frame(outer)
        toolbar.pack(fill='x', pady=(0,10))
        self.buttons = {}
        for key, title, action in [('new','+ New profile',self.new), ('edit','Edit',self.edit),
                                   ('delete','Delete',self.delete), ('connect','Connect',self.connect),
                                   ('routes','Set routes',self.set_routes),
                                   ('disconnect','Disconnect',self.disconnect), ('refresh','Refresh',self.refresh)]:
            b = ttk.Button(toolbar, text=title, command=action)
            b.pack(side='left', padx=(0,8))
            self.buttons[key] = b
        columns = ('name','status','server','hub','adapter')
        container = ttk.Frame(outer)
        container.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(container, columns=columns, show='headings', selectmode='browse')
        for col, title, width in zip(columns, ['Profile','Status','Server','Virtual hub','Adapter'], [200,110,280,130,110]):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, minwidth=75)
        scroll = ttk.Scrollbar(container, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.tree.pack(fill='both', expand=True)
        self.tree.tag_configure('Connected', foreground='#087443')
        self.tree.tag_configure('Connecting', foreground='#986900')
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.update_buttons())
        self.tree.bind('<Double-1>', lambda _: self.details())
        footer = ttk.Frame(outer)
        footer.pack(fill='x', pady=(12,0))
        self.state = tk.StringVar(value='Checking service...')
        ttk.Label(footer, textvariable=self.state, wraplength=800).pack(side='left')
        self.detail_button = ttk.Button(footer, text='Status details', command=self.details)
        self.detail_button.pack(side='right')
        ttk.Label(outer, text='Refreshes every 20 s (every 2 s while connecting, paused when minimized). Connected means VPN session, not a test of internet routing.', style='Sub.TLabel').pack(anchor='w', pady=(12,0))
        self.after(80, self.drain)
        self.after(150, self.refresh)
        self.rows = None
        self.last_refresh = 0.0
        self.after(IDLE_MS, self.poll)
        self.bind('<FocusIn>', self.on_focus)
        self.update_buttons()

    def selected(self):
        s = self.tree.selection()
        return self.tree.item(s[0], 'values') if s else None

    def update_buttons(self):
        row = self.selected()
        enabled = not self.busy and self.dialog is None
        for k,b in self.buttons.items():
            ok = enabled and (k == 'refresh' or self.available)
            if k in ('edit','delete','connect','disconnect','routes'):
                ok = ok and bool(row)
            if row and k in ('edit','delete','connect'):
                ok = ok and row[1] == 'Offline'
            if row and k == 'disconnect':
                ok = ok and row[1] in ('Connected','Connecting')
            if row and k == 'routes':
                # Retry DHCP/routes on a session that is already Connected (after a failure, or started elsewhere).
                ok = ok and row[1] == 'Connected' and self.system.automates(row[0]) and not self.journal.exists()
            b.configure(state='normal' if ok else 'disabled')
        for b in self.system_buttons:
            b.configure(state='normal' if enabled else 'disabled')
        self.settings_button.configure(state='normal' if enabled else 'disabled')
        self.detail_button.configure(state='normal' if enabled and self.available and row else 'disabled')

    def work(self, fn, done, error=None):
        if self.busy:
            return
        self.busy = True
        self.update_buttons()
        def run():
            try:
                self.events.put((done, fn(), None))
            except Exception as e:
                self.events.put((error, None, str(e)))
        threading.Thread(target=run, daemon=True).start()

    def drain(self):
        try:
            while True:
                callback, result, err = self.events.get_nowait()
                self.busy = False
                if err:
                    if callback:
                        callback(err)
                    else:
                        messagebox.showerror('SoftEther', err, parent=self.dialog or self)
                elif callback:
                    callback(result)
                self.update_buttons()
        except queue.Empty:
            pass
        self.after(80, self.drain)

    def poll(self):
        # No fetch while minimized; fast only while a session is still Connecting; otherwise slow.
        if self.state() != 'iconic' and not self.busy and self.dialog is None:
            self.refresh()
        fast = any(r[1] == 'Connecting' for r in (self.rows or []))
        self.after(FAST_MS if fast else IDLE_MS, self.poll)

    def on_focus(self, event):
        if event.widget is self and time.monotonic() - self.last_refresh > 5 and not self.busy and self.dialog is None:
            self.refresh()

    def refresh(self):
        def ok(rows):
            self.last_refresh = time.monotonic()
            rows = [list(r) for r in rows]
            if rows != self.rows or not self.available:  # redraw only on change: no flicker, selection kept
                selected = self.selected()
                keep = selected[0] if selected else None
                self.tree.delete(*self.tree.get_children())
                for row in rows:
                    iid = self.tree.insert('', 'end', values=row, tags=(row[1],))
                    if row[0] == keep:
                        self.tree.selection_set(iid)
                self.rows = rows
            self.available = True
            self.state.set(f'Service ready  |  {len(rows)} profile(s)' + ('  |  Network changes active: use Restore network before closing.' if self.journal.exists() else ''))
        def fail(err):
            self.available = False
            self.rows = None
            self.tree.delete(*self.tree.get_children())
            self.state.set('Management unavailable (stopped service, wrong path or password). Use Start service or Settings. ' + ('NETWORK RECOVERY PENDING. ' if self.journal.exists() else '') + err[:140])
        self.work(self.client.profiles, ok, fail)

    def action(self, fn):
        self.work(fn, lambda _: self.refresh(), lambda e: (messagebox.showerror('SoftEther', e, parent=self), self.refresh()))

    def connect(self):
        row = self.selected()
        if row:
            self.state.set('Connection requested. Waiting for SoftEther status...')
            if self.system.automates(row[0]) and not messagebox.askyesno(
                'Full-tunnel network changes',
                'After this VPN connects, run DHCP on its adapter, pin the VPN server via the local gateway, and remove the local IPv4 default route? This affects all users. IPv6 is not tunneled or blocked. Restore network before closing. An administrator authorization dialog will appear.',parent=self):
                return
            self.action(lambda: self.system.connect(self.client,row[0]))

    def disconnect(self):
        row = self.selected()
        if row:
            if self.journal.exists() or self.system.network_dirty(self.client,row[0]):
                if not messagebox.askyesno('Restore then disconnect','Restore the original network (administrator authorization), then disconnect this profile?',parent=self):
                    return
                def disconnect():
                    self.system.restore(self.client,row[0])
                    self.client.disconnect(row[0])
                self.action(disconnect)
            else:
                self.action(lambda: self.client.disconnect(row[0]))

    def set_routes(self):
        row = self.selected()
        if row and messagebox.askyesno(
            'Set routes',
            'Run DHCP on the VPN adapter, pin the VPN server via the local gateway and replace the local IPv4 default route? This affects all users. An administrator authorization dialog will appear. Use Disconnect or Restore network to undo it.',parent=self):
            self.state.set('Setting DHCP and routes (administrator authorization)...')
            self.action(lambda: self.system.apply_routes(self.client,row[0]))

    def delete(self):
        row = self.selected()
        if row and messagebox.askyesno('Delete profile', f'Delete "{row[0]}" from SoftEther? This cannot be undone.', parent=self):
            self.action(lambda: self.client.delete(row[0]))

    def new(self):
        self.work(self.client.nics, lambda nics: self.editor(None, nics))

    def edit(self):
        row = self.selected()
        if row:
            self.work(lambda: (self.client.get(row[0]), self.client.nics()), lambda data: self.editor(*data))

    def modal(self, title):
        w = tk.Toplevel(self)
        w.title(title)
        w.transient(self)
        w.grab_set()
        w.resizable(False, False)
        parent_dialog = self.dialog
        self.dialog = w
        def closed():
            if self.busy:
                return
            w.destroy()
            # nested dialogs (Setup check inside Settings): return to the one underneath
            self.dialog = parent_dialog if parent_dialog is not None and parent_dialog.winfo_exists() else None
            if self.dialog is not None:
                self.dialog.grab_set()
            self.update_buttons()
        w.protocol('WM_DELETE_WINDOW', closed)
        w.close_dialog = closed
        self.update_buttons()
        return w

    def editor(self, old, nics):
        w = self.modal('Edit profile' if old else 'New profile')
        f = ttk.Frame(w, padding=24)
        f.pack(fill='both', expand=True)
        ttk.Label(f, text='Connection profile', font=('Sans',16,'bold')).grid(row=0, column=0, columnspan=3, sticky='w', pady=(0,15))
        default = old or Profile('', '', '443', '', '', nics[0] if nics else '')
        fields = {}
        for row,(key,label) in enumerate([('name','Profile name'),('host','Server hostname / IP'),('port','Port'),('hub','Virtual hub'),('username','Username'),('nic','Virtual adapter')], 1):
            ttk.Label(f, text=label).grid(row=row, column=0, sticky='w', pady=6, padx=(0,18))
            var = tk.StringVar(value=getattr(default,key))
            fields[key] = var
            if key == 'nic':
                entry = ttk.Combobox(f, textvariable=var, values=nics, state='readonly', width=37)
            else:
                entry = ttk.Entry(f, textvariable=var, width=40)
            entry.grid(row=row, column=1, columnspan=2, sticky='ew')
            if key == 'name' and old:
                entry.configure(state='readonly')
        ttk.Label(f, text='Authentication').grid(row=7,column=0,sticky='w',pady=7)
        auth = tk.StringVar(value=default.auth)
        modes = ['standard','radius','anonymous'] + (['preserve'] if old and old.auth == 'preserve' else [])
        ttk.Combobox(f,textvariable=auth,values=modes,state='readonly',width=37).grid(row=7,column=1,columnspan=2)
        password = tk.StringVar()
        ttk.Label(f,text='VPN password').grid(row=8,column=0,sticky='w',pady=7)
        ttk.Entry(f,textvariable=password,show='*',width=40).grid(row=8,column=1,columnspan=2)
        ttk.Label(f,text='Leave blank to keep the existing password. Required for new password profiles.',style='Sub.TLabel',wraplength=500).grid(row=9,column=0,columnspan=3,sticky='w',pady=(0,8))
        verify = tk.BooleanVar(value=default.verify)
        ttk.Checkbutton(f,text='Verify VPN server certificate (recommended)',variable=verify).grid(row=10,column=0,columnspan=3,sticky='w')
        cert = tk.StringVar()
        ttk.Label(f,text='Server certificate').grid(row=11,column=0,sticky='w',pady=7)
        ttk.Entry(f,textvariable=cert,width=30).grid(row=11,column=1,sticky='ew')
        ttk.Button(f,text='Browse',command=lambda: cert.set(filedialog.askopenfilename(parent=w,title='Trusted server certificate') or cert.get())).grid(row=11,column=2,padx=(8,0))
        ttk.Label(f,text='Get the server certificate from your VPN admin through a trusted channel.\nExisting profiles retain their saved certificate if this field is blank.',style='Sub.TLabel',wraplength=530).grid(row=12,column=0,columnspan=3,sticky='w',pady=(0,12))
        if not nics:
            ttk.Label(f,text='No adapter found. Ask your admin to create one, or use Settings > Create adapter.',foreground='#a04000',wraplength=530).grid(row=13,column=0,columnspan=3,sticky='w',pady=8)
        bar = ttk.Frame(f)
        bar.grid(row=14,column=0,columnspan=3,sticky='e',pady=(10,0))
        def save():
            p = Profile(**{key: var.get().strip() for key,var in fields.items()}, auth=auth.get(), password=password.get(), verify=verify.get(), certificate=cert.get())
            if not p.verify and not messagebox.askyesno('Certificate verification is off','Without certificate verification, an impostor server may receive your credentials. Save with verification OFF?',parent=w):
                return
            save_button.configure(state='disabled')
            def success(_):
                password.set('')
                w.close_dialog()
                self.refresh()
            def failure(e):
                password.set('')
                save_button.configure(state='normal')
                messagebox.showerror('Profile not saved',e,parent=w)
            self.work(lambda: self.client.save(p,old), success, failure)
        ttk.Button(bar,text='Cancel',command=w.close_dialog).pack(side='left',padx=8)
        save_button = ttk.Button(bar,text='Save profile',command=save)
        save_button.pack(side='left')
        w.bind('<Escape>',lambda _: w.close_dialog())

    def details(self):
        row = self.selected()
        if not row:
            return
        def read():
            d = self.client.detail(row[0])
            settings = '\n'.join(f'{k}: {v}' for k,v in d.items())
            if row[1] in ('Connected','Connecting'):
                try:
                    status = self.client.run('AccountStatusGet',row[0])
                except VPNError as e:
                    status = str(e)
            else:
                status = 'Offline. No active VPN session.'
            return status + '\n\nPROFILE SETTINGS\n' + settings
        def show(text):
            w = self.modal('Status: ' + row[0])
            w.resizable(True,True)
            area = tk.Text(w,wrap='word',width=92,height=29,padx=16,pady=16)
            area.pack(fill='both',expand=True)
            area.insert('1.0',text)
            area.configure(state='disabled')
            ttk.Button(w,text='Close',command=w.close_dialog).pack(pady=10)
        self.work(read,show)

    def persist(self):
        """Write the two real settings (SoftEther folder, automation switch) to the config file."""
        CONFIG.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        CONFIG.write_text(json.dumps({'system':self.system.settings},indent=2)+'\n')
        CONFIG.chmod(0o600)

    def settings(self):
        w = self.modal('Settings')
        book = ttk.Notebook(w)
        book.pack(padx=20,pady=(20,6))
        def tab(title):
            f = ttk.Frame(book,padding=20)
            book.add(f,text=title)
            return f
        sub = lambda parent,text,wrap=560: ttk.Label(parent,text=text,style='Sub.TLabel',wraplength=wrap,justify='left')

        # ---------------- tab 1: the SoftEther client itself ----------------
        f = tab('SoftEther client')
        status = tk.StringVar()
        ttk.Label(f,textvariable=status,wraplength=560,justify='left',font=('Sans',10,'bold')).grid(row=0,column=0,columnspan=3,sticky='w')
        sub(f,'The app installs the client as /opt/softether-vpnclient/vpnclient, owned by root and not writable by anyone else. That is what Start/Stop service and the VPN routing need. You approve one administrator dialog.').grid(row=1,column=0,columnspan=3,sticky='w',pady=(6,12))
        buttons = {}
        def state():
            kind,problems = self.system.client_state()
            if kind == 'missing':
                status.set('Not installed in /opt/softether-vpnclient.')
            elif kind == 'ok':
                status.set('Installed: '+INSTALL_DIR+'  (permissions OK)')
            else:
                status.set('Installed, but permissions are unsafe: '+problems[0]+'\nUse Repair permissions.')
            for k,b in buttons.items():
                b.configure(state='normal' if (kind=='missing')==(k in ('download','file')) else 'disabled')
            return kind
        def begin(source):
            """source() runs off the UI thread and returns the tarball path."""
            def job():
                return self.system.prepare_client(source())
            self.state.set('Preparing the SoftEther package...')
            self.work(job,license_step)
        def license_step(res):
            stage,inner,text = res
            d = self.modal('SoftEther license')
            d.resizable(True,True)
            ttk.Label(d,text="SoftEther's license requires you to read and agree to it before installing.",padding=(16,14,16,6)).pack(anchor='w')
            area = tk.Text(d,wrap='word',width=90,height=22,padx=12,pady=12)
            area.pack(fill='both',expand=True,padx=16)
            area.insert('1.0',text); area.configure(state='disabled')
            agree = tk.BooleanVar()
            go = ttk.Button(d,text='Agree and install',state='disabled')
            ttk.Checkbutton(d,text='I have read the license and I agree to it',variable=agree,
                            command=lambda: go.configure(state='normal' if agree.get() else 'disabled')).pack(anchor='w',padx=16,pady=10)
            def cancel():
                shutil.rmtree(stage,ignore_errors=True)
                d.close_dialog()
            def install():
                d.close_dialog()
                def job():
                    try:
                        self.system.build_client(inner)
                        return self.system.install_client(inner)
                    finally:
                        shutil.rmtree(stage,ignore_errors=True)
                self.state.set('Installing the SoftEther client (administrator authorization)...')
                self.work(job,installed)
            go.configure(command=install)
            bar = ttk.Frame(d); bar.pack(pady=(0,14))
            ttk.Button(bar,text='Cancel',command=cancel).pack(side='left',padx=8)
            go.pack(in_=bar,side='left')
            d.protocol('WM_DELETE_WINDOW',cancel)
        def installed(msg):
            self.client.executable = INSTALL_DIR+'/vpncmd'
            try:self.persist()
            except OSError as e:messagebox.showerror('Settings',str(e),parent=w)
            state(); load()
            messagebox.showinfo('SoftEther client',msg+'\n\nNext: click Start service in the main window, then create an adapter (Adapters tab) and a profile.',parent=w)
        def from_file():
            path = filedialog.askopenfilename(parent=w,title='Choose the SoftEther VPN Client package (softether-vpnclient-...tar.gz)',
                                              filetypes=[('SoftEther client package','*.tar.gz *.tgz'),('All files','*')])
            if path:begin(lambda: path)
        def repair():
            self.state.set('Repairing permissions (administrator authorization)...')
            self.work(self.system.repair_client,lambda msg:(state(),messagebox.showinfo('Repair permissions',msg,parent=w)))
        def uninstall():
            if not messagebox.askyesno('Uninstall SoftEther client','Remove /opt/softether-vpnclient? This stops the local service and DELETES every VPN profile stored in it. Restore the network first if routes are active.',parent=w,icon='warning'):
                return
            def done(msg):
                if self.system.settings.get('CLIENT_DIR') == INSTALL_DIR:
                    self.system.settings.pop('CLIENT_DIR',None)
                    self.client.executable = 'vpncmd'
                    try:self.persist()
                    except OSError:pass
                state(); fill([])
                messagebox.showinfo('Uninstall',msg,parent=w)
            self.state.set('Removing the SoftEther client (administrator authorization)...')
            self.work(self.system.uninstall_client,done)
        buttons['download'] = ttk.Button(f,text='Download official 4.44 and install',command=lambda: begin(self.system.download_client))
        buttons['file'] = ttk.Button(f,text='Install from file...',command=from_file)
        buttons['repair'] = ttk.Button(f,text='Repair permissions',command=repair)
        buttons['remove'] = ttk.Button(f,text='Uninstall...',command=uninstall)
        buttons['download'].grid(row=2,column=0,sticky='w',padx=(0,8))
        buttons['file'].grid(row=2,column=1,sticky='w',padx=(0,8))
        buttons['repair'].grid(row=3,column=0,sticky='w',padx=(0,8),pady=(8,0))
        buttons['remove'].grid(row=3,column=1,sticky='w',pady=(8,0))
        sub(f,'The download is the official x86-64 release from GitHub, checked against a pinned SHA-256. On other CPUs, download the matching vpnclient package from the SoftEther releases page and use Install from file. The package ships precompiled parts that are linked once into the vpnclient program, which needs gcc and make (takes seconds).').grid(row=4,column=0,columnspan=3,sticky='w',pady=(10,6))
        ttk.Separator(f).grid(row=5,column=0,columnspan=3,sticky='ew',pady=10)
        ttk.Label(f,text='Existing folder').grid(row=6,column=0,sticky='w')
        folder = tk.StringVar(value=self.system.settings.get('CLIENT_DIR',''))
        ttk.Entry(f,textvariable=folder,width=40).grid(row=6,column=1,sticky='w')
        def browse():
            path = filedialog.askdirectory(parent=w,title='Folder that contains vpnclient and vpncmd')
            if path:folder.set(path)
        ttk.Button(f,text='Browse...',command=browse).grid(row=6,column=2,padx=(8,0))
        sub(f,'Only if SoftEther is already installed somewhere else. Start/Stop service then needs that folder to be root-owned.').grid(row=7,column=0,columnspan=3,sticky='w',pady=(4,10))
        pw = tk.StringVar(value=self.client.password)
        ttk.Label(f,text='Management password').grid(row=8,column=0,sticky='w')
        ttk.Entry(f,textvariable=pw,show='*',width=40).grid(row=8,column=1,columnspan=2,sticky='w')
        sub(f,'Optional: only if you set a management password on the local vpnclient. Kept in memory until the app closes. Not your VPN account password.').grid(row=9,column=0,columnspan=3,sticky='w',pady=(4,0))

        # ---------------- tab 2: virtual adapters ----------------
        g = tab('Adapters')
        ttk.Label(g,text='Virtual adapters').grid(row=0,column=0,sticky='nw')
        box = tk.Listbox(g,height=5,width=28,exportselection=False)
        box.grid(row=0,column=1,sticky='w')
        nic = tk.StringVar(value='VPN')
        ttk.Entry(g,textvariable=nic,width=18).grid(row=1,column=1,sticky='w',pady=(8,0))
        def apply():
            self.client.password = pw.get()
        def fill(names):
            box.delete(0,'end')
            for n in names:box.insert('end',n)
        def load():
            apply()
            self.work(self.client.nics,fill,lambda e: (fill([]),box.insert('end','(service not reachable)')))
        def create():
            import re
            if not re.fullmatch(r'[A-Za-z0-9]{1,11}',nic.get()):
                messagebox.showerror('Adapter','Use 1-11 letters or digits.',parent=w)
                return
            apply()
            def go():
                self.client.run('NicCreate',nic.get())
                return self.client.nics()
            self.work(go,fill)
        def delete():
            sel = box.curselection()
            if not sel or not messagebox.askyesno('Delete adapter',f'Delete virtual adapter "{box.get(sel[0])}"?',parent=w):
                return
            apply()
            name = box.get(sel[0])
            def go():
                self.client.nic_delete(name)
                return self.client.nics()
            self.work(go,fill)
        ttk.Button(g,text='Create adapter',command=create).grid(row=1,column=2,padx=(8,0),pady=(8,0))
        ttk.Button(g,text='Delete selected',command=delete).grid(row=0,column=2,padx=(8,0),sticky='n')
        ttk.Button(g,text='Refresh list',command=load).grid(row=2,column=1,sticky='w',pady=(8,0))
        sub(g,'A profile needs an adapter. "VPN" (the SoftEther default) becomes the Linux device vpn_vpn. The list needs the local service to be running (Start service).').grid(row=3,column=0,columnspan=3,sticky='w',pady=14)

        # ---------------- tab 3: network automation ----------------
        n = tab('Network')
        enabled = tk.BooleanVar(value=self.system.settings.get('network_enabled',False))
        ttk.Checkbutton(n,text='After Connect: set up DHCP and full-tunnel IPv4 routes (all profiles)',variable=enabled).grid(row=0,column=0,sticky='w',pady=(0,10))
        sub(n,'Off by default because it changes the default route for all users on this machine. The server, adapter and local gateway are detected automatically for each profile.\n\nRequires pkexec/polkit with a desktop authentication agent, iproute2 and dhclient.\nIPv6 is unchanged and there is no kill switch. Use Disconnect or Restore network before closing the app or stopping the service.').grid(row=1,column=0,sticky='w')

        # ---------------- tab 4: about ----------------
        ab = tab('About')
        ttk.Label(ab,text=meta.APP_NAME,font=('Sans',18,'bold')).grid(row=0,column=0,sticky='w')
        ttk.Label(ab,text='Version '+meta.APP_VERSION,style='Sub.TLabel').grid(row=1,column=0,sticky='w',pady=(0,10))
        sub(ab,meta.DESCRIPTION).grid(row=2,column=0,sticky='w')
        ttk.Label(ab,text='Quick start',font=('Sans',10,'bold')).grid(row=3,column=0,sticky='w',pady=(14,4))
        sub(ab,'\n'.join(f'{i}. {step}' for i,step in enumerate(meta.INSTALL_STEPS,1))).grid(row=4,column=0,sticky='w')
        ttk.Separator(ab).grid(row=5,column=0,sticky='ew',pady=14)
        ttk.Label(ab,text='Created by '+meta.AUTHOR).grid(row=6,column=0,sticky='w')
        link = ttk.Label(ab,text=meta.AUTHOR_URL,foreground='#1a5fb4',cursor='hand2',font=('Sans',10,'underline'))
        link.grid(row=7,column=0,sticky='w',pady=(2,0))
        link.bind('<Button-1>',lambda e: webbrowser.open(meta.AUTHOR_URL))

        # ---------------- bottom bar ----------------
        def check():
            apply()
            def run():
                lines = [('[ OK ] ' if ok else '[FAIL] ')+label+('' if ok else '\n         -> '+hint)
                         for label,ok,hint in self.system.prerequisites()]
                try:
                    lines.append('[ OK ] Local service reachable. Adapters: '+(', '.join(self.client.nics()) or 'none yet (create one in the Adapters tab)'))
                except VPNError as e:
                    lines.append('[FAIL] Local service not reachable: '+str(e)+'\n         -> Use Start service.')
                try:
                    passed,failed,text = self.client.tools_check()
                    lines.append(('[ OK ] ' if not failed else '[FAIL] ')+f'SoftEther system check: {passed} passed, {failed} failed')
                    lines.append('\n--- vpncmd /TOOLS check ---\n'+text.strip())
                except VPNError as e:
                    lines.append('[FAIL] SoftEther system check: '+str(e))
                return '\n'.join(lines)
            def show(text):
                r = self.modal('Setup check')
                r.resizable(True,True)
                area = tk.Text(r,wrap='word',width=92,height=28,padx=16,pady=16)
                area.pack(fill='both',expand=True)
                area.insert('1.0',text);area.configure(state='disabled')
                ttk.Button(r,text='Close',command=r.close_dialog).pack(pady=10)
            self.work(run,show)
        def save():
            if self.busy:
                return
            if any(ord(c)<32 for c in pw.get()) or len(pw.get().encode('utf-8'))>63:
                messagebox.showerror('Password','Management password must be at most 63 UTF-8 bytes, without control characters.',parent=w)
                return
            apply()
            try:
                if enabled.get() != self.system.settings.get('network_enabled',False) and self.journal.exists():
                    raise VPNError('Restore network before changing the automation setting.')
                if folder.get().strip() != self.system.settings.get('CLIENT_DIR',''):
                    if self.journal.exists():raise VPNError('Restore network before changing the SoftEther folder.')
                    chosen = normalize_folder(folder.get().strip()) if folder.get().strip() else None
                    if chosen:
                        self.system.settings['CLIENT_DIR'] = str(chosen)
                        self.client.executable = str(chosen/'vpncmd')
                    else:
                        self.system.settings.pop('CLIENT_DIR',None)
                        self.client.executable = 'vpncmd'
                self.system.settings['network_enabled'] = enabled.get()
                self.persist()
            except Exception as e:
                messagebox.showerror('Settings not saved',str(e),parent=w)
                return
            pw.set('')
            w.close_dialog()
            self.refresh()
        bar = ttk.Frame(w); bar.pack(fill='x',padx=20,pady=(4,16))
        ttk.Button(bar,text='Check setup',command=check).pack(side='left')
        ttk.Button(bar,text='Done',command=save).pack(side='right')
        state()
        w.after(100,load)

    def service_action(self, action):
        if action == 'stop' and not messagebox.askyesno('Stop local service',
            'Stop the local SoftEther client for ALL users and disconnect all its VPN sessions? Restore network first.',parent=self):
            return
        self.state.set('Waiting for administrator authorization and service command...')
        def run():
            result = self.system.service(action)
            time.sleep(2)
            return result
        self.action(run)

    def restore_network(self):
        row = self.selected()
        if not self.journal.exists() and not row:
            messagebox.showinfo('Restore network','Nothing is pending. If routes were left behind (for example after a crash), select the profile you were connected to and try again.',parent=self)
            return
        if not messagebox.askyesno('Restore network',
            'Release the VPN DHCP lease and restore the local IPv4 default route? This affects all users and needs administrator authorization. The VPN session itself is not disconnected.',parent=self):
            return
        name = row[0] if row else None
        self.action(lambda: self.system.restore(self.client,name))

    def close(self):
        if self.busy:
            messagebox.showinfo('Operation in progress','Wait for the current operation to finish before closing.',parent=self.dialog or self)
            return
        if self.journal.exists() and not messagebox.askyesno('Network changes still active',
            'Your VPN DHCP/routes are still active. Closing does NOT restore them or disconnect. Recommended: Cancel, then Restore network. Close anyway?',parent=self):
            return
        self.client.password = ''
        self.destroy()

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vpncmd', help='Path to vpncmd (overrides the saved setting)')
    args = parser.parse_args()
    app = App()
    if args.vpncmd:
        app.client.executable = args.vpncmd
    app.mainloop()
