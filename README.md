# SSH File Browser

A small desktop GUI for browsing files on another device over SSH/SFTP,
much like Finder or File Explorer. You can open remote files locally with a
double-click, download files and folders, and (on Windows) copy files to the
clipboard so they can be pasted straight into File Explorer.

## Features

- Connect with **hostname/IP, port, username and password**.
- Browse the remote filesystem in an Explorer-style list (name, size, type, modified).
- **Double-click a folder** to navigate, **double-click a file** to open it.
- **Open**: downloads the file to a temp folder and opens it with the OS default app.
- **Download to...**: saves selected files/folders (recursively) to a chosen folder.
- **Copy (for paste in Explorer)**: on Windows, downloads the selection and puts
  the real files on the clipboard so you can paste them anywhere in Explorer.
- **Upload files / folders** into the current remote directory (folders upload recursively).
- **Terminal**: an interactive remote shell window — type commands and see live
  output with **ANSI colours rendered** (16-colour, 256-colour and truecolour,
  plus bold/underline). Working directory and environment persist between
  commands, command history works with the Up/Down arrows, and Ctrl+C sends an
  interrupt. Non-colour control codes (cursor moves, titles, etc.) are filtered out.
- Right-click context menu and an editable path bar for jumping to any directory.

## Requirements

- Python 3.10+
- [`paramiko`](https://www.paramiko.org/) (installed via `requirements.txt`)
- `tkinter` (bundled with the standard Python installer on Windows/macOS)

## Setup

```bash
pip install -r requirements.txt
```

## Run

```bash
python app.py
```

## How "Open" (with write-back sync) works

When you open a remote file, it is downloaded into a per-session temp directory
(`%TEMP%\sshgui_*`) and launched with the system default application
(`os.startfile` on Windows). The file is then **watched**: whenever you save
changes locally, the edited file is automatically **uploaded back** to the same
path on the remote device. Any still-unsynced edits are also flushed on
disconnect and on quitting the app.

- Sync happens on **save**, not only on close (more reliable, and closing usually
  saves anyway). A short debounce ensures a half-written file is never uploaded.
- Re-opening a file that is already open reuses the local copy so unsaved edits
  aren't clobbered.
- Files obtained via *Download to...* are permanent, standalone copies and are
  **not** synced.

## Notes / security

- Unknown host keys are auto-accepted (`AutoAddPolicy`) to make first-time
  connections to LAN devices painless. This trades a bit of strictness for
  convenience; remove that policy in `sftp_session.py` if you need strict
  host-key checking.
- Passwords are only kept in memory for the duration of the connection.

## Files

- `app.py` — the tkinter GUI (login screen + file browser).
- `sftp_session.py` — thread-safe paramiko/SFTP wrapper.
- `clipboard_files.py` — Windows CF_HDROP clipboard helper (no extra deps).

## License

Released under the [Apache License 2.0](LICENSE). Contributions and forks are welcome.
