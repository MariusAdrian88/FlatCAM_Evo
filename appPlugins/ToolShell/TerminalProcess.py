"""Non-blocking pseudo-terminal adapters. Dimensions are (columns, rows)."""

import codecs
import errno
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time


MAX_INPUT = 8 * 1024 * 1024
WRITE_CHUNK = 4096

# Search-path style variables: only the entries inside the bundle are removed.
_PATH_LIKE = frozenset((
    "PATH", "LD_LIBRARY_PATH", "LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH", "PYTHONPATH", "XDG_DATA_DIRS", "XDG_CONFIG_DIRS", "QT_PLUGIN_PATH",
    "QML2_IMPORT_PATH", "QML_IMPORT_PATH", "GIO_EXTRA_MODULES", "GST_PLUGIN_PATH", "GST_PLUGIN_SYSTEM_PATH",
    "PERL5LIB", "MANPATH", "INFOPATH", "PKG_CONFIG_PATH", "GI_TYPELIB_PATH", "GTK_PATH", "GTK_EXE_PREFIX",
))
# Variables an AppImage runtime sets to describe itself. They mean nothing to a child program.
_APPIMAGE_ONLY = ("APPDIR", "APPIMAGE", "ARGV0", "OWD")


def _normal(path):
    return os.path.normcase(os.path.abspath(path))


def _inside(path, roots):
    if not path or not os.path.isabs(path):
        return False
    path = _normal(path)
    return any(path == root or path.startswith(root + os.sep) for root in roots)


def shell_environment(base=None):
    """Environment for a program started in the terminal: FlatCAM's own bundle (frozen build, AppImage)
    and its startup tweaks must not leak into it.

    ``base`` defaults to the environment FlatCAM was started with (a snapshot taken by flatcam.py), else
    the current one. The argument is not modified.
    """
    if base is None:
        base = getattr(sys, "flatcam_startup_environ", None) or os.environ
    env = dict(base)
    roots = set()
    if env.get("APPDIR"):
        roots.add(env["APPDIR"])
    if getattr(sys, "frozen", False):
        roots.add(getattr(sys, "_MEIPASS", "") or os.path.dirname(sys.executable))
        roots.add(os.path.dirname(sys.executable))
    anchor = os.path.abspath(os.sep)
    roots = {_normal(root) for root in roots if root and _normal(root) not in (_normal(anchor), _normal(os.path.expanduser("~")))}
    if not roots:
        return env
    # (a) A runtime that saved the original value as NAME_ORIG: restore it.
    for key in [key for key in env if key.endswith("_ORIG") and len(key) > 5]:
        name = key[:-5]
        original = env.pop(key)
        if original:
            env[name] = original
        else:
            env.pop(name, None)
    for key in _APPIMAGE_ONLY:
        env.pop(key, None)
    for key, value in list(env.items()):
        if key.upper() in _PATH_LIKE:
            # (b) Remove only the bundle's entries.
            kept = [entry for entry in value.split(os.pathsep) if not _inside(entry, roots)]
            if kept:
                env[key] = os.pathsep.join(kept)
            else:
                del env[key]
        elif any(_inside(part, roots) for part in value.split(os.pathsep)):
            # (c) Any other variable that points into the bundle.
            del env[key]
    return env


class WindowsTerminal:
    def __init__(self, columns, rows):
        from winpty import Backend, PTY

        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise FileNotFoundError("PowerShell not found")
        self.pty = PTY(columns, rows, backend=Backend.ConPTY)
        # winpty puts the executable in front of this command line itself (checked: -NoLogo hides the banner).
        env = "\0".join(f"{key}={value}" for key, value in shell_environment().items()) + "\0"
        if not self.pty.spawn(shell, "-NoLogo", os.path.expanduser("~"), env):
            raise OSError("Could not start PowerShell")
        self.pending = queue.Queue(maxsize=MAX_INPUT // WRITE_CHUNK)
        self.stopping = threading.Event()
        self.write_error = None
        self.writer = threading.Thread(target=self._write_loop, daemon=True)
        self.writer.start()

    def _write_loop(self):
        # ConPTY can block when a foreground program isn't reading stdin.
        # Keep all writes (including device replies) on one ordered channel.
        try:
            while not self.stopping.is_set():
                chunk = self.pending.get()
                if chunk is None:
                    return
                self.pty.write(chunk)
        except Exception as exc:
            if not self.stopping.is_set():
                self.write_error = exc

    def read(self):
        if self.write_error:
            raise self.write_error
        return self.pty.read(False)

    def write(self, text):
        # The GUI is the only producer. Reserve room for the entire paste,
        # including its bracket delimiters, before submitting the first part.
        if len(text) > (self.pending.maxsize - self.pending.qsize()) * WRITE_CHUNK:
            raise BufferError
        for start in range(0, len(text), WRITE_CHUNK):
            self.pending.put_nowait(text[start:start + WRITE_CHUNK])

    def resize(self, columns, rows):
        self.pty.set_size(columns, rows)

    def running(self):
        return self.pty.isalive()

    def close(self):
        self.stopping.set()
        try:
            self.pending.put_nowait(None)
        except queue.Full:
            pass
        try:
            if self.running():
                taskkill = os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe")
                subprocess.run([taskkill, "/PID", str(self.pty.pid), "/T", "/F"],
                               creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=3)
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                self.pty.cancel_io()
            finally:
                self.writer.join(timeout=0.1)
                self.pty = None


class UnixTerminal:
    def __init__(self, columns, rows):
        import pty

        shell = os.environ.get("SHELL")
        if not shell:
            try:
                import pwd

                shell = pwd.getpwuid(os.getuid()).pw_shell
            except (ImportError, KeyError):
                shell = ""
        shell = shell or "/bin/sh"
        # macOS: a login shell, so .zprofile and path_helper run and Homebrew is on PATH.
        argv = ["-" + os.path.basename(shell)] if sys.platform == "darwin" else [shell, "-i"]
        env = dict(shell_environment(), TERM="xterm-256color", COLORTERM="truecolor")
        home = os.path.expanduser("~")
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = bytearray()
        self.pid, self.fd = pty.fork()
        if not self.pid:
            try:
                try:
                    os.chdir(home)
                except OSError:
                    pass
                os.execve(shell, argv, env)
            finally:
                os._exit(127)
        try:
            os.set_blocking(self.fd, False)
            self.resize(columns, rows)
        except Exception:
            self.close()
            raise

    def resize(self, columns, rows):
        import termios

        termios.tcsetwinsize(self.fd, (rows, columns))

    def read(self):
        if self.pending:
            self.write("")
        try:
            return self.decoder.decode(os.read(self.fd, 16384))
        except BlockingIOError:
            return ""
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            return ""

    def write(self, text):
        data = text.encode("utf-8")
        if len(self.pending) + len(data) > MAX_INPUT:
            raise BufferError
        self.pending.extend(data)
        try:
            count = os.write(self.fd, self.pending)
            del self.pending[:count]
        except BlockingIOError:
            pass

    def running(self):
        if self.pid and hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            # Keep the session leader's PID reserved until close finishes.
            return os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
        if self.pid and os.waitpid(self.pid, os.WNOHANG)[0]:
            self.pid = None
        return bool(self.pid)

    def _kill_remaining_jobs(self):
        # A PTY session can contain several job-control groups. Never target
        # a process just because it has the same parent, command or user.
        if os.path.isdir("/proc/self"):
            candidates = os.listdir("/proc")
        else:
            candidates = subprocess.check_output(
                ["/bin/ps", "-axo", "pid="], text=True, timeout=1
            ).split()
        for value in candidates:
            if not value.isdecimal():
                continue
            pid = int(value)
            if pid <= 1 or pid == self.pid:
                continue
            try:
                if os.getsid(pid) != self.pid:
                    continue
                if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
                    handle = os.pidfd_open(pid)
                    try:
                        if os.getsid(pid) == self.pid:
                            signal.pidfd_send_signal(handle, signal.SIGKILL)
                    finally:
                        os.close(handle)
                else:
                    # macOS has no pidfds. Only signal a job-control group
                    # while a member still belongs to this PTY's session.
                    group = os.getpgid(pid)
                    if group > 1 and os.getsid(pid) == self.pid:
                        os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue

    def close(self):
        os.close(self.fd)
        if not self.pid:
            return
        try:
            # Closing the master sends HUP. Allow the shell to notify its jobs
            # before terminating those that ignored it. Do not reap it yet.
            time.sleep(0.05)
            self._kill_remaining_jobs()
        finally:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(self.pid, 0)
            self.pid = None
