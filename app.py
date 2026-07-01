"""SSH File Browser - a small GUI to browse, open and copy files over SFTP.

Run with:  python app.py
"""

from __future__ import annotations

import codecs
import hashlib
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

from clipboard_files import IS_WINDOWS, copy_files_to_clipboard
from sftp_session import RemoteEntry, SFTPSession

FOLDER_ICON = "\U0001F4C1"  # 📁
FILE_ICON = "\U0001F4C4"  # 📄
LINK_ICON = "\U0001F517"  # 🔗


def human_size(num: int) -> str:
    if num <= 0:
        return ""
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    value = float(num)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{num} B"


# Tokenizes PTY output. SGR sequences (colors/attrs) are captured so we can
# render them; every other escape sequence (cursor moves, window title, screen
# clears, charset selection, bracketed paste, ...) is matched so it can be
# stripped instead of showing up as random glyphs.
_TOKEN_RE = re.compile(
    r"(?P<sgr>\x1B\[[0-9;]*m)"              # SGR: colors and text attributes
    r"|\x1B\[[0-?]*[ -/]*[@-~]"             # other CSI sequences
    r"|\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)"   # OSC: window title, etc.
    r"|\x1B[P^_X][^\x1B]*\x1B\\"            # DCS/PM/APC/SOS ... ST
    r"|\x1B[ -/]*[0-~]",                    # charset designation & other escapes
    re.DOTALL,
)
# Remaining C0 control characters to drop, keeping \t (\x09), \n (\x0A)
# and \r (\x0D) which we handle explicitly.
_CTRL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")

# 16-colour ANSI palette (VS Code-style, tuned for a dark background).
_ANSI_NORMAL = [
    "#000000", "#cd3131", "#0dbc79", "#e5e510",
    "#2472c8", "#bc3fbc", "#11a8cd", "#e5e5e5",
]
_ANSI_BRIGHT = [
    "#666666", "#f14c4c", "#23d18b", "#f5f543",
    "#3b8eea", "#d670d6", "#29b8db", "#ffffff",
]
_ANSI_16 = _ANSI_NORMAL + _ANSI_BRIGHT


def _ansi_hex(index: int) -> str:
    return _ANSI_16[index] if 0 <= index < 16 else "#e5e5e5"


def xterm256_hex(index: int) -> str:
    """Map an xterm 256-colour index to a hex colour string."""
    if index < 16:
        return _ansi_hex(index)
    if index <= 231:
        index -= 16
        levels = (0, 95, 135, 175, 215, 255)
        return "#%02x%02x%02x" % (
            levels[index // 36], levels[(index % 36) // 6], levels[index % 6]
        )
    value = min(8 + (index - 232) * 10, 255)
    return "#%02x%02x%02x" % (value, value, value)


def open_with_default_app(path: str) -> None:
    """Open a local file with the OS default application."""
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", path], check=False)
    else:
        subprocess.run(["xdg-open", path], check=False)


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("SSH File Browser")
        self.geometry("960x600")
        self.minsize(720, 460)

        self.session = SFTPSession()
        # One temp directory per app run; used for "Open" downloads.
        self.temp_dir = tempfile.mkdtemp(prefix="sshgui_")

        # Files opened locally that should be uploaded back when they change.
        # remote_path -> dict(local, synced_mtime, synced_size, prev_*, syncing)
        self.watched: dict[str, dict] = {}
        self._watch_interval_ms = 1500

        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")

        self.container = ttk.Frame(self)
        self.container.pack(fill="both", expand=True)

        self.login = LoginFrame(self.container, self)
        self.browser: BrowserFrame | None = None
        self.terminal: TerminalWindow | None = None
        self.login.pack(fill="both", expand=True)

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._watch_after_id = self.after(self._watch_interval_ms, self._poll_watched)

    # --- async helper -------------------------------------------------
    def run_async(self, work, on_success=None, on_error=None) -> None:
        """Run ``work()`` in a thread; dispatch result back on the UI thread."""

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                if on_error is not None:
                    self.after(0, lambda e=exc: on_error(e))
            else:
                if on_success is not None:
                    self.after(0, lambda r=result: on_success(r))

        threading.Thread(target=runner, daemon=True).start()

    # --- navigation between screens -----------------------------------
    def show_browser(self, start_path: str) -> None:
        self.login.pack_forget()
        self.browser = BrowserFrame(self.container, self, start_path)
        self.browser.pack(fill="both", expand=True)
        self.title(f"SSH File Browser - {self.session.username}@{self.session.host}")

    def show_login(self) -> None:
        self._flush_pending()
        self.watched.clear()
        self.close_terminal()
        if self.browser is not None:
            self.browser.destroy()
            self.browser = None
        self.session.close()
        self.title("SSH File Browser")
        self.login.reset()
        self.login.pack(fill="both", expand=True)

    def open_terminal(self) -> None:
        """Open (or focus) the remote command-line window."""
        if self.terminal is not None and self.terminal.winfo_exists():
            self.terminal.deiconify()
            self.terminal.lift()
            self.terminal.focus_force()
            return
        try:
            self.terminal = TerminalWindow(self)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Terminal failed", str(exc))

    def close_terminal(self) -> None:
        if self.terminal is not None:
            self.terminal.close()
            self.terminal = None

    # --- open files with write-back sync ------------------------------
    def _temp_local_path(self, remote_path: str, name: str) -> str:
        """A stable, collision-free local path for a given remote file."""
        digest = hashlib.sha1(remote_path.encode("utf-8")).hexdigest()[:12]
        folder = os.path.join(self.temp_dir, digest)
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, name)

    def open_remote_file(self, remote_path: str, name: str) -> None:
        """Download (if needed), open locally, and watch for changes to sync back."""
        existing = self.watched.get(remote_path)
        if existing and os.path.exists(existing["local"]):
            # Already open locally - reopen without clobbering unsaved edits.
            self._launch(existing["local"])
            return

        local = self._temp_local_path(remote_path, name)

        def work():
            self.session.download_file(remote_path, local)
            return local

        def done(_):
            self._launch(local)
            self.watch_file(remote_path, local)
            self._status(f"Opened {name} - edits auto-sync back on save.")

        def err(exc):
            messagebox.showerror("Open failed", str(exc))
            self._status(f"Could not open {name}: {exc}")

        self.run_async(work, on_success=done, on_error=err)

    def _launch(self, path: str) -> None:
        try:
            open_with_default_app(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Open failed", str(exc))

    def watch_file(self, remote_path: str, local_path: str) -> None:
        try:
            mtime = os.path.getmtime(local_path)
            size = os.path.getsize(local_path)
        except OSError:
            return
        self.watched[remote_path] = {
            "local": local_path,
            "synced_mtime": mtime,
            "synced_size": size,
            "prev_mtime": mtime,
            "prev_size": size,
            "syncing": False,
        }

    def _poll_watched(self) -> None:
        for remote_path, info in list(self.watched.items()):
            if info["syncing"]:
                continue
            try:
                mtime = os.path.getmtime(info["local"])
                size = os.path.getsize(info["local"])
            except OSError:
                continue
            if mtime == info["synced_mtime"] and size == info["synced_size"]:
                info["prev_mtime"], info["prev_size"] = mtime, size
                continue
            # Changed since last sync. Only upload once it stops changing
            # (stable between two polls) so we never send a half-written file.
            if mtime == info["prev_mtime"] and size == info["prev_size"]:
                self._sync_back(remote_path, info)
            else:
                info["prev_mtime"], info["prev_size"] = mtime, size
        self._watch_after_id = self.after(self._watch_interval_ms, self._poll_watched)

    def _sync_back(self, remote_path: str, info: dict) -> None:
        if not self.session.connected:
            return
        info["syncing"] = True
        local = info["local"]
        name = os.path.basename(local)
        self._status(f"Syncing {name} to device...")

        def work():
            self.session.upload_file(local, remote_path)
            return os.path.getmtime(local), os.path.getsize(local)

        def done(res):
            info["synced_mtime"], info["synced_size"] = res
            info["prev_mtime"], info["prev_size"] = res
            info["syncing"] = False
            self._status(f"Synced {name} to device.")

        def err(exc):
            info["syncing"] = False
            self._status(f"Sync failed for {name}: {exc}")

        self.run_async(work, on_success=done, on_error=err)

    def _flush_pending(self) -> None:
        """Best-effort synchronous upload of any unsynced local edits."""
        if not self.session.connected:
            return
        for remote_path, info in list(self.watched.items()):
            try:
                mtime = os.path.getmtime(info["local"])
                size = os.path.getsize(info["local"])
            except OSError:
                continue
            if mtime != info["synced_mtime"] or size != info["synced_size"]:
                try:
                    self.session.upload_file(info["local"], remote_path)
                except Exception:  # noqa: BLE001 - best effort on shutdown
                    pass

    def _status(self, text: str) -> None:
        if self.browser is not None:
            self.browser.set_status(text)

    def on_close(self) -> None:
        if self._watch_after_id is not None:
            self.after_cancel(self._watch_after_id)
            self._watch_after_id = None
        self._flush_pending()
        self.close_terminal()
        self.session.close()
        self.destroy()


class LoginFrame(ttk.Frame):
    def __init__(self, parent: tk.Widget, app: App) -> None:
        super().__init__(parent, padding=24)
        self.app = app

        wrapper = ttk.Frame(self)
        wrapper.place(relx=0.5, rely=0.5, anchor="center")

        title = ttk.Label(wrapper, text="Connect to a device", font=("Segoe UI", 16, "bold"))
        title.grid(row=0, column=0, columnspan=2, pady=(0, 16))

        self.host = tk.StringVar()
        self.port = tk.StringVar(value="22")
        self.user = tk.StringVar()
        self.pwd = tk.StringVar()

        self._row(wrapper, 1, "Host / IP", self.host)
        self._row(wrapper, 2, "Port", self.port)
        self._row(wrapper, 3, "Username", self.user)
        self._row(wrapper, 4, "Password", self.pwd, show="*")

        self.connect_btn = ttk.Button(wrapper, text="Connect", command=self.on_connect)
        self.connect_btn.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(12, 4))

        self.status = ttk.Label(wrapper, text="", foreground="#c0392b", wraplength=300)
        self.status.grid(row=6, column=0, columnspan=2)

        wrapper.columnconfigure(1, weight=1)
        self.bind_all("<Return>", lambda _e: self.on_connect())

    def _row(self, parent, row, label, var, show=None) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        entry = ttk.Entry(parent, textvariable=var, width=30, show=show)
        entry.grid(row=row, column=1, sticky="ew", pady=4)

    def reset(self) -> None:
        self.pwd.set("")
        self.status.config(text="")
        self.connect_btn.config(state="normal", text="Connect")

    def on_connect(self) -> None:
        host = self.host.get().strip()
        user = self.user.get().strip()
        pwd = self.pwd.get()
        port_text = self.port.get().strip() or "22"

        if not host or not user:
            self.status.config(text="Host and username are required.")
            return
        try:
            port = int(port_text)
        except ValueError:
            self.status.config(text="Port must be a number.")
            return

        self.status.config(text="")
        self.connect_btn.config(state="disabled", text="Connecting...")

        self.app.run_async(
            lambda: self.app.session.connect(host, user, pwd, port),
            on_success=self._on_ok,
            on_error=self._on_err,
        )

    def _on_ok(self, start_path: str) -> None:
        self.bind_all("<Return>", lambda _e: None)
        self.app.show_browser(start_path)

    def _on_err(self, exc: Exception) -> None:
        self.connect_btn.config(state="normal", text="Connect")
        self.status.config(text=f"Connection failed: {exc}")


class BrowserFrame(ttk.Frame):
    def __init__(self, parent: tk.Widget, app: App, start_path: str) -> None:
        super().__init__(parent)
        self.app = app
        self.session = app.session
        self.current_path = start_path
        self.entries: dict[str, RemoteEntry] = {}  # tree iid -> entry

        self._build_toolbar()
        self._build_tree()
        self._build_statusbar()

        self.load_dir(start_path)

    # --- widgets ------------------------------------------------------
    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")

        ttk.Button(bar, text="\u2191 Up", width=6, command=self.go_up).pack(side="left")
        ttk.Button(bar, text="\u21BB Refresh", command=self.refresh).pack(side="left", padx=(6, 12))

        ttk.Label(bar, text="Path:").pack(side="left")
        self.path_var = tk.StringVar(value=self.current_path)
        path_entry = ttk.Entry(bar, textvariable=self.path_var)
        path_entry.pack(side="left", fill="x", expand=True, padx=6)
        path_entry.bind("<Return>", lambda _e: self.load_dir(self.path_var.get().strip()))
        ttk.Button(bar, text="Go", width=4, command=lambda: self.load_dir(self.path_var.get().strip())).pack(side="left")

        ttk.Button(bar, text="Disconnect", command=self.app.show_login).pack(side="right")
        ttk.Button(bar, text="\u2328 Terminal", command=self.app.open_terminal).pack(side="right", padx=6)

        actions = ttk.Frame(self, padding=(8, 0))
        actions.pack(fill="x")
        ttk.Button(actions, text="Open", command=self.open_selected).pack(side="left")
        ttk.Button(actions, text="Download to...", command=self.download_selected).pack(side="left", padx=6)
        copy_btn = ttk.Button(actions, text="Copy (for paste in Explorer)", command=self.copy_selected)
        copy_btn.pack(side="left")
        if not IS_WINDOWS:
            copy_btn.state(["disabled"])

        ttk.Separator(actions, orient="vertical").pack(side="left", fill="y", padx=12)
        ttk.Button(actions, text="Upload files...", command=self.upload_files).pack(side="left")
        ttk.Button(actions, text="Upload folder...", command=self.upload_folder).pack(side="left", padx=6)

    def _build_tree(self) -> None:
        frame = ttk.Frame(self, padding=(8, 6))
        frame.pack(fill="both", expand=True)

        columns = ("size", "type", "modified")
        self.tree = ttk.Treeview(frame, columns=columns, selectmode="extended")
        self.tree.heading("#0", text="Name")
        self.tree.heading("size", text="Size")
        self.tree.heading("type", text="Type")
        self.tree.heading("modified", text="Modified")
        self.tree.column("#0", width=420, anchor="w")
        self.tree.column("size", width=100, anchor="e")
        self.tree.column("type", width=90, anchor="w")
        self.tree.column("modified", width=150, anchor="w")

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda _e: self.open_selected())

        self.menu = tk.Menu(self, tearoff=0)
        self.menu.add_command(label="Open", command=self.open_selected)
        self.menu.add_command(label="Download to...", command=self.download_selected)
        if IS_WINDOWS:
            self.menu.add_command(label="Copy (for paste in Explorer)", command=self.copy_selected)
        self.menu.add_separator()
        self.menu.add_command(label="Upload files here...", command=self.upload_files)
        self.menu.add_command(label="Upload folder here...", command=self.upload_folder)
        self.menu.add_separator()
        self.menu.add_command(label="Refresh", command=self.refresh)
        self.tree.bind("<Button-3>", self._show_menu)

    def _build_statusbar(self) -> None:
        self.status_var = tk.StringVar(value="")
        bar = ttk.Frame(self, relief="sunken")
        bar.pack(fill="x", side="bottom")
        ttk.Label(bar, textvariable=self.status_var, anchor="w").pack(fill="x", padx=8, pady=2)

    # --- helpers ------------------------------------------------------
    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def _show_menu(self, event) -> None:
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        self.menu.tk_popup(event.x_root, event.y_root)

    def selected_entries(self) -> list[RemoteEntry]:
        return [self.entries[iid] for iid in self.tree.selection() if iid in self.entries]

    # --- directory loading --------------------------------------------
    def load_dir(self, path: str) -> None:
        if not path:
            return
        self.set_status(f"Loading {path} ...")
        self.app.run_async(
            lambda: (self.session.normalize(path), self.session.listdir(path)),
            on_success=self._populate,
            on_error=lambda e: self._load_error(path, e),
        )

    def _load_error(self, path: str, exc: Exception) -> None:
        self.set_status(f"Could not open {path}: {exc}")
        self.path_var.set(self.current_path)

    def _populate(self, result) -> None:
        normalized, entries = result
        self.current_path = normalized
        self.path_var.set(normalized)
        self.tree.delete(*self.tree.get_children())
        self.entries.clear()

        for entry in entries:
            if entry.is_dir:
                icon, type_label = FOLDER_ICON, "Folder"
            elif entry.is_link:
                icon, type_label = LINK_ICON, "Link"
            else:
                icon, type_label = FILE_ICON, _ext_type(entry.name)
            mtime = (
                datetime.fromtimestamp(entry.mtime).strftime("%Y-%m-%d %H:%M")
                if entry.mtime
                else ""
            )
            size = "" if entry.is_dir else human_size(entry.size)
            iid = self.tree.insert(
                "", "end", text=f" {icon}  {entry.name}",
                values=(size, type_label, mtime),
            )
            self.entries[iid] = entry

        self.set_status(f"{len(entries)} items in {normalized}")

    def refresh(self) -> None:
        self.load_dir(self.current_path)

    def go_up(self) -> None:
        parent = posixpath.dirname(self.current_path.rstrip("/")) or "/"
        self.load_dir(parent)

    def on_double_click(self, _event) -> None:
        sel = self.selected_entries()
        if not sel:
            return
        entry = sel[0]
        if entry.is_dir:
            self.load_dir(entry.path)
        else:
            self.open_selected()

    # --- file actions -------------------------------------------------
    def open_selected(self) -> None:
        files = [e for e in self.selected_entries() if not e.is_dir]
        if not files:
            return
        self.set_status(f"Opening {len(files)} file(s)...")
        for entry in files:
            self.app.open_remote_file(entry.path, entry.name)

    def download_selected(self) -> None:
        sel = self.selected_entries()
        if not sel:
            return
        dest = filedialog.askdirectory(title="Choose destination folder")
        if not dest:
            return
        self._download_to(sel, dest, status_done="Downloaded to " + dest)

    def copy_selected(self) -> None:
        """Download selection to a temp folder then put it on the clipboard."""
        sel = self.selected_entries()
        if not sel or not IS_WINDOWS:
            return
        dest = tempfile.mkdtemp(prefix="sshcopy_", dir=self.app.temp_dir)

        def after_download(local_paths):
            if copy_files_to_clipboard(local_paths):
                self.set_status(
                    f"Copied {len(local_paths)} item(s) to clipboard - paste in Explorer."
                )
            else:
                self.set_status("Could not place files on the clipboard.")

        self._download_to(sel, dest, on_complete=after_download)

    def _download_to(self, entries, dest, status_done=None, on_complete=None) -> None:
        self.set_status("Downloading...")

        def work():
            top_level_paths = []
            for entry in entries:
                top_level_paths.append(self._download_entry(entry, dest))
            return top_level_paths

        def done(paths):
            if status_done:
                self.set_status(status_done)
            else:
                self.set_status("Download complete.")
            if on_complete:
                on_complete(paths)

        self.app.run_async(work, on_success=done, on_error=self._action_error)

    def _download_entry(self, entry: RemoteEntry, dest_dir: str) -> str:
        """Download a file or a whole directory tree. Returns the local top path."""
        local_top = os.path.join(dest_dir, entry.name)
        if not entry.is_dir:
            self._report(f"Downloading {entry.name}...")
            self.session.download_file(entry.path, local_top)
            return local_top

        # Recursively mirror the directory tree.
        base = entry.path
        for remote_path, is_dir in self.session.walk(base):
            rel = posixpath.relpath(remote_path, posixpath.dirname(base))
            local_path = os.path.join(dest_dir, *rel.split("/"))
            if is_dir:
                os.makedirs(local_path, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(local_path), exist_ok=True)
                self._report(f"Downloading {rel}...")
                self.session.download_file(remote_path, local_path)
        return local_top

    # --- uploads ------------------------------------------------------
    def upload_files(self) -> None:
        paths = filedialog.askopenfilenames(title="Choose file(s) to upload")
        if not paths:
            return
        self._upload([(p, False) for p in paths])

    def upload_folder(self) -> None:
        path = filedialog.askdirectory(title="Choose a folder to upload")
        if not path:
            return
        self._upload([(path, True)])

    def _upload(self, items: list[tuple[str, bool]]) -> None:
        target_dir = self.current_path
        self.set_status("Uploading...")

        def work():
            count = 0
            for local_path, is_dir in items:
                if is_dir:
                    count += self._upload_dir(local_path, target_dir)
                else:
                    name = os.path.basename(local_path.rstrip("/\\"))
                    self._report(f"Uploading {name}...")
                    self.session.upload_file(local_path, posixpath.join(target_dir, name))
                    count += 1
            return count

        def done(count):
            self.set_status(f"Uploaded {count} file(s) to {target_dir}.")
            self.refresh()

        self.app.run_async(work, on_success=done, on_error=self._action_error)

    def _upload_dir(self, local_dir: str, remote_parent: str) -> int:
        """Recursively upload a local directory tree. Returns files uploaded."""
        local_dir = local_dir.rstrip("/\\")
        base_name = os.path.basename(local_dir)
        remote_base = posixpath.join(remote_parent, base_name)
        self.session.mkdir(remote_base)
        uploaded = 0
        for root, dirs, files in os.walk(local_dir):
            rel = os.path.relpath(root, local_dir)
            remote_root = remote_base if rel == "." else posixpath.join(
                remote_base, *rel.split(os.sep)
            )
            for d in dirs:
                self.session.mkdir(posixpath.join(remote_root, d))
            for f in files:
                self._report(f"Uploading {os.path.join(rel, f)}...")
                self.session.upload_file(
                    os.path.join(root, f), posixpath.join(remote_root, f)
                )
                uploaded += 1
        return uploaded

    def _report(self, text: str) -> None:
        self.app.after(0, lambda: self.set_status(text))

    def _action_error(self, exc: Exception) -> None:
        self.set_status(f"Error: {exc}")
        messagebox.showerror("Operation failed", str(exc))


class TerminalWindow(tk.Toplevel):
    """An interactive remote shell: type commands, see live output."""

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.title(f"Terminal - {app.session.username}@{app.session.host}")
        self.geometry("820x500")
        self.minsize(480, 280)

        self._closed = False
        # Incremental decoder so multi-byte UTF-8 chars split across recv()
        # boundaries don't turn into replacement glyphs.
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.channel = app.session.open_shell()

        # ANSI SGR (colour/attribute) state and the set of tags we've configured.
        self._pending = ""
        self._bold = False
        self._underline = False
        self._fg_tag: str | None = None
        self._bg_tag: str | None = None
        self._color_tags: set[str] = set()
        self._font = ("Consolas", 10)

        out_frame = ttk.Frame(self)
        out_frame.pack(fill="both", expand=True, padx=6, pady=(6, 0))
        self.output = tk.Text(
            out_frame,
            wrap="char",
            bg="#0c0c0c",
            fg="#e6e6e6",
            insertbackground="#e6e6e6",
            font=self._font,
            state="disabled",
            relief="flat",
        )
        self.output.tag_configure("bold", font=(*self._font, "bold"))
        self.output.tag_configure("underline", underline=True)
        vsb = ttk.Scrollbar(out_frame, orient="vertical", command=self.output.yview)
        self.output.configure(yscrollcommand=vsb.set)
        self.output.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        in_frame = ttk.Frame(self, padding=6)
        in_frame.pack(fill="x")
        ttk.Label(in_frame, text="$").pack(side="left", padx=(0, 4))
        self.input_var = tk.StringVar()
        self.entry = ttk.Entry(in_frame, textvariable=self.input_var)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self._on_send)
        self.entry.bind("<Up>", self._history_prev)
        self.entry.bind("<Down>", self._history_next)
        # Ctrl+C sends an interrupt to the remote process.
        self.entry.bind("<Control-c>", self._send_interrupt)
        ttk.Button(in_frame, text="Send", command=self._on_send).pack(side="left", padx=(6, 0))

        self.history: list[str] = []
        self.history_index = 0

        self.protocol("WM_DELETE_WINDOW", self.close)
        self.entry.focus_set()

        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    # --- sending ------------------------------------------------------
    def _on_send(self, _event=None) -> str:
        command = self.input_var.get()
        if not self._closed:
            try:
                self.channel.send(command + "\n")
            except Exception as exc:  # noqa: BLE001
                self._append(f"\n[send failed: {exc}]\n")
        if command.strip():
            self.history.append(command)
        self.history_index = len(self.history)
        self.input_var.set("")
        return "break"

    def _send_interrupt(self, _event=None) -> str:
        if not self._closed:
            try:
                self.channel.send("\x03")  # Ctrl+C
            except Exception:  # noqa: BLE001
                pass
        return "break"

    def _history_prev(self, _event=None) -> str:
        if self.history and self.history_index > 0:
            self.history_index -= 1
            self.input_var.set(self.history[self.history_index])
            self.entry.icursor("end")
        return "break"

    def _history_next(self, _event=None) -> str:
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self.input_var.set(self.history[self.history_index])
        else:
            self.history_index = len(self.history)
            self.input_var.set("")
        self.entry.icursor("end")
        return "break"

    # --- receiving ----------------------------------------------------
    def _read_loop(self) -> None:
        chan = self.channel
        while not self._closed:
            try:
                if chan.recv_ready():
                    data = chan.recv(65536)
                    if not data:
                        break
                    self._post(self._decoder.decode(data))
                elif chan.recv_stderr_ready():
                    data = chan.recv_stderr(65536)
                    if data:
                        self._post(self._decoder.decode(data))
                elif chan.closed or chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.03)
            except Exception:  # noqa: BLE001 - channel torn down
                break
        self._post(None)  # signal session ended

    def _post(self, text) -> None:
        if not self._closed:
            self.after(0, lambda: self._append(text))

    def _append(self, text) -> None:
        if self._closed:
            return
        if text is None:
            self.output.configure(state="normal")
            self.output.insert("end-1c", "\n[session closed]\n")
            self.output.see("end")
            self.output.configure(state="disabled")
            return
        self._feed(text)

    def _feed(self, text: str) -> None:
        """Tokenize PTY output: render colours, strip other escapes, emit text."""
        text = self._pending + text
        self._pending = ""
        # Hold back a trailing, possibly-incomplete escape sequence so a colour
        # code split across two reads is not corrupted.
        last_esc = text.rfind("\x1B")
        if (
            last_esc != -1
            and not _TOKEN_RE.match(text, last_esc)
            and len(text) - last_esc < 64
        ):
            self._pending = text[last_esc:]
            text = text[:last_esc]

        self.output.configure(state="normal")
        pos = 0
        for match in _TOKEN_RE.finditer(text):
            if match.start() > pos:
                self._emit(text[pos:match.start()])
            if match.lastgroup == "sgr":
                self._apply_sgr(match.group("sgr"))
            pos = match.end()
        if pos < len(text):
            self._emit(text[pos:])
        self.output.see("end")
        self.output.configure(state="disabled")

    def _emit(self, segment: str) -> None:
        """Insert a literal run of text with the current colour, honouring CR."""
        segment = _CTRL_RE.sub("", segment.replace("\r\n", "\n"))
        if not segment:
            return
        tags = self._current_tags()
        buf = ""
        for ch in segment:
            if ch == "\n":
                self.output.insert("end-1c", buf + "\n", tags)
                buf = ""
            elif ch == "\r":
                # Return to column 0: flush pending text then clear the line so
                # whatever follows overwrites it (e.g. progress indicators).
                if buf:
                    self.output.insert("end-1c", buf, tags)
                    buf = ""
                self.output.delete("end-1c linestart", "end-1c")
            else:
                buf += ch
        if buf:
            self.output.insert("end-1c", buf, tags)

    def _current_tags(self) -> tuple[str, ...]:
        tags = []
        if self._bold:
            tags.append("bold")
        if self._underline:
            tags.append("underline")
        if self._fg_tag:
            tags.append(self._fg_tag)
        if self._bg_tag:
            tags.append(self._bg_tag)
        return tuple(tags)

    def _color_tag(self, hex_color: str, foreground: bool) -> str:
        name = ("fg" if foreground else "bg") + hex_color
        if name not in self._color_tags:
            option = "foreground" if foreground else "background"
            self.output.tag_configure(name, **{option: hex_color})
            self._color_tags.add(name)
        return name

    def _apply_sgr(self, seq: str) -> None:
        """Update colour/attribute state from an SGR sequence like ESC[1;31m."""
        body = seq[2:-1]  # drop the leading ESC[ and trailing 'm'
        codes = [int(c) if c.isdigit() else 0 for c in body.split(";")] if body else [0]
        i = 0
        while i < len(codes):
            n = codes[i]
            if n == 0:
                self._bold = self._underline = False
                self._fg_tag = self._bg_tag = None
            elif n == 1:
                self._bold = True
            elif n == 22:
                self._bold = False
            elif n == 4:
                self._underline = True
            elif n == 24:
                self._underline = False
            elif 30 <= n <= 37:
                self._fg_tag = self._color_tag(_ansi_hex(n - 30 + (8 if self._bold else 0)), True)
            elif n == 39:
                self._fg_tag = None
            elif 90 <= n <= 97:
                self._fg_tag = self._color_tag(_ansi_hex(n - 90 + 8), True)
            elif 40 <= n <= 47:
                self._bg_tag = self._color_tag(_ansi_hex(n - 40), False)
            elif n == 49:
                self._bg_tag = None
            elif 100 <= n <= 107:
                self._bg_tag = self._color_tag(_ansi_hex(n - 100 + 8), False)
            elif n in (38, 48):
                is_fg = n == 38
                mode = codes[i + 1] if i + 1 < len(codes) else -1
                if mode == 5:  # 256-colour: 38;5;<index>
                    idx = codes[i + 2] if i + 2 < len(codes) else 0
                    color = xterm256_hex(idx)
                    i += 2
                elif mode == 2:  # truecolor: 38;2;<r>;<g>;<b>
                    r = codes[i + 2] if i + 2 < len(codes) else 0
                    g = codes[i + 3] if i + 3 < len(codes) else 0
                    b = codes[i + 4] if i + 4 < len(codes) else 0
                    color = "#%02x%02x%02x" % (r & 255, g & 255, b & 255)
                    i += 4
                else:
                    color = None
                if color is not None:
                    if is_fg:
                        self._fg_tag = self._color_tag(color, True)
                    else:
                        self._bg_tag = self._color_tag(color, False)
            i += 1

    # --- lifecycle ----------------------------------------------------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.channel.close()
        except Exception:  # noqa: BLE001
            pass
        if self.app.terminal is self:
            self.app.terminal = None
        self.destroy()


def _ext_type(name: str) -> str:
    ext = os.path.splitext(name)[1].lstrip(".").upper()
    return f"{ext} File" if ext else "File"


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
