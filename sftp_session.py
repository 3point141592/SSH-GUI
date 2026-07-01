"""Thin, thread-safe wrapper around paramiko's SFTP client.

All network operations are serialized with a lock because a single paramiko
SFTP channel is not safe to use from multiple threads concurrently. The GUI
only ever performs one operation at a time, so a simple lock is sufficient.
"""

from __future__ import annotations

import posixpath
import stat
from dataclasses import dataclass
from threading import Lock

import paramiko


@dataclass
class RemoteEntry:
    """A single file or directory in a remote listing."""

    name: str
    path: str
    is_dir: bool
    is_link: bool
    size: int
    mtime: float


class SFTPSession:
    """Manages an SSH connection and its SFTP channel."""

    def __init__(self) -> None:
        self._client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None
        self._lock = Lock()
        self.host: str = ""
        self.username: str = ""

    @property
    def connected(self) -> bool:
        return self._sftp is not None

    def connect(
        self,
        host: str,
        username: str,
        password: str,
        port: int = 22,
        timeout: float = 15.0,
    ) -> str:
        """Open the connection. Returns the remote home/starting directory."""
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        # Accept unknown host keys so first-time connections to LAN devices work.
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        sftp = client.open_sftp()
        with self._lock:
            self._client = client
            self._sftp = sftp
            self.host = host
            self.username = username
            try:
                return sftp.normalize(".")
            except OSError:
                return "/"

    def close(self) -> None:
        with self._lock:
            if self._sftp is not None:
                try:
                    self._sftp.close()
                except Exception:
                    pass
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._sftp = None
            self._client = None

    def normalize(self, path: str) -> str:
        with self._lock:
            self._require()
            return self._sftp.normalize(path)

    def listdir(self, path: str) -> list[RemoteEntry]:
        """List a directory, resolving symlinks to determine if they are dirs."""
        with self._lock:
            self._require()
            attrs = self._sftp.listdir_attr(path)
            entries: list[RemoteEntry] = []
            for attr in attrs:
                full = posixpath.join(path, attr.filename)
                is_link = stat.S_ISLNK(attr.st_mode or 0)
                is_dir = stat.S_ISDIR(attr.st_mode or 0)
                if is_link:
                    # Resolve the link target to know whether to treat it as a dir.
                    try:
                        target = self._sftp.stat(full)
                        is_dir = stat.S_ISDIR(target.st_mode or 0)
                    except OSError:
                        is_dir = False
                entries.append(
                    RemoteEntry(
                        name=attr.filename,
                        path=full,
                        is_dir=is_dir,
                        is_link=is_link,
                        size=attr.st_size or 0,
                        mtime=attr.st_mtime or 0,
                    )
                )
            entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
            return entries

    def is_dir(self, path: str) -> bool:
        with self._lock:
            self._require()
            return stat.S_ISDIR(self._sftp.stat(path).st_mode or 0)

    def download_file(self, remote_path: str, local_path: str, progress=None) -> None:
        with self._lock:
            self._require()
            self._sftp.get(remote_path, local_path, callback=progress)

    def upload_file(self, local_path: str, remote_path: str, progress=None) -> None:
        with self._lock:
            self._require()
            self._sftp.put(local_path, remote_path, callback=progress)

    def open_shell(self, term: str = "xterm", width: int = 120, height: int = 32):
        """Open an interactive shell channel (separate from the SFTP channel).

        Returns a paramiko Channel the caller can read from / write to. State
        such as the working directory persists across commands, like a real
        terminal.
        """
        with self._lock:
            if self._client is None:
                raise ConnectionError("Not connected to any host.")
            transport = self._client.get_transport()
        if transport is None:
            raise ConnectionError("SSH transport is not available.")
        channel = transport.open_session()
        channel.get_pty(term=term, width=width, height=height)
        channel.invoke_shell()
        return channel

    def mkdir(self, remote_path: str) -> None:
        """Create a remote directory, ignoring it if it already exists."""
        with self._lock:
            self._require()
            try:
                self._sftp.mkdir(remote_path)
            except OSError:
                # Already exists (or a race) - confirm it is a directory.
                if not stat.S_ISDIR(self._sftp.stat(remote_path).st_mode or 0):
                    raise

    def walk(self, remote_dir: str):
        """Yield (remote_path, is_dir) for every entry under remote_dir.

        Directories are yielded before their contents so callers can create
        local folders first. Uses the public listdir (which locks internally).
        """
        yield remote_dir, True
        for entry in self.listdir(remote_dir):
            if entry.is_dir:
                yield from self.walk(entry.path)
            else:
                yield entry.path, False

    def _require(self) -> None:
        if self._sftp is None:
            raise ConnectionError("Not connected to any host.")
