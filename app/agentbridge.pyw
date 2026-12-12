"""AgentBridge: install and remove the coding-agent handoff for Claude Code, Codex,
GitHub Copilot and Antigravity.

Changes are made by agentbridge/scripts/install.py, which this window runs and whose
output it shows. On Windows, start it with AgentBridge.exe (or AgentBridge.cmd); elsewhere
run `python3 app/agentbridge.pyw` from the AgentBridge folder.
"""
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(APP)
SCRIPTS = os.path.join(BASE, "agentbridge", "scripts")
INSTALLER = os.path.join(SCRIPTS, "install.py")
SETUP = os.path.join(SCRIPTS, "setup.py")
LAUNCHER = next((os.path.join(BASE, name) for name in ("AgentBridge.exe", "AgentBridge.cmd")
                 if os.path.exists(os.path.join(BASE, name))), os.path.join(BASE, "AgentBridge.cmd"))
NAME = "AgentBridge"
TOOLS = [("claude", "Claude Code"), ("codex", "Codex"), ("copilot", "GitHub Copilot"), ("antigravity", "Antigravity")]
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
import install  # noqa: E402  (status only; changes run in a separate installer process)


def names(tools):
    return ", ".join(name for config, name in TOOLS if config in tools)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(NAME)
        self.minsize(560, 460)
        self.output = queue.Queue()
        self.busy = False
        self.buttons = []
        self.rows = {}
        self.current = {}
        self.open_apps = []
        self.project_list = []
        self.py_missing = False
        self.reset_location_on_fail = False
        self.polling = False
        self.refresh_again = False
        self.loaded = False
        self.remove_all_button = None
        self._set_icon()
        self._build()
        self.write("Install your tools, then enable recording in the projects you want to hand off.\n")
        self.refresh()
        self.bind("<FocusIn>", lambda event: self.refresh() if event.widget is self and not self.busy else None)
        self.after(15000, self._poll)
        self.after(100, self._drain)

    def _set_icon(self):
        try:
            if os.name == "nt":
                self.iconbitmap(default=os.path.join(APP, "agentbridge.ico"))
            else:
                self.iconphoto(True, tk.PhotoImage(file=os.path.join(APP, "logo.png")))
        except tk.TclError:
            pass

    def _build(self):
        title_font = tkfont.nametofont("TkDefaultFont").copy()
        title_font.configure(size=16, weight="bold")
        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)

        header = ttk.Frame(frame)
        header.pack(fill="x", pady=(0, 16))
        try:
            self.logo = tk.PhotoImage(file=os.path.join(APP, "logo-64.png"))
            ttk.Label(header, image=self.logo).pack(side="left", padx=(0, 12))
        except tk.TclError:
            pass
        ttk.Label(header, text=NAME, font=title_font).pack(anchor="w")
        ttk.Label(header, text="Hand off coding work between your AI agents.").pack(anchor="w")

        tools = ttk.Frame(frame)
        tools.pack(fill="x")
        for row, (config, name) in enumerate(TOOLS):
            ttk.Label(tools, text=name).grid(row=row, column=0, sticky="w", pady=4)
            status = ttk.Label(tools, width=16)
            status.grid(row=row, column=1, sticky="w", padx=16)
            add = ttk.Button(tools, text="Install", width=10, command=lambda c=config: self.install_tools([c]))
            add.grid(row=row, column=2, padx=(0, 6))
            remove = ttk.Button(tools, text="Remove", width=10, command=lambda c=config: self.remove_tools([c]))
            remove.state(["disabled"])
            remove.grid(row=row, column=3)
            self.rows[config] = (status, add, remove)
            self.buttons += [add, remove]
        tools.columnconfigure(1, weight=1)

        self.location = tk.StringVar(value=install.installed_app() or install.install_location())
        if os.name == "nt":
            place = ttk.Frame(frame)
            place.pack(fill="x", pady=(12, 0))
            change = ttk.Button(place, text="Change…", command=self.choose_location)
            change.pack(side="right")  # packed first, so a long path can never push it out of view
            self.buttons.append(change)
            ttk.Label(place, text="Install location:").pack(side="left")
            ttk.Label(place, textvariable=self.location, foreground="#555555").pack(side="left", padx=8)

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=14)
        for text, command in (("Install all", lambda: self.install_tools([c for c, _ in TOOLS])),
                              ("Remove all", lambda: self.remove_tools([c for c, _ in TOOLS])),
                              ("Enable project…", self.enable_project)):
            button = ttk.Button(actions, text=text, command=command)
            if text == "Remove all":
                button.state(["disabled"])
                self.remove_all_button = button
            button.pack(side="left", padx=(0, 6))
            self.buttons.append(button)

        log = ttk.Frame(frame)
        log.pack(fill="both", expand=True)
        self.log = tk.Text(log, height=10, wrap="word", state="disabled", relief="solid", borderwidth=1,
                           padx=6, pady=4, font=("Consolas", 9) if os.name == "nt" else tkfont.nametofont("TkFixedFont"))
        scroll = ttk.Scrollbar(log, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.notice = ttk.Label(frame, foreground="#555555", wraplength=520)
        self.notice.pack(anchor="w", pady=(8, 0))

    # ------------------------------------------------------------ state

    def refresh(self):
        if self.polling:
            self.refresh_again = True  # the check in progress may predate the latest change
            return
        self.polling = True
        self.refresh_again = False

        def attempt(call, fallback):
            try:
                return call()
            except Exception:  # a damaged record must never stop the status display
                return fallback

        def work():
            self.output.put((attempt(install.statuses, {c: "Not installed" for c, _ in TOOLS}),
                             attempt(install.running_apps, []), attempt(install.projects, []),
                             attempt(install.python_missing, False)))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        if not self.busy:
            self.refresh()
        self.after(15000, self._poll)

    def show_status(self):
        for config, (status, add, remove) in self.rows.items():
            value = self.current.get(config, "Checking…")
            on = value in ("Installed", "Partial install")
            color = {"Installed": "#1a7f37", "Partial install": "#8a5800"}.get(value, "#666666")
            status.configure(text=value, foreground=color)
            add.configure(text="Reinstall" if on else "Install")
            remove.state(["!disabled"] if on and not self.busy else ["disabled"])
        if self.remove_all_button is not None:
            self.remove_all_button.state(["!disabled"] if self.loaded and not self.busy else ["disabled"])
        apps = self.open_apps
        notes = []
        if self.py_missing:
            notes.append("The Python used by installed hooks was moved or removed; click Reinstall.")
        if apps:
            notes.append("Open now: %s. Restart an app after a change so it picks it up." % ", ".join(apps))
        self.notice.configure(text=" ".join(notes))

    def set_busy(self, busy):
        self.busy = busy
        for button in self.buttons:
            button.state(["disabled"] if busy else ["!disabled"])
        self.configure(cursor="watch" if busy else "")

    def write(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def ask(self, question):
        return messagebox.askyesno(NAME, question, parent=self)

    # ------------------------------------------------------------ running the installer

    def run(self, heading, args, script=INSTALLER):
        if self.busy:
            return
        self.set_busy(True)
        self.write("\n%s\n" % heading)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")

        def work():
            try:
                process = subprocess.Popen([install.console_python(), "-I", "-B", "-u", script] + args, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                           creationflags=NO_WINDOW)
                for line in process.stdout:
                    self.output.put(line.decode("utf-8", "replace"))
                code = process.wait()
            except (OSError, install.BridgeError) as error:
                self.output.put("Could not start Python: %s\n" % error)
                code = 1
            self.output.put(code)

        threading.Thread(target=work, daemon=True).start()

    def _drain(self):
        try:
            while True:
                item = self.output.get_nowait()
                if isinstance(item, int):
                    reset_loc = self.reset_location_on_fail
                    self.reset_location_on_fail = False
                    self.set_busy(False)
                    self.show_status()
                    self.refresh()
                    if item:
                        if reset_loc:
                            self.location.set(install.installed_app() or install.install_location())
                        self.write("\nThe operation did not finish. See the problem reported above.\n")
                    if not os.path.exists(INSTALLER):  # this copy of the app was just removed or moved
                        self.set_busy(True)
                        self.configure(cursor="")
                        moved = install.installed_app()
                        self.write("\nAgentBridge now lives in %s. Close this window and open it from the "
                                   "Start menu.\n" % moved if moved else
                                   "\nAgentBridge has been removed from this computer. You can close this window.\n")
                elif isinstance(item, tuple):
                    self.polling = False
                    if self.refresh_again:
                        self.refresh()  # discard a result that may predate the latest change
                    else:
                        self.loaded = True
                        self.current, self.open_apps, self.project_list, self.py_missing = item
                        self.show_status()
                else:
                    self.write(item)
        except queue.Empty:
            pass
        self.after(100, self._drain)

    # ------------------------------------------------------------ actions

    def choose_location(self):
        folder = filedialog.askdirectory(title="Choose where to install AgentBridge", parent=self, mustexist=True)
        if folder:
            self.location.set(install.install_location(folder))
            self.write("\nAgentBridge will be installed in %s. Click Install to apply.\n" % self.location.get())

    def install_tools(self, tools):
        args = ["--tools", ",".join(tools)]
        if os.name == "nt":
            args += ["--app", LAUNCHER, "--app-dir", self.location.get()]
            self.reset_location_on_fail = True
        self.run("Installing for %s…" % names(tools), args)

    def enable_project(self):
        folder = filedialog.askdirectory(title="Choose a project to enable", parent=self, mustexist=True)
        if folder and self.ask("Enable AgentBridge in this folder? It adds handoff instructions and "
                               "records activity and transcript copies locally.\n\n" + folder):
            self.run("Enabling project…", [folder], SETUP)

    def remove_tools(self, tools):
        if [config for config, status in self.current.items() if config not in tools and status != "Not installed"]:
            if self.ask("Remove AgentBridge from %s?" % names(tools)):
                self.run("Removing from %s…" % names(tools), ["--uninstall", "--tools", ",".join(tools)])
            return
        apps = self.open_apps
        if not self.ask("Remove AgentBridge from this computer?\n\nThis removes its app, skills, user hooks and "
                        "Start-menu entry. Your settings changes are kept."
                        + ("\n\nFor a clean removal, close these apps first: %s." % ", ".join(apps) if apps else "")):
            return
        clean_projects = False
        found = self.project_list
        if found:
            shown = "\n".join(found[:8]) + ("\n…" if len(found) > 8 else "")
            clean_projects = self.ask(
                "Also clean up the %d project(s) AgentBridge set up?\n\n%s\n\n"
                "Yes removes AgentBridge's project hooks, unchanged templates and recorded activity. "
                "Code, edited notes and Git history are kept.\n\n"
                "No keeps the project files and receipts. Standalone hooks can still run in those projects."
                % (len(found), shown))
        args = ["--uninstall", "--projects" if clean_projects else "--keep-projects"]
        self.run("Removing everything…", args)


def main():
    os.chdir(os.path.expanduser("~"))  # do not hold the app folder open, so it can be removed
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(NAME)  # own taskbar icon
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on high-resolution displays
        except (AttributeError, OSError):
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
