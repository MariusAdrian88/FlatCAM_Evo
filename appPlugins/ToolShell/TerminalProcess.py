"""Non-blocking pseudo-terminal adapters. Dimensions are (columns, rows)."""

import codecs
import errno
import os
import queue
import shutil
import signal
import subprocess
import threading
import time


MAX_INPUT = 8 * 1024 * 1024
WRITE_CHUNK = 4096


class WindowsTerminal:
    def __init__(self, columns, rows):
        from winpty import Backend, PTY

        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise FileNotFoundError("PowerShell not found")
        self.pty = PTY(columns, rows, backend=Backend.ConPTY)
        if not self.pty.spawn(shell, "-NoLogo"):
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
        if self.running():
            taskkill = os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe")
            subprocess.run([taskkill, "/PID", str(self.pty.pid), "/T", "/F"],
                           creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=3)
        self.pty.cancel_io()
        self.writer.join(timeout=0.1)
        self.pty = None


class UnixTerminal:
    def __init__(self, columns, rows):
        import pty

        shell = os.environ.get("SHELL") or "/bin/sh"
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = bytearray()
        self.pid, self.fd = pty.fork()
        if not self.pid:
            try:
                os.execve(shell, [shell, "-i"], env)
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
